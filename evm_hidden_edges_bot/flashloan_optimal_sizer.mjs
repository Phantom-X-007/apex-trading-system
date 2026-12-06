/**
 * APEX W67 — exact-BigInt optimal zero-collateral flash-loan liquidation sizer (pure math: it never signs or sends).
 *
 * One flash-loaned repay r (loan-token raw units) buys seize(r) collateral; all of it is sold on one AMM route back into
 * the loan token and the flash loan is repaid with its fee. On a deep pool repaying the whole close-factor maximum is
 * best; on a thin pool the price impact of selling everything eats the liquidation bonus and a smaller repay nets more.
 *
 *   seize(r)  oracle_lif   (Morpho Blue liquidate, Morpho PreLiquidation; incentive = LIF or preLIF):
 *                 floor( floor(r * incentiveWad / WAD) * ORACLE_PRICE_SCALE / collateralPrice )
 *             linear_yield (Euler V2, from checkLiquidation's maxRepay / maxYield): floor(r * maxYield / maxRepay)
 *   out(x)    cpmm:  floor( x * (B - f) * Rout / (Rin * B + x * (B - f)) )     B = 10 000, f = pool fee bps
 *             quote: the caller's exact integer quote(x) for a multi-hop route (must be non-decreasing in x)
 *   fee(r)    ceil(r * flashFeeBps / B): 0 for morpho_blue, balancer_v2 and uniswap_v4
 *   gross(r)  out(seize(r)) - r - fee(r)                                  loan raw units, may be negative
 *   net(r)    toWei(gross(r)) - gasUnits * baseFeePerGasWei               floor for a gain, ceil for a loss
 *
 * Feasible repay: [minRepayAssets, maxSeizableRepay] with maxSeizableRepay = min(close-factor maximum (for Euler V2
 * also checkLiquidation's maxRepay), the largest r whose seize(r) fits the borrower's collateral (0 when there is
 * none), the flash source's liquidity). Selling zero collateral returns zero (a quote route is never asked about 0),
 * and a plan whose best repay seizes nothing fails closed (ZERO_SEIZE).
 *
 * Search. For cpmm, gross(r) without floors is G(r) = a r / (c + g r) - m r, strictly concave, so an integer ternary
 * search comparing exact fractions (cross-multiplied BigInt, no float) returns its exact integer argmax r_t; the
 * continuous optimum r* = (isqrt(a c / m) - c) / g is computed as a cross-check. The repay returned is the best
 * executable (floored) net among {r_t - 16 .. r_t + 16, r*, r* + 1, minRepay, maxSeizableRepay}, ties -> smaller repay.
 * Guarantees: r_t is the exact argmax of the unfloored objective. Floors only lower the objective, and by less than
 * D = (collateral lost to the seize floors, under SCALE / price + 1 raw units) * max pool slope + 2 raw loan units, so
 * the executable net is less than D (rounding dust) below the best floored repay. maxSeizableRepay is always probed,
 * so the result never nets less than the naive full repay.
 * A quote route runs the same ternary on its integer outputs with the same probes; if any probed quote decreases as
 * amountIn grows the plan fails closed (QUOTE_NOT_MONOTONE).
 *
 * Priority fee: a share of the profit, bounded by an absolute per-transaction cap (never a per-gas gwei cap):
 *   priorityFeeWei = min(maxPriorityCapWei, floor(netProfitWei * bidShareBps / 10 000))     0 when netProfitWei <= 0
 *   maxPriorityFeePerGasWei = floor(priorityFeeWei / gasUnits);  tipPaidWei = that * gasUnits (<= priorityFeeWei)
 * net - priorityFeeWei is non-decreasing in net (bidShareBps <= 10 000), so the surplus-maximizing repay is also the one
 * that keeps the most after the bid. A loss of any size bids exactly 0 (the naive comparison never throws on it).
 *
 * Every amount is a BigInt; a JS number on the money path is refused (INVALID_INPUT).
 */
import {
  BPS, BROADCAST_CAPABLE, MAX_SANE, SafetyError, WAD, mulDivCeil, reqBig, reqBps, reqId, reqInt, reqPos,
} from "./rpc_and_safety.mjs";

export const SIZER_SCHEMA = "apex.flashloan_optimal_sizer.v1";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const ORACLE_PRICE_SCALE = 10n ** 36n;
export const MORPHO_MAX_LIQUIDATION_INCENTIVE_FACTOR_WAD = 1_150_000_000_000_000_000n; // 1.15
export const MORPHO_LIQUIDATION_CURSOR_WAD = 300_000_000_000_000_000n; // 0.30
/** Zero-fee flash sources; a source with any other name must state its own feeBps. */
export const ZERO_FEE_FLASH_SOURCES = Object.freeze({ morpho_blue: 0n, balancer_v2: 0n, uniswap_v4: 0n });
export const KINDS = Object.freeze({ morpho_preliq: "oracle_lif", morpho_blue: "oracle_lif", euler_v2: "linear_yield" });
export const PROBE_WINDOW = 16n;
export const MAX_TERNARY_ITERATIONS = 512;
export const MAX_QUOTE_CALLS = 4_096;
export const MAX_FLASH_SOURCES = 8;

const MAX_AMOUNT = MAX_SANE;
const MAX_GAS_UNITS = 30_000_000n;

/** Morpho Blue: min(1.15, 1 / (1 - 0.3 * (1 - lltv))) in WAD, rounded down exactly as the contract does. */
export function morphoBlueLiquidationIncentiveFactorWad(lltvWad) {
  reqBig("lltvWad", lltvWad, { min: 0n, max: WAD - 1n });
  const denom = WAD - (MORPHO_LIQUIDATION_CURSOR_WAD * (WAD - lltvWad)) / WAD;
  const lif = (WAD * WAD) / denom;
  return lif < MORPHO_MAX_LIQUIDATION_INCENTIVE_FACTOR_WAD ? lif : MORPHO_MAX_LIQUIDATION_INCENTIVE_FACTOR_WAD;
}

/** floor(sqrt(n)) by Newton's method from above, BigInt only. */
export function isqrt(n) {
  if (typeof n !== "bigint" || n < 0n) throw new SafetyError("INVALID_INPUT", "isqrt needs a non-negative BigInt");
  if (n < 2n) return n;
  let x = 1n << ((BigInt(n.toString(2).length) + 1n) / 2n);
  for (;;) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

/** The bid on already-validated inputs. A loss (net <= 0) bids exactly 0, whatever its size. */
function bidOf(netProfitWei, bidShareBps, maxPriorityCapWei, gasUnits) {
  if (netProfitWei <= 0n) return { priorityFeeWei: 0n, maxPriorityFeePerGasWei: 0n, tipPaidWei: 0n, netAfterTipWei: netProfitWei, capped: false };
  const share = (netProfitWei * bidShareBps) / BPS;
  const priorityFeeWei = share < maxPriorityCapWei ? share : maxPriorityCapWei;
  const maxPriorityFeePerGasWei = priorityFeeWei / gasUnits;
  const tipPaidWei = maxPriorityFeePerGasWei * gasUnits;
  return { priorityFeeWei, maxPriorityFeePerGasWei, tipPaidWei, netAfterTipWei: netProfitWei - tipPaidWei, capped: share > maxPriorityCapWei };
}

/** Profit-share bid bounded by an absolute per-transaction cap. */
export function profitSharePriorityFee({ netProfitWei, bidShareBps, maxPriorityCapWei, gasUnits }) {
  reqBig("netProfitWei", netProfitWei, { min: -MAX_AMOUNT, max: MAX_AMOUNT });
  reqBps("bidShareBps", bidShareBps, { max: BPS });
  reqBig("maxPriorityCapWei", maxPriorityCapWei);
  reqPos("gasUnits", gasUnits, MAX_GAS_UNITS);
  return bidOf(netProfitWei, bidShareBps, maxPriorityCapWei, gasUnits);
}

/** Loan raw units -> wei: floor for a gain, ceil of the magnitude for a loss (never flatters a loss). */
export function loanRawToWei(raw, decimals, priceNativeWad) {
  const scale = 10n ** BigInt(decimals);
  return raw >= 0n ? (raw * priceNativeWad) / scale : -mulDivCeil(-raw, priceNativeWad, scale);
}

function weiToUsdMicro(wei, nativePriceUsdWad) {
  const d = 10n ** 30n; // wei -> native (1e18) and USD WAD -> USD micro (1e12)
  return wei >= 0n ? (wei * nativePriceUsdWad) / d : -mulDivCeil(-wei, nativePriceUsdWad, d);
}

// ---------------------------------------------------------------------------------------------------------------
// Model construction (all validation happens here, before any search)
// ---------------------------------------------------------------------------------------------------------------
function buildSeize(kind, seize) {
  const model = KINDS[kind];
  if (!model) throw new SafetyError("INVALID_INPUT", `kind must be one of ${Object.keys(KINDS).join(", ")}`);
  if (!seize || seize.model !== model) throw new SafetyError("INVALID_INPUT", `${kind} needs seize.model "${model}"`);
  if (model === "oracle_lif") {
    const inc = reqBig("seize.incentiveFactorWad", seize.incentiveFactorWad, { min: WAD, max: 2n * WAD });
    const price = reqPos("seize.collateralPrice", seize.collateralPrice);
    return { model, at: (r) => (((r * inc) / WAD) * ORACLE_PRICE_SCALE) / price, kNum: inc * ORACLE_PRICE_SCALE, kDen: WAD * price };
  }
  const mr = reqPos("seize.maxRepay", seize.maxRepay, MAX_AMOUNT);
  const my = reqPos("seize.maxYield", seize.maxYield, MAX_AMOUNT);
  // checkLiquidation's maxRepay is also a hard ceiling on the repay itself (protocolMaxRepay)
  return { model, at: (r) => (r * my) / mr, kNum: my, kDen: mr, protocolMaxRepay: mr };
}

function buildAmm(amm, stats) {
  if (amm?.model === "cpmm") {
    const rin = reqPos("amm.reserveIn", amm.reserveIn, MAX_AMOUNT);
    const rout = reqPos("amm.reserveOut", amm.reserveOut, MAX_AMOUNT);
    const g = BPS - reqBps("amm.feeBps", amm.feeBps);
    return { model: "cpmm", rin, rout, g, out: (x) => (x === 0n ? 0n : (x * g * rout) / (rin * BPS + x * g)), probes: null };
  }
  if (amm?.model === "quote") {
    if (typeof amm.quote !== "function") throw new SafetyError("INVALID_INPUT", "amm.quote must be a function(amountIn: bigint): bigint");
    const memo = new Map();
    const out = (x) => {
      if (x === 0n) return 0n; // selling nothing returns nothing, whatever the route quotes
      const hit = memo.get(x);
      if (hit !== undefined) return hit;
      if (memo.size >= MAX_QUOTE_CALLS) throw new SafetyError("SEARCH_BUDGET_EXCEEDED", `more than ${MAX_QUOTE_CALLS} quotes`);
      let q;
      try {
        q = amm.quote(x);
      } catch (e) {
        throw new SafetyError("QUOTE_FAILED", e?.message || "quote threw");
      }
      if (typeof q !== "bigint" || q < 0n || q > MAX_AMOUNT) throw new SafetyError("QUOTE_FAILED", "quote must return a non-negative BigInt");
      stats.quoteCalls += 1;
      memo.set(x, q);
      return q;
    };
    return { model: "quote", out, probes: memo };
  }
  throw new SafetyError("INVALID_INPUT", 'amm.model must be "cpmm" or "quote"');
}

function buildSources(list) {
  if (!Array.isArray(list) || list.length === 0 || list.length > MAX_FLASH_SOURCES) {
    throw new SafetyError("INVALID_INPUT", `flashSources must hold 1..${MAX_FLASH_SOURCES} sources`);
  }
  return list.map((s, i) => {
    const name = reqId(`flashSources[${i}].name`, s?.name);
    const known = Object.prototype.hasOwnProperty.call(ZERO_FEE_FLASH_SOURCES, name) ? ZERO_FEE_FLASH_SOURCES[name] : undefined;
    const raw = s.feeBps ?? known;
    if (raw === undefined) throw new SafetyError("INVALID_INPUT", `flash source ${name} is not a known zero-fee source: state its feeBps`);
    return {
      name,
      feeBps: reqBps(`flashSources[${i}].feeBps`, raw),
      maxAssets: s.maxAssets == null ? null : reqPos(`flashSources[${i}].maxAssets`, s.maxAssets, MAX_AMOUNT),
    };
  });
}

/** Largest r in [0, maxRepay] with seize(r) <= collateral (seize is non-decreasing); 0 when there is no collateral. */
function collateralCapRepay(seize, maxRepay, collateral) {
  if (collateral === 0n) return 0n;
  if (seize.at(maxRepay) <= collateral) return maxRepay;
  let lo = 0n;
  let hi = maxRepay; // seize(lo) <= collateral < seize(hi)
  while (hi - lo > 1n) {
    const mid = (lo + hi) / 2n;
    if (seize.at(mid) <= collateral) lo = mid;
    else hi = mid;
  }
  return lo;
}

// ---------------------------------------------------------------------------------------------------------------
// Search
// ---------------------------------------------------------------------------------------------------------------
/** Integer ternary search for a unimodal objective given cmp(a, b) = sign(f(a) - f(b)). Ties keep the smaller point. */
export function ternaryArgmax(lo, hi, cmp) {
  let iterations = 0;
  while (hi - lo > 2n) {
    if (++iterations > MAX_TERNARY_ITERATIONS) throw new SafetyError("SEARCH_NOT_CONVERGED", "ternary search exceeded its iteration bound");
    const third = (hi - lo) / 3n;
    const m1 = lo + third;
    const m2 = hi - third;
    const c = cmp(m1, m2);
    if (c < 0) lo = m1 + 1n;
    else if (c > 0) hi = m2 - 1n;
    else {
      lo = m1;
      hi = m2;
    }
  }
  let best = lo;
  for (let r = lo + 1n; r <= hi; r++) if (cmp(r, best) > 0) best = r;
  return { argmax: best, iterations };
}

/** Exact rational cpmm gross(r) without floors, as { num, den } with den > 0. */
function cpmmRational(r, amm, seize, flashFeeBps) {
  const d1 = BPS * amm.rin * seize.kDen + amm.g * r * seize.kNum;
  return { num: amm.g * r * seize.kNum * amm.rout * BPS - r * (BPS + flashFeeBps) * d1, den: BPS * d1 };
}

/** Continuous optimum of the unfloored cpmm objective, floored to an integer (cross-check and extra probe). */
export function cpmmContinuousOptimumRepay(amm, seize, flashFeeBps) {
  const a = amm.g * seize.kNum * amm.rout;
  const c = BPS * amm.rin * seize.kDen;
  const g = amm.g * seize.kNum;
  const root = isqrt((a * c * BPS) / (BPS + flashFeeBps));
  return root <= c ? 0n : (root - c) / g;
}

function evaluate(r, ctx, src) {
  const seized = ctx.seize.at(r);
  const out = seized === 0n ? 0n : ctx.amm.out(seized);
  const fee = mulDivCeil(r, src.feeBps, BPS);
  const gross = out - r - fee;
  const grossWei = loanRawToWei(gross, ctx.decimals, ctx.priceNativeWad);
  ctx.stats.evaluations += 1;
  return {
    repayAssets: r,
    seizedCollateralAssets: seized,
    swapOutAssets: out,
    flashFeeAssets: fee,
    grossProfitAssets: gross,
    grossProfitWei: grossWei,
    netProfitWei: grossWei - ctx.baseGasCostWei,
  };
}

function searchSource(ctx, src, lo, hi) {
  const memo = new Map();
  const at = (r) => {
    let e = memo.get(r);
    if (!e) {
      e = evaluate(r, ctx, src);
      memo.set(r, e);
    }
    return e;
  };
  let t;
  let continuous = null;
  if (ctx.amm.model === "cpmm") {
    t = ternaryArgmax(lo, hi, (a, b) => {
      const fa = cpmmRational(a, ctx.amm, ctx.seize, src.feeBps);
      const fb = cpmmRational(b, ctx.amm, ctx.seize, src.feeBps);
      const d = fa.num * fb.den - fb.num * fa.den;
      return d < 0n ? -1 : d > 0n ? 1 : 0;
    });
    continuous = cpmmContinuousOptimumRepay(ctx.amm, ctx.seize, src.feeBps);
  } else {
    t = ternaryArgmax(lo, hi, (a, b) => {
      const d = at(a).grossProfitAssets - at(b).grossProfitAssets;
      return d < 0n ? -1 : d > 0n ? 1 : 0;
    });
  }
  const probes = new Set([lo, hi]);
  for (let r = t.argmax - PROBE_WINDOW; r <= t.argmax + PROBE_WINDOW; r++) if (r >= lo && r <= hi) probes.add(r);
  if (continuous !== null) for (const r of [continuous, continuous + 1n]) if (r >= lo && r <= hi) probes.add(r);
  let best = null;
  for (const r of [...probes].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))) {
    const e = at(r);
    if (best === null || e.netProfitWei > best.netProfitWei) best = e;
  }
  ctx.stats.iterations += t.iterations;
  return { best, naive: at(hi), argmax: t.argmax, continuous };
}

function assertQuoteMonotone(memo) {
  const pts = [...memo.entries()].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  for (let i = 1; i < pts.length; i++) {
    if (pts[i][1] < pts[i - 1][1]) throw new SafetyError("QUOTE_NOT_MONOTONE", "a larger amountIn was quoted a smaller amountOut");
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Public entry
// ---------------------------------------------------------------------------------------------------------------
/**
 * Size one zero-capital flash-loan liquidation. Invalid input throws INVALID_INPUT; a quote that throws or is not
 * monotone, an infeasible range or a loss returns executable:false with a reason (fail closed, nothing to send).
 */
export function planFlashloanLiquidation(p = {}) {
  const kind = String(p.kind ?? "");
  const seize = buildSeize(kind, p.seize);
  const stats = { evaluations: 0, iterations: 0, quoteCalls: 0 };
  const amm = buildAmm(p.amm, stats);
  const sources = buildSources(p.flashSources);
  const maxRepay = reqPos("maxRepayAssets", p.maxRepayAssets, MAX_AMOUNT);
  const minRepay = reqPos("minRepayAssets", p.minRepayAssets ?? 1n, MAX_AMOUNT);
  const collateral = reqBig("collateralAssets", p.collateralAssets, { min: 0n, max: MAX_AMOUNT });
  const decimals = reqInt("loanToken.decimals", p.loanToken?.decimals, { min: 0, max: 36 });
  const priceNativeWad = reqPos("loanToken.priceNativeWad", p.loanToken?.priceNativeWad, MAX_AMOUNT);
  const gasUnits = reqPos("gasUnits", p.gasUnits, MAX_GAS_UNITS);
  const baseFeePerGasWei = reqBig("baseFeePerGasWei", p.baseFeePerGasWei, { min: 0n, max: 10n ** 15n });
  const bidShareBps = reqBps("bidShareBps", p.bidShareBps ?? 5_000n, { max: BPS });
  const maxPriorityCapWei = reqBig("maxPriorityCapWei", p.maxPriorityCapWei);
  const minNetProfitWei = reqBig("minNetProfitWei", p.minNetProfitWei ?? 1n, { min: 0n });
  const nativePriceUsdWad = p.nativePriceUsdWad == null ? null : reqPos("nativePriceUsdWad", p.nativePriceUsdWad, MAX_AMOUNT);
  const ctx = { seize, amm, decimals, priceNativeWad, baseGasCostWei: gasUnits * baseFeePerGasWei, stats };

  // Euler V2: checkLiquidation's maxRepay caps the repay itself, whatever maxRepayAssets the caller passed.
  const protocolMax = seize.protocolMaxRepay ?? null;
  const effMax = protocolMax !== null && protocolMax < maxRepay ? protocolMax : maxRepay;
  const collCap = collateralCapRepay(seize, effMax, collateral);
  const base = {
    schema: SIZER_SCHEMA,
    kind,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    bounds: {
      minRepayAssets: minRepay, maxRepayAssets: maxRepay, protocolMaxRepayAssets: protocolMax, effectiveMaxRepayAssets: effMax,
      collateralCapRepayAssets: collCap,
    },
    baseGasCostWei: ctx.baseGasCostWei,
    search: { method: amm.model === "cpmm" ? "rational_ternary" : "integer_ternary", ...stats },
  };
  const refuse = (reason, extra = {}) => ({ ...base, ...extra, executable: false, reason, optimalRepayAssets: 0n, priorityFeeWei: 0n, maxPriorityFeePerGasWei: 0n, tipPaidWei: 0n });

  let chosen = null;
  try {
    for (const src of sources) {
      let hi = collCap < effMax ? collCap : effMax;
      if (src.maxAssets !== null && src.maxAssets < hi) hi = src.maxAssets;
      if (hi < minRepay) continue;
      const r = searchSource(ctx, src, minRepay, hi);
      if (chosen === null || r.best.netProfitWei > chosen.best.netProfitWei) chosen = { ...r, src, hi };
    }
    if (amm.probes) assertQuoteMonotone(amm.probes);
  } catch (e) {
    if (e instanceof SafetyError && (e.code === "QUOTE_FAILED" || e.code === "QUOTE_NOT_MONOTONE" || e.code === "SEARCH_BUDGET_EXCEEDED")) {
      return refuse(e.code, { search: { ...base.search, ...stats }, error: e.message.slice(0, 160) });
    }
    throw e;
  }
  base.search = { ...base.search, ...stats };
  if (chosen === null) return refuse("NO_FEASIBLE_REPAY");

  const { best, naive, src } = chosen;
  // Inputs were validated above; bidOf never range-checks the net, so an extreme naive loss simply bids 0.
  const bid = bidOf(best.netProfitWei, bidShareBps, maxPriorityCapWei, gasUnits);
  const naiveBid = bidOf(naive.netProfitWei, bidShareBps, maxPriorityCapWei, gasUnits);
  let reason = null;
  if (best.seizedCollateralAssets === 0n) reason = "ZERO_SEIZE"; // nothing seized: never a liquidation worth sending
  else if (best.netProfitWei <= 0n) reason = "NOT_PROFITABLE";
  else if (bid.netAfterTipWei < minNetProfitWei) reason = "BELOW_MIN_NET_PROFIT";
  const executable = reason === null;
  return {
    ...base,
    executable,
    reason,
    flashSource: src.name,
    flashFeeBps: src.feeBps,
    bounds: { ...base.bounds, flashLiquidityAssets: src.maxAssets, maxSeizableRepayAssets: chosen.hi },
    optimalRepayAssets: best.repayAssets,
    seizedCollateralAssets: best.seizedCollateralAssets,
    swapOutAssets: best.swapOutAssets,
    flashFeeAssets: best.flashFeeAssets,
    grossProfitAssets: best.grossProfitAssets,
    grossProfitWei: best.grossProfitWei,
    netProfitWei: best.netProfitWei,
    priorityFeeWei: executable ? bid.priorityFeeWei : 0n,
    maxPriorityFeePerGasWei: executable ? bid.maxPriorityFeePerGasWei : 0n,
    tipPaidWei: executable ? bid.tipPaidWei : 0n,
    priorityFeeCapped: bid.capped,
    netAfterTipWei: bid.netAfterTipWei,
    netAfterTipUsdMicro: nativePriceUsdWad === null ? null : weiToUsdMicro(bid.netAfterTipWei, nativePriceUsdWad),
    naive: {
      repayAssets: naive.repayAssets,
      seizedCollateralAssets: naive.seizedCollateralAssets,
      swapOutAssets: naive.swapOutAssets,
      grossProfitAssets: naive.grossProfitAssets,
      netProfitWei: naive.netProfitWei,
      netAfterTipWei: naiveBid.netAfterTipWei,
    },
    improvementWei: best.netProfitWei - naive.netProfitWei,
    search: { ...base.search, ternaryArgmaxRepay: chosen.argmax, continuousOptimumRepay: chosen.continuous },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// W67-MAX: global multi-lender selection
// ---------------------------------------------------------------------------------------------------------------
/**
 * Operator aliases -> canonical source names, in canonical tie-break order. AAVE_V3 charges its flash premium
 * (5 bps unless the caller states feeBps); the other three are zero-fee.
 */
export const FLASH_SOURCE_ALIASES = Object.freeze({
  MORPHO: "morpho_blue", BALANCER: "balancer_v2", UNIV4: "uniswap_v4", AAVE_V3: "aave_v3",
});
export const CANONICAL_FLASH_SOURCE_ORDER = Object.freeze(["morpho_blue", "balancer_v2", "uniswap_v4", "aave_v3"]);
export const DEFAULT_AAVE_V3_FLASH_FEE_BPS = 5n;
const QUOTE_FAILURES = new Set(["QUOTE_NOT_MONOTONE", "QUOTE_FAILED", "SEARCH_BUDGET_EXCEEDED"]);

/** Resolve an alias (MORPHO, BALANCER, UNIV4, AAVE_V3) or a canonical name; aave_v3 gets its default premium. */
export function resolveFlashSource(s) {
  const raw = typeof s === "string" ? { name: s } : { ...s };
  const name = FLASH_SOURCE_ALIASES[String(raw.name ?? "").toUpperCase()] ?? raw.name;
  const feeBps = raw.feeBps ?? (name === "aave_v3" ? DEFAULT_AAVE_V3_FLASH_FEE_BPS : undefined);
  return { ...raw, name, ...(feeBps === undefined ? {} : { feeBps }) };
}

/**
 * Validate and canonicalize a flash-source list up front (config time and plan time): 1..MAX_FLASH_SOURCES entries,
 * no duplicate after alias resolution (MORPHO and morpho_blue are the same lender), a valid id, a BigInt feeBps
 * stated for any source that is not a known zero-fee lender, and a positive BigInt maxAssets when given.
 */
export function normalizeFlashSources(list) {
  if (!Array.isArray(list) || list.length === 0 || list.length > MAX_FLASH_SOURCES) {
    throw new SafetyError("INVALID_INPUT", `flashSources must hold 1..${MAX_FLASH_SOURCES} sources`);
  }
  const seen = new Set();
  return list.map((s, i) => {
    const r = resolveFlashSource(s);
    const name = reqId(`flashSources[${i}].name`, r.name);
    if (seen.has(name)) throw new SafetyError("INVALID_INPUT", `duplicate flash source ${name}`);
    seen.add(name);
    const known = Object.prototype.hasOwnProperty.call(ZERO_FEE_FLASH_SOURCES, name) ? ZERO_FEE_FLASH_SOURCES[name] : undefined;
    if (r.feeBps === undefined && known === undefined) throw new SafetyError("INVALID_INPUT", `flash source ${name} is not a known zero-fee source: state its feeBps`);
    return {
      name,
      feeBps: reqBps(`flashSources[${i}].feeBps`, r.feeBps ?? known),
      ...(r.maxAssets == null ? {} : { maxAssets: reqPos(`flashSources[${i}].maxAssets`, r.maxAssets, MAX_AMOUNT) }),
    };
  });
}

function canonicalRank(name, i) {
  const k = CANONICAL_FLASH_SOURCE_ORDER.indexOf(name);
  return k >= 0 ? k : CANONICAL_FLASH_SOURCE_ORDER.length + i;
}

/**
 * -1 when a is the better plan: executable first, then a known net before an unknown (null) one, then higher net,
 * lower feeBps, canonical source order. null never collides with a real (however large) loss.
 */
function comparePlans(a, b) {
  if (a.executable !== b.executable) return a.executable ? -1 : 1;
  const an = a.netProfitWei === null;
  const bn = b.netProfitWei === null;
  if (an !== bn) return an ? 1 : -1;
  if (!an && a.netProfitWei !== b.netProfitWei) return a.netProfitWei > b.netProfitWei ? -1 : 1;
  if (a.flashFeeBps !== b.flashFeeBps) return a.flashFeeBps < b.flashFeeBps ? -1 : 1;
  return a.sourceRank - b.sourceRank;
}

/** The hard guarantees, checked on every executable per-source plan (null = passes). */
function guardOf(r, minNetProfitWei) {
  if (!r.executable) return null;
  if (!(r.netProfitWei > 0n)) return "NOT_PROFITABLE";
  if (r.netProfitWei - r.priorityFeeWei < minNetProfitWei) return "BELOW_MIN_NET_AFTER_BID";
  if (r.naive && r.netProfitWei < r.naive.netProfitWei) return "OPTIMAL_BELOW_NAIVE";
  return null;
}

/**
 * Size the liquidation once per enabled flash source (every source is evaluated, none is skipped because an earlier
 * one already looked fine) and pick the global best: executable first, highest exact netProfitWei, then lower feeBps,
 * then canonical source order (MORPHO, BALANCER, UNIV4, AAVE_V3, then the caller's order).
 * Hard guarantees, applied to every source before selection (a failing source is executable:false with its reason):
 *   netProfitWei > 0n, minNetProfitWei >= 1n, netProfitWei - priorityFeeWei >= minNetProfitWei, net >= naive full repay.
 * A quote route that fails or is non-monotone for ANY source fails the whole plan closed: the route is shared.
 */
export function planFlashloanLiquidationGlobal(p = {}) {
  const sources = normalizeFlashSources(p.flashSources);
  const minNetProfitWei = reqBig("minNetProfitWei", p.minNetProfitWei ?? 1n, { min: 1n });
  const perSource = sources.map((src, i) => {
    const r = planFlashloanLiquidation({ ...p, minNetProfitWei, flashSources: [src] });
    const out = {
      ...r,
      flashSource: r.flashSource ?? src.name,
      flashFeeBps: r.flashFeeBps ?? src.feeBps,
      netProfitWei: typeof r.netProfitWei === "bigint" ? r.netProfitWei : null,
      sourceRank: canonicalRank(src.name, i),
    };
    const guard = guardOf(out, minNetProfitWei);
    if (guard !== null) Object.assign(out, { executable: false, reason: guard });
    if (!out.executable) Object.assign(out, { priorityFeeWei: 0n, maxPriorityFeePerGasWei: 0n, tipPaidWei: 0n });
    return out;
  });
  const quoteFailure = perSource.find((r) => QUOTE_FAILURES.has(r.reason));
  const ranked = [...perSource].sort(comparePlans);
  const best = { ...ranked[0] };
  delete best.sourceRank;
  const executable = best.executable === true && !quoteFailure;
  return {
    ...best,
    executable,
    reason: quoteFailure && !executable ? quoteFailure.reason : executable ? null : best.reason,
    priorityFeeWei: executable ? best.priorityFeeWei : 0n,
    maxPriorityFeePerGasWei: executable ? best.maxPriorityFeePerGasWei : 0n,
    tipPaidWei: executable ? best.tipPaidWei : 0n,
    minNetProfitWei,
    selection: "GLOBAL_ALL_SOURCES",
    sourcesEvaluated: perSource.map((r) => ({
      flashSource: r.flashSource, flashFeeBps: r.flashFeeBps, executable: r.executable && !quoteFailure, reason: r.reason ?? null,
      netProfitWei: r.netProfitWei, optimalRepayAssets: r.optimalRepayAssets ?? 0n,
    })),
  };
}
