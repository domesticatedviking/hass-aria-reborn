"""End-to-end tests: a fake scale talking to Home Assistant."""

from __future__ import annotations

import struct
import time

from homeassistant.config_entries import ConfigEntryState, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.aria_reborn.const import (
    CONF_BIRTH_DATE,
    CONF_GENDER,
    CONF_HEIGHT_MM,
    CONF_SCALE_NAME,
    CONF_SCALE_UNIT,
    CONF_USER_ID,
    CONF_WEIGHT_G,
    DOMAIN,
    EVENT_MEASUREMENT,
    SUBENTRY_PROFILE,
)

from .conftest import make_upload, relay_path

SCALE_MAC = "20:f8:5e:0a:1b:2c"


def _profile(name: str, user_id: int, weight_g: int, **extra) -> ConfigSubentryData:
    return ConfigSubentryData(
        subentry_type=SUBENTRY_PROFILE,
        title=name,
        unique_id=None,
        data={
            CONF_USER_ID: user_id,
            CONF_SCALE_NAME: "",
            CONF_BIRTH_DATE: "1985-06-01",
            CONF_GENDER: "male",
            CONF_HEIGHT_MM: 1800,
            CONF_WEIGHT_G: weight_g,
            **extra,
        },
    )


async def _setup(
    hass: HomeAssistant, unit: str = "lb", profiles: list[ConfigSubentryData] | None = None
) -> MockConfigEntry:
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(
        domain=DOMAIN, options={CONF_SCALE_UNIT: unit}, subentries_data=profiles or []
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _users_in_response(body: bytes) -> list[tuple[int, str, int, int]]:
    """Return (user id, name, min weight, max weight) for each user sent."""
    count = struct.unpack_from("<I", body, 7)[0]
    users = []
    for i in range(count):
        offset = 11 + i * 77
        user_id, name, min_g, max_g = struct.unpack_from("<I16x20sII", body, offset)
        users.append((user_id, name.decode().strip(), min_g, max_g))
    return users


async def test_config_flow(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SCALE_UNIT: "st"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {CONF_SCALE_UNIT: "st"}


async def test_add_and_edit_profile(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    form = {
        "name": "Erik",
        "birth_year": 1985,
        "birth_month": "6",
        "birth_day": 1,
        "gender": "male",
        "height": 180,
        "weight": 82.5,
    }

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_PROFILE), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    (subentry,) = entry.subentries.values()
    assert subentry.title == "Erik"
    assert subentry.data[CONF_USER_ID] == 1
    assert subentry.data[CONF_HEIGHT_MM] == 1800
    assert subentry.data[CONF_WEIGHT_G] == 82_500
    assert subentry.data[CONF_BIRTH_DATE] == "1985-06-01"
    # The entry reloaded and the person's sensors exist under their name.
    assert hass.states.get("sensor.erik_weight") is not None

    # Names must be unique.
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_PROFILE), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**form, "name": "erik"}
    )
    assert result["errors"] == {"name": "name_exists"}

    # Missed fields are caught.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {k: v for k, v in form.items() if k not in ("weight", "gender")} | {"name": "Sam"},
    )
    assert result["errors"] == {"weight": "required", "gender": "required"}

    # Impossible dates are caught.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**form, "name": "Sam", "birth_month": "2", "birth_day": 30}
    )
    assert result["errors"] == {"birth_day": "invalid_day"}

    # Edit the profile.
    result = await entry.start_subentry_reconfigure_flow(hass, subentry.subentry_id)
    assert result["type"] is FlowResultType.FORM
    # The form is filled in from the stored profile.
    suggested = {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description
    }
    assert suggested["birth_year"] == 1985
    assert suggested["birth_month"] == "6"
    assert suggested["birth_day"] == 1
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**form, "weight": 80}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[subentry.subentry_id].data[CONF_WEIGHT_G] == 80_000
    assert entry.subentries[subentry.subentry_id].data[CONF_USER_ID] == 1


async def test_guest_upload(hass: HomeAssistant, hass_client_no_auth) -> None:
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
    response = await client.post(await relay_path(hass) + "/scale/upload", data=upload)
    assert response.status == 200
    body = await response.read()
    assert response.headers["Content-Length"] == str(len(body))
    assert struct.unpack_from("<IBB", body)[1:] == (0, 0x32)  # pounds, configured
    await hass.async_block_till_done()

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, SCALE_MAC)})
    assert device is not None
    assert device.name == "Aria 0A1B2C"
    assert device.sw_version == "39"

    assert hass.states.get("sensor.aria_0a1b2c_latest_weight").state == "81.25"
    assert hass.states.get("sensor.aria_0a1b2c_battery").state == "87"
    assert len(events) == 2
    assert events[0].data["user"] is None

    # A settings-only upload keeps the last weight.
    response = await client.post(
        await relay_path(hass) + "/scale/upload", data=make_upload([], battery=50)
    )
    assert response.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.aria_0a1b2c_latest_weight").state == "81.25"
    assert hass.states.get("sensor.aria_0a1b2c_battery").state == "50"

    # Sensors come back after a reload.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.aria_0a1b2c_latest_weight") is not None


async def test_profiles(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(
        hass,
        profiles=[
            _profile("Erik", 1, 82_000, **{CONF_SCALE_NAME: "ERK"}),
            _profile("Sam", 2, 60_000, **{CONF_GENDER: "female", CONF_HEIGHT_MM: 1650}),
        ],
    )
    events = async_capture_events(hass, EVENT_MEASUREMENT)
    client = await hass_client_no_auth()

    # Each person is a device named after them.
    registry = dr.async_get(hass)
    names = {d.name for d in dr.async_entries_for_config_entry(registry, entry.entry_id)}
    assert names == {"Erik", "Sam"}

    # The scale is told about both people and their weight windows.
    response = await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert _users_in_response(await response.read()) == [
        (1, "ERK", 78_000, 86_000),
        (2, "SAM", 56_000, 64_000),
    ]

    now = int(time.time())
    upload = make_upload(
        [
            (2, 500, 83_100, now - 30, 1, 22_400, 900, 22_500),  # Erik
            (2, 610, 59_400, now - 600, 2, 27_100, 900, 27_000),  # Sam
            (2, 600, 120_000, now - 900, 0, 0, 0, 0),  # a guest
        ],
        scale_timestamp=now,
    )
    response = await client.post(await relay_path(hass) + "/scale/upload", data=upload)
    assert response.status == 200
    body = await response.read()
    await hass.async_block_till_done()

    assert hass.states.get("sensor.erik_weight").state == "83.1"
    assert hass.states.get("sensor.erik_body_fat").state == "22.4"
    assert hass.states.get("sensor.erik_bmi").state == "25.6"
    assert hass.states.get("sensor.sam_weight").state == "59.4"
    assert hass.states.get("sensor.sam_body_fat").state == "27.1"
    # The scale's own sensor shows the newest weigh-in, whoever it was.
    assert hass.states.get("sensor.aria_0a1b2c_latest_weight").state == "83.1"
    assert [e.data["user"] for e in events] == ["Erik", "Sam", None]

    # The weight windows follow the new weigh-ins.
    assert _users_in_response(body) == [
        (1, "ERK", 79_100, 87_100),
        (2, "SAM", 55_400, 63_400),
    ]

    # ...and survive a restart of the integration.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    response = await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert _users_in_response(await response.read())[0] == (1, "ERK", 79_100, 87_100)
    assert hass.states.get("sensor.erik_weight").state == "83.1"

    # Entering a new weight in the profile overrides the learned one.
    erik = next(s for s in entry.subentries.values() if s.title == "Erik")
    hass.config_entries.async_update_subentry(
        entry, erik, data={**erik.data, CONF_WEIGHT_G: 90_000}
    )
    await hass.async_block_till_done()
    response = await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert _users_in_response(await response.read())[0] == (1, "ERK", 86_000, 94_000)


async def test_register_and_validate(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()

    response = await client.get(
        await relay_path(hass) + "/scale/register",
        params={"serialNumber": "20F85E0A1B2C", "token": "ABCDEF-123456789", "ssid": "home"},
    )
    assert response.status == 200
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get_device(identifiers={(DOMAIN, SCALE_MAC)})
    assert hass.states.get("sensor.aria_0a1b2c_battery") is not None

    response = await client.get(await relay_path(hass) + "/scale/validate")
    assert await response.text() == "T"


async def test_bad_upload(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()
    response = await client.post(await relay_path(hass) + "/scale/upload", data=b"garbage")
    assert response.status == 400


async def test_upload_while_unloaded(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass)
    client = await hass_client_no_auth()
    assert await hass.config_entries.async_unload(entry.entry_id)
    response = await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert response.status == 503
