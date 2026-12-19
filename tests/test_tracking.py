"""Which lights and switches WattHound tracks: integrations, picked by hand."""
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.watt_hound.const import (
    CONF_INCLUDED_ENTITIES,
    CONF_ONLY_INCLUDED,
    CONF_SWITCH_INTEGRATIONS,
    DOMAIN,
)
from tests.test_integration import CONFIG, METER, W

ENTITIES = {
    "switch.relay": "shelly",
    "switch.adguard_protection": "adguard",
    "switch.adguard_safe_search": "adguard",
    "light.kitchen": "hue",
}


async def _setup(hass: HomeAssistant, options: dict) -> MockConfigEntry:
    ent_reg = er.async_get(hass)
    for entity_id, platform in ENTITIES.items():
        domain, object_id = entity_id.split(".")
        ent_reg.async_get_or_create(domain, platform, object_id, suggested_object_id=object_id)
        hass.states.async_set(entity_id, "off")
    hass.states.async_set(METER, "200", W)
    entry = MockConfigEntry(domain=DOMAIN, data=CONFIG, options={**CONFIG, **options}, unique_id=METER)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _tracked(hass, entry) -> set[str]:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return {e for e in ENTITIES if coordinator.is_tracked(e)}


async def test_switches_only_from_selected_integrations(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {
        CONF_SWITCH_INTEGRATIONS: ["shelly"],
        CONF_INCLUDED_ENTITIES: ["switch.adguard_safe_search"],  # picked by hand anyway
    })
    assert _tracked(hass, entry) == {"switch.relay", "switch.adguard_safe_search", "light.kitchen"}
    assert hass.states.get("sensor.adguard_protection_learned_power") is None
    assert hass.states.get("sensor.relay_learned_power") is not None


async def test_only_included(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {CONF_INCLUDED_ENTITIES: ["light.kitchen"], CONF_ONLY_INCLUDED: True})
    assert _tracked(hass, entry) == {"light.kitchen"}
    assert hass.states.get("sensor.relay_learned_power") is None


async def test_no_filter_tracks_everything(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {})
    assert _tracked(hass, entry) == set(ENTITIES)


async def test_options_list_integrations(hass: HomeAssistant) -> None:
    """The options offer the integrations that have switches, with counts."""
    entry = await _setup(hass, {})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    field = next(k for k in schema if str(k) == CONF_SWITCH_INTEGRATIONS)
    labels = {o["value"]: o["label"] for o in schema[field].config["options"]}
    assert labels["adguard"].endswith("(2)")
    assert labels["shelly"].endswith("(1)")

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**CONFIG, "power_sensor": [METER], CONF_SWITCH_INTEGRATIONS: ["shelly"], CONF_INCLUDED_ENTITIES: []},
    )
    await hass.async_block_till_done()
    assert entry.options[CONF_SWITCH_INTEGRATIONS] == ["shelly"]
    assert _tracked(hass, entry) == {"switch.relay", "light.kitchen"}
