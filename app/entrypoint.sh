#!/bin/sh
# 等待 Postgres 就绪后启动 gunicorn。
set -e

until python -c "import os, psycopg2; psycopg2.connect(os.environ['DATABASE_URL']).close()" 2>/dev/null; do
  echo "waiting for postgres..."
  sleep 1
done

exec gunicorn --bind 0.0.0.0:8000 --workers "${GUNICORN_WORKERS:-2}" --timeout 60 wsgi:app
