"""
Night consumption: energy per hour of each night, compared over weeks.

The base load (see watchdog.py) is the lowest value of the night, so it misses
a freezer that runs twice as long as it used to, and it follows a slow rise.
This is the second value next to it:

  * The night begins once the lights have been off for half an hour after
    sunset and ends with the first light or switch that stays on, at sunrise
    at the latest. Without the sun the bright evenings of summer would count.
  * Its value is the typical hour: the median of the energy per hour (Wh per
    hour is the mean power in W). One dishwasher run does not change it.
  * The last week is compared with nights four weeks earlier. The nights just
    before would follow a slow rise.

No Home Assistant objects in here: the watchdog feeds values in.
"""
from __future__ import annotations

import statistics
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from .const import (
    NC_ACTIVITY_MINUTES,
    NC_DARK_MINUTES,
    NC_MIN_HOURS,
    NC_MIN_RECENT,
    NC_MIN_REFERENCE,
    NC_RECENT_DAYS,
    NC_REFERENCE_FROM,
    NC_REFERENCE_NIGHTS,
    NC_REFERENCE_TO,
    NC_SHARE,
    WD_COVERAGE,
)

Interval = tuple[datetime, datetime]
Values = dict[str, float]

DARK = timedelta(minutes=NC_DARK_MINUTES)
ACTIVITY = timedelta(minutes=NC_ACTIVITY_MINUTES)
SHORTEST = timedelta(hours=NC_MIN_HOURS)
HOUR = timedelta(hours=1)


def _merge(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def find_night(
    lamps: Iterable[Interval], switches: Iterable[Interval], first: datetime, last: datetime
) -> Interval | None:
    """Start and end of the night between `first` and `last`, None if unclear.

    `lamps` and `switches` are the times during which something was on.
    """
    lit = [i for i in _merge(lamps) if i[1] > first and i[0] < last]
    start: datetime | None = None
    dark_from = first
    end = last
    for on, off in [*lit, (last, last)]:
        if start is None and on - dark_from >= DARK:
            start = dark_from + DARK
        dark_from = off
        if start is not None and off - on >= ACTIVITY:
            if on - start >= SHORTEST:
                end = on
                break
            start = None  # someone was up again: the night begins after that
    if start is None:
        return None
    # A switch may be an automation: it only ends a night that is long enough
    ends = [on for on, off in switches if start + SHORTEST <= on < end and off - on >= ACTIVITY]
    end = min([end, *ends])
    return (start, end) if end - start >= SHORTEST else None


def mostly_on(on_by_day: dict[str, list[str]], day: str) -> set[str]:
    """Lamps that were on in the middle of most other nights (max. 7 before)."""
    others = sorted(d for d in on_by_day if d < day)[-7:]
    if len(others) < 3:  # the first nights: later ones tell it too
        others = [d for d in on_by_day if d != day]
    if len(others) < 3:
        return set()
    counts: dict[str, int] = {}
    for d in others:
        for lamp in on_by_day[d]:
            counts[lamp] = counts.get(lamp, 0) + 1
    return {lamp for lamp, n in counts.items() if n > len(others) / 2}


def typical_hour(samples: list[tuple[datetime, Values]], start: datetime, end: datetime) -> Values | None:
    """Median of the hourly means in W per key, from one sample per minute."""
    need = WD_COVERAGE * 60
    if len(samples) < WD_COVERAGE * ((end - start) / timedelta(minutes=1)):
        return None
    hours: list[Values] = []
    for n in range(int((end - start) / HOUR)):
        inside = [v for ts, v in samples if start + n * HOUR <= ts < start + (n + 1) * HOUR]
        columns: dict[str, list[float]] = {}
        for sample in inside:
            for key, value in sample.items():
                columns.setdefault(key, []).append(value)
        hours.append({k: statistics.fmean(v) for k, v in columns.items() if len(v) >= need})
    keys = {k for h in hours for k in h}
    by_key = {k: [h[k] for h in hours if k in h] for k in keys}
    return {
        k: round(statistics.median(v), 1) for k, v in by_key.items() if len(v) >= NC_MIN_HOURS
    } or None


def _median(nights: list[dict[str, Any]], minimum: int) -> Values:
    keys = {k for n in nights for k in n["values"]}
    columns = {k: [n["values"][k] for n in nights if k in n["values"]] for k in keys}
    return {k: statistics.median(v) for k, v in columns.items() if len(v) >= minimum}


def compare(nights: list[dict[str, Any]], today: date) -> tuple[Values, Values] | None:
    """Usual values of the last week and of earlier, None until both are known.

    Earlier: the nights 4 to 8 weeks ago; as long as there are too few of
    them, the oldest ones that are known.
    """
    ages = [((today - date.fromisoformat(n["date"])).days, n) for n in nights]
    recent = [n for age, n in ages if age < NC_RECENT_DAYS]
    older = [n for age, n in ages if NC_REFERENCE_FROM <= age < NC_REFERENCE_TO]
    if len(older) < NC_MIN_REFERENCE:
        older = [
            n for age, n in ages if NC_RECENT_DAYS <= age < NC_REFERENCE_TO
        ][:NC_MIN_REFERENCE]
    if len(recent) < NC_MIN_RECENT or len(older) < NC_MIN_REFERENCE:
        return None
    return _median(recent, NC_MIN_RECENT), _median(older[-NC_REFERENCE_NIGHTS:], NC_MIN_REFERENCE)


def limit(reference: float, threshold: float) -> float:
    """W above the reference that are reported."""
    return max(threshold, NC_SHARE * reference)
