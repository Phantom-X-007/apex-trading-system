/**
 * W69 #822 review round 5 (Codex REQUEST_CHANGES at 7ae63d9f). Offline only: fake fetch, sample opportunities; nothing is
 * signed, sent or fetched from a real endpoint.
 *
 *   F1  A fully capped live read turned a fixed-floor refusal into a bid: the "live" source flag enabled below-floor bidding
 *       even though the feed supplied no lower floor. Below-floor bidding now applies only to a percentile the live read
 *       STRICTLY lowered under the fixed floor; a live read equal to the fixed floors behaves exactly as the feed being off.
 *   F2  The 200x jump check ran before the fixed curve was validated, so an invalid fixed floor came back as
 *       LIVE_TIP_FLOOR_JUMP instead of FIXED_TIP_FLOOR_INVALID.
 *
 * The differential property runs the real runner twice per case (feed off / feed on) over seeded random fixed floors, share
 * caps, absolute caps, urgency tiers and live responses (above, equal to, below fixed, mixed, invalid).
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { createLiveTipFloorFeed, parseJitoTipFloorBody } from "../../jito_tip_floor_feed.mjs";
import { SAMPLE_LENDING_OBLIGATIONS } from "../../lending_liq_scanner.mjs";
import { SAMPLE_LST_CLMM_OPPORTUNITIES } from "../../lst_clmm_scanner.mjs";
import { buildRunnerTipFloorFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";

const KEYS = ["tipFloorP50Lamports", "tipFloorP75Lamports", "tipFloorP95Lamports"];
const TIER_KEY = { standard: "tipFloorP50Lamports", competitive: "tipFloorP75Lamports", urgent: "tipFloorP95Lamports" };
const BASE_ENV = Object.freeze({ SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1" });

/** Exact lamports -> SOL literal (the feed parses it back by ceiling, so this round-trips exactly). */
function sol(lamports) {
  const n = BigInt(lamports);
  return `${n / 1_000_000_000n}.${String(n % 1_000_000_000n).padStart(9, "0")}`;
}
const nowBody = (p50, p75, p95) =>
  `[{"time":${JSON.stringify(new Date().toISOString())},"landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;

function tmp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r5-tip-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

async function productionFeed(text) {
  const feed = buildRunnerTipFloorFeed(loadRunnerConfig(BASE_ENV), {}, async () => ({ ok: true, status: 200, text: async () => text }));
  await feed.refresh();
  return feed;
}

/** One scan of one opportunity; `feed` null = the feed off (fixed floors). */
async function scanOne({ env, cfg, feed, opp }) {
  const run = await runScanOnce({
    env,
    config: cfg,
    ...(feed ? { tipFloorFeed: feed } : {}),
    lstOpportunities: opp.kind === "lst" ? [opp.value] : [],
    obligations: opp.kind === "lending" ? [opp.value] : [],
  });
  return (opp.kind === "lst" ? run.lstSummary : run.lendingSummary).results[0];
}

// =============================================================================
// F1: the reviewer's vector
// =============================================================================

test("#822 r5 F1: a live read capped (or equal) to the fixed floors keeps the fixed refusal; only a strictly lower anchor may bid below it", async (t) => {
  // fixed P75 = 200,000,000 lamports, max tip share 1% (sample LST arb: 1% of the surplus = 3,643,704 lamports)
  const env = {
    ...BASE_ENV,
    SOL_JITO_MAX_TIP_SHARE_BP: "100",
    SOL_JITO_TIP_FLOOR_P50_LAMPORTS: "100000000",
    SOL_JITO_TIP_FLOOR_P75_LAMPORTS: "200000000",
    SOL_JITO_TIP_FLOOR_P95_LAMPORTS: "300000000",
  };
  const cfg = loadRunnerConfig(env, { stateDir: tmp(t), useSample: true });
  const opp = { kind: "lst", value: SAMPLE_LST_CLMM_OPPORTUNITIES[0] };
  const off = await scanOne({ env, cfg, feed: null, opp });
  assert.equal(off.executable, false);
  assert.equal(off.reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP");

  for (const [label, text] of [
    ["2x (capped to exactly the fixed floors)", nowBody("0.2", "0.4", "0.6")],
    ["equal to the fixed floors", nowBody("0.1", "0.2", "0.3")],
    ["P50 lowered, the P75 anchor capped", nowBody("0.05", "0.4", "0.6")],
  ]) {
    const feed = await productionFeed(text);
    assert.equal(feed.resolve(cfg.jitoConfig).status.source, "live", label);
    const on = await scanOne({ env, cfg, feed, opp });
    assert.equal(on.executable, false, `${label}: was an executable bid of ${on.jito?.optimalTipLamports} on 7ae63d9f`);
    assert.equal(on.reason, off.reason, label);
    assert.equal(on.jito.requiredTipFloorLamports, off.jito.requiredTipFloorLamports, label);
  }

  // honest baseline: a live P75 strictly below the fixed one is the savings case, and may clamp to the share cap
  const lower = await scanOne({ env, cfg, feed: await productionFeed(nowBody("0.1", "0.19", "0.3")), opp });
  assert.equal(lower.executable, true, lower.reason);
  assert.equal(lower.jito.belowFloor, true);
  assert.equal(lower.jito.optimalTipLamports, 3_643_704n);
  assert.equal(lower.jito.tipFloorAnchorSource, "live");
});

// =============================================================================
// F2: the fixed curve is validated before the jump check
// =============================================================================

test("#822 r5 F2: an invalid fixed curve is FIXED_TIP_FLOOR_INVALID even when a live percentile jumps past 200x", async () => {
  const FIXED = { tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n };
  // P95 0.06 SOL = 240x the fixed 250,000 (> 200x): with a valid fixed curve this is LIVE_TIP_FLOOR_JUMP
  const jumpBody = nowBody("0.00001", "0.00005", "0.06");
  const feed = createLiveTipFloorFeed({ fetchImpl: async () => ({ ok: true, status: 200, text: async () => jumpBody }) });
  await feed.refresh();
  assert.equal(feed.resolve(FIXED).status.reason, "LIVE_TIP_FLOOR_JUMP", "valid fixed curve: the jump fallback is unchanged");
  for (const [label, bad] of [
    ["fractional P75", { ...FIXED, tipFloorP75Lamports: 60_000.5 }],
    ["fractional P75 string", { ...FIXED, tipFloorP75Lamports: "60000.5" }],
    ["integer Number P75", { ...FIXED, tipFloorP75Lamports: 60_000 }],
    ["NaN P50", { ...FIXED, tipFloorP50Lamports: Number.NaN }],
    ["negative P50", { ...FIXED, tipFloorP50Lamports: -1n }],
    ["missing P95", { tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n }],
    ["non-monotonic P50 > P75", { ...FIXED, tipFloorP50Lamports: 100_000n }],
    ["non-monotonic P75 > P95", { ...FIXED, tipFloorP75Lamports: 300_000n }],
  ]) {
    const r = feed.resolve(bad);
    assert.equal(r.status.reason, "FIXED_TIP_FLOOR_INVALID", `${label}: was LIVE_TIP_FLOOR_JUMP on 7ae63d9f`);
    assert.equal(r.status.source, "fixed_fallback", label);
    for (const k of KEYS) assert.equal(r.floors[k], bad[k], `${label}: the fixed floors as given (as with the feed off)`);
    assert.equal(r.lowered, undefined, label);
  }
  // a non-monotonic fixed curve under a lower live read is no ceiling either (it was min(live, fixed): a valid curve that
  // bid where the feed off refuses the invalid fixed curve)
  const quiet = createLiveTipFloorFeed({ fetchImpl: async () => ({ ok: true, status: 200, text: async () => nowBody("0.00001", "0.00002", "0.00003") }) });
  await quiet.refresh();
  assert.equal(quiet.resolve({ ...FIXED, tipFloorP50Lamports: 100_000n }).status.reason, "FIXED_TIP_FLOOR_INVALID");
  // lowered flags: per percentile, strictly below the fixed one
  const ok = quiet.resolve(FIXED);
  assert.equal(ok.status.source, "live");
  assert.deepEqual(ok.lowered, { p50: true, p75: true, p95: true });
  const eq = createLiveTipFloorFeed({ fetchImpl: async () => ({ ok: true, status: 200, text: async () => nowBody("0.000015", "0.00006", "0.0005") }) });
  await eq.refresh();
  const eqr = eq.resolve(FIXED);
  assert.equal(eqr.status.reason, "FRESH_CAPPED_AT_FIXED");
  assert.deepEqual(eqr.floors, FIXED);
  assert.deepEqual(eqr.lowered, { p50: false, p75: false, p95: false });
});

// =============================================================================
// Differential property: feed on vs feed off, through the real runner
// =============================================================================

function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let x = a;
    x = Math.imul(x ^ (x >>> 15), x | 1);
    x ^= x + Math.imul(x ^ (x >>> 7), x | 61);
    return ((x ^ (x >>> 14)) >>> 0) / 4_294_967_296;
  };
}

test("#822 r5 property: feed on never bids where feed off refuses unless the live read strictly lowered the anchor, and never bids more", async (t) => {
  const rand = mulberry32(0x822_05);
  const pick = (xs) => xs[Math.floor(rand() * xs.length)];
  /** log-uniform lamports in [1, 1 SOL] */
  const lamports = () => BigInt(Math.max(1, Math.floor(10 ** (rand() * 9))));
  const stateDir = tmp(t);
  const stats = { cases: 0, offRefused: 0, onBid: 0, flipsAllowed: 0, bothBid: 0, equalLive: 0, invalidFixed: 0, invalidLive: 0 };

  for (let i = 0; i < 160; i += 1) {
    // fixed floors (sorted; sometimes invalid) and caps
    const [a, b, c] = [lamports(), lamports(), lamports()].sort((x, y) => (x < y ? -1 : x > y ? 1 : 0));
    const env = {
      ...BASE_ENV,
      SOL_JITO_TIP_FLOOR_P50_LAMPORTS: String(a),
      SOL_JITO_TIP_FLOOR_P75_LAMPORTS: String(b),
      SOL_JITO_TIP_FLOOR_P95_LAMPORTS: String(c),
      SOL_JITO_MAX_TIP_SHARE_BP: String(pick([1, 100, 1_000, 2_500, 5_000, 7_500, 9_500])),
      ...(rand() < 0.4 ? { SOL_JITO_MAX_TIP_LAMPORTS: String(pick([1_000n, 100_000n, 2_000_000n, 50_000_000n])) } : {}),
    };
    let cfg = loadRunnerConfig(env, { stateDir, useSample: true });
    const invalidFixed = rand() < 0.12;
    if (invalidFixed) {
      const bad = pick([
        { tipFloorP75Lamports: Number(b) + 0.5 },
        { tipFloorP50Lamports: c + 1n },
        { tipFloorP95Lamports: -1n },
        { tipFloorP75Lamports: "1.5" },
      ]);
      cfg = { ...cfg, jitoConfig: { ...cfg.jitoConfig, ...bad } };
      stats.invalidFixed += 1;
    }
    const fixed = cfg.jitoConfig;
    const tier = pick(["standard", "competitive", "urgent"]);
    const opp = pick([
      { kind: "lst", value: { ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], urgencyTier: tier } },
      { kind: "lending", value: { ...SAMPLE_LENDING_OBLIGATIONS[0], urgencyTier: tier } },
    ]);

    // live response relative to the fixed floors
    const shape = pick(["above", "equal", "below", "mixed", "invalid", "jump"]);
    const base = KEYS.map((k) => (typeof fixed[k] === "bigint" && fixed[k] >= 1n ? fixed[k] : 1n));
    const clamp = (x) => (x < 1n ? 1n : x > 1_000_000_000n ? 1_000_000_000n : x);
    let live;
    if (shape === "above") live = base.map((x) => clamp(x * BigInt(2 + Math.floor(rand() * 150))));
    else if (shape === "equal") live = base;
    else if (shape === "below") live = base.map((x) => clamp(x / BigInt(2 + Math.floor(rand() * 50))));
    else if (shape === "jump") live = base.map((x) => clamp(x * 250n));
    else if (shape === "mixed") live = base.map((x) => clamp(pick([x, x / 3n, x * 3n, x - 1n, x + 1n])));
    let text;
    if (shape === "invalid") {
      text = pick([
        nowBody("-0.1", "0.2", "0.3"),
        nowBody("0.3", "0.2", "0.1"),
        nowBody("2", "3", "4"),
        nowBody('"0.1"', "0.2", "0.3"),
        "[]",
        "not json",
      ]);
    } else {
      text = nowBody(...live.map(sol));
    }
    if (shape === "equal") stats.equalLive += 1;
    let parsed = null;
    try {
      parsed = parseJitoTipFloorBody(text);
    } catch {
      parsed = null;
    }

    // Codex @ a8b78667: an "invalid"-shaped body the parser still accepts (a quoted "0.1") is a VALID live read; only a
    // body the parser rejects must behave exactly as the feed off
    const rejectedLive = shape === "invalid" && parsed === null;
    if (rejectedLive) stats.invalidLive += 1;
    const off = await scanOne({ env, cfg, feed: null, opp });
    const on = await scanOne({ env, cfg, feed: await productionFeed(text), opp });
    stats.cases += 1;
    const anchor = TIER_KEY[tier];
    const fixedAnchor = fixed[anchor];
    const strictlyLowered = parsed !== null && !invalidFixed && typeof fixedAnchor === "bigint" && parsed[anchor] < fixedAnchor;
    const ctx = `case ${i}: tier=${tier} kind=${opp.kind} shape=${shape} fixed=${KEYS.map((k) => String(fixed[k])).join("/")} live=${parsed ? KEYS.map((k) => String(parsed[k])).join("/") : "invalid"} share=${env.SOL_JITO_MAX_TIP_SHARE_BP} cap=${env.SOL_JITO_MAX_TIP_LAMPORTS ?? "-"} off=${off.reason} on=${on.reason}`;

    if (!off.executable) {
      stats.offRefused += 1;
      if (on.executable) {
        stats.onBid += 1;
        assert.ok(strictlyLowered, `refusal became a bid without a strictly lower live anchor: ${ctx}`);
        stats.flipsAllowed += 1;
      }
    } else {
      // with the production bounds a live read only lowers floors, so it never refuses what the fixed floors send
      assert.equal(on.executable, true, `live refused an edge the fixed floors send: ${ctx}`);
      stats.bothBid += 1;
      assert.ok(on.jito.optimalTipLamports <= off.jito.optimalTipLamports, `live bid ${on.jito.optimalTipLamports} > fixed bid ${off.jito.optimalTipLamports}: ${ctx}`);
      assert.ok(on.netProfitLamports >= off.netProfitLamports, ctx);
    }
    if (on.executable) assert.ok(on.netProfitLamports >= cfg.jitoConfig.minProfitLamports, ctx);
    // a live read equal to the fixed floors (or rejected) behaves exactly as the feed off
    if (shape === "equal" || rejectedLive || shape === "jump" || invalidFixed) {
      assert.equal(on.executable, off.executable, ctx);
      assert.equal(on.reason, off.reason, ctx);
      if (on.executable) assert.equal(on.jito.optimalTipLamports, off.jito.optimalTipLamports, ctx);
    }
  }
  // the generator reaches every branch the property speaks about
  t.diagnostic(JSON.stringify(stats));
  assert.ok(stats.offRefused > 20, JSON.stringify(stats));
  assert.ok(stats.flipsAllowed > 0, JSON.stringify(stats));
  assert.ok(stats.bothBid > 10, JSON.stringify(stats));
  assert.ok(stats.equalLive > 10 && stats.invalidLive > 10 && stats.invalidFixed > 5, JSON.stringify(stats));
});
