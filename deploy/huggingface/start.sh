#!/usr/bin/env bash
# Starts PostgreSQL, the API and the website in one container (the Hugging Face Space image).
# PostgreSQL listens only on a Unix socket and the API only on 127.0.0.1: the website on port
# 7860 is the one way in. Data lives in the container, so it resets when the Space restarts.
set -euo pipefail

data="${APP_DATA_DIR:-$HOME/app-data}"
pgdata="$data/postgres"
pgbin="$(ls -d /usr/lib/postgresql/*/bin | sort -V | tail -1)"
mkdir -p "$data/storage"

if [ ! -f "$pgdata/PG_VERSION" ]; then
  "$pgbin/initdb" -D "$pgdata" -U ada -A trust --no-locale -E UTF8 > /dev/null
fi
"$pgbin/pg_ctl" -D "$pgdata" -l "$data/postgres.log" -w \
  -o "-c listen_addresses='' -c unix_socket_directories=/tmp" start > /dev/null
"$pgbin/createdb" -h /tmp -U ada ada 2> /dev/null || true

export DATABASE_URL="postgresql+psycopg://ada@/ada?host=/tmp"
export STORAGE_DIR="$data/storage"
export ENVIRONMENT=production
# Hugging Face sets SPACE_HOST (user-space.hf.space); locally the site is on localhost:7860.
if [ -n "${SPACE_HOST:-}" ]; then
  export ALLOWED_ORIGINS="${ALLOWED_ORIGINS:-https://$SPACE_HOST}"
else
  export ALLOWED_ORIGINS="${ALLOWED_ORIGINS:-http://localhost:7860}"
fi
# Every request reaches the API through the website, so all visitors share one address:
# raise the per-IP limits (per-account and per-user limits still apply).
export REGISTRATIONS_PER_IP_PER_HOUR="${REGISTRATIONS_PER_IP_PER_HOUR:-200}"
export LOGIN_ATTEMPTS_PER_IP_PER_MINUTE="${LOGIN_ATTEMPTS_PER_IP_PER_MINUTE:-200}"
export ENABLE_API_DOCS="${ENABLE_API_DOCS:-false}"
export LLM_MODEL="${LLM_MODEL:-gemini-3.5-flash-lite}"

cd /app/backend
alembic upgrade head
uvicorn app.asgi:app --host 127.0.0.1 --port 8000 --workers 1 --no-server-header \
  --timeout-graceful-shutdown 10 &
api=$!
for _ in $(seq 120); do
  python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2)" \
    2> /dev/null && break
  sleep 1
done

cd /app/frontend
PORT=7860 HOSTNAME=0.0.0.0 node server.js &
web=$!

stop() {
  kill "$web" "$api" 2> /dev/null || true
  "$pgbin/pg_ctl" -D "$pgdata" -m fast stop > /dev/null 2>&1 || true
}
trap 'stop; exit 0' INT TERM
# If either server exits, stop the rest so Hugging Face restarts the container.
wait -n "$api" "$web"
stop
exit 1
