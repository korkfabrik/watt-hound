"""
Learn from the recorder history.

Replays the switch events of the tracked lights and switches from the time
before WattHound was set up, with the same rules as live measuring: power
change per phase after `measure_delay`, dirty when another device switched
within `clean_window`, brightness for dimmable lights, devices switched in the
same moment measured as a group. Only power is learned:
on-time and energy count from setup onwards, so the Energy Dashboard never
gets a jump.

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

from .const import (
    MAX_VALID_DELTA,
    MIN_VALID_DELTA,
    POINT_MIN_SHARE,
    POINT_MIN_VOTES,
    SYNC_GAP,
)
from .coordinator import apply_equation
from .groups import GroupStore
from .measure import Location, SwitchEvent, clusters, measure_cluster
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
    group: int = 0  # moments with several devices
    devices: int = 0
    error: str | None = None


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


def _switch_events(history: dict[str, list[dict[str, Any]]]) -> list[SwitchEvent]:
    """Switch and dim events of all devices, oldest first."""
    events: list[SwitchEvent] = []
    for entity_id, states in history.items():
        for prev, new in zip(states, states[1:]):
            old_s, new_s = prev.get("s"), new.get("s")
            ts = _ts(new)
            if old_s == STATE_OFF and new_s == STATE_ON:
                events.append(SwitchEvent(ts, entity_id, "on", _level(new, entity_id)))
            elif old_s == STATE_ON and new_s == STATE_OFF:
                events.append(SwitchEvent(ts, entity_id, "off", _level(prev, entity_id)))
            elif old_s == new_s == STATE_ON and _level(prev, entity_id) != _level(new, entity_id):
                events.append(SwitchEvent(ts, entity_id, "dim", _level(new, entity_id)))
    events.sort(key=lambda e: e.ts)
    return events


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

    def changed_within(self, ts: datetime, seconds: float) -> bool:
        i = bisect_right(self.times, ts.timestamp()) - 1
        return i >= 0 and ts.timestamp() - self.times[i] <= seconds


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
    sensors = coordinator.points  # mains first, then sub-meters
    mains = coordinator.power_sensors
    if not entities or not sensors:
        return HistoryResult()

    switch_history = await recorder.async_add_executor_job(
        partial(_fetch, hass, start, end, entities, attributes=True)
    )
    events = _switch_events(switch_history)
    result = HistoryResult(
        start=min((_ts(s[0]) for s in switch_history.values() if s), default=None),
    )

    learned: dict[str, DeviceStats] = {}
    groups = GroupStore(coordinator.max_samples)
    topo = coordinator.topology

    def stats_of(entity_id: str) -> DeviceStats:
        return learned.setdefault(
            entity_id, DeviceStats(entity_id=entity_id, max_samples=coordinator.max_samples)
        )

    def location_of(entity_id: str) -> Location | None:
        """Measuring point from live and history votes together."""
        probe = DeviceStats(entity_id=entity_id)
        for stats in (coordinator.get_stats(entity_id), learned.get(entity_id)):
            if stats is not None:
                probe.merge_points(stats)
        return probe.location(topo, POINT_MIN_VOTES, POINT_MIN_SHARE)

    factors = []
    for sensor in sensors:
        state = hass.states.get(sensor)
        unit = state.attributes.get("unit_of_measurement") if state else None
        factors.append(1000.0 if unit == "kW" else 1.0)

    delay = timedelta(seconds=coordinator.measure_delay)
    replay = _Replay(
        events, sensors, mains, delay, coordinator.clean_window, topo,
        location_of, stats_of, groups, result,
    )
    moments = clusters(events, SYNC_GAP)
    result.events = sum(len(m) for m in moments)

    chunk_start = start
    while chunk_start < end and moments:
        chunk_end = min(chunk_start + CHUNK, end)
        todo = [m for m in moments if chunk_start <= m[0].ts < chunk_end]
        if todo:
            power_history = await recorder.async_add_executor_job(
                # A little earlier than the chunk: a value logged exactly at
                # its start would otherwise fall between two queries.
                partial(
                    _fetch, hass, chunk_start - timedelta(minutes=1),
                    chunk_end + delay + timedelta(minutes=1),
                    sensors, attributes=False,
                )
            )
            replay.series = [_Series(power_history.get(s, []), f) for s, f in zip(sensors, factors)]
            for moment in todo:
                replay.moment(moment)
        chunk_start = chunk_end

    coordinator.merge_history(learned, start, groups)
    await coordinator.async_save()  # history_start must not get lost
    result.devices = len({e.entity_id for m in moments for e in m})
    _LOGGER.info(
        "WattHound learned from history since %s: %d switch events, %d clean, %d dirty, %d groups",
        result.start, result.events, result.clean, result.dirty, result.group,
    )
    return result


class _Replay:
    """Measures moments from history like live ones."""

    def __init__(
        self, events, sensors, mains, delay, window, topo, location_of, stats_of, groups, result
    ) -> None:
        self.events: list[SwitchEvent] = events
        self.times = [e.ts for e in events]
        self.sensors = sensors
        self.mains = mains
        self.delay = delay
        self.window = window
        self.topo = topo
        self.location_of = location_of
        self.stats_of = stats_of
        self.groups = groups
        self.result = result
        self.series: list[_Series] = []

    def moment(self, moment: list[SwitchEvent]) -> None:
        first, last = moment[0].ts, moment[-1].ts
        reach = max(self.delay, timedelta(seconds=self.window))
        lo = bisect_left(self.times, first - reach)
        hi = bisect_right(self.times, last + reach)
        nearby = self.events[lo:hi]

        members = {e.entity_id for e in moment}
        for entity_id in members:
            self.stats_of(entity_id).add_switch(sorted(members - {entity_id}))

        raw: dict[str, float] | None = {}
        for sensor, series in zip(self.sensors, self.series):
            before, after = series.at(first), series.at(last + self.delay)
            if before is not None and after is not None:
                raw[sensor] = after - before
            elif sensor in self.mains:
                raw = None  # the house meter has to be readable
                break
        res = measure_cluster(
            moment, raw, nearby, self.window, self.delay.total_seconds(),
            self.topo, self.location_of,
        )
        if res.status == "dirty":
            for entity_id in members:
                self.stats_of(entity_id).add_dirty()
            self.result.dirty += len(members)
            return
        if res.status == "skipped":
            _LOGGER.debug("History %s at %s: skipped", sorted(members), first)
            return
        if len(moment) > 1:
            self.result.group += 1
        vote = len(moment) == 1 and len(self.sensors) > 1

        def _measure(event: SwitchEvent, stats: DeviceStats, delta: float) -> None:
            if MIN_VALID_DELTA <= delta <= MAX_VALID_DELTA:
                stats.add_measurement(delta, event.kind, event.ts, event.level)
                if vote and res.seen:
                    stats.add_point_votes(res.seen, res.available)
                self.result.clean += 1
            else:
                _LOGGER.debug(
                    "History %s %s at %s: delta %.1f W out of range",
                    event.entity_id, event.kind, event.ts, delta,
                )

        for eq in res.equations:
            apply_equation(eq, self.stats_of, self.groups, _measure)
