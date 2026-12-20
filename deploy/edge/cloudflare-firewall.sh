#!/usr/bin/env bash
# Let only Cloudflare reach the edge's web ports. Run as root, after the DNS
# record is proxied (orange cloud) and write-caddyfile.sh has saved the ranges.
#
#   sudo ./cloudflare-firewall.sh          # 80/443 from Cloudflare only
#   sudo ./cloudflare-firewall.sh --open   # undo: 80/443 from anywhere again
#
# Otherwise anyone who knows the VPS's IP can skip Cloudflare and flood it
# directly. SSH and the WireGuard port are left as they are. Rerun after
# write-caddyfile.sh refreshes the ranges. Let's Encrypt renewals keep working:
# its validation request reaches port 80 through Cloudflare.
set -euo pipefail

CF=/etc/caddy/cloudflare-ranges.txt
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

if [ "${1:-}" = "--open" ]; then
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  echo "ports 80/443 open to anyone again (Cloudflare rules left in place, harmless)"
  exit 0
fi

[ -s "$CF" ] || { echo "no $CF; run write-caddyfile.sh first" >&2; exit 1; }

# Allow Cloudflare first, then close the general rules, so there is no gap.
n=0
while read -r range; do
  [ -n "$range" ] || continue
  ufw allow proto tcp from "$range" to any port 80,443 comment cloudflare >/dev/null
  n=$((n + 1))
done < "$CF"
ufw delete allow 80/tcp >/dev/null 2>&1 || true
ufw delete allow 443/tcp >/dev/null 2>&1 || true
echo "ports 80/443 now accept only Cloudflare ($n ranges)"
