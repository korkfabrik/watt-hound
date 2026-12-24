"""Cleaner measurements: loads that are not learned, and background noise."""
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.watt_hound.const import CONF_SWITCH_INTEGRATIONS, DOMAIN
from custom_components.watt_hound.disturb import Noise, noise_confidence
from tests.test_integration import CONFIG, METER, W, _setup

KITCHEN = "light.kitchen"
EXCLUDED = "switch.excluded"  # excluded in CONFIG
PLUG = "sensor.plug_power"


async def _wait(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _toggle(hass, freezer, on: bool, during=None, house=200, step=60, pause=60):
    """Switch the kitchen light; `during` happens one second later."""
    hass.states.async_set(KITCHEN, "on" if on else "off", {"friendly_name": "Kitchen"})
    await hass.async_block_till_done()
    await _wait(hass, freezer, 1)
    if during is not None:
        during()
    hass.states.async_set(METER, str(house + (step if on else 0)), W)
    await hass.async_block_till_done()
    await _wait(hass, freezer, 5)
    await _wait(hass, freezer, pause)


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]


def _stats(hass, entry):
    return _coordinator(hass, entry).get_stats(KITCHEN)


def _add_plug(hass) -> None:
    """A metered plug: a device with a switch and its own power sensor."""
    owner = MockConfigEntry(domain="shelly")
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("shelly", "plug")}
    )
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "switch", "shelly", "plug", suggested_object_id="plug", device_id=device.id
    )
    ent_reg.async_get_or_create(
        "sensor", "shelly", "plug_power", suggested_object_id="plug_power",
        device_id=device.id, original_device_class="power",
    )
    hass.states.async_set("switch.plug", "on")
    hass.states.async_set(PLUG, "0", W)


async def test_untracked_switch_disturbs(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(EXCLUDED, "off")
    entry = await _setup(hass)
    await _toggle(hass, freezer, True)
    await _toggle(hass, freezer, False, during=lambda: hass.states.async_set(EXCLUDED, "on"))
    stats = _stats(hass, entry)
    assert (stats.sample_count, stats.dirty_count) == (1, 1)
    attrs = hass.states.get("sensor.kitchen_learned_power").attributes
    assert attrs["last_rejected"] == "excluded switched"


async def test_switch_that_always_follows_is_no_disturbance(hass: HomeAssistant, freezer) -> None:
    """E.g. the excluded relay behind a light: must not block learning."""
    hass.states.async_set(EXCLUDED, "off")
    entry = await _setup(hass)
    for i in range(8):
        state = "on" if i % 2 == 0 else "off"
        await _toggle(
            hass, freezer, i % 2 == 0, during=lambda s=state: hass.states.async_set(EXCLUDED, s)
        )
    stats = _stats(hass, entry)
    assert (stats.sample_count, stats.dirty_count) == (6, 2)


async def test_metered_plug_disturbs_only_when_it_moves(hass: HomeAssistant, freezer) -> None:
    _add_plug(hass)
    entry = await _setup(hass)
    await _toggle(hass, freezer, True, during=lambda: hass.states.async_set(PLUG, "2", W))
    assert _stats(hass, entry).sample_count == 1  # 2 W: ignored
    await _toggle(hass, freezer, False, during=lambda: hass.states.async_set(PLUG, "80", W))
    stats = _stats(hass, entry)
    assert (stats.sample_count, stats.dirty_count) == (1, 1)
    assert "moved by 78 W" in _coordinator(hass, entry).last_rejected(KITCHEN)


async def test_house_meter_device_is_no_load(hass: HomeAssistant, freezer) -> None:
    """The house meter's own relay and other channels never disturb."""
    _add_plug(hass)
    entry = await _setup(hass, {**CONFIG, "power_sensor": PLUG})
    assert _coordinator(hass, entry)._loads == {}


async def test_not_selected_integration_never_disturbs(hass: HomeAssistant, freezer) -> None:
    er.async_get(hass).async_get_or_create(
        "switch", "adguard", "prot", suggested_object_id="protection"
    )
    hass.states.async_set("switch.protection", "off")
    entry = await _setup(hass, {**CONFIG, CONF_SWITCH_INTEGRATIONS: ["shelly"]})
    await _toggle(
        hass, freezer, True, during=lambda: hass.states.async_set("switch.protection", "on")
    )
    assert _stats(hass, entry).sample_count == 1


async def test_noise_learned_and_unrest_rejected(hass: HomeAssistant, freezer, hass_storage) -> None:
    entry = await _setup(hass)
    coordinator = _coordinator(hass, entry)
    assert coordinator.noise_of([METER]) is None
    for i in range(80):  # the meter moves by 8 W every 30 s
        await _wait(hass, freezer, 28)
        hass.states.async_set(METER, str(200 + 8 * (i % 2)), W)
        await _wait(hass, freezer, 2)
    assert coordinator.noise_of([METER]) == 8.0
    assert hass.states.get("sensor.watthound_unexplained_power").attributes[
        "background_noise"] == {"house power": 8.0}

    # A big load starts two seconds before the light is switched
    hass.states.async_set(METER, "290", W)
    await _wait(hass, freezer, 2)
    await _toggle(hass, freezer, True, house=290)
    stats = _stats(hass, entry)
    assert (stats.sample_count, stats.dirty_count) == (0, 1)
    assert "already moving (82 W)" in coordinator.last_rejected(KITCHEN)

    # Small lamps are not trusted, whatever their samples say
    for i in range(8):
        await _toggle(hass, freezer, i % 2 == 1, house=290, step=4)
    assert coordinator.learned_power(KITCHEN) == 4.0
    assert coordinator.confidence_of(KITCHEN) == 0.25

    # Survives a restart
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _coordinator(hass, entry).noise_of([METER]) == 8.0


def test_noise() -> None:
    noise = Noise()
    for value in [0.0] * 26 + [5.0] * 4:
        noise.add("a", value)
        noise.add("b", 2.4 * value)
    assert noise.of(["a"]) == 5.0
    assert noise.of(["a", "b"]) == 13.0  # independent: squares add up
    assert noise.of(["a", "c"]) is None
    assert noise_confidence(20, 5.0) == 1.0
    assert noise_confidence(5, 5.0) == 0.5
    assert noise_confidence(5, None) == 1.0
