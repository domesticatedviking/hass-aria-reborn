"""Config flow for Aria Reborn."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
import voluptuous as vol

from .const import CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT, DOMAIN, SCALE_UNITS


def _schema(default: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_SCALE_UNIT, default=default): SelectSelector(
                SelectSelectorConfig(
                    options=list(SCALE_UNITS),
                    translation_key=CONF_SCALE_UNIT,
                    mode=SelectSelectorMode.LIST,
                )
            )
        }
    )


class AriaRebornConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the integration; scales are discovered when they first upload."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            return self.async_create_entry(title="Fitbit Aria", data={}, options=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema(DEFAULT_SCALE_UNIT))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> AriaRebornOptionsFlow:
        """Return the options flow."""
        return AriaRebornOptionsFlow()


class AriaRebornOptionsFlow(OptionsFlow):
    """Change the units shown on the scale's display."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)
        return self.async_show_form(step_id="init", data_schema=_schema(current))
