#!/usr/bin/env bash
# Stop this box's stack cleanly before turning the machine off, so the second
# node carries on from the same block:
#
#   ./stop.sh && sudo poweroff
#
# A plain stop closes the public door (Caddy) before the chain node. A block
# sealed in between is one no other node ever sees: the second node seals its
# own at that height, the two chains carry the same work, and neither gives way
# until one of them gets a job (seen 2026-12-26). So: no new jobs, wait for the
# running ones, wait for a fresh block that the second node also holds, stop
# the chain node right then, and only then everything else.
#
# The second node is the first URL in SEED_PEERS. The stack starts again at
# boot, or with `docker compose up -d`.
set -euo pipefail
cd "$(dirname "$0")"

setting() { sed -n "s/^$1=//p" .env | tail -1; }
peer=$(setting SEED_PEERS | cut -d, -f1)
wg_ip=$(setting WG_IP)
own="http://${wg_ip:-10.8.0.2}:8088"
[ -n "$peer" ] || { echo "SEED_PEERS is empty: no second node would carry on. Nothing stopped." >&2; exit 1; }

field() { python3 -c 'import json,sys; d=json.load(sys.stdin)
for k in sys.argv[1].split("."): d=d[k]
print(d)' "$1" 2>/dev/null || true; }
tip() { curl -sf -m 4 "$1/health" | field bestblockhash; }

[ "$(curl -sf -m 4 "$peer/health" | field sealing)" = True ] \
  || { echo "The second node ($peer) doesn't answer or doesn't seal. Nothing stopped." >&2; exit 1; }

undo() { echo "Not stopped: $1. Starting the job generator again." >&2; docker compose start jobgen >/dev/null 2>&1 || true; exit 1; }
docker compose stop jobgen >/dev/null 2>&1 || true
echo "waiting for running jobs and a block both nodes hold (up to 5 minutes)..."
first=$(tip "$own/chain")
[ -n "$first" ] || undo "this box's own chain doesn't answer"
for _ in $(seq 1 150); do
  sleep 2
  now=$(tip "$own/chain")
  # A new tip: the next block is most of a minute away.
  if [ -n "$now" ] && [ "$now" != "$first" ]; then
    jobs=$(curl -sf -m 4 "$own/health" | field pull.pull_jobs_outstanding)
    for _ in $(seq 1 15); do
      [ "$(tip "$peer")" = "$now" ] && break
      sleep 1
    done
    if [ "$jobs" = 0 ] && [ "$(tip "$own/chain")" = "$now" ] && [ "$(tip "$peer")" = "$now" ]; then
      docker compose stop chain >/dev/null 2>&1
      docker compose stop >/dev/null 2>&1
      echo "Stopped. The second node carries on from block $now."
      exit 0
    fi
    first=$now
  fi
done
undo "no quiet moment with both nodes on one block"
