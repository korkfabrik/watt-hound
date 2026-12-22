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
from custom_components.watt_hound.timing import _Points, reaction, suggest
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
