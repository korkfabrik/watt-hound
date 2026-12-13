"""Dimmable lights: power is learned per brightness range."""
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant

from custom_components.watt_hound.statistics import DeviceStats
from tests.test_integration import METER, W, _advance, _setup, _wait

LIGHT = "light.kitchen"
LEARNED = "sensor.kitchen_learned_power"
ESTIMATED = "sensor.kitchen_estimated_power"
ENERGY = "sensor.kitchen_estimated_energy"


def _light(hass, state, brightness=None, entity=LIGHT):
    attrs = {"friendly_name": entity.split(".")[1].title()}
    if brightness is not None:
        attrs["brightness"] = brightness
    hass.states.async_set(entity, state, attrs)


async def _toggle(hass, freezer, state, brightness, meter_after):
    """Switch the light, let the meter follow, wait past the clean window."""
    _light(hass, state, brightness)
    await hass.async_block_till_done()
    hass.states.async_set(METER, str(meter_after), W)
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)
    freezer.tick(timedelta(seconds=10))
    await _advance(hass, 0)


async def _learn(hass, freezer):
    """Learn 60 W at full and 15 W at 25 % brightness (meter base 200 W)."""
    await _setup(hass)
    for _ in range(2):
        await _toggle(hass, freezer, "on", 255, 260)
        await _toggle(hass, freezer, "off", None, 200)
        await _toggle(hass, freezer, "on", 64, 215)
        await _toggle(hass, freezer, "off", None, 200)


async def test_learns_power_per_brightness(hass: HomeAssistant, freezer) -> None:
    await _learn(hass, freezer)
    attrs = hass.states.get(LEARNED).attributes
    assert attrs["sample_count"] == 8
    by_level = attrs["power_by_brightness"]
    assert by_level["75-100%"] == 60.0
    assert by_level["25-50%"] == 15.0
    assert by_level["50-75%"] == 37.5  # between the two measured ranges
    assert by_level["0-25%"] == 0.0  # extrapolated, never below 0

    # Estimated power follows the brightness
    _light(hass, "on", 255)
    await hass.async_block_till_done()
    assert float(hass.states.get(ESTIMATED).state) == 60.0
    _light(hass, "on", 64)
    await hass.async_block_till_done()
    assert float(hass.states.get(ESTIMATED).state) == 15.0
    _light(hass, "on", 140)
    await hass.async_block_till_done()
    assert float(hass.states.get(ESTIMATED).state) == 37.5


async def test_energy_uses_brightness(hass: HomeAssistant, freezer) -> None:
    await _learn(hass, freezer)
    start = float(hass.states.get(ENERGY).state)

    _light(hass, "on", 255)
    await hass.async_block_till_done()
    await _wait(hass, freezer, timedelta(hours=1))  # 60 Wh
    _light(hass, "on", 64)
    await hass.async_block_till_done()
    await _wait(hass, freezer, timedelta(hours=2))  # 2 × 15 Wh
    _light(hass, "off")
    await hass.async_block_till_done()

    assert round(float(hass.states.get(ENERGY).state) - start, 4) == 0.09


async def test_dimming_spoils_other_measurement(hass: HomeAssistant, freezer) -> None:
    await _setup(hass)
    _light(hass, "on", 255, entity="light.hall")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=10))
    await _advance(hass, 0)

    # Kitchen switches on while the hall light is dimmed down
    _light(hass, "on", 100, entity="light.hall")
    _light(hass, "on", 255)
    await hass.async_block_till_done()
    hass.states.async_set(METER, "230", W)
    freezer.tick(timedelta(seconds=5))
    await _advance(hass, 0)

    attrs = hass.states.get(LEARNED).attributes
    assert attrs["sample_count"] == 0
    assert attrs["dirty_count"] == 1


async def test_switch_has_no_brightness_attribute(hass: HomeAssistant, freezer) -> None:
    await _setup(hass)
    for _ in range(2):
        await _toggle(hass, freezer, "on", None, 260)
        await _toggle(hass, freezer, "off", None, 200)
    attrs = hass.states.get(LEARNED).attributes
    assert attrs["sample_count"] == 4
    assert "power_by_brightness" not in attrs


def test_stats_round_trip_and_single_range() -> None:
    stats = DeviceStats(entity_id=LIGHT)
    for _ in range(3):
        stats.add_measurement(40.0, "on", datetime(2026, 1, 1), level=1.0)
    restored = DeviceStats.from_dict(stats.to_dict())
    assert restored.level_deltas == {"3": [40.0, 40.0, 40.0]}
    # Only full brightness known: scale in proportion to brightness
    assert restored.power_at(1.0) == 40.0
    assert restored.power_at(0.3) == round(40.0 * 0.375 / 0.875, 1)
    assert restored.power_at(None) == 40.0
