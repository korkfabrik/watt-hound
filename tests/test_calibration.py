"""Calibration: the only time WattHound switches anything."""
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.components.persistent_notification.helpers import (
    _async_get_or_create_notifications,
)
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, HomeAssistant, ServiceCall, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.watt_hound import calibration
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
        self.dead: set[str] = set()  # lights that do not react
        self.failing: set[str] = set()  # entities whose service call fails
        for domain in ("light", "automation"):
            for service in ("turn_on", "turn_off"):
                hass.services.async_register(domain, service, self._handle)

    async def _handle(self, call: ServiceCall) -> None:
        self.calls.append(call)
        entities = call.data["entity_id"]
        for entity_id in [entities] if isinstance(entities, str) else entities:
            state = self.hass.states.get(entity_id)
            if state is None or state.state == "unavailable" or entity_id in self.dead:
                continue  # like Home Assistant: skipped without an error
            if entity_id in self.failing:
                raise HomeAssistantError("no answer")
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


async def _start(hass, button):
    """Press by hand and confirm in the dialog."""
    await _press(hass, button)
    await _confirm(hass)


ISSUE = "calibrate_cal"


async def _open(hass):
    """Open the dialog under Repairs."""
    return await repairs_flow_manager(hass).async_init(DOMAIN, context={"issue_id": ISSUE})


async def _confirm(hass, flow=None):
    """Confirm the plan, if one is waiting."""
    if flow is None:
        if ir.async_get(hass).async_get_issue(DOMAIN, ISSUE) is None:
            return None
        flow = await _open(hass)
    result = await repairs_flow_manager(hass).async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    return result


def _message(hass) -> str:
    note = _async_get_or_create_notifications(hass).get("watt_hound_calibration")
    return "" if note is None else note["message"]


def _calibration(hass, entry):
    return hass.data[DOMAIN][entry.entry_id].calibration


async def _user(hass, name="Someone", system=False) -> str:
    """Id of a Home Assistant user, created on first use."""
    for user in await hass.auth.async_get_users():
        if user.name == name:
            return user.id
    if system:
        return (await hass.auth.async_create_system_user(
            name, group_ids=["system-admin"])).id
    return (await hass.auth.async_create_user(name, group_ids=["system-users"])).id


async def _press(hass, entity_id, context=None):
    """A press by hand (own context with a user), or with the given context."""
    context = context or Context(user_id=await _user(hass))
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id}, blocking=True, context=context
    )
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
    assert "confirm the plan under [Settings → Repairs](/config/repairs)" in message

    # Confirming the same plan in the dialog starts
    flow = await _open(hass)
    assert flow["step_id"] == "confirm"
    assert "Hall (dimmable: 100 %, 65 %, 40 %, 15 %), Wardrobe" in flow["description_placeholders"]["lights"]
    assert flow["description_placeholders"]["automations"] == "Sync entrance"
    assert not cal.running
    assert (await _confirm(hass, flow))["type"] is FlowResultType.CREATE_ENTRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE) is None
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
    await _start(hass, "button.hall_calibrate")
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
    await _confirm(hass)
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
    await _start(hass, "button.wardrobe_calibrate")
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
    await _start(hass, "button.wardrobe_calibrate")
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
    await _start(hass, "button.hall_calibrate")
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
    await _start(hass, "button.hall_calibrate")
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


def _interrupted(hass_storage, entities, automations=()) -> None:
    """What a run cut short by a restart leaves behind."""
    hass_storage["watt_hound.calibration.cal"] = {
        "version": 1, "minor_version": 1, "key": "watt_hound.calibration.cal",
        "data": {"entities": entities, "automations": list(automations)},
    }


HALL_BEFORE = {"state": "on", "attributes": {
    "brightness": 100, "color_mode": "color_temp", "color_temp_kelvin": 3000}}


def _back(hass, entity_id) -> str:
    """The notification about a light that is reachable again."""
    note = _async_get_or_create_notifications(hass).get(f"watt_hound_calibration_{entity_id}")
    return "" if note is None else note["message"]


async def test_restart_light_unreachable(hass: HomeAssistant, hass_storage) -> None:
    """Lights unreachable after the restart: only reported when they are back."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    off = {"state": "off", "attributes": {}}
    _interrupted(hass_storage, {HALL: HALL_BEFORE, WARDROBE: off}, [SYNC])
    hall = {**hass.states.get(HALL).attributes, "brightness": 255}
    hass.states.async_set(HALL, "unavailable", {"friendly_name": "Hall"})
    hass.states.async_set(WARDROBE, "unavailable", {"friendly_name": "Wardrobe"})
    hass.states.async_set(SYNC, "off", {"friendly_name": "Sync entrance"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Only the automation could be restored
    assert [c.data["entity_id"] for c in home.calls] == [SYNC]
    assert "Not restored, not reachable: Hall (was on at 39 %, 3000 K), Wardrobe (was off)" in _message(hass)
    assert hass_storage["watt_hound.calibration.cal"]["data"] == {
        "entities": {}, "automations": [], "away": {HALL: HALL_BEFORE, WARDROBE: off}}

    hass.states.async_set(HALL, "on", hall)  # as the run left it
    hass.states.async_set(WARDROBE, "unknown", {"friendly_name": "Wardrobe"})  # not yet
    await hass.async_block_till_done()
    assert "it was on at 39 %, 3000 K, now it is on at 100 %, 2700 K" in _back(hass, HALL)
    assert _back(hass, WARDROBE) == ""
    assert list(hass_storage["watt_hound.calibration.cal"]["data"]["away"]) == [WARDROBE]

    hass.states.async_set(WARDROBE, "off", {"friendly_name": "Wardrobe"})
    await hass.async_block_till_done()
    assert "It is off, as before the calibration" in _back(hass, WARDROBE)
    assert _back(hass, HALL)  # both messages are there
    assert hass_storage.get("watt_hound.calibration.cal") is None
    assert [c.data["entity_id"] for c in home.calls] == [SYNC]  # no light was switched


async def test_light_back_after_another_restart(hass: HomeAssistant, hass_storage) -> None:
    """Back while Home Assistant was down: reported, not switched, only once."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    _interrupted(hass_storage, {})
    hass_storage["watt_hound.calibration.cal"]["data"]["away"] = {HALL: HALL_BEFORE}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "it was on at 39 %, 3000 K, now it is on at 50 %, 2700 K" in _back(hass, HALL)
    assert _message(hass) == ""  # no run was interrupted
    assert home.calls == []
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_automation_unreachable_after_restart(hass: HomeAssistant, hass_storage) -> None:
    """A paused automation is still switched back on once it is there."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    _interrupted(hass_storage, {}, [SYNC])
    hass.states.async_set(SYNC, "unavailable", {"friendly_name": "Sync entrance"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "Still off, not reachable: Sync entrance" in _message(hass)
    hass.states.async_set(SYNC, "off", {"friendly_name": "Sync entrance"})
    await hass.async_block_till_done()
    assert hass.states.get(SYNC).state == "on"
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_service_call_fails_on_restore(hass: HomeAssistant, hass_storage, freezer) -> None:
    """A light that cannot be restored: reported, kept, retried on the next start."""
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    await _start(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal.current == HALL)
    home.failing = {HALL}
    await _press(hass, "button.watthound_stop_calibration")
    await _run(hass, freezer, cal)

    assert "Not everything could be restored, see the log" in _message(hass)
    assert "Everything is back" not in _message(hass)
    assert hass.states.get(SYNC).state == "on"  # the rest is restored all the same
    saved = hass_storage["watt_hound.calibration.cal"]["data"]
    assert list(saved["entities"]) == [HALL]
    assert saved["entities"][HALL]["attributes"]["brightness"] == 128

    home.failing = set()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(HALL).state == "on"
    assert hass.states.get(HALL).attributes["brightness"] == 128
    assert "Everything is back as before" in _message(hass)
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_automation_fails_on_restore(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    await _start(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal.current == HALL)
    home.failing = {SYNC}
    await _press(hass, "button.watthound_stop_calibration")
    await _run(hass, freezer, cal)
    assert "Not everything could be restored" in _message(hass)
    assert hass.states.get(HALL).attributes["brightness"] == 128
    assert hass_storage["watt_hound.calibration.cal"]["data"] == {
        "entities": {}, "automations": [SYNC], "away": {}}


async def test_light_drops_out_during_run(hass: HomeAssistant, hass_storage, freezer) -> None:
    """The run stops; the light is reported once it is reachable, not switched."""
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    await _start(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal.current == HALL and home.power(HALL) == 40)
    attrs = dict(hass.states.get(HALL).attributes)
    hass.states.async_set(HALL, "unavailable", {"friendly_name": "Hall"})
    await hass.async_block_till_done()
    await _run(hass, freezer, cal)

    message = _message(hass)
    assert "Calibration stopped: Hall became unavailable" in message
    assert "Not restored, not reachable: Hall (was on at 50 %, 2700 K)." in message
    assert "Everything is back" not in message
    assert hass.states.get(SYNC).state == "on"
    assert list(hass_storage["watt_hound.calibration.cal"]["data"]["away"]) == [HALL]

    # Meanwhile the other light is calibrated: the hall light stays saved
    await _start(hass, "button.wardrobe_calibrate")
    assert "Hall is not available" in _message(hass)  # synced partner
    calls = len(home.calls)
    hass.states.async_set(HALL, "on", attrs)
    await hass.async_block_till_done()
    assert "it was on at 50 %, 2700 K, now it is on at 100 %, 2700 K" in _back(hass, HALL)
    assert len(home.calls) == calls
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_light_returns_while_others_are_restored(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    """Back between its own turn and the end of the restore: not missed."""
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    hass.states.async_set(WARDROBE, "on", {"friendly_name": "Wardrobe"})
    await _start(hass, "button.hall_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal.current == WARDROBE and home.power(WARDROBE))
    # After the warm-up: the hall light needs no pause any more, the wardrobe does
    await _run(hass, freezer, cal, until=lambda: not home.power(WARDROBE))
    hall = {**hass.states.get(HALL).attributes}
    hass.states.async_set(HALL, "unavailable", {"friendly_name": "Hall"})
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=False)
    assert cal.running and cal.current is None  # restoring, wardrobe waits for its pause
    hass.states.async_set(HALL, "off", hall)
    await _run(hass, freezer, cal)
    await hass.async_block_till_done()
    assert "it was on at 50 %, 2700 K, now it is off" in _back(hass, HALL)
    assert hass.states.get(HALL).state == "off"
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_returned_light_waits_for_running_calibration(
    hass: HomeAssistant, hass_storage, freezer
) -> None:
    """Another light runs: the saved one survives it and is reported afterwards."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    _interrupted(hass_storage, {HALL: HALL_BEFORE})
    hall = dict(hass.states.get(HALL).attributes)
    hass.states.async_set(HALL, "unavailable", {"friendly_name": "Hall"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    cal = _calibration(hass, entry)
    await _start(hass, "button.wardrobe_calibrate")
    saved = hass_storage["watt_hound.calibration.cal"]["data"]
    assert (set(saved["entities"]), set(saved["away"])) == ({WARDROBE}, {HALL})

    hass.states.async_set(HALL, "off", hall)
    await hass.async_block_till_done()
    assert cal.running
    await _run(hass, freezer, cal)
    await hass.async_block_till_done()
    assert "it was on at 39 %, 3000 K, now it is off" in _back(hass, HALL)
    assert all(c.data["entity_id"] != HALL for c in home.calls)
    assert hass_storage.get("watt_hound.calibration.cal") is None


async def test_light_does_not_react(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _start(hass, "button.wardrobe_calibrate")
    await _run(hass, freezer, cal, until=lambda: hass.states.get(WARDROBE).state == "on")
    home.dead = {WARDROBE}  # stays on
    await _run(hass, freezer, cal)
    assert "Calibration stopped: Wardrobe did not switch as asked" in _message(hass)
    assert "Wardrobe: 0 measurements" in _message(hass)
    assert hass.states.get(SYNC).state == "on"


async def test_time_limit(hass: HomeAssistant, hass_storage, freezer, monkeypatch) -> None:
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    monkeypatch.setattr(calibration, "CAL_TIME_LIMIT", 100)
    started = dt_util.utcnow()
    await _confirm(hass)
    await _run(hass, freezer, cal)
    assert "Calibration stopped: the time limit was reached" in _message(hass)
    # Checked between two waits, the longest is the warm-up
    ran = (dt_util.utcnow() - started).total_seconds()
    assert 100 < ran <= 100 + calibration.CAL_WARMUP + 10
    assert hass.states.get(HALL).attributes["brightness"] == 128
    assert hass.states.get(SYNC).state == "on"


async def test_switch_limit(hass: HomeAssistant, hass_storage, freezer, monkeypatch) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.wardrobe_calibrate")
    monkeypatch.setattr(calibration, "CAL_MAX_SWITCHES", 3)
    await _confirm(hass)
    await _run(hass, freezer, cal)
    assert "Calibration stopped: too many switch actions" in _message(hass)
    switched = [c.service for c in home.calls if c.data["entity_id"] == WARDROBE]
    assert switched == ["turn_on", "turn_off", "turn_on", "turn_off"]  # 3 and the restore


async def test_plan_limits(hass: HomeAssistant, hass_storage, monkeypatch) -> None:
    """Exactly at the limit is fine, one more is left out by name."""
    home, entry = await _setup(hass, hass_storage)
    cal = _calibration(hass, entry)
    plan = cal.make_plan(HALL)
    assert plan.entities == [HALL, WARDROBE]
    for limit, value in (("CAL_MAX_SWITCHES", plan.switches), ("CAL_TIME_LIMIT", plan.seconds)):
        with monkeypatch.context() as patch:
            patch.setattr(calibration, limit, value)
            assert not isinstance(cal.make_plan(HALL), str)
            patch.setattr(calibration, limit, value - 1)
            smaller = cal.make_plan(HALL)
            assert smaller.entities == [HALL]
            assert smaller.skipped == {WARDROBE: calibration.SKIP_FULL}
            patch.setattr(calibration, limit, 1)
            assert "more than a run may take" in cal.make_plan(HALL)
    monkeypatch.setattr(calibration, "CAL_MAX_ENTITIES", 1)
    assert cal.make_plan(HALL).entities == [HALL]


async def test_calibration_not_possible(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    assert "not enabled for calibration" in cal.make_plan("light.other")
    hass.states.async_set(METER, "unavailable")
    await _press(hass, "button.hall_calibrate")
    assert "Calibration not possible: The power sensor has no value" in _message(hass)
    home.update_meter()

    # The light drops out before the plan is confirmed
    await _press(hass, "button.wardrobe_calibrate")
    hass.states.async_set(WARDROBE, "unavailable", {"friendly_name": "Wardrobe"})
    assert (await _confirm(hass))["reason"] == "unavailable"
    assert "Calibration not possible: Wardrobe is not available" in _message(hass)
    assert not cal.running
    assert home.calls == []


# ---------------------------------------------------------------------------
# Started by hand only
# ---------------------------------------------------------------------------


async def test_automation_cannot_start(hass: HomeAssistant, hass_storage) -> None:
    """A real automation presses twice: nothing starts, also not with *Run*."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    hass.services.async_remove("automation", "turn_on")
    hass.services.async_remove("automation", "turn_off")
    press = {"action": "button.press", "target": {"entity_id": "button.hall_calibrate"}}
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": "Presser", "triggers": {"trigger": "event", "event_type": "go"},
        "actions": [{**press, "continue_on_error": True}] * 2,
    }})
    hass.bus.async_fire("go")
    await hass.async_block_till_done()
    await hass.services.async_call(
        "automation", "trigger", {"entity_id": "automation.presser"},
        blocking=True, context=Context(user_id=await _user(hass)),
    )
    await hass.async_block_till_done()
    assert hass.states.get("automation.presser").attributes["last_triggered"] is not None
    assert not _calibration(hass, entry).running
    assert _message(hass) == ""
    assert home.calls == []


async def test_only_people_can_press(hass: HomeAssistant, hass_storage) -> None:
    """Refused presses leave a plan that waits for confirmation alone."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    for context in (
        Context(),
        Context(parent_id=Context().id),
        Context(user_id=await _user(hass, "Supervisor", system=True)),
    ):
        with pytest.raises(ServiceValidationError, match="signed-in user"):
            await _press(hass, "button.hall_calibrate", context)
        assert not cal.running
    await _confirm(hass)
    assert cal.running
    cal.stop()


async def test_pressing_never_starts(hass: HomeAssistant, hass_storage) -> None:
    """However often a user or their script presses: only the dialog starts."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    press = {"action": "button.press", "target": {"entity_id": "button.hall_calibrate"}}
    assert await async_setup_component(hass, "script", {"script": {"twice": {"sequence": [press] * 2}}})
    await hass.services.async_call(
        "script", "twice", blocking=True, context=Context(user_id=await _user(hass))
    )
    await hass.async_block_till_done()
    for _ in range(3):
        await _press(hass, "button.hall_calibrate")
    assert "confirm the plan" in _message(hass)
    assert not _calibration(hass, entry).running
    assert home.calls == []


async def test_confirmation_expires(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    await _press(hass, "button.hall_calibrate")
    flow = await _open(hass)
    freezer.tick(timedelta(seconds=calibration.CAL_CONFIRM_SECONDS + 1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE) is None
    assert "not confirmed in time" in _message(hass)
    assert (await _confirm(hass, flow))["reason"] == "expired"  # dialog still open
    assert not _calibration(hass, entry).running
    assert home.calls == []


async def test_open_dialog_never_starts_another_plan(hass: HomeAssistant, hass_storage) -> None:
    """The dialog shows the hall light, meanwhile the wardrobe light is planned."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    flow = await _open(hass)
    assert flow["description_placeholders"]["light"] == "Hall"
    await _press(hass, "button.wardrobe_calibrate")
    assert (await _confirm(hass, flow))["reason"] == "expired"
    assert not cal.running
    # The new plan is still there
    flow = await _open(hass)
    assert flow["description_placeholders"]["light"] == "Wardrobe"
    # A reload drops it, also with the dialog open
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE) is None
    await _press(hass, "button.hall_calibrate")
    assert (await _confirm(hass, flow))["reason"] == "expired"
    assert not _calibration(hass, entry).running
    assert home.calls == []


async def test_stop_drops_the_plan(hass: HomeAssistant, hass_storage) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    await _press(hass, "button.hall_calibrate")
    await _press(hass, "button.watthound_stop_calibration")
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE) is None


async def test_only_administrators_confirm(
    hass: HomeAssistant, hass_storage, hass_client, hass_read_only_access_token
) -> None:
    """Through Home Assistant's own API, as the frontend does it."""
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _press(hass, "button.hall_calibrate")
    url = "/api/repairs/issues/fix"
    body = {"handler": DOMAIN, "issue_id": ISSUE}
    guest = await hass_client(hass_read_only_access_token)
    admin = await hass_client()
    assert (await guest.post(url, json=body)).status == 401
    flow = await (await admin.post(url, json=body)).json()
    assert flow["step_id"] == "confirm"
    assert (await guest.post(f"{url}/{flow['flow_id']}", json={})).status == 401
    assert not cal.running
    assert (await admin.post(f"{url}/{flow['flow_id']}", json={})).status == 200
    assert cal.running
    cal.stop()


async def test_press_while_running(hass: HomeAssistant, hass_storage, freezer) -> None:
    home, entry = await _setup(hass, hass_storage, partners=False)
    cal = _calibration(hass, entry)
    await _start(hass, "button.wardrobe_calibrate")
    await _run(hass, freezer, cal, until=lambda: cal.current == WARDROBE)
    await _press(hass, "button.hall_calibrate")
    assert "A calibration is running (Wardrobe)" in _message(hass)
    await _run(hass, freezer, cal)
    assert all(c.data["entity_id"] != HALL for c in home.calls)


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
