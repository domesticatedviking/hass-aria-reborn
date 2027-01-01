"""Config flow for Aria Reborn."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util.unit_system import METRIC_SYSTEM
import voluptuous as vol

from .bridge_client import (
    PAIRING_BUSY_STATES,
    PAIRING_FINISHED_STATES,
    BridgeClient,
    BridgeUnavailable,
)
from .const import (
    CONF_BIRTH_DATE,
    CONF_GENDER,
    CONF_HEIGHT_MM,
    CONF_RELAY_SOURCES,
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
from .relay import async_get_guard, parse_networks

# Pairing: how long to look for a scale in setup mode, and to wait for it to
# check in afterwards.
PAIR_SEARCH_TIMEOUT = 120
PAIR_CHECKIN_TIMEOUT = 120
PAIR_POLL_INTERVAL = 2

CONF_PAIR_TARGET = "pair_target"

# Choosing the bridge's Wi-Fi adapters.
CONF_ADAPTER = "interface"
CONF_PAIRING_ADAPTER = "pairing_interface"

# Erasing weigh-ins.
CONF_ERASE_PEOPLE = "people"
CONF_ERASE_SCALE = "scale"
CONF_CONFIRM = "confirm"

# The date of birth is entered as three fields and stored as one ISO date.
CONF_BIRTH_YEAR = "birth_year"
CONF_BIRTH_MONTH = "birth_month"
CONF_BIRTH_DAY = "birth_day"


def _birth_date(user_input: dict[str, Any]) -> date:
    """Build the date of birth from the form; ValueError if it doesn't exist."""
    return date(
        int(user_input[CONF_BIRTH_YEAR]),
        int(user_input[CONF_BIRTH_MONTH]),
        int(user_input[CONF_BIRTH_DAY]),
    )


CONF_SSID = "ssid"

# Form fields; the stored values are always grams and millimetres.
CONF_HEIGHT = "height"
CONF_WEIGHT = "weight"

REQUIRED_PROFILE_FIELDS = (
    CONF_BIRTH_YEAR,
    CONF_BIRTH_MONTH,
    CONF_BIRTH_DAY,
    CONF_GENDER,
    CONF_HEIGHT,
    CONF_WEIGHT,
)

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


def _adapter_label(info: dict[str, Any], name: str | None) -> str:
    adapter = next((a for a in info["adapters"] if a["name"] == name), None)
    return adapter["label"] if adapter else (name or "none")


def _adapter_options(
    info: dict[str, Any],
) -> tuple[list[SelectOptionDict], list[SelectOptionDict]]:
    """Dropdown entries for the network and pairing adapters."""
    usable = [
        {
            **a,
            "label": a["label"]
            + (" (Wi-Fi set up for Home Assistant)" if a.get("reserved") else ""),
        }
        for a in info["adapters"]
        if a["usable"]
    ]
    app = info["app_setting"]
    active = info["active"]
    choice = info["choice"]

    if app["interface"] == "auto":
        network_app = "Automatic"
        if choice["interface"] == "app":
            network_app += f" (now {active['interface'] or 'no adapter available'})"
    else:
        network_app = f"The app's setting ({app['interface']})"
    network = [SelectOptionDict(value="app", label=network_app)]
    network += [SelectOptionDict(value=a["mac"], label=a["label"]) for a in usable]

    setting = app["pairing_interface"]
    if setting == "auto":
        pairing_app = "Automatic"
        if choice["pairing_interface"] == "app":
            pairing_app += f" (now {active['pairing_interface'] or 'the same adapter'})"
    elif setting.lower() == "none":
        pairing_app = "The app's setting (the same adapter)"
    else:
        pairing_app = f"The app's setting ({setting})"
    pairing = [
        SelectOptionDict(value="app", label=pairing_app),
        SelectOptionDict(value="same", label="The same adapter as the network"),
    ]
    pairing += [SelectOptionDict(value=a["mac"], label=a["label"]) for a in usable]

    # Keep a saved choice selectable even if that adapter is gone for now.
    for options, key in ((network, "interface"), (pairing, "pairing_interface")):
        value = choice[key]
        if value not in {o["value"] for o in options}:
            options.append(SelectOptionDict(value=value, label=f"{value} (not available)"))
    return network, pairing


def _adapter_summary(info: dict[str, Any]) -> dict[str, str]:
    """Placeholders describing the bridge's adapters."""
    active = info["active"]
    unavailable = [f"- {a['label']}: {a['problem']}" for a in info["adapters"] if not a["usable"]]
    status = info.get("error") or ""
    if info.get("notes"):
        status = " ".join([*info["notes"], status]).strip()
    return {
        "network": _adapter_label(info, active["interface"]),
        "pairing": (
            _adapter_label(info, active["pairing_interface"])
            if active["pairing_interface"]
            else "the same adapter"
        ),
        "status": status or "The network is running.",
        "unavailable": "\n".join(unavailable) or "None.",
    }


def nginx_relay_snippet(path: str) -> str:
    """An nginx location that relays the scale's requests to the relay path."""
    return (
        "location ~ ^/scale/(upload|register|validate)$ {\n"
        f"    rewrite ^ {path}$uri break;\n"
        "    proxy_pass http://HOME-ASSISTANT:8123;\n"
        "}"
    )


# Choosing the scales allowed on the bridge's network.
CONF_KEEP_SCALES = "keep"
CONF_LEARN = "learn"


def _when(timestamp: Any) -> str:
    if not timestamp:
        return "never"
    return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M")


def _scale_label(scale: dict[str, Any]) -> str:
    added, seen = _when(scale.get("added")), _when(scale.get("last_seen"))
    return f"{scale['mac']} (added {added}, last weigh-in {seen})"


def _scales_summary(info: dict[str, Any]) -> dict[str, str]:
    """Placeholders describing the allowed scales and the firewall."""
    scales = info["scales"]
    allowed = ", ".join(s["mac"] for s in scales["allowed"]) or "none yet"
    if not scales["allowed"]:
        learning = "The next device to send a weigh-in will be allowed, and then no other."
    elif scales["learning"]:
        learning = (
            f"Until {_when(scales.get('learn_until'))}, the next new scale to send a weigh-in "
            "will be added."
        )
    else:
        learning = "Other devices are turned away."
    firewall = info["firewall"]
    if firewall.get("active"):
        firewall_text = f"On ({firewall.get('backend')})."
    elif firewall.get("error"):
        firewall_text = f"**Not working**, so the scale's network is off: {firewall['error']}"
    else:
        firewall_text = "Off while the scale's network isn't running."
    return {
        "allowed": allowed,
        "learning": learning,
        "firewall": firewall_text,
        "relay": "Yes" if scales.get("relay") else "Not yet; it arrives within two minutes",
    }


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
    """Display units, and pairing scales through the Aria Reborn Wi-Fi Bridge add-on."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self._pair_ssid: str | None = None
        self._pair_password: str | None = None
        self._network_name = ""
        self._pair_task: asyncio.Task[tuple[str, dict[str, str]]] | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose what to do."""
        return self.async_show_menu(
            step_id="init", menu_options=["units", "pair", "adapters", "scales", "relay", "erase"]
        )

    async def async_step_units(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the units shown on the scale's display."""
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        current = self.config_entry.options.get(CONF_SCALE_UNIT, DEFAULT_SCALE_UNIT)
        return self.async_show_form(step_id="units", data_schema=_unit_schema(current))

    async def async_step_adapters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which Wi-Fi adapters the bridge uses."""
        client = BridgeClient(self.hass)
        if user_input is not None:
            try:
                info = await client.set_adapters(
                    user_input[CONF_ADAPTER], user_input[CONF_PAIRING_ADAPTER]
                )
            except BridgeUnavailable as err:
                return self.async_abort(
                    reason="adapters_rejected", description_placeholders={"message": str(err)}
                )
            if info.get("error") or not info.get("running"):
                return self.async_abort(
                    reason="adapters_failed",
                    description_placeholders={
                        **_adapter_summary(info),
                        "message": info.get("error") or "see the app's log.",
                    },
                )
            return self.async_abort(
                reason="adapters_saved", description_placeholders=_adapter_summary(info)
            )

        try:
            info = await client.adapters()
        except BridgeUnavailable as err:
            if err.status == 404:
                return self.async_abort(reason="bridge_outdated")
            return self.async_abort(reason="bridge_not_found")

        network_options, pairing_options = _adapter_options(info)
        choice = info["choice"]
        schema = vol.Schema(
            {
                vol.Required(CONF_ADAPTER, default=choice["interface"]): SelectSelector(
                    SelectSelectorConfig(options=network_options, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required(
                    CONF_PAIRING_ADAPTER, default=choice["pairing_interface"]
                ): SelectSelector(
                    SelectSelectorConfig(options=pairing_options, mode=SelectSelectorMode.DROPDOWN)
                ),
            }
        )
        return self.async_show_form(
            step_id="adapters",
            data_schema=schema,
            description_placeholders=_adapter_summary(info),
        )

    async def async_step_scales(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose which scales may use the bridge's network."""
        client = BridgeClient(self.hass)
        if user_input is not None:
            try:
                info = await client.set_scales(
                    list(user_input.get(CONF_KEEP_SCALES, [])), bool(user_input.get(CONF_LEARN))
                )
            except BridgeUnavailable as err:
                return self.async_abort(
                    reason="adapters_rejected", description_placeholders={"message": str(err)}
                )
            return self.async_abort(
                reason="scales_saved", description_placeholders=_scales_summary(info)
            )
        try:
            info = await client.scales()
        except BridgeUnavailable as err:
            if err.status == 404:
                return self.async_abort(reason="bridge_outdated")
            return self.async_abort(reason="bridge_not_found")
        allowed = info["scales"]["allowed"]
        options = [
            SelectOptionDict(value=scale["mac"], label=_scale_label(scale)) for scale in allowed
        ]
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_KEEP_SCALES, default=[scale["mac"] for scale in allowed]
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options, multiple=True, mode=SelectSelectorMode.LIST
                    )
                ),
                vol.Optional(CONF_LEARN, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="scales", data_schema=schema, description_placeholders=_scales_summary(info)
        )

    async def async_step_relay(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the relay path, for a reverse proxy other than the apps."""
        errors: dict[str, str] = {}
        current = self.config_entry.options.get(CONF_RELAY_SOURCES, [])
        if user_input is not None:
            text = user_input.get(CONF_RELAY_SOURCES, "")
            try:
                networks = parse_networks(text)
            except ValueError:
                errors[CONF_RELAY_SOURCES] = "invalid_sources"
            else:
                if any(net.prefixlen == 0 for net in networks):
                    errors[CONF_RELAY_SOURCES] = "sources_too_wide"
                else:
                    return self.async_create_entry(
                        data={
                            **self.config_entry.options,
                            CONF_RELAY_SOURCES: [str(net) for net in networks],
                        }
                    )
            current = text
        guard = await async_get_guard(self.hass)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_RELAY_SOURCES,
                    default=current if isinstance(current, str) else ", ".join(current),
                ): TextSelector(TextSelectorConfig(multiline=True)),
            }
        )
        return self.async_show_form(
            step_id="relay",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "path": guard.path,
                "nginx": nginx_relay_snippet(guard.path),
                "host": "www.fitbit.com",
            },
        )

    async def async_step_erase(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Erase recorded weigh-ins, keeping profiles, settings and pairing."""
        if self.config_entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        hub = self.config_entry.runtime_data
        names = {p.subentry_id: p.name for p in hub.profiles.values()}

        errors: dict[str, str] = {}
        if user_input is not None:
            people = {s for s in user_input.get(CONF_ERASE_PEOPLE, []) if s in names}
            include_scale = bool(user_input.get(CONF_ERASE_SCALE))
            if not people and not include_scale:
                errors["base"] = "nothing_selected"
            elif not user_input.get(CONF_CONFIRM):
                errors[CONF_CONFIRM] = "confirm_required"
            else:
                await hub.async_erase(people, include_scale)
                erased = [names[s] for s in names if s in people]
                if include_scale:
                    erased.append("the scale")
                listed = " and ".join(
                    [", ".join(erased[:-1]), erased[-1]] if len(erased) > 1 else erased
                )
                return self.async_abort(
                    reason="erased", description_placeholders={"erased": listed}
                )

        fields: dict[Any, Any] = {}
        if names:
            fields[vol.Optional(CONF_ERASE_PEOPLE, default=list(names))] = SelectSelector(
                SelectSelectorConfig(
                    options=[SelectOptionDict(value=s, label=n) for s, n in names.items()],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            )
        fields[vol.Optional(CONF_ERASE_SCALE, default=True)] = BooleanSelector()
        fields[vol.Optional(CONF_CONFIRM, default=False)] = BooleanSelector()
        schema = vol.Schema(fields)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="erase", data_schema=schema, errors=errors)

    async def async_step_pair(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose which network to put the scale on."""
        try:
            status = await BridgeClient(self.hass).status()
        except BridgeUnavailable:
            return self.async_abort(reason="bridge_not_found")
        if status["pairing"]["state"] in PAIRING_BUSY_STATES:
            return self.async_abort(reason="pairing_busy")
        bridge_ssid = status["network"]["ssid"]

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_PAIR_TARGET] == "bridge":
                self._pair_ssid = self._pair_password = None
                self._network_name = bridge_ssid
                return await self.async_step_pair_ready()
            ssid = user_input.get(CONF_SSID, "").strip()
            if not ssid:
                errors[CONF_SSID] = "ssid_required"
            else:
                self._pair_ssid = self._network_name = ssid
                self._pair_password = user_input.get(CONF_PASSWORD, "")
                return await self.async_step_pair_ready()

        schema = vol.Schema(
            {
                vol.Required(CONF_PAIR_TARGET, default="bridge"): SelectSelector(
                    SelectSelectorConfig(
                        options=["bridge", "other"],
                        translation_key=CONF_PAIR_TARGET,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(CONF_SSID): TextSelector(),
                vol.Optional(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="pair",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            description_placeholders={"bridge_ssid": bridge_ssid},
            errors=errors,
        )

    async def async_step_pair_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tell the user to put the scale in setup mode."""
        if user_input is None:
            return self.async_show_form(
                step_id="pair_ready",
                data_schema=vol.Schema({}),
                description_placeholders={"network": self._network_name},
            )
        return await self.async_step_pair_progress()

    async def async_step_pair_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair while showing progress."""
        if self._pair_task is None:
            self._pair_task = self.hass.async_create_task(self._async_pair())
        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pair_progress",
                progress_action="pairing",
                progress_task=self._pair_task,
                description_placeholders={"network": self._network_name},
            )
        return self.async_show_progress_done(next_step_id="pair_result")

    async def async_step_pair_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show how pairing went."""
        assert self._pair_task is not None
        try:
            reason, placeholders = self._pair_task.result()
        except BridgeUnavailable as err:
            reason, placeholders = "pair_failed", {"message": str(err)}
        return self.async_abort(reason=reason, description_placeholders=placeholders)

    async def _async_pair(self) -> tuple[str, dict[str, str]]:
        client = BridgeClient(self.hass)
        await client.pair(self._pair_ssid, self._pair_password, timeout=PAIR_SEARCH_TIMEOUT)

        status: dict[str, Any] = {}
        async with asyncio.timeout(PAIR_SEARCH_TIMEOUT + 60):
            while True:
                await asyncio.sleep(PAIR_POLL_INTERVAL)
                status = (await client.status())["pairing"]
                if status["state"] in PAIRING_FINISHED_STATES:
                    break
        if status["state"] != "done":
            return "pair_failed", {"message": status.get("message") or status["state"]}

        scale = status.get("scale") or "the scale"
        placeholders = {"scale": scale, "network": self._network_name}
        if self._pair_ssid is not None:
            # On another network the scale reaches us only if DNS is set up.
            return "paired_other_network", placeholders

        hub = self.config_entry.runtime_data
        mac = await hub.async_wait_for_scale(scale[-6:], PAIR_CHECKIN_TIMEOUT)
        return ("paired" if mac else "paired_no_checkin"), placeholders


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
                # These fields are optional to the form so they start empty (a
                # required number field is pre-filled with its minimum);
                # _validate requires them. Separate date fields because the date
                # picker can't easily reach a birth year.
                vol.Optional(CONF_BIRTH_YEAR): NumberSelector(
                    NumberSelectorConfig(
                        min=1900, max=date.today().year, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(CONF_BIRTH_MONTH): SelectSelector(
                    SelectSelectorConfig(
                        options=[str(m) for m in range(1, 13)],
                        translation_key=CONF_BIRTH_MONTH,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_BIRTH_DAY): NumberSelector(
                    NumberSelectorConfig(min=1, max=31, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Optional(CONF_GENDER): SelectSelector(
                    SelectSelectorConfig(
                        options=list(GENDERS),
                        translation_key=CONF_GENDER,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Optional(CONF_HEIGHT): NumberSelector(
                    NumberSelectorConfig(
                        min=50 if metric else 20,
                        max=250 if metric else 100,
                        step=1 if metric else 0.5,
                        unit_of_measurement="cm" if metric else "in",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_WEIGHT): NumberSelector(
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
            CONF_BIRTH_DATE: _birth_date(user_input).isoformat(),
            CONF_GENDER: user_input[CONF_GENDER],
            CONF_HEIGHT_MM: round(height * 10 if metric else height * MM_PER_INCH),
            CONF_WEIGHT_G: round(weight * 1000 if metric else weight * GRAMS_PER_LB),
        }

    def _to_form(self, title: str, data: dict[str, Any]) -> dict[str, Any]:
        metric = self._metric
        height, weight = data[CONF_HEIGHT_MM], data[CONF_WEIGHT_G]
        born = date.fromisoformat(data[CONF_BIRTH_DATE])
        return {
            CONF_NAME: title,
            CONF_SCALE_NAME: data.get(CONF_SCALE_NAME, ""),
            CONF_BIRTH_YEAR: born.year,
            CONF_BIRTH_MONTH: str(born.month),
            CONF_BIRTH_DAY: born.day,
            CONF_GENDER: data[CONF_GENDER],
            CONF_HEIGHT: height / 10 if metric else round(height / MM_PER_INCH * 2) / 2,
            CONF_WEIGHT: round(weight / 1000 if metric else weight / GRAMS_PER_LB, 1),
        }

    def _validate(self, user_input: dict[str, Any], editing: str | None) -> dict[str, str]:
        errors: dict[str, str] = {
            key: "required" for key in REQUIRED_PROFILE_FIELDS if user_input.get(key) in (None, "")
        }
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
        if errors:
            return errors
        try:
            born = _birth_date(user_input)
        except ValueError:
            errors[CONF_BIRTH_DAY] = "invalid_day"
        else:
            if born >= date.today():
                errors[CONF_BIRTH_YEAR] = "invalid_birth_date"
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
