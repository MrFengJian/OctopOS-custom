#!/usr/bin/env bash
# Control-plane HA drill against deploy/docker/docker-compose.cluster.yml.
#
#   bash deploy/docker/ha-drill.sh up       # start PG + octop-a + octop-b
#   bash deploy/docker/ha-drill.sh kill-a   # hard-kill octop-a, wait for octop-b ready
#   bash deploy/docker/ha-drill.sh kill-b   # hard-kill octop-b, wait for octop-a ready
#   bash deploy/docker/ha-drill.sh check    # show container + probe status
#   bash deploy/docker/ha-drill.sh down     # stop and remove the stack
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

log() { printf '[ha-drill] %s\n' "$*"; }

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

cmd_up() {
  log "starting stack (PG + octop-a + octop-b)"
  "${COMPOSE[@]}" up -d --build
  wait_ready "$PORT_A" octop-a
  wait_ready "$PORT_B" octop-b
  log "both replicas ready; run 'kill-a' or 'kill-b' to exercise failover"
}

cmd_kill() {
  local svc="$1" survivor_port="$2" survivor="$3"
  log "hard-killing ${svc}; expecting ${survivor} to stay ready and take over leases"
  if docker inspect -f '{{.State.Running}}' "${svc}" >/dev/null 2>&1; then
    docker kill "${svc}" >/dev/null
  else
    "${COMPOSE[@]}" kill -s SIGKILL "${svc}"
  fi
  wait_ready "$survivor_port" "$survivor"
  log "restarting ${svc} after drill"
  "${COMPOSE[@]}" up -d "$svc"
  wait_ready "$(if [[ "$svc" == "octop-a" ]]; then echo "$PORT_A"; else echo "$PORT_B"; fi)" "$svc"
}

cmd_check() {
  "${COMPOSE[@]}" ps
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

cmd_down() {
  log "stopping stack"
  "${COMPOSE[@]}" down
}

case "${1:-}" in
  up) cmd_up ;;
  kill-a) cmd_kill octop-a "$PORT_B" octop-b ;;
  kill-b) cmd_kill octop-b "$PORT_A" octop-a ;;
  check) cmd_check ;;
  down) cmd_down ;;
  *)
    echo "usage: $0 {up|kill-a|kill-b|check|down}" >&2
    exit 2
    ;;
esac
