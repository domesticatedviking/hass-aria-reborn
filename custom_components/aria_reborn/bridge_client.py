"""Client for the Aria Reborn Wi-Fi Bridge add-on's local API."""

from __future__ import annotations

from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import BRIDGE_URL

PAIRING_BUSY_STATES = ("searching", "joining", "sending")
PAIRING_FINISHED_STATES = ("done", "error", "cancelled")


class BridgeUnavailable(Exception):
    """The Aria Reborn Wi-Fi Bridge add-on is not installed, not running, or said no."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Keep the HTTP status, if the bridge answered at all."""
        super().__init__(message)
        self.status = status


class BridgeClient:
    """Talks to the Aria Reborn Wi-Fi Bridge add-on."""

    def __init__(self, hass: HomeAssistant, url: str = BRIDGE_URL) -> None:
        """Initialize the client."""
        self._session = async_get_clientsession(hass)
        self._url = url.rstrip("/")

    async def _request(
        self, method: str, path: str, timeout: float = 10, **kwargs: Any
    ) -> dict[str, Any]:
        try:
            async with self._session.request(
                method, self._url + path, timeout=aiohttp.ClientTimeout(total=timeout), **kwargs
            ) as resp:
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise BridgeUnavailable(
                        data.get("error", f"HTTP {resp.status}"), status=resp.status
                    )
                return data
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise BridgeUnavailable(str(err) or err.__class__.__name__) from err

    async def status(self) -> dict[str, Any]:
        """Return the bridge's network and pairing status."""
        return await self._request("GET", "/status")

    async def pair(
        self, ssid: str | None = None, password: str | None = None, timeout: int = 120
    ) -> dict[str, Any]:
        """Start pairing a scale. Without an ssid, the bridge's own network is used."""
        body: dict[str, Any] = {"timeout": timeout}
        if ssid is not None:
            body["ssid"] = ssid
            body["password"] = password or ""
        return await self._request("POST", "/pair", json=body)

    async def cancel(self) -> dict[str, Any]:
        """Stop a pairing attempt."""
        return await self._request("POST", "/pair/cancel")

    async def adapters(self) -> dict[str, Any]:
        """Return the Wi-Fi adapters the bridge found, and which are in use."""
        return await self._request("GET", "/adapters")

    async def set_adapters(self, interface: str, pairing_interface: str) -> dict[str, Any]:
        """Choose the adapters; the bridge restarts its network on them."""
        return await self._request(
            "POST",
            "/adapters",
            timeout=45,
            json={"interface": interface, "pairing_interface": pairing_interface},
        )

    async def set_relay(self, path: str) -> dict[str, Any]:
        """Give the bridge the path to relay the scale's requests to."""
        return await self._request("POST", "/relay", json={"path": path})

    async def scales(self) -> dict[str, Any]:
        """Return the scales allowed on the bridge's network, and the firewall state."""
        return await self._request("GET", "/scales")

    async def set_scales(self, keep: list[str], learn: bool = False) -> dict[str, Any]:
        """Keep only these scales; optionally let the next new scale in."""
        return await self._request("POST", "/scales", json={"keep": keep, "learn": learn})
