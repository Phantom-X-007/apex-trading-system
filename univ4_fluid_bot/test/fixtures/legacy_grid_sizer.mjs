// Frozen reference for tests only: the fixed 4,096-lot grid sizeFlashloan exactly as it was at
// origin/feat/agent-desk 8cf08622 (before the capacity-independent search). Never imported by the bot.
import { toStrictBigInt } from "../../rpc_safety.mjs";
import { computeProfitShareBidWei } from "../../flashloan_optimal_sizer.mjs";

const BPS = 10_000n;
const MAX_UNITS = (1n << 128n) - 1n;
const DEFAULT_LOTS = 4096n;
const FEE_BPS = Object.freeze({ UNIV4: 0n, MORPHO: 0n, BALANCER: 0n, AAVE: 5n });
const SOURCE_ORDER = Object.keys(FEE_BPS);
const min = (a, b) => a < b ? a : b;
const ceilDiv = (n, d) => (n + d - 1n) / d;
const uint = (v, label, minVal = 0n, maxVal = MAX_UNITS) => toStrictBigInt(v, label, { min: minVal, max: maxVal });

export function legacyGridSizeFlashloan({
  sources, quote, maxBorrow, lotSize = null, gasUnits, baseFeePerGasWei, l1DataFeeWei,
  weiNumerator, weiDenominator, maxPriorityCapWei = MAX_UNITS, maxTxCostWei = MAX_UNITS,
  rollingBudgetWei = MAX_UNITS, bidShareBps = 5000n,
}) {
  const limit = uint(maxBorrow, "maxBorrow", 1n);
  const units = uint(gasUnits, "gasUnits", 1n);
  const gasCostWei = units * uint(baseFeePerGasWei, "baseFeePerGasWei", 1n) + uint(l1DataFeeWei, "l1DataFeeWei");
  const numerator = uint(weiNumerator, "weiNumerator", 1n);
  const denominator = uint(weiDenominator, "weiDenominator", 1n);
  const costCap = min(uint(maxTxCostWei, "maxTxCostWei"), uint(rollingBudgetWei, "rollingBudgetWei"));
  if (gasCostWei >= costCap) return null;
  const bidCap = min(uint(maxPriorityCapWei, "maxPriorityCapWei"), costCap - gasCostWei);
  const loanSources = sources.map((s) => {
    if (!Object.hasOwn(FEE_BPS, s.kind)) throw new RangeError("unsupported flash source");
    const feeBps = uint(s.feeBps ?? FEE_BPS[s.kind], "flash feeBps", 0n, BPS);
    return { ...s, feeBps, capacity: uint(s.capacity, "flash capacity") };
  }).sort((a, b) => a.feeBps < b.feeBps ? -1 : a.feeBps > b.feeBps ? 1 :
    SOURCE_ORDER.indexOf(a.kind) - SOURCE_ORDER.indexOf(b.kind) ||
    (String(a.provider) < String(b.provider) ? -1 : String(a.provider) > String(b.provider) ? 1 : 0));

  const quoted = new Map();
  const receive = (amount) => {
    if (!quoted.has(amount)) {
      const out = quote(amount);
      quoted.set(amount, out === null ? null : uint(out, "quote output"));
    }
    return quoted.get(amount);
  };
  let winner = null;
  for (const source of loanSources) {
    let cap = min(source.capacity, limit);
    if (cap === 0n) continue;
    if (receive(cap) === null) {
      let lo = 0n;
      let hi = cap;
      while (lo + 1n < hi) {
        const mid = (lo + hi) / 2n;
        if (receive(mid) === null) hi = mid;
        else lo = mid;
      }
      cap = lo;
    }
    if (cap === 0n) continue;
    const step = lotSize === null ? ceilDiv(cap, DEFAULT_LOTS) : uint(lotSize, "lotSize", 1n);
    const last = ceilDiv(cap, step);
    if (last > DEFAULT_LOTS) throw new RangeError("lotSize exceeds the maximum number of borrow lots");
    const amountAt = (i) => min(i * step, cap);
    const repayment = (amount) => amount + (source.kind === "AAVE"
      ? (amount * source.feeBps + BPS / 2n) / BPS : ceilDiv(amount * source.feeBps, BPS));
    const toWei = (profit) => profit >= 0n
      ? profit * numerator / denominator
      : -ceilDiv(-profit * numerator, denominator);
    let bestAmount = 0n;
    let bestNet = 0n;
    let bestGross = 0n;
    function probe(i) {
      const amount = amountAt(i);
      const out = receive(amount);
      if (out === null) return -gasCostWei - 1n;
      const gross = toWei(out - repayment(amount));
      const net = gross - gasCostWei;
      if (net > bestNet || (net === bestNet && net > 0n && amount < bestAmount)) {
        bestAmount = amount;
        bestNet = net;
        bestGross = gross;
      }
      return net;
    }
    let lo = 1n;
    let hi = last;
    while (hi - lo > 6n) {
      const third = (hi - lo) / 3n;
      if (probe(lo + third) < probe(hi - third)) lo += third;
      else hi -= third;
    }
    for (let i = lo; i <= hi; i++) probe(i);

    const intervals = [[1n, last]];
    while (intervals.length) {
      const [left, right] = intervals.pop();
      const rightOut = receive(amountAt(right));
      if (rightOut === null) continue;
      const upperNet = toWei(rightOut - repayment(amountAt(left))) - gasCostWei;
      if (upperNet < bestNet || (upperNet === bestNet && (bestNet === 0n || amountAt(left) >= bestAmount))) continue;
      const mid = (left + right) / 2n;
      probe(mid);
      if (mid < right) intervals.push([mid + 1n, right]);
      if (left < mid) intervals.push([left, mid - 1n]);
    }
    if (bestAmount > 0n && (!winner || bestNet > winner.netProfitWei)) {
      const priorityBidWei = computeProfitShareBidWei(bestNet, bidCap, bidShareBps);
      winner = {
        source, borrowAmount: bestAmount, lotSize: step, flashFee: repayment(bestAmount) - bestAmount,
        grossProfitWei: bestGross, gasCostWei, netProfitWei: bestNet, priorityBidWei,
        priorityFeePerGasWei: priorityBidWei / units,
      };
    }
  }
  return winner;
}
