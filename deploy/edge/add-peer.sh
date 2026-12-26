#!/usr/bin/env bash
# Add another of your machines to the edge VPS's WireGuard tunnel, without
# touching the ones already on it. Run as root on the VPS.
#
#   sudo ./add-peer.sh PUBLIC_KEY TUNNEL_IP      # e.g. 10.8.0.3
#
# On that machine, first: WG_IP=<TUNNEL_IP> ./setup-wireguard.sh EDGE_IP EDGE_PUBKEY
# (deploy/home); it prints the public key. Safe to run twice.
set -euo pipefail

PUB=${1:?usage: add-peer.sh PUBLIC_KEY TUNNEL_IP}
IP=${2:?usage: add-peer.sh PUBLIC_KEY TUNNEL_IP}
WG_IF=haruhi
CONF=/etc/wireguard/$WG_IF.conf

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
[[ $PUB =~ ^[A-Za-z0-9+/]{43}=$ ]] || { echo "not a WireGuard public key: $PUB" >&2; exit 1; }
[[ $IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "not an IPv4 address: $IP" >&2; exit 1; }

# One address, one machine: WireGuard would silently move it to the new peer.
owner=$(wg show $WG_IF allowed-ips | awk -v ip="$IP/32" '{for (i = 2; i <= NF; i++) if ($i == ip) print $1}')
if [ -n "$owner" ] && [ "$owner" != "$PUB" ]; then
  echo "$IP already belongs to $owner" >&2
  exit 1
fi

wg set $WG_IF peer "$PUB" allowed-ips "$IP/32"
if ! grep -qF "$PUB" "$CONF"; then
  printf '\n[Peer]\nPublicKey = %s\nAllowedIPs = %s/32\n' "$PUB" "$IP" >> "$CONF"
fi
echo "peer added: $IP"
