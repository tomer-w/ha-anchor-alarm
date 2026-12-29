import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { CardTimers } from "../../custom_components/anchor_alarm/frontend/lifecycle.js";

// Fake timers: run what is due when the test advances the clock.
function fakeClock() {
  let now = 0;
  let next = 1;
  const timers = new Map();
  const add = (fn, ms, repeat) => {
    const id = next++;
    timers.set(id, { fn, at: now + ms, ms, repeat });
    return id;
  };
  const clock = {
    setInterval: (fn, ms) => add(fn, ms, true),
    setTimeout: (fn, ms) => add(fn, ms, false),
    clearInterval: (id) => timers.delete(id),
    clearTimeout: (id) => timers.delete(id),
  };
  return {
    clock,
    timers,
    now: () => now,
    async advance(ms) {
      const end = now + ms;
      for (;;) {
        const due = [...timers.entries()].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        const [id, t] = due;
        now = t.at;
        if (t.repeat) t.at += t.ms;
        else timers.delete(id);
        t.fn();
        await new Promise((r) => setImmediate(r));
      }
      now = end;
    },
  };
}

const POLL = 5000;
const TOKEN = 20 * 60 * 1000;

function setup() {
  const fake = fakeClock();
  const calls = { poll: 0, token: 0 };
  const timers = new CardTimers({
    poll: () => calls.poll++,
    refreshToken: async () => calls.token++,
    pollMs: POLL,
    tokenMs: TOKEN,
    now: fake.now,
    clock: fake.clock,
  });
  return { fake, calls, timers };
}

test("a disconnected map card keeps no poll or token timer; reconnecting restarts both", async () => {
  const { fake, calls, timers } = setup();
  timers.connect();
  timers.tokenReceived();
  await fake.advance(TOKEN);
  assert.equal(calls.token, 1);
  assert.equal(calls.poll, TOKEN / POLL);
  timers.disconnect();
  assert.equal(timers.active, false);
  assert.equal(fake.timers.size, 0);
  await fake.advance(30 * 24 * 3600 * 1000); // weeks on a wall panel, card off the page
  assert.equal(calls.token, 1);
  assert.equal(calls.poll, TOKEN / POLL);
  // Back on the page: the token expired meanwhile, so it is renewed at once; polling resumes.
  timers.connect();
  assert.equal(timers.active, true);
  await fake.advance(0);
  assert.equal(calls.token, 2);
  await fake.advance(POLL);
  assert.equal(calls.poll, TOKEN / POLL + 1);
  await fake.advance(TOKEN);
  assert.equal(calls.token, 3);
});

test("reconnecting before the token is due waits for the rest of its period", async () => {
  const { fake, calls, timers } = setup();
  timers.connect();
  timers.tokenReceived();
  await fake.advance(5 * 60 * 1000);
  timers.disconnect();
  await fake.advance(5 * 60 * 1000);
  timers.connect();
  await fake.advance(TOKEN - 10 * 60 * 1000 - 1);
  assert.equal(calls.token, 0);
  await fake.advance(1);
  assert.equal(calls.token, 1);
  // Connecting twice never doubles the poll.
  timers.connect();
  assert.equal([...fake.timers.values()].filter((t) => t.repeat).length, 1);
});

test("a failed renewal keeps trying a period later, and a disconnect mid-renewal stops it", async () => {
  const fake = fakeClock();
  let tries = 0;
  let release;
  const timers = new CardTimers({
    poll: () => {},
    refreshToken: () => {
      tries++;
      return new Promise((_resolve, reject) => {
        release = () => reject(new Error("offline"));
      });
    },
    pollMs: POLL,
    tokenMs: TOKEN,
    now: fake.now,
    clock: fake.clock,
  });
  timers.connect();
  timers.tokenReceived();
  await fake.advance(TOKEN);
  assert.equal(tries, 1);
  release();
  await new Promise((r) => setImmediate(r));
  await fake.advance(TOKEN);
  assert.equal(tries, 2);
  timers.disconnect();
  release();
  await new Promise((r) => setImmediate(r));
  assert.equal(timers.active, false);
});

test("a failed renewal never counts as a fresh token: reconnecting renews the stale token at once", async () => {
  const fake = fakeClock();
  let tries = 0;
  let fail = true;
  const timers = new CardTimers({
    poll: () => {},
    refreshToken: async () => {
      tries++;
      if (fail) throw new Error("offline");
    },
    pollMs: POLL,
    tokenMs: TOKEN,
    now: fake.now,
    clock: fake.clock,
  });
  timers.connect();
  timers.tokenReceived();
  await fake.advance(TOKEN);
  assert.equal(tries, 1);
  assert.equal(timers.tokenAt, 0, "the last good token's time is kept");
  timers.disconnect();
  await fake.advance(60 * 1000);
  fail = false;
  timers.connect();
  await fake.advance(0);
  assert.equal(tries, 2, "retried at once, not a new 20 minutes after the failure");
  assert.equal(timers.tokenAt, TOKEN + 60 * 1000);
  await fake.advance(TOKEN - 1);
  assert.equal(tries, 2);
  await fake.advance(1);
  assert.equal(tries, 3);
});

test("the map card hands its poll and token renewal to CardTimers and stops them on disconnect", () => {
  const src = readFileSync(new URL("../../custom_components/anchor_alarm/frontend/map-card.js", import.meta.url), "utf8");
  assert.doesNotMatch(src, /setInterval\(/, "no timer of its own outside CardTimers");
  const body = (name) => src.slice(src.indexOf(`\n  ${name}() {`), src.indexOf("\n  }\n", src.indexOf(`\n  ${name}() {`)));
  const off = body("disconnected");
  for (const needle of ["this.timers.disconnect()", "clearTimeout(this.pendingTimer)", "cancelAnimationFrame", "resizeObserver.disconnect()"]) {
    assert.ok(off.includes(needle), `disconnected() calls ${needle}`);
  }
  const on = body("connected");
  for (const needle of ["this.timers.connect()", "resizeObserver.observe"]) {
    assert.ok(on.includes(needle), `connected() calls ${needle}`);
  }
  assert.match(src, /trackResize: false/, "no window resize listener keeps a detached map alive");
});
