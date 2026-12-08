/**
 * APEX Wave 18-A — Uniswap V4 Singleton `PoolManager.unlock()` Zero-Fee Flash-Accounting
 * & Dynamic-Fee Hook Multi-Hop Arbitrage Scanner (Pure Lane A).
 *
 * Implements exact BigInt math matching `apex/univ4_and_fluid_flash_engine.py`:
 *   1. EIP-1153 transient-storage (`TSTORE`/`TLOAD`) currency-delta netting across `take()`,
 *      `swap()`, and `settle()` legs inside `unlockCallback()` with 0 bp flash accounting.
 *   2. Fail-closed currency-delta invariant verification (`delta0 === 0n && delta1 === 0n` and
 *      all intermediate currency deltas === 0n before `unlock()` returns).
 *   3. Uniswap V4 `LPFeeLibrary` dynamic-fee hook detection (`DYNAMIC_FEE_FLAG = 0x800000`,
 *      `OVERRIDE_FEE_FLAG = 0x400000`) and volatility-spike fee decay vs static-fee neighbors.
 *   4. Exact BigInt Möbius composition & global optimal flash sizing across pure V4 and hybrid
 *      V4 <-> V3 / Fluid neighbor cycles, costed with exact EIP-1559 gas.
 *
 * ZERO external dependencies; strictly read-only / dry-run planning only.
 */

import {
  BPS,
  FEE_PPM,
  MAX_UINT128,
  MAX_UINT160,
  MAX_UINT24,
  WAD,
  computeEip1559GasCost,
  decodeInt256At,
  decodeUint256At,
  encodeCall,
  formatBigIntDecimal,
  isValidBytes32,
  isqrt,
  minBigInt,
  mulDivDown,
  mulDivUp,
  padBytes32,
  toStrictBigInt,
} from "./rpc_safety.mjs";

/** Set ONLY by our quorum-pinned readers (univ4_hook_live_feed / runner hydration): the age bound the pin already met. */
export const PIN_MAX_TELEMETRY_AGE = Symbol("univ4.pinMaxTelemetryAgeMs");

// -----------------------------------------------------------------------------
// Uniswap V4 LPFeeLibrary & StateView Constants
// -----------------------------------------------------------------------------

export const LP_FEE_DYNAMIC_FLAG = 0x800000n; // 8388608n — LPFeeLibrary.DYNAMIC_FEE_FLAG
export const LP_FEE_OVERRIDE_FLAG = 0x400000n; // 4194304n — LPFeeLibrary.OVERRIDE_FEE_FLAG
export const LP_FEE_REMOVE_OVERRIDE_MASK = 0x3fffffn; // lower 22 bits of uint24
export const MAX_LP_FEE_PPM = 1_000_000n; // 100.0000% (valid swap fee must be strictly < 1_000_000n)
export const V4_FLASH_ACCOUNTING_FEE_BPS = 0n;

// StateView read-only selectors for Multicall3 probing
export const STATE_VIEW_GET_SLOT0_SELECTOR = "0xc815641c"; // getSlot0(bytes32)
export const STATE_VIEW_GET_LIQUIDITY_SELECTOR = "0xfa6793d5"; // getLiquidity(bytes32)

export const VALID_VENUES = Object.freeze(new Set(["univ4", "univ3", "fluid", "curve"]));

// High-precision inverse-liquidity scaling (10^54) so 1/L never truncates to 0 even at $100B depth
const INV_LIQ_SCALE = 10n ** 54n;
const INV_TO_WAD_RATIO = 10n ** 36n; // INV_LIQ_SCALE / WAD

export const DEFAULT_UNIV4_CONFIG = Object.freeze({
  minNetProfitUsdMicros: 1_500_000n, // $1.50
  minProfitDeltaWad: 10n ** 12n, // 0.000001 token
  maxTelemetryAgeMs: 15_000n,
  txBaseGasUnits: 28_000n,
  v4UnlockOverheadGas: 22_000n,
  v4PerHopSwapGas: 48_000n,
  v4TransientDeltaOpGas: 200n,
  v4SingleTakeGas: 28_000n,
  v3PerHopSwapGas: 115_000n,
  v3PerIntermediateTransferGas: 45_000n,
  v3FlashRepayTransferGas: 32_000n,
  externalTakeSettleGas: 62_000n, // extra ERC-20 take + settle when a hop leaves V4 singleton (V3/Fluid)
  fluidExternalSwapGas: 78_000n,
});

// -----------------------------------------------------------------------------
// Dynamic-Fee Hook Detection & Volatility-Spike Fee Decay Model
// -----------------------------------------------------------------------------

/**
 * Inspect a Uniswap V4 pool's `PoolKey.fee` and hook telemetry for dynamic-fee hook regimes.
 *
 * Models:
 *   - `LPFeeLibrary.DYNAMIC_FEE_FLAG` (`0x800000`) detection
 *   - `OVERRIDE_FEE_FLAG` (`0x400000`) masking on `beforeSwap` return fee
 *   - Exact BigInt exponential half-life fee decay after a volatility spike:
 *       `excess(age) = (peak - floor) / 2^(age / halfLife)` with exact linear intra-step decay
 *   - Comparison vs neighbor static-fee pool (`hookFeeLagPpm = neighborStaticFeePpm - effectiveFeePpm`)
 */
export function detectDynamicFeeHookRegime({
  poolKeyFee = 0n,
  baseLpFeePpm = 500n,
  beforeSwapFeePpm = null,
  afterSwapFeePpm = 0n,
  neighborStaticFeePpm = null,
  volatilitySpikeAgeBlocks = 0n,
  decayHalfLifeBlocks = 0n,
  peakFeePpm = null,
  floorFeePpm = null,
} = {}) {
  const keyFee = toStrictBigInt(poolKeyFee, "poolKeyFee", { min: 0n, max: MAX_UINT24 });
  const isDynamicFlagSet = (keyFee & LP_FEE_DYNAMIC_FLAG) !== 0n;
  const afterFee = toStrictBigInt(afterSwapFeePpm, "afterSwapFeePpm", { min: 0n, max: MAX_LP_FEE_PPM - 1n });

  let rawLpFee;
  let overrideFlagUsed = false;

  if (isDynamicFlagSet) {
    if (beforeSwapFeePpm === null || beforeSwapFeePpm === undefined) {
      throw new RangeError("dynamic-fee hook pool (0x800000) requires beforeSwapFeePpm");
    }
    const rawOverride = toStrictBigInt(beforeSwapFeePpm, "beforeSwapFeePpm", { min: 0n, max: MAX_UINT24 });
    overrideFlagUsed = (rawOverride & LP_FEE_OVERRIDE_FLAG) !== 0n;
    rawLpFee = rawOverride & LP_FEE_REMOVE_OVERRIDE_MASK;
  } else {
    if (beforeSwapFeePpm !== null && beforeSwapFeePpm !== undefined) {
      const checkBefore = toStrictBigInt(beforeSwapFeePpm, "beforeSwapFeePpm", { min: 0n, max: MAX_UINT24 });
      if ((checkBefore & LP_FEE_REMOVE_OVERRIDE_MASK) !== 0n) {
        throw new RangeError("static pool cannot specify non-zero beforeSwapFeePpm without 0x800000 dynamic flag");
      }
    }
    rawLpFee = keyFee > 0n ? keyFee : toStrictBigInt(baseLpFeePpm, "baseLpFeePpm", { min: 0n, max: MAX_LP_FEE_PPM - 1n });
  }

  if (rawLpFee >= MAX_LP_FEE_PPM) {
    throw new RangeError(`effective LP fee ppm (${rawLpFee}) must be strictly < ${MAX_LP_FEE_PPM}`);
  }
  const totalEffectiveFeePpm = rawLpFee + afterFee;
  if (totalEffectiveFeePpm >= MAX_LP_FEE_PPM) {
    throw new RangeError(`total effective fee ppm (${totalEffectiveFeePpm}) must be strictly < ${MAX_LP_FEE_PPM}`);
  }

  const spikeAge = toStrictBigInt(volatilitySpikeAgeBlocks, "volatilitySpikeAgeBlocks", { min: 0n });
  const halfLife = toStrictBigInt(decayHalfLifeBlocks, "decayHalfLifeBlocks", { min: 0n });

  let expectedDecayedFeePpm = rawLpFee;
  let decayProgressBps = 0n;
  if (isDynamicFlagSet && peakFeePpm !== null && floorFeePpm !== null) {
    const peak = toStrictBigInt(peakFeePpm, "peakFeePpm", { min: 0n, max: MAX_LP_FEE_PPM - 1n });
    const floor = toStrictBigInt(floorFeePpm, "floorFeePpm", { min: 0n, max: peak });
    const span = peak - floor;
    if (span === 0n || halfLife === 0n) {
      expectedDecayedFeePpm = floor;
      decayProgressBps = BPS;
    } else {
      const fullHalvings = spikeAge / halfLife;
      const rem = spikeAge % halfLife;
      const excessAtStep = fullHalvings >= 64n ? 0n : span >> fullHalvings;
      const nextExcess = excessAtStep >> 1n;
      const interpDrop = mulDivDown(excessAtStep - nextExcess, rem, halfLife);
      const remainingExcess = excessAtStep - interpDrop;
      expectedDecayedFeePpm = floor + remainingExcess;
      decayProgressBps = mulDivDown(span - remainingExcess, BPS, span);
    }
  }

  let neighborFee = null;
  let hookFeeLagPpm = 0n;
  if (neighborStaticFeePpm !== null && neighborStaticFeePpm !== undefined) {
    neighborFee = toStrictBigInt(neighborStaticFeePpm, "neighborStaticFeePpm", {
      min: 0n,
      max: MAX_LP_FEE_PPM - 1n,
    });
    hookFeeLagPpm = neighborFee - totalEffectiveFeePpm;
  }

  let regime = "STATIC";
  if (isDynamicFlagSet) {
    const floorCmp = floorFeePpm !== null ? toStrictBigInt(floorFeePpm, "floorFeePpm", { min: 0n }) : rawLpFee;
    if (hookFeeLagPpm > 0n) {
      regime = "DYNAMIC_UNDERCUT_LAG";
    } else if (rawLpFee > floorCmp && spikeAge === 0n) {
      regime = "DYNAMIC_SPIKE_ELEVATED";
    } else if (rawLpFee > floorCmp && spikeAge > 0n) {
      regime = "DYNAMIC_DECAYING";
    } else {
      regime = "DYNAMIC_FLOOR_SETTLED";
    }
  }

  return {
    isDynamicFeeHook: isDynamicFlagSet,
    overrideFlagUsed,
    poolKeyFee: keyFee,
    effectiveLpFeePpm: rawLpFee,
    afterSwapFeePpm: afterFee,
    totalEffectiveFeePpm,
    effectiveFeeBps: totalEffectiveFeePpm / 100n,
    expectedDecayedFeePpm,
    decayProgressBps,
    neighborStaticFeePpm: neighborFee,
    hookFeeLagPpm,
    hookFeeLagBps: hookFeeLagPpm / 100n,
    volatilitySpikeAgeBlocks: spikeAge,
    regime,
  };
}

// -----------------------------------------------------------------------------
// Exact BigInt Currency-Delta Netting & Flash-Accounting Invariant Verifier
// -----------------------------------------------------------------------------

/**
 * Direct two-currency flash-accounting zero-delta check (`delta0 === 0n && delta1 === 0n`).
 * Fails closed on any non-BigInt or non-zero residual delta.
 */
export function verifyTwoCurrencyZeroDelta({ delta0, delta1 }) {
  if (typeof delta0 !== "bigint" || typeof delta1 !== "bigint") {
    return {
      invariantPassed: false,
      delta0: null,
      delta1: null,
      reason: "NON_BIGINT_DELTA",
    };
  }
  const ok = delta0 === 0n && delta1 === 0n;
  return {
    invariantPassed: ok,
    delta0,
    delta1,
    reason: ok ? null : "NONZERO_FLASH_ACCOUNTING_DELTA",
  };
}

/**
 * Replay a sequence of `PoolManager.unlock()` operations (`swap`, `take`, `settle`) and enforce
 * the Uniswap V4 `NonzeroDeltaCount == 0` flash-accounting invariant across EVERY currency.
 *
 * Sign convention (Uniswap V4 PoolManager CurrencyDelta):
 *   - `swap({ tokenIn, tokenOut, amountIn, amountOut })`:
 *       delta[tokenIn]  -= amountIn  (caller owes PoolManager input)
 *       delta[tokenOut] += amountOut (PoolManager owes caller output)
 *   - `take({ token, amount })`:
 *       delta[token] -= amount (caller withdraws tokens from PoolManager)
 *   - `settle({ token, amount })`:
 *       delta[token] += amount (caller pays tokens into PoolManager)
 *
 * Every currency delta MUST equal exact `0n` at unlock exit. Fails closed otherwise!
 */
export function verifyUnlockDeltaInvariant(operations) {
  if (!Array.isArray(operations) || operations.length === 0) {
    return {
      invariantPassed: false,
      nonzeroDeltaCount: 1,
      nonzeroCurrencies: [],
      deltas: {},
      reason: "EMPTY_UNLOCK_OPERATIONS",
    };
  }

  const deltas = new Map();
  const addDelta = (token, change) => {
    if (typeof token !== "string" || !token.trim()) {
      throw new RangeError("unlock operation token must be a non-empty string");
    }
    deltas.set(token, (deltas.get(token) ?? 0n) + change);
  };

  for (let i = 0; i < operations.length; i++) {
    const op = operations[i];
    if (!op || typeof op !== "object") {
      return {
        invariantPassed: false,
        nonzeroDeltaCount: 1,
        nonzeroCurrencies: [],
        deltas: {},
        reason: `MALFORMED_OPERATION_AT_${i}`,
      };
    }
    if (op.type === "swap") {
      const amtIn = toStrictBigInt(op.amountIn, `op[${i}].amountIn`, { min: 0n });
      const amtOut = toStrictBigInt(op.amountOut, `op[${i}].amountOut`, { min: 0n });
      addDelta(op.tokenIn, -amtIn);
      addDelta(op.tokenOut, amtOut);
    } else if (op.type === "take") {
      const amt = toStrictBigInt(op.amount, `op[${i}].amount`, { min: 0n });
      addDelta(op.token, -amt);
    } else if (op.type === "settle") {
      const amt = toStrictBigInt(op.amount, `op[${i}].amount`, { min: 0n });
      addDelta(op.token, amt);
    } else {
      return {
        invariantPassed: false,
        nonzeroDeltaCount: 1,
        nonzeroCurrencies: [],
        deltas: {},
        reason: `UNKNOWN_UNLOCK_OP_${String(op.type)}`,
      };
    }
  }

  const nonzeroCurrencies = [];
  const deltasObj = {};
  for (const [token, delta] of deltas.entries()) {
    deltasObj[token] = delta;
    if (delta !== 0n) {
      nonzeroCurrencies.push({ token, delta });
    }
  }

  const invariantPassed = nonzeroCurrencies.length === 0;
  return {
    invariantPassed,
    nonzeroDeltaCount: nonzeroCurrencies.length,
    nonzeroCurrencies,
    deltas: deltasObj,
    reason: invariantPassed ? null : "UNSETTLED_CURRENCY_DELTA",
  };
}

// -----------------------------------------------------------------------------
// Hop Validation & Multi-Hop V4 <-> V3/Fluid Arbitrage Evaluator
// -----------------------------------------------------------------------------

function normalizeHop(raw, index) {
  if (!raw || typeof raw !== "object") {
    throw new TypeError(`hop[${index}] must be an object`);
  }
  const hopId = String(raw.hopId || "").trim();
  const poolId = String(raw.poolId || "").trim();
  const tokenIn = String(raw.tokenIn || "").trim();
  const tokenOut = String(raw.tokenOut || "").trim();
  const venue = String(raw.venue || "univ4").trim().toLowerCase();
  if (!hopId || !poolId || !tokenIn || !tokenOut) {
    throw new RangeError(`hop[${index}] requires hopId, poolId, tokenIn, tokenOut`);
  }
  if (tokenIn === tokenOut) {
    throw new RangeError(`hop[${index}] tokenIn and tokenOut must differ`);
  }
  if (!VALID_VENUES.has(venue)) {
    throw new RangeError(`hop[${index}] unsupported venue: ${venue}`);
  }

  const spotPriceWad = toStrictBigInt(raw.spotPriceWad, `hop[${index}].spotPriceWad`, { min: 1n });
  const poolLiquidityInWad = toStrictBigInt(raw.poolLiquidityInWad, `hop[${index}].poolLiquidityInWad`, {
    min: 1n,
  });
  const impactCoeffWad =
    raw.impactCoeffWad === undefined ? WAD : toStrictBigInt(raw.impactCoeffWad, `hop[${index}].impactCoeffWad`, { min: 1n });
  const beforeSwapGasOverhead = toStrictBigInt(raw.beforeSwapGasOverhead ?? 0n, `hop[${index}].beforeSwapGasOverhead`, {
    min: 0n,
    max: 2_000_000n,
  });
  const afterSwapGasOverhead = toStrictBigInt(raw.afterSwapGasOverhead ?? 0n, `hop[${index}].afterSwapGasOverhead`, {
    min: 0n,
    max: 2_000_000n,
  });

  // Resolve fee & dynamic-fee hook telemetry
  const poolKeyFee =
    raw.poolKeyFee !== undefined
      ? raw.poolKeyFee
      : raw.isDynamicFeeHook
        ? LP_FEE_DYNAMIC_FLAG
        : raw.baseLpFeePpm ?? (raw.baseLpFeeBps !== undefined ? toStrictBigInt(raw.baseLpFeeBps, "baseLpFeeBps", { min: 0n }) * 100n : 500n);

  const beforeSwapFeePpm =
    raw.beforeSwapFeePpm !== undefined
      ? raw.beforeSwapFeePpm
      : raw.beforeSwapFeeBps !== undefined
        ? toStrictBigInt(raw.beforeSwapFeeBps, "beforeSwapFeeBps", { min: 0n }) * 100n
        : null;

  const afterSwapFeePpm =
    raw.afterSwapFeePpm !== undefined
      ? raw.afterSwapFeePpm
      : raw.afterSwapFeeBps !== undefined
        ? toStrictBigInt(raw.afterSwapFeeBps, "afterSwapFeeBps", { min: 0n }) * 100n
        : 0n;

  const neighborStaticFeePpm =
    raw.neighborStaticFeePpm !== undefined
      ? raw.neighborStaticFeePpm
      : raw.neighborStaticFeeBps !== undefined
        ? toStrictBigInt(raw.neighborStaticFeeBps, "neighborStaticFeeBps", { min: 0n }) * 100n
        : null;

  const hookRegime = detectDynamicFeeHookRegime({
    poolKeyFee,
    baseLpFeePpm: raw.baseLpFeePpm ?? 500n,
    beforeSwapFeePpm,
    afterSwapFeePpm,
    neighborStaticFeePpm,
    volatilitySpikeAgeBlocks: raw.volatilitySpikeAgeBlocks ?? 0n,
    decayHalfLifeBlocks: raw.decayHalfLifeBlocks ?? 0n,
    peakFeePpm: raw.peakFeePpm ?? null,
    floorFeePpm: raw.floorFeePpm ?? null,
  });

  return {
    hopId,
    poolId,
    venue,
    tokenIn,
    tokenOut,
    spotPriceWad,
    poolLiquidityInWad,
    impactCoeffWad,
    beforeSwapGasOverhead,
    afterSwapGasOverhead,
    hookRegime,
    effectiveFeePpm: hookRegime.totalEffectiveFeePpm,
  };
}

/**
 * Evaluate a Uniswap V4 Singleton `PoolManager.unlock()` cyclic arbitrage opportunity
 * (pure V4 multi-hop or hybrid V4 <-> V3/Fluid neighbor cycle) in exact BigInt arithmetic.
 */
export function evaluateUniV4Cycle(opportunity, configOverrides = {}, nowMs = null) {
  if (!opportunity || typeof opportunity !== "object") {
    throw new TypeError("opportunity must be an object");
  }
  const cfg = { ...DEFAULT_UNIV4_CONFIG, ...configOverrides };
  const minNetProfitUsdMicros = toStrictBigInt(cfg.minNetProfitUsdMicros, "minNetProfitUsdMicros", { min: 1n });
  const minProfitDeltaWad = toStrictBigInt(cfg.minProfitDeltaWad, "minProfitDeltaWad", { min: 0n });
  // a row read at a quorum-pinned block carries the bound that session already enforced on the pin (#817), under a
  // module-private Symbol only our own quorum readers set (JSON / operator inputs cannot carry it, #817 review round 2);
  // it can only widen the configured bound up to that value, never shorten the checks below
  const cfgMaxAge = toStrictBigInt(cfg.maxTelemetryAgeMs, "maxTelemetryAgeMs", { min: 0n });
  const pinned = opportunity[PIN_MAX_TELEMETRY_AGE];
  const rowMaxAge = typeof pinned === "bigint" && pinned > 0n ? pinned : null;
  const maxTelemetryAgeMs = rowMaxAge !== null && rowMaxAge > cfgMaxAge ? rowMaxAge : cfgMaxAge;

  const opportunityId = String(opportunity.opportunityId || "").trim();
  const chain = String(opportunity.chain || "ethereum").trim().toLowerCase();
  const settlementToken = String(opportunity.settlementToken || "").trim();
  if (!opportunityId || !settlementToken) {
    throw new RangeError("opportunityId and settlementToken are required");
  }

  const settlementPriceUsdMicros = toStrictBigInt(
    opportunity.settlementTokenPriceUsdMicros,
    "settlementTokenPriceUsdMicros",
    { min: 1n },
  );
  const maxFlashAmountWad = toStrictBigInt(opportunity.maxFlashAmountWad, "maxFlashAmountWad", { min: 0n });
  const fixedInputAmountWad =
    opportunity.fixedInputAmountWad === undefined || opportunity.fixedInputAmountWad === null
      ? null
      : toStrictBigInt(opportunity.fixedInputAmountWad, "fixedInputAmountWad", { min: 0n });
  const timestampMs = toStrictBigInt(opportunity.timestampMs ?? 0n, "timestampMs", { min: 0n });
  const mevBribeUsdMicros = toStrictBigInt(opportunity.mevPriorityBribeUsdMicros ?? 0n, "mevPriorityBribeUsdMicros", {
    min: 0n,
  });

  if (!Array.isArray(opportunity.hops) || opportunity.hops.length < 2) {
    throw new RangeError("UniV4 singleton cycle requires at least 2 hops");
  }
  const hops = opportunity.hops.map((h, i) => normalizeHop(h, i));
  const seenHopIds = new Set();
  for (const h of hops) {
    if (seenHopIds.has(h.hopId)) throw new RangeError(`duplicate hopId: ${h.hopId}`);
    seenHopIds.add(h.hopId);
  }
  if (hops[0].tokenIn !== settlementToken) {
    throw new RangeError(`first hop tokenIn (${hops[0].tokenIn}) must equal settlementToken (${settlementToken})`);
  }
  if (hops[hops.length - 1].tokenOut !== settlementToken) {
    throw new RangeError(
      `last hop tokenOut (${hops[hops.length - 1].tokenOut}) must equal settlementToken (${settlementToken})`,
    );
  }
  for (let i = 0; i < hops.length - 1; i++) {
    if (hops[i].tokenOut !== hops[i + 1].tokenIn) {
      throw new RangeError(`non-contiguous hop chain at index ${i}: ${hops[i].tokenOut} != ${hops[i + 1].tokenIn}`);
    }
  }

  // Freshness check (fail closed on future or stale telemetry)
  let telemetryAgeMs = null;
  let freshnessErr = null;
  if (nowMs !== null && nowMs !== undefined) {
    const nowBig = toStrictBigInt(nowMs, "nowMs", { min: 0n });
    if (timestampMs > nowBig) {
      telemetryAgeMs = timestampMs - nowBig;
      freshnessErr = "FUTURE_TELEMETRY";
    } else {
      telemetryAgeMs = nowBig - timestampMs;
      if (telemetryAgeMs > maxTelemetryAgeMs) {
        freshnessErr = "STALE_TELEMETRY";
      }
    }
  }

  // 1. Exact BigInt Möbius composition across k hops: y_k(Q) = (A * Q) / (1 + B * Q)
  let spotMultWad = WAD;
  let A = WAD;
  let B = 0n; // scaled by INV_LIQ_SCALE (10^54 per WAD-unit of Q)
  let dynamicHookHops = 0;
  let totalHookFeeLagPpm = 0n;
  let totalHookGas = 0n;
  let externalHops = 0;
  let v4Hops = 0;
  let fluidHops = 0;

  for (const h of hops) {
    spotMultWad = mulDivDown(spotMultWad, h.spotPriceWad, WAD);
    const keepPpm = FEE_PPM - h.effectiveFeePpm;
    const a_i = mulDivDown(h.spotPriceWad, keepPpm, FEE_PPM);
    const b_i = mulDivUp(h.impactCoeffWad * keepPpm, INV_TO_WAD_RATIO, FEE_PPM * h.poolLiquidityInWad);
    B = B + mulDivUp(b_i, A, WAD);
    A = mulDivDown(A, a_i, WAD);

    if (h.hookRegime.isDynamicFeeHook) dynamicHookHops += 1;
    totalHookFeeLagPpm += h.hookRegime.hookFeeLagPpm;
    totalHookGas += h.beforeSwapGasOverhead + h.afterSwapGasOverhead;
    if (h.venue === "univ4") v4Hops += 1;
    else {
      externalHops += 1;
      if (h.venue === "fluid") fluidHops += 1;
    }
  }

  // Global optimum Q_unc* = (sqrt(A) - 1) / B when A > 1
  let unconstrainedOptimalInputWad = 0n;
  if (A > WAD && B > 0n) {
    const sqrtAWad = isqrt(A * WAD);
    if (sqrtAWad > WAD) {
      unconstrainedOptimalInputWad = mulDivDown(sqrtAWad - WAD, INV_TO_WAD_RATIO, B);
    }
  }

  let optimalInputWad =
    fixedInputAmountWad !== null
      ? minBigInt(fixedInputAmountWad, maxFlashAmountWad)
      : minBigInt(unconstrainedOptimalInputWad, maxFlashAmountWad);
  if (optimalInputWad < 0n) optimalInputWad = 0n;

  // 2. Hop-by-hop simulation + PoolManager unlock() take/swap/settle delta accounting
  const unlockOps = [];
  const hopExecutions = [];
  let curAmt = optimalInputWad;
  const isPureV4Cycle = externalHops === 0;

  if (curAmt > 0n) {
    // If the first hop is external (V3/Fluid), caller must first take(settlementToken, Q) from V4 PoolManager
    if (hops[0].venue !== "univ4") {
      unlockOps.push({ type: "take", token: settlementToken, amount: curAmt });
    }
  }

  for (let i = 0; i < hops.length; i++) {
    const h = hops[i];
    const keepPpm = FEE_PPM - h.effectiveFeePpm;
    let outAmt = 0n;
    if (curAmt > 0n) {
      const effIn = mulDivDown(curAmt, keepPpm, FEE_PPM);
      // Round denominator UP and output DOWN so simulated profit is strictly conservative
      const impactTermWad = mulDivUp(h.impactCoeffWad, effIn, h.poolLiquidityInWad);
      const denomWad = WAD + impactTermWad;
      outAmt = mulDivDown(effIn, h.spotPriceWad, denomWad);
    }

    if (curAmt > 0n) {
      if (h.venue === "univ4") {
        unlockOps.push({
          type: "swap",
          tokenIn: h.tokenIn,
          tokenOut: h.tokenOut,
          amountIn: curAmt,
          amountOut: outAmt,
        });
        // Transition from V4 into an external V3/Fluid hop requires take(tokenOut)
        const nextHop = hops[i + 1];
        if (nextHop && nextHop.venue !== "univ4") {
          unlockOps.push({ type: "take", token: h.tokenOut, amount: outAmt });
        }
      } else {
        // External swap executes outside PoolManager; if the next hop re-enters V4, settle(tokenOut)
        const nextHop = hops[i + 1];
        if (nextHop && nextHop.venue === "univ4") {
          unlockOps.push({ type: "settle", token: h.tokenOut, amount: outAmt });
        }
      }
    }

    hopExecutions.push({
      hopId: h.hopId,
      poolId: h.poolId,
      venue: h.venue,
      tokenIn: h.tokenIn,
      tokenOut: h.tokenOut,
      amountInWad: curAmt,
      amountOutWad: outAmt,
      effectiveFeePpm: h.effectiveFeePpm,
      isDynamicFeeHook: h.hookRegime.isDynamicFeeHook,
      hookRegime: h.hookRegime.regime,
      hookFeeLagPpm: h.hookRegime.hookFeeLagPpm,
    });
    curAmt = outAmt;
  }

  const finalOutputWad = curAmt;
  const profitDeltaWad = finalOutputWad - optimalInputWad;

  // Close settlement currency delta on PoolManager before unlock() returns!
  let deltaCheck;
  if (optimalInputWad === 0n) {
    deltaCheck = {
      invariantPassed: true,
      nonzeroDeltaCount: 0,
      nonzeroCurrencies: [],
      deltas: { [settlementToken]: 0n },
      reason: null,
    };
  } else {
    // Compute pre-close settlement delta on PoolManager from unlockOps so far
    let preCloseSettlementDelta = 0n;
    for (const op of unlockOps) {
      if (op.type === "swap") {
        if (op.tokenIn === settlementToken) preCloseSettlementDelta -= op.amountIn;
        if (op.tokenOut === settlementToken) preCloseSettlementDelta += op.amountOut;
      } else if (op.type === "take" && op.token === settlementToken) {
        preCloseSettlementDelta -= op.amount;
      } else if (op.type === "settle" && op.token === settlementToken) {
        preCloseSettlementDelta += op.amount;
      }
    }
    const lastHopIsExternal = hops[hops.length - 1].venue !== "univ4";
    if (preCloseSettlementDelta > 0n) {
      // Profitable V4 credit: single PoolManager.take(settlementToken, treasury, profit) nets delta to 0n
      unlockOps.push({ type: "take", token: settlementToken, amount: preCloseSettlementDelta });
    } else if (preCloseSettlementDelta < 0n && lastHopIsExternal && finalOutputWad >= -preCloseSettlementDelta) {
      // Hybrid V4 -> external cycle: settle borrowed principal from external swap proceeds; profit stays in treasury
      unlockOps.push({ type: "settle", token: settlementToken, amount: -preCloseSettlementDelta });
    }
    // Note: if finalOutputWad < -preCloseSettlementDelta (unprofitable swap), we intentionally CANNOT settle
    // the deficit out of thin air — verifyUnlockDeltaInvariant catches the negative delta and fails closed!
    deltaCheck = verifyUnlockDeltaInvariant(unlockOps);
  }

  // Optional injected delta tamper / custom delta check support (for fail-closed auditing)
  if (opportunity.overridePostUnlockDeltas) {
    const ov = opportunity.overridePostUnlockDeltas;
    const two = verifyTwoCurrencyZeroDelta({ delta0: ov.delta0, delta1: ov.delta1 });
    if (!two.invariantPassed) {
      deltaCheck = {
        invariantPassed: false,
        nonzeroDeltaCount: (ov.delta0 !== 0n ? 1 : 0) + (ov.delta1 !== 0n ? 1 : 0),
        nonzeroCurrencies: [
          ...(ov.delta0 !== 0n ? [{ token: "currency0", delta: ov.delta0 }] : []),
          ...(ov.delta1 !== 0n ? [{ token: "currency1", delta: ov.delta1 }] : []),
        ],
        deltas: { currency0: ov.delta0, currency1: ov.delta1 },
        reason: two.reason,
      };
    }
  }

  // 3. Exact EVM EIP-1559 gas costing: V4 Singleton vs V3 multi-hop baseline
  const hopCountBig = BigInt(hops.length);
  const v4PathGasUnits =
    cfg.txBaseGasUnits +
    cfg.v4UnlockOverheadGas +
    BigInt(v4Hops) * (cfg.v4PerHopSwapGas + cfg.v4TransientDeltaOpGas) +
    BigInt(fluidHops) * cfg.fluidExternalSwapGas +
    BigInt(externalHops - fluidHops) * cfg.v3PerHopSwapGas +
    BigInt(externalHops) * cfg.externalTakeSettleGas +
    totalHookGas +
    cfg.v4SingleTakeGas;

  const v3EquivalentGasUnits =
    cfg.txBaseGasUnits +
    hopCountBig * cfg.v3PerHopSwapGas +
    (hopCountBig - 1n) * cfg.v3PerIntermediateTransferGas +
    cfg.v3FlashRepayTransferGas;

  const gasSavedUnits = v3EquivalentGasUnits - v4PathGasUnits;
  const gasSavingsBps =
    v3EquivalentGasUnits > 0n && gasSavedUnits > 0n
      ? mulDivDown(gasSavedUnits, BPS, v3EquivalentGasUnits)
      : 0n;

  const v4Gas = computeEip1559GasCost({
    gasUnits: v4PathGasUnits,
    baseFeePerGasWei: opportunity.baseFeePerGasWei,
    priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
    maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
    nativePriceUsdMicros: opportunity.nativePriceUsdMicros,
    l1DataFeeUsdMicros: opportunity.l1DataFeeUsdMicros ?? 0n,
  });

  const v3Gas = computeEip1559GasCost({
    gasUnits: v3EquivalentGasUnits,
    baseFeePerGasWei: opportunity.baseFeePerGasWei,
    priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
    maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
    nativePriceUsdMicros: opportunity.nativePriceUsdMicros,
    l1DataFeeUsdMicros: opportunity.l1DataFeeUsdMicros ?? 0n,
  });

  // 4. Exact BigInt PnL conservation (gross rounded DOWN, costs rounded UP)
  const grossProfitUsdMicros =
    profitDeltaWad > 0n ? mulDivDown(profitDeltaWad, settlementPriceUsdMicros, WAD) : 0n;
  const flashAccountingFeeUsdMicros = 0n; // 0 bp inside PoolManager.unlock()!
  const totalCostUsdMicros = v4Gas.gasCostUsdMicros + flashAccountingFeeUsdMicros + mevBribeUsdMicros;
  const rawNetProfitUsdMicros = grossProfitUsdMicros - totalCostUsdMicros;
  const v3NetProfitUsdMicros = grossProfitUsdMicros - (v3Gas.gasCostUsdMicros + mevBribeUsdMicros);

  // 5. Fail-closed execution gating
  let skipReason = freshnessErr;
  if (!skipReason && !v4Gas.ok) skipReason = v4Gas.reason;
  if (!skipReason && !deltaCheck.invariantPassed) skipReason = deltaCheck.reason || "FLASH_DELTA_INVARIANT_FAILED";
  if (!skipReason && optimalInputWad <= 0n) skipReason = "NO_POSITIVE_CYCLIC_EDGE";
  if (!skipReason && profitDeltaWad < minProfitDeltaWad) skipReason = "BELOW_MIN_PROFIT_DELTA_TOKEN";
  if (!skipReason && rawNetProfitUsdMicros < minNetProfitUsdMicros) skipReason = "BELOW_MIN_NET_PROFIT_USD";

  const executable = skipReason === null;
  const v4UnlockExclusivityEdge = executable && v3NetProfitUsdMicros < minNetProfitUsdMicros;

  return {
    engine: "univ4_singleton_arb",
    opportunityId,
    chain,
    settlementToken,
    hopCount: hops.length,
    isPureV4Cycle,
    executable,
    dryRunOnly: true,
    action: executable ? "EXECUTE_DRY_RUN" : "SKIP",
    skipReason,
    zeroCollateralRequired: true,
    flashAccountingFeeBps: V4_FLASH_ACCOUNTING_FEE_BPS,
    flashDeltaInvariantPassed: deltaCheck.invariantPassed,
    nonzeroDeltaCount: deltaCheck.nonzeroDeltaCount,
    postUnlockDeltas: deltaCheck.deltas,
    dynamicHookHops,
    totalHookFeeLagPpm,
    cyclicSpotMultiplierWad: spotMultWad,
    cyclicPostFeeMultiplierWad: A,
    unconstrainedOptimalInputWad,
    optimalInputWad,
    finalOutputWad,
    profitDeltaWad,
    v4GasUnits: v4PathGasUnits,
    v3EquivalentGasUnits,
    gasSavedUnits,
    gasSavingsBps,
    v4GasCostWei: v4Gas.gasCostWei,
    v4GasCostUsdMicros: v4Gas.gasCostUsdMicros,
    v3GasCostUsdMicros: v3Gas.gasCostUsdMicros,
    v4UnlockExclusivityEdge,
    grossProfitUsdMicros,
    flashAccountingFeeUsdMicros,
    mevBribeUsdMicros,
    totalCostUsdMicros,
    rawNetProfitUsdMicros,
    rawNetProfitUsd: formatBigIntDecimal(rawNetProfitUsdMicros, 6, 6),
    v3NetProfitUsdMicros,
    hopExecutions,
    unlockOperations: unlockOps,
    telemetryAgeMs,
  };
}

/** Batch-evaluate and rank Uniswap V4 opportunities (executable first, highest net profit first). */
export function scanUniV4Opportunities(opportunities, configOverrides = {}, nowMs = Date.now()) {
  if (!Array.isArray(opportunities)) throw new TypeError("opportunities must be an array");
  const results = opportunities.map((opp) => evaluateUniV4Cycle(opp, configOverrides, nowMs));
  const executable = results
    .filter((r) => r.executable)
    .sort((a, b) => (b.rawNetProfitUsdMicros > a.rawNetProfitUsdMicros ? 1 : b.rawNetProfitUsdMicros < a.rawNetProfitUsdMicros ? -1 : 0));
  return {
    scannedCount: results.length,
    executableCount: executable.length,
    skippedCount: results.length - executable.length,
    best: executable[0] || null,
    results,
  };
}

/**
 * Dynamic-fee detection per LPFeeLibrary: `isDynamicFee(PoolKey.fee) = fee == DYNAMIC_FEE_FLAG`, i.e. the flag lives
 * in the PoolKey's `fee` field. `slot0.lpFee` is the *current* LP fee the hook wrote (never flagged), so it cannot
 * tell dynamic from static. Returns `null` when the PoolKey fee is unknown (callers fail closed).
 */
export function isDynamicFeePoolKeyFee(poolKeyFee) {
  if (poolKeyFee === null || poolKeyFee === undefined) return null;
  const fee = BigInt(poolKeyFee);
  if (fee < 0n || fee > MAX_UINT24) throw new RangeError("PoolKey.fee must be a uint24");
  return (fee & LP_FEE_DYNAMIC_FLAG) !== 0n;
}

/**
 * Decode Uniswap V4 `StateView.getSlot0(bytes32)` return data:
 * `(uint160 sqrtPriceX96, int24 tick, uint24 protocolFee, uint24 lpFee)`.
 * Fails closed (returns null) on malformed/truncated/overflow words. The dynamic-fee flag is taken from the
 * caller-supplied `PoolKey.fee` (Wave 58 fix: never from `slot0.lpFee`).
 */
export function decodeUniV4Slot0(returnData, { poolKeyFee = null } = {}) {
  try {
    const sqrtPriceX96 = decodeUint256At(returnData, 0);
    if (sqrtPriceX96 === 0n || sqrtPriceX96 > MAX_UINT160) return null;
    const tick = decodeInt256At(returnData, 1);
    if (tick < -(1n << 23n) || tick >= 1n << 23n) return null;
    const protocolFee = decodeUint256At(returnData, 2);
    const lpFee = decodeUint256At(returnData, 3);
    if (protocolFee > MAX_UINT24 || lpFee > MAX_LP_FEE_PPM) return null;
    return {
      sqrtPriceX96,
      tick: Number(tick),
      protocolFee,
      lpFee,
      poolKeyFee: poolKeyFee === null || poolKeyFee === undefined ? null : BigInt(poolKeyFee),
      isDynamicFeeHook: isDynamicFeePoolKeyFee(poolKeyFee),
    };
  } catch {
    return null;
  }
}

/**
 * Read-only Multicall3 probe for Uniswap V4 `StateView.getSlot0` and `getLiquidity` across poolIds.
 */
export async function fetchUniV4PoolStatesViaMulticall(rpc, stateViewAddress, poolIds, { blockTag = "latest", poolKeyFees = null } = {}) {
  if (!Array.isArray(poolIds) || poolIds.length === 0) return [];
  const calls = [];
  for (const id of poolIds) {
    if (!isValidBytes32(id)) throw new RangeError(`invalid V4 poolId bytes32: ${String(id).slice(0, 32)}`);
    const padded = padBytes32(id);
    calls.push({ target: stateViewAddress, allowFailure: true, callData: encodeCall(STATE_VIEW_GET_SLOT0_SELECTOR, padded) });
    calls.push({ target: stateViewAddress, allowFailure: true, callData: encodeCall(STATE_VIEW_GET_LIQUIDITY_SELECTOR, padded) });
  }
  // Every read of one hydration must come from one block. A numbered block pins the chunks; without one the whole
  // set goes out as a single aggregate3 call (one eth_call is one block). A failed read fails every pool closed.
  const pinned = /^0x[0-9a-fA-F]+$/.test(String(blockTag));
  let rows;
  try {
    rows = await rpc.multicall3(calls, pinned ? { blockTag } : { blockTag, chunkSize: calls.length, allowFallbackBatch: false });
  } catch {
    rows = [];
  }
  const out = [];
  for (let i = 0; i < poolIds.length; i++) {
    const s0Row = rows[i * 2];
    const liqRow = rows[i * 2 + 1];
    const keyFee = poolKeyFees ? (poolKeyFees.get?.(poolIds[i].toLowerCase()) ?? poolKeyFees[poolIds[i].toLowerCase()] ?? null) : null;
    const slot0 = s0Row?.success ? decodeUniV4Slot0(s0Row.returnData, { poolKeyFee: keyFee }) : null;
    let liquidity = null;
    if (liqRow?.success) {
      try {
        const w = decodeUint256At(liqRow.returnData, 0);
        if (w <= MAX_UINT128) liquidity = w;
      } catch {
        liquidity = null;
      }
    }
    out.push({
      poolId: poolIds[i].toLowerCase(),
      ok: Boolean(slot0 && liquidity !== null),
      slot0,
      liquidity,
    });
  }
  return out;
}
