"""Timing check: how late the meter shows switch actions."""
from datetime import timedelta

import pytest
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.watt_hound.const import DOMAIN
from custom_components.watt_hound.history import _Series
from custom_components.watt_hound.timing import (
    TimingResult,
    _Points,
    async_analyse_timing,
    reaction,
    report_interval,
    suggest,
    timing_message,
)
from tests.test_integration import CONFIG, METER, W, _setup

T0 = dt_util.parse_datetime("2026-12-01T20:00:00+00:00")


def _series(*points: tuple[float, float]) -> _Points:
    """Meter reports (seconds after T0, watts)."""
    return _Points([_Series([{"s": w, "lu": T0.timestamp() + t} for t, w in points], 1.0)])


def test_reaction_late_meter() -> None:
    meter = _series((-60, 200), (6, 212), (40, 212))
    assert reaction(meter, T0, +1) == ("ok", 6.0)


def test_reaction_off_and_noise_before() -> None:
    meter = _series((-60, 212), (2, 210), (4, 200), (30, 201))
    assert reaction(meter, T0, -1) == ("ok", 4.0)


def test_reaction_not_reported() -> None:
    meter = _series((-60, 200))  # deadband: no report for a 2 W lamp
    assert reaction(meter, T0, +1) == ("not_reported", None)


def test_reaction_unclear_when_other_loads_move() -> None:
    meter = _series((-60, 200), (3, 212), (18, 260), (22, 212))
    assert reaction(meter, T0, +1)[0] == "unclear"


def test_suggest() -> None:
    assert suggest([1.0] * 7) is None  # too few
    assert suggest([1.0] * 8) == (2.0, 4)
    lags = [2.0, 3.0, 3.0, 4.0, 5.0, 6.0, 6.0, 5.5, 2.5, 3.5]
    assert suggest(lags) == (7.0, 11)  # 90 % within 6 s, + 1 s


def test_suggest_limits() -> None:
    assert suggest([0.0] * 8) == (2.0, 4)  # never below 2 s
    assert suggest([40.0] * 8) == (30.0, 45)  # never above 30 s
    assert suggest([1.0] * 9 + [25.0]) == (2.0, 4)  # one straggler in ten is ignored


def test_reaction_too_small() -> None:
    assert reaction(_series((-60, 200), (3, 202)), T0, +1) == ("small", None)
    # Moved the other way: not this device either
    assert reaction(_series((-60, 200), (3, 150)), T0, +1) == ("small", None)


def test_reaction_without_meter_value() -> None:
    assert reaction(_series((3, 212)), T0, +1) == ("unclear", None)  # nothing before
    gone = _Points([_Series([
        {"s": "200", "lu": T0.timestamp() - 60}, {"s": "unavailable", "lu": T0.timestamp() + 5},
    ], 1.0)])
    assert reaction(gone, T0, +1) == ("unclear", None)


def test_reaction_drops_back_before_settling() -> None:
    """Another load covers the first report: the time cannot be told."""
    meter = _series((-60, 200), (3, 260), (6, 205), (12, 260))
    assert reaction(meter, T0, +1) == ("unclear", None)


def test_reaction_arrives_after_settle_window_start() -> None:
    assert reaction(_series((-60, 200), (18, 260)), T0, +1) == ("unclear", None)


def test_points_are_summed() -> None:
    """A device on two phases: both reports are needed."""
    start = T0.timestamp()
    phases = _Points([
        _Series([{"s": 100, "lu": start - 60}, {"s": 600, "lu": start + 2}], 1.0),
        _Series([{"s": 0.1, "lu": start - 60}, {"s": 0.6, "lu": start + 5}], 1000.0),  # kW
    ])
    assert reaction(phases, T0, +1) == ("ok", 5.0)


def test_report_interval() -> None:
    def series(*times):
        return _Series([{"s": 1, "lu": t} for t in times], 1.0)

    assert report_interval([series(0, 5, 10, 15, 5000)]) == 5  # the gap does not count
    assert report_interval([series(0, 2), series(0, 4)]) == 3
    assert report_interval([series(0)]) is None


def test_messages() -> None:
    assert "needs the recorder" in timing_message(TimingResult(error="recorder_not_loaded"))
    assert "No usable switch actions in the last 10 days" in timing_message(TimingResult())

    few = timing_message(TimingResult(events=5, lags=[2.0] * 3, not_reported=2, report_interval=1.5))
    assert "Too few clear switch actions for a suggestion (at least 8)" in few
    assert "2 switch actions did not show up on the meter at all" in few
    assert "about every 1.5 s" in few

    fits = TimingResult(
        events=8, lags=[1.0] * 8, delay=2.0, window=4, current_delay=2.0, current_window=4
    )
    assert fits.late_share == 0
    assert "The current timing fits" in timing_message(fits)
    assert "too late" not in timing_message(fits)

    # Exactly 10 % late is still fine, more is not
    late = TimingResult(
        events=10, lags=[1.0] * 9 + [5.0], delay=2.0, window=4, current_delay=4.0, current_window=6
    )
    assert "too late" not in timing_message(late)
    late.lags = [1.0] * 8 + [5.0] * 2
    assert "20 % of the switch actions reach the meter too late" in timing_message(late)


def test_quantiles_without_lags() -> None:
    empty = TimingResult()
    assert empty.p50 is None and empty.p90 is None and empty.late_share == 0


@pytest.fixture(autouse=True)
def _wait_for_background(background_done):
    """See conftest."""


@pytest.fixture
def recorder_first(recorder_mock):
    return recorder_mock


async def test_check_timing_button(hass: HomeAssistant, freezer) -> None:
    """Ten switch actions, the meter reports 6 s late: suggestion 7 s / 11 s."""
    start = dt_util.utcnow()
    freezer.move_to(start - timedelta(days=2))
    hass.states.async_set(METER, "200", W)
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    await hass.async_block_till_done()
    for i in range(10):
        on = i % 2 == 0
        freezer.tick(timedelta(seconds=60))
        hass.states.async_set("light.kitchen", "on" if on else "off", {"friendly_name": "Kitchen"})
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=6))
        hass.states.async_set(METER, "260" if on else "200", W)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.move_to(start)
    entry = await _setup(hass, {**CONFIG, "history_days": 1})

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.watthound_check_timing"}, blocking=True
    )
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    await hass.async_block_till_done()

    note = _async_get_or_create_notifications(hass).get("watt_hound_timing")
    assert note is not None
    message = note["message"]
    assert "10 of them clear" in message
    assert "measure delay 7 s, clean window 11 s" in message
    assert "reach the meter too late" in message
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.timing_suggestion["delay"] == 7.0

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "measure delay 7 s" in result["description_placeholders"]["timing"]


async def test_only_actions_alone_count(hass: HomeAssistant, freezer) -> None:
    """Two lights within seconds, a tiny lamp and a silent meter are told apart."""
    start = dt_util.utcnow()
    freezer.move_to(start - timedelta(hours=5))

    async def switch(entity_id, state):
        hass.states.async_set(entity_id, state)
        await hass.async_block_till_done()

    async def meter(kilowatts):
        hass.states.async_set(METER, str(kilowatts), {**W, "unit_of_measurement": "kW"})
        await hass.async_block_till_done()

    await meter(0.2)
    for light in ("light.kitchen", "light.hall"):
        await switch(light, "off")
    freezer.tick(120)
    await switch("light.kitchen", "on")  # alone: 3 s
    freezer.tick(3)
    await meter(0.26)
    freezer.tick(120)
    await switch("light.kitchen", "off")  # not alone: hall 5 s later
    freezer.tick(5)
    await switch("light.hall", "on")
    await meter(0.24)
    freezer.tick(120)
    await switch("light.hall", "off")  # the meter does not report
    freezer.tick(120)
    await switch("light.hall", "on")  # 1 W: too small
    freezer.tick(2)
    await meter(0.241)
    freezer.tick(120)
    await async_wait_recording_done(hass)
    freezer.move_to(start)
    entry = await _setup(hass, {**CONFIG, "history_days": 1})
    await meter(0.241)  # _setup reports in W

    result = await async_analyse_timing(hass.data[DOMAIN][entry.entry_id])
    assert result.events == 3
    assert result.lags == [pytest.approx(3.0, abs=0.01)]
    assert (result.not_reported, result.too_small, result.unclear) == (1, 1, 0)
    assert result.delay is None  # one is not enough for a suggestion


async def test_without_recorder(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hass.config.components.remove("recorder")
    result = await async_analyse_timing(hass.data[DOMAIN][entry.entry_id])
    hass.config.components.add("recorder")
    assert result.error == "recorder_not_loaded"
