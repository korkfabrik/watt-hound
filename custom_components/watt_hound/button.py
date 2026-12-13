"""Buttons: learn from history (WattHound device), reset (each device)."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .coordinator import PowerLearnerCoordinator
from .sensor import RESET_SUFFIX, _friendly_name


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: PowerLearnerCoordinator = hass.data[DOMAIN][entry.entry_id]
    known: set[str] = set()

    @callback
    def _add(entity_ids: list[str]) -> None:
        new = [e for e in entity_ids if e not in known and coordinator.is_tracked(e)]
        if new:
            known.update(new)
            async_add_entities(ResetButton(coordinator, e) for e in new)

    async_add_entities([LearnFromHistoryButton(entry)])
    _add(coordinator.all_tracked_entities())
    entry.async_on_unload(
        coordinator.add_new_entity_callback(lambda entity_id: _add([entity_id]))
    )
    entry.async_on_unload(
        async_at_started(hass, lambda _hass: _add(coordinator.all_tracked_entities()))
    )


class LearnFromHistoryButton(ButtonEntity):
    """Reads the history before WattHound was set up and learns from it."""

    _attr_has_entity_name = True
    _attr_name = "Learn from history"
    _attr_icon = "mdi:history"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_learn_from_history"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        from . import async_start_history

        async_start_history(self.hass, self._entry, manual=True)


class ResetButton(ButtonEntity):
    """Forget the learned power of one device, e.g. after changing the bulb."""

    _attr_has_entity_name = True
    _attr_name = "Reset learned power"
    _attr_icon = "mdi:restore"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        self._coordinator = coordinator
        self._tracked_entity_id = tracked_entity_id
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{RESET_SUFFIX}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tracked_entity_id)},
            name=_friendly_name(coordinator.hass, tracked_entity_id),
            manufacturer="WattHound",
            model="Learned virtual power sensor",
        )

    async def async_press(self) -> None:
        self._coordinator.reset(self._tracked_entity_id)
