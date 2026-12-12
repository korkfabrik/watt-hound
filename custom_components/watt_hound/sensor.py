"""
WattHound – sensor platform.

Creates two sensors per tracked light/switch entity:
  - Learned Power:   the learned power draw in W, whether the device is on or
                     off (unknown until enough samples). Attributes carry
                     confidence, sample count, on/off deltas, dirty count.
  - Estimated Power: the learned power while the device is on, 0 W while it
                     is off. This is the one to use for energy (kWh) sensors.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from .const import (
    ATTR_CONFIDENCE,
    ATTR_DIRTY_COUNT,
    ATTR_LAST_CLEAN,
    ATTR_OFF_DELTA_AVG,
    ATTR_ON_DELTA_AVG,
    ATTR_SAMPLE_COUNT,
    DOMAIN,
)
from .coordinator import PowerLearnerCoordinator, is_group_state

_LOGGER = logging.getLogger(__name__)

ESTIMATED_SUFFIX = "_estimated_power"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: PowerLearnerCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _add(entity_ids: list[str]) -> None:
        new = [e for e in entity_ids if e not in known and coordinator.is_tracked(e)]
        if not new:
            return
        known.update(new)
        entities: list[SensorEntity] = []
        for e in new:
            entities.append(PowerLearnerSensor(coordinator, e))
            entities.append(EstimatedPowerSensor(coordinator, e))
        async_add_entities(entities)
        _LOGGER.debug("WattHound: added sensors for %d entities", len(new))

    @callback
    def _refresh(_hass: HomeAssistant | None = None) -> None:
        _async_remove_untracked(hass, entry, coordinator)
        _add(coordinator.all_tracked_entities())

    _refresh()

    # Entities that appear later (other integrations still loading, new devices)
    coordinator.set_new_entity_callback(lambda entity_id: _add([entity_id]))

    # Once HA has fully started, every entity has a state: clean up and add
    entry.async_on_unload(async_at_started(hass, _refresh))


@callback
def _async_remove_untracked(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PowerLearnerCoordinator
) -> None:
    """Remove sensors (and their devices) for entities that are no longer tracked.

    Covers entities excluded in the options, config/diagnostic switches and
    groups that earlier versions created sensors for.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    devices = {
        ident[1]: device
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        for ident in device.identifiers
        if ident[0] == DOMAIN
    }
    prefix = f"{DOMAIN}_"
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        tracked = reg_entry.unique_id.removeprefix(prefix).removesuffix(ESTIMATED_SUFFIX)
        state = hass.states.get(tracked)
        if coordinator.is_tracked_by_registry(tracked) and (
            state is None or not is_group_state(state)
        ):
            continue
        _LOGGER.debug("WattHound: removing %s (%s no longer tracked)", reg_entry.entity_id, tracked)
        ent_reg.async_remove(reg_entry.entity_id)
        if (device := devices.pop(tracked, None)) is not None:
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


def _tracked_area_id(hass: HomeAssistant, entity_id: str) -> str | None:
    """Area of the light/switch: its own, else the one of its device."""
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None:
        return None
    if ent.area_id is not None:
        return ent.area_id
    if ent.device_id is not None and (dev := dr.async_get(hass).async_get(ent.device_id)):
        return dev.area_id
    return None


def _friendly_name(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is not None and state.name and state.name != entity_id:
        return state.name
    return entity_id.split(".", 1)[-1].replace("_", " ").title()


class _WattHoundSensor(SensorEntity):
    """Common base: one WattHound device per tracked light/switch."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_should_poll = False
    _attr_suggested_display_precision = 1
    # Entity name is combined with the device name ("Kitchen" + "Learned Power").
    # This keeps entity IDs like sensor.<name>_learned_power stable from HA
    # 2024.12 through 2026.12+, where entity IDs are built from device + entity.
    _attr_has_entity_name = True

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        self._coordinator = coordinator
        self._tracked_entity_id = tracked_entity_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tracked_entity_id)},
            name=_friendly_name(coordinator.hass, tracked_entity_id),
            manufacturer="WattHound",
            model="Learned virtual power sensor",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )
        self._async_take_area()

    @callback
    def _async_take_area(self) -> None:
        """Put a new WattHound device into the area of its light/switch.

        Done after registration on purpose: HA 2026.12 puts the area name in
        front of entity IDs if the device already has an area when the entity
        is created ("Bad" + "Bad OG Spiegel" -> sensor.bad_bad_og_spiegel_...).
        """
        if self.registry_entry is None or self.registry_entry.device_id is None:
            return
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get(self.registry_entry.device_id)
        if device is None or device.area_id is not None:
            return
        if area_id := _tracked_area_id(self.hass, self._tracked_entity_id):
            dev_reg.async_update_device(device.id, area_id=area_id)

    def _learned_power(self) -> Optional[float]:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        if stats is None:
            return None
        return stats.estimated_power(self._coordinator.min_samples)


class PowerLearnerSensor(_WattHoundSensor):
    """Learned power draw of a light or switch, independent of its state."""

    _attr_name = "Learned Power"
    _attr_icon = "mdi:lightning-bolt-circle"

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}"

    @property
    def native_value(self) -> Optional[float]:
        return self._learned_power()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        if stats is None:
            return {
                ATTR_CONFIDENCE: 0.0,
                ATTR_SAMPLE_COUNT: 0,
                ATTR_ON_DELTA_AVG: None,
                ATTR_OFF_DELTA_AVG: None,
                ATTR_DIRTY_COUNT: 0,
                ATTR_LAST_CLEAN: None,
                "tracked_entity": self._tracked_entity_id,
            }

        on_avg = stats.trimmed_mean(stats.on_deltas)
        off_avg = stats.trimmed_mean(stats.off_deltas)
        return {
            ATTR_CONFIDENCE: stats.confidence(self._coordinator.min_samples),
            ATTR_SAMPLE_COUNT: stats.sample_count,
            ATTR_ON_DELTA_AVG: round(on_avg, 1) if on_avg is not None else None,
            ATTR_OFF_DELTA_AVG: round(off_avg, 1) if off_avg is not None else None,
            ATTR_DIRTY_COUNT: stats.dirty_count,
            ATTR_LAST_CLEAN: stats.last_clean_ts,
            "tracked_entity": self._tracked_entity_id,
        }


class EstimatedPowerSensor(_WattHoundSensor):
    """Current power draw: learned value while on, 0 W while off.

    Feed this one into an integration (Riemann sum) sensor for kWh.
    """

    _attr_name = "Estimated Power"
    _attr_icon = "mdi:flash"

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        super().__init__(coordinator, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{ESTIMATED_SUFFIX}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        @callback
        def _tracked_changed(_event: Any) -> None:
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._tracked_entity_id], _tracked_changed
            )
        )

    @property
    def native_value(self) -> Optional[float]:
        state = self.hass.states.get(self._tracked_entity_id)
        if state is None:
            return None
        if state.state == STATE_OFF:
            return 0.0
        if state.state == STATE_ON:
            return self._learned_power()
        return None  # unavailable / unknown

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"tracked_entity": self._tracked_entity_id}
