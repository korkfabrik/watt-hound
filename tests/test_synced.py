"""Synced lights: devices that switch in the same moment."""
from datetime import timedelta

from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.watt_hound.const import CONF_ENERGY_MIN_CONFIDENCE, DOMAIN
from custom_components.watt_hound.groups import GroupStore, solve
from custom_components.watt_hound.statistics import DeviceStats, age_factor
from tests.test_integration import CONFIG, METER, W, _advance, _setup, _wait

HALL = "light.hall"
WARDROBE = "light.wardrobe"


def _learned(hass, name):
    return hass.states.get(f"sensor.{name}_learned_power")


async def _moment(hass, freezer, changes, meter, gap=0.0, context=None):
    """Switch several lights in one moment, the meter follows, then quiet."""
    for i, (entity, state) in enumerate(changes.items()):
        if i and gap:
            freezer.tick(timedelta(seconds=gap))
        hass.states.async_set(
            entity, state, {"friendly_name": entity.split(".")[1].title()}, context=context
        )
        await hass.async_block_till_done()
    hass.states.async_set(METER, str(meter), W)
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)
    freezer.tick(timedelta(seconds=10))
    await _advance(hass, 0)


async def _setup_two(hass, config=CONFIG):
    hass.states.async_set(HALL, "off", {"friendly_name": "Hall"})
    hass.states.async_set(WARDROBE, "off", {"friendly_name": "Wardrobe"})
    if config is CONFIG:
        await _setup(hass)
        return
    hass.states.async_set(METER, "200", W)
    entry = MockConfigEntry(domain=DOMAIN, data=config, unique_id=METER)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_member_solved_from_group_and_alone(hass: HomeAssistant, freezer) -> None:
    """Hall alone 40 W; hall + wardrobe together 60 W → wardrobe 20 W."""
    await _setup_two(hass)
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on"}, 240)
        await _moment(hass, freezer, {HALL: "off"}, 200)
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)

    hall = _learned(hass, "hall").attributes
    assert float(_learned(hass, "hall").state) == 40.0
    assert hall["source"] == "measured"
    assert hall["dirty_count"] == 0
    assert hall["group_measurements"] == 4

    state = _learned(hass, "wardrobe")
    assert float(state.state) == 20.0
    assert state.attributes["source"] == "solved"
    assert state.attributes["sample_count"] == 0  # never measured alone
    assert state.attributes["synced_with"] == [HALL]
    assert 0 < state.attributes["confidence"] <= 0.8
    assert hall["synced_with"] == []  # the hall also switches alone

    # The solved value counts like a measured one
    hass.states.async_set(WARDROBE, "on", {"friendly_name": "Wardrobe"})
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.wardrobe_estimated_power").state) == 20.0
    await _wait(hass, freezer, timedelta(hours=1))
    assert round(float(hass.states.get("sensor.wardrobe_estimated_energy").state), 3) == 0.02


async def test_dashboard_marks_calculated_values(hass: HomeAssistant, freezer) -> None:
    from tests.test_dashboard import _render_all

    await _setup_two(hass)
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)
    *_, devices = _render_all(hass)
    assert "| Wardrobe | ⚫ | ≈ 30.0 W |" in devices
    assert "*≈ calculated from moments with several devices (synced lights)*" in devices


async def test_never_apart_is_estimated(hass: HomeAssistant, freezer) -> None:
    """Only ever together: the sum is shared out, with low confidence."""
    await _setup_two(hass)
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)
    for name in ("hall", "wardrobe"):
        state = _learned(hass, name)
        assert float(state.state) == 30.0
        assert state.attributes["source"] == "estimated"
        assert state.attributes["confidence"] <= 0.3
    assert _learned(hass, "hall").attributes["synced_with"] == [WARDROBE]


async def test_energy_waits_for_confidence(hass: HomeAssistant, freezer) -> None:
    """With a confidence threshold, an estimated share counts no energy."""
    await _setup_two(hass, {**CONFIG, CONF_ENERGY_MIN_CONFIDENCE: 50})
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)
    hass.states.async_set(HALL, "on", {"friendly_name": "Hall"})
    await hass.async_block_till_done()
    await _wait(hass, freezer, timedelta(hours=1))
    assert float(hass.states.get("sensor.hall_estimated_energy").state) == 0.0
    assert float(hass.states.get("sensor.hall_on_time").state) >= 1.0  # on-time counts


async def test_automation_with_delay_is_one_moment(hass: HomeAssistant, freezer) -> None:
    """Same automation run (context) 3 s apart: one group, not dirty."""
    await _setup_two(hass)
    for _ in range(2):
        for state, meter in (("on", 260), ("off", 200)):
            await _moment(
                hass, freezer, {HALL: state, WARDROBE: state}, meter, gap=3,
                context=Context(),
            )
    for name in ("hall", "wardrobe"):
        attrs = _learned(hass, name).attributes
        assert attrs["dirty_count"] == 0
        assert attrs["group_measurements"] == 4

    # Without a shared context, 3 s apart is two moments: dirty
    await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260, gap=3)
    assert _learned(hass, "hall").attributes["dirty_count"] == 1


async def test_groups_survive_reload_and_reset(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    await _setup_two(hass)
    for _ in range(2):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(_learned(hass, "wardrobe").state) == 30.0

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.wardrobe_reset_learned_power"}, blocking=True
    )
    await hass.async_block_till_done()
    for name in ("hall", "wardrobe"):
        assert _learned(hass, name).state == "unknown"
        assert _learned(hass, name).attributes["source"] is None


# ---------------------------------------------------------------------------
# Solver and confidence
# ---------------------------------------------------------------------------


def test_solver_splits_by_least_squares() -> None:
    store = GroupStore()
    for _ in range(3):
        store.add([("light.a", 1, None), ("light.b", 1, None)], 30)
        store.add([("light.b", -1, None), ("light.c", -1, None)], -50)  # off
    # Nothing known: estimated shares that add up
    result = solve(store, lambda e, b: None, 3)
    a, b, c = (result[e][None] for e in ("light.a", "light.b", "light.c"))
    assert {a.source, b.source, c.source} == {"estimated"}
    assert round(a.value + b.value) == 30
    assert round(b.value + c.value) == 50

    # A measured alone: B and C follow
    result = solve(store, lambda e, b: 10.0 if e == "light.a" else None, 3)
    assert result["light.b"][None].value == 20.0
    assert result["light.c"][None].value == 30.0
    assert result["light.c"][None].source == "solved"
    assert "light.a" not in result


def test_solver_needs_enough_measurements_and_keeps_brightness() -> None:
    store = GroupStore()
    store.add([("light.a", 1, 3), ("light.b", 1, None)], 50)
    store.add([("light.a", 1, 1), ("light.b", 1, None)], 30)
    assert solve(store, lambda e, b: None, 3) == {}  # 2 < min_samples for each range
    store.add([("light.a", 1, 3), ("light.b", 1, None)], 50)
    store.add([("light.a", 1, 1), ("light.b", 1, None)], 30)
    result = solve(store, lambda e, b: 20.0 if e == "light.b" else None, 2)
    assert result["light.a"][3].value == 30.0
    assert result["light.a"][1].value == 10.0


def test_group_store_round_trip() -> None:
    store = GroupStore(max_samples=2)
    for v in (10, 20, 30):
        store.add([("light.b", -1, None), ("light.a", -1, None)], -v)
    assert store.to_list() == [
        {"terms": [["light.a", 1, None], ["light.b", 1, None]], "values": [20, 30]}
    ]
    again = GroupStore.from_list(store.to_list(), 2)
    assert again.to_list() == store.to_list()
    again.drop("light.a")
    assert again.to_list() == []


def test_confidence_falls_with_age() -> None:
    now = dt_util.utcnow()
    assert age_factor((now - timedelta(days=10)).isoformat(), now) == 1.0
    assert age_factor((now - timedelta(days=105)).isoformat(), now) == 0.75
    assert age_factor((now - timedelta(days=400)).isoformat(), now) == 0.5

    stats = DeviceStats(entity_id="light.a", on_deltas=[60.0] * 9)
    stats.last_clean_ts = now.isoformat()
    assert stats.confidence(3, now) == 1.0
    stats.last_clean_ts = (now - timedelta(days=400)).isoformat()
    assert stats.confidence(3, now) == 0.5

    # A dimmer is judged per brightness range: 60 W and 15 W are no spread
    dimmer = DeviceStats(
        entity_id="light.d", on_deltas=[60.0, 15.0] * 5,
        level_deltas={"3": [60.0] * 5, "1": [15.0] * 5},
    )
    assert dimmer.confidence(3, now) == 1.0
