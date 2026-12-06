import { toStrictBigInt } from "./rpc_safety.mjs";

const BPS = 10_000n;
const PPM = 1_000_000n;
const MAX_UNITS = (1n << 128n) - 1n;
const DEFAULT_LOTS = 4096n;
const FEE_BPS = Object.freeze({ UNIV4: 0n, MORPHO: 0n, BALANCER: 0n, AAVE: 5n });
const SOURCE_ORDER = Object.keys(FEE_BPS);
const min = (a, b) => a < b ? a : b;
const ceilDiv = (n, d) => (n + d - 1n) / d;
const uint = (v, label, min = 0n, max = MAX_UNITS) => toStrictBigInt(v, label, { min, max });

// Q128.128 multipliers for sqrt(1.0001^-2^bit), from Uniswap v4-core TickMath.
const TICK_FACTORS = [
  0xfffcb933bd6fad37aa2d162d1a594001n, 0xfff97272373d413259a46990580e213an, 0xfff2e50f5f656932ef12357cf3c7fdccn,
  0xffe5caca7e10e4e61c3624eaa0941cd0n, 0xffcb9843d60f6159c9db58835c926644n, 0xff973b41fa98c081472e6896dfb254c0n,
  0xff2ea16466c96a3843ec78b326b52861n, 0xfe5dee046a99a2a811c461f1969c3053n, 0xfcbe86c7900a88aedcffc83b479aa3a4n,
  0xf987a7253ac413176f2b074cf7815e54n, 0xf3392b0822b70005940c7a398e4b70f3n, 0xe7159475a2c29b7443b29c7fa6e889d9n,
  0xd097f3bdfd2022b8845ad8f792aa5825n, 0xa9f746462d870fdf8a65dc1f90e061e5n, 0x70d869a156d2a1b890bb3df62baf32f7n,
  0x31be135f97d08fd981231505542fcfa6n, 0x9aa508b5b7a84e1c677de54f3e99bc9n, 0x5d6af8dedb81196699c329225ee604n,
  0x2216e584f5fa1ea926041bedfe98n, 0x48a170391f7dc42444e8fa2n,
];

export function v4TickPriceLimit({ tick, spacing, zeroForOne }) {
  const t = BigInt(tick);
  const lower = t - ((t % spacing + spacing) % spacing);
  const nextTick = zeroForOne ? lower : lower + spacing;
  const boundary = nextTick <= -887_272n ? -887_272n : min(nextTick, 887_272n);
  let ratio = 1n << 128n;
  let bits = boundary < 0n ? -boundary : boundary;
  for (const factor of TICK_FACTORS) {
    if (bits & 1n) ratio = ratio * factor >> 128n;
    bits >>= 1n;
  }
  if (boundary > 0n) ratio = ((1n << 256n) - 1n) / ratio;
  // Stay inside the current liquidity interval. No unseen initialized tick can affect this quote.
  return ceilDiv(ratio, 1n << 32n) + (zeroForOne ? 1n : -1n);
}

export function computeProfitShareBidWei(netProfitWei, maxPriorityCapWei, bidShareBps) {
  const net = toStrictBigInt(netProfitWei, "netProfitWei");
  const cap = uint(maxPriorityCapWei, "maxPriorityCapWei");
  const share = uint(bidShareBps, "bidShareBps", 0n, BPS);
  return net > 0n ? min(cap, net * share / BPS) : 0n;
}

/**
 * Maximize rounded net profit over the borrow lattice, including its capacity endpoint.
 * quote(amount) must be nondecreasing, return raw repayment-token units, and return null
 * above the route's full-fill limit. Large domains default to 4096 lots.
 * Ternary probes seed the incumbent. The interval proof handles rounding plateaus
 * and local extrema that would make ordinary discrete ternary search unsafe.
 */
export function sizeFlashloan({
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
      const gross = toWei(receive(amount) - repayment(amount));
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
      const upperNet = toWei(receive(amountAt(right)) - repayment(amountAt(left))) - gasCostWei;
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

function integerSqrt(n) {
  if (n < 2n) return n;
  let x = 1n << BigInt(Math.ceil(n.toString(2).length / 2));
  for (let y = (x + n / x) / 2n; y < x; y = (x + n / x) / 2n) x = y;
  return x;
}

// Fluid DEX T1 operates on 12-decimal adjusted reserves and splits exact input
// between the collateral and debt curves before applying the fee to each side.
export function makeFluidSwapQuote({ curves, feePpm, inputScale, outputScale }) {
  const [a, b] = curves;
  const aRoot = b && integerSqrt(a.input * a.output * 10n ** 18n);
  const bRoot = b && integerSqrt(b.input * b.output * 10n ** 18n);
  const maxInput = (a.input + (b?.input ?? 0n)) / 2n;
  function swap(amount, curve) {
    if (amount === 0n) return 0n;
    const afterFee = amount * (PPM - feePpm) / PPM;
    const out = afterFee * curve.output / (curve.input + afterFee);
    return out <= curve.realOutput ? out : null;
  }
  return (amount) => {
    const input = amount * 10n ** 12n / inputScale;
    if (input > maxInput) return null;
    const split = b ? ((b.input + input) * aRoot - a.input * bRoot) / (aRoot + bRoot) : input;
    const inA = split < 0n ? 0n : min(input, split);
    const outA = swap(inA, a);
    const outB = b ? swap(input - inA, b) : 0n;
    return outA === null || outB === null ? null : (outA + outB) * outputScale / 10n ** 12n;
  };
}
