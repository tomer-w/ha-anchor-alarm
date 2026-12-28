"""Track history for anchor fixes: in-memory rolling track and merged track windows (pure).

The rolling track keeps the last 2 h of accepted fixes in every mode, in memory only. A track
window merges it with the stored ``SampleBuffer`` rows (which take priority) into 10 s bins and
rejects implausible jumps. Only ``coverage`` (counts and time spans) may be logged or put in
diagnostics; the points hold coordinates.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
import math
from typing import Any, NamedTuple

from . import const as c
from .geometry import EARTH_RADIUS_M, haversine, normalize_lon

SOURCE_STORED = "stored"
SOURCE_MEMORY = "memory"

GAP_RESTART = "restart"
GAP_TRACK_START = "track_start"
GAP_NO_FIX = "no_fix"

FLAG_BREAK = "b"
FLAG_LOW_ACCURACY = "l"
FLAG_GPS_FALLBACK = "g"


class TrackPoint(NamedTuple):
    """One rolling-track point. ``ts`` is the fix's UTC timestamp."""

    ts: float
    lat: float
    lon: float
    bow_lat: float
    bow_lon: float
    offset_applied: bool
    heading: float | None
    accuracy: float | None
    flags: str


class RollingTrack:
    """Cadence-limited, age- and count-bounded in-memory track. Never persisted."""

    def __init__(
        self,
        created_ts: float,
        interval: float = c.TRACK_INTERVAL_S,
        max_age: float = c.TRACK_MAX_AGE_S,
        max_points: int = c.TRACK_MAX_POINTS,
        gap: float = c.TRACK_GAP_S,
    ) -> None:
        """Initialize an empty track; ``created_ts`` is when it started (HA start or reload)."""
        self.created_ts = created_ts
        self.interval = interval
        self.max_age = max_age
        self.max_points = max_points
        self.gap = gap
        self.points: deque[TrackPoint] = deque()
        self.trimmed = False
        self._pending_break = True

    def __len__(self) -> int:
        """Number of points held."""
        return len(self.points)

    def mark_break(self) -> None:
        """The next point starts a new segment."""
        self._pending_break = True

    def add(
        self,
        ts: float,
        lat: float,
        lon: float,
        bow_lat: float,
        bow_lon: float,
        *,
        offset_applied: bool = True,
        heading: float | None = None,
        accuracy: float | None = None,
        low_accuracy: bool = False,
    ) -> bool:
        """Add a point if the cadence allows; return True if kept."""
        last = self.points[-1] if self.points else None
        if last is not None:
            if ts - last.ts < self.interval:
                return False
            if ts - last.ts > self.gap:
                self._pending_break = True
        flags = ""
        if self._pending_break:
            flags += FLAG_BREAK
        if low_accuracy:
            flags += FLAG_LOW_ACCURACY
        acc = None if accuracy is None else round(float(accuracy), 1)
        self.points.append(
            TrackPoint(
                ts,
                round(lat, 7),
                round(lon, 7),
                round(bow_lat, 7),
                round(bow_lon, 7),
                bool(offset_applied),
                None if heading is None else round(float(heading), 1),
                acc,
                flags,
            )
        )
        self._pending_break = False
        self.trim(ts)
        return True

    def trim(self, now_ts: float) -> None:
        """Drop points older than the max age or beyond the max count."""
        while self.points and (
            len(self.points) > self.max_points or now_ts - self.points[0].ts > self.max_age
        ):
            self.points.popleft()
            self.trimmed = True

    @property
    def oldest_ts(self) -> float | None:
        """Timestamp of the oldest point."""
        return self.points[0].ts if self.points else None

    @property
    def newest_ts(self) -> float | None:
        """Timestamp of the newest point."""
        return self.points[-1].ts if self.points else None

    def diagnostics(self, now_ts: float) -> dict[str, Any]:
        """Counts and time spans only (no coordinates)."""
        oldest, newest = self.oldest_ts, self.newest_ts
        return {
            "points": len(self.points),
            "breaks": sum(1 for p in self.points if FLAG_BREAK in p.flags),
            "low_accuracy": sum(1 for p in self.points if FLAG_LOW_ACCURACY in p.flags),
            "span_s": round(newest - oldest, 1) if oldest is not None and newest is not None else None,
            "newest_age_s": round(now_ts - newest, 1) if newest is not None else None,
            "age_s": round(now_ts - self.created_ts, 1),
            "trimmed": self.trimmed,
        }


@dataclass(frozen=True, slots=True)
class WindowPoint:
    """One 10 s bin of a track window: bow position (or antenna when flagged ``g``)."""

    ts: float
    lat: float
    lon: float
    accuracy: float | None
    flags: str
    source: str
    heading: float | None = None

    @property
    def is_break(self) -> bool:
        """True when this point starts a new segment."""
        return FLAG_BREAK in self.flags

    @property
    def weight(self) -> float:
        """Fit weight: low-accuracy points count less."""
        return c.TRACK_LOW_ACCURACY_WEIGHT if FLAG_LOW_ACCURACY in self.flags else 1.0


@dataclass(slots=True)
class TrackWindow:
    """Merged, filtered points over a time range plus a coverage summary."""

    points: list[WindowPoint] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)

    def position_at(self, ts: float) -> WindowPoint | None:
        """Interpolated position at ``ts`` (see ``interpolate``)."""
        return interpolate(self.points, ts)


def _add_flag(flags: str, flag: str) -> str:
    return flags if flag in flags else flags + flag


def _from_stored(row: Sequence[Any]) -> WindowPoint | None:
    try:
        _seq, ts, lat, lon, acc, flags = row
        return WindowPoint(float(ts), float(lat), float(lon), acc, str(flags or ""), SOURCE_STORED)
    except TypeError, ValueError:
        return None


def _from_memory(point: TrackPoint) -> WindowPoint:
    flags = point.flags
    if not point.offset_applied:
        flags = _add_flag(flags, FLAG_GPS_FALLBACK)
    return WindowPoint(
        point.ts, point.bow_lat, point.bow_lon, point.accuracy, flags, SOURCE_MEMORY, point.heading
    )


def merge_bins(
    stored: Iterable[WindowPoint],
    memory: Iterable[WindowPoint],
    interval: float = c.TRACK_INTERVAL_S,
    gap: float = c.TRACK_GAP_S,
) -> list[WindowPoint]:
    """Merge two sources into bins of ``interval`` seconds; the stored source has priority.

    A bin keeps a break flag when either source broke there, and a gap longer than ``gap``
    between consecutive bins starts a new segment.
    """
    bins: dict[int, WindowPoint] = {}
    breaks: set[int] = set()
    for priority, source in enumerate((stored, memory)):
        for point in source:
            key = math.floor(point.ts / interval)
            if point.is_break:
                breaks.add(key)
            if key not in bins or (priority == 0 and point.ts < bins[key].ts):
                bins[key] = point
    merged: list[WindowPoint] = []
    prev_ts: float | None = None
    for key in sorted(bins):
        point = bins[key]
        if key in breaks or (prev_ts is not None and point.ts - prev_ts > gap):
            point = replace(point, flags=_add_flag(point.flags, FLAG_BREAK))
        merged.append(point)
        prev_ts = point.ts
    return merged


def implied_speed(a: WindowPoint, b: WindowPoint) -> float:
    """Speed in m/s needed to move from ``a`` to ``b``; infinite when no time passed."""
    dt = b.ts - a.ts
    dist = haversine(a.lat, a.lon, b.lat, b.lon)
    if dt <= 0:
        return math.inf if dist > 0 else 0.0
    return dist / dt


def reject_jumps(
    points: Sequence[WindowPoint],
    max_speed: float = c.TRACK_MAX_SPEED_MS,
    max_accuracy: float = c.TRACK_REJECT_ACCURACY_M,
    max_rejects: int = c.TRACK_MAX_REJECTS,
) -> list[WindowPoint]:
    """Drop points with accuracy above ``max_accuracy`` or an implied speed above ``max_speed``.

    Speed is measured from the previous accepted point, but not across a break. A break on a
    dropped point moves to the next kept one. After ``max_rejects`` consecutive speed rejections
    the next point is kept as a new segment, so one bad point can't hide the rest of the track.
    """
    kept: list[WindowPoint] = []
    carry_break = False
    rejects = 0
    for point in points:
        if carry_break and not point.is_break:
            point = replace(point, flags=_add_flag(point.flags, FLAG_BREAK))
        carry_break = False
        if point.accuracy is not None and point.accuracy > max_accuracy:
            carry_break = point.is_break
            continue
        prev = kept[-1] if kept else None
        if prev is not None and not point.is_break and implied_speed(prev, point) > max_speed:
            if rejects < max_rejects:
                rejects += 1
                continue
            point = replace(point, flags=_add_flag(point.flags, FLAG_BREAK))
        rejects = 0
        kept.append(point)
    return kept


def merge_window(
    stored: Iterable[Sequence[Any]],
    track: RollingTrack | None,
    t0: float,
    t1: float,
) -> TrackWindow:
    """Build the track window for ``[t0, t1]`` from stored rows and the rolling track.

    ``stored`` holds ``SampleBuffer`` rows ``[seq, ts, lat, lon, accuracy, flags]`` of the
    current session only. ``coverage.gap_reason`` says why the window starts after ``t0``.
    """
    stored_pts = [p for p in (_from_stored(r) for r in stored) if p is not None and t0 <= p.ts <= t1]
    memory_pts = [_from_memory(p) for p in track.points if t0 <= p.ts <= t1] if track is not None else []
    points = reject_jumps(merge_bins(stored_pts, memory_pts))
    from_ts = points[0].ts if points else None
    to_ts = points[-1].ts if points else None
    gap_reason: str | None = None
    if from_ts is None or from_ts - t0 > c.TRACK_GAP_S:
        if track is not None and t0 < track.created_ts:
            gap_reason = GAP_RESTART
        elif track is not None and track.trimmed and track.oldest_ts is not None and t0 < track.oldest_ts:
            gap_reason = GAP_TRACK_START
        else:
            gap_reason = GAP_NO_FIX
    coverage = {
        "from_ts": from_ts,
        "to_ts": to_ts,
        "bins": len(points),
        "sources": {
            SOURCE_STORED: sum(1 for p in points if p.source == SOURCE_STORED),
            SOURCE_MEMORY: sum(1 for p in points if p.source == SOURCE_MEMORY),
        },
        "gap_reason": gap_reason,
    }
    return TrackWindow(points, coverage)


def interpolate(
    points: Sequence[WindowPoint], ts: float, max_gap: float = c.TRACK_INTERP_MAX_S
) -> WindowPoint | None:
    """Position at ``ts`` by linear interpolation between the neighbouring bins.

    Both neighbours must lie within ``max_gap`` seconds of ``ts`` with no break between them;
    otherwise None. ``points`` must be sorted by time.
    """
    if not points:
        return None
    times = [p.ts for p in points]
    i = bisect_left(times, ts)
    if i < len(points) and points[i].ts == ts:
        exact = points[i]
        return replace(exact, flags=exact.flags.replace(FLAG_BREAK, ""))
    if i == 0 or i == len(points):
        return None
    a, b = points[i - 1], points[i]
    if ts - a.ts > max_gap or b.ts - ts > max_gap or b.is_break:
        return None
    f = (ts - a.ts) / (b.ts - a.ts)
    dlon = normalize_lon(b.lon - a.lon)
    flags = "".join(fl for fl in (FLAG_LOW_ACCURACY, FLAG_GPS_FALLBACK) if fl in a.flags or fl in b.flags)
    accs = [x for x in (a.accuracy, b.accuracy) if x is not None]
    return WindowPoint(
        ts,
        a.lat + f * (b.lat - a.lat),
        normalize_lon(a.lon + f * dlon),
        max(accs) if accs else None,
        flags,
        a.source if a.source == b.source else "mixed",
    )


def frame_origin(points: Sequence[WindowPoint]) -> tuple[float, float]:
    """Origin of a local frame for ``points``: their mean latitude and longitude."""
    if not points:
        raise ValueError("no points")
    lat0 = sum(p.lat for p in points) / len(points)
    ref = points[0].lon
    lon0 = normalize_lon(ref + sum(normalize_lon(p.lon - ref) for p in points) / len(points))
    return lat0, lon0


def to_local(lat0: float, lon0: float, lat: float, lon: float) -> tuple[float, float]:
    """East/north metres of a point from the origin (equirectangular, local use only)."""
    x = math.radians(normalize_lon(lon - lon0)) * math.cos(math.radians(lat0)) * EARTH_RADIUS_M
    y = math.radians(lat - lat0) * EARTH_RADIUS_M
    return x, y


def to_geo(lat0: float, lon0: float, x: float, y: float) -> tuple[float, float]:
    """Inverse of ``to_local``."""
    lat = lat0 + math.degrees(y / EARTH_RADIUS_M)
    lon = lon0 + math.degrees(x / (EARTH_RADIUS_M * math.cos(math.radians(lat0))))
    return lat, normalize_lon(lon)
