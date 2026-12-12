#!/usr/bin/with-contenv bashio
bashio::log.info "Starting Aria Bridge"
exec python3 -u /app/bridge.py
