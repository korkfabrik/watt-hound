"""
Calibration: the only time WattHound switches anything.

Started by hand only: press *Calibrate* on the WattHound device of a light or
of a group (synced.py), read
the plan and confirm it in a dialog under Settings → Repairs (repairs.py)
within CAL_CONFIRM_SECONDS. A press counts only with a signed-in user behind
it, automations are refused; the dialog is for administrators only and no
button press can confirm it. Nothing else in WattHound calls a service (a test
checks that).

A run:
  1. Plan: the light plus the lights it usually switches together with, or the
     members of the group, as far as they are enabled for calibration. Steps,
     switch actions and duration are shown before the start; limits on lights,
     switch actions and time. The plan names the lights that are left out.
  2. Save the previous state (on/off, brightness, colour) and the paused
     automations to disk, before anything is switched.
  3. Pause the automations selected in the options (only those that are on).
  4. Switch every light off, then calibrate one light after the other alone:
     on at 100 % and warm up, off/on measurements at 100 %, for dimmable
     lights optionally a dimming chain 100 → 65 → 40 → 15 % → off and on/off
     checks at 15 %. After each switch action WattHound waits until the meter
     shows it (meters report late or only on larger changes), up to
     CAL_METER_TIMEOUT. Every measurement follows the live rules (clean
     window, measuring points); failed measurements are dropped and counted
     by reason, for the notification.
  5. Always, also on abort or error: restore every light's state and switch
     the paused automations back on. Then delete the saved state. If Home
     Assistant stops before that, the saved state is restored on the next
     start. A light that is not reachable then is never switched later: when it
     is back, a notification says how it was before. A paused automation is
     switched back on once it is reachable.

Abort: *Stop calibration* on the WattHound device, a light of the run operated
by anyone else, a light that becomes unavailable or does not react, the meter
unavailable, the time limit, too many failed measurements.
Every switch action is written to the logbook.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.components import persistent_notification
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CAL_BRIGHTNESS_TOLERANCE,
    CAL_CHAIN_RUNS,
    CAL_CHECK_RUNS,
    CAL_CONFIRM_SECONDS,
    CAL_DIM_STEPS,
    CAL_FULL_MEASUREMENTS,
    CAL_LEVELS_ALL,
    CAL_MAX_DISTURBED,
    CAL_MAX_ENTITIES,
    CAL_MAX_SWITCHES,
    CAL_METER_TIMEOUT,
    CAL_MIN_PAUSE,
    CAL_SETTLE,
    CAL_STEP_ESTIMATE,
    CAL_TIME_LIMIT,
    CAL_WARMUP,
    CONF_CAL_AUTOMATIONS,
    CONF_CAL_ENTITIES,
    CONF_CAL_LEVELS,
    DOMAIN,
    MAX_VALID_DELTA,
    MIN_VALID_DELTA,
    STORAGE_VERSION,
)
from .measure import SwitchEvent, measure_cluster
from .naming import button_name

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import PowerLearnerCoordinator

_LOGGER = logging.getLogger(__name__)

NOTIFICATION_ID = f"{DOMAIN}_calibration"
DOMAINS = ("light", "switch")  # never anything else
_TRANSITION = 32  # LightEntityFeature.TRANSITION
_COLOUR_ATTRS = {
    "color_temp": "color_temp_kelvin",
    "hs": "hs_color",
    "rgb": "rgb_color",
    "rgbw": "rgbw_color",
    "rgbww": "rgbww_color",
    "xy": "xy_color",
}


# Why a light is left out of a run
SKIP_DISABLED = "not enabled for calibration"
SKIP_UNAVAILABLE = "not available"
SKIP_FULL = "no room left in this run"


class _Abort(Exception):
    """Stop the run; the message says why."""


@dataclass
class Step:
    action: str  # "on", "off" or "dim"
    level: int | None = None  # brightness in % (dimmable lights)
    measure: bool = True
    wait: float = 0.0  # extra wait afterwards (warm-up)


def plan_steps(dimmable: bool, all_levels: bool) -> list[Step]:
    """Steps for one light, which is off at the start and the end."""
    top = 100 if dimmable else None
    steps = [Step("on", top, measure=False, wait=CAL_WARMUP)]
    for i in range(CAL_FULL_MEASUREMENTS):  # off, on, off, on, off
        steps.append(Step("off") if i % 2 == 0 else Step("on", top))
    if steps[-1].action == "on":
        steps.append(Step("off"))
    if dimmable and all_levels:
        for _ in range(CAL_CHAIN_RUNS):
            steps.append(Step("on", 100))
            steps.extend(Step("dim", level) for level in CAL_DIM_STEPS)
            steps.append(Step("off"))
        for _ in range(CAL_CHECK_RUNS):
            steps += [Step("on", CAL_DIM_STEPS[-1]), Step("off")]
    return steps


@dataclass
class Plan:
    entities: list[str]
    steps: dict[str, list[Step]]
    automations: list[str]  # to pause: selected in the options and on now
    switches: int = 0
    seconds: float = 0.0
    dimmable: set[str] = field(default_factory=set)
    skipped: dict[str, str] = field(default_factory=dict)  # left out: SKIP_… reason
    members: list[str] = field(default_factory=list)  # the group, if it is one


def is_dimmable(state: State | None) -> bool:
    if state is None or state.domain != "light":
        return False
    modes = state.attributes.get("supported_color_modes") or []
    return any(mode not in ("onoff", "unknown") for mode in modes)


def _snapshot(state: State) -> dict[str, Any]:
    attrs = {
        k: v for k, v in state.attributes.items()
        if k in ("brightness", "color_mode", ATTR_SUPPORTED_FEATURES, *_COLOUR_ATTRS.values())
        and v is not None
    }
    return {"state": state.state, "attributes": attrs}


def _describe(snap: dict[str, Any]) -> str:
    """A saved state in words: "off", "on at 50 %, 2700 K"."""
    attrs = snap.get("attributes") or {}
    text = snap["state"]
    if snap["state"] != STATE_ON:
        return text
    if isinstance(brightness := attrs.get("brightness"), (int, float)):
        text += f" at {round(brightness * 100 / 255)} %"
    if attrs.get("color_mode") == "color_temp" and (kelvin := attrs.get("color_temp_kelvin")):
        text += f", {kelvin} K"
    return text


class Calibration:
    """Calibration runs of one config entry."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, coordinator: PowerLearnerCoordinator
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._config = coordinator.config
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.calibration.{entry.entry_id}")
        self.running = False
        self.current: str | None = None  # light being calibrated
        # The plan waiting in the dialog and its id
        self._pending: tuple[str, Plan] | None = None
        self._cancel_expiry = None
        self._issue_id = f"calibrate_{entry.entry_id}"
        self._abort: str | None = None
        self._waiter = None
        self._meter_wait = False  # wake the waiter on a meter update
        self._learned: dict[str, int] = {}
        self._failed: dict[str, Counter] = {}
        self._disturbers: set[str] = set()
        self._loads_moved = ""  # last load that spoilt a measurement
        self._contexts: set[str] = set()
        self._expected: dict[str, tuple[str, int | None]] = {}
        self._last_switch: dict[str, datetime] = {}
        self._switches = 0
        self._deadline: datetime | None = None
        self._task = None
        # Left from earlier runs, on disk together with the state of a run:
        # lights that were not reachable (only reported when they are back),
        # lights whose service call failed (tried again on the next start) and
        # automations not switched back on yet
        self._away: dict[str, dict] = {}
        self._leftover: dict[str, dict] = {}
        self._leftover_automations: list[str] = []
        self._leftover_loaded = False
        self._unsub_leftover = None
        self._restore_lock = asyncio.Lock()  # one run or restore at a time

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------

    def enabled(self, entity_id: str) -> bool:
        """Only lights and switches the user enabled for calibration."""
        return (
            entity_id.split(".", 1)[0] in DOMAINS
            and entity_id in (self._config.get(CONF_CAL_ENTITIES) or [])
        )

    @property
    def all_levels(self) -> bool:
        return self._config.get(CONF_CAL_LEVELS) == CAL_LEVELS_ALL

    @property
    def step_seconds(self) -> float:
        """Expected time per switch action (the meter decides in the end)."""
        return max(CAL_STEP_ESTIMATE, CAL_MIN_PAUSE)

    # ------------------------------------------------------------------
    # Plan and confirmation
    # ------------------------------------------------------------------

    def make_plan(self, entity_id: str) -> Plan | str:
        """The run for a light and its synced partners, or why it cannot run."""
        if not self.enabled(entity_id):
            return f"{self._name(entity_id)} is not enabled for calibration (WattHound → Configure)."
        entities = [entity_id] + [
            e for e in self.coordinator.synced_with(entity_id) if self.enabled(e)
        ]
        for e in entities:
            if not self._available(e):
                return f"{self._name(e)} is not available."
        return self._fill_plan(entities)

    def make_group_plan(self, number: int) -> Plan | str:
        """The run for a group, least known lights first."""
        members = self.coordinator.sync_groups.groups.get(number)
        if not members:
            return "This group does not exist any more."
        skipped = {}
        entities = []
        for e in members:
            if not self.enabled(e):
                skipped[e] = SKIP_DISABLED
            elif not self._available(e):
                skipped[e] = SKIP_UNAVAILABLE
            else:
                entities.append(e)
        if not entities:
            reasons = ", ".join(f"{self._name(e)} ({why})" for e, why in skipped.items())
            return f"No light of the group can be calibrated: {reasons}."
        entities.sort(key=self.coordinator.confidence_of)
        plan = self._fill_plan(entities)
        if isinstance(plan, Plan):
            plan.skipped = {**skipped, **plan.skipped}
            plan.members = list(members)
        return plan

    def _fill_plan(self, entities: list[str]) -> Plan | str:
        """Steps for the lights in this order, as many as one run may hold."""
        if self.coordinator.house_power() is None:
            return "The power sensor has no value."
        automations = [
            a for a in self._config.get(CONF_CAL_AUTOMATIONS) or []
            if a.startswith("automation.") and (s := self.hass.states.get(a)) and s.state == STATE_ON
        ]
        plan = Plan([], {}, automations)
        for e in dict.fromkeys(entities):
            dimmable = is_dimmable(self.hass.states.get(e))
            steps = plan_steps(dimmable, self.all_levels)
            # Plus: switch off before, restore after
            switches = plan.switches + len(steps) + 2
            seconds = plan.seconds + sum(self.step_seconds + s.wait for s in steps)
            seconds += self.step_seconds
            if (
                len(plan.entities) >= CAL_MAX_ENTITIES
                or switches > CAL_MAX_SWITCHES
                or seconds > CAL_TIME_LIMIT
            ):
                plan.skipped[e] = SKIP_FULL
                continue
            plan.entities.append(e)
            plan.steps[e] = steps
            plan.switches, plan.seconds = switches, seconds
            if dimmable:
                plan.dimmable.add(e)
        if not plan.entities:
            return "One light alone needs more than a run may take."
        return plan

    def _available(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state in (STATE_ON, STATE_OFF)

    def _skipped_names(self, plan: Plan, why: str) -> str:
        return ", ".join(self._name(e) for e, reason in plan.skipped.items() if reason == why)

    def _describe_lights(self, plan: Plan) -> str:
        return ", ".join(
            self._name(e) + (
                " (dimmable: " + ("100 %, 65 %, 40 %, 15 %" if self.all_levels else "100 %") + ")"
                if e in plan.dimmable else ""
            )
            for e in plan.entities
        )

    def _describe(self, plan: Plan) -> str:
        paused = ", ".join(self._name(a) for a in plan.automations) or "none"
        if not plan.automations and len(plan.entities) + len(plan.skipped) > 1:
            paused += (
                ". If an automation switches these lights together, select it under "
                "*WattHound → Configure* first, or it will disturb the run"
            )
        left_out = "".join(
            f"**Left out, {why}:** {names}\n\n"
            for why in (SKIP_DISABLED, SKIP_UNAVAILABLE, SKIP_FULL)
            if (names := self._skipped_names(plan, why))
        )
        return (
            f"**Lights:** {self._describe_lights(plan)}\n\n{left_out}"
            f"**Switch actions:** {plan.switches}, about {round(plan.seconds / 60)} min "
            f"(warm-up at 100 % first)\n\n"
            f"**Automations paused meanwhile:** {paused}\n\n"
            "Each light is switched alone, nothing else should change meanwhile. Afterwards "
            "every light gets its previous state back (on/off, brightness, colour) and the "
            "paused automations are switched back on, also if the run is stopped.\n\n"
            f"Stop at any time: *{button_name(self.hass, 'stop_calibration')}* on the WattHound "
            "device, or switch one of "
            "these lights yourself."
        )

    async def _by_hand(self, context: Context | None) -> bool:
        """Pressed by a person: a signed-in Home Assistant user.

        Automations have no user, not even when started with *Run*. Add-ons
        and the cloud use system users.
        """
        if context is None or context.user_id is None or context.parent_id is not None:
            return False
        user = await self.hass.auth.async_get_user(context.user_id)
        return user is not None and not user.system_generated

    async def async_press(self, entity_id: str, context: Context | None) -> None:
        """*Calibrate* of a light. Starts nothing, see _offer."""
        await self._offer(context, lambda: self.make_plan(entity_id), self._name(entity_id))

    async def async_press_group(self, number: int, context: Context | None) -> None:
        """*Calibrate* of a group. Starts nothing, see _offer."""
        await self._offer(
            context, lambda: self.make_group_plan(number), self.coordinator.group_name(number)
        )

    async def _offer(
        self, context: Context | None, make_plan: Callable[[], Plan | str], name: str
    ) -> None:
        """Show the plan and offer it for confirmation; starts nothing."""
        if context is None or not await self._by_hand(context):
            raise ServiceValidationError(
                "WattHound calibrates only when a signed-in user presses "
                f"{button_name(self.hass, 'calibrate')}, not an automation"
            )
        if self.running:
            self._notify(
                f"A calibration is running ({self._name(self.current or '')}). "
                f"Stop it first with *{button_name(self.hass, 'stop_calibration')}* on the "
                "WattHound device."
            )
            return
        self._drop_pending()
        plan = make_plan()
        if isinstance(plan, str):
            self._notify(f"Calibration not possible: {plan}")
            return
        plan_id = uuid4().hex  # a dialog left open must not start a later plan
        self._pending = (plan_id, plan)
        self._cancel_expiry = async_call_later(self.hass, CAL_CONFIRM_SECONDS, self._expired)
        ir.async_create_issue(
            self.hass, DOMAIN, self._issue_id,
            data={"entry_id": self.entry.entry_id, "plan_id": plan_id},
            is_fixable=True,
            is_persistent=False,  # gone after a restart, like the plan
            severity=ir.IssueSeverity.WARNING,
            translation_key=(
                "confirm_calibration_partial" if plan.skipped else "confirm_calibration"
            ),
            translation_placeholders={
                "light": name,
                "lights": self._describe_lights(plan),
                "switches": str(plan.switches),
                "minutes": str(round(plan.seconds / 60)),
                "automations": ", ".join(self._name(a) for a in plan.automations) or "–",
                "disabled": self._skipped_names(plan, SKIP_DISABLED) or "–",
                "unavailable": self._skipped_names(plan, SKIP_UNAVAILABLE) or "–",
                "full": self._skipped_names(plan, SKIP_FULL) or "–",
            },
        )
        self._notify(
            self._describe(plan)
            + "\n\n**To start, confirm the plan under [Settings → Repairs](/config/repairs) "
            f"within {CAL_CONFIRM_SECONDS // 60} minutes (administrators only).**",
            "WattHound: start calibration?",
        )

    @callback
    def _drop_pending(self) -> None:
        """No plan waits any more, the dialog disappears."""
        self._pending = None
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    @callback
    def _expired(self, _now: datetime) -> None:
        self._cancel_expiry = None
        self._drop_pending()
        self._notify(
            "The calibration was not confirmed in time. Press "
            f"*{button_name(self.hass, 'calibrate')}* for a new plan."
        )

    @callback
    def confirm(self, plan_id: str) -> str | None:
        """Start the plan confirmed in the dialog, or return why not."""
        if self.running:
            return "running"
        if self._pending is None or self._pending[0] != plan_id:
            return "expired"  # or another plan than the one shown
        plan = self._pending[1]
        self._drop_pending()
        if (gone := self._unavailable(plan)) is not None:
            self._notify(f"Calibration not possible: {self._name(gone)} is not available.")
            return "unavailable"
        self.start(plan)
        return None

    def _unavailable(self, plan: Plan) -> str | None:
        """A light of the plan that dropped out since."""
        return next((e for e in plan.entities if not self._available(e)), None)

    @callback
    def start(self, plan: Plan) -> None:
        self.running = True
        self._abort = None
        self._task = self.entry.async_create_background_task(
            self.hass, self._run(plan), f"{DOMAIN} calibration"
        )

    @callback
    def stop(self, reason: str = "stopped by hand") -> None:
        """Emergency stop: abort the run, which then restores everything."""
        self._drop_pending()
        if self.running and self._abort is None:
            self._abort = reason
            if self._waiter is not None and not self._waiter.done():
                self._waiter.set_result(None)

    async def async_unload(self) -> None:
        """Integration unloads (options changed, removed): stop and restore."""
        self.stop("WattHound was reloaded")
        if self._task is not None and not self._task.done():
            await self._task
        if self._unsub_leftover is not None:
            self._unsub_leftover()
            self._unsub_leftover = None

    # ------------------------------------------------------------------
    # The run
    # ------------------------------------------------------------------

    async def _run(self, plan: Plan) -> None:
        async with self._restore_lock:
            await self._run_locked(plan)

    async def _run_locked(self, plan: Plan) -> None:
        await self._load_leftover()
        if (gone := self._unavailable(plan)) is not None:
            self.running = False
            self._notify(f"Calibration not possible: {self._name(gone)} is not available.")
            return
        # Lights and automations of this run: their state now is what counts
        for e in plan.entities:
            self._leftover.pop(e, None)
            self._away.pop(e, None)
        self._leftover_automations = [
            a for a in self._leftover_automations if a not in plan.automations
        ]
        snapshot = {e: _snapshot(self.hass.states.get(e)) for e in plan.entities}
        paused: list[str] = []
        await self._save(snapshot, plan.automations)
        self.coordinator.calibrating = set(plan.entities)
        self._switches = 0
        self._deadline = dt_util.utcnow() + timedelta(seconds=CAL_TIME_LIMIT)
        @callback
        def _ours(data: dict[str, Any]) -> bool:
            return data.get("entity_id") in plan.entities

        unsub = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._state_changed, event_filter=_ours
        )
        meters = {*self.coordinator.power_sensors, *self.coordinator.sub_meters}

        @callback
        def _meter(data: dict[str, Any]) -> bool:
            return data.get("entity_id") in meters

        unsub_meter = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._meter_changed, event_filter=_meter
        )
        self._notify("Calibration running: " + ", ".join(self._name(e) for e in plan.entities) + ".")
        reason: str | None = None
        self._learned = dict.fromkeys(plan.entities, 0)
        self._failed = {e: Counter() for e in plan.entities}
        self._disturbers = set()
        self._loads_moved = ""
        try:
            for automation in plan.automations:
                await self._call("automation", "turn_off", automation, "paused for calibration")
                paused.append(automation)
            for e in plan.entities:
                if self.hass.states.get(e).state == STATE_ON:
                    await self._switch(e, Step("off", measure=False), plan, "switched off first")
            await self._sleep(self.step_seconds)
            for e in plan.entities:
                self.current = e
                await self._calibrate(e, plan)
                self.coordinator.mark_calibrated(e)
        except _Abort as err:
            reason = str(err)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("WattHound calibration failed")
            reason = "an error occurred (see the log)"
        finally:
            unsub()
            unsub_meter()
            self.coordinator.calibrating = set()
            self.current = None
            left = await self._restore(snapshot, paused)
            await self._keep(*left)
            self.running = False
            self._expected.clear()
            self._contexts.clear()
            self._waiter = None
            self._meter_wait = False
        self.coordinator.calibration_done()
        result = "; ".join(self._result(e) for e in plan.entities)
        if reason is None:
            if check := self.coordinator.group_check(plan.members):
                together, single = check
                result += (
                    f". Switched together the group changed the meter by {together:g} W, "
                    f"the single values add up to {single:g} W"
                )
            self._notify(f"Calibration finished. {result}. {self._restored_text(*left)}")
        else:
            self._notify(
                f"Calibration stopped: {reason}. {result}. {self._restored_text(*left)}"
            )

    # Why a measurement failed, as shown in the notification
    _REASONS = {
        "no_change": "the meter showed no change within {timeout} s",
        "dirty": "other devices switched at the same time",
        "load": "other loads moved",
        "no_value": "its measuring point had no value",
    }

    def _result(self, entity_id: str) -> str:
        text = f"{self._name(entity_id)}: {self._learned.get(entity_id, 0)} measurements"
        failed = self._failed.get(entity_id)
        if failed:
            text += f" ({self._failures(failed)})"
        return text

    def _failures(self, failed: Counter) -> str:
        parts = []
        for key, count in failed.most_common():
            what = self._REASONS[key].format(timeout=round(CAL_METER_TIMEOUT))
            if key == "dirty" and self._disturbers:
                what += ": " + ", ".join(sorted(self._disturbers))
            if key == "load" and self._loads_moved:
                what += f", last: {self._loads_moved}"
            parts.append(f"{count} failed, {what}")
        return "; ".join(parts)

    async def _calibrate(self, entity_id: str, plan: Plan) -> None:
        """All steps of one light; counts learned and failed measurements."""
        dimmable = entity_id in plan.dimmable
        level_now: int | None = None
        current: float | None = None  # power at level_now, measured in this run
        failed = self._failed[entity_id]
        for step in plan.steps[entity_id]:
            before = self.coordinator.read_points()
            if before is None:
                raise _Abort("the power sensor has no value")
            ts = dt_util.utcnow()
            level_from = level_now
            await self._switch(entity_id, step, plan, "calibration")
            if not step.measure:
                await self._sleep(self.coordinator.measure_delay + step.wait)
                level_now = step.level if step.action != "off" else None
                continue
            sign = 1 if step.action == "on" else -1
            shown = await self._await_meter(entity_id, sign, before)
            power, why = self._measure(entity_id, step, before, ts, shown)
            if power is None:
                failed[why] += 1
                current = None
                if sum(failed.values()) > CAL_MAX_DISTURBED:
                    self.coordinator.mark_calibrated(entity_id)  # no use suggesting it again soon
                    raise _Abort(f"too many measurements failed ({self._failures(failed)})")
            elif step.action == "dim":
                if current is not None:
                    current = current - power
                    self._learn(entity_id, current, "on", ts, step.level)
            elif step.action == "on":
                current = power
                self._learn(entity_id, power, "on", ts, step.level if dimmable else None)
            else:
                self._learn(entity_id, power, "off", ts, level_from if dimmable else None)
                current = None
            level_now = step.level if step.action != "off" else None
            await self._sleep(step.wait)

    def _delta(self, entity_id: str, before: dict[str, float], after: dict[str, float]) -> float:
        """Change where the light is read: its measuring point(s), else the mains."""
        points = self.coordinator.location_of(entity_id) or self.coordinator.topology.mains
        return sum(after[p] - before[p] for p in points if p in after and p in before)

    async def _await_meter(self, entity_id: str, sign: int, before: dict[str, float]) -> bool:
        """Wait until the meter shows the switch action, then let it settle.

        Meters report late (seconds) or only on larger changes; a fixed delay
        reads too early. False if nothing showed up within CAL_METER_TIMEOUT.
        """
        start = dt_util.utcnow()
        await self._sleep(1.0)  # the light itself needs a moment
        while True:
            after = self.coordinator.read_points()
            if after is None:
                raise _Abort("the power sensor has no value")
            if sign * self._delta(entity_id, before, after) >= MIN_VALID_DELTA:
                await self._sleep(CAL_SETTLE)  # late phases, driver settling
                return True
            left = CAL_METER_TIMEOUT - (dt_util.utcnow() - start).total_seconds()
            if left <= 0:
                return False
            await self._sleep(left, meter=True)

    @callback
    def _meter_changed(self, _event: Event) -> None:
        if self._meter_wait and self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    def _measure(
        self, entity_id: str, step: Step, before: dict[str, float], ts: datetime, shown: bool
    ) -> tuple[float | None, str]:
        """Power change of one step (positive), or None and why it failed."""
        after = self.coordinator.read_points()
        if after is None:
            raise _Abort("the power sensor has no value")
        if not self._matches(self.hass.states.get(entity_id), self._expected[entity_id]):
            raise _Abort(f"{self._name(entity_id)} did not switch as asked")
        raw = {p: after[p] - v for p, v in before.items() if p in after}
        kind = "on" if step.action == "on" else "off"  # dimming down: power drops
        event = SwitchEvent(ts, entity_id, kind)
        nearby = [e for e in self.coordinator.recent_events() if e.entity_id != entity_id]
        # The meter may have taken a while: everything up to now counts
        window = max(self.coordinator.clean_window, (dt_util.utcnow() - ts).total_seconds())
        result = measure_cluster(
            [event], raw, nearby, window, self.coordinator.measure_delay,
            self.coordinator.topology, self.coordinator.location_of,
        )
        if result.status == "dirty":
            for other in nearby:
                if abs((other.ts - ts).total_seconds()) <= window:
                    self._disturbers.add(self._name(other.entity_id))
            _LOGGER.debug("Calibration %s %s: dirty", entity_id, step.action)
            return None, "dirty"
        if result.status != "measured":
            return None, "no_value"
        if not shown:
            _LOGGER.debug("Calibration %s %s: meter showed no change", entity_id, step.action)
            return None, "no_change"
        value = event.sign * result.equations[0].value
        if disturber := self.coordinator.disturbance({entity_id}, ts, ts, value):
            _LOGGER.debug("Calibration %s %s: %s", entity_id, step.action, disturber)
            self._loads_moved = disturber
            return None, "load"
        if step.action != "dim" and not MIN_VALID_DELTA <= value <= MAX_VALID_DELTA:
            return None, "no_change"
        if step.action != "dim":
            self.coordinator.add_point_votes(entity_id, result)
        return value, ""

    def _learn(self, entity_id: str, power: float, kind: str, ts: datetime, level: int | None) -> None:
        if not MIN_VALID_DELTA <= power <= MAX_VALID_DELTA:
            return
        self.coordinator.learn_calibrated(entity_id, power, kind, ts, None if level is None else level / 100)
        self._learned[entity_id] = self._learned.get(entity_id, 0) + 1

    # ------------------------------------------------------------------
    # Switching (the only service calls of WattHound)
    # ------------------------------------------------------------------

    async def _switch(self, entity_id: str, step: Step, plan: Plan, why: str) -> None:
        if not self.enabled(entity_id) or entity_id not in plan.entities:
            raise _Abort(f"{entity_id} is not enabled for calibration")  # never happens
        last = self._last_switch.get(entity_id)
        if last is not None:
            gap = (dt_util.utcnow() - last).total_seconds()
            if gap < CAL_MIN_PAUSE:
                await self._sleep(CAL_MIN_PAUSE - gap)
        self._switches += 1
        if self._switches > CAL_MAX_SWITCHES:
            raise _Abort("too many switch actions")
        domain = entity_id.split(".", 1)[0]
        on = step.action in ("on", "dim")
        data: dict[str, Any] = {}
        brightness = None
        if on and domain == "light" and entity_id in plan.dimmable and step.level is not None:
            data["brightness_pct"] = step.level
            brightness = round(step.level * 255 / 100)
            if (self.hass.states.get(entity_id).attributes.get(ATTR_SUPPORTED_FEATURES) or 0) & _TRANSITION:
                data["transition"] = 0
        self._expected[entity_id] = (STATE_ON if on else STATE_OFF, brightness)
        what = f"{'on' if on else 'off'}" + (f" at {step.level} %" if "brightness_pct" in data else "")
        await self._call(domain, "turn_on" if on else "turn_off", entity_id, f"{what} ({why})", data)
        self._last_switch[entity_id] = dt_util.utcnow()

    async def _call(
        self, domain: str, service: str, entity_id: str, why: str, data: dict | None = None
    ) -> None:
        context = Context()
        self._contexts.add(context.id)
        self.hass.bus.async_fire(
            "logbook_entry",
            {"name": "WattHound", "message": why, "domain": DOMAIN, ATTR_ENTITY_ID: entity_id},
            context=context,
        )
        await self.hass.services.async_call(
            domain, service, {ATTR_ENTITY_ID: entity_id, **(data or {})},
            blocking=True, context=context,
        )

    def _reachable(self, entity_id: str) -> bool:
        """Home Assistant skips service calls for unavailable entities silently."""
        state = self.hass.states.get(entity_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    async def _restore(
        self, snapshot: dict[str, dict], paused: list[str]
    ) -> tuple[dict[str, dict], dict[str, dict], list[str]]:
        """Previous state of every light, then the paused automations. Never aborts.

        Returns what is not restored: lights not reachable, lights with an
        error, automations.
        """
        away: dict[str, dict] = {}
        left: dict[str, dict] = {}
        left_automations: list[str] = []
        self._watch({*snapshot, *paused})  # one may come back while others are restored
        for entity_id, snap in snapshot.items():
            try:
                last = self._last_switch.get(entity_id)
                if last is not None:
                    gap = (dt_util.utcnow() - last).total_seconds()
                    if gap < CAL_MIN_PAUSE:
                        await self._wait(CAL_MIN_PAUSE - gap)
                if self._reachable(entity_id):
                    await self._restore_one(entity_id, snap)
                if not self._reachable(entity_id):  # also if it dropped out just now
                    away[entity_id] = snap
            except Exception:  # noqa: BLE001
                _LOGGER.exception("WattHound could not restore %s", entity_id)
                left[entity_id] = snap
        for automation in paused:
            try:
                if self._reachable(automation):
                    await self._call("automation", "turn_on", automation, "calibration over, back on")
                else:
                    left_automations.append(automation)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("WattHound could not switch %s back on", automation)
                left_automations.append(automation)
        return away, left, left_automations

    def _restored_text(
        self, away: dict[str, dict], left: dict[str, dict], left_automations: list[str]
    ) -> str:
        """What the notification says about the previous state."""
        if not away and not left and not left_automations:
            return "Everything is back as before."
        parts = []
        if away:
            lights = ", ".join(f"{self._name(e)} (was {_describe(s)})" for e, s in away.items())
            parts.append(
                f"**Not restored, not reachable: {lights}.** WattHound does not switch them "
                "later, but tells you when they are back."
            )
        waiting = [a for a in left_automations if not self._reachable(a)]
        if waiting:
            parts.append(
                f"**Still off, not reachable: {', '.join(self._name(a) for a in waiting)}.** "
                "Switched back on as soon as they are back."
            )
        if left or len(waiting) < len(left_automations):
            parts.append("**Not everything could be restored, see the log.**")
        return " ".join(parts)

    async def _save(self, snapshot: dict[str, dict], automations: list[str]) -> None:
        """Keep on disk what is to be restored: this run and older leftovers."""
        entities = {**self._leftover, **snapshot}
        automations = list(dict.fromkeys([*self._leftover_automations, *automations]))
        if entities or automations or self._away:
            await self._store.async_save(
                {"entities": entities, "automations": automations, "away": self._away}
            )
        else:
            await self._store.async_remove()

    async def _load_leftover(self) -> None:
        """What an earlier run could not restore, or was cut short by a restart."""
        if self._leftover_loaded:
            return
        data = await self._store.async_load() or {}
        self._leftover = dict(data.get("entities") or {})
        self._leftover_automations = list(data.get("automations") or [])
        self._away = dict(data.get("away") or {})
        self._leftover_loaded = True

    async def _keep(
        self, away: dict[str, dict], left: dict[str, dict], left_automations: list[str]
    ) -> None:
        """Remember what is not restored."""
        self._away.update(away)
        self._leftover.update(left)
        self._leftover_automations = list(
            dict.fromkeys([*self._leftover_automations, *left_automations])
        )
        self._watch(set())
        await self._save({}, [])

    @callback
    def _watch(self, more: set[str]) -> None:
        """Notice when something not restored (or in `more`) is reachable again."""
        if self._unsub_leftover is not None:
            self._unsub_leftover()
            self._unsub_leftover = None
        waiting = {*self._away, *self._leftover_automations, *more}
        if waiting:
            self._unsub_leftover = async_track_state_change_event(
                self.hass, waiting, self._leftover_changed
            )

    @callback
    def _leftover_changed(self, event: Event) -> None:
        """Something not restored is reachable again."""
        old, new = event.data["old_state"], event.data["new_state"]
        if new is None or new.state not in (STATE_ON, STATE_OFF):
            return
        if old is not None and old.state in (STATE_ON, STATE_OFF):
            return
        self.entry.async_create_background_task(
            self.hass, self._returned(event.data["entity_id"]), f"{DOMAIN} restore calibration"
        )

    async def _returned(self, entity_id: str) -> None:
        async with self._restore_lock:  # a running calibration finishes first
            state = self.hass.states.get(entity_id)
            if state is None or state.state not in (STATE_ON, STATE_OFF):
                return  # gone again
            if entity_id in self._away:
                self._report_returned(entity_id, self._away.pop(entity_id), state)
                await self._keep({}, {}, [])
            elif entity_id in self._leftover_automations:
                self._leftover_automations.remove(entity_id)
                left = await self._restore({}, [entity_id])
                await self._keep(*left)
                self._contexts.clear()

    @callback
    def _report_returned(self, entity_id: str, before: dict, state: State) -> None:
        """A light that dropped out is back: say so, switch nothing."""
        name, was, now = self._name(entity_id), _describe(before), _describe(_snapshot(state))
        persistent_notification.async_create(
            self.hass,
            f"{name} dropped out during a calibration and is reachable again. "
            + (f"It is {now}, as before the calibration." if was == now
               else f"Before the calibration it was {was}, now it is {now}. "
                    "WattHound does not switch it, please do so yourself if needed."),
            f"WattHound: {name} is back",
            f"{NOTIFICATION_ID}_{entity_id}",  # one per light, none replaces another
        )

    async def _restore_one(self, entity_id: str, snap: dict) -> None:
        domain = entity_id.split(".", 1)[0]
        if domain not in DOMAINS:
            return
        state = self.hass.states.get(entity_id)
        if snap["state"] != STATE_ON:
            if state is not None and state.state != STATE_OFF:
                await self._call(domain, "turn_off", entity_id, "previous state restored")
            return
        attrs = snap.get("attributes") or {}
        data: dict[str, Any] = {}
        if domain == "light":
            if "brightness" in attrs:
                data["brightness"] = attrs["brightness"]
            colour = _COLOUR_ATTRS.get(attrs.get("color_mode"))
            if colour and colour in attrs:
                data[colour] = attrs[colour]
            if (attrs.get(ATTR_SUPPORTED_FEATURES) or 0) & _TRANSITION:
                data["transition"] = 0
        await self._call(domain, "turn_on", entity_id, "previous state restored", data)

    async def async_restore_pending(self) -> None:
        """After a restart in the middle of a run: restore first thing."""
        async with self._restore_lock:
            await self._load_leftover()
            for e in list(self._away):  # back before WattHound was listening
                state = self.hass.states.get(e)
                if state is not None and state.state in (STATE_ON, STATE_OFF):
                    self._report_returned(e, self._away.pop(e), state)
            await self._keep({}, {}, [])
            if not self._leftover and not self._leftover_automations:
                return
            _LOGGER.warning("WattHound: calibration was interrupted, restoring the previous state")
            snapshot, automations = self._leftover, self._leftover_automations
            self._leftover, self._leftover_automations = {}, []
            left = await self._restore(snapshot, automations)
            await self._keep(*left)
            self._contexts.clear()
            self._notify(
                "A calibration was interrupted by a restart. " + self._restored_text(*left)
            )

    # ------------------------------------------------------------------
    # Watching the lights of the run
    # ------------------------------------------------------------------

    @callback
    def _state_changed(self, event: Event) -> None:
        if not self.running or self._abort is not None:
            return
        entity_id = event.data["entity_id"]
        new = event.data.get("new_state")
        if new is None or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self.stop(f"{self._name(entity_id)} became unavailable")
            return
        expected = self._expected.get(entity_id)
        if expected is None:
            return
        ctx = event.context
        if ctx.id in self._contexts or ctx.parent_id in self._contexts:
            return  # our own command (or its intermediate states)
        if not self._matches(new, expected):
            self.stop(f"{self._name(entity_id)} was operated by someone else")

    @staticmethod
    def _matches(state: State | None, expected: tuple[str, int | None]) -> bool:
        if state is None:
            return False
        want, brightness = expected
        if state.state != want:
            return False
        actual = state.attributes.get("brightness")
        if want != STATE_ON or brightness is None or not isinstance(actual, (int, float)):
            return True
        return abs(actual - brightness) <= CAL_BRIGHTNESS_TOLERANCE

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _sleep(self, seconds: float, meter: bool = False) -> None:
        """Wait, but wake up at once on a stop (raises _Abort then), and with
        `meter` also on the next meter update."""
        self._check()
        self._meter_wait = meter
        try:
            await self._wait(seconds, abortable=True)
        finally:
            self._meter_wait = False
        self._check()

    async def _wait(self, seconds: float, abortable: bool = False) -> None:
        if seconds <= 0:
            return
        fut = self.hass.loop.create_future()

        @callback
        def _done(_now: datetime) -> None:
            if not fut.done():
                fut.set_result(None)

        cancel = async_call_later(self.hass, seconds, _done)
        if abortable:
            self._waiter = fut
        try:
            await fut
        finally:
            cancel()
            if abortable:
                self._waiter = None

    def _check(self) -> None:
        if self._abort is not None:
            raise _Abort(self._abort)
        if self._deadline is not None and dt_util.utcnow() > self._deadline:
            raise _Abort("the time limit was reached")

    def _name(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        return state.name if state is not None and state.name else entity_id

    @callback
    def _notify(self, message: str, title: str = "WattHound: calibration") -> None:
        persistent_notification.async_create(self.hass, message, title, NOTIFICATION_ID)
