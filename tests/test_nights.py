"""Night consumption: finding the night, its typical hour, comparing weeks."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.watt_hound.const import CONF_POWER_SENSOR, CONF_WATCHDOG, DOMAIN
from custom_components.watt_hound.nights import compare, find_night, mostly_on, typical_hour
from custom_components.watt_hound.watchdog import TOTAL
from tests.test_integration import CONFIG, METER, W
from tests.test_watchdog import _message

NIGHT = "sensor.watthound_night_consumption"


@pytest.fixture
def recorder_first(request):
    if "history" in request.node.name:
        return request.getfixturevalue("recorder_mock")
    return None


def t(clock: str) -> datetime:
    """Evening times on day 1, the others on day 2."""
    hour, minute = map(int, clock.split(":"))
    return datetime(2026, 12, 1 if hour >= 12 else 2, hour, minute, tzinfo=timezone.utc)


def on(*spans: str) -> list[tuple[datetime, datetime]]:
    return [tuple(t(c) for c in s.split("-")) for s in spans]


EVENING = ["17:00-22:30", "18:00-23:06"]


@pytest.mark.parametrize(
    ("lamps", "switches", "last", "expected"),
    [
        # Half an hour after the last lamp, until someone gets up
        ([*EVENING, "6:30-7:30"], [], "8:10", "23:36-6:30"),
        # A short light at 3:00, in two rooms, does not end it
        ([*EVENING, "3:00-3:04", "3:01-3:06", "6:30-7:30"], [], "8:10", "23:36-6:30"),
        # Up again soon after: the night begins later
        ([*EVENING, "0:30-0:50", "6:30-7:30"], [], "8:10", "1:20-6:30"),
        # Nobody home: dark hours only
        ([], [], "8:10", "20:30-8:10"),
        # Summer: no light in the morning, sunrise ends it
        (["22:12-22:48"], [], "5:00", "23:18-5:00"),
        # A switch ends it too, but not in the first three hours, nor for a moment
        (EVENING, ["1:00-2:00", "4:00-4:05", "5:15-6:00"], "8:10", "23:36-5:15"),
        # A lamp forgotten all night: unclear
        ([*EVENING, "19:00-8:00"], [], "8:10", None),
        # Too short
        ([*EVENING, "2:00-3:30"], [], "5:00", None),
    ],
)
def test_find_night(lamps, switches, last, expected) -> None:
    found = find_night(on(*lamps), on(*switches), t("20:00"), t(last))
    assert found == (on(expected)[0] if expected else None)


def test_lamps_that_burn_every_night() -> None:
    days = {f"2026-12-0{n}": ["light.porch"] for n in range(1, 6)}
    days["2026-12-05"] = ["light.porch", "light.kitchen"]
    assert mostly_on(days, "2026-12-06") == {"light.porch"}
    assert mostly_on(days, "2026-12-01") == {"light.porch"}  # first night: later ones count
    assert mostly_on({"2026-12-01": ["light.kitchen"]}, "2026-12-02") == set()


def _samples(watts, hours=6):
    return [(t("23:00") + timedelta(minutes=m), {TOTAL: watts(m)}) for m in range(hours * 60)]


def _fridge(m: int, on_for: int = 15) -> float:
    return 200 + (90 if m % 45 < on_for else 0)


def test_typical_hour() -> None:
    def typical(watts):
        return typical_hour(_samples(watts), t("23:00"), t("5:00"))[TOTAL]

    normal = typical(_fridge)
    assert 215 <= normal <= 235
    # One dishwasher run (1 kWh) does not count, a fridge that runs longer does
    assert abs(typical(lambda m: _fridge(m) + (2000 if 30 <= m < 60 else 0)) - normal) < 15
    assert typical(lambda m: _fridge(m, 30)) - normal > 30
    # Too many gaps
    half = [s for i, s in enumerate(_samples(_fridge)) if i % 2]
    assert typical_hour(half, t("23:00"), t("5:00")) is None


TODAY = date(2026, 12, 30)


def _nights(watts, count: int) -> list[dict]:
    """watts(days ago)"""
    return [
        {"date": (TODAY - timedelta(days=n)).isoformat(), "values": {TOTAL: float(watts(n))}}
        for n in range(count - 1, -1, -1)
    ]


def test_compare_weeks() -> None:
    assert compare(_nights(lambda n: 230, 20), TODAY) is None  # 21 are needed
    recent, before = compare(_nights(lambda n: 255 if n < 7 else 230, 21), TODAY)
    assert (recent[TOTAL], before[TOTAL]) == (255, 230)
    # 1 W more every night: seen against weeks ago
    recent, before = compare(_nights(lambda n: 300 - n, 60), TODAY)
    assert recent[TOTAL] - before[TOTAL] == 38.5


async def _start(hass, freezer, hass_storage, nights, language="en") -> MockConfigEntry:
    now = datetime(2026, 12, 30, 12, tzinfo=dt_util.get_default_time_zone())
    freezer.move_to(now)
    hass.config.language = language
    hass_storage["watt_hound.watchdog.wd"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.watchdog.wd",
        "data": {"consumption": nights, "history_done": True},
    }
    hass.states.async_set(METER, "200", W)
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="wd", unique_id="wd", data={**CONFIG, CONF_POWER_SENSOR: [METER]}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_rise_is_reported_once(hass: HomeAssistant, freezer, hass_storage) -> None:
    events = async_capture_events(hass, "watt_hound_night_consumption_high")
    entry = await _start(
        hass, freezer, hass_storage, _nights(lambda n: 255 if n < 7 else 225, 60), "de"
    )
    state = hass.states.get(NIGHT)
    assert (state.state, state.attributes["usual"]) == ("255.0", 225.0)
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    now = dt_util.utcnow()
    watchdog._send_morning(now, watchdog._judge_rise(now))
    await hass.async_block_till_done()
    assert _message(hass) == (
        "Das Haus braucht nachts mehr als vor einigen Wochen: 255 statt 225 Wh pro Stunde."
    )
    assert events[0].data["excess_power"] == 30
    assert watchdog._judge_rise(now) is None  # not every morning

    watchdog._consumption = _nights(lambda n: 285 if n < 7 else 225, 60)
    assert watchdog._judge_rise(now)["power"] == 285  # rose again by as much
    watchdog._consumption = _nights(lambda n: 230, 60)
    assert watchdog._judge_rise(now) is None and watchdog._reported is None


async def test_small_rise_and_less_are_no_news(hass: HomeAssistant, freezer, hass_storage) -> None:
    entry = await _start(hass, freezer, hass_storage, _nights(lambda n: 245 if n < 7 else 230, 60))
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    now = dt_util.utcnow()
    assert watchdog._judge_rise(now) is None  # 15 W
    watchdog._consumption = _nights(lambda n: 540 if n < 7 else 500, 60)
    assert watchdog._judge_rise(now) is None  # 40 W, but only 8 %
    watchdog._consumption = _nights(lambda n: 90 if n < 7 else 230, 60)
    assert watchdog._judge_rise(now) is None  # holidays


async def _record(hass, freezer, until, light="light.kitchen") -> None:
    """Ten minute steps: lamp from 17:00 to 22:30 and from 6:00, porch all night."""
    while dt_util.utcnow() < until:
        now = dt_util.as_local(dt_util.utcnow())
        clock = now.hour + now.minute / 60
        hass.states.async_set("light.porch", "on" if clock >= 17 or clock < 8 else "off")
        hass.states.async_set(light, "on" if 17 <= clock < 22.5 or 6 <= clock < 8 else "off")
        value = 200 + (90 if now.minute < 20 else 0) + (400 if 17 <= clock < 22.5 else 0)
        hass.states.async_set(METER, str(value + now.minute / 100), W)
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=10))


async def test_night_from_history(hass: HomeAssistant, freezer) -> None:
    """Read back at setup, then every morning with the report; nothing is switched."""
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    calls = async_capture_events(hass, "call_service")
    zone = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 12, 5, 12, tzinfo=zone))
    await _record(hass, freezer, datetime(2026, 12, 9, 12, tzinfo=zone))
    await async_wait_recording_done(hass)

    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="wd", unique_id="wd", data={**CONFIG, CONF_POWER_SENSOR: [METER]}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(NIGHT)
    assert state.attributes["nights"] == 4
    assert state.attributes["detected"] is True
    start, end = (
        dt_util.as_local(dt_util.parse_datetime(state.attributes[k]))
        for k in ("night_start", "night_end")
    )
    assert (start.day, start.hour, start.minute) == (8, 23, 0)
    assert (end.day, end.hour, end.minute) == (9, 6, 0)
    assert 229 <= float(state.state) <= 231
    assert 1.59 <= state.attributes["energy_kwh"] <= 1.63  # 230 W for 7 h

    # A meter that is down has no unit: wait instead of reading W as kW
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    assert watchdog._can_read_nights()
    hass.states.async_set(METER, "unavailable")
    assert not watchdog._can_read_nights()

    await _record(hass, freezer, datetime(2026, 12, 10, 7, tzinfo=zone))
    freezer.move_to(datetime(2026, 12, 10, 7, 1, tzinfo=zone))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(NIGHT).attributes["nights"] == 5
    assert calls == []


async def test_history_error_keeps_the_morning_report(hass: HomeAssistant, freezer) -> None:
    """The night cannot be read: the summary still comes."""
    zone = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 12, 9, 6, 58, tzinfo=zone))
    hass.states.async_set(METER, "200", W)
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="wd", unique_id="wd", data={**CONFIG, CONF_POWER_SENSOR: [METER]}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    watchdog = hass.data[DOMAIN][entry.entry_id].watchdog
    watchdog._summary = {
        "end": datetime(2026, 12, 9, 5, tzinfo=zone).isoformat(),
        "base": 200.0, "low": 200.0, "episodes": [],
    }
    freezer.move_to(datetime(2026, 12, 9, 7, 1, tzinfo=zone))
    with patch.object(watchdog, "_read_night", side_effect=RuntimeError("no database")):
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _message(hass).startswith("The night was normal")
    assert watchdog._checked == "2026-12-09"


async def test_forgotten_lamp_history_uses_the_fixed_times(hass: HomeAssistant, freezer) -> None:
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    zone = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 12, 8, 16, tzinfo=zone))
    hass.states.async_set("light.kitchen", "on")
    await _record(hass, freezer, datetime(2026, 12, 9, 8, tzinfo=zone), "light.hall")
    await async_wait_recording_done(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="wd", unique_id="wd",
        data={**CONFIG, CONF_POWER_SENSOR: [METER], CONF_WATCHDOG: {"night_end": "04:00:00"}},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    attrs = hass.states.get(NIGHT).attributes
    assert attrs["detected"] is False
    assert dt_util.as_local(dt_util.parse_datetime(attrs["night_end"])).hour == 4
