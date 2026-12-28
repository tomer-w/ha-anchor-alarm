// Pure helpers for "Check anchor position" (anchor_alarm/estimate_anchor).
// The result says ok (with a proposal), not_enough_data (with reasons) or drag_suspected.
export const METHODS = ["swing_fit", "stretched_chain"];
export const LEVELS = ["high", "medium", "low"];
export const REASONS = [
  "observation",
  "arc_span",
  "rms",
  "sagitta",
  "radius",
  "short_lock",
  "stability",
  "no_track",
  "degenerate",
  "no_wind_sensor",
  "no_heading",
  "rode_unknown",
  "no_wind_data",
  "wind_too_light",
  "wind_off_bow",
  "projection_unstable",
];

// Lines to show, as i18n keys and vars. Lengths are metres: the card formats them.
export function describe(result) {
  if (!result) return null;
  if (result.status === "drag_suspected") return { kind: "drag", lines: [{ key: "estimateDrag" }] };
  if (result.status !== "ok") {
    const reasons = [...new Set((result.reasons || []).map((r) => (REASONS.includes(r) ? r : "degenerate")))];
    return {
      kind: "none",
      lines: [
        { key: "estimateNotEnough" },
        ...reasons.map((r) => ({
          key: `estimateReason_${r}`,
          vars: r === "observation" ? { minutes: result.observation_min ?? 0 } : {},
        })),
      ],
    };
  }
  const method = METHODS.includes(result.method) ? result.method : "swing_fit";
  const swing = method === "swing_fit";
  const level = LEVELS.includes(result.confidence) ? result.confidence : "low";
  return {
    kind: "ok",
    canApply: !!result.proposal_id,
    lines: [
      {
        key: "estimateResult",
        vars: { method: { key: `estimateMethod_${method}` }, distance: { length: result.distance_m }, bearing: result.bearing ?? "?" },
      },
      { key: swing ? "estimateRadius" : "estimateReach", vars: { length: { length: swing ? result.radius_m : result.reach_m } } },
      { key: "estimateConfidence", vars: { level: { key: `estimateConfidence_${level}` } } },
      { key: "estimateNote" },
    ],
  };
}

// What to draw: the proposed anchor, the fitted swing circle (circle fit only) and the current centre.
export function overlay(result) {
  if (!result || result.status !== "ok" || result.latitude == null || result.longitude == null) return null;
  const swing = result.method === "swing_fit";
  return {
    lat: result.latitude,
    lon: result.longitude,
    circle: swing && result.radius_m > 0 ? result.radius_m : null,
    current: result.current && result.current.lat != null ? result.current : null,
  };
}

// Seconds left on a proposal received at ``receivedMs`` (client clock), never negative.
export function secondsLeft(result, receivedMs, nowMs) {
  if (!result || !result.expires_in) return 0;
  return Math.max(0, Math.round(result.expires_in - (nowMs - receivedMs) / 1000));
}

// Turn a line's vars into text: {key} is translated, {length} formatted by the card.
export function resolveVars(vars, t, formatLength) {
  const out = {};
  for (const [name, value] of Object.entries(vars || {})) {
    if (value && typeof value === "object" && "key" in value) out[name] = t(value.key);
    else if (value && typeof value === "object" && "length" in value) out[name] = value.length == null ? "?" : formatLength(value.length);
    else out[name] = value;
  }
  return out;
}
