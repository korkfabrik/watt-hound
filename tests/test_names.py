"""Entity names are translated, entity IDs and unique IDs are not."""
import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.watt_hound.const import (
    CONF_CAL_ENTITIES,
    CONF_POWER_SENSOR,
    CONF_VALIDATE_METERED,
    DOMAIN,
)
from tests.test_integration import CONFIG, PHASES, _set_phases

TRANSLATIONS = Path(__file__).parent.parent / "custom_components" / DOMAIN / "translations"

# Entity IDs as before the names were translated, with the German names
GERMAN = {
    "sensor.kitchen_learned_power": "Gelernte Leistung",
    "sensor.kitchen_estimated_power": "Geschätzte Leistung",
    "sensor.kitchen_estimated_energy": "Geschätzte Energie",
    "sensor.kitchen_on_time": "Einschaltdauer",
    "sensor.kitchen_measuring_point": "Messpunkt",
    "button.kitchen_calibrate": "Kalibrieren",
    "button.kitchen_reset_learned_power": "Gelernte Leistung zurücksetzen",
    "sensor.watthound_unexplained_power": "Ungeklärte Leistung",
    "sensor.watthound_base_load": "Grundlast",
    "sensor.watthound_night_consumption": "Nachtverbrauch",
    "sensor.watthound_accuracy": "Genauigkeit",
    "binary_sensor.watthound_base_load_high": "Grundlast überschritten",
    "button.watthound_learn_from_history": "Aus Verlauf lernen",
    "button.watthound_check_timing": "Zeitprüfung starten",
    "button.watthound_stop_calibration": "Kalibrierung stoppen",
}


async def _setup_all(hass: HomeAssistant) -> MockConfigEntry:
    """One light with every kind of entity."""
    _set_phases(hass, 200, 100, 50)
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    entry = MockConfigEntry(domain=DOMAIN, unique_id="names", data={
        **CONFIG, CONF_POWER_SENSOR: PHASES, CONF_VALIDATE_METERED: True,
        CONF_CAL_ENTITIES: ["light.kitchen"],
    })
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _registered(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, tuple[str, str]]:
    return {
        e.entity_id: (e.unique_id, e.original_name)
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


async def test_new_installation_in_german(hass: HomeAssistant) -> None:
    hass.config.language = "de"
    entry = await _setup_all(hass)
    assert {e: name for e, (_, name) in _registered(hass, entry).items()} == GERMAN
    state = hass.states.get("sensor.kitchen_learned_power")
    assert state.attributes["friendly_name"] == "Kitchen Gelernte Leistung"


async def test_existing_installation_changes_only_names(hass: HomeAssistant) -> None:
    entry = await _setup_all(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity(
        "sensor.kitchen_on_time", new_entity_id="sensor.my_hours", name="My hours"
    )
    before = _registered(hass, entry)
    assert before["sensor.kitchen_learned_power"][1] == "Learned Power"
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config.language = "de"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    after = _registered(hass, entry)
    assert {e: uid for e, (uid, _) in after.items()} == {e: uid for e, (uid, _) in before.items()}
    assert after["sensor.kitchen_learned_power"][1] == "Gelernte Leistung"
    # Renamed by the user: stays
    assert hass.states.get("sensor.my_hours").attributes["friendly_name"] == "Kitchen My hours"


@pytest.mark.parametrize(
    ("language", "button"),
    [("en", "Reset learned power"), ("de", "Gelernte Leistung zurücksetzen"),
     ("xx", "Reset learned power")],
)
async def test_messages_name_the_button_as_shown(
    hass: HomeAssistant, language: str, button: str
) -> None:
    from homeassistant.components.persistent_notification import _async_get_or_create_notifications

    hass.config.language = language
    entry = await _setup_all(hass)
    assert _registered(hass, entry)["button.kitchen_reset_learned_power"][1] == button
    hass.data[DOMAIN][entry.entry_id]._report_change("light.kitchen", 60, 9)
    notes = _async_get_or_create_notifications(hass)
    assert f"press *{button}*" in notes[f"{DOMAIN}_changed_light.kitchen"]["message"]


def test_translations_complete() -> None:
    en, de = (json.loads((TRANSLATIONS / f"{x}.json").read_text()) for x in ("en", "de"))

    def keys(node, path=""):
        if not isinstance(node, dict):
            return {path}
        return {k for name, sub in node.items() for k in keys(sub, f"{path}/{name}")}

    assert keys(en) == keys(de)
    # The key is the end of the entity ID
    for entities in en["entity"].values():
        for key, entity in entities.items():
            assert slugify(entity["name"]) == key
