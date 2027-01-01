"""HTTP endpoints that stand in for the retired fitbit.com scale API.

The scale talks plain HTTP to ``www.fitbit.com`` on port 80. A relay (the Aria
Reborn Wi-Fi Bridge or Redirect Proxy app) receives it and passes it on to
Home Assistant on a secret path; see relay.py for who is let in.

The old public routes, ``/scale/upload``, ``/scale/register`` and
``/scale/validate``, are still registered so that every method on them answers
404, and so that an outdated relay can be noticed and reported.
"""

from __future__ import annotations

from http import HTTPStatus
import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, require_admin
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .hub import AriaHub, format_scale_mac
from .protocol import ProtocolError, parse_upload_request
from .relay import (
    DATA_RELAY,
    ISSUE_PROXY_OUTDATED,
    RELAY_PREFIX,
    RelayGuard,
    async_report_refused_legacy,
    source_kind,
)

_LOGGER = logging.getLogger(__name__)

# OPTIONS is answered by Home Assistant's CORS handling.
METHODS = ("get", "post", "delete", "put", "patch", "head")


def _loaded_hub(hass: HomeAssistant) -> AriaHub | None:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


def _not_found() -> web.Response:
    # The same answer as for a path Home Assistant doesn't serve at all.
    return web.Response(status=HTTPStatus.NOT_FOUND, text="404: Not Found")


async def handle_upload(hass: HomeAssistant, request: web.Request) -> web.Response:
    """Receive weigh-ins and settings requests from the scale."""
    if (hub := _loaded_hub(hass)) is None:
        # The scale keeps unsent measurements and retries later.
        return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

    try:
        upload = parse_upload_request(await request.read())
    except ProtocolError as err:
        _LOGGER.warning("Rejected upload from %s: %s", request.remote, err)
        return web.Response(status=HTTPStatus.BAD_REQUEST)

    if upload.crc_valid is False:
        _LOGGER.warning(
            "Upload from scale %s has a bad checksum; using it anyway",
            upload.mac,
        )
    _LOGGER.debug("Upload from %s: %s", request.remote, upload)

    body = hub.async_handle_upload(upload)
    return web.Response(body=body, content_type="application/octet-stream")


async def handle_register(hass: HomeAssistant, request: web.Request) -> web.Response:
    """Accept the scale's registration after it joins a Wi-Fi network."""
    serial = request.query.get("serialNumber", "")
    _LOGGER.info(
        "Aria %s registered on network %r",
        serial,
        request.query.get("ssid"),
    )
    hub = _loaded_hub(hass)
    if hub is not None and len(serial) == 12:
        try:
            bytes.fromhex(serial)
        except ValueError:
            pass
        else:
            hub.async_ensure_scale(format_scale_mac(serial))
    return web.Response(text="")


async def handle_validate(hass: HomeAssistant, request: web.Request) -> web.Response:
    """Confirm the scale's token; anything is accepted."""
    return web.Response(text="T")


HANDLERS = {
    ("POST", "upload"): handle_upload,
    ("GET", "register"): handle_register,
    ("GET", "validate"): handle_validate,
}


class _AllMethodsView(HomeAssistantView):
    """Answers every HTTP method, so nothing gets a 405 instead of a 404."""

    requires_auth = False

    async def _handle(self, request: web.Request, **kwargs: str) -> web.Response:
        raise NotImplementedError

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        for method in METHODS:
            setattr(cls, method, cls._handle)


class AriaRelayView(_AllMethodsView):
    """The scale's requests, as passed on by a relay that knows the key."""

    url = RELAY_PREFIX + "/{key}/scale/{endpoint}"
    name = "api:aria_reborn:relay"

    async def _handle(
        self, request: web.Request, key: str = "", endpoint: str = ""
    ) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        guard: RelayGuard | None = hass.data.get(DATA_RELAY)
        handler = HANDLERS.get((request.method, endpoint))
        if guard is None or handler is None or not guard.key_matches(key):
            # Never log the path: it may hold the key, or a guess at it.
            _LOGGER.debug(
                "Refused a relay request from %s: unknown key or endpoint", request.remote
            )
            return _not_found()
        kind = source_kind(request, guard.extra_sources)
        if kind not in ("local", "supervisor", "trusted"):
            _LOGGER.warning(
                "Refused a scale request with the relay key from %s (%s). If you didn't "
                "expect this, the key may have leaked: remove and re-add the Aria Reborn "
                "integration to make a new one",
                request.remote,
                {
                    "cloud": "through Home Assistant Cloud",
                    "proxied": "through a proxy or tunnel",
                }.get(kind, "not from this machine"),
            )
            return _not_found()
        if kind == "supervisor":
            # The Redirect Proxy app is up to date.
            ir.async_delete_issue(hass, DOMAIN, ISSUE_PROXY_OUTDATED)
        return await handler(hass, request)


class _LegacyView(_AllMethodsView):
    """A route older versions served publicly. Always 404 now."""

    async def _handle(self, request: web.Request, **kwargs: str) -> web.Response:
        async_report_refused_legacy(request.app["hass"], request)
        return _not_found()


class AriaLegacyUploadView(_LegacyView):
    """Was the upload route."""

    url = "/scale/upload"
    name = "api:aria_reborn:upload"


class AriaLegacyRegisterView(_LegacyView):
    """Was the register route."""

    url = "/scale/register"
    name = "api:aria_reborn:register"


class AriaLegacyValidateView(_LegacyView):
    """Was the validate route."""

    url = "/scale/validate"
    name = "api:aria_reborn:validate"


class AriaRelayKeyView(HomeAssistantView):
    """The relay path, for the Redirect Proxy app (through the Supervisor)."""

    url = "/api/aria_reborn/relay_key"
    name = "api:aria_reborn:relay_key"
    requires_auth = True

    @require_admin
    async def get(self, request: web.Request) -> web.Response:
        """Return the relay path. Administrators and the Supervisor only."""
        hass: HomeAssistant = request.app["hass"]
        guard: RelayGuard | None = hass.data.get(DATA_RELAY)
        if guard is None:
            return self.json_message("Aria Reborn is not set up", HTTPStatus.NOT_FOUND)
        return self.json({"path": guard.path})


VIEWS = (
    AriaRelayView,
    AriaLegacyUploadView,
    AriaLegacyRegisterView,
    AriaLegacyValidateView,
    AriaRelayKeyView,
)
