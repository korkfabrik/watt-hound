"""Reset, changed devices and the accuracy check against own power sensors."""
from datetime import timedelta

import pytest
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.watt_hound.const import CONF_VALIDATE_METERED, DOMAIN
from tests.test_integration import (
    CONFIG,
    METER,
    W,
    _advance,
    _device_with_entities,
)

LEARNED = "sensor.kitchen_learned_power"
ENERGY = "sensor.kitchen_estimated_energy"
RESET = "button.kitchen_reset_learned_power"


async def _setup_with(hass, hass_storage, devices, config=CONFIG):
    hass_storage["watt_hound.learned.e1"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.learned.e1",
        "data": {"devices": devices},
    }
    hass.states.async_set(METER, "200", W)
    entry = MockConfigEntry(domain=DOMAIN, data=config, unique_id=METER, entry_id="e1")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _kitchen(watts=60.0, n=4):
    return {
        "entity_id": "light.kitchen", "on_deltas": [watts] * n, "off_deltas": [watts] * n,
        "dirty_count": 2, "last_clean_ts": None, "max_samples": 30,
        "on_seconds": 7200.0, "energy_wh": 120.0,
    }


async def _cycle(hass, freezer, meter_on, meter_off=200, entity="light.kitchen", extra=None):
    """On, meter follows, wait; off, meter follows, wait. extra: other states to set."""
    for state, meter in (("on", meter_on), ("off", meter_off)):
        hass.states.async_set(entity, state, {"friendly_name": entity.split(".")[1].title()})
        await hass.async_block_till_done()
        hass.states.async_set(METER, str(meter), W)
        for sensor, values in (extra or {}).items():
            hass.states.async_set(sensor, str(values[state]), W)
        freezer.tick(timedelta(seconds=5))
        await _advance(hass, 0)
        freezer.tick(timedelta(seconds=10))
        await _advance(hass, 0)


# --- Reset ---------------------------------------------------------------


async def test_reset_button(hass: HomeAssistant, hass_storage) -> None:
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    await _setup_with(hass, hass_storage, [_kitchen()])
    assert float(hass.states.get(LEARNED).state) == 60.0

    await hass.services.async_call("button", "press", {"entity_id": RESET}, blocking=True)
    await hass.async_block_till_done()

    assert hass.states.get(LEARNED).state == "unknown"
    attrs = hass.states.get(LEARNED).attributes
    assert attrs["sample_count"] == 0
    assert attrs["dirty_count"] == 0
    assert float(hass.states.get(ENERGY).state) == 0.12  # energy is kept


# --- Changed devices -------------------------------------------------------


async def test_changed_device_is_relearned(hass: HomeAssistant, hass_storage, freezer) -> None:
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    await _setup_with(hass, hass_storage, [_kitchen()])
    events = async_capture_events(hass, "watt_hound_power_changed")

    # New bulb: 25 W instead of 60 W
    await _cycle(hass, freezer, 225)  # on + off: two outliers, held back
    assert float(hass.states.get(LEARNED).state) == 60.0
    assert hass.states.get(LEARNED).attributes["sample_count"] == 8
    await _cycle(hass, freezer, 225)  # third in a row: switch over

    assert float(hass.states.get(LEARNED).state) == 25.0
    assert hass.states.get(LEARNED).attributes["sample_count"] == 4
    assert len(events) == 1
    assert events[0].data == {"entity_id": "light.kitchen", "old_power": 60.0, "new_power": 25.0}
    note = _async_get_or_create_notifications(hass)["watt_hound_changed_light.kitchen"]
    assert "now draws about 25 W instead of 60 W" in note["message"]


async def test_single_outlier_is_ignored(hass: HomeAssistant, hass_storage, freezer) -> None:
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    await _setup_with(hass, hass_storage, [_kitchen()])
    events = async_capture_events(hass, "watt_hound_power_changed")

    await _cycle(hass, freezer, 225, 200)  # two odd ones (other load?)
    await _cycle(hass, freezer, 260)  # normal again: the odd ones are dropped
    await _cycle(hass, freezer, 225)  # two odd ones again, not three in a row

    assert float(hass.states.get(LEARNED).state) == 60.0
    assert hass.states.get(LEARNED).attributes["sample_count"] == 10
    assert not events


async def test_no_change_detection_while_learning(hass: HomeAssistant, hass_storage, freezer) -> None:
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen"})
    await _setup_with(hass, hass_storage, [_kitchen(n=1)])  # 2 samples only
    await _cycle(hass, freezer, 225)
    assert hass.states.get(LEARNED).attributes["sample_count"] == 4  # all taken as is


# --- Accuracy check ----------------------------------------------------------

PLUG = "switch.plug"
PLUG_POWER = "sensor.plug_power"


async def _setup_plug(hass, hass_storage, validate=True):
    _device_with_entities(
        hass,
        ("switch", "plug", "plug_relay", None),
        ("sensor", "plug_power", "plug_power", "power"),
    )
    hass.states.async_set(PLUG, "off", {"friendly_name": "Plug"})
    hass.states.async_set(PLUG_POWER, "0", W)
    return await _setup_with(hass, hass_storage, [], {**CONFIG, CONF_VALIDATE_METERED: validate})


@pytest.mark.parametrize(
    ("house_step", "hint"),
    [(50, None), (40, "longer measure delay"), (60, "longer clean window")],
)
async def test_accuracy_against_own_power_sensor(
    hass: HomeAssistant, hass_storage, freezer, house_step, hint
) -> None:
    await _setup_plug(hass, hass_storage)
    for _ in range(2):
        await _cycle(
            hass, freezer, 200 + house_step, entity=PLUG,
            extra={PLUG_POWER: {"on": 50, "off": 0}},
        )

    attrs = hass.states.get("sensor.plug_learned_power").attributes
    assert attrs["reference_sensor"] == PLUG_POWER
    assert attrs["reference_power"] == 50.0
    expected = round(1 - abs(house_step / 50 - 1), 3)
    assert attrs["accuracy"] == expected

    accuracy = hass.states.get("sensor.watthound_accuracy")
    assert float(accuracy.state) == round(100 * expected, 1)
    assert accuracy.attributes["devices"] == {"Plug": round(100 * expected, 1)}
    if hint is None:
        assert accuracy.attributes["hint"] is None
    else:
        assert hint in accuracy.attributes["hint"]


async def test_metered_devices_skipped_without_option(hass: HomeAssistant, hass_storage) -> None:
    await _setup_plug(hass, hass_storage, validate=False)
    assert hass.states.get("sensor.plug_learned_power") is None
    assert hass.states.get("sensor.watthound_accuracy") is None


def test_dimmed_range_without_measurements_is_no_change() -> None:
    from datetime import datetime

    from custom_components.watt_hound.statistics import DeviceStats

    stats = DeviceStats(entity_id="light.kitchen")
    now = datetime(2026, 1, 1)
    for _ in range(8):
        stats.add_measurement(60.0, "on", now, level=1.0)
    # 25 % brightness was never measured: 15 W is new, not a changed device
    for _ in range(3):
        assert stats.observe(15.0, "on", now, level=0.3) is None
    assert stats.power_at(0.3) == 15.0
    # Full brightness, three times far off and consistent: changed
    stats.observe(30.0, "on", now, level=1.0)
    stats.observe(30.0, "on", now, level=1.0)
    assert stats.observe(31.0, "on", now, level=1.0) == (60.0, 30.0)
    assert stats.power_at(1.0) == 30.0  # median of 30, 30, 31


def test_dimmer_learned_before_brightness_is_no_change() -> None:
    """Reported: a dimmable light learned before 0.3.0 (average 14.7 W, no
    brightness stored) was taken as changed after three measurements at full
    brightness (28.8 W)."""
    from datetime import datetime

    from custom_components.watt_hound.statistics import DeviceStats

    stats = DeviceStats(entity_id="light.flur_og")
    now = datetime(2026, 1, 1)
    for value in (6.0, 28.9, 9.5, 14.7, 28.5, 7.2, 14.9, 12.1):
        stats.add_measurement(value, "on", now)  # old data: no level
    for _ in range(4):
        assert stats.observe(28.8, "on", now, level=1.0) is None
    assert stats.level_deltas == {"3": [28.8] * 4}
    assert stats.power_at(1.0) == 28.8

    # Once the range has enough own measurements, a real change is found
    for _ in range(2):
        stats.observe(28.8, "on", now, level=1.0)
    stats.observe(12.0, "on", now, level=1.0)
    stats.observe(12.0, "on", now, level=1.0)
    assert stats.observe(12.2, "on", now, level=1.0) == (28.8, 12.0)
