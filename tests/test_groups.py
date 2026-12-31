"""Groups of devices that switch together: finding, showing, calibrating, suggesting."""
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.components.persistent_notification import _async_get_or_create_notifications
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.watt_hound import async_remove_config_entry_device, calibration
from custom_components.watt_hound.const import (
    CONF_CAL_AUTOMATIONS,
    CONF_CAL_ENTITIES,
    CONF_CAL_LEVELS,
    CONF_EXCLUDED_ENTITIES,
    DOMAIN,
)
from custom_components.watt_hound.statistics import DeviceStats
from custom_components.watt_hound.synced import SyncGroups
from tests.test_calibration import (
    CAL_CONFIG,
    DIMMABLE,
    HALL,
    METER,
    SYNC,
    W,
    WARDROBE,
    _calibration,
    _confirm,
    _message,
    _press,
    _run,
    _setup,
)

A, B, C, D = "light.a", "light.b", "light.c", "light.d"
POWER = "sensor.group_hall_wardrobe_group_power"
BUTTON = "button.group_hall_wardrobe_calibrate"


# ---------------------------------------------------------------------------
# Finding groups
# ---------------------------------------------------------------------------


def _update(groups, shares):
    """shares: {(a, b): how often b switches when a does}"""
    return groups.update(list(shares), lambda a, b: shares.get((a, b), 0.0))


def _mutual(*pairs, share=1.0):
    return {p: share for a, b in pairs for p in ((a, b), (b, a))}


def test_both_sides_must_agree() -> None:
    groups = SyncGroups()
    assert not _update(groups, {(A, B): 1.0, (B, A): 0.79})
    assert groups.groups == {}
    assert _update(groups, {(A, B): 1.0, (B, A): 0.8})
    assert groups.groups == {1: [A, B]}
    assert groups.group_of(B) == 1 and groups.group_of(C) is None


def test_chain_is_one_group() -> None:
    groups = SyncGroups()
    _update(groups, _mutual((A, B), (C, D), (B, C)))
    assert groups.groups == {1: [A, B, C, D]}


def test_pair_stays_down_to_60_percent() -> None:
    groups = SyncGroups()
    _update(groups, _mutual((A, B)))
    assert not _update(groups, _mutual((A, B), share=0.6))
    assert groups.groups == {1: [A, B]}
    assert _update(groups, _mutual((A, B), share=0.59))
    assert groups.groups == {}
    assert not _update(groups, _mutual((A, B), share=0.79))  # once apart: 80 % again
    assert _update(groups, _mutual((A, B), share=0.8))
    assert groups.groups == {1: [A, B]}  # and its number is back


def test_number_stays_with_most_common_members() -> None:
    groups = SyncGroups()
    _update(groups, _mutual((A, B)))
    _update(groups, _mutual((A, B), (B, C)))
    assert groups.groups == {1: [A, B, C]}
    # Splits: the larger part keeps the number
    _update(groups, _mutual((A, B), (B, C), (C, D), ("light.e", "light.f"), ("light.f", D)))
    _update(groups, _mutual((A, B), (C, D), (D, "light.e"), ("light.e", "light.f")))
    assert groups.groups == {1: [C, D, "light.e", "light.f"], 2: [A, B]}


def test_groups_round_trip() -> None:
    groups = SyncGroups()
    _update(groups, _mutual((A, B), (C, D)))
    _update(groups, _mutual((C, D)))
    again = SyncGroups.from_dict(groups.to_dict())
    assert again.groups == {2: [C, D]}
    _update(again, _mutual((C, D), share=0.7))  # still a pair after the restart
    assert again.groups == {2: [C, D]}
    _update(again, _mutual((A, B), (C, D)))
    assert again.groups == {2: [C, D], 3: [A, B]}  # no number is used twice
    assert SyncGroups.from_dict(None).groups == {}


def test_old_habits_fade() -> None:
    stats = DeviceStats(entity_id=A)
    for _ in range(500):
        stats.add_switch([B])
    assert stats.switch_count < 50 and stats.synced_share(B, 3) > 0.95
    alone = 0
    while stats.synced_share(B, 3) >= 0.6:
        stats.add_switch([])
        alone += 1
    assert 10 <= alone <= 25


# ---------------------------------------------------------------------------
# Showing groups
# ---------------------------------------------------------------------------


def _device(hass, entity_id):
    entry = er.async_get(hass).async_get(entity_id)
    return dr.async_get(hass).async_get(entry.device_id)


def _dissolve(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for e in (HALL, WARDROBE):
        coordinator.get_stats(e).partners = {}
    coordinator._update_groups()
    coordinator._notify_listeners()
    return coordinator


async def test_group_device(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage)
    state = hass.states.get(POWER)
    assert state.state == "unknown"  # nothing learned yet
    assert [m["entity_id"] for m in state.attributes["members"]] == [HALL, WARDROBE]
    assert state.attributes["lowest_confidence"] == 0.0
    # The dashboard takes sensors with these for a device
    assert "confidence" not in state.attributes and "tracked_entity" not in state.attributes
    device = _device(hass, POWER)
    assert (device.name, device.model) == ("Group Hall, Wardrobe", "Synced group")
    assert _device(hass, BUTTON).id == device.id
    # No energy sensor: the lights count theirs
    assert len(er.async_entries_for_device(er.async_get(hass), device.id)) == 2


async def test_group_name_in_german(hass: HomeAssistant, hass_storage) -> None:
    hass.config.language = "de"
    await _setup(hass, hass_storage)
    assert hass.states.get("button.gruppe_hall_wardrobe_calibrate") is not None


async def test_group_found_while_running(hass: HomeAssistant, freezer) -> None:
    from tests.test_synced import _moment, _setup_two

    await _setup_two(hass, CAL_CONFIG)
    for i in range(3):
        assert hass.states.get(POWER) is None
        await _moment(hass, freezer, {HALL: "off" if i % 2 else "on",
                                      WARDROBE: "off" if i % 2 else "on"}, 200 if i % 2 else 260)
    await hass.async_block_till_done()
    assert float(hass.states.get(POWER).state) == 60.0
    assert hass.states.get(BUTTON) is not None


async def test_dissolved_group(hass: HomeAssistant, hass_storage) -> None:
    """Unavailable at first, removed with the next start; the lights stay."""
    home, entry = await _setup(hass, hass_storage)
    _dissolve(hass, entry)
    assert hass.states.get(POWER).state == "unavailable"
    assert hass.states.get(BUTTON).state == "unavailable"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(POWER) is None and hass.states.get(BUTTON) is None
    assert er.async_get(hass).async_get(POWER) is None
    assert hass.states.get("sensor.hall_learned_power") is not None


async def test_group_survives_reload(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage)
    device = _device(hass, POWER)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _device(hass, POWER).id == device.id
    assert hass.states.get(POWER).state == "unknown"


async def test_deleting_the_group_device(hass: HomeAssistant, hass_storage) -> None:
    """Never excludes a light; only possible once the group fell apart."""
    home, entry = await _setup(hass, hass_storage)
    before = CAL_CONFIG[CONF_EXCLUDED_ENTITIES]
    device = _device(hass, POWER)
    assert not await async_remove_config_entry_device(hass, entry, device)
    _dissolve(hass, entry)
    assert await async_remove_config_entry_device(hass, entry, device)
    assert {**entry.data, **entry.options}[CONF_EXCLUDED_ENTITIES] == before


async def test_excluded_light_leaves_the_group(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage)
    hass.config_entries.async_update_entry(
        entry, options={**CAL_CONFIG, CONF_EXCLUDED_ENTITIES: [WARDROBE]}
    )
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id].sync_groups.groups == {}
    assert hass.states.get(POWER) is None


# ---------------------------------------------------------------------------
# Calibrating a group
# ---------------------------------------------------------------------------


async def test_calibrate_group(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for _ in range(4):
        coordinator._groups.add([(HALL, 1, 3), (WARDROBE, 1, None)], 61.0)
    await _press(hass, BUTTON)
    assert home.calls == []  # only the plan
    await _confirm(hass)
    await _run(hass, freezer, _calibration(hass, entry))
    message = _message(hass)
    assert "Calibration finished" in message and "Everything is back as before" in message
    assert "changed the meter by 61 W, the single values add up to" in message
    assert hass.states.get(HALL).attributes["brightness"] == 128
    assert hass.states.get(SYNC).state == "on"
    state = hass.states.get(POWER)
    assert float(state.state) == pytest.approx(
        sum(m["power"] for m in state.attributes["members"])
    )
    assert {m["source"] for m in state.attributes["members"]} == {"measured"}


async def test_member_not_enabled_is_never_switched(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    home, entry = await _setup(hass, hass_storage, {**CAL_CONFIG, CONF_CAL_ENTITIES: [HALL]})
    await _press(hass, BUTTON)
    assert "**Left out, not enabled for calibration:** Wardrobe" in _message(hass)
    await _confirm(hass)
    await _run(hass, freezer, _calibration(hass, entry))
    assert "Calibration finished" in _message(hass)
    assert {c.data["entity_id"] for c in home.calls} == {HALL, SYNC}


async def test_group_button_only_with_an_enabled_member(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage)
    assert hass.states.get(BUTTON) is not None
    hass.config_entries.async_update_entry(entry, options={**CAL_CONFIG, CONF_CAL_ENTITIES: []})
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(BUTTON) is None
    assert hass.states.get(POWER) is not None


async def test_automation_cannot_press_the_group_button(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage)
    with pytest.raises(ServiceValidationError):
        await _press(hass, BUTTON, Context())
    assert _message(hass) == ""


async def test_group_plan_names_who_is_missing(hass: HomeAssistant, hass_storage) -> None:
    config = {**CAL_CONFIG, CONF_CAL_AUTOMATIONS: []}
    home, entry = await _setup(hass, hass_storage, config)
    hass.states.async_set(WARDROBE, "unavailable", {"friendly_name": "Wardrobe"})
    await _press(hass, BUTTON)
    assert "**Left out, not available:** Wardrobe" in _message(hass)
    assert "If an automation switches these lights together" in _message(hass)
    hass.states.async_set(HALL, "unavailable", {"friendly_name": "Hall"})
    await _press(hass, BUTTON)
    assert "No light of the group can be calibrated" in _message(hass)
    _dissolve(hass, entry)
    assert "does not exist any more" in _calibration(hass, entry).make_group_plan(1)


async def test_large_group_takes_the_least_known(hass: HomeAssistant, hass_storage) -> None:
    """8 dimmable lights in all ranges do not fit; the best known one waits."""
    lights = [f"light.l{i}" for i in range(8)]
    config = {**CAL_CONFIG, CONF_CAL_ENTITIES: lights, CONF_CAL_LEVELS: "all"}
    home, entry = await _setup(hass, hass_storage, config)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for light in lights:
        hass.states.async_set(light, "off", DIMMABLE)
        stats = coordinator._get_or_create_stats(light)
        stats.switch_count = 6
        stats.partners = dict.fromkeys(lights, 6)
        del stats.partners[light]
    for _ in range(6):
        coordinator.get_stats("light.l2").add_measurement(20, "on", dt_util.utcnow(), 1.0)
    coordinator._update_groups()
    plan = _calibration(hass, entry).make_group_plan(coordinator.sync_groups.group_of(lights[0]))
    assert len(plan.entities) == 7
    assert plan.skipped == {"light.l2": calibration.SKIP_FULL}
    assert plan.switches <= calibration.CAL_MAX_SWITCHES


# ---------------------------------------------------------------------------
# Suggesting a calibration
# ---------------------------------------------------------------------------


def _suggestion(hass):
    note = _async_get_or_create_notifications(hass).get("watt_hound_calibration_suggested")
    return None if note is None else note["message"]


async def _ten_o_clock(hass, freezer, days=1):
    """The daily check, `days` later."""
    now = dt_util.now() + timedelta(days=days)
    freezer.move_to(now.replace(hour=10, minute=0, second=0, microsecond=500000))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _setup_unsure(hass, hass_storage, config=CAL_CONFIG):
    """Hall and wardrobe always together: only their sum is known."""
    home, entry = await _setup(hass, hass_storage, config)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    for e in (HALL, WARDROBE):
        coordinator.get_stats(e).switch_count = 10
        coordinator.get_stats(e).partners = {HALL if e == WARDROBE else WARDROBE: 10}
    for _ in range(10):
        coordinator._groups.add([(HALL, 1, None), (WARDROBE, 1, None)], 60.0)
    coordinator._solution = None
    coordinator._notify_listeners()
    return home, coordinator


async def test_suggests_and_tells_once_a_week(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, coordinator = await _setup_unsure(hass, hass_storage)
    services = async_capture_events(hass, EVENT_CALL_SERVICE)
    why = hass.states.get("sensor.hall_learned_power").attributes["calibration_suggested"]
    assert "never switched alone" in why
    assert set(hass.states.get(POWER).attributes["calibration_suggested"]) == {HALL, WARDROBE}

    # Told about the hall only, then the wardrobe comes in addition
    coordinator.get_stats(WARDROBE).switch_count = 9
    await _ten_o_clock(hass, freezer)
    assert "**Group Hall, Wardrobe** (Hall: never" in _suggestion(hass)
    assert "Wardrobe: " not in _suggestion(hass)
    coordinator.get_stats(WARDROBE).switch_count = 10
    await _ten_o_clock(hass, freezer, 6)
    assert "Wardrobe: " not in _suggestion(hass)  # a week is not over
    await _ten_o_clock(hass, freezer, 1)
    assert "Wardrobe: " in _suggestion(hass)

    # Nothing new: no more messages
    _async_get_or_create_notifications(hass).clear()
    await _ten_o_clock(hass, freezer, 14)
    assert _suggestion(hass) is None
    assert services == [] and home.calls == []


async def test_no_suggestion_when_it_does_not_apply(hass: HomeAssistant, hass_storage) -> None:
    home, coordinator = await _setup_unsure(
        hass, hass_storage, {**CAL_CONFIG, CONF_CAL_ENTITIES: [HALL]}
    )
    reason = coordinator.advisor.reason
    assert reason(WARDROBE) is None  # not enabled
    assert reason(HALL) is not None
    stats = coordinator.get_stats(HALL)
    stats.switch_count = 9
    assert reason(HALL) is None  # may still learn by itself
    stats.switch_count = 10

    # Smaller than what the meter moves on its own: calibrating cannot help
    noise_cap = coordinator.noise_cap
    coordinator.noise_cap = lambda _entity_id: 0.5
    assert reason(HALL) is None
    coordinator.noise_cap = noise_cap

    stats.calibrated_ts = (dt_util.utcnow() - timedelta(days=29)).isoformat()
    assert reason(HALL) is None
    stats.calibrated_ts = (dt_util.utcnow() - timedelta(days=31)).isoformat()
    assert reason(HALL) is not None


async def test_suggests_old_measurements(hass: HomeAssistant, hass_storage) -> None:
    home, coordinator = await _setup_unsure(hass, hass_storage)
    stats = coordinator.get_stats(HALL)
    for days, suggested in ((0, False), (170, True)):
        stats.reset()
        for _ in range(10):
            stats.add_measurement(40, "on", dt_util.utcnow() - timedelta(days=days))
        assert (coordinator.advisor.reason(HALL) == "last measured 170 days ago") is suggested


async def test_calibration_ends_the_suggestion(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, coordinator = await _setup_unsure(hass, hass_storage)
    await _press(hass, BUTTON)
    await _confirm(hass)
    await _run(hass, freezer, coordinator.calibration)
    assert coordinator.advisor.suggestions() == {}
    for e in (HALL, WARDROBE):
        assert coordinator.get_stats(e).calibrated_ts is not None


async def test_stopped_run_does_not_count(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, coordinator = await _setup_unsure(hass, hass_storage)
    cal = coordinator.calibration
    await _press(hass, BUTTON)
    await _confirm(hass)
    await _run(hass, freezer, cal, until=lambda: cal.current is not None)
    await _press(hass, "button.watthound_stop_calibration")
    await _run(hass, freezer, cal)
    assert coordinator.get_stats(HALL).calibrated_ts is None
    assert HALL in coordinator.advisor.suggestions()


@pytest.mark.parametrize("name", ["dashboard.yaml", "dashboard_view.yaml"])
async def test_dashboard_with_group(hass: HomeAssistant, hass_storage, name) -> None:
    await _setup_unsure(hass, hass_storage)
    text = (Path(__file__).parent.parent / "docs" / name).read_text()

    def cards(node):
        if isinstance(node, dict):
            if node.get("type") == "markdown":
                yield node["content"]
            node = list(node.values())
        for value in node if isinstance(node, list) else ():
            yield from cards(value)

    house, on_now, learning, devices = (
        Template(c, hass).async_render(parse_result=False) for c in cards(yaml.safe_load(text))
    )
    assert "| Devices on | 1 of 2 |" in house  # the group is no device
    assert "Group" not in on_now + learning + devices
    assert "\n- Hall: never switched alone" in learning
    assert "\n- Wardrobe: never switched alone" in learning
