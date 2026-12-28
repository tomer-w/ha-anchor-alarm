import assert from "node:assert/strict";
import { test } from "node:test";
import {
  STEP_S,
  candidateAt,
  clockTime,
  coverageNote,
  indexToTs,
  initialBearing,
  offsetFrom,
  positionAt,
  sliderRange,
  tsToIndex,
} from "../../custom_components/anchor_alarm/frontend/fixdrop.js";
import { destination } from "../../custom_components/anchor_alarm/frontend/geo.js";

test("fix-drop slider runs in 10 s steps from the first point and ends exactly on the drop time", () => {
  const payload = { coverage: { from_ts: 1003, window_from_ts: 1000, window_to_ts: 1600 }, current_drop_ts: 1600 };
  const range = sliderRange(payload);
  assert.deepEqual(range, { start: 1003, end: 1600, count: 59 });
  assert.equal(indexToTs(range, range.count), 1600);
  assert.equal(indexToTs(range, 0), 1600 - 59 * STEP_S);
  assert.equal(indexToTs(range, 999), 1600);
  assert.equal(tsToIndex(range, 1600), 59);
  assert.equal(tsToIndex(range, 1544), 53);
  assert.equal(tsToIndex(range, 0), 0);
  assert.equal(sliderRange({ coverage: {}, current_drop_ts: null }), null);
});

test("fix-drop slider maps to track bins like the backend: interpolate within 30 s, never across a break", () => {
  const points = [
    [100, 10, 20, ""],
    [110, 10.001, 20.002, "g"],
    [200, 11, 21, ""],
    [210, 12, 22, "b"],
  ];
  assert.deepEqual(positionAt(points, 100), { ts: 100, lat: 10, lon: 20, antenna: false });
  const mid = positionAt(points, 105);
  assert.ok(Math.abs(mid.lat - 10.0005) < 1e-9 && Math.abs(mid.lon - 20.001) < 1e-9);
  assert.equal(mid.antenna, true);
  assert.equal(positionAt(points, 150), null);
  assert.equal(positionAt(points, 205), null);
  assert.equal(positionAt(points, 99), null);
  assert.equal(positionAt(points, 211), null);
  assert.equal(positionAt([], 100), null);
  const dateline = positionAt([[0, 0, 179.9, ""], [10, 0, -179.9, ""]], 5);
  assert.ok(Math.abs(Math.abs(dateline.lon) - 180) < 1e-9);
});

test("fix-drop slider at the drop time shows the current anchor, even with no fix at that moment", () => {
  const payload = {
    coverage: { from_ts: 1000 },
    current_drop_ts: 1100,
    current: { lat: 10, lon: 20 },
    points: [[1000, 9, 19, ""], [1010, 9.1, 19.1, ""]],
  };
  const range = sliderRange(payload);
  assert.equal(positionAt(payload.points, indexToTs(range, range.count)), null);
  assert.deepEqual(candidateAt(payload, range, range.count), {
    ts: 1100, lat: 10, lon: 20, antenna: false, current: true,
  });
  assert.deepEqual(candidateAt(payload, range, 0), { ts: 1000, lat: 9, lon: 19, antenna: false });
  assert.equal(candidateAt({ ...payload, current: null }, range, range.count), null);
});

test("fix-drop text gives distance and bearing from the current anchor", () => {
  const current = { lat: 43.5, lon: 7.1 };
  const [lat, lon] = destination(current.lat, current.lon, 212, 34);
  const { distance, bearing } = offsetFrom(current, { lat, lon });
  assert.ok(Math.abs(distance - 34) < 0.1);
  assert.equal(bearing, 212);
  assert.ok(Math.abs(initialBearing(0, 0, 1, 0)) < 1e-9);
  assert.ok(Math.abs(initialBearing(0, 0, 0, -1) - 270) < 1e-9);
});

test("fix-drop clock time is local HH:MM", () => {
  const ts = Date.UTC(2026, 5, 1, 9, 5, 40) / 1000;
  assert.equal(clockTime(ts, 0), "09:05");
  assert.equal(clockTime(ts, -120), "11:05");
  assert.equal(clockTime(ts, 600), "23:05");
});

test("fix-drop coverage line follows the gap reason", () => {
  const base = { from_ts: 500, window_from_ts: 100, window_to_ts: 900, lift_limited: false };
  assert.deepEqual(coverageNote({ ...base, gap_reason: "restart" }), { key: "fixGapRestart", ts: 500 });
  assert.deepEqual(coverageNote({ ...base, gap_reason: "track_start" }), { key: "fixGapLimit", ts: 500 });
  assert.deepEqual(coverageNote({ ...base, gap_reason: "no_fix" }), { key: "fixGapNoFix", ts: 500 });
  // No gap: the window starts at the 2 h limit, unless the previous Lift bounds it.
  assert.deepEqual(coverageNote({ ...base, gap_reason: null }), { key: "fixGapLimit", ts: 500 });
  assert.equal(coverageNote({ ...base, gap_reason: null, lift_limited: true }), null);
  // No points at all: everything before the drop time is missing.
  assert.deepEqual(coverageNote({ ...base, from_ts: null, gap_reason: "restart" }), { key: "fixGapRestart", ts: 900 });
});
