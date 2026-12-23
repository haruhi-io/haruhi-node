#!/usr/bin/env bash
# Write the edge Caddyfile, validate it and reload Caddy. Run as root.
#
#   sudo ./write-caddyfile.sh DOMAIN
#
# Ready for Cloudflare in front (proxied DNS record): requests from
# Cloudflare's published IP ranges are trusted, and the visitor's IP is taken
# from CF-Connecting-IP. Anything else is treated as a direct visitor, and a
# CF-Connecting-IP or X-Forwarded-For it sends is ignored. The edge then
# overwrites X-Forwarded-For with that one IP, so the home box's per-IP rate
# limits see the real visitor and can't be fooled by a spoofed header.
# Rerun now and then to pick up new Cloudflare ranges.
#
# Geo-block ("Answers so far": OFAC and New York): visitors in
# the places below get 451 for the whole domain (gateway, miners, chain),
# using the location Cloudflare attaches. Countries come from CF-IPCountry,
# which Cloudflare sends by default. Regions need Cloudflare's "Add visitor
# location headers" managed transform (Rules > Settings > Managed
# Transforms) for CF-Region-Code; without it only the countries are blocked.
# haruhi.io blocks the same places in its own server (haruhi.io repo,
# internal/server/geoblock.go), and so does deploy/caddy/geoblock.caddy for a
# gateway behind a tunnel: change all three together.
# Check what the edge sees with: curl https://DOMAIN/edge/geo
# IP location is approximate, and anyone determined can hide theirs; never
# tell blocked visitors how.
set -euo pipefail

# ISO 3166-1 codes: comprehensively sanctioned countries.
BLOCKED_COUNTRIES="IR KP CU SY"
# COUNTRY-REGION (ISO 3166-2): Crimea, Sevastopol, Donetsk, Luhansk
# (sanctions), and New York (state licensing, until decentralised).
BLOCKED_REGIONS="UA-43 UA-40 UA-14 UA-09 US-NY"
GEO_MSG="This Haruhi gateway is not available in your region."

DOMAIN=${1:?usage: write-caddyfile.sh DOMAIN}
HOME_WG_IP=${HOME_WG_IP:-10.8.0.2}
HOME_PORT=${HOME_PORT:-8088}
CF=/etc/caddy/cloudflare-ranges.txt

[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }

# Cloudflare's ranges; keep the last good copy if the download fails.
tmp=$(mktemp)
if curl -fsS --max-time 20 https://www.cloudflare.com/ips-v4 > "$tmp" \
   && echo >> "$tmp" && curl -fsS --max-time 20 https://www.cloudflare.com/ips-v6 >> "$tmp" \
   && [ "$(grep -cE '^[0-9a-f:.]+/[0-9]+$' "$tmp")" -ge 10 ]; then
  grep -E '^[0-9a-f:.]+/[0-9]+$' "$tmp" > "$CF"
elif [ ! -s "$CF" ]; then
  echo "could not download Cloudflare's IP ranges and have no saved copy" >&2
  exit 1
fi
rm -f "$tmp"
ranges=$(tr '\n' ' ' < "$CF")

# Caddy matchers for the geo-block: one for the countries, one per country
# with blocked regions.
geo_matchers="	@blocked_country header_regexp CF-IPCountry ^($(echo $BLOCKED_COUNTRIES | tr ' ' '|'))\$"
geo_handles="	handle @blocked_country {
		respond \"$GEO_MSG\" 451
	}"
for cc in $(for r in $BLOCKED_REGIONS; do echo "${r%%-*}"; done | sort -u); do
  codes=$(for r in $BLOCKED_REGIONS; do if [ "${r%%-*}" = "$cc" ]; then echo "${r#*-}"; fi; done | paste -sd'|')
  geo_matchers+="
	@blocked_region_$cc {
		header CF-IPCountry $cc
		header_regexp CF-Region-Code ^($codes)\$
	}"
  geo_handles+="
	handle @blocked_region_$cc {
		respond \"$GEO_MSG\" 451
	}"
done

[ -f /etc/caddy/Caddyfile ] && cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak
cat > /etc/caddy/Caddyfile <<EOF
# Haruhi edge: HTTPS for the public, everything forwarded to the home box.
# Written by deploy/edge/write-caddyfile.sh; edit that, not this.
{
	servers {
		# Cloudflare's ranges ($CF): only they may name the visitor's IP.
		trusted_proxies static $ranges
		client_ip_headers CF-Connecting-IP
	}
}

$DOMAIN {
	encode gzip
	request_body {
		max_size 2MB
	}
$geo_matchers
$geo_handles
	# What location the edge sees for you (to check the geo-block works).
	handle /edge/geo {
		respond "country={header.CF-IPCountry} region={header.CF-Region-Code}" 200
	}
	handle {
		reverse_proxy $HOME_WG_IP:$HOME_PORT {
			# One trustworthy visitor IP for the home box's per-IP rate limits.
			header_up X-Forwarded-For {client_ip}
			transport http {
				dial_timeout 5s
			}
		}
	}
	handle_errors {
		respond "Haruhi gateway is temporarily unreachable. Miners: keep running, you will reconnect on your own." 503
	}
}
EOF

if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1; then
  echo "new Caddyfile is invalid; restoring the previous one" >&2
  [ -f /etc/caddy/Caddyfile.bak ] && cp /etc/caddy/Caddyfile.bak /etc/caddy/Caddyfile
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
  exit 1
fi
systemctl reload caddy 2>/dev/null || systemctl restart caddy
echo "edge Caddyfile written for $DOMAIN ($(wc -l < "$CF") Cloudflare ranges trusted)"
