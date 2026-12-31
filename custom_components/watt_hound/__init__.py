"""WattHound – self-learning virtual power sensors."""
from __future__ import annotations

import logging

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EXCLUDED_ENTITIES,
    CONF_HISTORY_DAYS,
    CONF_POWER_SENSOR,
    DEFAULT_HISTORY_DAYS,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .calibration import Calibration
from .coordinator import PowerLearnerCoordinator
from .history import HistoryResult, async_learn_from_history
from .suggest import CalibrationAdvisor
from .timing import async_analyse_timing, timing_message
from .watchdog import Watchdog

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up WattHound from a config entry."""
    # Options override data after re-configuration
    config = {**entry.data, **entry.options}

    coordinator = PowerLearnerCoordinator(
        hass, entry.entry_id, config, created_at=entry.created_at
    )
    await coordinator.async_setup()
    coordinator.calibration = Calibration(hass, entry, coordinator)
    coordinator.advisor = CalibrationAdvisor(hass, coordinator)
    coordinator.advisor.async_setup()
    coordinator.watchdog = Watchdog(hass, entry.entry_id, coordinator)
    await coordinator.watchdog.async_setup()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # A calibration cut short by a restart: lights and automations back first
    @callback
    def _restore_calibration(_hass: HomeAssistant) -> None:
        entry.async_create_background_task(
            hass, coordinator.calibration.async_restore_pending(), f"{DOMAIN} restore calibration"
        )

    entry.async_on_unload(async_at_started(hass, _restore_calibration))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    if coordinator.is_new:
        # First start: learn from what the recorder already has

        @callback
        def _learn_on_start(_hass: HomeAssistant) -> None:
            async_start_history(hass, entry, manual=False)

        entry.async_on_unload(async_at_started(hass, _learn_on_start))
    else:

        @callback
        def _learn_nights(_hass: HomeAssistant) -> None:
            entry.async_create_background_task(
                hass, coordinator.watchdog.async_learn_from_history(), f"{DOMAIN} learn base load"
            )

        entry.async_on_unload(async_at_started(hass, _learn_nights))

    _LOGGER.info("WattHound loaded for %s", config.get(CONF_POWER_SENSOR))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: PowerLearnerCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        coordinator.advisor.async_unload()
        await coordinator.calibration.async_unload()
        await coordinator.watchdog.async_unload()
        await coordinator.async_unload()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete learned data when the integration entry is removed."""
    await Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}").async_remove()
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.calibration.{entry.entry_id}").async_remove()
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.watchdog.{entry.entry_id}").async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a WattHound device; its light/switch gets excluded.

    Without the exclusion the device would be recreated on the next start.
    """
    tracked = {ident[1] for ident in device_entry.identifiers if ident[0] == DOMAIN}
    if entry.entry_id in tracked:
        return False  # the "WattHound" overview device belongs to the entry itself
    coordinator: PowerLearnerCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None:
        numbers = {coordinator.group_number(ident) for ident in tracked} - {None}
        if numbers:  # a group: no light to exclude, and it would come back at once
            return not numbers & coordinator.sync_groups.groups.keys()
    if tracked:
        config = {**entry.data, **entry.options}
        excluded = set(config.get(CONF_EXCLUDED_ENTITIES) or []) | tracked
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_EXCLUDED_ENTITIES: sorted(excluded)},
        )
        _LOGGER.info("WattHound: device removed, now excluding %s", ", ".join(sorted(tracked)))
    return True


@callback
def async_start_history(hass: HomeAssistant, entry: ConfigEntry, *, manual: bool) -> None:
    """Learn from the recorder history in the background."""
    coordinator: PowerLearnerCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None or coordinator.history_running:
        return
    days = int({**entry.data, **entry.options}.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))
    coordinator.history_running = True

    async def _run() -> None:
        try:
            result = await async_learn_from_history(coordinator, days)
        finally:
            coordinator.history_running = False
        if manual or result.events:
            persistent_notification.async_create(
                hass, _history_message(result, days), "WattHound", f"{DOMAIN}_history"
            )
        # After the lights: what they draw is not part of the base load
        await coordinator.watchdog.async_learn_from_history()

    entry.async_create_task(hass, _run(), f"{DOMAIN} learn from history")


def _history_message(result: HistoryResult, days: int) -> str:
    if result.error == "recorder_not_loaded":
        return "Learning from history needs the recorder, which is not loaded."
    if result.start is None:
        return (
            f"No history found in the last {days} days before WattHound was set up. "
            "Raise *History lookback* under Configure to read further back."
        )
    return (
        f"Learned from the history since {result.start:%Y-%m-%d}: "
        f"{result.events} switch events, {result.clean} clean measurements, "
        f"{result.group} moments with several devices, {result.dirty} dirty. "
        "Energy and on-time count from setup onwards."
    )


def async_start_timing(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Check the meter's timing in the background (reads the recorder only)."""
    coordinator: PowerLearnerCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None or coordinator.timing_running:
        return
    coordinator.timing_running = True

    async def _run() -> None:
        try:
            result = await async_analyse_timing(coordinator)
        finally:
            coordinator.timing_running = False
        if result.delay is not None:
            coordinator.timing_suggestion = {
                "delay": result.delay,
                "window": result.window,
                "events": len(result.lags),
                "p90": result.p90,
                "at": dt_util.utcnow().isoformat(),
            }
            await coordinator.async_save()
        persistent_notification.async_create(
            hass, timing_message(result), "WattHound: timing", f"{DOMAIN}_timing"
        )

    entry.async_create_task(hass, _run(), f"{DOMAIN} timing check")


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
