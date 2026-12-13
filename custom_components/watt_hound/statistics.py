"""
Bayesian-inspired power estimator for a single device.

Strategy:
  - Maintain a rolling window of clean ON-delta and OFF-delta measurements.
  - Reject outliers using a ±2 sigma filter once enough samples exist.
  - Report the trimmed mean as the estimated power.
  - Confidence rises from 0 → 1 as the sample count approaches min_samples
    and variance falls below a threshold.
  - Dimmable lights also keep their measurements per brightness range, so
    the power at the current brightness can be reported.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from .const import BRIGHTNESS_BUCKETS


def bucket_of(level: float) -> int:
    """Brightness range (0 … BRIGHTNESS_BUCKETS-1) of a level from 0.0 to 1.0."""
    return min(max(int(level * BRIGHTNESS_BUCKETS), 0), BRIGHTNESS_BUCKETS - 1)


def _bucket_centre(bucket: int) -> float:
    return (bucket + 0.5) / BRIGHTNESS_BUCKETS


def bucket_label(bucket: int) -> str:
    step = 100 // BRIGHTNESS_BUCKETS
    return f"{bucket * step}-{(bucket + 1) * step}%"


@dataclass
class DeviceStats:
    entity_id: str
    on_deltas: list[float] = field(default_factory=list)
    off_deltas: list[float] = field(default_factory=list)
    dirty_count: int = 0
    last_clean_ts: Optional[str] = None  # ISO string for serialisation
    max_samples: int = 30
    # Phase detection: clean measurements per power sensor (phase)
    phase_votes: dict[str, int] = field(default_factory=dict)
    # Usage: total on-time, energy, and on-time before a value was learned
    on_seconds: float = 0.0
    energy_wh: float = 0.0
    unpriced_seconds: float = 0.0
    # Dimmable lights: clean deltas per brightness range ("0" … "3")
    level_deltas: dict[str, list[float]] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # Core update
    # ------------------------------------------------------------------

    def add_measurement(
        self,
        delta_w: float,
        event_type: str,
        ts: datetime,
        level: Optional[float] = None,
    ) -> None:
        """Add a clean measurement.  event_type is 'on' or 'off'.

        level is the brightness (0.0 – 1.0) of a dimmable light, else None.
        """
        value = round(abs(delta_w), 2)
        target = self.on_deltas if event_type == "on" else self.off_deltas
        target.append(value)
        if level is not None:
            self.level_deltas.setdefault(str(bucket_of(level)), []).append(value)
        self.trim()
        self.last_clean_ts = ts.isoformat()

    def trim(self) -> None:
        """Keep only the newest max_samples values per side (rolling window)."""
        n = max(int(self.max_samples), 1)
        del self.on_deltas[:-n]
        del self.off_deltas[:-n]
        for values in self.level_deltas.values():
            del values[:-n]

    def add_dirty(self) -> None:
        self.dirty_count += 1

    # ------------------------------------------------------------------
    # Phase detection
    # ------------------------------------------------------------------

    def add_phase_vote(self, sensor_id: str) -> None:
        self.phase_votes[sensor_id] = self.phase_votes.get(sensor_id, 0) + 1

    def phase(
        self, sensors: list[str], min_votes: int = 2, min_share: float = 0.6
    ) -> Optional[str]:
        """The power sensor (phase) this device is on, once the votes agree.

        None with a single power sensor or while undecided.
        """
        if len(sensors) < 2:
            return None
        votes = {s: n for s, n in self.phase_votes.items() if s in sensors}
        total = sum(votes.values())
        if total < min_votes:
            return None
        best = max(votes, key=votes.__getitem__)
        return best if votes[best] / total >= min_share else None

    # ------------------------------------------------------------------
    # Usage accounting
    # ------------------------------------------------------------------

    def add_usage(self, seconds: float, power_w: Optional[float]) -> None:
        """Add on-time; energy at the learned power, or later once it is known."""
        if seconds <= 0:
            return
        self.on_seconds += seconds
        if power_w is None:
            self.unpriced_seconds += seconds
        else:
            self.energy_wh += power_w * seconds / 3600
            self.credit_unpriced(power_w)

    def credit_unpriced(self, power_w: Optional[float]) -> None:
        """Count on-time from before the first learned value, once, at that value."""
        if power_w is None or self.unpriced_seconds <= 0:
            return
        self.energy_wh += power_w * self.unpriced_seconds / 3600
        self.unpriced_seconds = 0.0

    # ------------------------------------------------------------------
    # Derived statistics
    # ------------------------------------------------------------------

    @property
    def sample_count(self) -> int:
        return len(self.on_deltas) + len(self.off_deltas)

    def trimmed_mean(self, values: list[float]) -> Optional[float]:
        """Median-absolute-deviation filter, then mean of survivors.

        Using the median as the centre point makes this robust against
        single large outliers (unlike mean ± 2σ which shifts with the outlier).
        Threshold: 3 × MAD (equivalent to ~2σ for normally distributed data).
        """
        if not values:
            return None
        if len(values) < 3:
            return sum(values) / len(values)
        med = statistics.median(values)
        mad = statistics.median([abs(v - med) for v in values])
        if mad == 0:
            return med
        filtered = [v for v in values if abs(v - med) <= 3 * mad]
        return statistics.mean(filtered) if filtered else med

    def _variance_confidence(self, values: list[float]) -> float:
        """0 → 1 confidence based on coefficient of variation."""
        if len(values) < 2:
            return 0.0
        mean = statistics.mean(values)
        if mean == 0:
            return 0.0
        cv = statistics.stdev(values) / mean   # coefficient of variation
        # cv=0 → perfect, cv≥1 → very noisy
        return max(0.0, 1.0 - min(cv, 1.0))

    def estimated_power(self, min_samples: int = 3) -> Optional[float]:
        """Best estimate of device power in Watts, or None if not ready."""
        on_est = self.trimmed_mean(self.on_deltas)
        off_est = self.trimmed_mean(self.off_deltas)

        # Need at least one side to have min_samples
        on_n = len(self.on_deltas)
        off_n = len(self.off_deltas)
        if on_n + off_n < min_samples:
            return None

        candidates = [v for v in [on_est, off_est] if v is not None]
        if not candidates:
            return None

        # Weighted blend: give more weight to the side with more samples
        if on_est is not None and off_est is not None:
            total = on_n + off_n
            blended = (on_est * on_n + off_est * off_n) / total
            return round(blended, 1)
        return round(candidates[0], 1)

    def _level_estimates(self) -> dict[int, float]:
        """Mean power per brightness range that has measurements."""
        return {
            int(bucket): est
            for bucket, values in self.level_deltas.items()
            if (est := self.trimmed_mean(values)) is not None
        }

    def power_at(self, level: Optional[float], min_samples: int = 3) -> Optional[float]:
        """Power at a brightness level (0.0 – 1.0); estimated_power() without one.

        Uses the measurements of the level's brightness range. A range without
        measurements is interpolated from the two nearest measured ranges, or
        scaled in proportion to brightness if only one range is known.
        """
        base = self.estimated_power(min_samples)
        if level is None or base is None:
            return base
        known = self._level_estimates()
        if not known:
            return base
        bucket = bucket_of(level)
        if bucket in known:
            return round(known[bucket], 1)
        x = _bucket_centre(bucket)
        nearest = sorted(known, key=lambda b: abs(_bucket_centre(b) - x))[:2]
        if len(nearest) == 1:
            only = nearest[0]
            return round(known[only] * x / _bucket_centre(only), 1)
        b1, b2 = sorted(nearest)
        x1, x2 = _bucket_centre(b1), _bucket_centre(b2)
        y1, y2 = known[b1], known[b2]
        value = y1 + (y2 - y1) * (x - x1) / (x2 - x1)
        return round(max(value, 0.0), 1)

    def power_by_brightness(self, min_samples: int = 3) -> dict[str, Optional[float]]:
        """Power per brightness range for the sensor attributes; {} if not dimmable."""
        if not self.level_deltas:
            return {}
        return {
            bucket_label(b): self.power_at(_bucket_centre(b), min_samples)
            for b in range(BRIGHTNESS_BUCKETS)
        }

    def confidence(self, min_samples: int = 3) -> float:
        """0.0 – 1.0 confidence score."""
        n = self.sample_count
        if n == 0:
            return 0.0
        # Part 1: sample count ramp (0 → 1 over min_samples … min_samples*3)
        count_conf = min(n / (min_samples * 3), 1.0)
        # Part 2: variance stability
        all_values = self.on_deltas + self.off_deltas
        var_conf = self._variance_confidence(all_values) if len(all_values) >= 2 else 0.0
        # Combined
        return round(0.4 * count_conf + 0.6 * var_conf, 3)

    # ------------------------------------------------------------------
    # Serialisation (for HA Storage)
    # ------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "on_deltas": self.on_deltas,
            "off_deltas": self.off_deltas,
            "dirty_count": self.dirty_count,
            "last_clean_ts": self.last_clean_ts,
            "max_samples": self.max_samples,
            "phase_votes": self.phase_votes,
            "on_seconds": round(self.on_seconds, 1),
            "energy_wh": round(self.energy_wh, 4),
            "unpriced_seconds": round(self.unpriced_seconds, 1),
            "level_deltas": self.level_deltas,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DeviceStats":
        obj = cls(entity_id=data["entity_id"])
        obj.on_deltas = [float(v) for v in data.get("on_deltas", [])]
        obj.off_deltas = [float(v) for v in data.get("off_deltas", [])]
        obj.dirty_count = int(data.get("dirty_count", 0))
        obj.last_clean_ts = data.get("last_clean_ts")
        obj.max_samples = int(data.get("max_samples", 30))
        obj.phase_votes = {str(k): int(v) for k, v in (data.get("phase_votes") or {}).items()}
        obj.on_seconds = float(data.get("on_seconds", 0.0))
        obj.energy_wh = float(data.get("energy_wh", 0.0))
        obj.unpriced_seconds = float(data.get("unpriced_seconds", 0.0))
        obj.level_deltas = {
            str(k): [float(v) for v in values]
            for k, values in (data.get("level_deltas") or {}).items()
        }
        return obj
