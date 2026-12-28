"""Anchor position estimates from a track window (pure).

``detect_drop`` finds the likely drop moment for the time slider: an approach under way, a
stop, then a fall-back away from the approach course. ``estimate_anchor`` proposes where the
anchor really is, from a circle fit to the swing or by projecting a stretched chain, unless the
drag guard suspects the boat is dragging. Results hold coordinates: never log them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import itertools
import math
from typing import Any, NamedTuple

from . import const as c
from .fit import (
    GATE_OBSERVATION,
    GATE_STABILITY,
    Gate,
    centre_spread,
    confidence,
    evaluate_gates,
    first_failing,
    fit_circle,
    gates_pass,
    sub_fit_centres,
)
from .geometry import MS_PER_KNOT, angle_diff, destination, haversine, initial_bearing
from .track import FLAG_BREAK, WindowPoint, frame_origin, to_geo, to_local
from .trend import ls_slope

REASON_DETECTED = "stop_and_fall_back"
REASON_NO_TRACK = "no_track"
REASON_NO_STOP = "no_stop"
REASON_NO_FALL_BACK = "no_fall_back"

STATUS_OK = "ok"
STATUS_NOT_ENOUGH_DATA = "not_enough_data"
STATUS_DRAG_SUSPECTED = "drag_suspected"
METHOD_SWING = "swing_fit"
METHOD_STRETCHED = "stretched_chain"

# Why there is no estimate: the circle fit reports its first failing gate name (fit.GATE_*),
# or one of these; the projection one of these.
REASON_DEGENERATE = "degenerate"
REASON_NO_WIND_SENSOR = "no_wind_sensor"
REASON_NO_HEADING = "no_heading"
REASON_RODE_UNKNOWN = "rode_unknown"
REASON_NO_WIND_DATA = "no_wind_data"
REASON_WIND_TOO_LIGHT = "wind_too_light"
REASON_WIND_OFF_BOW = "wind_off_bow"
REASON_PROJECTION_UNSTABLE = "projection_unstable"

# Why the drag guard holds Apply back.
GUARD_POSITION_CRITICAL = "position_critical"
GUARD_DRAG_TREND = "drag_trend"
GUARD_CENTRE_DRIFT = "centre_drift"
GUARD_DISTANCE_RISING = "distance_rising"
GUARD_CENTRE_MOVING = "centre_moving"

GATE_WIND = "wind"
GATE_AWA = "awa"


@dataclass(frozen=True, slots=True)
class DropSuggestion:
    """A suggested drop moment and the bin position there."""

    ts: float
    lat: float
    lon: float
    flags: str


def _segments(points: Sequence[WindowPoint]) -> list[list[WindowPoint]]:
    out: list[list[WindowPoint]] = []
    for point in points:
        if point.is_break or not out:
            out.append([])
        out[-1].append(point)
    return out


def smoothed_sog(segment: Sequence[WindowPoint], window: float = c.DROP_SOG_SMOOTH_S) -> list[float]:
    """SOG in knots at each bin: speed from the previous bin, averaged over the trailing ``window``."""
    raw: list[float] = []
    for i in range(len(segment)):
        j = max(i, 1)
        if j >= len(segment):
            raw.append(0.0)
            continue
        a, b = segment[j - 1], segment[j]
        dt = b.ts - a.ts
        raw.append(haversine(a.lat, a.lon, b.lat, b.lon) / dt / MS_PER_KNOT if dt > 0 else 0.0)
    out: list[float] = []
    start = 0
    total = 0.0
    for i, point in enumerate(segment):
        total += raw[i]
        while segment[start].ts <= point.ts - window:
            total -= raw[start]
            start += 1
        out.append(total / (i - start + 1))
    return out


def _approach_course(segment: Sequence[WindowPoint], sog: Sequence[float], stop: int) -> float | None:
    """Course of the last approach (SOG >= 1 kn for 60 s) ending shortly before bin ``stop``."""
    i = stop - 1
    while i >= 0 and sog[i] < c.DROP_APPROACH_KN:
        i -= 1
    if i < 0 or segment[stop].ts - segment[i].ts > c.DROP_APPROACH_GAP_S:
        return None
    end = i
    while i > 0 and sog[i - 1] >= c.DROP_APPROACH_KN:
        i -= 1
    if segment[end].ts - segment[i].ts < c.DROP_APPROACH_S:
        return None
    # Course over the last minute only: the run may start with a jump or a turn.
    while segment[end].ts - segment[i].ts > c.DROP_APPROACH_S:
        i += 1
    a, b = segment[i], segment[end]
    return initial_bearing(a.lat, a.lon, b.lat, b.lon)


def _stop_start(segment: Sequence[WindowPoint], index: int) -> int:
    """Earliest bin before ``index`` already at the stop position (the smoothed SOG lags)."""
    anchor = segment[index]
    start = index
    for i in range(index - 1, -1, -1):
        p = segment[i]
        if anchor.ts - p.ts > c.DROP_SOG_SMOOTH_S * 2:
            break
        if haversine(anchor.lat, anchor.lon, p.lat, p.lon) > c.DROP_STOP_RADIUS_M:
            break
        start = i
    return start


def _falls_back(points: Sequence[WindowPoint], cand: WindowPoint, course: float) -> bool:
    far, far_dist = None, 0.0
    for p in points:
        if p.ts <= cand.ts:
            continue
        if p.ts - cand.ts > c.DROP_FALL_BACK_S:
            break
        dist = haversine(cand.lat, cand.lon, p.lat, p.lon)
        if dist > far_dist:
            far, far_dist = p, dist
    if far is None or far_dist < c.DROP_FALL_BACK_M:
        return False
    bearing = initial_bearing(cand.lat, cand.lon, far.lat, far.lon)
    return bearing is not None and angle_diff(bearing, course) > c.DROP_FALL_BACK_ANGLE


def detect_drop(points: Sequence[WindowPoint]) -> tuple[DropSuggestion | None, str]:
    """The latest likely drop moment in a track window, or None and why not.

    1. Approach: smoothed SOG >= 1 kn for >= 60 s (its course is noted).
    2. Stop: then SOG < 0.3 kn for >= 20 s; the candidate is the first bin of the stop.
    3. Fall-back: within 15 min the boat gets >= 10 m from the candidate, with the bearing to
       the farthest point more than 120 deg off the approach course.
    """
    if len(points) < 2:
        return None, REASON_NO_TRACK
    stops = 0
    best: WindowPoint | None = None
    for segment in _segments(points):
        if len(segment) < 2:
            continue
        sog = smoothed_sog(segment)
        i = 1
        while i < len(segment):
            if not (sog[i] < c.DROP_STOP_KN <= sog[i - 1]):
                i += 1
                continue
            j = i
            while j + 1 < len(segment) and sog[j + 1] < c.DROP_STOP_KN:
                j += 1
            if segment[j].ts - segment[i].ts >= c.DROP_STOP_S:
                course = _approach_course(segment, sog, i)
                if course is not None:
                    stops += 1
                    cand = segment[_stop_start(segment, i)]
                    if _falls_back(points, cand, course) and (best is None or cand.ts > best.ts):
                        best = cand
            i = j + 1
    if best is not None:
        return DropSuggestion(
            best.ts, best.lat, best.lon, best.flags.replace(FLAG_BREAK, "")
        ), REASON_DETECTED
    return None, REASON_NO_FALL_BACK if stops else REASON_NO_STOP


class WindSample(NamedTuple):
    """Wind speed (knots) and signed apparent wind angle (degrees) at a UTC time."""

    ts: float
    speed: float | None
    awa: float | None


@dataclass(slots=True)
class Attempt:
    """One method's result: a candidate anchor position, or why not."""

    method: str
    lat: float | None = None
    lon: float | None = None
    size: float | None = None  # fitted radius or horizontal reach, metres
    reason: str | None = None
    gates: dict[str, Gate] = field(default_factory=dict)
    score: float = -math.inf
    level: str = "low"
    # Swing only: sub-fit centres, oldest first (lat, lon; None when degenerate), and whether
    # every gate but the centre stability passes (a good circle whose centre may be moving).
    sub_centres: list[tuple[float, float] | None] = field(default_factory=list)
    shape_ok: bool = False

    @property
    def ok(self) -> bool:
        """True when the method proposes a position."""
        return self.reason is None and self.lat is not None and self.lon is not None


def swing_estimate(
    points: Sequence[WindowPoint], *, bow_offset: float = 0.0, rode: float | None = None
) -> Attempt:
    """Circle fit to the swing with every R2.2 gate, including the 3 minute centre stability."""
    attempt = Attempt(METHOD_SWING)
    pts = [p for p in points if math.isfinite(p.lat) and math.isfinite(p.lon)]
    if len(pts) < 3:
        attempt.reason = REASON_NO_TRACK
        return attempt
    lat0, lon0 = frame_origin(pts)
    samples = [(p.ts, *to_local(lat0, lon0, p.lat, p.lon), p.weight) for p in pts]
    fit = fit_circle([(s[1], s[2]) for s in samples], [s[3] for s in samples])
    if fit is None:
        attempt.reason = REASON_DEGENERATE
        return attempt
    attempt.sub_centres = sub_fit_centres(samples, pts[-1].ts)
    spread = centre_spread(attempt.sub_centres)
    attempt.gates = evaluate_gates(
        fit,
        observation_s=pts[-1].ts - pts[0].ts,
        bow_offset=bow_offset,
        rode=rode,
        centre_spread_m=spread if math.isfinite(spread) else 1e9,
    )
    attempt.score, attempt.level = confidence(attempt.gates)
    attempt.size = fit.r
    attempt.sub_centres = [None if q is None else to_geo(lat0, lon0, *q) for q in attempt.sub_centres]
    attempt.shape_ok = all(g.passed for g in attempt.gates.values() if g.name != GATE_STABILITY)
    if not gates_pass(attempt.gates):
        failing = first_failing(attempt.gates)
        attempt.reason = failing.name if failing else REASON_DEGENERATE
        return attempt
    attempt.lat, attempt.lon = to_geo(lat0, lon0, fit.cx, fit.cy)
    return attempt


def _gate(name: str, value: float, limit: float, *, at_least: bool, passed: bool) -> Gate:
    margin = (value - limit) / limit if at_least else (limit - value) / limit
    return Gate(name, value, limit, passed, min(1.0, margin))


def _covers(samples: Sequence[WindSample], since: float, slack: float) -> bool:
    return bool(samples) and samples[0].ts <= since + slack


def project_stretched(
    bins: Sequence[WindowPoint],
    wind: Sequence[WindSample],
    now_ts: float,
    *,
    rode: float | None,
    vertical: float | None,
    has_wind: bool,
    has_heading: bool,
) -> Attempt:
    """R2.3: project the last 10 min of bow positions along the heading by the chain's reach.

    Needs wind >= 10 kn on average over 5 min, the apparent wind within 20 deg of the bow for
    the whole 10 min, a heading and the rode. Accepted when the means of the five 2 min slices
    lie within 3 m of each other.
    """
    attempt = Attempt(METHOD_STRETCHED)
    if not has_wind:
        attempt.reason = REASON_NO_WIND_SENSOR
        return attempt
    if not has_heading:
        attempt.reason = REASON_NO_HEADING
        return attempt
    if rode is None or rode <= 0 or (vertical is not None and vertical >= rode):
        attempt.reason = REASON_RODE_UNKNOWN
        return attempt
    start = now_ts - c.PROJECTION_WINDOW_S
    speeds = [w for w in wind if w.ts >= now_ts - c.PROJECTION_WIND_S and w.speed is not None]
    awas = [w for w in wind if w.ts >= start and w.awa is not None]
    slack = c.PROJECTION_WIND_S - c.PROJECTION_WIND_COVER_S
    if not _covers(speeds, now_ts - c.PROJECTION_WIND_S, slack) or not _covers(awas, start, slack):
        attempt.reason = REASON_NO_WIND_DATA
        return attempt
    mean_wind = sum(w.speed for w in speeds) / len(speeds)
    worst_awa = max(abs(w.awa) for w in awas)
    attempt.gates[GATE_WIND] = _gate(
        GATE_WIND,
        mean_wind,
        c.PROJECTION_MIN_WIND_KN,
        at_least=True,
        passed=mean_wind >= c.PROJECTION_MIN_WIND_KN,
    )
    attempt.gates[GATE_AWA] = _gate(
        GATE_AWA, worst_awa, c.PROJECTION_MAX_AWA, at_least=False, passed=worst_awa <= c.PROJECTION_MAX_AWA
    )
    if not attempt.gates[GATE_WIND].passed:
        attempt.reason = REASON_WIND_TOO_LIGHT
        return attempt
    if not attempt.gates[GATE_AWA].passed:
        attempt.reason = REASON_WIND_OFF_BOW
        return attempt
    recent = [b for b in bins if b.ts >= start and math.isfinite(b.lat) and math.isfinite(b.lon)]
    headed = [b for b in recent if b.heading is not None]
    if len(headed) < c.PROJECTION_MIN_BINS:
        attempt.reason = REASON_NO_HEADING if len(recent) >= c.PROJECTION_MIN_BINS else REASON_NO_TRACK
        return attempt
    reach = math.sqrt(rode**2 - vertical**2) if vertical is not None else rode
    lat0, lon0 = headed[0].lat, headed[0].lon
    projected = [(b.ts, *to_local(lat0, lon0, *destination(b.lat, b.lon, b.heading, reach))) for b in headed]
    width = c.PROJECTION_WINDOW_S / c.PROJECTION_SLICES
    means: list[tuple[float, float]] = []
    for k in range(c.PROJECTION_SLICES):
        lo = start + k * width
        part = [
            p for p in projected if lo <= p[0] < lo + width or (k == c.PROJECTION_SLICES - 1 and p[0] >= lo)
        ]
        if len(part) < c.PROJECTION_MIN_SLICE_BINS:
            attempt.reason = REASON_NO_TRACK
            return attempt
        means.append((sum(p[1] for p in part) / len(part), sum(p[2] for p in part) / len(part)))
    spread = centre_spread(means)
    attempt.gates[GATE_STABILITY] = _gate(
        GATE_STABILITY,
        spread,
        c.PROJECTION_STABILITY_M,
        at_least=False,
        passed=spread < c.PROJECTION_STABILITY_M,
    )
    attempt.score, attempt.level = confidence(attempt.gates)
    attempt.size = reach
    if not attempt.gates[GATE_STABILITY].passed:
        attempt.reason = REASON_PROJECTION_UNSTABLE
        return attempt
    x = sum(p[1] for p in projected) / len(projected)
    y = sum(p[2] for p in projected) / len(projected)
    attempt.lat, attempt.lon = to_geo(lat0, lon0, x, y)
    return attempt


def drag_guard(
    points: Sequence[WindowPoint],
    centre: tuple[float, float],
    *,
    now_ts: float,
    sub_centres: Sequence[tuple[float, float] | None] = (),
    position_critical: bool = False,
    drag_trend: bool = False,
    drift_warning: bool = False,
) -> list[str]:
    """R2.6: reasons to suspect the boat is dragging, so the alarm must not be re-centred.

    ``centre`` is the proposed anchor (or the current one without a proposal): the distance to it
    must not rise at half the DRAG? slope over the last 12 min, and the swing sub-fit centres must
    not move 3 m or more in one direction.
    """
    reasons = []
    if position_critical:
        reasons.append(GUARD_POSITION_CRITICAL)
    if drag_trend:
        reasons.append(GUARD_DRAG_TREND)
    if drift_warning:
        reasons.append(GUARD_CENTRE_DRIFT)
    recent = [p for p in points if p.ts >= now_ts - c.GUARD_WINDOW_S and math.isfinite(p.lat)]
    if len(recent) >= c.GUARD_MIN_BINS:
        slope = ls_slope(
            [p.ts for p in recent], [haversine(centre[0], centre[1], p.lat, p.lon) for p in recent]
        )
        if slope is not None and slope >= c.GUARD_SLOPE_MS:
            reasons.append(GUARD_DISTANCE_RISING)
    if _centres_moving(sub_centres):
        reasons.append(GUARD_CENTRE_MOVING)
    return reasons


def _centres_moving(centres: Sequence[tuple[float, float] | None]) -> bool:
    """Sub-fit centres (oldest first) moved >= 3 m overall, every step in the same direction."""
    if len(centres) < 2 or any(p is None for p in centres):
        return False
    pts = [p for p in centres if p is not None]
    lat0, lon0 = pts[0]
    local = [to_local(lat0, lon0, *p) for p in pts]
    dx, dy = local[-1][0] - local[0][0], local[-1][1] - local[0][1]
    if math.hypot(dx, dy) < c.GUARD_CENTRE_MOVE_M:
        return False
    return all((b[0] - a[0]) * dx + (b[1] - a[1]) * dy > 0 for a, b in itertools.pairwise(local))


def _gates_out(gates: dict[str, Gate]) -> dict[str, dict[str, Any]]:
    return {
        g.name: {"value": round(g.value, 2), "limit": round(g.limit, 2), "pass": g.passed}
        for g in gates.values()
    }


def estimate_anchor(
    points: Sequence[WindowPoint],
    anchor: tuple[float, float],
    now_ts: float,
    *,
    bow_offset: float = 0.0,
    rode: float | None = None,
    vertical: float | None = None,
    bins: Sequence[WindowPoint] = (),
    wind: Sequence[WindSample] = (),
    has_wind: bool = False,
    has_heading: bool = False,
    position_critical: bool = False,
    drag_trend: bool = False,
    drift_warning: bool = False,
) -> dict[str, Any]:
    """Propose the anchor position from the window since the set (at most the last hour).

    Runs the circle fit and the stretched-chain projection and takes the more confident (the
    circle fit on a tie). The drag guard overrides both. Holds coordinates: never log it.
    """
    swing = swing_estimate(points, bow_offset=bow_offset, rode=rode)
    stretched = project_stretched(
        bins, wind, now_ts, rode=rode, vertical=vertical, has_wind=has_wind, has_heading=has_heading
    )
    chosen = None
    for attempt in (swing, stretched):
        if attempt.ok and (chosen is None or attempt.score > chosen.score):
            chosen = attempt
    centre = (chosen.lat, chosen.lon) if chosen is not None else anchor
    guard = drag_guard(
        points,
        centre,
        now_ts=now_ts,
        sub_centres=swing.sub_centres if swing.shape_ok else (),
        position_critical=position_critical,
        drag_trend=drag_trend,
        drift_warning=drift_warning,
    )
    observed = points[-1].ts - points[0].ts if points else 0.0
    failing = first_failing(swing.gates)
    result: dict[str, Any] = {
        "status": STATUS_OK,
        "method": None,
        "reasons": [],
        "gates": _gates_out(swing.gates),
        "first_failing": (
            {"name": failing.name, "value": round(failing.value, 2), "limit": round(failing.limit, 2)}
            if failing is not None
            else None
        ),
        "observation_min": round(observed / 60, 1),
    }
    if guard:
        result.update(status=STATUS_DRAG_SUSPECTED, reasons=guard)
        return result
    if chosen is None:
        reasons = [swing.reason or GATE_OBSERVATION, stretched.reason or REASON_NO_TRACK]
        result.update(status=STATUS_NOT_ENOUGH_DATA, reasons=list(dict.fromkeys(reasons)))
        return result
    bearing = initial_bearing(anchor[0], anchor[1], chosen.lat, chosen.lon)
    result.update(
        method=chosen.method,
        latitude=chosen.lat,
        longitude=chosen.lon,
        distance_m=round(haversine(anchor[0], anchor[1], chosen.lat, chosen.lon), 1),
        bearing=round(bearing) % 360 if bearing is not None else None,
        confidence=chosen.level,
        confidence_score=round(chosen.score, 2),
        gates=_gates_out(chosen.gates),
        first_failing=None,
    )
    result["radius_m" if chosen.method == METHOD_SWING else "reach_m"] = round(chosen.size, 1)
    return result
