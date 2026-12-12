"""End-to-end tests: a fake scale talking to Home Assistant."""

from __future__ import annotations

import struct
import time

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.aria_reborn.const import CONF_SCALE_UNIT, DOMAIN, EVENT_MEASUREMENT

from .conftest import make_upload


async def _setup(hass: HomeAssistant, unit: str = "lb") -> MockConfigEntry:
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SCALE_UNIT: unit})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SCALE_UNIT: "st"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {CONF_SCALE_UNIT: "st"}


async def test_upload_creates_scale_and_sensors(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()

    now = int(time.time())
    upload = make_upload(
        [
            (2, 498, 80_900, now - 7200, 0, 0, 0, 0),
            (2, 520, 81_250, now - 60, 0, 0, 0, 0),
        ],
        scale_timestamp=now,
    )
    response = await client.post("/scale/upload", data=upload)
    assert response.status == 200
    body = await response.read()
    assert response.headers["Content-Length"] == str(len(body))
    assert struct.unpack_from("<IBB", body)[1:] == (0, 0x32)  # pounds, configured
    await hass.async_block_till_done()

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "20:f8:5e:0a:1b:2c")})
    assert device is not None
    assert device.name == "Aria 0A1B2C"
    assert device.sw_version == "39"

    assert hass.states.get("sensor.aria_0a1b2c_weight").state == "81.25"
    assert hass.states.get("sensor.aria_0a1b2c_battery").state == "87"
    assert len(events) == 2

    # A settings-only upload keeps the last weight.
    response = await client.post("/scale/upload", data=make_upload([], battery=50))
    assert response.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.aria_0a1b2c_weight").state == "81.25"
    assert hass.states.get("sensor.aria_0a1b2c_battery").state == "50"

    # Sensors come back after a reload.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.aria_0a1b2c_weight") is not None


async def test_register_and_validate(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()

    response = await client.get(
        "/scale/register",
        params={"serialNumber": "20F85E0A1B2C", "token": "ABCDEF-123456789", "ssid": "home"},
    )
    assert response.status == 200
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get_device(identifiers={(DOMAIN, "20:f8:5e:0a:1b:2c")})
    assert hass.states.get("sensor.aria_0a1b2c_battery") is not None

    response = await client.get("/scale/validate")
    assert await response.text() == "T"


async def test_bad_upload(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()
    response = await client.post("/scale/upload", data=b"garbage")
    assert response.status == 400


async def test_upload_while_unloaded(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass)
    client = await hass_client_no_auth()
    assert await hass.config_entries.async_unload(entry.entry_id)
    response = await client.post("/scale/upload", data=make_upload([]))
    assert response.status == 503
