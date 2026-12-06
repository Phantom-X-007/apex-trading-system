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
  splitList, parseFlag01, rawToUsdMicro, toQuantity,
} from "./rpc_and_safety.mjs";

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
  }));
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
      alertHorizonBlocks: reqInt("MORPHO_ALERT_HORIZON_BLOCKS", Number(env.MORPHO_ALERT_HORIZON_BLOCKS || 7_200), { min: 1 }),
    },
  };
}

/** Optional: borrowers that opened or grew a loan in the last N blocks, from Borrow logs (bounded inclusive window). */
export async function discoverBorrowers({ rpc, morpho, marketId, fromBlock, toBlock }) {
  if (toBlock < fromBlock || toBlock - fromBlock + 1n > BigInt(MORPHO_DISCOVERY_MAX_BLOCKS)) throw new SafetyError("INVALID_INPUT", "log window must be 1..10000 blocks");
  const logs = await rpc.call("eth_getLogs", [{ address: morpho, fromBlock: toQuantity(fromBlock), toBlock: toQuantity(toBlock), topics: [eventTopic(BORROW_EVENT_SIG), marketId] }]);
  if (!Array.isArray(logs)) throw new SafetyError("RPC_MALFORMED", "eth_getLogs did not return an array");
  const out = new Set();
  for (const l of logs) {
    const t = l?.topics;
    if (!Array.isArray(t) || t.length < 4 || !/^0x[0-9a-fA-F]{64}$/.test(t[2])) throw new SafetyError("RPC_MALFORMED", "Borrow log has no onBehalf topic");
    out.add(`0x${t[2].slice(26)}`.toLowerCase());
  }
  return [...out];
}

const LOG_RANGE_LIMIT_RE = /block range|max(?:imum)?\s*(?:block|range|results)|exceeds?\s*(?:max|limit|block)|too many|range\s*(?:is\s*)?too\s*(?:large|wide)|more than \d[\d,]* blocks|query returned more/i;
const MORPHO_DISCOVERY_MIN_FALLBACK_BLOCKS = 500n;
const MORPHO_DISCOVERY_MAX_HALVINGS = 4;

async function discoverMarketBorrowersBounded({ rpc, morpho, marketId, headNumber, maxBlocks }) {
  let win = BigInt(maxBlocks);
  let lastErr = null;
  for (let attempt = 0; attempt <= MORPHO_DISCOVERY_MAX_HALVINGS; attempt++) {
    const span = win > 0n ? win - 1n : 0n;
    const fromBlock = headNumber > span ? headNumber - span : 0n;
    try {
      return await discoverBorrowers({ rpc, morpho, marketId, fromBlock, toBlock: headNumber });
    } catch (e) {
      lastErr = e;
      const msg = String(e?.message ?? e);
      if (attempt < MORPHO_DISCOVERY_MAX_HALVINGS && win > MORPHO_DISCOVERY_MIN_FALLBACK_BLOCKS && LOG_RANGE_LIMIT_RE.test(msg)) {
        const nextWin = win / 2n;
        win = nextWin < MORPHO_DISCOVERY_MIN_FALLBACK_BLOCKS ? MORPHO_DISCOVERY_MIN_FALLBACK_BLOCKS : nextWin;
        continue;
      }
      throw lastErr;
    }
  }
  throw lastErr;
}

/** Read market, position, opt-in and PreLiquidation params for every target in two pinned-block multicalls. */
export async function collectMorpho({ cfg, rpc, nowMs, targets: inputTargets, staticCache = null }) {
  let targets = inputTargets;
  const [head, gasPriceWei] = await Promise.all([getHead(rpc), getGasPriceWei(rpc)]);
  const lag = BigInt(Math.floor(nowMs / 1000)) - head.timestampS;
  if (lag > BigInt(cfg.maxHeadLagS)) throw new SafetyError("STALE_HEAD", `head is ${lag}s behind the PC clock`);
  if (lag < -30n) throw new SafetyError("FUTURE_HEAD", "head timestamp is ahead of the PC clock by more than 30s");
  const blockTag = toQuantity(head.number);
  const gasCostUsdMicro = (cfg.gasUnits * gasPriceWei * cfg.nativePriceUsdWad) / (WAD * 10n ** 12n);

  const discoveryErrors = [];
  if (cfg.discoveryBlocks > 0) {
    // Borrow-log discovery (on by default, bounded): borrowers of markets we already know a PreLiquidation contract for.
    // Isolated per market so an eth_getLogs failure or provider range cap never drops evaluation of known targets.
    const known = new Set(targets.map((t) => `${t.marketId}:${t.borrower}`));
    const byMarket = new Map();
    for (const t of targets) if (!byMarket.has(t.marketId)) byMarket.set(t.marketId, t);
    const extra = [];
    for (const [marketId, tmpl] of byMarket) {
      try {
        const found = await discoverMarketBorrowersBounded({
          rpc,
          morpho: cfg.morpho,
          marketId,
          headNumber: head.number,
          maxBlocks: cfg.discoveryBlocks,
        });
        for (const borrower of found) {
          if (!known.has(`${marketId}:${borrower}`)) extra.push({ marketId, borrower, preLiquidation: tmpl.preLiquidation, loanPriceUsdWad: tmpl.loanPriceUsdWad });
        }
      } catch (e) {
        discoveryErrors.push({ marketId, code: e?.code || "DISCOVERY_FAILED", detail: String(e?.message ?? e).slice(0, 120) });
      }
    }
    targets = [...targets, ...extra].slice(0, 2000);
  }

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
    const [loanToken, , oracle, irm] = info.params;
    const rateIdx = s2.length;
    s2.push({ target: irm, fn: ABI.rateAtTarget, args: [id] });
    const priceIdx = s2.length;
    s2.push({ target: oracle, fn: ABI.oraclePrice, args: [] });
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
    s2Index.set(id, { rateIdx, priceIdx, decIdx, decKey });
  }
  const r2 = await callMany(rpc, s2, { blockTag });
  const recvMs = nowMs; // receipt clock

  const positions = [];
  const skipped = [];
  targets.forEach((t, i) => {
    const { posIdx, authIdx } = targetCallIdx[i];
    const pos = r1[posIdx];
    const auth = r1[authIdx];
    const preVal = preLiqValues.get(t.preLiquidation);
    const info = marketInfo.get(t.marketId);
    const k = s2Index.get(t.marketId);
    if (!pos.ok || !auth.ok || !preVal || !info || !k || !r2[k.rateIdx].ok || !r2[k.priceIdx].ok) {
      skipped.push({ borrower: t.borrower, reason: "READ_FAILED" });
      return;
    }
    let decimals = cachedLoanDec.get(t.marketId);
    if (decimals === undefined) {
      if (k.decIdx < 0 || !r2[k.decIdx].ok) {
        skipped.push({ borrower: t.borrower, reason: "READ_FAILED" });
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
    const price = r2[k.priceIdx].value[0];
    if (totalSupplyAssets <= 0n || borrowShares <= 0n || collateral <= 0n || price <= 0n || rate <= 0n) {
      skipped.push({ borrower: t.borrower, reason: "NO_ACTIVE_POSITION" });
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
    });
  });
  return { positions, meta: { block: head.number, markets: markets.length, skipped: skipped.length, staticCacheHits, staticCacheMisses, discoveryErrors } };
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

export async function scanMorpho({ cfg, rpc = null, nowMs, sample = false, readFile = readJsonFile, staticCache = null }) {
  const base = { scanner: "morpho", results: [], plans: [], summary: {} };
  if (!cfg.enabled) return { ...base, status: "DISABLED" };
  try {
    let positions;
    let meta = {};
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
      ({ positions, meta } = await collectMorpho({ cfg, rpc, nowMs, targets, staticCache }));
    }
    const results = positions.map((p) => {
      try {
        return evaluatePreLiquidation(p, cfg.optimizer, nowMs);
      } catch (e) {
        // one malformed or out-of-range position never hides the others: it is reported as a fail-closed SKIP
        return { vertical: VERTICAL, opportunityId: String(p?.opportunityId ?? "unknown"), action: ACTION_SKIP, level: null, executable: false, skipReason: `INVALID_POSITION:${e?.code || "ERROR"}` };
      }
    });
    const plans = results.filter((r) => r.level !== null).map((r) => planPreLiquidation(r, cfg.optimizer));
    const ready = results.filter((r) => r.executable).length;
    const watch = results.filter((r) => r.action === ACTION_WATCH).length;
    const standardLiquidation = results.filter((r) => r.action === ACTION_STANDARD_LIQUIDATION).length;
    return { ...base, status: "OK", results, plans, summary: { ...meta, evaluated: results.length, ready, watch, standardLiquidation } };
  } catch (e) {
    return { ...base, status: "ERROR", error: e?.code || "SCAN_FAILED", summary: { detail: String(e?.message ?? e).slice(0, 200) } };
  }
}

