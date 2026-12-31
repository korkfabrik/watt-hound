"""
Bayesian-inspired power estimator for a single device.

Strategy:
  - Maintain a rolling window of clean ON-delta and OFF-delta measurements.
  - Reject outliers using a ±2 sigma filter once enough samples exist.
  - Report the trimmed mean as the estimated power.
  - Confidence rises from 0 → 1 with the number of measurements and falls
    with their spread around the median and with the age of the last one.
  - Dimmable lights also keep their measurements per brightness range, so
    the power at the current brightness can be reported.
  - Several clean measurements in a row that agree with each other but not
    with the learned value mean the device changed (new bulb, defect): the
    estimate then starts over from those measurements.
  - Devices that have their own power sensor can keep its readings as a
    reference, to see how accurate the learned value is.
"""
from __future__ import annotations

import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from homeassistant.util import dt as dt_util

from .const import (
    AGE_FULL_DAYS,
    AGE_MIN_FACTOR,
    AGE_ZERO_DAYS,
    BRIGHTNESS_BUCKETS,
    CHANGE_CONFIRM,
    CHANGE_MIN_W,
    CHANGE_SHARE,
    CHANGE_SPREAD,
    COMPANION_MIN_EVENTS,
    COMPANION_SHARE,
    COMPANION_WINDOW,
    SYNC_WINDOW,
)

if TYPE_CHECKING:
    from .measure import Topology


def bucket_of(level: float) -> int:
    """Brightness range (0 … BRIGHTNESS_BUCKETS-1) of a level from 0.0 to 1.0."""
    return min(max(int(level * BRIGHTNESS_BUCKETS), 0), BRIGHTNESS_BUCKETS - 1)


def _bucket_centre(bucket: int) -> float:
    return (bucket + 0.5) / BRIGHTNESS_BUCKETS


def bucket_label(bucket: int) -> str:
    step = 100 // BRIGHTNESS_BUCKETS
    return f"{bucket * step}-{(bucket + 1) * step}%"


def interpolate(known: dict[int, float], level: float) -> Optional[float]:
    """Power at a brightness level from the power of some brightness ranges.

    A range without a value is interpolated from the two nearest known ranges,
    or scaled in proportion to brightness if only one range is known.
    """
    if not known:
        return None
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


def spread_confidence(values: list[float]) -> float:
    """0 → 1: how close the values lie around their median (robust to outliers)."""
    if len(values) < 2:
        return 0.0
    med = statistics.median(values)
    if med <= 0:
        return 0.0
    mad = statistics.median([abs(v - med) for v in values])
    return max(0.0, 1.0 - min(1.4826 * mad / med, 1.0))


def age_factor(last: Optional[str], now: Optional[datetime] = None) -> float:
    """1.0 for recent measurements, falling to AGE_MIN_FACTOR for old ones."""
    ts = dt_util.parse_datetime(last) if last else None
    if ts is None:
        return 1.0
    days = ((now or dt_util.utcnow()) - ts).total_seconds() / 86400
    if days <= AGE_FULL_DAYS:
        return 1.0
    share = min((days - AGE_FULL_DAYS) / (AGE_ZERO_DAYS - AGE_FULL_DAYS), 1.0)
    return 1.0 - share * (1.0 - AGE_MIN_FACTOR)


@dataclass
class DeviceStats:
    entity_id: str
    on_deltas: list[float] = field(default_factory=list)
    off_deltas: list[float] = field(default_factory=list)
    dirty_count: int = 0
    last_clean_ts: Optional[str] = None  # ISO string for serialisation
    max_samples: int = 30
    # Measuring points: clean measurements that showed up on each point
    # (phase or sub-meter), out of point_checked measurements in which that
    # point had a value (a sub-meter added later starts from zero)
    point_votes: dict[str, int] = field(default_factory=dict)
    point_checked: dict[str, int] = field(default_factory=dict)
    point_samples: int = 0
    # Usage: total on-time and energy, both only ever counted forward
    on_seconds: float = 0.0
    energy_wh: float = 0.0
    # Dimmable lights: clean deltas per brightness range ("0" … "3")
    level_deltas: dict[str, list[float]] = field(default_factory=dict)
    # Measurements that disagree with the learned value: [delta, level]
    pending_changes: list[list] = field(default_factory=list)
    # Own power sensor of the device: [learned delta, reference delta]
    reference_pairs: list[list[float]] = field(default_factory=list)
    # Synced lights: switch events seen, and how often each other device
    # switched in the same moment
    switch_count: int = 0
    partners: dict[str, int] = field(default_factory=dict)
    group_count: int = 0  # measurements together with other devices
    calibrated_ts: Optional[str] = None  # last calibration run
    # Untracked devices and foreign power sensors that moved during a
    # measurement, out of companion_checks measurements
    companions: dict[str, int] = field(default_factory=dict)
    companion_checks: int = 0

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
        del self.reference_pairs[:-n]

    def reset(self) -> None:
        """Forget the learned power; on-time, energy, phase and partners are kept."""
        self.on_deltas.clear()
        self.off_deltas.clear()
        self.level_deltas.clear()
        self.pending_changes.clear()
        self.reference_pairs.clear()
        self.dirty_count = 0
        self.group_count = 0
        self.calibrated_ts = None
        self.last_clean_ts = None

    # ------------------------------------------------------------------
    # Synced devices
    # ------------------------------------------------------------------

    def add_switch(self, partners: list[str]) -> None:
        """One switch event, together with these other devices."""
        self.switch_count += 1
        for other in partners:
            self.partners[other] = self.partners.get(other, 0) + 1
        self.fade_partners()

    def fade_partners(self) -> None:
        """Halve large counts, so a changed automation shows after some switching."""
        while self.switch_count >= SYNC_WINDOW:
            self.switch_count //= 2
            self.partners = {k: n // 2 for k, n in self.partners.items() if n > 1}

    def synced_share(self, other: str, min_events: int) -> float:
        """How often `other` switched when this one did, 0 if too few events."""
        n = self.partners.get(other, 0)
        return n / self.switch_count if n >= min_events and self.switch_count else 0.0

    def synced_with(self, min_share: float, min_events: int) -> list[str]:
        """Devices that switch together with this one most of the time."""
        if self.switch_count < min_events:
            return []
        return sorted(
            other for other, n in self.partners.items()
            if n >= min_events and n / self.switch_count >= min_share
        )

    def add_companions(self, sources: Iterable[str]) -> None:
        """One measurement, and what else moved during it."""
        self.companion_checks += 1
        for source in sources:
            self.companions[source] = self.companions.get(source, 0) + 1
        if self.companion_checks >= COMPANION_WINDOW:
            self.companion_checks //= 2
            self.companions = {k: n // 2 for k, n in self.companions.items() if n > 1}

    def is_companion(self, source: str) -> bool:
        """True if it moves with this device nearly always, so it belongs to it.

        E.g. the relay behind a light, or the metered plug a lamp is on.
        Treating those as disturbance would discard every measurement.
        """
        n = self.companions.get(source, 0)
        return n >= COMPANION_MIN_EVENTS and n / self.companion_checks >= COMPANION_SHARE

    # ------------------------------------------------------------------
    # Change detection
    # ------------------------------------------------------------------

    def _expected(self, level: Optional[float], min_samples: int) -> Optional[float]:
        """Learned value a new measurement can be compared with, if reliable.

        Dimmable lights are only compared with measurements of the same
        brightness range. Values from before 0.3.0 have no brightness: they
        mix all levels, so they are never used to judge a dimmable light.
        """
        if level is not None:
            values = self.level_deltas.get(str(bucket_of(level)), [])
            if len(values) < 2 * min_samples:
                return None
            return self.trimmed_mean(values)
        if self.sample_count < 2 * min_samples:
            return None
        return self.estimated_power(min_samples)

    def observe(
        self,
        delta_w: float,
        event_type: str,
        ts: datetime,
        level: Optional[float] = None,
        min_samples: int = 3,
    ) -> Optional[tuple[float, float]]:
        """Add a clean measurement, watching for a changed device.

        A measurement far from the learned value is held back. If
        CHANGE_CONFIRM of them in a row agree with each other, the device has
        changed: the old values are dropped and the held ones become the new
        start. Returns (old power, new power) then, else None.
        """
        value = abs(delta_w)
        expected = self._expected(level, min_samples)
        if expected is None or abs(value - expected) <= max(CHANGE_SHARE * expected, CHANGE_MIN_W):
            self.pending_changes.clear()  # a normal one: earlier outliers were noise
            self.add_measurement(value, event_type, ts, level)
            return None

        self.pending_changes.append([round(value, 2), event_type, level])
        if len(self.pending_changes) < CHANGE_CONFIRM:
            return None
        recent = self.pending_changes[-CHANGE_CONFIRM:]
        values = [v for v, _, _ in recent]
        same_side = all(v > expected for v in values) or all(v < expected for v in values)
        if not same_side or max(values) > CHANGE_SPREAD * min(values):
            del self.pending_changes[0]  # not consistent (yet): keep watching
            return None

        held = list(recent)
        self.reset()
        for v, kind, lvl in held:
            self.add_measurement(v, kind, ts, lvl)
        return round(expected, 1), round(statistics.median(values), 1)

    # ------------------------------------------------------------------
    # Reference (own power sensor of the device)
    # ------------------------------------------------------------------

    def add_reference(self, learned_w: float, reference_w: float) -> None:
        self.reference_pairs.append([round(abs(learned_w), 2), round(abs(reference_w), 2)])
        self.trim()

    def reference_power(self) -> Optional[float]:
        mean = self.trimmed_mean([r for _, r in self.reference_pairs])
        return None if mean is None else round(mean, 1)

    def reference_ratio(self) -> Optional[float]:
        """Learned / reference over the same measurements (1.0 = exact)."""
        if not self.reference_pairs:
            return None
        learned = self.trimmed_mean([m for m, _ in self.reference_pairs])
        reference = self.trimmed_mean([r for _, r in self.reference_pairs])
        if not learned or not reference:
            return None
        return learned / reference

    def accuracy(self) -> Optional[float]:
        """0.0 – 1.0: how close the learned value comes to the reference."""
        ratio = self.reference_ratio()
        return None if ratio is None else round(max(0.0, 1.0 - abs(ratio - 1.0)), 3)

    def add_dirty(self) -> None:
        self.dirty_count += 1

    # ------------------------------------------------------------------
    # Phase detection
    # ------------------------------------------------------------------

    def add_point_votes(self, seen: Iterable[str], available: Iterable[str]) -> None:
        """One clean measurement: the points it showed up on, of those readable."""
        self.point_samples += 1
        for point in available:
            self.point_checked[point] = self.point_checked.get(point, 0) + 1
        for point in seen:
            self.point_votes[point] = self.point_votes.get(point, 0) + 1

    def merge_points(self, other: "DeviceStats") -> None:
        for point, n in other.point_votes.items():
            self.point_votes[point] = self.point_votes.get(point, 0) + n
        for point, n in other.point_checked.items():
            self.point_checked[point] = self.point_checked.get(point, 0) + n
        self.point_samples += other.point_samples

    def point_shares(self, min_checked: int = 1) -> dict[str, float]:
        """Share of the measurements each point saw (0.0 – 1.0)."""
        return {
            p: min(self.point_votes.get(p, 0) / n, 1.0)
            for p, n in self.point_checked.items()
            if n >= min_checked
        }

    def location(
        self, topo: "Topology", min_votes: int = 2, min_share: float = 0.6
    ) -> Optional[frozenset[str]]:
        """Measuring point(s) the device is read from, once the votes agree.

        The deepest of the points that saw it most of the time: a sub-meter
        rather than the phase it hangs off; all phases of a multi-phase load.
        """
        if len(topo.points) == 1:
            return frozenset(topo.points)
        if self.point_samples < min_votes:
            return None
        seen = [
            p for p, share in self.point_shares(min_votes).items()
            if p in topo.points and share >= min_share
        ]
        return topo.deepest(seen) if seen else None

    # ------------------------------------------------------------------
    # Usage accounting
    # ------------------------------------------------------------------

    def add_usage(self, seconds: float, power_w: Optional[float]) -> None:
        """Add on-time; energy at the learned power, nothing while none is known.

        Never credited afterwards: a counter that jumps would put the whole
        amount into one hour of the Energy Dashboard.
        """
        if seconds <= 0:
            return
        self.on_seconds += seconds
        if power_w is not None:
            self.energy_wh += power_w * seconds / 3600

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

        Uses the measurements of the level's brightness range, see interpolate().
        """
        base = self.estimated_power(min_samples)
        if level is None or base is None:
            return base
        known = self._level_estimates()
        return base if not known else interpolate(known, level)

    def power_by_brightness(self, min_samples: int = 3) -> dict[str, Optional[float]]:
        """Power per brightness range for the sensor attributes; {} if not dimmable."""
        if not self.level_deltas:
            return {}
        return {
            bucket_label(b): self.power_at(_bucket_centre(b), min_samples)
            for b in range(BRIGHTNESS_BUCKETS)
        }

    def confidence(self, min_samples: int = 3, now: Optional[datetime] = None) -> float:
        """0.0 – 1.0: number of measurements, their spread and their age.

        Dimmable lights are judged per brightness range: different levels
        are supposed to differ.
        """
        n = self.sample_count
        if n == 0:
            return 0.0
        count_conf = min(n / (min_samples * 3), 1.0)
        groups = [v for v in self.level_deltas.values() if len(v) >= 2]
        if groups:
            weight = sum(len(v) for v in groups)
            spread = sum(spread_confidence(v) * len(v) for v in groups) / weight
        else:
            spread = spread_confidence(self.on_deltas + self.off_deltas)
        value = (0.4 * count_conf + 0.6 * spread) * age_factor(self.last_clean_ts, now)
        return round(value, 3)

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
            "point_votes": self.point_votes,
            "point_checked": self.point_checked,
            "point_samples": self.point_samples,
            "on_seconds": round(self.on_seconds, 1),
            "energy_wh": round(self.energy_wh, 4),
            "level_deltas": self.level_deltas,
            "pending_changes": self.pending_changes,
            "reference_pairs": self.reference_pairs,
            "switch_count": self.switch_count,
            "partners": self.partners,
            "group_count": self.group_count,
            "calibrated_ts": self.calibrated_ts,
            "companions": self.companions,
            "companion_checks": self.companion_checks,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DeviceStats":
        obj = cls(entity_id=data["entity_id"])
        obj.on_deltas = [float(v) for v in data.get("on_deltas", [])]
        obj.off_deltas = [float(v) for v in data.get("off_deltas", [])]
        obj.dirty_count = int(data.get("dirty_count", 0))
        obj.last_clean_ts = data.get("last_clean_ts")
        obj.max_samples = int(data.get("max_samples", 30))
        if "point_votes" in data:
            obj.point_votes = {str(k): int(v) for k, v in (data["point_votes"] or {}).items()}
            obj.point_checked = {str(k): int(v) for k, v in (data.get("point_checked") or {}).items()}
            obj.point_samples = int(data.get("point_samples", 0))
        else:  # before 0.7.0: one vote per measurement for the strongest phase
            obj.point_votes = {str(k): int(v) for k, v in (data.get("phase_votes") or {}).items()}
            obj.point_samples = sum(obj.point_votes.values())
            obj.point_checked = dict.fromkeys(obj.point_votes, obj.point_samples)
        obj.on_seconds = float(data.get("on_seconds", 0.0))
        obj.energy_wh = float(data.get("energy_wh", 0.0))
        obj.level_deltas = {
            str(k): [float(v) for v in values]
            for k, values in (data.get("level_deltas") or {}).items()
        }
        obj.pending_changes = [list(p) for p in data.get("pending_changes") or []]
        obj.reference_pairs = [
            [float(m), float(r)] for m, r in data.get("reference_pairs") or []
        ]
        obj.switch_count = int(data.get("switch_count", 0))
        obj.partners = {str(k): int(v) for k, v in (data.get("partners") or {}).items()}
        obj.group_count = int(data.get("group_count", 0))
        obj.calibrated_ts = data.get("calibrated_ts")
        obj.companions = {str(k): int(v) for k, v in (data.get("companions") or {}).items()}
        obj.companion_checks = int(data.get("companion_checks", 0))
        return obj
