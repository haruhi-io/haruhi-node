#!/usr/bin/env bash
# Let a second machine of yours take over the public gateway while the main one
# is down. Run as root on the edge VPS, after add-peer.sh, from this folder.
#
#   sudo HOME_WG_IP=10.8.0.2 ./setup-failover.sh DOMAIN STANDBY_WG_IP
#
# The standby runs deploy/node with EDGE_BIND_IP set to its tunnel address.
# It also gets a private way to the main machine through this VPS,
# http://<edge tunnel address>:8089, which stays the main machine whoever
# serves the public name: put http://...:8089/chain in its SEED_PEERS and
# http://...:8089 in its OTHER_GATEWAYS, or after a takeover the public name
# leads it back to itself and it can't see the main machine's blocks.
#
# START_PINNED=1 starts with traffic held on the main machine (delete
# /var/lib/haruhi-edge/pin to let it switch). See failover.py for the rule.
set -euo pipefail

DOMAIN=${1:?usage: setup-failover.sh DOMAIN STANDBY_WG_IP}
STANDBY=${2:?usage: setup-failover.sh DOMAIN STANDBY_WG_IP}
HOME_WG_IP=${HOME_WG_IP:-10.8.0.2}
EDGE_WG_IP=${EDGE_WG_IP:-10.8.0.1}
HOME_PORT=${HOME_PORT:-8088}
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

install -d -m 755 /var/lib/haruhi-edge
[ "${START_PINNED:-0}" = 1 ] && echo main > /var/lib/haruhi-edge/pin

faucet=$(sed -n 's/^FAUCET_WG_IP=//p' /etc/haruhi-edge.conf 2>/dev/null | tail -1)
# Read by write-caddyfile.sh too, so rerunning that keeps the standby.
cat > /etc/haruhi-edge.conf <<CONF
HOME_WG_IP=$HOME_WG_IP
HOME_PORT=$HOME_PORT
STANDBY_WG_IP=$STANDBY
FAUCET_WG_IP=$faucet
CONF

install -m 755 failover.py /usr/local/sbin/haruhi-failover
cat > /etc/systemd/system/haruhi-failover.service <<UNIT
[Unit]
Description=Haruhi: which machine serves the public gateway
After=wg-quick@haruhi.service network-online.target
Wants=network-online.target

[Service]
Environment=MAIN_URL=http://$HOME_WG_IP:$HOME_PORT STANDBY_URL=http://$STANDBY:$HOME_PORT
# NTFY_TOPIC, for a push when traffic moves (the uptime check's file).
EnvironmentFile=-/etc/haruhi-uptime.conf
ExecStart=/usr/bin/python3 /usr/local/sbin/haruhi-failover
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

bash ./write-caddyfile.sh "$DOMAIN"
ufw allow in on haruhi from "$STANDBY" to "$EDGE_WG_IP" port 8089 proto tcp >/dev/null
systemctl daemon-reload
systemctl enable haruhi-failover >/dev/null 2>&1
systemctl restart haruhi-failover
sleep 2
systemctl is-active --quiet haruhi-failover || { systemctl status haruhi-failover --no-pager; exit 1; }
echo "failover watching $HOME_WG_IP (main) and $STANDBY (standby)"
