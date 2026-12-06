/**
 * APEX MEV kit v3 — tiered predictive borrower queue and multi-borrower atomic cascade batcher (HyperEVM chain 999).
 * PLANNING ONLY: pure functions and in-memory state, no I/O, no keys, no broadcasts (LIVE_ORDER_CAPABLE = false).
 *
 * Tiers (HF in WAD): Hot HF < 1.03 (every block, and immediately on an off-chain Pyth / RedStone price tick for a feed
 * the borrower uses), Warm 1.03 <= HF < 1.15 (every 5 blocks), Cold HF >= 1.15 (every 30 blocks).
 *
 * Borrower: { id, protocol, collateral: [{ feedId, amount, unit, thresholdWad }], debt: [{ feedId, amount, unit }],
 * opportunity? } with amounts in raw token units, unit = 10^decimals (must divide 1e36), thresholdWad the liquidation
 * threshold (Aave LT, Morpho LLTV, Felix 1/MCR) and prices WAD per whole token. HF = sum(collateral x LT) / sum(debt).
 *
 * Prediction: onOracleUpdate({ feedId, newPrice, publishTime }) re-prices every exposed borrower with the pending price,
 * re-tiers it and reports the ones crossing HF < 1.0. precomputeCascade sizes each crossing (exact-BigInt flash sizing
 * plus split-swap routing) and ranks by knapsack density netProfitWei / gasUnits. packCascade picks the exact
 * highest-margin set under the count / gas caps (branch and bound over the density order with the fractional-knapsack
 * bound), keeping every position strictly profitable on its own and the batch above gas + priority bid + minProfit.
 */
import { optimizeFlashloan, repriceBaseMarket } from "./v3_flashloan_optimizer.mjs";
import { splitSwap } from "./v3_split_swap_router.mjs";

export const LIVE_ORDER_CAPABLE = false;
const WAD = 10n ** 18n;
const UNIT_SCALE = 10n ** 36n;
export const HOT_HF_WAD = 103n * WAD / 100n;
export const WARM_HF_WAD = 115n * WAD / 100n;
export const TIER_INTERVAL_BLOCKS = Object.freeze({ hot: 1, warm: 5, cold: 30 });
const TIER_RANK = { hot: 0, warm: 1, cold: 2 };
const positive = (n) => typeof n === "bigint" && n > 0n;
const nonnegative = (n) => typeof n === "bigint" && n >= 0n;
const ceilDiv = (a, b) => (a + b - 1n) / b;
const cmpBig = (a, b) => (a === b ? 0 : a < b ? -1 : 1);

export function classifyTier(hfWad, { hotHfWad = HOT_HF_WAD, warmHfWad = WARM_HF_WAD } = {}) {
  if (!nonnegative(hfWad)) return null;
  return hfWad < hotHfWad ? "hot" : hfWad < warmHfWad ? "warm" : "cold";
}

function value(position, prices) {
  const price = prices.get(position.feedId)?.priceWad;
  if (!nonnegative(position.amount) || !positive(position.unit) || UNIT_SCALE % position.unit !== 0n || !positive(price)) throw new RangeError("invalid position");
  return position.amount * price * (UNIT_SCALE / position.unit);
}

/** Exact HF (WAD) at `prices` (Map feedId -> { priceWad }); null when a price or field is missing. */
export function healthFactorWad(borrower, prices) {
  try {
    if (!Array.isArray(borrower?.collateral) || !Array.isArray(borrower.debt) || !borrower.debt.length) return null;
    const debt = borrower.debt.reduce((sum, d) => sum + value(d, prices), 0n);
    if (debt === 0n) return null;
    const adjusted = borrower.collateral.reduce((sum, c) => {
      if (!nonnegative(c.thresholdWad) || c.thresholdWad > WAD) throw new RangeError("invalid threshold");
      return sum + value(c, prices) * c.thresholdWad;
    }, 0n);
    return adjusted / debt;
  } catch {
    return null;
  }
}

const feedsOf = (b) => new Set([...b.collateral, ...b.debt].map((p) => p.feedId));

/**
 * createCascadeScheduler({ prices, intervals, hotHfWad, warmHfWad, maxOracleAgeSec, minDeltaBps })
 * prices: { feedId: { priceWad, publishTime } } (on-chain prices; the scheduler keeps them current from oracle ticks).
 */
export function createCascadeScheduler({
  prices = {}, intervals = TIER_INTERVAL_BLOCKS, hotHfWad = HOT_HF_WAD, warmHfWad = WARM_HF_WAD, maxOracleAgeSec = 60, minDeltaBps = 0n,
} = {}) {
  if (!(hotHfWad < warmHfWad) || !Number.isSafeInteger(maxOracleAgeSec) || maxOracleAgeSec <= 0 || !nonnegative(minDeltaBps)) {
    throw new RangeError("invalid scheduler config");
  }
  for (const tier of ["hot", "warm", "cold"]) {
    if (!Number.isSafeInteger(intervals[tier]) || intervals[tier] < 1) throw new RangeError("invalid tier interval");
  }
  const book = new Map(Object.entries(prices).map(([feed, p]) => [feed, { priceWad: p.priceWad, publishTime: p.publishTime ?? 0 }]));
  const tracked = new Map();
  const tierOf = (hf) => (hf === null ? "hot" : classifyTier(hf, { hotHfWad, warmHfWad }));   // unpriceable: check every block

  function upsert(borrower) {
    if (typeof borrower?.id !== "string" || !borrower.id) throw new RangeError("borrower id");
    const hfWad = healthFactorWad(borrower, book);
    const prev = tracked.get(borrower.id);
    const entry = { borrower, feeds: feedsOf(borrower), hfWad, tier: tierOf(hfWad), lastCheckedBlock: prev?.lastCheckedBlock ?? null };
    tracked.set(borrower.id, entry);
    return { id: borrower.id, hfWad, tier: entry.tier };
  }

  const order = (a, b) => TIER_RANK[a.tier] - TIER_RANK[b.tier] || cmpBig(a.hfWad ?? -1n, b.hfWad ?? -1n) || (a.borrower.id < b.borrower.id ? -1 : 1);

  /** Borrowers due at `blockNumber` (hot first, lowest HF first); marks them checked unless peek. */
  function due(blockNumber, { peek = false } = {}) {
    if (!Number.isSafeInteger(blockNumber) || blockNumber < 0) throw new RangeError("block number");
    const out = [...tracked.values()]
      .filter((e) => e.lastCheckedBlock === null || blockNumber - e.lastCheckedBlock >= intervals[e.tier])
      .sort(order);
    if (!peek) for (const e of out) e.lastCheckedBlock = blockNumber;
    return out.map((e) => e.borrower.id);
  }

  /** Re-read a borrower after an on-chain check (fresh positions); keeps its check block. */
  function checked(borrower, blockNumber) {
    if (!Number.isSafeInteger(blockNumber) || blockNumber < 0) throw new RangeError("block number");
    const res = upsert(borrower);
    tracked.get(borrower.id).lastCheckedBlock = blockNumber;
    return res;
  }

  /**
   * An off-chain signed price tick. Rejects non-positive prices, a publishTime in the future, older than
   * maxOracleAgeSec, or not newer than the price it replaces. Returns { accepted, triggered, crossings, retiered }:
   * triggered = exposed hot borrowers to check NOW (when |delta| >= minDeltaBps), crossings = exposed borrowers whose
   * pending-price HF is under 1.0 (lowest first).
   */
  function onOracleUpdate(update, { nowSec } = {}) {
    const reject = (reason) => ({ accepted: false, reason, triggered: [], crossings: [], retiered: [] });
    if (!update || typeof update !== "object") return reject("INVALID");
    const { feedId, newPrice, publishTime } = update;
    if (typeof feedId !== "string" || !feedId || !positive(newPrice) || !Number.isSafeInteger(publishTime) || publishTime < 0 ||
        !Number.isSafeInteger(nowSec) || nowSec < 0) return reject("INVALID");
    if (publishTime > nowSec) return reject("FUTURE");
    if (nowSec - publishTime > maxOracleAgeSec) return reject("STALE");
    const prev = book.get(feedId);
    if (prev && publishTime <= prev.publishTime) return reject("NOT_NEWER");
    const deltaBps = prev?.priceWad ? ((newPrice > prev.priceWad ? newPrice - prev.priceWad : prev.priceWad - newPrice) * 10_000n) / prev.priceWad : null;
    book.set(feedId, { priceWad: newPrice, publishTime });
    const triggered = [];
    const crossings = [];
    const retiered = [];
    for (const e of [...tracked.values()].sort(order)) {
      if (!e.feeds.has(feedId)) continue;
      const before = e.hfWad;
      e.hfWad = healthFactorWad(e.borrower, book);
      const tier = tierOf(e.hfWad);
      if (tier !== e.tier) retiered.push({ id: e.borrower.id, from: e.tier, to: tier });
      e.tier = tier;
      if (tier === "hot" && (deltaBps === null || deltaBps >= minDeltaBps)) triggered.push(e.borrower.id);
      if (e.hfWad !== null && e.hfWad < WAD) crossings.push({ id: e.borrower.id, hfWadBefore: before, hfWadAfter: e.hfWad });
    }
    crossings.sort((a, b) => cmpBig(a.hfWadAfter, b.hfWadAfter) || (a.id < b.id ? -1 : 1));
    return { accepted: true, feedId, priceWad: newPrice, previousPriceWad: prev?.priceWad ?? null, deltaBps, triggered, crossings, retiered };
  }

  const tiers = () => {
    const counts = { hot: 0, warm: 0, cold: 0 };
    for (const e of tracked.values()) counts[e.tier]++;
    return counts;
  };

  return {
    upsert, checked, due, onOracleUpdate, tiers,
    remove: (id) => tracked.delete(id),
    get: (id) => {
      const e = tracked.get(id);
      return e ? { id, hfWad: e.hfWad, tier: e.tier, lastCheckedBlock: e.lastCheckedBlock, borrower: e.borrower } : null;
    },
    price: (feedId) => book.get(feedId) ?? null,
    prices: () => new Map(book),
  };
}

/**
 * Default sizer: exact flash sizing (optimizeFlashloan) on borrower.opportunity, then the seized collateral routed through
 * splitSwap over opportunity.routing { pools, bridges } when given. The split never lowers profit: it is used only
 * when its output beats the optimizer's single-pool output for the same seized amount.
 * Returns { netProfitWei, gasUnits, quote, route } or null. netProfitWei is net of the flash fee and of the position's
 * own base-fee gas (opportunity.baseGasCost, in profit units), converted with profitUnitWei / profitUnit.
 */
export function sizeWithSplitRouter(borrower, context = null) {
  const opp = borrower?.opportunity;
  if (!opp || !positive(opp.profitUnit) || !positive(opp.profitUnitWei) || !positive(opp.gasUnits)) return null;
  const market = context ? crossingMarket(borrower, opp.market, context) : opp.market;
  if (!market) return null;
  const quote = optimizeFlashloan({ ...opp, market });
  if (!quote) return null;
  let netProfit = quote.netProfit;
  let route = null;
  if (opp.routing) {
    route = splitSwap({ amountIn: quote.seizedAssets, ...opp.routing });
    if (route && route.amountOut > quote.swapOut) netProfit += route.amountOut - quote.swapOut;
    else route = null;
  }
  if (netProfit <= 0n) return null;
  return { netProfitWei: netProfit * opp.profitUnitWei / opp.profitUnit, gasUnits: opp.gasUnits, quote, route };
}

/**
 * The opportunity's market as of a crossing: the pending-price HF, and for the moved feed the collateral-per-debt ratio
 * (HyperLend), the oracle price (Morpho) and the V3.2 base prices / total debt. Feeds: opportunity.collateralFeedId /
 * debtFeedId, else the borrower's first collateral / debt position. null (fail closed) when the moved feed prices this
 * market but there is no previous price to scale from.
 */
export function crossingMarket(borrower, market, { hfWad, feedId, priceWad, previousPriceWad, prices } = {}) {
  if (!market || !nonnegative(hfWad)) return null;
  const opp = borrower.opportunity ?? {};
  const collateralFeed = opp.collateralFeedId ?? borrower.collateral?.[0]?.feedId;
  const debtFeed = opp.debtFeedId ?? borrower.debt?.[0]?.feedId;
  let next = { ...market, hfWad };
  const moved = feedId !== undefined && (feedId === collateralFeed || feedId === debtFeed);
  if (!moved) return next;
  if (!positive(priceWad) || !positive(previousPriceWad)) return null;
  const pair = [priceWad, previousPriceWad];
  const onCollateral = feedId === collateralFeed;
  const onDebt = feedId === debtFeed;
  if (next.protocol === "hyperlend" && positive(next.collateralPerDebtNumerator) && positive(next.collateralPerDebtDenominator)) {
    // collateral per debt = debtPrice / collateralPrice (numerator ~ debt price, denominator ~ collateral price)
    let num = next.collateralPerDebtNumerator;
    let den = next.collateralPerDebtDenominator;
    if (onCollateral) [num, den] = [num * previousPriceWad, den * priceWad];
    if (onDebt) [num, den] = [num * priceWad, den * previousPriceWad];
    next = { ...next, collateralPerDebtNumerator: num, collateralPerDebtDenominator: den };
  }
  if (next.protocol === "morpho" && positive(next.oraclePrice)) {
    let oraclePrice = next.oraclePrice;
    if (onCollateral) oraclePrice = oraclePrice * priceWad / previousPriceWad;
    if (onDebt) oraclePrice = oraclePrice * previousPriceWad / priceWad;
    if (!positive(oraclePrice)) return null;
    next = { ...next, oraclePrice };
  }
  let totalDebt = null;
  if (positive(next.totalDebtBase) && prices instanceof Map && onDebt) {
    const before = new Map(prices);
    before.set(feedId, { priceWad: previousPriceWad });
    const sum = (book) => borrower.debt.reduce((acc, d) => acc + value(d, book), 0n);
    totalDebt = [sum(prices), sum(before)];
  }
  return repriceBaseMarket(next, { collateral: onCollateral ? pair : null, debt: onDebt ? pair : null, totalDebt });
}

/** Knapsack density order: netProfitWei / gasUnits descending (exact cross-multiplication), then profit, then id. */
export function byDensity(a, b) {
  return cmpBig(b.netProfitWei * a.gasUnits, a.netProfitWei * b.gasUnits) || cmpBig(b.netProfitWei, a.netProfitWei) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
}

/**
 * Size every crossing borrower and rank by density. size(borrower, context) defaults to sizeWithSplitRouter; context
 * carries the crossing's pending-price HF (hfWadAfter) and, from an oracle tick, { feedId, priceWad, previousPriceWad,
 * prices } so a borrower that was healthy on chain is sized at the price that makes it liquidatable.
 */
export function precomputeCascade({ crossings, borrowers, size = sizeWithSplitRouter, tick = null }) {
  const byId = borrowers instanceof Map ? borrowers : new Map((borrowers ?? []).map((b) => [b.id, b]));
  const out = [];
  for (const crossing of crossings ?? []) {
    const { id } = crossing;
    const borrower = byId.get(id);
    if (!borrower) continue;
    let sized = null;
    try {
      sized = size(borrower, { ...(tick ?? {}), hfWad: crossing.hfWadAfter });
    } catch {
      sized = null;
    }
    if (sized && positive(sized.netProfitWei) && positive(sized.gasUnits)) out.push({ id, ...sized });
  }
  return out.sort(byDensity);
}

/**
 * packCascade(candidates, { maxBatchCount, maxBatchGas, blockGasLimit, overheadGas, baseFeeWei, priorityFeeWei, minProfitWei })
 * Each candidate { id, netProfitWei, gasUnits } is net of its own base-fee gas. A batch is feasible when count <=
 * maxBatchCount, overheadGas + sum(gas) <= min(maxBatchGas, blockGasLimit), every member has netProfitWei > 0 and
 * gasUnits x priorityFeeWei < netProfitWei, and marginWei = sum(net) - overheadGas x (baseFee + priority) - sum(gas) x
 * priority > minProfitWei. Returns the exact maximum-margin batch (exact: false only when nodeLimit ran out) or null.
 */
export function packCascade(candidates, {
  maxBatchCount = 8, maxBatchGas, blockGasLimit, overheadGas = 0n, baseFeeWei = 0n, priorityFeeWei = 0n, minProfitWei = 0n, nodeLimit = 250_000,
} = {}) {
  if (!Number.isSafeInteger(maxBatchCount) || maxBatchCount < 1 || !Number.isSafeInteger(nodeLimit) || nodeLimit < 1 || !positive(maxBatchGas) || !positive(blockGasLimit) ||
      ![overheadGas, baseFeeWei, priorityFeeWei, minProfitWei].every(nonnegative) || !Array.isArray(candidates)) return null;
  const gasCap = maxBatchGas < blockGasLimit ? maxBatchGas : blockGasLimit;
  if (overheadGas >= gasCap) return null;
  const room = gasCap - overheadGas;
  const seen = new Set();
  const items = [];
  for (const c of candidates) {
    if (!c || typeof c.id !== "string" || !c.id || seen.has(c.id) || !positive(c.netProfitWei) || !positive(c.gasUnits) || c.gasUnits > room) continue;
    const v = c.netProfitWei - c.gasUnits * priorityFeeWei;
    if (v <= 0n) continue;
    seen.add(c.id);
    items.push({ c, v, g: c.gasUnits });
  }
  items.sort((a, b) => cmpBig(b.v * a.g, a.v * b.g) || cmpBig(b.v, a.v) || (a.c.id < b.c.id ? -1 : 1));
  let best = { v: 0n, pick: [] };
  let nodes = 0;
  const bound = (i, left, acc) => {
    let total = acc;
    for (let k = i; k < items.length; k++) {
      if (items[k].g <= left) {
        total += items[k].v;
        left -= items[k].g;
      } else {
        return total + ceilDiv(items[k].v * left, items[k].g);
      }
    }
    return total;
  };
  const pick = [];
  const dfs = (i, left, count, acc) => {
    if (++nodes > nodeLimit) return;
    if (acc > best.v) best = { v: acc, pick: [...pick] };
    if (i >= items.length || count >= maxBatchCount || bound(i, left, acc) <= best.v) return;
    if (items[i].g <= left) {
      pick.push(i);
      dfs(i + 1, left - items[i].g, count + 1, acc + items[i].v);
      pick.pop();
    }
    dfs(i + 1, left, count, acc);
  };
  dfs(0, room, 0, 0n);
  const marginWei = best.v - overheadGas * (baseFeeWei + priorityFeeWei);
  if (!best.pick.length || marginWei <= minProfitWei) return null;
  const chosen = best.pick.map((k) => items[k].c);
  const gasUnits = overheadGas + chosen.reduce((s, c) => s + c.gasUnits, 0n);
  return {
    armed: LIVE_ORDER_CAPABLE, positions: chosen.map((c) => c.id), count: chosen.length, candidates: chosen,
    totalGasUnits: gasUnits, totalNetProfitWei: chosen.reduce((s, c) => s + c.netProfitWei, 0n),
    priorityCostWei: gasUnits * priorityFeeWei, overheadBaseCostWei: overheadGas * baseFeeWei, marginWei,
    steps: chosen.every((c) => Array.isArray(c.steps)) ? chosen.flatMap((c) => c.steps) : null,
    exact: nodes <= nodeLimit,
  };
}

/** One off-chain tick end to end: re-price, find crossings, size + route, rank, pack. Planning output only. */
export function planOracleTick(scheduler, update, { nowSec, size = sizeWithSplitRouter, pack }) {
  const tick = scheduler.onOracleUpdate(update, { nowSec });
  if (!tick.accepted) return { ...tick, ranked: [], batch: null };
  const borrowers = new Map(tick.crossings.map(({ id }) => [id, scheduler.get(id).borrower]));
  const ranked = precomputeCascade({
    crossings: tick.crossings, borrowers, size,
    tick: { feedId: tick.feedId, priceWad: tick.priceWad, previousPriceWad: tick.previousPriceWad, prices: scheduler.prices() },
  });
  return { ...tick, ranked, batch: pack ? packCascade(ranked, pack) : null };
}
