/** All amounts are BigInt raw token units. AMM quotes model one constant-product pool, collateral in and debt out. */
import { isAddress, parseUnits, ZeroAddress } from "ethers";
import { WAD, ORACLE_PRICE_SCALE, liquidationIncentiveFactor, liquidationByShares, maxLiquidation } from "../morpho_scanner.mjs";

const BPS = 10_000n;
const MIN_HF_HALF_CLOSE = 95n * WAD / 100n;
const FLASH = new Map([["morpho", [0, 0n]], ["balancer", [1, 0n]], ["hyperlend", [2, 5n]]]);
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
    const close = percent(market.debt, hyperLendCloseFactorBps(market.hfWad, market.debt, market.dustDebt));
    const max = lastTrue(0n, close, (debt) => gross(debt) <= collateral);
    const afterFee = (seized) => {
      const bonusCollateral = seized - (seized * BPS + bonus / 2n) / bonus;
      return seized - percent(bonusCollateral, fee);
    };
    const capped = max < close ? {
      debtToRequest: max + 1n, repaidAssets: (collateral * den / num * BPS + bonus / 2n) / bonus,
      seizedAssets: afterFee(collateral),
    } : null;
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
      max, full: capped,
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
    max: byShares(maxShares).repaidAssets, full: full.mode === "seized" ? full : null,
    slope: lif * ORACLE_PRICE_SCALE, offset: 0n, factor: WAD * oraclePrice,
    at(debt) {
      const shares = min(maxShares, debt * (totalBorrowShares + 1_000_000n) / (totalBorrowAssets + 1n));
      const quote = byShares(shares);
      return quote.repaidAssets === debt ? quote : null;
    },
  };
}

function providersByFee(providers) {
  return providers.flatMap((source) => {
    const spec = FLASH.get(source.kind);
    if (!spec || !isAddress(source.provider) || source.provider === ZeroAddress || !positive(source.liquidity)) return [];
    const [flashKind, defaultFee] = spec;
    const feeBps = source.feeBps ?? defaultFee;
    if (!validBps(feeBps) || (flashKind === 0 && feeBps !== 0n)) return [];
    return [{ flashKind, feeBps, flashloanSource: source.kind, provider: source.provider.toLowerCase(), liquidity: source.liquidity }];
  }).sort((a, b) => a.feeBps === b.feeBps ? a.flashKind - b.flashKind : a.feeBps < b.feeBps ? -1 : 1);
}

/** Exact for the modeled pool and feasible repayment grid. An exhausted search returns no quote. */
export function optimizeFlashloan({ market, amm, providers = [], minDebt = 1n, baseGasCost, workLimit = 4_096 }) {
  if (!positive(minDebt) || !nonnegative(baseGasCost) || !positive(amm?.reserveIn) ||
      !positive(amm.reserveOut) || !validBps(amm.feeBps) || !Number.isSafeInteger(workLimit) || workLimit < 1) return null;
  const { reserveIn, reserveOut, feeBps } = amm;
  const swap = (inWithFee, depth) => reserveOut * inWithFee / (depth + inWithFee);
  const spotDepth = reserveIn * BPS;
  let best = null;
  function score(quote, source) {
    if (!positive(quote?.seizedAssets)) return;
    const optimalDebtToCover = quote.repaidAssets;
    const principal = source ? optimalDebtToCover : 0n;
    const fee = source ? (source.flashKind === 1 ? ceilDiv(principal * source.feeBps, BPS) : percent(principal, source.feeBps)) : 0n;
    const swapOut = swap(quote.seizedAssets * (BPS - feeBps), spotDepth);
    const netProfit = swapOut - principal - fee - baseGasCost;
    if (netProfit <= (best?.netProfit ?? 0n)) return;
    best = { ...quote, ...source, optimalDebtToCover, swapOut, netProfit, flashFee: fee, flashloanSource: source?.flashloanSource ?? null };
  }
  // Felix's stability pool and redistribution repay the trove debt. The caller receives compensation.
  if (market.protocol === "felix") {
    if (nonnegative(market.hfWad) && market.hfWad < WAD && positive(market.debt) && market.debt >= minDebt) {
      score({ repaidAssets: market.debt, seizedAssets: market.rewardCollateral }, null);
    }
    return best;
  }
  const model = liquidationModel(market);
  if (!model) return null;
  let covered = 0n;
  for (const source of providersByFee(providers)) {
    const lo = covered < minDebt ? minDebt : covered + 1n;
    const hi = min(model.max, source.liquidity);
    if (model.full?.repaidAssets >= lo && model.full.repaidAssets <= source.liquidity) score(model.full, source);
    if (source.liquidity > covered) covered = source.liquidity;
    if (lo > hi) continue;
    // Relax only rounding to get a concave upper bound, then bisect to certify integer plateaus.
    // Aave's half-up premium can fall up to half a unit below the continuous premium.
    const a = model.slope * (BPS - feeBps);
    const c = model.offset * (BPS - feeBps);
    const d = spotDepth * model.factor;
    const repayment = BPS + source.feeBps;
    const rounding = source.flashKind === 2 && source.feeBps > 0n ? BPS / 2n : 0n;
    const peak = lastTrue(lo, hi, (x) => reserveOut * d * a * BPS >= repayment * (d + a * (x - 1n) + c) * (d + a * x + c));
    const bound = (x) => {
      const input = a * x + c;
      const depth = d + input;
      return (reserveOut * input * BPS + (rounding - x * repayment) * depth) / (depth * BPS) - baseGasCost;
    };
    score(model.at(peak), source);
    const radius = model.seedRadius ?? 32n;
    for (let delta = -radius; delta <= radius && bound(peak) > (best?.netProfit ?? 0n); delta++) {
      const seed = model.seedAt ? model.seedAt(peak, delta) : peak + delta;
      if (seed >= lo && seed <= hi) score(model.at(seed), source);
    }
    const stack = [[lo, hi]];
    while (stack.length) {
      const [left, right] = stack.pop();
      if (bound(peak < left ? left : min(peak, right)) <= (best?.netProfit ?? 0n)) continue;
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
