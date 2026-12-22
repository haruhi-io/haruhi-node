#!/usr/bin/env bash
# Home box health check, every 5 minutes from
# haruhi-health.timer. Alerts go through notify.sh (ntfy): once when a check
# starts failing, again every REPEAT_H hours while it fails, and once when it
# recovers. The edge VPS watches the public gateway from outside
# (deploy/edge/uptime-check.sh), which covers this box or the home line
# being down, when nothing here can send anything.
#
# Checks: disk, free memory, the WireGuard tunnel to the edge, every compose
# service running, gateway /health with a live miner and a fresh OFAC list, jobs landing on chain,
# clock synchronised, last backup recent. Needs no root.
#
# By hand: ./healthcheck.sh -v  (prints every check)
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
envval() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1 | sed 's/^["'\'']//; s/["'\'']$//'; }
num() { v="${!1:-$(envval "$1")}"; echo "${v:-$2}"; }  # environment, then .env, then default

DISK_PCT=$(num HEALTH_DISK_PCT 85)          # alert at or above this use of /
MEM_PCT=$(num HEALTH_MEM_PCT 5)             # alert below this share of RAM available
STALL_MIN=$(num HEALTH_STALL_MIN 20)        # no block with jobs this long
BACKUP_H=$(num HEALTH_BACKUP_H 26)          # last good backup older than this
REPEAT_H=$(num HEALTH_REPEAT_H 6)
EDGE_IP=$(num HEALTH_EDGE_IP "$(num EDGE_WG_IP 10.8.0.1)")  # the edge's WireGuard address
WG_IP=$(num WG_IP 10.8.0.2)
STATE="${HEALTH_STATE_DIR:-$HOME/.local/state/haruhi-health}"
BACKUPS="${BACKUP_LOCAL_DIR:-$HOME/haruhi-backups}"
VERBOSE=0; [ "${1:-}" = "-v" ] && VERBOSE=1
mkdir -p "$STATE"
now=$(date +%s)

declare -A failing=()
check() {  # check <name> <ok:0|1> <detail>
  if [ "$2" = 0 ]; then
    [ $VERBOSE = 1 ] && echo "ok    $1: $3"
  else
    failing[$1]="$3"
    [ $VERBOSE = 1 ] && echo "FAIL  $1: $3"
  fi
  return 0
}

# Disk
use=$(df --output=pcent / | tail -1 | tr -dc 0-9)
check disk $([ "$use" -lt "$DISK_PCT" ]; echo $?) "/ is ${use}% full"

# Memory
read -r total avail < <(awk '/MemTotal/{t=$2} /MemAvailable/{a=$2} END{print t, a}' /proc/meminfo)
mem=$((avail * 100 / total))
check memory $([ "$mem" -ge "$MEM_PCT" ]; echo $?) "${mem}% of RAM available"

# Tunnel: the edge answers over WireGuard (no root needed, unlike `wg show`)
if ping -c 3 -W 3 -q "$EDGE_IP" >/dev/null 2>&1; then
  check tunnel 0 "edge $EDGE_IP answers"
else
  check tunnel 1 "edge $EDGE_IP does not answer over WireGuard"
fi

# Services: everything compose would run (honours COMPOSE_PROFILES in .env)
expected=$(docker compose config --services 2>/dev/null | sort)
running=$(docker compose ps --status running --format '{{.Service}}' 2>/dev/null | sort)
down=$(comm -23 <(echo "$expected") <(echo "$running") | tr '\n' ' ')
restarting=$(docker compose ps --format '{{.Service}} {{.Status}}' 2>/dev/null | awk '/Restarting/{print $1}' | tr '\n' ' ')
if [ -z "$expected" ]; then
  check services 1 "docker compose is not answering"
else
  detail="${down:+not running: $down}${restarting:+restarting: $restarting}"
  check services $([ -z "$detail" ]; echo $?) "${detail:-all $(echo "$expected" | wc -l) running}"
fi

# Gateway, live miners, chain height
health=$(curl -fsS -m 15 "http://$WG_IP:8088/health" 2>/dev/null || true)
if [ -z "$health" ]; then
  check gateway 1 "gateway /health does not answer"
else
  read -r status miners height sdn_stale sdn_count < <(python3 -c '
import json, sys
h = json.loads(sys.argv[1])
s = h.get("sanctions") or {}
# The work height (blocks with jobs), not the height: blocks without jobs seal every
# minute (docs/BLOCKS-WITHOUT-JOBS.md), so the height moves even when no job lands.
work = h.get("chain_work_height")
print(h.get("status"), (h.get("pull") or {}).get("pull_miners_live", 0), h.get("chain_height", -1) if work is None else work,
      int(bool(s.get("stale"))), s.get("addresses", 0))
' "$health" 2>/dev/null || echo "bad 0 -1 1 0")
  check gateway $([ "$status" = ok ]; echo $?) "gateway status $status"
  check miners $([ "$miners" -ge 1 ]; echo $?) "$miners pull miners live"
  check sanctions "$sdn_stale" "OFAC list: $sdn_count addresses$([ "$sdn_stale" = 0 ] || echo ", not refreshed for over 3 days")"
  last_h=$(cat "$STATE/height" 2>/dev/null || echo "-1 $now")
  read -r prev_height since <<<"$last_h"
  if [ "$height" != "$prev_height" ]; then
    echo "$height $now" > "$STATE/height"; since=$now
  fi
  stalled=$(( (now - since) / 60 ))
  check chain $([ "$stalled" -lt "$STALL_MIN" ]; echo $?) "chain work height $height, no block with jobs for ${stalled} min"
fi

# Clock (miners' requests are refused beyond 120 s of skew)
synced=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo unknown)
check clock $([ "$synced" = yes ]; echo $?) "NTP synchronised: $synced"

# Backups
if [ -f "$BACKUPS/last-success" ]; then
  age_h=$(( (now - $(cat "$BACKUPS/last-success")) / 3600 ))
  check backup $([ "$age_h" -lt "$BACKUP_H" ]; echo $?) "last good backup ${age_h} h ago"
else
  check backup 1 "no successful backup recorded in $BACKUPS"
fi

# Alert on changes; repeat while failing.
for name in disk memory tunnel services gateway miners sanctions chain clock backup; do
  f="$STATE/$name.failing"
  if [ -n "${failing[$name]:-}" ]; then
    if [ ! -f "$f" ]; then
      "$HERE/notify.sh" "box: $name" "${failing[$name]}" high && echo "$now" > "$f"
    elif [ $((now - $(cat "$f"))) -ge $((REPEAT_H * 3600)) ]; then
      "$HERE/notify.sh" "box: $name (still)" "${failing[$name]}" high && echo "$now" > "$f"
    fi
  elif [ -f "$f" ]; then
    "$HERE/notify.sh" "box: $name recovered" "back to normal" low && rm -f "$f"
  fi
done
[ ${#failing[@]} -eq 0 ]
