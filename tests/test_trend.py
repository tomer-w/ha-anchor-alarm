"""DRAG? and DRIFT? trend monitors (pure)."""

from __future__ import annotations

import math
import random

import pytest

from custom_components.anchor_alarm import const as c
from custom_components.anchor_alarm.geometry import haversine
from custom_components.anchor_alarm.track import WindowPoint, to_geo
from custom_components.anchor_alarm.trend import DragTrend, DriftMonitor, has_break, ls_slope

LAT0, LON0 = 36.0, -5.0
STEP = c.TRACK_INTERVAL_S


def _feed(trend: DragTrend, distances, start: float = 0.0, breaks=()) -> list[bool]:
    return [trend.add(start + i * STEP, d, (start + i * STEP) in breaks) for i, d in enumerate(distances)]


def _lying(seconds: float, lie: float = 20.0, rate: float = 0.0, seed: int = 1) -> list[float]:
    """Distances of a boat swinging +-30 deg at ``lie`` with 0.5 m noise, creeping at ``rate`` m/s."""
    rng = random.Random(seed)
    out = []
    for i in range(int(seconds / STEP)):
        t = i * STEP
        out.append(lie + rate * t + 2.0 * math.sin(2 * math.pi * t / 240) + rng.gauss(0, 0.5))
    return out


def test_ls_slope() -> None:
    assert ls_slope([0, 1, 2], [1, 3, 5]) == pytest.approx(2)
    assert ls_slope([1], [1]) is None
    assert ls_slope([1, 1], [0, 1]) is None


def test_drag_trend_raises_on_a_slow_drag_and_reports_the_trend() -> None:
    trend = DragTrend()
    flags = _feed(trend, _lying(1800, rate=0.02))
    assert flags[-1]
    first = flags.index(True) * STEP
    assert c.DRAG_TREND_WINDOW_S * 0.6 < first < 1.2 * c.DRAG_TREND_WINDOW_S
    assert trend.slope == pytest.approx(0.02, abs=0.004)
    assert trend.rise > c.DRAG_TREND_MIN_RISE_M
    assert trend.window_min == pytest.approx(12, abs=0.2)


def test_drag_trend_ignores_slower_creep_steady_lying_and_a_gust() -> None:
    assert not any(_feed(DragTrend(), _lying(3600, rate=0.01)))
    assert not any(_feed(DragTrend(), _lying(3600)))
    # One gust: 20 m out for a minute and back.
    gust = [20.0 + (15.0 if 300 <= i < 306 else 0.0) for i in range(360)]
    assert not any(_feed(DragTrend(), gust))


def test_drag_trend_ignores_a_wind_shift_swing() -> None:
    """A 90 deg wind shift: the rode slackens as the boat swings round, then it lies back out."""
    distances = []
    for i in range(360):
        t = i * STEP
        frac = min(1.0, max(0.0, (t - 600) / 900))
        distances.append(26 - 6 * math.sin(math.pi * frac))
    assert not any(_feed(DragTrend(), distances))


def test_drag_trend_needs_a_full_window_without_breaks() -> None:
    trend = DragTrend()
    creep = _lying(600, rate=0.03)
    assert not any(_feed(trend, creep))  # under 65 bins with a rise
    distances = _lying(1800, rate=0.02)
    clean = _feed(DragTrend(), distances)
    flags = _feed(DragTrend(), distances, breaks={300.0})
    # A break blocks evaluation until it has left the window.
    assert clean.index(True) * STEP < 300 + c.DRAG_TREND_WINDOW_S
    assert flags.index(True) * STEP >= 300 + c.DRAG_TREND_WINDOW_S - STEP


def test_drag_trend_holds_state_when_not_evaluable_and_clears_after_3_minutes() -> None:
    trend = DragTrend()
    _feed(trend, _lying(1500, rate=0.02))
    assert trend.active
    end = 1500.0
    trend.add(end, 50.0, True)  # a break: the window can't be judged, the warning stays
    assert trend.active and trend.slope is None
    trend = DragTrend()
    flags = _feed(trend, _lying(1500, rate=0.02) + [50.0] * 60)
    last_true = len(flags) - 1 - flags[::-1].index(True)
    assert not flags[-1]
    assert last_true * STEP >= 1500 + c.DRAG_TREND_CLEAR_S - STEP


def test_drag_trend_rebuild_matches_incremental_and_ignores_bad_input() -> None:
    distances = _lying(2400, rate=0.02, seed=3)
    live = DragTrend()
    _feed(live, distances)
    rebuilt = DragTrend()
    rebuilt.rebuild((i * STEP, d, False) for i, d in enumerate(distances))
    assert (rebuilt.active, len(rebuilt)) == (live.active, len(live))
    assert rebuilt.slope == pytest.approx(live.slope)
    before = len(live)
    live.add(0.0, 1.0)  # out of order
    live.add(1e9, float("nan"))
    assert len(live) == before
    live.reset()
    assert not live.active and len(live) == 0 and live.window_min == 0


def _wander(seed: int, hours: float, tau: float = 300.0, sigma: float = 2.0):
    rng = random.Random(seed)
    a = math.exp(-STEP / tau)
    q = sigma * math.sqrt(1 - a * a)
    ex = ey = phase = 0.0
    for i in range(int(hours * 3600 / STEP)):
        t = i * STEP
        ex = a * ex + rng.gauss(0, q)
        ey = a * ey + rng.gauss(0, q)
        phase += 2 * math.pi * STEP / (240 + 120 * math.sin(t / 3000))
        ang = math.radians(270 + 30 * math.sin(phase))
        yield t, 26 * math.sin(ang) + ex, 26 * math.cos(ang) + ey


def test_drag_trend_no_false_positive_over_many_seeds_of_gps_wander() -> None:
    """R3.5: 2 m GPS wander on a +-30 deg swing never raises DRAG? (100 seeds x 12 h)."""
    for seed in range(100):
        trend = DragTrend()
        for t, x, y in _wander(seed, 12, tau=(120.0, 300.0)[seed % 2]):
            assert not trend.add(t, math.hypot(x, y)), seed


def _points(seconds: float, centre_shift, seed: int = 1, swing: float = 35.0, lie: float = 24.0, start=0.0):
    rng = random.Random(seed)
    out = []
    for i in range(int(seconds / STEP)):
        t = start + i * STEP
        ang = math.radians(270 + swing * math.sin(2 * math.pi * t / 300))
        north = centre_shift(t) + lie * math.cos(ang) + rng.gauss(0, 0.5)
        east = lie * math.sin(ang) + rng.gauss(0, 0.5)
        lat, lon = to_geo(LAT0, LON0, east, north)
        out.append(WindowPoint(t, lat, lon, 3.0, "", "gps"))
    return out


def _run_drift(monitor: DriftMonitor, points, every: float = c.DRIFT_INTERVAL_S, start: float = 0.0):
    statuses = []
    ts = start + every
    end = points[-1].ts
    while ts <= end:
        window = [p for p in points if ts - c.DRIFT_WINDOW_S < p.ts <= ts]
        monitor.evaluate(ts, f"t{ts:.0f}", window, 1.0, 60.0)
        statuses.append((ts, monitor.status))
        ts += every
    return statuses


def test_drift_sets_a_fixed_baseline_and_warns_after_15_far_fits() -> None:
    move_start, move = 12 * 60.0, 30 * 60.0
    pts = _points(140 * 60, lambda t: 15.0 * min(1.0, max(0.0, (t - move_start) / move)))
    monitor = DriftMonitor()
    statuses = _run_drift(monitor, pts)
    first_ok = next(ts for ts, s in statuses if s == c.DRIFT_OK)
    baseline = monitor.baseline
    assert monitor.baseline_utc == f"t{first_ok:.0f}"
    warn = next(ts for ts, s in statuses if s == c.DRIFT_WARNING)
    assert warn - move_start < c.DRIFT_WINDOW_S + 30 * 60
    assert monitor.active and monitor.baseline == baseline  # never re-baselined
    assert monitor.drift_m == pytest.approx(15, abs=2.5)
    assert monitor.drift_bearing == pytest.approx(0, abs=15) or monitor.drift_bearing > 345
    diag = monitor.diagnostics()
    assert diag["status"] == c.DRIFT_WARNING and diag["has_baseline"]
    assert not any(isinstance(v, tuple) for v in diag.values())


def test_drift_counter_rules() -> None:
    monitor = DriftMonitor()
    monitor.restore(LAT0, LON0, "t0")
    far = to_geo(LAT0, LON0, 0.0, 12.0)
    near = to_geo(LAT0, LON0, 0.0, 5.0)
    calls = {"centre": far}

    def fake_fit(points, bow_offset=0.0, rode=None):
        return calls["centre"], (None if calls["centre"] else "arc_span")

    monitor.fit_centre = fake_fit
    for i in range(c.DRIFT_RAISE_COUNT - 1):
        monitor.evaluate(i * 60.0, "u", [])
    assert monitor.status == c.DRIFT_OK and monitor.counter == c.DRIFT_RAISE_COUNT - 1
    # A short run of rejected fits freezes the count...
    calls["centre"] = None
    for _ in range(c.DRIFT_FREEZE_MAX):
        monitor.evaluate(0, "u", [])
    assert monitor.status == c.DRIFT_NOT_ASSESSABLE and monitor.counter == c.DRIFT_RAISE_COUNT - 1
    assert monitor.last_gate == "arc_span"
    calls["centre"] = far
    monitor.evaluate(1000.0, "u", [])
    assert monitor.status == c.DRIFT_WARNING
    # ...hysteresis: 7..10 m keeps it, under 7 m for 3 minutes clears it.
    calls["centre"] = to_geo(LAT0, LON0, 0.0, 8.0)
    for i in range(5):
        monitor.evaluate(1060.0 + i * 60, "u", [])
    assert monitor.active
    calls["centre"] = near
    monitor.evaluate(2000.0, "u", [])
    monitor.evaluate(2120.0, "u", [])
    assert monitor.active
    monitor.evaluate(2180.0, "u", [])
    assert not monitor.active and monitor.status == c.DRIFT_OK
    assert haversine(*monitor.baseline, LAT0, LON0) == 0
    # A long run of rejected fits resets the count.
    calls["centre"] = far
    for i in range(5):
        monitor.evaluate(3000.0 + i, "u", [])
    calls["centre"] = None
    for _ in range(c.DRIFT_FREEZE_MAX + 1):
        monitor.evaluate(0, "u", [])
    assert monitor.counter == 0


def test_drift_is_not_assessable_on_a_narrow_swing_never_zero() -> None:
    monitor = DriftMonitor()
    pts = _points(90 * 60, lambda _t: 0.0, swing=5.0)
    statuses = {s for _ts, s in _run_drift(monitor, pts, every=600.0)}
    assert statuses == {c.DRIFT_NO_BASELINE}
    monitor.restore(LAT0, LON0, "t0")
    _run_drift(monitor, pts, every=600.0)
    assert monitor.status == c.DRIFT_NOT_ASSESSABLE
    assert monitor.drift_m is None


def test_drift_no_false_warning_on_gps_wander() -> None:
    """R4: a steady swing with 2 m wander never drifts 10 m (several seeds, 3 h each)."""
    for seed in range(4):
        rng = random.Random(seed)
        pts = []
        for t, x, y in _wander(seed, 3):
            lat, lon = to_geo(LAT0, LON0, x + rng.gauss(0, 0.3), y)
            pts.append(WindowPoint(t, lat, lon, 3.0, "", "gps"))
        monitor = DriftMonitor()
        statuses = _run_drift(monitor, pts, every=120.0)
        assert c.DRIFT_WARNING not in {s for _t, s in statuses}, seed
        assert monitor.baseline is not None


def test_restore_and_reset() -> None:
    monitor = DriftMonitor()
    monitor.restore(None, None, None)
    assert monitor.status == c.DRIFT_NO_BASELINE
    monitor.restore(1.0, 2.0, "x")
    assert monitor.baseline == (1.0, 2.0) and monitor.status == c.DRIFT_NOT_ASSESSABLE
    monitor.reset()
    assert monitor.baseline is None


def test_has_break() -> None:
    assert has_break("lb") and not has_break("l") and not has_break("")
