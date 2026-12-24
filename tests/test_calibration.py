"""Calibration: the only time WattHound switches anything."""
from datetime import timedelta
from pathlib import Path

from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant, ServiceCall, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.watt_hound.calibration import plan_steps
from custom_components.watt_hound.const import (
    CAL_LEVELS_ALL,
    CONF_CAL_AUTOMATIONS,
    CONF_CAL_ENTITIES,
    CONF_CAL_LEVELS,
    DOMAIN,
)
from tests.test_integration import CONFIG, METER, W

HALL = "light.hall"
WARDROBE = "light.wardrobe"
SYNC = "automation.sync_entrance"
WATTS = {HALL: 40.0, WARDROBE: 20.0}
DIMMABLE = {"supported_color_modes": ["color_temp"], "supported_features": 32}
CAL_CONFIG = {
    **CONFIG,
    CONF_CAL_ENTITIES: [HALL, WARDROBE],
    CONF_CAL_AUTOMATIONS: [SYNC],
}


class FakeHome:
    """Lights that follow service calls, a meter that follows the lights."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[ServiceCall] = []
        self.base = 200.0
        self.lag = 0.0  # s until the meter reports
        self.frozen = False  # meter stops reporting
        for domain in ("light", "automation"):
            for service in ("turn_on", "turn_off"):
                hass.services.async_register(domain, service, self._handle)

    async def _handle(self, call: ServiceCall) -> None:
        self.calls.append(call)
        entities = call.data["entity_id"]
        for entity_id in [entities] if isinstance(entities, str) else entities:
            state = self.hass.states.get(entity_id)
            attrs = dict(state.attributes)
            on = call.service == "turn_on"
            if on and "brightness_pct" in call.data:
                attrs["brightness"] = round(call.data["brightness_pct"] * 255 / 100)
            elif on and "brightness" in call.data:
                attrs["brightness"] = call.data["brightness"]
            elif on and "supported_color_modes" in attrs and not attrs.get("brightness"):
                attrs["brightness"] = 255
            if on and "color_temp_kelvin" in call.data:
                attrs["color_temp_kelvin"] = call.data["color_temp_kelvin"]
            if not on:
                attrs["brightness"] = None
            self.hass.states.async_set(entity_id, "on" if on else "off", attrs, context=call.context)
        self.update_meter()

    def power(self, entity_id: str) -> float:
        state = self.hass.states.get(entity_id)
        if state is None or state.state != "on":
            return 0.0
        brightness = state.attributes.get("brightness")
        factor = 1.0 if brightness is None else brightness / 255
        return WATTS.get(entity_id, 0.0) * factor

    def update_meter(self) -> None:
        if self.frozen:
            return
        total = self.base + sum(self.power(e) for e in WATTS)
        if not self.lag:
            self.hass.states.async_set(METER, str(round(total, 1)), W)
            return

        @callback
        def _report(_now) -> None:
            self.hass.states.async_set(METER, str(round(total, 1)), W)

        async_call_later(self.hass, self.lag, _report)


async def _setup(hass, hass_storage, config=CAL_CONFIG, partners=True):
    home = FakeHome(hass)
    hass.states.async_set(
        HALL, "on", {"friendly_name": "Hall", "brightness": 128, "color_mode": "color_temp",
                     "color_temp_kelvin": 2700, **DIMMABLE},
    )
    hass.states.async_set(WARDROBE, "off", {"friendly_name": "Wardrobe", "supported_color_modes": ["onoff"]})
    hass.states.async_set(SYNC, "on", {"friendly_name": "Sync entrance"})
    home.update_meter()
    if partners:  # hall and wardrobe usually switch together
        hass_storage["watt_hound.learned.cal"] = {
            "version": 1, "minor_version": 1, "key": "watt_hound.learned.cal",
            "data": {"devices": [
                {"entity_id": HALL, "switch_count": 6, "partners": {WARDROBE: 6}},
                {"entity_id": WARDROBE, "switch_count": 6, "partners": {HALL: 6}},
            ]},
        }
    entry = MockConfigEntry(domain=DOMAIN, data=config, unique_id=METER, entry_id="cal")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return home, entry


def _message(hass) -> str:
    note = _async_get_or_create_notifications(hass).get("watt_hound_calibration")
    return "" if note is None else note["message"]


def _calibration(hass, entry):
    return hass.data[DOMAIN][entry.entry_id].calibration


async def _press(hass, entity_id):
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()


async def _run(hass, freezer, cal, until=None, limit=4000):
    """Let time pass second by second while the calibration runs."""
    for _ in range(limit):
        if not cal.running or (until is not None and until()):
            return
        freezer.tick(timedelta(seconds=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    raise AssertionError("calibration did not finish")


async def test_calibration_learns_and_restores(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, {**CAL_CONFIG, CONF_CAL_LEVELS: CAL_LEVELS_ALL})
    logbook = async_capture_events(hass, "logbook_entry")
    cal = _calibration(hass, entry)

    # First press: only the plan, nothing is switched
    await _press(hass, "button.hall_calibrate")
    assert home.calls == []
    assert not cal.running
    message = _message(hass)
    assert "Hall (dimmable: 100 %, 65 %, 40 %, 15 %), Wardrobe" in message
    assert "Sync entrance" in message
    assert "press *Calibrate* on Hall again" in message

    # Second press starts
    await _press(hass, "button.hall_calibrate")
    assert cal.running
    await _run(hass, freezer, cal)

    assert "Calibration finished" in _message(hass)
    hall = hass.states.get("sensor.hall_learned_power").attributes
    assert hall["source"] == "measured"
    assert hall["power_by_brightness"]["75-100%"] == 40.0
    assert hall["power_by_brightness"]["50-75%"] == 26.0  # 65 %
    assert hall["power_by_brightness"]["25-50%"] == 16.0  # 40 %
    assert hall["power_by_brightness"]["0-25%"] == 6.0  # 15 %
    assert float(hass.states.get("sensor.wardrobe_learned_power").state) == 20.0
    assert hass.states.get("sensor.wardrobe_learned_power").attributes["source"] == "measured"

    # Everything as before: hall on at 50 % and 2700 K, wardrobe off, automation on
    state = hass.states.get(HALL)
    assert state.state == "on"
    assert state.attributes["brightness"] == 128
    assert state.attributes["color_temp_kelvin"] == 2700
    assert hass.states.get(WARDROBE).state == "off"
    assert hass.states.get(SYNC).state == "on"
    assert hass_storage.get("watt_hound.calibration.cal") is None

    # Only the lights of the run and the automation were touched, all logged
    touched = {c.data["entity_id"] for c in home.calls}
    assert touched == {HALL, WARDROBE, SYNC}
    assert len(logbook) == len(home.calls)
    assert all(e.data["domain"] == DOMAIN for e in logbook)
    services = [(c.domain, c.service) for c in home.calls]
    assert services[0] == ("automation", "turn_off")
    assert services[-1] == ("automation", "turn_on")


async def test_manual_operation_stops_and_restores(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    await _press(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: hass.states.get(HALL).state == "on")

    # Someone switches the hall light off by hand during the warm-up
    hass.states.async_set(HALL, "off", hass.states.get(HALL).attributes, context=Context())
    await hass.async_block_till_done()
    await _run(hass, freezer, cal)

    assert "Calibration stopped: Hall was operated by someone else" in _message(hass)
    assert hass.states.get(HALL).state == "on"
    assert hass.states.get(HALL).attributes["brightness"] == 128
    assert hass.states.get(SYNC).state == "on"


async def test_stop_button(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.wardrobe_calibrate")
    assert "Wardrobe" in _message(hass) and "Hall" not in _message(hass).split("**Switch")[0]
    await _press(hass, "button.wardrobe_calibrate")
    await _run(hass, freezer, cal, until=lambda: hass.states.get(WARDROBE).state == "on")
    assert hass_storage["watt_hound.calibration.cal"]["data"]["entities"][WARDROBE]["state"] == "off"

    await _press(hass, "button.watthound_stop_calibration")
    await _run(hass, freezer, cal)
    assert "Calibration stopped: stopped by hand" in _message(hass)
    assert hass.states.get(WARDROBE).state == "off"
    assert hass.states.get(SYNC).state == "on"
    assert hass.states.get(HALL).state == "on"  # not part of the run, never touched
    assert all(c.data["entity_id"] != HALL for c in home.calls)


async def test_meter_unavailable_stops(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.wardrobe_calibrate")
    await _press(hass, "button.wardrobe_calibrate")
    await _run(hass, freezer, cal, until=lambda: hass.states.get(WARDROBE).state == "on")
    home.update_meter = lambda: hass.states.async_set(METER, "unavailable")
    home.update_meter()
    await _run(hass, freezer, cal)
    assert "the power sensor has no value" in _message(hass)
    assert hass.states.get(WARDROBE).state == "off"


async def test_late_meter(hass: HomeAssistant, hass_storage, freezer) -> None:
    """A meter that reports 6 s late: WattHound waits for it."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    home.lag = 6.0
    cal = _calibration(hass, entry)
    await _press(hass, "button.wardrobe_calibrate")
    await _press(hass, "button.wardrobe_calibrate")
    await _run(hass, freezer, cal)

    assert "Calibration finished" in _message(hass)
    assert "Wardrobe: 5 measurements" in _message(hass)
    assert hass.states.get("sensor.wardrobe_learned_power").state == "20.0"
    freezer.tick(timedelta(seconds=10))  # last meter report
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_meter_shows_nothing(hass: HomeAssistant, hass_storage, freezer) -> None:
    """The meter stops following: the count so far and the reason are reported."""
    home, entry = await _setup(
        hass, hass_storage, {**CAL_CONFIG, CONF_CAL_LEVELS: CAL_LEVELS_ALL}, partners=False
    )
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    await _press(hass, "button.hall_calibrate")
    learned = lambda: cal._learned.get(HALL, 0) >= 2  # noqa: E731
    await _run(hass, freezer, cal, until=learned)
    home.frozen = True
    await _run(hass, freezer, cal)

    message = _message(hass)
    assert "Calibration stopped: too many measurements failed" in message
    assert "the meter showed no change within 15 s" in message
    assert "Hall: 2 measurements" in message
    assert hass.states.get(HALL).state == "on"  # restored


async def test_metered_load_spoils_one_measurement(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    """A metered plug jumps once during the run: that step fails, with the reason."""
    from tests.test_disturb import PLUG, _add_plug

    _add_plug(hass)
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    await _press(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal._learned.get(HALL, 0) >= 2)
    off = lambda: hass.states.get(HALL).state == "off"  # noqa: E731
    await _run(hass, freezer, cal, until=lambda: not off())
    await _run(hass, freezer, cal, until=off)
    hass.states.async_set(PLUG, "500", W)
    await _run(hass, freezer, cal)

    message = _message(hass)
    assert "Calibration finished" in message
    assert "other loads moved, last: plug power moved by 500 W" in message


async def test_restore_after_restart(hass: HomeAssistant, hass_storage) -> None:
    """HA stopped in the middle of a run: restored first thing on start."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    # What a run cut short by a restart leaves behind
    hass_storage["watt_hound.calibration.cal"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.calibration.cal",
        "data": {
            "entities": {
                HALL: {"state": "on", "attributes": {
                    "brightness": 100, "color_mode": "color_temp", "color_temp_kelvin": 3000}},
                WARDROBE: {"state": "off", "attributes": {}},
            },
            "automations": [SYNC],
        },
    }
    hass.states.async_set(WARDROBE, "on", {"friendly_name": "Wardrobe"})
    hass.states.async_set(SYNC, "off", {"friendly_name": "Sync entrance"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(HALL).attributes["brightness"] == 100
    assert hass.states.get(HALL).attributes["color_temp_kelvin"] == 3000
    assert hass.states.get(WARDROBE).state == "off"
    assert hass.states.get(SYNC).state == "on"
    assert "interrupted by a restart" in _message(hass)
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_only_enabled_lights(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage, {**CAL_CONFIG, CONF_CAL_ENTITIES: [HALL]})
    assert hass.states.get("button.hall_calibrate") is not None
    assert hass.states.get("button.wardrobe_calibrate") is None
    await _press(hass, "button.hall_calibrate")
    plan_text = _message(hass).split("**Switch")[0]
    assert "Hall" in plan_text and "Wardrobe" not in plan_text  # partner not enabled

    # Disabling it again removes the button
    hass.config_entries.async_update_entry(entry, options={**CAL_CONFIG, CONF_CAL_ENTITIES: []})
    await hass.async_block_till_done()
    assert hass.states.get("button.hall_calibrate") is None
    assert home.calls == []


def test_plan_steps() -> None:
    switch = plan_steps(False, True)
    assert [s.action for s in switch] == ["on", "off", "on", "off", "on", "off"]
    assert switch[0].measure is False and switch[0].wait == 60
    full = plan_steps(True, False)
    assert [s.level for s in full if s.action == "on"] == [100, 100, 100]
    dim = plan_steps(True, True)
    assert [s.level for s in dim if s.action == "dim"] == [65, 40, 15, 65, 40, 15]
    assert dim[-1].action == "off"


# ---------------------------------------------------------------------------
# Safety guard: WattHound switches nothing outside a calibration run
# ---------------------------------------------------------------------------


def test_service_calls_only_in_calibration() -> None:
    source = Path(__file__).parent.parent / "custom_components" / "watt_hound"
    for path in source.glob("*.py"):
        if path.name == "calibration.py":
            continue
        assert "async_call(" not in path.read_text(), f"{path.name} calls a service"


async def test_no_service_calls_while_learning(hass: HomeAssistant, freezer) -> None:
    """A whole learning session, reset, history button: not one service call."""
    from tests.test_synced import _moment, _setup_two

    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    await _setup_two(hass, CAL_CONFIG)
    for _ in range(3):
        await _moment(hass, freezer, {HALL: "on", WARDROBE: "on"}, 260)
        await _moment(hass, freezer, {HALL: "off", WARDROBE: "off"}, 200)
        await _moment(hass, freezer, {HALL: "on"}, 240)
        await _moment(hass, freezer, {HALL: "off"}, 200)
    for button in ("button.hall_reset_learned_power", "button.watthound_learn_from_history",
                   "button.watthound_stop_calibration"):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done()
    assert [c.data["domain"] for c in calls] == ["button"] * 3  # only the test's presses
