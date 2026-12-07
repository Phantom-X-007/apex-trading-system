/**
 * APEX Pendle `SY <-> PT + YT` Flash-Mint / Redeem & Maturity Convergence Scanner (Wave 18-B, Pure Lane A).
 *
 * Evaluates two structural Pendle pricing invariants in pure exact BigInt:
 *   1. Atomic `PT + YT == 1.0 SY` parity arbitrage (`evaluatePendleParityArb`):
 *      - When `pt + yt > 1 SY` beyond fees/slippage/gas -> `FLASH_MINT_AND_SELL_PT_YT`
 *        (0bp flash borrow SY -> mint 1:1 PT+YT -> sell both -> repay SY).
 *      - When `pt + yt < 1 SY` beyond fees/slippage/gas -> `FLASH_BUY_PT_YT_AND_REDEEM`
 *        (0bp flash borrow SY -> buy equal PT & YT -> atomic redeem into SY -> repay SY).
 *   2. Near-maturity PT pull-to-par & matured PT atomic 1:1 SY redemption (`evaluatePtMaturityConvergence`):
 *      - Post-maturity (`nowS >= maturityS`): zero-duration atomic flash-buy discounted PT -> redeem 1.0 SY.
 *      - Near-maturity (`0 < remainingS <= maxHorizonS`): detects PT trading below fair pull-to-par value
 *        `1 / (1 + benchmarkApy * tau)` net of fees, slippage, carry, and gas.
 *
 * Strictly dry-run / read-only (`broadcast: false`).
 */
import {
  WAD,
  BPS,
  USD_MICRO,
  SECONDS_PER_YEAR,
  BROADCAST_CAPABLE,
  SafetyError,
  FN_PENDLE_EXPIRY,
  FN_PENDLE_GET_PT_TO_SY_RATE,
  absBig,
  minBig,
  mulDivFloor,
  mulDivCeil,
  parseDecimalToScaled,
  parseFlag01,
  reqBig,
  reqPos,
  reqBps,
  reqInt,
  reqId,
  reqAddress,
  freshnessSkip,
  CHAIN_IDS_BY_NAME,
  assertUniqueOpportunityIds,
  chainNameForId,
  readAtLiveHead,
  rowChainSkip,
  scannerChainName,
  readJsonFile,
  splitList,
  errText,
} from "./rpc_safety.mjs";

export const SCANNER_NAME = "pendle_arb";
export const ACTION_EXECUTE = "EXECUTE";
export const ACTION_SKIP = "SKIP";

export const PARITY_DIR_MINT_SELL = "FLASH_MINT_AND_SELL_PT_YT";
export const PARITY_DIR_BUY_REDEEM = "FLASH_BUY_PT_YT_AND_REDEEM";
export const PARITY_DIR_ALIGNED = "PARITY_ALIGNED";

export const MATURITY_MODE_ATOMIC_REDEEM = "MATURED_PT_ATOMIC_REDEEM";
export const MATURITY_MODE_PULL_TO_PAR = "NEAR_MATURITY_PULL_TO_PAR";
export const MATURITY_MODE_NONE = "NO_CONVERGENCE_EDGE";

const MAX_PT_OR_YT_IN_SY_WAD = 2n * WAD;

/**
 * Evaluate exact atomic `PT + YT == 1.0 SY` flash-mint / flash-redeem parity arbitrage.
 * All PT/YT prices are in SY-denominated WAD (1e18 = 1.0 SY); monetary sizes in USD micros (1e6).
 */
export function evaluatePendleParityArb(input, cfg = {}) {
  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 3n * USD_MICRO;
  const minNetMarginBps = cfg.minNetMarginBps ?? 2n;
  const maxTelemetryAgeMs = cfg.maxTelemetryAgeMs ?? 30_000n;

  const opportunityId = reqId("opportunityId", input.opportunityId);
  const chain = reqId("chain", input.chain).toLowerCase();
  const marketSymbol = reqId("marketSymbol", input.marketSymbol);
  const sySymbol = reqId("sySymbol", input.sySymbol || "SY");

  const base = {
    scanner: SCANNER_NAME,
    ...PENDLE_STATIC_SIZING,
    subStrategy: "pendle_parity_arb",
    opportunityId,
    chain,
    chainId: input.chainId ?? null,
    marketSymbol,
    sySymbol,
    direction: PARITY_DIR_ALIGNED,
    action: ACTION_SKIP,
    executable: false,
    skipReason: null,
    zeroDirectionalRisk: true,
    zeroCapitalRequired: true,
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
  };

  if (typeof input.ptPriceInSyWad !== "bigint" || input.ptPriceInSyWad <= 0n || input.ptPriceInSyWad > MAX_PT_OR_YT_IN_SY_WAD) {
    return { ...base, skipReason: "INVALID_PT_PRICE" };
  }
  if (typeof input.ytPriceInSyWad !== "bigint" || input.ytPriceInSyWad < 0n || input.ytPriceInSyWad > MAX_PT_OR_YT_IN_SY_WAD) {
    return { ...base, skipReason: "INVALID_YT_PRICE" };
  }
  if (typeof input.syPriceUsdMicro !== "bigint" || input.syPriceUsdMicro <= 0n) {
    return { ...base, skipReason: "INVALID_SY_USD_PRICE" };
  }
  if (typeof input.maturityS !== "bigint" || input.maturityS <= 0n) {
    return { ...base, skipReason: "INVALID_MATURITY" };
  }
  if (typeof input.nowS !== "bigint" || input.nowS <= 0n) {
    return { ...base, skipReason: "INVALID_CLOCK" };
  }

  const ptPriceInSyWad = input.ptPriceInSyWad;
  const ytPriceInSyWad = input.ytPriceInSyWad;
  const sumPtYtWad = ptPriceInSyWad + ytPriceInSyWad;
  const parityDeviationWad = sumPtYtWad - WAD;
  const absParityDeviationWad = absBig(parityDeviationWad);
  const parityDeviationBp = (parityDeviationWad * BPS) / WAD;
  const absParityDeviationBp = absBig(parityDeviationBp);

  let direction = PARITY_DIR_ALIGNED;
  let grossSpreadWad = 0n;
  if (sumPtYtWad > WAD) {
    direction = PARITY_DIR_MINT_SELL;
    grossSpreadWad = sumPtYtWad - WAD;
  } else if (sumPtYtWad < WAD && sumPtYtWad > 0n) {
    direction = PARITY_DIR_BUY_REDEEM;
    // Buying 1/sum bundles for 1 SY and redeeming to 1/sum SY yields exact fractional edge (1 - sum) / sum
    grossSpreadWad = mulDivFloor(WAD - sumPtYtWad, WAD, sumPtYtWad);
  }

  const grossSpreadBp = mulDivFloor(grossSpreadWad, BPS, WAD);
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", input.flashLoanFeeBps ?? 0n);
  const mintRedeemFeeBps = reqBps("mintRedeemFeeBps", input.mintRedeemFeeBps ?? 5n);
  const swapFeeBps = reqBps("swapFeeBps", input.swapFeeBps ?? 10n);
  const swapSlippageBps = reqBps("swapSlippageBps", input.swapSlippageBps ?? 5n);
  const totalLinearFeeBps = flashLoanFeeBps + mintRedeemFeeBps + swapFeeBps + swapSlippageBps;
  const totalLinearFeeWad = mulDivCeil(totalLinearFeeBps, WAD, BPS);
  const netLinearEdgeWad = grossSpreadWad - totalLinearFeeWad;
  const netLinearEdgeBp = (netLinearEdgeWad * BPS) / WAD;

  const ptAmmLiquidityUsdMicro = reqBig("ptAmmLiquidityUsdMicro", input.ptAmmLiquidityUsdMicro ?? 0n);
  const ytAmmLiquidityUsdMicro = reqBig("ytAmmLiquidityUsdMicro", input.ytAmmLiquidityUsdMicro ?? 0n);
  const maxFlashLoanUsdMicro = reqBig("maxFlashLoanUsdMicro", input.maxFlashLoanUsdMicro ?? 0n);
  const gasCostUsdMicro = reqBig("gasCostUsdMicro", input.gasCostUsdMicro ?? 0n);
  const impactCoeffWad = reqPos("impactCoeffWad", input.impactCoeffWad ?? WAD);
  const marketPaused = Boolean(input.marketPaused);

  let skipReason = null;
  if (input.timestampMs !== undefined && input.nowMs !== undefined) {
    skipReason = freshnessSkip(input.timestampMs, input.nowMs, maxTelemetryAgeMs);
  }
  if (!skipReason && marketPaused) skipReason = "MARKET_PAUSED";
  if (!skipReason && input.nowS >= input.maturityS) skipReason = "MARKET_MATURED";
  if (!skipReason && direction === PARITY_DIR_ALIGNED) skipReason = "PARITY_ALIGNED";
  if (!skipReason && netLinearEdgeWad <= 0n) skipReason = "INSIDE_PARITY_FEE_BAND";
  if (!skipReason && (ptAmmLiquidityUsdMicro <= 0n || ytAmmLiquidityUsdMicro <= 0n)) {
    skipReason = "ZERO_AMM_LIQUIDITY";
  }
  if (!skipReason && maxFlashLoanUsdMicro <= 0n) skipReason = "ZERO_FLASH_LOAN_CAPACITY";

  let effectiveLiquidityUsdMicro = 0n;
  let unconstrainedOptimalUsdMicro = 0n;
  let optimalFlashLoanUsdMicro = 0n;
  let grossProfitUsdMicro = 0n;
  let flashLoanFeeUsdMicro = 0n;
  let mintRedeemFeeUsdMicro = 0n;
  let swapAndSlippageUsdMicro = 0n;
  let priceImpactUsdMicro = 0n;
  let totalCostUsdMicro = 0n;
  let netProfitUsdMicro = 0n;
  let netMarginBps = 0n;

  if (!skipReason) {
    // Combined harmonic depth: 1/D_eff = 1/D_pt + 1/D_yt => D_eff = (D_pt * D_yt) / (D_pt + D_yt)
    effectiveLiquidityUsdMicro =
      (ptAmmLiquidityUsdMicro * ytAmmLiquidityUsdMicro) / (ptAmmLiquidityUsdMicro + ytAmmLiquidityUsdMicro);
    if (effectiveLiquidityUsdMicro <= 0n) {
      skipReason = "ZERO_AMM_LIQUIDITY";
    } else {
      unconstrainedOptimalUsdMicro = mulDivFloor(netLinearEdgeWad, effectiveLiquidityUsdMicro, 2n * impactCoeffWad);
      optimalFlashLoanUsdMicro = minBig(unconstrainedOptimalUsdMicro, maxFlashLoanUsdMicro);

      if (optimalFlashLoanUsdMicro <= 0n) {
        skipReason = "ZERO_OPTIMAL_SIZE";
      } else {
        grossProfitUsdMicro = mulDivFloor(optimalFlashLoanUsdMicro, grossSpreadWad, WAD);
        flashLoanFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, flashLoanFeeBps, BPS);
        mintRedeemFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, mintRedeemFeeBps, BPS);
        swapAndSlippageUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, swapFeeBps + swapSlippageBps, BPS);
        priceImpactUsdMicro = mulDivCeil(
          optimalFlashLoanUsdMicro * optimalFlashLoanUsdMicro,
          impactCoeffWad,
          effectiveLiquidityUsdMicro * WAD,
        );
        totalCostUsdMicro =
          flashLoanFeeUsdMicro + mintRedeemFeeUsdMicro + swapAndSlippageUsdMicro + priceImpactUsdMicro + gasCostUsdMicro;
        netProfitUsdMicro = grossProfitUsdMicro - totalCostUsdMicro;
        netMarginBps = (netProfitUsdMicro * BPS) / optimalFlashLoanUsdMicro;

        if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
        else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
        else if (netMarginBps < minNetMarginBps) skipReason = "BELOW_MIN_NET_MARGIN_HURDLE";
      }
    }
  }

  const executable = skipReason === null;
  return {
    ...base,
    direction,
    action: executable ? ACTION_EXECUTE : ACTION_SKIP,
    executable,
    skipReason,
    ptPriceInSyWad,
    ytPriceInSyWad,
    sumPtYtWad,
    parityDeviationWad,
    absParityDeviationWad,
    parityDeviationBp,
    absParityDeviationBp,
    grossSpreadBp,
    totalLinearFeeBps,
    netLinearEdgeBp,
    secondsToMaturity: input.maturityS > input.nowS ? input.maturityS - input.nowS : 0n,
    effectiveLiquidityUsdMicro,
    unconstrainedOptimalUsdMicro,
    optimalFlashLoanUsdMicro: executable ? optimalFlashLoanUsdMicro : 0n,
    grossProfitUsdMicro,
    flashLoanFeeUsdMicro,
    mintRedeemFeeUsdMicro,
    swapAndSlippageUsdMicro,
    priceImpactUsdMicro,
    gasCostUsdMicro,
    totalCostUsdMicro,
    netProfitUsdMicro,
    netMarginBps,
  };
}

/**
 * Evaluate near-maturity PT pull-to-par mispricing AND matured PT atomic 1:1 SY redemption.
 */
export function evaluatePtMaturityConvergence(input, cfg = {}) {
  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 3n * USD_MICRO;
  const minNetMarginBps = cfg.minNetMarginBps ?? 2n;
  const maxTelemetryAgeMs = cfg.maxTelemetryAgeMs ?? 30_000n;
  const maxHorizonS = cfg.maxMaturityHorizonS ?? 14n * 86_400n;

  const opportunityId = reqId("opportunityId", input.opportunityId);
  const chain = reqId("chain", input.chain).toLowerCase();
  const marketSymbol = reqId("marketSymbol", input.marketSymbol);
  const sySymbol = reqId("sySymbol", input.sySymbol || "SY");

  const base = {
    scanner: SCANNER_NAME,
    ...PENDLE_STATIC_SIZING,
    subStrategy: "pendle_maturity_convergence",
    opportunityId,
    chain,
    chainId: input.chainId ?? null,
    marketSymbol,
    sySymbol,
    convergenceMode: MATURITY_MODE_NONE,
    action: ACTION_SKIP,
    executable: false,
    skipReason: null,
    zeroCapitalRequired: false,
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
  };

  if (typeof input.ptPriceInSyWad !== "bigint" || input.ptPriceInSyWad <= 0n || input.ptPriceInSyWad > MAX_PT_OR_YT_IN_SY_WAD) {
    return { ...base, skipReason: "INVALID_PT_PRICE" };
  }
  if (typeof input.maturityS !== "bigint" || input.maturityS <= 0n) {
    return { ...base, skipReason: "INVALID_MATURITY" };
  }
  if (typeof input.nowS !== "bigint" || input.nowS <= 0n) {
    return { ...base, skipReason: "INVALID_CLOCK" };
  }

  const ptPriceInSyWad = input.ptPriceInSyWad;
  const remainingS = input.maturityS > input.nowS ? input.maturityS - input.nowS : 0n;
  const matured = remainingS === 0n;

  // The benchmark yield and the borrow cost are rates and never default: a pull-to-par row without both is refused.
  // A matured PT redeems 1:1 and uses neither (the 0 below feeds only terms that are zero at maturity).
  if (!matured && (typeof input.benchmarkApyBps !== "bigint" || typeof input.borrowCostApyBps !== "bigint")) {
    return { ...base, skipReason: remainingS > maxHorizonS ? "BEYOND_MATURITY_HORIZON" : "PULL_TO_PAR_RATES_REQUIRED" };
  }
  const benchmarkApyBps = reqBps("benchmarkApyBps", input.benchmarkApyBps ?? 0n, { max: 50_000n });
  const borrowCostApyBps = reqBps("borrowCostApyBps", input.borrowCostApyBps ?? 0n, { max: 50_000n });
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", input.flashLoanFeeBps ?? 0n);
  const redeemFeeBps = reqBps("redeemFeeBps", input.redeemFeeBps ?? 2n);
  const swapFeeBps = reqBps("swapFeeBps", input.swapFeeBps ?? 5n);
  const swapSlippageBps = reqBps("swapSlippageBps", input.swapSlippageBps ?? 5n);
  const ptAmmLiquidityUsdMicro = reqBig("ptAmmLiquidityUsdMicro", input.ptAmmLiquidityUsdMicro ?? 0n);
  const maxNotionalUsdMicro = reqBig("maxNotionalUsdMicro", input.maxNotionalUsdMicro ?? 250_000n * USD_MICRO);
  const gasCostUsdMicro = reqBig("gasCostUsdMicro", input.gasCostUsdMicro ?? 0n);
  const impactCoeffWad = reqPos("impactCoeffWad", input.impactCoeffWad ?? WAD);
  const marketPaused = Boolean(input.marketPaused);

  // Fair PT pull-to-par price in SY: 1 / (1 + benchmarkApy * tau); exact 1.0 SY at/after maturity.
  const benchmarkApyWad = mulDivCeil(benchmarkApyBps, WAD, BPS);
  const discountTermWad = matured ? 0n : mulDivCeil(benchmarkApyWad, remainingS, SECONDS_PER_YEAR);
  const fairPtInSyWad = matured ? WAD : mulDivFloor(WAD, WAD, WAD + discountTermWad);

  const discountToParWad = ptPriceInSyWad < WAD ? mulDivFloor(WAD - ptPriceInSyWad, WAD, ptPriceInSyWad) : 0n;
  const discountToParBp = mulDivFloor(discountToParWad, BPS, WAD);
  const mispricingVsFairWad =
    ptPriceInSyWad < fairPtInSyWad ? mulDivFloor(fairPtInSyWad - ptPriceInSyWad, WAD, ptPriceInSyWad) : 0n;
  const mispricingVsFairBp = mulDivFloor(mispricingVsFairWad, BPS, WAD);
  const impliedAnnualizedYieldBp =
    !matured && ptPriceInSyWad < WAD
      ? mulDivFloor(WAD - ptPriceInSyWad, BPS * SECONDS_PER_YEAR, ptPriceInSyWad * remainingS)
      : 0n;

  const carryFeeWad = matured
    ? 0n
    : mulDivCeil(mulDivCeil(borrowCostApyBps, WAD, BPS), remainingS, SECONDS_PER_YEAR);
  const carryFeeBps = mulDivCeil(carryFeeWad, BPS, WAD);
  const executionFeeBps = (matured ? flashLoanFeeBps : 0n) + redeemFeeBps + swapFeeBps + swapSlippageBps;
  const executionFeeWad = mulDivCeil(executionFeeBps, WAD, BPS);

  const grossEdgeWad = discountToParWad;
  const netLinearEdgeWad = grossEdgeWad - executionFeeWad - carryFeeWad;
  const netLinearEdgeBp = (netLinearEdgeWad * BPS) / WAD;

  const convergenceMode = matured
    ? MATURITY_MODE_ATOMIC_REDEEM
    : remainingS <= maxHorizonS
      ? MATURITY_MODE_PULL_TO_PAR
      : MATURITY_MODE_NONE;

  let skipReason = null;
  if (input.timestampMs !== undefined && input.nowMs !== undefined) {
    skipReason = freshnessSkip(input.timestampMs, input.nowMs, maxTelemetryAgeMs);
  }
  if (!skipReason && marketPaused) skipReason = "MARKET_PAUSED";
  if (!skipReason && !matured && remainingS > maxHorizonS) skipReason = "BEYOND_MATURITY_HORIZON";
  if (!skipReason && ptPriceInSyWad >= WAD) skipReason = "PT_AT_OR_ABOVE_PAR";
  if (!skipReason && !matured && ptPriceInSyWad >= fairPtInSyWad) skipReason = "PT_AT_OR_ABOVE_FAIR_VALUE";
  if (!skipReason && netLinearEdgeWad <= 0n) skipReason = "INSIDE_CONVERGENCE_COST_BAND";
  if (!skipReason && ptAmmLiquidityUsdMicro <= 0n) skipReason = "ZERO_AMM_LIQUIDITY";
  if (!skipReason && maxNotionalUsdMicro <= 0n) skipReason = "ZERO_CAPACITY";

  let unconstrainedOptimalUsdMicro = 0n;
  let optimalNotionalUsdMicro = 0n;
  let grossProfitUsdMicro = 0n;
  let executionFeeUsdMicro = 0n;
  let carryCostUsdMicro = 0n;
  let priceImpactUsdMicro = 0n;
  let totalCostUsdMicro = 0n;
  let netProfitUsdMicro = 0n;
  let netMarginBps = 0n;

  if (!skipReason) {
    unconstrainedOptimalUsdMicro = mulDivFloor(netLinearEdgeWad, ptAmmLiquidityUsdMicro, 2n * impactCoeffWad);
    optimalNotionalUsdMicro = minBig(unconstrainedOptimalUsdMicro, maxNotionalUsdMicro);
    if (optimalNotionalUsdMicro <= 0n) {
      skipReason = "ZERO_OPTIMAL_SIZE";
    } else {
      grossProfitUsdMicro = mulDivFloor(optimalNotionalUsdMicro, grossEdgeWad, WAD);
      executionFeeUsdMicro = mulDivCeil(optimalNotionalUsdMicro, executionFeeBps, BPS);
      carryCostUsdMicro = mulDivCeil(optimalNotionalUsdMicro, carryFeeWad, WAD);
      priceImpactUsdMicro = mulDivCeil(
        optimalNotionalUsdMicro * optimalNotionalUsdMicro,
        impactCoeffWad,
        ptAmmLiquidityUsdMicro * WAD,
      );
      totalCostUsdMicro = executionFeeUsdMicro + carryCostUsdMicro + priceImpactUsdMicro + gasCostUsdMicro;
      netProfitUsdMicro = grossProfitUsdMicro - totalCostUsdMicro;
      netMarginBps = (netProfitUsdMicro * BPS) / optimalNotionalUsdMicro;

      if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
      else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
      else if (netMarginBps < minNetMarginBps) skipReason = "BELOW_MIN_NET_MARGIN_HURDLE";
    }
  }

  const executable = skipReason === null;
  return {
    ...base,
    convergenceMode,
    action: executable ? ACTION_EXECUTE : ACTION_SKIP,
    executable,
    skipReason,
    zeroCapitalRequired: matured,
    ptPriceInSyWad,
    fairPtInSyWad,
    secondsToMaturity: remainingS,
    discountToParBp,
    mispricingVsFairBp,
    impliedAnnualizedYieldBp,
    carryFeeBps,
    executionFeeBps,
    netLinearEdgeBp,
    unconstrainedOptimalUsdMicro,
    optimalNotionalUsdMicro: executable ? optimalNotionalUsdMicro : 0n,
    grossProfitUsdMicro,
    executionFeeUsdMicro,
    carryCostUsdMicro,
    priceImpactUsdMicro,
    gasCostUsdMicro,
    totalCostUsdMicro,
    netProfitUsdMicro,
    netMarginBps,
  };
}

/**
 * Pendle sizing still uses the configured AMM depth: this bot has no exact Pendle market-math quoter (the logit curve
 * needs LogExpMath), so a numeric optimum against a live read is not possible here. Every Pendle result and plan says so.
 */
export const PENDLE_STATIC_SIZING = Object.freeze({ sizing: "static_fallback", sizingFallbackReason: "NO_EXACT_PENDLE_QUOTER" });

export function buildPendlePlan(result) {
  if (result.subStrategy === "pendle_parity_arb") {
    return {
      kind: "PENDLE_PARITY_ARB_PLAN",
      scanner: SCANNER_NAME,
      ...PENDLE_STATIC_SIZING,
      opportunityId: result.opportunityId,
      chain: result.chain,
      chainId: result.chainId ?? null,
      marketSymbol: result.marketSymbol,
      direction: result.direction,
      parityDeviationBp: result.parityDeviationBp,
      optimalFlashLoanUsdMicro: result.optimalFlashLoanUsdMicro,
      grossProfitUsdMicro: result.grossProfitUsdMicro,
      totalCostUsdMicro: result.totalCostUsdMicro,
      netProfitUsdMicro: result.netProfitUsdMicro,
      netMarginBps: result.netMarginBps,
      level: result.direction === PARITY_DIR_MINT_SELL ? "FLASH_MINT_PARITY" : "FLASH_REDEEM_PARITY",
      dryRun: true,
      broadcast: BROADCAST_CAPABLE,
      steps:
        result.direction === PARITY_DIR_MINT_SELL
          ? [
              `0bp flash borrow ${result.sySymbol} (${result.optimalFlashLoanUsdMicro} usdMicro)`,
              `mint 1:1 PT + YT for ${result.marketSymbol}`,
              `sell PT (${result.ptPriceInSyWad}) + YT (${result.ytPriceInSyWad}) > 1.0 SY & repay flash loan`,
            ]
          : [
              `0bp flash borrow ${result.sySymbol} (${result.optimalFlashLoanUsdMicro} usdMicro)`,
              `buy equal PT (${result.ptPriceInSyWad}) + YT (${result.ytPriceInSyWad}) < 1.0 SY`,
              `redeem PT + YT -> 1.0 ${result.sySymbol} atomically & repay flash loan`,
            ],
    };
  }
  return {
    kind: "PENDLE_MATURITY_CONVERGENCE_PLAN",
    scanner: SCANNER_NAME,
    ...PENDLE_STATIC_SIZING,
    opportunityId: result.opportunityId,
    chain: result.chain,
    chainId: result.chainId ?? null,
    marketSymbol: result.marketSymbol,
    convergenceMode: result.convergenceMode,
    secondsToMaturity: result.secondsToMaturity,
    discountToParBp: result.discountToParBp,
    mispricingVsFairBp: result.mispricingVsFairBp,
    optimalNotionalUsdMicro: result.optimalNotionalUsdMicro,
    grossProfitUsdMicro: result.grossProfitUsdMicro,
    totalCostUsdMicro: result.totalCostUsdMicro,
    netProfitUsdMicro: result.netProfitUsdMicro,
    level: result.convergenceMode,
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
    steps:
      result.convergenceMode === MATURITY_MODE_ATOMIC_REDEEM
        ? [
            `0bp flash borrow ${result.sySymbol} (${result.optimalNotionalUsdMicro} usdMicro)`,
            `buy matured discounted PT at ${result.ptPriceInSyWad} SY`,
            `redeem matured PT -> 1.0 ${result.sySymbol} atomically & repay flash loan`,
          ]
        : [
            `stage near-maturity PT pull-to-par trade (${result.optimalNotionalUsdMicro} usdMicro, ${result.secondsToMaturity}s left)`,
            `capture ${result.mispricingVsFairBp} bp discount vs fair ${result.fairPtInSyWad} SY`,
          ],
  };
}

export function pendleArbConfigFromEnv(env = process.env) {
  const enabled = parseFlag01("PENDLE_ARB_ENABLED", env.PENDLE_ARB_ENABLED, true);
  const rpcUrls = splitList(env.PENDLE_ARB_RPC_URLS || env.ORACLE_REBASE_RPC_URLS);
  const chainId = reqInt("PENDLE_ARB_CHAIN_ID", Number(env.PENDLE_ARB_CHAIN_ID || 1), { min: 1 });
  return {
    enabled,
    rpcUrls,
    chainId,
    chainName: scannerChainName("PENDLE_ARB_CHAIN_NAME", env.PENDLE_ARB_CHAIN_NAME, chainId),
    marketsFile: env.PENDLE_ARB_MARKETS_FILE || "",
    minNetProfitUsdMicro: parseDecimalToScaled("PENDLE_ARB_MIN_NET_PROFIT_USD", env.PENDLE_ARB_MIN_NET_PROFIT_USD || "3", 6),
    minNetMarginBps: BigInt(reqInt("PENDLE_ARB_MIN_NET_MARGIN_BPS", Number(env.PENDLE_ARB_MIN_NET_MARGIN_BPS || 2), { min: 0 })),
    maxTelemetryAgeMs: BigInt(reqInt("PENDLE_ARB_MAX_TELEMETRY_AGE_MS", Number(env.PENDLE_ARB_MAX_TELEMETRY_AGE_MS || 30_000), { min: 100 })),
    maxMaturityHorizonS: BigInt(reqInt("PENDLE_ARB_MAX_MATURITY_DAYS", Number(env.PENDLE_ARB_MAX_MATURITY_DAYS || 14), { min: 1, max: 365 })) * 86_400n,
  };
}

export function samplePendleInputs(nowMs) {
  const nowS = BigInt(Math.floor(nowMs / 1000));
  const nowBigMs = BigInt(nowMs);
  return {
    parity: [
      // 1. PT + YT < 1.0 SY (-70 bp dislocation -> FLASH_BUY_PT_YT_AND_REDEEM)
      {
        opportunityId: "pendle-arb-susde-parity-buy-01",
        chain: "arbitrum",
        marketSymbol: "PT-YT-sUSDe-25DEC2026",
        sySymbol: "SY-sUSDe",
        ptPriceInSyWad: 931_000_000_000_000_000n, // 0.9310 SY
        ytPriceInSyWad: 62_000_000_000_000_000n, // 0.0620 SY => sum = 0.9930 SY (-70 bp!)
        syPriceUsdMicro: 1_140_000n,
        maturityS: nowS + 45n * 86_400n,
        nowS,
        nowMs: nowBigMs,
        timestampMs: nowBigMs - 800n,
        ptAmmLiquidityUsdMicro: 20_000_000n * USD_MICRO,
        ytAmmLiquidityUsdMicro: 4_000_000n * USD_MICRO,
        maxFlashLoanUsdMicro: 500_000n * USD_MICRO,
        flashLoanFeeBps: 0n,
        mintRedeemFeeBps: 5n,
        swapFeeBps: 10n,
        swapSlippageBps: 5n,
        gasCostUsdMicro: 400_000n, // $0.40
      },
      // 2. PT + YT > 1.0 SY (+85 bp dislocation -> FLASH_MINT_AND_SELL_PT_YT)
      {
        opportunityId: "pendle-eth-weeth-parity-mint-02",
        chain: "ethereum",
        marketSymbol: "PT-YT-weETH-25DEC2026",
        sySymbol: "SY-weETH",
        ptPriceInSyWad: 942_000_000_000_000_000n, // 0.9420 SY
        ytPriceInSyWad: 66_500_000_000_000_000n, // 0.0665 SY => sum = 1.0085 SY (+85 bp!)
        syPriceUsdMicro: 3_350_000_000n,
        maturityS: nowS + 60n * 86_400n,
        nowS,
        nowMs: nowBigMs,
        timestampMs: nowBigMs - 700n,
        ptAmmLiquidityUsdMicro: 35_000_000n * USD_MICRO,
        ytAmmLiquidityUsdMicro: 6_000_000n * USD_MICRO,
        maxFlashLoanUsdMicro: 800_000n * USD_MICRO,
        flashLoanFeeBps: 0n,
        mintRedeemFeeBps: 5n,
        swapFeeBps: 10n,
        swapSlippageBps: 5n,
        gasCostUsdMicro: 14n * USD_MICRO,
      },
      // 3. Aligned market (0.9400 + 0.0600 = 1.0000 SY -> skipped cleanly)
      {
        opportunityId: "pendle-base-usds-aligned-03",
        chain: "base",
        marketSymbol: "PT-YT-sUSDS-25DEC2026",
        sySymbol: "SY-sUSDS",
        ptPriceInSyWad: 940_000_000_000_000_000n,
        ytPriceInSyWad: 60_000_000_000_000_000n,
        syPriceUsdMicro: 1_060_000n,
        maturityS: nowS + 50n * 86_400n,
        nowS,
        nowMs: nowBigMs,
        timestampMs: nowBigMs - 500n,
        ptAmmLiquidityUsdMicro: 15_000_000n * USD_MICRO,
        ytAmmLiquidityUsdMicro: 3_000_000n * USD_MICRO,
        maxFlashLoanUsdMicro: 300_000n * USD_MICRO,
        gasCostUsdMicro: 200_000n,
      },
    ],
    maturity: [
      // 4. Matured PT trading at 0.9955 SY -> zero-capital atomic 1:1 SY redemption!
      {
        opportunityId: "pendle-arb-pt-matured-redeem-04",
        chain: "arbitrum",
        marketSymbol: "PT-sUSDe-MATURED",
        sySymbol: "SY-sUSDe",
        ptPriceInSyWad: 995_500_000_000_000_000n, // 0.9955 SY (~45.2 bp discount to par!)
        maturityS: nowS - 120n, // already matured 2 minutes ago
        nowS,
        nowMs: nowBigMs,
        timestampMs: nowBigMs - 600n,
        ptAmmLiquidityUsdMicro: 12_000_000n * USD_MICRO,
        maxNotionalUsdMicro: 300_000n * USD_MICRO,
        flashLoanFeeBps: 0n,
        redeemFeeBps: 2n,
        swapFeeBps: 5n,
        swapSlippageBps: 5n,
        gasCostUsdMicro: 350_000n,
      },
    ],
  };
}

export async function scanPendleArb({ cfg, rpc, nowMs = Date.now(), sample = false, trustedTimes = [], headLiveness = null } = {}) {
  if (!cfg.enabled) {
    return { scanner: SCANNER_NAME, status: "DISABLED", results: [], plans: [], summary: {} };
  }
  if (sample) {
    const fixtures = samplePendleInputs(nowMs);
    const withChain = (inp) => ({ ...inp, chainId: CHAIN_IDS_BY_NAME[inp.chain] ?? null });
    const parityResults = fixtures.parity.map((inp) => evaluatePendleParityArb(withChain(inp), cfg));
    const maturityResults = fixtures.maturity.map((inp) => evaluatePtMaturityConvergence(withChain(inp), cfg));
    const results = [...parityResults, ...maturityResults];
    const plans = results.filter((r) => r.executable).map(buildPendlePlan);
    return {
      scanner: SCANNER_NAME,
      status: "OK",
      results,
      plans,
      summary: {
        mode: "offline_sample",
        parityEvaluated: parityResults.length,
        maturityEvaluated: maturityResults.length,
        executableCount: plans.length,
      },
    };
  }
  if (!rpc || !cfg.marketsFile) {
    return { scanner: SCANNER_NAME, status: "UNCONFIGURED", results: [], plans: [], summary: {} };
  }

  try {
    const markets = readJsonFile("PENDLE_ARB_MARKETS_FILE", cfg.marketsFile);
    if (!Array.isArray(markets) || !markets.length) {
      throw new SafetyError("INPUT_FILE_INVALID", "markets file must be a non-empty JSON array");
    }
    const calls = [];
    const callMeta = [];

    for (let idx = 0; idx < markets.length; idx++) {
      const m = markets[idx];
      const marketAddr = reqAddress(`markets[${idx}].marketAddress`, m.marketAddress);
      calls.push({ target: marketAddr, fn: FN_PENDLE_EXPIRY, args: [] });
      callMeta.push({ idx, role: "expiry" });
      if (m.oracleAddress) {
        const oracleAddr = reqAddress(`markets[${idx}].oracleAddress`, m.oracleAddress);
        const twapDuration = BigInt(reqInt(`markets[${idx}].twapDurationS`, Number(m.twapDurationS ?? 1), { min: 1, max: 86_400 }));
        calls.push({ target: oracleAddr, fn: FN_PENDLE_GET_PT_TO_SY_RATE, args: [marketAddr, twapDuration] });
        callMeta.push({ idx, role: "ptRate" });
      }
    }

    const { head, replies, chainId, liveness } = await readAtLiveHead(rpc, calls, {
      chainId: cfg.chainId, nowMs, maxHeadAgeMs: cfg.maxTelemetryAgeMs ?? 30_000n, trustedTimes, headLiveness,
    });
    const chainName = chainNameForId(chainId);
    const onChain = markets.map((m) => ({
      // Maturity is the market's own expiry() at this block and nothing else: a failed read leaves null
      // (INVALID_MATURITY). A `maturityS` typed into the markets file is only a cross-check (see below).
      expiryS: null,
      // A configured on-chain PT oracle is the only PT price source: a failed read leaves null (INVALID_PT_PRICE), it
      // never falls back to the static `ptPriceInSy` typed into the markets file.
      ptRateWad: !m.oracleAddress && m.ptPriceInSy ? parseDecimalToScaled("ptPriceInSy", m.ptPriceInSy, 18) : null,
    }));

    for (let i = 0; i < replies.length; i++) {
      const { idx, role } = callMeta[i];
      if (!replies[i].ok) continue;
      if (role === "expiry") onChain[idx].expiryS = replies[i].value[0];
      else if (role === "ptRate") onChain[idx].ptRateWad = replies[i].value[0];
    }

    const nowBigMs = BigInt(nowMs);
    const results = [];
    const ids = markets.map((m, idx) => m.opportunityId || `pendle-${chainName}-${idx}`);
    assertUniqueOpportunityIds(ids, "markets file");
    for (let idx = 0; idx < markets.length; idx++) {
      const m = markets[idx];
      const oc = onChain[idx];
      const id = ids[idx];
      // A row that claims another chain than the verified one, or a typed maturity that disagrees with expiry(), is refused.
      const rowSkip = rowChainSkip(m, chainId)
        ?? (m.maturityS !== undefined && oc.expiryS !== null && String(m.maturityS) !== String(oc.expiryS) ? "MATURITY_CONFIG_MISMATCH" : null);
      if (rowSkip) {
        results.push({ scanner: SCANNER_NAME, opportunityId: reqId("opportunityId", id), chain: chainName, chainId, action: ACTION_SKIP, executable: false, skipReason: rowSkip, dryRun: true, broadcast: BROADCAST_CAPABLE });
        continue;
      }
      const ptPriceInSyWad = oc.ptRateWad;
      const ytPriceInSyWad = m.ytPriceInSy !== undefined ? parseDecimalToScaled("ytPriceInSy", m.ytPriceInSy, 18) : null;
      const syPriceUsdMicro = parseDecimalToScaled("syPriceUsd", m.syPriceUsd ?? "1", 6);
      const ptAmmLiquidityUsdMicro = parseDecimalToScaled("ptAmmLiquidityUsd", m.ptAmmLiquidityUsd ?? "10000000", 6);
      const ytAmmLiquidityUsdMicro = parseDecimalToScaled("ytAmmLiquidityUsd", m.ytAmmLiquidityUsd ?? "2000000", 6);
      const maxFlashLoanUsdMicro = parseDecimalToScaled("maxFlashLoanUsd", m.maxFlashLoanUsd ?? "300000", 6);
      const gasCostUsdMicro = parseDecimalToScaled("gasCostUsd", m.gasCostUsd ?? "1", 6);

      if (ytPriceInSyWad !== null) {
        results.push(
          evaluatePendleParityArb(
            {
              opportunityId: `${id}-parity`,
              chain: chainName,
              chainId,
              marketSymbol: m.marketSymbol || id,
              sySymbol: m.sySymbol || "SY",
              ptPriceInSyWad,
              ytPriceInSyWad,
              syPriceUsdMicro,
              maturityS: oc.expiryS,
              nowS: head.timestampS,
              nowMs: nowBigMs,
              timestampMs: nowBigMs,
              ptAmmLiquidityUsdMicro,
              ytAmmLiquidityUsdMicro,
              maxFlashLoanUsdMicro,
              flashLoanFeeBps: BigInt(m.flashLoanFeeBps ?? 0),
              mintRedeemFeeBps: BigInt(m.mintRedeemFeeBps ?? 5),
              swapFeeBps: BigInt(m.swapFeeBps ?? 10),
              swapSlippageBps: BigInt(m.swapSlippageBps ?? 5),
              gasCostUsdMicro,
            },
            cfg,
          ),
        );
      }

      results.push(
        evaluatePtMaturityConvergence(
          {
            opportunityId: `${id}-maturity`,
            chain: chainName,
            chainId,
            marketSymbol: m.marketSymbol || id,
            sySymbol: m.sySymbol || "SY",
            ptPriceInSyWad,
            maturityS: oc.expiryS,
            nowS: head.timestampS,
            nowMs: nowBigMs,
            timestampMs: nowBigMs,
            benchmarkApyBps: m.benchmarkApyBps !== undefined ? BigInt(m.benchmarkApyBps) : undefined,
            borrowCostApyBps: m.borrowCostApyBps !== undefined ? BigInt(m.borrowCostApyBps) : undefined,
            ptAmmLiquidityUsdMicro,
            maxNotionalUsdMicro: maxFlashLoanUsdMicro,
            gasCostUsdMicro,
          },
          cfg,
        ),
      );
    }

    const plans = results.filter((r) => r.executable).map(buildPendlePlan);
    return {
      scanner: SCANNER_NAME,
      status: "OK",
      chainId, // the chain this scan's RPC was verified to be
      results,
      plans,
      summary: {
        headEvidence: liveness.evidence,
        blockNumber: head.number,
        blockTimestampS: head.timestampS,
        evaluations: results.length,
        executableCount: plans.length,
      },
    };
  } catch (e) {
    return {
      scanner: SCANNER_NAME,
      status: "ERROR",
      error: e?.code || "SCAN_ERROR",
      results: [],
      plans: [],
      summary: { detail: errText(e, 180) },
    };
  }
}
