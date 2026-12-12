"""Tests for the "Pair a scale" dialog, with the Aria Reborn Wi-Fi Bridge add-on faked."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aria_reborn.bridge_client import BridgeUnavailable
from custom_components.aria_reborn.const import CONF_SCALE_UNIT, DOMAIN


class FakeBridge:
    """Stands in for the add-on's API."""

    def __init__(self, hass: HomeAssistant, outcome: str = "done", checkin: bool = True) -> None:
        self.hass = hass
        self.outcome = outcome
        self.checkin = checkin
        self.pair_calls: list[tuple[Any, ...]] = []
        self.polls = 0

    def __call__(self, hass: HomeAssistant) -> FakeBridge:
        return self

    async def status(self) -> dict[str, Any]:
        pairing: dict[str, Any] = {"state": "idle", "message": "", "scale": None}
        if self.pair_calls:
            self.polls += 1
            if self.polls < 2:
                pairing = {"state": "searching", "message": "Looking", "scale": None}
            elif self.outcome == "done":
                pairing = {"state": "done", "message": "ok", "scale": "Aria 0A1B2C"}
                if self.checkin and self.polls == 2:
                    hub = self.hass.config_entries.async_entries(DOMAIN)[0].runtime_data
                    self.hass.loop.call_later(0.05, hub.async_ensure_scale, "20:f8:5e:0a:1b:2c")
            else:
                pairing = {"state": "error", "message": "No scale in setup mode was found."}
        return {"network": {"ssid": "AriaBridge", "running": True}, "pairing": pairing}

    async def pair(self, ssid=None, password=None, timeout=120) -> dict[str, Any]:
        self.pair_calls.append((ssid, password))
        return await self.status()


@pytest.fixture(autouse=True)
def fast_pairing():
    with (
        patch("custom_components.aria_reborn.config_flow.PAIR_POLL_INTERVAL", 0),
        patch("custom_components.aria_reborn.config_flow.PAIR_CHECKIN_TIMEOUT", 1),
    ):
        yield


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    assert await async_setup_component(hass, "http", {})
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SCALE_UNIT: "kg"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _open_pair_dialog(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "pair"}
    )


async def _run_to_end(hass: HomeAssistant, result: dict[str, Any]) -> dict[str, Any]:
    flow_id = result["flow_id"]
    assert result["step_id"] == "pair_ready"
    result = await hass.config_entries.options.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    return await hass.config_entries.options.async_configure(flow_id)


async def test_pair_to_bridge(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    bridge = FakeBridge(hass)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", bridge):
        result = await _open_pair_dialog(hass, entry)
        assert result["step_id"] == "pair"
        assert result["description_placeholders"]["bridge_ssid"] == "AriaBridge"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"pair_target": "bridge"}
        )
        result = await _run_to_end(hass, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "paired"
    assert result["description_placeholders"]["scale"] == "Aria 0A1B2C"
    assert bridge.pair_calls == [(None, None)]
    # Options are untouched.
    assert entry.options == {CONF_SCALE_UNIT: "kg"}


async def test_pair_without_checkin(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    bridge = FakeBridge(hass, checkin=False)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", bridge):
        result = await _open_pair_dialog(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"pair_target": "bridge"}
        )
        result = await _run_to_end(hass, result)
    assert result["reason"] == "paired_no_checkin"


async def test_pair_to_other_network(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    bridge = FakeBridge(hass)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", bridge):
        result = await _open_pair_dialog(hass, entry)
        flow_id = result["flow_id"]
        result = await hass.config_entries.options.async_configure(
            flow_id, {"pair_target": "other"}
        )
        assert result["errors"] == {"ssid": "ssid_required"}
        result = await hass.config_entries.options.async_configure(
            flow_id, {"pair_target": "other", "ssid": "Home", "password": "hunter22"}
        )
        result = await _run_to_end(hass, result)
    assert result["reason"] == "paired_other_network"
    assert bridge.pair_calls == [("Home", "hunter22")]


async def test_pair_failure_is_reported(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    bridge = FakeBridge(hass, outcome="error")
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", bridge):
        result = await _open_pair_dialog(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"pair_target": "bridge"}
        )
        result = await _run_to_end(hass, result)
    assert result["reason"] == "pair_failed"
    assert "No scale in setup mode" in result["description_placeholders"]["message"]


async def test_bridge_not_installed(hass: HomeAssistant) -> None:
    entry = await _setup(hass)

    class NoBridge:
        def __init__(self, hass):
            pass

        async def status(self):
            raise BridgeUnavailable("connection refused")

    with patch("custom_components.aria_reborn.config_flow.BridgeClient", NoBridge):
        result = await _open_pair_dialog(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "bridge_not_found"


async def test_change_units(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "units"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCALE_UNIT: "lb"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {CONF_SCALE_UNIT: "lb"}
