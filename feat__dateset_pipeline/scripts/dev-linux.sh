#!/usr/bin/env bash
# Local S4 demo environment on Linux: real PostgreSQL (conda, user-space) +
# FastAPI backend + Vite frontend, with synthetic demo batch for two seats.
#
# Usage: scripts/dev-linux.sh [start|stop|status|logs]   (default: start)
#
# Everything lives under var/dev-linux/ (gitignored) and survives across runs.
# Demo accounts: a/b (annotator), lead, admin; password s4demo-123456.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV="$ROOT/var/dev-linux"
PG_PREFIX="$DEV/pg"
PGDATA="$DEV/pgdata"
VENV="$DEV/venv"
RUN="$DEV/run"
LOGS="$DEV/logs"
PG_PORT="${S4_DEV_PG_PORT:-55434}"
API_PORT="${S4_DEV_API_PORT:-8004}"
WEB_PORT="${S4_DEV_WEB_PORT:-5174}"
# Bind the dev server to loopback by default; set S4_DEV_WEB_HOST=0.0.0.0 to
# expose it on the network (origin check follows automatically, override with
# S4_DEV_ALLOWED_ORIGIN, e.g. http://<your-host-ip>:5174).
WEB_HOST="${S4_DEV_WEB_HOST:-127.0.0.1}"
CONDA="${CONDA_EXE:-/home/meta/miniconda3/bin/conda}"
PYBASE="${S4_DEV_PY:-/home/meta/miniconda3/envs/py311/bin/python3.11}"
export PGHOST=127.0.0.1 PGPORT=$PG_PORT PGUSER=s4 PGDATABASE=s4_demo

mkdir -p "$RUN" "$LOGS" "$DEV/s4data"

alive() { [[ -f "$RUN/$1.pid" ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }
pg_alive() { [[ -x "$PG_PREFIX/bin/pg_ctl" ]] && "$PG_PREFIX/bin/pg_ctl" -D "$PGDATA" status >/dev/null 2>&1; }

start_pg() {
  if [[ ! -x "$PG_PREFIX/bin/initdb" ]]; then
    echo "[dev-linux] installing PostgreSQL via conda ..."
    "$CONDA" create -p "$PG_PREFIX" -y -c conda-forge postgresql >/dev/null
  fi
  if [[ ! -d "$PGDATA" ]]; then
    echo "[dev-linux] initdb ..."
    "$PG_PREFIX/bin/initdb" -D "$PGDATA" -U s4 --auth=trust -E UTF8 >/dev/null
  fi
  # The repo path is too deep for a unix socket (107-byte limit); use TCP only.
  grep -q '^unix_socket_directories' "$PGDATA/postgresql.conf" 2>/dev/null || \
    echo "unix_socket_directories = ''" >> "$PGDATA/postgresql.conf"
  if ! pg_alive; then
    # postgres daemonizes but inherits stdout; redirect so callers' pipes close.
    "$PG_PREFIX/bin/pg_ctl" -D "$PGDATA" -l "$LOGS/pg.log" \
      -o "-p $PG_PORT -c listen_addresses=127.0.0.1" -w start >> "$LOGS/pgctl.log" 2>&1
  fi
  if ! "$PG_PREFIX/bin/psql" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='s4_demo'" | grep -q 1; then
    "$PG_PREFIX/bin/psql" -d postgres -c "CREATE DATABASE s4_demo;" >/dev/null
  fi
}

start_venv() {
  if [[ ! -x "$VENV/bin/python" ]]; then
    echo "[dev-linux] creating python venv ..."
    "$PYBASE" -m venv "$VENV"
    "$VENV/bin/pip" install -q --upgrade pip
    (cd "$ROOT/backend" && "$VENV/bin/pip" install -q -e . httpx)
  fi
}

env_export() {
  export S4_DATABASE_URL="postgresql+asyncpg://s4:s4demo-pass@127.0.0.1:$PG_PORT/s4_demo"
  export S4_MIGRATION_DATABASE_URL="$S4_DATABASE_URL"
  export S4_DATA_DIR="$DEV/s4data"
  export S4_COOKIE_SECURE=false
  local origin_host="$WEB_HOST"
  if [[ "$WEB_HOST" == "0.0.0.0" ]]; then
    origin_host="$(hostname -I 2>/dev/null | awk '{print $1}')"
  fi
  export S4_ALLOWED_ORIGIN="${S4_DEV_ALLOWED_ORIGIN:-http://$origin_host:$WEB_PORT}"
  export S4_LEGACY_WRITES_ENABLED=true
  export S4_LOGIN_LIMIT=100
  # Local web (vite) proxies /api to the local API port; the maiya preview web
  # pane has no env and falls back to the preview backend pane port instead.
  export S4_API_PROXY="http://127.0.0.1:$API_PORT"
}

migrate() {
  (cd "$ROOT/backend" && env_export && "$VENV/bin/python" -m alembic upgrade head)
}

seed() { (cd "$ROOT" && env_export && "$VENV/bin/python" scripts/dev_seed_demo.py); }

start_api() {
  if ! alive api; then
    (cd "$ROOT/backend" && env_export && nohup "$VENV/bin/python" -m uvicorn openkb_s4.main:app \
      --host 127.0.0.1 --port "$API_PORT" > "$LOGS/api.log" 2>&1 & echo $! > "$RUN/api.pid")
  fi
}

start_worker() {
  if ! alive worker; then
    (cd "$ROOT/backend" && env_export && nohup "$VENV/bin/python" -m openkb_s4.worker \
      > "$LOGS/worker.log" 2>&1 & echo $! > "$RUN/worker.pid")
  fi
}

start_web() {
  if ! alive web; then
    if [[ ! -d "$ROOT/frontend/node_modules" ]]; then
      echo "[dev-linux] npm ci ..."
      (cd "$ROOT/frontend" && npm ci --no-audit --no-fund)
    fi
    (cd "$ROOT/frontend" && S4_API_PROXY="http://127.0.0.1:$API_PORT" nohup npm run dev -- --host "$WEB_HOST" > "$LOGS/web.log" 2>&1 \
      & echo $! > "$RUN/web.pid")
  fi
}

cmd_start() {
  start_pg; start_venv; env_export; migrate; seed; start_api; start_worker; start_web
  local show_host="$WEB_HOST"
  [[ "$WEB_HOST" == "0.0.0.0" ]] && show_host="$(hostname -I 2>/dev/null | awk '{print $1}')"
  echo "[dev-linux] ready:"
  echo "  frontend : http://$show_host:$WEB_PORT"
  echo "  api      : http://127.0.0.1:$API_PORT  (health: /api/s4/v1/health/ready)"
  echo "  database : postgresql://s4@127.0.0.1:$PG_PORT/s4_demo (trust auth)"
  echo "  accounts : a / b (annotator), lead, admin  password: s4demo-123456"
}

cmd_stop() {
  for name in api worker web; do
    if alive "$name"; then kill "$(cat "$RUN/$name.pid")" 2>/dev/null || true; rm -f "$RUN/$name.pid"; fi
  done
  # npm/uvicorn leave orphaned children behind when only the wrapper pid dies.
  pkill -f "uvicorn openkb_s4.main:app" 2>/dev/null || true
  pkill -f "node .*vite" 2>/dev/null || true
  if pg_alive; then "$PG_PREFIX/bin/pg_ctl" -D "$PGDATA" -m fast stop >/dev/null; fi
  rm -f "$RUN/pg.pid"
  echo "[dev-linux] stopped"
}

cmd_status() {
  local ok=1
  for name in api worker web; do
    if alive "$name"; then echo "  $name: running (pid $(cat "$RUN/$name.pid"))"; else echo "  $name: stopped"; ok=0; fi
  done
  if pg_alive; then echo "  pg: running on 127.0.0.1:$PG_PORT"; else echo "  pg: stopped"; ok=0; fi
  curl -s -m 3 "http://127.0.0.1:$API_PORT/api/s4/v1/health/ready" || true; echo
  [[ $ok -eq 1 ]]
}

cmd_backend() {
  # pg + api + worker only (no web): used while the platform preview owns 5174.
  start_pg; start_venv
  env_export
  export S4_ALLOWED_ORIGIN=""
  migrate; seed; start_api; start_worker
  echo "[dev-linux] backend ready on 127.0.0.1:$API_PORT (any origin allowed, demo only)"
}

cmd_logs() { tail -n 40 "$LOGS/${1:-api}.log"; }

case "${1:-start}" in
  start)  cmd_start ;;
  stop)   cmd_stop ;;
  status) cmd_status ;;
  backend) cmd_backend ;;
  logs)   cmd_logs "${2:-api}" ;;
  *) echo "usage: $0 [start|stop|status|backend|logs {api|worker|web|pg}]" >&2; exit 2 ;;
esac
