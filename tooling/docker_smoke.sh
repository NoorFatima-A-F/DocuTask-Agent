#!/usr/bin/env bash
# Smoke-test the production image. Used by CI and locally:  tooling/docker_smoke.sh [image]
#
#   A  development mode with image defaults: migrations write the default SQLite path, UI is
#      served, tesseract is present, the process is not root.
#   B  production mode (image default) without JWT_SECRET: the container must refuse to start.
#   C  production mode, all-in-one, real JWT_SECRET, no Gemini key: boots, /healthz 200, and
#      /readyz 503 with LLM_NOT_CONFIGURED as the only reason (Redis runs in the container).
#   D  SQLite directory not writable: the entrypoint fails with a clear message.
#   E  Litestream (LITESTREAM_REPLICA_URL): a user registered in one container still exists in a
#      fresh container that restores from the same replica (here a file replica in a volume).
set -euo pipefail

IMAGE="${1:-docutask-agent:ci}"
NAMES=(smoke-a smoke-b smoke-c smoke-d smoke-e1 smoke-e2)
REPLICA_VOLUME=docutask-smoke-replica

cleanup() {
  docker rm -f "${NAMES[@]}" >/dev/null 2>&1 || true
  docker volume rm -f "$REPLICA_VOLUME" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

fail() {
  echo "SMOKE FAILED: $*" >&2
  for c in "${NAMES[@]}"; do
    docker inspect "$c" >/dev/null 2>&1 && { echo "== logs: $c" >&2; docker logs "$c" 2>&1 | tail -40 >&2; }
  done
  exit 1
}

wait_http() {  # wait_http URL -> 0 once the URL answers with any HTTP status
  for _ in $(seq 1 45); do
    curl -s -o /dev/null "$1" && return 0
    sleep 2
  done
  return 1
}

wait_exit() {  # wait_exit NAME -> prints the exit code once the container has stopped
  for _ in $(seq 1 45); do
    if [ "$(docker inspect -f '{{.State.Running}}' "$1")" = "false" ]; then
      docker inspect -f '{{.State.ExitCode}}' "$1"
      return 0
    fi
    sleep 2
  done
  return 1
}

echo "== A: development mode, default DATABASE_URL"
docker run -d --name smoke-a -p 7860:7860 -e ENVIRONMENT=development "$IMAGE" >/dev/null
wait_http http://127.0.0.1:7860/healthz || { docker logs smoke-a; fail "A: /healthz never answered"; }
curl -fsS http://127.0.0.1:7860/healthz
echo
curl -fsS http://127.0.0.1:7860/readyz
echo
curl -fsS http://127.0.0.1:7860/ | grep -q '<div id="root">' || fail "A: UI not served"
[ "$(docker exec smoke-a id -u)" != "0" ] || fail "A: running as root"
docker exec smoke-a tesseract --version | head -1
docker exec smoke-a test -s /app/storage/docutask.db || fail "A: default SQLite file was not created"
echo "A: ok (default SQLite file /app/storage/docutask.db written by uid $(docker exec smoke-a id -u))"

echo "== B: production mode without JWT_SECRET must refuse to start"
docker run -d --name smoke-b "$IMAGE" >/dev/null
code="$(wait_exit smoke-b)" || fail "B: container kept running without a JWT secret"
[ "$code" != "0" ] || fail "B: exited 0"
# Capture first: with pipefail, `docker logs | grep -q` fails when grep exits early and
# docker logs gets SIGPIPE on a long traceback, even though the message is there.
logs="$(docker logs smoke-b 2>&1)"
grep -q "JWT_SECRET is the built-in default" <<<"$logs" || fail "B: guard message missing"
echo "B: ok (exit code $code, JWT guard message present)"

echo "== C: production all-in-one, no Gemini key"
jwt="$(openssl rand -hex 32)"
docker run -d --name smoke-c -p 7861:7860 -e ROLE=all-in-one -e JWT_SECRET="$jwt" "$IMAGE" >/dev/null
unset jwt
wait_http http://127.0.0.1:7861/healthz || { docker logs smoke-c; fail "C: /healthz never answered"; }
[ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:7861/healthz)" = "200" ] || fail "C: /healthz not 200"
status="$(curl -s -o /tmp/readyz.json -w '%{http_code}' http://127.0.0.1:7861/readyz)"
cat /tmp/readyz.json
echo
[ "$status" = "503" ] || fail "C: /readyz returned $status, expected 503"
python3 - <<'EOF' || fail "C: unexpected readiness reasons"
import json
reasons = json.load(open("/tmp/readyz.json"))["reasons"]
assert len(reasons) == 1 and reasons[0].startswith("LLM_NOT_CONFIGURED"), reasons
EOF
echo "C: ok (/healthz 200, /readyz 503 LLM_NOT_CONFIGURED only)"

echo "== D: unwritable SQLite directory fails clearly"
docker run -d --name smoke-d -e ENVIRONMENT=development -e DATABASE_URL=sqlite+aiosqlite:////app/docutask.db "$IMAGE" >/dev/null
code="$(wait_exit smoke-d)" || fail "D: container kept running"
[ "$code" != "0" ] || fail "D: exited 0"
logs="$(docker logs smoke-d 2>&1)"
grep -q "is not writable by uid" <<<"$logs" || fail "D: message missing"
echo "D: ok (exit code $code, clear message)"

echo "== E: Litestream restore keeps data across containers"
docker volume create "$REPLICA_VOLUME" >/dev/null
docker run --rm --user 0 --entrypoint chown -v "$REPLICA_VOLUME:/replica" "$IMAGE" 10001:10001 /replica
e_env=(-e ENVIRONMENT=development -e LITESTREAM_REPLICA_URL=file:///replica/docutask -v "$REPLICA_VOLUME:/replica")
user='{"email":"smoke-e@docutask.dev","username":"smoke-e","password":"Smoke-E-Pass-123"}'
login='{"username_or_email":"smoke-e","password":"Smoke-E-Pass-123"}'

docker run -d --name smoke-e1 -p 7862:7860 "${e_env[@]}" "$IMAGE" >/dev/null
wait_http http://127.0.0.1:7862/healthz || fail "E: first container never answered"
pid1="$(docker exec smoke-e1 sh -c "tr '\\0' ' ' </proc/1/cmdline")"
case "$pid1" in litestream\ replicate*) ;; *) fail "E: PID 1 is '$pid1', not litestream replicate" ;; esac
code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d "$user" \
  http://127.0.0.1:7862/api/v1/auth/register)"
[ "$code" = "201" ] || fail "E: register returned $code"
sleep 3  # let Litestream ship the WAL (default sync interval is 1 s)
docker stop -t 20 smoke-e1 >/dev/null

docker run -d --name smoke-e2 -p 7863:7860 "${e_env[@]}" "$IMAGE" >/dev/null
wait_http http://127.0.0.1:7863/healthz || fail "E: second container never answered"
code="$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d "$login" \
  http://127.0.0.1:7863/api/v1/auth/login)"
[ "$code" = "200" ] || fail "E: login after restore returned $code (data was not restored)"
echo "E: ok (user registered in container 1 logs in on container 2 after restore)"

echo "All smoke checks passed."
