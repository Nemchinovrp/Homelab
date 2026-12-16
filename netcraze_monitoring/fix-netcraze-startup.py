#!/usr/bin/env python3
"""Diagnose the exporter startup and apply only a confirmed NNP compatibility fix.
Run from the existing netcraze-monitoring Compose directory.
"""
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys


def run(args, capture=False):
    return subprocess.run(args, text=True, capture_output=capture)


def stop(message):
    print(message)
    sys.exit(1)


compose = Path('compose.yaml')
if not compose.is_file():
    stop('Запустите скрипт из папки комплекта, где находится compose.yaml.')
raw = compose.read_text()
match = re.search(r'(?m)^  router-exporter:\n(?:(?:[ \t]+.*|)\n)*?(?=^  [A-Za-z0-9_-]+:|\Z)', raw)
if not match:
    stop('Не найден стандартный блок router-exporter. Конфигурация не изменена.')
block = match.group(0)
expected = '    security_opt: [no-new-privileges:true]'
if block.count(expected) != 1:
    stop('Конфигурация отличается от исходной. Ничего не изменено; пришлите блок router-exporter без секретов.')
config = run(['docker', 'compose', 'config', '--format', 'json'], capture=True)
if config.returncode:
    stop('Не удалось прочитать конфигурацию Compose.')
service = json.loads(config.stdout)['services']['router-exporter']
opts = service.get('security_opt', [])
if len(opts) != 1 or opts[0] not in ('no-new-privileges:true', 'no-new-privileges=true'):
    stop('Обнаружены дополнительные security_opt или override. Ничего не изменено.')
ids = run(['docker', 'compose', 'ps', '-aq', 'router-exporter'], capture=True)
containers = ids.stdout.split()
if ids.returncode or len(containers) != 1:
    stop('Ожидался один существующий контейнер router-exporter. Ничего не изменено.')
result = run(['docker', 'inspect', '--format', '{{.Image}}', containers[0]], capture=True)
if result.returncode:
    stop('Не удалось определить образ контейнера.')
image_id = result.stdout.strip()
print('Проверки используют тот же образ, без сети и без файлов с паролями.', flush=True)
base = ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
        '--user', '65534:65534', '--security-opt']
print('\n1. Исходный режим no-new-privileges=true:', flush=True)
first = run(base + ['no-new-privileges=true', '--entrypoint', '/usr/local/bin/python', image_id, '--version'])
if first.returncode == 0:
    stop('Python в исходном режиме запускается. Причина другая; ничего не изменено. Пришлите этот вывод и свежий журнал контейнера.')
print('\n2. Проверка совместимости no-new-privileges=false:', flush=True)
second = run(base + ['no-new-privileges=false', '--entrypoint', '/usr/local/bin/python', image_id, '--version'])
if second.returncode:
    stop('Обе проверки не прошли. Причина не подтверждена; конфигурация не изменена. Пришлите этот вывод и результат команды: command -v docker')
changed = block.replace(expected, '    security_opt: ["no-new-privileges:false"]')
backup = compose.with_name('compose.yaml.before-nnp-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
backup.write_text(raw)
compose.write_text(raw[:match.start()] + changed + raw[match.end():])
check = run(['docker', 'compose', 'config', '-q'])
if check.returncode:
    compose.write_text(raw)
    stop('Проверка Compose не прошла; исходный файл восстановлен.')
print('\nРазница подтверждена. Только для router-exporter отключён запрет повышения привилегий.', flush=True)
print('Сохранены пользователь 65534, cap_drop ALL и файловая система только для чтения.', flush=True)
print('Резервная копия: ' + str(backup), flush=True)
started = run(['docker', 'compose', 'up', '-d', '--no-deps', '--force-recreate', 'router-exporter'])
if started.returncode:
    stop('Не удалось пересоздать контейнер. Пришлите ошибку выше. Резервная копия сохранена.')
run(['docker', 'compose', 'ps', '-a', 'router-exporter'])
print('\nПроверка после запуска:')
print('  docker compose logs --tail=30 router-exporter')
print('  curl -sS --max-time 5 http://127.0.0.1:9780/metrics')
print('Если метрики появились, обновите Grafana через 1–2 минуты.')
print('\nОткат параметра: восстановите compose.yaml из указанной резервной копии и пересоздайте router-exporter.')
