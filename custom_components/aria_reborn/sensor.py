"""Sensors for Fitbit Aria scales."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfMass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AriaConfigEntry
from .const import DOMAIN, SIGNAL_NEW_SCALE, signal_scale_update
from .hub import ScaleReading


@dataclass(frozen=True, kw_only=True)
class AriaSensorEntityDescription(SensorEntityDescription):
    """Describes an Aria sensor."""

    value_fn: Callable[[ScaleReading], float | int | datetime | None]


SENSORS: tuple[AriaSensorEntityDescription, ...] = (
    AriaSensorEntityDescription(
        key="weight",
        translation_key="weight",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        suggested_display_precision=1,
        value_fn=lambda r: r.measurement.weight_kg if r.measurement else None,
    ),
    AriaSensorEntityDescription(
        key="body_fat",
        translation_key="body_fat",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda r: r.measurement.body_fat_percent if r.measurement else None,
    ),
    AriaSensorEntityDescription(
        key="impedance",
        translation_key="impedance",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="Ω",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda r: r.measurement.impedance if r.measurement else None,
    ),
    AriaSensorEntityDescription(
        key="last_measurement",
        translation_key="last_measurement",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda r: r.measured_at,
    ),
    AriaSensorEntityDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda r: r.battery_percent,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AriaConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors for known scales and any that show up later."""
    hub = entry.runtime_data

    @callback
    def add_scale(mac: str) -> None:
        async_add_entities(AriaSensor(mac, description) for description in SENSORS)

    for mac in hub.known_scales:
        add_scale(mac)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW_SCALE, add_scale))


class AriaSensor(RestoreSensor):
    """A value reported by an Aria scale."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    entity_description: AriaSensorEntityDescription

    def __init__(self, mac: str, description: AriaSensorEntityDescription) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._mac = mac
        self._attr_unique_id = f"{mac}_{description.key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, mac)})

    async def async_added_to_hass(self) -> None:
        """Restore the last value and listen for uploads."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_scale_update(self._mac), self._handle_reading
            )
        )

    @callback
    def _handle_reading(self, reading: ScaleReading) -> None:
        # Settings-only uploads carry no measurement; keep the last value.
        if (value := self.entity_description.value_fn(reading)) is not None:
            self._attr_native_value = value
            self.async_write_ha_state()
