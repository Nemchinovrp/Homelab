#!/bin/sh
set -eu
cd "$(dirname "$0")"
command -v python3 >/dev/null 2>&1 || { echo 'Установите Python 3.'; exit 1; }
docker compose version >/dev/null 2>&1 || { echo 'Нужен Docker с Compose v2.'; exit 1; }
docker info >/dev/null 2>&1 || { echo 'Запустите Docker Desktop / Docker Engine и повторите.'; exit 1; }
python3 configure.py
docker compose config -q
docker compose up -d --build
printf '\nGrafana: http://localhost:3000 (или IP этого компьютера:3000 в локальной сети).\n'
printf 'Логин admin. Первый запуск занимает время; графики скоростей появятся через 1–2 минуты.\n'
