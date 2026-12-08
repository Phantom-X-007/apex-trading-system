/**
 * PR #748 fix round (Gemini REQUEST_CHANGES, 3 x P1). Offline only: fake fetch, injected monotonic clock and timer, stub
 * swap provider; nothing is signed, sent or fetched from a real endpoint.
 *
 * Design rule: a live tip floor may only move the bid within [minTip, min(SOL_JITO_MAX_TIP_LAMPORTS, maxTipShareBp x pre-tip
 * surplus)]. It can never push a tip above either cap, and it can never by itself refuse a bundle that the fixed floors
 * would have sent (a bundle that does not land costs nothing, so a capped underbid beats a refusal).
 *
 *   P1-1  SOL_JITO_MAX_TIP_LAMPORTS holds on liquidations, upstream_execution and the no-producer (scanner tip) path.
 *   P1-2  a live floor above the share / profit / absolute cap bids the cap and marks belowFloor instead of refusing.
 *
 * #822 r5 (Codex): below-floor bidding applies only to a percentile the live feed STRICTLY lowered under the owner's fixed
 * floor. So these tests now set fixed floors above the caps (SOL_JITO_TIP_FLOOR_P*_LAMPORTS) and a lower live read; a live
 * floor equal to / capped at the fixed one keeps the fixed refusal (see w69_tip_floor_real_cadence "#822 r5").
 *   P1-3  calibrateFlashArbTipLamports depends on the P50 / P75 / P95 curve (it was algebraically invariant).
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { MAX_TIP_FLOOR_BODY_BYTES, createLiveTipFloorFeed, readBoundedBodyText } from "../../jito_tip_floor_feed.mjs";
import { TIP_FLOOR_SOURCES, applyAbsoluteTipCap, calibrateJitoBundleBid } from "../../jito_tip_engine.mjs";
import { KAMINO_MAIN_MARKET, SAMPLE_LENDING_OBLIGATIONS, scanLendingLiquidations } from "../../lending_liq_scanner.mjs";
import { SAMPLE_LST_CLMM_OPPORTUNITIES } from "../../lst_clmm_scanner.mjs";
import { buildRunnerTipFloorFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { DEFAULT_FLASH_MAX_TIP_LAMPORTS, calibrateFlashArbTipLamports, resolveSolExecution } from "../../sol_live_executor.mjs";

const NOW_ISO = "2026-12-06T00:00:00Z";
const body = (p50, p75, p95) =>
  `[{"time":"${NOW_ISO}","landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;

/** Production feed bounds (200x jump, raise ratio 1); `fixed` is the runner's fixed curve the read must be live against. */
async function readyFeed(jsonBody, fixed) {
  const feed = createLiveTipFloorFeed({
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => jsonBody }),
    monoNowMs: () => 1_000,
    nowMs: () => Date.parse(NOW_ISO),
    setIntervalFn: () => ({ unref() {} }),
    clearIntervalFn: () => {},
  });
  await feed.refresh();
  assert.equal(feed.resolve(fixed).status.source, "live");
  return feed;
}

/** Fixed floors set by the owner above the caps (SOL_JITO_TIP_FLOOR_P*_LAMPORTS), so a lower live read STRICTLY lowers them. */
const fixedEnv = (p50, p75, p95) => ({
  SOL_JITO_TIP_FLOOR_P50_LAMPORTS: String(p50),
  SOL_JITO_TIP_FLOOR_P75_LAMPORTS: String(p75),
  SOL_JITO_TIP_FLOOR_P95_LAMPORTS: String(p95),
});

function tmp(t) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w68-pr748-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
}

// $80 KLend liquidation -> ~24.15M lamports gross (reviewer vector: 50% share 12.07M <= 15M cap; 75% max share 18.1M).
const LIQ = Object.freeze({
  ...SAMPLE_LENDING_OBLIGATIONS[0],
  obligationId: "liq-isolated-cap-breach",
  maxRepayUsdMicros: 80_000_000n,
  flashProvider: "klend",
  kaminoReserve: { lendingMarket: KAMINO_MAIN_MARKET, flashLoanFeeSf: 0n, referralFeeBps: 0n },
  execution: {
    flashProvider: "klend",
    borrowLamports: 500_000_000n,
    klend: {
      lendingMarket: KAMINO_MAIN_MARKET,
      reserve: "d4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q",
      reserveLiquidityMint: "So11111111111111111111111111111111111111112",
    },
    middleInstructions: [],
  },
});
const CAP = 15_000_000n;
const LIQ_ENV = Object.freeze({ SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1", SOL_JITO_MAX_TIP_LAMPORTS: String(CAP) });

function execCfg(jitoConfig, extra = {}) {
  return {
    microLamportsPerCu: jitoConfig.microLamportsPerCu,
    minProfitLamports: jitoConfig.minProfitLamports,
    flashFeeBps: 1n,
    onchainFlashLoanFeeSf: 0n,
    targetShareBps: jitoConfig.targetTipShareBp,
    maxTipShareBps: jitoConfig.maxTipShareBp,
    maxTipLamports: jitoConfig.maxTipLamports,
    recalibrateTip: false,
    ...extra,
  };
}

// =============================================================================
// P1-1: the absolute cap holds on every path that produces a tip
// =============================================================================

test("P1-1 liquidation path: a live P75 above SOL_JITO_MAX_TIP_LAMPORTS bids the cap (was 18,000,000 > 15,000,000)", async (t) => {
  const cfg = loadRunnerConfig(LIQ_ENV, { stateDir: tmp(t), useSample: true });
  const fixed = (await runScanOnce({ env: LIQ_ENV, config: cfg, obligations: [LIQ], lstOpportunities: [] })).lendingSummary.results[0];
  assert.equal(fixed.executable, true);
  assert.equal(fixed.jito.optimalTipLamports, 12_065_583n, "default fixed floors: 50% share, under the cap, unchanged");
  // Owner's fixed P75 18,050,000 (above the 15,000,000 cap): fixed refuses; the live read lowers P75 to 18,000,000.
  const highEnv = { ...LIQ_ENV, ...fixedEnv(10_000_000n, 18_050_000n, 30_000_000n) };
  const highCfg = loadRunnerConfig(highEnv, { stateDir: tmp(t), useSample: true });
  const fixedHigh = (await runScanOnce({ env: highEnv, config: highCfg, obligations: [LIQ], lstOpportunities: [] })).lendingSummary.results[0];
  assert.equal(fixedHigh.reason, "TIP_CAP_BELOW_TIP_FLOOR", "fixed floors keep their refusal");
  const feed = await readyFeed(body("0.01", "0.018", "0.03"), highCfg.jitoConfig); // P75 = 18,000,000 lamports
  const liveRun = await runScanOnce({ env: highEnv, config: highCfg, tipFloorFeed: feed, obligations: [LIQ], lstOpportunities: [] });
  const live = liveRun.lendingSummary.results[0];
  assert.equal(live.executable, true);
  assert.equal(live.jito.optimalTipLamports, CAP, "the live floor is clamped to SOL_JITO_MAX_TIP_LAMPORTS");
  assert.equal(live.jito.tipCappedFromLamports, 18_000_000n);
  assert.equal(live.jito.belowFloor, true);
  assert.equal(live.jito.tipFloorSource, TIP_FLOOR_SOURCES.LIVE);
  assert.equal(live.jito.tipFloorAnchorSource, TIP_FLOOR_SOURCES.LIVE, "P75 strictly lowered (18,050,000 -> 18,000,000)");
  assert.ok(live.netProfitLamports >= cfg.jitoConfig.minProfitLamports);
  assert.equal(liveRun.status.jitoEconomics.tipBelowFloorCount, 1, "status reports the below-floor bid");
  const tipIx = live.atomicV0Plan.instructions.find((i) => i.op === "jitoTipTransferAtomic");
  assert.equal(tipIx.tipLamports, CAP, "the planned tip transfer carries the capped tip");

  // The cap now applies to liquidations on fixed floors too (before, scanLendingLiquidations never called it).
  const whale = { ...LIQ, obligationId: "liq-fixed-over-cap", maxRepayUsdMicros: 400_000_000n };
  const fixedWhale = scanLendingLiquidations([whale], { ...cfg.jitoConfig, maxTipLamports: CAP }).results[0];
  assert.equal(fixedWhale.executable, true);
  assert.equal(fixedWhale.jito.optimalTipLamports, CAP);
  assert.ok(fixedWhale.jito.tipCappedFromLamports > CAP);
  assert.equal(fixedWhale.jito.belowFloor, false, "a fixed 60,000 floor is far under the cap");
});

test("P1-1 upstream_execution path: the executor clamps a scanner tip above maxTipLamports before any floor or tip ix is built", async (t) => {
  const cfg = loadRunnerConfig(LIQ_ENV, { stateDir: tmp(t), useSample: true });
  const fixedRes = (await runScanOnce({ env: LIQ_ENV, config: cfg, obligations: [LIQ], lstOpportunities: [] })).lendingSummary.results[0];
  const deps = (cfgOver) => ({ rpc: {}, jupiter: null, klendWsol: { ok: true }, cfg: execCfg(cfg.jitoConfig, cfgOver) });
  // A candidate whose tip exceeds the cap (a pre-#748 scanner plan, or any upstream producer): recalibrateTip is off.
  const overCap = { ...fixedRes, execution: LIQ.execution, jito: { ...fixedRes.jito, optimalTipLamports: 18_000_000n } };
  const plan = resolveSolExecution(overCap, deps());
  assert.equal(plan.ok, true, plan.reason);
  assert.equal(plan.source, "upstream_execution");
  assert.equal(plan.tipLamports, CAP);
  assert.equal(plan.tipClampedFromLamports, 18_000_000n);
  // Under the cap: untouched, no clamp marker.
  const under = resolveSolExecution({ ...fixedRes, execution: LIQ.execution }, deps());
  assert.equal(under.tipLamports, 12_065_583n);
  assert.equal("tipClampedFromLamports" in under, false);
  // No SOL_JITO_MAX_TIP_LAMPORTS: the 5 SOL hard cap still holds.
  const whaleTip = { ...overCap, jito: { ...overCap.jito, optimalTipLamports: 6_000_000_000n } };
  assert.equal(resolveSolExecution(whaleTip, deps({ maxTipLamports: undefined })).tipLamports, DEFAULT_FLASH_MAX_TIP_LAMPORTS);
});

test("P1-1 no-producer path: scanner LST tips stay within the cap, and the executor re-clamps a scanner tip on the Jupiter route", async (t) => {
  const env = { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1", SOL_JITO_MAX_TIP_LAMPORTS: "50000000", ...fixedEnv(100_000_000n, 350_000_000n, 500_000_000n) };
  const cfg = loadRunnerConfig(env, { stateDir: tmp(t), useSample: true });
  const feed = await readyFeed(body("0.1", "0.3", "0.5"), cfg.jitoConfig); // P75 350,000,000 -> 300,000,000
  // No opportunityProducer: the scanner's own tip is what the executor would use (recalibrateTip stays off).
  const res = await runScanOnce({ env, config: cfg, tipFloorFeed: feed, lstOpportunities: [SAMPLE_LST_CLMM_OPPORTUNITIES[0]], obligations: [] });
  const lst = res.lstSummary.results[0];
  assert.equal(lst.executable, true);
  assert.equal(lst.jito.optimalTipLamports, 50_000_000n);
  assert.equal(lst.jito.belowFloor, true);
  const deps = { rpc: {}, jupiter: { quote() {} }, klendWsol: { ok: true, accounts: {} }, cfg: execCfg(cfg.jitoConfig) };
  const plan = resolveSolExecution(lst, deps);
  assert.equal(plan.ok, true, plan.reason);
  assert.equal(plan.source, "jupiter_lst_round_trip");
  assert.equal(plan.tipLamports, 50_000_000n);
  // Defence in depth: a tip that somehow exceeds the cap is clamped by the executor too.
  const forged = resolveSolExecution({ ...lst, jito: { ...lst.jito, optimalTipLamports: 90_000_000n } }, deps);
  assert.equal(forged.tipLamports, 50_000_000n);
  assert.equal(forged.tipClampedFromLamports, 90_000_000n);
});

// =============================================================================
// P1-2: a spiked / hostile LIVE floor clamps to the caps (below_floor), never refuses
// =============================================================================

test("P1-2 whale arb + 2,000,000 cap + 0.95 SOL live P75: executable at the cap (was TIP_CAP_BELOW_TIP_FLOOR)", async (t) => {
  const whale = {
    ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
    opportunityId: "whale-lst-9sol",
    borrowSolLamports: 5_000_000_000_000n,
    poolDepthSolLamports: 20_000_000_000_000n,
    sanctumReserveSolLamports: 20_000_000_000_000n,
  };
  const env = { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1", SOL_JITO_MAX_TIP_LAMPORTS: "2000000" };
  const cfg = loadRunnerConfig(env, { stateDir: tmp(t), useSample: true });
  const fixed = (await runScanOnce({ env, config: cfg, lstOpportunities: [whale], obligations: [] })).lstSummary.results[0];
  assert.equal(fixed.executable, true, "default fixed floors (60,000) sit under the 2,000,000 cap");
  // Owner's fixed P75 0.96 SOL: fixed refuses (cap below floor); the live read lowers P75 to 0.95 SOL and bids the cap.
  const highEnv = { ...env, ...fixedEnv(900_000_000n, 960_000_000n, 1_000_000_000n) };
  const highCfg = loadRunnerConfig(highEnv, { stateDir: tmp(t), useSample: true });
  const fixedHigh = (await runScanOnce({ env: highEnv, config: highCfg, lstOpportunities: [whale], obligations: [] })).lstSummary.results[0];
  assert.equal(fixedHigh.reason, "TIP_CAP_BELOW_TIP_FLOOR");
  const feed = await readyFeed(body("0.9", "0.95", "1"), highCfg.jitoConfig);
  const live = (await runScanOnce({ env: highEnv, config: highCfg, tipFloorFeed: feed, lstOpportunities: [whale], obligations: [] })).lstSummary.results[0];
  assert.equal(live.executable, true, live.reason);
  assert.equal(live.jito.optimalTipLamports, 2_000_000n);
  assert.equal(live.jito.belowFloor, true);
  assert.equal(live.netProfitLamports, fixed.netProfitLamports, "same capped tip, same net");
});

test("P1-2 default caps + 0.30 SOL live P75 on the 0.364 SOL sample arb: bids the 75% share cap (was TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP)", async (t) => {
  const env = { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1", ...fixedEnv(100_000_000n, 350_000_000n, 500_000_000n) };
  const cfg = loadRunnerConfig(env, { stateDir: tmp(t), useSample: true });
  const fixed = (await runScanOnce({ env, config: cfg, lstOpportunities: [SAMPLE_LST_CLMM_OPPORTUNITIES[0]], obligations: [] })).lstSummary.results[0];
  assert.equal(fixed.reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP", "the owner's fixed 0.35 SOL P75 refuses");
  const feed = await readyFeed(body("0.1", "0.3", "0.5"), cfg.jitoConfig); // P75 lowered to 0.30 SOL
  const run = await runScanOnce({ env, config: cfg, tipFloorFeed: feed, lstOpportunities: [SAMPLE_LST_CLMM_OPPORTUNITIES[0]], obligations: [] });
  const live = run.lstSummary.results[0];
  assert.equal(live.executable, true, live.reason);
  const j = live.jito;
  assert.equal(j.tipFloorAnchorLamports, 300_000_000n);
  assert.equal(j.optimalTipLamports, (j.preTipSurplusLamports * 7_500n) / 10_000n, "the max-share cap, not the floor");
  assert.equal(j.optimalTipLamports, 273_277_806n);
  assert.equal(j.belowFloor, true);
  assert.ok(j.netProfitLamports >= cfg.jitoConfig.minProfitLamports);
  assert.equal(run.status.jitoEconomics.tipBelowFloorCount, 1);
});

test("P1-2 engine: live floors clamp to min(share cap, surplus - minProfit); fixed floors keep their refusals", () => {
  // #822 r5: "live" = the live feed strictly lowered every percentile (liveTipFloorLowered); see the r5 pins at the end.
  const LOWERED = { p50: true, p75: true, p95: true };
  const base = { grossProfitLamports: 1_000_000n, computeUnits: 200_000n, microLamportsPerCu: 0n, maxTipShareBp: 7_500n, minProfitLamports: 50_000n, liveTipFloorLowered: LOWERED };
  const floors = (p75) => ({ tipFloorP50Lamports: 1_000n, tipFloorP75Lamports: p75, tipFloorP95Lamports: p75 });
  // Floor above the 75% share cap.
  const fixedShare = calibrateJitoBundleBid({ ...base, ...floors(900_000n) });
  assert.equal(fixedShare.reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP", "fixed: unchanged");
  const liveShare = calibrateJitoBundleBid({ ...base, ...floors(900_000n), tipFloorSource: "live" });
  assert.equal(liveShare.executable, true);
  assert.equal(liveShare.optimalTipLamports, (995_000n * 7_500n) / 10_000n);
  assert.equal(liveShare.belowFloor, true);
  // Floor that would break minProfit (95% share cap 945,250 > 995,000 - 400,000 = 595,000, so the profit floor binds): the
  // TIP is lowered, never the profit floor.
  const tight = { ...base, maxTipShareBp: 9_500n, minProfitLamports: 400_000n };
  assert.equal(calibrateJitoBundleBid({ ...tight, ...floors(700_000n) }).reason, "TIP_FLOOR_BREACHES_MIN_PROFIT", "fixed: unchanged");
  const liveProfit = calibrateJitoBundleBid({ ...tight, ...floors(700_000n), tipFloorSource: "live" });
  assert.equal(liveProfit.executable, true);
  assert.equal(liveProfit.netProfitLamports, 400_000n, "net is exactly the profit floor");
  assert.equal(liveProfit.optimalTipLamports, 595_000n);
  assert.equal(liveProfit.belowFloor, true);
  // A live floor under the caps is a normal bid (not below floor); an unknown source fails closed.
  const quiet = calibrateJitoBundleBid({ ...base, ...floors(10_000n), tipFloorSource: "live" });
  assert.equal(quiet.belowFloor, false);
  assert.equal(quiet.optimalTipLamports, calibrateJitoBundleBid({ ...base, ...floors(10_000n) }).optimalTipLamports);
  assert.equal(calibrateJitoBundleBid({ ...base, ...floors(10_000n), tipFloorSource: "guess" }).reason, "INVALID_TIP_FLOOR_SOURCE");
  // Edges the fixed floors would refuse regardless of floor (surplus below minProfit + minTip) stay refused.
  assert.equal(calibrateJitoBundleBid({ ...base, grossProfitLamports: 40_000n, ...floors(900_000n), tipFloorSource: "live" }).reason, "BELOW_MIN_PROFIT_BEFORE_TIP_FLOOR");

  // Absolute cap below the floor: fixed refuses (unchanged), live bids the cap.
  const fixedBid = calibrateJitoBundleBid({ ...base, ...floors(300_000n) });
  assert.equal(applyAbsoluteTipCap(fixedBid, 100_000n).reason, "TIP_CAP_BELOW_TIP_FLOOR");
  const liveBid = calibrateJitoBundleBid({ ...base, ...floors(300_000n), tipFloorSource: "live" });
  const capped = applyAbsoluteTipCap(liveBid, 100_000n);
  assert.equal(capped.ok, true);
  assert.equal(capped.jito.optimalTipLamports, 100_000n);
  assert.equal(capped.jito.belowFloor, true);
  assert.equal(capped.jito.netProfitLamports, liveBid.preTipSurplusLamports - 100_000n);

  // #822 r5: a "live" anchor the feed did NOT strictly lower (flags missing, false, or for another percentile) keeps the
  // fixed refusals, including on the absolute cap.
  for (const flags of [null, undefined, {}, { p50: true, p75: false, p95: true }, { p75: "true" }, { p75: 1 }]) {
    const r = calibrateJitoBundleBid({ ...base, ...floors(900_000n), tipFloorSource: "live", liveTipFloorLowered: flags });
    assert.equal(r.reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP", JSON.stringify(flags) ?? "undefined");
    const b = calibrateJitoBundleBid({ ...base, ...floors(300_000n), tipFloorSource: "live", liveTipFloorLowered: flags });
    assert.equal(b.tipFloorAnchorSource, TIP_FLOOR_SOURCES.FIXED);
    assert.equal(applyAbsoluteTipCap(b, 100_000n).reason, "TIP_CAP_BELOW_TIP_FLOOR");
  }
  // the flag of the tier's own anchor decides: P95 lowered lets an urgent bid clamp, not a competitive one
  const p95Only = { ...base, ...floors(900_000n), tipFloorSource: "live", liveTipFloorLowered: { p50: false, p75: false, p95: true } };
  assert.equal(calibrateJitoBundleBid({ ...p95Only, urgencyTier: "urgent" }).belowFloor, true);
  assert.equal(calibrateJitoBundleBid({ ...p95Only, urgencyTier: "competitive" }).reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP");
});

test("P1-2 property: a live floor never refuses an edge the fixed floors send, and never lifts a tip past either cap", () => {
  const fixedCurve = { tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n };
  // #822 r4/r5: as the production feed does, each live percentile is capped at the fixed one, and below-floor needs the
  // anchor strictly lowered (flagged per percentile against `fixedCurve`)
  const capAtFixed = (curve) =>
    Object.fromEntries(Object.entries(curve).map(([k, v]) => [k, v > fixedCurve[k] ? fixedCurve[k] : v]));
  const loweredVs = (curve) => ({
    p50: curve.tipFloorP50Lamports < fixedCurve.tipFloorP50Lamports,
    p75: curve.tipFloorP75Lamports < fixedCurve.tipFloorP75Lamports,
    p95: curve.tipFloorP95Lamports < fixedCurve.tipFloorP95Lamports,
  });
  const liveCurves = [
    { tipFloorP50Lamports: 1n, tipFloorP75Lamports: 1n, tipFloorP95Lamports: 1n },
    { tipFloorP50Lamports: 10_000n, tipFloorP75Lamports: 36_197n, tipFloorP95Lamports: 1_447_906n },
    { tipFloorP50Lamports: 100_000_000n, tipFloorP75Lamports: 300_000_000n, tipFloorP95Lamports: 500_000_000n },
    { tipFloorP50Lamports: 900_000_000n, tipFloorP75Lamports: 950_000_000n, tipFloorP95Lamports: 1_000_000_000n },
  ];
  let compared = 0;
  for (const gross of [60_000n, 120_000n, 500_000n, 2_000_000n, 50_000_000n, 364_000_000n, 9_000_000_000n]) {
    for (const cap of [null, 2_000_000n, 15_000_000n]) {
      for (const tier of ["standard", "competitive", "urgent"]) {
        const args = { grossProfitLamports: gross, computeUnits: 300_000n, microLamportsPerCu: 25_000n, urgencyTier: tier };
        const fixedBid = calibrateJitoBundleBid({ ...args, ...fixedCurve });
        const fixed = fixedBid.executable ? applyAbsoluteTipCap(fixedBid, cap) : { ok: false };
        for (const curve of liveCurves) {
          const used = capAtFixed(curve);
          const liveBid = calibrateJitoBundleBid({ ...args, ...used, tipFloorSource: "live", liveTipFloorLowered: loweredVs(used) });
          const live = liveBid.executable ? applyAbsoluteTipCap(liveBid, cap) : { ok: false, reason: liveBid.reason };
          if (fixed.ok) {
            compared += 1;
            assert.equal(live.ok, true, `gross=${gross} cap=${cap} tier=${tier}: ${live.reason}`);
          }
          if (!live.ok) continue;
          const j = live.jito;
          if (cap !== null) assert.ok(j.optimalTipLamports <= cap);
          assert.ok(j.optimalTipLamports <= (j.preTipSurplusLamports * 7_500n) / 10_000n);
          assert.ok(j.netProfitLamports >= 50_000n);
          assert.ok(j.optimalTipLamports >= 1_000n);
        }
      }
    }
  }
  assert.ok(compared > 100, `compared ${compared}`);
});

// =============================================================================
// P1-3: calibrateFlashArbTipLamports depends on the curve
// =============================================================================

const GRID_CURVES = [
  { tipFloorP50Lamports: 1n, tipFloorP75Lamports: 1n, tipFloorP95Lamports: 1n },
  { tipFloorP50Lamports: 10_000n, tipFloorP75Lamports: 36_197n, tipFloorP95Lamports: 1_447_906n },
  { tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n },
  { tipFloorP50Lamports: 900_000_000n, tipFloorP75Lamports: 950_000_000n, tipFloorP95Lamports: 1_000_000_000n },
];
const GRID_GROSS = [
  51_000n, 52_000n, 60_000n, 67_250n, 84_500n, 100_000n, 170_000n, 250_000n,
  550_000n, 1_000_000n, 2_000_000n, 10_000_000n, 100_000_000n, 1_000_000_000n, 20_000_000_000n,
];
const GRID_SHARES = [0n, 1_000n, 2_500n, 5_000n, 7_500n, 9_500n, 10_000n];
const GRID_CAPS = [2_000_000n, 5_000_000_000n];

test("P1-3 reviewer grid: the tip now moves with the curve (0 of 210 before) and every tip stays within the caps", () => {
  const minNet = 50_000n;
  const maxShare = 7_500n;
  let combos = 0;
  let diffs = 0;
  for (const gross of GRID_GROSS) {
    for (const targetShareBps of GRID_SHARES) {
      for (const maxTipLamports of GRID_CAPS) {
        combos += 1;
        const tips = new Set();
        const surplus = gross - minNet;
        // The pre-#748 result, algebraically: min(maxTip, surplus, max(minTip, surplus * target)) for EVERY curve.
        const legacy = [maxTipLamports, surplus, (surplus * targetShareBps) / 10_000n > 1_000n ? (surplus * targetShareBps) / 10_000n : 1_000n]
          .reduce((a, b) => (a < b ? a : b));
        for (const curve of GRID_CURVES) {
          const r = calibrateFlashArbTipLamports({ grossProfitBeforeTipLamports: gross, minNetProfitLamports: minNet, targetShareBps, maxTipLamports, ...curve });
          assert.equal(r.ok, true);
          tips.add(r.tipLamports);
          const shareCap = (surplus * maxShare) / 10_000n;
          assert.ok(r.tipLamports >= 1_000n);
          assert.ok(r.tipLamports <= maxTipLamports, "absolute cap");
          assert.ok(r.tipLamports <= (shareCap > 1_000n ? shareCap : 1_000n), "max-share cap (minTip forced only)");
          assert.ok(gross - r.tipLamports >= minNet, "profit floor");
          if (targetShareBps <= maxShare) assert.ok(r.tipLamports >= legacy, "a curve never lowers the target-share bid");
        }
        if (tips.size > 1) diffs += 1;
      }
    }
  }
  assert.equal(combos, 210);
  assert.ok(diffs > 0, `tip differs across curves on ${diffs} / ${combos} grid points`);
});

test("P1-3 busy curve raises the tip up to the max-share cap; quiet curve leaves the share bid unchanged; caps hold", () => {
  const args = { minNetProfitLamports: 50_000n, targetShareBps: 5_000n, maxTipShareBps: 7_500n };
  const quiet = { tipFloorP50Lamports: 1n, tipFloorP75Lamports: 1n, tipFloorP95Lamports: 1n };
  // Busy: P50 * 1.15 = 1,150,000; P75 2,000,000; P95 4,000,000.
  const busy = { tipFloorP50Lamports: 1_000_000n, tipFloorP75Lamports: 2_000_000n, tipFloorP95Lamports: 4_000_000n };
  // 1,050,000 gross -> 1,000,000 budget: quiet = 50% share; busy tier floor 1,150,000 clamps at 75% = 750,000.
  const q = calibrateFlashArbTipLamports({ ...args, ...quiet, grossProfitBeforeTipLamports: 1_050_000n });
  const b = calibrateFlashArbTipLamports({ ...args, ...busy, grossProfitBeforeTipLamports: 1_050_000n });
  assert.equal(q.tipLamports, 500_000n);
  assert.equal(q.belowFloor, false);
  assert.equal(b.tierFloorLamports, 1_150_000n);
  assert.equal(b.tipLamports, 750_000n);
  assert.equal(b.belowFloor, true);
  assert.equal(b.floorCapLamports, 750_000n);
  // Budget 3,000,000: tier floor 1,150,000 + 850,000 * 1,850,000 / 2,850,000 = 1,701,754 lifts the 1,500,000 share bid,
  // inside the 2,250,000 max-share cap, so it is bid in full (not below floor).
  const mid = calibrateFlashArbTipLamports({ ...args, ...busy, grossProfitBeforeTipLamports: 3_050_000n });
  assert.equal(mid.tierFloorLamports, 1_701_754n);
  assert.equal(mid.tipLamports, 1_701_754n);
  assert.equal(mid.belowFloor, false);
  assert.equal(calibrateFlashArbTipLamports({ ...args, ...quiet, grossProfitBeforeTipLamports: 3_050_000n }).tipLamports, 1_500_000n);
  // Budget 9,000,000 (past 2 x P95): tier floor 4,000,000 < 4,500,000 share bid -> the share bid stands.
  const fat = calibrateFlashArbTipLamports({ ...args, ...busy, grossProfitBeforeTipLamports: 9_050_000n });
  assert.equal(fat.tierFloorLamports, 4_000_000n);
  assert.equal(fat.tipLamports, 4_500_000n);
  // Absolute cap still binds over a busy curve.
  const capped = calibrateFlashArbTipLamports({ ...args, ...busy, grossProfitBeforeTipLamports: 3_050_000n, maxTipLamports: 1_200_000n });
  // (the 1,500,000 share bid is itself above this cap, so both clamp to it)
  assert.equal(capped.tipLamports, 1_200_000n);
  assert.equal(capped.belowFloor, true);
  // Invalid max share fails closed.
  assert.equal(calibrateFlashArbTipLamports({ ...args, ...busy, grossProfitBeforeTipLamports: 3_050_000n, maxTipShareBps: 10_001n }).reason, "INVALID_TIP_INPUT");
});

test("P1-3 executor wiring: the 3-hop / upstream recalibration path passes maxTipShareBps through (busy curve lifts the bid)", () => {
  const cand = {
    kind: "SOL_LST_CLMM_ARB",
    opportunityId: "recal-busy",
    executable: true,
    lstMint: "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
    dexVenue: "orca_whirlpool",
    direction: "CLMM_BUY_LST_SANCTUM_UNSTAKE",
    borrowSolLamports: 1_000_000_000n,
    grossProfitBeforeTipLamports: 3_050_000n,
  };
  const deps = (cfg) => ({ rpc: {}, jupiter: { quote() {} }, klendWsol: { ok: true, accounts: {} }, cfg: { minProfitLamports: 50_000n, flashFeeBps: 1n, recalibrateTip: true, targetShareBps: 5_000n, ...cfg } });
  const quiet = resolveSolExecution(cand, deps({ tipFloorP50Lamports: 1n, tipFloorP75Lamports: 1n, tipFloorP95Lamports: 1n }));
  const BUSY = { tipFloorP50Lamports: 1_000_000n, tipFloorP75Lamports: 2_000_000n, tipFloorP95Lamports: 4_000_000n };
  const busy = resolveSolExecution(cand, deps({ ...BUSY, maxTipShareBps: 7_500n }));
  assert.equal(quiet.ok, true, quiet.reason);
  assert.equal(quiet.tipLamports, 1_500_000n);
  assert.equal(busy.tipLamports, 1_701_754n);
  const tight = resolveSolExecution(cand, deps({ ...BUSY, maxTipShareBps: 5_500n }));
  assert.equal(tight.tipLamports, 1_650_000n, "the operator's max share bounds the floor");
});

// =============================================================================
// One-liners: byte-bounded body, abort on stop(), no feed in --once
// =============================================================================

test("feed: the HTTP body is bounded by bytes while streaming (the read is cancelled, never buffered whole)", async () => {
  let pulled = 0;
  let cancelled = false;
  const chunk = new Uint8Array(16_384).fill(0x20);
  const streamed = {
    getReader: () => ({
      read: async () => {
        pulled += 1;
        return pulled > 1_000 ? { done: true } : { done: false, value: chunk };
      },
      cancel: async () => {
        cancelled = true;
      },
    }),
  };
  await assert.rejects(readBoundedBodyText({ body: streamed }), /too large/);
  assert.equal(cancelled, true);
  assert.equal(pulled, Math.floor(MAX_TIP_FLOOR_BODY_BYTES / chunk.byteLength) + 1, "stops at the first chunk past the bound");
  // A multi-byte UTF-8 body is measured in bytes, not chars.
  await assert.rejects(readBoundedBodyText({ text: async () => "é".repeat(40_000) }), /too large/);
  // A good streamed body decodes intact.
  const good = new TextEncoder().encode(body("0.00001", "0.00002", "0.00003"));
  let once = false;
  const ok = await readBoundedBodyText({ body: { getReader: () => ({ read: async () => (once ? { done: true } : ((once = true), { done: false, value: good })), cancel: async () => {} }) } });
  assert.equal(ok, body("0.00001", "0.00002", "0.00003"));
  // Through the feed: an oversized stream is a failed read and the fixed floors stay in use.
  const feed = createLiveTipFloorFeed({
    fetchImpl: async () => ({ ok: true, status: 200, body: streamed }),
    monoNowMs: () => 1_000,
    setIntervalFn: () => ({}),
    clearIntervalFn: () => {},
  });
  pulled = 0;
  await feed.refresh();
  const r = feed.resolve({ tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n });
  assert.equal(r.status.source, "fixed_fallback");
  assert.equal(r.status.failures, 1);
});

test("feed: stop() aborts an in-flight fetch", async () => {
  let seen = null;
  const feed = createLiveTipFloorFeed({
    fetchImpl: (url, init) => {
      seen = init.signal;
      return new Promise((resolve, reject) => {
        init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
      });
    },
    monoNowMs: () => 1_000,
    setIntervalFn: () => ({ id: 1 }),
    clearIntervalFn: () => {},
  });
  feed.start();
  const pending = feed.refresh(); // single-flight: the same in-flight read
  assert.equal(seen.aborted, false);
  feed.stop();
  assert.equal(seen.aborted, true);
  await pending;
  const r = feed.resolve({ tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n });
  assert.equal(r.status.reason, "LIVE_READ_FAILED");
  assert.equal(r.status.failures, 1);
});

test("runner: --once never builds the feed (no timer, no fetch), even when SOL_JITO_LIVE_TIP_FLOOR=1", () => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_TIP_FLOOR: "1" });
  let fetched = 0;
  const fetchImpl = async () => {
    fetched += 1;
  };
  assert.equal(buildRunnerTipFloorFeed(cfg, {}, fetchImpl, { once: true }), null);
  assert.equal(buildRunnerTipFloorFeed(cfg, { tipFloorFeed: { resolve() {} } }, fetchImpl, { once: true }), null);
  const loopFeed = buildRunnerTipFloorFeed(cfg, {}, fetchImpl, { once: false });
  assert.equal(loopFeed.enabled, true);
  assert.equal(fetched, 0);
});

// Review of 335a10d3 (P1): an unhealthy obligation whose Jito calibration is not executable must be rejected with the
// calibrator's own reason, never crash the scan (the reject path read `jito` before it was declared: a TDZ ReferenceError
// that aborted the whole scan cycle, with the live tip floor OFF).
test("review r2 P1: a non-executable liquidation calibration is rejected with its reason and never aborts the batch or the cycle", async (t) => {
  const dust = { ...LIQ, obligationId: "liq-dust-below-min-profit", maxRepayUsdMicros: 100_000n }; // gross ~$0.0045: BELOW_MIN_PROFIT_BEFORE_TIP_FLOOR
  const env = { SOL_JITO_LIVE_ARMED: "0" }; // feature flag OFF (the default)
  const cfg = loadRunnerConfig(env, { stateDir: tmp(t), useSample: true });
  const scan = scanLendingLiquidations([dust, LIQ], cfg.jitoConfig);
  const d = scan.results.find((r) => r.obligationId === "liq-dust-below-min-profit");
  assert.equal(d.executable, false);
  assert.equal(d.reason, "BELOW_MIN_PROFIT_BEFORE_TIP_FLOOR");
  assert.equal(d.jito?.executable, false, "the failed calibration is carried for the record");
  assert.equal(scan.results.find((r) => r.obligationId === LIQ.obligationId).executable, true, "the healthy sibling still plans");
  // the whole cycle completes and still reports the executable liquidation
  const cycle = await runScanOnce({ env, config: cfg, obligations: [dust, LIQ], lstOpportunities: [] });
  assert.equal(cycle.lendingSummary.results.length, 2);
  assert.ok(cycle.lendingSummary.results.some((r) => r.obligationId === LIQ.obligationId && r.executable));
});
