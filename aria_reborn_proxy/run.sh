#!/usr/bin/with-contenv bashio
# Render the nginx config and run it.
#
# The scale's requests go to Home Assistant on the Aria Reborn integration's
# secret relay path, which this app reads from Home Assistant through the
# Supervisor (homeassistant_api). Until the integration offers one (before
# 0.4.0), the public /scale/ routes are used. The path is checked again every
# two minutes, and nginx reloaded if it changes.
set -e

HA_URL="$(bashio::config 'home_assistant_url')"
HA_URL="${HA_URL%/}"
TEMPLATE=/etc/aria-proxy/nginx.conf.template
CONF=/tmp/nginx.conf

fetch_relay() {
    curl -fsS -m 10 -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" \
        http://supervisor/core/api/aria_reborn/relay_key 2>/dev/null \
        | jq -r '.path // empty' 2>/dev/null \
        | grep -E '^/[A-Za-z0-9/_-]+$' || true
}

render() {
    sed -e "s|__HA_URL__|${HA_URL}|g" -e "s|__RELAY__|${1}|g" "${TEMPLATE}" > "${CONF}"
    if [ -n "${1}" ]; then
        bashio::log.info "Forwarding the scale's requests to ${HA_URL} on the relay path"
    else
        bashio::log.warning "The Aria Reborn integration hasn't given a relay path yet; forwarding the scale's requests to ${HA_URL}/scale/. Update the integration to 0.4.0 or later."
    fi
}

RELAY="$(fetch_relay)"
render "${RELAY}"
nginx -c "${CONF}" -g 'daemon off;' &
NGINX=$!
trap 'kill -TERM "${NGINX}" 2>/dev/null; wait "${NGINX}"; exit 0' TERM INT

while kill -0 "${NGINX}" 2>/dev/null; do
    sleep 120 &
    wait $! || true
    NEW="$(fetch_relay)"
    # Keep the current path if Home Assistant can't be asked right now.
    if [ -n "${NEW}" ] && [ "${NEW}" != "${RELAY}" ]; then
        RELAY="${NEW}"
        render "${RELAY}"
        nginx -c "${CONF}" -s reload
    fi
done
wait "${NGINX}"
