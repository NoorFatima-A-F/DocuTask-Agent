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

# Optional: replicate the SQLite database with Litestream (LITESTREAM_REPLICA_URL, e.g.
# s3://bucket/litestream/docutask.db or file:///backup/docutask). Free persistence for hosts whose
# disk is wiped on restart (e.g. HF Spaces without paid storage). Only for web / all-in-one, which
# own the database file. The parent restores the latest replica, migrates, switches the file to WAL
# (required by Litestream), then runs this script again as a child under `litestream replicate`.
if [ -n "${LITESTREAM_REPLICA_URL:-}" ] && [ -z "${_DOCUTASK_UNDER_LITESTREAM:-}" ]; then
  case "$role" in
    web | all-in-one) ;;
    *) echo "entrypoint: LITESTREAM_REPLICA_URL is only supported for ROLE=web or all-in-one" >&2; exit 1 ;;
  esac
  url="${DATABASE_URL:-}"
  case "$url" in
    sqlite*:///*) ;;
    *) echo "entrypoint: LITESTREAM_REPLICA_URL needs a SQLite DATABASE_URL" >&2; exit 1 ;;
  esac
  ensure_sqlite_dir
  db="${url#*:///}"
  db="${db%%[?]*}"
  config=/tmp/litestream.yml
  {
    echo "dbs:"
    echo "  - path: $db"
    echo "    replica:"
    echo "      url: $LITESTREAM_REPLICA_URL"
    # S3-compatible providers (B2, R2, MinIO): same endpoint/region settings as document storage.
    if [ -n "${S3_ENDPOINT_URL:-}" ]; then echo "      endpoint: $S3_ENDPOINT_URL"; fi
    if [ -n "${S3_REGION:-}" ]; then echo "      region: $S3_REGION"; fi
  } >"$config"
  litestream restore -config "$config" -if-db-not-exists -if-replica-exists "$db"
  alembic upgrade head
  python -c "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute('PRAGMA journal_mode=WAL')" "$db"
  export _DOCUTASK_UNDER_LITESTREAM=1
  exec litestream replicate -config "$config" -exec "/usr/local/bin/entrypoint.sh $role"
fi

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
