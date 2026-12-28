"""Tests for the rolling track, merged track windows and the local frame."""

from __future__ import annotations

import math

import pytest

from custom_components.anchor_alarm import const as c
from custom_components.anchor_alarm.geometry import destination, haversine
from custom_components.anchor_alarm.track import (
    GAP_NO_FIX,
    GAP_RESTART,
    GAP_TRACK_START,
    SOURCE_MEMORY,
    SOURCE_STORED,
    RollingTrack,
    WindowPoint,
    frame_origin,
    interpolate,
    merge_bins,
    merge_window,
    reject_jumps,
    to_geo,
    to_local,
)

LAT, LON = 36.0, -5.0
T0 = 1_800_000_000.0


def pos(dist: float, bearing: float = 90.0) -> tuple[float, float]:
    return destination(LAT, LON, bearing, dist)


def add(track: RollingTrack, ts: float, dist: float = 0.0, **kwargs) -> bool:
    lat, lon = pos(dist)
    return track.add(ts, lat, lon, lat, lon, **kwargs)


def row(seq: int, ts: float, dist: float = 0.0, acc: float | None = 5.0, flags: str = "") -> list:
    lat, lon = pos(dist)
    return [seq, ts, lat, lon, acc, flags]


def wp(ts: float, dist: float = 0.0, flags: str = "", acc: float | None = 5.0) -> WindowPoint:
    lat, lon = pos(dist)
    return WindowPoint(ts, lat, lon, acc, flags, SOURCE_MEMORY)


def test_rolling_track_cadence_break_and_bounds() -> None:
    track = RollingTrack(T0)
    assert add(track, T0)
    assert not add(track, T0 + 5)
    assert add(track, T0 + 10, heading=123.4, accuracy=3.21, low_accuracy=True, offset_applied=False)
    first, second = track.points
    assert first.flags == "b"
    assert second.flags == "l" and second.heading == 123.4 and second.accuracy == 3.2
    assert not second.offset_applied
    assert add(track, T0 + 100)  # a gap starts a new segment
    assert track.points[-1].flags == "b"
    track.mark_break()
    assert add(track, T0 + 110)
    assert track.points[-1].flags == "b"

    track = RollingTrack(T0)
    for i in range(800):
        add(track, T0 + i * 10)
    assert len(track) == c.TRACK_MAX_POINTS
    assert track.trimmed
    assert track.newest_ts - track.oldest_ts <= c.TRACK_MAX_AGE_S

    track = RollingTrack(T0, max_points=10_000)
    for i in range(0, 3 * 3600, 30):
        add(track, T0 + i)
    assert track.newest_ts - track.oldest_ts <= c.TRACK_MAX_AGE_S
    diag = track.diagnostics(T0 + 3 * 3600)
    assert diag["points"] == len(track) and diag["trimmed"]
    assert diag["span_s"] <= c.TRACK_MAX_AGE_S
    assert not {"lat", "lon", "latitude", "longitude"} & set(diag)


def test_merge_bins_stored_has_priority() -> None:
    stored = [WindowPoint(T0 + 12, 1.0, 1.0, 5.0, "b", SOURCE_STORED)]
    memory = [
        WindowPoint(T0 + 3, 2.0, 2.0, 5.0, "b", SOURCE_MEMORY),
        WindowPoint(T0 + 15, 3.0, 3.0, 5.0, "", SOURCE_MEMORY),
        WindowPoint(T0 + 25, 4.0, 4.0, 5.0, "", SOURCE_MEMORY),
    ]
    merged = merge_bins(stored, memory)
    assert [p.source for p in merged] == [SOURCE_MEMORY, SOURCE_STORED, SOURCE_MEMORY]
    assert merged[1].lat == 1.0
    assert merged[1].is_break  # the stored row's own break is kept


def test_merge_bins_marks_gap_and_memory_break() -> None:
    stored = [WindowPoint(T0, 1.0, 1.0, 5.0, "", SOURCE_STORED)]
    memory = [
        WindowPoint(T0 + 2, 1.0, 1.0, 5.0, "b", SOURCE_MEMORY),  # restart inside the stored bin
        WindowPoint(T0 + 200, 1.0, 1.0, 5.0, "", SOURCE_MEMORY),
    ]
    merged = merge_bins(stored, memory)
    assert [p.is_break for p in merged] == [True, True]


def test_window_merge_coverage_and_offset_flag() -> None:
    track = RollingTrack(T0)
    for i in range(0, 60):
        add(track, T0 + i * 10, offset_applied=i % 2 == 0, heading=10.0)
    stored = [row(n, T0 + 300 + n * 10, 1.0) for n in range(10)]
    window = merge_window(stored, track, T0, T0 + 600)
    cov = window.coverage
    assert cov["from_ts"] == T0 and cov["to_ts"] == T0 + 590
    assert cov["bins"] == 60
    assert cov["sources"] == {"stored": 10, "memory": 50}
    assert cov["gap_reason"] is None
    memory_pts = [p for p in window.points if p.source == SOURCE_MEMORY]
    assert all(("g" in p.flags) == (round(p.ts - T0) % 20 != 0) for p in memory_pts)
    assert all(p.heading == 10.0 for p in memory_pts)
    assert all(p.heading is None for p in window.points if p.source == SOURCE_STORED)


def test_gap_reason_restart_track_start_and_no_fix() -> None:
    track = RollingTrack(T0 + 3600)
    add(track, T0 + 3600)
    window = merge_window([], track, T0, T0 + 4000)
    assert window.coverage["gap_reason"] == GAP_RESTART
    assert window.coverage["from_ts"] == T0 + 3600

    track = RollingTrack(T0)
    for i in range(0, 900):
        add(track, T0 + i * 10)
    window = merge_window([], track, T0 + 9000 - 7200 - 600, T0 + 9000)
    assert window.coverage["gap_reason"] == GAP_TRACK_START

    track = RollingTrack(T0)
    add(track, T0 + 1800)
    assert merge_window([], track, T0 + 60, T0 + 3600).coverage["gap_reason"] == GAP_NO_FIX
    empty = merge_window([], RollingTrack(T0), T0, T0 + 600)
    assert empty.points == []
    assert empty.coverage["gap_reason"] == GAP_NO_FIX
    assert empty.coverage["from_ts"] is None

    # stored rows reaching back to t0 cover the window even after a restart
    track = RollingTrack(T0 + 600)
    add(track, T0 + 600)
    stored = [row(n, T0 + n * 10) for n in range(60)]
    assert merge_window(stored, track, T0, T0 + 700).coverage["gap_reason"] is None


def test_jump_rejection() -> None:
    pts = [wp(T0, 0, "b"), wp(T0 + 10, 5), wp(T0 + 20, 500), wp(T0 + 30, 10), wp(T0 + 40, 12, acc=80.0)]
    kept = reject_jumps(pts)
    assert [p.ts for p in kept] == [T0, T0 + 10, T0 + 30]
    assert reject_jumps([wp(T0, 0), wp(T0 + 10, 59)]) == [wp(T0, 0), wp(T0 + 10, 59)]
    assert len(reject_jumps([wp(T0, 0), wp(T0 + 10, 61)])) == 1


def test_jump_rejection_carries_break_and_recovers() -> None:
    kept = reject_jumps([wp(T0, 0), wp(T0 + 10, 1, "b", acc=99.0), wp(T0 + 20, 2)])
    assert [p.ts for p in kept] == [T0, T0 + 20]
    assert kept[1].is_break
    # a break skips the speed check (the boat may have moved while there was no track)
    assert len(reject_jumps([wp(T0, 0), wp(T0 + 10, 1000, "b")])) == 2
    # the boat really moved: after a few rejections the track resumes as a new segment
    pts = [wp(T0, 0)] + [wp(T0 + 10 * i, 1000 + i) for i in range(1, 6)]
    kept = reject_jumps(pts)
    assert len(kept) == 1 + 5 - c.TRACK_MAX_REJECTS
    assert kept[1].is_break


def test_low_accuracy_weight() -> None:
    assert wp(T0, flags="l").weight == c.TRACK_LOW_ACCURACY_WEIGHT
    assert wp(T0).weight == 1.0


def test_interpolation_gaps_and_breaks() -> None:
    pts = [wp(T0, 0, "b"), wp(T0 + 20, 20, "g"), wp(T0 + 80, 30), wp(T0 + 90, 40, "b")]
    mid = interpolate(pts, T0 + 5)
    assert mid is not None
    assert haversine(LAT, LON, mid.lat, mid.lon) == pytest.approx(5.0, abs=0.01)
    assert mid.flags == "g"
    exact = interpolate(pts, T0)
    assert exact is not None and not exact.is_break and exact.lat == pts[0].lat
    assert interpolate(pts, T0 + 45) is None  # more than 30 s from the next neighbour
    assert interpolate(pts, T0 + 85) is None  # a break between the neighbours
    assert interpolate(pts, T0 - 1) is None
    assert interpolate(pts, T0 + 91) is None
    assert interpolate([], T0) is None
    track = RollingTrack(T0)
    add(track, T0)
    add(track, T0 + 10, 10.0)
    window = merge_window([], track, T0, T0 + 10)
    assert window.position_at(T0 + 4) is not None


def test_local_frame_round_trip() -> None:
    points = [wp(T0, d, acc=None) for d in (0, 100, 250)]
    lat0, lon0 = frame_origin(points)
    for p in points:
        x, y = to_local(lat0, lon0, p.lat, p.lon)
        lat, lon = to_geo(lat0, lon0, x, y)
        assert haversine(lat, lon, p.lat, p.lon) < 1e-6
    lat, lon = destination(LAT, LON, 45.0, 250.0)
    x, y = to_local(LAT, LON, lat, lon)
    assert math.hypot(x, y) == pytest.approx(250.0, abs=0.01)
    with pytest.raises(ValueError):
        frame_origin([])
    # across the antimeridian
    x, y = to_local(0.0, 179.9999, 0.0, -179.9999)
    assert x == pytest.approx(22.24, abs=0.01)
