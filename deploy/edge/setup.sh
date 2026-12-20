#!/usr/bin/env bash
# Edge VPS for a Haruhi network hosted at home. Run as root on Debian/Ubuntu.
#
#   sudo ./setup.sh DOMAIN HOME_PUBKEY
#
# Installs WireGuard + Caddy, firewall: SSH, 80, 443, 51820/udp only.
# Caddy gets the TLS certificate for DOMAIN and forwards everything down the
# tunnel to the home box, which enforces the public allowlist itself.
# Needs ~150 MB RAM. No Docker.
set -euo pipefail

DOMAIN=${1:?usage: setup.sh DOMAIN HOME_PUBKEY}
HOME_PUB=${2:?usage: setup.sh DOMAIN HOME_PUBKEY}
WG_IF=haruhi
EDGE_WG_IP=${EDGE_WG_IP:-10.8.0.1}
HOME_WG_IP=${HOME_WG_IP:-10.8.0.2}
WG_PORT=${WG_PORT:-51820}
HOME_PORT=${HOME_PORT:-8088}

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y wireguard-tools ufw curl gpg debian-keyring debian-archive-keyring apt-transport-https

if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update
  apt-get install -y caddy
fi

# --- WireGuard ---------------------------------------------------------
umask 077
mkdir -p /etc/wireguard
[ -f /etc/wireguard/$WG_IF.key ] || wg genkey > /etc/wireguard/$WG_IF.key
EDGE_PUB=$(wg pubkey < /etc/wireguard/$WG_IF.key)
cat > /etc/wireguard/$WG_IF.conf <<EOF
[Interface]
Address = $EDGE_WG_IP/24
ListenPort = $WG_PORT
PrivateKey = $(cat /etc/wireguard/$WG_IF.key)

[Peer]
# frontier box at home
PublicKey = $HOME_PUB
AllowedIPs = $HOME_WG_IP/32
EOF
umask 022
systemctl enable wg-quick@$WG_IF >/dev/null
systemctl restart wg-quick@$WG_IF

# --- Caddy -------------------------------------------------------------
# Ready for Cloudflare in front; see write-caddyfile.sh.
systemctl enable caddy >/dev/null
HOME_WG_IP=$HOME_WG_IP HOME_PORT=$HOME_PORT bash "$(dirname "$0")/write-caddyfile.sh" "$DOMAIN"

# --- Firewall ----------------------------------------------------------
SSH_PORT=${SSH_PORT:-$(ss -tlnpH 2>/dev/null | awk '/sshd/ {n=split($4,a,":"); print a[n]; exit}')}
SSH_PORT=${SSH_PORT:-22}
ufw default deny incoming
ufw default allow outgoing
ufw allow "$SSH_PORT"/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow "$WG_PORT"/udp
ufw --force enable

PUBLIC_IP=$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<NF;i++) if($i=="src") print $(i+1)}')
echo
echo "Edge ready. Firewall allows SSH ($SSH_PORT), 80, 443, $WG_PORT/udp."
echo "Point DNS: $DOMAIN  A  $PUBLIC_IP"
echo "Then, on the home box:"
echo "  sudo ./setup-wireguard.sh $PUBLIC_IP $EDGE_PUB"
