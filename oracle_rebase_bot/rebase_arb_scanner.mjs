/**
 * APEX LST & Yield-Bearing Token Rebase-Block Arb Scanner (Wave 18-B, Pure Lane A).
 *
 * Tracks on-chain `convertToAssets(1e18)` / `getPooledEthByShares(1e18)` / `getRate()` exchange rates
 * for `wstETH`, `weETH`, `kHYPE`, `sUSDe`, `sUSDS` against lagging DEX pool spot ratios (`sqrtPriceX96`
 * or V2 reserves). Detects exact rebase-block rate jumps (`deltaRateBp`) where DEX LPs lag the updated
 * redemption rate and computes zero-capital concave optimal flash-swap arb size & exact BigInt net profit
 * after flash fee, DEX fee, vault fee, quadratic price impact, and gas.
 *
 * Mirrors `apex/oracle_lag_and_rebase_arb_engine.py` Verticals 1 & 3 in pure exact BigInt.
 * Strictly dry-run / read-only (`broadcast: false`).
 */
import {
  WAD,
  BPS,
  USD_MICRO,
  Q192,
  BROADCAST_CAPABLE,
  SafetyError,
  FN_CONVERT_TO_ASSETS,
  FN_GET_POOLED_ETH_BY_SHARES,
  FN_GET_RATE,
  FN_SLOT0,
  FN_GET_RESERVES,
  absBig,
  minBig,
  mulDivFloor,
  mulDivCeil,
  isqrt,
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
  maxBig,
  callMany,
  toQuantity,
} from "./rpc_safety.mjs";
import {
  DEFAULT_TICK_SCAN_COUNT, FN_BALANCE_OF, FN_MAX_DEPOSIT, FN_POOL_FEE, FN_POOL_LIQUIDITY, FN_POOL_TICK_SPACING, FN_POOL_TICKS, FN_TICK_BITMAP,
  INT16_MAX, INT16_MIN, MAX_TICK, MAX_TICK_SCAN_COUNT, MAX_V3_TICK_SPACING, MIN_TICK, SIZING_LIVE, SIZING_STATIC_FALLBACK, assertSlot0Consistent, planV3Ticks, quoteV2ExactIn, quoteV3ExactIn,
  sizeRebaseRouteExact, sqrtPriceAtTick, v3BitmapWords, v3Boundaries, v3OnChainStops, validateV3Pool,
} from "./rebase_live_depth.mjs";

export const SCANNER_NAME = "rebase_arb";
export const ACTION_EXECUTE = "EXECUTE";
export const ACTION_SKIP = "SKIP";

export const DIR_BUY_DEX_REDEEM_VAULT = "BUY_DEX_REDEEM_VAULT";
export const DIR_DEPOSIT_VAULT_SELL_DEX = "DEPOSIT_VAULT_SELL_DEX";
export const DIR_NO_DISLOCATION = "NO_DISLOCATION";

const MAX_UINT160 = (1n << 160n) - 1n;

/**
 * Exact pure-BigInt conversion from Uniswap V3/V4 `sqrtPriceX96` to asset-per-vault-share WAD (1e18).
 */
export function poolRateWadFromSqrtPriceX96(
  sqrtPriceX96,
  { token0Decimals = 18, token1Decimals = 18, vaultIsToken0 = true, roundUp = false } = {},
) {
  const sp = reqPos("sqrtPriceX96", sqrtPriceX96, MAX_UINT160);
  const dec0 = reqInt("token0Decimals", token0Decimals, { min: 0, max: 36 });
  const dec1 = reqInt("token1Decimals", token1Decimals, { min: 0, max: 36 });
  const scale0 = 10n ** BigInt(dec0);
  const scale1 = 10n ** BigInt(dec1);
  const sp2 = sp * sp;
  const div = roundUp ? mulDivCeil : mulDivFloor;
  const rateWad = vaultIsToken0 ? div(sp2 * WAD, scale0, Q192 * scale1) : div(Q192 * WAD, scale1, sp2 * scale0);
  if (rateWad <= 0n) throw new SafetyError("INVALID_INPUT", "decoded pool rate is zero");
  return rateWad;
}

/**
 * Inverse helper: encode an asset-per-vault-share WAD rate into Uniswap V3/V4 integer Q64.96 `sqrtPriceX96`.
 */
export function sqrtPriceX96FromRateWad(
  rateWad,
  { token0Decimals = 18, token1Decimals = 18, vaultIsToken0 = true } = {},
) {
  const r = reqPos("rateWad", rateWad);
  const dec0 = reqInt("token0Decimals", token0Decimals, { min: 0, max: 36 });
  const dec1 = reqInt("token1Decimals", token1Decimals, { min: 0, max: 36 });
  const scale0 = 10n ** BigInt(dec0);
  const scale1 = 10n ** BigInt(dec1);
  const sp2 = vaultIsToken0
    ? (r * Q192 * scale1) / (WAD * scale0)
    : (WAD * Q192 * scale1) / (r * scale0);
  const sp = isqrt(sp2);
  if (sp <= 0n || sp > MAX_UINT160) throw new SafetyError("INVALID_INPUT", "encoded sqrtPriceX96 out of range");
  return sp;
}

/**
 * Compute asset-per-vault-share WAD spot rate from constant-product V2 pool reserves.
 */
export function poolRateWadFromReserves(
  reserveVaultRaw,
  reserveAssetRaw,
  { vaultDecimals, assetDecimals, roundUp = false } = {},
) {
  const rv = reqPos("reserveVaultRaw", reserveVaultRaw);
  const ra = reqPos("reserveAssetRaw", reserveAssetRaw);
  const vDec = reqInt("vaultDecimals", vaultDecimals, { min: 0, max: 36 }); // required: decimals never default
  const aDec = reqInt("assetDecimals", assetDecimals, { min: 0, max: 36 });
  const rateWad = (roundUp ? mulDivCeil : mulDivFloor)(ra * WAD, 10n ** BigInt(vDec), rv * 10n ** BigInt(aDec));
  if (rateWad <= 0n) throw new SafetyError("INVALID_INPUT", "decoded reserve rate is zero");
  return rateWad;
}

/**
 * Evaluate a single LST / ERC-4626 rebase-block jump vs lagging DEX pool spot ratio.
 * All rates in WAD (1e18), all monetary amounts in USD micro-units (1e6).
 */
export function evaluateRebaseArb(input, cfg = {}) {
  const minNetProfitUsdMicro = cfg.minNetProfitUsdMicro ?? 2n * USD_MICRO;
  const minNetMarginBps = cfg.minNetMarginBps ?? 1n;
  const maxTelemetryAgeMs = cfg.maxTelemetryAgeMs ?? 30_000n;
  const maxRepricingWindowBlocks = cfg.maxRepricingWindowBlocks ?? 5n;
  const minRebaseJumpBp = cfg.minRebaseJumpBp ?? 0n;

  const opportunityId = reqId("opportunityId", input.opportunityId);
  const chain = reqId("chain", input.chain).toLowerCase();
  const vaultProtocol = reqId("vaultProtocol", input.vaultProtocol).toLowerCase();
  const vaultSymbol = reqId("vaultSymbol", input.vaultSymbol);
  const assetSymbol = reqId("assetSymbol", input.assetSymbol);

  const base = {
    scanner: SCANNER_NAME,
    opportunityId,
    chain,
    chainId: input.chainId ?? null,
    vaultProtocol,
    vaultSymbol,
    assetSymbol,
    rateMethod: String(input.rateMethod || "convertToAssets"),
    accrualMechanic: String(input.accrualMechanic || "discrete_rebase"),
    direction: DIR_NO_DISLOCATION,
    action: ACTION_SKIP,
    executable: false,
    skipReason: null,
    zeroCapitalRequired: true,
    zeroExcessRevertGuaranteed: true,
    bufferCapped: false,
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
  };

  // Fail-closed rate & telemetry validation
  if (typeof input.prevRateWad !== "bigint" || input.prevRateWad <= 0n) {
    return { ...base, skipReason: "INVALID_PREV_RATE" };
  }
  if (typeof input.newRateWad !== "bigint" || input.newRateWad <= 0n) {
    return { ...base, skipReason: "INVALID_NEW_RATE" };
  }

  // The pool rate is an integer division. `poolRateWad` is rounded DOWN and `poolRateUpWad` UP, and each direction
  // uses the one that makes its spread SMALLER (round against ourselves). Token decimals and the pool orientation are
  // never assumed: a sqrtPrice without them is refused.
  let poolRateWad;
  let poolRateUpWad;
  try {
    if (input.poolSqrtPriceX96 !== undefined && input.poolSqrtPriceX96 !== null) {
      const { token0Decimals, token1Decimals, vaultIsToken0 } = input;
      if (!Number.isSafeInteger(token0Decimals) || !Number.isSafeInteger(token1Decimals) || typeof vaultIsToken0 !== "boolean") {
        return { ...base, skipReason: "POOL_DECIMALS_REQUIRED" };
      }
      poolRateWad = poolRateWadFromSqrtPriceX96(input.poolSqrtPriceX96, { token0Decimals, token1Decimals, vaultIsToken0 });
      poolRateUpWad = poolRateWadFromSqrtPriceX96(input.poolSqrtPriceX96, { token0Decimals, token1Decimals, vaultIsToken0, roundUp: true });
    } else if (typeof input.poolRateWad === "bigint" && input.poolRateWad > 0n) {
      poolRateWad = input.poolRateWad;
      poolRateUpWad = typeof input.poolRateUpWad === "bigint" && input.poolRateUpWad >= poolRateWad ? input.poolRateUpWad : poolRateWad + 1n;
    } else {
      return { ...base, skipReason: "INVALID_POOL_RATE" };
    }
  } catch {
    return { ...base, skipReason: "INVALID_POOL_RATE" };
  }

  const prevRateWad = input.prevRateWad;
  const newRateWad = input.newRateWad;
  const deltaRateBp = ((newRateWad - prevRateWad) * BPS) / prevRateWad;
  const rebaseJumpDetected = deltaRateBp > 0n && deltaRateBp >= (input.minRebaseJumpBp ?? minRebaseJumpBp);

  let direction = DIR_NO_DISLOCATION;
  let grossSpreadWad = 0n;
  if (newRateWad > poolRateUpWad) {
    direction = DIR_BUY_DEX_REDEEM_VAULT;
    grossSpreadWad = mulDivFloor(newRateWad - poolRateUpWad, WAD, poolRateUpWad);
  } else if (newRateWad < poolRateWad) {
    direction = DIR_DEPOSIT_VAULT_SELL_DEX;
    grossSpreadWad = mulDivFloor(poolRateWad - newRateWad, WAD, newRateWad);
  }

  const grossSpreadBp = mulDivFloor(grossSpreadWad, BPS, WAD);
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", input.flashLoanFeeBps ?? 0n);
  const dexSwapFeeBps = reqBps("dexSwapFeeBps", input.dexSwapFeeBps ?? 1n);
  const vaultFeeBps = reqBps("vaultFeeBps", input.vaultFeeBps ?? 0n);
  const totalFeeBps = flashLoanFeeBps + dexSwapFeeBps + vaultFeeBps;
  const totalFeeWad = mulDivCeil(totalFeeBps, WAD, BPS);
  const netLinearEdgeWad = grossSpreadWad - totalFeeWad;
  const netLinearEdgeBp = (netLinearEdgeWad * BPS) / WAD;

  // Live depth (rebase_live_depth.mjs): the scanner read the pool / vault capacity / lender liquidity at the witnessed
  // head and sizes against the exact quote; without it the static config is used and the result says so.
  const live = input.liveDepth ?? null;
  const assetScale = live ? 10n ** BigInt(reqInt("assetDecimals", live.assetDecimals, { min: 0, max: 36 })) : 1n;
  const vaultScale = live ? 10n ** BigInt(reqInt("vaultDecimals", live.vaultDecimals, { min: 0, max: 36 })) : 1n;
  const rawToUsd = (raw) => mulDivFloor(raw, live.assetPriceUsdMicro, assetScale);
  const dexPoolLiquidityUsdMicro = live ? 1n : reqBig("dexPoolLiquidityUsdMicro", input.dexPoolLiquidityUsdMicro ?? 0n);
  const vaultInstantCapacityUsdMicro = live ? rawToUsd(live.vaultCapRaw) : reqBig("vaultInstantCapacityUsdMicro", input.vaultInstantCapacityUsdMicro ?? 0n);
  const maxFlashLoanUsdMicro = reqBig("maxFlashLoanUsdMicro", input.maxFlashLoanUsdMicro ?? 0n);
  const gasCostUsdMicro = reqBig("gasCostUsdMicro", input.gasCostUsdMicro ?? 0n);
  const impactCoeffWad = reqPos("impactCoeffWad", input.impactCoeffWad ?? WAD);
  const blocksSinceRebase = reqBig("blocksSinceRebase", input.blocksSinceRebase ?? 0n, { min: 0n, max: 100_000n });
  const repricingWindowBlocks = reqPos("repricingWindowBlocks", input.repricingWindowBlocks ?? maxRepricingWindowBlocks, 50n);
  const effectiveWindowBlocks = minBig(repricingWindowBlocks, maxRepricingWindowBlocks);
  const vaultPaused = Boolean(input.vaultPaused);
  const allowNegativeRebase = Boolean(input.allowNegativeRebase);
  const requireRebaseJump = Boolean(input.requireRebaseJump);

  let skipReason = null;
  if (input.timestampMs !== undefined && input.nowMs !== undefined) {
    skipReason = freshnessSkip(input.timestampMs, input.nowMs, maxTelemetryAgeMs);
  }
  if (!skipReason && newRateWad < prevRateWad && !allowNegativeRebase) {
    skipReason = "NEGATIVE_REBASE_RATE_ANOMALY";
  }
  if (!skipReason && vaultPaused) skipReason = "VAULT_OR_BUFFER_PAUSED";
  if (!skipReason && blocksSinceRebase > effectiveWindowBlocks) skipReason = "REPRICING_WINDOW_EXPIRED";
  if (!skipReason && requireRebaseJump && !rebaseJumpDetected) skipReason = "BELOW_MIN_REBASE_JUMP";
  if (!skipReason && direction === DIR_NO_DISLOCATION) skipReason = "NO_RATE_DISLOCATION";
  if (!skipReason && live && live.direction !== direction) skipReason = "LIVE_DEPTH_DIRECTION_MISMATCH";
  if (!skipReason && netLinearEdgeWad <= 0n) skipReason = "INSIDE_NO_ARB_FEE_BAND";
  if (!skipReason && dexPoolLiquidityUsdMicro <= 0n) skipReason = "ZERO_DEX_LIQUIDITY";
  if (!skipReason && vaultInstantCapacityUsdMicro <= 0n) skipReason = "ZERO_VAULT_CAPACITY";
  if (!skipReason && maxFlashLoanUsdMicro <= 0n) skipReason = "ZERO_FLASH_LOAN_CAPACITY";

  let unconstrainedOptimalUsdMicro = 0n;
  let effectiveCapacityCapUsdMicro = 0n;
  let optimalFlashLoanUsdMicro = 0n;
  let bufferConsumedUsdMicro = 0n;
  let bufferCapped = false;
  let grossProfitUsdMicro = 0n;
  let flashLoanFeeUsdMicro = 0n;
  let dexFeeUsdMicro = 0n;
  let vaultFeeUsdMicro = 0n;
  let priceImpactUsdMicro = 0n;
  let totalCostUsdMicro = 0n;
  let netProfitUsdMicro = 0n;
  let netMarginBps = 0n;
  let sizingBinding = null;
  let optimalFlashLoanRaw = null;
  let drawRaw = 0n;

  if (!skipReason && live) {
    const sized = sizeRebaseRouteExact({
      buyDexRedeem: direction === DIR_BUY_DEX_REDEEM_VAULT, newRateWad, vaultScale, assetScale, vaultFeeBps, flashFeeBps: flashLoanFeeBps, quote: live.quote,
      vaultCapRaw: live.vaultCapRaw, lenderRaw: live.lenderRaw, maxFlashRaw: mulDivFloor(maxFlashLoanUsdMicro, assetScale, live.assetPriceUsdMicro),
    });
    sizingBinding = sized.binding;
    optimalFlashLoanRaw = sized.amountRaw;
    optimalFlashLoanUsdMicro = rawToUsd(sized.amountRaw);
    if (optimalFlashLoanUsdMicro <= 0n) {
      skipReason = "ZERO_OPTIMAL_SIZE";
    } else {
      drawRaw = sized.drawRaw;
      bufferConsumedUsdMicro = mulDivCeil(sized.drawRaw, live.assetPriceUsdMicro, assetScale);
      bufferCapped = sized.binding === "vault_capacity";
      grossProfitUsdMicro = mulDivFloor(optimalFlashLoanUsdMicro, grossSpreadWad, WAD);
      flashLoanFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, flashLoanFeeBps, BPS);
      dexFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, dexSwapFeeBps, BPS);
      vaultFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, vaultFeeBps, BPS);
      netProfitUsdMicro = rawToUsd(sized.profitRaw) - gasCostUsdMicro; // exact route profit, floored, minus gas
      totalCostUsdMicro = grossProfitUsdMicro - netProfitUsdMicro;
      priceImpactUsdMicro = maxBig(0n, totalCostUsdMicro - flashLoanFeeUsdMicro - dexFeeUsdMicro - vaultFeeUsdMicro - gasCostUsdMicro);
      netMarginBps = (netProfitUsdMicro * BPS) / optimalFlashLoanUsdMicro;
      if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
      else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
      else if (netMarginBps < minNetMarginBps) skipReason = "BELOW_MIN_NET_MARGIN_HURDLE";
    }
  } else if (!skipReason) {
    // Concave optimum: Pi(Q) = e*Q - (k / D) * Q^2 - gas  =>  Q* = (e * D) / (2 * k)
    unconstrainedOptimalUsdMicro = mulDivFloor(netLinearEdgeWad, dexPoolLiquidityUsdMicro, 2n * impactCoeffWad);

    // Zero-excess-revert buffer cap: buying discounted LST at poolRate and redeeming at newRate
    // draws Q * (newRate / poolRate) from the instant buffer, so cap input Q <= floor(cap * poolRate / newRate).
    effectiveCapacityCapUsdMicro =
      direction === DIR_BUY_DEX_REDEEM_VAULT
        ? mulDivFloor(vaultInstantCapacityUsdMicro, poolRateWad, newRateWad)
        : vaultInstantCapacityUsdMicro;

    optimalFlashLoanUsdMicro = minBig(unconstrainedOptimalUsdMicro, effectiveCapacityCapUsdMicro, maxFlashLoanUsdMicro);
    bufferCapped =
      optimalFlashLoanUsdMicro === effectiveCapacityCapUsdMicro &&
      effectiveCapacityCapUsdMicro < unconstrainedOptimalUsdMicro;

    if (optimalFlashLoanUsdMicro <= 0n) {
      skipReason = "ZERO_OPTIMAL_SIZE";
    } else {
      bufferConsumedUsdMicro =
        direction === DIR_BUY_DEX_REDEEM_VAULT
          ? mulDivCeil(optimalFlashLoanUsdMicro, newRateWad, poolRateWad)
          : optimalFlashLoanUsdMicro;
      if (bufferConsumedUsdMicro > vaultInstantCapacityUsdMicro && optimalFlashLoanUsdMicro > 1n) {
        optimalFlashLoanUsdMicro -= 1n;
        bufferConsumedUsdMicro =
          direction === DIR_BUY_DEX_REDEEM_VAULT
            ? mulDivCeil(optimalFlashLoanUsdMicro, newRateWad, poolRateWad)
            : optimalFlashLoanUsdMicro;
      }

      grossProfitUsdMicro = mulDivFloor(optimalFlashLoanUsdMicro, grossSpreadWad, WAD);
      flashLoanFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, flashLoanFeeBps, BPS);
      dexFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, dexSwapFeeBps, BPS);
      vaultFeeUsdMicro = mulDivCeil(optimalFlashLoanUsdMicro, vaultFeeBps, BPS);
      priceImpactUsdMicro = mulDivCeil(
        optimalFlashLoanUsdMicro * optimalFlashLoanUsdMicro,
        impactCoeffWad,
        dexPoolLiquidityUsdMicro * WAD,
      );
      totalCostUsdMicro = flashLoanFeeUsdMicro + dexFeeUsdMicro + vaultFeeUsdMicro + priceImpactUsdMicro + gasCostUsdMicro;
      netProfitUsdMicro = grossProfitUsdMicro - totalCostUsdMicro;
      netMarginBps = (netProfitUsdMicro * BPS) / optimalFlashLoanUsdMicro;

      if (netProfitUsdMicro <= 0n) skipReason = "NON_POSITIVE_NET_PROFIT";
      else if (netProfitUsdMicro < minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
      else if (netMarginBps < minNetMarginBps) skipReason = "BELOW_MIN_NET_MARGIN_HURDLE";
    }
  }

  const executable = skipReason === null;
  const finalSize = executable ? optimalFlashLoanUsdMicro : 0n;
  const finalBuf = executable ? bufferConsumedUsdMicro : 0n;

  return {
    ...base,
    direction,
    action: executable ? ACTION_EXECUTE : ACTION_SKIP,
    executable,
    skipReason,
    // live: the raw draw against the raw capacity read on-chain (USD floor/ceil rounding would call a valid cap-bound plan unsafe)
    zeroExcessRevertGuaranteed: live ? (executable ? drawRaw : 0n) <= live.vaultCapRaw : finalBuf <= vaultInstantCapacityUsdMicro,
    bufferCapped: executable ? bufferCapped : false,
    prevRateWad,
    newRateWad,
    poolRateWad,
    deltaRateBp,
    rebaseJumpDetected,
    grossSpreadWad,
    grossSpreadBp,
    totalFeeBps,
    netLinearEdgeBp,
    blocksSinceRebase,
    effectiveWindowBlocks,
    unconstrainedOptimalUsdMicro,
    optimalFlashLoanUsdMicro: finalSize,
    bufferConsumedUsdMicro: finalBuf,
    grossProfitUsdMicro,
    flashLoanFeeUsdMicro,
    dexFeeUsdMicro,
    vaultFeeUsdMicro,
    priceImpactUsdMicro,
    gasCostUsdMicro,
    totalCostUsdMicro,
    netProfitUsdMicro,
    netMarginBps,
    sizing: live ? SIZING_LIVE : SIZING_STATIC_FALLBACK,
    sizingFallbackReason: live ? null : (input.sizingFallbackReason ?? "NO_ONCHAIN_DEPTH"),
    sizingBinding: executable ? sizingBinding : null,
    optimalFlashLoanRaw: executable ? optimalFlashLoanRaw : null,
    flashAssetAddress: live?.assetAddress ?? null,
    liveDepthEvidence: live?.evidence ?? null,
  };
}

export function buildRebaseArbPlan(result) {
  return {
    kind: "LST_REBASE_ARB_PLAN",
    scanner: SCANNER_NAME,
    opportunityId: result.opportunityId,
    chain: result.chain,
    chainId: result.chainId ?? null,
    vaultSymbol: result.vaultSymbol,
    assetSymbol: result.assetSymbol,
    direction: result.direction,
    deltaRateBp: result.deltaRateBp,
    grossSpreadBp: result.grossSpreadBp,
    optimalFlashLoanUsdMicro: result.optimalFlashLoanUsdMicro,
    grossProfitUsdMicro: result.grossProfitUsdMicro,
    totalCostUsdMicro: result.totalCostUsdMicro,
    netProfitUsdMicro: result.netProfitUsdMicro,
    netMarginBps: result.netMarginBps,
    zeroExcessRevertGuaranteed: result.zeroExcessRevertGuaranteed,
    sizing: result.sizing,
    sizingFallbackReason: result.sizingFallbackReason,
    sizingBinding: result.sizingBinding,
    optimalFlashLoanRaw: result.optimalFlashLoanRaw,
    flashAssetAddress: result.flashAssetAddress,
    liveDepthEvidence: result.liveDepthEvidence,
    level: result.rebaseJumpDetected ? "REBASE_BLOCK_JUMP" : "RATE_DISLOCATION",
    dryRun: true,
    broadcast: BROADCAST_CAPABLE,
    steps:
      result.direction === DIR_BUY_DEX_REDEEM_VAULT
        ? [
            `0bp flash borrow ${result.assetSymbol} (${result.optimalFlashLoanUsdMicro} usdMicro)`,
            `buy lagging ${result.vaultSymbol} on DEX at ${result.poolRateWad} WAD`,
            `redeem ${result.vaultSymbol} -> ${result.assetSymbol} via ${result.vaultProtocol} at ${result.newRateWad} WAD & repay flash loan`,
          ]
        : [
            `0bp flash borrow ${result.assetSymbol} (${result.optimalFlashLoanUsdMicro} usdMicro)`,
            `deposit/mint ${result.vaultSymbol} via ${result.vaultProtocol} at ${result.newRateWad} WAD`,
            `sell ${result.vaultSymbol} on premium DEX at ${result.poolRateWad} WAD & repay flash loan`,
          ],
  };
}

export function rebaseArbConfigFromEnv(env = process.env) {
  const enabled = parseFlag01("REBASE_ARB_ENABLED", env.REBASE_ARB_ENABLED, true);
  const rpcUrls = splitList(env.REBASE_ARB_RPC_URLS || env.ORACLE_REBASE_RPC_URLS);
  const chainId = reqInt("REBASE_ARB_CHAIN_ID", Number(env.REBASE_ARB_CHAIN_ID || 1), { min: 1 });
  return {
    enabled,
    rpcUrls,
    chainId,
    chainName: scannerChainName("REBASE_ARB_CHAIN_NAME", env.REBASE_ARB_CHAIN_NAME, chainId),
    vaultsFile: env.REBASE_ARB_VAULTS_FILE || "",
    minNetProfitUsdMicro: parseDecimalToScaled("REBASE_ARB_MIN_NET_PROFIT_USD", env.REBASE_ARB_MIN_NET_PROFIT_USD || "2", 6),
    minNetMarginBps: BigInt(reqInt("REBASE_ARB_MIN_NET_MARGIN_BPS", Number(env.REBASE_ARB_MIN_NET_MARGIN_BPS || 1), { min: 0 })),
    maxTelemetryAgeMs: BigInt(reqInt("REBASE_ARB_MAX_TELEMETRY_AGE_MS", Number(env.REBASE_ARB_MAX_TELEMETRY_AGE_MS || 30_000), { min: 100 })),
    maxRepricingWindowBlocks: BigInt(reqInt("REBASE_ARB_MAX_WINDOW_BLOCKS", Number(env.REBASE_ARB_MAX_WINDOW_BLOCKS || 5), { min: 1, max: 50 })),
    minRebaseJumpBp: BigInt(reqInt("REBASE_ARB_MIN_JUMP_BP", Number(env.REBASE_ARB_MIN_JUMP_BP || 0), { min: 0 })),
  };
}

export function sampleRebaseArbInputs(nowMs) {
  const nowBig = BigInt(nowMs);
  return [
    // 1. Lido wstETH daily 12:00 UTC AccountingOracle rebase (+14 bp jump vs lagging UniV4/V3 pool)
    {
      opportunityId: "rebase-eth-wsteth-daily-01",
      chain: "ethereum",
      vaultProtocol: "lido_wsteth",
      vaultSymbol: "wstETH",
      assetSymbol: "WETH",
      rateMethod: "getPooledEthByShares",
      accrualMechanic: "discrete_rebase",
      prevRateWad: 1_184_000_000_000_000_000n,
      newRateWad: 1_185_657_600_000_000_000n, // +14 bp
      poolSqrtPriceX96: sqrtPriceX96FromRateWad(1_184_000_000_000_000_000n),
      token0Decimals: 18,
      token1Decimals: 18,
      vaultIsToken0: true,
      dexPoolLiquidityUsdMicro: 85_000_000n * USD_MICRO,
      vaultInstantCapacityUsdMicro: 1_500_000n * USD_MICRO,
      maxFlashLoanUsdMicro: 2_000_000n * USD_MICRO,
      gasCostUsdMicro: 12n * USD_MICRO,
      blocksSinceRebase: 1n,
      flashLoanFeeBps: 0n,
      dexSwapFeeBps: 1n,
      vaultFeeBps: 0n,
      timestampMs: nowBig - 1_000n,
      nowMs: nowBig,
    },
    // 2. Sky sUSDS ERC-4626 convertToAssets(1e18) yield-drip step (+18 bp on Base)
    {
      opportunityId: "rebase-base-susds-drip-02",
      chain: "base",
      vaultProtocol: "sky_susds",
      vaultSymbol: "sUSDS",
      assetSymbol: "USDS",
      rateMethod: "convertToAssets",
      accrualMechanic: "discrete_rebase",
      prevRateWad: 1_062_000_000_000_000_000n,
      newRateWad: 1_063_911_600_000_000_000n, // +18 bp
      poolSqrtPriceX96: sqrtPriceX96FromRateWad(1_062_000_000_000_000_000n),
      token0Decimals: 18,
      token1Decimals: 18,
      vaultIsToken0: true,
      dexPoolLiquidityUsdMicro: 18_000_000n * USD_MICRO,
      vaultInstantCapacityUsdMicro: 400_000n * USD_MICRO,
      maxFlashLoanUsdMicro: 1_000_000n * USD_MICRO,
      gasCostUsdMicro: 120_000n, // $0.12
      blocksSinceRebase: 0n,
      flashLoanFeeBps: 0n,
      dexSwapFeeBps: 1n,
      vaultFeeBps: 0n,
      timestampMs: nowBig - 800n,
      nowMs: nowBig,
    },
    // 3. HyperEVM kHYPE discrete staking-rate step (+22 bp vs lagging pool, instant buffer cap)
    {
      opportunityId: "rebase-hyperevm-khype-03",
      chain: "hyperevm",
      vaultProtocol: "kinetiq_khype",
      vaultSymbol: "kHYPE",
      assetSymbol: "WHYPE",
      rateMethod: "convertToAssets",
      accrualMechanic: "instant_buffer_step",
      prevRateWad: 1_045_000_000_000_000_000n,
      newRateWad: 1_047_299_000_000_000_000n, // +22 bp
      poolSqrtPriceX96: sqrtPriceX96FromRateWad(1_045_000_000_000_000_000n),
      token0Decimals: 18,
      token1Decimals: 18,
      vaultIsToken0: true,
      dexPoolLiquidityUsdMicro: 12_000_000n * USD_MICRO,
      vaultInstantCapacityUsdMicro: 250_000n * USD_MICRO,
      maxFlashLoanUsdMicro: 500_000n * USD_MICRO,
      gasCostUsdMicro: 20_000n, // $0.02
      blocksSinceRebase: 1n,
      flashLoanFeeBps: 0n,
      dexSwapFeeBps: 5n,
      vaultFeeBps: 0n,
      timestampMs: nowBig - 600n,
      nowMs: nowBig,
    },
    // 4. Ethena sUSDe continuous linear vesting micro-tick (+2 bp < 5 bp DEX fee -> skipped cleanly)
    {
      opportunityId: "rebase-eth-susde-vesting-04",
      chain: "ethereum",
      vaultProtocol: "ethena_susde",
      vaultSymbol: "sUSDe",
      assetSymbol: "USDe",
      rateMethod: "convertToAssets",
      accrualMechanic: "streaming_vesting",
      prevRateWad: 1_140_000_000_000_000_000n,
      newRateWad: 1_140_228_000_000_000_000n, // +2 bp
      poolSqrtPriceX96: sqrtPriceX96FromRateWad(1_140_000_000_000_000_000n),
      token0Decimals: 18,
      token1Decimals: 18,
      vaultIsToken0: true,
      dexPoolLiquidityUsdMicro: 40_000_000n * USD_MICRO,
      vaultInstantCapacityUsdMicro: 500_000n * USD_MICRO,
      maxFlashLoanUsdMicro: 1_000_000n * USD_MICRO,
      gasCostUsdMicro: 8n * USD_MICRO,
      blocksSinceRebase: 0n,
      flashLoanFeeBps: 0n,
      dexSwapFeeBps: 5n,
      vaultFeeBps: 0n,
      timestampMs: nowBig - 500n,
      nowMs: nowBig,
    },
  ];
}

const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
const PPM = 1_000_000n;
// assetPriceUsd is checked for PRESENCE: a configured price of 0 (or "0") is a bad price that refuses the row, never
// "unconfigured" (which would size it from the static defaults)
const liveDepthConfigured = (v) => Boolean(v.assetAddress && v.assetPriceUsd != null && v.flashLiquidityHolder);
const ROUND1_MAX_ITEMS = 148; // readAtLiveHead's single-call fast path: items + 2 head reads <= its 150-call chunk
const PREFETCH_MAX_TICKS = 24;
const TICK_CACHE_MAX = 4_096;
// Only a genuinely unavailable read (a failed call, the pinned tick read, the read range reaching the tick bounds) sizes
// a live row from the static config, bound by what the head read witnessed. Every other error - a bad row config, a
// pool that is not a V3 pool, an invariant failure - refuses the row.
const FALLBACK_CODES = new Set(["LIVE_DEPTH_READ_FAILED", "TICK_RANGE_EDGE"]);
const refuseCode = (e) => (/^[A-Z][A-Z0-9_]{0,63}$/.test(String(e?.code)) ? e.code : "ROW_EVAL_ERROR");
const validSpacing = (sp) => typeof sp === "bigint" && sp > 0n && sp <= MAX_V3_TICK_SPACING;

/**
 * Per V3 pool (`chainId:pool`), the tick, spacing and initialized ticks the last scan saw. The next head multicall
 * prefetches the tick-bitmap words and those ticks() around it, so a dislocation is sized from that ONE block with no
 * second round trip; a cache miss (first scan, the price left the window, an LP added a tick) costs one pinned read.
 */
export const V3_TICK_CACHE = new Map();

/**
 * Initialized ticks within `count` spacings of `tick` in the bitmap words read, nearest first (at most
 * PREFETCH_MAX_TICKS), and only ticks in [MIN_TICK, MAX_TICK]: a bitmap bit outside the tick range is never cached.
 */
function initializedNear(bitmap, tick, spacing, count) {
  const sp = BigInt(spacing);
  const c = BigInt(tick) / sp - (BigInt(tick) % sp < 0n ? 1n : 0n);
  const out = [];
  for (let d = 0n; d <= BigInt(count) + 1n && out.length < PREFETCH_MAX_TICKS; d++) {
    for (const x of d === 0n ? [c] : [c - d, c + d]) {
      const bits = bitmap.get(x >> 8n);
      if (bits !== undefined && ((bits >> (x & 255n)) & 1n) === 1n && x * sp >= MIN_TICK && x * sp <= MAX_TICK) out.push(x * sp);
    }
  }
  return out.slice(0, PREFETCH_MAX_TICKS);
}

/**
 * The round-1 prefetch reads for one cached pool, or null when the entry is not one a V3 pool can produce (then the
 * entry is dropped, never sent): one bad entry must not fail the shared head multicall for every vault.
 */
function prefetchItems(c) {
  try {
    if (!c || typeof c.tick !== "bigint" || c.tick < MIN_TICK || c.tick > MAX_TICK || !validSpacing(c.spacing)) return null;
    if (!Number.isSafeInteger(c.count) || c.count < 1 || c.count > MAX_TICK_SCAN_COUNT || !Array.isArray(c.init)) return null;
    if (c.init.length > PREFETCH_MAX_TICKS || c.init.some((t) => typeof t !== "bigint" || t < MIN_TICK || t > MAX_TICK)) return null;
    const words = v3BitmapWords(c.tick, c.spacing, c.count);
    if (words.some((w) => w < INT16_MIN || w > INT16_MAX)) return null;
    return { words, ticks: c.init };
  } catch {
    return null;
  }
}

/**
 * Prepare one row's live depth from the head read: `{ result }` when done, or `{ items, done(replies | null) }` when its
 * V3 ticks still have to be read PINNED to the head block (one multicall shared by every such row). result =
 * { liveDepth, reason, witnessed, refuse }: liveDepth carries the exact quote and capacities read at `head`; without it,
 * `reason` says why the static config sizes the row and `witnessed` keeps what the head read DID see (the pool fee, zero
 * liquidity, the lender's and the vault's capacity), which bind the fallback; `refuse` skips the row.
 */
function prepareLiveDepth(v, pv, shape, head, tickCache, cacheKey) {
  if (!liveDepthConfigured(v)) return { result: { liveDepth: null, reason: "LIVE_DEPTH_UNCONFIGURED" } };
  let witnessed = null;
  // Fallback ONLY on an unavailable read (e null, or a FALLBACK_CODES error); anything else refuses the row. Any error
  // also evicts this pool's tick-cache entry, so nothing it produced is prefetched again.
  const settle = (e) => {
    if (e != null) tickCache.delete(cacheKey);
    return e == null || FALLBACK_CODES.has(e?.code)
      ? { liveDepth: null, reason: "LIVE_DEPTH_READ_FAILED", witnessed }
      : { liveDepth: null, reason: null, refuse: refuseCode(e) };
  };
  try {
    const v2 = String(v.poolKind || "v3_slot0").toLowerCase() === "v2_reserves";
    const L = pv.live;
    const refuse = (code, msg) => { throw new SafetyError(code, msg); };
    const feeBps = v2 ? BigInt(v.dexSwapFeeBps ?? 30) : L.feePpm == null ? null : (L.feePpm + 99n) / 100n;
    // a paused / broken pool (dynamic fee() = 1e6 ppm) refuses THIS row; it never reaches evaluateRebaseArb
    if ((!v2 && L.feePpm != null && L.feePpm >= PPM) || (feeBps !== null && (feeBps < 0n || feeBps >= BPS))) refuse("LIVE_DEPTH_FEE_INVALID", "pool fee is not below 100%");
    // a spacing no V3 factory allows (0, negative, >= 16384) is not a V3 pool: refuse before it reaches the cache
    if (!v2 && L.tickSpacing != null && !validSpacing(L.tickSpacing)) refuse("LIVE_DEPTH_POOL_INVALID", "tickSpacing is not a V3 spacing");
    // the pool's own facts first: they bind any fallback below, whatever the row config says
    witnessed = { dexSwapFeeBps: feeBps, liquidityZero: !v2 && L.liquidity === 0n, lenderUsdMicro: null, vaultCapUsdMicro: null };
    // the row's live-depth config: a bad value refuses the row (it never falls back to the static defaults)
    const count = reqInt("tickScanCount", Number(v.tickScanCount ?? DEFAULT_TICK_SCAN_COUNT), { min: 1, max: MAX_TICK_SCAN_COUNT });
    const assetPriceUsdMicro = reqPos("assetPriceUsdMicro", parseDecimalToScaled("assetPriceUsd", v.assetPriceUsd, 6));
    if (!shape || pv.rateWad === null) return { result: settle(null) };
    if (!v2 && pv.sqrtPriceX96 !== null && pv.tick != null) {
      assertSlot0Consistent(pv.sqrtPriceX96, pv.tick);
      if (L.tickSpacing != null) {
        const prev = tickCache.get(cacheKey);
        if (prev && prev.spacing !== L.tickSpacing) { pv.bitmap = new Map(); pv.pre = new Map(); } // read under another spacing
        const fromBitmap = pv.bitmap.size ? initializedNear(pv.bitmap, pv.tick, L.tickSpacing, count) : null;
        if (tickCache.size >= TICK_CACHE_MAX && !prev) tickCache.clear();
        tickCache.set(cacheKey, { tick: pv.tick, spacing: L.tickSpacing, count, init: fromBitmap ?? (prev?.spacing === L.tickSpacing ? prev.init : []) });
      }
    }
    let down = pv.poolRateWad;
    let up = pv.poolRateUpWad;
    if (!v2) {
      if (pv.sqrtPriceX96 === null) return { result: settle(null) };
      down = poolRateWadFromSqrtPriceX96(pv.sqrtPriceX96, shape);
      up = poolRateWadFromSqrtPriceX96(pv.sqrtPriceX96, { ...shape, roundUp: true });
    }
    if (down === null || up === null) return { result: settle(null) };
    const direction = pv.rateWad > up ? DIR_BUY_DEX_REDEEM_VAULT : pv.rateWad < down ? DIR_DEPOSIT_VAULT_SELL_DEX : null;
    if (!direction) return { result: { liveDepth: null, reason: "NO_DISLOCATION", witnessed } };
    const buy = direction === DIR_BUY_DEX_REDEEM_VAULT;
    const [vaultDecimals, assetDecimals] = shape.vaultIsToken0 ? [shape.token0Decimals, shape.token1Decimals] : [shape.token1Decimals, shape.token0Decimals];
    const toUsd = (raw) => (raw == null ? null : mulDivFloor(raw, assetPriceUsdMicro, 10n ** BigInt(assetDecimals)));
    const vaultCapRaw = buy ? L.redeemBufRaw : L.maxDepositRaw;
    witnessed = { ...witnessed, lenderUsdMicro: toUsd(L.lenderRaw), vaultCapUsdMicro: toUsd(vaultCapRaw) };
    if (L.lenderRaw == null || vaultCapRaw == null) return { result: settle(null) };
    const base = { direction, vaultCapRaw, lenderRaw: L.lenderRaw, assetDecimals, vaultDecimals, assetPriceUsdMicro, assetAddress: v.assetAddress.toLowerCase() };
    const evidence = { blockNumber: head.number, capacitySource: buy ? "redeem_buffer_balance" : "max_deposit", vaultCapRaw, lenderRaw: L.lenderRaw };
    const safe = (q) => (x) => { try { return q(x); } catch { return null; } }; // an invariant failure is an infeasible size
    if (v2) {
      if (!pv.reserves) return { result: settle(null) };
      const [rv, ra] = shape.vaultIsToken0 ? pv.reserves : [pv.reserves[1], pv.reserves[0]];
      const [rIn, rOut] = buy ? [ra, rv] : [rv, ra];
      return { result: { reason: null, liveDepth: { ...base, dexSwapFeeBps: feeBps, quote: safe((x) => quoteV2ExactIn(x, rIn, rOut, feeBps)), evidence: { ...evidence, poolKind: "v2_reserves", reserves: pv.reserves } } } };
    }
    if (L.liquidity == null || L.feePpm == null || L.tickSpacing == null || pv.tick == null) return { result: settle(null) };
    const zeroForOne = buy ? !shape.vaultIsToken0 : shape.vaultIsToken0;
    const boundaries = v3Boundaries(pv.tick, L.tickSpacing, zeroForOne, count);
    const plan = planV3Ticks(v.poolAddress.toLowerCase(), { sqrtPriceX96: pv.sqrtPriceX96, tick: pv.tick, liquidity: L.liquidity, tickSpacing: L.tickSpacing, bitmap: pv.bitmap, pre: pv.pre }, boundaries);
    const build = (info) => {
      const pool = { sqrtPriceX96: pv.sqrtPriceX96, liquidity: L.liquidity, zeroForOne, feePpm: L.feePpm, ticks: v3OnChainStops(boundaries, L.tickSpacing, zeroForOne, info), limitX96: sqrtPriceAtTick(boundaries[count]) };
      try { validateV3Pool(pool); } catch (e) { refuse("LIVE_DEPTH_POOL_INVALID", errText(e, 80)); }
      const entry = tickCache.get(cacheKey);
      if (entry && plan.items.length) {
        const seen = boundaries.filter((b, k) => k < count && info[k].initialized && !entry.init.includes(b));
        entry.init = [...entry.init, ...seen].slice(0, PREFETCH_MAX_TICKS);
      }
      return {
        reason: null,
        liveDepth: {
          ...base, dexSwapFeeBps: feeBps, quote: safe((x) => quoteV3ExactIn(x, pool)),
          evidence: { ...evidence, poolKind: "v3_slot0", sqrtPriceX96: pv.sqrtPriceX96, tick: pv.tick, liquidity: L.liquidity, feePpm: L.feePpm, tickSpacing: L.tickSpacing, ticksRead: count, swapStops: pool.ticks.length, pinnedTickRead: plan.items.length > 0 },
        },
      };
    };
    if (!plan.items.length) return { result: build(plan.info) };
    return {
      items: plan.items,
      done: (replies) => {
        try {
          if (!replies) throw new SafetyError("LIVE_DEPTH_READ_FAILED", "the pinned tick read failed");
          return build(plan.finish(replies));
        } catch (e) { return settle(e); }
      },
    };
  } catch (e) {
    return { result: settle(e) };
  }
}

function rateFnForMethod(method) {
  const m = String(method || "convertToAssets");
  if (m === "getPooledEthByShares") return { fn: FN_GET_POOLED_ETH_BY_SHARES, args: [WAD] };
  if (m === "getRate") return { fn: FN_GET_RATE, args: [] };
  return { fn: FN_CONVERT_TO_ASSETS, args: [WAD] };
}

export async function scanRebaseArb({ cfg, rpc, nowMs = Date.now(), sample = false, rateHistory = new Map(), trustedTimes = [], headLiveness = null, tickCache = V3_TICK_CACHE } = {}) {
  if (!cfg.enabled) {
    return { scanner: SCANNER_NAME, status: "DISABLED", results: [], plans: [], summary: {} };
  }
  if (sample) {
    const inputs = sampleRebaseArbInputs(nowMs);
    const results = inputs.map((inp) => evaluateRebaseArb({ ...inp, chainId: CHAIN_IDS_BY_NAME[inp.chain] ?? null }, cfg));
    const plans = results.filter((r) => r.executable).map(buildRebaseArbPlan);
    return {
      scanner: SCANNER_NAME,
      status: "OK",
      results,
      plans,
      summary: {
        mode: "offline_sample",
        vaultsEvaluated: results.length,
        rebaseJumpsDetected: results.filter((r) => r.rebaseJumpDetected).length,
        executableCount: plans.length,
      },
    };
  }
  if (!rpc || !cfg.vaultsFile) {
    return { scanner: SCANNER_NAME, status: "UNCONFIGURED", results: [], plans: [], summary: {} };
  }

  try {
    const vaults = readJsonFile("REBASE_ARB_VAULTS_FILE", cfg.vaultsFile);
    if (!Array.isArray(vaults) || !vaults.length) {
      throw new SafetyError("INPUT_FILE_INVALID", "vaults file must be a non-empty JSON array");
    }
    const calls = [];
    const callMeta = [];

    for (let idx = 0; idx < vaults.length; idx++) {
      const v = vaults[idx];
      const vaultAddr = reqAddress(`vaults[${idx}].vaultAddress`, v.vaultAddress);
      const poolAddr = reqAddress(`vaults[${idx}].poolAddress`, v.poolAddress);
      const { fn, args } = rateFnForMethod(v.rateMethod);
      calls.push({ target: vaultAddr, fn, args });
      callMeta.push({ idx, role: "vaultRate" });

      const poolKind = String(v.poolKind || "v3_slot0").toLowerCase();
      if (poolKind === "v2_reserves") {
        calls.push({ target: poolAddr, fn: FN_GET_RESERVES, args: [] });
        callMeta.push({ idx, role: "v2Reserves" });
      } else {
        calls.push({ target: poolAddr, fn: FN_SLOT0, args: [] });
        callMeta.push({ idx, role: "slot0" });
      }
      // Live depth, read in this same head-pinned multicall: pool liquidity / fee / spacing, the lender's and the
      // redeem buffer's asset balances, and the vault's maxDeposit. A row without these addresses keeps static sizing.
      if (liveDepthConfigured(v)) {
        const asset = reqAddress(`vaults[${idx}].assetAddress`, v.assetAddress);
        const live = [
          { target: asset, fn: FN_BALANCE_OF, args: [reqAddress(`vaults[${idx}].flashLiquidityHolder`, v.flashLiquidityHolder)], role: "lenderRaw" },
          { target: asset, fn: FN_BALANCE_OF, args: [reqAddress(`vaults[${idx}].redeemBufferAddress`, v.redeemBufferAddress ?? vaultAddr)], role: "redeemBufRaw" },
          { target: vaultAddr, fn: FN_MAX_DEPOSIT, args: [reqAddress(`vaults[${idx}].receiverAddress`, v.receiverAddress ?? ZERO_ADDRESS)], role: "maxDepositRaw" },
          ...(poolKind === "v2_reserves" ? [] : [
            { target: poolAddr, fn: FN_POOL_LIQUIDITY, args: [], role: "liquidity" },
            { target: poolAddr, fn: FN_POOL_FEE, args: [], role: "feePpm" },
            { target: poolAddr, fn: FN_POOL_TICK_SPACING, args: [], role: "tickSpacing" },
          ]),
        ];
        for (const { role, ...c } of live) {
          calls.push(c);
          callMeta.push({ idx, role, live: true });
        }
      }
    }
    // Prefetch (V3 live rows the last scan saw): the bitmap words and initialized ticks around the cached tick, in this
    // same one-block read, while the read stays one call.
    for (let idx = 0; idx < vaults.length; idx++) {
      const v = vaults[idx];
      const key = `${cfg.chainId}:${String(v.poolAddress).toLowerCase()}`;
      const c = liveDepthConfigured(v) && String(v.poolKind || "v3_slot0").toLowerCase() !== "v2_reserves" ? tickCache.get(key) : null;
      if (!c) continue;
      const pre = prefetchItems(c);
      if (!pre) { tickCache.delete(key); continue; } // an entry no V3 pool can produce is dropped, never sent
      if (calls.length + pre.words.length + pre.ticks.length > ROUND1_MAX_ITEMS) continue;
      const pool = String(v.poolAddress).toLowerCase();
      for (const w of pre.words) { calls.push({ target: pool, fn: FN_TICK_BITMAP, args: [w] }); callMeta.push({ idx, role: "bitmap", key: w }); }
      for (const t of pre.ticks) { calls.push({ target: pool, fn: FN_POOL_TICKS, args: [t] }); callMeta.push({ idx, role: "pre", key: t }); }
    }

    // Vault rate and pool price come from one block on the VERIFIED chain; a head that is not provably live is our
    // lagging read, not an edge (throws: the scan reports ERROR and emits no plan).
    const { head, replies, chainId, liveness } = await readAtLiveHead(rpc, calls, {
      chainId: cfg.chainId, nowMs, maxHeadAgeMs: cfg.maxTelemetryAgeMs ?? 30_000n, trustedTimes, headLiveness,
    });
    const chainName = chainNameForId(chainId);
    const perVault = vaults.map(() => ({ rateWad: null, sqrtPriceX96: null, poolRateWad: null, poolRateUpWad: null, error: null, live: {}, bitmap: new Map(), pre: new Map() }));
    // Token decimals and the pool orientation come from the row and never default: a row without them is refused.
    const poolShape = vaults.map((v) => (
      Number.isSafeInteger(v.token0Decimals) && Number.isSafeInteger(v.token1Decimals) && typeof v.vaultIsToken0 === "boolean"
        ? { token0Decimals: v.token0Decimals, token1Decimals: v.token1Decimals, vaultIsToken0: v.vaultIsToken0 }
        : null
    ));

    for (let i = 0; i < replies.length; i++) {
      const { idx, role, live, key } = callMeta[i];
      const rep = replies[i];
      if (role === "bitmap" || role === "pre") {
        // a prefetch that failed only costs the pinned read it would have saved
        if (rep.ok) perVault[idx][role].set(key, role === "bitmap" ? rep.value[0] : { net: rep.value[1], initialized: rep.value[7] });
        continue;
      }
      if (live) {
        perVault[idx].live[role] = rep.ok ? rep.value[0] : null; // a failed live read degrades this row's sizing only
        continue;
      }
      if (!rep.ok) {
        perVault[idx].error = rep.error;
        continue;
      }
      if (role === "vaultRate") {
        perVault[idx].rateWad = rep.value[0];
      } else if (role === "slot0") {
        perVault[idx].sqrtPriceX96 = rep.value[0];
        perVault[idx].tick = rep.value[1];
      } else if (role === "v2Reserves" && poolShape[idx]) {
        const [r0, r1] = rep.value;
        perVault[idx].reserves = [r0, r1];
        const { token0Decimals, token1Decimals, vaultIsToken0 } = poolShape[idx];
        const args = [
          vaultIsToken0 ? r0 : r1,
          vaultIsToken0 ? r1 : r0,
          vaultIsToken0 ? { vaultDecimals: token0Decimals, assetDecimals: token1Decimals } : { vaultDecimals: token1Decimals, assetDecimals: token0Decimals },
        ];
        try {
          perVault[idx].poolRateWad = poolRateWadFromReserves(...args);
          perVault[idx].poolRateUpWad = poolRateWadFromReserves(args[0], args[1], { ...args[2], roundUp: true });
        } catch (e) {
          perVault[idx].error = e?.code || "INVALID_POOL_RATE"; // an empty or malformed reserve refuses this vault only
        }
      }
    }

    // Round 2, only for V3 rows with a dislocation whose ticks the head read did not already cover: ONE multicall for all
    // of them, pinned to the witnessed head block. A row that fails here falls back alone.
    const prepared = vaults.map((v, idx) => {
      if (rowChainSkip(v, chainId)) return { result: { liveDepth: null, reason: null } };
      const key = `${cfg.chainId}:${String(v.poolAddress).toLowerCase()}`;
      try {
        return prepareLiveDepth(v, perVault[idx], poolShape[idx], head, tickCache, key);
      } catch (e) {
        tickCache.delete(key); // an unexpected error refuses the row (never a static-default plan) and evicts its pool
        return { result: { liveDepth: null, reason: null, refuse: refuseCode(e) } };
      }
    });
    const pinned = prepared.filter((p) => p.items);
    if (pinned.length) {
      let r2 = null;
      try { r2 = await callMany(rpc, pinned.flatMap((p) => p.items), { blockTag: toQuantity(head.number) }); } catch { r2 = null; }
      let at = 0;
      for (const p of pinned) {
        p.result = p.done(r2 ? r2.slice(at, at + p.items.length) : null);
        at += p.items.length;
      }
    }
    const liveDepths = prepared.map((p) => p.result);

    const nowBig = BigInt(nowMs);
    const ids = vaults.map((v, idx) => v.opportunityId || `rebase-${chainName}-${String(v.vaultSymbol || idx).toLowerCase()}`);
    assertUniqueOpportunityIds(ids, "vaults file");
    const skipRow = (id, skipReason) => ({ scanner: SCANNER_NAME, opportunityId: id, chain: chainName, chainId, action: ACTION_SKIP, executable: false, skipReason, dryRun: true, broadcast: BROADCAST_CAPABLE });
    const results = vaults.map((v, idx) => {
      // one row's bad config or invariant failure skips THAT row; it never aborts the batch (healthy rows keep their plans)
      try {
        return evaluateRow(v, idx);
      } catch (e) {
        return skipRow(/^[A-Za-z0-9._:-]{1,128}$/.test(String(ids[idx])) ? ids[idx] : `row-${idx}`, String(e?.code || "ROW_EVAL_ERROR"));
      }
    });
    function evaluateRow(v, idx) {
      const pv = perVault[idx];
      const id = ids[idx];
      const chainSkip = rowChainSkip(v, chainId) ?? (poolShape[idx] ? null : "POOL_DECIMALS_REQUIRED") ?? liveDepths[idx].refuse ?? null;
      if (chainSkip) return skipRow(reqId("opportunityId", id), chainSkip);
      const ld = liveDepths[idx];
      // the head read's own facts bind the static fallback: the pool's real fee, zero liquidity, the lender's balance and
      // the vault's capacity are never replaced by a looser config default
      const w = ld.liveDepth ? null : ld.witnessed ?? null;
      const capBy = (cfgMicro, seen) => (seen == null ? cfgMicro : minBig(cfgMicro, seen));
      const prevEntry = rateHistory.get(id);
      let prevRateWad = prevEntry?.rateWad ?? pv.rateWad;
      let blocksSinceRebase = 0n;

      if (pv.rateWad !== null && pv.rateWad > 0n) {
        if (!prevEntry) {
          rateHistory.set(id, { rateWad: pv.rateWad, lastJumpBlock: head.number, lastJumpPrevRateWad: pv.rateWad });
        } else if (pv.rateWad !== prevEntry.rateWad) {
          prevRateWad = prevEntry.rateWad;
          rateHistory.set(id, { rateWad: pv.rateWad, lastJumpBlock: head.number, lastJumpPrevRateWad: prevEntry.rateWad });
          blocksSinceRebase = 0n;
        } else {
          prevRateWad = prevEntry.lastJumpPrevRateWad;
          blocksSinceRebase = head.number >= prevEntry.lastJumpBlock ? head.number - prevEntry.lastJumpBlock : 0n;
        }
      }

      return evaluateRebaseArb(
        {
          opportunityId: id,
          chain: chainName,
          chainId,
          vaultProtocol: v.vaultProtocol || "erc4626_vault",
          vaultSymbol: v.vaultSymbol || "VAULT",
          assetSymbol: v.assetSymbol || "ASSET",
          rateMethod: v.rateMethod || "convertToAssets",
          accrualMechanic: v.accrualMechanic || "discrete_rebase",
          prevRateWad,
          newRateWad: pv.rateWad,
          poolSqrtPriceX96: pv.sqrtPriceX96,
          poolRateWad: pv.poolRateWad,
          poolRateUpWad: pv.poolRateUpWad,
          ...poolShape[idx],
          dexPoolLiquidityUsdMicro: w?.liquidityZero ? 0n : parseDecimalToScaled("dexPoolLiquidityUsd", v.dexPoolLiquidityUsd ?? "10000000", 6),
          vaultInstantCapacityUsdMicro: capBy(parseDecimalToScaled("vaultInstantCapacityUsd", v.vaultInstantCapacityUsd ?? "250000", 6), w?.vaultCapUsdMicro),
          maxFlashLoanUsdMicro: capBy(parseDecimalToScaled("maxFlashLoanUsd", v.maxFlashLoanUsd ?? "500000", 6), w?.lenderUsdMicro),
          gasCostUsdMicro: parseDecimalToScaled("gasCostUsd", v.gasCostUsd ?? "1", 6),
          flashLoanFeeBps: BigInt(v.flashLoanFeeBps ?? 0),
          dexSwapFeeBps: ld.liveDepth?.dexSwapFeeBps ?? w?.dexSwapFeeBps ?? BigInt(v.dexSwapFeeBps ?? 1),
          vaultFeeBps: BigInt(v.vaultFeeBps ?? 0),
          liveDepth: ld.liveDepth,
          sizingFallbackReason: ld.reason,
          blocksSinceRebase,
          timestampMs: nowBig,
          nowMs: nowBig,
        },
        cfg,
      );
    }

    const plans = results.filter((r) => r.executable).map(buildRebaseArbPlan);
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
        vaultsEvaluated: results.length,
        rebaseJumpsDetected: results.filter((r) => r.rebaseJumpDetected).length,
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
