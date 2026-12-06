/**
 * Morpho Blue opt-in `PreLiquidation` + `AdaptiveCurveIRM` exact-block breach predictor (Wave 17-G, Lane A, DRY-RUN ONLY).
 *
 * Math spec (mirrors apex/firepit_preliq_evc_engine.py `predict_adaptive_irm_breach_blocks` /
 * `evaluate_morpho_preliq_and_irm_cliff`, in BigInt fixed point: WAD 1e18 for ratios, RAY 1e27 inside exp/ln):
 *
 *   utilization u, target 90 %, steepness 4, speed 50 / yr, rateAtTarget clamped to [0.1 %, 200 %] APR
 *   err   = (u - 0.9) / 0.1                 if u > 0.9        |  (u - 0.9) / 0.9   if u < 0.9
 *   curve = 1 + (4 - 1) * err               if u > 0.9        |  1 + (1 - 1/4) * err
 *   r(t)  = curve * rateAtTarget * exp(k t) with k = speed * err   (clamped at the min / max rateAtTarget)
 *   debt  D(t) = D(0) * exp( I(t) ),  I(t) = integral of r   =>   LTV(t) = LTV(0) * exp(I(t))
 *   breach of target LTV  <=>  I(T) = ln(target / LTV(0))   -> closed-form inversion -> T seconds -> block B*.
 *
 * Reference state is the market's `lastUpdate`: Morpho accrues lazily, and every interaction (including a
 * preLiquidate call) accrues first, so B* is the first block whose timestamp is >= lastUpdate + T*.
 * Assumptions, stated plainly: constant utilization, constant oracle price (interest-only breach) and constant
 * block time. Under them the prediction is exact to the block; an oracle move changes the answer and the next
 * poll corrects it.
 *
 * PreLiquidation ramp (preLltv < LTV < LLTV, i.e. HF > 1 so standard liquidators cannot touch the account):
 *   q = (LTV - preLltv) / (LLTV - preLltv);  preLCF = lcf1 + q (lcf2 - lcf1);  preLIF = lif1 + q (lif2 - lif1)
 *   repay = debt * preLCF;  seized = repay * preLIF  (capped at collateral);  profit = seized - repay - costs.
 * The ramp makes profit monotone in LTV, so the block where it first clears the hurdle is found by bisection.
 *
 * Nothing here signs or sends a transaction.
 */
import {
  BPS, WAD, RAY, SafetyError, reqAddress, reqBig, reqBool, reqBps, reqBytes32, reqId, reqInt, reqPos, mulDivCeil, ceilDiv,
  freshnessSkip, getHead, getGasPriceWei, callMany, defineFn, eventTopic, parseDecimalToScaled, readJsonFile,
  splitList, parseFlag01, rawToUsdMicro, toQuantity, mapLimit, quantityToBig,
} from "./rpc_and_safety.mjs";
import path from "node:path";
import { borrowersForMarket, isRangeLimitError, reorgLookbackBlocksFor, runBorrowerIndexer, DEFAULT_MAX_BORROWERS_PER_MARKET, DEFAULT_MAX_CHUNKS_PER_MARKET } from "./morpho_borrower_indexer.mjs";
import {
  loanRawToWei, morphoBlueLiquidationIncentiveFactorWad, normalizeFlashSources, planFlashloanLiquidationGlobal, profitSharePriorityFee,
} from "./flashloan_optimal_sizer.mjs";

export const VERTICAL = "morpho_preliq_irm";
export const ACTION_EXECUTE = "EXECUTE";
export const ACTION_SKIP = "SKIP";
export const ACTION_WATCH = "WATCH";
/** Past the hard LLTV the PreLiquidation contract no longer applies: route to a standard Morpho Blue liquidation. */
export const ACTION_STANDARD_LIQUIDATION = "ROUTE_STANDARD_LIQUIDATION";
export const ROUTE_STANDARD_MORPHO_LIQUIDATE = "MORPHO_BLUE_STANDARD_LIQUIDATE";
export const ZONE_SAFE = "SAFE_BELOW_PRE_LLTV";
export const ZONE_PRELIQ = "PRELIQ_EXCLUSIVE_WINDOW";
export const ZONE_HARD = "HARD_LLTV_STANDARD_LIQ_ZONE";
export const SECONDS_PER_YEAR = 31_536_000n;
export const ORACLE_PRICE_SCALE = 10n ** 36n;
const WAD_TO_RAY = 10n ** 9n;
const LN2_RAY = 693147180559945309417232121n; // ln 2 to 27 decimals

export const IRM = Object.freeze({
  targetUtilizationWad: 9n * 10n ** 17n,
  curveSteepnessWad: 4n * WAD,
  adjustmentSpeedPerYear: 50n,
  minRateAtTargetAprWad: 10n ** 15n, // 0.1 % APR
  maxRateAtTargetAprWad: 2n * WAD, //   200 % APR
});

export const MORPHO_DEFAULTS = Object.freeze({
  minNetProfitUsdMicro: 5_000_000n,
  maxTelemetryAgeMs: 15_000,
  alertHorizonBlocks: 7_200,
  irm: IRM,
});

// ABI surface (verify against the deployed contracts on the first dry-run before trusting a live read).
export const ABI = Object.freeze({
  market: defineFn("market(bytes32)", ["bytes32"], ["uint128", "uint128", "uint128", "uint128", "uint128", "uint128"]),
  position: defineFn("position(bytes32,address)", ["bytes32", "address"], ["uint256", "uint128", "uint128"]),
  idToMarketParams: defineFn("idToMarketParams(bytes32)", ["bytes32"], ["address", "address", "address", "address", "uint256"]),
  isAuthorized: defineFn("isAuthorized(address,address)", ["address", "address"], ["bool"]),
  rateAtTarget: defineFn("rateAtTarget(bytes32)", ["bytes32"], ["int256"]),
  oraclePrice: defineFn("price()", [], ["uint256"]),
  decimals: defineFn("decimals()", [], ["uint8"]),
  preLiquidationParams: defineFn("preLiquidationParams()", [], ["uint256", "uint256", "uint256", "uint256", "uint256", "address"]),
  preLiquidate: defineFn("preLiquidate(address,uint256,uint256,bytes)", ["address", "uint256", "uint256", "bytes"], []),
});
export const BORROW_EVENT_SIG = "Borrow(bytes32,address,address,address,uint256,uint256)";
const BORROW_TOPIC0 = eventTopic(BORROW_EVENT_SIG); // hashed once, not per market per cycle

// ---------------------------------------------------------------------------------------------------------------
// RAY fixed-point exp / ln (pure BigInt)
// ---------------------------------------------------------------------------------------------------------------
const mulRay = (a, b) => (a * b) / RAY;
const divRay = (a, b) => {
  if (b === 0n) throw new SafetyError("MATH_DIV_ZERO", "RAY division by zero");
  return (a * RAY) / b;
};
const bitLength = (x) => x.toString(2).length;

/** e^x for signed RAY x. Range-reduces by ln 2, 40-term Taylor on |r| < ln 2. Throws past e^100 (garbage input). */
export function expRay(x) {
  if (typeof x !== "bigint") throw new SafetyError("INVALID_INPUT", "expRay needs a BigInt");
  if (x > 100n * RAY || x < -100n * RAY) throw new SafetyError("MATH_RANGE", "exp argument beyond +-100");
  const k = x / LN2_RAY; // truncates toward zero
  const r = x - k * LN2_RAY;
  let term = RAY;
  let sum = RAY;
  for (let n = 1n; n <= 40n; n++) {
    term = (term * r) / (n * RAY);
    sum += term;
    if (term === 0n) break;
  }
  return k >= 0n ? sum << k : sum >> -k;
}

/** ln(x) for positive RAY x (signed RAY result): x = m 2^k, ln m = 2 atanh((m-1)/(m+1)). */
export function lnRay(x) {
  if (typeof x !== "bigint" || x <= 0n) throw new SafetyError("MATH_RANGE", "lnRay needs a positive BigInt");
  let k = bitLength(x) - bitLength(RAY);
  let m = k >= 0 ? x >> BigInt(k) : x << BigInt(-k);
  while (m < RAY) {
    m <<= 1n;
    k--;
  }
  while (m >= 2n * RAY) {
    m >>= 1n;
    k++;
  }
  const z = ((m - RAY) * RAY) / (m + RAY);
  const z2 = mulRay(z, z);
  let term = z;
  let sum = 0n;
  for (let n = 1n; n < 200n && term !== 0n; n += 2n) {
    sum += term / n;
    term = mulRay(term, z2);
  }
  return BigInt(k) * LN2_RAY + 2n * sum;
}

// ---------------------------------------------------------------------------------------------------------------
// AdaptiveCurveIRM integral and exact inversion
// ---------------------------------------------------------------------------------------------------------------
export function irmErrAndCurve(utilWad, irm = IRM) {
  const u = utilWad;
  const t = irm.targetUtilizationWad;
  if (u > t) {
    const err = ((u - t) * RAY) / (WAD - t);
    return { errRay: err, curveRay: RAY + (((irm.curveSteepnessWad - WAD) * WAD_TO_RAY) * err) / RAY };
  }
  if (u < t) {
    const err = ((u - t) * RAY) / t; // negative
    const invSteep = (RAY * WAD) / irm.curveSteepnessWad;
    return { errRay: err, curveRay: RAY + ((RAY - invSteep) * err) / RAY };
  }
  return { errRay: 0n, curveRay: RAY };
}

function irmModel({ utilizationWad, rateAtTargetAprWad, irm = IRM }) {
  const { errRay, curveRay } = irmErrAndCurve(utilizationWad, irm);
  const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
  const rT0 = clamp(rateAtTargetAprWad * WAD_TO_RAY, irm.minRateAtTargetAprWad * WAD_TO_RAY, irm.maxRateAtTargetAprWad * WAD_TO_RAY);
  return {
    errRay,
    curve: curveRay,
    rT0,
    r0: mulRay(curveRay, rT0),
    kAdj: irm.adjustmentSpeedPerYear * errRay,
    minR: irm.minRateAtTargetAprWad * WAD_TO_RAY,
    maxR: irm.maxRateAtTargetAprWad * WAD_TO_RAY,
  };
}

/** I(t) = integral_0^t r(s) ds for t in years (RAY), piecewise exponential with saturation at min / max rateAtTarget. */
export function irmIntegralRay(model, tYears) {
  const { curve, rT0, r0, kAdj, minR, maxR } = model;
  if (tYears <= 0n) return 0n;
  if (kAdj === 0n) return mulRay(r0, tYears);
  const expo = (t) => mulRay(divRay(r0, kAdj), expRay(mulRay(kAdj, t)) - RAY);
  if (kAdj > 0n) {
    if (rT0 >= maxR) return mulRay(mulRay(curve, maxR), tYears);
    const tSat = divRay(lnRay(divRay(maxR, rT0)), kAdj);
    if (tYears <= tSat) return expo(tYears);
    const iSat = mulRay(divRay(curve, kAdj), maxR - rT0);
    return iSat + mulRay(mulRay(curve, maxR), tYears - tSat);
  }
  if (rT0 <= minR) return mulRay(mulRay(curve, minR), tYears);
  const tFloor = divRay(lnRay(divRay(minR, rT0)), kAdj);
  if (tYears <= tFloor) return expo(tYears);
  const iFloor = mulRay(divRay(curve, kAdj), minR - rT0);
  return iFloor + mulRay(mulRay(curve, minR), tYears - tFloor);
}

const secondsToYearsRay = (s) => (s * RAY) / SECONDS_PER_YEAR;
const yearsRayToSecondsCeil = (y) => ceilDiv(y * SECONDS_PER_YEAR, RAY);

/**
 * Seconds (ceil) until LTV grows from currentLtvWad to targetLtvWad under the AdaptiveCurveIRM, versus a naive
 * constant-APR model. rateAtTargetAprWad is the stored per-second rateAtTarget scaled by seconds per year.
 */
export function predictAdaptiveIrmBreachSeconds({ currentLtvWad, targetLtvWad, utilizationWad, rateAtTargetAprWad, irm = IRM }) {
  reqPos("currentLtvWad", currentLtvWad);
  reqPos("targetLtvWad", targetLtvWad);
  reqBig("utilizationWad", utilizationWad, { max: WAD });
  reqPos("rateAtTargetAprWad", rateAtTargetAprWad);
  const model = irmModel({ utilizationWad, rateAtTargetAprWad, irm });
  const base = { instantBorrowAprWad: model.r0 / WAD_TO_RAY, curveMultiplierRay: model.curve, irmAccelerating: utilizationWad > irm.targetUtilizationWad };
  if (currentLtvWad >= targetLtvWad) return { ...base, seconds: 0n, staticSeconds: 0n, pullForwardSeconds: 0n };

  const need = lnRay(divRay(targetLtvWad * WAD_TO_RAY, currentLtvWad * WAD_TO_RAY)); // ln(target / current)
  const tStatic = divRay(need, model.r0);
  const { kAdj, rT0, r0, curve, minR, maxR } = model;
  let tExact;
  if (kAdj === 0n) tExact = tStatic;
  else if (kAdj > 0n) {
    if (rT0 >= maxR) tExact = divRay(need, mulRay(curve, maxR));
    else {
      const iSat = mulRay(divRay(curve, kAdj), maxR - rT0);
      if (need <= iSat) tExact = divRay(lnRay(RAY + divRay(mulRay(need, kAdj), r0)), kAdj);
      else tExact = divRay(lnRay(divRay(maxR, rT0)), kAdj) + divRay(need - iSat, mulRay(curve, maxR));
    }
  } else if (rT0 <= minR) tExact = divRay(need, mulRay(curve, minR));
  else {
    const iFloor = mulRay(divRay(curve, kAdj), minR - rT0);
    if (need <= iFloor) tExact = divRay(lnRay(RAY + divRay(mulRay(need, kAdj), r0)), kAdj);
    else tExact = divRay(lnRay(divRay(minR, rT0)), kAdj) + divRay(need - iFloor, mulRay(curve, minR));
  }
  const seconds = yearsRayToSecondsCeil(tExact);
  const staticSeconds = yearsRayToSecondsCeil(tStatic);
  return { ...base, seconds, staticSeconds, pullForwardSeconds: staticSeconds - seconds };
}

/** LTV after `seconds` of accrual: LTV * exp(I(seconds)). */
export function accrueLtvWad({ ltvWad, seconds, utilizationWad, rateAtTargetAprWad, irm = IRM }) {
  if (seconds <= 0n) return ltvWad;
  const model = irmModel({ utilizationWad, rateAtTargetAprWad, irm });
  const grown = (ltvWad * WAD_TO_RAY * expRay(irmIntegralRay(model, secondsToYearsRay(seconds)))) / RAY;
  return grown / WAD_TO_RAY;
}

/** First block whose timestamp is >= absoluteTsS, never earlier than the head (constant block time). */
export function blockAtOrAfter({ absoluteTsS, headTimestampS, headBlock, blockTimeMs }) {
  if (absoluteTsS <= headTimestampS) return headBlock;
  return headBlock + ceilDiv((absoluteTsS - headTimestampS) * 1000n, blockTimeMs);
}

// ---------------------------------------------------------------------------------------------------------------
// PreLiquidation economics
// ---------------------------------------------------------------------------------------------------------------
export function normalizeMorphoPosition(p) {
  if (!p || typeof p !== "object") throw new SafetyError("INVALID_INPUT", "position must be an object");
  const lltvWad = reqBig("lltvWad", p.lltvWad, { min: 1n, max: WAD - 1n });
  const preLltvWad = reqBig("preLltvWad", p.preLltvWad, { min: 1n, max: WAD - 1n });
  if (preLltvWad >= lltvWad) throw new SafetyError("INVALID_INPUT", "preLltv must be strictly below lltv");
  const lcf1 = reqBig("preLcf1Wad", p.preLcf1Wad, { min: 1n, max: WAD });
  const lcf2 = reqBig("preLcf2Wad", p.preLcf2Wad, { min: 1n, max: WAD });
  if (lcf1 > lcf2) throw new SafetyError("INVALID_INPUT", "preLCF1 must be <= preLCF2");
  const lif1 = reqBig("preLif1Wad", p.preLif1Wad, { min: WAD });
  const lif2 = reqBig("preLif2Wad", p.preLif2Wad, { min: WAD });
  if (lif1 > lif2 || lif2 * preLltvWad > WAD * WAD) throw new SafetyError("INVALID_INPUT", "need 1 <= preLIF1 <= preLIF2 <= 1/preLltv");
  const lastUpdateS = reqBig("lastUpdateS", p.lastUpdateS, { min: 1n });
  const headTimestampS = reqBig("headTimestampS", p.headTimestampS, { min: 1n });
  if (lastUpdateS > headTimestampS) throw new SafetyError("INVALID_INPUT", "lastUpdate is after the head block");
  const dexSwapFeeBps = reqBps("dexSwapFeeBps", p.dexSwapFeeBps);
  const dexSlippageBps = reqBps("dexSlippageBps", p.dexSlippageBps);
  const flashLoanFeeBps = reqBps("flashLoanFeeBps", p.flashLoanFeeBps ?? 0n);
  if (dexSwapFeeBps + dexSlippageBps + flashLoanFeeBps >= BPS) throw new SafetyError("INVALID_INPUT", "swap + slippage + flash bps must be < 10000");
  return {
    opportunityId: reqId("opportunityId", p.opportunityId),
    chain: reqId("chain", String(p.chain).toLowerCase()),
    marketId: reqBytes32("marketId", p.marketId),
    borrower: reqAddress("borrower", p.borrower),
    preLiquidation: reqAddress("preLiquidation", p.preLiquidation),
    collateralQuotedAssets: reqPos("collateralQuotedAssets", p.collateralQuotedAssets),
    borrowedAssets: reqPos("borrowedAssets", p.borrowedAssets),
    loanDecimals: reqInt("loanDecimals", p.loanDecimals, { min: 0, max: 36 }),
    loanToken: p.loanToken == null ? null : reqAddress("loanToken", p.loanToken),
    loanPriceUsdWad: reqPos("loanPriceUsdWad", p.loanPriceUsdWad),
    oraclePrice: reqBig("oraclePrice", p.oraclePrice ?? 0n),
    lltvWad,
    preLltvWad,
    preLcf1Wad: lcf1,
    preLcf2Wad: lcf2,
    preLif1Wad: lif1,
    preLif2Wad: lif2,
    utilizationWad: reqBig("utilizationWad", p.utilizationWad, { max: WAD }),
    rateAtTargetPerSecWad: reqPos("rateAtTargetPerSecWad", p.rateAtTargetPerSecWad),
    lastUpdateS,
    headTimestampS,
    headBlock: reqBig("headBlock", p.headBlock, { min: 1n }),
    blockTimeMs: reqPos("blockTimeMs", p.blockTimeMs, 3_600_000n),
    dexSwapFeeBps,
    dexSlippageBps,
    flashLoanFeeBps,
    gasCostUsdMicro: reqBig("gasCostUsdMicro", p.gasCostUsdMicro),
    optedIn: reqBool("optedIn", p.optedIn),
    timestampMs: reqInt("timestampMs", p.timestampMs, { min: 0, max: 253_402_300_799_999 }),
  };
}

export function normalizeMorphoCfg(c = MORPHO_DEFAULTS) {
  return {
    minNetProfitUsdMicro: reqPos("minNetProfitUsdMicro", c.minNetProfitUsdMicro ?? MORPHO_DEFAULTS.minNetProfitUsdMicro),
    maxTelemetryAgeMs: reqInt("maxTelemetryAgeMs", c.maxTelemetryAgeMs ?? MORPHO_DEFAULTS.maxTelemetryAgeMs, { min: 0 }),
    alertHorizonBlocks: reqInt("alertHorizonBlocks", c.alertHorizonBlocks ?? MORPHO_DEFAULTS.alertHorizonBlocks, { min: 1 }),
    irm: c.irm ?? IRM,
  };
}

/** Economics of one preLiquidate call at a given LTV. All amounts are loan-token raw units unless named Usd. */
export function preLiqEconomicsAtLtv(pos, ltvWad) {
  const span = pos.lltvWad - pos.preLltvWad;
  let ramp = ((ltvWad - pos.preLltvWad) * WAD) / span;
  if (ramp < 0n) ramp = 0n;
  if (ramp > WAD) ramp = WAD;
  const lcf = pos.preLcf1Wad + (ramp * (pos.preLcf2Wad - pos.preLcf1Wad)) / WAD;
  const lif = pos.preLif1Wad + (ramp * (pos.preLif2Wad - pos.preLif1Wad)) / WAD;
  const debt = (pos.collateralQuotedAssets * ltvWad) / WAD;
  const desiredRepay = (debt * lcf) / WAD;
  const desiredSeized = (desiredRepay * lif) / WAD;
  let seized;
  let repay;
  if (desiredSeized > pos.collateralQuotedAssets) {
    seized = pos.collateralQuotedAssets;
    repay = (seized * WAD) / lif;
  } else {
    repay = desiredRepay;
    seized = desiredSeized;
  }
  const seizedUsd = rawToUsdMicro(seized, pos.loanDecimals, pos.loanPriceUsdWad);
  const repayUsd = rawToUsdMicro(repay, pos.loanDecimals, pos.loanPriceUsdWad);
  const gross = seizedUsd - repayUsd;
  const dexCost = mulDivCeil(seizedUsd, pos.dexSwapFeeBps + pos.dexSlippageBps, BPS);
  const flashFee = mulDivCeil(repayUsd, pos.flashLoanFeeBps, BPS);
  const totalCost = dexCost + flashFee + pos.gasCostUsdMicro;
  return { rampWad: ramp, lcfWad: lcf, lifWad: lif, debtAssets: debt, repayAssets: repay, seizedLoanAssets: seized, repayUsdMicro: repayUsd, seizedUsdMicro: seizedUsd, grossProfitUsdMicro: gross, dexSwapCostUsdMicro: dexCost, flashLoanFeeUsdMicro: flashFee, gasCostUsdMicro: pos.gasCostUsdMicro, totalCostUsdMicro: totalCost, netProfitUsdMicro: gross - totalCost };
}

/** Smallest LTV in [preLltv, lltv) whose preLiquidate net profit clears the hurdle (bisection), or null. */
export function findProfitableLtv(pos, minNetUsdMicro) {
  let hi = pos.lltvWad - 1n;
  if (preLiqEconomicsAtLtv(pos, hi).netProfitUsdMicro < minNetUsdMicro) return null;
  let lo = pos.preLltvWad;
  if (preLiqEconomicsAtLtv(pos, lo).netProfitUsdMicro >= minNetUsdMicro) return lo;
  while (hi - lo > 1n) {
    const mid = (lo + hi) / 2n;
    if (preLiqEconomicsAtLtv(pos, mid).netProfitUsdMicro >= minNetUsdMicro) hi = mid;
    else lo = mid;
  }
  return hi;
}

/**
 * Evaluate one borrower: zone now, exact-block forecast of the PreLiquidation window, profit-open block and hard
 * LLTV block, and a READY / WATCH / SKIP decision. Fail-closed on stale or future telemetry and bad inputs.
 */
export function evaluatePreLiquidation(rawPos, rawCfg = MORPHO_DEFAULTS, nowMs = null) {
  const pos = normalizeMorphoPosition(rawPos);
  const cfg = normalizeMorphoCfg(rawCfg);
  const staleness = freshnessSkip(pos.timestampMs, nowMs, cfg.maxTelemetryAgeMs);
  const aprWad = pos.rateAtTargetPerSecWad * SECONDS_PER_YEAR;
  const irmArgs = { utilizationWad: pos.utilizationWad, rateAtTargetAprWad: aprWad, irm: cfg.irm };

  const ltvRefWad = mulDivCeil(pos.borrowedAssets, WAD, pos.collateralQuotedAssets);
  const elapsedS = pos.headTimestampS - pos.lastUpdateS;
  const ltvNowWad = accrueLtvWad({ ltvWad: ltvRefWad, seconds: elapsedS, ...irmArgs });
  const standardLiquidatable = ltvNowWad >= pos.lltvWad;
  const zone = ltvNowWad >= pos.lltvWad ? ZONE_HARD : ltvNowWad > pos.preLltvWad ? ZONE_PRELIQ : ZONE_SAFE;
  const hfWad = (pos.collateralQuotedAssets * pos.lltvWad) / ((pos.collateralQuotedAssets * ltvNowWad) / WAD || 1n);

  const forecast = (targetWad) => {
    const p = predictAdaptiveIrmBreachSeconds({ currentLtvWad: ltvRefWad, targetLtvWad: targetWad, ...irmArgs });
    const absoluteTsS = pos.lastUpdateS + p.seconds;
    const block = blockAtOrAfter({ absoluteTsS, headTimestampS: pos.headTimestampS, headBlock: pos.headBlock, blockTimeMs: pos.blockTimeMs });
    return { ...p, absoluteTsS, block, blocksFromHead: block - pos.headBlock };
  };
  const preBreach = forecast(pos.preLltvWad);
  const hardBreach = forecast(pos.lltvWad);
  const profitLtvWad = findProfitableLtv(pos, cfg.minNetProfitUsdMicro);
  const profitOpen = profitLtvWad === null ? null : forecast(profitLtvWad);

  const econ = zone === ZONE_PRELIQ ? preLiqEconomicsAtLtv(pos, ltvNowWad) : null;
  let skipReason = staleness;
  if (skipReason === null) {
    if (zone === ZONE_HARD) skipReason = "HARD_LLTV_BREACHED_STANDARD_LIQ_ZONE";
    else if (!pos.optedIn) skipReason = "BORROWER_NOT_OPTED_IN_PRELIQ";
    else if (zone === ZONE_SAFE) skipReason = "BELOW_PRE_LLTV_NOT_YET_PRELIQUIDATABLE";
    else if (econ.netProfitUsdMicro <= 0n) skipReason = "PRELIQ_BONUS_BELOW_COSTS";
    else if (econ.netProfitUsdMicro < cfg.minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  }
  const executable = skipReason === null;
  const firesBeforeStandard = executable && hfWad > WAD && !standardLiquidatable;

  let action = executable ? ACTION_EXECUTE : ACTION_SKIP;
  let level = executable ? "READY" : null;
  // Wave 58: a position past the full liquidation threshold is never silently dropped; it is tagged for the
  // standard Morpho Blue `liquidate` path (preLiquidate is not callable there).
  const standardLiquidationCandidate = staleness === null && zone === ZONE_HARD;
  if (standardLiquidationCandidate) {
    action = ACTION_STANDARD_LIQUIDATION;
    level = "STANDARD_LIQ";
  }
  // WATCH: a profitable PreLiquidation window will open inside the alert horizon (and it is not open yet).
  if (!executable && staleness === null && pos.optedIn && zone !== ZONE_HARD && profitOpen !== null) {
    if (profitOpen.blocksFromHead > 0n && profitOpen.blocksFromHead <= BigInt(cfg.alertHorizonBlocks)) {
      action = ACTION_WATCH;
      level = "WATCH";
    }
  }

  let seizedCollateralRaw = null;
  if (econ && pos.oraclePrice > 0n) seizedCollateralRaw = (econ.seizedLoanAssets * ORACLE_PRICE_SCALE) / pos.oraclePrice;

  return {
    vertical: VERTICAL,
    opportunityId: pos.opportunityId,
    chain: pos.chain,
    marketId: pos.marketId,
    borrower: pos.borrower,
    preLiquidation: pos.preLiquidation,
    loanToken: pos.loanToken,
    loanDecimals: pos.loanDecimals,
    zone,
    action,
    level,
    executable,
    skipReason,
    zeroCollateralRequired: true,
    onPreLiquidateZeroFlash: pos.flashLoanFeeBps === 0n,
    optedIn: pos.optedIn,
    firesBeforeStandardHfBreach: firesBeforeStandard,
    standardLiquidatable,
    standardLiquidationCandidate,
    routeTo: standardLiquidationCandidate ? ROUTE_STANDARD_MORPHO_LIQUIDATE : null,
    ltvRefWad,
    ltvNowWad,
    healthFactorWad: hfWad,
    preLltvWad: pos.preLltvWad,
    lltvWad: pos.lltvWad,
    utilizationWad: pos.utilizationWad,
    irmAccelerating: preBreach.irmAccelerating,
    instantBorrowAprWad: preBreach.instantBorrowAprWad,
    forecast: {
      headBlock: pos.headBlock,
      preLltvBreachBlock: preBreach.block,
      preLltvBreachSeconds: preBreach.seconds,
      preLltvStaticAprSeconds: preBreach.staticSeconds,
      irmPullForwardSeconds: preBreach.pullForwardSeconds,
      profitOpenLtvWad: profitLtvWad,
      profitOpenBlock: profitOpen ? profitOpen.block : null,
      hardLltvBreachBlock: hardBreach.block,
      hardLltvBreachSeconds: hardBreach.seconds,
      blocksBeforeStandardLiq: hardBreach.block - pos.headBlock,
      exclusiveWindowBlocks: profitOpen ? hardBreach.block - profitOpen.block : null,
    },
    economics: econ,
    seizedCollateralRaw,
    executableNetProfitUsdMicro: executable ? econ.netProfitUsdMicro : 0n,
    telemetryTimestampMs: pos.timestampMs,
  };
}

/** Dry-run alert: ready-to-execute preLiquidate calldata when READY, forecast-only when WATCH. Never broadcast. */
export function planPreLiquidation(result, cfg = MORPHO_DEFAULTS) {
  const c = normalizeMorphoCfg(cfg);
  let calldata = null;
  if (result.executable && result.seizedCollateralRaw !== null && result.seizedCollateralRaw > 0n) {
    calldata = ABI.preLiquidate.data([result.borrower, result.seizedCollateralRaw, 0n, "0x"]);
  }
  return {
    kind: "MORPHO_PRELIQ_ALERT",
    level: result.level,
    dryRun: true,
    broadcast: false,
    wouldExecute: result.executable && calldata !== null,
    opportunityId: result.opportunityId,
    chain: result.chain,
    marketId: result.marketId,
    borrower: result.borrower,
    target: result.preLiquidation,
    // the market's loan token and its decimals as read on-chain: the live seam checks the owner's route against them
    loanToken: result.loanToken ?? null,
    loanDecimals: result.loanDecimals ?? null,
    zone: result.zone,
    routeTo: result.routeTo ?? null,
    standardLiquidationCandidate: result.standardLiquidationCandidate === true,
    firesBeforeStandardHfBreach: result.firesBeforeStandardHfBreach,
    minProfitUsdMicro: c.minNetProfitUsdMicro,
    expectedNetUsdMicro: result.executableNetProfitUsdMicro,
    forecast: result.forecast,
    calldata,
    abiSignature: ABI.preLiquidate.sig,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Operator-supplied targets + config + I/O collection
// ---------------------------------------------------------------------------------------------------------------
export function parseTargets(json) {
  const rows = json && Array.isArray(json.targets) ? json.targets : null;
  if (!rows || rows.length === 0 || rows.length > 2000) throw new SafetyError("INPUT_FILE_INVALID", "targets file needs a non-empty targets array (max 2000)");
  return rows.map((t, i) => ({
    marketId: reqBytes32(`targets[${i}].marketId`, t.marketId),
    borrower: reqAddress(`targets[${i}].borrower`, t.borrower),
    preLiquidation: reqAddress(`targets[${i}].preLiquidation`, t.preLiquidation),
    loanPriceUsdWad: reqPos(`targets[${i}].loanPriceUsd`, parseDecimalToScaled(`targets[${i}].loanPriceUsd`, t.loanPriceUsd, 18)),
    // W67-MAX optional exit route for the flash-loan sizer: collateral -> loan CPMM reserves (raw decimal strings).
    ...(t.exitCpmm == null ? {} : { exitCpmm: parseExitCpmm(`targets[${i}].exitCpmm`, t.exitCpmm) }),
  }));
}

const DEC_INT_RE = /^(0|[1-9][0-9]{0,77})$/;
function decBig(name, v) {
  // A JS number is refused outright: above 2^53 it has already lost precision before it reaches us.
  if (typeof v !== "bigint" && typeof v !== "string") throw new SafetyError("INVALID_INPUT", `${name} must be a decimal string or BigInt`);
  const s = typeof v === "bigint" ? v.toString() : v.trim();
  if (!DEC_INT_RE.test(s)) throw new SafetyError("INVALID_INPUT", `${name} must be a non-negative decimal integer`);
  return BigInt(s);
}
function parseExitCpmm(name, x) {
  if (!x || typeof x !== "object") throw new SafetyError("INVALID_INPUT", `${name} must be an object`);
  return {
    model: "cpmm",
    reserveIn: reqPos(`${name}.reserveIn`, decBig(`${name}.reserveIn`, x.reserveIn)),
    reserveOut: reqPos(`${name}.reserveOut`, decBig(`${name}.reserveOut`, x.reserveOut)),
    feeBps: reqBps(`${name}.feeBps`, decBig(`${name}.feeBps`, x.feeBps ?? "30")),
  };
}

/**
 * Borrow-log discovery bounds (over-caution fix: the default used to be 0 = off, which removed the only fragmented
 * pre-liquidation market found). One eth_getLogs per known market per cycle over a window of at most
 * MORPHO_DISCOVERY_MAX_BLOCKS (the cap discoverBorrowers has always enforced, and the common provider eth_getLogs range
 * limit). The default window is one day of blocks at MORPHO_BLOCK_TIME_MS, ceil(86_400_000 / blockTimeMs), clamped to
 * that cap: 7,200 blocks at Ethereum's 12 s (the same 1-day horizon as MORPHO_ALERT_HORIZON_BLOCKS), the full 10,000
 * on faster chains. Explicit MORPHO_DISCOVERY_BLOCKS=0 still turns discovery off. Discovery stays read-only.
 */
export const MORPHO_DISCOVERY_MAX_BLOCKS = 10_000;
export const MORPHO_DISCOVERY_DEFAULT_WINDOW_MS = 86_400_000;
export function defaultMorphoDiscoveryBlocks(blockTimeMs) {
  const bt = BigInt(blockTimeMs);
  if (bt <= 0n) throw new SafetyError("INVALID_INPUT", "blockTimeMs must be > 0");
  const n = (BigInt(MORPHO_DISCOVERY_DEFAULT_WINDOW_MS) + bt - 1n) / bt;
  return Number(n > BigInt(MORPHO_DISCOVERY_MAX_BLOCKS) ? BigInt(MORPHO_DISCOVERY_MAX_BLOCKS) : n < 1n ? 1n : n);
}

export function morphoConfigFromEnv(env = process.env) {
  const blockTimeMs = BigInt(reqInt("MORPHO_BLOCK_TIME_MS", Number(env.MORPHO_BLOCK_TIME_MS || 12_000), { min: 100, max: 3_600_000 }));
  const discoveryRaw = String(env.MORPHO_DISCOVERY_BLOCKS ?? "").trim();
  return {
    enabled: parseFlag01("MORPHO_ENABLED", env.MORPHO_ENABLED, true),
    rpcUrls: splitList(env.MORPHO_RPC_URLS || env.HIDDEN_EDGES_RPC_URLS),
    chainId: reqInt("MORPHO_CHAIN_ID", Number(env.MORPHO_CHAIN_ID || 1), { min: 1 }),
    chain: String(env.MORPHO_CHAIN_NAME || "ethereum").toLowerCase(),
    morpho: env.MORPHO_BLUE ? reqAddress("MORPHO_BLUE", env.MORPHO_BLUE) : null,
    targetsFile: env.MORPHO_TARGETS_FILE || null,
    blockTimeMs,
    gasUnits: BigInt(reqInt("MORPHO_GAS_UNITS", Number(env.MORPHO_GAS_UNITS || 600_000), { min: 21_000, max: 30_000_000 })),
    nativePriceUsdWad: env.MORPHO_NATIVE_PRICE_USD ? reqPos("MORPHO_NATIVE_PRICE_USD", parseDecimalToScaled("MORPHO_NATIVE_PRICE_USD", env.MORPHO_NATIVE_PRICE_USD, 18)) : null,
    dexSwapFeeBps: reqBps("MORPHO_DEX_SWAP_FEE_BPS", BigInt(env.MORPHO_DEX_SWAP_FEE_BPS || "5")),
    dexSlippageBps: reqBps("MORPHO_DEX_SLIPPAGE_BPS", BigInt(env.MORPHO_DEX_SLIPPAGE_BPS || "10")),
    flashLoanFeeBps: reqBps("MORPHO_FLASH_FEE_BPS", BigInt(env.MORPHO_FLASH_FEE_BPS || "0")),
    maxHeadLagS: reqInt("MORPHO_MAX_HEAD_LAG_S", Number(env.MORPHO_MAX_HEAD_LAG_S || 90), { min: 1 }),
    discoveryBlocks: discoveryRaw === ""
      ? defaultMorphoDiscoveryBlocks(blockTimeMs)
      : reqInt("MORPHO_DISCOVERY_BLOCKS", Number(discoveryRaw), { min: 0, max: MORPHO_DISCOVERY_MAX_BLOCKS }),
    optimizer: {
      minNetProfitUsdMicro: parseDecimalToScaled("MORPHO_MIN_NET_PROFIT_USD", env.MORPHO_MIN_NET_PROFIT_USD || "5", 6),
      maxTelemetryAgeMs: reqInt("MORPHO_MAX_TELEMETRY_AGE_MS", Number(env.MORPHO_MAX_TELEMETRY_AGE_MS || 15_000), { min: 1 }),
      // default: one day of blocks at MORPHO_BLOCK_TIME_MS (7,200 at 12 s, 43,200 at Base / OP's 2 s)
      alertHorizonBlocks: reqInt("MORPHO_ALERT_HORIZON_BLOCKS", Number(env.MORPHO_ALERT_HORIZON_BLOCKS || (86_400_000n + blockTimeMs - 1n) / blockTimeMs), { min: 1 }),
    },
    index: morphoIndexConfigFromEnv(env),
    sizing: morphoSizingConfigFromEnv(env),
    tiering: morphoTieringConfigFromEnv(env),
  };
}

// ---------------------------------------------------------------------------------------------------------------
// W67-MAX: durable borrower index, multi-lender flash sizing and preLltv tiering config (all optional)
// ---------------------------------------------------------------------------------------------------------------
const envStr = (v) => String(v ?? "").trim();
function envBig(name, v, def, { min = 0n, max = 10n ** 60n } = {}) {
  const s = envStr(v);
  if (s === "") return def;
  return reqBig(name, decBig(name, s), { min, max });
}

/**
 * Durable borrower index: off (null) unless HIDDEN_EDGES_MORPHO_INDEX_PATH is set. Start blocks come from
 * HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS ("0xid:block,...") or the HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK default;
 * a market with neither is not indexed. HIDDEN_EDGES_MORPHO_INDEX_PRUNE_EVERY=N prunes zero-share borrowers every
 * Nth cycle (0 = never).
 */
export function morphoIndexConfigFromEnv(env = process.env) {
  const file = envStr(env.HIDDEN_EDGES_MORPHO_INDEX_PATH);
  if (file === "") return null;
  const marketStartBlocks = new Map();
  for (const item of splitList(env.HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS)) {
    const k = item.lastIndexOf(":");
    if (k <= 0) throw new SafetyError("INVALID_INPUT", "HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS entries are 0xid:block");
    const id = reqBytes32("HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS id", item.slice(0, k).trim());
    marketStartBlocks.set(id, decBig("HIDDEN_EDGES_MORPHO_INDEX_MARKET_START_BLOCKS block", item.slice(k + 1)));
  }
  return {
    path: path.resolve(file),
    startBlock: envBig("HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK", env.HIDDEN_EDGES_MORPHO_INDEX_START_BLOCK, null),
    marketStartBlocks,
    pruneEveryCycles: reqInt("HIDDEN_EDGES_MORPHO_INDEX_PRUNE_EVERY", Number(envStr(env.HIDDEN_EDGES_MORPHO_INDEX_PRUNE_EVERY) || 0), { min: 0, max: 1_000_000 }),
    maxChunksPerMarket: reqInt("HIDDEN_EDGES_MORPHO_INDEX_MAX_CHUNKS", Number(envStr(env.HIDDEN_EDGES_MORPHO_INDEX_MAX_CHUNKS) || DEFAULT_MAX_CHUNKS_PER_MARKET), { min: 1, max: 100_000 }),
    maxBorrowersPerMarket: reqInt("HIDDEN_EDGES_MORPHO_INDEX_MAX_BORROWERS", Number(envStr(env.HIDDEN_EDGES_MORPHO_INDEX_MAX_BORROWERS) || DEFAULT_MAX_BORROWERS_PER_MARKET), { min: 1, max: 100_000 }),
  };
}

/** "MORPHO,BALANCER,UNIV4,AAVE_V3:5:1000000" -> [{ name, feeBps?, maxAssets? }] (aliases resolved by the sizer). */
export function parseFlashSources(raw) {
  const items = String(raw ?? "").split(",").map((s) => s.trim());
  if (items.some((s) => s === "")) throw new SafetyError("INVALID_INPUT", "flash source list has an empty item");
  const parsed = items.map((item, i) => {
    const parts = item.split(":").map((s) => s.trim());
    if (parts.length > 3) throw new SafetyError("INVALID_INPUT", `flash source ${i} is NAME[:feeBps[:maxAssets]]`);
    const [name, fee, cap] = parts;
    if (!/^[A-Za-z0-9_]{1,32}$/.test(name ?? "")) throw new SafetyError("INVALID_INPUT", `flash source ${i} needs a name`);
    return {
      name,
      ...(fee ? { feeBps: reqBps(`flash source ${name} feeBps`, decBig(`flash source ${name} feeBps`, fee)) } : {}),
      ...(cap ? { maxAssets: reqPos(`flash source ${name} maxAssets`, decBig(`flash source ${name} maxAssets`, cap)) } : {}),
    };
  });
  // eager: 1..8 sources, no canonical duplicate (MORPHO = morpho_blue), feeBps stated for unknown lenders
  return normalizeFlashSources(parsed);
}

export const RANK_BY_NET = "netProfitWei";
export const RANK_BY_NET_PER_GAS = "netProfitPerGas";
export function morphoSizingConfigFromEnv(env = process.env) {
  const rankBy = envStr(env.HIDDEN_EDGES_MORPHO_RANK_BY) || RANK_BY_NET;
  if (rankBy !== RANK_BY_NET && rankBy !== RANK_BY_NET_PER_GAS) throw new SafetyError("INVALID_INPUT", `HIDDEN_EDGES_MORPHO_RANK_BY must be ${RANK_BY_NET} or ${RANK_BY_NET_PER_GAS}`);
  return {
    flashSources: parseFlashSources(envStr(env.HIDDEN_EDGES_MORPHO_FLASH_SOURCES) || "MORPHO,BALANCER,UNIV4"),
    bidShareBps: envBig("HIDDEN_EDGES_MORPHO_BID_SHARE_BPS", env.HIDDEN_EDGES_MORPHO_BID_SHARE_BPS, 5_000n, { max: BPS }),
    maxPriorityCapWei: envBig("HIDDEN_EDGES_MORPHO_MAX_PRIORITY_WEI", env.HIDDEN_EDGES_MORPHO_MAX_PRIORITY_WEI, 10n ** 16n),
    minNetProfitWei: envBig("HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI", env.HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI, 1n, { min: 1n }),
    rankBy,
  };
}

export const TIER_HOT = "HOT";
export const TIER_WARM = "WARM";
export const TIER_COLD = "COLD";
const TIER_ORDER = Object.freeze({ HOT: 0, WARM: 1, COLD: 2 });
export function morphoTieringConfigFromEnv(env = process.env) {
  const hotBps = envBig("HIDDEN_EDGES_MORPHO_TIER_HOT_BPS", env.HIDDEN_EDGES_MORPHO_TIER_HOT_BPS, 200n, { max: BPS });
  const warmBps = envBig("HIDDEN_EDGES_MORPHO_TIER_WARM_BPS", env.HIDDEN_EDGES_MORPHO_TIER_WARM_BPS, 800n, { max: BPS });
  if (warmBps < hotBps) throw new SafetyError("INVALID_INPUT", "HIDDEN_EDGES_MORPHO_TIER_WARM_BPS must be >= the HOT threshold");
  const cad = splitList(envStr(env.HIDDEN_EDGES_MORPHO_TIER_CADENCE) || "1,2,8").map((s, i) => reqInt(`HIDDEN_EDGES_MORPHO_TIER_CADENCE[${i}]`, Number(s), { min: 1, max: 10_000 }));
  if (cad.length !== 3 || cad[0] !== 1) throw new SafetyError("INVALID_INPUT", "HIDDEN_EDGES_MORPHO_TIER_CADENCE is HOT,WARM,COLD and HOT must be 1 (every tick)");
  return { hotBps, warmBps, cadence: { HOT: cad[0], WARM: cad[1], COLD: cad[2] } };
}

/**
 * Distance to the preLltv trigger and the hard lltv, as the oracle price drop that reaches each (LTV scales with
 * 1 / price): drop(T) = (T - ltv) / T, 0 once ltv >= T. Floors make a position look closer, never farther.
 * Tier on the preLltv drop: HOT <= hotBps, WARM <= warmBps, else COLD.
 */
export function preLltvDelta({ ltvNowWad, preLltvWad, lltvWad }, tiering = morphoTieringConfigFromEnv({})) {
  reqBig("ltvNowWad", ltvNowWad);
  reqPos("preLltvWad", preLltvWad);
  reqPos("lltvWad", lltvWad);
  const drop = (t, scale) => (ltvNowWad >= t ? 0n : ((t - ltvNowWad) * scale) / t);
  const dropToPreLltvBps = drop(preLltvWad, BPS);
  const tier = dropToPreLltvBps <= tiering.hotBps ? TIER_HOT : dropToPreLltvBps <= tiering.warmBps ? TIER_WARM : TIER_COLD;
  return {
    tier,
    ltvBufferToPreLltvWad: ltvNowWad >= preLltvWad ? 0n : preLltvWad - ltvNowWad,
    ltvBufferToLltvWad: ltvNowWad >= lltvWad ? 0n : lltvWad - ltvNowWad,
    oracleDropToPreLltvWad: drop(preLltvWad, WAD),
    oracleDropToPreLltvBps: dropToPreLltvBps,
    oracleDropToLltvWad: drop(lltvWad, WAD),
    oracleDropToLltvBps: drop(lltvWad, BPS),
  };
}

/** Whether a known-tier, non-static borrower is due this cycle (HOT every tick; an unknown tier is always due). */
export function tierDue(tier, cycle, cadence) {
  if (!tier || !cadence[tier]) return true;
  return cycle % cadence[tier] === 0;
}

const cmpBig = (a, b) => (a > b ? -1 : a < b ? 1 : 0); // descending
/**
 * Order: executable flash-sized plans first by exact descending netProfitWei (or net per gas unit, compared by
 * cross-multiplication), then tier HOT < WARM < COLD, then smaller preLltv oracle drop, then opportunityId.
 */
export function compareMorphoPriority(a, b, rankBy = RANK_BY_NET) {
  const ea = a.flashSizing?.executable === true;
  const eb = b.flashSizing?.executable === true;
  if (ea !== eb) return ea ? -1 : 1;
  if (ea) {
    const na = a.flashSizing.expectedNetProfitWei;
    const nb = b.flashSizing.expectedNetProfitWei;
    const c = rankBy === RANK_BY_NET_PER_GAS ? cmpBig(na * b.flashSizing.gasUnits, nb * a.flashSizing.gasUnits) : cmpBig(na, nb);
    if (c !== 0) return c;
  }
  const ta = TIER_ORDER[a.preLltvDelta?.tier] ?? 3;
  const tb = TIER_ORDER[b.preLltvDelta?.tier] ?? 3;
  if (ta !== tb) return ta - tb;
  const da = a.preLltvDelta?.oracleDropToPreLltvWad ?? WAD;
  const db = b.preLltvDelta?.oracleDropToPreLltvWad ?? WAD;
  if (da !== db) return da < db ? -1 : 1;
  const ia = String(a.opportunityId ?? "");
  const ib = String(b.opportunityId ?? "");
  return ia < ib ? -1 : ia > ib ? 1 : 0;
}

// ---------------------------------------------------------------------------------------------------------------
// Morpho PreLiquidation contract rounding, mirrored exactly (SharesMathLib: VIRTUAL_SHARES 1e6, VIRTUAL_ASSETS 1)
// ---------------------------------------------------------------------------------------------------------------
const VIRTUAL_SHARES = 1_000_000n;
const mulDivDown = (x, y, d) => (x * y) / d;
export const toAssetsUp = (shares, tba, tbs) => mulDivCeil(shares, tba + 1n, tbs + VIRTUAL_SHARES);
export const toAssetsDown = (shares, tba, tbs) => mulDivDown(shares, tba + 1n, tbs + VIRTUAL_SHARES);
export const toSharesUp = (assets, tba, tbs) => mulDivCeil(assets, tbs + VIRTUAL_SHARES, tba + 1n);

/**
 * PreLiquidation.preLiquidate's own numbers at our snapshot. The quotient uses the UNACCRUED LTV (clamped at preLltv):
 * accrual only raises LTV (so preLIF / preLCF) and totalBorrowAssets (so fewer shares per asset), so every bound here
 * is at or inside what the contract will allow when it accrues first.
 *   collateralQuoted = collateral * price / SCALE (down);  borrowed = toAssetsUp(borrowShares);  ltv = wDivUp
 *   quotient = wDivDown(ltv - preLltv, lltv - preLltv);   preLIF / preLCF = wMulDown(quotient, span) + base
 *   repayableShares  = wMulDown(borrowShares, preLCF)
 *   repaidShares(s)  = toSharesUp(wDivUp(mulDivUp(s, price, SCALE), preLIF))          (must be <= repayableShares)
 */
export function morphoPreLiqContractTerms(pos) {
  const need = ["borrowShares", "totalBorrowAssets", "totalBorrowShares", "collateralAssets", "oraclePrice"];
  for (const k of need) if (typeof pos[k] !== "bigint") throw new SafetyError("NO_SHARE_DATA", `position lacks ${k}`);
  if (!(pos.oraclePrice > 0n) || !(pos.borrowShares > 0n)) throw new SafetyError("NO_SHARE_DATA", "zero price or borrow shares");
  const { borrowShares: bs, totalBorrowAssets: tba, totalBorrowShares: tbs, collateralAssets: coll, oraclePrice: price } = pos;
  const collQ = (coll * price) / ORACLE_PRICE_SCALE;
  if (collQ <= 0n) throw new SafetyError("NO_SHARE_DATA", "zero quoted collateral");
  const borrowed = toAssetsUp(bs, tba, tbs);
  const ltv = mulDivCeil(borrowed, WAD, collQ);
  const quotient = ltv > pos.preLltvWad ? ((ltv - pos.preLltvWad) * WAD) / (pos.lltvWad - pos.preLltvWad) : 0n;
  const preLif = (quotient * (pos.preLif2Wad - pos.preLif1Wad)) / WAD + pos.preLif1Wad;
  const preLcf = (quotient * (pos.preLcf2Wad - pos.preLcf1Wad)) / WAD + pos.preLcf1Wad;
  const repayableShares = (bs * preLcf) / WAD;
  const repaidSharesFor = (seized) => toSharesUp(mulDivCeil(mulDivCeil(seized, price, ORACLE_PRICE_SCALE), WAD, preLif), tba, tbs);
  return { ltvWad: ltv, quotientWad: quotient, preLifWad: preLif, preLcfWad: preLcf, repayableShares, repaidSharesFor, borrowedAssets: borrowed };
}

/** Largest seized in [0, upper] whose contract repaidShares fits the close factor (repaidShares is non-decreasing). */
export function maxSeizeWithinCloseFactor(terms, upper) {
  if (upper <= 0n) return 0n;
  if (terms.repaidSharesFor(upper) <= terms.repayableShares) return upper;
  let lo = 0n;
  let hi = upper; // fits(lo), !fits(hi)
  while (hi - lo > 1n) {
    const mid = (lo + hi) / 2n;
    if (terms.repaidSharesFor(mid) <= terms.repayableShares) lo = mid;
    else hi = mid;
  }
  return lo;
}

const cpmmOut = (amm, x) => (x === 0n ? 0n : (x * (BPS - amm.feeBps) * amm.reserveOut) / (amm.reserveIn * BPS + x * (BPS - amm.feeBps)));
const weiToUsdMicroFloor = (wei, nativePriceUsdWad) => (wei > 0n ? (wei * nativePriceUsdWad) / 10n ** 30n : 0n);

/**
 * Exact-BigInt multi-lender flash sizing of one READY pre-liquidation (kind morpho_preliq) or one standard-liquidation
 * candidate (kind morpho_blue, Morpho's LIF, repay cap = the borrowed assets, never an LTV-inflated debt).
 * Pre-liquidation: incentive = the contract's preLIF, repay cap = toAssetsDown(repayableShares); the chosen seizedAssets
 * is then clamped so the contract's own rounding keeps repaidShares <= repayableShares, and the net is recomputed from
 * the contract's repaid assets (toAssetsUp(repaidShares)) and the clamped seize before the profit guards re-run.
 * Needs the target's exitCpmm and a native price; otherwise a status says why (the caller fails a READY plan closed).
 */
export function sizeMorphoCandidate(pos, result, sizing, { nativePriceUsdWad, baseFeePerGasWei, gasUnits }) {
  const standard = result.action === ACTION_STANDARD_LIQUIDATION;
  if (!standard && !result.executable) return null;
  if (!pos.exitCpmm) return { status: "NO_EXIT_ROUTE", executable: false, reason: "NO_EXIT_ROUTE" };
  if (!nativePriceUsdWad || baseFeePerGasWei == null) return { status: "NO_NATIVE_PRICE", executable: false, reason: "NO_NATIVE_PRICE" };
  if (!(pos.oraclePrice > 0n)) return { status: "NO_ORACLE_PRICE", executable: false, reason: "NO_ORACLE_PRICE" };
  const priceNativeWad = (pos.loanPriceUsdWad * WAD) / nativePriceUsdWad;
  if (priceNativeWad <= 0n) return { status: "NO_NATIVE_PRICE", executable: false, reason: "NO_NATIVE_PRICE" };
  try {
    const terms = standard ? null : morphoPreLiqContractTerms(pos);
    const incentiveFactorWad = standard ? morphoBlueLiquidationIncentiveFactorWad(result.lltvWad) : terms.preLifWad;
    const maxRepayAssets = standard ? pos.borrowedAssets : toAssetsDown(terms.repayableShares, pos.totalBorrowAssets, pos.totalBorrowShares);
    if (!(maxRepayAssets > 0n)) return { status: "ZERO_REPAY", executable: false, reason: "ZERO_REPAY" };
    const p = planFlashloanLiquidationGlobal({
      kind: standard ? "morpho_blue" : "morpho_preliq",
      seize: { model: "oracle_lif", incentiveFactorWad, collateralPrice: pos.oraclePrice },
      amm: pos.exitCpmm,
      flashSources: sizing.flashSources,
      maxRepayAssets,
      collateralAssets: pos.collateralAssets ?? (pos.collateralQuotedAssets * ORACLE_PRICE_SCALE) / pos.oraclePrice,
      loanToken: { decimals: pos.loanDecimals, priceNativeWad },
      gasUnits,
      baseFeePerGasWei,
      bidShareBps: sizing.bidShareBps,
      maxPriorityCapWei: sizing.maxPriorityCapWei,
      minNetProfitWei: sizing.minNetProfitWei,
      nativePriceUsdWad,
    });
    const out = {
      status: "SIZED",
      kind: p.kind,
      executable: p.executable,
      reason: p.reason,
      lender: p.flashSource ?? null,
      flashFeeBps: p.flashFeeBps ?? null,
      repayAssets: p.optimalRepayAssets,
      seizedAssets: p.seizedCollateralAssets ?? 0n,
      expectedNetProfitWei: p.netProfitWei ?? 0n,
      expectedNetUsdMicro: weiToUsdMicroFloor(p.netProfitWei ?? 0n, nativePriceUsdWad),
      priorityBidWei: p.priorityFeeWei,
      naiveFullRepayNetWei: p.naive?.netProfitWei ?? null,
      improvementWei: p.improvementWei ?? null,
      gasUnits,
      sourcesEvaluated: p.sourcesEvaluated,
    };
    if (standard || !out.executable) return out;

    // Pre-liquidation: re-derive the exact on-chain amounts for the calldata that will be sent.
    const seized = maxSeizeWithinCloseFactor(terms, out.seizedAssets);
    if (seized <= 0n) return { ...out, executable: false, reason: "CLOSE_FACTOR_ROUNDING", priorityBidWei: 0n };
    const repaidShares = terms.repaidSharesFor(seized);
    const repaid = toAssetsUp(repaidShares, pos.totalBorrowAssets, pos.totalBorrowShares);
    const fee = mulDivCeil(repaid, out.flashFeeBps, BPS);
    const gross = cpmmOut(pos.exitCpmm, seized) - repaid - fee;
    const net = loanRawToWei(gross, pos.loanDecimals, priceNativeWad) - gasUnits * baseFeePerGasWei;
    const bid = profitSharePriorityFee({ netProfitWei: net, bidShareBps: sizing.bidShareBps, maxPriorityCapWei: sizing.maxPriorityCapWei, gasUnits });
    const fin = {
      ...out, seizedAssets: seized, repayAssets: repaid, repaidShares, repayableShares: terms.repayableShares,
      expectedNetProfitWei: net, expectedNetUsdMicro: weiToUsdMicroFloor(net, nativePriceUsdWad), priorityBidWei: bid.priorityFeeWei,
      seizeClampedBy: out.seizedAssets - seized,
    };
    if (!(net > 0n)) return { ...fin, executable: false, reason: "NOT_PROFITABLE_AFTER_CONTRACT_ROUNDING", priorityBidWei: 0n };
    if (net - bid.priorityFeeWei < sizing.minNetProfitWei) return { ...fin, executable: false, reason: "BELOW_MIN_NET_AFTER_BID", priorityBidWei: 0n };
    return fin;
  } catch (e) {
    return { status: "SIZING_ERROR", executable: false, reason: e?.code || "SIZING_FAILED", detail: String(e?.message ?? e).slice(0, 120) };
  }
}

/**
 * Advance the durable borrower index to the canonical head for the given markets and return each market's indexed
 * borrowers. A corrupt, symlinked or wrong-chain index file (or a wrong-chain RPC) is refused untouched and yields no
 * indexed borrowers; a market whose chunk read failed keeps its persisted borrowers and does not affect the others.
 */
export async function advanceMorphoBorrowerIndex({ cfg, rpc, headNumber, marketIds, cycle = 1 }) {
  const ic = cfg.index;
  const byMarket = new Map();
  const lastSeen = new Map(); // marketId -> Map(borrower -> lastSeenBlock), for new-Borrow tier invalidation
  const report = { enabled: true, status: "OK", error: null, headBlock: headNumber, pruneRan: false, markets: {} };
  const markets = [];
  for (const id of [...new Set(marketIds.map((m) => reqBytes32("marketId", m)))]) {
    const startBlock = ic.marketStartBlocks.get(id) ?? ic.startBlock;
    if (startBlock === null || startBlock === undefined) report.markets[id] = { status: "NO_START_BLOCK" };
    else markets.push({ marketId: id, startBlock });
  }
  if (markets.length === 0) {
    report.status = "NO_MARKETS";
    return { byMarket, lastSeen, report };
  }
  report.pruneRan = ic.pruneEveryCycles > 0 && cycle % ic.pruneEveryCycles === 0;
  try {
    const run = await runBorrowerIndexer({
      rpc, file: ic.path, chainId: cfg.chainId, morpho: cfg.morpho, markets, headBlock: headNumber, verifyChainId: true,
      pruneZeroBorrowShares: report.pruneRan, maxChunksPerMarket: ic.maxChunksPerMarket, maxBorrowersPerMarket: ic.maxBorrowersPerMarket,
      reorgLookbackBlocks: reorgLookbackBlocksFor(cfg.blockTimeMs ?? 12_000n),
    });
    for (const { marketId } of markets) {
      const r = run.markets[marketId];
      report.markets[marketId] = {
        status: r.status, error: r.error, lastIndexedBlock: r.lastIndexedBlock, complete: r.complete, borrowers: r.borrowers,
        newBorrowers: r.newBorrowers, pruned: r.pruned, pruneError: r.pruneError,
      };
      byMarket.set(marketId, borrowersForMarket(run.index, marketId));
      const m = run.index.markets.get(marketId);
      lastSeen.set(marketId, new Map(m ? [...m.borrowers].map(([a, rec]) => [a, rec.lastSeenBlock]) : []));
    }
    if (Object.values(report.markets).some((m) => m.status !== "OK" && m.status !== "NO_START_BLOCK")) report.status = "DEGRADED";
  } catch (e) {
    const code = e?.code || "INDEX_FAILED";
    report.status = /^INDEX_|^RPC_WRONG_CHAIN$/.test(code) ? "REFUSED" : "ERROR";
    report.error = `${code}: ${String(e?.message ?? e).slice(0, 120)}`;
    byMarket.clear();
    lastSeen.clear();
  }
  return { byMarket, lastSeen, report };
}

const TARGET_RANK = Object.freeze({ HOT: 1, WARM: 2, COLD: 4 });
/**
 * Pick this cycle's targets: operator-listed always; a market flagged in invalidatedMarkets (oracle price fell, or the
 * pre-read failed) scans every borrower; otherwise a WARM / COLD borrower waits for its cadence. The survivors are
 * ordered static -> HOT -> WARM -> never-seen -> COLD (stable) BEFORE the cap, so a COLD tick can never push a HOT
 * borrower past the limit.
 */
export function selectMorphoTargets({ targets, staticKeys, tierMemory = null, cycle = 1, cadence = null, invalidatedMarkets = new Set(), limit = 2000 }) {
  const keyOf = (t) => `${String(t.marketId).toLowerCase()}:${String(t.borrower).toLowerCase()}`;
  let tierDeferred = 0;
  const kept = [];
  targets.forEach((t, i) => {
    const k = keyOf(t);
    const isStatic = staticKeys.has(k);
    const tier = tierMemory ? tierMemory.get(k) : undefined;
    const due = isStatic || !tierMemory || !cadence || invalidatedMarkets.has(String(t.marketId).toLowerCase()) || tierDue(tier, cycle, cadence);
    if (!due) {
      tierDeferred++;
      return;
    }
    kept.push({ t, i, rank: isStatic ? 0 : TARGET_RANK[tier] ?? 3 });
  });
  kept.sort((a, b) => a.rank - b.rank || a.i - b.i);
  return { targets: kept.slice(0, limit).map((x) => x.t), tierDeferred, dropped: Math.max(0, kept.length - limit) };
}

/**
 * Borrow logs of one bounded inclusive window as block -> Set(borrower). A log without an in-window block number is
 * filed under toBlock, or refused (RPC_MALFORMED) with `strictBlocks`: the incremental scan needs every log's block.
 */
async function borrowSightings({ rpc, morpho, marketId, fromBlock, toBlock, strictBlocks = false }) {
  if (toBlock < fromBlock || toBlock - fromBlock + 1n > BigInt(MORPHO_DISCOVERY_MAX_BLOCKS)) throw new SafetyError("INVALID_INPUT", "log window must be 1..10000 blocks");
  const logs = await rpc.call("eth_getLogs", [{ address: morpho, fromBlock: toQuantity(fromBlock), toBlock: toQuantity(toBlock), topics: [BORROW_TOPIC0, marketId] }]);
  if (!Array.isArray(logs)) throw new SafetyError("RPC_MALFORMED", "eth_getLogs did not return an array");
  const out = new Map();
  for (const l of logs) {
    const t = l?.topics;
    if (!Array.isArray(t) || t.length < 4 || !/^0x[0-9a-fA-F]{64}$/.test(t[2])) throw new SafetyError("RPC_MALFORMED", "Borrow log has no onBehalf topic");
    let at = null;
    try {
      const n = quantityToBig(l.blockNumber, "log.blockNumber");
      if (n >= fromBlock && n <= toBlock) at = n;
    } catch {
      /* no usable block number */
    }
    if (at === null && strictBlocks) throw new SafetyError("RPC_MALFORMED", "Borrow log has no block number inside the requested window");
    at ??= toBlock;
    (out.get(at) ?? out.set(at, new Set()).get(at)).add(`0x${t[2].slice(26)}`.toLowerCase());
  }
  return out;
}

/** Optional: borrowers that opened or grew a loan in the last N blocks, from Borrow logs (bounded inclusive window). */
export async function discoverBorrowers(args) {
  return [...new Set([...(await borrowSightings(args)).values()].flatMap((set) => [...set]))];
}

/**
 * A log window that names a block the endpoint has not reached ("block range extends beyond current head block",
 * "header not found", ...). It is not a range-size limit: halving the span would not help, so it never shrinks the
 * chunk and it fails the cycle like any other read error.
 */
export const LOG_BEYOND_HEAD_RE = /beyond\s+(?:the\s+)?(?:current\s+|latest\s+|chain\s+)?(?:head|tip)|(?:greater|higher|later|newer)\s+than\s+(?:the\s+)?(?:current|latest|chain|last)\s+(?:head|block)|(?:after|past|ahead\s+of)\s+(?:the\s+)?(?:current|latest|chain)\s+(?:head|block|tip)|header\s+not\s+found|unknown\s+block|block\s+not\s+found|(?:cannot|can't|could\s+not)\s+be\s+found|future\s+block/i;
/** A range-size limit (halve and retry), excluding every "beyond the head" answer (see LOG_BEYOND_HEAD_RE). */
export const LOG_RANGE_LIMIT_RE = /^(?![\s\S]*(?:beyond\s+(?:the\s+)?(?:current\s+|latest\s+|chain\s+)?(?:head|tip)|(?:greater|higher|later|newer)\s+than\s+(?:the\s+)?(?:current|latest|chain|last)\s+(?:head|block)|(?:after|past|ahead\s+of)\s+(?:the\s+)?(?:current|latest|chain)\s+(?:head|block|tip)|header\s+not\s+found|unknown\s+block|block\s+not\s+found|(?:cannot|can't|could\s+not)\s+be\s+found|future\s+block))[\s\S]*(?:block range|max(?:imum)?\s*(?:block|range|results)|exceeds?\s*(?:max|limit|block)|too many|range\s*(?:is\s*)?too\s*(?:large|wide)|more than \d[\d,]* blocks|query returned more)/i;
/** True only for an eth_getLogs answer that says the span (or its result) is too large; never for "beyond the head". */
export function isLogRangeLimitError(e) {
  const msg = String(e?.message ?? e);
  if (LOG_BEYOND_HEAD_RE.test(msg)) return false;
  return isRangeLimitError(e) || LOG_RANGE_LIMIT_RE.test(msg);
}
export const MORPHO_DISCOVERY_OVERLAP_BLOCKS = 64n;
/**
 * The reorg overlap in blocks for a chain's block time: the 64 blocks of the 12 s default (12.8 min, two Ethereum
 * epochs) kept as TIME, never fewer than 64 blocks and never more than MORPHO_DISCOVERY_MAX_BLOCKS: 384 at Base / OP's
 * 2 s, 3,072 at 250 ms (Arbitrum). A rollup block can reorg until the L1 block holding its batch is final.
 */
export function morphoDiscoveryOverlapBlocks(blockTimeMs = 12_000n) {
  const bt = BigInt(blockTimeMs);
  if (bt <= 0n) throw new SafetyError("INVALID_INPUT", "blockTimeMs must be > 0");
  const n = (MORPHO_DISCOVERY_OVERLAP_BLOCKS * 12_000n + bt - 1n) / bt;
  return n < MORPHO_DISCOVERY_OVERLAP_BLOCKS ? MORPHO_DISCOVERY_OVERLAP_BLOCKS : n > BigInt(MORPHO_DISCOVERY_MAX_BLOCKS) ? BigInt(MORPHO_DISCOVERY_MAX_BLOCKS) : n;
}
/** eth_getLogs per market per cycle, refused range probes included (the floor of the scaled budget below). */
export const MORPHO_DISCOVERY_MAX_REQUESTS = 16;
/** The absolute bound of the scaled per-market, per-cycle eth_getLogs budget (morphoDiscoveryRequestBudget). */
export const MORPHO_DISCOVERY_MAX_REQUESTS_BOUND = 128;
/**
 * W68 review round 5 (P1-3): the per-market, per-cycle eth_getLogs budget at the provider's demonstrated span `chunk`.
 * The reorg overlap is re-read every cycle, so the budget covers ceil(overlap / chunk) reads plus half the base budget
 * of headroom for the new blocks, the backfill and the occasional refused probe; never below MORPHO_DISCOVERY_MAX_REQUESTS
 * (12 s and 2 s chains at any span of at least 8 / 48 blocks keep exactly 16) and never above
 * MORPHO_DISCOVERY_MAX_REQUESTS_BOUND. 250 ms (overlap 3,072) behind a 100-block provider cap (span 78): 48.
 */
export function morphoDiscoveryRequestBudget(overlapBlocks, chunk) {
  const o = BigInt(overlapBlocks);
  const c = BigInt(chunk);
  if (o < 1n || c < 1n) throw new SafetyError("INVALID_INPUT", "overlapBlocks and chunk must be >= 1");
  const need = (o + c - 1n) / c + BigInt(MORPHO_DISCOVERY_MAX_REQUESTS / 2);
  const bound = BigInt(MORPHO_DISCOVERY_MAX_REQUESTS_BOUND);
  return Number(need < BigInt(MORPHO_DISCOVERY_MAX_REQUESTS) ? BigInt(MORPHO_DISCOVERY_MAX_REQUESTS) : need > bound ? bound : need);
}
/**
 * The tip reserve while catching up (the new blocks alone need the whole budget or more). In steady state the reserve is
 * every request the new blocks need at this cycle's span (morphoDiscoveryTipReserve; W68 round 3, P2-3: a fixed 2
 * starved the tip whenever a cycle brought more than 2 x chunk new blocks, e.g. +30 blocks a cycle at 100 ms behind a
 * 10-block provider cap).
 */
export const MORPHO_DISCOVERY_TIP_RESERVE = 2;
/** The requests the tip reserve keeps for `newBlocks` new blocks at span `chunk`: ceil(newBlocks / chunk), >= 0. */
export function morphoDiscoveryTipReserve(newBlocks, chunk) {
  const n = BigInt(newBlocks);
  const c = BigInt(chunk);
  if (n <= 0n) return 0;
  if (c < 1n) throw new SafetyError("INVALID_INPUT", "chunk must be >= 1");
  const need = (n + c - 1n) / c;
  return Number(need > BigInt(MORPHO_DISCOVERY_MAX_REQUESTS_BOUND) ? BigInt(MORPHO_DISCOVERY_MAX_REQUESTS_BOUND) : need);
}
/** Accepted reads after which a remembered refused span is forgotten and the chunk may probe above it again. */
export const MORPHO_DISCOVERY_CEILING_FORGET_READS = 16;
/** Consecutive DISCOVERY_HEAD_LAGGING cycles after which the stored range is dropped and the window read afresh. */
export const MORPHO_DISCOVERY_LAG_RESET_CYCLES = 64;

/**
 * Borrow-log discovery of one market over the window [head - maxBlocks + 1, head], incremental when `seen` (one object
 * per market, kept across cycles) is given. `seen` holds exactly what was read: byBlock (block -> borrowers) for the
 * contiguous scanned range [lo, hi], `fin` (every scanned block below it was read at least `overlapBlocks` deep and is never
 * read again), `chunk` (the span of the next read), `ceil` (the smallest span refused since it was last forgotten)
 * and `okRun` (accepted reads since the last refusal).
 *
 *   tail      [max(windowStart, fin), head] is read again every cycle, oldest block first, and REPLACES what was stored
 *             for those blocks: new blocks, plus everything first read shallower than the reorg overlap. A Borrow
 *             that a reorg moved or removed moves or disappears here too.
 *   backfill  [windowStart, lo - 1], newest block first: the part of the window an earlier cycle could not read.
 *   chunks    every read is at most `chunk` blocks. A range-limit answer halves the span just asked (down to 1 block),
 *             remembers it as `ceil` and retries the same position, so a lag larger than the provider's cap is walked,
 *             never retried whole. Every accepted read doubles `chunk` (capped at the window) while the doubled span
 *             stays under `ceil`; after MORPHO_DISCOVERY_CEILING_FORGET_READS accepted reads `ceil` is forgotten, so a
 *             transient burst of range-limit answers never leaves the scan permanently slower than the tail it must
 *             read. A cycle that had to halve stops at its first accepted backfill chunk; later cycles finish it.
 *             An answer that the window is beyond the endpoint's head is an error, never a range limit.
 *   head      no read ever asks for a block above this cycle's head. A head below the stored range by more than one
 *             block (a lagging endpoint, after the window moved past what this head can see) reads nothing, keeps
 *             the stored range as it is and reports DISCOVERY_HEAD_LAGGING: the scan resumes when the head reaches it
 *             (after MORPHO_DISCOVERY_LAG_RESET_CYCLES such cycles in a row it starts over at the head it is given).
 *   bounds    at most morphoDiscoveryRequestBudget(overlapBlocks, chunk) requests per cycle (16 unless the overlap
 *             needs more reads at this span; never above MORPHO_DISCOVERY_MAX_REQUESTS_BOUND); blocks below the window
 *             are dropped.
 *   tip       the re-read of the stored tail [fin, previous hi] never starves the new blocks: when the next re-read
 *             would leave fewer requests than the new blocks need (morphoDiscoveryTipReserve: ceil(new blocks / chunk);
 *             MORPHO_DISCOVERY_TIP_RESERVE while catching up, when that alone is the whole budget), the re-read stops
 *             there and the new blocks up to the head are read, so the tip is scanned every cycle.
 *             `fin` then stays where the re-read stopped and the cycle reports DISCOVERY_BEHIND (never complete).
 *   rolling   (W68 round 3, P2-3) a cut re-read leaves `cursor` where it stopped. When the whole tail cannot fit this
 *             cycle's budget, the next cycle resumes the re-read at `cursor` (not at `fin`), so the overlap is re-read
 *             end to end over consecutive cycles and a shallow reorg near the tip is seen within a few cycles instead
 *             of only once it sinks to `fin`. A pass that reaches the previous hi clears `cursor` and the next pass
 *             starts again at `fin` (the only start that moves `fin`). A cycle that started at `cursor` did not re-read
 *             [fin, cursor) and is never complete (DISCOVERY_BEHIND).
 *
 * Invariant: when a cycle returns no error and no backlog, [lo, hi] is the whole window and the borrowers are exactly
 * those of a stateless scan of that window at this head, as long as no reorg replaces a block more than `overlapBlocks` below the
 * highest head already scanned (a head further back than `fin`, or a gap wider than the window, starts over). Any
 * other cycle returns the borrowers already known, the error, and the count of window blocks still unread. With no
 * `seen` the same code is one stateless scan. Never throws.
 */
async function discoverMarketBorrowersBounded({ rpc, morpho, marketId, headNumber: head, maxBlocks, seen = null, overlapBlocks = MORPHO_DISCOVERY_OVERLAP_BLOCKS }) {
  const win = BigInt(maxBlocks);
  const start = head >= win ? head - win + 1n : 0n;
  const deep = head >= overlapBlocks ? head + 1n - overlapBlocks : 0n;
  const st = seen ?? {};
  const lagged = st.byBlock instanceof Map && st.lo > head + 1n && Number.isSafeInteger(st.lagRun) && st.lagRun >= MORPHO_DISCOVERY_LAG_RESET_CYCLES;
  if (!(st.byBlock instanceof Map) || st.hi < start || head < st.fin || lagged) Object.assign(st, { lo: head + 1n, hi: head, fin: head + 1n, byBlock: new Map(), lagRun: 0 });
  if (!(st.chunk >= 1n && st.chunk <= win)) st.chunk = win;
  if (!(typeof st.ceil === "bigint" && st.ceil > st.chunk)) st.ceil = null;
  if (!(Number.isSafeInteger(st.okRun) && st.okRun >= 0)) st.okRun = 0;
  const known = () => [...new Set([...st.byBlock.values()].flatMap((set) => [...set]))];
  if (st.lo > head + 1n) {
    // A lagging endpoint: the stored range starts above this head (the window moved past what it can see). Nothing
    // between this head and the stored range was ever read, so this cycle cannot be complete. Read nothing (no window
    // above the head is ever asked), move nothing back, and resume once the head reaches the stored range. An endpoint
    // that stays behind for MORPHO_DISCOVERY_LAG_RESET_CYCLES cycles in a row (the higher head was the wrong one) is
    // answered by reading this head's window afresh, never by stitching the two together.
    st.lagRun = (Number.isSafeInteger(st.lagRun) ? st.lagRun : 0) + 1;
    return {
      borrowers: known(),
      error: { code: "DISCOVERY_HEAD_LAGGING", detail: `head ${head} is below the scanned range starting at ${st.lo}; the scan resumes when the head reaches it` },
      backlog: head - start + 1n,
    };
  }
  st.lagRun = 0;
  for (const blk of st.byBlock.keys()) if (blk < start) st.byBlock.delete(blk);
  if (st.lo < start) st.lo = start;
  let requests = 0;
  let halved = false;
  let error = null;
  const chunk0 = st.chunk; // a cycle "had to halve" only when it ends below the span it started with
  const budget = morphoDiscoveryRequestBudget(overlapBlocks, chunk0);
  let rereadCut = false;
  /** Read one accepted chunk at the low (or, fromTop, the high) end of [from, to] and store it; returns its bounds. */
  const readChunk = async (from, to, fromTop) => {
    if (to > head) throw new SafetyError("DISCOVERY_HEAD_LAGGING", "a log window above this cycle's head is never asked");
    for (;;) {
      const span = to - from + 1n < st.chunk ? to - from + 1n : st.chunk;
      const [a, b] = fromTop ? [to - span + 1n, to] : [from, from + span - 1n];
      if (requests >= budget) throw new SafetyError("DISCOVERY_BEHIND", "eth_getLogs request budget of this cycle is spent; the scan resumes next cycle");
      requests += 1;
      try {
        const fresh = await borrowSightings({ rpc, morpho, marketId, fromBlock: a, toBlock: b, strictBlocks: seen !== null });
        for (const blk of st.byBlock.keys()) if (blk >= a && blk <= b) st.byBlock.delete(blk);
        for (const [blk, set] of fresh) st.byBlock.set(blk, set);
        // an accepted read lets the span grow back toward the window (a cap can be transient); a refused span is not
        // asked again until enough reads were accepted to forget it
        st.okRun += 1;
        if (st.ceil !== null && st.okRun >= MORPHO_DISCOVERY_CEILING_FORGET_READS) st.ceil = null;
        const grown = st.chunk * 2n < win ? st.chunk * 2n : win;
        if (grown > st.chunk && (st.ceil === null || grown < st.ceil)) st.chunk = grown;
        return [a, b];
      } catch (e) {
        if (span <= 1n || !isLogRangeLimitError(e)) throw e;
        st.chunk = span / 2n;
        st.ceil = st.ceil !== null && st.ceil < span ? st.ceil : span;
        st.okRun = 0;
        // a refused re-probe of a forgotten ceiling (the span grew this cycle, then fell back to where it began) is
        // not a new limit: it never stops the backfill
        if (st.chunk < chunk0) halved = true;
      }
    }
  };
  let midTail = false;
  try {
    const hiBefore = st.hi;
    const tail0 = st.fin > start ? st.fin : start;
    let from = tail0;
    const newBlocks = head > hiBefore ? head - hiBefore : 0n;
    if (typeof st.cursor === "bigint" && st.cursor > tail0 && st.cursor <= hiBefore) {
      // resume the rolling re-read where the last cut left it, unless this cycle can afford the whole tail from `fin`
      const tailNeed = morphoDiscoveryTipReserve(hiBefore + 1n - tail0, st.chunk) + morphoDiscoveryTipReserve(newBlocks, st.chunk);
      if (tailNeed > budget) {
        from = st.cursor;
        midTail = true;
      }
    }
    st.cursor = null;
    while (from <= head) {
      if (!rereadCut && from <= hiBefore && head > hiBefore) {
        // the tip first: stop the re-read where it would leave the new blocks without their requests
        // steady state (the new blocks fit this cycle's budget): reserve every request they need. Catch-up (they do
        // not): keep the small fixed reserve so the short overlap re-read and the new blocks are read as one contiguous
        // pass, which moves `fin` along with `hi` (a full reserve would take the whole budget and never settle `fin`)
        const tipNeed = morphoDiscoveryTipReserve(newBlocks, st.chunk);
        const reserve = tipNeed < budget ? tipNeed : MORPHO_DISCOVERY_TIP_RESERVE;
        if (requests + 1 + reserve > budget) {
          rereadCut = true;
          st.cursor = from; // the next cycle resumes the re-read here (rolling), not at `fin`
          from = hiBefore + 1n;
          continue;
        }
      }
      const [, b] = await readChunk(from, head, false);
      if (b > st.hi) st.hi = b;
      if (!rereadCut && !midTail) {
        // `fin` moves only over a contiguous re-read from `fin`: never past a stored block this cycle skipped
        const settled = b + 1n < deep ? b + 1n : deep;
        if (settled > st.fin) st.fin = settled;
      }
      from = b + 1n;
    }
    if (rereadCut) throw new SafetyError("DISCOVERY_BEHIND", `the reorg-overlap re-read stopped at block ${st.cursor ?? st.fin} to scan the tip; it resumes there next cycle`);
    if (st.hi > head) {
      // this head is behind the last scan (a lagging endpoint): the answer is this head's window, nothing above it
      for (const blk of st.byBlock.keys()) if (blk > head) st.byBlock.delete(blk);
      st.hi = head;
    }
    while (st.lo > start) {
      const [a, b] = await readChunk(start, st.lo - 1n, true);
      st.lo = a;
      const shallow = a > deep ? a : deep; // blocks of this chunk at or above `deep` were read shallow: the tail re-reads them
      if (b >= deep && shallow < st.fin) st.fin = shallow;
      if (halved) break;
    }
    if (midTail) throw new SafetyError("DISCOVERY_BEHIND", `the rolling reorg-overlap re-read pass reached the tip; the next pass restarts at block ${st.fin}`);
  } catch (e) {
    error = { code: e?.code || "DISCOVERY_FAILED", detail: String(e?.message ?? e).slice(0, 120) };
  }
  const backlog = (st.lo > start ? st.lo - start : 0n) + (head > st.hi ? head - st.hi : 0n);
  return { borrowers: known(), error, backlog };
}

/** Read market, position, opt-in and PreLiquidation params for every target in two pinned-block multicalls. */
export async function collectMorpho({ cfg, rpc, nowMs, targets: inputTargets, staticCache = null, cycle = 1, morphoState = null }) {
  let targets = inputTargets;
  const [head, gasPriceWei] = await Promise.all([getHead(rpc), getGasPriceWei(rpc)]);
  const lag = BigInt(Math.floor(nowMs / 1000)) - head.timestampS;
  if (lag > BigInt(cfg.maxHeadLagS)) throw new SafetyError("STALE_HEAD", `head is ${lag}s behind the PC clock`);
  if (lag < -30n) throw new SafetyError("FUTURE_HEAD", "head timestamp is ahead of the PC clock by more than 30s");
  const blockTag = toQuantity(head.number);
  const gasCostUsdMicro = (cfg.gasUnits * gasPriceWei * cfg.nativePriceUsdWad) / (WAD * 10n ** 12n);

  // Canonical (lower-case) market:borrower keys; operator-listed targets are always scanned and always first.
  const keyOf = (marketId, borrower) => `${String(marketId).toLowerCase()}:${String(borrower).toLowerCase()}`;
  const staticKeys = new Set(targets.map((t) => keyOf(t.marketId, t.borrower)));
  const known = new Set(staticKeys);
  const templates = new Map();
  for (const t of targets) if (!templates.has(t.marketId)) templates.set(t.marketId, t);
  const extraOf = (marketId, borrower, tmpl) => ({
    marketId, borrower, preLiquidation: tmpl.preLiquidation, loanPriceUsdWad: tmpl.loanPriceUsdWad, ...(tmpl.exitCpmm ? { exitCpmm: tmpl.exitCpmm } : {}),
  });

  // W67-MAX durable borrower index (optional): advance to the canonical head, then merge its borrowers.
  let morphoIndex = null;
  if (cfg.index) {
    const { byMarket: indexed, lastSeen, report } = await advanceMorphoBorrowerIndex({ cfg, rpc, headNumber: head.number, marketIds: [...templates.keys()], cycle });
    morphoIndex = report;
    // A borrower whose newest Borrow sighting advanced since the last cycle drops its tier: it is re-evaluated now.
    if (morphoState?.tierMemory) {
      const prevSeen = (morphoState.lastSeen ??= new Map());
      let invalidated = 0;
      for (const [marketId, seen] of lastSeen) {
        for (const [borrower, block] of seen) {
          const k = keyOf(marketId, borrower);
          const prev = prevSeen.get(k);
          if (prev !== undefined && block > prev && morphoState.tierMemory.delete(k)) invalidated++;
          prevSeen.set(k, block);
        }
      }
      if (prevSeen.size > 400_000) prevSeen.clear();
      report.tierInvalidatedByBorrow = invalidated;
    }
    const extra = [];
    for (const [marketId, borrowers] of indexed) {
      for (const borrower of borrowers) {
        const k = keyOf(marketId, borrower);
        if (known.has(k)) continue;
        known.add(k);
        extra.push(extraOf(marketId, borrower.toLowerCase(), templates.get(marketId)));
      }
    }
    targets = [...targets, ...extra];
  }

  const discoveryErrors = [];
  let discoveryBacklogBlocks = 0n; // window blocks no cycle has read yet (a capped provider's backfill in progress)
  if (cfg.discoveryBlocks > 0) {
    // Borrow-log discovery (on by default, bounded): borrowers of markets we already know a PreLiquidation contract for.
    // Isolated per market so an eth_getLogs failure or provider range cap never drops evaluation of known targets.
    // Markets are read together (at most 8 in flight); with a runner state each market after its first window only asks
    // for the blocks since its last scan plus the reorg overlap, and keeps its known borrowers when a read fails.
    const memo = morphoState ? (morphoState.discovery ??= new Map()) : null;
    const found = await mapLimit([...templates], 8, async ([marketId, tmpl]) => {
      const seen = memo ? memo.get(marketId) ?? memo.set(marketId, {}).get(marketId) : null;
      const d = await discoverMarketBorrowersBounded({
        rpc, morpho: cfg.morpho, marketId, headNumber: head.number, maxBlocks: cfg.discoveryBlocks, seen, overlapBlocks: morphoDiscoveryOverlapBlocks(cfg.blockTimeMs ?? 12_000n),
      });
      if (d.error) discoveryErrors.push({ marketId, ...d.error });
      discoveryBacklogBlocks += d.backlog;
      return { marketId, tmpl, borrowers: d.borrowers };
    });
    const extra = [];
    for (const { marketId, tmpl, borrowers } of found) {
      for (const borrower of borrowers) {
        const k = keyOf(marketId, borrower);
        if (known.has(k)) continue;
        known.add(k);
        extra.push(extraOf(marketId, borrower, tmpl));
      }
    }
    targets = [...targets, ...extra];
  }

  // W67-MAX tier cadence: a non-static borrower whose last tier was WARM / COLD is re-checked every Nth cycle only;
  // HOT, never-seen and operator-listed borrowers are checked every tick. Before deferring anything the market's oracle
  // is read at this block: a lower price than last cycle (or a failed / unknown read) cancels deferral for that market.
  const tierMemory = morphoState?.tierMemory ?? null;
  const invalidatedMarkets = new Set();
  let oracleInvalidated = 0;
  if (tierMemory && cfg.tiering) {
    const oracles = (morphoState.marketOracles ??= new Map());
    const lastPx = (morphoState.lastOraclePrice ??= new Map());
    const deferrable = new Set();
    for (const t of targets) {
      const k = keyOf(t.marketId, t.borrower);
      if (!staticKeys.has(k) && !tierDue(tierMemory.get(k), cycle, cfg.tiering.cadence)) deferrable.add(String(t.marketId).toLowerCase());
    }
    const readable = [...deferrable].filter((id) => oracles.has(id) && lastPx.has(id));
    for (const id of deferrable) if (!readable.includes(id)) invalidatedMarkets.add(id);
    if (readable.length) {
      let rows = null;
      try {
        rows = await callMany(rpc, readable.map((id) => ({ target: oracles.get(id), fn: ABI.oraclePrice, args: [] })), { blockTag });
      } catch {
        rows = null; // a failed pre-read never defers anything
      }
      readable.forEach((id, i) => {
        const r = rows?.[i];
        const px = r?.ok ? r.value[0] : null;
        if (typeof px !== "bigint" || px <= 0n || px < lastPx.get(id)) {
          invalidatedMarkets.add(id);
          oracleInvalidated++;
        }
      });
    }
  }
  const sel = selectMorphoTargets({
    targets, staticKeys, tierMemory: cfg.tiering ? tierMemory : null, cycle, cadence: cfg.tiering?.cadence ?? null, invalidatedMarkets, limit: 2000,
  });
  targets = sel.targets;
  const tierDeferred = sel.tierDeferred;

  let staticCacheHits = 0;
  let staticCacheMisses = 0;
  const markets = [...new Set(targets.map((t) => t.marketId))];
  const uniquePreLiqs = [...new Set(targets.map((t) => t.preLiquidation))];

  const s1 = [];
  const marketCallIdx = new Map();
  const cachedMarketParams = new Map();
  for (const id of markets) {
    const mIdx = s1.length;
    s1.push({ target: cfg.morpho, fn: ABI.market, args: [id] });
    const pKey = `morpho:${cfg.chainId}:${cfg.morpho}:params:${id}`;
    const cachedP = staticCache ? staticCache.get(pKey, nowMs) : undefined;
    let pIdx = -1;
    if (cachedP !== undefined) {
      cachedMarketParams.set(id, cachedP);
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      pIdx = s1.length;
      s1.push({ target: cfg.morpho, fn: ABI.idToMarketParams, args: [id] });
    }
    marketCallIdx.set(id, { mIdx, pIdx, pKey });
  }

  const preLiqCallIdx = new Map();
  const cachedPreLiqParams = new Map();
  for (const pl of uniquePreLiqs) {
    const plKey = `morpho:${cfg.chainId}:preliq:${pl}`;
    const cachedPl = staticCache ? staticCache.get(plKey, nowMs) : undefined;
    if (cachedPl !== undefined) {
      cachedPreLiqParams.set(pl, cachedPl);
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      preLiqCallIdx.set(pl, { idx: s1.length, key: plKey });
      s1.push({ target: pl, fn: ABI.preLiquidationParams, args: [] });
    }
  }

  const targetCallIdx = targets.map((t) => {
    const posIdx = s1.length;
    s1.push({ target: cfg.morpho, fn: ABI.position, args: [t.marketId, t.borrower] });
    const authIdx = s1.length;
    s1.push({ target: cfg.morpho, fn: ABI.isAuthorized, args: [t.borrower, t.preLiquidation] });
    return { posIdx, authIdx };
  });

  const r1 = await callMany(rpc, s1, { blockTag });
  const marketInfo = new Map();
  for (const id of markets) {
    const { mIdx, pIdx, pKey } = marketCallIdx.get(id);
    const m = r1[mIdx];
    let params = cachedMarketParams.get(id);
    if (params === undefined && pIdx >= 0 && r1[pIdx].ok) {
      params = r1[pIdx].value;
      if (staticCache) staticCache.set(pKey, params, nowMs);
    }
    if (m.ok && params !== undefined) marketInfo.set(id, { market: m.value, params });
  }

  const preLiqValues = new Map(cachedPreLiqParams);
  for (const [pl, { idx, key }] of preLiqCallIdx) {
    if (r1[idx].ok) {
      preLiqValues.set(pl, r1[idx].value);
      if (staticCache) staticCache.set(key, r1[idx].value, nowMs);
    }
  }

  const s2 = [];
  const s2Index = new Map();
  const cachedLoanDec = new Map();
  for (const [id, info] of marketInfo) {
    const [loanToken, , , irm] = info.params;
    const rateIdx = s2.length;
    s2.push({ target: irm, fn: ABI.rateAtTarget, args: [id] });
    const decKey = `morpho:${cfg.chainId}:decimals:${String(loanToken).toLowerCase()}`;
    const hitDec = staticCache ? staticCache.get(decKey, nowMs) : undefined;
    let decIdx = -1;
    if (hitDec !== undefined) {
      cachedLoanDec.set(id, hitDec);
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      decIdx = s2.length;
      s2.push({ target: loanToken, fn: ABI.decimals, args: [] });
    }
    s2Index.set(id, { rateIdx, decIdx, decKey });
  }
  // PreLiquidation.preLiquidate prices the collateral with its OWN preLiquidationOracle (params[5]); that oracle may
  // differ from the market's, so it is the one read here (once per distinct oracle), never the market oracle.
  const oracleOf = (pl) => {
    const v = preLiqValues.get(pl);
    return v ? String(v[5]).toLowerCase() : null;
  };
  const priceIdx = new Map();
  for (const pl of uniquePreLiqs) {
    const o = oracleOf(pl);
    if (o === null || priceIdx.has(o)) continue;
    priceIdx.set(o, s2.length);
    s2.push({ target: o, fn: ABI.oraclePrice, args: [] });
  }
  const r2 = await callMany(rpc, s2, { blockTag });
  const priceRow = (pl) => r2[priceIdx.get(oracleOf(pl))] ?? null;
  const recvMs = nowMs; // receipt clock
  if (morphoState) {
    // The tier pre-read watches the oracle that prices a market's pre-liquidations. A market whose targets use more
    // than one (or an unread one) has no single reference and is never deferred.
    const oracles = (morphoState.marketOracles ??= new Map());
    const lastPx = (morphoState.lastOraclePrice ??= new Map());
    const perMarket = new Map();
    for (const t of targets) perMarket.set(t.marketId, (perMarket.get(t.marketId) ?? new Set()).add(oracleOf(t.preLiquidation)));
    for (const [id, set] of perMarket) {
      const mid = String(id).toLowerCase();
      const only = set.size === 1 ? [...set][0] : null;
      if (oracles.get(mid) !== only) lastPx.delete(mid); // another oracle's price is no reference for this one
      if (only === null) {
        oracles.delete(mid);
        continue;
      }
      oracles.set(mid, only);
      const row = r2[priceIdx.get(only)];
      const px = row?.ok ? row.value[0] : null;
      if (typeof px === "bigint" && px > 0n) lastPx.set(mid, px); // a zero-price glitch never resets it
    }
  }

  const positions = [];
  const skipped = [];
  targets.forEach((t, i) => {
    const { posIdx, authIdx } = targetCallIdx[i];
    const pos = r1[posIdx];
    const auth = r1[authIdx];
    const preVal = preLiqValues.get(t.preLiquidation);
    const info = marketInfo.get(t.marketId);
    const k = s2Index.get(t.marketId);
    const px = preVal ? priceRow(t.preLiquidation) : null;
    if (!pos.ok || !auth.ok || !preVal || !info || !k || !r2[k.rateIdx].ok || !px?.ok) {
      skipped.push({ marketId: t.marketId, borrower: t.borrower, reason: "READ_FAILED" });
      return;
    }
    let decimals = cachedLoanDec.get(t.marketId);
    if (decimals === undefined) {
      if (k.decIdx < 0 || !r2[k.decIdx].ok) {
        skipped.push({ marketId: t.marketId, borrower: t.borrower, reason: "READ_FAILED" });
        return;
      }
      decimals = Number(r2[k.decIdx].value[0]);
      cachedLoanDec.set(t.marketId, decimals);
      if (staticCache) staticCache.set(k.decKey, decimals, nowMs);
    }
    const [totalSupplyAssets, , totalBorrowAssets, totalBorrowShares, lastUpdate] = info.market;
    const lltv = info.params[4];
    const [, borrowShares, collateral] = pos.value;
    const [preLltv, lcf1, lcf2, lif1, lif2] = preVal;
    const rate = r2[k.rateIdx].value[0];
    const price = px.value[0];
    if (totalSupplyAssets <= 0n || price <= 0n || rate <= 0n) {
      // market-level telemetry glitch (zero price / rate / supply): says nothing about this borrower's tier
      skipped.push({ marketId: t.marketId, borrower: t.borrower, reason: "MARKET_TELEMETRY_INVALID" });
      return;
    }
    if (borrowShares <= 0n || collateral <= 0n) {
      skipped.push({ marketId: t.marketId, borrower: t.borrower, reason: "NO_ACTIVE_POSITION" });
      return;
    }
    positions.push({
      opportunityId: `morpho:${cfg.chain}:${t.marketId.slice(2, 10)}:${t.borrower.slice(2, 10)}`,
      chain: cfg.chain,
      marketId: t.marketId,
      borrower: t.borrower,
      preLiquidation: t.preLiquidation,
      collateralQuotedAssets: (collateral * price) / ORACLE_PRICE_SCALE,
      borrowedAssets: mulDivCeil(borrowShares, totalBorrowAssets + 1n, totalBorrowShares + 1_000_000n),
      loanDecimals: decimals,
      loanToken: String(info.params[0]).toLowerCase(),
      loanPriceUsdWad: t.loanPriceUsdWad,
      oraclePrice: price,
      lltvWad: lltv,
      preLltvWad: preLltv,
      preLcf1Wad: lcf1,
      preLcf2Wad: lcf2,
      preLif1Wad: lif1,
      preLif2Wad: lif2,
      utilizationWad: (totalBorrowAssets * WAD) / totalSupplyAssets,
      rateAtTargetPerSecWad: rate,
      lastUpdateS: lastUpdate,
      headTimestampS: head.timestampS,
      headBlock: head.number,
      blockTimeMs: cfg.blockTimeMs,
      dexSwapFeeBps: cfg.dexSwapFeeBps,
      dexSlippageBps: cfg.dexSlippageBps,
      flashLoanFeeBps: cfg.flashLoanFeeBps,
      gasCostUsdMicro,
      optedIn: auth.value[0],
      timestampMs: recvMs,
      collateralAssets: collateral,
      borrowShares,
      totalBorrowAssets,
      totalBorrowShares,
      ...(t.exitCpmm ? { exitCpmm: t.exitCpmm } : {}),
    });
  });
  return {
    positions,
    skippedRows: skipped,
    gasPriceWei,
    meta: {
      block: head.number, markets: markets.length, skipped: skipped.length, staticCacheHits, staticCacheMisses, discoveryErrors, discoveryBacklogBlocks,
      ...(morphoIndex ? { morphoIndex } : {}), ...(tierMemory ? { tierDeferred, oracleInvalidated } : {}),
    },
  };
}

/** Deterministic offline fixtures covering READY, WATCH (IRM-accelerated), hard-breach and not-opted-in. */
export function sampleMorphoPositions(nowMs) {
  const headTs = BigInt(Math.floor(nowMs / 1000));
  const collateral = 1_000_000n * 1_000_000n; // $1M of USDC-quoted collateral, 6 decimals
  const mk = (tag, ltvWad, over = {}) => ({
    opportunityId: `sample:morpho:${tag}`,
    chain: "ethereum",
    marketId: `0x${"ab".repeat(32)}`,
    borrower: `0x${tag.padStart(40, "0")}`,
    preLiquidation: `0x${"cc".repeat(20)}`,
    collateralQuotedAssets: collateral,
    borrowedAssets: (collateral * ltvWad) / WAD,
    loanDecimals: 6,
    loanToken: `0x${"10".padStart(40, "0")}`,
    loanPriceUsdWad: WAD,
    oraclePrice: 10n ** 36n,
    lltvWad: 915n * 10n ** 15n,
    preLltvWad: 860n * 10n ** 15n,
    preLcf1Wad: 200n * 10n ** 15n,
    preLcf2Wad: WAD,
    preLif1Wad: 1_002n * 10n ** 15n,
    preLif2Wad: 1_040n * 10n ** 15n,
    utilizationWad: 950n * 10n ** 15n,
    rateAtTargetPerSecWad: (40n * 10n ** 15n) / SECONDS_PER_YEAR, // 4 % APR at target
    lastUpdateS: headTs,
    headTimestampS: headTs,
    headBlock: 24_000_000n,
    blockTimeMs: 12_000n,
    dexSwapFeeBps: 5n,
    dexSlippageBps: 10n,
    flashLoanFeeBps: 0n,
    gasCostUsdMicro: 8_000_000n,
    optedIn: true,
    timestampMs: nowMs,
    ...over,
  });
  return [
    mk("1", 880n * 10n ** 15n),
    mk("2", 859_900_000_000_000_000n),
    mk("3", 930n * 10n ** 15n),
    mk("4", 880n * 10n ** 15n, { optedIn: false }),
  ];
}

/** Per-runner Morpho state kept across cycles (tier memory for the WARM / COLD cadence). */
export function createMorphoScanState() {
  return { tierMemory: new Map() };
}

/**
 * W67-MAX post-evaluation: preLltv delta + tier on every evaluated result, multi-lender flash sizing on READY and
 * standard-liquidation candidates, sizing applied to the plan (a sized-unprofitable READY plan is vetoed; an
 * executable one carries the sized seizedAssets), and executable sized plans ordered by descending exact net.
 */
function enrichMorphoScan({ cfg, positions, results, skippedRows = [], gasPriceWei = null, morphoState = null }) {
  const tiering = cfg.tiering ?? morphoTieringConfigFromEnv({});
  const mem = morphoState?.tierMemory ?? null;
  const keyOf = (m, b) => `${String(m).toLowerCase()}:${String(b).toLowerCase()}`;
  const tiers = { HOT: 0, WARM: 0, COLD: 0 };
  results.forEach((r, i) => {
    const p = positions[i];
    if (typeof r.ltvNowWad !== "bigint") return;
    r.preLltvDelta = preLltvDelta(r, tiering);
    tiers[r.preLltvDelta.tier] += 1;
    if (mem) mem.set(keyOf(r.marketId, r.borrower), r.preLltvDelta.tier);
    if (cfg.sizing) {
      const s = sizeMorphoCandidate(p, r, cfg.sizing, { nativePriceUsdWad: cfg.nativePriceUsdWad, baseFeePerGasWei: gasPriceWei, gasUnits: cfg.gasUnits });
      if (s) r.flashSizing = s;
    }
  });
  if (mem) {
    for (const s of skippedRows) {
      if (!s.marketId) continue;
      if (s.reason === "NO_ACTIVE_POSITION") mem.set(keyOf(s.marketId, s.borrower), TIER_COLD);
      else if (s.reason !== "MARKET_TELEMETRY_INVALID") mem.delete(keyOf(s.marketId, s.borrower)); // a market glitch keeps the tier
    }
    if (mem.size > 200_000) mem.clear(); // bounded: an unknown tier simply scans every tick
  }
  const plans = results.filter((r) => r.level !== null).map((r) => {
    const plan = planPreLiquidation(r, cfg.optimizer);
    if (r.preLltvDelta) plan.preLltvDelta = r.preLltvDelta;
    if (r.flashSizing) {
      plan.flashSizing = r.flashSizing;
      // An exit route is configured (anything but NO_EXIT_ROUTE): only an executable SIZED result may send, with the
      // sized calldata and the sized net; every other status (SIZING_ERROR, NO_NATIVE_PRICE, ZERO_REPAY, ...) fails
      // the READY plan closed instead of falling back to the unsized full-repay calldata.
      if (r.executable && r.flashSizing.status !== "NO_EXIT_ROUTE") {
        const f = r.flashSizing;
        if (f.status === "SIZED" && f.executable === true && f.seizedAssets > 0n) {
          plan.calldata = ABI.preLiquidate.data([r.borrower, f.seizedAssets, 0n, "0x"]);
          plan.expectedNetProfitWei = f.expectedNetProfitWei;
          plan.expectedNetUsdMicro = f.expectedNetUsdMicro; // the sized net, never the linear full-repay estimate
          plan.priorityBidWei = f.priorityBidWei;
        } else {
          plan.wouldExecute = false;
          plan.calldata = null;
          plan.expectedNetUsdMicro = 0n;
          plan.sizingVeto = f.reason ?? f.status ?? "NOT_EXECUTABLE";
        }
      }
    }
    return plan;
  });
  const rankBy = cfg.sizing?.rankBy ?? RANK_BY_NET;
  const sized = plans.filter((p) => p.flashSizing?.executable === true).sort((a, b) => compareMorphoPriority(a, b, rankBy));
  const ordered = [...sized, ...plans.filter((p) => p.flashSizing?.executable !== true)];
  const ranking = results
    .filter((r) => r.preLltvDelta)
    .sort((a, b) => compareMorphoPriority(a, b, rankBy))
    .map((r) => ({
      opportunityId: r.opportunityId, tier: r.preLltvDelta.tier, oracleDropToPreLltvBps: r.preLltvDelta.oracleDropToPreLltvBps,
      action: r.action, expectedNetProfitWei: r.flashSizing?.executable ? r.flashSizing.expectedNetProfitWei : null,
    }));
  return { plans: ordered, ranking, tiers, sizedExecutable: sized.length };
}

export async function scanMorpho({ cfg, rpc = null, nowMs, sample = false, readFile = readJsonFile, staticCache = null, cycle = 1, morphoState = null }) {
  const base = { scanner: "morpho", results: [], plans: [], summary: {} };
  if (!cfg.enabled) return { ...base, status: "DISABLED" };
  try {
    let positions;
    let meta = {};
    let collected = {};
    if (sample) {
      positions = sampleMorphoPositions(nowMs);
      meta = { sample: true };
    } else {
      const missing = [];
      if (!cfg.rpcUrls.length) missing.push("rpcUrls");
      if (!cfg.morpho) missing.push("morpho");
      if (!cfg.targetsFile) missing.push("targetsFile");
      if (!cfg.nativePriceUsdWad) missing.push("nativePriceUsd");
      if (missing.length || !rpc) return { ...base, status: "UNCONFIGURED", summary: { missing } };
      const targets = parseTargets(readFile("MORPHO_TARGETS_FILE", cfg.targetsFile));
      collected = await collectMorpho({ cfg, rpc, nowMs, targets, staticCache, cycle, morphoState });
      ({ positions, meta } = collected);
    }
    const results = positions.map((p) => {
      try {
        return evaluatePreLiquidation(p, cfg.optimizer, nowMs);
      } catch (e) {
        // one malformed or out-of-range position never hides the others: it is reported as a fail-closed SKIP
        return { vertical: VERTICAL, opportunityId: String(p?.opportunityId ?? "unknown"), action: ACTION_SKIP, level: null, executable: false, skipReason: `INVALID_POSITION:${e?.code || "ERROR"}` };
      }
    });
    const { plans, ranking, tiers, sizedExecutable } = enrichMorphoScan({
      cfg, positions, results, skippedRows: collected.skippedRows, gasPriceWei: collected.gasPriceWei ?? null, morphoState,
    });
    const ready = results.filter((r) => r.executable).length;
    const watch = results.filter((r) => r.action === ACTION_WATCH).length;
    const standardLiquidation = results.filter((r) => r.action === ACTION_STANDARD_LIQUIDATION).length;
    return {
      ...base, status: "OK", results, plans, ranking,
      summary: { ...meta, evaluated: results.length, ready, watch, standardLiquidation, tiers, sizedExecutable },
    };
  } catch (e) {
    return { ...base, status: "ERROR", error: e?.code || "SCAN_FAILED", summary: { detail: String(e?.message ?? e).slice(0, 200) } };
  }
}

