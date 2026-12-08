/**
 * W68: live Jito tip floor for sol_jito_bot. Offline only: fake fetch, injected monotonic clock and injected timer.
 * Covers: fresh live floors are used; missing / failed / malformed / stale reads fall back to the fixed env floors with the
 * reason; a live floor above the caps is still capped (5 SOL, SOL_JITO_MAX_TIP_LAMPORTS, share-of-profit, profit floor);
 * the scan (hot path) never awaits or triggers the fetch; status reports the floor source.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  JITO_TIP_FLOOR_URL,
  MAX_SANE_LIVE_TIP_FLOOR_LAMPORTS,
  createLiveTipFloorFeed,
  parseJitoTipFloorBody,
  readLiveTipFloorFlag,
  solLiteralToLamports,
} from "../../jito_tip_floor_feed.mjs";
import { buildRunnerTipFloorFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { DEFAULT_FLASH_MAX_TIP_LAMPORTS, calibrateFlashArbTipLamports } from "../../sol_live_executor.mjs";

const FIXED = Object.freeze({ tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n });
// Shape of Jito's public tip_floor response (values in SOL, with float noise in the raw literals).
const JITO_BODY =
  '[{"time":"2026-12-06T00:00:00Z","landed_tips_25th_percentile":6.001e-06,"landed_tips_50th_percentile":1e-05,' +
  '"landed_tips_75th_percentile":3.6196500000000005e-05,"landed_tips_95th_percentile":0.0014479055000000002,' +
  '"landed_tips_99th_percentile":0.010007999,"ema_landed_tips_50th_percentile":1.0752e-05}]';
const LIVE = Object.freeze({ tipFloorP50Lamports: 10_000n, tipFloorP75Lamports: 36_197n, tipFloorP95Lamports: 1_447_906n });
// #822 r4: an unconfirmed live floor never raises a bid above the fixed floor: P95 1,447,906 is used as the fixed 250,000
const LIVE_USED = Object.freeze({ ...LIVE, tipFloorP95Lamports: 250_000n });
const NOW_ISO = "2026-12-06T00:00:00Z";
const body = (p50, p75, p95, time = NOW_ISO) =>
  `[{"time":${JSON.stringify(time)},"landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;

function harness({ responses = [JITO_BODY], maxAgeMs = 60_000, nowMs = () => Date.parse(NOW_ISO), maxJumpRatio, maxRaiseRatio } = {}) {
  const clock = { mono: 1_000 };
  const calls = [];
  const timers = [];
  const queue = [...responses];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    const next = queue.length > 1 ? queue.shift() : queue[0];
    if (next instanceof Error) throw next;
    if (next && typeof next === "object") return next;
    return { ok: true, status: 200, text: async () => next };
  };
  const feed = createLiveTipFloorFeed({
    fetchImpl,
    maxAgeMs,
    monoNowMs: () => clock.mono,
    nowMs,
    ...(maxJumpRatio !== undefined ? { maxJumpRatio } : {}),
    ...(maxRaiseRatio !== undefined ? { maxRaiseRatio } : {}),
    setIntervalFn: (fn, ms) => {
      const t = { fn, ms, cleared: false };
      timers.push(t);
      return t;
    },
    clearIntervalFn: (t) => {
      t.cleared = true;
    },
  });
  return { clock, calls, timers, feed };
}

function tmp(t, prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// =============================================================================
// Strict parsing
// =============================================================================

test("parse: raw SOL literals become exact integer lamports (ceiling), no float rounding", () => {
  assert.deepEqual(parseJitoTipFloorBody(JITO_BODY), LIVE);
  assert.equal(solLiteralToLamports("1e-05"), 10_000n);
  assert.equal(solLiteralToLamports("0.0000000001"), 1n, "sub-lamport rounds up, never to 0");
  assert.equal(solLiteralToLamports("1"), 1_000_000_000n);
  for (const bad of ["-1e-05", "NaN", "Infinity", "", "1e-05 ", "0x10", "1,5", null, undefined, 1e-5]) {
    assert.throws(() => solLiteralToLamports(bad), RangeError, `rejects ${JSON.stringify(bad)}`);
  }
});

test("parse: malformed, negative, zero, absurd, non-monotonic or oversized bodies are refused", () => {
  const bad = [
    "not json",
    "{}",
    "[]",
    "[null]",
    "[[1,2,3]]",
    body("NaN", "1e-05", "1e-05"),
    body("-1e-05", "1e-05", "1e-05"),
    body("0", "1e-05", "1e-05"),
    body("1e-05", "1e-05", "2"), // 2 SOL P95 > 1 SOL sanity bound
    body("1e-04", "1e-05", "1e-03"), // P50 > P75
    body('"abc"', "1e-05", "1e-05"),
    '[{"time":"2026-12-06T00:00:00Z","landed_tips_50th_percentile":1e-05,"landed_tips_75th_percentile":2e-05}]', // missing P95
    '[{"landed_tips_50th_percentile":1e-05,"landed_tips_75th_percentile":2e-05,"landed_tips_95th_percentile":3e-05}]', // missing time
    body("1e-05", "2e-05", "3e-05", "not-a-date"),
    `[{"landed_tips_50th_percentile":1e-05,"pad":"${"x".repeat(70_000)}"}]`,
  ];
  for (const b of bad) assert.throws(() => parseJitoTipFloorBody(b), `refuses ${b.slice(0, 60)}`);
  assert.equal(parseJitoTipFloorBody(body("1", "1", "1")).tipFloorP95Lamports, MAX_SANE_LIVE_TIP_FLOOR_LAMPORTS, "1 SOL is the inclusive bound");
});

test("flag: SOL_JITO_LIVE_TIP_FLOOR is off by default, '1' turns it on, anything else is a config error", () => {
  assert.equal(readLiveTipFloorFlag({}), false);
  assert.equal(readLiveTipFloorFlag({ SOL_JITO_LIVE_TIP_FLOOR: "0" }), false);
  assert.equal(readLiveTipFloorFlag({ SOL_JITO_LIVE_TIP_FLOOR: "1" }), true);
  for (const v of ["true", "yes", "2", "on"]) assert.throws(() => readLiveTipFloorFlag({ SOL_JITO_LIVE_TIP_FLOOR: v }), RangeError);
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR: "1", SOL_JITO_LIVE_TIP_FLOOR_MAX_AGE_MS: "30000" });
  assert.deepEqual(cfg.liveTipFloor, { enabled: true, maxAgeMs: 30_000, refreshMs: 10_000 });
  assert.equal(loadRunnerConfig({}).liveTipFloor.enabled, false);
  assert.throws(() => loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR: "maybe" }), RangeError);
  assert.throws(() => loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR_MAX_AGE_MS: "5" }), RangeError);
});

// =============================================================================
// Feed: live when fresh, fixed fallback with reason otherwise
// =============================================================================

test("feed: a fresh live read is used; it ages out to fixed after maxAgeMs on the injected monotonic clock", async () => {
  const h = harness();
  assert.deepEqual(h.feed.resolve(FIXED).status.reason, "NO_LIVE_READ_YET");
  assert.deepEqual(h.feed.resolve(FIXED).floors, FIXED);
  await h.feed.refresh();
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, JITO_TIP_FLOOR_URL);
  assert.equal(h.calls[0].init.method, "GET");
  assert.equal(h.calls[0].init.redirect, "error");
  let r = h.feed.resolve(FIXED);
  assert.equal(r.status.source, "live");
  assert.equal(r.status.reason, "FRESH_CAPPED_AT_FIXED");
  assert.deepEqual(r.floors, LIVE_USED);
  h.clock.mono += 60_000;
  r = h.feed.resolve(FIXED);
  assert.equal(r.status.source, "live", "exactly maxAgeMs old is still fresh");
  assert.equal(r.status.ageMs, 60_000);
  h.clock.mono += 1;
  r = h.feed.resolve(FIXED);
  assert.equal(r.status.source, "fixed_fallback");
  assert.equal(r.status.reason, "LIVE_READ_STALE");
  assert.deepEqual(r.floors, FIXED);
  h.clock.mono -= 120_000; // clock went backwards: fail closed to fixed
  assert.equal(h.feed.resolve(FIXED).status.source, "fixed_fallback");
});

test("feed: failed and malformed reads fall back to fixed with the reason; a failure never refreshes the age", async () => {
  const failed = harness({ responses: [new Error("ECONNRESET")] });
  await failed.feed.refresh();
  assert.deepEqual(failed.feed.resolve(FIXED), {
    floors: FIXED,
    status: { source: "fixed_fallback", reason: "LIVE_READ_FAILED", ageMs: null, maxAgeMs: 60_000, lastError: "LIVE_READ_FAILED", reads: 0, failures: 1 },
  });
  const http = harness({ responses: [{ ok: false, status: 503, text: async () => JITO_BODY }] });
  await http.feed.refresh();
  assert.equal(http.feed.resolve(FIXED).status.reason, "LIVE_READ_FAILED");
  const malformed = harness({ responses: [body("NaN", "1e-05", "1e-05")] });
  await malformed.feed.refresh();
  assert.equal(malformed.feed.resolve(FIXED).status.reason, "LIVE_READ_MALFORMED");
  assert.deepEqual(malformed.feed.resolve(FIXED).floors, FIXED);

  // Good read, then failures: the last good floor stays live only until it ages out.
  const h = harness({ responses: [JITO_BODY, new Error("down")] });
  await h.feed.refresh();
  h.clock.mono += 30_000;
  await h.feed.refresh();
  let r = h.feed.resolve(FIXED);
  assert.equal(r.status.source, "live");
  assert.equal(r.status.lastError, "LIVE_READ_FAILED");
  assert.equal(r.status.ageMs, 30_000, "the failed read did not move the age");
  h.clock.mono += 30_001;
  r = h.feed.resolve(FIXED);
  assert.equal(r.status.source, "fixed_fallback");
  assert.equal(r.status.reason, "LIVE_READ_STALE");
});

test("feed: disabled feed never fetches; start() refreshes on the injected timer, single-flight; stop() clears it", async () => {
  let fetched = 0;
  const off = createLiveTipFloorFeed({ enabled: false, fetchImpl: async () => { fetched += 1; }, setIntervalFn: () => assert.fail("no timer") });
  off.start();
  await off.refresh();
  assert.equal(fetched, 0);
  assert.equal(off.resolve(FIXED).status.reason, "LIVE_TIP_FLOOR_DISABLED");

  let release;
  const pending = new Promise((r) => { release = r; });
  const h = harness({ responses: [{ ok: true, text: () => pending }] });
  h.feed.start();
  h.feed.start(); // idempotent
  assert.equal(h.timers.length, 1);
  assert.equal(h.timers[0].ms, 10_000);
  assert.equal(h.calls.length, 1, "start() kicks one immediate background read");
  h.timers[0].fn();
  h.timers[0].fn();
  assert.equal(h.calls.length, 1, "ticks while a read is in flight do not stack fetches");
  release(JITO_BODY);
  await h.feed.refresh(); // joins the in-flight read
  assert.equal(h.feed.resolve(FIXED).status.source, "live");
  h.feed.stop();
  assert.equal(h.timers[0].cleared, true);
  assert.throws(() => createLiveTipFloorFeed({ endpoint: "http://example.com/tip" }), RangeError, "https only");
  assert.throws(() => createLiveTipFloorFeed({ maxAgeMs: 0 }), RangeError);
});

// =============================================================================
// Caps are applied after the live floor, unchanged
// =============================================================================

test("caps: a live floor far above the caps is still capped by SOL_JITO_MAX_TIP_LAMPORTS, the share cap and the profit floor", async () => {
  // 0.9 / 0.95 / 1 SOL floors: sane but huge. Both live-floor bounds are off here (maxJumpRatio / maxRaiseRatio null) so the
  // downstream caps are what is tested; with the defaults the same read never reaches them (see the #822 r4 tests).
  const h = harness({ responses: [body("0.9", "0.95", "1")], maxJumpRatio: null, maxRaiseRatio: null });
  await h.feed.refresh();
  const { floors, status } = h.feed.resolve(FIXED);
  assert.equal(status.source, "live");
  const minNet = 50_000n;

  // Absolute tip cap (SOL_JITO_MAX_TIP_LAMPORTS).
  const capped = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: 1_000_000_000n, minNetProfitLamports: minNet, maxTipLamports: 2_000_000n, ...floors });
  assert.equal(capped.ok, true);
  assert.equal(capped.tipLamports, 2_000_000n);
  // Max-share cap (PR #748 P1-3: the 0.95 SOL floor lifts the bid past the 50% target share, to 75% of the surplus at most).
  const share = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: 2_000_000n, minNetProfitLamports: minNet, ...floors });
  assert.equal(share.ok, true);
  assert.equal(share.tipLamports, 1_462_500n);
  assert.equal(share.belowFloor, true);
  assert.ok(share.netProfitAfterTipLamports >= minNet);
  // 5 SOL hard cap on a whale edge.
  const whale = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: 100_000_000_000n, minNetProfitLamports: minNet, ...floors });
  assert.equal(whale.tipLamports, DEFAULT_FLASH_MAX_TIP_LAMPORTS);
  // Profit floor: an edge too thin for minNet + the static minimum tip is refused whatever the floor.
  const thin = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: 50_500n, minNetProfitLamports: minNet, ...floors });
  assert.equal(thin.ok, false);
  assert.equal(thin.reason, "PROFIT_BELOW_MIN_NET_AND_TIP");
  // Same inputs with the fixed floors give the same caps (the floor never lifts a tip past them).
  assert.equal(calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: 2_000_000n, minNetProfitLamports: minNet, ...FIXED }).tipLamports <= 975_000n, true);
});

// =============================================================================
// Hot path: the scan reads the cache only, and reports the source
// =============================================================================

function fakeLive(captured) {
  return {
    liveTriangularEnabled: false,
    async runCycle({ jitoConfig }) {
      captured.push(jitoConfig);
      return { candidates: 0, submitted: 0, results: [], reconciled: null };
    },
    statusFields: () => ({}),
  };
}

test("hot path: the scan never awaits or triggers the fetch; fixed floors until a live read lands, then live floors reach the executor", async (t) => {
  let release;
  const pending = new Promise((r) => { release = r; });
  const h = harness({ responses: [{ ok: true, text: () => pending }] });
  h.feed.start();
  assert.equal(h.calls.length, 1);
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t, "w68-tipfloor-"), useSample: true });
  const captured = [];

  // The background read is still pending (it never resolves on its own): the scan completes anyway.
  const first = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, tipFloorFeed: h.feed, live: fakeLive(captured) });
  assert.equal(h.calls.length, 1, "the scan did not fetch");
  assert.equal(first.status.jitoEconomics.tipFloorSource.source, "fixed_fallback");
  assert.equal(first.status.jitoEconomics.tipFloorSource.reason, "NO_LIVE_READ_YET");
  assert.equal(first.status.jitoEconomics.tipFloorP75Lamports, "60000");
  assert.ok(captured.length >= 1);
  assert.equal(captured.at(-1).tipFloorP75Lamports, 60_000n);

  release(JITO_BODY);
  await h.feed.refresh();
  captured.length = 0;
  const second = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, tipFloorFeed: h.feed, live: fakeLive(captured) });
  assert.equal(h.calls.length, 1, "still no fetch from the scan");
  assert.equal(second.status.jitoEconomics.tipFloorSource.source, "live");
  assert.equal(second.status.jitoEconomics.tipFloorP50Lamports, "10000");
  assert.equal(second.status.jitoEconomics.tipFloorP75Lamports, "36197");
  assert.equal(second.status.jitoEconomics.tipFloorP95Lamports, "250000", "#822 r4: capped at the fixed P95");
  assert.equal(captured.at(-1).tipFloorP75Lamports, 36_197n, "the live floors are what the executor calibrates with");
  assert.equal(captured.at(-1).tipFloorP95Lamports, 250_000n);
  assert.equal(cfg.jitoConfig.tipFloorP95Lamports, 250_000n, "the fixed config is not mutated");

  h.clock.mono += 60_001;
  const third = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, tipFloorFeed: h.feed });
  assert.equal(third.status.jitoEconomics.tipFloorSource.reason, "LIVE_READ_STALE");
  assert.equal(third.status.jitoEconomics.tipFloorP75Lamports, "60000");
  h.feed.stop();
});

test("runner: no feed in --sample or when off (status says fixed_fallback / LIVE_TIP_FLOOR_DISABLED); an enabled feed is built unstarted", async (t) => {
  const sampleCfg = loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR: "1" }, { stateDir: tmp(t, "w68-tipfloor-s-"), useSample: true });
  assert.equal(buildRunnerTipFloorFeed(sampleCfg), null);
  assert.equal(buildRunnerTipFloorFeed(loadRunnerConfig({})), null);
  let fetched = 0;
  const feed = buildRunnerTipFloorFeed(loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR: "1" }), {}, async () => { fetched += 1; });
  assert.equal(feed.enabled, true);
  assert.equal(fetched, 0, "building the feed does no I/O");
  assert.equal(feed.resolve(FIXED).status.reason, "NO_LIVE_READ_YET");
  const injected = { resolve: () => assert.fail("unused") };
  assert.equal(buildRunnerTipFloorFeed(sampleCfg, { tipFloorFeed: injected }), injected);
  const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: sampleCfg });
  assert.deepEqual(res.status.jitoEconomics.tipFloorSource, { source: "fixed_fallback", reason: "LIVE_TIP_FLOOR_DISABLED", ageMs: null });
  assert.equal(res.status.jitoEconomics.tipFloorP50Lamports, "15000");
});

test("W69 trust: stale or future row.time refuses as LIVE_READ_STALE; a floor > 200x above fixed refuses as LIVE_TIP_FLOOR_JUMP", async () => {
  const now = Date.parse("2026-12-06T06:00:00Z");
  const staleRow = harness({ responses: [body("1e-05", "5e-05", "2e-04", "2026-12-06T00:00:00Z")], nowMs: () => now });
  await staleRow.feed.refresh();
  assert.equal(staleRow.feed.resolve(FIXED).status.source, "fixed_fallback");
  assert.equal(staleRow.feed.resolve(FIXED).status.reason, "LIVE_READ_STALE");

  const futureRow = harness({ responses: [body("1e-05", "5e-05", "2e-04", "2026-12-06T06:01:00Z")], nowMs: () => now });
  await futureRow.feed.refresh();
  assert.equal(futureRow.feed.resolve(FIXED).status.reason, "LIVE_READ_STALE");

  const spike = harness({ responses: [body("0.5", "0.6", "0.9")] });
  await spike.feed.refresh();
  assert.equal(spike.feed.resolve(FIXED).status.source, "fixed_fallback");
  assert.equal(spike.feed.resolve(FIXED).status.reason, "LIVE_TIP_FLOOR_JUMP");
  assert.deepEqual(spike.feed.resolve(FIXED).floors, FIXED);

  // #822 review 2: no step bound (genuine P95 moved 637x between two rows); a step inside the band stays live, a step
  // past 200x above fixed falls back by the band
  const stepJump = harness({ responses: [body("3e-06", "5e-06", "2e-05"), body("1e-04", "6e-04", "8e-04"), body("1e-04", "6e-04", "0.06")] });
  await stepJump.feed.refresh();
  assert.equal(stepJump.feed.resolve(FIXED).status.source, "live");
  await stepJump.feed.refresh(); // 120x step in P75 (5_000 -> 600_000, 10x above FIXED 60_000)
  assert.equal(stepJump.feed.resolve(FIXED).status.source, "live");
  assert.equal(stepJump.feed.resolve(FIXED).floors.tipFloorP75Lamports, 60_000n, "#822 r4: never above the fixed P75");
  assert.equal(stepJump.feed.resolve(FIXED).floors.tipFloorP50Lamports, 15_000n);
  await stepJump.feed.refresh(); // P95 60_000_000 > 200 x 250_000
  assert.equal(stepJump.feed.resolve(FIXED).status.reason, "LIVE_TIP_FLOOR_JUMP");
  assert.deepEqual(stepJump.feed.resolve(FIXED).floors, FIXED);
});
