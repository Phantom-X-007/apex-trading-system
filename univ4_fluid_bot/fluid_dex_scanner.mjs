/**
 * APEX Wave 18-A — Fluid DEX Smart-Collateral / Smart-Debt Pool Spread &
 * Fluid Vault Branch/Tick Batch Liquidation Scanner (Pure Lane A).
 *
 * Implements exact BigInt math matching `apex/univ4_and_fluid_flash_engine.py`:
 *   1. Fluid DEX Smart-Collateral / Smart-Debt pool reserve & cross-venue spread evaluator
 *      against Uniswap V3 / V4 / Curve neighbor pools (with internal smart fee rebate).
 *   2. Fluid Vault branch/tick-based batch liquidation evaluator (`VaultT1.liquidate()`):
 *      - Sorts underwater ticks (`tickRatioLtvBps >= liquidationThresholdBps`) highest-LTV first.
 *      - Enforces per-tick bad-debt cap (`collateral / (1 + penalty)`), shallow-DEX unwind share
 *        cap, flash capacity cap, and exact concave hyperbolic-slippage optimal size `Q*`.
 *      - Computes single-tx tick-batch gas vs per-user Aave/Morpho loop efficiency multiple.
 *      - Zero collateral required via flash accounting; dry-run planning only.
 *
 * ZERO external dependencies; exact BigInt arithmetic; fail-closed on invalid/stale telemetry.
 */

import {
  BPS,
  FEE_PPM,
  WAD,
  computeEip1559GasCost,
  decodeUint256At,
  encodeCall,
  formatBigIntDecimal,
  isqrt,
  minBigInt,
  mulDivDown,
  mulDivUp,
  padAddress,
  toStrictBigInt,
} from "./rpc_safety.mjs";

export const FLUID_VAULT_STANDARD = "standard";
export const FLUID_VAULT_SMART_COL = "smart_collateral";
export const FLUID_VAULT_SMART_DEBT = "smart_debt";
export const FLUID_VAULT_SMART_BOTH = "smart_col_smart_debt";

export const VALID_FLUID_VAULT_TYPES = Object.freeze(
  new Set([
    FLUID_VAULT_STANDARD,
    FLUID_VAULT_SMART_COL,
    FLUID_VAULT_SMART_DEBT,
    FLUID_VAULT_SMART_BOTH,
  ]),
);

export const VALID_NEIGHBOR_VENUES = Object.freeze(new Set(["univ4", "univ3", "curve", "fluid"]));

// Fluid DexResolver / VaultResolver read-only selectors for Multicall3 probing
export const FLUID_GET_POOL_RESERVES_SELECTOR = "0x0902f1ac"; // getReserves() compatible probe
export const FLUID_VAULT_ENTIRE_DATA_SELECTOR = "0x09c062e2"; // keccak("getVaultEntireData(address)")[:4] (Wave 58 fix; was 0x3c91f9a2)

export const DEFAULT_FLUID_LIQ_CONFIG = Object.freeze({
  minNetProfitUsdMicros: 5_000_000n, // $5.00
  maxTelemetryAgeMs: 20_000n,
  batchBaseGasUnits: 165_000n,
  perTickGasUnits: 18_000n,
  singleUserEquivalentGasUnits: 240_000n,
  maxUnwindShareBps: 2500n, // 25% of shallow DEX unwind liquidity
});

export const DEFAULT_FLUID_ARB_CONFIG = Object.freeze({
  minNetProfitUsdMicros: 2_000_000n, // $2.00
  minNetEdgeBps: 3n,
  maxTelemetryAgeMs: 15_000n,
  maxPoolShareBps: 2500n, // never consume > 25% of shallowest leg depth
  fluidDexCrossArbGasUnits: 195_000n,
});

function checkFreshness(timestampMs, nowMs, maxAgeMs) {
  if (nowMs === null || nowMs === undefined) return { ageMs: null, error: null };
  const ts = toStrictBigInt(timestampMs, "timestampMs", { min: 0n });
  const now = toStrictBigInt(nowMs, "nowMs", { min: 0n });
  if (ts > now) return { ageMs: ts - now, error: "FUTURE_TELEMETRY" };
  const age = now - ts;
  if (age > maxAgeMs) return { ageMs: age, error: "STALE_TELEMETRY" };
  return { ageMs: age, error: null };
}

// -----------------------------------------------------------------------------
// 1. Fluid DEX Smart-Collateral / Smart-Debt Pool Spread Arb Evaluator
// -----------------------------------------------------------------------------

/**
 * Evaluate a cross-venue spread between a Fluid DEX pool (with Smart-Collateral and/or Smart-Debt
 * effective reserves & fee rebate) and a neighbor pool (Uniswap V4 / V3 / Curve).
 *
 * All calculations use exact BigInt arithmetic (WAD for prices/sizes, USD-micros for PnL).
 */
export function evaluateFluidDexSpread(opportunity, configOverrides = {}, nowMs = null) {
  if (!opportunity || typeof opportunity !== "object") {
    throw new TypeError("opportunity must be an object");
  }
  const cfg = { ...DEFAULT_FLUID_ARB_CONFIG, ...configOverrides };
  const minNetProfitUsdMicros = toStrictBigInt(cfg.minNetProfitUsdMicros, "minNetProfitUsdMicros", { min: 1n });
  const minNetEdgeBps = toStrictBigInt(cfg.minNetEdgeBps, "minNetEdgeBps", { min: 0n });
  const maxTelemetryAgeMs = toStrictBigInt(cfg.maxTelemetryAgeMs, "maxTelemetryAgeMs", { min: 0n });
  const maxPoolShareBps = toStrictBigInt(cfg.maxPoolShareBps, "maxPoolShareBps", { min: 1n, max: BPS });
  const gasUnits = toStrictBigInt(opportunity.gasUnits ?? cfg.fluidDexCrossArbGasUnits, "gasUnits", { min: 21_000n });

  const opportunityId = String(opportunity.opportunityId || "").trim();
  const chain = String(opportunity.chain || "ethereum").trim().toLowerCase();
  const poolId = String(opportunity.fluidPoolId || "").trim();
  const neighborVenue = String(opportunity.neighborVenue || "univ4").trim().toLowerCase();
  const poolType = String(opportunity.poolType || FLUID_VAULT_SMART_BOTH).trim().toLowerCase();
  const token0 = String(opportunity.token0 || "").trim();
  const token1 = String(opportunity.token1 || "").trim();

  if (!opportunityId || !poolId || !token0 || !token1 || token0 === token1) {
    throw new RangeError("valid opportunityId, fluidPoolId, and distinct token0/token1 are required");
  }
  if (!VALID_FLUID_VAULT_TYPES.has(poolType)) {
    throw new RangeError(`invalid Fluid poolType: ${poolType}`);
  }
  if (!VALID_NEIGHBOR_VENUES.has(neighborVenue)) {
    throw new RangeError(`invalid neighborVenue: ${neighborVenue}`);
  }

  // Fluid Smart-Collateral + Smart-Debt effective reserves (normalized to USD-micros depth)
  const smartColReserve0UsdMicros = toStrictBigInt(
    opportunity.smartColReserve0UsdMicros ?? 0n,
    "smartColReserve0UsdMicros",
    { min: 0n },
  );
  const smartColReserve1UsdMicros = toStrictBigInt(
    opportunity.smartColReserve1UsdMicros ?? 0n,
    "smartColReserve1UsdMicros",
    { min: 0n },
  );
  const smartDebtReserve0UsdMicros = toStrictBigInt(
    opportunity.smartDebtReserve0UsdMicros ?? 0n,
    "smartDebtReserve0UsdMicros",
    { min: 0n },
  );
  const smartDebtReserve1UsdMicros = toStrictBigInt(
    opportunity.smartDebtReserve1UsdMicros ?? 0n,
    "smartDebtReserve1UsdMicros",
    { min: 0n },
  );

  const effectiveFluidReserve0UsdMicros = smartColReserve0UsdMicros + smartDebtReserve0UsdMicros;
  const effectiveFluidReserve1UsdMicros = smartColReserve1UsdMicros + smartDebtReserve1UsdMicros;
  const fluidDepthUsdMicros =
    opportunity.fluidDepthUsdMicros !== undefined
      ? toStrictBigInt(opportunity.fluidDepthUsdMicros, "fluidDepthUsdMicros", { min: 1n })
      : minBigInt(effectiveFluidReserve0UsdMicros, effectiveFluidReserve1UsdMicros);

  if (fluidDepthUsdMicros <= 0n) {
    throw new RangeError("Fluid DEX effective depth must be strictly positive");
  }

  const neighborDepthUsdMicros = toStrictBigInt(opportunity.neighborDepthUsdMicros, "neighborDepthUsdMicros", {
    min: 1n,
  });

  // Prices in WAD (token1 per token0)
  const fluidPriceWad = toStrictBigInt(opportunity.fluidPriceWad, "fluidPriceWad", { min: 1n });
  const neighborPriceWad = toStrictBigInt(opportunity.neighborPriceWad, "neighborPriceWad", { min: 1n });

  const fluidFeePpm = toStrictBigInt(opportunity.fluidFeePpm ?? 500n, "fluidFeePpm", {
    min: 0n,
    max: FEE_PPM - 1n,
  });
  const smartRebatePpm = toStrictBigInt(opportunity.smartRebatePpm ?? 0n, "smartRebatePpm", {
    min: 0n,
    max: FEE_PPM - 1n,
  });
  if (poolType === FLUID_VAULT_STANDARD && smartRebatePpm > 0n) {
    throw new RangeError("standard Fluid pool cannot claim non-zero smartRebatePpm");
  }
  if (smartRebatePpm > fluidFeePpm) {
    throw new RangeError("smartRebatePpm cannot exceed fluidFeePpm");
  }
  const effectiveFluidFeePpm = fluidFeePpm - smartRebatePpm;

  const neighborFeePpm = toStrictBigInt(opportunity.neighborFeePpm ?? 500n, "neighborFeePpm", {
    min: 0n,
    max: FEE_PPM - 1n,
  });
  const flashLoanFeePpm = toStrictBigInt(opportunity.flashLoanFeePpm ?? 0n, "flashLoanFeePpm", {
    min: 0n,
    max: FEE_PPM - 1n,
  });
  const maxFlashLoanUsdMicros = toStrictBigInt(opportunity.maxFlashLoanUsdMicros, "maxFlashLoanUsdMicros", {
    min: 0n,
  });
  const impactCoeffWad =
    opportunity.impactCoeffWad === undefined
      ? WAD
      : toStrictBigInt(opportunity.impactCoeffWad, "impactCoeffWad", { min: 1n });

  const freshness = checkFreshness(opportunity.timestampMs ?? 0n, nowMs, maxTelemetryAgeMs);

  // Determine profitable direction: buy token0 on cheaper venue, sell on more expensive venue
  let direction;
  let cheapPriceWad;
  let expensivePriceWad;
  let buyDepthUsdMicros;
  let sellDepthUsdMicros;
  let buyFeePpm;
  let sellFeePpm;

  if (neighborPriceWad >= fluidPriceWad) {
    direction = `BUY_FLUID_SELL_${neighborVenue.toUpperCase()}`;
    cheapPriceWad = fluidPriceWad;
    expensivePriceWad = neighborPriceWad;
    buyDepthUsdMicros = fluidDepthUsdMicros;
    sellDepthUsdMicros = neighborDepthUsdMicros;
    buyFeePpm = effectiveFluidFeePpm;
    sellFeePpm = neighborFeePpm;
  } else {
    direction = `BUY_${neighborVenue.toUpperCase()}_SELL_FLUID`;
    cheapPriceWad = neighborPriceWad;
    expensivePriceWad = fluidPriceWad;
    buyDepthUsdMicros = neighborDepthUsdMicros;
    sellDepthUsdMicros = fluidDepthUsdMicros;
    buyFeePpm = neighborFeePpm;
    sellFeePpm = effectiveFluidFeePpm;
  }

  // Gross spread ratio & post-fee cyclic multiplier in WAD
  const grossRatioWad = mulDivDown(expensivePriceWad, WAD, cheapPriceWad);
  const spreadBps = grossRatioWad > WAD ? mulDivDown(grossRatioWad - WAD, BPS, WAD) : 0n;
  const totalFeePpm = buyFeePpm + sellFeePpm + flashLoanFeePpm;
  const totalFeeBps = mulDivUp(totalFeePpm, BPS, FEE_PPM);
  const netEdgeBps = spreadBps > totalFeeBps ? spreadBps - totalFeeBps : 0n;

  const keepBuy = FEE_PPM - buyFeePpm;
  const keepSell = FEE_PPM - sellFeePpm;
  const postFeeMultWad = mulDivDown(mulDivDown(grossRatioWad, keepBuy, FEE_PPM), keepSell, FEE_PPM);
  const gammaWad = WAD + mulDivUp(flashLoanFeePpm, WAD, FEE_PPM);

  // Exact analytical optimal size Q* under two-leg hyperbolic impact:
  //   y(Q) = (postFeeMult * Q) / (1 + B_eff * Q)
  //   B_eff = k * (1 / buyDepth + postFeeMult / sellDepth)
  let unconstrainedOptimalUsdMicros = 0n;
  if (postFeeMultWad > gammaWad) {
    const ratioWad = mulDivDown(postFeeMultWad, WAD, gammaWad);
    const sqrtMinus1Wad = isqrt(ratioWad * WAD) - WAD;
    if (sqrtMinus1Wad > 0n) {
      // Q* = (sqrt(A/gamma) - 1) / (k * (1/L1 + (keepBuy/1e6)*1/L2))
      // Multiply numerator and denominator by L1 * L2 to avoid any inverse truncation!
      const term1 = sellDepthUsdMicros * WAD;
      const term2 = mulDivUp(buyDepthUsdMicros * keepBuy, WAD, FEE_PPM);
      const denomScaled = mulDivUp(impactCoeffWad, term1 + term2, WAD);
      const numScaled = sqrtMinus1Wad * buyDepthUsdMicros * sellDepthUsdMicros;
      unconstrainedOptimalUsdMicros = denomScaled > 0n ? numScaled / denomScaled : 0n;
    }
  }

  const depthShareCapUsdMicros = mulDivDown(minBigInt(buyDepthUsdMicros, sellDepthUsdMicros), maxPoolShareBps, BPS);
  const optimalSizeUsdMicros = minBigInt(unconstrainedOptimalUsdMicros, maxFlashLoanUsdMicros, depthShareCapUsdMicros);

  // Conservative exact BigInt 2-leg execution simulation (outputs rounded DOWN, costs UP)
  let leg1OutUsdMicros = 0n;
  let leg2OutUsdMicros = 0n;
  if (optimalSizeUsdMicros > 0n) {
    const effIn1 = mulDivDown(optimalSizeUsdMicros, keepBuy, FEE_PPM);
    const denom1 = WAD + mulDivUp(impactCoeffWad, effIn1, buyDepthUsdMicros);
    leg1OutUsdMicros = mulDivDown(effIn1, WAD, denom1);

    const effIn2 = mulDivDown(leg1OutUsdMicros, keepSell, FEE_PPM);
    const denom2 = WAD + mulDivUp(impactCoeffWad, effIn2, sellDepthUsdMicros);
    leg2OutUsdMicros = mulDivDown(effIn2, grossRatioWad, denom2);
  }

  const grossProfitUsdMicros = leg2OutUsdMicros > optimalSizeUsdMicros ? leg2OutUsdMicros - optimalSizeUsdMicros : 0n;
  const flashFeeUsdMicros = mulDivUp(optimalSizeUsdMicros, flashLoanFeePpm, FEE_PPM);

  const gas = computeEip1559GasCost({
    gasUnits,
    baseFeePerGasWei: opportunity.baseFeePerGasWei,
    priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
    maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
    nativePriceUsdMicros: opportunity.nativePriceUsdMicros,
    l1DataFeeUsdMicros: opportunity.l1DataFeeUsdMicros ?? 0n,
  });

  const totalCostUsdMicros = flashFeeUsdMicros + gas.gasCostUsdMicros;
  const rawNetProfitUsdMicros = grossProfitUsdMicros - totalCostUsdMicros;

  let skipReason = freshness.error;
  if (!skipReason && !gas.ok) skipReason = gas.reason;
  if (!skipReason && netEdgeBps < minNetEdgeBps) skipReason = "SPREAD_BELOW_MIN_EDGE_BPS";
  if (!skipReason && optimalSizeUsdMicros <= 0n) skipReason = "NO_POSITIVE_ARB_SIZE";
  if (!skipReason && rawNetProfitUsdMicros < minNetProfitUsdMicros) skipReason = "BELOW_MIN_NET_PROFIT_USD";

  const executable = skipReason === null;
  return {
    engine: "fluid_dex_spread",
    opportunityId,
    chain,
    fluidPoolId: poolId,
    poolType,
    neighborVenue,
    token0,
    token1,
    direction,
    executable,
    dryRunOnly: true,
    action: executable ? "EXECUTE_DRY_RUN" : "SKIP",
    skipReason,
    zeroCollateralRequired: true,
    effectiveFluidReserve0UsdMicros,
    effectiveFluidReserve1UsdMicros,
    fluidDepthUsdMicros,
    neighborDepthUsdMicros,
    effectiveFluidFeePpm,
    neighborFeePpm,
    smartRebatePpm,
    spreadBps,
    totalFeeBps,
    netEdgeBps,
    unconstrainedOptimalUsdMicros,
    optimalSizeUsdMicros,
    grossProfitUsdMicros,
    flashFeeUsdMicros,
    gasUnits: gas.gasUnits,
    gasCostWei: gas.gasCostWei,
    gasCostUsdMicros: gas.gasCostUsdMicros,
    totalCostUsdMicros,
    rawNetProfitUsdMicros,
    rawNetProfitUsd: formatBigIntDecimal(rawNetProfitUsdMicros, 6, 6),
    telemetryAgeMs: freshness.ageMs,
  };
}

// -----------------------------------------------------------------------------
// 2. Fluid Vault Branch/Tick Batch Liquidation Scanner
// -----------------------------------------------------------------------------

function normalizeFluidTick(raw, index) {
  if (!raw || typeof raw !== "object") {
    throw new TypeError(`branchTicks[${index}] must be an object`);
  }
  const tickId = toStrictBigInt(raw.tickId, `branchTicks[${index}].tickId`, { min: -887_272n, max: 887_272n });
  const branchId = toStrictBigInt(raw.branchId, `branchTicks[${index}].branchId`, { min: 0n, max: 1_000_000n });
  const positionCount = toStrictBigInt(raw.positionCount, `branchTicks[${index}].positionCount`, {
    min: 1n,
    max: 1_000_000n,
  });
  const tickDebtUsdMicros = toStrictBigInt(raw.tickDebtUsdMicros, `branchTicks[${index}].tickDebtUsdMicros`, {
    min: 1n,
  });
  const tickCollateralUsdMicros = toStrictBigInt(
    raw.tickCollateralUsdMicros,
    `branchTicks[${index}].tickCollateralUsdMicros`,
    { min: 1n },
  );
  const tickRatioLtvBps = toStrictBigInt(raw.tickRatioLtvBps, `branchTicks[${index}].tickRatioLtvBps`, { min: 1n });
  return {
    tickId,
    branchId,
    positionCount,
    tickDebtUsdMicros,
    tickCollateralUsdMicros,
    tickRatioLtvBps,
  };
}

/**
 * Evaluate a Fluid Protocol Vault branch/tick batch liquidation opportunity in exact BigInt.
 *
 * Matches `evaluate_fluid_tick_liquidation` from `apex/univ4_and_fluid_flash_engine.py`:
 *   - Absorbs all underwater ticks (`tickRatioLtvBps >= liquidationThresholdBps`) in descending LTV order.
 *   - Enforces bad-debt collateral cap, shallow-DEX unwind share cap, flash capacity cap, and
 *     exact concave hyperbolic-slippage optimal absorption size `Q*`.
 *   - Additive exact PnL conservation: `grossBonus - totalCost === rawNetProfit`.
 */
export function evaluateFluidVaultLiquidation(opportunity, configOverrides = {}, nowMs = null) {
  if (!opportunity || typeof opportunity !== "object") {
    throw new TypeError("opportunity must be an object");
  }
  const cfg = { ...DEFAULT_FLUID_LIQ_CONFIG, ...configOverrides };
  const minNetProfitUsdMicros = toStrictBigInt(cfg.minNetProfitUsdMicros, "minNetProfitUsdMicros", { min: 1n });
  const maxTelemetryAgeMs = toStrictBigInt(cfg.maxTelemetryAgeMs, "maxTelemetryAgeMs", { min: 0n });
  const batchBaseGasUnits = toStrictBigInt(cfg.batchBaseGasUnits, "batchBaseGasUnits", { min: 21_000n });
  const perTickGasUnits = toStrictBigInt(cfg.perTickGasUnits, "perTickGasUnits", { min: 0n });
  const singleUserGasUnits = toStrictBigInt(cfg.singleUserEquivalentGasUnits, "singleUserEquivalentGasUnits", {
    min: 21_000n,
  });
  const maxUnwindShareBps = toStrictBigInt(
    opportunity.maxUnwindShareBps ?? cfg.maxUnwindShareBps,
    "maxUnwindShareBps",
    { min: 1n, max: BPS },
  );

  const opportunityId = String(opportunity.opportunityId || "").trim();
  const chain = String(opportunity.chain || "arbitrum").trim().toLowerCase();
  const vaultId = String(opportunity.vaultId || "").trim();
  const vaultType = String(opportunity.vaultType || FLUID_VAULT_STANDARD).trim().toLowerCase();
  const collateralSymbol = String(opportunity.collateralSymbol || "").trim();
  const debtSymbol = String(opportunity.debtSymbol || "").trim();

  if (!opportunityId || !vaultId || !collateralSymbol || !debtSymbol) {
    throw new RangeError("opportunityId, vaultId, collateralSymbol, and debtSymbol are required");
  }
  if (!VALID_FLUID_VAULT_TYPES.has(vaultType)) {
    throw new RangeError(`invalid Fluid vaultType: ${vaultType}`);
  }

  const liquidationThresholdBps = toStrictBigInt(opportunity.liquidationThresholdBps, "liquidationThresholdBps", {
    min: 1n,
    max: BPS - 1n,
  });
  const liquidationPenaltyBps = toStrictBigInt(opportunity.liquidationPenaltyBps, "liquidationPenaltyBps", {
    min: 1n,
    max: BPS - 1n,
  });

  if (!Array.isArray(opportunity.branchTicks) || opportunity.branchTicks.length === 0) {
    throw new RangeError("branchTicks must contain at least 1 tick");
  }
  const branchTicks = opportunity.branchTicks.map((t, i) => normalizeFluidTick(t, i));
  const seenKeys = new Set();
  for (const t of branchTicks) {
    const k = `${t.branchId}:${t.tickId}`;
    if (seenKeys.has(k)) throw new RangeError(`duplicate (branchId, tickId) in branchTicks: ${k}`);
    seenKeys.add(k);
  }

  const dexUnwindLiquidityUsdMicros = toStrictBigInt(
    opportunity.dexUnwindLiquidityUsdMicros,
    "dexUnwindLiquidityUsdMicros",
    { min: 1n },
  );
  const maxFlashLoanUsdMicros = toStrictBigInt(opportunity.maxFlashLoanUsdMicros, "maxFlashLoanUsdMicros", {
    min: 0n,
  });
  const dexSwapFeeBps = toStrictBigInt(opportunity.dexSwapFeeBps ?? 5n, "dexSwapFeeBps", {
    min: 0n,
    max: BPS - 1n,
  });
  const smartLiquidityFeeRebateBps = toStrictBigInt(
    opportunity.smartLiquidityFeeRebateBps ?? 0n,
    "smartLiquidityFeeRebateBps",
    { min: 0n, max: BPS - 1n },
  );
  if (vaultType === FLUID_VAULT_STANDARD && smartLiquidityFeeRebateBps > 0n) {
    throw new RangeError("standard Fluid vault cannot claim non-zero smartLiquidityFeeRebateBps");
  }
  if (smartLiquidityFeeRebateBps > dexSwapFeeBps) {
    throw new RangeError("smartLiquidityFeeRebateBps cannot exceed dexSwapFeeBps");
  }
  const flashLoanFeeBps = toStrictBigInt(opportunity.flashLoanFeeBps ?? 0n, "flashLoanFeeBps", {
    min: 0n,
    max: BPS - 1n,
  });
  const impactCoeffWad =
    opportunity.impactCoeffWad === undefined
      ? WAD
      : toStrictBigInt(opportunity.impactCoeffWad, "impactCoeffWad", { min: 1n });

  const freshness = checkFreshness(opportunity.timestampMs ?? 0n, nowMs, maxTelemetryAgeMs);

  const onePlusPenaltyBps = BPS + liquidationPenaltyBps;
  const effectiveDexFeeBps = dexSwapFeeBps - smartLiquidityFeeRebateBps;

  // Sort underwater ticks from highest LTV downward (Fluid branch absorption order)
  const underwater = branchTicks
    .filter((t) => t.tickRatioLtvBps >= liquidationThresholdBps)
    .sort((a, b) => {
      if (b.tickRatioLtvBps !== a.tickRatioLtvBps) return b.tickRatioLtvBps > a.tickRatioLtvBps ? 1 : -1;
      if (a.branchId !== b.branchId) return a.branchId < b.branchId ? -1 : 1;
      return a.tickId < b.tickId ? -1 : a.tickId > b.tickId ? 1 : 0;
    });

  let totalUnderwaterDebtUsdMicros = 0n;
  let maxBranchAbsorbableUsdMicros = 0n;
  let badDebtCappedUsdMicros = 0n;
  let underwaterPositionsCount = 0n;
  const tickAbsorbable = [];

  for (const t of underwater) {
    totalUnderwaterDebtUsdMicros += t.tickDebtUsdMicros;
    underwaterPositionsCount += t.positionCount;
    const colSupportedDebt = mulDivDown(t.tickCollateralUsdMicros, BPS, onePlusPenaltyBps);
    const absorbable = minBigInt(t.tickDebtUsdMicros, colSupportedDebt);
    if (t.tickDebtUsdMicros > absorbable) {
      badDebtCappedUsdMicros += t.tickDebtUsdMicros - absorbable;
    }
    maxBranchAbsorbableUsdMicros += absorbable;
    tickAbsorbable.push({ tick: t, absorbable });
  }

  // Shallow-DEX unwind share cap: (maxUnwindShareBps / BPS) * dexLiquidity / ((BPS + penalty) / BPS)
  const shallowDexDebtCapUsdMicros = mulDivDown(
    maxUnwindShareBps,
    dexUnwindLiquidityUsdMicros,
    onePlusPenaltyBps,
  );

  // Exact concave optimum Q* = ((sqrt(alpha / gamma) - 1) * L) / (k * alpha)
  const alphaWad = mulDivDown(onePlusPenaltyBps * (BPS - effectiveDexFeeBps), WAD, BPS * BPS);
  const gammaWad = mulDivUp(BPS + flashLoanFeeBps, WAD, BPS);

  let unconstrainedOptimalDebtUsdMicros = 0n;
  if (alphaWad > gammaWad) {
    const ratioWad = mulDivDown(alphaWad, WAD, gammaWad);
    const sqrtRatioWad = isqrt(ratioWad * WAD);
    if (sqrtRatioWad > WAD) {
      const denomWad = mulDivUp(impactCoeffWad, alphaWad, WAD);
      unconstrainedOptimalDebtUsdMicros = mulDivDown(
        sqrtRatioWad - WAD,
        dexUnwindLiquidityUsdMicros,
        denomWad,
      );
    }
  }

  const hardCap = minBigInt(maxBranchAbsorbableUsdMicros, maxFlashLoanUsdMicros, shallowDexDebtCapUsdMicros);
  const optimalAbsorbedDebtUsdMicros = minBigInt(unconstrainedOptimalDebtUsdMicros, hardCap);

  let bindingConstraint;
  if (underwater.length === 0 || maxBranchAbsorbableUsdMicros <= 0n) {
    bindingConstraint = "no_underwater_ticks";
  } else if (unconstrainedOptimalDebtUsdMicros <= 0n) {
    bindingConstraint = "negative_marginal_edge";
  } else if (
    optimalAbsorbedDebtUsdMicros === unconstrainedOptimalDebtUsdMicros &&
    unconstrainedOptimalDebtUsdMicros < hardCap
  ) {
    bindingConstraint = "shallow_dex_optimal_slippage";
  } else if (
    hardCap === shallowDexDebtCapUsdMicros &&
    shallowDexDebtCapUsdMicros <= maxBranchAbsorbableUsdMicros &&
    shallowDexDebtCapUsdMicros <= maxFlashLoanUsdMicros
  ) {
    bindingConstraint = "shallow_dex_share_cap";
  } else if (hardCap === maxFlashLoanUsdMicros && maxFlashLoanUsdMicros < maxBranchAbsorbableUsdMicros) {
    bindingConstraint = "flash_loan_cap";
  } else {
    bindingConstraint = "branch_absorbable_debt";
  }

  // Determine exact ticks & positions absorbed in branch order
  let absorbedTicksCount = 0n;
  let absorbedPositionsCount = 0n;
  let remaining = optimalAbsorbedDebtUsdMicros;
  for (const { tick, absorbable } of tickAbsorbable) {
    if (remaining <= 0n) break;
    if (absorbable <= 0n) continue;
    absorbedTicksCount += 1n;
    if (remaining >= absorbable) {
      absorbedPositionsCount += tick.positionCount;
      remaining -= absorbable;
    } else {
      const estPos = mulDivUp(remaining, tick.positionCount, absorbable);
      absorbedPositionsCount += estPos > tick.positionCount ? tick.positionCount : estPos < 1n ? 1n : estPos;
      remaining = 0n;
    }
  }

  // Gas model: single Fluid tick-batch liquidate() vs per-user Aave/Morpho loop
  let batchGasUnits = 0n;
  let singleUserLoopGasUnits = 0n;
  let gasEfficiencyMultipleBps = 0n;
  let gasSavingsBps = 0n;
  let batchGas = { ok: true, reason: null, gasCostWei: 0n, gasCostUsdMicros: 0n };
  let singleLoopGas = { ok: true, reason: null, gasCostWei: 0n, gasCostUsdMicros: 0n };

  if (absorbedTicksCount > 0n) {
    batchGasUnits = batchBaseGasUnits + (absorbedTicksCount - 1n) * perTickGasUnits;
    singleUserLoopGasUnits = absorbedPositionsCount * singleUserGasUnits;
    gasEfficiencyMultipleBps = mulDivDown(singleUserLoopGasUnits, BPS, batchGasUnits);
    gasSavingsBps =
      singleUserLoopGasUnits > batchGasUnits
        ? mulDivDown(singleUserLoopGasUnits - batchGasUnits, BPS, singleUserLoopGasUnits)
        : 0n;

    batchGas = computeEip1559GasCost({
      gasUnits: batchGasUnits,
      baseFeePerGasWei: opportunity.baseFeePerGasWei,
      priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
      maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
      nativePriceUsdMicros: opportunity.nativePriceUsdMicros,
      l1DataFeeUsdMicros: opportunity.l1DataFeeUsdMicros ?? 0n,
    });

    singleLoopGas = computeEip1559GasCost({
      gasUnits: singleUserLoopGasUnits,
      baseFeePerGasWei: opportunity.baseFeePerGasWei,
      priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
      maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
      nativePriceUsdMicros: opportunity.nativePriceUsdMicros,
      l1DataFeeUsdMicros: (toStrictBigInt(opportunity.l1DataFeeUsdMicros ?? 0n, "l1DataFeeUsdMicros", { min: 0n })) * absorbedPositionsCount,
    });
  }

  // Exact additive PnL conservation (gross rounded DOWN, all costs rounded UP)
  const seizedCollateralUsdMicros = mulDivDown(optimalAbsorbedDebtUsdMicros, onePlusPenaltyBps, BPS);
  const grossLiquidationBonusUsdMicros = mulDivDown(optimalAbsorbedDebtUsdMicros, liquidationPenaltyBps, BPS);
  const dexSwapFeeUsdMicros = mulDivUp(seizedCollateralUsdMicros, effectiveDexFeeBps, BPS);
  const postFeeCollateral = seizedCollateralUsdMicros > dexSwapFeeUsdMicros ? seizedCollateralUsdMicros - dexSwapFeeUsdMicros : 0n;

  let unwindOutUsdMicros = 0n;
  if (postFeeCollateral > 0n) {
    const impactTermWad = mulDivUp(impactCoeffWad, postFeeCollateral, dexUnwindLiquidityUsdMicros);
    unwindOutUsdMicros = mulDivDown(postFeeCollateral, WAD, WAD + impactTermWad);
  }
  const dexSlippageUsdMicros = postFeeCollateral > unwindOutUsdMicros ? postFeeCollateral - unwindOutUsdMicros : 0n;
  const flashLoanFeeUsdMicros = mulDivUp(optimalAbsorbedDebtUsdMicros, flashLoanFeeBps, BPS);

  const totalCostUsdMicros =
    dexSwapFeeUsdMicros + dexSlippageUsdMicros + flashLoanFeeUsdMicros + batchGas.gasCostUsdMicros;
  const rawNetProfitUsdMicros = grossLiquidationBonusUsdMicros - totalCostUsdMicros;
  const singleUserLoopNetProfitUsdMicros =
    grossLiquidationBonusUsdMicros -
    (dexSwapFeeUsdMicros + dexSlippageUsdMicros + flashLoanFeeUsdMicros + singleLoopGas.gasCostUsdMicros);

  let skipReason = freshness.error;
  if (!skipReason && !batchGas.ok) skipReason = batchGas.reason;
  if (!skipReason && underwater.length === 0) skipReason = "NO_UNDERWATER_TICKS";
  if (!skipReason && optimalAbsorbedDebtUsdMicros <= 0n) skipReason = "NO_ABSORBABLE_PROFITABLE_DEBT";
  if (!skipReason && rawNetProfitUsdMicros < minNetProfitUsdMicros) skipReason = "BELOW_MIN_NET_PROFIT_USD";

  const executable = skipReason === null;
  return {
    engine: "fluid_tick_liquidation",
    opportunityId,
    chain,
    vaultId,
    vaultType,
    collateralSymbol,
    debtSymbol,
    executable,
    dryRunOnly: true,
    action: executable ? "EXECUTE_DRY_RUN" : "SKIP",
    skipReason,
    zeroCollateralRequired: true,
    totalBranchTicks: branchTicks.length,
    underwaterTicksCount: underwater.length,
    underwaterPositionsCount,
    absorbedTicksCount,
    absorbedPositionsCount,
    totalUnderwaterDebtUsdMicros,
    badDebtCappedUsdMicros,
    maxBranchAbsorbableUsdMicros,
    shallowDexDebtCapUsdMicros,
    unconstrainedOptimalDebtUsdMicros,
    optimalAbsorbedDebtUsdMicros,
    seizedCollateralUsdMicros,
    bindingConstraint,
    effectiveDexFeeBps,
    liquidationPenaltyBps,
    batchGasUnits,
    singleUserLoopGasUnits,
    gasEfficiencyMultipleBps,
    gasSavingsBps,
    batchGasCostWei: batchGas.gasCostWei,
    batchGasCostUsdMicros: batchGas.gasCostUsdMicros,
    singleUserLoopGasCostUsdMicros: singleLoopGas.gasCostUsdMicros,
    grossLiquidationBonusUsdMicros,
    dexSwapFeeUsdMicros,
    dexSlippageUsdMicros,
    flashLoanFeeUsdMicros,
    totalCostUsdMicros,
    rawNetProfitUsdMicros,
    rawNetProfitUsd: formatBigIntDecimal(rawNetProfitUsdMicros, 6, 6),
    singleUserLoopNetProfitUsdMicros,
    telemetryAgeMs: freshness.ageMs,
  };
}

/** Unified batch scanner for Fluid DEX spreads + Fluid Vault tick-batch liquidations. */
export function scanFluidOpportunities(
  { dexSpreads = [], vaultLiquidations = [] } = {},
  { arbConfig = {}, liqConfig = {} } = {},
  nowMs = Date.now(),
) {
  if (!Array.isArray(dexSpreads) || !Array.isArray(vaultLiquidations)) {
    throw new TypeError("dexSpreads and vaultLiquidations must be arrays");
  }
  const spreadResults = dexSpreads.map((o) => evaluateFluidDexSpread(o, arbConfig, nowMs));
  const liqResults = vaultLiquidations.map((o) => evaluateFluidVaultLiquidation(o, liqConfig, nowMs));
  const all = [...spreadResults, ...liqResults];
  const executable = all
    .filter((r) => r.executable)
    .sort((a, b) => (b.rawNetProfitUsdMicros > a.rawNetProfitUsdMicros ? 1 : b.rawNetProfitUsdMicros < a.rawNetProfitUsdMicros ? -1 : 0));

  return {
    scannedCount: all.length,
    spreadScannedCount: spreadResults.length,
    liquidationScannedCount: liqResults.length,
    executableCount: executable.length,
    skippedCount: all.length - executable.length,
    best: executable[0] || null,
    spreadResults,
    liquidationResults: liqResults,
  };
}

/**
 * Read-only Multicall3 reserve probe for Fluid DEX pools (`getReserves()`-compatible 2-word response).
 */
export async function fetchFluidPoolReservesViaMulticall(rpc, poolAddresses, { blockTag = "latest" } = {}) {
  if (!Array.isArray(poolAddresses) || poolAddresses.length === 0) return [];
  const calls = poolAddresses.map((addr) => ({
    target: addr,
    allowFailure: true,
    callData: encodeCall(FLUID_GET_POOL_RESERVES_SELECTOR),
  }));
  const rows = await rpc.multicall3(calls, { blockTag });
  return poolAddresses.map((addr, i) => {
    const row = rows[i];
    if (!row?.success) {
      return { pool: addr.toLowerCase(), ok: false, reserve0: null, reserve1: null };
    }
    try {
      const reserve0 = decodeUint256At(row.returnData, 0);
      const reserve1 = decodeUint256At(row.returnData, 1);
      return { pool: addr.toLowerCase(), ok: true, reserve0, reserve1 };
    } catch {
      return { pool: addr.toLowerCase(), ok: false, reserve0: null, reserve1: null };
    }
  });
}

/** Encode a read-only Fluid VaultResolver `getVaultEntireData(address)` call payload. */
export function encodeFluidVaultDataCall(vaultAddress) {
  return encodeCall(FLUID_VAULT_ENTIRE_DATA_SELECTOR, padAddress(vaultAddress));
}
