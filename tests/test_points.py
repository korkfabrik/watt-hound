"""Measuring points: multi-phase loads, sub-meters, the diagnostic entity."""
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.watt_hound.const import (
    CONF_PARENTS,
    CONF_POWER_SENSOR,
    CONF_SUB_METERS,
    DOMAIN,
)
from custom_components.watt_hound.measure import Topology
from custom_components.watt_hound.statistics import DeviceStats
from tests.test_integration import CONFIG, PHASES, W, _advance

L1, L2, L3 = PHASES
UV_OG = "sensor.uv_og_power"
UV_EG = "sensor.uv_eg_power"
BASE = {L1: 200, L2: 100, L3: 50, UV_OG: 30, UV_EG: 20}


def _meters(hass, values):
    for sensor, value in values.items():
        name = {UV_OG: "UV OG", UV_EG: "UV EG"}.get(sensor)
        hass.states.async_set(sensor, str(value), {**W, **({"friendly_name": name} if name else {})})


async def _setup(hass, subs=(), parents=None, lights=("light.kitchen", "light.hall", "switch.heater")):
    _meters(hass, BASE)
    for entity in lights:
        hass.states.async_set(entity, "off", {"friendly_name": entity.split(".")[1].title()})
    data = {**CONFIG, CONF_POWER_SENSOR: PHASES, CONF_SUB_METERS: list(subs), CONF_PARENTS: parents or {}}
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=",".join(PHASES))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _moment(hass, freezer, changes, deltas):
    """Switch, let the meters move by `deltas` from BASE, then back to quiet."""
    for entity, state in changes.items():
        hass.states.async_set(entity, state, {"friendly_name": entity.split(".")[1].title()})
    await hass.async_block_till_done()
    on = next(iter(changes.values())) == "on"
    _meters(hass, {p: BASE[p] + (deltas.get(p, 0) if on else 0) for p in BASE})
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)
    freezer.tick(timedelta(seconds=10))
    await _advance(hass, 0)


async def _toggle(hass, freezer, entity, deltas, times=2):
    for _ in range(times):
        _meters(hass, {p: BASE[p] for p in BASE})
        await _moment(hass, freezer, {entity: "on"}, deltas)
        # off: from the "on" values back to BASE
        hass.states.async_set(entity, "off", {"friendly_name": entity.split(".")[1].title()})
        await hass.async_block_till_done()
        _meters(hass, BASE)
        freezer.tick(timedelta(seconds=15))
        await _advance(hass, 0)


def _attrs(hass, name):
    return hass.states.get(f"sensor.{name}_learned_power").attributes


async def test_multi_phase_load_is_summed(hass: HomeAssistant, freezer) -> None:
    """A 3 × 1 kW heater: 3000 W on all three phases, not 1 kW on one."""
    await _setup(hass)
    await _toggle(hass, freezer, "switch.heater", {L1: 1000, L2: 1001, L3: 999})
    state = hass.states.get("sensor.heater_learned_power")
    assert float(state.state) == 3000.0
    assert state.attributes["phase"] == "phase a power + phase b power + phase c power"
    assert state.attributes["phase_sensor"] is None
    assert hass.states.get("sensor.heater_measuring_point").state == "phase a power + phase b power + phase c power"


async def test_sub_meter_is_the_deeper_point(hass: HomeAssistant, freezer) -> None:
    """Kitchen behind UV OG on L1: read from UV OG, noise on L1 does not matter."""
    await _setup(hass, subs=[UV_OG], parents={UV_OG: [L1]})
    await _toggle(hass, freezer, "light.kitchen", {L1: 60, UV_OG: 60})
    point = hass.states.get("sensor.kitchen_measuring_point")
    assert point.state == "UV OG"
    assert point.attributes["seen_by"] == {"phase a power": 100, "phase b power": 0, "phase c power": 0, "UV OG": 100}
    assert point.attributes["measurements"] == 4
    assert er.async_get(hass).async_get(point.entity_id).entity_category == "diagnostic"
    assert _attrs(hass, "kitchen")["phase"] == "phase a power"  # UV OG hangs off L1
    assert _attrs(hass, "kitchen")["measuring_point"] == "UV OG"

    # Now L1 also gets +9 W from something else: UV OG still reads 60 W
    await _toggle(hass, freezer, "light.kitchen", {L1: 69, UV_OG: 60}, times=3)
    assert float(hass.states.get("sensor.kitchen_learned_power").state) == 60.0


async def test_devices_on_different_sub_meters_do_not_disturb(hass: HomeAssistant, freezer) -> None:
    """Same phase, different sub-meters: together, both measurements count."""
    await _setup(hass, subs=[UV_OG, UV_EG], parents={UV_OG: [L1], UV_EG: [L1]})
    await _toggle(hass, freezer, "light.kitchen", {L1: 60, UV_OG: 60})
    await _toggle(hass, freezer, "light.hall", {L1: 40, UV_EG: 40})
    await _moment(
        hass, freezer, {"light.kitchen": "on", "light.hall": "on"},
        {L1: 100, UV_OG: 60, UV_EG: 40},
    )
    for name, watts in (("kitchen", 60.0), ("hall", 40.0)):
        attrs = _attrs(hass, name)
        assert attrs["dirty_count"] == 0, name
        assert attrs["sample_count"] == 5, name  # 4 alone + 1 together, split by point
        assert float(hass.states.get(f"sensor.{name}_learned_power").state) == watts


async def test_sub_meter_without_parent_hangs_off_all_phases(hass: HomeAssistant, freezer) -> None:
    """No parent known: the sub-meter is still used, the phase stays open."""
    await _setup(hass, subs=[UV_OG])
    await _toggle(hass, freezer, "light.kitchen", {L2: 60, UV_OG: 60})
    assert hass.states.get("sensor.kitchen_measuring_point").state == "UV OG"
    assert _attrs(hass, "kitchen")["phase"] is None


async def test_parent_from_energy_dashboard(hass: HomeAssistant, monkeypatch) -> None:
    from homeassistant.components.energy import data as energy_data

    class Manager:
        data = {"energy_sources": [], "device_consumption": [
            {"stat_consumption": "sensor.uv_og_energy", "stat_rate": UV_OG},
            {
                "stat_consumption": "sensor.office_energy", "stat_rate": UV_EG,
                "included_in_stat": "sensor.uv_og_energy",
            },
        ]}

    async def _manager(_hass):
        return Manager()

    monkeypatch.setattr(energy_data, "async_get_manager", _manager)
    hass.config.components.add("energy")  # the Energy Dashboard is set up
    entry = await _setup(hass, subs=[UV_OG, UV_EG], parents={UV_OG: [L1]})
    topo = hass.data[DOMAIN][entry.entry_id].topology
    assert topo.parents(UV_EG) == [UV_OG]  # from the Energy Dashboard
    assert topo.parents(UV_OG) == [L1]  # set in the options
    assert topo.ancestors(UV_EG) == {UV_OG, L1}


async def test_sub_meter_unavailable(hass: HomeAssistant, freezer) -> None:
    """A dead sub-meter stops only the devices behind it."""
    await _setup(hass, subs=[UV_OG], parents={UV_OG: [L1]})
    await _toggle(hass, freezer, "light.kitchen", {L1: 60, UV_OG: 60})
    await _toggle(hass, freezer, "light.hall", {L2: 40})
    hass.states.async_set(UV_OG, "unavailable")
    await hass.async_block_till_done()
    before = _attrs(hass, "kitchen")["sample_count"]
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("light.hall", "on")
    await hass.async_block_till_done()
    _meters(hass, {L1: 260, L2: 140, L3: 50})
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)
    assert _attrs(hass, "kitchen")["sample_count"] == before  # skipped, not learned wrong
    assert _attrs(hass, "hall")["sample_count"] == 5  # its phase still measures


async def test_sub_meter_below_a_sub_meter(hass: HomeAssistant, freezer) -> None:
    """Three levels: the entity shows the lowest one that saw the step."""
    await _setup(hass, subs=[UV_OG, UV_EG], parents={UV_OG: [L1], UV_EG: [UV_OG]})
    point = hass.states.get("sensor.kitchen_measuring_point")
    assert point.state == "unknown"  # nothing measured yet
    assert point.attributes["points"] == [] and point.attributes["measurements"] == 0

    await _toggle(hass, freezer, "light.kitchen", {L1: 60, UV_OG: 60, UV_EG: 60})
    await _toggle(hass, freezer, "light.hall", {L1: 40, UV_OG: 40})
    assert hass.states.get("sensor.kitchen_measuring_point").state == "UV EG"
    assert hass.states.get("sensor.hall_measuring_point").state == "UV OG"
    assert _attrs(hass, "kitchen")["phase"] == "phase a power"


async def test_sub_meter_removed_from_options(hass: HomeAssistant, freezer) -> None:
    """The device falls back to the next point up, its values stay."""
    entry = await _setup(hass, subs=[UV_OG], parents={UV_OG: [L1]})
    await _toggle(hass, freezer, "light.kitchen", {L1: 60, UV_OG: 60})
    assert hass.states.get("sensor.kitchen_measuring_point").state == "UV OG"
    hass.config_entries.async_update_entry(entry, options={**entry.data, CONF_SUB_METERS: []})
    await hass.async_block_till_done()
    point = hass.states.get("sensor.kitchen_measuring_point")
    assert point.state == "phase a power"
    assert "UV OG" not in point.attributes["seen_by"]
    assert float(hass.states.get("sensor.kitchen_learned_power").state) == 60.0


async def test_options_sub_meters_and_parents(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    _meters(hass, BASE)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    base = {
        CONF_POWER_SENSOR: PHASES, "measure_delay": 4, "clean_window": 6,
        "min_samples": 3, "max_samples": 30, "track_lights": True,
        "track_switches": True, "validate_metered": False, "history_days": 30,
        "energy_min_confidence": 0,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_SUB_METERS: [L1]}
    )
    assert result["errors"] == {CONF_SUB_METERS: "sub_meter_is_mains"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**base, CONF_SUB_METERS: [UV_OG, UV_EG]}
    )
    assert result["step_id"] == "parents"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {UV_OG: [L1], UV_EG: []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SUB_METERS] == [UV_OG, UV_EG]
    assert entry.options[CONF_PARENTS] == {UV_OG: [L1]}
    await hass.async_block_till_done()
    assert hass.states.get("sensor.kitchen_measuring_point") is not None


async def test_single_meter_has_no_measuring_point(hass: HomeAssistant) -> None:
    from tests.test_integration import _setup as setup_single

    await setup_single(hass)
    assert hass.states.get("sensor.kitchen_measuring_point") is None
    assert "measuring_point" not in hass.states.get("sensor.kitchen_learned_power").attributes


# ---------------------------------------------------------------------------


def test_topology() -> None:
    topo = Topology([L1, L2, L3], [UV_OG, UV_EG, "sensor.three_phase"], {UV_OG: [L1], UV_EG: [UV_OG]})
    assert topo.ancestors(UV_EG) == {UV_OG, L1}
    assert topo.ancestors("sensor.three_phase") == {L1, L2, L3}
    assert topo.deepest([L1, UV_OG, UV_EG]) == {UV_EG}
    assert topo.deepest([L1, L2, L3, "sensor.three_phase"]) == {"sensor.three_phase"}
    assert not topo.disturbs(frozenset([UV_EG]), frozenset([L2]))
    assert topo.disturbs(frozenset([UV_EG]), frozenset([L1]))
    assert topo.disturbs(frozenset(["sensor.three_phase"]), frozenset([L2]))
    assert topo.disturbs(None, frozenset([L2]))
    assert topo.single_chain(UV_EG)
    assert not topo.single_chain("sensor.three_phase")


def test_topology_with_a_loop() -> None:
    """Two sub-meters set as each other's parent: no endless loop."""
    topo = Topology([L1], [UV_OG, UV_EG], {UV_OG: [UV_EG], UV_EG: [UV_OG]})
    assert topo.ancestors(UV_OG) == {UV_EG}
    assert topo.ancestors(UV_EG) == {UV_OG}


def test_seen_needs_the_mains() -> None:
    """Only a sub-meter moved: the strongest mains sensor is taken instead."""
    topo = Topology([L1, L2], [UV_OG], {UV_OG: [L1]})
    assert topo.seen({L1: 0.4, L2: 0.0, UV_OG: 60.0}, +1) == {L1}
    assert topo.seen({L1: -60.0, L2: 0.0, UV_OG: -60.0}, -1) == {L1, UV_OG}


def test_location_needs_agreement() -> None:
    topo = Topology([L1, L2], [UV_OG], {UV_OG: [L1]})
    stats = DeviceStats("light.a")
    stats.add_point_votes([L1, UV_OG], topo.points)
    assert stats.location(topo) is None  # one measurement is not enough
    other = DeviceStats("light.a")
    for _ in range(9):
        other.add_point_votes([L1], topo.points)
    stats.merge_points(other)
    assert stats.point_samples == 10
    assert stats.location(topo) == {L1}  # UV OG saw 1 of 10


def test_votes_from_before_measuring_points() -> None:
    """Phase votes stored by 0.6 and earlier keep the phase."""
    stats = DeviceStats.from_dict({"entity_id": "light.a", "phase_votes": {L1: 4, L2: 1}})
    assert stats.point_samples == 5
    assert stats.location(Topology(PHASES)) == {L1}
    again = DeviceStats.from_dict(stats.to_dict())
    assert again.point_votes == {L1: 4, L2: 1}
    assert again.point_samples == 5

    # A sub-meter added later is judged only by measurements it was part of
    topo = Topology(PHASES, [UV_OG], {UV_OG: [L1]})
    for _ in range(2):
        again.add_point_votes([L1, UV_OG], [L1, L2, L3, UV_OG])
    assert again.point_shares()[UV_OG] == 1.0
    assert again.location(topo) == {UV_OG}
