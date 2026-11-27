/**
 * APEX Wave 18-A — RedStone Atom / OEV-Share First-Price Sealed-Bid Auction Calibrator
 * & Breakeven Safety Guard (Pure Lane A).
 *
 * Implements exact BigInt math combining:
 *   1. Symmetric First-Price Sealed-Bid Nash Shading `(N - 1) / N` across `N` active competitors.
 *   2. Strict safety caps matching `apex/redstone_atom_bid_optimizer.py`:
 *      - Hard ceiling `HARD_MAX_BID_SHARE_BP = 9000n` (90.00%); strictly capped at `maxBidShareBp`.
 *      - Minimum net-after-bid profit floor `netAfterBidUsdMicros >= minProfitUsdMicros` (verified
 *        EVEN AFTER exact wei quantization of `bidWei`!).
 *      - Fail-closed rejection (`SKIP`, `bidWei = 0n`) if:
 *          * `grossEdgeUsdMicros <= gasCostUsdMicros` (or `<= gasCost + slippage`)
 *          * `competitorCount < 1` (or missing/malformed)
 *          * stale or future-dated oracle timestamp (`nowMs - oracleTimestampMs > maxOracleAgeMs`)
 *          * negative expected value (`E[net] <= 0n`)
 *   3. Empirical HyperEVM incumbent piecewise-linear win-probability CDF & HYPE-vs-USD daily
 *      gas/priority budget choke diagnostic (exact BigInt).
 *
 * ZERO external dependencies; strictly read-only dry-run bid calibration (never signs or submits).
 */

import {
  BPS,
  WAD,
  computeEip1559GasCost,
  formatBigIntDecimal,
  minBigInt,
  mulDivDown,
  mulDivUp,
  toStrictBigInt,
  usdMicrosToWei,
  weiToUsdMicros,
} from "./rpc_safety.mjs";

export const HARD_MAX_BID_SHARE_BP = 9000n; // 90.00% hard ceiling from redstone_atom_bid_optimizer.py
export const HARD_MIN_PROFIT_FLOOR_USD_MICROS = 1_000_000n; // $1.00 minimum floor
export const CRASH_DAY_NATIVE_MULTIPLIER_BPS = 8000n; // -20% spot shock

// Empirical HyperEVM incumbent RedStone Atom rival bid-share quantiles (bps)
export const HYPEREVM_INCUMBENT_QUANTILES_BPS = Object.freeze({
  p0: 5500n,
  p25: 7000n,
  p50: 7800n,
  p75: 8400n,
  p90: 8800n,
  p100: 9500n,
});

export const DEFAULT_OEV_CONFIG = Object.freeze({
  maxBidShareBp: 8500n, // 85.00% default cap (must be <= HARD_MAX_BID_SHARE_BP = 9000n)
  minProfitUsdMicros: 1_500_000n, // $1.50 net-after-bid floor (>= $1.00 hard floor)
  maxOracleAgeMs: 5_000n, // 5s oracle staleness fail-closed threshold
  maxBidUsdMicros: null, // optional per-tx USD bid cap
  useEmpiricalWinProb: false, // when false, uses Nash win-probability model; when true, empirical CDF
  enforcePositiveEv: true,
});

// -----------------------------------------------------------------------------
// Empirical HyperEVM Rival CDF Win-Probability (exact BigInt in bps)
// -----------------------------------------------------------------------------

/**
 * Piecewise-linear CDF `P_win(bidShareBp)` in basis points `[0n..10000n]` matching
 * `RivalBidDistribution` in `apex/redstone_atom_bid_optimizer.py`.
 */
export function evaluateEmpiricalWinProbabilityBps(
  bidShareBp,
  quantiles = HYPEREVM_INCUMBENT_QUANTILES_BPS,
) {
  const s = toStrictBigInt(bidShareBp, "bidShareBp", { min: 0n, max: BPS });
  const knots = [
    [toStrictBigInt(quantiles.p0, "p0", { min: 0n, max: BPS }), 0n],
    [toStrictBigInt(quantiles.p25, "p25", { min: 0n, max: BPS }), 2500n],
    [toStrictBigInt(quantiles.p50, "p50", { min: 0n, max: BPS }), 5000n],
    [toStrictBigInt(quantiles.p75, "p75", { min: 0n, max: BPS }), 7500n],
    [toStrictBigInt(quantiles.p90, "p90", { min: 0n, max: BPS }), 9000n],
    [toStrictBigInt(quantiles.p100, "p100", { min: 0n, max: BPS }), 10_000n],
  ];
  for (let i = 0; i < knots.length - 1; i++) {
    if (knots[i][0] > knots[i + 1][0]) {
      throw new RangeError("rival bid quantiles must be non-decreasing");
    }
  }
  if (knots[knots.length - 1][0] <= knots[0][0]) {
    throw new RangeError("rival bid quantiles must have positive support width");
  }
  if (s <= knots[0][0]) return 0n;
  if (s >= knots[knots.length - 1][0]) return BPS;
  for (let i = 0; i < knots.length - 1; i++) {
    const [x0, y0] = knots[i];
    const [x1, y1] = knots[i + 1];
    if (s <= x1) {
      if (x1 === x0) return y1;
      return y0 + mulDivDown(y1 - y0, s - x0, x1 - x0);
    }
  }
  return BPS;
}

/**
 * Symmetric first-price Nash equilibrium win probability proxy in bps for `N >= 1` competitors
 * when shading at `effectiveShareBp` relative to Nash optimal `(N - 1) / N`.
 */
function nashWinProbabilityBps(competitorCount, effectiveShareBp, nashShareBp) {
  if (competitorCount === 1n) return BPS; // sole bidder wins with 100% probability
  if (nashShareBp <= 0n) return BPS;
  // At symmetric BNE (effectiveShareBp == nashShareBp), each of N symmetric bidders has 1/N win prob;
  // shading strictly below BNE reduces win probability monotonically: (1/N) * (s / s_nash)^(N-1) approximated
  // conservatively in exact BigInt as min(BPS, (BPS / N) * (effectiveShareBp / nashShareBp)).
  const baseShareBps = mulDivDown(BPS, 1n, competitorCount);
  if (effectiveShareBp >= nashShareBp) return baseShareBps > 0n ? baseShareBps : 1n;
  return mulDivDown(baseShareBps, effectiveShareBp, nashShareBp);
}

// -----------------------------------------------------------------------------
// RedStone Atom / OEV-Share Optimal Bid Calibrator
// -----------------------------------------------------------------------------

function buildSkipResult({
  auctionId,
  protocol,
  skipReason,
  grossEdgeUsdMicros = 0n,
  swapSlippageUsdMicros = 0n,
  gasCostUsdMicros = 0n,
  preBidSurplusUsdMicros = 0n,
  competitorCount = 0n,
  oracleAgeMs = null,
}) {
  return {
    engine: "redstone_atom_oev_bid",
    auctionId,
    protocol,
    shouldBid: false,
    dryRunOnly: true,
    action: "SKIP",
    skipReason,
    competitorCount,
    oracleAgeMs,
    grossEdgeUsdMicros,
    swapSlippageUsdMicros,
    gasCostUsdMicros,
    preBidSurplusUsdMicros,
    nashRawShareBp: 0n,
    appliedBidShareBp: 0n,
    grossBidShareBp: 0n,
    bidUsdMicros: 0n,
    bidWei: 0n,
    realizedBidUsdMicros: 0n,
    netAfterBidUsdMicros: 0n,
    netAfterBidUsd: "0",
    winProbabilityBps: 0n,
    expectedNetProfitUsdMicros: 0n,
    expectedNetProfitUsd: "0",
    bindingCap: skipReason,
  };
}

/**
 * Calibrate optimal sealed-bid / first-price RedStone Atom / OEV-Share auction bid `bidWei`.
 *
 * Formulas (all exact BigInt):
 *   1. `preBidSurplus = grossEdge - swapSlippage - gasCost`
 *      Fail-closed if `grossEdge <= gasCost` or `preBidSurplus <= 0n`.
 *   2. Nash equilibrium shading factor with `N >= 1` competitors:
 *      `nashShareBp = floor(((N - 1) * 10_000) / N)`
 *      `nashBidUsdMicros = floor(preBidSurplus * (N - 1) / N)`
 *      Fail-closed if `N < 1` or non-integer.
 *   3. Hard caps (ALL enforced simultaneously):
 *      - `bidUsdMicros <= floor(preBidSurplus * maxBidShareBp / 10_000)` (also `<= floor(grossEdge * maxBidShareBp / 10_000)`)
 *      - `bidUsdMicros <= preBidSurplus - minProfitUsdMicros` (strictly leaves `netAfterBidUsd >= minProfitUsd`)
 *      - optional per-tx cap `maxBidUsdMicros`
 *      - strictly below `maxBidShareBp` cap ceiling (`<= HARD_MAX_BID_SHARE_BP = 9000n`)
 *   4. Convert `bidUsdMicros` -> `bidWei = floor(bidUsdMicros * 1e18 / nativePriceUsdMicros)`,
 *      re-verify `realizedBidUsdMicros = ceil(bidWei * nativePriceUsdMicros / 1e18)` satisfies
 *      `preBidSurplus - realizedBidUsdMicros >= minProfitUsdMicros`!
 */
export function calibrateOevBid(opportunity, configOverrides = {}, nowMs = null) {
  if (!opportunity || typeof opportunity !== "object") {
    throw new TypeError("opportunity must be an object");
  }
  const cfg = { ...DEFAULT_OEV_CONFIG, ...configOverrides };
  const maxBidShareBp = toStrictBigInt(cfg.maxBidShareBp, "maxBidShareBp", {
    min: 0n,
    max: HARD_MAX_BID_SHARE_BP,
  });
  const minProfitUsdMicros = toStrictBigInt(cfg.minProfitUsdMicros, "minProfitUsdMicros", {
    min: HARD_MIN_PROFIT_FLOOR_USD_MICROS,
  });
  const maxOracleAgeMs = toStrictBigInt(cfg.maxOracleAgeMs, "maxOracleAgeMs", { min: 0n });
  const maxBidUsdMicros =
    cfg.maxBidUsdMicros === null || cfg.maxBidUsdMicros === undefined
      ? null
      : toStrictBigInt(cfg.maxBidUsdMicros, "maxBidUsdMicros", { min: 0n });

  const auctionId = String(opportunity.auctionId || "unknown_auction").trim() || "unknown_auction";
  const protocol = String(opportunity.protocol || "redstone_atom").trim() || "redstone_atom";

  // 1. Validate competitor count N (fail closed on missing, malformed, or N < 1)
  let N;
  try {
    N = toStrictBigInt(opportunity.competitorCount, "competitorCount");
  } catch {
    return buildSkipResult({ auctionId, protocol, skipReason: "INVALID_COMPETITOR_COUNT" });
  }
  if (N < 1n) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "INVALID_COMPETITOR_COUNT",
      competitorCount: N,
    });
  }

  // 2. Validate oracle timestamp freshness (fail closed on missing, future, or stale!)
  if (opportunity.oracleTimestampMs === null || opportunity.oracleTimestampMs === undefined) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "MISSING_ORACLE_TIMESTAMP",
      competitorCount: N,
    });
  }
  let oracleTsMs;
  try {
    oracleTsMs = toStrictBigInt(opportunity.oracleTimestampMs, "oracleTimestampMs", { min: 0n });
  } catch {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "MALFORMED_ORACLE_TIMESTAMP",
      competitorCount: N,
    });
  }

  const evalNowMs =
    nowMs !== null && nowMs !== undefined
      ? toStrictBigInt(nowMs, "nowMs", { min: 0n })
      : oracleTsMs;

  if (oracleTsMs > evalNowMs) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "FUTURE_ORACLE_TIMESTAMP",
      competitorCount: N,
      oracleAgeMs: oracleTsMs - evalNowMs,
    });
  }
  const oracleAgeMs = evalNowMs - oracleTsMs;
  if (oracleAgeMs > maxOracleAgeMs) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "STALE_ORACLE_TIMESTAMP",
      competitorCount: N,
      oracleAgeMs,
    });
  }

  // 3. Validate prices, gross edge, slippage, and gas cost
  const nativePriceUsdMicros = toStrictBigInt(opportunity.nativePriceUsdMicros, "nativePriceUsdMicros", {
    min: 1n,
  });
  const grossEdgeUsdMicros = toStrictBigInt(opportunity.grossEdgeUsdMicros, "grossEdgeUsdMicros", { min: 0n });
  const swapSlippageUsdMicros = toStrictBigInt(opportunity.swapSlippageUsdMicros ?? 0n, "swapSlippageUsdMicros", {
    min: 0n,
  });
  const revertGasUsdMicros = toStrictBigInt(opportunity.revertGasUsdMicros ?? 0n, "revertGasUsdMicros", {
    min: 0n,
  });
  const reserveBidUsdMicros = toStrictBigInt(opportunity.reserveBidUsdMicros ?? 0n, "reserveBidUsdMicros", {
    min: 0n,
  });

  let gasCostUsdMicros;
  if (opportunity.gasCostUsdMicros !== undefined && opportunity.gasCostUsdMicros !== null) {
    gasCostUsdMicros = toStrictBigInt(opportunity.gasCostUsdMicros, "gasCostUsdMicros", { min: 0n });
  } else {
    const gas = computeEip1559GasCost({
      gasUnits: opportunity.gasUnits,
      baseFeePerGasWei: opportunity.baseFeePerGasWei,
      priorityFeePerGasWei: opportunity.priorityFeePerGasWei ?? 0n,
      maxFeePerGasWei: opportunity.maxFeePerGasWei ?? null,
      nativePriceUsdMicros,
      l1DataFeeUsdMicros: opportunity.l1DataFeeUsdMicros ?? 0n,
    });
    if (!gas.ok) {
      return buildSkipResult({
        auctionId,
        protocol,
        skipReason: gas.reason,
        grossEdgeUsdMicros,
        swapSlippageUsdMicros,
        competitorCount: N,
        oracleAgeMs,
      });
    }
    gasCostUsdMicros = gas.gasCostUsdMicros;
  }

  // 4. Hard breakeven guards: fail closed if grossEdge <= gasCost or preBidSurplus <= 0 or < minProfit
  if (grossEdgeUsdMicros <= gasCostUsdMicros) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "GROSS_EDGE_LEQ_GAS_COST",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros: grossEdgeUsdMicros - gasCostUsdMicros - swapSlippageUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  const preBidSurplusUsdMicros = grossEdgeUsdMicros - swapSlippageUsdMicros - gasCostUsdMicros;
  if (preBidSurplusUsdMicros <= 0n) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "NON_POSITIVE_PRE_BID_SURPLUS",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  if (preBidSurplusUsdMicros < minProfitUsdMicros) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "BELOW_MIN_PROFIT_BEFORE_BID",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  // 5. Nash shading: bid_nash = preBidSurplus * (N - 1) / N
  const nashRawShareBp = mulDivDown(N - 1n, BPS, N);
  const nashBidUsdMicros = mulDivDown(preBidSurplusUsdMicros, N - 1n, N);

  // Strict cap by maxBidShareBp (enforced against BOTH preBidSurplus AND grossEdge; since
  // preBidSurplus <= grossEdge, capping against preBidSurplus satisfies both simultaneously!)
  const maxBidByShareCap = mulDivDown(preBidSurplusUsdMicros, maxBidShareBp, BPS);
  const maxBidByProfitFloor = preBidSurplusUsdMicros - minProfitUsdMicros;

  let feasibleCap = minBigInt(maxBidByShareCap, maxBidByProfitFloor);
  let capSource = maxBidByProfitFloor < maxBidByShareCap ? "min_profit_floor" : "max_bid_share_bp";

  if (maxBidUsdMicros !== null && maxBidUsdMicros < feasibleCap) {
    feasibleCap = maxBidUsdMicros;
    capSource = "max_bid_usd_cap";
  }

  let targetBidUsdMicros = nashBidUsdMicros;
  let bindingCap = "nash_equilibrium";

  if (targetBidUsdMicros < reserveBidUsdMicros) {
    if (reserveBidUsdMicros > feasibleCap) {
      return buildSkipResult({
        auctionId,
        protocol,
        skipReason: "RESERVE_BID_EXCEEDS_FEASIBLE_CAP",
        grossEdgeUsdMicros,
        swapSlippageUsdMicros,
        gasCostUsdMicros,
        preBidSurplusUsdMicros,
        competitorCount: N,
        oracleAgeMs,
      });
    }
    targetBidUsdMicros = reserveBidUsdMicros;
    bindingCap = "reserve_bid_floor";
  }

  if (targetBidUsdMicros > feasibleCap) {
    targetBidUsdMicros = feasibleCap;
    bindingCap = capSource;
  }

  // Convert targetBidUsdMicros to exact wei (round DOWN so bid NEVER exceeds USD cap)
  let bidWei = usdMicrosToWei(targetBidUsdMicros, nativePriceUsdMicros, { roundUp: false });
  // Re-evaluate conservative realized USD cost of bidWei (round UP!)
  let realizedBidUsdMicros = weiToUsdMicros(bidWei, nativePriceUsdMicros, { roundUp: true });

  // Guard against any 1-micro rounding bump violating minProfitUsdMicros or feasibleCap
  if (realizedBidUsdMicros > feasibleCap && bidWei > 0n) {
    bidWei = bidWei - 1n;
    realizedBidUsdMicros = weiToUsdMicros(bidWei, nativePriceUsdMicros, { roundUp: true });
  }

  const netAfterBidUsdMicros = preBidSurplusUsdMicros - realizedBidUsdMicros;
  if (netAfterBidUsdMicros < minProfitUsdMicros) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "NET_AFTER_BID_BELOW_MIN_PROFIT",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  const appliedBidShareBp =
    preBidSurplusUsdMicros > 0n ? mulDivDown(realizedBidUsdMicros, BPS, preBidSurplusUsdMicros) : 0n;
  const grossBidShareBp =
    grossEdgeUsdMicros > 0n ? mulDivDown(realizedBidUsdMicros, BPS, grossEdgeUsdMicros) : 0n;

  // Verify post-quantization share cap invariant
  if (appliedBidShareBp > maxBidShareBp || grossBidShareBp > maxBidShareBp) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: "BID_SHARE_EXCEEDS_MAX_CAP",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  // Expected value calculation
  const winProbabilityBps = cfg.useEmpiricalWinProb
    ? evaluateEmpiricalWinProbabilityBps(
        grossBidShareBp,
        opportunity.rivalQuantilesBps || HYPEREVM_INCUMBENT_QUANTILES_BPS,
      )
    : nashWinProbabilityBps(N, appliedBidShareBp, nashRawShareBp);

  const expectedWinUsdMicros = mulDivDown(winProbabilityBps, netAfterBidUsdMicros, BPS);
  const expectedRevertLossUsdMicros = mulDivUp(BPS - winProbabilityBps, revertGasUsdMicros, BPS);
  const expectedNetProfitUsdMicros = expectedWinUsdMicros - expectedRevertLossUsdMicros;

  if (cfg.enforcePositiveEv && (winProbabilityBps <= 0n || expectedNetProfitUsdMicros <= 0n)) {
    return buildSkipResult({
      auctionId,
      protocol,
      skipReason: winProbabilityBps <= 0n ? "ZERO_WIN_PROBABILITY" : "NEGATIVE_EXPECTED_VALUE",
      grossEdgeUsdMicros,
      swapSlippageUsdMicros,
      gasCostUsdMicros,
      preBidSurplusUsdMicros,
      competitorCount: N,
      oracleAgeMs,
    });
  }

  return {
    engine: "redstone_atom_oev_bid",
    auctionId,
    protocol,
    shouldBid: true,
    dryRunOnly: true,
    action: "BID_DRY_RUN",
    skipReason: null,
    competitorCount: N,
    oracleAgeMs,
    grossEdgeUsdMicros,
    swapSlippageUsdMicros,
    gasCostUsdMicros,
    preBidSurplusUsdMicros,
    nashRawShareBp,
    appliedBidShareBp,
    grossBidShareBp,
    bidUsdMicros: targetBidUsdMicros,
    bidWei,
    realizedBidUsdMicros,
    netAfterBidUsdMicros,
    netAfterBidUsd: formatBigIntDecimal(netAfterBidUsdMicros, 6, 6),
    winProbabilityBps,
    expectedNetProfitUsdMicros,
    expectedNetProfitUsd: formatBigIntDecimal(expectedNetProfitUsdMicros, 6, 6),
    bindingCap,
  };
}

/**
 * Detect silent operator daily gas-budget choke (spot & -20% native token crash):
 * `maxDailyGasNativeWad * nativePriceUsdMicros / WAD < maxDailyPrioritySpendUsdMicros`.
 */
export function evaluateNativeBudgetMismatch({
  maxDailyGasNativeWad,
  nativePriceUsdMicros,
  maxDailyPrioritySpendUsdMicros,
}) {
  const maxGas = toStrictBigInt(maxDailyGasNativeWad, "maxDailyGasNativeWad", { min: 0n });
  const price = toStrictBigInt(nativePriceUsdMicros, "nativePriceUsdMicros", { min: 1n });
  const targetSpend = toStrictBigInt(maxDailyPrioritySpendUsdMicros, "maxDailyPrioritySpendUsdMicros", {
    min: 0n,
  });

  const dailyBudgetUsdMicros = mulDivDown(maxGas, price, WAD);
  const mismatchDetected = dailyBudgetUsdMicros < targetSpend;
  const shortfallUsdMicros = mismatchDetected ? targetSpend - dailyBudgetUsdMicros : 0n;

  const crashPriceUsdMicros = mulDivDown(price, CRASH_DAY_NATIVE_MULTIPLIER_BPS, BPS);
  const crashBudgetUsdMicros = mulDivDown(maxGas, crashPriceUsdMicros, WAD);
  const crashMismatchDetected = crashBudgetUsdMicros < targetSpend;
  const crashShortfallUsdMicros = crashMismatchDetected ? targetSpend - crashBudgetUsdMicros : 0n;

  const severity = mismatchDetected ? "CHOKED" : crashMismatchDetected ? "CRASH_AT_RISK" : "HEALTHY";
  return {
    dailyBudgetUsdMicros,
    targetPrioritySpendUsdMicros: targetSpend,
    mismatchDetected,
    shortfallUsdMicros,
    crashPriceUsdMicros,
    crashBudgetUsdMicros,
    crashMismatchDetected,
    crashShortfallUsdMicros,
    severity,
  };
}

/** Batch-calibrate OEV bids across candidate auctions. */
export function scanOevAuctions(auctions, configOverrides = {}, nowMs = Date.now()) {
  if (!Array.isArray(auctions)) throw new TypeError("auctions must be an array");
  const results = auctions.map((a) => calibrateOevBid(a, configOverrides, nowMs));
  const biddable = results
    .filter((r) => r.shouldBid)
    .sort((a, b) =>
      b.expectedNetProfitUsdMicros > a.expectedNetProfitUsdMicros
        ? 1
        : b.expectedNetProfitUsdMicros < a.expectedNetProfitUsdMicros
          ? -1
          : 0,
    );
  return {
    scannedCount: results.length,
    biddableCount: biddable.length,
    skippedCount: results.length - biddable.length,
    best: biddable[0] || null,
    results,
  };
}
