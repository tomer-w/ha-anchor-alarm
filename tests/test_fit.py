"""Tests for the circle fit and its gates."""

from __future__ import annotations

from dataclasses import replace
import math
import random
import time

import pytest

from custom_components.anchor_alarm import const as c
from custom_components.anchor_alarm.fit import (
    CONFIDENCE_HIGH,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    GATE_ARC_SPAN,
    GATE_OBSERVATION,
    GATE_ORDER,
    GATE_RADIUS,
    GATE_RMS,
    GATE_SAGITTA,
    GATE_SHORT_LOCK,
    GATE_STABILITY,
    CircleFit,
    arc_span,
    centre_spread,
    confidence,
    evaluate_gates,
    first_failing,
    fit_circle,
    gates_pass,
    sagitta,
    short_lock_limit,
    sub_fit_centres,
)

CX, CY, R = 12.0, -7.0, 40.0


def arc(span: float, n: int = 120, r: float = R, sigma: float = 0.0, seed: int = 1, start: float = 30.0):
    rng = random.Random(seed)
    step = span / (n - 1) if span < 360 else 360.0 / n
    pts = []
    for i in range(n):
        a = math.radians(start + i * step)
        pts.append((CX + r * math.cos(a) + rng.gauss(0, sigma), CY + r * math.sin(a) + rng.gauss(0, sigma)))
    return pts


@pytest.mark.parametrize("span", [40.0, 90.0, 360.0])
def test_exact_circle(span: float) -> None:
    fit = fit_circle(arc(span))
    assert fit is not None
    assert fit.cx == pytest.approx(CX, abs=1e-6)
    assert fit.cy == pytest.approx(CY, abs=1e-6)
    assert fit.r == pytest.approx(R, abs=1e-6)
    assert fit.rms == pytest.approx(0.0, abs=1e-6)
    expected = span if span < 360 else 360.0 - 360.0 / 120
    assert fit.arc_span == pytest.approx(expected, abs=1e-6)
    assert fit.sagitta == pytest.approx(sagitta(R, expected))
    assert 1 <= fit.iterations <= c.FIT_MAX_ITERATIONS


@pytest.mark.parametrize(("sigma", "tolerance"), [(1.0, 1.0), (2.0, 1.5), (4.0, 3.0)])
def test_noisy_circle(sigma: float, tolerance: float) -> None:
    for seed in range(5):
        fit = fit_circle(arc(180.0, n=360, sigma=sigma, seed=seed))
        assert fit is not None
        assert math.hypot(fit.cx - CX, fit.cy - CY) < tolerance
        assert fit.r == pytest.approx(R, abs=tolerance)
        assert fit.rms == pytest.approx(sigma, rel=0.25)


def test_degenerate_input() -> None:
    assert fit_circle([]) is None
    assert fit_circle([(0.0, 0.0), (1.0, 1.0)]) is None
    assert fit_circle([(float(i), 0.0) for i in range(20)]) is None
    assert fit_circle([(float(i), 2.0 * i + 1.0) for i in range(20)]) is None
    assert fit_circle([(5.0, 5.0)] * 10) is None
    # zero-weight points don't count towards the minimum
    assert fit_circle(arc(90.0, n=3), [1.0, 1.0, 0.0]) is None


def test_weights() -> None:
    pts = arc(120.0, n=60)
    outliers = [(CX + 10.0 * i, CY + 3.0) for i in range(10)]
    unweighted = fit_circle(pts + outliers)
    weighted = fit_circle(pts + outliers, [1.0] * len(pts) + [1e-6] * len(outliers))
    zero = fit_circle(pts + outliers, [1.0] * len(pts) + [0.0] * len(outliers))
    assert unweighted is not None and weighted is not None and zero is not None
    err = math.hypot(unweighted.cx - CX, unweighted.cy - CY)
    assert err > 1.0
    assert math.hypot(weighted.cx - CX, weighted.cy - CY) < 0.01
    assert zero.n == len(pts)
    assert math.hypot(zero.cx - CX, zero.cy - CY) < 1e-6


def test_arc_span_and_sagitta() -> None:
    assert arc_span([1.0], [0.0], 0.0, 0.0) == 0.0
    assert arc_span([1.0, 0.0, -1.0], [0.0, 1.0, 0.0], 0.0, 0.0) == pytest.approx(180.0)
    # the gap across 0° counts as the largest gap
    assert arc_span([1.0, 1.0], [-0.1, 0.1], 0.0, 0.0) == pytest.approx(11.42, abs=0.01)
    assert sagitta(40.0, 90.0) == pytest.approx(40.0 * (1 - math.cos(math.radians(45))))
    assert sagitta(40.0, 200.0) == 40.0


BASE = CircleFit(0.0, 0.0, 40.0, 1.0, 90.0, sagitta(40.0, 90.0), 100, 1)
BASE_ARGS = {"observation_s": 900.0, "bow_offset": 2.0, "rode": 60.0, "centre_spread_m": 1.0}


def test_all_gates_pass_with_high_confidence() -> None:
    gates = evaluate_gates(BASE, **BASE_ARGS)
    assert set(gates) == set(GATE_ORDER)
    assert gates_pass(gates)
    assert first_failing(gates) is None
    score, level = confidence(gates)
    assert score == pytest.approx(0.5)  # observation: (900 - 600) / 600
    assert level == CONFIDENCE_HIGH
    assert all(g.margin <= 1.0 for g in gates.values())
    assert gates[GATE_SHORT_LOCK].limit == pytest.approx(17.0)


@pytest.mark.parametrize(
    ("gate", "fit_changes", "arg_changes"),
    [
        (GATE_OBSERVATION, {}, {"observation_s": 540.0}),
        (GATE_ARC_SPAN, {"arc_span": 30.0}, {}),
        (GATE_RMS, {"rms": 4.5, "sagitta": 40.0}, {}),
        (GATE_SAGITTA, {"sagitta": 2.5}, {}),
        (GATE_RADIUS, {"r": 300.0, "sagitta": 300.0}, {}),
        (GATE_RADIUS, {"r": 7.0, "sagitta": 7.0}, {"rode": 4.0, "bow_offset": 0.0}),
        (GATE_SHORT_LOCK, {}, {"rode": 200.0}),
        (GATE_STABILITY, {}, {"centre_spread_m": 3.5}),
    ],
)
def test_each_gate_fails_on_its_own(gate: str, fit_changes: dict, arg_changes: dict) -> None:
    gates = evaluate_gates(replace(BASE, **fit_changes), **{**BASE_ARGS, **arg_changes})
    failing = [name for name, g in gates.items() if not g.passed]
    assert failing == [gate]
    assert gates[gate].margin < 0
    assert first_failing(gates).name == gate
    assert confidence(gates)[1] == CONFIDENCE_LOW


def test_confidence_levels_and_short_lock_without_rode() -> None:
    assert confidence(evaluate_gates(BASE, **{**BASE_ARGS, "observation_s": 780.0}))[1] == CONFIDENCE_MEDIUM
    assert confidence(evaluate_gates(BASE, **{**BASE_ARGS, "observation_s": 660.0}))[1] == CONFIDENCE_LOW
    assert confidence({})[1] == CONFIDENCE_LOW
    assert short_lock_limit(2.0, None) == c.FIT_SHORT_LOCK_UNKNOWN_RODE_M
    gates = evaluate_gates(replace(BASE, r=25.0), **{**BASE_ARGS, "rode": None})
    assert not gates[GATE_SHORT_LOCK].passed
    assert GATE_STABILITY not in evaluate_gates(BASE, observation_s=900.0)


def _timed_samples(sigma: float = 2.0):
    rng = random.Random(7)
    samples = []
    for i in range(360):
        a = math.radians(20 + 120 * math.sin(i / 60))
        x = CX + R * math.cos(a) + rng.gauss(0, sigma)
        y = CY + R * math.sin(a) + rng.gauss(0, sigma)
        samples.append((i * 10.0, x, y, 1.0))
    return samples


def test_sub_fit_centres_and_spread() -> None:
    samples = _timed_samples()
    centres = sub_fit_centres(samples, samples[-1][0])
    assert len(centres) == len(c.FIT_SUB_FIT_OFFSETS_S)
    assert centre_spread(centres) < c.FIT_STABILITY_M
    assert centre_spread([(0.0, 0.0), (0.0, 1.0), (4.0, 0.0)]) == pytest.approx(math.hypot(4.0, 1.0))
    assert centre_spread([(0.0, 0.0), None]) == math.inf
    assert centre_spread([(0.0, 0.0)]) == math.inf
    assert sub_fit_centres(samples[:2], samples[1][0]) == [None] * 4


def test_runtime_bound() -> None:
    samples = _timed_samples()
    end = samples[-1][0]
    best = math.inf
    for _ in range(5):
        start = time.perf_counter()
        centres = sub_fit_centres(samples, end)
        best = min(best, time.perf_counter() - start)
    assert all(p is not None for p in centres)
    assert best < 0.020
