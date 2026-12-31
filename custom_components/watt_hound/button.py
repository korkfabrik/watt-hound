"""Buttons.

WattHound device: learn from history, check timing, stop calibration.
Each device: reset learned power; calibrate (only lights and switches enabled
for calibration in the options). Each group of synced devices: calibrate, if at
least one member is enabled for it.
"""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN
from .coordinator import PowerLearnerCoordinator
from .sensor import CALIBRATE_SUFFIX, RESET_SUFFIX, _friendly_name, group_device_info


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
            buttons: list[ButtonEntity] = [ResetButton(coordinator, e) for e in new]
            buttons += [
                CalibrateButton(coordinator, e) for e in new
                if coordinator.calibration.enabled(e)
            ]
            async_add_entities(buttons)

    async_add_entities([
        LearnFromHistoryButton(entry),
        CheckTimingButton(entry),
        StopCalibrationButton(coordinator, entry),
    ])

    known_groups: set[int] = set()

    @callback
    def _add_groups() -> None:
        new = [
            n for n in coordinator.sync_groups.groups
            if n not in known_groups and _can_calibrate(coordinator, n)
        ]
        if new:
            known_groups.update(new)
            async_add_entities([CalibrateGroupButton(coordinator, n) for n in new])

    @callback
    def _started(hass: HomeAssistant) -> None:
        _add(coordinator.all_tracked_entities())
        # The switch may be off now for every member: no button then
        ent_reg = er.async_get(hass)
        for number in coordinator.sync_groups.groups:
            unique_id = f"{coordinator.group_identifier(number)}{CALIBRATE_SUFFIX}"
            entity_id = ent_reg.async_get_entity_id("button", DOMAIN, unique_id)
            if entity_id and not _can_calibrate(coordinator, number):
                ent_reg.async_remove(entity_id)
        _add_groups()
        entry.async_on_unload(coordinator.register_update_callback(_add_groups))

    _add(coordinator.all_tracked_entities())
    entry.async_on_unload(
        coordinator.add_new_entity_callback(lambda entity_id: _add([entity_id]))
    )
    entry.async_on_unload(async_at_started(hass, _started))


def _can_calibrate(coordinator: PowerLearnerCoordinator, number: int) -> bool:
    members = coordinator.sync_groups.groups.get(number, [])
    return any(coordinator.calibration.enabled(e) for e in members)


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


class CheckTimingButton(ButtonEntity):
    """Reads the recorder: how late the meter shows switch actions; suggests timing."""

    _attr_has_entity_name = True
    _attr_name = "Check timing"
    _attr_icon = "mdi:timer-cog-outline"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_check_timing"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        from . import async_start_timing

        async_start_timing(self.hass, self._entry)


class StopCalibrationButton(ButtonEntity):
    """Emergency stop: ends a running calibration, everything is restored."""

    _attr_has_entity_name = True
    _attr_name = "Stop calibration"
    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator: PowerLearnerCoordinator, entry: ConfigEntry) -> None:
        self._coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_stop_calibration"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="WattHound",
            manufacturer="WattHound",
            model="Household overview",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        self._coordinator.calibration.stop()


class CalibrateButton(ButtonEntity):
    """Calibrate a light (and its synced partners): shows the plan to confirm."""

    _attr_has_entity_name = True
    _attr_name = "Calibrate"
    _attr_icon = "mdi:tune-variant"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PowerLearnerCoordinator, tracked_entity_id: str) -> None:
        self._coordinator = coordinator
        self._tracked_entity_id = tracked_entity_id
        self._attr_unique_id = f"{DOMAIN}_{tracked_entity_id}{CALIBRATE_SUFFIX}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tracked_entity_id)},
            name=_friendly_name(coordinator.hass, tracked_entity_id),
            manufacturer="WattHound",
            model="Learned virtual power sensor",
        )

    async def async_press(self) -> None:
        await self._coordinator.calibration.async_press(self._tracked_entity_id, self._context)


class CalibrateGroupButton(ButtonEntity):
    """Calibrate the members of a group: shows the plan to confirm."""

    _attr_has_entity_name = True
    _attr_name = "Calibrate"
    _attr_icon = "mdi:tune-variant"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_should_poll = False

    def __init__(self, coordinator: PowerLearnerCoordinator, number: int) -> None:
        self._coordinator = coordinator
        self._number = number
        self._attr_unique_id = f"{coordinator.group_identifier(number)}{CALIBRATE_SUFFIX}"
        self._attr_device_info = group_device_info(coordinator, number)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.register_update_callback(self.async_write_ha_state)
        )

    @property
    def available(self) -> bool:
        return _can_calibrate(self._coordinator, self._number)

    async def async_press(self) -> None:
        await self._coordinator.calibration.async_press_group(self._number, self._context)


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
