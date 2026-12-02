#!/bin/sh
# Container entrypoint. Usage: entrypoint.sh [web|worker|all-in-one]  (or set ROLE)
#   web         run migrations, then serve the API + UI on $PORT (default 7860)
#   worker      run the Celery extraction worker
#   all-in-one  local Redis + worker + web in one container (e.g. Hugging Face Spaces)
set -eu

PORT="${PORT:-7860}"
role="${1:-${ROLE:-web}}"

# For a SQLite DATABASE_URL, create the database's directory and fail clearly if it is not
# writable (otherwise Alembic dies with an opaque "unable to open database file").
ensure_sqlite_dir() {
  url="${DATABASE_URL:-sqlite+aiosqlite:///./docutask.db}"
  case "$url" in
    sqlite*:///*) ;;
    *) return 0 ;;
  esac
  path="${url#*:///}"
  path="${path%%[?]*}"
  case "$path" in
    "" | ":memory:") return 0 ;;
  esac
  dir="$(dirname "$path")"
  if ! mkdir -p "$dir" 2>/dev/null; then
    echo "entrypoint: cannot create SQLite directory '$dir' (from DATABASE_URL)" >&2
    exit 1
  fi
  if [ ! -w "$dir" ]; then
    echo "entrypoint: SQLite directory '$dir' is not writable by uid $(id -u); mount a writable volume there or change DATABASE_URL" >&2
    exit 1
  fi
}

migrate() {
  ensure_sqlite_dir
  alembic upgrade head
}

# DEMO_MODE: run Celery beat inside the (single) worker so old demo uploads are purged hourly.
beat_args=""
case "$(printf '%s' "${DEMO_MODE:-false}" | tr '[:upper:]' '[:lower:]')" in
  true | 1 | yes | on) beat_args="--beat --schedule /tmp/celerybeat-schedule" ;;
esac

case "$role" in
  web)
    migrate
    exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
    ;;
  worker)
    ensure_sqlite_dir
    # shellcheck disable=SC2086  # beat_args is intentionally word-split
    exec celery -A app.jobs.celery_app worker --loglevel=info --concurrency="${WORKER_CONCURRENCY:-2}" $beat_args
    ;;
  all-in-one)
    redis-server --daemonize yes --dir /tmp --save "" --appendonly no
    export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
    migrate
    # shellcheck disable=SC2086
    celery -A app.jobs.celery_app worker --loglevel=info --concurrency="${WORKER_CONCURRENCY:-1}" $beat_args &
    exec uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
    ;;
  *)
    exec "$@"
    ;;
esac
