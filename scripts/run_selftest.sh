#!/usr/bin/env bash
# 在 Postgres 容器内执行事务回滚式分区挂接自检（结束 ROLLBACK，不污染演示数据）。
set -euo pipefail
cd "$(dirname "$0")/.."

docker compose up -d --build
docker compose exec -T db sh -c 'until pg_isready -U qc -d qc >/dev/null 2>&1; do sleep 1; done'
docker compose exec -T db psql -U qc -d qc -v ON_ERROR_STOP=1 -f /selftest/selftest.sql
