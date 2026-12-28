"""Anchor position estimates from a track window (pure).

``detect_drop`` finds the likely drop moment for the time slider: an approach under way, a
stop, then a fall-back away from the approach course. Results hold coordinates: never log them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from . import const as c
from .geometry import MS_PER_KNOT, angle_diff, haversine, initial_bearing
from .track import FLAG_BREAK, WindowPoint

REASON_DETECTED = "stop_and_fall_back"
REASON_NO_TRACK = "no_track"
REASON_NO_STOP = "no_stop"
REASON_NO_FALL_BACK = "no_fall_back"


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
