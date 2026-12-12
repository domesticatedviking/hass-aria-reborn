"""Constants for the Aria Reborn integration."""

from __future__ import annotations

from typing import Final

from .protocol import Unit

DOMAIN: Final = "aria_reborn"

CONF_SCALE_UNIT: Final = "scale_unit"
DEFAULT_SCALE_UNIT: Final = "kg"

SCALE_UNITS: Final[dict[str, Unit]] = {
    "kg": Unit.KILOGRAMS,
    "lb": Unit.POUNDS,
    "st": Unit.STONE,
}

EVENT_MEASUREMENT: Final = f"{DOMAIN}_measurement"
SIGNAL_NEW_SCALE: Final = f"{DOMAIN}_new_scale"
DATA_VIEWS_REGISTERED: Final = f"{DOMAIN}_views_registered"


def signal_scale_update(mac: str) -> str:
    """Return the dispatcher signal for updates from one scale."""
    return f"{DOMAIN}_update_{mac}"
