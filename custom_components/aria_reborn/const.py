"""Constants for the Aria Reborn integration."""

from __future__ import annotations

from typing import Final

from .protocol import Unit

DOMAIN: Final = "aria_reborn"

CONF_SCALE_UNIT: Final = "scale_unit"
# Addresses of reverse proxies, other than the apps, allowed to relay the scale.
CONF_RELAY_SOURCES: Final = "relay_sources"
DEFAULT_SCALE_UNIT: Final = "kg"

SCALE_UNITS: Final[dict[str, Unit]] = {
    "kg": Unit.KILOGRAMS,
    "lb": Unit.POUNDS,
    "st": Unit.STONE,
}

EVENT_MEASUREMENT: Final = f"{DOMAIN}_measurement"
SIGNAL_NEW_SCALE: Final = f"{DOMAIN}_new_scale"
# Sent with the entity ids whose values were erased.
SIGNAL_ERASED: Final = f"{DOMAIN}_erased"
DATA_VIEWS_REGISTERED: Final = f"{DOMAIN}_views_registered"


def signal_scale_update(mac: str) -> str:
    """Return the dispatcher signal for updates from one scale."""
    return f"{DOMAIN}_update_{mac}"


SUBENTRY_PROFILE: Final = "profile"

CONF_USER_ID: Final = "user_id"
CONF_SCALE_NAME: Final = "scale_name"
CONF_BIRTH_DATE: Final = "birth_date"
CONF_GENDER: Final = "gender"
CONF_HEIGHT_MM: Final = "height_mm"
CONF_WEIGHT_G: Final = "weight_g"

GENDERS: Final = ("female", "male")

# The scale credits a weigh-in to a profile when it falls within this many
# grams of the profile's last known weight.
WEIGHT_TOLERANCE_G: Final = 4000

STORAGE_VERSION: Final = 1


def signal_profile_update(subentry_id: str) -> str:
    """Return the dispatcher signal for new weigh-ins of one user profile."""
    return f"{DOMAIN}_profile_{subentry_id}"


def profile_device_id(subentry_id: str) -> str:
    """Return the device identifier of a user profile."""
    return f"profile_{subentry_id}"


# The Aria Reborn Wi-Fi Bridge add-on's API; it shares the host network with Home Assistant.
BRIDGE_URL: Final = "http://127.0.0.1:8732"
