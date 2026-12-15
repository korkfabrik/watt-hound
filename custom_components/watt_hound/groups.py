"""
Group measurements of devices that switch together, and how they are split.

Every group measurement is an equation: the sum of the members' power (with
sign: on +, off −) equals the change of the meter. Equations of the same
members are collected (rolling window), and their trimmed mean is used.

Solving: members that were measured alone often enough are known; their power
is moved to the right-hand side. The rest is solved by least squares over all
equations:

  - solved:    the value follows from the equations (e.g. hallway + wardrobe
               measured together, hallway also alone → wardrobe = difference)
  - estimated: the members were never seen apart, only their sum is known; it
               is shared out evenly (minimum-norm solution). Low confidence.

No numpy: HA does not guarantee it, and the systems are tiny.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .const import (
    ESTIMATED_CONFIDENCE,
    SOLVED_CONFIDENCE,
    SOURCE_ESTIMATED,
    SOURCE_SOLVED,
)
from .statistics import DeviceStats, spread_confidence

# One term of an equation: (entity_id, sign, brightness range or None)
Term = tuple[str, int, "int | None"]
Var = tuple[str, "int | None"]

_EPS = 1e-9
_trimmed_mean = DeviceStats(entity_id="").trimmed_mean


def _key(terms: list[Term]) -> str:
    return "|".join(f"{e}:{s:+d}:{'' if b is None else b}" for e, s, b in terms)


def normalise(terms: list[Term], value: float) -> tuple[list[Term], float]:
    """Sort the terms; flip signs so the first is +. On and off then match."""
    terms = sorted(terms, key=lambda t: (t[0], t[2] is None, t[2] or 0))
    if terms and terms[0][1] < 0:
        return [(e, -s, b) for e, s, b in terms], -value
    return terms, value


class GroupStore:
    """Group measurements, keyed by their members."""

    def __init__(self, max_samples: int = 30) -> None:
        self.max_samples = max_samples
        self.equations: dict[str, dict] = {}

    def add(self, terms: list[Term], value: float) -> None:
        terms, value = normalise(terms, value)
        eq = self.equations.setdefault(
            _key(terms), {"terms": [list(t) for t in terms], "values": []}
        )
        eq["values"].append(round(value, 2))
        del eq["values"][: -max(int(self.max_samples), 1)]

    def prepend(self, other: GroupStore) -> None:
        """Older measurements (from history) go first in the rolling window."""
        for key, eq in other.equations.items():
            mine = self.equations.setdefault(key, {"terms": eq["terms"], "values": []})
            mine["values"][:0] = eq["values"]
            del mine["values"][: -max(int(self.max_samples), 1)]

    def drop(self, entity_id: str) -> None:
        """Forget every group measurement a device took part in."""
        self.equations = {
            k: eq for k, eq in self.equations.items()
            if all(t[0] != entity_id for t in eq["terms"])
        }

    def members(self, entity_id: str) -> int:
        """Number of group measurements of a device."""
        return sum(
            len(eq["values"]) for eq in self.equations.values()
            if any(t[0] == entity_id for t in eq["terms"])
        )

    def to_list(self) -> list[dict]:
        return list(self.equations.values())

    @classmethod
    def from_list(cls, data: list[dict] | None, max_samples: int) -> GroupStore:
        store = cls(max_samples)
        for item in data or []:
            terms = [(str(e), int(s), None if b is None else int(b)) for e, s, b in item["terms"]]
            for value in item.get("values") or []:
                store.add(terms, float(value))
        return store


@dataclass
class Solved:
    value: float
    source: str  # SOURCE_SOLVED or SOURCE_ESTIMATED
    samples: int  # group measurements behind it
    confidence: float


def solve(
    store: GroupStore,
    known: Callable[[str, "int | None"], "float | None"],
    min_samples: int,
) -> dict[str, dict["int | None", Solved]]:
    """Power of the members that are not known from their own measurements.

    known(entity_id, brightness range) gives the power of a measured member,
    None if it has to be solved. Values need at least min_samples group
    measurements behind them.
    """
    rows: list[tuple[dict[Var, float], float, int, float]] = []
    for eq in store.equations.values():
        values = eq["values"]
        mean = _trimmed_mean(values)
        if mean is None:
            continue
        rhs = mean
        coeffs: dict[Var, float] = {}
        for e, s, b in eq["terms"]:
            k = known(e, b)
            if k is not None:
                rhs -= s * k
            else:
                coeffs[(e, b)] = coeffs.get((e, b), 0.0) + s
        coeffs = {v: c for v, c in coeffs.items() if c}
        if coeffs:
            spread = spread_confidence(values) if min(values) > 0 else 0.5
            rows.append((coeffs, rhs, len(values), spread))
    if not rows:
        return {}

    variables = sorted({v for coeffs, *_ in rows for v in coeffs}, key=lambda v: (v[0], v[1] is None, v[1] or 0))
    index = {v: i for i, v in enumerate(variables)}
    n = len(variables)
    matrix = [[coeffs.get(v, 0.0) for v in variables] for coeffs, *_ in rows]
    rhs = [r for _, r, _, _ in rows]
    weights = [float(count) for _, _, count, _ in rows]
    x = _least_squares(matrix, rhs, weights)
    rank = _rank(matrix)

    result: dict[str, dict[int | None, Solved]] = {}
    for var in variables:
        i = index[var]
        support = [(count, spread) for coeffs, _, count, spread in rows if var in coeffs]
        samples = sum(c for c, _ in support)
        if samples < min_samples:
            continue
        unit = [0.0] * n
        unit[i] = 1.0
        identified = _rank(matrix + [unit]) == rank
        count_conf = min(samples / (min_samples * 3), 1.0)
        spread = sum(c * s for c, s in support) / samples
        conf = 0.4 * count_conf + 0.6 * spread
        if identified:
            source, conf = SOURCE_SOLVED, conf * SOLVED_CONFIDENCE
        else:
            source, conf = SOURCE_ESTIMATED, min(conf, ESTIMATED_CONFIDENCE)
        result.setdefault(var[0], {})[var[1]] = Solved(
            round(max(x[i], 0.0), 1), source, samples, round(conf, 3)
        )
    return result


# ----------------------------------------------------------------------
# Small dense linear algebra
# ----------------------------------------------------------------------


def _least_squares(a: list[list[float]], b: list[float], w: list[float]) -> list[float]:
    """Weighted least squares; the minimum-norm solution where undetermined.

    Normal equations with a tiny ridge term: for parts the equations do not
    determine, this tends to the minimum-norm solution (even split).
    """
    n = len(a[0])
    ata = [[sum(w[k] * a[k][i] * a[k][j] for k in range(len(a))) for j in range(n)] for i in range(n)]
    atb = [sum(w[k] * a[k][i] * b[k] for k in range(len(a))) for i in range(n)]
    scale = max((ata[i][i] for i in range(n)), default=1.0) or 1.0
    ridge = 1e-7 * scale
    for i in range(n):
        ata[i][i] += ridge
    return _solve(ata, atb)


def _solve(m: list[list[float]], v: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (m is regular here)."""
    n = len(v)
    aug = [row[:] + [v[i]] for i, row in enumerate(m)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < _EPS:
            continue
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for r in range(n):
            if r != col and aug[r][col]:
                f = aug[r][col] / aug[col][col]
                aug[r] = [x - f * y for x, y in zip(aug[r], aug[col])]
    return [aug[i][n] / aug[i][i] if abs(aug[i][i]) >= _EPS else 0.0 for i in range(n)]


def _rank(rows: list[list[float]]) -> int:
    m = [r[:] for r in rows]
    rank = 0
    cols = len(m[0]) if m else 0
    for col in range(cols):
        pivot = max(range(rank, len(m)), key=lambda r: abs(m[r][col]), default=None)
        if pivot is None or abs(m[pivot][col]) < 1e-6:
            continue
        m[rank], m[pivot] = m[pivot], m[rank]
        for r in range(len(m)):
            if r != rank and m[r][col]:
                f = m[r][col] / m[rank][col]
                m[r] = [x - f * y for x, y in zip(m[r], m[rank])]
        rank += 1
    return rank
