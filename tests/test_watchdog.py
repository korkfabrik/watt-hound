"""Base load watchdog: loads left running at night, morning and evening reports."""
from datetime import datetime, timedelta

import probatio as vol
import pytest
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.watt_hound.const import (
    CONF_POWER_SENSOR,
    CONF_WATCHDOG,
    DOMAIN,
    WD_DEFAULTS,
)
from custom_components.watt_hound.measure import Topology
from custom_components.watt_hound.watchdog import TOTAL, split, where
from tests.test_integration import CONFIG, METER, PHASES, W, _setup_learned

HIGH = "binary_sensor.watthound_base_load_high"
BASE = "sensor.watthound_base_load"
A, B, C = PHASES


def _local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=dt_util.get_default_time_zone())


def _store(hass_storage, nights=5, evenings=0, points=(), base=200.0, evening=400.0) -> None:
    def days(n, value):
        share = {p: value / len(points) for p in points}
        return [
            {"date": f"2026-12-{i + 1:02}", "values": {TOTAL: value, **share}} for i in range(n)
        ]

    hass_storage["watt_hound.watchdog.wd"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.watchdog.wd",
        "data": {
            "nights": days(nights, base), "evenings": days(evenings, evening),
            "history_done": True,
        },
    }


async def _start(hass, freezer, at: datetime, sensors=(METER,), **config) -> MockConfigEntry:
    freezer.move_to(at)
    for s in sensors:
        hass.states.async_set(s, str(200 / len(sensors)), W)
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="wd", unique_id="wd",
        data={**CONFIG, CONF_POWER_SENSOR: list(sensors), **config},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _run(hass, freezer, until: datetime, watts) -> None:
    """Minute by minute; watts(local time) gives {sensor: W}, None: meter silent."""
    while (now := dt_util.utcnow()) < until:
        for sensor, value in (watts(dt_util.as_local(now)) or {}).items():
            hass.states.async_set(sensor, str(value), W)
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()


def _message(hass) -> str | None:
    note = _async_get_or_create_notifications(hass).get("watt_hound_watchdog")
    return None if note is None else note["message"]


def _fridge(t: datetime) -> float:
    return 200 + (90 if t.minute % 30 < 20 else 0)  # compressor on two thirds of the time


async def test_learns_base_load_and_reports_normal_nights(
    hass: HomeAssistant, freezer, hass_storage
) -> None:
    _store(hass_storage, nights=2)
    await _start(hass, freezer, _local(9, 22, 50))
    assert hass.states.get(BASE).state == "unknown"
    assert hass.states.get(HIGH).state == "unknown"
    await _run(hass, freezer, _local(10, 7, 5), lambda t: {METER: _fridge(t) + 4})
    assert hass.states.get(BASE).state == "200.0"
    assert hass.states.get(BASE).attributes["last_night"] == 204.0
    assert _message(hass) is None  # nothing to compare with yet

    events = async_capture_events(hass, "watt_hound_night_summary")
    await _run(hass, freezer, _local(11, 6, 59), lambda t: {METER: _fridge(t)})
    assert _message(hass) is None  # not before 7:00
    assert hass.states.get(HIGH).state == "off"
    await _run(hass, freezer, _local(11, 7, 1), lambda t: {METER: _fridge(t)})
    assert _message(hass) == "The night was normal. Base load 200 W, usual is 200 W."
    assert events[0].data["normal"] is True


async def test_load_left_running(hass: HomeAssistant, freezer, hass_storage) -> None:
    """On phase B from 1:00 to 3:30, in German."""
    hass.config.language = "de"
    _store(hass_storage, points=PHASES, base=210.0)
    alarms = async_capture_events(hass, "watt_hound_base_load_high")
    await _start(hass, freezer, _local(9, 22, 50), PHASES)

    def watts(t):
        heater = 500 if (1, 0) <= (t.hour, t.minute) < (3, 30) else 0
        return {A: 70, B: 70 + heater, C: 70}

    await _run(hass, freezer, _local(10, 1, 40), watts)
    assert hass.states.get(HIGH).state == "off"
    await _run(hass, freezer, _local(10, 2, 10), watts)
    state = hass.states.get(HIGH)
    assert state.state == "on"
    name = hass.states.get(B).name
    assert (state.attributes["excess_power"], state.attributes["measuring_point"]) == (500, name)
    assert len(alarms) == 1 and _message(hass) is None  # silent at night

    await _run(hass, freezer, _local(10, 4, 0), watts)
    assert hass.states.get(HIGH).state == "off"
    await _run(hass, freezer, _local(10, 7, 1), watts)
    message = _message(hass)
    assert "Heute Nacht lief etwas durch." in message
    assert "Etwa 500 W über der Grundlast von 01:0" in message
    assert "bis 03:3" in message
    assert f"an {name}" in message
    assert len(alarms) == 1


async def test_episode_survives_restart(hass: HomeAssistant, freezer, hass_storage) -> None:
    _store(hass_storage)
    alarms = async_capture_events(hass, "watt_hound_base_load_high")
    entry = await _start(hass, freezer, _local(9, 22, 50))
    await _run(hass, freezer, _local(10, 2, 0), lambda t: {METER: 400})
    assert hass.states.get(HIGH).state == "on"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(HIGH).state == "on"
    await _run(hass, freezer, _local(10, 7, 1), lambda t: {METER: 400})
    assert hass.states.get(HIGH).state == "off"
    assert "still running at the end of the night" in _message(hass)
    assert len(alarms) == 1


async def test_stuck_meter_gives_no_verdict(hass: HomeAssistant, freezer, hass_storage) -> None:
    _store(hass_storage)
    await _start(hass, freezer, _local(9, 22, 50))
    hass.states.async_set(METER, "900", W)
    await _run(hass, freezer, _local(10, 7, 1), lambda t: None)
    assert "No verdict" in _message(hass)
    assert hass.states.get(BASE).attributes["nights"] == 5


async def test_evening_high(hass: HomeAssistant, freezer, hass_storage) -> None:
    _store(hass_storage, evenings=6)
    events = async_capture_events(hass, "watt_hound_evening_high")
    await _start(hass, freezer, _local(9, 21, 25))
    await _run(hass, freezer, _local(9, 22, 2), lambda t: {METER: 450})
    assert events == []  # 50 W more: normal
    await _run(
        hass, freezer, _local(10, 22, 2),
        lambda t: {METER: 900 if t.day == 10 and t.hour > 12 else 200},
    )
    assert len(events) == 1
    assert "900 W, usually about 400 W" in events[0].data["message"]


async def test_learned_lights_are_not_base_load(hass: HomeAssistant, hass_storage) -> None:
    entry = await _setup_learned(hass, hass_storage)
    hass.states.async_set("light.kitchen", "on")
    await hass.async_block_till_done()
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    now = dt_util.utcnow()
    assert watchdog._read(now, unexplained=True)[TOTAL] == 140
    assert watchdog._read(now, unexplained=False)[TOTAL] == 200


async def test_turned_off_in_the_options(hass: HomeAssistant, freezer, hass_storage) -> None:
    entry = await _start(hass, freezer, _local(9, 12))
    assert hass.states.get(HIGH) is not None
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    schema = flow["data_schema"].schema
    data = {str(k): k.default() for k in schema if str(k) != CONF_WATCHDOG}
    night = {"night_start": "22:00:00", "night_end": "22:00:00"}
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {**data, CONF_WATCHDOG: night}
    )
    assert flow["errors"] == {"base": "night_is_empty"}
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**data, CONF_WATCHDOG: {"enabled": False, "threshold": 150, "night_start": "23:00:00"}}
    )
    await hass.async_block_till_done()
    assert hass.states.get(HIGH) is None and hass.states.get(BASE) is None

    # Not touching the section keeps its settings
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], data)
    await hass.async_block_till_done()
    assert entry.options[CONF_WATCHDOG]["enabled"] is False
    assert entry.options[CONF_WATCHDOG]["threshold"] == 150


def _form_data(fields: list[dict]) -> dict:
    """What the frontend fills in: the default of a section beats its fields."""
    data = {}
    for field in fields:
        if "default" in field:
            data[field["name"]] = field["default"]
        elif field.get("type") == "expandable":
            data[field["name"]] = _form_data(field["schema"])
    return data


async def test_form_shows_defaults_then_saved_values(
    hass: HomeAssistant, freezer, hass_storage
) -> None:
    async def shown() -> dict:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        fields = vol.to_field_list(
            flow["data_schema"], custom_serializer=cv.custom_serializer
        )
        hass.config_entries.options.async_abort(flow["flow_id"])
        return _form_data(fields)

    entry = await _start(hass, freezer, _local(9, 12))
    data = await shown()
    assert data[CONF_WATCHDOG] == WD_DEFAULTS

    mine = {**WD_DEFAULTS, "threshold": 50, "night_end": "06:00:00", "morning_time": "07:30:00"}
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**data, CONF_WATCHDOG: mine}
    )
    await hass.async_block_till_done()
    assert (await shown())[CONF_WATCHDOG] == mine
    assert hass.data[DOMAIN][entry.entry_id].watchdog.threshold == 50


def test_night_when_the_clocks_change(hass: HomeAssistant) -> None:
    from custom_components.watt_hound.watchdog import _at

    dt_util.set_default_time_zone(dt_util.get_time_zone("Europe/Berlin"))
    start = _at(datetime(2027, 3, 27).date(), dt_util.parse_time("23:00"))
    end = _at(datetime(2027, 3, 28).date(), dt_util.parse_time("05:00"))
    assert end - start == timedelta(hours=5)


def test_split_and_where() -> None:
    topo = Topology(["a", "b"], ["sub"], {"sub": ["b"]})
    raw = {"a": 100.0, "b": 300.0, "sub": 200.0}
    loads = [(frozenset({"sub"}), 50.0), (frozenset({"a", "b"}), 40.0), (None, 10.0)]
    assert split(raw, topo, loads) == {TOTAL: 300.0, "a": 80.0, "b": 230.0, "sub": 150.0}
    assert split({**raw, "a": None}, topo, []) is None
    assert split({**raw, "sub": None}, topo, []) == {TOTAL: 400.0, "a": 100.0, "b": 300.0}

    base = {TOTAL: 200.0, "a": 100.0, "b": 100.0, "sub": 20.0}
    assert where({**raw, TOTAL: 400.0}, base, topo) == ["sub"]
    assert where({TOTAL: 400.0, "a": 200.0, "b": 200.0}, base, topo) == []


@pytest.fixture
def recorder_first(request):
    if "history" in request.node.name:
        return request.getfixturevalue("recorder_mock")
    return None


async def test_starts_from_history(hass: HomeAssistant, freezer) -> None:
    """Four recorded nights with a fridge; the evenings are higher."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    end = _local(9, 12)
    freezer.move_to(end - timedelta(days=4, hours=2))
    while dt_util.utcnow() < end:
        t = dt_util.as_local(dt_util.utcnow())
        value = 600 if 18 <= t.hour < 23 else 200 + (90 if t.minute < 40 else 0)
        hass.states.async_set(METER, str(value + t.minute / 100), W)
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=10))
    await async_wait_recording_done(hass)

    entry = await _start(hass, freezer, end)
    await hass.async_block_till_done(wait_background_tasks=True)
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    assert len(watchdog.nights) == 4 and len(watchdog._evenings) == 4
    assert 200 <= watchdog.base[TOTAL] <= 201
    assert 600 <= watchdog._evenings[0]["values"][TOTAL] <= 601
