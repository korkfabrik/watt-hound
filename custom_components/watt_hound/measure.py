"""
Measuring one moment: a single switch event or several together.

Used by live measuring and by learning from history alike, so both follow the
same rules.

Switch events of several devices that happen within SYNC_GAP seconds of each
other (a sync automation, a scene, a Zigbee binding, two people at once), or
that belong to one automation run, form a cluster. The power is read before
the first and `measure_delay` after the last event of the cluster.

The change of the meter is then split into equations "sum of the members'
power = change". With one power sensor per phase and members on known,
different phases, each phase gives its own equation, so members on different
phases are measured on their own. An equation with a single member is an
ordinary clean measurement; one with several members is kept as a group
measurement and solved later (see groups.py).

A cluster is dirty if another device switched or dimmed within `clean_window`
of it on a measuring point the cluster is read from.

Measuring points: the mains sensors (one per phase) and optional sub-meters
hanging off them. A single device's measurement records every point that saw
the change (SEE_SHARE of the house change or more); from those votes each
device learns the deepest point(s) it shows up on (see DeviceStats.location):
a sub-meter rather than its phase, all phases of a multi-phase load.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .const import MIN_VALID_DELTA, SEE_SHARE

Location = frozenset[str]


@dataclass(eq=False)
class SwitchEvent:
    """One on/off/dim event of a tracked device."""

    ts: datetime
    entity_id: str
    kind: str  # "on", "off" or "dim"
    level: float | None = None  # brightness the measurement belongs to
    context_id: str | None = None
    parent_id: str | None = None

    @property
    def sign(self) -> int:
        """+1 if the device draws more after the event, -1 if less."""
        return -1 if self.kind == "off" else 1


class Topology:
    """Measuring points: the mains sensors (one per phase) and sub-meters.

    `parents` maps a sub-meter to the points it hangs off; a sub-meter without
    an entry hangs off all mains sensors.
    """

    def __init__(
        self, mains: list[str], subs: Iterable[str] = (), parents: dict[str, list[str]] | None = None
    ) -> None:
        self.mains = list(mains)
        self.subs = [s for s in subs if s not in self.mains]
        self.points = self.mains + self.subs
        self._parents = {
            sub: [p for p in (parents or {}).get(sub) or self.mains if p in self.points and p != sub]
            for sub in self.subs
        }
        self._ancestors = {p: self._walk(p) for p in self.points}

    def _walk(self, point: str) -> frozenset[str]:
        seen: set[str] = set()
        todo = list(self._parents.get(point, []))
        while todo:
            p = todo.pop()
            if p not in seen:
                seen.add(p)
                todo.extend(self._parents.get(p, []))
        seen.discard(point)
        return frozenset(seen)

    def parents(self, point: str) -> list[str]:
        return list(self._parents.get(point, []))

    def ancestors(self, point: str) -> frozenset[str]:
        return self._ancestors.get(point, frozenset())

    def single_chain(self, point: str) -> bool:
        """True if every point on the way up has exactly one parent.

        Only then is a point's change fully contained in each point above it,
        not spread over several phases.
        """
        return all(len(self._parents.get(p, [])) <= 1 for p in {point} | self.ancestors(point))

    def under(self, point: str, upper: str) -> bool:
        """True if `point` is `upper` or hangs (directly or not) off it."""
        return point == upper or upper in self.ancestors(point)

    def related(self, a: str, b: str) -> bool:
        return self.under(a, b) or self.under(b, a)

    def disturbs(self, mine: Location | None, other: Location | None) -> bool:
        """True if a change at `other` shows up where `mine` is read."""
        if mine is None or other is None:
            return True
        return any(self.related(a, b) for a in mine for b in other)

    def deepest(self, points: Iterable[str]) -> Location:
        """The given points without those that have another one below them."""
        pts = set(points)
        return frozenset(p for p in pts if not any(p in self.ancestors(q) for q in pts))

    def total(self, raw: dict[str, float]) -> float:
        """Change of the whole house: the sum of the mains sensors."""
        return sum(raw[p] for p in self.mains)

    def seen(self, raw: dict[str, float], sign: int) -> Location:
        """Points that saw a single device's change (at least SEE_SHARE of it)."""
        threshold = max(MIN_VALID_DELTA, SEE_SHARE * sign * self.total(raw))
        points = frozenset(p for p in self.points if p in raw and sign * raw[p] >= threshold)
        if not points & set(self.mains):  # the house meter must see it too
            return frozenset([max(self.mains, key=lambda p: sign * raw[p])])
        return points


def joins(cluster: list[SwitchEvent], event: SwitchEvent, sync_gap: float, link_window: float) -> bool:
    """True if `event` belongs to the same moment as `cluster`."""
    gap = (event.ts - cluster[-1].ts).total_seconds()
    if gap <= sync_gap:
        return True
    if gap > link_window or event.context_id is None:
        return False
    # One automation run or scene: same context, or triggered by a member
    ids = {e.context_id for e in cluster} | {e.parent_id for e in cluster}
    ids.discard(None)
    return event.context_id in ids or event.parent_id in ids


def clusters(events: list[SwitchEvent], sync_gap: float) -> list[list[SwitchEvent]]:
    """On/off events grouped into moments (history: no context available)."""
    result: list[list[SwitchEvent]] = []
    for event in events:
        if event.kind == "dim":
            continue
        if result and all(e.entity_id == event.entity_id for e in result[-1]) and joins(
            result[-1], event, sync_gap, 0
        ):
            result[-1] = [event]  # switched again before measured: the newer one counts
        elif result and joins(result[-1], event, sync_gap, 0):
            result[-1].append(event)
        else:
            result.append([event])
    return result


@dataclass
class Equation:
    """sum(member.sign × power of member) = value (raw change of the meter)."""

    members: list[SwitchEvent]
    value: float


@dataclass
class ClusterResult:
    status: str  # "measured", "dirty" or "skipped"
    equations: list[Equation] = field(default_factory=list)
    seen: Location = frozenset()  # single device: points that saw the change
    available: Location = frozenset()  # points that had a value


def measure_cluster(
    cluster: list[SwitchEvent],
    raw: dict[str, float] | None,
    nearby: Iterable[SwitchEvent],
    window: float,
    delay: float,
    topo: Topology,
    location_of: Callable[[str], Location | None],
) -> ClusterResult:
    """Decide clean/dirty and split the meter change into equations.

    raw: change per measuring point (after − before), None if the mains are
    unreadable; a sub-meter without a value is missing.
    nearby: other events around the cluster, which may disturb it.
    """
    ids = [e.entity_id for e in cluster]
    members = set(ids)
    if len(members) != len(ids):
        return ClusterResult("skipped")  # switched again before measured
    first, last = cluster[0].ts, cluster[-1].ts
    locs = {e: location_of(e) for e in members}
    union = None if any(v is None for v in locs.values()) else frozenset().union(*locs.values())

    for other in nearby:
        if any(other is m for m in cluster):
            continue
        if other.entity_id in members:
            if first < other.ts <= last + timedelta(seconds=delay):
                return ClusterResult("skipped")  # switched again before measured
            continue
        if not first - timedelta(seconds=window) <= other.ts <= last + timedelta(seconds=window):
            continue
        if topo.disturbs(union, location_of(other.entity_id)):
            return ClusterResult("dirty")

    if raw is None:
        return ClusterResult("skipped")

    if len(cluster) == 1:
        event = cluster[0]
        seen = topo.seen(raw, event.sign)
        loc = locs[event.entity_id] or topo.deepest(seen)
        if any(p not in raw for p in loc):
            return ClusterResult("skipped")  # its sub-meter has no value
        return ClusterResult(
            "measured", [Equation(cluster, sum(raw[p] for p in loc))], seen, frozenset(raw)
        )

    points = {next(iter(loc)) for loc in locs.values() if len(loc) == 1} if union else set()
    if (
        union is not None
        and all(len(loc) == 1 for loc in locs.values())
        and all(topo.single_chain(q) for q in points if topo.ancestors(q) & union)
    ):
        # Every member on one known point: one equation per point (a point
        # without a value, e.g. a sub-meter that is down, is left out)
        equations = []
        for point in sorted(union & raw.keys()):
            under = [e for e in cluster if topo.under(next(iter(locs[e.entity_id])), point)]
            equations.append(Equation(under, raw[point]))
        return ClusterResult("measured", equations)
    return ClusterResult("measured", [Equation(list(cluster), topo.total(raw))])
