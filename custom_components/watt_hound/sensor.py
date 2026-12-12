"""
WattHound – sensor platform.

Creates one sensor per tracked light/switch entity.
The sensor exposes:
  - state: estimated power in W (unknown until enough samples)
  - attributes: confidence, sample count, on/off deltas, dirty count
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
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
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
from .coordinator import PowerLearnerCoordinator

_LOGGER = logging.getLogger(__name__)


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
        async_add_entities(PowerLearnerSensor(coordinator, e) for e in new)
        _LOGGER.debug("WattHound: added %d sensor entities", len(new))

    _add(coordinator.all_tracked_entities())

    # Entities that appear later (other integrations still loading, new devices)
    coordinator.set_new_entity_callback(lambda entity_id: _add([entity_id]))

    # Once HA has fully started, pick up everything that exists by then
    entry.async_on_unload(
        async_at_started(hass, lambda _hass: _add(coordinator.all_tracked_entities()))
    )


def _friendly_name(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    if state is not None and state.name and state.name != entity_id:
        return state.name
    return entity_id.split(".", 1)[-1].replace("_", " ").title()


class PowerLearnerSensor(SensorEntity):
    """Virtual power sensor for a single light or switch."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_icon = "mdi:lightning-bolt-circle"
    _attr_should_poll = False
    _attr_suggested_display_precision = 1
    # Entity name is combined with the device name ("Kitchen" + "Learned Power").
    # This keeps the entity ID sensor.<name>_learned_power stable from HA 2024.12
    # through 2026.12+, where entity IDs are built from device + entity name.
    _attr_has_entity_name = True
    _attr_name = "Learned Power"

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        self._coordinator = coordinator
        self._tracked_entity_id = tracked_entity_id

        friendly = _friendly_name(coordinator.hass, tracked_entity_id)
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tracked_entity_id)},
            name=friendly,
            manufacturer="WattHound",
            model="Learned virtual power sensor",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> Optional[float]:
        stats = self._coordinator.get_stats(self._tracked_entity_id)
        if stats is None:
            return None
        return stats.estimated_power(self._coordinator.min_samples)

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
