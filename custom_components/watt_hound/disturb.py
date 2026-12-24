"""
Loads WattHound does not learn, but that can spoil a measurement.

Three things are watched next to the tracked lights and switches:

  * Untracked lights and switches (excluded, or a domain that is off):
    switching one near a measurement disturbs it.
  * Devices with their own power sensor (Shelly plug, 1PM, ...): disturb when
    their power really moved. They are not subtracted from the house meter:
    the two sensors report seconds apart, so subtracting would add jumps
    instead of removing them, and which phase they are on is not known.
  * The measuring points themselves: how much they move while nothing is
    switched (background noise), and whether they were moving just before a
    switch action.

No Home Assistant objects in here: the coordinator feeds values in.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from .const import (
    LOAD_MOVE_MIN_W,
    LOAD_MOVE_SHARE,
    NOISE_MAX_SAMPLES,
    NOISE_MIN_SAMPLES,
    NOISE_QUANTILE,
    UNREST_MIN_W,
    UNREST_SHARE,
)


class ValueLog:
    """Recent changes of some sensors: value now, and at a time shortly before."""

    def __init__(self) -> None:
        self._changes: dict[str, list[tuple[datetime, float, float]]] = {}

    def add(self, sensor: str, ts: datetime, old: float, new: float) -> None:
        self._changes.setdefault(sensor, []).append((ts, old, new))

    def prune(self, cutoff: datetime) -> None:
        for sensor in list(self._changes):
            kept = [c for c in self._changes[sensor] if c[0] > cutoff]
            if kept:
                self._changes[sensor] = kept
            else:
                del self._changes[sensor]

    def moved(self, start: datetime, end: datetime) -> dict[str, float]:
        """Range (highest − lowest value) of each sensor that changed in [start, end]."""
        result = {}
        for sensor, changes in self._changes.items():
            values = [v for ts, old, new in changes if start <= ts <= end for v in (old, new)]
            if values:
                result[sensor] = max(values) - min(values)
        return result

    def change(self, sensor: str, start: datetime, end: datetime) -> float:
        """Value at `end` minus value at `start` (0 if it did not report)."""
        inside = [c for c in self._changes.get(sensor, []) if start < c[0] <= end]
        return inside[-1][2] - inside[0][1] if inside else 0.0


class Noise:
    """How much each measuring point moves on its own within one measure delay."""

    def __init__(self) -> None:
        self._samples: dict[str, list[float]] = {}

    def add(self, point: str, change: float) -> None:
        samples = self._samples.setdefault(point, [])
        samples.append(round(abs(change), 1))
        del samples[:-NOISE_MAX_SAMPLES]

    def of(self, points: Iterable[str]) -> float | None:
        """Usual movement in W (independent points add up squared), None if unknown."""
        total = 0.0
        for point in points:
            samples = sorted(self._samples.get(point, []))
            if len(samples) < NOISE_MIN_SAMPLES:
                return None
            total += samples[math.ceil(NOISE_QUANTILE * len(samples)) - 1] ** 2
        return math.sqrt(total)

    def to_dict(self) -> dict[str, list[float]]:
        return self._samples

    def load(self, data: Any, points: Iterable[str]) -> None:
        """Restore; points that are no longer configured are dropped."""
        if not isinstance(data, dict):
            return
        for point in points:
            if values := data.get(point):
                self._samples[point] = [float(v) for v in values][-NOISE_MAX_SAMPLES:]


def load_threshold(delta: float) -> float:
    """From this change on, a metered device spoils a measurement of `delta` W."""
    return max(LOAD_MOVE_MIN_W, LOAD_MOVE_SHARE * abs(delta))


def unrest_threshold(noise: float, delta: float) -> float:
    """Movement just before a switch action that spoils a measurement of `delta` W."""
    return max(UNREST_MIN_W, noise, UNREST_SHARE * abs(delta))


def noise_confidence(power: float, noise: float | None) -> float:
    """Highest confidence for a power this small compared with the noise."""
    if not noise:
        return 1.0
    return min(1.0, power / (2 * noise))


def switches_near(
    events: Iterable[tuple[datetime, str]], first: datetime, last: datetime, window: float
) -> set[str]:
    margin = timedelta(seconds=window)
    return {entity_id for ts, entity_id in events if first - margin <= ts <= last + margin}
