import base64
import hashlib
import hmac
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'exporter'))
from exporter import Router, AuthError, Collector, Metrics, system_metrics, interface_metrics, client_metrics, number, flag
from argon2.low_level import Type, hash_secret_raw
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families


class Response:
    def __init__(self, status=200, data=None, headers=None):
        self.status_code, self.data, self.headers = status, data, headers or {}
    def json(self): return self.data
    def raise_for_status(self):
        if self.status_code >= 400: raise RuntimeError('HTTP error')


def samples(m):
    out = {}
    for family in m.families.values():
        for s in family.samples: out[(s.name, tuple(sorted(s.labels.items())))] = s.value
    return out


class Tests(unittest.TestCase):
    def router(self):
        return Router({'url':'http://192.0.2.1','username':'monitoring','password':'test-only'})

    def test_ndw2(self):
        r=self.router()
        replies=[Response(401,headers={'X-NDM-Realm':'Ultra','X-NDM-Challenge':'abc'}),Response()]
        with patch.object(r,'request',side_effect=replies) as request:
            r.authenticate()
            payload=request.call_args.kwargs['json']
            md5=hashlib.md5(b'monitoring:Ultra:test-only').hexdigest()
            self.assertEqual(payload['password'],hashlib.sha256(('abc'+md5).encode()).hexdigest())
            self.assertTrue(r.authenticated)

    def test_failed_auth_backs_off(self):
        r=self.router()
        with patch.object(r,'request',side_effect=[Response(401,headers={'X-NDM-Realm':'Ultra','X-NDM-Challenge':'abc'}),Response(401)]) as req:
            with self.assertRaises(AuthError):r.authenticate()
            with self.assertRaises(AuthError):r.authenticate()
            self.assertEqual(req.call_count,2)

    def test_ndw4_mutual_authentication(self):
        for valid in (True,False):
            r=self.router();state={}
            def phase(data):return Response(401,headers={'X-NDM-Data':base64.b64encode(json.dumps(data).encode()).decode()})
            def call(method,path,**kwargs):
                if method=='GET':return Response()
                p=kwargs['json']
                if 'proof' not in p and 'signature-proof' not in p:
                    salt=bytes(range(16));nonce=p['nonce']+'server'
                    state['msg']=f"login1=monitoring,nonce1={p['nonce']};iter2=1,memcost2=8,nonce2={nonce},salt2={base64.b64encode(salt).decode()};login3=monitoring,nonce3={nonce}"
                    salted=hash_secret_raw(b'test-only',salt,1,8,1,64,Type.ID)
                    state['client']=hmac.new(salted,b'NDW4 Interactive Client Key',hashlib.sha3_512).digest()
                    server=hmac.new(salted,b'NDW4 Interactive Server Key',hashlib.sha3_512).digest()
                    state['signature']=hmac.new(server,state['msg'].encode(),hashlib.sha3_512).digest()
                    return phase({'salt':base64.b64encode(salt).decode(),'nonce':nonce,'iter':'1','memcost':'8'})
                if 'proof' in p:
                    stored=hashlib.sha3_512(state['client']).digest()
                    sig=hmac.new(stored,state['msg'].encode(),hashlib.sha3_512).digest()
                    proof=bytes(a^b for a,b in zip(state['client'],sig))
                    self.assertEqual(base64.b64decode(p['proof']),proof)
                    return phase({'signature':base64.b64encode(state['signature'] if valid else b'wrong').decode()})
                state['confirmed']=True
                return Response()
            with patch.object(r,'request',side_effect=call):
                if valid:r.ndw4('/auth/ndw4');self.assertTrue(state.get('confirmed'))
                else:
                    with self.assertRaises(AuthError):r.ndw4('/auth/ndw4')
                    self.assertNotIn('confirmed',state)

    def test_mutations_and_cross_origin_rejected(self):
        r=self.router()
        with self.assertRaises(ValueError):r.get('/rci/system/reboot')
        with self.assertRaises(ValueError):r.request('POST','//example.org/auth')

    def test_embedded_errors(self):
        r=self.router();r.authenticated=True
        with patch.object(r,'request',return_value=Response(data={'status':[{'status':'error'}]})):
            with self.assertRaises(ValueError):r.get('/rci/show/system')

    def test_auth_expiry_one_retry(self):
        r=self.router();r.authenticated=True
        with patch.object(r,'request',side_effect=[Response(401),Response(data={'uptime':10})]),patch.object(r,'authenticate') as auth:
            self.assertEqual(r.get('/rci/show/system')['uptime'],10)
            auth.assert_called_once()

    def test_optional_fields_and_units(self):
        m=Metrics('test')
        system_metrics(m,{'memtotal':'1024','memfree':256,'cpuload':12,'uptime':'100'})
        names={k[0]:v for k,v in samples(m).items()}
        self.assertEqual(names['netcraze_memory_total_bytes'],1048576)
        self.assertNotIn('netcraze_memory_cache_bytes',names)
        self.assertIsNone(number('unavailable'));self.assertIsNone(number('nan'))
        self.assertIsNone(flag('unknown'))

    def test_clients_escaping_and_sparse_metrics(self):
        m=Metrics('test')
        hosts={'host':[{'mac':'AA:BB','active':True,'name':'PC "test"\nroom','rxbytes':10}, {'mac':'CC:DD','active':False}]}
        client_metrics(m,hosts,{'station':[{'mac':'aa:bb','rssi':-55,'txrate':144}]})
        class Fixture:
            def collect(self):return iter(m.families.values())
        registry=CollectorRegistry();registry.register(Fixture())
        payload=generate_latest(registry).decode()
        parsed=list(text_string_to_metric_families(payload))
        self.assertTrue(parsed)
        self.assertIn('netcraze_client_rx_bytes_total',payload)
        self.assertNotIn('netcraze_client_tx_bytes_total',payload)
        self.assertIn('PC \\"test\\"\\nroom',payload)

    def test_interface_counter_types(self):
        m=Metrics('test')
        interface_metrics(m,[{'id':'ISP','state':'up','port':{'1':{'link':'up','speed':1000}}}],{'ISP':{'rxbytes':123,'txbytes':456}})
        families=list(m.families.values())
        self.assertTrue(any(f.type=='counter' and f.name=='netcraze_interface_receive_bytes' for f in families))
        self.assertTrue(any(f.name=='netcraze_port_speed_mbps' for f in families))

    def test_failed_poll_clears_old_data(self):
        c=Collector({'url':'http://192.0.2.1','username':'x','password':'x'})
        def good(path,params=None):
            if path.endswith('/system'):return {'uptime':100,'cpuload':1}
            return {}
        with patch.object(c.router,'get',side_effect=good):c.poll()
        self.assertTrue(any(f.name=='netcraze_cpu_percent' for f in c.collect()))
        with patch.object(c.router,'get',side_effect=RuntimeError()):c.poll()
        self.assertFalse(any(f.name=='netcraze_cpu_percent' for f in c.collect()))
        f=next(f for f in c.collect() if f.name=='netcraze_rci_up')
        self.assertEqual(f.samples[0].value,0)

if __name__=='__main__':unittest.main()
