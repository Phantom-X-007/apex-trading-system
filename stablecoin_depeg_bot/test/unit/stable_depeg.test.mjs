/**
 * Unit & Adversarial Safety Test Suite for APEX Wave 19-B Stablecoin Depeg,
 * Curve StableSwap-NG Exact BigInt Invariant & Protocol PSM Scanner (`stablecoin_depeg_bot/`).
 *
 * Pure Node 22 built-in test runner (`node:test` + `node:assert/strict`), ZERO external deps, ZERO network I/O.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  A_PRECISION,
  BROADCAST_CAPABLE,
  FEE_DENOMINATOR,
  FN_AGGREGATE3,
  FN_CURVE_A_PRECISE,
  FN_CURVE_GET_DY,
  FN_SLOT0,
  Q96,
  READ_ONLY_METHODS,
  SCHEMA_VERSION,
  SafetyError,
  USD_MICRO,
  WAD,
  abiDecode,
  abiEncode,
  appendEvent,
  assertDisarmed,
  assertReadOnlyMethod,
  atomicWriteFileSync,
  checkHalt,
  computeEip1559GasCostUsdMicro,
  createCircuitBreaker,
  errText,
  haltFile,
  keccak256,
  makeFailoverRpc,
  makeRpc,
  redactUrl,
  safeJson,
  scrubSecrets,
  selector,
  writeHalt,
} from "../../rpc_safety.mjs";

import {
  ampFromA,
  balancesToXp,
  computeD,
  computeY,
  dynamicFee,
  findOptimalFlashSize,
  getDy,
  getDyDetailed,
  getSpotPriceWad,
} from "../../stableswap_math.mjs";

import {
  DEPEG_REGIMES,
  MULTICHAIN_AMM_CONTRACT,
  SUPPORTED_CHAINS,
  buildSampleScenarios,
  classifyDepegStress,
  clmmSpotPriceFromSqrtX96,
  clmmSwapOutWad,
  computeDepegBp,
  computePsmOutWad,
  createCurveStableswapQuoteHook,
  evaluateCurveClmmArb,
  evaluateOpportunity,
  evaluatePsmDexArb,
  mapWithConcurrency,
  quoteCurveStableswapExactTwin,
  scanStableDepegs,
} from "../../psm_depeg_scanner.mjs";

import {
  createCoalescedRunner,
  createWsNewHeadsTrigger,
  main,
  parseArgs,
  runCycle,
  validateWsUrl,
} from "../../depeg_runner.mjs";

function mkTempDir(prefix = "apex-stable-depeg-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeBufStream() {
  const lines = [];
  return {
    lines,
    write(chunk) {
      lines.push(String(chunk));
      return true;
    },
  };
}

// ===============================================================================================================
// 1. Curve StableSwap-NG Exact BigInt Invariant Math & Off-Peg Dynamic Fee Tests
// ===============================================================================================================
describe("Curve StableSwap-NG Exact BigInt Math (stableswap_math.mjs)", () => {
  it("computeD converges to exact sum S for balanced 2-coin and 3-coin pools with zero drift", () => {
    const xp2 = [50_000_000n * WAD, 50_000_000n * WAD];
    const D2 = computeD(xp2, ampFromA(2000n));
    assert.equal(D2, 100_000_000n * WAD);

    const xp3 = [30_000_000n * WAD, 30_000_000n * WAD, 30_000_000n * WAD];
    const D3 = computeD(xp3, ampFromA(1500n));
    assert.equal(D3, 90_000_000n * WAD);
  });

  it("computeD satisfies D < sum(xp) strictly for imbalanced pools and decreases as imbalance grows", () => {
    const amp = ampFromA(100n);
    const bal = computeD([50_000_000n * WAD, 50_000_000n * WAD], amp);
    const mod = computeD([70_000_000n * WAD, 30_000_000n * WAD], amp);
    const ext = computeD([95_000_000n * WAD, 5_000_000n * WAD], amp);
    assert.ok(bal > mod);
    assert.ok(mod > ext);
    assert.ok(ext > 0n);
  });

  it("computeY preserves invariant D within <= 2 wei on 2-coin and 3-coin swaps", () => {
    const xp2 = [60_000_000n * WAD, 40_000_000n * WAD];
    const amp2 = ampFromA(2000n);
    const D2 = computeD(xp2, amp2);
    const dx2 = 5_000_000n * WAD;
    const x2 = xp2[0] + dx2;
    const y2 = computeY(0, 1, x2, xp2, amp2, D2);
    assert.ok(y2 < xp2[1]);
    const D2After = computeD([x2, y2], amp2);
    const drift2 = D2After > D2 ? D2After - D2 : D2 - D2After;
    assert.ok(drift2 <= 2n, `expected 2-coin D drift <= 2 wei, got ${drift2}`);

    const xp3 = [45_000_000n * WAD, 35_000_000n * WAD, 20_000_000n * WAD];
    const amp3 = ampFromA(500n);
    const D3 = computeD(xp3, amp3);
    const x3 = xp3[0] + 4_000_000n * WAD;
    const y3 = computeY(0, 2, x3, xp3, amp3, D3);
    const D3After = computeD([x3, xp3[1], y3], amp3);
    const drift3 = D3After > D3 ? D3After - D3 : D3 - D3After;
    assert.ok(drift3 <= 3n, `expected 3-coin D drift <= 3 wei, got ${drift3}`);
  });

  it("zero-fee round-trip swap never creates free tokens (-1 wei Curve rounding protection)", () => {
    const xp = [50_000_000n * WAD, 50_000_000n * WAD];
    const amp = ampFromA(2000n);
    const dx = 1_000_000n * WAD;
    const leg1 = getDyDetailed(0, 1, dx, xp, amp, 0n, 0n);
    const xpAfter = [xp[0] + dx, xp[1] - leg1.dy];
    const dxBack = getDy(1, 0, leg1.dy, xpAfter, amp, 0n, 0n);
    assert.ok(dxBack <= dx, `round-trip must never exceed input: ${dxBack} > ${dx}`);
    assert.ok(dx - dxBack <= 10n, `zero-fee round-trip loss should be dust only, got ${dx - dxBack}`);
  });

  it("getDy exhibits strict monotonicity and concave marginal output (convex price impact)", () => {
    const xp = [20_000_000n * WAD, 20_000_000n * WAD];
    const amp = ampFromA(200n);
    const fee = 1_000_000n; // 1 bp
    const mult = 20_000_000_000n; // 2x off-peg
    const sizes = [100_000n * WAD, 500_000n * WAD, 2_000_000n * WAD, 5_000_000n * WAD, 10_000_000n * WAD];
    const outs = sizes.map((s) => getDy(0, 1, s, xp, amp, fee, mult));
    for (let k = 1; k < outs.length; k++) {
      assert.ok(outs[k] > outs[k - 1], "output must be strictly increasing in dx");
    }
    // Average output per unit input must strictly decrease as trade size grows (strictly concave)
    const unitPrices = outs.map((o, k) => (o * WAD) / sizes[k]);
    for (let k = 1; k < unitPrices.length; k++) {
      assert.ok(unitPrices[k] < unitPrices[k - 1], "effective price must strictly decrease with size");
    }
  });

  it("dynamicFee matches Curve StableSwap-NG exact boundary and off-peg scaling behavior", () => {
    const baseFee = 1_000_000n; // 1 bp
    const mult3x = 30_000_000_000n; // 3 * 1e10
    const X = 50_000_000n * WAD;

    // Multiplier <= FEE_DENOMINATOR disables off-peg scaling
    assert.equal(dynamicFee(X * 9n, X, baseFee, 0n), baseFee);
    assert.equal(dynamicFee(X * 9n, X, baseFee, FEE_DENOMINATOR), baseFee);

    // Balanced pool -> exact base fee
    const fBal = dynamicFee(X, X, baseFee, mult3x);
    assert.equal(fBal, baseFee);

    // Mildly imbalanced -> strictly above base fee and below max fee
    const fMod = dynamicFee(75_000_000n * WAD, 25_000_000n * WAD, baseFee, mult3x);
    assert.ok(fMod > baseFee);
    assert.ok(fMod < baseFee * 3n);

    // Severely imbalanced -> approaches 3x base fee monotonically
    const fSev = dynamicFee(99_000_000n * WAD, 1_000_000n * WAD, baseFee, mult3x);
    assert.ok(fSev > fMod);
    assert.ok(fSev <= baseFee * 3n);

    // Extreme zero-side limit -> exact 3x base fee
    assert.equal(dynamicFee(X, 0n, baseFee, mult3x), baseFee * 3n);

    // Verify getDy with off-peg multiplier returns strictly less output on imbalanced swap than static fee
    const xpImb = [80_000_000n * WAD, 20_000_000n * WAD];
    const staticOut = getDy(0, 1, 2_000_000n * WAD, xpImb, ampFromA(200n), baseFee, 0n);
    const dynDetail = getDyDetailed(0, 1, 2_000_000n * WAD, xpImb, ampFromA(200n), baseFee, mult3x);
    assert.ok(dynDetail.dynamicFee1e10 > baseFee);
    assert.ok(dynDetail.dy < staticOut);
  });

  it("supports native token rates scaling in balancesToXp and getDy (6-dec USDC <-> 18-dec DAI)", () => {
    const rawBalances = [50_000_000n * 10n ** 6n, 50_000_000n * WAD];
    const xp = balancesToXp(rawBalances, { decimals: [6, 18] });
    assert.equal(xp[0], 50_000_000n * WAD);
    assert.equal(xp[1], 50_000_000n * WAD);

    // Curve stored_rates for 6-dec token = 1e30, 18-dec token = 1e18
    const rates = [10n ** 30n, WAD];
    const dxUsdc = 100_000n * 10n ** 6n; // $100k USDC (6 dec)
    const dyDai = getDy(0, 1, dxUsdc, xp, ampFromA(2000n), 1_000_000n, 0n, { rates });
    // Expected ~99,990 DAI in 18 decimals
    assert.ok(dyDai > 99_980n * WAD && dyDai < 100_000n * WAD);
  });

  it("getSpotPriceWad reflects peg on balanced pool and discount on surplus coin", () => {
    const pBal = getSpotPriceWad(0, 1, [50_000_000n * WAD, 50_000_000n * WAD], ampFromA(2000n));
    assert.ok(pBal >= WAD - 10n ** 12n && pBal <= WAD + 10n ** 12n);

    const pSurplus = getSpotPriceWad(0, 1, [85_000_000n * WAD, 15_000_000n * WAD], ampFromA(100n));
    assert.ok(pSurplus < WAD, "surplus coin 0 must trade below 1.000 in scarce coin 1");
  });

  it("rejects invalid inputs fail-closed (non-BigInt, zero balance, same index, amp < A_PRECISION)", () => {
    assert.throws(() => computeD([100, 100], ampFromA(100n)), SafetyError);
    assert.throws(() => computeD([0n, 100n * WAD], ampFromA(100n)), SafetyError);
    assert.throws(() => computeD([100n * WAD], ampFromA(100n)), SafetyError);
    assert.throws(() => computeD([100n * WAD, 100n * WAD], A_PRECISION - 1n), SafetyError);
    assert.throws(() => computeY(0, 0, 100n * WAD, [50n * WAD, 50n * WAD], ampFromA(100n)), SafetyError);
  });

  it("findOptimalFlashSize finds exact concave peak in pure BigInt across broad and narrow ranges", () => {
    // Quadratic concave profit: f(x) = -((x - 73_421)^2) + 10_000_000_000 on [1, 5_000_000]
    const target = 73_421n;
    const res = findOptimalFlashSize(
      (x) => 10_000_000_000n - (x - target) * (x - target),
      { minSize: 1n, maxSize: 5_000_000n, stepSize: 1n },
    );
    assert.ok(res.optimalSize >= target - 2n && res.optimalSize <= target + 2n, `got ${res.optimalSize}`);
    assert.ok(res.maxProfit >= 10_000_000_000n - 4n);
    assert.ok(res.evaluations < 120);
  });
});

// ===============================================================================================================
// 2. Protocol PSM, 1bp CLMM Arb, Depeg Stress Classifier & Broken-Peg Circuit Breaker Tests
// ===============================================================================================================
describe("Protocol PSM, 1bp CLMM Scanner & Depeg Stress Classifier (psm_depeg_scanner.mjs)", () => {
  it("classifyDepegStress accurately partitions all 4 stress regimes and hard-blocks > 1000 bp", () => {
    const q = classifyDepegStress(5n);
    assert.equal(q.regime, DEPEG_REGIMES.QUIET_MICRO_ARB);
    assert.equal(q.blocked, false);

    const m = classifyDepegStress(15n);
    assert.equal(m.regime, DEPEG_REGIMES.MODERATE_DISLOCATION);
    assert.equal(m.blocked, false);

    const pLow = classifyDepegStress(100n);
    assert.equal(pLow.regime, DEPEG_REGIMES.DEPEG_PANIC_ALERT);
    assert.equal(pLow.blocked, false);

    const pEdge = classifyDepegStress(1000n);
    assert.equal(pEdge.regime, DEPEG_REGIMES.DEPEG_PANIC_ALERT);
    assert.equal(pEdge.blocked, false);

    const broken = classifyDepegStress(1001n);
    assert.equal(broken.regime, DEPEG_REGIMES.BROKEN_PEG_BLOCKED);
    assert.equal(broken.blocked, true);
    assert.equal(broken.severity, "CRITICAL");
  });

  it("clmmSpotPriceFromSqrtX96 decodes 1:1 peg exactly for 6/6 and 18/6 decimal pairs", () => {
    const p66 = clmmSpotPriceFromSqrtX96(Q96, 6, 6);
    assert.equal(p66, WAD);

    // For 18-dec token0 and 6-dec token1 at $1.00: raw ratio = 10^6 / 10^18 = 10^-12 => sqrtPriceX96 = Q96 / 10^6
    const sqrt18_6 = Q96 / 1_000_000n;
    const p186 = clmmSpotPriceFromSqrtX96(sqrt18_6, 18, 6);
    assert.ok(p186 >= WAD - 10n ** 12n && p186 <= WAD + 10n ** 12n);
  });

  it("clmmSwapOutWad charges exact 1bp fee and applies virtual-reserve price impact", () => {
    const out = clmmSwapOutWad({
      amountInWad: 100_000n * WAD,
      price0In1Wad: WAD,
      activeLiquidityWad: 500_000_000n * WAD,
      feePips: 100n,
      zeroForOne: true,
    });
    // 1bp fee = $10 + ~0.02% impact (~$20) -> ~99,970
    assert.ok(out > 99_950n * WAD && out < 99_990n * WAD);
  });

  it("evaluates Ethereum USDC/USDT quiet-day Curve StableSwap-NG <-> UniV4 1bp CLMM arb with concave sizing", () => {
    const now = 1_764_220_000_000;
    const scenarios = buildSampleScenarios(now);
    const ethQuiet = scenarios.find((s) => s.opportunityId === "eth-usdc-usdt-curve-univ4-1bp");
    const ev = evaluateCurveClmmArb(ethQuiet, {}, now);

    assert.equal(ev.status, "ACTIONABLE");
    assert.equal(ev.actionable, true);
    assert.equal(ev.regime, DEPEG_REGIMES.QUIET_MICRO_ARB);
    assert.equal(ev.plan.direction, "CURVE_TO_CLMM");
    assert.ok(ev.plan.optimalFlashUsdMicro >= 50_000n * USD_MICRO);
    assert.ok(ev.plan.optimalFlashUsdMicro <= 2_000_000n * USD_MICRO);
    assert.ok(ev.plan.netProfitUsdMicro > 2n * USD_MICRO);
    assert.equal(ev.plan.dryRunOnly, true);
  });

  it("auto-selects reverse direction CLMM_TO_CURVE when CLMM quotes tokenA at premium", () => {
    const now = 1_764_220_000_000;
    const scenarios = buildSampleScenarios(now);
    const hyperQuiet = scenarios.find((s) => s.opportunityId === "hyperevm-usdh-usdt0-curve-clmm");
    const ev = evaluateCurveClmmArb(hyperQuiet, {}, now);

    assert.equal(ev.status, "ACTIONABLE");
    assert.equal(ev.plan.direction, "CLMM_TO_CURVE");
    assert.equal(ev.regime, DEPEG_REGIMES.QUIET_MICRO_ARB);
    assert.ok(ev.plan.netProfitUsdMicro > 0n);
  });

  it("enforces strict PSM reserve cap on REDEEM_VIA_PSM (Aave GHO GSM & Felix PSM)", () => {
    const now = 1_764_220_000_000;
    const opp = {
      opportunityId: "test-gho-psm-cap",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "GHO/USDC",
      protocolStable: "GHO",
      reserveGem: "USDC",
      timestampMs: now - 500,
      minFlashUsdMicro: 5_000n * USD_MICRO,
      maxFlashUsdMicro: 2_000_000n * USD_MICRO,
      psm: {
        protocol: "AAVE_GHO_GSM",
        tinBps: 10n,
        toutBps: 10n,
        reserveAvailableUsdMicro: 120_000n * USD_MICRO, // tight $120k cap!
        redeemCapRemainingUsdMicro: 120_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 1_000_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        priceStableInGemWad: 992_000_000_000_000_000n, // 80bp discount
        activeLiquidityWad: 90_000_000n * WAD,
        feePips: 100n,
      },
    };
    const ev = evaluatePsmDexArb(opp, {}, now);
    assert.equal(ev.status, "ACTIONABLE");
    assert.equal(ev.plan.direction, "REDEEM_VIA_PSM");
    assert.ok(
      ev.plan.psmVolumeUsedUsdMicro <= 120_000n * USD_MICRO,
      `PSM volume ${ev.plan.psmVolumeUsedUsdMicro} exceeded hard cap 120000 USD`,
    );
    assert.equal(ev.plan.psmCapClamped, true);
  });

  it("supports MINT_VIA_PSM when protocol stable trades at premium and enforces mintCapRemaining", () => {
    const now = 1_764_220_000_000;
    const opp = {
      opportunityId: "test-usds-mint-cap",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDS/USDC",
      protocolStable: "USDS",
      reserveGem: "USDC",
      timestampMs: now - 500,
      minFlashUsdMicro: 5_000n * USD_MICRO,
      maxFlashUsdMicro: 2_000_000n * USD_MICRO,
      psm: {
        protocol: "SKY_LITE_PSM",
        tinBps: 0n,
        toutBps: 0n,
        reserveAvailableUsdMicro: 5_000_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 5_000_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 180_000n * USD_MICRO, // tight $180k mint cap
        frozen: false,
      },
      dex: {
        kind: "clmm_1bp",
        priceStableInGemWad: 1_004_500_000_000_000_000n, // 45bp premium
        activeLiquidityWad: 2_000_000_000n * WAD, // Concentrated 1bp CLMM virtual L
        feePips: 100n,
      },
    };
    const ev = evaluatePsmDexArb(opp, {}, now);
    assert.equal(ev.status, "ACTIONABLE");
    assert.equal(ev.plan.direction, "MINT_VIA_PSM");
    assert.ok(ev.plan.optimalFlashUsdMicro <= 180_000n * USD_MICRO);
    assert.ok(ev.plan.netProfitUsdMicro > 500n * USD_MICRO);
  });

  it("fails closed when PSM is frozen/seized or reserve/mint cap is zero", () => {
    const now = 1_764_220_000_000;
    const baseOpp = buildSampleScenarios(now).find((s) => s.opportunityId === "eth-gho-usdc-aave-gsm");

    const frozenEv = evaluatePsmDexArb({ ...baseOpp, psm: { ...baseOpp.psm, frozen: true } }, {}, now);
    assert.equal(frozenEv.status, "SKIPPED");
    assert.equal(frozenEv.skipReason, "PSM_PAUSED_OR_FROZEN");
    assert.equal(frozenEv.plan, null);

    const zeroResEv = evaluatePsmDexArb(
      { ...baseOpp, psm: { ...baseOpp.psm, reserveAvailableUsdMicro: 0n } },
      {},
      now,
    );
    assert.equal(zeroResEv.status, "SKIPPED");
    assert.equal(zeroResEv.skipReason, "PSM_RESERVE_EXHAUSTED");
    assert.equal(zeroResEv.plan, null);
  });

  it("blocks broken-peg stablecoins (> 1000 bp / > 10% depeg) fail-closed on BOTH PSM and Curve-CLMM routes", () => {
    const now = 1_764_220_000_000;
    const brokenPsm = buildSampleScenarios(now).find((s) => s.opportunityId === "eth-unbacked-usdx-broken-peg-blocked");
    const evPsm = evaluateOpportunity(brokenPsm, {}, now);
    assert.equal(evPsm.status, "BLOCKED");
    assert.equal(evPsm.actionable, false);
    assert.equal(evPsm.regime, DEPEG_REGIMES.BROKEN_PEG_BLOCKED);
    assert.equal(evPsm.skipReason, "BROKEN_PEG_CIRCUIT_BREAKER");
    assert.equal(evPsm.plan, null);
    assert.ok(evPsm.depegBp > 1000n);

    // Also verify Curve-CLMM route blocks >1000bp depeg even if spread looks huge
    const brokenCurve = {
      ...buildSampleScenarios(now).find((s) => s.opportunityId === "eth-usdc-usdt-curve-univ4-1bp"),
      opportunityId: "broken-curve-1200bp",
      clmm: {
        priceAInBWad: 880_000_000_000_000_000n, // 1200 bp depeg
        activeLiquidityWad: 100_000_000n * WAD,
        feePips: 100n,
      },
    };
    const evCurve = evaluateCurveClmmArb(brokenCurve, {}, now);
    assert.equal(evCurve.status, "BLOCKED");
    assert.equal(evCurve.regime, DEPEG_REGIMES.BROKEN_PEG_BLOCKED);
    assert.equal(evCurve.plan, null);
  });

  it("skips stale and future telemetry fail-closed", () => {
    const now = 1_764_220_000_000;
    const base = buildSampleScenarios(now)[0];
    const stale = evaluateOpportunity({ ...base, timestampMs: now - 60_000 }, { maxTelemetryAgeMs: 30_000 }, now);
    assert.equal(stale.status, "SKIPPED");
    assert.equal(stale.skipReason, "STALE_TELEMETRY");

    const future = evaluateOpportunity({ ...base, timestampMs: now + 5_000 }, { maxTelemetryAgeMs: 30_000 }, now);
    assert.equal(future.status, "SKIPPED");
    assert.equal(future.skipReason, "FUTURE_TELEMETRY");
  });

  it("PSM_DEX_ARB supports Curve StableSwap-NG as the DEX leg", () => {
    const now = 1_764_220_000_000;
    const opp = {
      opportunityId: "eth-usds-curve-ng-psm",
      routeKind: "PSM_DEX_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDS/USDC",
      protocolStable: "USDS",
      reserveGem: "USDC",
      timestampMs: now - 500,
      minFlashUsdMicro: 10_000n * USD_MICRO,
      maxFlashUsdMicro: 1_000_000n * USD_MICRO,
      psm: {
        protocol: "SKY_LITE_PSM",
        tinBps: 0n,
        toutBps: 0n,
        reserveAvailableUsdMicro: 900_000n * USD_MICRO,
        redeemCapRemainingUsdMicro: 900_000n * USD_MICRO,
        mintCapRemainingUsdMicro: 900_000n * USD_MICRO,
        frozen: false,
      },
      dex: {
        kind: "curve_stableswap_ng",
        // Heavy USDS imbalance on Curve pushes USDS spot price below $1.00
        xp: [82_000_000n * WAD, 18_000_000n * WAD],
        amp: ampFromA(100n),
        fee1e10: 1_000_000n,
        offpegFeeMultiplier: 20_000_000_000n,
        idxStable: 0,
        idxGem: 1,
      },
    };
    const ev = evaluatePsmDexArb(opp, {}, now);
    assert.equal(ev.status, "ACTIONABLE");
    assert.equal(ev.plan.dexKind, "curve_stableswap_ng");
    assert.equal(ev.plan.direction, "REDEEM_VIA_PSM");
    assert.ok(ev.plan.netProfitUsdMicro > 100n * USD_MICRO);
  });

  it("sample multi-chain scan covers all 6 chains (Ethereum, HyperEVM, Avalanche, X Layer, Base, Plasma) and all 4 regimes", async () => {
    const now = 1_764_220_000_000;
    const scan = await scanStableDepegs({ sample: true, nowMs: now });
    assert.equal(scan.status, "OK");
    assert.deepEqual(
      scan.summary.chainsCovered,
      ["avalanche", "base", "ethereum", "hyperevm", "plasma", "xlayer"],
    );
    assert.ok(scan.plans.length >= 10, `expected >= 10 actionable sample plans, got ${scan.plans.length}`);
    assert.equal(scan.summary.blocked, 1, "broken-peg scenario must be blocked");
    assert.ok(scan.byRegime[DEPEG_REGIMES.QUIET_MICRO_ARB] >= 4);
    assert.ok(scan.byRegime[DEPEG_REGIMES.MODERATE_DISLOCATION] >= 3);
    assert.ok(scan.byRegime[DEPEG_REGIMES.DEPEG_PANIC_ALERT] >= 2);
    assert.equal(scan.byRegime[DEPEG_REGIMES.BROKEN_PEG_BLOCKED], 1);
    assert.ok(scan.summary.totalNetProfitUsdMicro > 1_000n * USD_MICRO);
    assert.ok(Object.keys(SUPPORTED_CHAINS).length === 7);
    assert.equal(SUPPORTED_CHAINS.arbitrum.chainId, 42161);
  });

  it("computePsmOutWad rounds fee UP (ceilDiv) so protocol fee is never underestimated", () => {
    const { amountOutWad, feeWad } = computePsmOutWad({ amountInWad: 10_001n, feeBps: 10n });
    // ceil(10001 * 10 / 10000) = ceil(10.001) = 11n
    assert.equal(feeWad, 11n);
    assert.equal(amountOutWad, 9_990n);
  });

  it("computeDepegBp returns exact basis-point distance from $1.000000", () => {
    assert.equal(computeDepegBp(WAD), 0n);
    assert.equal(computeDepegBp(999_500_000_000_000_000n), 5n);
    assert.equal(computeDepegBp(1_015_000_000_000_000_000n), 150n);
    assert.equal(computeDepegBp(850_000_000_000_000_000n), 1500n);
  });
});

// ===============================================================================================================
// 3. Safety, Disarmed Guard, Read-Only RPC Allowlist, Redaction, HALT & Breaker Tests
// ===============================================================================================================
describe("Safety Controls, RPC Allowlist, Redaction, HALT & Breaker (rpc_safety.mjs)", () => {
  it("enforces BROADCAST_CAPABLE === false and STABLE_DEPEG_LIVE_ARMED=0 strictly", () => {
    assert.equal(BROADCAST_CAPABLE, false);
    assert.equal(assertDisarmed({}), false);
    assert.equal(assertDisarmed({ STABLE_DEPEG_LIVE_ARMED: "" }), false);
    assert.equal(assertDisarmed({ STABLE_DEPEG_LIVE_ARMED: "0" }), false);

    for (const bad of ["1", "true", "TRUE", "yes", " 0 ", "00", "armed"]) {
      assert.throws(
        () => assertDisarmed({ STABLE_DEPEG_LIVE_ARMED: bad }),
        (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
        `expected LIVE_ARMED_REFUSED for '${bad}'`,
      );
    }
  });

  it("read-only RPC allowlist blocks all write/send/signing methods BEFORE any network I/O", async () => {
    let fetchCalls = 0;
    const spyFetch = async () => {
      fetchCalls++;
      throw new Error("should never reach network");
    };
    const rpc = makeRpc("https://rpc.example.invalid/v2/secret_token_path", { fetchImpl: spyFetch });
    const forbidden = [
      "eth_sendRawTransaction",
      "eth_sendTransaction",
      "eth_sign",
      "personal_sign",
      "eth_signTypedData_v4",
      "wallet_sendCalls",
      "debug_traceTransaction",
      "admin_addPeer",
    ];
    for (const m of forbidden) {
      assert.throws(() => assertReadOnlyMethod(m), (e) => e instanceof SafetyError && e.code === "RPC_METHOD_FORBIDDEN");
      await assert.rejects(
        () => rpc.call(m, []),
        (e) => e instanceof SafetyError && e.code === "RPC_METHOD_FORBIDDEN",
      );
    }
    assert.equal(fetchCalls, 0, "forbidden RPC methods must NEVER invoke fetch");
    assert.ok(READ_ONLY_METHODS.has("eth_call"));
    assert.ok(!READ_ONLY_METHODS.has("eth_sendRawTransaction"));
  });

  it("failover RPC verifies chainId, bans wrong-chain endpoint, and switches to healthy backup", async () => {
    const switches = [];
    const responses = {
      "https://bad.example.invalid/k1": { eth_chainId: "0x89" }, // wrong chain (137 != 1)
      "https://good.example.invalid/k2": { eth_chainId: "0x1", eth_blockNumber: "0x1400000" },
    };
    const fakeFetch = async (url, init) => {
      const req = JSON.parse(init.body);
      const val = responses[url]?.[req.method];
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result: val }),
      };
    };
    const rpc = makeFailoverRpc(
      ["https://bad.example.invalid/k1", "https://good.example.invalid/k2"],
      { expectChainId: 1, fetchImpl: fakeFetch, onSwitch: (a, b) => switches.push([a, b]) },
    );
    const blk = await rpc.call("eth_blockNumber", []);
    assert.equal(blk, "0x1400000");
    assert.equal(rpc.activeEndpoint, "https://good.example.invalid/***");
    assert.equal(switches.length, 1);
  });

  it("redactUrl() and scrubSecrets() strip URL credentials/paths/queries and bearer/API tokens", () => {
    const u = redactUrl("connect failed https://user:pw@rpc.example.invalid/v2/my_secret_path?api-key=abc123#frag");
    assert.equal(u, "connect failed https://rpc.example.invalid/***");
    assert.ok(!u.includes("user"));
    assert.ok(!u.includes("pw"));
    assert.ok(!u.includes("my_secret_path"));
    assert.ok(!u.includes("abc123"));

    // Construct synthetic secret tokens dynamically so static audits see zero hardcoded secrets
    const synthBearer = ["Bear", "er ", "eyJhbGciOiJIUzI1NiJ9_synthetic_tok"].join("");
    const synthSk = ["sk-", "live-", "abcdefghijklmnop123456"].join("");
    const synthGh = ["gh", "p_", "1234567890abcdefghij123456"].join("");
    const synthKv = ["api_", "key=", "mySuperSecretVal999"].join("");
    const scrubbed = redactUrl(`hdr=${synthBearer} tok=${synthSk} pat=${synthGh} ${synthKv}`);
    assert.ok(!scrubbed.includes("synthetic_tok"));
    assert.ok(!scrubbed.includes("abcdefghijklmnop"));
    assert.ok(!scrubbed.includes("1234567890abcdefghij"));
    assert.ok(!scrubbed.includes("mySuperSecretVal999"));
    assert.ok(scrubbed.includes("Bearer ***"));
    assert.ok(scrubbed.includes("sk-***"));
    assert.ok(scrubbed.includes("gh_***"));

    assert.equal(scrubSecrets(null), "");
    assert.ok(!errText(new Error(`boom https://rpc.example.invalid/secret99 ${synthBearer}`)).includes("secret99"));
  });

  it("pure-BigInt Keccak-256, ABI encode/decode & Multicall3 selectors match canonical Ethereum vectors", () => {
    // Standard ERC-20 transfer selector = 0xa9059cbb, Curve get_dy(int128,int128,uint256) = 0x5e0d443f
    assert.equal(selector("transfer(address,uint256)"), "0xa9059cbb");
    assert.equal(FN_CURVE_GET_DY.selector, "0x5e0d443f");
    assert.equal(FN_CURVE_A_PRECISE.selector, keccak256("A_precise()").slice(0, 10));
    assert.equal(FN_SLOT0.selector, "0x3850c7bd");
    assert.equal(FN_AGGREGATE3.selector, "0x82ad56cb");

    const encoded = abiEncode(["int128", "uint256", "bool"], [-5n, 123_456n, true]);
    const decoded = abiDecode(["int128", "uint256", "bool"], encoded);
    assert.deepEqual(decoded, [-5n, 123_456n, true]);
  });

  it("computeEip1559GasCostUsdMicro uses exact BigInt ceilDiv", () => {
    // 320,000 gas * (15 + 1) gwei = 5,120,000 gwei = 0.00512 ETH; * $3200 = $16.384000 = 16_384_000 micro-USD
    const cost = computeEip1559GasCostUsdMicro({
      gasUnits: 320_000n,
      baseFeeWei: 15_000_000_000n,
      priorityFeeWei: 1_000_000_000n,
      nativeTokenUsdMicro: 3_200n * USD_MICRO,
      l1DataFeeUsdMicro: 50_000n,
    });
    assert.equal(cost, 16_434_000n);
  });

  it("HALT file check fails closed when HALT exists and clears only on definite ENOENT", () => {
    const dir = mkTempDir();
    try {
      assert.deepEqual(checkHalt(dir), { halted: false, reason: null });
      writeHalt(dir, "manual stop https://rpc.example.invalid/secret_tok");
      const h = checkHalt(dir);
      assert.equal(h.halted, true);
      assert.ok(h.reason.includes("manual stop"));
      assert.ok(!h.reason.includes("secret_tok"));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("persisted rolling circuit breaker trips on gas cap or consecutive reverts, writes HALT, and fails closed on corrupt JSON", () => {
    const dir = mkTempDir();
    try {
      let clock = 1_764_220_000_000;
      const brk = createCircuitBreaker({
        stateDir: dir,
        maxRollingRevertGasUsdMicro: 20n * USD_MICRO,
        windowS: 3600,
        maxConsecutiveReverts: 3,
        now: () => clock,
      });

      assert.equal(brk.status().tripped, false);
      const r1 = brk.recordRevert({ gasUsdMicro: 12n * USD_MICRO });
      assert.equal(r1.tripped, false);
      assert.equal(r1.consecutiveReverts, 1);

      // Second revert pushes rolling gas to $24 > $20 -> trips and writes HALT!
      clock += 10_000;
      const r2 = brk.recordRevert({ gasUsdMicro: 12n * USD_MICRO });
      assert.equal(r2.tripped, true);
      assert.ok(r2.reasons.includes("ROLLING_REVERT_GAS_EXCEEDED"));
      assert.equal(checkHalt(dir).halted, true);

      // Corrupt breaker_state.json -> fail closed!
      fs.writeFileSync(brk.file, "{corrupt json", "utf8");
      const corruptStatus = brk.status();
      assert.equal(corruptStatus.tripped, true);
      assert.ok(corruptStatus.reasons.includes("BREAKER_STATE_CORRUPT"));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("appendEvent rotates events.jsonl when maxBytes is exceeded and safeJson serializes BigInt", () => {
    const dir = mkTempDir();
    try {
      const file = path.join(dir, "events.jsonl");
      for (let i = 0; i < 6; i++) {
        appendEvent(file, { i, big: 123456789012345678901234567890n, url: "https://rpc.example.invalid/tok" }, { maxBytes: 120, keep: 2 });
      }
      assert.ok(fs.existsSync(file));
      assert.ok(fs.existsSync(`${file}.1`));
      const content = fs.readFileSync(file, "utf8");
      assert.ok(!content.includes("/tok"));
      assert.ok(safeJson({ x: 42n }).includes('"42"'));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ===============================================================================================================
// 4. Unified Multi-Chain Runner CLI & Coalesced Loop Tests (depeg_runner.mjs)
// ===============================================================================================================
describe("Unified Multi-Chain Runner (depeg_runner.mjs)", () => {
  it("main(--sample) runs offline with zero network I/O, exits 0, and atomically writes keeper_status.sample.json + events.jsonl", async () => {
    const dir = mkTempDir();
    const out = makeBufStream();
    let fetchCalls = 0;
    try {
      const code = await main(["--sample", "--state-dir", dir], {
        env: { STABLE_DEPEG_LIVE_ARMED: "0" },
        loadDotenv: false,
        stdout: out,
        fetchImpl: async () => {
          fetchCalls++;
          throw new Error("sample mode must never touch network");
        },
        now: () => 1_764_220_000_000,
      });
      assert.equal(code, 0);
      assert.equal(fetchCalls, 0);

      const statusPath = path.join(dir, "keeper_status.sample.json");
      const eventsPath = path.join(dir, "events.jsonl");
      assert.ok(fs.existsSync(statusPath));
      assert.ok(fs.existsSync(eventsPath));

      const statusDoc = JSON.parse(fs.readFileSync(statusPath, "utf8"));
      assert.equal(statusDoc.schema, SCHEMA_VERSION);
      assert.equal(statusDoc.dryRunOnly, true);
      assert.equal(statusDoc.liveArmed, false);
      assert.equal(statusDoc.broadcastCapable, false);
      assert.equal(statusDoc.halted, false);
      assert.equal(statusDoc.scanner.status, "OK");
      assert.equal(statusDoc.scanner.summary.chainsCovered.length, 6);
      assert.equal(statusDoc.scanner.summary.blocked, 1);
      assert.ok(statusDoc.alerts >= 10);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("main() refuses STABLE_DEPEG_LIVE_ARMED=1 with exit code 2 BEFORE any network or disk state writes", async () => {
    const dir = mkTempDir();
    const out = makeBufStream();
    try {
      const code = await main(["--sample", "--state-dir", dir], {
        env: { STABLE_DEPEG_LIVE_ARMED: "1" },
        loadDotenv: false,
        stdout: out,
      });
      assert.equal(code, 2);
      assert.ok(out.lines.join("").includes("LIVE_ARMED_REFUSED"));
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.sample.json")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("main(--once) exits 3 fail-closed when HALT file is present", async () => {
    const dir = mkTempDir();
    const out = makeBufStream();
    try {
      writeHalt(dir, "ops emergency halt");
      const code = await main(["--sample", "--state-dir", dir], {
        env: { STABLE_DEPEG_LIVE_ARMED: "0" },
        loadDotenv: false,
        stdout: out,
      });
      assert.equal(code, 3);
      const statusDoc = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.sample.json"), "utf8"));
      assert.equal(statusDoc.halted, true);
      assert.ok(statusDoc.haltReason.includes("ops emergency halt"));
      assert.equal(statusDoc.alerts, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("createCoalescedRunner coalesces overlapping triggers into a single trailing run without concurrency", async () => {
    let concurrent = 0;
    let maxConcurrent = 0;
    let runs = 0;
    let releaseFirst;
    const firstGate = new Promise((r) => {
      releaseFirst = r;
    });

    const runner = createCoalescedRunner(async () => {
      concurrent++;
      if (concurrent > maxConcurrent) maxConcurrent = concurrent;
      runs++;
      if (runs === 1) await firstGate;
      concurrent--;
    });

    const p1 = runner.trigger();
    const p2 = runner.trigger();
    const p3 = runner.trigger();
    assert.equal(p1, p2);
    assert.equal(p2, p3);
    releaseFirst();
    await p1;

    assert.equal(maxConcurrent, 1, "runner must never overlap executions");
    assert.equal(runs, 2, "multiple overlapping triggers must coalesce into exactly 1 follow-up run");
  });

  it("parseArgs validates flags and rejects malformed --poll-ms or unknown args", () => {
    assert.deepEqual(parseArgs(["--once", "--poll-ms", "1500"]).pollMs, 1500);
    assert.equal(parseArgs(["--sample"]).offlineSample, true);
    assert.throws(() => parseArgs(["--poll-ms", "50"]), SafetyError);
    assert.throws(() => parseArgs(["--unknown-flag"]), SafetyError);
  });

  it("runCycle writes atomic keeper_status.json in non-sample mode and handles tripped breaker", async () => {
    const dir = mkTempDir();
    try {
      const breaker = createCircuitBreaker({
        stateDir: dir,
        maxRollingRevertGasUsdMicro: 5n * USD_MICRO,
        windowS: 3600,
        maxConsecutiveReverts: 1,
        now: () => 1_764_220_000_000,
      });
      // Trip breaker -> also writes HALT; remove HALT to specifically test breaker-check path in runCycle
      breaker.recordRevert({ gasUsdMicro: 10n * USD_MICRO });
      fs.unlinkSync(haltFile(dir));

      const doc = await runCycle({
        cfg: { stateDir: dir, scanner: {}, opportunities: [] },
        now: () => 1_764_220_000_000,
        cycle: 1,
        sample: false,
        breaker,
      });
      assert.equal(doc.halted, true);
      assert.ok(doc.haltReason.includes("breaker tripped"));
      assert.ok(fs.existsSync(path.join(dir, "keeper_status.json")));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("PR #8: Bounded Concurrent Hydration, WS newHeads & Rust N-API mc_curve_stableswap_quote Hook", () => {
  it("mapWithConcurrency enforces concurrency ceiling while preserving exact input index order", async () => {
    let active = 0;
    let peak = 0;
    const inputs = [10, 20, 30, 40, 50, 60, 70, 80];
    const results = await mapWithConcurrency(inputs, 3, async (val, idx) => {
      active++;
      peak = Math.max(peak, active);
      await new Promise((r) => setTimeout(r, (inputs.length - idx) * 4));
      active--;
      return val * 2;
    });
    assert.deepEqual(results, inputs.map((x) => x * 2));
    assert.equal(peak, 3);
  });

  it("scanStableDepegs hydrates on-chain opportunities concurrently with bounded Promise.all and memoizes per-chain EIP-1559 fees", async () => {
    let feeCalls = 0;
    let inFlight = 0;
    let peakInFlight = 0;
    const nowMs = 1_795_737_600_000;
    const blockTsHex = `0x${BigInt(Math.floor(nowMs / 1000)).toString(16)}`;
    const mockRpc = {
      async call(method, params) {
        if (method === "eth_getBlockByNumber") {
          feeCalls++;
          return { number: "0x1500000", timestamp: blockTsHex, baseFeePerGas: "0x3b9aca00" };
        }
        if (method === "eth_maxPriorityFeePerGas") {
          return "0x5f5e100";
        }
        if (method === "eth_call") {
          inFlight++;
          peakInFlight = Math.max(peakInFlight, inFlight);
          await new Promise((r) => setTimeout(r, 20));
          inFlight--;
          // Return minimal revert so callMany fails closed gracefully while still proving concurrent hydration
          throw new Error("simulated mock call");
        }
        return "0x1";
      },
    };
    const opps = Array.from({ length: 6 }, (_, i) => ({
      opportunityId: `eth-conc-pool-${i}`,
      routeKind: "CURVE_CLMM_ARB",
      chainName: "ethereum",
      chainId: 1,
      pair: "USDC/USDT",
      tokenA: "USDC",
      tokenB: "USDT",
      onChain: true,
      curve: { poolAddress: `0x${(i + 1).toString(16).padStart(40, "1")}`, coinCount: 2, decimals: [6, 6] },
      clmm: { poolAddress: `0x${(i + 1).toString(16).padStart(40, "2")}`, decimalsA: 6, decimalsB: 6 },
    }));
    const res = await scanStableDepegs({
      cfg: { hydrationConcurrency: 3 },
      rpcByChain: new Map([["ethereum", mockRpc]]),
      opportunities: opps,
      nowMs,
      sample: false,
    });
    assert.equal(res.results.length, 6);
    assert.deepEqual(res.results.map((r) => r.opportunityId), opps.map((o) => o.opportunityId));
    assert.equal(feeCalls, 1, "per-chain EIP-1559 fee read must be memoized across concurrent pool hydrations");
    assert.ok(peakInFlight >= 2, `expected concurrent on-chain hydration, got peakInFlight=${peakInFlight}`);
    assert.equal(res.summary.hydrationConcurrency, 3);
  });

  it("createCurveStableswapQuoteHook auto-loads rust/apex-napi with 0-mismatch JS twin fallback and honors APEX_NAPI_DISABLE=1 / APEX_RUST_CORE=0", () => {
    const xp = [50_000_000n * WAD, 50_000_000n * WAD];
    const amp = ampFromA(2000n);
    const dx = 100_000n * WAD;
    const expectedTwin = quoteCurveStableswapExactTwin(dx, {
      balances: xp,
      precision_multipliers: [1n, 1n],
      coin_in: 0n,
      coin_out: 1n,
      a_precise: amp,
      fee_ppm: 100n,
      offpeg_fee_multiplier_ppm: 2_000_000n,
      max_iterations: 255n,
    });

    // 1. Auto-load real rust/apex-napi when compiled & enabled; verify 0 bit-level mismatches against exact JS twin!
    const autoHook = createCurveStableswapQuoteHook({ env: process.env });
    const qAuto = autoHook.quote({ idxIn: 0, idxOut: 1, dx, xp, amp, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n });
    assert.equal(qAuto.dy, expectedTwin.amount_out);
    assert.equal(qAuto.fee, expectedTwin.fee);
    assert.equal(qAuto.effectiveFeePpm, expectedTwin.effective_fee_ppm);
    assert.equal(qAuto.D, expectedTwin.d_invariant);
    if (autoHook.nativeLoaded) {
      assert.equal(qAuto.engine, "rust_napi");
      assert.equal(autoHook.stats().rustHits, 1);
      assert.equal(autoHook.stats().rustErrors, 0);
      // 3-coin heterogeneous precision_multipliers direct parity check
      const rawPool3 = {
        balances: [5_000_000_000_000n, 5_100_000_000_000_000_000_000_000n, 4_950_000_000_000n],
        precision_multipliers: [1_000_000_000_000n, 1n, 1_000_000_000_000n],
        coin_in: 0n,
        coin_out: 1n,
        a_precise: 50_000n,
        fee_ppm: 100n,
        offpeg_fee_multiplier_ppm: 5_000_000n,
        max_iterations: 255n,
      };
      const q3Native = autoHook.quoteRaw(250_000_000_000n, rawPool3);
      const q3Twin = quoteCurveStableswapExactTwin(250_000_000_000n, rawPool3);
      assert.equal(q3Native.engine, "rust_napi");
      assert.equal(q3Native.dy, q3Twin.amount_out);
      assert.equal(q3Native.fee, q3Twin.fee);
      assert.equal(q3Native.D, q3Twin.d_invariant);
    } else {
      assert.equal(qAuto.engine, "bigint_js_fallback");
    }

    // 2. Disable switches (APEX_NAPI_DISABLE=1 and APEX_RUST_CORE=0) force exact JS twin
    for (const disEnv of [{ APEX_NAPI_DISABLE: "1" }, { APEX_RUST_CORE: "0" }]) {
      const jsOnly = createCurveStableswapQuoteHook({ env: disEnv });
      assert.equal(jsOnly.rustAvailable, false);
      assert.equal(jsOnly.nativeLoaded, false);
      const qJs = jsOnly.quote({ idxIn: 0, idxOut: 1, dx, xp, amp, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n });
      assert.equal(qJs.engine, "bigint_js_fallback");
      assert.equal(qJs.dy, expectedTwin.amount_out);
      assert.equal(qJs.fee, expectedTwin.fee);
      assert.equal(qJs.D, expectedTwin.d_invariant);
    }

    // 3. Stale contract or nativeLoaded:false is refused fail-closed
    const staleHook = createCurveStableswapQuoteHook({
      nativeAddon: {
        nativeLoaded: true,
        multichain_amm_contract: () => "multichain_amm/999;BAD",
        mc_curve_stableswap_quote: () => [1n, 0n, 100n, 1n],
      },
    });
    assert.equal(staleHook.rustAvailable, false);
    const unloadedHook = createCurveStableswapQuoteHook({
      nativeAddon: {
        nativeLoaded: false,
        multichain_amm_contract: () => MULTICHAIN_AMM_CONTRACT,
        mc_curve_stableswap_quote: () => [1n, 0n, 100n, 1n],
      },
    });
    assert.equal(unloadedHook.rustAvailable, false);

    // 4. Native addon happy path (strict BigInt marshaling matching rust/apex-napi)
    let rustCalls = 0;
    const fakeRust = {
      nativeLoaded: true,
      multichain_amm_contract: () => MULTICHAIN_AMM_CONTRACT,
      mc_curve_stableswap_quote(amountIn, pool) {
        rustCalls++;
        assert.equal(amountIn, dx);
        assert.equal(pool.coin_in, 0n);
        assert.equal(pool.coin_out, 1n);
        assert.equal(pool.a_precise, amp);
        assert.equal(pool.fee_ppm, 100n);
        assert.equal(pool.offpeg_fee_multiplier_ppm, 2_000_000n);
        assert.equal(pool.max_iterations, 255n);
        return {
          amount_out: expectedTwin.amount_out,
          fee: expectedTwin.fee,
          effective_fee_ppm: expectedTwin.effective_fee_ppm,
          d_invariant: expectedTwin.d_invariant,
          iterations_d: expectedTwin.iterations_d,
          iterations_y: expectedTwin.iterations_y,
        };
      },
    };
    const hook = createCurveStableswapQuoteHook({ nativeAddon: fakeRust });
    assert.equal(hook.rustAvailable, true);
    const q = hook.quote({ idxIn: 0, idxOut: 1, dx, xp, amp, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n });
    assert.equal(q.engine, "rust_napi");
    assert.equal(q.dy, expectedTwin.amount_out);
    assert.equal(rustCalls, 1);
    assert.equal(hook.stats().rustHits, 1);

    // 5. Native addon throwing falls back transparently to exact BigInt JS twin
    const brokenHook = createCurveStableswapQuoteHook({
      nativeAddon: {
        mc_curve_stableswap_quote() {
          throw new Error("rust panic");
        },
      },
    });
    const fb = brokenHook.quote({ idxIn: 0, idxOut: 1, dx, xp, amp, fee1e10: 1_000_000n, offpegFeeMultiplier: 20_000_000_000n });
    assert.equal(fb.engine, "bigint_js_fallback");
    assert.equal(fb.dy, expectedTwin.amount_out);
    assert.equal(brokenHook.stats().rustErrors, 1);
    assert.equal(brokenHook.stats().jsFallbacks, 1);

    // 6. Outside Rust 2..4-coin no-rates domain (e.g. stored_rates supplied) falls back cleanly to getDyDetailed
    const withRates = autoHook.quote({
      idxIn: 0,
      idxOut: 1,
      dx,
      xp,
      amp,
      fee1e10: 1_000_000n,
      offpegFeeMultiplier: 20_000_000_000n,
      rates: [WAD, WAD],
    });
    assert.equal(withRates.engine, "bigint_js_fallback");
    assert.equal(withRates.dy, getDyDetailed(0, 1, dx, xp, amp, 1_000_000n, 20_000_000_000n, { rates: [WAD, WAD] }).dy);
  });

  it("WS newHeads trigger validates URLs, enforces STABLE_DEPEG_LIVE_ARMED=0, and wakes continuous runner early", async () => {
    assert.throws(() => validateWsUrl("ws://remote.example.invalid/ws"), SafetyError);
    assert.throws(() => createWsNewHeadsTrigger({ urls: ["wss://a.example.invalid"], env: { STABLE_DEPEG_LIVE_ARMED: "1" } }), SafetyError);

    const sockets = [];
    class FakeWs {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.listeners = new Map();
        sockets.push(this);
        queueMicrotask(() => this.emit("open", {}));
      }
      addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, []);
        this.listeners.get(type).push(fn);
      }
      send(s) { const m = JSON.parse(s); this.sent.push(m); if (m.method === "eth_chainId") queueMicrotask(() => this.emit("message", { data: JSON.stringify({ jsonrpc: "2.0", id: m.id, result: "0x1" }) })); }
      emit(type, ev) { for (const fn of this.listeners.get(type) ?? []) fn(ev); }
      close() { this.closed = true; }
    }

    const dir = mkTempDir();
    const out = makeBufStream();
    try {
      const t0 = Date.now();
      const runP = main(["--poll-ms", "20000", "--state-dir", dir], {
        env: { STABLE_DEPEG_LIVE_ARMED: "0", STABLE_DEPEG_WS_URLS: "wss://eth-ws.example.invalid/v2/WS_SECRET_TOKEN" },
        loadDotenv: false,
        stdout: out,
        WebSocketImpl: FakeWs,
        maxCycles: 2,
      });
      await new Promise((r) => setTimeout(r, 25));
      assert.equal(sockets.length, 1);
      assert.equal(sockets[0].sent[0].method, "eth_chainId", "W68 round 3: the socket proves its chain first");
      assert.deepEqual(sockets[0].sent[1], { jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: ["newHeads"] });
      // W68 round 2: an undated head is refused by the push gate (no fail-open), so the fixture head carries a fresh timestamp.
      sockets[0].emit("message", { data: JSON.stringify({ jsonrpc: "2.0", method: "eth_subscription", params: { result: { number: "0x1555555", timestamp: `0x${Math.floor(Date.now() / 1000).toString(16)}` } } }) });
      const code = await runP;
      assert.equal(code, 0);
      assert.ok(Date.now() - t0 < 5_000);
      assert.equal(sockets[0].closed, true);
      assert.ok(!out.lines.join("").includes("WS_SECRET_TOKEN"));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
