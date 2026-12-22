"""
Timing suggestions: how long the meter takes to show a switch action.

Reads the recorder history of the last days (raw states, kept 10 days by
default) and looks at every switch action of a tracked light or switch that
was alone (no other tracked device switched shortly before or after). For each
one: the value of the device's measuring point(s) just before, the value it
settles at (15–25 s later), and the first meter report from which the change
is there and stays. That time is the meter's reaction.

From the reactions WattHound suggests a measure delay (90 % of the actions
have arrived by then, plus a margin) and a clean window. Nothing is changed:
the suggestion goes into a notification and the options' description, the
user enters it.

Reads only, learns nothing, so it may look at any time (also after setup).
"""
from __future__ import annotations

import math
import statistics
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .const import (
    TIMING_DAYS,
    TIMING_HOLD_SHARE,
    TIMING_ISOLATION_AFTER,
    TIMING_ISOLATION_BEFORE,
    TIMING_MARGIN,
    TIMING_MIN_EVENTS,
    TIMING_MIN_STEP,
    TIMING_REACH_SHARE,
    TIMING_SETTLE_FROM,
    TIMING_SETTLE_TO,
)
from .history import _fetch, _Series, _switch_events

if TYPE_CHECKING:
    from .coordinator import PowerLearnerCoordinator

CHUNK = timedelta(days=1)


@dataclass
class TimingResult:
    """What the meter's history says about the timing."""

    error: str | None = None
    events: int = 0  # alone switch actions looked at
    lags: list[float] = field(default_factory=list)  # s until the meter showed it
    unclear: int = 0  # changed, but did not hold (other loads)
    not_reported: int = 0  # no meter report within the settle time
    too_small: int = 0  # change too small to judge
    report_interval: float | None = None  # median s between two meter reports
    delay: float | None = None  # suggested measure delay
    window: int | None = None  # suggested clean window
    current_delay: float = 0.0
    current_window: int = 0

    @property
    def p50(self) -> float | None:
        return _quantile(self.lags, 0.5)

    @property
    def p90(self) -> float | None:
        return _quantile(self.lags, 0.9)

    @property
    def late_share(self) -> float:
        """Share of the measured actions that arrive after the current delay."""
        if not self.lags:
            return 0.0
        return sum(1 for lag in self.lags if lag > self.current_delay) / len(self.lags)


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def suggest(lags: list[float]) -> tuple[float, int] | None:
    """Measure delay (90 % arrived + margin, in half seconds) and clean window."""
    if len(lags) < TIMING_MIN_EVENTS:
        return None
    p90 = _quantile(lags, 0.9) or 0.0
    delay = min(30.0, max(2.0, math.ceil((p90 + TIMING_MARGIN) * 2) / 2))
    window = min(60, max(math.ceil(delay) + 2, math.ceil(delay * 1.5)))
    return delay, window


class _Points:
    """Sum of several power series (the measuring points a device is read from)."""

    def __init__(self, series: list[_Series]) -> None:
        self.series = series

    def at(self, ts: datetime) -> float | None:
        values = [s.at(ts) for s in self.series]
        if any(v is None for v in values):
            return None
        return sum(values)  # type: ignore[arg-type]

    def reports(self, start: datetime, end: datetime) -> list[datetime]:
        """Times of meter reports in (start, end]."""
        times: set[float] = set()
        for s in self.series:
            lo = bisect_right(s.times, start.timestamp())
            hi = bisect_right(s.times, end.timestamp())
            times.update(s.times[lo:hi])
        return [dt_util.utc_from_timestamp(t) for t in sorted(times)]


def reaction(points: _Points, ts: datetime, sign: int) -> tuple[str, float | None]:
    """How long after `ts` the meter showed the switch action.

    Returns ("ok", seconds), or ("small" | "not_reported" | "unclear", None).
    """
    before = points.at(ts - timedelta(milliseconds=1))
    settle_from = ts + timedelta(seconds=TIMING_SETTLE_FROM)
    settle_to = ts + timedelta(seconds=TIMING_SETTLE_TO)
    late = [points.at(settle_from), points.at(ts + timedelta(seconds=(TIMING_SETTLE_FROM + TIMING_SETTLE_TO) / 2)), points.at(settle_to)]
    if before is None or any(v is None for v in late):
        return "unclear", None
    step = statistics.median(late) - before  # type: ignore[type-var]
    if sign * step < TIMING_MIN_STEP:
        reports = points.reports(ts, settle_to)
        return ("not_reported" if not reports else "small"), None
    # The settled value must be steady: else other loads were busy
    if any(abs(v - before - step) > (1 - TIMING_HOLD_SHARE) * abs(step) for v in late):  # type: ignore[operator]
        return "unclear", None
    reports = points.reports(ts, settle_from)
    for i, t in enumerate(reports):
        if sign * (points.at(t) - before) >= TIMING_REACH_SHARE * sign * step:  # type: ignore[operator]
            # ... and stays there until it settled
            if all(
                sign * (points.at(u) - before) >= TIMING_HOLD_SHARE * sign * step  # type: ignore[operator]
                for u in reports[i + 1:]
            ):
                return "ok", (t - ts).total_seconds()
            return "unclear", None
    return "unclear", None


def report_interval(series: list[_Series]) -> float | None:
    """Median time between two reports of the meter (gaps over 10 min left out)."""
    gaps: list[float] = []
    for s in series:
        gaps.extend(b - a for a, b in zip(s.times, s.times[1:]) if 0 < b - a <= 600)
    return statistics.median(gaps) if gaps else None


async def async_analyse_timing(
    coordinator: PowerLearnerCoordinator, days: int = TIMING_DAYS
) -> TimingResult:
    """Look at the switch actions of the last `days` days (read only)."""
    hass = coordinator.hass
    result = TimingResult(
        current_delay=coordinator.measure_delay, current_window=int(coordinator.clean_window)
    )
    if "recorder" not in hass.config.components:
        result.error = "recorder_not_loaded"
        return result
    from homeassistant.components.recorder import get_instance

    recorder = get_instance(hass)
    end = dt_util.utcnow()
    start = end - timedelta(days=days)
    entities = coordinator.all_tracked_entities()
    sensors = coordinator.points
    if not entities or not sensors:
        return result

    factors = []
    for sensor in sensors:
        state = hass.states.get(sensor)
        unit = state.attributes.get("unit_of_measurement") if state else None
        factors.append(1000.0 if unit == "kW" else 1.0)

    switch_history = await recorder.async_add_executor_job(
        partial(_fetch, hass, start, end, entities, attributes=False)
    )
    events = [e for e in _switch_events(switch_history) if e.kind in ("on", "off")]
    times = [e.ts for e in events]
    before = timedelta(seconds=TIMING_ISOLATION_BEFORE)
    after = timedelta(seconds=TIMING_ISOLATION_AFTER)
    alone = [
        e for i, e in enumerate(events)
        if bisect_right(times, e.ts + after) - bisect_left(times, e.ts - before) == 1
    ]
    mains = set(coordinator.power_sensors)
    intervals: list[float] = []

    chunk_start = start
    while chunk_start < end and alone:
        chunk_end = min(chunk_start + CHUNK, end)
        todo = [e for e in alone if chunk_start <= e.ts < chunk_end]
        if todo:
            power_history = await recorder.async_add_executor_job(
                partial(
                    _fetch, hass, chunk_start - timedelta(minutes=1),
                    chunk_end + timedelta(seconds=TIMING_SETTLE_TO + 60),
                    sensors, attributes=False,
                )
            )
            series = {
                s: _Series(power_history.get(s, []), f) for s, f in zip(sensors, factors)
            }
            if (gap := report_interval([series[s] for s in sensors if s in mains])) is not None:
                intervals.append(gap)
            for event in todo:
                loc = coordinator.location_of(event.entity_id) or mains
                points = _Points([series[p] for p in loc if p in series])
                if not points.series:
                    continue
                result.events += 1
                status, lag = reaction(points, event.ts, event.sign)
                if status == "ok" and lag is not None:
                    result.lags.append(lag)
                elif status == "not_reported":
                    result.not_reported += 1
                elif status == "small":
                    result.too_small += 1
                else:
                    result.unclear += 1
        chunk_start = chunk_end

    result.report_interval = statistics.median(intervals) if intervals else None
    if (suggestion := suggest(result.lags)) is not None:
        result.delay, result.window = suggestion
    return result


def timing_message(result: TimingResult, days: int = TIMING_DAYS) -> str:
    """Notification text."""
    if result.error == "recorder_not_loaded":
        return "The timing check needs the recorder, which is not loaded."
    lines: list[str] = []
    if not result.lags:
        lines.append(
            f"No usable switch actions in the last {days} days: a light or switch has to be "
            "switched on or off alone a few times (nothing else within half a minute)."
        )
    else:
        lines.append(
            f"Looked at {result.events} switch actions of the last {days} days, "
            f"{len(result.lags)} of them clear. The meter showed the change after "
            f"{result.p50:.1f} s typically, 90 % within {result.p90:.1f} s, "
            f"at the latest after {max(result.lags):.1f} s."
        )
    if result.report_interval is not None:
        lines.append(f"The meter reports about every {result.report_interval:.1f} s.")
    if result.not_reported:
        lines.append(
            f"{result.not_reported} switch actions did not show up on the meter at all: "
            "it may report only larger changes, so very small loads cannot be learned."
        )
    if result.delay is not None and result.window is not None:
        if result.late_share > 0.1:
            lines.append(
                f"With the current measure delay of {result.current_delay:g} s, "
                f"{round(100 * result.late_share)} % of the switch actions reach the meter too late."
            )
        if result.delay == result.current_delay and result.window == result.current_window:
            lines.append("**The current timing fits.**")
        else:
            lines.append(
                f"**Suggestion: measure delay {result.delay:g} s, clean window {result.window} s** "
                f"(now {result.current_delay:g} s and {result.current_window} s). "
                "Enter it under WattHound → Configure; nothing is changed automatically."
            )
    elif result.lags:
        lines.append(
            f"Too few clear switch actions for a suggestion (at least {TIMING_MIN_EVENTS})."
        )
    return "\n\n".join(lines)
