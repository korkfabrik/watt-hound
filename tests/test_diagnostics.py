"""Diagnostics download, through the same address the frontend uses."""
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
    get_diagnostics_for_device,
)

from custom_components.watt_hound.const import DOMAIN
from tests.test_calibration import HALL, WARDROBE
from tests.test_calibration import _setup as _setup_group
from tests.test_groups import POWER
from tests.test_integration import METER, W, _setup_learned


def _device(hass: HomeAssistant, entity_id: str) -> dr.DeviceEntry:
    entry = er.async_get(hass).async_get(entity_id)
    return dr.async_get(hass).async_get(entry.device_id)


async def test_everything(hass: HomeAssistant, hass_storage, hass_client) -> None:
    entry = await _setup_learned(hass, hass_storage)
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})
    hass.states.async_set(METER, "275", W)
    await hass.async_block_till_done()

    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert data["loaded"] is True
    assert data["config"]["power_sensor"] == METER
    assert data["house"] == {"power": 275.0, "explained_power": 60.0}
    assert data["measuring_points"][METER]["power"] == 275.0
    kitchen = data["devices"]["light.kitchen"]
    assert (kitchen["name"], kitchen["is_on"], kitchen["tracked"]) == ("Kitchen", True, True)
    assert (kitchen["learned_power"], kitchen["source"]) == (60.0, "measured")
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # Every stored value is in the file
    stats = coordinator.get_stats("light.kitchen")
    assert kitchen["stored"] == stats.to_dict()
    assert stats.on_deltas and data["nights"] == coordinator.watchdog.learned_data()


async def test_overview_device_gives_everything(
    hass: HomeAssistant, hass_storage, hass_client
) -> None:
    entry = await _setup_learned(hass, hass_storage)
    device = _device(hass, "sensor.watthound_unexplained_power")
    assert await get_diagnostics_for_device(
        hass, hass_client, entry, device
    ) == await get_diagnostics_for_config_entry(hass, hass_client, entry)


async def test_light_and_group(hass: HomeAssistant, hass_storage, hass_client) -> None:
    _, entry = await _setup_group(hass, hass_storage)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for _ in range(3):
        coordinator._groups.add([(HALL, 1, None), (WARDROBE, 1, None)], 60.0)
        coordinator._groups.add([("light.other", 1, None), ("light.another", 1, None)], 10.0)
    coordinator._solution = None

    light = await get_diagnostics_for_device(
        hass, hass_client, entry, _device(hass, "sensor.hall_learned_power")
    )
    assert list(light["devices"]) == [HALL] and "group" not in light
    assert light["devices"][HALL]["solved"]["all"] == {
        "power": 30.0, "source": "estimated", "group_measurements": 3, "confidence": 0.3,
    }
    assert [eq["values"] for eq in light["group_measurements"]] == [[60.0] * 3]

    group = await get_diagnostics_for_device(hass, hass_client, entry, _device(hass, POWER))
    assert group["group"]["members"] == [HALL, WARDROBE] == list(group["devices"])
    assert group["group"]["power"] == 60.0

    everything = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert everything["groups"]["1"] == group["group"]
    assert len(everything["group_measurements"]) == 2


async def test_entry_not_loaded(hass: HomeAssistant, hass_storage, hass_client) -> None:
    entry = await _setup_learned(hass, hass_storage)
    assert await hass.config_entries.async_unload(entry.entry_id)
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert data["loaded"] is False and "devices" not in data


async def test_download_changes_nothing(hass: HomeAssistant, hass_storage, hass_client) -> None:
    entry = await _setup_learned(hass, hass_storage)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    before = str(coordinator.learned_data())
    await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert str(coordinator.learned_data()) == before
