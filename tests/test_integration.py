"""End-to-end tests for WattHound running inside a real Home Assistant core."""
from datetime import timedelta

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.watt_hound.const import (
    CONF_CLEAN_WINDOW,
    CONF_EXCLUDED_ENTITIES,
    CONF_MAX_SAMPLES,
    CONF_MEASURE_DELAY,
    CONF_MIN_SAMPLES,
    CONF_POWER_SENSOR,
    CONF_TRACK_LIGHTS,
    CONF_TRACK_SWITCHES,
    DOMAIN,
)

METER = "sensor.house_power"
W = {"unit_of_measurement": "W"}

CONFIG = {
    CONF_POWER_SENSOR: METER,
    CONF_MEASURE_DELAY: 4.0,
    CONF_CLEAN_WINDOW: 6,
    CONF_MIN_SAMPLES: 3,
    CONF_MAX_SAMPLES: 30,
    CONF_TRACK_LIGHTS: True,
    CONF_TRACK_SWITCHES: True,
    CONF_EXCLUDED_ENTITIES: ["switch.excluded"],
}

SENSOR = "sensor.kitchen_learned_power"


async def _setup(hass: HomeAssistant, config=CONFIG) -> MockConfigEntry:
    hass.states.async_set(METER, "200", W)
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    entry = MockConfigEntry(domain=DOMAIN, data=config, unique_id=METER)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _advance(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def _switch(hass, entity, state, meter_after, freezer):
    """Toggle entity, then let the meter report the new value, then wait."""
    hass.states.async_set(entity, state)
    await hass.async_block_till_done()
    hass.states.async_set(METER, str(meter_after), W)
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)


# ---------------------------------------------------------------------------


async def test_config_flow(hass: HomeAssistant) -> None:
    hass.states.async_set(METER, "150", W)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POWER_SENSOR: METER}
    )
    assert result["step_id"] == "timing"

    # window < delay is rejected
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MEASURE_DELAY: 8, CONF_CLEAN_WINDOW: 4, CONF_MIN_SAMPLES: 3, CONF_MAX_SAMPLES: 30},
    )
    assert result["errors"] == {CONF_CLEAN_WINDOW: "window_smaller_than_delay"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MEASURE_DELAY: 4, CONF_CLEAN_WINDOW: 6, CONF_MIN_SAMPLES: 3, CONF_MAX_SAMPLES: 30},
    )
    assert result["step_id"] == "tracking"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TRACK_LIGHTS: True, CONF_TRACK_SWITCHES: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MIN_SAMPLES] == 3
    assert isinstance(result["data"][CONF_MIN_SAMPLES], int)

    # Second setup for the same meter aborts
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_POWER_SENSOR: METER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_config_flow_bad_sensor(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.temp", "21.5", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.text", "hello")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    for entity, err in (
        ("sensor.temp", "sensor_wrong_unit"),
        ("sensor.text", "sensor_not_numeric"),
        ("sensor.missing", "sensor_not_found"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_POWER_SENSOR: entity}
        )
        assert result["errors"] == {CONF_POWER_SENSOR: err}


async def test_learns_power(hass: HomeAssistant, freezer) -> None:
    await _setup(hass)
    state = hass.states.get(SENSOR)
    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["unit_of_measurement"] == "W"

    await _switch(hass, "light.kitchen", "on", 260, freezer)   # +60
    await _switch(hass, "light.kitchen", "off", 201, freezer)  # -59
    assert hass.states.get(SENSOR).state == "unknown"  # 2 < min_samples
    await _switch(hass, "light.kitchen", "on", 262, freezer)   # +61

    state = hass.states.get(SENSOR)
    assert float(state.state) == 60.0
    assert state.attributes["sample_count"] == 3
    assert state.attributes["dirty_count"] == 0


async def test_overlap_is_dirty(hass: HomeAssistant, freezer) -> None:
    await _setup(hass)
    hass.states.async_set("light.hall", "off")
    await hass.async_block_till_done()

    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("light.hall", "on")
    await hass.async_block_till_done()
    hass.states.async_set(METER, "300", W)
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)

    assert hass.states.get(SENSOR).attributes["dirty_count"] == 1
    assert hass.states.get(SENSOR).attributes["sample_count"] == 0
    assert hass.states.get("sensor.hall_learned_power").attributes["dirty_count"] == 1


async def test_late_entity_and_exclusion(hass: HomeAssistant, freezer) -> None:
    """Entities created after setup get a sensor; excluded ones never do."""
    await _setup(hass)
    hass.states.async_set("switch.late", "off")
    hass.states.async_set("switch.excluded", "off")
    await hass.async_block_till_done()
    assert hass.states.get("sensor.late_learned_power") is not None
    assert hass.states.get("sensor.excluded_learned_power") is None

    await _switch(hass, "switch.late", "on", 1200, freezer)
    assert hass.states.get("sensor.late_learned_power").attributes["sample_count"] == 1


async def test_kw_meter(hass: HomeAssistant, freezer) -> None:
    await _setup(hass)
    hass.states.async_set(METER, "0.2", {"unit_of_measurement": "kW"})
    await hass.async_block_till_done()
    for state, kw in (("on", 0.25), ("off", 0.2), ("on", 0.25)):
        hass.states.async_set("light.kitchen", state)
        await hass.async_block_till_done()
        hass.states.async_set(METER, str(kw), {"unit_of_measurement": "kW"})
        freezer.tick(timedelta(seconds=5))
        await _advance(hass, 0)
    assert float(hass.states.get(SENSOR).state) == 50.0


async def test_persistence_and_options(hass: HomeAssistant, freezer) -> None:
    entry = await _setup(hass)
    for st, p in (("on", 260), ("off", 200), ("on", 260)):
        await _switch(hass, "light.kitchen", st, p, freezer)
    assert float(hass.states.get(SENSOR).state) == 60.0

    # Change options → entry reloads, learned data survives, new value is used
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_MEASURE_DELAY: 4, CONF_CLEAN_WINDOW: 6, CONF_MIN_SAMPLES: 5,
            CONF_MAX_SAMPLES: 30, CONF_TRACK_LIGHTS: True, CONF_TRACK_SWITCHES: True,
            CONF_EXCLUDED_ENTITIES: [],
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_MIN_SAMPLES] == 5
    state = hass.states.get(SENSOR)
    assert state.state == "unknown"  # 3 samples < new min 5
    assert state.attributes["sample_count"] == 3

    # Options form now shows the *new* value as default
    result = await hass.config_entries.options.async_init(entry.entry_id)
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults[CONF_MIN_SAMPLES] == 5

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_estimated_power_follows_state(hass: HomeAssistant, freezer) -> None:
    """Estimated Power is 0 W while off and the learned value while on."""
    await _setup(hass)
    est = "sensor.kitchen_estimated_power"
    assert hass.states.get(est).state == "0.0"  # off

    await _switch(hass, "light.kitchen", "on", 260, freezer)
    assert hass.states.get(est).state == "unknown"  # on, not learned yet
    await _switch(hass, "light.kitchen", "off", 200, freezer)
    assert hass.states.get(est).state == "0.0"
    await _switch(hass, "light.kitchen", "on", 260, freezer)
    assert float(hass.states.get(est).state) == 60.0
    assert float(hass.states.get(SENSOR).state) == 60.0

    hass.states.async_set("light.kitchen", "off")
    await hass.async_block_till_done()
    assert hass.states.get(est).state == "0.0"
    assert float(hass.states.get(SENSOR).state) == 60.0  # learned value stays

    hass.states.async_set("light.kitchen", "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(est).state == "unknown"


async def test_skips_config_hidden_and_group_entities(hass: HomeAssistant) -> None:
    """No sensors for config switches, hidden entities and light groups."""
    from homeassistant.const import EntityCategory
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "switch", "test", "lock", suggested_object_id="child_lock",
        entity_category=EntityCategory.CONFIG,
    )
    ent_reg.async_get_or_create(
        "switch", "test", "wrapped", suggested_object_id="wrapped",
        hidden_by=er.RegistryEntryHider.INTEGRATION,
    )
    hass.states.async_set("switch.child_lock", "off")
    hass.states.async_set("switch.wrapped", "off")
    hass.states.async_set("light.ground_floor", "off", {"entity_id": ["light.kitchen"]})
    hass.states.async_set("light.hue_room", "off", {"is_hue_group": True})
    await _setup(hass)

    for name in ("child_lock", "wrapped", "ground_floor", "hue_room"):
        assert hass.states.get(f"sensor.{name}_learned_power") is None, name
        assert hass.states.get(f"sensor.{name}_estimated_power") is None, name
    assert hass.states.get(SENSOR) is not None

    # Switching a group does not make the member's measurement dirty
    hass.states.async_set("light.ground_floor", "on", {"entity_id": ["light.kitchen"]})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.ground_floor_learned_power") is None


async def test_excluding_removes_existing_sensors(hass: HomeAssistant) -> None:
    """Sensors of an entity that gets excluded later are removed with their device."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entry = await _setup(hass)
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(SENSOR) is not None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_MEASURE_DELAY: 4, CONF_CLEAN_WINDOW: 6, CONF_MIN_SAMPLES: 3,
            CONF_MAX_SAMPLES: 30, CONF_TRACK_LIGHTS: True, CONF_TRACK_SWITCHES: True,
            CONF_EXCLUDED_ENTITIES: ["light.kitchen"],
        },
    )
    await hass.async_block_till_done()
    assert ent_reg.async_get(SENSOR) is None
    assert ent_reg.async_get("sensor.kitchen_estimated_power") is None
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert not [d for d in devices if (DOMAIN, "light.kitchen") in d.identifiers]


def _device_with_entities(hass, *entities):
    """Create a device of another integration holding the given entities."""
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    other = MockConfigEntry(domain="test")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("test", entities[0][2])}, name="Dev"
    )
    for domain, object_id, unique_id, device_class in entities:
        er.async_get(hass).async_get_or_create(
            domain, "test", unique_id, suggested_object_id=object_id,
            device_id=device.id, config_entry=other, original_device_class=device_class,
        )
    return device


async def test_skips_devices_with_own_power_sensor(hass: HomeAssistant) -> None:
    """A Shelly-Plug-like device measures itself: no WattHound sensors for it."""
    _device_with_entities(
        hass,
        ("switch", "plug", "plug_relay", None),
        ("sensor", "plug_power", "plug_power", "power"),
    )
    _device_with_entities(hass, ("switch", "relay", "relay_only", None))
    hass.states.async_set("switch.plug", "off")
    hass.states.async_set("switch.relay", "off")
    await _setup(hass)

    assert hass.states.get("sensor.plug_learned_power") is None
    assert hass.states.get("sensor.relay_learned_power") is not None


async def test_device_gets_area_of_tracked_entity(hass: HomeAssistant) -> None:
    from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

    area = ar.async_get(hass).async_create("Bad")
    device = _device_with_entities(hass, ("light", "mirror", "mirror", None))
    dr.async_get(hass).async_update_device(device.id, area_id=area.id)
    hass.states.async_set("light.mirror", "off")
    entry = await _setup(hass)

    # Entity ID without area prefix, device in the area of the light
    ent = er.async_get(hass).async_get("sensor.mirror_learned_power")
    assert ent is not None, [e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)]
    assert dr.async_get(hass).async_get(ent.device_id).area_id == area.id

    # An area chosen by the user is kept after a reload
    other_area = ar.async_get(hass).async_create("Flur")
    dr.async_get(hass).async_update_device(ent.device_id, area_id=other_area.id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get(ent.device_id).area_id == other_area.id


async def test_deleting_device_excludes_entity(hass: HomeAssistant) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.watt_hound import async_remove_config_entry_device

    entry = await _setup(hass)
    ent_reg = er.async_get(hass)
    device = dr.async_get(hass).async_get(ent_reg.async_get(SENSOR).device_id)

    assert await async_remove_config_entry_device(hass, entry, device)
    await hass.async_block_till_done()
    assert "light.kitchen" in entry.options[CONF_EXCLUDED_ENTITIES]
    assert "switch.excluded" in entry.options[CONF_EXCLUDED_ENTITIES]  # kept
    assert ent_reg.async_get(SENSOR) is None
    assert hass.states.get(SENSOR) is None
