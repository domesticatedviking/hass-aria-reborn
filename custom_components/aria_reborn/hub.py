"""Bookkeeping for scales that talk to Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_SCALE_UNIT,
    DEFAULT_SCALE_UNIT,
    DOMAIN,
    EVENT_MEASUREMENT,
    SCALE_UNITS,
    SIGNAL_NEW_SCALE,
    signal_scale_update,
)
from .protocol import Measurement, UploadRequest, build_upload_response

_LOGGER = logging.getLogger(__name__)


def format_scale_mac(mac: str) -> str:
    """Turn ``20F85E0A1B2C`` into ``20:f8:5e:0a:1b:2c``."""
    return dr.format_mac(":".join(mac[i : i + 2] for i in range(0, 12, 2)))


@dataclass(slots=True)
class ScaleReading:
    """The latest data received from one scale."""

    mac: str
    battery_percent: int
    firmware_version: int
    measurement: Measurement | None
    measured_at: datetime | None


class AriaHub:
    """Receives uploads from scales and fans them out to entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.entry = entry
        self.readings: dict[str, ScaleReading] = {}

    @property
    def known_scales(self) -> list[str]:
        """MAC addresses (``aa:bb:..``) of scales registered to this entry."""
        registry = dr.async_get(self.hass)
        return [
            identifier
            for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        ]

    @callback
    def async_ensure_scale(self, mac: str, firmware_version: int | None = None) -> None:
        """Register a scale's device, announcing it if it is new."""
        is_new = mac not in self.known_scales
        dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, mac)},
            connections={(dr.CONNECTION_NETWORK_MAC, mac)},
            manufacturer="Fitbit",
            model="Aria (1st generation)",
            name=f"Aria {mac[-8:].replace(':', '').upper()}",
            sw_version=str(firmware_version) if firmware_version else None,
        )
        if is_new:
            _LOGGER.info("Discovered new Aria scale %s", mac)
            async_dispatcher_send(self.hass, SIGNAL_NEW_SCALE, mac)

    @callback
    def async_handle_upload(self, request: UploadRequest) -> bytes:
        """Process an upload and return the response to send to the scale."""
        now = time.time()
        mac = format_scale_mac(request.mac)
        self.async_ensure_scale(mac, request.firmware_version)

        latest: Measurement | None = None
        latest_at: datetime | None = None
        for measurement in request.measurements:
            measured_at = datetime.fromtimestamp(request.measured_at(measurement, now), UTC)
            self.hass.bus.async_fire(
                EVENT_MEASUREMENT,
                {
                    "mac": mac,
                    "weight_kg": measurement.weight_kg,
                    "body_fat_percent": measurement.body_fat_percent,
                    "impedance": measurement.impedance,
                    "user_id": measurement.user_id,
                    "measured_at": measured_at.isoformat(),
                },
            )
            if latest_at is None or measured_at > latest_at:
                latest, latest_at = measurement, measured_at

        reading = ScaleReading(
            mac=mac,
            battery_percent=request.battery_percent,
            firmware_version=request.firmware_version,
            measurement=latest,
            measured_at=latest_at,
        )
        self.readings[mac] = reading
        async_dispatcher_send(self.hass, signal_scale_update(mac), reading)

        unit = SCALE_UNITS[self.entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)]
        return build_upload_response(timestamp=int(time.time()), unit=unit)
