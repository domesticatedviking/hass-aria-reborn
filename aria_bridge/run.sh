#!/usr/bin/with-contenv bashio
bashio::log.info "Starting Aria Reborn Wi-Fi Bridge"
exec python3 -u /app/bridge.py
