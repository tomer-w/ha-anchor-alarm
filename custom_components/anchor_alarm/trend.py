"""Slow trend warnings while anchored: DRAG? and DRIFT? (pure, no Home Assistant imports).

``DragTrend`` watches the distance from the anchor in the stored 10 s track for a steady rise
that stays inside the alarm circle. ``DriftMonitor`` fits a circle to the last hour of the
track once a minute and compares the swing centre with a fixed baseline. Both only warn.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from itertools import takewhile
import math
import statistics
from typing import Any, NamedTuple, Protocol

from . import const as c
from .fit import centre_spread, evaluate_gates, first_failing, fit_circle, gates_pass, sub_fit_centres
from .geometry import haversine, initial_bearing
from .track import FLAG_BREAK, FLAG_LOW_ACCURACY, frame_origin, to_geo, to_local


def ls_slope(ts: Sequence[float], values: Sequence[float]) -> float | None:
    """Least-squares slope of ``values`` against ``ts`` (units per second); None if undefined."""
    n = len(ts)
    if n < 2:
        return None
    mt = sum(ts) / n
    mv = sum(values) / n
    den = sum((t - mt) ** 2 for t in ts)
    if den <= 0:
        return None
    return sum((t - mt) * (v - mv) for t, v in zip(ts, values, strict=True)) / den


class _Bin(NamedTuple):
    ts: float
    distance: float
    brk: bool


class DragTrend:
    """DRAG?: the distance to the anchor rises steadily over the last 12 minutes.

    Fed one stored 10 s bin at a time. The window is evaluated only with enough bins and no
    break after its first bin; an unevaluable window keeps the current state. Raised when the
    least-squares slope, the rise between the edge medians and every third's own slope all
    point outwards; cleared once that has been false for 3 minutes.
    """

    def __init__(self) -> None:
        """Initialize."""
        self._bins: deque[_Bin] = deque()
        self.active = False
        self.slope: float | None = None
        self.rise: float | None = None
        self._false_since: float | None = None
        self._last_break: float | None = None
        self._ref = 0.0
        self._sums = [0.0, 0.0, 0.0, 0.0]  # t, d, t*t, t*d with t relative to _ref
        self._adds = 0

    def reset(self) -> None:
        """Forget the window (the anchor point moved or a new watch started)."""
        self._bins.clear()
        self.active = False
        self.slope = None
        self.rise = None
        self._false_since = None
        self._last_break = None
        self._sums = [0.0, 0.0, 0.0, 0.0]
        self._adds = 0

    def __len__(self) -> int:
        """Bins in the window."""
        return len(self._bins)

    def _accumulate(self, b: _Bin, sign: float) -> None:
        t = b.ts - self._ref
        s = self._sums
        s[0] += sign * t
        s[1] += sign * b.distance
        s[2] += sign * t * t
        s[3] += sign * t * b.distance

    def _resum(self) -> None:
        """Recompute the running sums from scratch (bounds rounding drift)."""
        self._ref = self._bins[0].ts if self._bins else 0.0
        self._sums = [0.0, 0.0, 0.0, 0.0]
        for b in self._bins:
            self._accumulate(b, 1.0)

    def add(self, ts: float, distance: float, brk: bool = False) -> bool:
        """Add one bin and re-evaluate; return whether the warning is active."""
        if self._bins and ts <= self._bins[-1].ts:
            return self.active
        if not math.isfinite(distance):
            return self.active
        new = _Bin(ts, distance, brk)
        if brk:
            self._last_break = ts
        self._bins.append(new)
        self._adds += 1
        if len(self._bins) == 1 or self._adds % 360 == 0:
            self._resum()
        else:
            self._accumulate(new, 1.0)
        while self._bins and self._bins[0].ts <= ts - c.DRAG_TREND_WINDOW_S:
            self._accumulate(self._bins.popleft(), -1.0)
        cond = self._condition()
        if cond is None:
            self._false_since = None
        elif cond:
            self.active = True
            self._false_since = None
        elif self.active:
            if self._false_since is None:
                self._false_since = ts
            if ts - self._false_since >= c.DRAG_TREND_CLEAR_S:
                self.active = False
                self._false_since = None
        return self.active

    def rebuild(self, bins: Iterable[tuple[float, float, bool]]) -> None:
        """Replay stored ``(ts, distance, break)`` bins, e.g. after a restart."""
        self.reset()
        for ts, distance, brk in bins:
            self.add(ts, distance, brk)

    def _condition(self) -> bool | None:
        """True/False for the drag condition, None when the window can't be evaluated."""
        bins = self._bins
        self.slope = self.rise = None
        n = len(bins)
        if n < c.DRAG_TREND_MIN_BINS:
            return None
        if self._last_break is not None and self._last_break > bins[0].ts:
            return None
        st, sd, stt, std = self._sums
        den = stt - st * st / n
        if den <= 0:
            return None
        self.slope = (std - st * sd / n) / den
        first, last = bins[0].ts, bins[-1].ts
        head = [b.distance for b in takewhile(lambda b: b.ts < first + c.DRAG_TREND_EDGE_S, bins)]
        tail = [b.distance for b in takewhile(lambda b: b.ts > last - c.DRAG_TREND_EDGE_S, reversed(bins))]
        self.rise = statistics.median(tail) - statistics.median(head)
        if self.slope < c.DRAG_TREND_MIN_SLOPE_MS or self.rise < c.DRAG_TREND_MIN_RISE_M:
            return False
        span = (last - first) / 3
        for k in range(3):
            lo, hi = first + k * span, first + (k + 1) * span
            part = [b for b in bins if lo <= b.ts <= hi]
            slope = ls_slope([b.ts for b in part], [b.distance for b in part])
            if slope is None or slope <= 0:
                return False
        return True

    @property
    def window_min(self) -> float:
        """Minutes covered by the bins in the window."""
        if len(self._bins) < 2:
            return 0.0
        return (self._bins[-1].ts - self._bins[0].ts) / 60.0


class TrackPointLike(Protocol):
    """What the drift monitor needs from a track point."""

    ts: float
    lat: float
    lon: float
    flags: str


def _weight(point: TrackPointLike) -> float:
    return c.TRACK_LOW_ACCURACY_WEIGHT if FLAG_LOW_ACCURACY in point.flags else 1.0


class DriftMonitor:
    """DRIFT?: the fitted swing centre has moved away from its fixed baseline.

    ``evaluate`` runs once a minute on the last hour of the track. The first accepted fit after
    a reset becomes the baseline, which is never moved automatically. Accepted fits at least
    10 m from the baseline count up; 15 in a row raise the warning. A rejected fit freezes the
    count for up to 5 evaluations, then resets it. The warning clears once accepted fits stay
    within 7 m for 3 minutes.
    """

    def __init__(self) -> None:
        """Initialize."""
        self.baseline: tuple[float, float] | None = None
        self.baseline_utc: str | None = None
        self.reset()

    def reset(self) -> None:
        """Forget the baseline and all evidence."""
        self.baseline = None
        self.baseline_utc = None
        self.centre: tuple[float, float] | None = None
        self.active = False
        self.counter = 0
        self.not_assessable_run = 0
        self.drift_m: float | None = None
        self.drift_bearing: float | None = None
        self.last_gate: str | None = None
        self._assessable = False
        self._clear_since: float | None = None

    def restore(self, lat: float | None, lon: float | None, utc: str | None) -> None:
        """Restore a persisted baseline (evidence starts afresh)."""
        self.reset()
        if lat is not None and lon is not None:
            self.baseline = (lat, lon)
            self.baseline_utc = utc

    @property
    def status(self) -> str:
        """``no_baseline``, ``ok``, ``not_assessable`` or ``warning``."""
        if self.active:
            return c.DRIFT_WARNING
        if self.baseline is None:
            return c.DRIFT_NO_BASELINE
        return c.DRIFT_OK if self._assessable else c.DRIFT_NOT_ASSESSABLE

    def fit_centre(
        self, points: Sequence[TrackPointLike], bow_offset: float = 0.0, rode: float | None = None
    ) -> tuple[tuple[float, float] | None, str | None]:
        """Accepted swing centre ``(lat, lon)`` of ``points``, or None and the first failing gate."""
        pts = [p for p in points if math.isfinite(p.lat) and math.isfinite(p.lon)]
        if len(pts) < 3:
            return None, "observation"
        lat0, lon0 = frame_origin(pts)
        samples = [(p.ts, *to_local(lat0, lon0, p.lat, p.lon), _weight(p)) for p in pts]
        fit = fit_circle([(s[1], s[2]) for s in samples], [s[3] for s in samples])
        if fit is None:
            return None, "degenerate"
        spread = centre_spread(sub_fit_centres(samples, pts[-1].ts))
        gates = evaluate_gates(
            fit,
            observation_s=pts[-1].ts - pts[0].ts,
            bow_offset=bow_offset,
            rode=rode,
            centre_spread_m=spread if math.isfinite(spread) else 1e9,
        )
        if not gates_pass(gates):
            failing = first_failing(gates)
            return None, failing.name if failing else None
        return to_geo(lat0, lon0, fit.cx, fit.cy), None

    def evaluate(
        self,
        ts: float,
        utc: str,
        points: Sequence[TrackPointLike],
        bow_offset: float = 0.0,
        rode: float | None = None,
    ) -> bool:
        """One evaluation over ``points`` (the last hour); return True when a baseline was set."""
        window = [p for p in points if p.ts > ts - c.DRIFT_WINDOW_S]
        centre, gate = self.fit_centre(window, bow_offset, rode)
        self.last_gate = gate
        if centre is None:
            self._assessable = False
            self._clear_since = None
            self.not_assessable_run += 1
            if self.not_assessable_run > c.DRIFT_FREEZE_MAX:
                self.counter = 0
            return False
        self._assessable = True
        self.not_assessable_run = 0
        self.centre = centre
        if self.baseline is None:
            self.baseline = centre
            self.baseline_utc = utc
            self.drift_m, self.drift_bearing = 0.0, None
            self.counter = 0
            return True
        offset = haversine(*self.baseline, *centre)
        self.drift_m = offset
        self.drift_bearing = initial_bearing(*self.baseline, *centre) if offset > 0 else None
        self.counter = self.counter + 1 if offset >= c.DRIFT_RAISE_M else 0
        if self.counter >= c.DRIFT_RAISE_COUNT:
            self.active = True
        if self.active:
            if offset < c.DRIFT_CLEAR_M:
                if self._clear_since is None:
                    self._clear_since = ts
                if ts - self._clear_since >= c.DRIFT_CLEAR_S:
                    self.active = False
                    self._clear_since = None
            else:
                self._clear_since = None
        return False

    def diagnostics(self) -> dict[str, Any]:
        """State without coordinates."""
        return {
            "status": self.status,
            "has_baseline": self.baseline is not None,
            "counter": self.counter,
            "not_assessable_run": self.not_assessable_run,
            "drift_m": None if self.drift_m is None else round(self.drift_m, 1),
            "last_gate": self.last_gate,
        }


def has_break(flags: str) -> bool:
    """True when a stored sample's flags start a new track segment."""
    return FLAG_BREAK in (flags or "")
