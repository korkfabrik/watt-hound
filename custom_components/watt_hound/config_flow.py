"""
Config flow for WattHound.

Step 1 – user:     pick the power sensor(s): one for the whole house, or one
                   per phase (e.g. the three of a Shelly 3EM), which are added up
Step 2 – timing:   measure_delay, clean_window, min_samples, max_samples
Step 3 – tracking: lights and switches (optionally only from some
                   integrations), entities picked by hand (optionally only
                   those), excluded entities

Options: everything above, plus sub-meters (measuring points below the house
meter) and, in a second step, the meter each sub-meter hangs off.
"""
from __future__ import annotations

from collections import Counter
from typing import Any

import probatio as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.loader import Integration, async_get_integrations

from .const import (
    CAL_LEVELS_ALL,
    CAL_LEVELS_FULL,
    CONF_CAL_AUTOMATIONS,
    CONF_CAL_ENTITIES,
    CONF_CAL_LEVELS,
    CONF_CLEAN_WINDOW,
    CONF_ENERGY_MIN_CONFIDENCE,
    CONF_EXCLUDED_ENTITIES,
    CONF_HISTORY_DAYS,
    CONF_INCLUDED_ENTITIES,
    CONF_LIGHT_INTEGRATIONS,
    CONF_ONLY_INCLUDED,
    CONF_SWITCH_INTEGRATIONS,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_PARENTS,
    CONF_POWER_SENSOR,
    CONF_SUB_METERS,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    CONF_VALIDATE_METERED,
    CONF_WATCHDOG,
    CONF_WD_DURATION,
    CONF_WD_ENABLED,
    CONF_WD_EVENING,
    CONF_WD_MORNING,
    CONF_WD_NIGHT_END,
    CONF_WD_NIGHT_START,
    CONF_WD_RISE,
    CONF_WD_THRESHOLD,
    DEFAULT_CLEAN_WINDOW,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_MEASURE_DELAY,
    DEFAULT_MIN_SAMPLES,
    DOMAIN,
    WD_DEFAULTS,
    power_sensors,
)

VALID_UNITS = ("W", "kW")


# ----------------------------------------------------------------------
# Shared schema / validation helpers
# ----------------------------------------------------------------------


def _timing_schema(cur: dict[str, Any]) -> dict:
    return {
        vol.Required(
            CONF_MEASURE_DELAY, default=cur.get(CONF_MEASURE_DELAY, DEFAULT_MEASURE_DELAY)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=30, step=0.5, unit_of_measurement="s",
                mode=selector.NumberSelectorMode.BOX,
            )
        ),
        vol.Required(
            CONF_CLEAN_WINDOW, default=cur.get(CONF_CLEAN_WINDOW, DEFAULT_CLEAN_WINDOW)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=2, max=60, step=1, unit_of_measurement="s",
                mode=selector.NumberSelectorMode.BOX,
            )
        ),
        vol.Required(
            CONF_MIN_SAMPLES, default=cur.get(CONF_MIN_SAMPLES, DEFAULT_MIN_SAMPLES)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=20, step=1, mode=selector.NumberSelectorMode.BOX,
            )
        ),
        vol.Required(
            CONF_MAX_SAMPLES, default=cur.get(CONF_MAX_SAMPLES, DEFAULT_MAX_SAMPLES)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=5, max=100, step=1, mode=selector.NumberSelectorMode.BOX,
            )
        ),
    }


async def _integration_options(
    hass: HomeAssistant, domain: str, selected: list[str]
) -> list[selector.SelectOptionDict]:
    """Integrations that have lights/switches here, e.g. "Shelly (12)"."""
    counts = Counter(
        e.platform for e in er.async_get(hass).entities.values()
        if e.domain == domain and e.entity_category is None and e.disabled_by is None
    )
    for platform in selected:
        counts.setdefault(platform, 0)
    integrations = await async_get_integrations(hass, list(counts))
    options = []
    for platform, n in counts.items():
        integration = integrations.get(platform)
        name = integration.name if isinstance(integration, Integration) else platform
        options.append(selector.SelectOptionDict(value=platform, label=f"{name} ({n})"))
    return sorted(options, key=lambda o: o["label"].lower())


async def _tracking_schema(hass: HomeAssistant, cur: dict[str, Any]) -> dict:
    schema: dict = {
        vol.Required(CONF_TRACK_LIGHTS, default=cur.get(CONF_TRACK_LIGHTS, True)): bool,
    }
    for domain, track, key in (
        ("light", None, CONF_LIGHT_INTEGRATIONS),
        ("switch", CONF_TRACK_SWITCHES, CONF_SWITCH_INTEGRATIONS),
    ):
        if track is not None:
            schema[vol.Required(track, default=cur.get(track, True))] = bool
        selected = list(cur.get(key) or [])
        options = await _integration_options(hass, domain, selected)
        if options:
            schema[vol.Optional(key, default=selected)] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options, multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
    schema.update({
        vol.Optional(
            CONF_INCLUDED_ENTITIES, default=cur.get(CONF_INCLUDED_ENTITIES, [])
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["light", "switch"], multiple=True)
        ),
        vol.Required(CONF_ONLY_INCLUDED, default=cur.get(CONF_ONLY_INCLUDED, False)): bool,
        vol.Required(
            CONF_VALIDATE_METERED, default=cur.get(CONF_VALIDATE_METERED, False)
        ): bool,
        vol.Optional(
            CONF_EXCLUDED_ENTITIES, default=cur.get(CONF_EXCLUDED_ENTITIES, [])
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["light", "switch"], multiple=True)
        ),
    })
    return schema


def _watchdog_schema(cur: dict[str, Any]) -> dict:
    """Section with the settings of the base load watchdog.

    The section needs all values as its own default: the frontend takes that
    one and then ignores the defaults of the fields inside.
    """
    stored = {**WD_DEFAULTS, **(cur.get(CONF_WATCHDOG) or {})}
    values = {k: stored[k] for k in WD_DEFAULTS}

    def box(low: int, high: int, unit: str) -> selector.NumberSelector:
        return selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=low, max=high, step=1, unit_of_measurement=unit,
                mode=selector.NumberSelectorMode.BOX,
            )
        )

    fields = {
        CONF_WD_ENABLED: selector.BooleanSelector(),
        CONF_WD_THRESHOLD: box(10, 5000, "W"),
        CONF_WD_DURATION: box(15, 240, "min"),
        CONF_WD_NIGHT_START: selector.TimeSelector(),
        CONF_WD_NIGHT_END: selector.TimeSelector(),
        CONF_WD_MORNING: selector.TimeSelector(),
        CONF_WD_EVENING: selector.TimeSelector(),
        CONF_WD_RISE: box(5, 1000, "W"),
    }
    return {
        vol.Optional(CONF_WATCHDOG, default=values): section(
            vol.Schema({vol.Required(k, default=values[k]): sel for k, sel in fields.items()}),
            {"collapsed": False},
        )
    }


def _validate_watchdog(user_input: dict[str, Any]) -> dict[str, str]:
    cfg = user_input.get(CONF_WATCHDOG) or {}
    if cfg and cfg[CONF_WD_NIGHT_START] == cfg[CONF_WD_NIGHT_END]:
        return {"base": "night_is_empty"}
    return {}


def _normalise(user_input: dict[str, Any]) -> dict[str, Any]:
    """NumberSelector returns floats – store integers where integers are meant."""
    out = dict(user_input)
    for key in (
        CONF_MIN_SAMPLES, CONF_MAX_SAMPLES, CONF_CLEAN_WINDOW, CONF_HISTORY_DAYS,
        CONF_ENERGY_MIN_CONFIDENCE,
    ):
        if key in out:
            out[key] = int(out[key])
    if CONF_MEASURE_DELAY in out:
        out[CONF_MEASURE_DELAY] = float(out[CONF_MEASURE_DELAY])
    return out


def _validate_timing(user_input: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    delay = user_input[CONF_MEASURE_DELAY]
    window = user_input[CONF_CLEAN_WINDOW]
    if delay <= 0:
        errors[CONF_MEASURE_DELAY] = "must_be_positive"
    if window <= 0:
        errors[CONF_CLEAN_WINDOW] = "must_be_positive"
    elif window < delay:
        errors[CONF_CLEAN_WINDOW] = "window_smaller_than_delay"
    return errors


def _power_schema(default: list[str] | None = None) -> dict:
    key = (
        vol.Required(CONF_POWER_SENSOR)
        if default is None
        else vol.Required(CONF_POWER_SENSOR, default=default)
    )
    return {
        key: selector.EntitySelector(
            selector.EntitySelectorConfig(domain="sensor", multiple=True)
        )
    }


def _validate_power_sensors(hass: HomeAssistant, sensors: list[str]) -> dict[str, str]:
    if not sensors:
        return {CONF_POWER_SENSOR: "sensor_not_found"}
    for sensor_id in sensors:
        if (err := _validate_power_sensor(hass, sensor_id)) is not None:
            return {CONF_POWER_SENSOR: err}
    return {}


def _validate_power_sensor(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is None:
        return "sensor_not_found"
    if state.state in ("unavailable", "unknown"):
        return "sensor_unavailable"
    try:
        float(state.state)
    except ValueError:
        return "sensor_not_numeric"
    unit = state.attributes.get("unit_of_measurement")
    if unit is not None and unit not in VALID_UNITS:
        return "sensor_wrong_unit"
    return None


# ----------------------------------------------------------------------
# Config flow
# ----------------------------------------------------------------------


class PowerLearnerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            sensors = power_sensors(user_input)
            errors = _validate_power_sensors(self.hass, sensors)
            if not errors:
                # One entry per meter: a sensor may only be used once
                for entry in self._async_current_entries(include_ignore=False):
                    if set(sensors) & set(power_sensors({**entry.data, **entry.options})):
                        return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(",".join(sorted(sensors)))
                self._abort_if_unique_id_configured()
                self._data[CONF_POWER_SENSOR] = sensors
                return await self.async_step_timing()

        return self.async_show_form(
            step_id="user", data_schema=vol.Schema(_power_schema()), errors=errors
        )

    async def async_step_timing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _normalise(user_input)
            errors = _validate_timing(user_input)
            if not errors:
                self._data.update(user_input)
                return await self.async_step_tracking()

        return self.async_show_form(
            step_id="timing",
            data_schema=vol.Schema(_timing_schema(user_input or {})),
            errors=errors,
        )

    async def async_step_tracking(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            sensors = self._data[CONF_POWER_SENSOR]
            title = sensors[0] if len(sensors) == 1 else f"{len(sensors)} phases"
            return self.async_create_entry(title=f"WattHound ({title})", data=self._data)

        return self.async_show_form(
            step_id="tracking", data_schema=vol.Schema(await _tracking_schema(self.hass, {}))
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PowerLearnerOptionsFlow()


class PowerLearnerOptionsFlow(OptionsFlow):
    """Allow editing settings after initial setup."""

    def __init__(self) -> None:
        self._input: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _normalise(user_input)
            errors = _validate_power_sensors(self.hass, power_sensors(user_input))
            errors.update(_validate_timing(user_input))
            errors.update(_validate_sub_meters(self.hass, user_input))
            errors.update(_validate_watchdog(user_input))
            if not errors:
                self._input = user_input
                if user_input.get(CONF_SUB_METERS):
                    return await self.async_step_parents()
                return self.async_create_entry(data={**user_input, CONF_PARENTS: {}})

        current = {**self.config_entry.data, **self.config_entry.options}
        if user_input is not None:
            current.update(user_input)

        schema = vol.Schema(
            {
                **_power_schema(power_sensors(current)),
                **_timing_schema(current),
                **(await _tracking_schema(self.hass, current)),
                vol.Required(
                    CONF_HISTORY_DAYS,
                    default=current.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=365, step=1, unit_of_measurement="d",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_CAL_ENTITIES, default=current.get(CONF_CAL_ENTITIES, [])
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["light", "switch"], multiple=True)
                ),
                vol.Optional(
                    CONF_CAL_AUTOMATIONS, default=current.get(CONF_CAL_AUTOMATIONS, [])
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="automation", multiple=True)
                ),
                vol.Required(
                    CONF_CAL_LEVELS, default=current.get(CONF_CAL_LEVELS, CAL_LEVELS_FULL)
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[CAL_LEVELS_FULL, CAL_LEVELS_ALL],
                        translation_key=CONF_CAL_LEVELS,
                    )
                ),
                vol.Optional(
                    CONF_SUB_METERS, default=current.get(CONF_SUB_METERS, [])
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", multiple=True)
                ),
                vol.Required(
                    CONF_ENERGY_MIN_CONFIDENCE,
                    default=current.get(CONF_ENERGY_MIN_CONFIDENCE, 0),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=100, step=1, unit_of_measurement="%",
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                **_watchdog_schema(current),
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors,
            description_placeholders={"timing": self._timing_hint()},
        )

    def _timing_hint(self) -> str:
        """Last suggestion of *Check timing*, shown above the settings."""
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        timing = getattr(coordinator, "timing_suggestion", None)
        if not timing:
            return ""
        if (self.hass.config.language or "").startswith("de"):
            return (
                f"**Zeitprüfung:** Messverzögerung {timing['delay']:g} s, "
                f"Messfenster {timing['window']} s "
                f"(aus {timing['events']} Schaltvorgängen, 90 % innerhalb {timing['p90']:.1f} s)."
            )
        return (
            f"**Timing check:** measure delay {timing['delay']:g} s, "
            f"clean window {timing['window']} s "
            f"(from {timing['events']} switch actions, 90 % within {timing['p90']:.1f} s)."
        )

    async def async_step_parents(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """For each sub-meter: the meter(s) it hangs off; empty = automatic."""
        subs = list(self._input.get(CONF_SUB_METERS) or [])
        points = power_sensors(self._input) + subs
        if user_input is not None:
            parents = {
                sub: [p for p in user_input.get(sub) or [] if p in points and p != sub]
                for sub in subs
            }
            return self.async_create_entry(
                data={**self._input, CONF_PARENTS: {k: v for k, v in parents.items() if v}}
            )

        stored = {**self.config_entry.data, **self.config_entry.options}.get(CONF_PARENTS) or {}
        schema = {
            vol.Optional(sub, default=stored.get(sub, [])): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor", multiple=True,
                    include_entities=[p for p in points if p != sub],
                )
            )
            for sub in subs
        }
        return self.async_show_form(step_id="parents", data_schema=vol.Schema(schema))


def _validate_sub_meters(hass: HomeAssistant, user_input: dict[str, Any]) -> dict[str, str]:
    subs = user_input.get(CONF_SUB_METERS) or []
    if set(subs) & set(power_sensors(user_input)):
        return {CONF_SUB_METERS: "sub_meter_is_mains"}
    for sensor_id in subs:
        if (err := _validate_power_sensor(hass, sensor_id)) is not None:
            return {CONF_SUB_METERS: err}
    return {}
