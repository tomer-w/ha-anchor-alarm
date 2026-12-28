"""Weighted circle fit for a swinging boat's track, with its acceptance gates (pure).

Kasa's algebraic fit gives the start; up to a few Gauss-Newton steps refine it on the geometric
residual ``|p - c| - R``. All inputs are local east/north metres (see ``track.to_local``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import itertools
import math

from . import const as c

GATE_OBSERVATION = "observation"
GATE_ARC_SPAN = "arc_span"
GATE_RMS = "rms"
GATE_SAGITTA = "sagitta"
GATE_RADIUS = "radius"
GATE_SHORT_LOCK = "short_lock"
GATE_STABILITY = "stability"
GATE_ORDER = (
    GATE_OBSERVATION,
    GATE_ARC_SPAN,
    GATE_RMS,
    GATE_SAGITTA,
    GATE_RADIUS,
    GATE_SHORT_LOCK,
    GATE_STABILITY,
)

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"

_SINGULAR_REL = 1e-10


@dataclass(frozen=True, slots=True)
class CircleFit:
    """A fitted circle: centre and radius in metres, quality metrics."""

    cx: float
    cy: float
    r: float
    rms: float
    arc_span: float
    sagitta: float
    n: int
    iterations: int


@dataclass(frozen=True, slots=True)
class Gate:
    """One acceptance gate: measured value, limit, verdict and normalised margin (≤ 1)."""

    name: str
    value: float
    limit: float
    passed: bool
    margin: float


def _solve3(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve a 3x3 system by Gaussian elimination with partial pivoting; None if singular."""
    m = [[*row, rhs] for row, rhs in zip(a, b, strict=True)]
    scale = max(abs(v) for row in a for v in row)
    if not math.isfinite(scale) or scale == 0:
        return None
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) <= _SINGULAR_REL * scale:
            return None
        m[col], m[piv] = m[piv], m[col]
        p = m[col][col]
        for r in range(col + 1, 3):
            f = m[r][col] / p
            if f:
                for k in range(col, 4):
                    m[r][k] -= f * m[col][k]
    x = [0.0, 0.0, 0.0]
    for r in (2, 1, 0):
        x[r] = (m[r][3] - sum(m[r][k] * x[k] for k in range(r + 1, 3))) / m[r][r]
    return x


def _kasa(xs: Sequence[float], ys: Sequence[float], ws: Sequence[float]) -> tuple[float, float, float] | None:
    sw = sum(ws)
    mx = sum(w * x for w, x in zip(ws, xs, strict=True)) / sw
    my = sum(w * y for w, y in zip(ws, ys, strict=True)) / sw
    suu = suv = svv = su = sv = 0.0
    suz = svz = sz = 0.0
    for x, y, w in zip(xs, ys, ws, strict=True):
        u = x - mx
        v = y - my
        z = u * u + v * v
        wu = w * u
        wv = w * v
        suu += wu * u
        suv += wu * v
        svv += wv * v
        su += wu
        sv += wv
        suz += wu * z
        svz += wv * z
        sz += w * z
    sol = _solve3([[suu, suv, su], [suv, svv, sv], [su, sv, sw]], [-suz, -svz, -sz])
    if sol is None:
        return None
    d, e, f = sol
    r2 = (d * d + e * e) / 4 - f
    if not r2 > 0:
        return None
    return mx - d / 2, my - e / 2, math.sqrt(r2)


def arc_span(xs: Sequence[float], ys: Sequence[float], cx: float, cy: float) -> float:
    """Degrees of arc covered: 360 minus the largest gap between point angles about the centre."""
    angles = sorted(math.degrees(math.atan2(y - cy, x - cx)) % 360.0 for x, y in zip(xs, ys, strict=True))
    if len(angles) < 2:
        return 0.0
    gap = max(b - a for a, b in itertools.pairwise(angles))
    gap = max(gap, angles[0] + 360.0 - angles[-1])
    return 360.0 - gap


def sagitta(radius: float, span_deg: float) -> float:
    """Depth of the arc: ``R * (1 - cos(span / 2))``, or ``R`` once the span reaches 180°."""
    if span_deg >= 180.0:
        return radius
    return radius * (1.0 - math.cos(math.radians(span_deg) / 2.0))


def fit_circle(
    points: Sequence[tuple[float, float]],
    weights: Sequence[float] | None = None,
    max_iterations: int = c.FIT_MAX_ITERATIONS,
) -> CircleFit | None:
    """Weighted Kasa fit refined by Gauss-Newton; None when degenerate.

    Degenerate means fewer than 3 points with positive weight, collinear points, or a
    singular normal matrix during refinement.
    """
    if weights is None:
        weights = [1.0] * len(points)
    data = [(x, y, w) for (x, y), w in zip(points, weights, strict=True) if w > 0]
    if len(data) < 3:
        return None
    xs = [d[0] for d in data]
    ys = [d[1] for d in data]
    ws = [d[2] for d in data]
    start = _kasa(xs, ys, ws)
    if start is None:
        return None
    cx, cy, r = start
    iterations = 0
    for _ in range(max_iterations):
        a00 = a01 = a02 = a11 = a12 = a22 = 0.0
        g0 = g1 = g2 = 0.0
        for x, y, w in data:
            dx = x - cx
            dy = y - cy
            dist = math.hypot(dx, dy)
            if dist == 0:
                continue
            j0 = -dx / dist
            j1 = -dy / dist
            res = dist - r
            wj0 = w * j0
            wj1 = w * j1
            a00 += wj0 * j0
            a01 += wj0 * j1
            a02 -= wj0
            a11 += wj1 * j1
            a12 -= wj1
            a22 += w
            g0 += wj0 * res
            g1 += wj1 * res
            g2 -= w * res
        step = _solve3([[a00, a01, a02], [a01, a11, a12], [a02, a12, a22]], [-g0, -g1, -g2])
        if step is None:
            return None
        cx += step[0]
        cy += step[1]
        r += step[2]
        iterations += 1
        if math.sqrt(step[0] ** 2 + step[1] ** 2 + step[2] ** 2) < c.FIT_STEP_STOP_M:
            break
    if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(r)) or r <= 0:
        return None
    sw = sum(ws)
    sq = sum(w * (math.hypot(x - cx, y - cy) - r) ** 2 for x, y, w in data)
    rms = math.sqrt(sq / sw)
    span = arc_span(xs, ys, cx, cy)
    return CircleFit(cx, cy, r, rms, span, sagitta(r, span), len(data), iterations)


def sub_fit_centres(
    samples: Sequence[tuple[float, float, float, float]],
    end_ts: float,
    offsets: Sequence[float] = c.FIT_SUB_FIT_OFFSETS_S,
) -> list[tuple[float, float] | None]:
    """Centres of fits over ``samples`` ``(ts, x, y, weight)`` ending ``offset`` seconds before ``end_ts``.

    Each sub-fit uses every sample up to its end; a degenerate sub-fit gives None.
    """
    centres: list[tuple[float, float] | None] = []
    for offset in offsets:
        cut = end_ts - offset
        part = [s for s in samples if s[0] <= cut]
        fit = fit_circle([(s[1], s[2]) for s in part], [s[3] for s in part])
        centres.append(None if fit is None else (fit.cx, fit.cy))
    return centres


def centre_spread(centres: Sequence[tuple[float, float] | None]) -> float:
    """Largest distance between any two centres; infinite if any is missing or fewer than 2."""
    if len(centres) < 2 or any(p is None for p in centres):
        return math.inf
    pts = [p for p in centres if p is not None]
    return max(math.hypot(a[0] - b[0], a[1] - b[1]) for i, a in enumerate(pts) for b in pts[i + 1 :])


def short_lock_limit(bow_offset: float, rode: float | None) -> float:
    """Smallest plausible swing radius: bow offset plus a quarter of the rode, or a fixed 30 m."""
    if rode is None or rode <= 0:
        return c.FIT_SHORT_LOCK_UNKNOWN_RODE_M
    return max(0.0, bow_offset) + rode / 4.0


def _min_gate(name: str, value: float, limit: float) -> Gate:
    margin = (value - limit) / limit if limit > 0 else (math.inf if value >= limit else -math.inf)
    return Gate(name, value, limit, value >= limit, min(1.0, margin))


def _max_gate(name: str, value: float, limit: float) -> Gate:
    margin = (limit - value) / limit if limit > 0 else -math.inf
    return Gate(name, value, limit, value <= limit, min(1.0, margin))


def evaluate_gates(
    fit: CircleFit,
    *,
    observation_s: float,
    bow_offset: float = 0.0,
    rode: float | None = None,
    centre_spread_m: float | None = None,
) -> dict[str, Gate]:
    """Evaluate the acceptance gates; the stability gate needs ``centre_spread_m``."""
    gates = [
        _min_gate(GATE_OBSERVATION, observation_s, c.FIT_MIN_OBSERVATION_S),
        _min_gate(GATE_ARC_SPAN, fit.arc_span, c.FIT_MIN_ARC_DEG),
        _max_gate(GATE_RMS, fit.rms, c.FIT_MAX_RMS_M),
        _min_gate(GATE_SAGITTA, fit.sagitta, c.FIT_SAGITTA_RMS_FACTOR * fit.rms),
    ]
    low, high = c.FIT_MIN_RADIUS_M, c.FIT_MAX_RADIUS_M
    radius_margin = min((fit.r - low) / low, (high - fit.r) / high)
    gates.append(
        Gate(GATE_RADIUS, fit.r, high if fit.r > high else low, low <= fit.r <= high, min(1.0, radius_margin))
    )
    gates.append(_min_gate(GATE_SHORT_LOCK, fit.r, short_lock_limit(bow_offset, rode)))
    if centre_spread_m is not None:
        gates.append(_max_gate(GATE_STABILITY, centre_spread_m, c.FIT_STABILITY_M))
    return {g.name: g for g in gates}


def gates_pass(gates: Mapping[str, Gate]) -> bool:
    """True when every gate passes."""
    return all(g.passed for g in gates.values())


def first_failing(gates: Mapping[str, Gate]) -> Gate | None:
    """The first failing gate in display order."""
    for name in GATE_ORDER:
        gate = gates.get(name)
        if gate is not None and not gate.passed:
            return gate
    return None


def confidence(gates: Mapping[str, Gate]) -> tuple[float, str]:
    """Smallest normalised margin across the gates and its level (high, medium or low)."""
    if not gates:
        return -math.inf, CONFIDENCE_LOW
    score = min(g.margin for g in gates.values())
    if score >= c.CONFIDENCE_HIGH:
        return score, CONFIDENCE_HIGH
    if score >= c.CONFIDENCE_MEDIUM:
        return score, CONFIDENCE_MEDIUM
    return score, CONFIDENCE_LOW
