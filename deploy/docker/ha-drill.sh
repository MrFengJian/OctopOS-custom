#!/usr/bin/env bash
# Assertion-based control-plane HA drill against deploy/docker/docker-compose.cluster.yml.
#
#   bash deploy/docker/ha-drill.sh up       # start PG + octop-a + octop-b
#   bash deploy/docker/ha-drill.sh ws       # cross-replica notifications WS fanout
#   bash deploy/docker/ha-drill.sh drain    # drain/resume one replica via admin API
#   bash deploy/docker/ha-drill.sh kill-a   # hard-kill octop-a; assert survivor ready,
#                                           # DB-clock lease takeover, restart both
#   bash deploy/docker/ha-drill.sh kill-b   # same for octop-b
#   bash deploy/docker/ha-drill.sh backup   # HA guard + offline PG backup/restore
#   bash deploy/docker/ha-drill.sh check    # show container + probe status
#   bash deploy/docker/ha-drill.sh drill    # run ws, drain, kill-a, kill-b, backup
#   bash deploy/docker/ha-drill.sh down     # stop and remove the stack
#
# Bare invocation runs ``drill``. Requires docker compose v2, curl and python3 on
# the host. OCTOP_DEFAULT_PASSWORD (>=8 chars, letters + digits) is required by
# docker-compose.cluster.yml.
#
# Note: the lab compose file gives each replica its own local OCTOP_HOME volume
# (no Feishu dedup / connector-cli / local workspace sharing). Use a shared or
# movable workspace backend when validating file visibility after failover.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
COMPOSE_FILE="$ROOT/deploy/docker/docker-compose.cluster.yml"
COMPOSE=(docker compose -f "$COMPOSE_FILE")
PORT_A=8088
PORT_B=8089
READY_TIMEOUT=90
ADMIN_USER="${OCTOP_ADMIN_USERNAME:-admin}"
LEASE_JOB="ha-drill:lease:$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/octop-ha-drill.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

log() { printf '[ha-drill] %s\n' "$*"; }
fail() { printf '[ha-drill] FAILED: %s\n' "$*" >&2; exit 1; }

compose() { "${COMPOSE[@]}" "$@"; }

container_id() { compose ps -q "$1"; }

psql_at() {
  compose exec -T postgres psql \
    -U "${OCTOP_PG_USER:-octop}" -d "${OCTOP_PG_DB:-octop}" -Atc "$1"
}

wait_ready() {
  local port="$1" label="$2" waited=0
  while (( waited < READY_TIMEOUT )); do
    if curl -fsS "http://127.0.0.1:${port}/api/health/ready" >/dev/null 2>&1; then
      log "${label} ready on :${port} after ${waited}s"
      return 0
    fi
    sleep 2
    waited=$((waited + 2))
  done
  log "${label} NOT ready on :${port} within ${READY_TIMEOUT}s"
  return 1
}

login_token() {
  local port="$1"
  python3 - "$port" "$ADMIN_USER" "${OCTOP_DEFAULT_PASSWORD:?set OCTOP_DEFAULT_PASSWORD}" <<'PY'
import json, sys, urllib.request
port, user, password = sys.argv[1:4]
body = json.dumps({"username": user, "password": password}).encode()
req = urllib.request.Request(
    f"http://127.0.0.1:{port}/api/auth/login",
    data=body,
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(req, timeout=15) as resp:
    payload = json.load(resp)
token = payload.get("access_token")
if not token:
    raise SystemExit(f"login did not return access_token: {payload}")
print(token)
PY
}

api_status() {
  local port="$1" method="$2" path="$3" token="$4" body="${5:-}"
  if [[ -n "$body" ]]; then
    curl -sS -o "$WORK/api-body" -w '%{http_code}' -X "$method" \
      "http://127.0.0.1:${port}${path}" \
      -H "Authorization: Bearer ${token}" -H 'Content-Type: application/json' \
      -d "$body"
  else
    curl -sS -o "$WORK/api-body" -w '%{http_code}' -X "$method" \
      "http://127.0.0.1:${port}${path}" -H "Authorization: Bearer ${token}"
  fi
}

cmd_up() {
  log "starting stack (PG + octop-a + octop-b)"
  compose up -d
  wait_ready "$PORT_A" octop-a
  wait_ready "$PORT_B" octop-b
  log "both replicas ready"
}

poll_ready() {
  local port="$1" duration="$2" deadline=$((SECONDS + $2)) ok=0 bad=0
  while (( SECONDS < deadline )); do
    if curl -fsS --max-time 2 "http://127.0.0.1:${port}/api/health/ready" >/dev/null 2>&1; then
      ok=$((ok + 1))
    else
      bad=$((bad + 1))
    fi
    sleep 0.5
  done
  printf '%s %s\n' "$ok" "$bad"
}

write_lease_helpers() {
  cat > "$WORK/lease_hold.py" <<'PY'
import sys, time
from octop.config import load_config
from octop.infra.db.factory import open_database
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.utils.env_file import apply_env_file, env_file_path
from octop.infra.utils.paths import PathLayout

job, owner, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
paths = PathLayout.from_env()
apply_env_file(env_file_path(paths.root))
config = load_config(paths.config)
db = open_database(config, paths)
try:
    repo = HaStateRepo(db)
    if not repo.claim_job(job, owner, lease_seconds=2):
        raise SystemExit("holder could not claim lease")
    print("CLAIMED", flush=True)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(0.3)
        if not repo.renew_job(job, owner, lease_seconds=2):
            raise SystemExit("holder lost lease")
finally:
    db.close()
PY
  cat > "$WORK/lease_take.py" <<'PY'
import sys, time
from octop.config import load_config
from octop.infra.db.factory import open_database
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.utils.env_file import apply_env_file, env_file_path
from octop.infra.utils.paths import PathLayout

job, owner, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
paths = PathLayout.from_env()
apply_env_file(env_file_path(paths.root))
config = load_config(paths.config)
db = open_database(config, paths)
try:
    repo = HaStateRepo(db)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if repo.claim_job(job, owner, lease_seconds=30):
            print("TAKEOVER_OK", flush=True)
            repo.release_job(job, owner)
            raise SystemExit(0)
        time.sleep(0.25)
    raise SystemExit("takeover timed out waiting for lease expiry")
finally:
    db.close()
PY
}

cmd_kill() {
  local svc="$1" survivor_port="$2" survivor="$3"
  local victim_port
  if [[ "$svc" == "octop-a" ]]; then victim_port="$PORT_A"; else victim_port="$PORT_B"; fi
  write_lease_helpers
  psql_at "DELETE FROM job_claims WHERE job_key = '${LEASE_JOB}'" >/dev/null
  local victim_id survivor_id survivor_restarts
  victim_id="$(container_id "$svc")"
  survivor_id="$(container_id "$survivor")"
  [[ -n "$victim_id" && -n "$survivor_id" ]] || fail "containers are not running"
  survivor_restarts="$(docker inspect -f '{{.RestartCount}}' "$survivor_id")"

  log "claiming ${LEASE_JOB} on ${svc} (2s lease, renewed every 0.3s)"
  compose exec -T "$svc" python - "$LEASE_JOB" "drill-victim-$svc" 60 \
    < "$WORK/lease_hold.py" > "$WORK/holder.out" 2>&1 &
  local holder_bg=$!
  local waited=0
  while ! grep -q '^CLAIMED$' "$WORK/holder.out" 2>/dev/null; do
    if (( waited >= 30 )); then
      cat "$WORK/holder.out" >&2 || true
      kill "$holder_bg" 2>/dev/null || true
      fail "holder did not claim lease in ${svc}"
    fi
    sleep 0.5
    waited=$((waited + 1))
  done

  log "polling ${survivor} readiness while hard-killing ${svc}"
  poll_ready "$survivor_port" 12 > "$WORK/poll.out" &
  local poll_bg=$!
  sleep 1
  docker update --restart=no "$victim_id" >/dev/null
  docker kill "$victim_id" >/dev/null
  wait_ready "$survivor_port" "$survivor"

  local takeover_out
  if ! takeover_out="$(compose exec -T "$survivor" python - "$LEASE_JOB" "drill-survivor-$survivor" 20 \
      < "$WORK/lease_take.py" 2>&1)"; then
    fail "lease takeover failed on ${survivor}: ${takeover_out}"
  fi
  grep -q '^TAKEOVER_OK$' <<<"$takeover_out" || fail "lease takeover did not confirm: ${takeover_out}"
  log "DB-clock lease takeover succeeded on ${survivor}"

  wait "$poll_bg" || true
  read -r polls polls_bad < "$WORK/poll.out"
  if (( polls == 0 || polls_bad != 0 )); then
    fail "${survivor} readiness interrupted during failover (ok=${polls}, failed=${polls_bad})"
  fi
  local restarts_after
  restarts_after="$(docker inspect -f '{{.RestartCount}}' "$survivor_id")"
  [[ "$restarts_after" == "$survivor_restarts" ]] || fail "${survivor} restarted unexpectedly"
  log "${survivor} stayed ready during failover (${polls} probes, 0 failures)"

  wait "$holder_bg" 2>/dev/null || true

  log "restarting ${svc}"
  compose up -d "$svc"
  docker update --restart=unless-stopped "$(container_id "$svc")" >/dev/null 2>&1 || true
  wait_ready "$victim_port" "$svc"
}

cmd_ws() {
  local token
  token="$(login_token "$PORT_A")"
  cat > "$WORK/ws_client.py" <<'PY'
import asyncio, json, sys
import websockets

port, token = sys.argv[1], sys.argv[2]

async def main() -> None:
    url = f"ws://127.0.0.1:{port}/api/notifications/ws?token={token}"
    async with websockets.connect(url, open_timeout=10) as ws:
        print("CONNECTED", flush=True)
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=20)
            frame = json.loads(raw)
            if frame.get("type") == "notification.read_all":
                print("FRAME_OK", flush=True)
                return

asyncio.run(main())
PY
  log "connecting notifications WS to octop-b and triggering push on octop-a"
  compose exec -T octop-b python - 8088 "$token" < "$WORK/ws_client.py" > "$WORK/ws.out" 2>&1 &
  local ws_bg=$!
  local waited=0
  while ! grep -q '^CONNECTED$' "$WORK/ws.out" 2>/dev/null; do
    if (( waited >= 20 )); then
      cat "$WORK/ws.out" >&2 || true
      kill "$ws_bg" 2>/dev/null || true
      fail "WS client did not connect"
    fi
    sleep 0.5
    waited=$((waited + 1))
  done
  local code
  code="$(api_status "$PORT_A" POST /api/notifications/read-all "$token")"
  [[ "$code" == "200" ]] || { cat "$WORK/api-body" >&2 || true; fail "notification push HTTP ${code}"; }
  waited=0
  while kill -0 "$ws_bg" 2>/dev/null; do
    if (( waited >= 30 )); then
      kill "$ws_bg" 2>/dev/null || true
      cat "$WORK/ws.out" >&2 || true
      fail "cross-replica WS frame not received"
    fi
    sleep 0.5
    waited=$((waited + 1))
  done
  wait "$ws_bg" 2>/dev/null || true
  grep -q '^FRAME_OK$' "$WORK/ws.out" || { cat "$WORK/ws.out" >&2 || true; fail "WS frame missing"; }
  log "cross-replica WS broadcast delivered (A -> B)"
}

cmd_drain() {
  local token
  token="$(login_token "$PORT_A")"
  local code
  code="$(api_status "$PORT_A" POST /api/admin/maintenance "$token" '{"enabled":true,"reason":"ha drill"}')"
  [[ "$code" == "200" ]] || { cat "$WORK/api-body" >&2 || true; fail "drain HTTP ${code}"; }
  local ready_code
  ready_code="$(curl -sS -o "$WORK/ready-body" -w '%{http_code}' "http://127.0.0.1:${PORT_A}/api/health/ready")"
  [[ "$ready_code" == "503" ]] || { cat "$WORK/ready-body" >&2 || true; fail "drained /ready returned ${ready_code}, expected 503"; }
  grep -q '"reason":"draining"' "$WORK/ready-body" || fail "drained /ready missing draining reason"
  code="$(api_status "$PORT_A" POST /api/admin/maintenance "$token" '{"enabled":false,"reason":"ha drill done"}')"
  [[ "$code" == "200" ]] || fail "resume HTTP ${code}"
  wait_ready "$PORT_A" octop-a
  log "drain/resume asserted on octop-a"
}

cmd_backup() {
  local token code
  token="$(login_token "$PORT_A")"
  log "asserting HA live-backup guards"
  code="$(api_status "$PORT_A" POST /api/admin/backup/create "$token" '{}')"
  [[ "$code" == "409" ]] || { cat "$WORK/api-body" >&2 || true; fail "HA backup create without remote returned ${code}, expected 409"; }
  grep -q 'HA_CAPABILITY_UNSUPPORTED' "$WORK/api-body" || fail "HA backup create error code missing"
  code="$(api_status "$PORT_A" POST "/api/admin/backup/files/x.tar.gz/restore" "$token")"
  [[ "$code" == "409" ]] || { cat "$WORK/api-body" >&2 || true; fail "HA live restore returned ${code}, expected 409"; }

  log "creating offline PostgreSQL backup inside octop-b"
  compose exec -T octop-b octop backup create --home /data/.octop -o /data/.octop/ha-drill-backup.tar.gz
  compose exec -T octop-b python - <<'PY'
import tarfile
with tarfile.open("/data/.octop/ha-drill-backup.tar.gz", "r:gz") as tf:
    names = set(tf.getnames())
assert "manifest.json" in names, names
assert "db/octop.dump" in names, names
PY
  local backup_container
  backup_container="$(container_id octop-b)"
  docker cp "${backup_container}:/data/.octop/ha-drill-backup.tar.gz" "$WORK/backup.tar.gz"

  log "stopping all replicas and running offline restore against PostgreSQL"
  compose stop octop-a octop-b
  psql_at "DELETE FROM instance_presence" >/dev/null
  compose run --rm --no-deps -v "$WORK:/restore:ro" octop-b \
    octop backup restore --home /data/.octop --yes /restore/backup.tar.gz
  psql_at "DELETE FROM instance_presence" >/dev/null
  compose up -d octop-a octop-b
  wait_ready "$PORT_A" octop-a
  wait_ready "$PORT_B" octop-b
  token="$(login_token "$PORT_A")"
  code="$(api_status "$PORT_A" GET /api/auth/me "$token")"
  [[ "$code" == "200" ]] || { cat "$WORK/api-body" >&2 || true; fail "login/read after restore returned ${code}"; }
  log "offline PG backup/restore asserted"
}

cmd_check() {
  compose ps
  for port_label in "${PORT_A}:octop-a" "${PORT_B}:octop-b"; do
    port="${port_label%%:*}"
    label="${port_label##*:}"
    if out="$(curl -fsS -w ' HTTP%{http_code}' "http://127.0.0.1:${port}/api/health/ready" 2>&1)"; then
      log "${label} /api/health/ready -> ${out}"
    else
      log "${label} /api/health/ready -> DOWN (${out})"
    fi
    if out="$(curl -fsS -w ' HTTP%{http_code}' "http://127.0.0.1:${port}/api/health/live" 2>&1)"; then
      log "${label} /api/health/live -> ${out}"
    fi
  done
}

cmd_drill() {
  cmd_up
  cmd_ws
  cmd_drain
  cmd_kill octop-a "$PORT_B" octop-b
  cmd_kill octop-b "$PORT_A" octop-a
  cmd_backup
  log "HA drill passed"
}

cmd_down() {
  log "stopping stack"
  compose down
}

case "${1:-drill}" in
  up) cmd_up ;;
  ws) cmd_ws ;;
  drain) cmd_drain ;;
  backup) cmd_backup ;;
  kill-a) cmd_kill octop-a "$PORT_B" octop-b ;;
  kill-b) cmd_kill octop-b "$PORT_A" octop-a ;;
  check) cmd_check ;;
  drill) cmd_drill ;;
  down) cmd_down ;;
  *)
    echo "usage: $0 {up|ws|drain|kill-a|kill-b|backup|check|drill|down}" >&2
    exit 2
    ;;
esac
