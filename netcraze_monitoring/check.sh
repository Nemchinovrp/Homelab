#!/bin/sh
set -eu
cd "$(dirname "$0")"
docker compose config -q
docker compose run --rm --no-deps --entrypoint promtool prometheus check config /etc/prometheus/prometheus.yml
docker compose ps
printf '\nПоследние сообщения сборщика:\n'
docker compose logs --tail=20 router-exporter
printf '\nПроверка целей: http://localhost:9090/targets\n'
