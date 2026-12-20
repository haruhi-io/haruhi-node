#!/usr/bin/env bash
# WireGuard link from the frontier box (home) to the edge VPS. Run as root.
#
#   sudo ./setup-wireguard.sh                        # step 1: make this box's key, print its public key
#   sudo ./setup-wireguard.sh EDGE_IP EDGE_PUBKEY    # step 3: write the tunnel, start it
#
# The home box always dials out, so no port is opened on your router. Only
# the tunnel subnet goes through it (AllowedIPs = the edge's /32); your normal
# internet traffic is untouched.
set -euo pipefail

WG_IF=haruhi
WG_IP=${WG_IP:-10.8.0.2}
EDGE_WG_IP=${EDGE_WG_IP:-10.8.0.1}
WG_PORT=${WG_PORT:-51820}

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
command -v wg >/dev/null || { apt-get update && apt-get install -y wireguard-tools; }

umask 077
mkdir -p /etc/wireguard
[ -f /etc/wireguard/$WG_IF.key ] || wg genkey > /etc/wireguard/$WG_IF.key
PUB=$(wg pubkey < /etc/wireguard/$WG_IF.key)

if [ $# -lt 2 ]; then
  echo "This box's WireGuard public key:"
  echo "  $PUB"
  echo "Next, on the VPS:  sudo ./setup.sh <domain> $PUB"
  exit 0
fi

EDGE_IP=$1
EDGE_PUB=$2
cat > /etc/wireguard/$WG_IF.conf <<EOF
[Interface]
Address = $WG_IP/24
PrivateKey = $(cat /etc/wireguard/$WG_IF.key)

[Peer]
# edge VPS
PublicKey = $EDGE_PUB
Endpoint = $EDGE_IP:$WG_PORT
AllowedIPs = $EDGE_WG_IP/32
PersistentKeepalive = 25
EOF

systemctl enable wg-quick@$WG_IF >/dev/null
systemctl restart wg-quick@$WG_IF

# Docker publishes the home Caddy on $WG_IP only, so it must start after the
# tunnel exists (otherwise: "cannot assign requested address" after a reboot).
mkdir -p /etc/systemd/system/docker.service.d
cat > /etc/systemd/system/docker.service.d/haruhi-wireguard.conf <<EOF
[Unit]
After=wg-quick@$WG_IF.service
Wants=wg-quick@$WG_IF.service
EOF
systemctl daemon-reload

if ping -c 3 -W 2 "$EDGE_WG_IP" >/dev/null; then
  echo "Tunnel up: $WG_IP <-> $EDGE_WG_IP"
else
  echo "Tunnel configured, but the edge ($EDGE_WG_IP) doesn't answer yet."
  echo "Check that the VPS was set up with this box's key: $PUB"
fi
