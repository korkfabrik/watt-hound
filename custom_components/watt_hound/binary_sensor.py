"""WattHound – binary sensor: is something left running at night?"""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .naming import StableObjectId
from .watchdog import Watchdog


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    watchdog: Watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    if watchdog.enabled:
        async_add_entities([BaseLoadHighSensor(watchdog, entry)])
        return
    ent_reg = er.async_get(hass)
    unique_id = f"{entry.entry_id}_base_load_high"
    if entity_id := ent_reg.async_get_entity_id("binary_sensor", DOMAIN, unique_id):
        ent_reg.async_remove(entity_id)


class BaseLoadHighSensor(StableObjectId, BinarySensorEntity):
    """On while the unexplained power stays well above the base load at night."""

    _attr_translation_key = "base_load_high"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_should_poll = False

    def __init__(self, watchdog: Watchdog, entry: ConfigEntry) -> None:
        self._watchdog = watchdog
        self._attr_unique_id = f"{entry.entry_id}_base_load_high"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._watchdog.register_callback(self.async_write_ha_state))

    @property
    def is_on(self) -> bool | None:
        """Unknown until enough nights are known."""
        return None if self._watchdog.base is None else self._watchdog.episode is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        episode = self._watchdog.episode or {}
        return {
            "since": episode.get("start"),
            "excess_power": episode.get("excess"),
            "measuring_point": self._watchdog.names(episode.get("points", [])) or None,
        }
