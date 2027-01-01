"""Erasing recorded weigh-ins from the options flow."""

from __future__ import annotations

from datetime import timedelta
import time

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.aria_reborn.const import CONF_GENDER, CONF_HEIGHT_MM

from .conftest import make_upload, relay_path
from .test_init import _profile, _setup, _users_in_response

SCALE_WEIGHT = "sensor.aria_0a1b2c_latest_weight"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    """The recorder must start before Home Assistant in these tests."""
    return


def _import_weights(hass: HomeAssistant, entity_id: str) -> None:
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(days=3)
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
            "name": None,
            "source": "recorder",
            "statistic_id": entity_id,
            "unit_class": "mass",
            "unit_of_measurement": "kg",
        },
        [
            {"start": start + timedelta(hours=h), "mean": 80.0, "min": 80.0, "max": 80.0}
            for h in range(3)
        ],
    )


async def _statistic_ids(hass: HomeAssistant) -> set[str]:
    """The sensors that have long-term statistics stored."""
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utcnow() - timedelta(days=7),
        None,
        None,
        "hour",
        None,
        {"mean"},
    )
    return set(stats)


async def _history(hass: HomeAssistant, entity_id: str) -> list[str]:
    states = await get_instance(hass).async_add_executor_job(
        get_significant_states, hass, dt_util.utcnow() - timedelta(days=1), None, [entity_id]
    )
    return [s.state for s in states.get(entity_id, [])]


async def test_erase(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(
        hass,
        profiles=[
            _profile("Erik", 1, 82_000),
            _profile("Sam", 2, 60_000, **{CONF_GENDER: "female", CONF_HEIGHT_MM: 1650}),
        ],
    )
    client = await hass_client_no_auth()
    now = int(time.time())
    upload = make_upload(
        [
            (2, 500, 95_000, now - 30, 1, 22_400, 900, 22_500),  # Erik
            (2, 610, 59_400, now - 600, 2, 27_100, 900, 27_000),  # Sam
        ],
        scale_timestamp=now,
    )
    assert (await client.post(await relay_path(hass) + "/scale/upload", data=upload)).status == 200
    await hass.async_block_till_done()
    for entity_id in ("sensor.erik_weight", "sensor.sam_weight", SCALE_WEIGHT):
        _import_weights(hass, entity_id)
    await async_wait_recording_done(hass)
    assert "95.0" in await _history(hass, "sensor.erik_weight")
    assert {"sensor.erik_weight", "sensor.sam_weight", SCALE_WEIGHT} <= await _statistic_ids(hass)

    erik, sam = (
        next(s.subentry_id for s in entry.subentries.values() if s.title == name)
        for name in ("Erik", "Sam")
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "erase"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "erase"

    # Nothing chosen, then not confirmed.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"people": [], "scale": False, "confirm": True}
    )
    assert result["errors"] == {"base": "nothing_selected"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"people": [erik], "scale": True, "confirm": False}
    )
    assert result["errors"] == {"confirm": "confirm_required"}

    # Erase Erik and the scale; Sam is kept.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"people": [erik], "scale": True, "confirm": True}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "erased"
    assert result["description_placeholders"] == {"erased": "Erik and the scale"}
    await async_wait_recording_done(hass)

    assert hass.states.get("sensor.erik_weight").state == "unknown"
    assert hass.states.get("sensor.erik_body_fat").state == "unknown"
    assert hass.states.get(SCALE_WEIGHT).state == "unknown"
    assert hass.states.get("sensor.sam_weight").state == "59.4"

    remaining = await _statistic_ids(hass)
    assert "sensor.erik_weight" not in remaining
    assert SCALE_WEIGHT not in remaining
    assert "sensor.sam_weight" in remaining
    assert await _history(hass, "sensor.erik_weight") in ([], ["unknown"])
    assert "59.4" in await _history(hass, "sensor.sam_weight")

    # The scale expects Erik at his profile weight again; Sam's learned weight stays.
    response = await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert _users_in_response(await response.read()) == [
        (1, "ERIK", 78_000, 86_000),
        (2, "SAM", 55_400, 63_400),
    ]

    # The values stay erased after a reload, and Sam's entry is untouched.
    assert sam
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.erik_weight").state == "unknown"
    assert hass.states.get("sensor.sam_weight").state == "59.4"
