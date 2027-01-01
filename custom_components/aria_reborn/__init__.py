"""Local Home Assistant integration for the 1st generation Fitbit Aria scale."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import CONF_RELAY_SOURCES, DATA_VIEWS_REGISTERED
from .http import VIEWS
from .hub import AriaHub, profile_store
from .relay import DATA_RELAY, KeyPusher, RelayGuard, async_get_guard, parse_networks

PLATFORMS: list[Platform] = [Platform.SENSOR]

type AriaConfigEntry = ConfigEntry[AriaHub]


async def async_setup_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Set up Aria Reborn from a config entry."""
    hub = AriaHub(hass, entry)
    await hub.async_load()
    entry.runtime_data = hub
    guard = await async_get_guard(hass)
    guard.extra_sources = tuple(parse_networks(entry.options.get(CONF_RELAY_SOURCES, [])))

    # Views can't be unregistered, so register them once per HA run; they look
    # up the loaded entry on each request.
    if not hass.data.get(DATA_VIEWS_REGISTERED):
        for view in VIEWS:
            hass.http.register_view(view())
        hass.data[DATA_VIEWS_REGISTERED] = True

    # Give the Wi-Fi Bridge app the relay key, now and from time to time.
    entry.async_on_unload(KeyPusher(hass, guard).async_start())

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Adding, editing or removing a user profile reloads the entry.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: AriaConfigEntry) -> None:
    """Delete stored data when the integration is removed."""
    await profile_store(hass, entry.entry_id).async_remove()
    # A new key is made if the integration is added again.
    guard: RelayGuard = hass.data.pop(DATA_RELAY, None) or RelayGuard(hass)
    await guard.async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: AriaConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
