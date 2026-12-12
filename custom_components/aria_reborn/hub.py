"""Bookkeeping for scales and user profiles."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BIRTH_DATE,
    CONF_GENDER,
    CONF_HEIGHT_MM,
    CONF_SCALE_NAME,
    CONF_SCALE_UNIT,
    CONF_USER_ID,
    CONF_WEIGHT_G,
    DEFAULT_SCALE_UNIT,
    DOMAIN,
    EVENT_MEASUREMENT,
    SCALE_UNITS,
    SIGNAL_ERASED,
    SIGNAL_NEW_SCALE,
    STORAGE_VERSION,
    SUBENTRY_PROFILE,
    WEIGHT_TOLERANCE_G,
    profile_device_id,
    signal_profile_update,
    signal_scale_update,
)
from .protocol import Gender, Measurement, ScaleUser, UploadRequest, build_upload_response

_LOGGER = logging.getLogger(__name__)


def format_scale_mac(mac: str) -> str:
    """Turn ``20F85E0A1B2C`` into ``20:f8:5e:0a:1b:2c``."""
    return dr.format_mac(":".join(mac[i : i + 2] for i in range(0, 12, 2)))


def age_on(birth_date: date, today: date) -> int:
    """Return someone's age in whole years."""
    had_birthday = (today.month, today.day) >= (birth_date.month, birth_date.day)
    return today.year - birth_date.year - (0 if had_birthday else 1)


@dataclass(slots=True)
class Reading:
    """The newest weigh-in for a scale or a profile."""

    measurement: Measurement | None
    measured_at: datetime | None


@dataclass(slots=True)
class ScaleReading(Reading):
    """The latest data received from one scale."""

    mac: str
    battery_percent: int
    firmware_version: int


@dataclass(frozen=True, slots=True)
class Profile:
    """A person the scale tells apart from others by their weight."""

    subentry_id: str
    user_id: int
    name: str
    scale_name: str
    birth_date: date
    gender: Gender
    height_mm: int
    initial_weight_g: int

    @classmethod
    def from_subentry(cls, subentry: ConfigSubentry) -> Profile:
        """Build a profile from its config subentry."""
        data = subentry.data
        return cls(
            subentry_id=subentry.subentry_id,
            user_id=data[CONF_USER_ID],
            name=subentry.title,
            scale_name=data.get(CONF_SCALE_NAME) or subentry.title,
            birth_date=date.fromisoformat(data[CONF_BIRTH_DATE]),
            gender=Gender.MALE if data[CONF_GENDER] == "male" else Gender.FEMALE,
            height_mm=data[CONF_HEIGHT_MM],
            initial_weight_g=data[CONF_WEIGHT_G],
        )

    @property
    def device_identifier(self) -> tuple[str, str]:
        """Identifier of the device that groups this person's sensors."""
        return (DOMAIN, profile_device_id(self.subentry_id))


def profile_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, dict[str, Any]]]:
    """Storage for the last known weight of each profile."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.profiles")


class AriaHub:
    """Receives uploads from scales and fans them out to entities."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the hub."""
        self.hass = hass
        self.entry = entry
        self.profiles: dict[int, Profile] = {
            profile.user_id: profile
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_PROFILE
            for profile in (Profile.from_subentry(subentry),)
        }
        # Last known weight per profile, so the scale's matching window
        # follows each person's weight over time.
        self._store = profile_store(hass, entry.entry_id)
        self._last_weights: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._checkin_waiters: list[tuple[str, asyncio.Future[str]]] = []

    async def async_load(self) -> None:
        """Load stored profile weights."""
        stored = await self._store.async_load() or {}
        # A weight entered in the profile since the last weigh-in wins, so
        # editing the profile can fix a person the scale no longer recognizes.
        self._last_weights = {
            p.subentry_id: last
            for p in self.profiles.values()
            if (last := stored.get(p.subentry_id))
            and last.get("profile_weight_g") == p.initial_weight_g
        }

    async def async_unload(self) -> None:
        """Write out learned weights before the entry goes away."""
        if self._dirty:
            await self._store.async_save(self._last_weights)
            self._dirty = False

    def expected_weight_g(self, profile: Profile) -> int:
        """The weight the scale should expect from a person."""
        if last := self._last_weights.get(profile.subentry_id):
            return int(last["weight_g"])
        return profile.initial_weight_g

    def scale_users(self, today: date) -> list[ScaleUser]:
        """User profiles to send to the scale."""
        users = []
        for profile in self.profiles.values():
            weight = self.expected_weight_g(profile)
            users.append(
                ScaleUser(
                    user_id=profile.user_id,
                    name=profile.scale_name,
                    min_weight_g=max(weight - WEIGHT_TOLERANCE_G, 0),
                    max_weight_g=weight + WEIGHT_TOLERANCE_G,
                    age=age_on(profile.birth_date, today),
                    gender=profile.gender,
                    height_mm=profile.height_mm,
                )
            )
        return users

    async def async_erase(self, subentry_ids: set[str], include_scales: bool) -> list[str]:
        """Erase recorded weigh-ins and return the entity ids that were cleared.

        Clears the sensors' history and long-term statistics, their current
        values, and the weights learned for the chosen profiles (the scale
        then expects each person at the weight in their profile again).
        Profiles, settings and pairing are kept.
        """
        registry = er.async_get(self.hass)
        entity_ids = [
            entity.entity_id
            for entity in er.async_entries_for_config_entry(registry, self.entry.entry_id)
            if entity.config_subentry_id in subentry_ids
            or (include_scales and entity.config_subentry_id is None)
        ]

        for subentry_id in subentry_ids:
            self._last_weights.pop(subentry_id, None)
        await self._store.async_save(self._last_weights)
        self._dirty = False

        async_dispatcher_send(self.hass, SIGNAL_ERASED, set(entity_ids))

        if entity_ids and "recorder" in self.hass.config.components:
            from homeassistant.components.recorder import get_instance

            await self.hass.services.async_call(
                "recorder",
                "purge_entities",
                {"entity_id": entity_ids, "keep_days": 0},
                blocking=True,
            )
            get_instance(self.hass).async_clear_statistics(entity_ids)

        _LOGGER.info("Erased the recorded data of %s", ", ".join(entity_ids) or "nothing")
        return entity_ids

    @property
    def known_scales(self) -> list[str]:
        """MAC addresses (``aa:bb:..``) of scales registered to this entry."""
        registry = dr.async_get(self.hass)
        return [
            identifier
            for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN and not identifier.startswith(profile_device_id(""))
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
        suffix = mac.replace(":", "")[-6:]
        for wanted, future in self._checkin_waiters:
            if wanted == suffix and not future.done():
                future.set_result(mac)

    async def async_wait_for_scale(self, mac_suffix: str, timeout: float) -> str | None:
        """Wait for a scale whose MAC ends in ``mac_suffix`` to check in.

        Scales name their setup network after the last 6 hex digits of their
        MAC address ("Aria 0A1B2C"), which is all we know while pairing.
        """
        future: asyncio.Future[str] = self.hass.loop.create_future()
        waiter = (mac_suffix.lower(), future)
        self._checkin_waiters.append(waiter)
        try:
            async with asyncio.timeout(timeout):
                return await future
        except TimeoutError:
            return None
        finally:
            self._checkin_waiters.remove(waiter)

    @callback
    def async_handle_upload(self, request: UploadRequest) -> bytes:
        """Process an upload and return the response to send to the scale."""
        now = time.time()
        mac = format_scale_mac(request.mac)
        self.async_ensure_scale(mac, request.firmware_version)

        latest = Reading(None, None)
        latest_per_profile: dict[str, Reading] = {}
        for measurement in request.measurements:
            measured_at = datetime.fromtimestamp(request.measured_at(measurement, now), UTC)
            profile = self.profiles.get(measurement.user_id) if measurement.user_id else None
            self.hass.bus.async_fire(
                EVENT_MEASUREMENT,
                {
                    "mac": mac,
                    "user": profile.name if profile else None,
                    "profile_id": profile.subentry_id if profile else None,
                    "weight_kg": measurement.weight_kg,
                    "body_fat_percent": measurement.body_fat_percent,
                    "impedance": measurement.impedance,
                    "measured_at": measured_at.isoformat(),
                },
            )
            _keep_newest(latest, measurement, measured_at)
            if profile is not None:
                _keep_newest(
                    latest_per_profile.setdefault(profile.subentry_id, Reading(None, None)),
                    measurement,
                    measured_at,
                )
            elif measurement.user_id:
                _LOGGER.warning(
                    "Weigh-in for unknown user id %s recorded as a guest",
                    measurement.user_id,
                )

        for subentry_id, reading in latest_per_profile.items():
            self._remember_weight(subentry_id, reading)
            async_dispatcher_send(self.hass, signal_profile_update(subentry_id), reading)

        scale_reading = ScaleReading(
            measurement=latest.measurement,
            measured_at=latest.measured_at,
            mac=mac,
            battery_percent=request.battery_percent,
            firmware_version=request.firmware_version,
        )
        async_dispatcher_send(self.hass, signal_scale_update(mac), scale_reading)

        unit = SCALE_UNITS[self.entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)]
        return build_upload_response(
            timestamp=int(time.time()),
            unit=unit,
            users=self.scale_users(dt_util.now().date()),
        )

    @callback
    def _remember_weight(self, subentry_id: str, reading: Reading) -> None:
        assert reading.measurement is not None and reading.measured_at is not None
        previous = self._last_weights.get(subentry_id)
        timestamp = reading.measured_at.timestamp()
        if previous and previous["measured_at"] >= timestamp:
            return
        profile = next(p for p in self.profiles.values() if p.subentry_id == subentry_id)
        self._last_weights[subentry_id] = {
            "weight_g": reading.measurement.weight_g,
            "measured_at": timestamp,
            "profile_weight_g": profile.initial_weight_g,
        }
        self._dirty = True
        self._store.async_delay_save(self._data_to_save, 1)

    @callback
    def _data_to_save(self) -> dict[str, dict[str, Any]]:
        self._dirty = False
        return self._last_weights


def _keep_newest(reading: Reading, measurement: Measurement, measured_at: datetime) -> None:
    if reading.measured_at is None or measured_at > reading.measured_at:
        reading.measurement = measurement
        reading.measured_at = measured_at
