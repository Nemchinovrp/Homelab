"""Read-only Keenetic/Netcraze RCI collector. No router configuration commands."""
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path

import requests
from argon2.low_level import Type, hash_secret_raw
from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily, CounterMetricFamily
import extended

LOG = logging.getLogger('netcraze')


class AuthError(RuntimeError):
    pass


class Router:
    def __init__(self, config):
        self.base = config['url'].rstrip('/')
        self.username = config['username']
        self.password = config['password']
        self.session = requests.Session()
        self.session.trust_env = False
        self.authenticated = False
        self.retry_after = 0
        self.deadline = 0

    def request(self, method, path, **kwargs):
        if not path.startswith('/') or path.startswith('//'):
            raise ValueError('Only local router paths are allowed')
        timeout = min(5, self.deadline - time.monotonic()) if self.deadline else 5
        if timeout <= 0:
            raise TimeoutError('Poll deadline reached')
        return self.session.request(method, self.base + path, timeout=timeout,
                                    allow_redirects=False, **kwargs)

    def authenticate(self):
        if time.monotonic() < self.retry_after:
            raise AuthError('Authentication paused; check credentials, retry in up to 5 minutes')
        self.authenticated = False
        r = self.request('GET', '/auth')
        if r.status_code == 200:
            self.authenticated = True
            return
        if r.status_code != 401:
            raise AuthError(f'Authentication endpoint HTTP {r.status_code}')
        try:
            schemes = r.headers.get('WWW-Authenticate', '')
            if 'x-ndw4-interactive' in schemes:
                match = re.search(r'x-ndw4-interactive\s+([^,]*)', schemes)
                endpoint = re.search(r'endpoint="([^"]+)"', match[1] if match else '')
                if not endpoint:
                    raise AuthError('NDW4 endpoint missing')
                self.ndw4(endpoint[1])
            else:
                realm = r.headers.get('X-NDM-Realm')
                challenge = r.headers.get('X-NDM-Challenge')
                if not realm or not challenge:
                    raise AuthError('Unsupported authentication scheme')
                inner = hashlib.md5(f'{self.username}:{realm}:{self.password}'.encode()).hexdigest()
                password = hashlib.sha256((challenge + inner).encode()).hexdigest()
                r = self.request('POST', '/auth', json={'login': self.username, 'password': password})
                if r.status_code != 200:
                    raise AuthError(f'Login rejected (HTTP {r.status_code})')
            self.authenticated = True
        except Exception:
            self.retry_after = time.monotonic() + 300
            raise

    def ndw4(self, endpoint):
        nonce = base64.b64encode(secrets.token_bytes(16)).decode()
        def phase(body):
            r = self.request('POST', endpoint, json=body)
            if not r.headers.get('X-NDM-Data'):
                raise AuthError('NDW4 response missing')
            data = json.loads(base64.b64decode(r.headers['X-NDM-Data'], validate=True))
            if data.get('error') or data.get('e'):
                raise AuthError('NDW4 authentication rejected')
            return data
        d = phase({'login': self.username, 'nonce': nonce})
        salt = base64.b64decode(d['salt'], validate=True)
        iterations, memory = int(d['iter']), int(d['memcost'])
        if not d['nonce'].startswith(nonce) or len(salt) != 16 or not 1 <= iterations <= 64 or not 8 <= memory <= 262144:
            raise AuthError('Invalid NDW4 parameters')
        msg = (f"login1={self.username},nonce1={nonce};iter2={d['iter']},memcost2={d['memcost']},"
               f"nonce2={d['nonce']},salt2={d['salt']};login3={self.username},nonce3={d['nonce']}")
        salted = hash_secret_raw(self.password.encode(), salt, iterations, memory, 1, 64, Type.ID)
        def mac(key, value):
            return hmac.new(key, value.encode(), hashlib.sha3_512).digest()
        ck = mac(salted, 'NDW4 Interactive Client Key')
        sk = hashlib.sha3_512(ck).digest()
        server = mac(salted, 'NDW4 Interactive Server Key')
        def proof(message):
            return base64.b64encode(bytes(a ^ b for a, b in zip(ck, mac(sk, message)))).decode()
        reply = phase({'login': self.username, 'nonce': d['nonce'], 'proof': proof(msg)})
        signature = reply['signature']
        if not hmac.compare_digest(base64.b64decode(signature, validate=True), mac(server, msg)):
            raise AuthError('NDW4 server signature mismatch')
        r = self.request('POST', endpoint, json={'login': self.username, 'nonce': d['nonce'],
                         'signature-proof': proof(msg + ';signature4=' + signature)})
        if r.status_code != 200 or self.request('GET', '/auth').status_code != 200:
            raise AuthError('NDW4 confirmation failed')

    def get(self, path, params=None):
        if not path.startswith('/rci/show/'):
            raise ValueError('Only read-only show commands are allowed')
        if not self.authenticated:
            self.authenticate()
        r = self.request('GET', path, params=params)
        if r.status_code == 401:
            self.authenticate()
            r = self.request('GET', path, params=params)
        r.raise_for_status()
        data = r.json()
        def errors(value):
            if isinstance(value, dict):
                return value.get('status') == 'error' or any(errors(v) for v in value.values())
            return isinstance(value, list) and any(errors(v) for v in value)
        if errors(data):
            raise ValueError('RCI returned an error')
        return data


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def flag(value):
    if isinstance(value, bool):
        return int(value)
    if value in (1, '1', 'up', 'yes', 'connected', 'active'):
        return 1
    if value in (0, '0', 'down', 'no', 'disconnected', 'inactive'):
        return 0
    return None


def records(value, field=None):
    if field and isinstance(value, dict) and field in value:
        value = value[field]
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        if 'mac' in value or 'id' in value:
            return [value]
        return [dict(v, _key=k) for k, v in value.items() if isinstance(v, dict)]
    return []


class Metrics:
    def __init__(self, router):
        self.router = router
        self.families = {}

    def add(self, name, value, labels=None, counter=False):
        if value is None:
            return
        labels = {'router': self.router, **(labels or {})}
        key = (name, tuple(labels))
        if key not in self.families:
            cls = CounterMetricFamily if counter else GaugeMetricFamily
            self.families[key] = cls('netcraze_' + name, name.replace('_', ' '), labels=list(labels))
        self.families[key].add_metric([str(v) for v in labels.values()], value)


def system_metrics(m, d):
    for key, name, scale in [('cpuload', 'cpu_percent', 1), ('uptime', 'uptime_seconds', 1),
                            ('memtotal', 'memory_total_bytes', 1024), ('memfree', 'memory_free_bytes', 1024),
                            ('memcache', 'memory_cache_bytes', 1024), ('membuffers', 'memory_buffers_bytes', 1024),
                            ('conntotal', 'connections_capacity', 1), ('connfree', 'connections_free', 1)]:
        n = number(d.get(key))
        m.add(name, n * scale if n is not None else None)


def interface_metrics(m, interfaces, stats):
    for v in interfaces:
        ident = str(v.get('id', v.get('_key', '')))
        if not ident:
            continue
        label = {'interface': ident}
        m.add('interface_info', 1, dict(label, description=v.get('description', ''), type=v.get('type', '')))
        m.add('interface_up', flag(v.get('state')), label)
        m.add('interface_link_up', flag(v.get('link')), label)
        m.add('interface_temperature_celsius', number(v.get('temperature')), label)
        m.add('interface_uptime_seconds', number(v.get('uptime')), label)
        s = stats.get(ident, {})
        for field in ['rxbytes', 'txbytes', 'rxpackets', 'txpackets', 'rxerrors', 'txerrors', 'rxdropped', 'txdropped']:
            name = {'rxbytes': 'receive_bytes', 'txbytes': 'transmit_bytes', 'rxpackets': 'receive_packets',
                    'txpackets': 'transmit_packets', 'rxerrors': 'receive_errors', 'txerrors': 'transmit_errors',
                    'rxdropped': 'receive_dropped', 'txdropped': 'transmit_dropped'}[field]
            m.add('interface_' + name + '_total', number(s.get(field)), label, counter=True)
        for p in records(v.get('port', {})):
            pl = dict(label, port=p.get('id', p.get('_key', '')))
            m.add('port_link_up', flag(p.get('link')), pl)
            m.add('port_speed_mbps', number(p.get('speed')), pl)


def client_metrics(m, data, associations):
    hosts = records(data, 'host')
    # Walk nested AP sections; only actual station records with a MAC are considered.
    stations = {}
    def walk(v):
        if isinstance(v, dict):
            if v.get('mac') and ('rssi' in v or 'txrate' in v):
                stations[str(v['mac']).lower()] = v
            for child in v.values():
                walk(child)
        elif isinstance(v, list):
            for child in v:
                walk(child)
    walk(associations)
    for h in hosts:
        if not h.get('mac'):
            continue
        mac = str(h['mac']).lower()
        l = {'mac': mac}
        a = stations.get(mac, {})
        m.add('client_info', 1, dict(l, name=h.get('name') or h.get('hostname') or mac,
              ip=h.get('ip', ''), interface=(h.get('interface', {}).get('id', '') if isinstance(h.get('interface'), dict) else h.get('interface', '')), ssid=h.get('ssid') or a.get('ssid', '')))
        m.add('client_online', flag(h.get('active')), l)
        m.add('client_wifi_associated', 1 if mac in stations else None, l)
        m.add('client_signal_dbm', number(a.get('rssi', h.get('rssi'))), l)
        # Raw RCI directions, deliberately not relabelled as client download/upload.
        for field, name in [('rxbytes', 'rx_bytes_total'), ('txbytes', 'tx_bytes_total')]:
            m.add('client_' + name, number(h.get(field)), l, counter=True)
        for field, name in [('txrate', 'wifi_tx_rate_mbps'), ('rxrate', 'wifi_rx_rate_mbps')]:
            m.add('client_' + name, number(a.get(field, h.get(field))), l)
        m.add('client_uptime_seconds', number(h.get('uptime')), l)


class Collector:
    def __init__(self, config):
        self.name = config.get('name', 'Netcraze-9156')
        self.router = Router(config)
        self.interval = max(30, int(config.get('poll_interval', 30)))
        self.selected = set(config.get('interfaces', []))
        self.lock = threading.Lock()
        initial = Metrics(self.name)
        initial.add('rci_up', 0)
        self.snapshot = list(initial.families.values())
        self.last_success = 0
        self.unsupported = {}

    def collect(self):
        with self.lock:
            result = self.snapshot
        yield from result

    def poll(self):
        start = time.monotonic()
        self.router.deadline = start + min(25, self.interval - 5)
        m = Metrics(self.name)
        def fetch(name, path, params=None):
            if self.unsupported.get(name, 0) > time.monotonic():
                m.add('collector_supported', 0, {'collector': name})
                return None
            try:
                d = self.router.get(path, params)
                m.add('collector_success', 1, {'collector': name})
                m.add('collector_supported', 1, {'collector': name})
                return d
            except Exception as e:
                # Never log response bodies, headers, passwords or session cookies.
                status = getattr(getattr(e, 'response', None), 'status_code', 0) or 0
                if status == 404:
                    self.unsupported[name] = time.monotonic() + 3600
                    m.add('collector_supported', 0, {'collector': name})
                LOG.warning('%s unavailable (%s, HTTP %s)', name, type(e).__name__, status)
                m.add('collector_success', 0, {'collector': name})
                return None
        system = fetch('system', '/rci/show/system')
        ok = isinstance(system, dict) and any(k in system for k in ['uptime', 'cpuload', 'memtotal'])
        m.add('rci_up', int(ok))
        if ok:
            self.last_success = time.time()
            system_metrics(m, system)
            version = fetch('version', '/rci/show/version')
            if isinstance(version, dict):
                m.add('info', 1, {'model': version.get('model', ''), 'firmware': version.get('title', ''),
                                 'hardware': version.get('hw_id', '')})
            raw = fetch('interfaces', '/rci/show/interface')
            interfaces = records(raw)
            hosts = fetch('clients', '/rci/show/ip/hotspot')
            associations = fetch('wifi', '/rci/show/associations')
            if hosts is not None:
                client_metrics(m, hosts, associations)
            internet = fetch('internet', '/rci/show/internet/status')
            if isinstance(internet, dict):
                for key in ['internet', 'gateway-accessible', 'dns-accessible', 'host-accessible']:
                    m.add('internet_check', flag(internet.get(key)), {'check': key})
            stats = {}
            for v in interfaces:
                ident = str(v.get('id', v.get('_key', '')))
                if not ident or (self.selected and ident not in self.selected):
                    continue
                if time.monotonic() >= self.router.deadline - 1:
                    m.add('collector_success', 0, {'collector': 'stat:' + ident})
                    continue
                s = fetch('stat:' + ident, '/rci/show/interface/stat', {'name': ident})
                if isinstance(s, dict):
                    stats[ident] = s
            interface_metrics(m, interfaces, stats)
            extra_data = {'internet': internet}
            paths = {
                'cpu': 'system/cpustat', 'mesh': 'mws/member', 'mesh_associations': 'mws/associations',
                'processes': 'processes', 'dhcp': 'ip/dhcp/bindings', 'arp': 'ip/arp',
                'routes4': 'ip/route', 'routes6': 'ipv6/route', 'conntrack': 'ip/conntrack',
                'upnp': 'upnp/redirect', 'ntp': 'ntp/status', 'pingcheck': 'ping-check',
                'media': 'media', 'nameservers': 'ip/name-server', 'dns': 'dns-proxy',
            }
            for name, path in paths.items():
                extra_data[name] = fetch(name, '/rci/show/' + path)
            parsers = {
                'system_extra': lambda: extended.system_extra(m, system, extra_data['cpu'], version),
                'interfaces_extra': lambda: extended.interfaces_extra(m, interfaces, stats),
                'clients_extra': lambda: extended.clients_extra(m, hosts, associations, interfaces),
                'mesh': lambda: extended.mesh_metrics(m, extra_data['mesh'], extra_data['mesh_associations']),
                'processes': lambda: extended.process_metrics(m, extra_data['processes']) if extra_data['processes'] is not None else None,
                'network': lambda: extended.network_metrics(m, extra_data),
                'services': lambda: extended.service_metrics(m, extra_data),
                'dns': lambda: extended.dns_metrics(m, extra_data['dns']),
            }
            for name, parse in parsers.items():
                # A malformed optional response must not erase the core system metrics.
                try:
                    parse()
                    m.add('parser_success', 1, {'parser': name})
                except Exception as e:
                    LOG.warning('Parser %s failed (%s)', name, type(e).__name__)
                    m.add('parser_success', 0, {'parser': name})

        m.add('last_success_timestamp_seconds', self.last_success)
        m.add('poll_duration_seconds', time.monotonic() - start)
        with self.lock:
            self.snapshot = list(m.families.values())

    def loop(self):
        while True:
            start = time.monotonic()
            try:
                self.poll()
            except Exception as e:
                LOG.error('Poll failed (%s)', type(e).__name__)
                m = Metrics(self.name)
                m.add('rci_up', 0)
                m.add('last_success_timestamp_seconds', self.last_success)
                with self.lock:
                    self.snapshot = list(m.families.values())
            time.sleep(max(1, self.interval - (time.monotonic() - start)))


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    config = json.loads(Path(os.environ.get('ROUTER_CONFIG', '/run/secrets/router.json')).read_text())
    collector = Collector(config)
    registry = CollectorRegistry()
    registry.register(collector)
    start_http_server(int(os.environ.get('PORT', '9780')), registry=registry)
    collector.loop()
