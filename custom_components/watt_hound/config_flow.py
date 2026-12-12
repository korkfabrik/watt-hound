"""
Config flow for WattHound.

Step 1 – user:     pick the main power sensor
Step 2 – timing:   measure_delay, clean_window, min_samples, max_samples
Step 3 – tracking: track lights, track switches, excluded entities
"""
from __future__ import annotations

from typing import Any

try:  # Home Assistant 2026.12+ validates with probatio (voluptuous-compatible)
    import probatio as vol
except ImportError:  # older Home Assistant releases
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .const import (
    CONF_CLEAN_WINDOW,
    CONF_EXCLUDED_ENTITIES,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_POWER_SENSOR,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    DEFAULT_CLEAN_WINDOW,
    DEFAULT_MAX_SAMPLES,
    DEFAULT_MEASURE_DELAY,
    DEFAULT_MIN_SAMPLES,
    DOMAIN,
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
                mode=selector.NumberSelectorMode.SLIDER,
            )
        ),
        vol.Required(
            CONF_CLEAN_WINDOW, default=cur.get(CONF_CLEAN_WINDOW, DEFAULT_CLEAN_WINDOW)
        ): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=2, max=60, step=1, unit_of_measurement="s",
                mode=selector.NumberSelectorMode.SLIDER,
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
                min=5, max=100, step=5, mode=selector.NumberSelectorMode.SLIDER,
            )
        ),
    }


def _tracking_schema(cur: dict[str, Any]) -> dict:
    return {
        vol.Required(CONF_TRACK_LIGHTS, default=cur.get(CONF_TRACK_LIGHTS, True)): bool,
        vol.Required(CONF_TRACK_SWITCHES, default=cur.get(CONF_TRACK_SWITCHES, True)): bool,
        vol.Optional(
            CONF_EXCLUDED_ENTITIES, default=cur.get(CONF_EXCLUDED_ENTITIES, [])
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["light", "switch"], multiple=True)
        ),
    }


def _normalise(user_input: dict[str, Any]) -> dict[str, Any]:
    """NumberSelector returns floats – store integers where integers are meant."""
    out = dict(user_input)
    for key in (CONF_MIN_SAMPLES, CONF_MAX_SAMPLES, CONF_CLEAN_WINDOW):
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
            sensor_id = user_input[CONF_POWER_SENSOR]
            if (err := _validate_power_sensor(self.hass, sensor_id)) is not None:
                errors[CONF_POWER_SENSOR] = err
            else:
                await self.async_set_unique_id(sensor_id)
                self._abort_if_unique_id_configured()
                self._data.update(user_input)
                return await self.async_step_timing()

        schema = vol.Schema(
            {
                vol.Required(CONF_POWER_SENSOR): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor")
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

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
            return self.async_create_entry(
                title=f"WattHound ({self._data[CONF_POWER_SENSOR]})",
                data=self._data,
            )

        return self.async_show_form(
            step_id="tracking", data_schema=vol.Schema(_tracking_schema({}))
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PowerLearnerOptionsFlow()


class PowerLearnerOptionsFlow(OptionsFlow):
    """Allow editing settings after initial setup."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _normalise(user_input)
            errors = _validate_timing(user_input)
            if not errors:
                return self.async_create_entry(data=user_input)

        current = {**self.config_entry.data, **self.config_entry.options}
        if user_input is not None:
            current.update(user_input)

        schema = vol.Schema({**_timing_schema(current), **_tracking_schema(current)})
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
