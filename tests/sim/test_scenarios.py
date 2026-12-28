"""Pure scenario engine tests."""

from __future__ import annotations

import itertools
import math

import pytest

from custom_components.anchor_alarm.geometry import haversine
from custom_components.anchor_alarm_sim.scenarios import (
    AIS_SCENARIOS,
    LIE,
    SCENARIOS,
    SHOWCASE_HOURS,
    WIND_FROM,
    ScenarioEngine,
    showcase_boats,
    showcase_history,
)

ORIGIN = (36.0, -5.0)


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("speed", [1, 10, 60])
def test_frames_are_deterministic(scenario: str, speed: int) -> None:
    a = [
        (f.wall, f.latitude, f.longitude, f.actions) for f in ScenarioEngine(scenario, ORIGIN, speed).frames()
    ]
    b = [
        (f.wall, f.latitude, f.longitude, f.actions) for f in ScenarioEngine(scenario, ORIGIN, speed).frames()
    ]
    assert a == b
    assert a[0][0] == 0
    assert all(y[0] - x[0] == 1 for x, y in itertools.pairwise(a))


def test_acceleration_compresses_motion_not_realtime_phases() -> None:
    slow = ScenarioEngine("slow_drag", ORIGIN, 1).wall_duration
    fast = ScenarioEngine("slow_drag", ORIGIN, 60).wall_duration
    assert fast < slow / 5
    drop1 = ScenarioEngine("gps_dropout", ORIGIN, 1)
    drop60 = ScenarioEngine("gps_dropout", ORIGIN, 60)
    off1 = sum(1 for f in drop1.frames() if f.latitude is None)
    off60 = sum(1 for f in drop60.frames() if f.latitude is None)
    assert off1 == 90
    assert off60 == 65  # still crosses the 60 s critical deadline on the real clock


def test_drop_and_set_actions_order() -> None:
    actions = [a for f in ScenarioEngine("drop_and_set", ORIGIN, 10).frames() for a in f.actions]
    assert actions == ["drop", "set"]


def test_late_drop_lifts_drops_late_then_sets() -> None:
    frames = list(ScenarioEngine("late_drop", ORIGIN, 60).frames())
    actions = [a for f in frames for a in f.actions]
    assert actions == ["lift", "drop", "set"]
    stop = next(f for f in frames if f.phase == "stop")
    drop = next(f for f in frames if f.actions == ["drop"])
    assert drop.wall - stop.wall == pytest.approx(600, abs=1)  # pressed 10 min after the stop, in real time
    approach = [f for f in frames if f.phase == "approach"]
    assert all(f.state.heading == WIND_FROM and f.state.sog == 2.0 for f in approach)


def test_slow_drag_inside_creeps_in_real_time_inside_the_circle() -> None:
    frames = [f for f in ScenarioEngine("slow_drag_inside", ORIGIN, 60).frames() if f.phase == "creeping"]
    assert all(f.realtime for f in frames)
    assert len(frames) == pytest.approx(900, abs=2)
    assert frames[0].state.distance == pytest.approx(18) and frames[-1].state.distance < 37


def test_centre_drift_moves_the_swing_centre_15_m() -> None:
    by_phase: dict[str, list] = {}
    for frame in ScenarioEngine("centre_drift", ORIGIN, 60).frames():
        by_phase.setdefault(frame.phase, []).append(frame)
    assert all(f.realtime for f in by_phase["centre_moving"])

    def north(frames) -> float:
        return sum(f.state.distance * math.cos(math.radians(f.state.bearing)) for f in frames) / len(frames)

    assert north(by_phase["centre_moved"]) - north(by_phase["swinging"]) == pytest.approx(15, abs=0.5)
    assert max(f.state.distance for f in by_phase["centre_moved"]) < 40


def test_gps_wander_long_covers_48_hours_in_48_minutes_at_60x() -> None:
    frames = [f for f in ScenarioEngine("gps_wander_long", ORIGIN, 60).frames() if f.phase == "wander"]
    assert len(frames) == pytest.approx(48 * 60, abs=2)
    assert frames[-1].model - frames[0].model >= 48 * 3600 - 60
    distances = [haversine(*ORIGIN, f.latitude, f.longitude) for f in frames]
    assert min(distances) > LIE - 12 and max(distances) < LIE + 12


def test_swing_offset_anchor_drops_25_m_off_then_swings_in_real_time() -> None:
    frames = list(ScenarioEngine("swing_offset_anchor", ORIGIN, 60).frames())
    assert [a for f in frames for a in f.actions] == ["drop", "set"]
    drop = next(f for f in frames if f.actions == ["drop"])
    assert haversine(*ORIGIN, drop.latitude, drop.longitude) == pytest.approx(25, abs=2)
    swing = [f for f in frames if f.phase == "swing"]
    assert all(f.realtime for f in swing) and len(swing) >= 12 * 60
    assert all(abs(haversine(*ORIGIN, f.latitude, f.longitude) - LIE) < 3 for f in swing)


def test_stretched_chain_then_short_lock() -> None:
    by_phase: dict[str, list] = {}
    for frame in ScenarioEngine("stretched_chain", ORIGIN, 60).frames():
        by_phase.setdefault(frame.phase, []).append(frame)
    stretched = by_phase["stretched"]
    assert all(f.realtime and f.state.wind_speed > 10 and f.state.heading == WIND_FROM for f in stretched)
    assert len(stretched) >= 10 * 60
    lock = by_phase["short_lock"]
    distances = [haversine(*ORIGIN, f.latitude, f.longitude) for f in lock]
    assert min(distances) > 30 and max(distances) < 47


def test_calm_cluster_stays_in_a_few_metres_in_light_air() -> None:
    frames = [f for f in ScenarioEngine("calm_cluster", ORIGIN, 60).frames() if f.phase == "calm"]
    assert all(f.realtime and f.state.wind_speed < 3 for f in frames)
    distances = [haversine(*ORIGIN, f.latitude, f.longitude) for f in frames]
    assert max(distances) - min(distances) < 12


def test_unknown() -> None:
    with pytest.raises(ValueError):
        ScenarioEngine("nope", ORIGIN)
    with pytest.raises(ValueError):
        ScenarioEngine("calm_swing", ORIGIN, 5)


def _ais_frames(scenario: str):
    return list(ScenarioEngine(scenario, ORIGIN, 60).frames())


def test_ais_scenarios_are_real_time_with_synthetic_targets() -> None:
    for scenario in AIS_SCENARIOS:
        frames = _ais_frames(scenario)
        warm_up = ["warm_up"] if scenario == "ais_showcase" else []
        assert [a for f in frames for a in f.actions] == ["drop", "set", *warm_up]
        ais = [f for f in frames if f.state.ais]
        assert ais and all(f.realtime for f in ais), scenario
        for frame in ais:
            assert all(0 < sim.index < 1000 for sim in frame.state.ais)


def test_ais_crowded_has_200_targets_clear_of_us() -> None:
    frame = next(f for f in _ais_frames("ais_crowded") if f.state.ais)
    sims = frame.state.ais
    assert len(sims) == 200
    assert min(math.hypot(s.north, s.east + LIE) for s in sims) > 45


def test_ais_stale_goes_silent_then_unavailable_then_removed() -> None:
    by_phase: dict[str, list] = {}
    for frame in _ais_frames("ais_stale"):
        by_phase.setdefault(frame.phase, []).append(frame.state.ais)
    assert all(s.report for ais in by_phase["reporting"] for s in ais)
    assert len(by_phase["silent"]) > 10 * 60
    assert not any(s.report for ais in by_phase["silent"] for s in ais)
    assert not any(s.available for ais in by_phase["unavailable"] for s in ais)
    assert all(ais == () for ais in by_phase["removed"])


def test_ais_passing_comes_within_proximity_distance() -> None:
    closest = min(
        math.hypot(s.north, s.east + LIE)
        for f in _ais_frames("ais_passing")
        for s in f.state.ais
        if not s.own
    )
    assert closest == pytest.approx(15, abs=1)


def test_ais_showcase_four_neighbours_swing_with_us_for_hours() -> None:
    frames = [f for f in ScenarioEngine("ais_showcase", ORIGIN, 1).frames() if f.phase == "showcase"]
    assert len(frames) >= SHOWCASE_HOURS * 3600
    first = frames[0].state.ais
    boats = [s for s in first if not s.own]
    assert len(boats) == 4 and any(s.own for s in first)
    # Realistic spacing: neighbours well apart from each other and from our boat.
    spots = [(s.north, s.east) for s in boats] + [(0.0, -LIE)]
    assert min(math.dist(a, b) for a, b in itertools.combinations(spots, 2)) > 40
    # Over the first 20 minutes each boat sweeps a real arc (a track), lingering at its ends (a heatmap).
    window = frames[: 20 * 60]
    for index in range(1, 5):
        path = [next(s for s in f.state.ais if s.index == index) for f in window]
        span = max(
            math.dist((a.north, a.east), (b.north, b.east)) for a, b in itertools.combinations(path[::30], 2)
        )
        assert span > 25, index
        # Bow to the wind: heading follows the shared wind shift.
        assert all(abs(((s.heading - WIND_FROM + 180) % 360) - 180) < 60 for s in path)
    # Our own boat swings too, with the same wind.
    bearings = [f.state.bearing for f in window]
    assert max(bearings) - min(bearings) > 40
    assert all(abs(((f.state.wind_dir - f.state.bearing) % 360) - 180) < 1 for f in window)


def test_ais_showcase_history_replays_the_same_model_before_the_start() -> None:
    rows = showcase_history()
    assert len(rows) == SHOWCASE_HOURS * 60
    times = [t for t, _own, _boats in rows]
    assert times[0] == -SHOWCASE_HOURS * 3600 and times[-1] == -60
    assert all(b - a == 60 for a, b in itertools.pairwise(times))
    # The same deterministic model as the live phase, just earlier, so history joins the live track.
    t, own, boats = rows[-1]
    assert boats == showcase_boats(t)
    assert abs(own["distance"] - LIE) < 3
    assert showcase_history() == rows  # repeatable
    # Only the showcase asks for the warm-up, once, on its first frame.
    first = next(f for f in ScenarioEngine("ais_showcase", ORIGIN, 1).frames() if f.phase == "showcase")
    assert first.actions == ["warm_up"]
    for scenario in SCENARIOS:
        if scenario != "ais_showcase":
            assert all("warm_up" not in f.actions for f in ScenarioEngine(scenario, ORIGIN, 60).frames())
