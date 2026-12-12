"""Tests for the "Wi-Fi adapters" dialog, with the bridge app faked."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.aria_reborn.bridge_client import BridgeUnavailable

from .test_pairing import _setup

BUILTIN = {
    "name": "wlan0",
    "mac": "dc:a6:32:00:00:01",
    "label": "wlan0: built-in, Broadcom",
    "usable": False,
    "problem": "is in use by Home Assistant (address 192.168.1.50/24)",
}
STICK = {
    "name": "wlan1",
    "mac": "00:c0:ca:00:00:02",
    "label": "wlan1: USB, MediaTek Inc. Wireless",
    "usable": True,
    "problem": None,
}
STICK_2 = {
    "name": "wlan2",
    "mac": "00:c0:ca:00:00:03",
    "label": "wlan2: USB, MediaTek Inc. Wireless",
    "usable": True,
    "problem": None,
}


class FakeAdapters:
    """Stands in for the bridge's /adapters API."""

    def __init__(self, error: BridgeUnavailable | None = None, fail_start: bool = False) -> None:
        self.error = error
        self.fail_start = fail_start
        self.calls: list[tuple[str, str]] = []
        self.info: dict[str, Any] = {
            "adapters": [BUILTIN, STICK, STICK_2],
            "app_setting": {"interface": "auto", "pairing_interface": "auto"},
            "choice": {"interface": "app", "pairing_interface": "app"},
            "active": {"interface": "wlan1", "pairing_interface": "wlan2"},
            "automatic": {"interface": True, "pairing_interface": True},
            "running": True,
            "error": None,
            "notes": [],
        }

    def __call__(self, hass: HomeAssistant) -> FakeAdapters:
        return self

    async def adapters(self) -> dict[str, Any]:
        if self.error:
            raise self.error
        return self.info

    async def set_adapters(self, interface: str, pairing_interface: str) -> dict[str, Any]:
        self.calls.append((interface, pairing_interface))
        if interface == STICK["mac"] and pairing_interface == STICK["mac"]:
            raise BridgeUnavailable("wlan1 can't be used twice", status=409)
        names = {a["mac"]: a["name"] for a in self.info["adapters"]}
        self.info["choice"] = {"interface": interface, "pairing_interface": pairing_interface}
        self.info["active"] = {
            "interface": names.get(interface, "wlan1"),
            "pairing_interface": None if pairing_interface == "same" else "wlan2",
        }
        if self.fail_start:
            self.info["running"] = False
            self.info["error"] = "hostapd or dnsmasq exited; see the app log"
        return self.info


async def _open(hass: HomeAssistant, fake: FakeAdapters) -> dict[str, Any]:
    entry = await _setup(hass)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", fake):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        return await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "adapters"}
        )


def _options(result: dict[str, Any], field: str) -> list[tuple[str, str]]:
    schema = result["data_schema"].schema
    key = next(k for k in schema if k == field)
    return [(o["value"], o["label"]) for o in schema[key].config["options"]]


async def test_adapter_dropdowns(hass: HomeAssistant) -> None:
    fake = FakeAdapters()
    result = await _open(hass, fake)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "adapters"
    # Only usable adapters are offered; the built-in one is explained instead.
    assert _options(result, "interface") == [
        ("app", "Automatic (now wlan1)"),
        ("00:c0:ca:00:00:02", "wlan1: USB, MediaTek Inc. Wireless"),
        ("00:c0:ca:00:00:03", "wlan2: USB, MediaTek Inc. Wireless"),
    ]
    assert [v for v, _ in _options(result, "pairing_interface")] == [
        "app",
        "same",
        "00:c0:ca:00:00:02",
        "00:c0:ca:00:00:03",
    ]
    placeholders = result["description_placeholders"]
    assert placeholders["network"] == "wlan1: USB, MediaTek Inc. Wireless"
    assert placeholders["pairing"] == "wlan2: USB, MediaTek Inc. Wireless"
    assert placeholders["unavailable"] == (
        "- wlan0: built-in, Broadcom: is in use by Home Assistant (address 192.168.1.50/24)"
    )


async def test_choose_adapters(hass: HomeAssistant) -> None:
    fake = FakeAdapters()
    result = await _open(hass, fake)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", fake):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"interface": "00:c0:ca:00:00:03", "pairing_interface": "same"},
        )
    assert fake.calls == [("00:c0:ca:00:00:03", "same")]
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "adapters_saved"
    assert result["description_placeholders"]["network"] == "wlan2: USB, MediaTek Inc. Wireless"
    assert result["description_placeholders"]["pairing"] == "the same adapter"


async def test_rejected_and_failed_choices(hass: HomeAssistant) -> None:
    fake = FakeAdapters()
    result = await _open(hass, fake)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", fake):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"interface": STICK["mac"], "pairing_interface": STICK["mac"]},
        )
    assert result["reason"] == "adapters_rejected"
    assert result["description_placeholders"]["message"] == "wlan1 can't be used twice"

    fake = FakeAdapters(fail_start=True)
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", fake):
        entry = hass.config_entries.async_entries("aria_reborn")[0]
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "adapters"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"interface": STICK_2["mac"], "pairing_interface": "app"}
        )
    assert result["reason"] == "adapters_failed"
    assert "hostapd" in result["description_placeholders"]["message"]


async def test_missing_choice_stays_selectable(hass: HomeAssistant) -> None:
    fake = FakeAdapters()
    fake.info["choice"]["interface"] = "aa:bb:cc:dd:ee:ff"
    fake.info["notes"] = ["The adapter chosen in Home Assistant (aa:bb:cc:dd:ee:ff) ..."]
    result = await _open(hass, fake)
    assert ("aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff (not available)") in _options(
        result, "interface"
    )
    # Automatic isn't in use, so it doesn't claim a current adapter.
    assert ("app", "Automatic") in _options(result, "interface")
    assert "aa:bb:cc:dd:ee:ff" in result["description_placeholders"]["status"]


async def test_old_or_missing_bridge(hass: HomeAssistant) -> None:
    result = await _open(hass, FakeAdapters(error=BridgeUnavailable("not found", status=404)))
    assert result["reason"] == "bridge_outdated"
    entry = hass.config_entries.async_entries("aria_reborn")[0]
    with patch(
        "custom_components.aria_reborn.config_flow.BridgeClient",
        FakeAdapters(error=BridgeUnavailable("connection refused")),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "adapters"}
        )
    assert result["reason"] == "bridge_not_found"


async def test_reserved_adapter_is_marked(hass: HomeAssistant) -> None:
    fake = FakeAdapters()
    fake.info["adapters"][0] = {
        **BUILTIN,
        "usable": True,
        "problem": None,
        "reserved": "is set up for Home Assistant's own Wi-Fi",
    }
    result = await _open(hass, fake)
    assert (
        "dc:a6:32:00:00:01",
        "wlan0: built-in, Broadcom (Wi-Fi set up for Home Assistant)",
    ) in _options(result, "interface")
