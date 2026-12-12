"""Tests for the wire protocol."""

from __future__ import annotations

import struct

import pytest

from custom_components.aria_reborn.protocol import (
    Gender,
    ProtocolError,
    ScaleUser,
    Unit,
    build_upload_response,
    crc16_xmodem,
    parse_upload_request,
)

from .conftest import make_upload

GUEST = (2, 520, 81_250, 1_699_999_000, 0, 0, 0, 0)
USER = (2, 498, 80_900, 1_699_990_000, 7, 21_500, 1200, 21_600)


def test_crc16_xmodem_check_value() -> None:
    assert crc16_xmodem(b"123456789") == 0x31C3


def test_parse_upload() -> None:
    upload = parse_upload_request(make_upload([GUEST, USER]))

    assert upload.mac == "20F85E0A1B2C"
    assert upload.battery_percent == 87
    assert upload.firmware_version == 39
    assert upload.crc_valid is True
    guest, user = upload.measurements
    assert guest.weight_kg == 81.25
    assert guest.is_guest
    assert guest.body_fat_percent is None
    assert user.body_fat_percent == 21.5
    # Measured 1000 s before the scale's own "now".
    assert upload.measured_at(guest, server_now=5_000) == 4_000


def test_parse_settings_only_upload() -> None:
    upload = parse_upload_request(make_upload([]))
    assert upload.measurements == ()


def test_parse_detects_bad_crc() -> None:
    data = bytearray(make_upload([GUEST]))
    data[-1] ^= 0xFF
    assert parse_upload_request(bytes(data)).crc_valid is False


def test_parse_without_crc() -> None:
    assert parse_upload_request(make_upload([GUEST])[:-2]).crc_valid is None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\x03\x00", "too short"),
        (b"\x02" + make_upload([])[1:], "protocol version"),
        (make_upload([GUEST])[:60], "truncated"),
    ],
)
def test_parse_errors(data: bytes, message: str) -> None:
    with pytest.raises(ProtocolError, match=message):
        parse_upload_request(data)


def test_response_without_users() -> None:
    response = build_upload_response(timestamp=1_700_000_123, unit=Unit.KILOGRAMS)

    assert len(response) == 0x19 + 2
    assert struct.unpack_from("<IBBBI", response) == (1_700_000_123, 2, 0x32, 1, 0)
    assert struct.unpack_from("<III", response, 11) == (0, 3, 0)
    crc, length = struct.unpack_from("<HH", response, 23)
    assert crc == crc16_xmodem(response[:23])
    assert length == 0x19


def test_response_with_user() -> None:
    user = ScaleUser(
        user_id=7,
        name="erik",
        min_weight_g=76_000,
        max_weight_g=86_000,
        age=40,
        gender=Gender.MALE,
        height_mm=1800,
    )
    response = build_upload_response(timestamp=1, unit=Unit.POUNDS, users=[user])

    assert len(response) == 0x19 + 0x4D + 2
    assert response[15:31] == bytes(16)
    assert response[31:51] == b"ERIK".ljust(20)
    assert struct.unpack_from("<IIIBI", response, 51) == (76_000, 86_000, 40, 2, 1800)
    assert struct.unpack_from("<H", response, len(response) - 2)[0] == 0x19 + 0x4D
