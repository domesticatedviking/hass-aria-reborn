"""Config flow for Aria Reborn."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.util.unit_system import METRIC_SYSTEM
import voluptuous as vol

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
    GENDERS,
    SCALE_UNITS,
    SUBENTRY_PROFILE,
)
from .protocol import USER_NAME_LENGTH

# Form fields; the stored values are always grams and millimetres.
CONF_HEIGHT = "height"
CONF_WEIGHT = "weight"

GRAMS_PER_LB = 453.59237
MM_PER_INCH = 25.4


def _unit_schema(default: str) -> vol.Schema:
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
        return self.async_show_form(step_id="user", data_schema=_unit_schema(DEFAULT_SCALE_UNIT))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> AriaRebornOptionsFlow:
        """Return the options flow."""
        return AriaRebornOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """User profiles are added as subentries."""
        return {SUBENTRY_PROFILE: ProfileSubentryFlow}


class AriaRebornOptionsFlow(OptionsFlow):
    """Change the units shown on the scale's display."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)
        return self.async_show_form(step_id="init", data_schema=_unit_schema(current))


class ProfileSubentryFlow(ConfigSubentryFlow):
    """Add or edit a person who uses the scale."""

    @property
    def _metric(self) -> bool:
        return self.hass.config.units is METRIC_SYSTEM

    def _schema(self) -> vol.Schema:
        metric = self._metric
        return vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(),
                vol.Optional(CONF_SCALE_NAME): TextSelector(),
                vol.Required(CONF_BIRTH_DATE): DateSelector(),
                vol.Required(CONF_GENDER): SelectSelector(
                    SelectSelectorConfig(
                        options=list(GENDERS),
                        translation_key=CONF_GENDER,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_HEIGHT): NumberSelector(
                    NumberSelectorConfig(
                        min=50 if metric else 20,
                        max=250 if metric else 100,
                        step=1 if metric else 0.5,
                        unit_of_measurement="cm" if metric else "in",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(CONF_WEIGHT): NumberSelector(
                    NumberSelectorConfig(
                        min=5 if metric else 10,
                        max=250 if metric else 550,
                        step=0.1,
                        unit_of_measurement="kg" if metric else "lb",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )

    def _to_storage(self, user_input: dict[str, Any]) -> dict[str, Any]:
        metric = self._metric
        height, weight = user_input[CONF_HEIGHT], user_input[CONF_WEIGHT]
        return {
            CONF_SCALE_NAME: user_input.get(CONF_SCALE_NAME, "").strip(),
            CONF_BIRTH_DATE: user_input[CONF_BIRTH_DATE],
            CONF_GENDER: user_input[CONF_GENDER],
            CONF_HEIGHT_MM: round(height * 10 if metric else height * MM_PER_INCH),
            CONF_WEIGHT_G: round(weight * 1000 if metric else weight * GRAMS_PER_LB),
        }

    def _to_form(self, title: str, data: dict[str, Any]) -> dict[str, Any]:
        metric = self._metric
        height, weight = data[CONF_HEIGHT_MM], data[CONF_WEIGHT_G]
        return {
            CONF_NAME: title,
            CONF_SCALE_NAME: data.get(CONF_SCALE_NAME, ""),
            CONF_BIRTH_DATE: data[CONF_BIRTH_DATE],
            CONF_GENDER: data[CONF_GENDER],
            CONF_HEIGHT: height / 10 if metric else round(height / MM_PER_INCH * 2) / 2,
            CONF_WEIGHT: round(weight / 1000 if metric else weight / GRAMS_PER_LB, 1),
        }

    def _validate(self, user_input: dict[str, Any], editing: str | None) -> dict[str, str]:
        errors: dict[str, str] = {}
        name = user_input[CONF_NAME].strip()
        if not name:
            errors[CONF_NAME] = "name_required"
        elif any(
            sub.title.casefold() == name.casefold()
            for sub in self._get_entry().subentries.values()
            if sub.subentry_type == SUBENTRY_PROFILE and sub.subentry_id != editing
        ):
            errors[CONF_NAME] = "name_exists"
        scale_name = user_input.get(CONF_SCALE_NAME, "").strip() or name
        if len(scale_name) > USER_NAME_LENGTH or not scale_name.isascii():
            errors[CONF_SCALE_NAME] = "invalid_scale_name"
        if date.fromisoformat(user_input[CONF_BIRTH_DATE]) >= date.today():
            errors[CONF_BIRTH_DATE] = "invalid_birth_date"
        return errors

    def _next_user_id(self) -> int:
        used = [
            sub.data[CONF_USER_ID]
            for sub in self._get_entry().subentries.values()
            if sub.subentry_type == SUBENTRY_PROFILE
        ]
        return max(used, default=0) + 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a user profile."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (errors := self._validate(user_input, editing=None)):
                return self.async_create_entry(
                    title=user_input[CONF_NAME].strip(),
                    data={CONF_USER_ID: self._next_user_id(), **self._to_storage(user_input)},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(self._schema(), user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a user profile."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            if not (errors := self._validate(user_input, editing=subentry.subentry_id)):
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    title=user_input[CONF_NAME].strip(),
                    data={
                        CONF_USER_ID: subentry.data[CONF_USER_ID],
                        **self._to_storage(user_input),
                    },
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                self._schema(), user_input or self._to_form(subentry.title, dict(subentry.data))
            ),
            errors=errors,
        )
