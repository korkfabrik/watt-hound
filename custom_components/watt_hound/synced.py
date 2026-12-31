"""
Groups of devices that switch together, found by WattHound itself.

Two devices form a pair if each of them switches together with the other at
least SYNC_SHARE of the time; the pair stays until that falls below
SYNC_LEAVE_SHARE. Connected pairs form a group. A device that is also switched
alone a lot is no member: it is measured alone then, and the others follow
from the sum (see groups.py).

A group keeps its number when its members change, so its entities stay the
same: the new group with the most members in common takes it over. A group that
fell apart is kept as retired until the next start, so it gets its number back
if it returns.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .const import SYNC_LEAVE_SHARE, SYNC_SHARE

Pair = tuple[str, str]


class SyncGroups:
    """The groups of one config entry."""

    def __init__(self) -> None:
        self.groups: dict[int, list[str]] = {}
        self.retired: dict[int, list[str]] = {}
        self._pairs: set[Pair] = set()
        self._next = 1

    def group_of(self, entity_id: str) -> int | None:
        return next((n for n, members in self.groups.items() if entity_id in members), None)

    def update(self, pairs: Iterable[Pair], share: Callable[[str, str], float]) -> bool:
        """Work out the groups again; True if one changed.

        pairs: devices that ever switched together. share(a, b): how often b
        switched when a did (0 – 1).
        """
        self._pairs = {
            pair for pair in {(min(p), max(p)) for p in pairs}
            if min(share(*pair), share(*reversed(pair)))
            >= (SYNC_LEAVE_SHARE if pair in self._pairs else SYNC_SHARE)
        }
        found = _connected(self._pairs)
        before = {**self.retired, **self.groups}
        # Most members in common first; the lower number wins a tie
        matches = sorted(
            (
                (-len(set(members) & set(old)), number, i)
                for number, old in before.items()
                for i, members in enumerate(found)
                if set(members) & set(old)
            ),
        )
        numbers: dict[int, int] = {}  # index in found → number
        for _, number, i in matches:
            if i not in numbers and number not in numbers.values():
                numbers[i] = number
        for i in range(len(found)):
            if i not in numbers:
                numbers[i] = self._next
                self._next += 1
        groups = {numbers[i]: members for i, members in enumerate(found)}
        changed = groups != self.groups
        self.groups = dict(sorted(groups.items()))
        self.retired = {n: m for n, m in before.items() if n not in groups}
        return changed

    def to_dict(self) -> dict:
        return {
            "groups": [{"number": n, "members": m} for n, m in self.groups.items()],
            "pairs": sorted(list(p) for p in self._pairs),
            "next": self._next,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> SyncGroups:
        obj = cls()
        for item in (data or {}).get("groups") or []:
            obj.groups[int(item["number"])] = [str(e) for e in item["members"]]
        obj._pairs = {(str(a), str(b)) for a, b in (data or {}).get("pairs") or []}
        obj._next = max([int((data or {}).get("next", 1)), *(n + 1 for n in obj.groups)])
        return obj


def _connected(pairs: Iterable[Pair]) -> list[list[str]]:
    """Members of each group, sorted: devices linked by pairs, also in a chain."""
    result: list[set[str]] = []
    for pair in pairs:
        joined = set(pair)
        rest = []
        for members in result:
            if members & joined:
                joined |= members
            else:
                rest.append(members)
        result = [*rest, joined]
    return sorted(sorted(members) for members in result)
