#!/usr/bin/with-contenv bashio
# Render the nginx config with the configured Home Assistant URL and run it.
set -e

HA_URL="$(bashio::config 'home_assistant_url')"
HA_URL="${HA_URL%/}"
bashio::log.info "Forwarding the scale's /scale/ requests to ${HA_URL}"

sed "s|__HA_URL__|${HA_URL}|g" /etc/aria-proxy/nginx.conf.template > /tmp/nginx.conf
exec nginx -c /tmp/nginx.conf -g 'daemon off;'
