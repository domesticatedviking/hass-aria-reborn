"""Local Home Assistant integration for the 1st generation Fitbit Aria scale."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import DATA_VIEWS_REGISTERED
from .http import AriaRegisterView, AriaUploadView, AriaValidateView
from .hub import AriaHub

PLATFORMS: list[Platform] = [Platform.SENSOR]

type AriaConfigEntry = ConfigEntry[AriaHub]


async def async_setup_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Set up Aria Reborn from a config entry."""
    entry.runtime_data = AriaHub(hass, entry)

    # Views can't be unregistered, so register them once per HA run; they look
    # up the loaded entry on each request.
    if not hass.data.get(DATA_VIEWS_REGISTERED):
        hass.http.register_view(AriaUploadView())
        hass.http.register_view(AriaRegisterView())
        hass.http.register_view(AriaValidateView())
        hass.data[DATA_VIEWS_REGISTERED] = True

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
