/**
 * Snapshot/adapter inputs are read-only. The output is unsigned and tied to the simulated HyperEVM head.
 * Feed ids (reserve / position `feed`, the keys of snapshot.currentPricesWad and of update.prices) are compared by
 * canonicalId (v3_split_swap_router.mjs), never by raw spelling: a 32-byte feed id is one feed under any case, with or
 * without 0x. A price table that spells one feed twice, or holds a key that is not an id, gives no plan.
 */
import { Interface, isAddress, isHexString, keccak256, MaxUint256, toQuantity, ZeroAddress } from "ethers";
import { MULTICALL3, ORACLE_PRICE_SCALE, WAD, positionHealth } from "../morpho_scanner.mjs";
import { checkCoreOracle, FELIX_IFACE } from "../felix_cdp_keeper.mjs";
import { revertDataOf } from "../hyperevm_common.mjs";
import { ceilDiv, optimizeFlashloan, positive, priorityBid, repriceBaseMarket } from "./v3_flashloan_optimizer.mjs";
import { canonicalId } from "./v3_split_swap_router.mjs";

export const LIVE_ORDER_CAPABLE = false;
export const DEFAULT_ORACLE_PUSH_ARMED = "0";
const CHAIN_ID = 999n;
const UNIT_SCALE = 10n ** 36n;
const STEP = "(address target,address tokenIn,address tokenOut,uint8 mode,uint256 amountIn,uint256 patchOffset,bytes callData)[]";
const EXEC = new Interface([
  `function executeFlashSteps(uint8,address,address,uint256,${STEP},address,uint256)`,
  `function executeBatchSteps(${STEP},address,uint256)`,
  "error InsufficientProfit(uint256 actualProfit,uint256 minProfit)",
]);
const HYPERLEND = new Interface(["function liquidationCall(address collateralAsset,address debtAsset,address user,uint256 debtToCover,bool receiveAToken)"]);
const MORPHO = new Interface(["function liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)"]);
const address = (s) => isAddress(s) && s !== ZeroAddress;
const calldata = (s) => typeof s === "string" && /^0x(?:[a-f\d]{2}){4,}$/i.test(s);
const time = (t) => Number.isSafeInteger(t) && t >= 0;
const same = (a, b) => a.toLowerCase() === b.toLowerCase();
const plainStep = (target, callData) => ({ target, callData, tokenIn: ZeroAddress, tokenOut: ZeroAddress, mode: 0, amountIn: 0n, patchOffset: 0n });

/** { feedId: entry } re-keyed by canonicalId; null when a key is not an id or one feed is spelled twice (ambiguous). */
function feedBook(byFeed) {
  if (!byFeed || typeof byFeed !== "object") return null;
  const book = new Map();
  for (const [feed, entry] of Object.entries(byFeed)) {
    const key = canonicalId(feed);
    if (!key || book.has(key)) return null;
    book.set(key, entry);
  }
  return book;
}

/** The entry of `feed` in a feedBook (every book here is keyed by canonicalId). */
const priceAt = (book, feed) => book.get(canonicalId(feed));

function reserveValue({ feed, amount, unit }, prices) {
  const price = priceAt(prices, feed);
  if (!positive(amount) || !positive(unit) || UNIT_SCALE % unit !== 0n || !positive(price)) throw new RangeError("invalid reserve");
  return amount * price * (UNIT_SCALE / unit);
}

function pendingMarket(snapshot, prices) {
  const { market, protocol, collateralReserve, debtReserve } = snapshot;
  const collateralPrice = priceAt(prices, collateralReserve.feed);
  const debtPrice = priceAt(prices, debtReserve.feed);
  reserveValue(collateralReserve, prices);
  reserveValue(debtReserve, prices);
  const num = collateralReserve.unit * debtPrice;
  const den = debtReserve.unit * collateralPrice;
  if (protocol === "morpho") {
    const oraclePrice = den * ORACLE_PRICE_SCALE / num;
    if (!positive(oraclePrice)) return null;
    const { hfWad } = positionHealth({ ...market, collateral: collateralReserve.amount }, market, oraclePrice, market.lltv);
    return { ...market, protocol, oraclePrice, hfWad, collateral: collateralReserve.amount };
  }
  const debtValue = snapshot.debtPositions.reduce((sum, reserve) => sum + reserveValue(reserve, prices), 0n);
  if (!positive(debtValue)) return null;
  if (protocol === "felix") {
    if (!positive(market.mcrWad) || market.mcrWad < WAD) return null;
    const hfWad = reserveValue(collateralReserve, prices) * WAD * WAD / (debtValue * market.mcrWad);
    return { ...market, protocol, hfWad, debt: debtReserve.amount };
  }
  if (protocol !== "hyperlend") return null;
  const adjusted = snapshot.collateralPositions.reduce((sum, reserve) => {
    const threshold = reserve.liquidationThresholdWad;
    if (typeof threshold !== "bigint" || threshold < 0n || threshold > WAD) throw new RangeError("invalid liquidation threshold");
    return sum + reserveValue(reserve, prices) * threshold;
  }, 0n);
  // V3.2 close-factor and dust limits are evaluated at the PUSHED prices: Aave reads its oracle after the update step.
  const before = feedBook(snapshot.currentPricesWad);
  if (!before) return null;
  const debtValueBefore = snapshot.debtPositions.reduce((sum, reserve) => sum + reserveValue(reserve, before), 0n);
  const repriced = repriceBaseMarket(market, {
    collateral: [collateralPrice, priceAt(before, collateralReserve.feed)], debt: [debtPrice, priceAt(before, debtReserve.feed)],
    totalDebt: [debtValue, debtValueBefore],
  });
  return {
    ...repriced, protocol, hfWad: adjusted / debtValue, debt: debtReserve.amount, collateral: collateralReserve.amount,
    collateralPerDebtNumerator: num, collateralPerDebtDenominator: den,
  };
}

function mergePrices(snapshot, update, nowMs, maxAgeMs) {
  if (!time(nowMs) || !["pyth", "redstone"].includes(update?.source) || !calldata(update.calldata) ||
      (update.valueWei ?? 0n) !== 0n) return null;
  const used = new Set([...snapshot.collateralPositions, ...snapshot.debtPositions].map(({ feed }) => canonicalId(feed)));
  const prices = feedBook(snapshot.currentPricesWad);
  const updates = feedBook(update.prices);
  if (!prices || !updates || ![...updates.keys()].some((feed) => used.has(feed))) return null;
  for (const [feed, { priceWad, publishedAtMs }] of updates) {
    if (!positive(priceWad) || !time(publishedAtMs) || publishedAtMs > nowMs || nowMs - publishedAtMs > maxAgeMs) return null;
    prices.set(feed, priceWad);
  }
  return prices;
}

async function validateFelixPrice(call, snapshot, update, price) {
  const { branch, priceFeed, coreOracleBandBp } = snapshot;
  if (!address(priceFeed) || typeof coreOracleBandBp !== "bigint" || coreOracleBandBp < 0n || coreOracleBandBp > 2_500n) return false;
  const { multicall3, priceFeed: feed } = FELIX_IFACE;
  const calls = [[update.target, false, update.calldata], [priceFeed, false, feed.encodeFunctionData("fetchPrice")]];
  const data = await call(MULTICALL3, multicall3.encodeFunctionData("aggregate3", [calls]));
  const [[updateResult, priceResult]] = multicall3.decodeFunctionResult("aggregate3", data);
  if (!updateResult.success || !priceResult.success) return false;
  const [fetched, failed] = feed.decodeFunctionResult("fetchPrice", priceResult.returnData);
  if (failed || fetched !== price) return false;
  const coreBranch = typeof branch === "string" && branch.toUpperCase() === "FEUBTC" ? "UBTC" : branch;
  return checkCoreOracle({ call: (_method, [tx]) => call(tx.to, tx.data) }, coreBranch, fetched, coreOracleBandBp);
}

function liquidationStep(snapshot, market, quote) {
  const { protocol, liquidationTarget, debtToken, collateralToken, borrower } = snapshot;
  const { optimalDebtToCover, debtToRequest = optimalDebtToCover, repaidShares, seizedAssets } = quote;
  let callData;
  if (protocol === "hyperlend") {
    callData = HYPERLEND.encodeFunctionData("liquidationCall", [collateralToken, debtToken, borrower, debtToRequest, false]);
  } else if (protocol === "morpho") {
    const params = [debtToken, collateralToken, market.oracle, market.irm, market.lltv];
    const bySeized = quote.mode === "seized";
    callData = MORPHO.encodeFunctionData("liquidate", [params, borrower, bySeized ? seizedAssets : 0n, bySeized ? 0n : repaidShares, "0x"]);
  } else {
    callData = FELIX_IFACE.troveManager.encodeFunctionData("batchLiquidateTroves", [[snapshot.troveId]]);
  }
  const step = { ...plainStep(liquidationTarget, callData), tokenOut: collateralToken };
  if (protocol === "felix") return step;
  // Approve the buffered flash principal: a Morpho repay-by-shares (or an Aave full close) one block later pulls the
  // repaid assets plus the interest accrued since the simulated head. The executor resets the approval to 0.
  return { ...step, tokenIn: debtToken, amountIn: flashPrincipal(quote) };
}

/** The flash principal and approval: repaid assets plus the accrued-interest buffer (the excess is repaid unused). */
export function flashPrincipal(quote) {
  const buffered = quote.flashAmount ?? 0n;
  return buffered > quote.optimalDebtToCover ? buffered : quote.optimalDebtToCover;
}

/** repayBufferBps / repayBufferMinWei and the snapshot's optional morphoAccrual { borrowRatePerSecWad, elapsedSec }. */
export function repayBufferConfig({ repayBufferBps, repayBufferMinWei, morphoAccrual } = {}) {
  return {
    ...(repayBufferBps === undefined ? {} : { bps: repayBufferBps }),
    ...(repayBufferMinWei === undefined ? {} : { minWei: repayBufferMinWei }),
    ...(morphoAccrual && typeof morphoAccrual === "object"
      ? { borrowRatePerSecWad: morphoAccrual.borrowRatePerSecWad, elapsedSec: morphoAccrual.elapsedSec } : {}),
  };
}

/**
 * readSnapshot({ blockHash, call }) reads current on-chain HF (ICR / MCR for Felix), reserves, AMM state, eligible
 * lenders for debtToken, and profitUnitWei native wei per profitUnit debt-token units.
 * readSignedUpdate({ blockHash, snapshot }) decodes fresh signed Hermes/RedStone prices from the
 * same payload it supplies as adapter calldata. oracleTarget is the configured on-chain verifier.
 * buildUnwind({ snapshot, market, quote }) supplies the direct V3 swap steps for that pool.
 * The executor verifies signatures through the oracle adapter and authenticates its flash callbacks.
 * Use zero-value adapters with V3. The executor must preserve its starting native balance.
 */
export async function buildOraclePushPlan({
  rpc, executor, executorCodeHash, operator, oracleTarget, maxOracleAgeMs, gasLimit, minProfitWei, minNetProfitWei,
  readSnapshot, readSignedUpdate, buildUnwind, now = Date.now, env = process.env, repayBufferBps, repayBufferMinWei,
}) {
  if (![executor, operator, oracleTarget].every(address) || !isHexString(executorCodeHash, 32) ||
      !positive(gasLimit) || !positive(minProfitWei) || !positive(minNetProfitWei) || !time(maxOracleAgeMs) || maxOracleAgeMs === 0) return null;
  try {
    if (BigInt(await rpc.call("eth_chainId", [])) !== CHAIN_ID) return null;
    // HyperEVM public RPC only supports latest state for eth_call. Reject all results if the head moved.
    const head = () => rpc.call("eth_getBlockByNumber", ["latest", false]);
    const { hash: blockHash, baseFeePerGas } = await head();
    if (!isHexString(blockHash, 32) || typeof baseFeePerGas !== "string" || !/^0x[\da-f]+$/i.test(baseFeePerGas)) return null;
    const baseFeeWei = BigInt(baseFeePerGas);
    const call = (to, data) => rpc.call("eth_call", [{ to, data }, "latest"]);
    if (!same(keccak256(await rpc.call("eth_getCode", [executor, "latest"])), executorCodeHash)) return null;
    const snapshot = await readSnapshot({ blockHash, call });
    if (!positive(snapshot?.currentHfWad) || snapshot.currentHfWad < WAD ||
        ![snapshot.debtToken, snapshot.collateralToken, snapshot.liquidationTarget].every(address) ||
        same(snapshot.debtToken, snapshot.collateralToken) || ![snapshot.profitUnit, snapshot.profitUnitWei].every(positive)) return null;
    const update = await readSignedUpdate({ blockHash, snapshot });
    if (!address(update?.target) || !same(update.target, oracleTarget)) return null;
    const prices = mergePrices(snapshot, update, now(), maxOracleAgeMs);
    const market = prices && pendingMarket(snapshot, prices);
    if (!market || market.hfWad >= WAD) return null;
    if (market.protocol === "felix" && !await validateFelixPrice(call, snapshot, update, priceAt(prices, snapshot.collateralReserve.feed))) return null;
    const { profitUnit, profitUnitWei } = snapshot;
    const baseCostWei = gasLimit * baseFeeWei;
    const quote = optimizeFlashloan({
      market, amm: snapshot.amm, providers: snapshot.providers, minDebt: snapshot.minDebt,
      baseGasCost: ceilDiv(baseCostWei * profitUnit, profitUnitWei),
      repayBuffer: repayBufferConfig({ repayBufferBps, repayBufferMinWei, morphoAccrual: snapshot.morphoAccrual }),
    });
    if (!quote) return null;
    const liquidation = liquidationStep(snapshot, market, quote);
    const unwind = await buildUnwind({ snapshot, market, quote });
    if (!Array.isArray(unwind) || !unwind.length) return null;
    const steps = [plainStep(oracleTarget, update.calldata), liquidation, ...unwind];
    const encode = (floor) => quote.flashloanSource
      ? EXEC.encodeFunctionData("executeFlashSteps", [quote.flashKind, quote.provider, snapshot.debtToken, flashPrincipal(quote), steps, snapshot.debtToken, floor])
      : EXEC.encodeFunctionData("executeBatchSteps", [steps, snapshot.debtToken, floor]);
    const simulate = (data, maxFeePerGas, maxPriorityFeePerGas) => rpc.call("eth_call", [{
      to: executor, from: operator, data, gas: toQuantity(gasLimit),
      maxFeePerGas: toQuantity(maxFeePerGas), maxPriorityFeePerGas: toQuantity(maxPriorityFeePerGas),
    }, "latest"]);
    let actualProfit;
    try {
      await simulate(encode(MaxUint256), baseFeeWei, 0n);
      return null;
    } catch (error) {
      const revert = revertDataOf(error);
      if (!isHexString(revert, 68)) return null;
      const parsed = EXEC.parseError(revert);
      if (parsed?.name !== "InsufficientProfit" || parsed.args[1] !== MaxUint256) return null;
      [actualProfit] = parsed.args;
    }
    const grossWei = actualProfit * profitUnitWei / profitUnit;
    const fees = priorityBid({ profitBeforeTipWei: grossWei - baseCostWei, gasLimit, baseFeeWei, nativeUsdWad: snapshot.nativeUsdWad, minNetProfitWei, env });
    if (!fees) return null;
    const gasCostWei = gasLimit * fees.maxFeePerGasWei;
    const expectedNetProfitWei = grossWei - gasCostWei;
    const keepWei = gasCostWei + minNetProfitWei + 1n;
    const minProfitRaw = ceilDiv((keepWei > minProfitWei ? keepWei : minProfitWei) * profitUnit, profitUnitWei);
    if (expectedNetProfitWei <= minNetProfitWei || minProfitRaw > actualProfit) return null;
    const executorCalldata = encode(minProfitRaw);
    if (await simulate(executorCalldata, fees.maxFeePerGasWei, fees.priorityBidWei) !== "0x") return null;
    if (!same((await head()).hash, blockHash) || !mergePrices(snapshot, update, now(), maxOracleAgeMs)) return null;
    const expiresAtMs = Object.values(update.prices).reduce((expiry, point) => Math.min(expiry, point.publishedAtMs + maxOracleAgeMs), Number.MAX_SAFE_INTEGER);
    return {
      armed: LIVE_ORDER_CAPABLE && (env.APEX_V3_ORACLE_PUSH_ARMED ?? DEFAULT_ORACLE_PUSH_ARMED) === "1",
      chainId: CHAIN_ID, blockHash, expiresAtMs, executor, operator, executorCalldata,
      oracleCalldata: update.calldata, liquidationCalldata: liquidation.callData,
      optimalDebtToCover: quote.optimalDebtToCover, flashAmount: quote.flashloanSource ? flashPrincipal(quote) : 0n,
      repayBuffer: quote.repayBuffer ?? 0n, expectedNetProfitWei, minProfitWei: minProfitRaw * profitUnitWei / profitUnit,
      minProfitRaw, gasLimit, ...fees, flashloanSource: quote.flashloanSource,
    };
  } catch {
    return null;
  }
}
