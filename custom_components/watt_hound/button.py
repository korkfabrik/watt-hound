"""Button on the WattHound device: learn from the recorder history."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([LearnFromHistoryButton(hass, entry)])


class LearnFromHistoryButton(ButtonEntity):
    """Reads the history before WattHound was set up and learns from it."""

    _attr_has_entity_name = True
    _attr_name = "Learn from history"
    _attr_icon = "mdi:history"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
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
