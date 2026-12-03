/**
 * APEX Wave 31-D (Pure Lane A) — Solana Leader Schedule, Jito BAM 20ms-Auction
 * Adaptive Tip Optimizer & Hot-Account Write-Lock CU-Price Controller.
 *
 * Security, Precision & Safety Invariants:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + local Pure Lane A safety modules ONLY).
 *   - STRICTLY DISARMED: `LIVE_BROADCAST_CAPABLE === false`; enforces `SOL_JITO_LIVE_ARMED=0`
 *     (and rejects any non-"0" `*_LIVE_ARMED` flag) fail-closed before any planning decision.
 *   - EXACT `BigInt` LAMPORT & MICRO-LAMPORT ARITHMETIC: zero floating-point rounding on fees,
 *     tips, probabilities, or expected value.
 *   - LOCAL MONOTONIC CLOCK ONLY: uses `process.hrtime.bigint()` for slot-phase and 20ms Jito BAM
 *     auction timing (never trusts uncalibrated remote wall clocks; fails closed on clock regression).
 *   - DRIFT HARD-BLOCKLIST: `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` and any `drift*` identifier
 *     are strictly rejected fail-closed across leaders, write-locked accounts, programs, and venues.
 *   - ZERO-TRUST TELEMETRY: `buildTelemetrySnapshot()` returns deterministic, JSON-safe, secret-free
 *     snapshots compatible with Control Center v21.12.0.
 */

import {
  BPS,
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  LAMPORTS_PER_SOL,
  LIVE_BROADCAST_CAPABLE as SAFETY_LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  MICRO_LAMPORTS_PER_LAMPORT,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  SOL_MAX_TX_COMPUTE_UNITS,
  assertProtocolAllowed,
  checkSlotFreshness,
  enforceDisarmedMode,
  errText,
  formatLamportsAsSol,
  isBlockedProtocol,
  maxBigInt,
  minBigInt,
  mulDivDown,
  mulDivUp,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import {
  JITO_MAINNET_TIP_ACCOUNTS,
  JITO_MIN_TIP_LAMPORTS,
  selectJitoTipAccount,
} from "./jito_tip_engine.mjs";

// -----------------------------------------------------------------------------
// Constants & Schemas
// -----------------------------------------------------------------------------

export const LIVE_BROADCAST_CAPABLE = false;
export const TELEMETRY_SCHEMA = "apex.sol_jito.leader_tip_controller.v1";
export const CONTROL_CENTER_TARGET_VERSION = "21.12.0";

export const MAX_CU_LIMIT = SOL_MAX_TX_COMPUTE_UNITS; // 1_400_000n
export const BASE_SIGNATURE_FEE_LAMPORTS = SOL_BASE_SIGNATURE_FEE_LAMPORTS; // 5_000n
export const PROB_BPS = BPS; // 10_000n

export const SOL_SLOT_DURATION_MS = 400n;
export const SOL_HALF_SLOT_MS = 200n;
export const JITO_BAM_AUCTION_WINDOW_MS = 20n;
export const NS_PER_MS = 1_000_000n;

export const DEFAULT_MAX_TIP_SHARE_BPS = 7_500n;
export const HARD_MAX_TIP_SHARE_BPS = 9_500n;
export const DEFAULT_MIN_NET_PROFIT_LAMPORTS = 50_000n;
export const DEFAULT_MIN_TIP_LAMPORTS = JITO_MIN_TIP_LAMPORTS; // 1_000n
export const DEFAULT_HOT_ACCOUNT_PERCENTILE_BPS = 7_500n;
export const DEFAULT_CONTENTION_MARKUP_BPS = 1_500n;
export const DEFAULT_MAX_ACCOUNT_SAMPLE_LAG_SLOTS = 32n;
export const DEFAULT_MAX_TRACKED_SLOTS = 4_096;
export const DEFAULT_MAX_TRACKED_ACCOUNTS = 4_096;
export const DEFAULT_MAX_SAMPLES_PER_ACCOUNT = 32;

export const ROUTE_MODES = Object.freeze({
  JITO_BAM: "jito_bam",
  JITO_BUNDLE: "jito_bundle",
  TPU_DIRECT: "tpu_direct",
});

const TIP_FLOOR_PROB_BPS = 2_500n; // P_tip at tip === tipFloorLamports
const TIP_GAIN_MAX_BPS = 7_400n;   // Asymptotic extra P_tip gain above floor (cap 9_900 bps)
const TIP_MAX_PROB_BPS = TIP_FLOOR_PROB_BPS + TIP_GAIN_MAX_BPS; // 9_900n
const CU_SCALING_MULTIPLIERS_BPS = Object.freeze([
  10_000n,
  11_500n,
  13_500n,
  17_500n,
  25_000n,
]);

export {
  BPS,
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  JITO_MAINNET_TIP_ACCOUNTS,
  LAMPORTS_PER_SOL,
  LiveArmViolationError,
  MICRO_LAMPORTS_PER_LAMPORT,
  isBlockedProtocol,
};

// -----------------------------------------------------------------------------
// Typed Errors & Fail-Closed Guards
// -----------------------------------------------------------------------------

export class MonotonicClockError extends Error {
  constructor(message) {
    super(message);
    this.name = "MonotonicClockError";
    this.code = "NON_MONOTONIC_HRTIME";
  }
}

/**
 * Enforces Pure Lane A disarmed posture for the controller:
 *   - Runs `enforceDisarmedMode(env)` (`SOL_JITO_LIVE_ARMED` unset or `"0"`).
 *   - Also fails closed if `SOL_BAM_LIVE_ARMED` or ANY `*_LIVE_ARMED` key in `env` is not `"0"`.
 */
export function enforceControllerDisarmed(env = process.env, { requireExplicitZero = false } = {}) {
  const base = enforceDisarmedMode(env, { requireExplicitZero });
  if (SAFETY_LIVE_BROADCAST_CAPABLE !== false || LIVE_BROADCAST_CAPABLE !== false) {
    throw new LiveArmViolationError("LIVE_BROADCAST_CAPABLE must remain strictly false");
  }
  for (const [k, v] of Object.entries(env)) {
    if (/_LIVE_ARMED$/i.test(k) && v !== undefined && v !== "0") {
      throw new LiveArmViolationError(
        `${k} must be "0" in Pure Lane A disarmed mode (fail-closed before optimization)`,
      );
    }
  }
  return Object.freeze({
    ...base,
    liveBroadcastCapable: false,
  });
}

/** Rejects Drift program ID and any `drift*` identifier across strings or collections. */
export function assertNoDriftReference(values, context = "solana_account") {
  const items = Array.isArray(values) ? values : [values];
  for (const item of items) {
    if (item == null) continue;
    assertProtocolAllowed(item, context);
  }
}

// -----------------------------------------------------------------------------
// Exact BigInt Math Primitives
// -----------------------------------------------------------------------------

/** Conservative integer division toward negative infinity: floor(num / den) for den > 0n. */
export function divFloor(num, den) {
  if (typeof num !== "bigint" || typeof den !== "bigint") {
    throw new TypeError("divFloor requires BigInt arguments");
  }
  if (den <= 0n) {
    throw new RangeError("divFloor requires den > 0n");
  }
  if (num >= 0n) {
    return num / den;
  }
  return -((-num + den - 1n) / den);
}

/** Exact integer square root: floor(sqrt(n)) for n >= 0n. */
export function isqrt(n) {
  if (typeof n !== "bigint" || n < 0n) {
    throw new RangeError("isqrt requires non-negative BigInt");
  }
  if (n < 2n) return n;
  let x0 = n;
  let x1 = (x0 + 1n) >> 1n;
  while (x1 < x0) {
    x0 = x1;
    x1 = (x0 + n / x0) >> 1n;
  }
  return x0;
}

/** Exact integer square root rounded UP: ceil(sqrt(n)) for n >= 0n. */
export function isqrtUp(n) {
  const root = isqrt(n);
  return root * root < n ? root + 1n : root;
}

/** Exact BigInt percentile over a non-empty array of BigInts (0 <= percentileBps <= 10_000). */
export function bigIntPercentile(values, percentileBps = DEFAULT_HOT_ACCOUNT_PERCENTILE_BPS) {
  if (!Array.isArray(values) || values.length === 0) {
    return 0n;
  }
  const p = toStrictBigInt(percentileBps, "percentileBps", { min: 0n, max: BPS });
  const sorted = values.slice().sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  if (sorted.length === 1) return sorted[0];
  const idx = Number(mulDivDown(BigInt(sorted.length - 1), p, BPS));
  return sorted[Math.min(sorted.length - 1, Math.max(0, idx))];
}

/**
 * Exact BigInt Solana compute-unit priority fee in lamports:
 *   `ceil(computeUnits * cuPriceMicroLamports / 1_000_000n)`.
 */
export function computeCuFeeLamports(computeUnits, cuPriceMicroLamports) {
  const cu = toStrictBigInt(computeUnits, "computeUnits", { min: 1n, max: MAX_CU_LIMIT });
  const price = toStrictBigInt(cuPriceMicroLamports, "cuPriceMicroLamports", { min: 0n });
  return mulDivUp(cu, price, MICRO_LAMPORTS_PER_LAMPORT);
}

// -----------------------------------------------------------------------------
// Exact BigInt Probability & Phase Models
// -----------------------------------------------------------------------------

/**
 * Slot-phase + Jito BAM 20ms-auction landing factor in basis points (`0n..10_000n`).
 *
 * Models a 400ms Solana slot partitioned into 20ms Jito BAM sub-slot auctions:
 *   - 0..200ms (prime first half): 10_000 -> 9_200 bps (high inclusion efficiency)
 *   - 200..360ms (late packing phase): 9_200 -> 4_000 bps (rising fork / propagation risk)
 *   - 360..400ms (slot tail): 4_000 -> 500 bps
 *   - > 400ms: 0 bps (expired)
 *   - Intra-20ms BAM cutoff haircut: last 7ms of each 20ms auction tick (offset 13..19ms)
 *     incurs a propagation slippage penalty of 50 bps/ms (max 350 bps) because late arrival
 *     can miss the current 20ms BAM tick.
 */
export function computeSlotPhaseLandingBps(
  slotElapsedMs,
  {
    slotDurationMs = SOL_SLOT_DURATION_MS,
    bamAuctionWindowMs = JITO_BAM_AUCTION_WINDOW_MS,
    applyBamTickHaircut = true,
  } = {},
) {
  const elapsed = toStrictBigInt(slotElapsedMs, "slotElapsedMs", { min: 0n });
  const slotDur = toStrictBigInt(slotDurationMs, "slotDurationMs", { min: 100n, max: 2_000n });
  const bamWin = toStrictBigInt(bamAuctionWindowMs, "bamAuctionWindowMs", { min: 1n, max: slotDur });

  if (elapsed > slotDur) {
    return {
      ok: false,
      phaseBps: 0n,
      slotElapsedMs: elapsed,
      bamAuctionRound: elapsed / bamWin,
      bamWindowOffsetMs: elapsed % bamWin,
      bamWindowRemainingMs: 0n,
    };
  }

  const halfSlot = slotDur / 2n; // 200ms for 400ms slot
  const lateCutoff = mulDivDown(slotDur, 9_000n, BPS); // 360ms for 400ms slot

  let basePhaseBps;
  if (elapsed <= halfSlot) {
    // 10_000 -> 9_200 across [0, halfSlot]
    basePhaseBps = 10_000n - mulDivDown(800n, elapsed, maxBigInt(1n, halfSlot));
  } else if (elapsed <= lateCutoff) {
    // 9_200 -> 4_000 across (halfSlot, lateCutoff]
    const span = maxBigInt(1n, lateCutoff - halfSlot);
    basePhaseBps = 9_200n - mulDivDown(5_200n, elapsed - halfSlot, span);
  } else {
    // 4_000 -> 500 across (lateCutoff, slotDur]
    const span = maxBigInt(1n, slotDur - lateCutoff);
    basePhaseBps = 4_000n - mulDivDown(3_500n, elapsed - lateCutoff, span);
  }

  const bamAuctionRound = elapsed / bamWin;
  const bamWindowOffsetMs = elapsed % bamWin;
  const bamWindowRemainingMs = bamWin - bamWindowOffsetMs;

  let bamTickPenaltyBps = 0n;
  if (applyBamTickHaircut && bamWin >= 10n) {
    const safeLeadMs = mulDivDown(bamWin, 6_500n, BPS); // first 13ms of 20ms tick
    if (bamWindowOffsetMs > safeLeadMs) {
      const lateMs = bamWindowOffsetMs - safeLeadMs;
      bamTickPenaltyBps = minBigInt(350n, lateMs * 50n);
    }
  }

  const phaseBps = maxBigInt(0n, basePhaseBps - bamTickPenaltyBps);
  return {
    ok: true,
    phaseBps,
    basePhaseBps,
    bamTickPenaltyBps,
    slotElapsedMs: elapsed,
    bamAuctionRound,
    bamWindowOffsetMs,
    bamWindowRemainingMs,
  };
}

/**
 * Exact concave BigInt tip competitiveness curve `p_tip(tip)` in bps (`0n..9_900n`):
 *   - For `tip < tipFloor`: quadratic rise `floor(2500 * tip^2 / tipFloor^2)`
 *   - For `tip >= tipFloor`: Michaelis-Menten saturation
 *       `2500 + floor(7400 * (tip - tipFloor) / ((tip - tipFloor) + K))`
 *     calibrated with `K = max(1n, floor(12 * (p75 - floor) / 25))` (or `max(1n, floor / 2)`
 *     when `p75 === floor`) so `p_tip(tipFloor) = 2500 bps` and `p_tip(p75) = 7500 bps`.
 */
export function computeTipScaleK(tipFloorLamports, p75TipLamports) {
  const f0 = toStrictBigInt(tipFloorLamports, "tipFloorLamports", { min: 0n });
  const f75 = toStrictBigInt(p75TipLamports, "p75TipLamports", { min: f0 });
  const delta = f75 - f0;
  if (delta > 0n) {
    return maxBigInt(1n, (12n * delta) / 25n);
  }
  return maxBigInt(1n, f0 / 2n);
}

export function computeTipCompetitivenessBps(tipLamports, tipFloorLamports, p75TipLamports) {
  const tip = toStrictBigInt(tipLamports, "tipLamports", { min: 0n });
  const f0 = toStrictBigInt(tipFloorLamports, "tipFloorLamports", { min: 0n });
  const f75 = toStrictBigInt(p75TipLamports, "p75TipLamports", { min: f0 });

  if (tip === 0n) return 0n;
  if (f0 > 0n && tip < f0) {
    return (TIP_FLOOR_PROB_BPS * tip * tip) / (f0 * f0);
  }
  const x = tip - f0;
  const k = computeTipScaleK(f0, f75);
  return TIP_FLOOR_PROB_BPS + (TIP_GAIN_MAX_BPS * x) / (x + k);
}

/**
 * Exact BigInt hot-account write-lock CU priority fee factor in bps (`2_000n..10_000n`):
 *   - Uncontested (`bottleneckCuPrice === 0n`): `10_000n` bps.
 *   - Below hot-account p75 (`cuPrice < bottleneck`): `2_000 + floor(6_000 * cuPrice / bottleneck)`
 *   - At/above hot-account p75: concave climb from `8_000` toward `10_000` bps.
 */
export function computeCuContentionFactorBps(cuPriceMicroLamports, bottleneckCuPriceMicroLamports) {
  const cuPrice = toStrictBigInt(cuPriceMicroLamports, "cuPriceMicroLamports", { min: 0n });
  const hot = toStrictBigInt(bottleneckCuPriceMicroLamports, "bottleneckCuPriceMicroLamports", {
    min: 0n,
  });
  if (hot === 0n) return PROB_BPS;
  if (cuPrice < hot) {
    return 2_000n + (6_000n * cuPrice) / hot;
  }
  const excess = cuPrice - hot;
  const k = maxBigInt(1n, hot / 2n);
  return 8_000n + (2_000n * excess) / (excess + k);
}

/**
 * Combines validator, slot-phase, tip, and hot-account CU factors into exact `P_land` in bps (`0n..10_000n`).
 */
export function computeLandingProbabilityBps({
  leaderLandingRateBps,
  phaseBps,
  tipFactorBps,
  cuFactorBps,
}) {
  const rLeader = toStrictBigInt(leaderLandingRateBps, "leaderLandingRateBps", {
    min: 0n,
    max: PROB_BPS,
  });
  const rPhase = toStrictBigInt(phaseBps, "phaseBps", { min: 0n, max: PROB_BPS });
  const rTip = toStrictBigInt(tipFactorBps, "tipFactorBps", { min: 0n, max: PROB_BPS });
  const rCu = toStrictBigInt(cuFactorBps, "cuFactorBps", { min: 0n, max: PROB_BPS });
  return (rLeader * rPhase * rTip * rCu) / (PROB_BPS * PROB_BPS * PROB_BPS);
}

/**
 * Exact BigInt Expected Value in lamports (conservative floor):
 *   `EV = floor((P_land * (gross - tip - baseFee - cuFee) - (10_000 - P_land) * failedLandingCost) / 10_000)`
 */
export function computeExpectedValueLamports({
  landingProbBps,
  grossProfitLamports,
  tipLamports,
  baseFeeLamports,
  cuFeeLamports,
  failedLandingCostLamports = 0n,
}) {
  const p = toStrictBigInt(landingProbBps, "landingProbBps", { min: 0n, max: PROB_BPS });
  const gross = toStrictBigInt(grossProfitLamports, "grossProfitLamports");
  const tip = toStrictBigInt(tipLamports, "tipLamports", { min: 0n });
  const baseFee = toStrictBigInt(baseFeeLamports, "baseFeeLamports", { min: 0n });
  const cuFee = toStrictBigInt(cuFeeLamports, "cuFeeLamports", { min: 0n });
  const failCost = toStrictBigInt(failedLandingCostLamports, "failedLandingCostLamports", {
    min: 0n,
  });

  const netIfLandedLamports = gross - tip - baseFee - cuFee;
  const evNumerator = p * netIfLandedLamports - (PROB_BPS - p) * failCost;
  const expectedValueLamports = divFloor(evNumerator, PROB_BPS);

  return {
    netIfLandedLamports,
    expectedValueLamports,
    evNumerator,
  };
}

/**
 * Solves the globally exact BigInt EV-optimal Jito tip over `[tipLow, tipHigh]` for fixed
 * `(preTipSurplus, leader, phase, cuFactor, failedLandingCost)`.
 *
 * Uses the exact closed-form `isqrt` maximizer of the concave Michaelis-Menten curve PLUS
 * discrete unimodal ternary refinement and boundary checks so discrete integer rounding never
 * misses the global optimum. Ties break in favor of the lower tip (higher net profit).
 */
export function solveOptimalTipForSurplus({
  grossProfitLamports,
  baseFeeLamports,
  cuFeeLamports,
  leaderLandingRateBps,
  phaseBps,
  cuFactorBps,
  tipFloorLamports,
  p75TipLamports,
  failedLandingCostLamports = 0n,
  tipLowLamports,
  tipHighLamports,
}) {
  const preTipSurplus = grossProfitLamports - baseFeeLamports - cuFeeLamports;
  const f0 = tipFloorLamports;
  const f75 = p75TipLamports;
  const k = computeTipScaleK(f0, f75);

  const evalTip = (tip) => {
    const tipFactorBps = computeTipCompetitivenessBps(tip, f0, f75);
    const landingProbBps = computeLandingProbabilityBps({
      leaderLandingRateBps,
      phaseBps,
      tipFactorBps,
      cuFactorBps,
    });
    const ev = computeExpectedValueLamports({
      landingProbBps,
      grossProfitLamports,
      tipLamports: tip,
      baseFeeLamports,
      cuFeeLamports,
      failedLandingCostLamports,
    });
    return {
      tipLamports: tip,
      tipFactorBps,
      landingProbBps,
      netIfLandedLamports: ev.netIfLandedLamports,
      expectedValueLamports: ev.expectedValueLamports,
      evNumerator: ev.evNumerator,
    };
  };

  let best = null;
  const consider = (tip) => {
    if (tip < tipLowLamports || tip > tipHighLamports) return;
    const cand = evalTip(tip);
    if (
      best === null ||
      cand.evNumerator > best.evNumerator ||
      (cand.evNumerator === best.evNumerator && cand.tipLamports < best.tipLamports)
    ) {
      best = cand;
    }
  };

  // 1. Key structural anchor points
  consider(tipLowLamports);
  consider(tipHighLamports);
  consider(f0);
  consider(f75);

  // 2. Sub-floor quadratic region [tipLow, min(tipHigh, f0)]:
  //    For each achievable discrete p_tip step P in [1..2500], the minimal tip achieving P is
  //    tip_min(P) = ceil(sqrt(ceil(P * f0^2 / 2500))). Paying above the left edge of a plateau
  //    strictly lowers net profit without increasing P_land!
  const subHi = minBigInt(tipHighLamports, f0);
  if (f0 > 0n && tipLowLamports <= subHi) {
    const pLo = computeTipCompetitivenessBps(tipLowLamports, f0, f75);
    const pHi = computeTipCompetitivenessBps(subHi, f0, f75);
    const subTipForP = (p) => {
      if (p <= 0n) return tipLowLamports;
      const neededSq = mulDivUp(p, f0 * f0, TIP_FLOOR_PROB_BPS);
      return minBigInt(subHi, maxBigInt(tipLowLamports, isqrtUp(neededSq)));
    };
    const effectiveSurplus = preTipSurplus + failedLandingCostLamports;
    if (effectiveSurplus > 0n) {
      const subStar = minBigInt(subHi, maxBigInt(tipLowLamports, (2n * effectiveSurplus) / 3n));
      const pCenter = computeTipCompetitivenessBps(subStar, f0, f75);
      const pMinScan = maxBigInt(pLo, pCenter > 64n ? pCenter - 64n : 0n);
      const pMaxScan = minBigInt(pHi, pCenter + 64n);
      for (let p = pMinScan; p <= pMaxScan; p++) {
        consider(subTipForP(p));
      }
    }
    // Ternary search over discrete step p in [pLo, pHi]
    let loP = pLo;
    let hiP = pHi;
    for (let iter = 0; iter < 48 && hiP - loP > 6n; iter++) {
      const third = (hiP - loP) / 3n;
      const m1 = loP + third;
      const m2 = hiP - third;
      const e1 = evalTip(subTipForP(m1));
      const e2 = evalTip(subTipForP(m2));
      if (e1.evNumerator > best.evNumerator || (e1.evNumerator === best.evNumerator && e1.tipLamports < best.tipLamports)) {
        best = e1;
      }
      if (e2.evNumerator > best.evNumerator || (e2.evNumerator === best.evNumerator && e2.tipLamports < best.tipLamports)) {
        best = e2;
      }
      if (e1.evNumerator < e2.evNumerator) loP = m1;
      else hiP = m2;
    }
    for (let p = loP; p <= hiP; p++) {
      consider(subTipForP(p));
    }
  }

  // 3. Above-floor concave Michaelis-Menten region [max(tipLow, f0), tipHigh]:
  //    Parameterize by discrete gain step d = p_tip - 2500 in [0..7399].
  //    Exact left-edge tip achieving step d is x_min(d) = ceil(d * K / (7400 - d)).
  //    Optimizing over d eliminates flat integer-division sawtooth plateaus completely!
  const aboveLo = maxBigInt(tipLowLamports, f0);
  if (aboveLo <= tipHighLamports) {
    const dLo = computeTipCompetitivenessBps(aboveLo, f0, f75) - TIP_FLOOR_PROB_BPS;
    const dHi = computeTipCompetitivenessBps(tipHighLamports, f0, f75) - TIP_FLOOR_PROB_BPS;
    const aboveTipForD = (d) => {
      if (d <= 0n) return aboveLo;
      if (d >= TIP_GAIN_MAX_BPS) return tipHighLamports;
      const xMin = mulDivUp(d, k, TIP_GAIN_MAX_BPS - d);
      return minBigInt(tipHighLamports, maxBigInt(aboveLo, f0 + xMin));
    };

    // Closed-form continuous maximizer u* = sqrt(B * K * (M + K) / (A + B)), x* = u* - K
    const mPlusK = preTipSurplus - f0 + failedLandingCostLamports + k;
    if (mPlusK > 0n) {
      const uStar = isqrt((TIP_GAIN_MAX_BPS * k * mPlusK) / TIP_MAX_PROB_BPS);
      const xStar = uStar > k ? uStar - k : 0n;
      const analyticTip = minBigInt(tipHighLamports, maxBigInt(aboveLo, f0 + xStar));
      const dCenter = computeTipCompetitivenessBps(analyticTip, f0, f75) - TIP_FLOOR_PROB_BPS;
      const dScanLo = maxBigInt(dLo, dCenter > 128n ? dCenter - 128n : 0n);
      const dScanHi = minBigInt(dHi, dCenter + 128n);
      for (let d = dScanLo; d <= dScanHi; d++) {
        consider(aboveTipForD(d));
      }
    }

    // Exact ternary search over step index d in [dLo, dHi] (strictly unimodal on left edges!)
    let loD = dLo;
    let hiD = dHi;
    for (let iter = 0; iter < 64 && hiD - loD > 12n; iter++) {
      const third = (hiD - loD) / 3n;
      const m1 = loD + third;
      const m2 = hiD - third;
      const e1 = evalTip(aboveTipForD(m1));
      const e2 = evalTip(aboveTipForD(m2));
      if (e1.evNumerator > best.evNumerator || (e1.evNumerator === best.evNumerator && e1.tipLamports < best.tipLamports)) {
        best = e1;
      }
      if (e2.evNumerator > best.evNumerator || (e2.evNumerator === best.evNumerator && e2.tipLamports < best.tipLamports)) {
        best = e2;
      }
      if (e1.evNumerator < e2.evNumerator) {
        loD = m1;
      } else {
        hiD = m2;
      }
    }
    for (let d = loD; d <= hiD; d++) {
      consider(aboveTipForD(d));
    }
  }

  return best;
}

// -----------------------------------------------------------------------------
// LeaderScheduleTipController
// -----------------------------------------------------------------------------

const SNAPSHOT_URL_RE = /(?<![a-zA-Z0-9])[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SNAPSHOT_BEARER_RE = /(?<![a-zA-Z0-9])(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const SNAPSHOT_SK_RE = /(?<![a-zA-Z0-9])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9-]{12,}/g;
const SNAPSHOT_GH_RE = /(?<![a-zA-Z0-9])gh[pousr]_[A-Za-z0-9]{12,}/g;
const SNAPSHOT_AWS_RE = /(?<![a-zA-Z0-9])AKIA[0-9A-Z]{16}/g;
const SNAPSHOT_HEX64_RE = /(?<![a-zA-Z0-9])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])/g;
const SNAPSHOT_KV_RE =
  /((?:^|[^a-zA-Z0-9])(?:api[-_]?key|apikey|x[-_]api[-_]key|(?:access[-_]?)?token|auth(?:orization)?|x[-_]jito[-_]auth|jito[-_]uuid|secret(?:[-_]?key)?|password|private[-_]?key|mnemonic|seed[-_]?phrase)\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s&#,;]+)/gi;

/** Scrubs ALL URLs, Bearer tokens, API keys, hex64 keys, and keypairs from telemetry strings. */
export function scrubTelemetryText(input) {
  if (input == null) return "";
  return redactUrl(String(input))
    .replace(SNAPSHOT_URL_RE, "[REDACTED_URL]")
    .replace(SNAPSHOT_BEARER_RE, "[REDACTED_AUTH]")
    .replace(SNAPSHOT_SK_RE, "[REDACTED_KEY]")
    .replace(SNAPSHOT_GH_RE, "[REDACTED_TOKEN]")
    .replace(SNAPSHOT_AWS_RE, "[REDACTED_AWS]")
    .replace(SNAPSHOT_HEX64_RE, "[REDACTED_HEX64]")
    .replace(SNAPSHOT_KV_RE, "$1[REDACTED]");
}

function sanitizePubkey(value, label = "pubkey") {
  if (typeof value !== "string" || value.trim().length < 4 || value.trim().length > 128) {
    throw new TypeError(`${label} must be a non-empty Solana pubkey string`);
  }
  const clean = value.trim();
  assertProtocolAllowed(clean, label);
  return clean;
}

/**
 * Stateful adaptive controller combining:
 *   1. Upcoming Solana leader schedule (`slot -> validator profile`) + empirical landing-rate tracking
 *   2. Local monotonic `process.hrtime.bigint()` slot-phase & 20ms Jito BAM auction clock
 *   3. Hot-Account write-lock CU-price contention ring buffers (`accountPubkey -> recentCuPriceMicroLamports`)
 *   4. Exact BigInt EV-maximizing `(cuPriceMicroLamports, optimalTipLamports)` solver
 *   5. Deterministic, secret-free telemetry snapshot builder for Control Center v21.12.0
 */
export class LeaderScheduleTipController {
  #env;
  #hrtimeFn;
  #startNs;
  #lastMonotonicNs;
  #maxTrackedSlots;
  #maxTrackedAccounts;
  #maxSamplesPerAccount;
  #slotDurationMs;
  #bamAuctionWindowMs;

  // slot (BigInt) -> frozen schedule entry
  #slotSchedule = new Map();
  // slot (BigInt) -> local monotonic start timestamp (BigInt ns)
  #slotStartNs = new Map();
  #latestSlotStart = null;
  #observedSlotDurationMs = null;
  // leaderPubkey -> adaptive validator stats
  #validatorProfiles = new Map();
  // accountPubkey -> [{ slot, cuPriceMicroLamports, observedAtNs }]
  #hotAccounts = new Map();

  #counters = {
    decisionsTotal: 0,
    approvedCount: 0,
    rejectedCount: 0,
    driftBlockedCount: 0,
    nonJitoLeaderRefusals: 0,
    cuCapRefusals: 0,
    rejectionsByReason: Object.create(null),
  };
  #lastDecisionSummary = null;

  constructor({
    env = process.env,
    hrtimeFn = () => process.hrtime.bigint(),
    maxTrackedSlots = DEFAULT_MAX_TRACKED_SLOTS,
    maxTrackedAccounts = DEFAULT_MAX_TRACKED_ACCOUNTS,
    maxSamplesPerAccount = DEFAULT_MAX_SAMPLES_PER_ACCOUNT,
    slotDurationMs = SOL_SLOT_DURATION_MS,
    bamAuctionWindowMs = JITO_BAM_AUCTION_WINDOW_MS,
  } = {}) {
    enforceControllerDisarmed(env);
    if (typeof hrtimeFn !== "function") {
      throw new TypeError("hrtimeFn must be a function returning BigInt nanoseconds");
    }
    this.#env = env;
    this.#hrtimeFn = hrtimeFn;
    const t0 = this.#readHrtimeInitial();
    this.#startNs = t0;
    this.#lastMonotonicNs = t0;
    this.#maxTrackedSlots = Math.max(16, Math.trunc(maxTrackedSlots));
    this.#maxTrackedAccounts = Math.max(16, Math.trunc(maxTrackedAccounts));
    this.#maxSamplesPerAccount = Math.max(4, Math.trunc(maxSamplesPerAccount));
    this.#slotDurationMs = toStrictBigInt(slotDurationMs, "slotDurationMs", { min: 100n, max: 2_000n });
    this.#bamAuctionWindowMs = toStrictBigInt(bamAuctionWindowMs, "bamAuctionWindowMs", {
      min: 1n,
      max: this.#slotDurationMs,
    });
  }

  #readHrtimeInitial() {
    const ns = this.#hrtimeFn();
    if (typeof ns !== "bigint" || ns < 0n) {
      throw new MonotonicClockError("hrtimeFn must return a non-negative BigInt");
    }
    return ns;
  }

  readMonotonicNs() {
    const ns = this.#hrtimeFn();
    if (typeof ns !== "bigint" || ns < 0n) {
      throw new MonotonicClockError("hrtimeFn must return a non-negative BigInt");
    }
    if (ns < this.#lastMonotonicNs) {
      throw new MonotonicClockError(
        `Local monotonic clock regressed (${ns} < ${this.#lastMonotonicNs})`,
      );
    }
    this.#lastMonotonicNs = ns;
    return ns;
  }

  #pruneMapOldest(map, maxEntries) {
    while (map.size > maxEntries) {
      const oldestKey = map.keys().next().value;
      map.delete(oldestKey);
    }
  }

  #recordRejection(reason) {
    this.#counters.decisionsTotal += 1;
    this.#counters.rejectedCount += 1;
    this.#counters.rejectionsByReason[reason] = (this.#counters.rejectionsByReason[reason] || 0) + 1;
    if (reason === "NON_JITO_LEADER") this.#counters.nonJitoLeaderRefusals += 1;
    if (reason === "CU_LIMIT_EXCEEDED") this.#counters.cuCapRefusals += 1;
    if (reason === "BLOCKED_PROTOCOL_DRIFT") this.#counters.driftBlockedCount += 1;
  }

  /**
   * Registers or updates one or more upcoming slot leaders and their Jito BAM profiles.
   */
  updateLeaderSchedule(entries) {
    enforceControllerDisarmed(this.#env);
    if (!Array.isArray(entries) || entries.length === 0) {
      throw new TypeError("entries must be a non-empty array of leader schedule entries");
    }
    const observedAtNs = this.readMonotonicNs();
    let updated = 0;

    for (const raw of entries) {
      if (!raw || typeof raw !== "object") {
        throw new TypeError("Each leader schedule entry must be an object");
      }
      const slot = toStrictBigInt(raw.slot, "slot", { min: 1n });
      const leaderPubkey = sanitizePubkey(raw.leaderPubkey, "leaderPubkey");
      const jitoBamEnabled = Boolean(raw.jitoBamEnabled);
      const landingRateBps = toStrictBigInt(raw.landingRateBps ?? (jitoBamEnabled ? 8_500n : 6_000n), "landingRateBps", {
        min: 0n,
        max: PROB_BPS,
      });
      const tipFloorLamports = toStrictBigInt(raw.tipFloorLamports ?? 10_000n, "tipFloorLamports", {
        min: 0n,
      });
      const p75TipLamports = toStrictBigInt(
        raw.p75TipLamports ?? maxBigInt(tipFloorLamports, 50_000n),
        "p75TipLamports",
        { min: tipFloorLamports },
      );

      const entry = Object.freeze({
        slot,
        leaderPubkey,
        jitoBamEnabled,
        landingRateBps,
        tipFloorLamports,
        p75TipLamports,
        updatedAtNs: observedAtNs,
      });

      this.#slotSchedule.delete(slot);
      this.#slotSchedule.set(slot, entry);
      this.#pruneMapOldest(this.#slotSchedule, this.#maxTrackedSlots);

      const prevProfile = this.#validatorProfiles.get(leaderPubkey);
      this.#validatorProfiles.set(leaderPubkey, {
        leaderPubkey,
        jitoBamEnabled,
        landingRateBps: prevProfile ? prevProfile.landingRateBps : landingRateBps,
        tipFloorLamports,
        p75TipLamports,
        observations: prevProfile ? prevProfile.observations : 0,
        landedCount: prevProfile ? prevProfile.landedCount : 0,
        updatedAtNs: observedAtNs,
      });
      updated += 1;
    }

    return { ok: true, updated, trackedSlots: this.#slotSchedule.size };
  }

  /**
   * Records an observed bundle landing outcome for a validator, adaptively updating its
   * empirical `landingRateBps` (exact BigInt EWMA with weight 1/8) and optional tip floor.
   */
  recordValidatorOutcome({ leaderPubkey, landed, tipLamports = null }) {
    enforceControllerDisarmed(this.#env);
    const pubkey = sanitizePubkey(leaderPubkey, "leaderPubkey");
    const observedAtNs = this.readMonotonicNs();
    const existing = this.#validatorProfiles.get(pubkey);
    if (!existing) {
      throw new RangeError(`Unknown validator profile: ${redactUrl(pubkey)}`);
    }
    const outcomeBps = landed ? PROB_BPS : 0n;
    // Exact BigInt EWMA: new = (7 * old + outcome) / 8
    const updatedRate = (7n * existing.landingRateBps + outcomeBps) / 8n;
    existing.landingRateBps = updatedRate;
    existing.observations += 1;
    if (landed) existing.landedCount += 1;
    if (tipLamports !== null) {
      const obsTip = toStrictBigInt(tipLamports, "tipLamports", { min: 0n });
      if (landed && obsTip > 0n) {
        existing.tipFloorLamports = (7n * existing.tipFloorLamports + obsTip) / 8n;
        if (existing.p75TipLamports < existing.tipFloorLamports) {
          existing.p75TipLamports = existing.tipFloorLamports;
        }
      }
    }
    existing.updatedAtNs = observedAtNs;
    return {
      leaderPubkey: pubkey,
      landingRateBps: existing.landingRateBps,
      tipFloorLamports: existing.tipFloorLamports,
      p75TipLamports: existing.p75TipLamports,
      observations: existing.observations,
    };
  }

  /**
   * Anchors local monotonic `process.hrtime.bigint()` timestamp for the start of `slot`.
   */
  markSlotStart(slot, startNs = null) {
    enforceControllerDisarmed(this.#env);
    const s = toStrictBigInt(slot, "slot", { min: 1n });
    const ts = startNs === null ? this.readMonotonicNs() : toStrictBigInt(startNs, "startNs", { min: 0n });
    if (startNs !== null) {
      if (ts < this.#lastMonotonicNs) {
        throw new MonotonicClockError(
          `markSlotStart timestamp regressed (${ts} < ${this.#lastMonotonicNs})`,
        );
      }
      this.#lastMonotonicNs = ts;
    }
    const existing = this.#slotStartNs.get(s);
    if (existing !== undefined) return { slot: s, startNs: existing };
    const previous = this.#latestSlotStart;
    if (previous === null || s > previous.slot) {
      if (previous !== null && s === previous.slot + 1n) {
        const duration = (ts - previous.startNs) / NS_PER_MS;
        if (duration >= 200n && duration <= 400n) this.#observedSlotDurationMs = duration;
      }
      this.#latestSlotStart = { slot: s, startNs: ts };
    }
    this.#slotStartNs.set(s, ts);
    this.#pruneMapOldest(this.#slotStartNs, this.#maxTrackedSlots);
    return { slot: s, startNs: ts };
  }

  /**
   * Computes elapsed milliseconds into `slot` using local monotonic `process.hrtime.bigint()`.
   */
  measureSlotElapsedMs(slot) {
    const s = toStrictBigInt(slot, "slot", { min: 1n });
    const startNs = this.#slotStartNs.get(s);
    if (startNs === undefined) {
      return { ok: false, reason: "MISSING_SLOT_PHASE_TIMING", slotElapsedMs: null };
    }
    const nowNs = this.readMonotonicNs();
    if (nowNs < startNs) {
      throw new MonotonicClockError(`Monotonic clock regressed below slotStartNs (${nowNs} < ${startNs})`);
    }
    const elapsedMs = (nowNs - startNs) / NS_PER_MS;
    return { ok: true, reason: "OK", slotElapsedMs: elapsedMs, startNs, nowNs };
  }

  /**
   * Records observed compute-unit priority fee (`microLamportsPerCu`) for a specific
   * write-locked account (e.g. a contested CLMM/DLMM pool account).
   */
  recordAccountContention(accountPubkey, cuPriceMicroLamports, { slot = null } = {}) {
    enforceControllerDisarmed(this.#env);
    const pubkey = sanitizePubkey(accountPubkey, "accountPubkey");
    const price = toStrictBigInt(cuPriceMicroLamports, "cuPriceMicroLamports", { min: 0n });
    const sampleSlot = slot === null ? null : toStrictBigInt(slot, "slot", { min: 1n });
    const observedAtNs = this.readMonotonicNs();

    let ring = this.#hotAccounts.get(pubkey);
    if (!ring) {
      ring = [];
      this.#hotAccounts.set(pubkey, ring);
    } else {
      // Touch LRU order
      this.#hotAccounts.delete(pubkey);
      this.#hotAccounts.set(pubkey, ring);
    }
    ring.push({ slot: sampleSlot, cuPriceMicroLamports: price, observedAtNs });
    while (ring.length > this.#maxSamplesPerAccount) {
      ring.shift();
    }
    this.#pruneMapOldest(this.#hotAccounts, this.#maxTrackedAccounts);
    return { ok: true, accountPubkey: pubkey, sampleCount: ring.length };
  }

  /**
   * Estimates the hot-account write-lock CU price floor across a transaction's writable accounts.
   * Scales to the **bottleneck** locked account instead of global network medians.
   */
  estimateHotAccountCuPrice(
    writeLockAccounts = [],
    {
      currentSlot = null,
      maxSampleSlotLag = DEFAULT_MAX_ACCOUNT_SAMPLE_LAG_SLOTS,
      percentileBps = DEFAULT_HOT_ACCOUNT_PERCENTILE_BPS,
      contentionMarkupBps = DEFAULT_CONTENTION_MARKUP_BPS,
      minCuPriceMicroLamports = 0n,
      maxCuPriceMicroLamports = null,
    } = {},
  ) {
    enforceControllerDisarmed(this.#env);
    if (!Array.isArray(writeLockAccounts)) {
      throw new TypeError("writeLockAccounts must be an array");
    }
    assertNoDriftReference(writeLockAccounts, "writeLockAccounts");

    const curSlot = currentSlot === null ? null : toStrictBigInt(currentSlot, "currentSlot", { min: 1n });
    const maxLag = toStrictBigInt(maxSampleSlotLag, "maxSampleSlotLag", { min: 0n });
    const pBps = toStrictBigInt(percentileBps, "percentileBps", { min: 0n, max: BPS });
    const markupBps = toStrictBigInt(contentionMarkupBps, "contentionMarkupBps", { min: 0n, max: 50_000n });
    const minCu = toStrictBigInt(minCuPriceMicroLamports, "minCuPriceMicroLamports", { min: 0n });
    const maxCu =
      maxCuPriceMicroLamports === null
        ? null
        : toStrictBigInt(maxCuPriceMicroLamports, "maxCuPriceMicroLamports", { min: minCu });

    let bottleneckAccount = null;
    let bottleneckCuPriceMicroLamports = 0n;
    let hotAccountCount = 0;
    let staleAccountCount = 0;
    const perAccount = [];

    for (const rawAcct of writeLockAccounts) {
      const acct = sanitizePubkey(rawAcct, "writeLockAccount");
      const samples = this.#hotAccounts.get(acct);
      if (!samples || samples.length === 0) {
        perAccount.push({ account: acct, cuPriceMicroLamports: 0n, freshSamples: 0 });
        continue;
      }
      const freshPrices = [];
      for (const s of samples) {
        if (curSlot !== null && s.slot !== null) {
          const check = checkSlotFreshness({
            dataSlot: s.slot,
            currentSlot: curSlot,
            maxSlotLag: maxLag,
            label: "hotAccountSlot",
          });
          if (!check.ok) continue;
        }
        freshPrices.push(s.cuPriceMicroLamports);
      }
      if (freshPrices.length === 0) {
        staleAccountCount += 1;
        perAccount.push({ account: acct, cuPriceMicroLamports: 0n, freshSamples: 0, stale: true });
        continue;
      }
      const acctP = bigIntPercentile(freshPrices, pBps);
      if (acctP > 0n) hotAccountCount += 1;
      perAccount.push({ account: acct, cuPriceMicroLamports: acctP, freshSamples: freshPrices.length });
      if (acctP > bottleneckCuPriceMicroLamports) {
        bottleneckCuPriceMicroLamports = acctP;
        bottleneckAccount = acct;
      }
    }

    // Extra 5% concurrency buffer per additional hot write-locked account beyond the first (capped at +25%)
    const multiLockExtraBps =
      hotAccountCount > 1 ? minBigInt(2_500n, BigInt(hotAccountCount - 1) * 500n) : 0n;
    const effectiveMarkupBps = markupBps + multiLockExtraBps;

    let recommendedCuPriceMicroLamports = maxBigInt(
      minCu,
      mulDivUp(bottleneckCuPriceMicroLamports, BPS + effectiveMarkupBps, BPS),
    );
    if (maxCu !== null && recommendedCuPriceMicroLamports > maxCu) {
      recommendedCuPriceMicroLamports = maxCu;
    }

    return {
      bottleneckAccount,
      bottleneckCuPriceMicroLamports,
      recommendedCuPriceMicroLamports,
      hotAccountCount,
      staleAccountCount,
      effectiveMarkupBps,
      perAccount,
    };
  }

  /**
   * Looks up the effective validator profile for `slot`, blending schedule metadata with
   * live empirical `landingRateBps` updates if recorded.
   */
  getSlotLeader(slot) {
    const s = toStrictBigInt(slot, "slot", { min: 1n });
    const scheduled = this.#slotSchedule.get(s);
    if (!scheduled) return null;
    const liveProfile = this.#validatorProfiles.get(scheduled.leaderPubkey);
    return Object.freeze({
      slot: scheduled.slot,
      leaderPubkey: scheduled.leaderPubkey,
      jitoBamEnabled: scheduled.jitoBamEnabled,
      landingRateBps:
        liveProfile && liveProfile.observations > 0
          ? liveProfile.landingRateBps
          : scheduled.landingRateBps,
      tipFloorLamports:
        liveProfile && liveProfile.observations > 0
          ? maxBigInt(scheduled.tipFloorLamports, liveProfile.tipFloorLamports)
          : scheduled.tipFloorLamports,
      p75TipLamports:
        liveProfile && liveProfile.observations > 0
          ? maxBigInt(scheduled.p75TipLamports, liveProfile.p75TipLamports)
          : scheduled.p75TipLamports,
    });
  }

  /**
   * Solves exact `BigInt` Expected-Value optimal `(cuPriceMicroLamports, optimalTipLamports)`
   * for a candidate Solana arbitrage / liquidation transaction on target `slot`.
   */
  optimizeBid({
    slot,
    grossProfitLamports,
    computeUnits,
    signatureCount = 1n,
    writeLockAccounts = [],
    programs = [],
    protocol = null,
    venue = null,
    routeMode = ROUTE_MODES.JITO_BAM,
    slotElapsedMs = null,
    failedLandingCostLamports = 0n,
    maxTipShareBps = DEFAULT_MAX_TIP_SHARE_BPS,
    minNetProfitLamports = DEFAULT_MIN_NET_PROFIT_LAMPORTS,
    minTipLamports = DEFAULT_MIN_TIP_LAMPORTS,
    minCuPriceMicroLamports = 0n,
    maxCuPriceMicroLamports = null,
    fixedCuPriceMicroLamports = null,
    maxSampleSlotLag = DEFAULT_MAX_ACCOUNT_SAMPLE_LAG_SLOTS,
    tipAccountSeed = 0n,
  } = {}) {
    enforceControllerDisarmed(this.#env);
    const evalStartNs = this.readMonotonicNs();

    const makeReject = (reason, detail, extra = {}) => {
      this.#recordRejection(reason);
      const evalLatencyUs = (this.readMonotonicNs() - evalStartNs) / 1_000n;
      const out = {
        executable: false,
        reason,
        detail: scrubTelemetryText(detail),
        routeMode: String(routeMode || ROUTE_MODES.JITO_BAM),
        armed: false,
        liveBroadcastCapable: false,
        maxCuLimit: MAX_CU_LIMIT,
        optimalTipLamports: 0n,
        optimalCuPriceMicroLamports: 0n,
        baseFeeLamports: 0n,
        cuFeeLamports: 0n,
        totalFeeLamports: 0n,
        landingProbBps: 0n,
        netProfitIfLandedLamports: 0n,
        expectedValueLamports: 0n,
        effectiveTipShareBps: 0n,
        jitoTipAccount: null,
        evalLatencyUs,
        ...extra,
      };
      this.#lastDecisionSummary = {
        executable: false,
        reason,
        slot: extra.slot != null ? extra.slot.toString() : null,
        expectedValueLamports: "0",
        optimalTipLamports: "0",
        optimalCuPriceMicroLamports: "0",
        evalLatencyUs: evalLatencyUs.toString(),
      };
      return out;
    };

    // 1. Fail-closed Drift blocklist across protocol, venue, programs, and writeLockAccounts
    try {
      assertNoDriftReference([protocol, venue], "protocol");
      if (Array.isArray(programs)) assertNoDriftReference(programs, "programs");
      if (Array.isArray(writeLockAccounts)) assertNoDriftReference(writeLockAccounts, "writeLockAccounts");
    } catch (err) {
      if (err instanceof BlockedProtocolError) {
        return makeReject("BLOCKED_PROTOCOL_DRIFT", err.message);
      }
      return makeReject("INVALID_PROTOCOL_INPUT", errText(err, 180));
    }

    // 2. Validate routeMode
    const mode = String(routeMode || ROUTE_MODES.JITO_BAM).toLowerCase();
    if (
      mode !== ROUTE_MODES.JITO_BAM &&
      mode !== ROUTE_MODES.JITO_BUNDLE &&
      mode !== ROUTE_MODES.TPU_DIRECT
    ) {
      return makeReject("INVALID_ROUTE_MODE", `Unsupported routeMode: ${mode}`);
    }

    // 3. Strict BigInt input validation
    let targetSlot;
    let gross;
    let cu;
    let sigs;
    let failCost;
    let maxShareBp;
    let minNetProfit;
    let minTip;
    let minCuPrice;
    let maxCuPrice;
    let fixedCuPrice;
    try {
      targetSlot = toStrictBigInt(slot, "slot", { min: 1n });
      gross = toStrictBigInt(grossProfitLamports, "grossProfitLamports");
      cu = toStrictBigInt(computeUnits, "computeUnits", { min: 1n });
      sigs = toStrictBigInt(signatureCount, "signatureCount", { min: 1n, max: 16n });
      failCost = toStrictBigInt(failedLandingCostLamports, "failedLandingCostLamports", { min: 0n });
      maxShareBp = toStrictBigInt(maxTipShareBps, "maxTipShareBps", {
        min: 1n,
        max: HARD_MAX_TIP_SHARE_BPS,
      });
      minNetProfit = toStrictBigInt(minNetProfitLamports, "minNetProfitLamports", { min: 1n });
      minTip = toStrictBigInt(minTipLamports, "minTipLamports", {
        min: mode === ROUTE_MODES.TPU_DIRECT ? 0n : JITO_MIN_TIP_LAMPORTS,
      });
      minCuPrice = toStrictBigInt(minCuPriceMicroLamports, "minCuPriceMicroLamports", { min: 0n });
      maxCuPrice =
        maxCuPriceMicroLamports === null
          ? null
          : toStrictBigInt(maxCuPriceMicroLamports, "maxCuPriceMicroLamports", { min: minCuPrice });
      fixedCuPrice =
        fixedCuPriceMicroLamports === null
          ? null
          : toStrictBigInt(fixedCuPriceMicroLamports, "fixedCuPriceMicroLamports", { min: 0n });
    } catch (err) {
      return makeReject("INVALID_NUMERIC_INPUT", errText(err, 180));
    }

    // 4. Hard CU cap (1_400_000n)
    if (cu > MAX_CU_LIMIT) {
      return makeReject(
        "CU_LIMIT_EXCEEDED",
        `computeUnits (${cu}) exceeds Solana tx max CU limit (${MAX_CU_LIMIT})`,
        { slot: targetSlot, computeUnits: cu },
      );
    }

    if (gross <= 0n) {
      return makeReject(
        "NON_POSITIVE_GROSS_PROFIT",
        `grossProfitLamports (${gross}) must be > 0`,
        { slot: targetSlot, grossProfitLamports: gross },
      );
    }

    // 5. Leader schedule lookup & Jito BAM gate
    const leader = this.getSlotLeader(targetSlot);
    if (!leader) {
      return makeReject(
        "UNKNOWN_SLOT_LEADER",
        `No scheduled validator known for slot ${targetSlot}`,
        { slot: targetSlot },
      );
    }
    if (isBlockedProtocol(leader.leaderPubkey)) {
      return makeReject("BLOCKED_PROTOCOL_DRIFT", "Leader pubkey matches blocked protocol", {
        slot: targetSlot,
      });
    }
    if ((mode === ROUTE_MODES.JITO_BAM || mode === ROUTE_MODES.JITO_BUNDLE) && !leader.jitoBamEnabled) {
      return makeReject(
        "NON_JITO_LEADER",
        `Slot ${targetSlot} leader ${leader.leaderPubkey} does not run Jito BAM/Block Engine`,
        { slot: targetSlot, leaderPubkey: leader.leaderPubkey, jitoBamEnabled: false },
      );
    }

    // 6. Local monotonic slot-phase timing (never uncalibrated wall clock)
    let elapsedMs;
    if (slotElapsedMs !== null) {
      try {
        elapsedMs = toStrictBigInt(slotElapsedMs, "slotElapsedMs", { min: 0n });
      } catch (err) {
        return makeReject("INVALID_SLOT_PHASE", errText(err, 160), { slot: targetSlot });
      }
    } else {
      const measured = this.measureSlotElapsedMs(targetSlot);
      if (!measured.ok) {
        return makeReject(measured.reason, `Slot ${targetSlot} has no local hrtime start anchor`, {
          slot: targetSlot,
        });
      }
      elapsedMs = measured.slotElapsedMs;
    }

    const slotDurationMs = this.#observedSlotDurationMs ?? this.#slotDurationMs;
    const phaseInfo = computeSlotPhaseLandingBps(elapsedMs, {
      slotDurationMs,
      bamAuctionWindowMs: minBigInt(this.#bamAuctionWindowMs, slotDurationMs),
      applyBamTickHaircut: mode === ROUTE_MODES.JITO_BAM,
    });
    if (!phaseInfo.ok || phaseInfo.phaseBps === 0n) {
      return makeReject(
        "SLOT_PHASE_EXPIRED",
        `slotElapsedMs (${elapsedMs}ms) exceeds slot duration (${slotDurationMs}ms)`,
        { slot: targetSlot, slotElapsedMs: elapsedMs },
      );
    }

    // 7. Hot-account write-lock CU contention analysis
    let contention;
    try {
      contention = this.estimateHotAccountCuPrice(writeLockAccounts, {
        currentSlot: targetSlot,
        maxSampleSlotLag,
        minCuPriceMicroLamports: minCuPrice,
        maxCuPriceMicroLamports: maxCuPrice,
      });
    } catch (err) {
      if (err instanceof BlockedProtocolError) {
        return makeReject("BLOCKED_PROTOCOL_DRIFT", err.message, { slot: targetSlot });
      }
      return makeReject("INVALID_CONTENTION_INPUT", errText(err, 180), { slot: targetSlot });
    }

    // 8. Build deterministic candidate set of CU priority prices anchored to hot locked accounts
    const cuPriceSet = new Set();
    if (fixedCuPrice !== null) {
      cuPriceSet.add(fixedCuPrice);
    } else if (contention.bottleneckCuPriceMicroLamports === 0n) {
      cuPriceSet.add(minCuPrice);
    } else {
      for (const multBps of CU_SCALING_MULTIPLIERS_BPS) {
        let cand = maxBigInt(
          minCuPrice,
          mulDivUp(contention.bottleneckCuPriceMicroLamports, multBps, BPS),
        );
        if (maxCuPrice !== null && cand > maxCuPrice) cand = maxCuPrice;
        cuPriceSet.add(cand);
      }
      cuPriceSet.add(contention.recommendedCuPriceMicroLamports);
    }

    const baseFeeLamports = sigs * BASE_SIGNATURE_FEE_LAMPORTS;
    let bestPlan = null;
    let lastInfeasibleReason = "NEGATIVE_EV_AFTER_FEES";

    for (const candCuPrice of cuPriceSet) {
      const cuFeeLamports = computeCuFeeLamports(cu, candCuPrice);
      const totalTxFee = baseFeeLamports + cuFeeLamports;
      const preTipSurplus = gross - totalTxFee;

      if (preTipSurplus <= 0n) {
        lastInfeasibleReason = "NEGATIVE_SURPLUS_AFTER_CU_FEES";
        continue;
      }

      const cuFactorBps = computeCuContentionFactorBps(
        candCuPrice,
        contention.bottleneckCuPriceMicroLamports,
      );

      if (mode === ROUTE_MODES.TPU_DIRECT) {
        // Direct TPU path: no Jito tip; failed tx burns tx fees + failedLandingCost
        const landingProbBps = computeLandingProbabilityBps({
          leaderLandingRateBps: leader.landingRateBps,
          phaseBps: phaseInfo.phaseBps,
          tipFactorBps: PROB_BPS,
          cuFactorBps,
        });
        const effectiveFailCost = failCost + totalTxFee;
        const ev = computeExpectedValueLamports({
          landingProbBps,
          grossProfitLamports: gross,
          tipLamports: 0n,
          baseFeeLamports,
          cuFeeLamports,
          failedLandingCostLamports: effectiveFailCost,
        });
        if (ev.netIfLandedLamports < minNetProfit) {
          lastInfeasibleReason = "BELOW_MIN_NET_PROFIT";
          continue;
        }
        if (ev.expectedValueLamports <= 0n) {
          lastInfeasibleReason = "NON_POSITIVE_EXPECTED_VALUE";
          continue;
        }
        const plan = {
          cuPriceMicroLamports: candCuPrice,
          cuFeeLamports,
          cuFactorBps,
          preTipSurplusLamports: preTipSurplus,
          tipLamports: 0n,
          tipFactorBps: PROB_BPS,
          landingProbBps,
          netIfLandedLamports: ev.netIfLandedLamports,
          expectedValueLamports: ev.expectedValueLamports,
          evNumerator: ev.evNumerator,
          effectiveTipShareBps: 0n,
        };
        if (
          bestPlan === null ||
          plan.evNumerator > bestPlan.evNumerator ||
          (plan.evNumerator === bestPlan.evNumerator &&
            plan.cuFeeLamports < bestPlan.cuFeeLamports)
        ) {
          bestPlan = plan;
        }
        continue;
      }

      // Jito BAM / Bundle path: enforce tip share cap AND minimum net profit floor
      const maxTipByShare = mulDivDown(preTipSurplus, maxShareBp, BPS);
      const maxTipByProfit = preTipSurplus - minNetProfit;
      if (maxTipByProfit < minTip) {
        lastInfeasibleReason = "BELOW_MIN_NET_PROFIT";
        continue;
      }
      if (maxTipByShare < minTip) {
        lastInfeasibleReason = "TIP_SHARE_CAP_BELOW_MIN_TIP";
        continue;
      }
      const tipHigh = minBigInt(maxTipByShare, maxTipByProfit);
      const solved = solveOptimalTipForSurplus({
        grossProfitLamports: gross,
        baseFeeLamports,
        cuFeeLamports,
        leaderLandingRateBps: leader.landingRateBps,
        phaseBps: phaseInfo.phaseBps,
        cuFactorBps,
        tipFloorLamports: leader.tipFloorLamports,
        p75TipLamports: leader.p75TipLamports,
        failedLandingCostLamports: failCost,
        tipLowLamports: minTip,
        tipHighLamports: tipHigh,
      });

      if (!solved || solved.expectedValueLamports <= 0n) {
        lastInfeasibleReason = "NON_POSITIVE_EXPECTED_VALUE";
        continue;
      }
      if (solved.netIfLandedLamports < minNetProfit) {
        lastInfeasibleReason = "BELOW_MIN_NET_PROFIT";
        continue;
      }
      const effectiveTipShareBps = mulDivUp(solved.tipLamports, BPS, preTipSurplus);
      if (effectiveTipShareBps > maxShareBp) {
        lastInfeasibleReason = "TIP_SHARE_CAP_EXCEEDED";
        continue;
      }

      const plan = {
        cuPriceMicroLamports: candCuPrice,
        cuFeeLamports,
        cuFactorBps,
        preTipSurplusLamports: preTipSurplus,
        tipLamports: solved.tipLamports,
        tipFactorBps: solved.tipFactorBps,
        landingProbBps: solved.landingProbBps,
        netIfLandedLamports: solved.netIfLandedLamports,
        expectedValueLamports: solved.expectedValueLamports,
        evNumerator: solved.evNumerator,
        effectiveTipShareBps,
      };
      if (
        bestPlan === null ||
        plan.evNumerator > bestPlan.evNumerator ||
        (plan.evNumerator === bestPlan.evNumerator &&
          plan.tipLamports + plan.cuFeeLamports < bestPlan.tipLamports + bestPlan.cuFeeLamports)
      ) {
        bestPlan = plan;
      }
    }

    if (!bestPlan) {
      return makeReject(
        lastInfeasibleReason,
        `No feasible EV-positive (cuPrice, tip) satisfies safety caps on slot ${targetSlot}`,
        {
          slot: targetSlot,
          leaderPubkey: leader.leaderPubkey,
          slotElapsedMs: elapsedMs,
          bottleneckAccount: contention.bottleneckAccount,
          bottleneckCuPriceMicroLamports: contention.bottleneckCuPriceMicroLamports,
        },
      );
    }

    const totalFeeLamports = baseFeeLamports + bestPlan.cuFeeLamports + bestPlan.tipLamports;
    const jitoTipAccount =
      mode === ROUTE_MODES.TPU_DIRECT ? null : selectJitoTipAccount(toStrictBigInt(tipAccountSeed, "tipAccountSeed", { min: 0n }) + targetSlot);

    this.#counters.decisionsTotal += 1;
    this.#counters.approvedCount += 1;
    const evalLatencyUs = (this.readMonotonicNs() - evalStartNs) / 1_000n;

    this.#lastDecisionSummary = {
      executable: true,
      reason: "OK",
      slot: targetSlot.toString(),
      leaderPubkey: scrubTelemetryText(leader.leaderPubkey),
      routeMode: mode,
      optimalTipLamports: bestPlan.tipLamports.toString(),
      optimalCuPriceMicroLamports: bestPlan.cuPriceMicroLamports.toString(),
      landingProbBps: bestPlan.landingProbBps.toString(),
      netProfitIfLandedLamports: bestPlan.netIfLandedLamports.toString(),
      expectedValueLamports: bestPlan.expectedValueLamports.toString(),
      evalLatencyUs: evalLatencyUs.toString(),
    };

    return {
      executable: true,
      reason: "OK",
      detail: "Exact BigInt EV-optimal leader tip and hot-account CU priority fee verified",
      armed: false,
      liveBroadcastCapable: false,
      routeMode: mode,
      slot: targetSlot,
      leaderPubkey: leader.leaderPubkey,
      jitoBamEnabled: leader.jitoBamEnabled,
      slotElapsedMs: elapsedMs,
      bamAuctionRound: phaseInfo.bamAuctionRound,
      bamWindowRemainingMs: phaseInfo.bamWindowRemainingMs,
      phaseBps: phaseInfo.phaseBps,
      computeUnits: cu,
      maxCuLimit: MAX_CU_LIMIT,
      signatureCount: sigs,
      bottleneckAccount: contention.bottleneckAccount,
      bottleneckCuPriceMicroLamports: contention.bottleneckCuPriceMicroLamports,
      hotAccountCount: contention.hotAccountCount,
      optimalCuPriceMicroLamports: bestPlan.cuPriceMicroLamports,
      baseFeeLamports,
      cuFeeLamports: bestPlan.cuFeeLamports,
      grossProfitLamports: gross,
      preTipSurplusLamports: bestPlan.preTipSurplusLamports,
      optimalTipLamports: bestPlan.tipLamports,
      optimalTipSol: formatLamportsAsSol(bestPlan.tipLamports),
      totalFeeLamports,
      effectiveTipShareBps: bestPlan.effectiveTipShareBps,
      maxTipShareBps: maxShareBp,
      tipFactorBps: bestPlan.tipFactorBps,
      cuFactorBps: bestPlan.cuFactorBps,
      landingProbBps: bestPlan.landingProbBps,
      failedLandingCostLamports: failCost,
      netProfitIfLandedLamports: bestPlan.netIfLandedLamports,
      netProfitIfLandedSol: formatLamportsAsSol(bestPlan.netIfLandedLamports),
      expectedValueLamports: bestPlan.expectedValueLamports,
      expectedValueSol: formatLamportsAsSol(bestPlan.expectedValueLamports),
      minNetProfitLamports: minNetProfit,
      jitoTipAccount,
      evalLatencyUs,
    };
  }

  /**
   * Builds a deterministic, JSON-safe, secret-free telemetry snapshot for Control Center v21.12.0.
   */
  buildTelemetrySnapshot({ maxTopHotAccounts = 8 } = {}) {
    enforceControllerDisarmed(this.#env);
    const nowNs = this.readMonotonicNs();
    const uptimeMs = (nowNs - this.#startNs) / NS_PER_MS;

    let jitoBamLeaderCount = 0;
    for (const entry of this.#slotSchedule.values()) {
      if (entry.jitoBamEnabled) jitoBamLeaderCount += 1;
    }

    const hotSummaries = [];
    for (const [acct, samples] of this.#hotAccounts.entries()) {
      const prices = samples.map((s) => s.cuPriceMicroLamports);
      const p75 = bigIntPercentile(prices, DEFAULT_HOT_ACCOUNT_PERCENTILE_BPS);
      hotSummaries.push({
        account: scrubTelemetryText(acct),
        p75CuPriceMicroLamports: p75.toString(),
        sampleCount: samples.length,
      });
    }
    hotSummaries.sort((a, b) => {
      const pa = BigInt(a.p75CuPriceMicroLamports);
      const pb = BigInt(b.p75CuPriceMicroLamports);
      if (pa !== pb) return pa > pb ? -1 : 1;
      return a.account < b.account ? -1 : a.account > b.account ? 1 : 0;
    });

    const rejectionsSorted = {};
    for (const k of Object.keys(this.#counters.rejectionsByReason).sort()) {
      rejectionsSorted[scrubTelemetryText(k)] = this.#counters.rejectionsByReason[k];
    }

    return {
      schema: TELEMETRY_SCHEMA,
      controlCenterVersion: CONTROL_CENTER_TARGET_VERSION,
      armed: false,
      liveBroadcastCapable: false,
      driftBlocked: true,
      clockSource: "process.hrtime.bigint",
      slotDurationMs: (this.#observedSlotDurationMs ?? this.#slotDurationMs).toString(),
      bamAuctionWindowMs: this.#bamAuctionWindowMs.toString(),
      maxCuLimit: MAX_CU_LIMIT.toString(),
      monotonicUptimeMs: uptimeMs.toString(),
      trackedSlots: this.#slotSchedule.size,
      jitoBamLeaderCount,
      trackedValidators: this.#validatorProfiles.size,
      trackedHotAccounts: this.#hotAccounts.size,
      topHotAccounts: hotSummaries.slice(0, Math.max(0, Math.trunc(maxTopHotAccounts))),
      counters: {
        decisionsTotal: this.#counters.decisionsTotal,
        approvedCount: this.#counters.approvedCount,
        rejectedCount: this.#counters.rejectedCount,
        driftBlockedCount: this.#counters.driftBlockedCount,
        nonJitoLeaderRefusals: this.#counters.nonJitoLeaderRefusals,
        cuCapRefusals: this.#counters.cuCapRefusals,
        rejectionsByReason: rejectionsSorted,
      },
      lastDecision: this.#lastDecisionSummary ? { ...this.#lastDecisionSummary } : null,
    };
  }
}
