#!/usr/bin/env sh
# Push one alert to ntfy: notify.sh "title" "message" [priority]
# NTFY_TOPIC comes from the environment or from .env next to this script. The
# topic name is the only secret: anyone who knows it can read the alerts, so
# make it long and random. Without a topic this prints and does nothing else.
# Messages say what failed, never keys, addresses or the home IP.
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
topic="${NTFY_TOPIC:-$(sed -n 's/^NTFY_TOPIC=//p' "$HERE/.env" 2>/dev/null | tail -1)}"
server="${NTFY_SERVER:-$(sed -n 's/^NTFY_SERVER=//p' "$HERE/.env" 2>/dev/null | tail -1)}"
server="${server:-https://ntfy.sh}"
title="$1"; message="$2"; priority="${3:-default}"
echo "[notify] $title: $message"
[ -n "$topic" ] || exit 0
curl -fsS -m 15 -o /dev/null \
  -H "Title: $title" -H "Priority: $priority" -H "Tags: haruhi" \
  -d "$message" "$server/$topic"
