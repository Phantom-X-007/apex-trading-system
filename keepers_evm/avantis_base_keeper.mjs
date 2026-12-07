/**
 * APEX Wave 17-C — Avantis (Base, chain 8453) Permissionless Perp Liquidation & TP/SL Keeper (Pure Lane A).
 *
 * Architecture:
 *   - Zero smart contracts, zero flash loans, zero keeper collateral ($0 collateral enforced fail-closed).
 *   - Evaluates open Avantis trades against live/injected Pyth/oracle mark prices using exact BigInt math:
 *       * Liquidation trigger: `lossUsdWad >= collateralUsdWad * liqThresholdBps / 10000` (or explicit liqPrice breach)
 *       * Stop-Loss trigger: adverse move past `slPriceUsdWad` (long: mark <= sl, short: mark >= sl)
 *       * Take-Profit trigger: favorable move past `tpPriceUsdWad` (long: mark >= tp, short: mark <= tp)
 *     Priority strictly: LIQUIDATION > STOP_LOSS > TAKE_PROFIT.
 *   - Fail-closed oracle staleness guard (`maxOracleAgeS`) and future-clock rejection.
 *   - Exact Base L2 execution gas + OP-Stack L1 DA fee (`GasPriceOracle.getL1Fee`) deduction,
 *     gas coverage ratio gate, min net profit hurdle, and dry-run simulation via `eth_call` + `eth_estimateGas`.
 */

import {
  BPS,
  WAD,
  ZERO_ADDRESS,
  decodeRevertReason,
  decodeUint256At,
  encodeCall,
  encodeDynamicBytes,
  errText,
  formatBigIntDecimal,
  isValidSelector,
  mapLimit,
  mulDivDown,
  mulDivUp,
  normalizeAddress,
  assertPriceOnScanBlock,
  openScan,
  padAddress,
  padUint256,
  parseDecimalToBigInt,
  SCAN_SIM_CONCURRENCY,
  simulateCallAndGas,
  weiToUsdWadCeil,
} from "./evm_rpc.mjs";

export const BASE_CHAIN_ID = 8453n;

// Canonical OP-Stack L1 Data Fee GasPriceOracle predeploy on Base (chain 8453)
export const BASE_GAS_PRICE_ORACLE = "0x420000000000000000000000000000000000000f";

// Verified exact Keccak-256 4-byte selectors
export const AVANTIS_SELECTORS = Object.freeze({
  gasOracleGetL1Fee: "0x49948e0e",        // getL1Fee(bytes) -> uint256
  gasOracleL1BaseFee: "0x519b4bd3",       // l1BaseFee() -> uint256
  executeLimitOrder: "0x46f6c8f5",        // executeLimitOrder(uint8,address,uint256,uint256,bytes[])
  executeAutomationOrder: "0x3787b5b6",   // executeAutomationOrder(uint8,address,uint256,uint256,bytes[])
  openTrades: "0xa3a80ffe",               // openTrades(address,uint256,uint256)
});

export const AVANTIS_ORDER_TYPE = Object.freeze({
  take_profit: 0,
  stop_loss: 1,
  liquidation: 2,
});

export const DEFAULT_AVANTIS_L2_GAS_UNITS = 420_000n;
export const DEFAULT_AVANTIS_GAS_BUFFER_BPS = 11_500n;
export const DEFAULT_MIN_GAS_COVERAGE_BPS = 15_000n; // 1.50x (matches apex/quiet_day_yield_extractors.py)
export const DEFAULT_LIQ_THRESHOLD_BPS = 9_000n;     // 90% loss of collateral

/** Encode OP-Stack GasPriceOracle `getL1Fee(bytes)` call. */
export function encodeGetL1Fee(txDataHex) {
  return encodeCall(AVANTIS_SELECTORS.gasOracleGetL1Fee, padUint256(32n), encodeDynamicBytes(txDataHex));
}

/**
 * ABI-encode Avantis permissionless order execution:
 *   `executeLimitOrder(uint8 orderType, address trader, uint256 pairIndex, uint256 tradeIndex, bytes[] priceUpdateData)`
 */
export function encodeAvantisExecuteOrder({
  orderType,
  trader,
  pairIndex,
  tradeIndex,
  priceUpdateData = [],
  selector = AVANTIS_SELECTORS.executeLimitOrder,
}) {
  if (!isValidSelector(selector)) {
    throw new RangeError(`invalid Avantis execution selector: ${String(selector).slice(0, 24)}`);
  }
  const ot = typeof orderType === "string" ? AVANTIS_ORDER_TYPE[orderType] : Number(orderType);
  if (!Number.isInteger(ot) || ot < 0 || ot > 255) {
    throw new RangeError(`invalid Avantis orderType: ${orderType}`);
  }
  if (!Array.isArray(priceUpdateData)) {
    throw new TypeError("priceUpdateData must be an array of 0x hex strings");
  }

  const encodedUpdates = priceUpdateData.map((item) => encodeDynamicBytes(item));
  const count = BigInt(encodedUpdates.length);
  const updateHeads = [];
  let relBytes = count * 32n;
  for (const itemHex of encodedUpdates) {
    updateHeads.push(padUint256(relBytes));
    relBytes += BigInt(itemHex.length / 2);
  }

  // Head has 5 words (160 bytes = 0xa0) before dynamic `bytes[]` starts
  return encodeCall(
    selector,
    padUint256(BigInt(ot)),
    padAddress(trader),
    padUint256(BigInt(pairIndex)),
    padUint256(BigInt(tradeIndex)),
    padUint256(160n),
    padUint256(count),
    ...updateHeads,
    ...encodedUpdates,
  );
}

/**
 * Validate an oracle price quote against `nowS` and `maxOracleAgeS` (fail closed).
 */
export function validateOracleQuote(quote, { nowS, maxOracleAgeS = 15 } = {}) {
  if (!quote || typeof quote !== "object") {
    return { ok: false, reason: "MISSING_ORACLE_PRICE", ageS: null };
  }
  let priceUsdWad;
  let publishTimeS;
  try {
    priceUsdWad = BigInt(quote.priceUsdWad);
    publishTimeS = BigInt(quote.publishTimeS);
  } catch {
    return { ok: false, reason: "MALFORMED_ORACLE_PRICE", ageS: null };
  }
  if (priceUsdWad <= 0n) {
    return { ok: false, reason: "NON_POSITIVE_ORACLE_PRICE", ageS: null };
  }
  if (publishTimeS <= 0n) {
    return { ok: false, reason: "INVALID_ORACLE_TIMESTAMP", ageS: null };
  }
  const nowBig = BigInt(nowS);
  const maxAgeBig = BigInt(maxOracleAgeS);
  if (maxAgeBig < 0n) {
    throw new RangeError("maxOracleAgeS must be non-negative");
  }
  if (publishTimeS > nowBig) {
    return { ok: false, reason: "FUTURE_ORACLE_PRICE", ageS: -Number(publishTimeS - nowBig) };
  }
  const ageS = nowBig - publishTimeS;
  if (ageS > maxAgeBig) {
    return { ok: false, reason: "STALE_ORACLE_PRICE", ageS: Number(ageS) };
  }
  return { ok: true, reason: null, priceUsdWad, publishTimeS, ageS: Number(ageS) };
}

/**
 * Pure BigInt evaluator for an Avantis (Base) open perp trade against an oracle mark price.
 * Enforces $0 keeper collateral, oracle freshness, exact BigInt PnL & liquidation/TP/SL triggers,
 * Base L2 execution gas + L1 data fee deduction, gas coverage ratio, and min profit hurdle.
 */
export function evaluateAvantisTrade({
  tradeId,
  trader,
  pairIndex,
  tradeIndex,
  market,
  side,
  collateralUsdWad,
  notionalUsdWad = null,
  leverageWad = null,
  openPriceUsdWad,
  tpPriceUsdWad = 0n,
  slPriceUsdWad = 0n,
  liqPriceUsdWad = 0n,
  liqThresholdBps = DEFAULT_LIQ_THRESHOLD_BPS,
  borrowRolloverFeesUsdWad = 0n,
  executionFeeUsdWad,
  liquidationBonusBps = 0n,
  keeperBonusShareWad = 0n,
  penaltyBase = "collateral",
  keeperCollateralRequiredUsdWad = 0n,
  oracleQuote,
  nowS,
  maxOracleAgeS = 15,
  l2GasUnits = DEFAULT_AVANTIS_L2_GAS_UNITS,
  l2BaseFeeWei,
  l2PriorityFeeWei = 0n,
  l1DataFeeWei = 0n,
  maxL2BaseFeeWei = null,
  maxTxGas = 2_000_000n,
  ethPriceUsdWad,
  minProfitUsdWad = parseDecimalToBigInt("0.25", 18),
  minGasCoverageBps = DEFAULT_MIN_GAS_COVERAGE_BPS,
}) {
  const traderAddr = normalizeAddress(trader, "trader");
  const normSide = String(side || "").toLowerCase();
  if (normSide !== "long" && normSide !== "short") {
    throw new RangeError(`invalid Avantis trade side: ${side}`);
  }
  const normPenaltyBase = String(penaltyBase || "collateral").toLowerCase();
  if (normPenaltyBase !== "collateral" && normPenaltyBase !== "notional") {
    throw new RangeError(`invalid penaltyBase: ${penaltyBase}`);
  }

  const keeperCol = BigInt(keeperCollateralRequiredUsdWad);
  if (keeperCol !== 0n) {
    throw new RangeError("Avantis keeper enforces $0 keeper collateral (keeperCollateralRequiredUsdWad must be 0)");
  }

  const colWad = BigInt(collateralUsdWad);
  const openPx = BigInt(openPriceUsdWad);
  const tpPx = BigInt(tpPriceUsdWad);
  const slPx = BigInt(slPriceUsdWad);
  const liqPx = BigInt(liqPriceUsdWad);
  const liqThreshBps = BigInt(liqThresholdBps);
  const feesWad = BigInt(borrowRolloverFeesUsdWad);
  const execFeeWad = BigInt(executionFeeUsdWad);
  const liqBonusBps = BigInt(liquidationBonusBps);
  const bonusShareWad = BigInt(keeperBonusShareWad);
  const gasU = BigInt(l2GasUnits);
  const baseFee = BigInt(l2BaseFeeWei);
  const prioFee = BigInt(l2PriorityFeeWei);
  const l1FeeWei = BigInt(l1DataFeeWei);
  const ethPx = BigInt(ethPriceUsdWad);
  const minProfit = BigInt(minProfitUsdWad);
  const minCovBps = BigInt(minGasCoverageBps);

  const notionalWad =
    notionalUsdWad != null
      ? BigInt(notionalUsdWad)
      : leverageWad != null
        ? mulDivDown(colWad, BigInt(leverageWad), WAD)
        : 0n;

  if (
    colWad <= 0n ||
    notionalWad <= 0n ||
    openPx <= 0n ||
    tpPx < 0n ||
    slPx < 0n ||
    liqPx < 0n ||
    liqThreshBps <= 0n ||
    liqThreshBps > BPS ||
    feesWad < 0n ||
    execFeeWad < 0n ||
    liqBonusBps < 0n ||
    liqBonusBps > BPS ||
    bonusShareWad < 0n ||
    bonusShareWad > WAD ||
    gasU <= 0n ||
    baseFee < 0n ||
    prioFee < 0n ||
    l1FeeWei < 0n ||
    ethPx <= 0n ||
    minProfit < 0n ||
    minCovBps < BPS
  ) {
    throw new RangeError("evaluateAvantisTrade received invalid trade/gas/fee parameter");
  }

  const baseResult = {
    keeper: "avantis_base",
    chainId: BASE_CHAIN_ID.toString(),
    tradeId: String(tradeId || `${traderAddr}:${pairIndex}:${tradeIndex}`),
    trader: traderAddr,
    pairIndex: BigInt(pairIndex).toString(),
    tradeIndex: BigInt(tradeIndex).toString(),
    market: String(market || `PAIR_${pairIndex}`),
    side: normSide,
    zeroCollateralRequired: true,
    zeroFlashLoanRequired: true,
  };

  // Fail-closed oracle freshness check
  const oracleCheck = validateOracleQuote(oracleQuote, { nowS, maxOracleAgeS });
  if (!oracleCheck.ok) {
    return {
      ...baseResult,
      action: "SKIP",
      executable: false,
      triggered: false,
      triggerType: null,
      skipReason: oracleCheck.reason,
      oracleAgeS: oracleCheck.ageS,
    };
  }

  const markPx = oracleCheck.priceUsdWad;

  // Exact BigInt PnL:
  //   long:  (mark - open) * notional / open - borrowRolloverFees
  //   short: (open - mark) * notional / open - borrowRolloverFees
  const priceDelta = normSide === "long" ? markPx - openPx : openPx - markPx;
  const rawPnlUsdWad = (priceDelta * notionalWad) / openPx;
  const netPnlUsdWad = rawPnlUsdWad - feesWad;
  const lossUsdWad = netPnlUsdWad < 0n ? -netPnlUsdWad : 0n;
  const liqLossThresholdUsdWad = mulDivDown(colWad, liqThreshBps, BPS);

  const liqByLoss = lossUsdWad >= liqLossThresholdUsdWad;
  const liqByPrice = liqPx > 0n && (normSide === "long" ? markPx <= liqPx : markPx >= liqPx);
  const slHit = slPx > 0n && (normSide === "long" ? markPx <= slPx : markPx >= slPx);
  const tpHit = tpPx > 0n && (normSide === "long" ? markPx >= tpPx : markPx <= tpPx);

  let triggerType = null;
  if (liqByLoss || liqByPrice) triggerType = "liquidation";
  else if (slHit) triggerType = "stop_loss";
  else if (tpHit) triggerType = "take_profit";

  if (!triggerType) {
    return {
      ...baseResult,
      action: "SKIP",
      executable: false,
      triggered: false,
      triggerType: null,
      skipReason: "TRIGGER_NOT_MET",
      markPriceUsd: formatBigIntDecimal(markPx, 18, 6),
      netPnlUsd: formatBigIntDecimal(netPnlUsdWad, 18, 6),
      lossUsd: formatBigIntDecimal(lossUsdWad, 18, 6),
      liqLossThresholdUsd: formatBigIntDecimal(liqLossThresholdUsdWad, 18, 6),
      oracleAgeS: oracleCheck.ageS,
    };
  }

  const penaltyBaseWad = normPenaltyBase === "collateral" ? colWad : notionalWad;
  const liqBonusUsdWad =
    triggerType === "liquidation"
      ? mulDivDown(mulDivDown(penaltyBaseWad, liqBonusBps, BPS), bonusShareWad, WAD)
      : 0n;
  const grossRewardUsdWad = execFeeWad + liqBonusUsdWad;

  const effectiveL2GasPriceWei = baseFee + prioFee;
  const l2GasWei = gasU * effectiveL2GasPriceWei;
  const l2GasUsdWad = weiToUsdWadCeil(l2GasWei, ethPx);
  const l1DataFeeUsdWad = weiToUsdWadCeil(l1FeeWei, ethPx);
  const totalGasCostUsdWad = l2GasUsdWad + l1DataFeeUsdWad;
  const netProfitUsdWad = grossRewardUsdWad - totalGasCostUsdWad;

  // Gas coverage ratio in bps: gross * 10000 / totalGasCost
  const gasCoverageBps = totalGasCostUsdWad > 0n ? mulDivDown(grossRewardUsdWad, BPS, totalGasCostUsdWad) : null;

  let skipReason = null;
  if (maxL2BaseFeeWei != null && baseFee > BigInt(maxL2BaseFeeWei)) {
    skipReason = "BASE_FEE_ABOVE_CAP";
  } else if (gasU > BigInt(maxTxGas)) {
    skipReason = "TX_GAS_ABOVE_CAP";
  } else if (netProfitUsdWad <= 0n) {
    skipReason = "GAS_AND_L1_FEE_EXCEED_PAYOUT";
  } else if (netProfitUsdWad < minProfit) {
    skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  } else if (totalGasCostUsdWad > 0n && grossRewardUsdWad * BPS < totalGasCostUsdWad * minCovBps) {
    skipReason = "BELOW_MIN_GAS_COVERAGE_RATIO";
  }

  const executable = skipReason === null;
  return {
    ...baseResult,
    action: executable ? "EXECUTABLE" : "SKIP",
    executable,
    triggered: true,
    triggerType,
    orderTypeCode: AVANTIS_ORDER_TYPE[triggerType],
    skipReason,
    markPriceUsdWad: markPx,
    markPriceUsd: formatBigIntDecimal(markPx, 18, 6),
    netPnlUsdWad,
    netPnlUsd: formatBigIntDecimal(netPnlUsdWad, 18, 6),
    lossUsdWad,
    lossUsd: formatBigIntDecimal(lossUsdWad, 18, 6),
    liqLossThresholdUsdWad,
    liqLossThresholdUsd: formatBigIntDecimal(liqLossThresholdUsdWad, 18, 6),
    oracleAgeS: oracleCheck.ageS,
    executionFeeUsdWad: execFeeWad,
    executionFeeUsd: formatBigIntDecimal(execFeeWad, 18, 6),
    liquidationBonusUsdWad: liqBonusUsdWad,
    liquidationBonusUsd: formatBigIntDecimal(liqBonusUsdWad, 18, 6),
    grossRewardUsdWad,
    grossRewardUsd: formatBigIntDecimal(grossRewardUsdWad, 18, 6),
    l2GasUnits: gasU.toString(),
    l2GasWei: l2GasWei.toString(),
    l2GasUsdWad,
    l2GasUsd: formatBigIntDecimal(l2GasUsdWad, 18, 6),
    l1DataFeeWei: l1FeeWei.toString(),
    l1DataFeeUsdWad,
    l1DataFeeUsd: formatBigIntDecimal(l1DataFeeUsdWad, 18, 6),
    totalGasCostUsdWad,
    totalGasCostUsd: formatBigIntDecimal(totalGasCostUsdWad, 18, 6),
    gasCoverageRatio: gasCoverageBps != null ? formatBigIntDecimal(gasCoverageBps, 4, 4) : null,
    netProfitUsdWad,
    netProfitUsd: formatBigIntDecimal(netProfitUsdWad, 18, 6),
  };
}

/**
 * Scan open Avantis trades on Base (chain 8453), query OP-Stack GasPriceOracle for L1 DA fee
 * when not explicitly injected, and dry-run simulate triggered executions via `eth_call` + `eth_estimateGas`.
 */
export async function scanAvantisBase({
  rpc,
  tradingContract,
  keeperAddress = ZERO_ADDRESS,
  trades = [],
  oracleQuotes = {}, // keyed by market or pairIndex -> { priceUsdWad, publishTimeS, priceUpdateData? }
  ethPriceUsdWad,
  ethPriceBlockHash = null, // the block ethPriceUsdWad was read at: must be this scan's block (keeper_runner always passes it)
  expectedChainId = BASE_CHAIN_ID,
  maxBlockAgeS = 30,
  maxOracleAgeS = 15,
  minProfitUsdWad = parseDecimalToBigInt("0.25", 18),
  minGasCoverageBps = DEFAULT_MIN_GAS_COVERAGE_BPS,
  l2PriorityFeeWei = 1_000_000n, // 0.001 gwei typical Base priority tip
  defaultL1DataFeeWei = null,    // if null, queries GasPriceOracle.getL1Fee(callData) on Base
  maxL2BaseFeeWei = null,
  maxTxGas = 2_000_000n,
  gasBufferBps = DEFAULT_AVANTIS_GAS_BUFFER_BPS,
  gasOracleAddress = BASE_GAS_PRICE_ORACLE,
  executeSelector = AVANTIS_SELECTORS.executeLimitOrder,
  nowS = () => Math.floor(Date.now() / 1000),
} = {}) {
  if (!rpc) throw new TypeError("scanAvantisBase requires an rpc client");
  const ethPx = BigInt(ethPriceUsdWad);
  if (ethPx <= 0n) throw new RangeError("scanAvantisBase requires ethPriceUsdWad > 0");
  const targetContract = normalizeAddress(tradingContract, "tradingContract");
  const fromAddr = normalizeAddress(keeperAddress, "keeperAddress");
  const gasOracleAddr = normalizeAddress(gasOracleAddress, "gasOracleAddress");

  // Round trip 1 opens the scan: chain-id check + head block of ONE endpoint (a wrong chain still fails the scan).
  // The simulations and the L1 data fee read below go through `scan`: that endpoint only, at that head's hash.
  const scan = await openScan(rpc, { expectedChainId, nowS, maxHeadAgeS: maxBlockAgeS });
  assertPriceOnScanBlock(scan, ethPriceBlockHash);
  const block = scan.block;
  const l2BaseFeeWei = block.baseFeePerGas;
  const clockS = scan.clockS;
  const quoteMap = oracleQuotes instanceof Map ? oracleQuotes : new Map(Object.entries(oracleQuotes || {}));

  // Triggered trades simulate concurrently (bounded); results keep the configured trade order.
  const opportunities = await mapLimit([...(trades || [])], SCAN_SIM_CONCURRENCY, async (t) => {
    // A head that is not fresh decides nothing: a fresh oracle quote does not make old chain state current.
    if (scan.staleReason) {
      return {
        keeper: "avantis_base",
        chainId: scan.chainId.toString(),
        tradeId: String(t?.tradeId || "invalid"),
        action: "SKIP",
        executable: false,
        triggered: false,
        skipReason: scan.staleReason,
        blockAgeS: scan.headAgeS,
        zeroCollateralRequired: true,
        zeroFlashLoanRequired: true,
      };
    }

    const quote =
      t.oracleQuote ??
      quoteMap.get(String(t.market ?? "")) ??
      quoteMap.get(String(t.pairIndex ?? "")) ??
      null;

    // Pre-evaluation with conservative fallback L1 fee (0 or defaultL1DataFeeWei) before simulation
    const preL1FeeWei = t.l1DataFeeWei != null ? BigInt(t.l1DataFeeWei) : defaultL1DataFeeWei != null ? BigInt(defaultL1DataFeeWei) : 0n;

    let pre;
    try {
      pre = evaluateAvantisTrade({
        ...t,
        oracleQuote: quote,
        nowS: clockS,
        maxOracleAgeS,
        l2BaseFeeWei,
        l2PriorityFeeWei,
        l1DataFeeWei: preL1FeeWei,
        maxL2BaseFeeWei,
        maxTxGas,
        ethPriceUsdWad: ethPx,
        minProfitUsdWad,
        minGasCoverageBps,
      });
    } catch (err) {
      return {
        keeper: "avantis_base",
        chainId: scan.chainId.toString(),
        tradeId: String(t?.tradeId || "invalid"),
        action: "SKIP",
        executable: false,
        triggered: false,
        skipReason: `INVALID_TRADE_PARAMS: ${errText(err, 120)}`,
        zeroCollateralRequired: true,
        zeroFlashLoanRequired: true,
      };
    }

    if (!pre.executable) return pre;

    const priceUpdateData = t.priceUpdateData ?? quote?.priceUpdateData ?? [];
    const callData = encodeAvantisExecuteOrder({
      orderType: pre.orderTypeCode,
      trader: pre.trader,
      pairIndex: t.pairIndex,
      tradeIndex: t.tradeIndex,
      priceUpdateData,
      selector: executeSelector,
    });

    // The simulation (eth_call + eth_estimateGas) and the L1 data fee read leave in the same round trip.
    const tx = { from: fromAddr, to: targetContract, data: callData };
    const simP = simulateCallAndGas(scan, tx);
    simP.catch(() => {}); // awaited below; never an unhandled rejection when the L1 fee read fails first

    // Query Base OP-Stack GasPriceOracle.getL1Fee(callData) when L1 fee is not explicitly injected
    let resolvedL1FeeWei = preL1FeeWei;
    if (t.l1DataFeeWei == null && defaultL1DataFeeWei == null) {
      try {
        const l1Hex = await scan.eth_call({ to: gasOracleAddr, data: encodeGetL1Fee(callData) });
        resolvedL1FeeWei = decodeUint256At(l1Hex, 0);
      } catch (err) {
        return {
          ...pre,
          action: "SKIP",
          executable: false,
          skipReason: `L1_FEE_ORACLE_FAILED: ${errText(err, 100)}`,
          tx: { to: targetContract, data: callData },
        };
      }
    }

    let simGasRaw;
    try {
      simGasRaw = (await simP).gas;
    } catch (err) {
      const rev = err?.data ? decodeRevertReason(err.data) : errText(err, 120);
      return {
        ...pre,
        action: "SKIP",
        executable: false,
        skipReason: `SIMULATION_FAILED: ${rev}`,
        tx: { to: targetContract, data: callData },
      };
    }

    const bufferedL2Gas = mulDivUp(simGasRaw, BigInt(gasBufferBps), BPS);
    const post = evaluateAvantisTrade({
      ...t,
      oracleQuote: quote,
      nowS: clockS,
      maxOracleAgeS,
      l2GasUnits: bufferedL2Gas,
      l2BaseFeeWei,
      l2PriorityFeeWei,
      l1DataFeeWei: resolvedL1FeeWei,
      maxL2BaseFeeWei,
      maxTxGas,
      ethPriceUsdWad: ethPx,
      minProfitUsdWad,
      minGasCoverageBps,
    });

    return {
      ...post,
      action: post.executable ? "SIMULATED_READY" : "SKIP",
      simulated: true,
      simRawL2GasUnits: simGasRaw.toString(),
      simBufferedL2GasUnits: bufferedL2Gas.toString(),
      tx: { to: targetContract, data: callData },
    };
  });

  return {
    keeper: "avantis_base",
    chainId: scan.chainId.toString(),
    blockNumber: block.number.toString(),
    blockHash: block.hash,
    blockTimestampS: block.timestamp.toString(),
    l2BaseFeeWei: l2BaseFeeWei.toString(),
    scanned: Array.isArray(trades) ? trades.length : 0,
    ready: opportunities.filter((o) => o.executable).length,
    opportunities,
  };
}
