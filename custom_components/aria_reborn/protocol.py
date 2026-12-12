"""Wire protocol spoken by the 1st generation Fitbit Aria scale (protocol v3).

This module has no Home Assistant imports so it can be unit tested on its own.

All values are little-endian. The scale POSTs an upload request to
``/scale/upload`` and expects a binary response carrying the current time,
display units and the user profiles it should match weigh-ins against.

Protocol notes come from the community reverse-engineering work documented
in the helvetic project (https://github.com/micolous/helvetic).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
import struct

PROTOCOL_VERSION = 3

_REQUEST_HEADER = struct.Struct("<II6s16sIIII")
_MEASUREMENT = struct.Struct("<8I")
_CRC = struct.Struct("<H")

_RESPONSE_HEADER = struct.Struct("<IBBBI")
_RESPONSE_USER = struct.Struct("<I16x20sIIIBIIIIII")
_RESPONSE_FOOTER = struct.Struct("<III")
_RESPONSE_TRAILER = struct.Struct("<HH")

USER_NAME_LENGTH = 20


class ProtocolError(ValueError):
    """Raised when a request from the scale cannot be decoded."""


class Unit(IntEnum):
    """Units the scale shows on its display."""

    POUNDS = 0
    STONE = 1
    KILOGRAMS = 2


class Status(IntEnum):
    """Configuration status sent back to the scale."""

    CONFIGURED = 0x32
    UNCONFIGURED = 0x64


class Gender(IntEnum):
    """Gender values the scale uses for its body fat estimate."""

    FEMALE = 0x00
    MALE = 0x02
    UNKNOWN = 0x34


class UpdateStatus(IntEnum):
    """Firmware update flag sent back to the scale."""

    AVAILABLE = 0x01
    NONE = 0x03


def crc16_xmodem(data: bytes, crc: int = 0) -> int:
    """Return the CRC-16/XMODEM checksum of ``data``."""
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


@dataclass(frozen=True, slots=True)
class Measurement:
    """A single weigh-in as reported by the scale."""

    measurement_id: int
    impedance: int
    weight_g: int
    timestamp: int
    user_id: int
    fat1: int
    covariance: int
    fat2: int

    @property
    def weight_kg(self) -> float:
        """Weight in kilograms."""
        return self.weight_g / 1000

    @property
    def body_fat_percent(self) -> float | None:
        """Body fat percentage, or None for guest weigh-ins."""
        if self.user_id == 0 or self.fat1 == 0:
            return None
        return self.fat1 / 1000

    @property
    def is_guest(self) -> bool:
        """True when the scale could not match the weigh-in to a user."""
        return self.user_id == 0


@dataclass(frozen=True, slots=True)
class UploadRequest:
    """A decoded upload request."""

    protocol_version: int
    battery_percent: int
    mac: str
    auth_code: str
    firmware_version: int
    scale_timestamp: int
    measurements: tuple[Measurement, ...]
    crc_valid: bool | None

    def measured_at(self, measurement: Measurement, server_now: float) -> float:
        """Return the UNIX time of a measurement, corrected for clock drift.

        The scale reports its own idea of "now" alongside each upload, so the
        age of a measurement is reliable even when the scale's clock is not.
        """
        return server_now - (self.scale_timestamp - measurement.timestamp)


def parse_upload_request(data: bytes) -> UploadRequest:
    """Decode the body of a ``POST /scale/upload`` request."""
    if len(data) < _REQUEST_HEADER.size:
        raise ProtocolError(f"Upload too short: {len(data)} bytes")

    (
        version,
        battery,
        mac,
        auth_code,
        firmware,
        _unknown,
        scale_timestamp,
        count,
    ) = _REQUEST_HEADER.unpack_from(data)

    if version != PROTOCOL_VERSION:
        raise ProtocolError(f"Unsupported protocol version: {version}")

    body_end = _REQUEST_HEADER.size + count * _MEASUREMENT.size
    if len(data) < body_end:
        raise ProtocolError(
            f"Upload truncated: {count} measurements need {body_end} bytes, got {len(data)}"
        )

    measurements = tuple(
        Measurement(*_MEASUREMENT.unpack_from(data, offset))
        for offset in range(_REQUEST_HEADER.size, body_end, _MEASUREMENT.size)
    )

    crc_valid: bool | None = None
    if len(data) >= body_end + _CRC.size:
        (crc,) = _CRC.unpack_from(data, body_end)
        crc_valid = crc == crc16_xmodem(data[:body_end])

    return UploadRequest(
        protocol_version=version,
        battery_percent=battery,
        mac=mac.hex().upper(),
        auth_code=auth_code.hex().upper(),
        firmware_version=firmware,
        scale_timestamp=scale_timestamp,
        measurements=measurements,
        crc_valid=crc_valid,
    )


@dataclass(frozen=True, slots=True)
class ScaleUser:
    """A user profile the scale matches weigh-ins against."""

    user_id: int
    name: str
    min_weight_g: int
    max_weight_g: int
    age: int
    gender: Gender
    height_mm: int


def _encode_name(name: str) -> bytes:
    return name.upper().encode("ascii", "replace")[:USER_NAME_LENGTH].ljust(USER_NAME_LENGTH, b" ")


def build_upload_response(
    *,
    timestamp: int,
    unit: Unit,
    users: Sequence[ScaleUser] = (),
) -> bytes:
    """Build the binary response to an upload request."""
    body = bytearray(_RESPONSE_HEADER.pack(timestamp, unit, Status.CONFIGURED, 0x01, len(users)))
    for user in users:
        body += _RESPONSE_USER.pack(
            user.user_id,
            _encode_name(user.name),
            user.min_weight_g,
            user.max_weight_g,
            user.age,
            user.gender,
            user.height_mm,
            0,  # last weight
            0,  # last body fat
            0,  # covariance
            0,  # last weight (again)
            0,  # timestamp of last measurement
        )
    body += _RESPONSE_FOOTER.pack(0, UpdateStatus.NONE, 0)
    # The final field is the length of everything before it.
    return bytes(body) + _RESPONSE_TRAILER.pack(crc16_xmodem(body), len(body) + _CRC.size)
