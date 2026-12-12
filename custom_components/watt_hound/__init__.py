"""WattHound – self-learning virtual power sensors."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store

from .const import (
    CONF_EXCLUDED_ENTITIES,
    CONF_POWER_SENSOR,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .coordinator import PowerLearnerCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up WattHound from a config entry."""
    # Options override data after re-configuration
    config = {**entry.data, **entry.options}

    coordinator = PowerLearnerCoordinator(hass, entry.entry_id, config)
    await coordinator.async_setup()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    _LOGGER.info("WattHound loaded for %s", config.get(CONF_POWER_SENSOR))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: PowerLearnerCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_unload()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete learned data when the integration entry is removed."""
    await Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry.entry_id}").async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a WattHound device; its light/switch gets excluded.

    Without the exclusion the device would be recreated on the next start.
    """
    tracked = {ident[1] for ident in device_entry.identifiers if ident[0] == DOMAIN}
    if entry.entry_id in tracked:
        return False  # the "WattHound" overview device belongs to the entry itself
    if tracked:
        config = {**entry.data, **entry.options}
        excluded = set(config.get(CONF_EXCLUDED_ENTITIES) or []) | tracked
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_EXCLUDED_ENTITIES: sorted(excluded)},
        )
        _LOGGER.info("WattHound: device removed, now excluding %s", ", ".join(sorted(tracked)))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
