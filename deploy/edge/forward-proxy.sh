#!/usr/bin/env bash
# Forward proxy on the edge VPS, for our own nodes' outgoing calls: other
# operators then see the VPS's IP, not the home line's. Run as root on the
# VPS, after setup.sh.
#
#   sudo ./forward-proxy.sh TUNNEL_IP [TUNNEL_IP...]   # the machines that may use it
#
# tinyproxy listens on the tunnel address only and serves only those machines.
# Its user can't open connections to private, tailnet, loopback or link-local
# addresses (a firewall rule, so a public name that resolves to one is refused
# too). On the nodes: EDGE_PROXY=http://<edge tunnel IP>:8888 in .env. With the
# proxy down their outside calls fail; they never go out directly.
set -euo pipefail

[ $# -ge 1 ] || { echo "usage: forward-proxy.sh TUNNEL_IP [TUNNEL_IP...]"; exit 1; }
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
WG_IF=haruhi
EDGE_WG_IP=${EDGE_WG_IP:-10.8.0.1}
PORT=${PROXY_PORT:-8888}

ip -4 addr show dev $WG_IF | grep -qF "inet $EDGE_WG_IP/" \
  || { echo "$EDGE_WG_IP is not this machine's $WG_IF address; set EDGE_WG_IP" >&2; exit 1; }

# Everything in place before the package starts the service.
mkdir -p /etc/systemd/system/tinyproxy.service.d /etc/tinyproxy
cat > /etc/systemd/system/tinyproxy.service.d/haruhi.conf <<UNIT
[Unit]
After=wg-quick@$WG_IF.service
Requires=wg-quick@$WG_IF.service

[Service]
ExecStartPre=+/usr/local/sbin/haruhi-proxy-firewall
Restart=on-failure
RestartSec=10
UNIT

cat > /usr/local/sbin/haruhi-proxy-firewall <<'FW'
#!/bin/sh
# Written by deploy/edge/forward-proxy.sh: where the tinyproxy user may connect.
set -eu
for ipt in iptables ip6tables; do
  $ipt -w -N HARUHI-PROXY 2>/dev/null || $ipt -w -F HARUHI-PROXY
  $ipt -w -A HARUHI-PROXY -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
  if [ $ipt = iptables ]; then
    nets="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/3"
  else
    nets="::1/128 ::ffff:0:0/96 fc00::/7 fe80::/10 ff00::/8"
  fi
  # Name lookups, to whichever resolver this machine uses (its address can change
  # after boot, and is often a loopback or tailnet one). Proxied requests are TCP,
  # so UDP opens nothing to the proxy's clients.
  $ipt -w -A HARUHI-PROXY -p udp --dport 53 -j RETURN
  for net in $nets; do $ipt -w -A HARUHI-PROXY -d "$net" -j REJECT; done
  # This machine's own addresses, its public one included.
  $ipt -w -A HARUHI-PROXY -m addrtype --dst-type LOCAL -j REJECT
  $ipt -w -C OUTPUT -m owner --uid-owner tinyproxy -j HARUHI-PROXY 2>/dev/null \
    || $ipt -w -I OUTPUT 1 -m owner --uid-owner tinyproxy -j HARUHI-PROXY
done
FW
chmod 755 /usr/local/sbin/haruhi-proxy-firewall

{
  cat <<CONF
# Written by deploy/edge/forward-proxy.sh; edit that, not this.
User tinyproxy
Group tinyproxy
Port $PORT
Listen $EDGE_WG_IP
Timeout 120
MaxClients 60
StartServers 4
MinSpareServers 2
MaxSpareServers 8
LogLevel Warning
Syslog On
PidFile "/run/tinyproxy/tinyproxy.pid"
# Nothing in the request says it came through a proxy.
DisableViaHeader Yes
ConnectPort 443
ConnectPort 8443
CONF
  for ip in "$@"; do echo "Allow $ip"; done
} > /etc/tinyproxy/tinyproxy.conf

export DEBIAN_FRONTEND=noninteractive
command -v tinyproxy >/dev/null || {
  apt-get update -q
  apt-get install -y -q -o Dpkg::Options::=--force-confold tinyproxy
}
for ip in "$@"; do
  ufw allow in on $WG_IF from "$ip" to "$EDGE_WG_IP" port "$PORT" proto tcp >/dev/null
done
systemctl daemon-reload
systemctl enable tinyproxy >/dev/null 2>&1
systemctl restart tinyproxy
sleep 1
systemctl is-active --quiet tinyproxy || { systemctl status tinyproxy --no-pager; exit 1; }
echo "forward proxy on $EDGE_WG_IP:$PORT for: $*"
