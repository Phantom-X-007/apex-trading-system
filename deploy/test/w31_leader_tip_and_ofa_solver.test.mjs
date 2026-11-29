import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import {
  BPS,
  BlockedProtocolError,
  CONTROL_CENTER_TARGET_VERSION as SOL_CC_VERSION,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE as SOL_LIVE_BROADCAST_CAPABLE,
  LeaderScheduleTipController,
  LiveArmViolationError as SolLiveArmViolationError,
  MAX_CU_LIMIT,
  MonotonicClockError as SolMonotonicClockError,
  ROUTE_MODES,
  TELEMETRY_SCHEMA as SOL_TELEMETRY_SCHEMA,
  computeCuContentionFactorBps,
  computeCuFeeLamports,
  computeExpectedValueLamports,
  computeLandingProbabilityBps,
  computeSlotPhaseLandingBps,
  computeTipCompetitivenessBps,
  enforceControllerDisarmed,
  solveOptimalTipForSurplus,
} from "../../sol_jito_bot/leader_tip_controller.mjs";

import {
  CONTROL_CENTER_TARGET_VERSION as OFA_CC_VERSION,
  DRIFT_PROGRAM_ID as OFA_DRIFT_PROGRAM_ID,
  HYPEREVM_CHAIN_ID,
  HYPEREVM_CORE_WRITER_ADDRESS,
  HYPEREVM_READ_PRECOMPILE_BASE,
  HardLine1ComplianceError,
  LIVE_BROADCAST_CAPABLE as OFA_LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError as OfaLiveArmViolationError,
  MIN_MEV_SHARE_REBATE_BPS,
  OfaIntentSolverRouter,
  TELEMETRY_SCHEMA as OFA_TELEMETRY_SCHEMA,
  WAD,
  computeDutchAuctionPriceAtBlock,
  enforceCleanBackrunOnly,
  enforceOfaDisarmed,
  icbrt,
  isqrtUp,
  matchCowIntentBatch,
  priceCoreWriterDelayedArb,
  priceMevShareCleanBackrun,
  solveDutchAuctionFillTiming,
} from "../ofa_intent_solver_router.mjs";

const LEADER_SRC = fs.readFileSync(
  new URL("../../sol_jito_bot/leader_tip_controller.mjs", import.meta.url),
  "utf8",
);
const OFA_SRC = fs.readFileSync(
  new URL("../ofa_intent_solver_router.mjs", import.meta.url),
  "utf8",
);

const CLEAN_ENV = Object.freeze({
  SOL_JITO_LIVE_ARMED: "0",
  OFA_SOLVER_LIVE_ARMED: "0",
  HYPERCORE_ARB_LIVE_ARMED: "0",
  MEV_SHARE_LIVE_ARMED: "0",
});

function makeFakeClock(initialNs = 1_000_000_000_000n) {
  let now = initialNs;
  return {
    now: () => now,
    advanceMs(ms) {
      now += BigInt(ms) * 1_000_000n;
      return now;
    },
    regressMs(ms) {
      now -= BigInt(ms) * 1_000_000n;
      return now;
    },
  };
}

// =============================================================================
// 1. Solana LeaderScheduleTipController — Leader Schedule, Jito BAM & EV Math
// =============================================================================

test("LeaderScheduleTipController: non-Jito leader refused for Jito BAM/bundle, allowed for TPU direct", () => {
  const clk = makeFakeClock();
  const ctrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: clk.now });

  ctrl.updateLeaderSchedule([
    {
      slot: 310_000_001n,
      leaderPubkey: "JitoBamLeader1111111111111111111111111111111",
      jitoBamEnabled: true,
      landingRateBps: 9_200n,
      tipFloorLamports: 50_000n,
      p75TipLamports: 200_000n,
    },
    {
      slot: 310_000_002n,
      leaderPubkey: "NonJitoLeader2222222222222222222222222222222",
      jitoBamEnabled: false,
      landingRateBps: 7_500n,
      tipFloorLamports: 0n,
      p75TipLamports: 0n,
    },
  ]);

  // Non-Jito leader MUST be refused for Jito BAM and Jito Bundle
  const rejBam = ctrl.optimizeBid({
    slot: 310_000_002n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 250_000n,
    routeMode: ROUTE_MODES.JITO_BAM,
    slotElapsedMs: 40n,
  });
  assert.equal(rejBam.executable, false);
  assert.equal(rejBam.reason, "NON_JITO_LEADER");

  const rejBundle = ctrl.optimizeBid({
    slot: 310_000_002n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 250_000n,
    routeMode: ROUTE_MODES.JITO_BUNDLE,
    slotElapsedMs: 40n,
  });
  assert.equal(rejBundle.executable, false);
  assert.equal(rejBundle.reason, "NON_JITO_LEADER");

  // Unknown slot leader fails closed
  const rejUnknown = ctrl.optimizeBid({
    slot: 310_000_999n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 250_000n,
    slotElapsedMs: 40n,
  });
  assert.equal(rejUnknown.executable, false);
  assert.equal(rejUnknown.reason, "UNKNOWN_SLOT_LEADER");

  // Direct TPU route on non-Jito leader works with 0 Jito tip
  const tpuOk = ctrl.optimizeBid({
    slot: 310_000_002n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 250_000n,
    routeMode: ROUTE_MODES.TPU_DIRECT,
    slotElapsedMs: 40n,
  });
  assert.equal(tpuOk.executable, true);
  assert.equal(tpuOk.optimalTipLamports, 0n);
  assert.equal(tpuOk.jitoTipAccount, null);
  assert.ok(tpuOk.expectedValueLamports > 0n);

  // Jito BAM leader approves with positive optimal tip & EV
  const bamOk = ctrl.optimizeBid({
    slot: 310_000_001n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 250_000n,
    routeMode: ROUTE_MODES.JITO_BAM,
    slotElapsedMs: 40n,
  });
  assert.equal(bamOk.executable, true);
  assert.equal(bamOk.armed, false);
  assert.equal(bamOk.liveBroadcastCapable, false);
  assert.ok(bamOk.optimalTipLamports >= 50_000n);
  assert.ok(bamOk.expectedValueLamports > 0n);
  assert.ok(bamOk.jitoTipAccount !== null);
});

test("LeaderScheduleTipController: exact BigInt EV tip optimality & monotonicity verified vs brute force", () => {
  const params = {
    grossProfitLamports: 2_500_000n,
    baseFeeLamports: 5_000n,
    cuFeeLamports: 25_000n,
    leaderLandingRateBps: 9_000n,
    phaseBps: 9_600n,
    cuFactorBps: 9_200n,
    tipFloorLamports: 80_000n,
    p75TipLamports: 320_000n,
    failedLandingCostLamports: 100_000n,
    tipLowLamports: 1_000n,
    tipHighLamports: 1_800_000n,
  };

  const solved = solveOptimalTipForSurplus(params);
  assert.ok(solved !== null);
  assert.ok(solved.expectedValueLamports > 0n);

  // Brute-force verify over dense grid + exact neighborhood around solved.tipLamports
  const evalRaw = (tip) => {
    const tipFactorBps = computeTipCompetitivenessBps(
      tip,
      params.tipFloorLamports,
      params.p75TipLamports,
    );
    const pLand = computeLandingProbabilityBps({
      leaderLandingRateBps: params.leaderLandingRateBps,
      phaseBps: params.phaseBps,
      tipFactorBps,
      cuFactorBps: params.cuFactorBps,
    });
    return computeExpectedValueLamports({
      landingProbBps: pLand,
      grossProfitLamports: params.grossProfitLamports,
      tipLamports: tip,
      baseFeeLamports: params.baseFeeLamports,
      cuFeeLamports: params.cuFeeLamports,
      failedLandingCostLamports: params.failedLandingCostLamports,
    }).evNumerator;
  };

  for (let tip = params.tipLowLamports; tip <= params.tipHighLamports; tip += 1_000n) {
    assert.ok(
      solved.evNumerator >= evalRaw(tip),
      `Solved EV (${solved.evNumerator}) must beat grid tip ${tip} (${evalRaw(tip)})`,
    );
  }
  for (let d = -250n; d <= 250n; d++) {
    const t = solved.tipLamports + d;
    if (t < params.tipLowLamports || t > params.tipHighLamports) continue;
    assert.ok(solved.evNumerator >= evalRaw(t), `Solved tip must be exact local optimum at ${t}`);
  }

  // Monotonicity in grossProfitLamports
  const clk = makeFakeClock();
  const ctrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: clk.now });
  ctrl.updateLeaderSchedule([
    {
      slot: 500n,
      leaderPubkey: "MonotoneLeader111111111111111111111111111111",
      jitoBamEnabled: true,
      landingRateBps: 9_000n,
      tipFloorLamports: 50_000n,
      p75TipLamports: 250_000n,
    },
  ]);

  let prevTip = 0n;
  let prevEv = 0n;
  for (const gross of [800_000n, 2_000_000n, 5_000_000n, 15_000_000n]) {
    const res = ctrl.optimizeBid({
      slot: 500n,
      grossProfitLamports: gross,
      computeUnits: 200_000n,
      slotElapsedMs: 30n,
    });
    assert.equal(res.executable, true);
    assert.ok(res.optimalTipLamports >= prevTip, "optimalTipLamports must be monotone in gross profit");
    assert.ok(res.expectedValueLamports > prevEv, "EV must strictly rise with gross profit");
    prevTip = res.optimalTipLamports;
    prevEv = res.expectedValueLamports;
  }

  // Monotonicity in failedLandingCostLamports
  const lowFail = ctrl.optimizeBid({
    slot: 500n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 200_000n,
    slotElapsedMs: 30n,
    failedLandingCostLamports: 0n,
  });
  const highFail = ctrl.optimizeBid({
    slot: 500n,
    grossProfitLamports: 3_000_000n,
    computeUnits: 200_000n,
    slotElapsedMs: 30n,
    failedLandingCostLamports: 1_000_000n,
  });
  assert.ok(highFail.optimalTipLamports > lowFail.optimalTipLamports);
});

test("LeaderScheduleTipController: hot-account write-lock CU scaling beats global median & ignores stale samples", () => {
  const clk = makeFakeClock();
  const ctrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: clk.now });

  const quietPool = "QuietPoolAccount1111111111111111111111111111";
  const hotPool = "HotClmmSolUsdcPool11111111111111111111111111";
  const stalePool = "StalePoolAccount1111111111111111111111111111";

  ctrl.updateLeaderSchedule([
    {
      slot: 1_000n,
      leaderPubkey: "HotPoolLeader1111111111111111111111111111111",
      jitoBamEnabled: true,
      landingRateBps: 9_200n,
      tipFloorLamports: 20_000n,
      p75TipLamports: 100_000n,
    },
  ]);

  // Quiet pool has low 5k microLamports/CU (like global median)
  for (const fee of [4_000n, 5_000n, 6_000n, 5_000n]) {
    ctrl.recordAccountContention(quietPool, fee, { slot: 998n });
  }
  // Hot pool is fiercely contended at 400k-600k microLamports/CU
  for (const fee of [350_000n, 450_000n, 500_000n, 600_000n]) {
    ctrl.recordAccountContention(hotPool, fee, { slot: 999n });
  }
  // Stale pool had 9_000_000 microLamports/CU 200 slots ago -> must be excluded when maxSampleSlotLag=32
  ctrl.recordAccountContention(stalePool, 9_000_000n, { slot: 700n });

  const estQuietOnly = ctrl.estimateHotAccountCuPrice([quietPool], { currentSlot: 1_000n });
  const estContested = ctrl.estimateHotAccountCuPrice([quietPool, hotPool, stalePool], {
    currentSlot: 1_000n,
    maxSampleSlotLag: 32n,
  });

  assert.equal(estContested.bottleneckAccount, hotPool);
  assert.equal(estContested.bottleneckCuPriceMicroLamports, 500_000n);
  assert.equal(estContested.staleAccountCount, 1);
  assert.ok(estContested.recommendedCuPriceMicroLamports > estQuietOnly.recommendedCuPriceMicroLamports * 50n);

  const bidQuiet = ctrl.optimizeBid({
    slot: 1_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: 300_000n,
    writeLockAccounts: [quietPool],
    slotElapsedMs: 25n,
  });
  const bidHot = ctrl.optimizeBid({
    slot: 1_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: 300_000n,
    writeLockAccounts: [quietPool, hotPool],
    slotElapsedMs: 25n,
  });

  assert.equal(bidQuiet.executable, true);
  assert.equal(bidHot.executable, true);
  assert.equal(bidHot.bottleneckAccount, hotPool);
  assert.ok(bidHot.optimalCuPriceMicroLamports >= 500_000n);
  assert.ok(bidHot.cuFeeLamports > bidQuiet.cuFeeLamports * 20n);
  assert.equal(bidHot.cuFeeLamports, computeCuFeeLamports(300_000n, bidHot.optimalCuPriceMicroLamports));
  assert.ok(computeCuContentionFactorBps(500_000n, 500_000n) >= 8_000n);
});

test("LeaderScheduleTipController: local hrtime slot-phase timing, BAM 20ms haircut & non-monotonic guard", () => {
  const clk = makeFakeClock(5_000_000_000_000n);
  const ctrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: clk.now });

  ctrl.updateLeaderSchedule([
    {
      slot: 2_000n,
      leaderPubkey: "TimingLeader11111111111111111111111111111111",
      jitoBamEnabled: true,
      landingRateBps: 9_000n,
      tipFloorLamports: 20_000n,
      p75TipLamports: 80_000n,
    },
  ]);

  // Without markSlotStart and without explicit slotElapsedMs -> fails closed
  const noAnchor = ctrl.optimizeBid({
    slot: 2_000n,
    grossProfitLamports: 2_000_000n,
    computeUnits: 200_000n,
  });
  assert.equal(noAnchor.executable, false);
  assert.equal(noAnchor.reason, "MISSING_SLOT_PHASE_TIMING");

  ctrl.markSlotStart(2_000n);

  // Early in slot (25ms, BAM round 1, offset 5ms)
  clk.advanceMs(25);
  const early = ctrl.optimizeBid({
    slot: 2_000n,
    grossProfitLamports: 2_000_000n,
    computeUnits: 200_000n,
  });
  assert.equal(early.executable, true);
  assert.equal(early.slotElapsedMs, 25n);
  assert.equal(early.bamAuctionRound, 1n);

  // Late in slot (300ms) -> lower phaseBps and lower EV than early slot
  clk.advanceMs(275);
  const late = ctrl.optimizeBid({
    slot: 2_000n,
    grossProfitLamports: 2_000_000n,
    computeUnits: 200_000n,
  });
  assert.equal(late.executable, true);
  assert.equal(late.slotElapsedMs, 300n);
  assert.ok(late.phaseBps < early.phaseBps);
  assert.ok(late.expectedValueLamports < early.expectedValueLamports);

  // BAM 20ms tick cutoff haircut: 10ms vs 18ms within first 20ms window
  const pEarlyTick = computeSlotPhaseLandingBps(10n);
  const pLateTick = computeSlotPhaseLandingBps(18n);
  assert.ok(pEarlyTick.phaseBps > pLateTick.phaseBps);
  assert.ok(pLateTick.bamTickPenaltyBps > 0n);

  // Past 400ms slot duration -> fails closed SLOT_PHASE_EXPIRED
  clk.advanceMs(120); // total 420ms
  const expired = ctrl.optimizeBid({
    slot: 2_000n,
    grossProfitLamports: 2_000_000n,
    computeUnits: 200_000n,
  });
  assert.equal(expired.executable, false);
  assert.equal(expired.reason, "SLOT_PHASE_EXPIRED");

  // Non-monotonic clock regression throws MonotonicClockError fail-closed
  clk.regressMs(50);
  assert.throws(() => ctrl.readMonotonicNs(), SolMonotonicClockError);
});

test("LeaderScheduleTipController: fail-closed CU cap, tip share cap, min net profit, Drift & armed guards", () => {
  // Armed-flag refusal
  assert.throws(
    () => enforceControllerDisarmed({ SOL_JITO_LIVE_ARMED: "1" }),
    SolLiveArmViolationError,
  );
  assert.throws(
    () => new LeaderScheduleTipController({ env: { SOL_JITO_LIVE_ARMED: "true" } }),
    SolLiveArmViolationError,
  );
  assert.throws(
    () => new LeaderScheduleTipController({ env: { SOL_JITO_LIVE_ARMED: "0", SOL_BAM_LIVE_ARMED: "1" } }),
    SolLiveArmViolationError,
  );
  assert.equal(SOL_LIVE_BROADCAST_CAPABLE, false);

  const clk = makeFakeClock();
  const ctrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: clk.now });

  // Drift leader hard-rejected
  assert.throws(
    () =>
      ctrl.updateLeaderSchedule([
        { slot: 10n, leaderPubkey: DRIFT_PROGRAM_ID, jitoBamEnabled: true },
      ]),
    BlockedProtocolError,
  );
  assert.throws(
    () => ctrl.recordAccountContention("drift_perp_market_0", 100_000n),
    BlockedProtocolError,
  );

  ctrl.updateLeaderSchedule([
    {
      slot: 3_000n,
      leaderPubkey: "SafeLeader1111111111111111111111111111111111",
      jitoBamEnabled: true,
      landingRateBps: 9_000n,
      tipFloorLamports: 100_000n,
      p75TipLamports: 400_000n,
    },
  ]);

  // Drift in protocol, programs, or writeLockAccounts rejected fail-closed
  const driftProto = ctrl.optimizeBid({
    slot: 3_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: 200_000n,
    protocol: "drift_v2",
    slotElapsedMs: 20n,
  });
  assert.equal(driftProto.executable, false);
  assert.equal(driftProto.reason, "BLOCKED_PROTOCOL_DRIFT");

  const driftAcct = ctrl.optimizeBid({
    slot: 3_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: 200_000n,
    writeLockAccounts: [DRIFT_PROGRAM_ID],
    slotElapsedMs: 20n,
  });
  assert.equal(driftAcct.executable, false);
  assert.equal(driftAcct.reason, "BLOCKED_PROTOCOL_DRIFT");

  // CU limit > 1_400_000n hard refused
  const cuOver = ctrl.optimizeBid({
    slot: 3_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: MAX_CU_LIMIT + 1n,
    slotElapsedMs: 20n,
  });
  assert.equal(cuOver.executable, false);
  assert.equal(cuOver.reason, "CU_LIMIT_EXCEEDED");

  // Tight maxTipShareBps cap enforced strictly
  const capped = ctrl.optimizeBid({
    slot: 3_000n,
    grossProfitLamports: 5_000_000n,
    computeUnits: 200_000n,
    maxTipShareBps: 1_500n, // 15% max share
    slotElapsedMs: 20n,
  });
  assert.equal(capped.executable, true);
  assert.ok(capped.effectiveTipShareBps <= 1_500n);

  // Thin profit below minNetProfitLamports rejected
  const thin = ctrl.optimizeBid({
    slot: 3_000n,
    grossProfitLamports: 40_000n,
    computeUnits: 200_000n,
    minNetProfitLamports: 50_000n,
    slotElapsedMs: 20n,
  });
  assert.equal(thin.executable, false);
  assert.equal(thin.reason, "BELOW_MIN_NET_PROFIT");

  // Validator outcome updates adaptively lower landing rate after failures
  const before = ctrl.getSlotLeader(3_000n).landingRateBps;
  ctrl.recordValidatorOutcome({
    leaderPubkey: "SafeLeader1111111111111111111111111111111111",
    landed: false,
  });
  const after = ctrl.getSlotLeader(3_000n).landingRateBps;
  assert.ok(after < before);
});

// =============================================================================
// 2. CoW Protocol Batch Ring / Coincidence-of-Wants Matcher (2-Way & 3-Way)
// =============================================================================

test("CoW Protocol matcher: exact BigInt 2-way P2P overlap, zero AMM fee, surplus split & conservation", () => {
  const intents = [
    {
      id: "ord-eth-sell",
      sellToken: "WETH",
      buyToken: "USDC",
      sellAmount: 10n * WAD, // 10 WETH
      minBuyAmount: 29_000_000_000n, // >= 29,000 USDC (2900 USDC/ETH)
    },
    {
      id: "ord-usdc-sell",
      sellToken: "USDC",
      buyToken: "WETH",
      sellAmount: 31_000_000_000n, // 31,000 USDC
      minBuyAmount: 10n * WAD, // >= 10 WETH (willing to pay up to 3100 USDC/ETH)
    },
  ];

  // Zero solver fee: 100% surplus to users
  const pure = matchCowIntentBatch(intents, { solverSurplusShareBps: 0n });
  assert.equal(pure.ok, true);
  assert.equal(pure.ammFeePaid, 0n);
  assert.equal(pure.twoWayCount, 1);
  assert.equal(pure.threeWayCount, 0);
  assert.equal(pure.conservationVerified, true);
  assert.equal(pure.tokenConservation.WETH.residual, 0n);
  assert.equal(pure.tokenConservation.USDC.residual, 0n);

  const leg0 = pure.matches[0].legs[0];
  const leg1 = pure.matches[0].legs[1];
  // Exact conservation & strict limit satisfaction
  assert.equal(leg0.sellFilled, leg1.grossBuyAmount);
  assert.equal(leg1.sellFilled, leg0.grossBuyAmount);
  assert.ok(leg0.buyReceived * intents[0].sellAmount >= intents[0].minBuyAmount * leg0.sellFilled);
  assert.ok(leg1.buyReceived * intents[1].sellAmount >= intents[1].minBuyAmount * leg1.sellFilled);
  assert.ok(leg0.userSurplus > 0n);
  assert.ok(leg1.userSurplus > 0n);

  // With 20% surplus share to solver: solver takes from surplus ONLY, conservation still exact
  const withFee = matchCowIntentBatch(intents, { solverSurplusShareBps: 2_000n });
  assert.equal(withFee.ok, true);
  assert.equal(withFee.conservationVerified, true);
  assert.equal(withFee.tokenConservation.WETH.residual, 0n);
  assert.equal(withFee.tokenConservation.USDC.residual, 0n);
  assert.ok(withFee.tokenConservation.USDC.totalSolverFee > 0n);
  for (const leg of withFee.matches[0].legs) {
    assert.ok(leg.buyReceived >= leg.requiredMinBuy);
  }

  // Solver surplus share exceeding cap fails closed
  const overCap = matchCowIntentBatch(intents, {
    solverSurplusShareBps: 6_000n,
    maxSolverSurplusShareBps: 5_000n,
  });
  assert.equal(overCap.ok, false);
  assert.equal(overCap.reason, "SOLVER_SURPLUS_SHARE_EXCEEDS_CAP");
});

test("CoW Protocol matcher: exact BigInt 3-way ring (A->B->C->A), mixed batch, FOK & Drift rejection", () => {
  // Pure 3-way ring with NO 2-way counterparty pairs
  const ringIntents = [
    { id: "r1", sellToken: "WETH", buyToken: "USDC", sellAmount: 100_000n, minBuyAmount: 90_000n },
    { id: "r2", sellToken: "USDC", buyToken: "WBTC", sellAmount: 100_000n, minBuyAmount: 90_000n },
    { id: "r3", sellToken: "WBTC", buyToken: "WETH", sellAmount: 100_000n, minBuyAmount: 90_000n },
  ];

  const ring = matchCowIntentBatch(ringIntents);
  assert.equal(ring.ok, true);
  assert.equal(ring.ammFeePaid, 0n);
  assert.equal(ring.twoWayCount, 0);
  assert.equal(ring.threeWayCount, 1);
  assert.equal(ring.conservationVerified, true);
  assert.equal(ring.tokenConservation.WETH.residual, 0n);
  assert.equal(ring.tokenConservation.USDC.residual, 0n);
  assert.equal(ring.tokenConservation.WBTC.residual, 0n);

  // Symmetric ring clears full 100_000 on every leg with +10_000 surplus each & uniform price WAD
  for (const leg of ring.matches[0].legs) {
    assert.equal(leg.sellFilled, 100_000n);
    assert.equal(leg.buyReceived, 100_000n);
    assert.equal(leg.userSurplus, 10_000n);
  }
  assert.equal(ring.matches[0].uniformClearingPricesWad.WETH, WAD);
  assert.equal(ring.matches[0].uniformClearingPricesWad.USDC, WAD);
  assert.equal(ring.matches[0].uniformClearingPricesWad.WBTC, WAD);

  // Asymmetric 3-way ring with disparate token decimals (1e18, 1e6, 1e8)
  const asymRing = matchCowIntentBatch([
    { id: "a1", sellToken: "ETH", buyToken: "USDC", sellAmount: 5n * WAD, minBuyAmount: 14_500_000_000n },
    { id: "a2", sellToken: "USDC", buyToken: "BTC", sellAmount: 15_500_000_000n, minBuyAmount: 15_000_000n },
    { id: "a3", sellToken: "BTC", buyToken: "ETH", sellAmount: 16_000_000n, minBuyAmount: 4_800_000_000_000_000_000n },
  ]);
  assert.equal(asymRing.ok, true);
  assert.equal(asymRing.threeWayCount, 1);
  assert.equal(asymRing.conservationVerified, true);
  for (const tok of ["ETH", "USDC", "BTC"]) {
    assert.equal(asymRing.tokenConservation[tok].residual, 0n);
    assert.ok(asymRing.tokenConservation[tok].totalSold > 0n);
  }

  // Uncrossable 3-way ring (B1*B2*B3 > S1*S2*S3) yields 0 matches
  const noRing = matchCowIntentBatch([
    { id: "u1", sellToken: "A", buyToken: "B", sellAmount: 100n, minBuyAmount: 110n },
    { id: "u2", sellToken: "B", buyToken: "C", sellAmount: 100n, minBuyAmount: 110n },
    { id: "u3", sellToken: "C", buyToken: "A", sellAmount: 100n, minBuyAmount: 110n },
  ]);
  assert.equal(noRing.ok, true);
  assert.equal(noRing.matchCount, 0);
  assert.equal(noRing.unmatchedIntents.length, 3);

  // Mixed batch (2-way + 3-way + unmatched)
  const mixed = matchCowIntentBatch([
    { id: "p1", sellToken: "SOL", buyToken: "USDC", sellAmount: 1_000n, minBuyAmount: 140_000n },
    { id: "p2", sellToken: "USDC", buyToken: "SOL", sellAmount: 160_000n, minBuyAmount: 1_000n },
    ...ringIntents,
    { id: "lone", sellToken: "ARB", buyToken: "OP", sellAmount: 500n, minBuyAmount: 600n },
  ]);
  assert.equal(mixed.ok, true);
  assert.equal(mixed.twoWayCount, 1);
  assert.equal(mixed.threeWayCount, 1);
  assert.equal(mixed.conservationVerified, true);
  assert.ok(mixed.unmatchedIntents.some((u) => u.id === "lone"));

  // Fill-or-kill that cannot be filled completely is skipped cleanly
  const fokSkip = matchCowIntentBatch([
    { id: "f1", sellToken: "X", buyToken: "Y", sellAmount: 1_000n, minBuyAmount: 900n, partiallyFillable: false },
    { id: "f2", sellToken: "Y", buyToken: "X", sellAmount: 500n, minBuyAmount: 400n },
  ]);
  assert.equal(fokSkip.ok, true);
  assert.equal(fokSkip.matchCount, 0);

  // Drift token blocked fail-closed
  const driftRes = matchCowIntentBatch([
    { id: "d1", sellToken: "drift_perp", buyToken: "USDC", sellAmount: 100n, minBuyAmount: 90n },
  ]);
  assert.equal(driftRes.ok, false);
  assert.equal(driftRes.reason, "BLOCKED_PROTOCOL_DRIFT");

  // Exact icbrt & isqrtUp sanity
  assert.equal(icbrt(27n), 3n);
  assert.equal(icbrt(26n), 2n);
  assert.equal(icbrt(10n ** 54n), 10n ** 18n);
  assert.equal(isqrtUp(16n), 4n);
  assert.equal(isqrtUp(17n), 5n);
});

// =============================================================================
// 3. UniswapX Dutch-Auction Optimal Fill-Block Solver
// =============================================================================

test("UniswapX Dutch-auction solver: exact trigger block t*, competition monotonicity & edge cases", () => {
  // 1. Uncontested user_buy (rising quote price): optimal trigger is endBlock
  const uncontested = solveDutchAuctionFillTiming({
    startPrice: 1_000_000n,
    endPrice: 1_200_000n,
    startBlock: 100n,
    endBlock: 200n,
    hedgeCost: 1_050_000n,
    gasCost: 10_000n,
    minProfitFloor: 20_000n,
    competitorHazardBpsPerBlock: 0n,
  });
  assert.equal(uncontested.executable, true);
  assert.equal(uncontested.side, "user_buy");
  assert.equal(uncontested.optimalTriggerBlock, 200n);
  assert.equal(uncontested.netSurplusAtTrigger, 140_000n);
  assert.equal(uncontested.survivalProbBps, 10_000n);
  assert.equal(uncontested.firstFeasibleBlock, 140n); // P(140) = 1_080_000 -> net = 20_000

  // 2. Contested user_sell (decaying output with fairValue): exact interior optimum t* verified vs brute force
  const contestedSpec = {
    side: "user_sell",
    startPrice: 2_100_000n,
    endPrice: 1_900_000n,
    fairValue: 2_050_000n,
    startBlock: 1_000n,
    endBlock: 1_100n,
    hedgeCost: 10_000n,
    gasCost: 5_000n,
    minProfitFloor: 10_000n,
    competitorHazardBpsPerBlock: 1_000n, // 10%/block once profitable
  };
  const contested = solveDutchAuctionFillTiming(contestedSpec);
  assert.equal(contested.executable, true);
  assert.ok(contested.optimalTriggerBlock > contestedSpec.startBlock);
  assert.ok(contested.optimalTriggerBlock < contestedSpec.endBlock);

  // Brute-force verify exact BigInt DP over every block 1000..1100
  let surv = 1_000_000n;
  let bfBestBlock = null;
  let bfBestEv = -1n;
  for (let b = 1_000n; b <= 1_100n; b++) {
    const px = computeDutchAuctionPriceAtBlock({
      startPrice: contestedSpec.startPrice,
      endPrice: contestedSpec.endPrice,
      startBlock: contestedSpec.startBlock,
      endBlock: contestedSpec.endBlock,
      blockNumber: b,
    });
    const net = contestedSpec.fairValue - px - contestedSpec.hedgeCost - contestedSpec.gasCost;
    if (net >= contestedSpec.minProfitFloor) {
      const ev = (surv * net) / 1_000_000n;
      if (ev > bfBestEv) {
        bfBestEv = ev;
        bfBestBlock = b;
      }
    }
    if (net > 0n) {
      surv = (surv * (10_000n - 1_000n)) / 10_000n;
    }
  }
  assert.equal(contested.optimalTriggerBlock, bfBestBlock);
  assert.equal(contested.expectedSurplusAtTrigger, bfBestEv);

  // 3. Monotone comparative statics: higher hazard -> earlier (or equal) trigger block t*
  const lowHaz = solveDutchAuctionFillTiming({ ...contestedSpec, competitorHazardBpsPerBlock: 400n });
  const medHaz = solveDutchAuctionFillTiming({ ...contestedSpec, competitorHazardBpsPerBlock: 1_500n });
  const highHaz = solveDutchAuctionFillTiming({ ...contestedSpec, competitorHazardBpsPerBlock: 5_000n });
  assert.ok(lowHaz.optimalTriggerBlock >= medHaz.optimalTriggerBlock);
  assert.ok(medHaz.optimalTriggerBlock >= highHaz.optimalTriggerBlock);

  // 4. Edge cases
  const expired = solveDutchAuctionFillTiming({ ...contestedSpec, currentBlock: 1_101n });
  assert.equal(expired.executable, false);
  assert.equal(expired.reason, "AUCTION_EXPIRED");

  const badRange = solveDutchAuctionFillTiming({ ...contestedSpec, startBlock: 200n, endBlock: 100n });
  assert.equal(badRange.executable, false);
  assert.equal(badRange.reason, "INVALID_BLOCK_RANGE");

  const unprofitable = solveDutchAuctionFillTiming({ ...contestedSpec, fairValue: 1_850_000n });
  assert.equal(unprofitable.executable, false);
  assert.equal(unprofitable.reason, "BELOW_MIN_PROFIT_FLOOR");

  // Zero-duration instant RFQ (startBlock === endBlock)
  const instantRfq = solveDutchAuctionFillTiming({
    startPrice: 1_100_000n,
    endPrice: 1_100_000n,
    startBlock: 500n,
    endBlock: 500n,
    hedgeCost: 1_000_000n,
    gasCost: 20_000n,
    minProfitFloor: 50_000n,
  });
  assert.equal(instantRfq.executable, true);
  assert.equal(instantRfq.optimalTriggerBlock, 500n);
  assert.equal(instantRfq.netSurplusAtTrigger, 80_000n);

  // Large 100,000-block span:
  // (a) When aggressive rivals (5%/block) snipe 500 blocks before our minProfitFloor, survival drops to 0 -> fails closed
  const snipedSpan = solveDutchAuctionFillTiming({
    startPrice: 1_000_000n,
    endPrice: 2_000_000n,
    startBlock: 10_000_000n,
    endBlock: 10_100_000n,
    hedgeCost: 1_800_000n,
    gasCost: 10_000n,
    minProfitFloor: 5_000n,
    competitorHazardBpsPerBlock: 500n,
  });
  assert.equal(snipedSpan.executable, false);
  assert.equal(snipedSpan.reason, "NO_POSITIVE_EV_TRIGGER_BLOCK");

  // (b) With realistic 50 bps/block (0.5%/block) hazard, 100,000-block span solves instantaneously in exact BigInt
  const hugeSpan = solveDutchAuctionFillTiming({
    startPrice: 1_000_000n,
    endPrice: 2_000_000n,
    startBlock: 10_000_000n,
    endBlock: 10_100_000n,
    hedgeCost: 1_800_000n,
    gasCost: 10_000n,
    minProfitFloor: 5_000n,
    competitorHazardBpsPerBlock: 50n,
  });
  assert.equal(hugeSpan.executable, true);
  assert.ok(hugeSpan.optimalTriggerBlock >= hugeSpan.firstFeasibleBlock);
  assert.ok(hugeSpan.expectedSurplusAtTrigger > 0n);
});

// =============================================================================
// 4. MEV-Share Clean Backrun Rebate Pricer & Hard Line 1 Compliance Guard
// =============================================================================

test("MEV-Share & Hard Line 1: hard refusal of frontrun, sandwich, toxic roles & <50% user rebate", () => {
  // Direct guard throws HardLine1ComplianceError on every toxic pattern
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "sandwich" }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "frontrun" }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "jit_sandwich" }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "clean_backrun", isSandwich: true }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "clean_backrun", extractsUserSlippage: true }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "clean_backrun", targetTxIndex: 5n, txIndex: 4n }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () => enforceCleanBackrunOnly({ strategy: "clean_backrun", targetTxIndex: 5n, txIndex: 5n }),
    HardLine1ComplianceError,
  );
  assert.throws(
    () =>
      enforceCleanBackrunOnly({
        strategy: "clean_backrun",
        targetTxIndex: 5n,
        txs: [
          { index: 4n, isSearcher: true },
          { index: 5n, isTarget: true },
          { index: 6n, isSearcher: true },
        ],
      }),
    (err) => err instanceof HardLine1ComplianceError && err.code === "SANDWICH_FORBIDDEN",
  );

  // MEV-Share pricer refuses frontrun position
  const frontrun = priceMevShareCleanBackrun({
    targetTxIndex: 10n,
    txIndex: 9n,
    grossBackrunProfitWei: 1_000_000_000_000_000_000n,
    rebateShareBps: 8_000n,
    l2GasCostWei: 10_000_000_000_000_000n,
  });
  assert.equal(frontrun.executable, false);
  assert.equal(frontrun.compliant, false);
  assert.equal(frontrun.reason, "FRONTRUN_FORBIDDEN");

  // MEV-Share pricer refuses sandwich bundle
  const sandwich = priceMevShareCleanBackrun({
    targetTxIndex: 10n,
    txs: [
      { index: 9n, isSearcher: true },
      { index: 10n, isTarget: true },
      { index: 11n, isSearcher: true },
    ],
    grossBackrunProfitWei: 1_000_000_000_000_000_000n,
    rebateShareBps: 8_000n,
    l2GasCostWei: 10_000_000_000_000_000n,
  });
  assert.equal(sandwich.executable, false);
  assert.equal(sandwich.compliant, false);
  assert.equal(sandwich.reason, "SANDWICH_FORBIDDEN");

  // MEV-Share pricer refuses < 5000 bps (<50%) user rebate
  assert.equal(MIN_MEV_SHARE_REBATE_BPS, 5_000n);
  for (const badRebate of [0n, 2_500n, 4_999n]) {
    const lowRebate = priceMevShareCleanBackrun({
      targetTxIndex: 10n,
      txIndex: 11n,
      grossBackrunProfitWei: 1_000_000_000_000_000_000n,
      rebateShareBps: badRebate,
      l2GasCostWei: 10_000_000_000_000_000n,
    });
    assert.equal(lowRebate.executable, false);
    assert.equal(lowRebate.compliant, false);
    assert.equal(lowRebate.reason, "REBATE_BELOW_MINIMUM_5000_BPS");
  }

  // Valid clean backrun (txIndex > targetTxIndex, >= 5000 bps rebate, L1+L2 gas)
  const clean = priceMevShareCleanBackrun({
    targetTxIndex: 10n,
    txIndex: 11n,
    grossBackrunProfitWei: 500_000_000_000_000_000n, // 0.5 ETH
    rebateShareBps: 8_000n, // 80% returned to user
    l2GasUnits: 250_000n,
    l2GasPriceWei: 20_000_000_000n, // 20 gwei -> 0.005 ETH
    l1DataFeeWei: 5_000_000_000_000_000n, // 0.005 ETH L1 blob/calldata fee
    builderTipShareBps: 1_000n, // 10% of searcher share
    landingProbBps: 9_000n,
    failedRevertGasCostWei: 0n,
  });
  assert.equal(clean.executable, true);
  assert.equal(clean.compliant, true);
  assert.equal(clean.totalGasCostWei, 10_000_000_000_000_000n);
  assert.equal(clean.preRebateSurplusWei, 490_000_000_000_000_000n);
  assert.equal(clean.userRebateWei, 392_000_000_000_000_000n);
  assert.equal(clean.effectiveRebateBps, 8_000n);
  assert.equal(
    clean.userRebateWei + clean.builderTipWei + clean.searcherNetProfitWei,
    clean.preRebateSurplusWei,
  );
  assert.ok(clean.searcherExpectedEvWei > 0n);

  // Rejects when gas wipes out gross profit
  const gasEaten = priceMevShareCleanBackrun({
    targetTxIndex: 10n,
    txIndex: 11n,
    grossBackrunProfitWei: 5_000_000_000_000_000n,
    rebateShareBps: 5_000n,
    l2GasCostWei: 4_000_000_000_000_000n,
    l1DataFeeWei: 2_000_000_000_000_000n,
  });
  assert.equal(gasEaten.executable, false);
  assert.equal(gasEaten.reason, "NEGATIVE_PRE_REBATE_SURPLUS");
});

// =============================================================================
// 5. HyperEVM Read-Precompile + CoreWriter Delayed-Execution Arb Pricer
// =============================================================================

test("HyperEVM CoreWriter delayed arb pricer: rejects thin arbs inside delay window, passes wide dislocations", () => {
  assert.equal(HYPEREVM_CHAIN_ID, 999n);
  assert.equal(HYPEREVM_READ_PRECOMPILE_BASE, "0x0000000000000000000000000000000000000800");
  assert.equal(HYPEREVM_CORE_WRITER_ADDRESS, "0x3333333333333333333333333333333333333333");

  // 1. Thin dislocation (15 bps gross): clears 5 bp EVM + 4.5 bp Core + $1 gas (~10.5 bps),
  //    but CoreWriter 4s delay * 4 bps/sqrt(s) * z=2 => 16 bps volatility buffer KILLS it!
  const thin = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n, // $10,000 USDC-6
    evmPriceWad: 20_000_000_000_000_000_000n, // $20.00
    corePriceWad: 20_030_000_000_000_000_000n, // $20.03 (+15 bps)
    evmFeeTenthsBps: 50n, // 5.0 bps
    coreFeeTenthsBps: 45n, // 4.5 bps
    gasCostQuote: 1_000_000n, // $1.00
    delaySeconds: 4n,
    sigmaBpsPerSqrtSec: 4n,
    safetyZ: 2n,
    minNetProfitQuote: 1_000_000n,
  });
  assert.equal(thin.executable, false);
  assert.equal(thin.reason, "THIN_ARB_ABSORBED_BY_COREWRITER_DELAY");
  assert.ok(thin.preDelayNetProfitQuote > 0n, "must prove arb looked profitable BEFORE delay buffer");
  assert.equal(thin.delayBufferBps, 16n);
  assert.equal(thin.delayRiskBufferQuote, 16_000_000n);
  assert.ok(thin.netExpectedProfitQuote < 0n);

  // 2. Genuine wide dislocation (40 bps gross): clears EVM fee + Core fee + gas + 16 bp delay buffer!
  const wide = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    evmPriceWad: 20_000_000_000_000_000_000n, // $20.00
    corePriceWad: 20_080_000_000_000_000_000n, // $20.08 (+40 bps -> $40 gross)
    evmFeeTenthsBps: 50n,
    coreFeeTenthsBps: 45n,
    gasCostQuote: 1_000_000n,
    delaySeconds: 4n,
    sigmaBpsPerSqrtSec: 4n,
    safetyZ: 2n,
    minNetProfitQuote: 1_000_000n,
  });
  assert.equal(wide.executable, true);
  assert.equal(wide.reason, "OK");
  assert.equal(wide.side, "buy_evm_sell_core");
  assert.equal(wide.grossSpreadBps, 40n);
  assert.equal(wide.grossProfitQuote, 40_000_000n);
  assert.equal(wide.evmFeeQuote, 5_000_000n);
  assert.equal(wide.coreFeeQuote, 4_500_000n);
  assert.equal(wide.delayRiskBufferQuote, 16_000_000n);
  assert.equal(wide.netExpectedProfitQuote, 40_000_000n - 5_000_000n - 4_500_000n - 1_000_000n - 16_000_000n);

  // 3. Monotonicity: longer delaySeconds / higher sigma / higher safetyZ strictly shrinks netExpectedProfitQuote
  const slowerDelay = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 50n,
    delaySeconds: 9n, // sqrt(9)=3 vs sqrt(4)=2
    sigmaBpsPerSqrtSec: 4n,
    safetyZ: 2n,
  });
  const fasterDelay = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 50n,
    delaySeconds: 4n,
    sigmaBpsPerSqrtSec: 4n,
    safetyZ: 2n,
  });
  assert.ok(slowerDelay.delayRiskBufferQuote > fasterDelay.delayRiskBufferQuote);
  assert.ok(slowerDelay.netExpectedProfitQuote < fasterDelay.netExpectedProfitQuote);

  // 4. Contract allowlist, chainId, staleness, zero-delay & Drift fail-closed guards
  const badWriter = priceCoreWriterDelayedArb({
    coreWriterAddress: "0x000000000000000000000000000000000000dead",
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 100n,
  });
  assert.equal(badWriter.executable, false);
  assert.equal(badWriter.reason, "UNVERIFIED_HYPEREVM_CONTRACT");

  const badPrecompile = priceCoreWriterDelayedArb({
    readPrecompileAddress: "0x0000000000000000000000000000000000000999",
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 100n,
  });
  assert.equal(badPrecompile.executable, false);
  assert.equal(badPrecompile.reason, "UNVERIFIED_HYPEREVM_CONTRACT");

  const stale = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 100n,
    quoteAgeMs: 5_000n,
    maxQuoteAgeMs: 2_000n,
  });
  assert.equal(stale.executable, false);
  assert.equal(stale.reason, "STALE_PRECOMPILE_QUOTE");

  const zeroDelay = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 100n,
    delaySeconds: 0n,
  });
  assert.equal(zeroDelay.executable, false);
  assert.equal(zeroDelay.reason, "INVALID_COREWRITER_DELAY");

  const driftCore = priceCoreWriterDelayedArb({
    notionalQuote: 10_000_000_000n,
    grossSpreadBps: 100n,
    venue: "drift_v2",
  });
  assert.equal(driftCore.executable, false);
  assert.equal(driftCore.reason, "BLOCKED_PROTOCOL_DRIFT");
});

// =============================================================================
// 6. Router Integration, Disarmed Guard, Control Center v21.12.0 & Zero Secret Leaks
// =============================================================================

test("OfaIntentSolverRouter & LeaderScheduleTipController: disarmed posture, zero external deps & zero secret/URL/key leaks in snapshots", () => {
  assert.equal(OFA_LIVE_BROADCAST_CAPABLE, false);
  assert.equal(OFA_DRIFT_PROGRAM_ID, DRIFT_PROGRAM_ID);

  // Zero external npm dependencies in both production modules
  const importRe = /^\s*import\s+[\s\S]*?\s+from\s+["']([^"']+)["']/gm;
  for (const [label, src] of [
    ["leader_tip_controller.mjs", LEADER_SRC],
    ["ofa_intent_solver_router.mjs", OFA_SRC],
  ]) {
    let m;
    while ((m = importRe.exec(src)) !== null) {
      const spec = m[1];
      assert.ok(
        spec.startsWith("node:") || spec.startsWith("./"),
        `${label} must only import node:* built-ins or local Lane A helpers, got "${spec}"`,
      );
    }
  }

  // Fail-closed armed env checks
  assert.throws(
    () => enforceOfaDisarmed({ OFA_SOLVER_LIVE_ARMED: "1" }),
    OfaLiveArmViolationError,
  );
  assert.throws(
    () => new OfaIntentSolverRouter({ env: { HYPERCORE_ARB_LIVE_ARMED: "true" } }),
    OfaLiveArmViolationError,
  );
  assert.throws(
    () => new OfaIntentSolverRouter({ env: { OFA_SOLVER_LIVE_ARMED: "0", CUSTOM_LIVE_ARMED: "yes" } }),
    OfaLiveArmViolationError,
  );

  // Dynamically constructed synthetic secrets (avoiding static regex literals in test file)
  const fakeUrl = "https://" + "rpc.example.invalid/v2/" + "secretPathToken123456";
  const fakeBearer = "Bearer " + "AbCdEfGhIjKlMnOpQrStUvWx";
  const fakeSk = "sk-" + "live-" + "9876543210abcdefghijklmno";
  const fakeHex64 = "0x" + "de".repeat(32);

  // Test Solana controller snapshot redaction & Control Center v21.12.0 metadata
  const solClk = makeFakeClock();
  const solCtrl = new LeaderScheduleTipController({ env: CLEAN_ENV, hrtimeFn: solClk.now });
  solCtrl.updateLeaderSchedule([
    {
      slot: 9_001n,
      leaderPubkey: `Leader_${fakeUrl}_${fakeSk}`,
      jitoBamEnabled: true,
      landingRateBps: 9_100n,
      tipFloorLamports: 15_000n,
      p75TipLamports: 60_000n,
    },
  ]);
  solCtrl.recordAccountContention(`Acct_${fakeBearer}_${fakeHex64}`, 120_000n, { slot: 9_001n });
  solClk.advanceMs(35);
  solCtrl.optimizeBid({
    slot: 9_001n,
    grossProfitLamports: 2_000_000n,
    computeUnits: 200_000n,
    slotElapsedMs: 35n,
  });

  const solSnap = solCtrl.buildTelemetrySnapshot();
  assert.equal(solSnap.schema, SOL_TELEMETRY_SCHEMA);
  assert.equal(solSnap.controlCenterVersion, "21.12.0");
  assert.equal(SOL_CC_VERSION, "21.12.0");
  assert.equal(solSnap.armed, false);
  assert.equal(solSnap.liveBroadcastCapable, false);
  assert.equal(solSnap.clockSource, "process.hrtime.bigint");
  const solJson = JSON.stringify(solSnap);
  assert.doesNotMatch(solJson, /https?:\/\//i);
  assert.doesNotMatch(solJson, /secretPathToken/i);
  assert.doesNotMatch(solJson, /AbCdEfGhIjKlMnOp/);
  assert.doesNotMatch(solJson, /9876543210abcdef/);
  assert.doesNotMatch(solJson, new RegExp(fakeHex64, "i"));

  // Test OFA router end-to-end routing + snapshot redaction
  const ofaClk = makeFakeClock();
  const router = new OfaIntentSolverRouter({ env: CLEAN_ENV, hrtimeFn: ofaClk.now });

  // Route CoW batch
  const cowOut = router.routeOpportunity({
    kind: "cow_batch",
    intents: [
      { id: "c1", sellToken: "WETH", buyToken: "USDC", sellAmount: 1_000n, minBuyAmount: 900n },
      { id: "c2", sellToken: "USDC", buyToken: "WETH", sellAmount: 1_100n, minBuyAmount: 1_000n },
    ],
  });
  assert.equal(cowOut.ok, true);
  assert.equal(cowOut.twoWayCount, 1);

  // Route Dutch auction
  const dutchOut = router.routeOpportunity({
    kind: "dutch_auction",
    auction: {
      startPrice: 1_000_000n,
      endPrice: 1_300_000n,
      startBlock: 10n,
      endBlock: 60n,
      hedgeCost: 1_050_000n,
      gasCost: 5_000n,
      minProfitFloor: 10_000n,
      competitorHazardBpsPerBlock: 800n,
    },
  });
  assert.equal(dutchOut.executable, true);

  // Route MEV-Share clean backrun
  const mevOut = router.routeOpportunity({
    kind: "mev_share_backrun",
    bundle: {
      targetTxIndex: 4n,
      txIndex: 5n,
      grossBackrunProfitWei: 100_000_000_000_000_000n,
      rebateShareBps: 7_500n,
      l2GasCostWei: 1_000_000_000_000_000n,
    },
  });
  assert.equal(mevOut.executable, true);

  // Route toxic sandwich attempt -> blocked by Hard Line 1
  const blockedSand = router.routeOpportunity({
    kind: "mev_share_backrun",
    strategy: "sandwich",
    bundle: {
      strategy: "sandwich",
      targetTxIndex: 4n,
      txIndex: 5n,
      grossBackrunProfitWei: 100_000_000_000_000_000n,
      rebateShareBps: 7_500n,
    },
  });
  assert.equal(blockedSand.executable, false);
  assert.equal(blockedSand.compliant, false);
  assert.equal(blockedSand.reason, "SANDWICH_FORBIDDEN");

  // Route HyperEVM CoreWriter wide arb + inject secret strings in asset/kind to verify scrubbing
  const cwOut = router.routeOpportunity({
    kind: "corewriter_arb",
    opportunity: {
      asset: `HYPE_${fakeUrl}_${fakeBearer}_${fakeSk}_${fakeHex64}`,
      notionalQuote: 10_000_000_000n,
      grossSpreadBps: 45n,
      delaySeconds: 4n,
      sigmaBpsPerSqrtSec: 3n,
      safetyZ: 2n,
    },
  });
  assert.equal(cwOut.executable, true);

  // Unknown kind containing synthetic secret is scrubbed from snapshot
  router.routeOpportunity({ kind: `bad_${fakeUrl}_${fakeSk}` });
  ofaClk.advanceMs(10);

  const ofaSnap = router.buildTelemetrySnapshot();
  assert.equal(ofaSnap.schema, OFA_TELEMETRY_SCHEMA);
  assert.equal(ofaSnap.controlCenterVersion, "21.12.0");
  assert.equal(OFA_CC_VERSION, "21.12.0");
  assert.equal(ofaSnap.armed, false);
  assert.equal(ofaSnap.liveBroadcastCapable, false);
  assert.equal(ofaSnap.hardLine1CleanOnlyEnforced, true);
  assert.equal(ofaSnap.sandwichAndFrontrunHardBanned, true);
  assert.equal(ofaSnap.counters.cowTwoWayMatches, 1);
  assert.equal(ofaSnap.counters.dutchAuctionsSolved, 1);
  assert.equal(ofaSnap.counters.mevShareBackrunsPriced, 1);
  assert.equal(ofaSnap.counters.coreWriterArbsPriced, 1);
  assert.equal(ofaSnap.counters.complianceBlocked, 1);

  const ofaJson = JSON.stringify(ofaSnap);
  assert.doesNotMatch(ofaJson, /https?:\/\//i);
  assert.doesNotMatch(ofaJson, /secretPathToken/i);
  assert.doesNotMatch(ofaJson, /AbCdEfGhIjKlMnOp/);
  assert.doesNotMatch(ofaJson, /9876543210abcdef/);
  assert.doesNotMatch(ofaJson, new RegExp(fakeHex64, "i"));
});

test("Edge-case stress: multi-regime tip optimality, CoW multi-fill conservation, array-ordered MEV-Share & scaled CoreWriter vol", () => {
  // 1. Flat tip floor (tipFloor === p75) and sub-floor capped tip optimality vs brute force
  for (const cfg of [
    { tipFloorLamports: 100_000n, p75TipLamports: 100_000n, tipHighLamports: 400_000n },
    { tipFloorLamports: 200_000n, p75TipLamports: 600_000n, tipHighLamports: 150_000n },
  ]) {
    const p = {
      grossProfitLamports: 1_000_000n,
      baseFeeLamports: 5_000n,
      cuFeeLamports: 10_000n,
      leaderLandingRateBps: 8_800n,
      phaseBps: 9_400n,
      cuFactorBps: 9_000n,
      failedLandingCostLamports: 20_000n,
      tipLowLamports: 1_000n,
      ...cfg,
    };
    const best = solveOptimalTipForSurplus(p);
    assert.ok(best !== null);
    for (let t = p.tipLowLamports; t <= p.tipHighLamports; t += 1_000n) {
      const tf = computeTipCompetitivenessBps(t, p.tipFloorLamports, p.p75TipLamports);
      const pl = computeLandingProbabilityBps({
        leaderLandingRateBps: p.leaderLandingRateBps,
        phaseBps: p.phaseBps,
        tipFactorBps: tf,
        cuFactorBps: p.cuFactorBps,
      });
      const evNum = computeExpectedValueLamports({
        landingProbBps: pl,
        grossProfitLamports: p.grossProfitLamports,
        tipLamports: t,
        baseFeeLamports: p.baseFeeLamports,
        cuFeeLamports: p.cuFeeLamports,
        failedLandingCostLamports: p.failedLandingCostLamports,
      }).evNumerator;
      assert.ok(best.evNumerator >= evNum, `Flat/subfloor optimum failed at tip=${t}`);
    }
  }

  // 2. CoW partial fill chaining: large order partially fills across 2 counterparties without limit degradation
  const chained = matchCowIntentBatch([
    { id: "big-seller", sellToken: "WETH", buyToken: "USDC", sellAmount: 10_000n, minBuyAmount: 9_000n },
    { id: "buyer-1", sellToken: "USDC", buyToken: "WETH", sellAmount: 4_000n, minBuyAmount: 3_500n },
    { id: "buyer-2", sellToken: "USDC", buyToken: "WETH", sellAmount: 4_000n, minBuyAmount: 3_600n },
  ]);
  assert.equal(chained.ok, true);
  assert.equal(chained.twoWayCount, 2);
  assert.equal(chained.conservationVerified, true);
  assert.equal(chained.tokenConservation.WETH.residual, 0n);
  assert.equal(chained.tokenConservation.USDC.residual, 0n);
  let totalBigSell = 0n;
  let totalBigBuy = 0n;
  for (const m of chained.matches) {
    for (const l of m.legs) {
      if (l.intentId === "big-seller") {
        totalBigSell += l.sellFilled;
        totalBigBuy += l.buyReceived;
      }
    }
  }
  assert.ok(totalBigBuy * 10_000n >= totalBigSell * 9_000n);

  // 3. Array-ordered MEV-Share txs without explicit numeric indices
  const arrFrontrun = priceMevShareCleanBackrun({
    txs: [{ isSearcher: true }, { isTarget: true }],
    grossBackrunProfitWei: 10n ** 17n,
    rebateShareBps: 7_000n,
  });
  assert.equal(arrFrontrun.executable, false);
  assert.equal(arrFrontrun.reason, "FRONTRUN_FORBIDDEN");

  const arrSandwich = priceMevShareCleanBackrun({
    txs: [{ isSearcher: true }, { isTarget: true }, { isSearcher: true }],
    grossBackrunProfitWei: 10n ** 17n,
    rebateShareBps: 7_000n,
  });
  assert.equal(arrSandwich.executable, false);
  assert.equal(arrSandwich.reason, "SANDWICH_FORBIDDEN");

  const arrClean = priceMevShareCleanBackrun({
    txs: [{ isTarget: true }, { isSearcher: true }],
    grossBackrunProfitWei: 10n ** 17n,
    rebateShareBps: 5_000n,
    l2GasCostWei: 10n ** 15n,
  });
  assert.equal(arrClean.executable, true);
  assert.equal(arrClean.effectiveRebateBps, 5_000n);

  // 4. HyperEVM CoreWriter reverse direction (`sell_evm_buy_core`) with fractional sigma & safetyZ scaling
  //    sigma = 1.5 bps/sqrt(s) (150/100), z = 2.5 (250/100), delay = 4s (sqrt=2) => 7.5 -> ceil = 8 bps buffer
  const revWide = priceCoreWriterDelayedArb({
    readPrecompileAddress: "0x000000000000000000000000000000000000080e", // bbo precompile
    notionalQuote: 20_000_000_000n,
    evmPriceWad: 20_060_000_000_000_000_000n, // $20.06 on EVM
    corePriceWad: 20_000_000_000_000_000_000n, // $20.00 on Core (+30 bps)
    delaySeconds: 4n,
    sigmaBpsPerSqrtSec: 150n,
    sigmaScale: 100n,
    safetyZ: 250n,
    safetyZScale: 100n,
    gasCostQuote: 1_000_000n,
  });
  assert.equal(revWide.executable, true);
  assert.equal(revWide.side, "sell_evm_buy_core");
  assert.equal(revWide.delayBufferBps, 8n);
  assert.equal(revWide.delayRiskBufferQuote, 15_000_000n); // exact 7.5 bps * $20,000 = $15.00!
});
