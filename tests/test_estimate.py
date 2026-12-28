"""Drop-moment detection and the anchor estimate on synthetic 10 s track bins."""

from __future__ import annotations

import math
import time

import pytest

from custom_components.anchor_alarm.estimate import (
    GATE_AWA,
    GATE_WIND,
    GUARD_CENTRE_DRIFT,
    GUARD_CENTRE_MOVING,
    GUARD_DISTANCE_RISING,
    GUARD_DRAG_TREND,
    GUARD_POSITION_CRITICAL,
    METHOD_STRETCHED,
    METHOD_SWING,
    REASON_DETECTED,
    REASON_NO_FALL_BACK,
    REASON_NO_HEADING,
    REASON_NO_STOP,
    REASON_NO_TRACK,
    REASON_NO_WIND_DATA,
    REASON_NO_WIND_SENSOR,
    REASON_PROJECTION_UNSTABLE,
    REASON_RODE_UNKNOWN,
    REASON_WIND_OFF_BOW,
    REASON_WIND_TOO_LIGHT,
    STATUS_DRAG_SUSPECTED,
    STATUS_NOT_ENOUGH_DATA,
    STATUS_OK,
    WindSample,
    detect_drop,
    drag_guard,
    estimate_anchor,
)
from custom_components.anchor_alarm.fit import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    GATE_OBSERVATION,
    GATE_SHORT_LOCK,
    GATE_STABILITY,
)
from custom_components.anchor_alarm.geometry import MS_PER_KNOT, destination, haversine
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


# ------------------------------------------------------------------ anchor estimate (part D)

ANCHOR = (LAT, LON)


def swing(
    centre: tuple[float, float] = ANCHOR,
    radius: float = 30.0,
    amplitude: float = 35.0,
    minutes: float = 25.0,
    start: float = 1000.0,
    heading: bool = False,
) -> list[WindowPoint]:
    """Bow positions every 10 s swinging +-``amplitude`` deg about west of ``centre``."""
    points = []
    for k in range(int(minutes * 6) + 1):
        bearing = 270 + amplitude * math.sin(2 * math.pi * k * 10 / 300)
        lat, lon = destination(centre[0], centre[1], bearing, radius)
        points.append(
            WindowPoint(
                start + k * 10, lat, lon, 3.0, "", "memory", (bearing + 180) % 360 if heading else None
            )
        )
    return points


def lying(
    reach: float, minutes: float = 12.0, start: float = 1000.0, wobble: float = 2.0
) -> list[WindowPoint]:
    """Bow positions every 10 s lying ``reach`` m south of the anchor, heading at it (north)."""
    points = []
    for k in range(int(minutes * 6) + 1):
        heading = wobble * math.sin(k / 3)
        lat, lon = destination(LAT, LON, (heading + 180) % 360, reach)
        points.append(WindowPoint(start + k * 10, lat, lon, 3.0, "", "memory", heading % 360))
    return points


def wind(end: float, speed: float = 15.0, awa: float = 3.0, minutes: float = 11.0) -> list[WindSample]:
    """Wind readings every 5 s up to ``end``."""
    n = int(minutes * 12)
    return [WindSample(end - (n - k) * 5, speed, awa * math.sin(k / 4)) for k in range(n + 1)]


def run(points, now=None, **kw):
    now = points[-1].ts if now is None else now
    return estimate_anchor(points, kw.pop("anchor", ANCHOR), now, **kw)


def test_swing_fit_finds_offset_anchor() -> None:
    true = destination(LAT, LON, 45, 25)
    result = run(swing(true), rode=40.0)
    assert result["status"] == STATUS_OK
    assert result["method"] == METHOD_SWING
    assert haversine(result["latitude"], result["longitude"], *true) < 1.0
    assert result["distance_m"] == pytest.approx(25, abs=1)
    assert result["bearing"] == pytest.approx(45, abs=2)
    assert result["radius_m"] == pytest.approx(30, abs=1)
    assert result["confidence"] == CONFIDENCE_HIGH
    assert result["reasons"] == [] and result["first_failing"] is None


@pytest.mark.parametrize(
    ("amplitude", "level"), [(35.0, CONFIDENCE_HIGH), (28.0, CONFIDENCE_MEDIUM), (22.0, CONFIDENCE_LOW)]
)
def test_confidence_follows_the_weakest_gate(amplitude: float, level: str) -> None:
    result = run(swing(amplitude=amplitude), rode=40.0)
    assert result["status"] == STATUS_OK
    assert result["confidence"] == level


def test_short_lock_swing_is_rejected() -> None:
    # 12 m swing on 60 m of rode: the boat is lying to a short lock, not the anchor.
    result = run(swing(radius=12.0), rode=60.0)
    assert result["status"] == STATUS_NOT_ENOUGH_DATA
    assert result["reasons"][0] == GATE_SHORT_LOCK
    assert result["first_failing"]["name"] == GATE_SHORT_LOCK
    assert "latitude" not in result and "proposal_id" not in result


def test_short_observation_is_not_enough() -> None:
    result = run(swing(minutes=6), rode=40.0)
    assert result["status"] == STATUS_NOT_ENOUGH_DATA
    assert result["reasons"] == [GATE_OBSERVATION, REASON_NO_WIND_SENSOR]


def test_estimate_without_track() -> None:
    result = run([WindowPoint(1000.0, LAT, LON, 3.0, "", "memory")])
    assert result["status"] == STATUS_NOT_ENOUGH_DATA
    assert result["reasons"][0] == REASON_NO_TRACK


def projection_kw(points, **kw):
    return {
        "bins": points,
        "wind": wind(points[-1].ts),
        "rode": 40.0,
        "vertical": 5.0,
        "has_wind": True,
        "has_heading": True,
        **kw,
    }


def test_stretched_chain_projects_to_anchor() -> None:
    reach = math.sqrt(40.0**2 - 5.0**2)
    points = lying(reach)
    result = run(points, anchor=destination(LAT, LON, 0, 10), **projection_kw(points))
    assert result["status"] == STATUS_OK
    assert result["method"] == METHOD_STRETCHED
    assert haversine(result["latitude"], result["longitude"], LAT, LON) < 1.0
    assert result["reach_m"] == pytest.approx(reach, abs=0.1)
    assert result["distance_m"] == pytest.approx(10, abs=1)
    assert set(result["gates"]) == {GATE_WIND, GATE_AWA, GATE_STABILITY}


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"has_wind": False}, REASON_NO_WIND_SENSOR),
        ({"has_heading": False}, REASON_NO_HEADING),
        ({"rode": None}, REASON_RODE_UNKNOWN),
        ({"wind": []}, REASON_NO_WIND_DATA),
        ({"wind": "light"}, REASON_WIND_TOO_LIGHT),
        ({"wind": "abeam"}, REASON_WIND_OFF_BOW),
    ],
)
def test_projection_preconditions(kw: dict, reason: str) -> None:
    points = lying(39.7)
    end = points[-1].ts
    if kw.get("wind") == "light":
        kw["wind"] = wind(end, speed=6)
    elif kw.get("wind") == "abeam":
        kw["wind"] = wind(end, awa=30)
    result = run(points, **projection_kw(points, **kw))
    assert result["status"] == STATUS_NOT_ENOUGH_DATA
    assert result["reasons"][-1] == reason


def test_projection_without_headings_in_track() -> None:
    points = [WindowPoint(p.ts, p.lat, p.lon, 3.0, "", "stored") for p in lying(39.7)]
    result = run(points, **projection_kw(points))
    assert result["reasons"][-1] == REASON_NO_HEADING


def test_unstable_projection_is_rejected() -> None:
    # The boat sails about on the chain: headings swing 25 deg either way, so slices disagree.
    points = lying(39.7, wobble=0.0)
    points = [
        WindowPoint(p.ts, p.lat, p.lon, 3.0, "", "memory", (25 * (1 if i // 12 % 2 else -1)) % 360)
        for i, p in enumerate(points)
    ]
    result = run(points, **projection_kw(points))
    assert result["status"] == STATUS_NOT_ENOUGH_DATA
    assert result["reasons"][-1] == REASON_PROJECTION_UNSTABLE


def test_more_confident_method_wins() -> None:
    # A narrow swing (low confidence) with a good stretched-chain projection.
    points = swing(amplitude=22.0, heading=True)
    reach = math.sqrt(40.0**2 - 5.0**2)
    points = [
        WindowPoint(
            p.ts, *destination(LAT, LON, (p.heading + 180) % 360, reach), 3.0, "", "memory", p.heading
        )
        for p in points
    ]
    swing_only = run(points, rode=40.0, vertical=5.0)
    both = run(points, **projection_kw(points[-61:], wind=wind(points[-1].ts, awa=0.0)))
    assert swing_only["method"] == METHOD_SWING and swing_only["confidence"] == CONFIDENCE_LOW
    assert both["method"] == METHOD_STRETCHED


@pytest.mark.parametrize(
    ("flag", "reason"),
    [
        ("position_critical", GUARD_POSITION_CRITICAL),
        ("drag_trend", GUARD_DRAG_TREND),
        ("drift_warning", GUARD_CENTRE_DRIFT),
    ],
)
def test_drag_guard_flags(flag: str, reason: str) -> None:
    result = run(swing(), rode=40.0, **{flag: True})
    assert result["status"] == STATUS_DRAG_SUSPECTED
    assert result["reasons"] == [reason]
    assert "latitude" not in result and result["method"] is None


def test_drag_guard_rising_distance() -> None:
    # Dragging straight downwind at 1 cm/s for 12 min, no swing.
    points = [
        WindowPoint(1000.0 + k * 10, *destination(LAT, LON, 270, 30 + 0.1 * k), 3.0, "", "memory")
        for k in range(73)
    ]
    assert drag_guard(points, ANCHOR, now_ts=points[-1].ts) == [GUARD_DISTANCE_RISING]
    slow = [
        WindowPoint(p.ts, *destination(LAT, LON, 270, 30 + 0.05 * k), 3.0, "", "memory")
        for k, p in enumerate(points)
    ]
    assert drag_guard(slow, ANCHOR, now_ts=points[-1].ts) == []
    assert drag_guard(points[:30], ANCHOR, now_ts=points[29].ts) == []


def test_drag_guard_moving_centres() -> None:
    steady = [destination(LAT, LON, 90, d) for d in (0, 1.5, 3.0, 4.5)]
    assert drag_guard([], ANCHOR, now_ts=0, sub_centres=steady) == [GUARD_CENTRE_MOVING]
    back_and_forth = [destination(LAT, LON, 90, d) for d in (0, 2.0, 1.0, 4.5)]
    assert drag_guard([], ANCHOR, now_ts=0, sub_centres=back_and_forth) == []
    small = [destination(LAT, LON, 90, d) for d in (0, 0.5, 1.0, 1.5)]
    assert drag_guard([], ANCHOR, now_ts=0, sub_centres=small) == []


def test_dragging_swing_is_suspected() -> None:
    # Swinging while the anchor drags downwind (west) at 1 cm/s: the guard trips.
    points = []
    for k in range(151):
        centre = destination(LAT, LON, 270, 0.1 * k)
        bearing = 270 + 35 * math.sin(2 * math.pi * k * 10 / 300)
        points.append(WindowPoint(1000.0 + k * 10, *destination(*centre, bearing, 30), 3.0, "", "memory"))
    result = run(points, rode=40.0)
    assert result["status"] == STATUS_DRAG_SUSPECTED


def test_estimate_is_fast() -> None:
    points = swing(minutes=60, heading=True)
    kw = projection_kw(points[-61:])
    best = math.inf
    for _ in range(3):
        t0 = time.perf_counter()
        run(points, **kw)
        best = min(best, time.perf_counter() - t0)
    assert best < 0.020
