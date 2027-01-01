"""Shared fixtures."""

from __future__ import annotations

import struct
from unittest.mock import patch

import pytest

from custom_components.aria_reborn.bridge_client import BridgeUnavailable
from custom_components.aria_reborn.protocol import crc16_xmodem

MAC = bytes.fromhex("20F85E0A1B2C")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load integrations from custom_components."""
    return


@pytest.fixture(autouse=True)
def no_bridge_for_relay_key():
    """The relay key has nowhere to go unless a test provides a bridge."""
    with patch(
        "custom_components.aria_reborn.relay.BridgeClient.set_relay",
        side_effect=BridgeUnavailable("Cannot connect"),
    ) as mock:
        yield mock


async def relay_path(hass) -> str:
    """The secret path a relay sends the scale's requests to."""
    from custom_components.aria_reborn.relay import DATA_RELAY

    return hass.data[DATA_RELAY].path


def make_upload(
    measurements: list[tuple[int, ...]],
    *,
    scale_timestamp: int = 1_700_000_000,
    battery: int = 87,
    firmware: int = 39,
) -> bytes:
    """Build an upload request the way the scale does."""
    body = struct.pack(
        "<II6s16sIIII",
        3,
        battery,
        MAC,
        bytes(range(16)),
        firmware,
        33,
        scale_timestamp,
        len(measurements),
    )
    for measurement in measurements:
        body += struct.pack("<8I", *measurement)
    return body + struct.pack("<H", crc16_xmodem(body))
