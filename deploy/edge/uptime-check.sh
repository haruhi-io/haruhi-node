#!/usr/bin/env bash
# Outside uptime check, on the edge VPS every minute
# (haruhi-uptime.timer). Fetches the public https://$DOMAIN/health through
# Cloudflare, the edge and the tunnel, as a visitor would, and pushes an
# alert to ntfy after FAILS failures in a row, and once on recovery. This is
# the check that still fires when the home box or the home line is down.
#
# Settings in /etc/haruhi-uptime.conf (root only, mode 600):
#   NTFY_TOPIC=...            required: the same topic as the home box
#   DOMAIN=gateway.haruhi.io  optional
#   FAILS=3                   optional
set -uo pipefail

CONF="${UPTIME_CONF:-/etc/haruhi-uptime.conf}"
# shellcheck disable=SC1090
[ -f "$CONF" ] && . "$CONF"
DOMAIN="${DOMAIN:-gateway.haruhi.io}"
FAILS="${FAILS:-3}"
NTFY_SERVER="${NTFY_SERVER:-https://ntfy.sh}"
STATE="${UPTIME_STATE:-/var/lib/haruhi-uptime}"
mkdir -p "$STATE"

notify() {
  [ -n "${NTFY_TOPIC:-}" ] || { echo "[notify] $1: $2"; return 0; }
  curl -fsS -m 15 -o /dev/null -H "Title: $1" -H "Priority: $3" -H "Tags: haruhi" \
    -d "$2" "$NTFY_SERVER/$NTFY_TOPIC"
}

body=$(curl -fsS -m 20 "https://$DOMAIN/health" 2>&1)
if [ $? -eq 0 ] && printf '%s' "$body" | grep -q '"status":"ok"'; then
  if [ -f "$STATE/alerted" ]; then
    notify "gateway back up" "https://$DOMAIN/health answers again" low && rm -f "$STATE/alerted"
  fi
  echo 0 > "$STATE/fails"
  exit 0
fi

n=$(( $(cat "$STATE/fails" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$STATE/fails"
reason=$(printf '%s' "$body" | head -c 160)
if [ "$n" -ge "$FAILS" ] && [ ! -f "$STATE/alerted" ]; then
  notify "gateway DOWN" "https://$DOMAIN/health failed $n times in a row: $reason" urgent && touch "$STATE/alerted"
fi
exit 1
