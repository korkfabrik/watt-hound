"""
Learn from the recorder history.

Replays the switch events of the tracked lights and switches from the time
before WattHound was set up, with the same rules as live measuring: power
change per phase after `measure_delay`, dirty when another device switched
within `clean_window`, brightness for dimmable lights. On-time (and with it
energy) is taken from history too.

Only the time before `coordinator.history_start` is read, and that moves back
with every run, so no switch event is counted twice.
"""
from __future__ import annotations

import logging
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import MAX_VALID_DELTA, MIN_VALID_DELTA, PHASE_MIN_SHARE, PHASE_MIN_VOTES
from .coordinator import overlaps, read_deltas
from .statistics import DeviceStats

if TYPE_CHECKING:
    from .coordinator import PowerLearnerCoordinator

_LOGGER = logging.getLogger(__name__)

CHUNK = timedelta(days=1)  # power history is read one day at a time


@dataclass
class HistoryResult:
    """Summary of one history run."""

    start: datetime | None = None  # oldest history found
    events: int = 0
    clean: int = 0
    dirty: int = 0
    devices: int = 0
    on_hours: float = 0.0
    error: str | None = None


@dataclass
class _Event:
    ts: datetime
    entity_id: str
    kind: str  # "on", "off" or "dim"
    level: float | None  # brightness the measurement belongs to


def _level(state: dict[str, Any], entity_id: str) -> float | None:
    """Brightness 0.0 – 1.0 of a compressed light state that is on."""
    if not entity_id.startswith("light.") or state.get("s") != STATE_ON:
        return None
    brightness = (state.get("a") or {}).get("brightness")
    if not isinstance(brightness, (int, float)):
        return None
    return min(max(brightness / 255, 0.0), 1.0)


def _ts(state: dict[str, Any]) -> datetime:
    return dt_util.utc_from_timestamp(state["lu"])


def _switch_events(
    history: dict[str, list[dict[str, Any]]], end: datetime
) -> tuple[list[_Event], dict[str, list[tuple[float, float | None]]]]:
    """Switch events and on-periods (seconds, brightness) per device."""
    events: list[_Event] = []
    usage: dict[str, list[tuple[float, float | None]]] = {}
    for entity_id, states in history.items():
        for prev, new in zip(states, states[1:]):
            old_s, new_s = prev.get("s"), new.get("s")
            ts = _ts(new)
            if old_s == STATE_OFF and new_s == STATE_ON:
                events.append(_Event(ts, entity_id, "on", _level(new, entity_id)))
            elif old_s == STATE_ON and new_s == STATE_OFF:
                events.append(_Event(ts, entity_id, "off", _level(prev, entity_id)))
            elif old_s == new_s == STATE_ON and _level(prev, entity_id) != _level(new, entity_id):
                events.append(_Event(ts, entity_id, "dim", _level(new, entity_id)))
        for cur, nxt in zip(states, [*states[1:], None]):
            if cur.get("s") != STATE_ON:
                continue
            until = _ts(nxt) if nxt is not None else end
            seconds = (until - _ts(cur)).total_seconds()
            if seconds > 0:
                usage.setdefault(entity_id, []).append((seconds, _level(cur, entity_id)))
    events.sort(key=lambda e: e.ts)
    return events, usage


class _Series:
    """Step function of one power sensor: value at any time."""

    def __init__(self, states: list[dict[str, Any]], factor: float) -> None:
        self.times: list[float] = []
        self.values: list[float | None] = []
        for state in states:
            try:
                value: float | None = float(state["s"]) * factor
            except (TypeError, ValueError):
                value = None
            self.times.append(state["lu"])
            self.values.append(value)

    def at(self, ts: datetime) -> float | None:
        i = bisect_right(self.times, ts.timestamp()) - 1
        return self.values[i] if i >= 0 else None


def _fetch(hass: HomeAssistant, start: datetime, end: datetime, entity_ids: list[str], *, attributes: bool):
    """Recorder history in compressed form (runs in the recorder's executor)."""
    from homeassistant.components.recorder import history

    return history.get_significant_states(
        hass,
        start,
        end,
        entity_ids,
        None,  # filters
        True,  # include_start_time_state
        False,  # significant_changes_only: brightness changes count too
        False,  # minimal_response
        not attributes,  # no_attributes
        True,  # compressed_state_format
    )


async def async_learn_from_history(
    coordinator: PowerLearnerCoordinator, days: int
) -> HistoryResult:
    """Learn from up to `days` days of history before coordinator.history_start."""
    hass = coordinator.hass
    if "recorder" not in hass.config.components:
        return HistoryResult(error="recorder_not_loaded")
    from homeassistant.components.recorder import get_instance

    recorder = get_instance(hass)
    end = coordinator.history_start
    start = dt_util.utcnow() - timedelta(days=days)
    if start >= end:
        return HistoryResult()

    entities = coordinator.all_tracked_entities()
    sensors = coordinator.power_sensors
    if not entities or not sensors:
        return HistoryResult()

    switch_history = await recorder.async_add_executor_job(
        partial(_fetch, hass, start, end, entities, attributes=True)
    )
    events, usage = _switch_events(switch_history, end)
    result = HistoryResult(
        start=min((_ts(s[0]) for s in switch_history.values() if s), default=None),
        on_hours=round(sum(sec for periods in usage.values() for sec, _ in periods) / 3600, 1),
    )

    learned: dict[str, DeviceStats] = {}

    def phase_of(entity_id: str) -> str | None:
        """Phase from live and history votes together."""
        votes = dict(getattr(coordinator.get_stats(entity_id), "phase_votes", {}) or {})
        if (hist := learned.get(entity_id)) is not None:
            for sensor, n in hist.phase_votes.items():
                votes[sensor] = votes.get(sensor, 0) + n
        probe = DeviceStats(entity_id=entity_id, phase_votes=votes)
        return probe.phase(sensors, PHASE_MIN_VOTES, PHASE_MIN_SHARE)

    factors = []
    for sensor in sensors:
        state = hass.states.get(sensor)
        unit = state.attributes.get("unit_of_measurement") if state else None
        factors.append(1000.0 if unit == "kW" else 1.0)

    delay = timedelta(seconds=coordinator.measure_delay)
    window = coordinator.clean_window
    event_times = [e.ts for e in events]
    measurable = [e for e in events if e.kind in ("on", "off")]
    result.events = len(measurable)

    chunk_start = start
    while chunk_start < end and measurable:
        chunk_end = min(chunk_start + CHUNK, end)
        todo = [e for e in measurable if chunk_start <= e.ts < chunk_end]
        if todo:
            power_history = await recorder.async_add_executor_job(
                # A little earlier than the chunk: a value logged exactly at
                # its start would otherwise fall between two queries.
                partial(
                    _fetch, hass, chunk_start - timedelta(minutes=1), chunk_end + delay,
                    sensors, attributes=False,
                )
            )
            series = [_Series(power_history.get(s, []), f) for s, f in zip(sensors, factors)]
            for event in todo:
                _replay(event, events, event_times, series, sensors, delay, window,
                        learned, phase_of, result, coordinator.max_samples)
        chunk_start = chunk_end

    coordinator.merge_history(learned, usage, start)
    await coordinator.async_save()  # history_start must not get lost
    result.devices = len({e.entity_id for e in measurable} | set(usage))
    _LOGGER.info(
        "WattHound learned from history since %s: %d switch events, %d clean, %d dirty",
        result.start, result.events, result.clean, result.dirty,
    )
    return result


def _replay(
    event: _Event,
    events: list[_Event],
    event_times: list[datetime],
    series: list[_Series],
    sensors: list[str],
    delay: timedelta,
    window: float,
    learned: dict[str, DeviceStats],
    phase_of,
    result: HistoryResult,
    max_samples: int,
) -> None:
    """One on/off event from history, measured like a live one."""
    # Switched again before the measurement was taken: live drops it too
    nxt = bisect_right(event_times, event.ts)
    for other in events[nxt:]:
        if other.ts > event.ts + delay:
            break
        if other.entity_id == event.entity_id:
            _LOGGER.debug("History %s %s at %s: switched again, skipped", event.entity_id, event.kind, event.ts)
            return

    before = [s.at(event.ts) for s in series]
    after = [s.at(event.ts + delay) for s in series]
    if any(v is None for v in before + after):
        _LOGGER.debug("History %s %s at %s: no power value, skipped", event.entity_id, event.kind, event.ts)
        return

    stats = learned.setdefault(
        event.entity_id, DeviceStats(entity_id=event.entity_id, max_samples=max_samples)
    )
    sign = -1 if event.kind == "off" else 1
    deltas = [sign * (a - b) for a, b in zip(after, before)]
    phase = phase_of(event.entity_id)
    _measured, delta, strongest = read_deltas(deltas, sensors, phase)

    lo = bisect_left(event_times, event.ts - timedelta(seconds=window))
    hi = bisect_right(event_times, event.ts + timedelta(seconds=window))
    nearby = [(e.ts, e.entity_id) for e in events[lo:hi]]
    if overlaps(event.entity_id, event.ts, phase, nearby, window, phase_of):
        stats.add_dirty()
        result.dirty += 1
    elif MIN_VALID_DELTA <= delta <= MAX_VALID_DELTA:
        stats.add_measurement(delta, event.kind, event.ts, event.level)
        if len(sensors) > 1:
            stats.add_phase_vote(strongest)
        result.clean += 1
    else:
        _LOGGER.debug(
            "History %s %s at %s: delta %.1f W out of range", event.entity_id, event.kind, event.ts, delta
        )
