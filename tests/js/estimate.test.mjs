import assert from "node:assert/strict";
import { test } from "node:test";
import { REASONS, describe, overlay, resolveVars, secondsLeft } from "../../custom_components/anchor_alarm/frontend/estimate.js";
import { STRINGS, translate } from "../../custom_components/anchor_alarm/frontend/i18n.js";

const OK = {
  status: "ok",
  method: "swing_fit",
  latitude: 36.0001,
  longitude: -5.0002,
  distance_m: 21.4,
  bearing: 268,
  radius_m: 24.1,
  confidence: "high",
  reasons: [],
  proposal_id: "abc",
  expires_in: 300,
  current: { lat: 36.0, lon: -4.9999 },
};

const text = (line, lang = "en") =>
  translate(lang, line.key, resolveVars(line.vars, (k) => translate(lang, k), (m) => `${Math.round(m)} m`));

test("an ok swing fit reads method, distance, bearing, radius and confidence", () => {
  const d = describe(OK);
  assert.equal(d.kind, "ok");
  assert.ok(d.canApply);
  assert.deepEqual(d.lines.map((l) => text(l)), [
    "From the swing: anchor 21 m at 268° from the alarm centre.",
    "Swing radius 24 m.",
    "Confidence: high.",
    STRINGS.en.estimateNote,
  ]);
  assert.deepEqual(overlay(OK), { lat: 36.0001, lon: -5.0002, circle: 24.1, current: OK.current });
});

test("a stretched chain shows the reach and draws no circle", () => {
  const r = { ...OK, method: "stretched_chain", radius_m: undefined, reach_m: 39.7, confidence: "medium" };
  const lines = describe(r).lines.map((l) => text(l));
  assert.equal(lines[0], "From the stretched chain: anchor 21 m at 268° from the alarm centre.");
  assert.equal(lines[1], "Chain reach 40 m.");
  assert.equal(lines[2], "Confidence: medium.");
  assert.equal(overlay(r).circle, null);
});

test("not enough data lists every reason in words", () => {
  const r = { status: "not_enough_data", method: null, reasons: ["observation", "wind_too_light"], observation_min: 6.5 };
  const d = describe(r);
  assert.equal(d.kind, "none");
  assert.deepEqual(d.lines.map((l) => text(l)), [
    STRINGS.en.estimateNotEnough,
    "The swing has been watched for 6.5 min; 10 min are needed.",
    "Stretched chain: the wind is under 10 kn.",
  ]);
  assert.equal(overlay(r), null);
  // An unknown reason still reads as words.
  assert.equal(describe({ status: "not_enough_data", reasons: ["new_gate"] }).lines[1].key, "estimateReason_degenerate");
});

test("a suspected drag shows the warning only, without Apply or a marker", () => {
  const r = { status: "drag_suspected", method: null, reasons: ["drag_trend"] };
  const d = describe(r);
  assert.equal(d.kind, "drag");
  assert.equal(d.canApply, undefined);
  assert.deepEqual(d.lines.map((l) => text(l)), ["The boat may be dragging. Check the anchor; don't re-centre the alarm."]);
  assert.equal(overlay(r), null);
});

test("every reason and method has words in every language", () => {
  for (const lang of Object.keys(STRINGS)) {
    for (const r of REASONS) assert.ok(STRINGS[lang][`estimateReason_${r}`], `${lang} ${r}`);
    for (const m of ["swing_fit", "stretched_chain"]) assert.ok(STRINGS[lang][`estimateMethod_${m}`], `${lang} ${m}`);
  }
});

test("a proposal counts down and never goes negative", () => {
  assert.equal(secondsLeft(OK, 1000, 1000), 300);
  assert.equal(secondsLeft(OK, 1000, 61000), 240);
  assert.equal(secondsLeft(OK, 1000, 1000 + 400000), 0);
  assert.equal(secondsLeft({ status: "not_enough_data" }, 0, 0), 0);
});
