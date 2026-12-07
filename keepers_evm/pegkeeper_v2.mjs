/**
 * APEX Wave 17-C — Curve PegKeeperV2.update() Permissionless EOA Keeper (Pure Lane A).
 *
 * Architecture:
 *   - Zero smart contracts, zero flash loans, zero trading collateral.
 *   - Batches `estimate_caller_profit()`, `last_change()`, `action_delay()`, and `debt()` across
 *     all configured Curve PegKeeperV2 pools in ONE Multicall3 `aggregate3` eth_call.
 *   - Evaluates exact BigInt caller profit (Curve PegKeeperV2 pays 20%-50% of realized peg-defense
 *     arbitrage profit directly to the caller) against EIP-1559 gas cost.
 *   - Simulates profitable `update()` / `update(address)` calls via `eth_call` + `eth_estimateGas`
 *     and re-checks profitability with exact simulated profit and buffered gas cost.
 *   - Strictly dry-run / read-only in Lane A (never signs or broadcasts).
 */

import {
  BPS,
  WAD,
  ZERO_ADDRESS,
  decodeRevertReason,
  decodeUint256At,
  encodeCall,
  errText,
  formatBigIntDecimal,
  isValidSelector,
  assertPriceOnScanBlock,
  mapLimit,
  mulDivUp,
  normalizeAddress,
  openScan,
  padAddress,
  parseDecimalToBigInt,
  SCAN_SIM_CONCURRENCY,
  simulateCallAndGas,
  tokenToUsdWadFloor,
  weiToUsdWadCeil,
} from "./evm_rpc.mjs";

// Verified exact Keccak-256 4-byte selectors for Curve PegKeeperV2 (Vyper)
export const PEG_KEEPER_SELECTORS = Object.freeze({
  estimateCallerProfit: "0xd0d18491", // estimate_caller_profit() -> uint256
  update: "0xa2e62045",               // update() -> uint256
  updateBeneficiary: "0x1c1b8772",    // update(address) -> uint256
  lastChange: "0x394b146d",           // last_change() -> uint256
  actionDelay: "0x2b9b01e3",          // action_delay() -> uint256
  debt: "0x0dca59c1",                 // debt() -> uint256
  callerShare: "0xdf81cd3f",          // caller_share() -> uint256 (1e5 scale in Vyper)
  calcProfit: "0x322f15d9",           // calc_profit() -> uint256
});

// Curve PegKeeperV2 canonical caller-share bounds (20% - 50%, matching apex/firepit_preliq_evc_engine.py)
export const PEG_KEEPER_MIN_CALLER_SHARE_BPS = 2_000n;
export const PEG_KEEPER_MAX_CALLER_SHARE_BPS = 5_000n;
export const DEFAULT_PEG_KEEPER_GAS_UNITS = 350_000n;
export const DEFAULT_GAS_BUFFER_BPS = 11_500n; // +15% safety buffer on eth_estimateGas

export function encodePegKeeperUpdate(beneficiary = null) {
  if (beneficiary == null || beneficiary === "") {
    return PEG_KEEPER_SELECTORS.update;
  }
  return encodeCall(PEG_KEEPER_SELECTORS.updateBeneficiary, padAddress(beneficiary));
}

/**
 * Pure BigInt evaluator for a single Curve PegKeeperV2 pool snapshot.
 * Fails closed on stale/future timestamps, cooldown active, base-fee cap breach,
 * zero profit, or net profit below `minProfitUsdWad`.
 */
export function evaluatePegKeeperOpportunity({
  poolId,
  poolAddress,
  estimatedCallerProfitRaw,
  rewardDecimals = 18,
  rewardTokenPriceUsdWad = WAD,
  lastChangeS = 0n,
  actionDelayS = 0n,
  blockTimestampS,
  nowS = null,
  maxBlockAgeS = 30,
  gasUnits = DEFAULT_PEG_KEEPER_GAS_UNITS,
  baseFeeWei,
  priorityFeeWei = 0n,
  maxBaseFeeWei = null,
  maxTxGas = 1_500_000n,
  ethPriceUsdWad,
  minProfitUsdWad = parseDecimalToBigInt("2.00", 18),
  callerShareBps = null,
  debtRaw = null,
}) {
  const addr = normalizeAddress(poolAddress, "pegKeeper");
  const profitRaw = BigInt(estimatedCallerProfitRaw);
  const lastChange = BigInt(lastChangeS);
  const delay = BigInt(actionDelayS);
  const blockTs = BigInt(blockTimestampS);
  const gasU = BigInt(gasUnits);
  const baseFee = BigInt(baseFeeWei);
  const prioFee = BigInt(priorityFeeWei);
  const maxGas = BigInt(maxTxGas);
  const ethPx = BigInt(ethPriceUsdWad);
  const rewardPx = BigInt(rewardTokenPriceUsdWad);
  const minProfit = BigInt(minProfitUsdWad);

  if (profitRaw < 0n || lastChange < 0n || delay < 0n || blockTs < 0n) {
    throw new RangeError("PegKeeperV2 numeric inputs must be non-negative");
  }
  if (gasU <= 0n || baseFee < 0n || prioFee < 0n || ethPx <= 0n || rewardPx <= 0n || minProfit < 0n) {
    throw new RangeError("PegKeeperV2 gas/price inputs invalid");
  }
  if (callerShareBps != null) {
    const share = BigInt(callerShareBps);
    if (share < PEG_KEEPER_MIN_CALLER_SHARE_BPS || share > PEG_KEEPER_MAX_CALLER_SHARE_BPS) {
      throw new RangeError(`PegKeeperV2 callerShareBps ${share} outside [2000, 5000]`);
    }
  }

  let blockAgeS = null;
  let stalenessReason = null;
  if (nowS != null) {
    const nowBig = BigInt(nowS);
    if (blockTs > nowBig + 15n) {
      stalenessReason = "FUTURE_BLOCK_TIMESTAMP";
      blockAgeS = Number(blockTs - nowBig);
    } else if (nowBig > blockTs && nowBig - blockTs > BigInt(maxBlockAgeS)) {
      stalenessReason = "STALE_BLOCK_TELEMETRY";
      blockAgeS = Number(nowBig - blockTs);
    } else {
      blockAgeS = nowBig >= blockTs ? Number(nowBig - blockTs) : 0;
    }
  }

  let futureLastChange = false;
  let cooldownRemainingS = 0n;
  if (lastChange > blockTs) {
    futureLastChange = true;
    cooldownRemainingS = delay;
  } else if (lastChange > 0n && delay > 0n) {
    const readyAt = lastChange + delay;
    if (blockTs < readyAt) cooldownRemainingS = readyAt - blockTs;
  }

  const grossRewardUsdWad = tokenToUsdWadFloor(profitRaw, rewardDecimals, rewardPx);
  const effectiveGasPriceWei = baseFee + prioFee;
  const gasCostWei = gasU * effectiveGasPriceWei;
  const gasCostUsdWad = weiToUsdWadCeil(gasCostWei, ethPx);
  const netProfitUsdWad = grossRewardUsdWad - gasCostUsdWad;

  let skipReason = null;
  if (stalenessReason) {
    skipReason = stalenessReason;
  } else if (futureLastChange) {
    skipReason = "FUTURE_LAST_UPDATE_TIMESTAMP";
  } else if (cooldownRemainingS > 0n) {
    skipReason = "PEG_KEEPER_ACTION_DELAY_ACTIVE";
  } else if (maxBaseFeeWei != null && baseFee > BigInt(maxBaseFeeWei)) {
    skipReason = "BASE_FEE_ABOVE_CAP";
  } else if (gasU > maxGas) {
    skipReason = "TX_GAS_ABOVE_CAP";
  } else if (profitRaw === 0n) {
    skipReason = "NO_PEG_DEFENSE_PROFIT";
  } else if (netProfitUsdWad <= 0n) {
    skipReason = "CALLER_SHARE_BELOW_GAS";
  } else if (netProfitUsdWad < minProfit) {
    skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  }

  const executable = skipReason === null;
  return {
    keeper: "curve_pegkeeper_v2",
    poolId: String(poolId || addr),
    poolAddress: addr,
    action: executable ? "EXECUTABLE" : "SKIP",
    executable,
    skipReason,
    zeroCollateralRequired: true,
    zeroFlashLoanRequired: true,
    estimatedCallerProfitRaw: profitRaw.toString(),
    rewardDecimals: Number(rewardDecimals),
    rewardTokenPriceUsdWad: rewardPx,
    grossRewardUsdWad,
    grossRewardUsd: formatBigIntDecimal(grossRewardUsdWad, 18, 6),
    gasUnits: gasU.toString(),
    effectiveGasPriceWei: effectiveGasPriceWei.toString(),
    gasCostWei: gasCostWei.toString(),
    gasCostUsdWad,
    gasCostUsd: formatBigIntDecimal(gasCostUsdWad, 18, 6),
    netProfitUsdWad,
    netProfitUsd: formatBigIntDecimal(netProfitUsdWad, 18, 6),
    cooldownRemainingS: cooldownRemainingS.toString(),
    blockAgeS,
    debtRaw: debtRaw != null ? BigInt(debtRaw).toString() : null,
  };
}

/**
 * Scan all configured Curve PegKeeperV2 pools via Multicall3, evaluate profitability,
 * and dry-run simulate (`eth_call` + `eth_estimateGas`) every candidate clearing pre-sim gates.
 */
export async function scanPegKeepersV2({
  rpc,
  pools = [],
  ethPriceUsdWad,
  ethPriceBlockHash = null, // the block ethPriceUsdWad was read at: must be this scan's block (keeper_runner always passes it)
  keeperAddress = ZERO_ADDRESS,
  expectedChainId = 1n,
  minProfitUsdWad = parseDecimalToBigInt("2.00", 18),
  priorityFeeWei = 100_000_000n, // 0.1 gwei default
  maxBaseFeeWei = null,
  maxTxGas = 1_500_000n,
  defaultGasUnits = DEFAULT_PEG_KEEPER_GAS_UNITS,
  gasBufferBps = DEFAULT_GAS_BUFFER_BPS,
  maxBlockAgeS = 30,
  multicallAddress,
  nowS = () => Math.floor(Date.now() / 1000),
} = {}) {
  if (!rpc) throw new TypeError("scanPegKeepersV2 requires an rpc client");
  const ethPx = BigInt(ethPriceUsdWad);
  if (ethPx <= 0n) throw new RangeError("scanPegKeepersV2 requires ethPriceUsdWad > 0");
  const fromAddr = normalizeAddress(keeperAddress, "keeperAddress");

  // Round trip 1 opens the scan: the chain-id check and the head block of ONE endpoint leave together (a wrong chain
  // is CHAIN_ID_MISMATCH whatever else is wrong: a malformed block, a bad pool config below). Every state read and
  // simulation below goes through `scan`: that endpoint only, pinned to that head's hash, never `latest`.
  const scan = await openScan(rpc, { expectedChainId, nowS, maxHeadAgeS: maxBlockAgeS });
  assertPriceOnScanBlock(scan, ethPriceBlockHash);
  const block = scan.block;
  const baseFeeWei = block.baseFeePerGas;
  const clockS = scan.clockS;

  // Validate pool configs and assemble a single Multicall3 batch (4 reads per pool).
  const validatedPools = (Array.isArray(pools) ? pools : []).map((p, idx) => {
    const address = normalizeAddress(p.address, `pools[${idx}].address`);
    const profitSelector = p.estimateCallerProfitSelector || PEG_KEEPER_SELECTORS.estimateCallerProfit;
    if (!isValidSelector(profitSelector)) {
      throw new RangeError(`invalid estimateCallerProfitSelector for pool ${p.id || idx}`);
    }
    return {
      id: String(p.id || p.label || `pegkeeper_${idx}`),
      address,
      decimals: p.decimals ?? 18,
      rewardTokenPriceUsdWad: p.rewardTokenPriceUsdWad != null ? BigInt(p.rewardTokenPriceUsdWad) : parseDecimalToBigInt(p.rewardTokenPriceUsd ?? "1", 18),
      beneficiary: p.beneficiary ? normalizeAddress(p.beneficiary, "beneficiary") : null,
      fallbackActionDelayS: p.actionDelayS != null ? BigInt(p.actionDelayS) : null,
      profitSelector,
    };
  });

  const result = (opportunities) => ({
    keeper: "curve_pegkeeper_v2",
    chainId: scan.chainId.toString(),
    blockNumber: block.number.toString(),
    blockHash: block.hash,
    blockTimestampS: block.timestamp.toString(),
    baseFeeWei: baseFeeWei.toString(),
    scanned: validatedPools.length,
    ready: opportunities.filter((o) => o.executable).length,
    ...(scan.staleReason ? { staleReason: scan.staleReason } : {}),
    opportunities,
  });

  // A head that is not fresh decides nothing (HEAD_REGRESSED, STALE_HEAD, FUTURE_HEAD_ANCHOR, STALE_HEAD_HTTP_DATE,
  // FUTURE_HEAD_HTTP_DATE, STALE_BLOCK_TELEMETRY, FUTURE_BLOCK_TIMESTAMP): every pool is skipped and nothing is read,
  // whatever ETH/USD price (an operator's static override included) the caller supplied.
  if (scan.staleReason) {
    return result(validatedPools.map((pool) => ({
      keeper: "curve_pegkeeper_v2",
      poolId: pool.id,
      poolAddress: pool.address,
      action: "SKIP",
      executable: false,
      skipReason: scan.staleReason,
      blockAgeS: scan.headAgeS,
      zeroCollateralRequired: true,
      zeroFlashLoanRequired: true,
    })));
  }

  const mcCalls = [];
  for (const p of validatedPools) {
    mcCalls.push(
      { target: p.address, allowFailure: true, callData: p.profitSelector },
      { target: p.address, allowFailure: true, callData: PEG_KEEPER_SELECTORS.lastChange },
      { target: p.address, allowFailure: true, callData: PEG_KEEPER_SELECTORS.actionDelay },
      { target: p.address, allowFailure: true, callData: PEG_KEEPER_SELECTORS.debt },
    );
  }

  // Round trip 2: all pool state at the scan block.
  const mcRes = mcCalls.length > 0 ? await scan.multicall3(mcCalls, multicallAddress ? { multicallAddress } : {}) : [];

  // Candidates simulate concurrently (bounded); results keep the configured pool order.
  const opportunities = await mapLimit(validatedPools, SCAN_SIM_CONCURRENCY, async (pool, i) => {
    const rProfit = mcRes[i * 4];
    const rLast = mcRes[i * 4 + 1];
    const rDelay = mcRes[i * 4 + 2];
    const rDebt = mcRes[i * 4 + 3];

    if (!rProfit?.success) {
      return {
        keeper: "curve_pegkeeper_v2",
        poolId: pool.id,
        poolAddress: pool.address,
        action: "SKIP",
        executable: false,
        skipReason: `ESTIMATE_CALL_REVERTED: ${decodeRevertReason(rProfit?.returnData)}`,
        zeroCollateralRequired: true,
        zeroFlashLoanRequired: true,
      };
    }

    // An unreadable last_change is not "never changed", and an unreadable action_delay is not "no delay" (unless the
    // owner configured `actionDelayS` for this pool): without both the cooldown cannot be checked.
    const delayReadable = Boolean(rDelay?.success) && rDelay.returnData !== "0x";
    const cooldownUnreadable = !rLast?.success || rLast.returnData === "0x"
      ? "LAST_CHANGE_UNREADABLE"
      : !delayReadable && pool.fallbackActionDelayS === null ? "ACTION_DELAY_UNREADABLE" : null;
    if (cooldownUnreadable) {
      return {
        keeper: "curve_pegkeeper_v2",
        poolId: pool.id,
        poolAddress: pool.address,
        action: "SKIP",
        executable: false,
        skipReason: cooldownUnreadable,
        zeroCollateralRequired: true,
        zeroFlashLoanRequired: true,
      };
    }

    let estProfitRaw;
    let lastChangeS;
    let actionDelayS = pool.fallbackActionDelayS;
    let debtRaw = null;
    try {
      estProfitRaw = decodeUint256At(rProfit.returnData, 0);
      lastChangeS = decodeUint256At(rLast.returnData, 0);
      if (delayReadable) actionDelayS = decodeUint256At(rDelay.returnData, 0);
      if (rDebt?.success && rDebt.returnData !== "0x") debtRaw = decodeUint256At(rDebt.returnData, 0);
    } catch (err) {
      return {
        keeper: "curve_pegkeeper_v2",
        poolId: pool.id,
        poolAddress: pool.address,
        action: "SKIP",
        executable: false,
        skipReason: `MALFORMED_RETURN_DATA: ${errText(err, 100)}`,
        zeroCollateralRequired: true,
        zeroFlashLoanRequired: true,
      };
    }

    const preEval = evaluatePegKeeperOpportunity({
      poolId: pool.id,
      poolAddress: pool.address,
      estimatedCallerProfitRaw: estProfitRaw,
      rewardDecimals: pool.decimals,
      rewardTokenPriceUsdWad: pool.rewardTokenPriceUsdWad,
      lastChangeS,
      actionDelayS,
      blockTimestampS: block.timestamp,
      nowS: clockS,
      maxBlockAgeS,
      gasUnits: defaultGasUnits,
      baseFeeWei,
      priorityFeeWei,
      maxBaseFeeWei,
      maxTxGas,
      ethPriceUsdWad: ethPx,
      minProfitUsdWad,
      debtRaw,
    });

    if (!preEval.executable) return preEval;

    // Dry-run simulate update() via eth_call + eth_estimateGas (one round trip), on the scan block's state
    const callData = encodePegKeeperUpdate(pool.beneficiary);
    const tx = { from: fromAddr, to: pool.address, data: callData };

    let simProfitRaw;
    let simGasRaw;
    try {
      const sim = await simulateCallAndGas(scan, tx);
      // update() returns uint256: an empty return is no PegKeeper at that address (or a backend that ignored the pin),
      // never the pre-evaluation's estimate
      if (sim.ret === "0x") return { ...preEval, action: "SKIP", executable: false, skipReason: "SIMULATION_FAILED: EMPTY_RETURN", callData };
      simProfitRaw = decodeUint256At(sim.ret, 0);
      simGasRaw = sim.gas;
    } catch (err) {
      const revertTxt = err?.data ? decodeRevertReason(err.data) : errText(err, 120);
      return {
        ...preEval,
        action: "SKIP",
        executable: false,
        skipReason: `SIMULATION_FAILED: ${revertTxt}`,
        callData,
      };
    }

    const bufferedGasUnits = mulDivUp(simGasRaw, BigInt(gasBufferBps), BPS);
    const postEval = evaluatePegKeeperOpportunity({
      poolId: pool.id,
      poolAddress: pool.address,
      estimatedCallerProfitRaw: simProfitRaw,
      rewardDecimals: pool.decimals,
      rewardTokenPriceUsdWad: pool.rewardTokenPriceUsdWad,
      lastChangeS,
      actionDelayS,
      blockTimestampS: block.timestamp,
      nowS: clockS,
      maxBlockAgeS,
      gasUnits: bufferedGasUnits,
      baseFeeWei,
      priorityFeeWei,
      maxBaseFeeWei,
      maxTxGas,
      ethPriceUsdWad: ethPx,
      minProfitUsdWad,
      debtRaw,
    });

    return {
      ...postEval,
      action: postEval.executable ? "SIMULATED_READY" : "SKIP",
      simulated: true,
      simRawGasUnits: simGasRaw.toString(),
      simBufferedGasUnits: bufferedGasUnits.toString(),
      simReturnedProfitRaw: simProfitRaw.toString(),
      tx: { to: pool.address, data: callData },
    };
  });

  return result(opportunities);
}
