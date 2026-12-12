"""Shared fixtures."""

from __future__ import annotations

import struct

import pytest

from custom_components.aria_reborn.protocol import crc16_xmodem

MAC = bytes.fromhex("20F85E0A1B2C")


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load integrations from custom_components."""
    return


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
