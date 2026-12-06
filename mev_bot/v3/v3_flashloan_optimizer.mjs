/** All amounts are BigInt raw token units. AMM quotes model one constant-product pool, collateral in and debt out. */
import { isAddress, parseUnits, ZeroAddress } from "ethers";
import {
  WAD, ORACLE_PRICE_SCALE, liquidationIncentiveFactor, liquidationByShares, liquidationBySeized, maxLiquidation, toAssetsUp,
  wMulDown, wTaylorCompounded,
} from "../morpho_scanner.mjs";

const BPS = 10_000n;
const MIN_HF_HALF_CLOSE = 95n * WAD / 100n;
// kind -> [executor flashKind, default fee bps]. The executor's kinds: 0 Morpho (pull), 1 Balancer, 2 Aave V3 (pull), 3 Euler.
// "felix" is Felix-curated liquidity on the Morpho Blue singleton: the same fee-free Morpho flashLoan interface (kind 0).
const FLASH = new Map([["morpho", [0, 0n]], ["balancer", [1, 0n]], ["hyperlend", [2, 5n]], ["felix", [0, 0n]], ["euler", [3, 0n]]]);

// Aave V3.2+/V3.3 LiquidationLogic (HyperLend is an Aave V3 fork). Base currency is USD with 8 decimals.
export const AAVE_BASE_UNIT = 10n ** 8n;
export const CLOSE_FACTOR_HF_THRESHOLD = 95n * WAD / 100n;
export const MIN_BASE_MAX_CLOSE = 2_000n * AAVE_BASE_UNIT;
export const MIN_LEFTOVER_BASE = MIN_BASE_MAX_CLOSE / 2n;
// One block of accrued interest between the simulated head and inclusion: flash and approve repaid + buffer.
export const DEFAULT_REPAY_BUFFER_BPS = 2n;
export const DEFAULT_REPAY_BUFFER_MIN_WEI = 2n;
const min = (a, b) => a < b ? a : b;
const percent = (value, bps) => (value * bps + BPS / 2n) / BPS;
export const ceilDiv = (a, b) => (a + b - 1n) / b;
export const positive = (n) => typeof n === "bigint" && n > 0n;
const nonnegative = (n) => typeof n === "bigint" && n >= 0n;
const validBps = (n) => nonnegative(n) && n <= BPS;

function gcd(a, b) {
  while (b) [a, b] = [b, a % b];
  return a;
}

export function hyperLendCloseFactorBps(hfWad, debt, dustDebt) {
  if (!nonnegative(hfWad) || !positive(debt) || !nonnegative(dustDebt) || hfWad >= WAD) return 0n;
  return hfWad < MIN_HF_HALF_CLOSE || debt < dustDebt ? BPS : BPS / 2n;
}

/**
 * Aave V3.2+ maximum liquidatable debt (raw debt units) for one debt reserve, and whether it is a full close.
 * 100% when HF < 0.95 (strict: at exactly 0.95 the half close is picked, which never reverts), or when the reserve's debt
 * or the collateral reserve's value is under MIN_BASE_MAX_CLOSE; otherwise 50% of the user's total debt (V3.3, when
 * totalDebtBase is known) or of this reserve's debt (V3.2). 0n: not liquidatable / invalid input.
 */
export function aaveMaxLiquidatableDebt({ hfWad, debt, debtPriceBase, debtUnit, collateral, collateralPriceBase, collateralUnit, totalDebtBase }) {
  if (!nonnegative(hfWad) || hfWad >= WAD || ![debt, debtPriceBase, debtUnit, collateralPriceBase, collateralUnit].every(positive) ||
      !nonnegative(collateral)) return { maxDebt: 0n, full: false };
  const debtBase = debt * debtPriceBase / debtUnit;
  const collateralBase = collateral * collateralPriceBase / collateralUnit;
  if (hfWad < CLOSE_FACTOR_HF_THRESHOLD || debtBase < MIN_BASE_MAX_CLOSE || collateralBase < MIN_BASE_MAX_CLOSE) return { maxDebt: debt, full: true };
  if (positive(totalDebtBase)) {
    const halfBase = percent(totalDebtBase, BPS / 2n);
    return debtBase > halfBase ? { maxDebt: halfBase * debtUnit / debtPriceBase, full: false } : { maxDebt: debt, full: true };
  }
  return { maxDebt: percent(debt, BPS / 2n), full: false };
}

/**
 * Re-prices a V3.2 market's base-currency fields after an oracle move: each [newPrice, oldPrice] pair scales the
 * matching base price (Aave's base price is proportional to the feed price). totalDebt: [newDebtValue, oldDebtValue].
 * Markets without V3.2 base prices are returned unchanged. Throws on a non-positive pair.
 */
export function repriceBaseMarket(market, { collateral = null, debt = null, totalDebt = null } = {}) {
  if (![market?.debtPriceBase, market?.collateralPriceBase].every(positive)) return market;
  const scale = (value, pair) => {
    if (!pair) return value;
    if (!pair.every(positive)) throw new RangeError("invalid repricing pair");
    return value * pair[0] / pair[1];
  };
  return {
    ...market,
    collateralPriceBase: scale(market.collateralPriceBase, collateral),
    debtPriceBase: scale(market.debtPriceBase, debt),
    ...(positive(market.totalDebtBase) ? { totalDebtBase: scale(market.totalDebtBase, totalDebt) } : {}),
  };
}

/** Aave V3.3 MustNotLeaveDustBehind: true when (debtToCover, seized incl. protocol fee) would pass the dust check. */
export function aaveDustAllowed({ debt, collateral, debtToCover, seized, debtPriceBase, debtUnit, collateralPriceBase, collateralUnit }) {
  if (![debt, debtPriceBase, debtUnit, collateralPriceBase, collateralUnit].every(positive) ||
      ![collateral, debtToCover, seized].every(nonnegative)) return false;
  if (debtToCover > debt || seized > collateral) return false;
  if (debtToCover === debt || seized === collateral) return true;
  return (debt - debtToCover) * debtPriceBase / debtUnit >= MIN_LEFTOVER_BASE &&
    (collateral - seized) * collateralPriceBase / collateralUnit >= MIN_LEFTOVER_BASE;
}

/**
 * Flash/approve headroom over the repaid assets. Exact Morpho mode (borrowRatePerSecWad + elapsedSec, with the market
 * and quote): re-quote the same repaidShares / seizedAssets after Morpho's own _accrueInterest and take the difference.
 * Otherwise ceil(repaid x bps / 1e4). Both are floored at minWei. Unused headroom is repaid to the flash lender.
 */
export function repayBuffer(repaidAssets, { bps = DEFAULT_REPAY_BUFFER_BPS, minWei = DEFAULT_REPAY_BUFFER_MIN_WEI, borrowRatePerSecWad, elapsedSec } = {}, morpho = null) {
  if (!nonnegative(repaidAssets) || !validBps(bps) || !nonnegative(minWei)) return null;
  let buffer = ceilDiv(repaidAssets * bps, BPS);
  if (morpho && nonnegative(borrowRatePerSecWad) && nonnegative(elapsedSec)) {
    const { market, quote, lif } = morpho;
    const interest = wMulDown(market.totalBorrowAssets, wTaylorCompounded(borrowRatePerSecWad, elapsedSec));
    const accrued = { ...market, totalBorrowAssets: market.totalBorrowAssets + interest };
    const repaid = quote.mode === "seized"
      ? liquidationBySeized(quote.seizedAssets, accrued, market.oraclePrice, lif).repaidAssets
      : toAssetsUp(quote.repaidShares, accrued.totalBorrowAssets, accrued.totalBorrowShares);
    buffer = repaid > repaidAssets ? repaid - repaidAssets : 0n;
  }
  return buffer > minWei ? buffer : minWei;
}

export function morphoIncentiveWad(lltv) {
  if (!positive(lltv) || lltv > WAD) throw new RangeError("invalid Morpho LLTV");
  return liquidationIncentiveFactor(lltv);
}

function lastTrue(lo, hi, predicate) {
  while (lo < hi) {
    const mid = (lo + hi + 1n) / 2n;
    if (predicate(mid)) lo = mid;
    else hi = mid - 1n;
  }
  return lo;
}

function liquidationModel(market) {
  const { protocol, collateral } = market;
  if (!positive(collateral) || !nonnegative(market.hfWad) || market.hfWad >= WAD) return null;
  if (protocol === "hyperlend") {
    const { collateralPerDebtNumerator: num, collateralPerDebtDenominator: den, liquidationBonusBps: bonus, protocolFeeBps: fee } = market;
    if (![num, den, market.debt].every(positive) || !nonnegative(market.dustDebt) || !positive(bonus) || bonus < BPS || !validBps(fee)) return null;
    const gross = (debt) => percent(debt * num / den, bonus);
    const v32 = [market.debtPriceBase, market.debtUnit, market.collateralPriceBase, market.collateralUnit].every(positive);
    const limit = v32 ? aaveMaxLiquidatableDebt({ ...market, collateral }) : null;
    const close = v32 ? limit.maxDebt : percent(market.debt, hyperLendCloseFactorBps(market.hfWad, market.debt, market.dustDebt));
    const fits = lastTrue(0n, close, (debt) => gross(debt) <= collateral);
    let max = fits;
    const afterFee = (seized) => {
      const bonusCollateral = seized - (seized * BPS + bonus / 2n) / bonus;
      return seized - percent(bonusCollateral, fee);
    };
    const fulls = [];
    // All collateral seized: Aave caps the repayment and the dust check passes (no collateral left).
    if (fits < close) {
      fulls.push({
        debtToRequest: fits + 1n, repaidAssets: (collateral * den / num * BPS + bonus / 2n) / bonus,
        seizedAssets: afterFee(collateral),
      });
    }
    if (v32) {
      // Partial repayments must leave >= MIN_LEFTOVER_BASE of both debt and collateral; the full debt is its own candidate.
      const minLeftDebt = ceilDiv(MIN_LEFTOVER_BASE * market.debtUnit, market.debtPriceBase);
      const minLeftCollateral = ceilDiv(MIN_LEFTOVER_BASE * market.collateralUnit, market.collateralPriceBase);
      const debtRoom = market.debt > minLeftDebt ? market.debt - minLeftDebt : 0n;
      max = collateral > minLeftCollateral ? lastTrue(0n, min(fits, debtRoom), (debt) => gross(debt) <= collateral - minLeftCollateral) : 0n;
      const fullDebt = limit.full && close === market.debt && fits === close;
      if (fullDebt) {
        fulls.push({ repaidAssets: market.debt, seizedAssets: afterFee(gross(market.debt)), fullClose: true });
      } else if (fits > 0n && fits === close && gross(fits) === collateral) {
        // The capped repayment seizes exactly all collateral: no collateral is left, so the dust check passes.
        fulls.push({ repaidAssets: fits, seizedAssets: afterFee(collateral) });
      }
    }
    const effectiveBonus = bonus * (BPS - fee) + BPS * fee;
    const scale = BPS * BPS;
    const bonusPeriod = BPS / gcd(bonus, BPS);
    const period = bonusPeriod * (BPS / gcd(bonusPeriod * (bonus - BPS) / BPS * fee, BPS));
    // Net collateral rounding repeats with the bonus and protocol fee's joint period.
    let roundingOffset = scale * (fee === 0n ? 1n : 3n) / 2n;
    if (period <= 4_096n) {
      roundingOffset = 0n;
      for (let residue = 1n; residue < period; residue++) {
        const error = afterFee(percent(residue, bonus)) * scale - residue * effectiveBonus;
        if (error > roundingOffset) roundingOffset = error;
      }
    }
    return {
      max, fulls,
      slope: num * effectiveBonus, offset: den * roundingOffset, factor: den * scale,
      seedRadius: min(period, 4_096n) / 2n,
      seedAt: (peak, delta) => {
        const base = peak * num / den + delta;
        return base > 0n ? ceilDiv(base * den, num) : 0n;
      },
      at: (debt) => ({ repaidAssets: debt, seizedAssets: afterFee(gross(debt)) }),
    };
  }
  if (protocol !== "morpho") return null;
  const { borrowShares, totalBorrowShares, totalBorrowAssets, oraclePrice, lltv } = market;
  if (![borrowShares, totalBorrowShares, totalBorrowAssets, oraclePrice].every(positive) || borrowShares > totalBorrowShares) return null;
  const lif = morphoIncentiveWad(lltv);
  const byShares = (shares) => liquidationByShares(shares, market, oraclePrice, lif);
  const maxShares = lastTrue(0n, borrowShares, (shares) => byShares(shares).seizedAssets <= collateral);
  const full = maxLiquidation(market, market, oraclePrice, lif);
  return {
    max: byShares(maxShares).repaidAssets, fulls: full.mode === "seized" ? [full] : [], lif,
    slope: lif * ORACLE_PRICE_SCALE, offset: 0n, factor: WAD * oraclePrice,
    at(debt) {
      const shares = min(maxShares, debt * (totalBorrowShares + 1_000_000n) / (totalBorrowAssets + 1n));
      const quote = byShares(shares);
      return quote.repaidAssets === debt ? quote : null;
    },
  };
}

function providersByFee(providers) {
  return providers.flatMap((source, order) => {
    const spec = FLASH.get(source.kind);
    if (!spec || !isAddress(source.provider) || source.provider === ZeroAddress || !positive(source.liquidity)) return [];
    const [flashKind, defaultFee] = spec;
    const feeBps = source.feeBps ?? defaultFee;
    // Morpho pulls and Euler EVK is pushed back exactly the principal: the V3 executor cannot pay a fee on either.
    if (!validBps(feeBps) || ((flashKind === 0 || flashKind === 3) && feeBps !== 0n)) return [];
    return [{ flashKind, feeBps, flashloanSource: source.kind, provider: source.provider.toLowerCase(), liquidity: source.liquidity, order }];
  }).sort((a, b) => a.feeBps === b.feeBps ? a.order - b.order : a.feeBps < b.feeBps ? -1 : 1);
}

/** Exact flash fee in loan-token units: Balancer rounds up, Aave-style pools round half up (percentMul). */
export function flashFee(principal, { flashKind, feeBps }) {
  return flashKind === 1 ? ceilDiv(principal * feeBps, BPS) : percent(principal, feeBps);
}

// Strictly higher net profit wins; exact ties go to the lower fee (wei, then bps), then the caller's provider order.
function better(candidate, best) {
  if (!best) return candidate.netProfit > 0n;
  if (candidate.netProfit !== best.netProfit) return candidate.netProfit > best.netProfit;
  if (candidate.flashFee !== best.flashFee) return candidate.flashFee < best.flashFee;
  if ((candidate.feeBps ?? 0n) !== (best.feeBps ?? 0n)) return (candidate.feeBps ?? 0n) < (best.feeBps ?? 0n);
  return (candidate.order ?? -1) < (best.order ?? -1);
}

/**
 * Exact for the modeled pool and feasible repayment grid. An exhausted search returns no quote. Every eligible flash
 * provider is searched over the whole feasible range and the global net-profit maximum wins (see better()).
 * repayBuffer: { bps, minWei, borrowRatePerSecWad, elapsedSec } sizes the flash principal / approval above the
 * repaid assets for Morpho liquidations and Aave full closes (interest accrued until inclusion).
 */
export function optimizeFlashloan({ market, amm, providers = [], minDebt = 1n, baseGasCost, workLimit = 4_096, repayBuffer: bufferConfig = {} }) {
  if (!positive(minDebt) || !nonnegative(baseGasCost) || !positive(amm?.reserveIn) ||
      !positive(amm.reserveOut) || !validBps(amm.feeBps) || !Number.isSafeInteger(workLimit) || workLimit < 1) return null;
  const { reserveIn, reserveOut, feeBps } = amm;
  const swap = (inWithFee, depth) => reserveOut * inWithFee / (depth + inWithFee);
  const spotDepth = reserveIn * BPS;
  let best = null;
  let model = null;
  function score(quote, source) {
    if (!positive(quote?.seizedAssets)) return;
    const optimalDebtToCover = quote.repaidAssets;
    const buffered = market.protocol === "morpho" || quote.fullClose;
    const buffer = source && buffered
      ? repayBuffer(optimalDebtToCover, bufferConfig, market.protocol === "morpho" ? { market, quote, lif: model.lif } : null)
      : 0n;
    if (buffer === null) return;
    const flashAmount = source ? optimalDebtToCover + buffer : 0n;
    if (source && flashAmount > source.liquidity) return;
    const fee = source ? flashFee(flashAmount, source) : 0n;
    const swapOut = swap(quote.seizedAssets * (BPS - feeBps), spotDepth);
    const netProfit = swapOut - (source ? optimalDebtToCover : 0n) - fee - baseGasCost;
    const candidate = {
      ...quote, ...source, optimalDebtToCover, swapOut, netProfit, flashFee: fee, flashloanSource: source?.flashloanSource ?? null,
      flashAmount, repayBuffer: buffer, ...(quote.fullClose && source ? { debtToRequest: flashAmount } : {}),
    };
    if (better(candidate, best)) best = candidate;
  }
  // Felix's stability pool and redistribution repay the trove debt. The caller receives compensation.
  if (market.protocol === "felix") {
    if (nonnegative(market.hfWad) && market.hfWad < WAD && positive(market.debt) && market.debt >= minDebt) {
      score({ repaidAssets: market.debt, seizedAssets: market.rewardCollateral }, null);
    }
    return best;
  }
  model = liquidationModel(market);
  if (!model) return null;
  const exactAccrual = nonnegative(bufferConfig.borrowRatePerSecWad) && nonnegative(bufferConfig.elapsedSec);
  const bufferBps = market.protocol === "morpho" && !exactAccrual && validBps(bufferConfig.bps ?? DEFAULT_REPAY_BUFFER_BPS)
    ? bufferConfig.bps ?? DEFAULT_REPAY_BUFFER_BPS : 0n;
  // A LOWER bound of the Morpho buffer for a repayment of x, so trimming hi never drops a feasible repayment; score()
  // applies the exact flashAmount <= liquidity check. bps mode: the buffer itself. Exact accrual: repaid = toAssetsUp(s)
  // gives s / (shares + 1e6) >= (x - 1) / (assets + 1), so the re-quote grows by >= (x - 1) x interest / (assets + 1) - 1.
  const minWei = nonnegative(bufferConfig.minWei) ? bufferConfig.minWei : DEFAULT_REPAY_BUFFER_MIN_WEI;
  const interest = exactAccrual && market.protocol === "morpho"
    ? wMulDown(market.totalBorrowAssets, wTaylorCompounded(bufferConfig.borrowRatePerSecWad, bufferConfig.elapsedSec)) : 0n;
  const bufferLower = (x) => {
    const b = exactAccrual ? (x > 0n ? (x - 1n) * interest / (market.totalBorrowAssets + 1n) : 0n) - 1n : ceilDiv(x * bufferBps, BPS);
    return b > minWei ? b : minWei;
  };
  for (const source of providersByFee(providers)) {
    const lo = minDebt;
    let hi = min(model.max, source.liquidity);
    if (market.protocol === "morpho" && hi >= lo) hi = lastTrue(lo - 1n, hi, (x) => x + bufferLower(x) <= source.liquidity);
    for (const full of model.fulls) if (full.repaidAssets >= lo && full.repaidAssets <= source.liquidity) score(full, source);
    if (lo > hi) continue;
    // Relax only rounding to get a concave upper bound, then bisect to certify integer plateaus.
    // Aave's half-up premium can fall up to half a unit below the continuous premium.
    const a = model.slope * (BPS - feeBps);
    const c = model.offset * (BPS - feeBps);
    const d = spotDepth * model.factor;
    // The fee is charged on the buffered principal: a bps buffer adds at least x * bufferBps / 1e4 to it (exact-accrual
    // buffers are only known to be >= 0). Scaled by 1e8 so the bound stays an exact rational upper bound.
    const SCALE = BPS * BPS;
    const repayment = SCALE + source.feeBps * (BPS + bufferBps);
    const rounding = source.flashKind !== 1 && source.feeBps > 0n ? SCALE / 2n : 0n;
    const peak = lastTrue(lo, hi, (x) => reserveOut * d * a * SCALE >= repayment * (d + a * (x - 1n) + c) * (d + a * x + c));
    const bound = (x) => {
      const input = a * x + c;
      const depth = d + input;
      return (reserveOut * input * SCALE + (rounding - x * repayment) * depth) / (depth * SCALE) - baseGasCost;
    };
    // An interval whose bound only TIES the best can still win the tie on a lower flash fee (e.g. a half-up fee of 0
    // wei against a rounded-up 1 wei at equal bps), so it is pruned only when the best already pays no fee.
    const prune = (value) => (best && best.flashFee > 0n ? value < best.netProfit : value <= (best?.netProfit ?? 0n));
    score(model.at(peak), source);
    const radius = model.seedRadius ?? 32n;
    for (let delta = -radius; delta <= radius && !prune(bound(peak)); delta++) {
      const seed = model.seedAt ? model.seedAt(peak, delta) : peak + delta;
      if (seed >= lo && seed <= hi) score(model.at(seed), source);
    }
    const stack = [[lo, hi]];
    while (stack.length) {
      const [left, right] = stack.pop();
      if (prune(bound(peak < left ? left : min(peak, right)))) continue;
      if (--workLimit < 0) return null;
      const mid = (left + right) / 2n;
      score(model.at(mid), source);
      if (left < mid) stack.push([left, mid - 1n]);
      if (mid < right) stack.push([mid + 1n, right]);
    }
  }
  return best;
}

/** Compare net profits in native wei across debt assets. Insertion order breaks exact ties. */
export function rankFlashloans(opportunities) {
  return opportunities.flatMap((opportunity, index) => {
    const { profitUnit, profitUnitWei } = opportunity;
    if (!positive(profitUnit) || !positive(profitUnitWei)) return [];
    const quote = optimizeFlashloan(opportunity);
    return quote ? [{ ...quote, index, netProfitWei: quote.netProfit * profitUnitWei / profitUnit }] : [];
  }).sort((a, b) => a.netProfitWei === b.netProfitWei ? a.index - b.index : a.netProfitWei > b.netProfitWei ? -1 : 1);
}

export function priorityBid({ profitBeforeTipWei, gasLimit, baseFeeWei, nativeUsdWad, minNetProfitWei, env = process.env }) {
  if (![profitBeforeTipWei, gasLimit, nativeUsdWad, minNetProfitWei].every(positive) ||
      !nonnegative(baseFeeWei) || profitBeforeTipWei <= minNetProfitWei) return null;
  const gasMax = env.APEX_MAX_GAS_GWEI ?? "500";
  const usdMax = env.APEX_MAX_PRIORITY_SPEND_USD ?? "250";
  if (typeof gasMax !== "string" || typeof usdMax !== "string" ||
      !/^\d+(?:\.\d{1,9})?$/.test(gasMax) || !/^\d+(?:\.\d{1,18})?$/.test(usdMax)) return null;
  const gasCap = parseUnits(gasMax, 9);
  const usdCap = parseUnits(usdMax, 18);
  if (gasCap === 0n || gasCap < baseFeeWei) return null;
  const share = profitBeforeTipWei * nativeUsdWad >= 50n * WAD * WAD ? 7_000n : 3_000n;
  const shareCap = profitBeforeTipWei * min(share, 8_500n) / BPS;
  const floorCap = profitBeforeTipWei - minNetProfitWei - 1n;
  const spendCap = min(min(shareCap, floorCap), usdCap * WAD / nativeUsdWad);
  const priorityBidWei = min(spendCap / gasLimit, gasCap - baseFeeWei);
  return { priorityBidWei, maxFeePerGasWei: baseFeeWei + priorityBidWei };
}
