"""Learning from the recorder history."""
from datetime import timedelta

import pytest
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.watt_hound.const import DOMAIN
from tests.test_integration import CONFIG, METER, W, _setup

LEARNED = "sensor.kitchen_learned_power"
ON_TIME = "sensor.kitchen_on_time"
ENERGY = "sensor.kitchen_estimated_energy"
BUTTON = "button.watthound_learn_from_history"


@pytest.fixture(autouse=True)
def _wait_for_background(background_done):
    """See conftest."""


@pytest.fixture
def recorder_first(recorder_mock):
    """All tests here run with a real recorder."""
    return recorder_mock


def _message(hass) -> str | None:
    note = _async_get_or_create_notifications(hass).get("watt_hound_history")
    return None if note is None else note["message"]


def _light(hass, entity, state, brightness=None):
    attrs = {"friendly_name": entity.split(".")[1].title()}
    if brightness is not None:
        attrs["brightness"] = brightness
    hass.states.async_set(entity, state, attrs)


async def _step(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def _switch(hass, freezer, entity, state, meter, brightness=None, pause=20):
    """Switch, meter follows 1 s later, then quiet for `pause` seconds."""
    _light(hass, entity, state, brightness)
    await _step(hass, freezer, 1)
    hass.states.async_set(METER, str(meter), W)
    await _step(hass, freezer, pause)


async def _record_past(hass, freezer):
    """Ten days ago: kitchen learns 60 W (full) and 15 W (25 %), one overlap."""
    freezer.move_to(dt_util.utcnow() - timedelta(days=10))
    hass.states.async_set(METER, "200", W)
    _light(hass, "light.kitchen", "off")
    _light(hass, "light.hall", "off")
    await _step(hass, freezer, 60)
    for _ in range(3):
        await _switch(hass, freezer, "light.kitchen", "on", 260, 255)
        await _switch(hass, freezer, "light.kitchen", "off", 200)
    await _switch(hass, freezer, "light.kitchen", "on", 215, 64)
    await _switch(hass, freezer, "light.kitchen", "off", 200)
    # Hall a few seconds before the kitchen: dirty
    _light(hass, "light.hall", "on")
    await _step(hass, freezer, 3)
    await _switch(hass, freezer, "light.kitchen", "on", 290, 255)
    _light(hass, "light.hall", "off")
    await _step(hass, freezer, 3)
    await _switch(hass, freezer, "light.kitchen", "off", 200, pause=3600 - 28)
    await async_wait_recording_done(hass)


async def test_first_start_learns_from_history(hass: HomeAssistant, freezer) -> None:
    start = dt_util.utcnow()
    await _record_past(hass, freezer)
    freezer.move_to(start)
    _light(hass, "light.kitchen", "off")
    await hass.async_block_till_done()

    await _setup(hass)  # new entry: history is read on start
    await hass.async_block_till_done()

    attrs = hass.states.get(LEARNED).attributes
    assert float(hass.states.get(LEARNED).state) == 60.0  # median filter drops the 15 W
    assert attrs["sample_count"] == 8  # 4 × on + 4 × off, all clean
    assert attrs["dirty_count"] == 2  # the overlap, on and off
    assert attrs["power_by_brightness"]["75-100%"] == 60.0
    assert attrs["power_by_brightness"]["25-50%"] == 15.0

    # Only power is learned: no jump in energy or on-time
    assert float(hass.states.get(ON_TIME).state) == 0.0
    assert float(hass.states.get(ENERGY).state) == 0.0
    assert "8 clean measurements" in _message(hass)
    assert "count from setup onwards" in _message(hass)

    # Pressing the button again reads nothing twice
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LEARNED).attributes["sample_count"] == 8
    assert "No history found" in _message(hass)


async def test_history_does_not_repeat_live_time(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    """An entry set up before the events: they were measured live, not again."""
    start = dt_util.utcnow()
    hass_storage["watt_hound.learned.old_entry"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.learned.old_entry",
        "data": {"devices": []},
    }
    entry = MockConfigEntry(
        domain=DOMAIN, data=CONFIG, unique_id=METER, entry_id="old_entry"
    )
    entry.created_at = start - timedelta(days=20)
    await _record_past(hass, freezer)
    freezer.move_to(start)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _message(hass) is None  # not new: no automatic run

    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(LEARNED).attributes["sample_count"] == 0


async def test_history_learns_synced_lights(hass: HomeAssistant, freezer) -> None:
    """Hall alone and together with the wardrobe: the wardrobe is solved."""
    start = dt_util.utcnow()
    freezer.move_to(start - timedelta(days=5))
    hass.states.async_set(METER, "200", W)
    for entity in ("light.kitchen", "light.hall", "light.wardrobe"):
        _light(hass, entity, "off")
    await _step(hass, freezer, 60)
    for _ in range(3):
        await _switch(hass, freezer, "light.hall", "on", 240)
        await _switch(hass, freezer, "light.hall", "off", 200)
        _light(hass, "light.wardrobe", "on")
        await _switch(hass, freezer, "light.hall", "on", 260)
        _light(hass, "light.wardrobe", "off")
        await _switch(hass, freezer, "light.hall", "off", 200)
    await _step(hass, freezer, 3600)
    await async_wait_recording_done(hass)
    freezer.move_to(start)

    await _setup(hass)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.wardrobe_learned_power")
    assert float(state.state) == 20.0
    assert state.attributes["source"] == "solved"
    assert state.attributes["synced_with"] == ["light.hall"]
    assert float(hass.states.get("sensor.hall_learned_power").state) == 40.0
    assert "6 moments with several devices" in _message(hass)


async def test_history_learns_measuring_points(hass: HomeAssistant, freezer) -> None:
    """Three phases plus a sub-meter: the same rules as live measuring."""
    from custom_components.watt_hound.const import CONF_PARENTS, CONF_POWER_SENSOR, CONF_SUB_METERS
    from tests.test_integration import PHASES

    sub = "sensor.uv_og_power"
    base = dict(zip(PHASES + [sub], (200, 100, 50, 30)))

    def meters(**delta):
        for i, sensor in enumerate(PHASES + [sub]):
            key = ["l1", "l2", "l3", "uv"][i]
            hass.states.async_set(sensor, str(base[sensor] + delta.get(key, 0)), W)

    start = dt_util.utcnow()
    freezer.move_to(start - timedelta(days=5))
    meters()
    _light(hass, "light.kitchen", "off")
    hass.states.async_set("switch.heater", "off", {"friendly_name": "Heater"})
    await _step(hass, freezer, 60)
    for _ in range(3):
        _light(hass, "light.kitchen", "on")
        await _step(hass, freezer, 1)
        meters(l1=60, uv=60)
        await _step(hass, freezer, 20)
        _light(hass, "light.kitchen", "off")
        await _step(hass, freezer, 1)
        meters()
        await _step(hass, freezer, 20)
        hass.states.async_set("switch.heater", "on", {"friendly_name": "Heater"})
        await _step(hass, freezer, 1)
        meters(l1=1000, l2=1000, l3=1000)
        await _step(hass, freezer, 20)
        hass.states.async_set("switch.heater", "off", {"friendly_name": "Heater"})
        await _step(hass, freezer, 1)
        meters()
        await _step(hass, freezer, 20)
    await _step(hass, freezer, 3600)
    await async_wait_recording_done(hass)
    freezer.move_to(start)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**CONFIG, CONF_POWER_SENSOR: PHASES, CONF_SUB_METERS: [sub], CONF_PARENTS: {sub: [PHASES[0]]}},
        unique_id=",".join(PHASES),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert float(hass.states.get("sensor.heater_learned_power").state) == 3000.0
    assert hass.states.get("sensor.heater_learned_power").attributes["phase"] == "phase a power + phase b power + phase c power"
    assert hass.states.get("sensor.kitchen_measuring_point").state == "uv og power"
    assert float(hass.states.get(LEARNED).state) == 60.0
