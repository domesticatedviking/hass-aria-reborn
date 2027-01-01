"""Who may send the scale's requests to Home Assistant.

The scale speaks plain HTTP and can't authenticate, so Home Assistant can't
check it directly. Instead, only the relay in front of it is trusted: the Aria
Reborn Wi-Fi Bridge app (or the Redirect Proxy app). The integration makes a
random key and gives it to the relay; the scale's requests are served only on
``/api/aria_reborn/relay/<key>/scale/...``, and the public ``/scale/*`` routes
always answer 404.

A request on the relay path is served only if all of these hold:

* the key matches (compared in constant time);
* it carries no header a reverse proxy, tunnel or CDN adds (X-Forwarded-For,
  Forwarded, CF-Connecting-IP, X-Real-IP, Via, ...), and it didn't come
  through Home Assistant Cloud. This holds even when use_x_forwarded_for
  and trusted_proxies are set, because the check uses the headers and the
  socket's real peer, not the client address Home Assistant works out;
* the connection comes from this machine (loopback, or one of its own
  addresses), from the Supervisor's app network, where the Redirect Proxy
  app runs, or from an address the user added under Configure > Other reverse
  proxies (for installs without the apps).

A relay on the LAN side, a port forward on the router, Home Assistant Cloud, a
Cloudflare or Tailscale tunnel or an NGINX reverse proxy can't get past these
without the key, and the key never leaves this machine: it is kept in
Home Assistant's storage and the bridge's /data, is sent to the bridge over
127.0.0.1, is readable only by administrators and the Supervisor, and is never
logged.
"""

from __future__ import annotations

from datetime import timedelta
import hmac
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
import logging
import re
import secrets
from typing import Any

from aiohttp import web
from hass_nabucasa import remote
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .bridge_client import BridgeClient, BridgeUnavailable
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

RELAY_PREFIX = "/api/aria_reborn/relay"
STORAGE_KEY = f"{DOMAIN}.relay"
STORAGE_VERSION = 1
DATA_RELAY = f"{DOMAIN}_relay"

# Sent by reverse proxies, tunnels and CDNs. Neither relay sends any of them.
FORWARDING_HEADERS = (
    "Forwarded",
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Forwarded-Server",
    "X-Original-Forwarded-For",
    "X-Real-IP",
    "X-Client-IP",
    "X-Cluster-Client-IP",
    "True-Client-IP",
    "Fastly-Client-IP",
    "Via",
    "CDN-Loop",
    "CF-Connecting-IP",
    "CF-Connecting-IPv6",
    "CF-Ray",
    "CF-Visitor",
    "CF-Worker",
    "Tailscale-User-Login",
)

# The Supervisor's network for apps (hassio). The Redirect Proxy app runs here.
SUPERVISOR_NETWORKS = (ip_network("172.30.32.0/23"), ip_network("fd0c:ac1e:2100::/48"))

# Loggers that write request paths: aiohttp's access log, and Home Assistant's
# "Serving <path>" debug message. Both are quiet unless turned up.
REDACTED_LOGGERS = ("aiohttp.access", "homeassistant.helpers.http")

# How often the key is offered to the bridge, which may be restarted, updated
# or reinstalled at any time.
PUSH_INTERVAL = timedelta(minutes=2)

ISSUE_BRIDGE_OUTDATED = "bridge_outdated"
ISSUE_PROXY_OUTDATED = "proxy_outdated"
ISSUE_FIREWALL = "bridge_firewall"


def _address(value: Any) -> IPv4Address | IPv6Address | None:
    try:
        addr = ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def peer_addresses(
    request: web.Request,
) -> tuple[IPv4Address | IPv6Address | None, IPv4Address | IPv6Address | None]:
    """The socket's real peer and local address, ignoring X-Forwarded-For."""
    transport = request.transport
    if transport is None:
        return None, None
    peer = transport.get_extra_info("peername")
    local = transport.get_extra_info("sockname")
    return (
        _address(peer[0]) if peer else None,
        _address(local[0]) if local else None,
    )


def forwarding_headers(request: web.Request) -> list[str]:
    """Names of proxy or tunnel headers on the request."""
    return [name for name in FORWARDING_HEADERS if name in request.headers]


def parse_networks(value: Any) -> list[IPv4Network | IPv6Network]:
    """Addresses or networks, as a list or separated by commas, spaces or lines."""
    items = value if isinstance(value, list) else re.split(r"[\s,]+", str(value or ""))
    return [ip_network(item.strip(), strict=False) for item in items if item and item.strip()]


def source_kind(request: web.Request, extra: tuple[IPv4Network | IPv6Network, ...] = ()) -> str:
    """Where a request came from: local, supervisor, trusted, cloud, proxied or other."""
    if remote.is_cloud_request.get():
        return "cloud"
    if forwarding_headers(request):
        return "proxied"
    peer, local = peer_addresses(request)
    if peer is None:
        return "other"
    if peer.is_loopback or (local is not None and peer == local):
        return "local"
    if any(peer in net for net in SUPERVISOR_NETWORKS):
        return "supervisor"
    if any(peer in net for net in extra):
        return "trusted"
    return "other"


class _RedactKey(logging.Filter):
    """Keep the key out of aiohttp's access log, if someone turns it on."""

    def __init__(self, guard: RelayGuard) -> None:
        super().__init__()
        self.guard = guard

    def filter(self, record: logging.LogRecord) -> bool:
        key = self.guard.key
        if key and key in str(record.msg):
            record.msg = str(record.msg).replace(key, "<relay key>")
        if key and record.args:
            record.args = tuple(
                str(a).replace(key, "<relay key>") if key in str(a) else a
                for a in (record.args if isinstance(record.args, tuple) else (record.args,))
            )
        return True


class RelayGuard:
    """The relay key, kept for as long as the integration is installed."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize."""
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.key = ""
        # Other relays' addresses the user chose to allow (Configure > Other
        # reverse proxies). They still need the key.
        self.extra_sources: tuple[IPv4Network | IPv6Network, ...] = ()

    async def async_load(self) -> None:
        """Load the key, making one the first time."""
        data = await self._store.async_load() or {}
        key = data.get("key")
        if not isinstance(key, str) or len(key) < 32:
            key = secrets.token_hex(24)
            await self._store.async_save({"key": key})
            _LOGGER.info("Made a new relay key for the Aria scale's bridge")
        self.key = key

    async def async_remove(self) -> None:
        """Delete the key with the integration."""
        await self._store.async_remove()

    @property
    def path(self) -> str:
        """Where the relay sends the scale's requests (followed by /scale/...)."""
        return f"{RELAY_PREFIX}/{self.key}"

    def key_matches(self, key: str) -> bool:
        """Constant-time comparison."""
        return bool(self.key) and hmac.compare_digest(key.encode(), self.key.encode())


async def async_get_guard(hass: HomeAssistant) -> RelayGuard:
    """The guard, shared by all config entries and kept across reloads."""
    guard: RelayGuard | None = hass.data.get(DATA_RELAY)
    if guard is None:
        guard = RelayGuard(hass)
        await guard.async_load()
        hass.data[DATA_RELAY] = guard
        redact = _RedactKey(guard)
        for name in REDACTED_LOGGERS:
            logger = logging.getLogger(name)
            for old in [f for f in logger.filters if isinstance(f, _RedactKey)]:
                logger.removeFilter(old)
            logger.addFilter(redact)
    return guard


def _who(request: web.Request) -> tuple[str | None, str]:
    return request.remote, source_kind(request)


@callback
def async_report_refused_legacy(hass: HomeAssistant, request: web.Request) -> None:
    """A /scale/* request was refused. Say what to update if it was our own relay."""
    kind = source_kind(request)
    if kind == "local":
        issue = ISSUE_BRIDGE_OUTDATED
    elif kind == "supervisor":
        issue = ISSUE_PROXY_OUTDATED
    else:
        _LOGGER.debug(
            "Refused %s %s from %s (%s)", request.method, request.path, request.remote, kind
        )
        return
    _LOGGER.warning(
        "Refused a scale request on the old %s route from %s. Update the Aria Reborn "
        "%s app so it uses the relay key",
        request.path,
        request.remote,
        "Wi-Fi Bridge" if issue == ISSUE_BRIDGE_OUTDATED else "Redirect Proxy",
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=issue,
    )


class KeyPusher:
    """Gives the relay key to the Wi-Fi Bridge app over 127.0.0.1."""

    def __init__(self, hass: HomeAssistant, guard: RelayGuard) -> None:
        """Initialize."""
        self.hass = hass
        self.guard = guard
        self.client = BridgeClient(hass)
        self.delivered = False

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Push now and every few minutes. Returns the function that stops it."""
        self.hass.async_create_background_task(self.async_push(), f"{DOMAIN} relay key")
        return async_track_time_interval(self.hass, self._async_tick, PUSH_INTERVAL)

    async def _async_tick(self, _now: Any) -> None:
        await self.async_push()

    async def async_push(self) -> None:
        """Send the key; note an outdated bridge or a firewall problem."""
        try:
            reply = await self.client.set_relay(self.guard.path)
        except BridgeUnavailable as err:
            if err.status == 404:
                # A bridge from before 0.4.0: it can't use the key, so the scale's
                # uploads are refused until it is updated.
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_BRIDGE_OUTDATED,
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_BRIDGE_OUTDATED,
                )
            else:
                # Not installed or not running (Option B users have no bridge).
                _LOGGER.debug("Aria Reborn Wi-Fi Bridge not reachable: %s", err)
            return
        if not self.delivered:
            _LOGGER.debug("Relay key delivered to the Aria Reborn Wi-Fi Bridge")
        self.delivered = True
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_BRIDGE_OUTDATED)
        firewall = reply.get("firewall") or {}
        if firewall.get("error"):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_FIREWALL,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_FIREWALL,
                translation_placeholders={"error": str(firewall["error"])},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_FIREWALL)
