#!/usr/bin/env python3
"""Local setup. Does not connect to the router or change its settings."""
import getpass
import json
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
folder = ROOT / 'secrets'
folder.mkdir(exist_ok=True, mode=0o700)
os.chmod(folder, 0o700)
router = folder / 'router.json'
if not router.exists():
    url = input('Адрес роутера [http://192.168.8.1]: ').strip() or 'http://192.168.8.1'
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise SystemExit('Нужен адрес вида http://192.168.8.1 без пароля и пути.')
    user = input('Пользователь роутера [monitoring]: ').strip() or 'monitoring'
    password = getpass.getpass('Пароль этого пользователя (ввод скрыт): ')
    if not password:
        raise SystemExit('Пароль не должен быть пустым.')
    cfg = {'url':url.rstrip('/'), 'name':'Netcraze-9156', 'username':user,
           'password':password, 'poll_interval':30, 'interfaces':[]}
    router.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n')
    # Parent directory is 0700. File must be readable by the container's non-root UID.
    os.chmod(router, 0o644)
    if parsed.hostname != '192.168.8.1':
        print('Адрес RCI изменён. Также замените 192.168.8.1 в prometheus/prometheus.yml и alerts.yml.')
else:
    print('Существующий secrets/router.json сохранён.')
grafana = folder / 'grafana_password'
created = not grafana.exists()
if created:
    grafana.write_text(secrets.token_urlsafe(24))
    os.chmod(grafana, 0o644)
env = ROOT / '.env'
if not env.exists():
    env.write_text('GRAFANA_BIND=0.0.0.0\nGRAFANA_PORT=3000\nPROMETHEUS_PORT=9090\nEXPORTER_PORT=9780\nDOCKER_SUBNET=172.29.88.0/24\n')
print('\nGrafana: http://localhost:3000  |  Логин: admin')
if created:
    print('Пароль Grafana: ' + grafana.read_text())
else:
    print('Начальный пароль Grafana хранится в secrets/grafana_password.')
print('Настройка завершена. Запуск: docker compose up -d --build')
