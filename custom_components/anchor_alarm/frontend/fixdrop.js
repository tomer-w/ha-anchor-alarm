// Pure helpers for the "Fix anchor position" time slider (anchor_alarm/track_window).
// Window points are [ts, lat, lon, flags]; flags hold "b" (track break) and "g" (antenna position).
const { haversine } = await import(`./geo.js${new URL(import.meta.url).search}`);

export const STEP_S = 10;
// Same rule as the backend (track.interpolate): both neighbours within 30 s, no break between them.
export const INTERP_MAX_S = 30;

// Slider range: from the first window point (or the window start) to the current drop time, which
// is always the last step so the slider opens on "no change".
export function sliderRange(payload) {
  const cov = payload.coverage || {};
  const end = payload.current_drop_ts ?? cov.window_to_ts;
  let start = cov.from_ts ?? cov.window_from_ts ?? end;
  if (start === null || start === undefined || end === null || end === undefined) return null;
  start = Math.min(start, end);
  return { start, end, count: Math.floor((end - start) / STEP_S) };
}

export function indexToTs(range, index) {
  const i = Math.max(0, Math.min(range.count, Math.round(index)));
  return range.end - (range.count - i) * STEP_S;
}

export function tsToIndex(range, ts) {
  return Math.max(0, Math.min(range.count, Math.round(range.count - (range.end - ts) / STEP_S)));
}

export function positionAt(points, ts) {
  if (!points || !points.length) return null;
  let lo = 0;
  let hi = points.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] < ts) lo = mid + 1;
    else hi = mid;
  }
  if (lo < points.length && points[lo][0] === ts) {
    const p = points[lo];
    return { ts, lat: p[1], lon: p[2], antenna: p[3].includes("g") };
  }
  if (lo === 0 || lo === points.length) return null;
  const a = points[lo - 1];
  const b = points[lo];
  if (ts - a[0] > INTERP_MAX_S || b[0] - ts > INTERP_MAX_S || b[3].includes("b")) return null;
  const f = (ts - a[0]) / (b[0] - a[0]);
  let dlon = b[2] - a[2];
  if (dlon > 180) dlon -= 360;
  else if (dlon < -180) dlon += 360;
  return {
    ts,
    lat: a[1] + f * (b[1] - a[1]),
    lon: a[2] + f * dlon,
    antenna: a[3].includes("g") || b[3].includes("g"),
  };
}

// The anchor candidate for a slider step. The last step is the current drop time: the current
// anchor itself (the track may have no fix at that exact moment), so nothing would change.
export function candidateAt(payload, range, index) {
  if (!payload || !range) return null;
  if (index >= range.count && payload.current) {
    return { ts: range.end, lat: payload.current.lat, lon: payload.current.lon, antenna: false, current: true };
  }
  return positionAt(payload.points, indexToTs(range, index));
}

export function initialBearing(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180;
  const p1 = lat1 * rad;
  const p2 = lat2 * rad;
  const dl = (lon2 - lon1) * rad;
  const y = Math.sin(dl) * Math.cos(p2);
  const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
  return ((Math.atan2(y, x) / rad) % 360 + 360) % 360;
}

// Distance and bearing of the candidate point as seen from the current anchor.
export function offsetFrom(current, pos) {
  return {
    distance: haversine(current.lat, current.lon, pos.lat, pos.lon),
    bearing: Math.round(initialBearing(current.lat, current.lon, pos.lat, pos.lon)) % 360,
  };
}

// Local clock time HH:MM; offsetMinutes follows Date.getTimezoneOffset (minutes behind UTC).
export function clockTime(ts, offsetMinutes) {
  const date = new Date(ts * 1000);
  const off = offsetMinutes ?? date.getTimezoneOffset();
  const local = new Date(ts * 1000 - off * 60000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(local.getUTCHours())}:${pad(local.getUTCMinutes())}`;
}

// The coverage line under the slider: why there are no positions before the first one.
export function coverageNote(coverage) {
  if (!coverage) return null;
  const ts = coverage.from_ts ?? coverage.window_to_ts;
  if (ts === null || ts === undefined) return null;
  switch (coverage.gap_reason) {
    case "restart":
      return { key: "fixGapRestart", ts };
    case "track_start":
      return { key: "fixGapLimit", ts };
    case "no_fix":
      return { key: "fixGapNoFix", ts };
    default:
      return coverage.lift_limited || coverage.from_ts === null ? null : { key: "fixGapLimit", ts };
  }
}
