"""Drop-moment detection on synthetic 10 s track bins."""

from __future__ import annotations

from custom_components.anchor_alarm.estimate import (
    REASON_DETECTED,
    REASON_NO_FALL_BACK,
    REASON_NO_STOP,
    REASON_NO_TRACK,
    detect_drop,
)
from custom_components.anchor_alarm.geometry import MS_PER_KNOT, destination
from custom_components.anchor_alarm.track import WindowPoint

LAT, LON = 36.0, -5.0


def track(*legs: tuple[float, float, float], start: float = 1000.0, flags: str = "") -> list[WindowPoint]:
    """Bins every 10 s along legs of ``(seconds, course, knots)``; returns the points."""
    lat, lon, ts = LAT, LON, start
    points = [WindowPoint(ts, lat, lon, 5.0, flags, "stored")]
    for seconds, course, knots in legs:
        for _ in range(int(seconds // 10)):
            ts += 10
            if knots:
                lat, lon = destination(lat, lon, course, knots * MS_PER_KNOT * 10)
            points.append(WindowPoint(ts, lat, lon, 5.0, flags, "stored"))
    return points


def anchoring(start: float = 1000.0) -> list[WindowPoint]:
    """Approach east at 2 kn for 3 min, stop 30 s, fall back west ~25 m over 4 min, lie."""
    return track((180, 90, 2.0), (30, 0, 0), (240, 270, 0.2), (300, 0, 0), start=start)


def test_detects_stop_after_approach_with_fall_back() -> None:
    points = anchoring()
    stop_ts = 1000.0 + 180
    suggestion, reason = detect_drop(points)
    assert reason == REASON_DETECTED
    assert suggestion is not None
    assert abs(suggestion.ts - stop_ts) <= 20
    assert suggestion.flags == ""


def test_antenna_flag_is_kept_and_break_flag_dropped() -> None:
    points = anchoring()
    points[0] = WindowPoint(points[0].ts, points[0].lat, points[0].lon, 5.0, "b", "stored")
    points = [WindowPoint(p.ts, p.lat, p.lon, 5.0, p.flags + "g", "stored") for p in points]
    suggestion, _ = detect_drop(points)
    assert suggestion is not None and suggestion.flags == "g"


def test_no_track() -> None:
    assert detect_drop([]) == (None, REASON_NO_TRACK)


def test_no_stop_while_under_way() -> None:
    suggestion, reason = detect_drop(track((600, 90, 3.0)))
    assert suggestion is None and reason == REASON_NO_STOP


def test_no_stop_without_approach() -> None:
    suggestion, reason = detect_drop(track((600, 0, 0)))
    assert suggestion is None and reason == REASON_NO_STOP


def test_no_fall_back_when_boat_stays_put() -> None:
    suggestion, reason = detect_drop(track((180, 90, 2.0), (600, 0, 0)))
    assert suggestion is None and reason == REASON_NO_FALL_BACK


def test_no_fall_back_when_boat_keeps_going_the_same_way() -> None:
    suggestion, reason = detect_drop(track((180, 90, 2.0), (30, 0, 0), (240, 90, 0.2), (300, 0, 0)))
    assert suggestion is None and reason == REASON_NO_FALL_BACK


def test_picks_latest_of_two_anchorings() -> None:
    first = anchoring()
    second = track((180, 90, 2.0), (30, 0, 0), (240, 270, 0.2), (300, 0, 0), start=first[-1].ts + 10)
    second_stop = second[0].ts + 180
    second = [
        WindowPoint(p.ts, p.lat + 0.01, p.lon, 5.0, "b" if i == 0 else "", "stored")
        for i, p in enumerate(second)
    ]
    suggestion, reason = detect_drop(first + second)
    assert reason == REASON_DETECTED
    assert suggestion is not None and abs(suggestion.ts - second_stop) <= 20


def test_approach_course_ignores_where_the_run_started() -> None:
    # The track starts at the anchoring spot (an old fix), then the first real fix is 150 m west.
    points = anchoring()
    stop = points[18]
    first = WindowPoint(points[0].ts - 30, stop.lat, stop.lon, 5.0, "b", "stored")
    points[0] = WindowPoint(points[0].ts, points[0].lat, points[0].lon, 5.0, "", "stored")
    suggestion, reason = detect_drop([first, *points])
    assert reason == REASON_DETECTED
    assert suggestion is not None and abs(suggestion.ts - stop.ts) <= 20
