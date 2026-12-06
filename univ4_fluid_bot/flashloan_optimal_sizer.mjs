import { toStrictBigInt } from "./rpc_safety.mjs";

const BPS = 10_000n;
const PPM = 1_000_000n;
const MAX_UNITS = (1n << 128n) - 1n;
const I128_MIN = -(1n << 127n);
const I128_MAX = (1n << 127n) - 1n;
const Q96_SHIFT = 96n;
const Q96_MASK = (1n << Q96_SHIFT) - 1n;
const SCAN_WIDTH = 8n; // golden-section stops at <= 8 lattice points, then scans them exactly
const SEARCH_BUDGET = 2048; // branch-and-bound splits (one quote each) per flash source
const NO_QUOTE = -(1n << 256n); // below any real profit: a size the route cannot fill
const GOLDEN_NUM = 618_033_988_749n;
const GOLDEN_DEN = 1_000_000_000_000n;
const MAX_SPLIT_VENUES = 16;
const MAX_V4_TICKS = 1_024;
const FEE_BPS = Object.freeze({ UNIV4: 0n, MORPHO: 0n, BALANCER: 0n, AAVE: 5n });
const SOURCE_ORDER = Object.keys(FEE_BPS);
const min = (a, b) => a < b ? a : b;
const max = (a, b) => a > b ? a : b;
const ceilDiv = (n, d) => (n + d - 1n) / d;
const ceilDivPos = (n, d) => n === 0n ? 0n : (n + d - 1n) / d;
const uint = (v, label, minVal = 0n, maxVal = MAX_UNITS) => toStrictBigInt(v, label, { min: minVal, max: maxVal });

export const V4_MIN_TICK = -887_272n;
export const V4_MAX_TICK = 887_272n;
export const V4_MIN_SQRT_PRICE_X96 = 4_295_128_739n;
export const V4_MIN_SQRT_PRICE_LIMIT = V4_MIN_SQRT_PRICE_X96 + 1n; // Uniswap V4 Pool.swap requires strictly > MIN_SQRT_PRICE
export const V4_MAX_SQRT_PRICE_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727n;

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

/** Exact Uniswap v4-core TickMath.getSqrtPriceAtTick(int24) in BigInt Q64.96. */
export function tickToSqrtPriceX96(tick) {
  const t = toStrictBigInt(tick, "tick", { min: V4_MIN_TICK, max: V4_MAX_TICK });
  let ratio = 1n << 128n;
  let bits = t < 0n ? -t : t;
  for (const factor of TICK_FACTORS) {
    if (bits & 1n) ratio = ratio * factor >> 128n;
    bits >>= 1n;
  }
  if (t > 0n) ratio = ((1n << 256n) - 1n) / ratio;
  return ceilDiv(ratio, 1n << 32n);
}

export function v4TickPriceLimit({ tick, spacing, zeroForOne }) {
  const t = toStrictBigInt(tick, "tick", { min: V4_MIN_TICK, max: V4_MAX_TICK });
  const sp = toStrictBigInt(spacing, "spacing", { min: 1n, max: 32_767n });
  const lower = t - ((t % sp + sp) % sp);
  const nextTick = zeroForOne ? lower : lower + sp;
  const boundary = nextTick <= V4_MIN_TICK ? V4_MIN_TICK : min(nextTick, V4_MAX_TICK);
  // Stay inside the current liquidity interval. No unseen initialized tick can affect this quote.
  return tickToSqrtPriceX96(boundary) + (zeroForOne ? 1n : -1n);
}

// W68 dynamic bid: with minNetProfitWei the bid also keeps net - bid >= minNetProfitWei (the signer's
// computePriorityBid rule), so a priority ceiling far above the share never prices a plan under its own floor.
export function computeProfitShareBidWei(netProfitWei, maxPriorityCapWei, bidShareBps, minNetProfitWei = 0n) {
  const net = toStrictBigInt(netProfitWei, "netProfitWei");
  const cap = uint(maxPriorityCapWei, "maxPriorityCapWei");
  const share = uint(bidShareBps, "bidShareBps", 0n, BPS);
  const keep = uint(minNetProfitWei, "minNetProfitWei");
  if (net <= keep) return 0n;
  return min(min(cap, net * share / BPS), net - keep);
}

// Max-heap of disjoint lattice gaps ordered by (bound desc, l asc); gaps are disjoint, so the
// order is total and the pop sequence is deterministic.
function makeGapQueue() {
  const heap = [];
  const before = (x, y) => x.bound > y.bound || (x.bound === y.bound && x.l < y.l);
  return {
    size: () => heap.length,
    peek: () => heap[0],
    clear: () => { heap.length = 0; },
    push(item) {
      heap.push(item);
      let i = heap.length - 1;
      while (i > 0) {
        const p = (i - 1) >> 1;
        if (!before(heap[i], heap[p])) break;
        [heap[i], heap[p]] = [heap[p], heap[i]];
        i = p;
      }
    },
    pop() {
      const top = heap[0];
      const tail = heap.pop();
      if (heap.length > 0) {
        heap[0] = tail;
        let i = 0;
        for (;;) {
          const l = 2 * i + 1;
          const r = l + 1;
          let m = i;
          if (l < heap.length && before(heap[l], heap[m])) m = l;
          if (r < heap.length && before(heap[r], heap[m])) m = r;
          if (m === i) break;
          [heap[i], heap[m]] = [heap[m], heap[i]];
          i = m;
        }
      }
      return top;
    },
  };
}

/**
 * Maximize rounded net profit over the borrow lattice (multiples of lotSize, default one
 * token unit, plus the capacity endpoint), independent of how large the source's capacity is.
 * quote(amount) must be nondecreasing, return raw repayment-token units, and return null
 * above the route's full-fill limit; the search is capped at the last quotable size.
 *
 * Search (per source): probe geometric seeds 1, 2, 4, ..., last and golden-section refine
 * between the best seed's neighbours, then run best-first branch-and-bound over the gaps
 * between the seeds. A monotone quote bounds every lattice index i in [l, r] by
 * profit(i) <= quote(r) - repayment(l), so a gap is split (one quote at its midpoint) only
 * while that bound can still beat the incumbent (or tie it at a smaller amount) and reach
 * the smallest raw profit that nets > 0 wei after gas. An empty queue certifies the exact
 * optimum over the whole lattice, for non-concave and multi-peak routes too. The search
 * stops after SEARCH_BUDGET splits; a smooth peak never closes under a monotone-only bound,
 * so there the result is the golden-section refine around the best point (exact when the
 * profit is unimodal between its probed neighbours). Quotes per source, any capacity up to
 * 2^128 - 1: <= 128 capacity probes + <= 129 seeds + 2 refines of <= 192 + SEARCH_BUDGET
 * splits = 2,689 at most.
 */
export function sizeFlashloan({
  sources, quote, maxBorrow, lotSize = null, gasUnits, baseFeePerGasWei, l1DataFeeWei,
  weiNumerator, weiDenominator, maxPriorityCapWei = MAX_UNITS, maxTxCostWei = MAX_UNITS,
  rollingBudgetWei = MAX_UNITS, bidShareBps = 5000n, minNetProfitWei = 0n,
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
    const step = lotSize === null ? 1n : uint(lotSize, "lotSize", 1n);
    const last = ceilDiv(cap, step);
    const amountAt = (i) => min(i * step, cap);
    const repayment = (amount) => amount + (source.kind === "AAVE"
      ? (amount * source.feeBps + BPS / 2n) / BPS : ceilDiv(amount * source.feeBps, BPS));
    const toWei = (profit) => profit >= 0n
      ? profit * numerator / denominator
      : -ceilDiv(-profit * numerator, denominator);
    // Gas is one constant per source, so the raw repayment-token profit orders lattice points
    // exactly as net wei does (toWei is monotone) at full token-unit resolution.
    let bestIndex = 0n;
    let bestAmount = 0n;
    let bestProfit = NO_QUOTE;
    const probed = [];
    function probe(i) {
      const amount = amountAt(i);
      const out = receive(amount);
      probed.push(i);
      if (out === null) return NO_QUOTE;
      const profit = out - repayment(amount);
      if (profit > bestProfit || (profit === bestProfit && amount < bestAmount)) {
        bestIndex = i;
        bestAmount = amount;
        bestProfit = profit;
      }
      return profit;
    }
    // Golden-section on lattice indices [a, b]; goldenStep(w) > w / 2 keeps c < e, and for
    // w > SCAN_WIDTH the reused interior point stays strictly inside the shrunk interval.
    function refine(a, b) {
      if (b - a > SCAN_WIDTH) {
        let c = b - goldenStep(b - a);
        let e = a + goldenStep(b - a);
        let fc = probe(c);
        let fe = probe(e);
        while (b - a > SCAN_WIDTH) {
          if (fc >= fe) {
            b = e; e = c; fe = fc;
            c = b - goldenStep(b - a);
            if (c <= a || c >= e) c = (a + e) >> 1n;
            fc = probe(c);
          } else {
            a = c; c = e; fc = fe;
            e = a + goldenStep(b - a);
            if (e <= c || e >= b) e = (c + b) >> 1n;
            fe = probe(e);
          }
        }
      }
      for (let i = a; i <= b; i++) probe(i);
    }
    // Golden-section between the best point's nearest probed neighbours (exact when the profit
    // is unimodal there); before the search it makes the incumbent strong so the bound prunes early.
    function refineAroundBest() {
      let lo = bestIndex;
      let hi = bestIndex;
      for (const i of probed) {
        if (i < bestIndex && (lo === bestIndex || i > lo)) lo = i;
        if (i > bestIndex && (hi === bestIndex || i < hi)) hi = i;
      }
      refine(lo, hi);
    }
    // Smallest raw profit whose rounded wei value clears gas (net > 0); nothing below it can win.
    const minWinProfit = ceilDiv((gasCostWei + 1n) * denominator, numerator);
    // A gap [l, r] with quote(r) <= q may still hold the winner iff this holds for its bound.
    const open = (l, bound) => bound >= minWinProfit
      && (bound > bestProfit || (bound === bestProfit && amountAt(l) < bestAmount));
    const queue = makeGapQueue();
    const pushGap = (l, r, q) => {
      if (l > r) return;
      const bound = q - repayment(amountAt(l));
      if (open(l, bound)) queue.push({ l, r, q, bound });
    };
    const seeds = [];
    for (let i = 1n; i < last; i <<= 1n) seeds.push(i);
    seeds.push(last);
    const seedOut = seeds.map((i) => { probe(i); return receive(amountAt(i)); });
    refineAroundBest();
    const polishedIndex = bestIndex;
    // amountAt(last) === cap is quotable, so every gap gets the nearest quotable seed to its right.
    let rightQuote = seedOut[seeds.length - 1];
    for (let k = seeds.length - 1; k >= 1; k--) {
      if (seedOut[k] !== null) rightQuote = seedOut[k];
      pushGap(seeds[k - 1] + 1n, seeds[k] - 1n, rightQuote);
    }
    let splits = 0;
    while (queue.size() > 0) {
      const gap = queue.peek();
      // The queue is ordered by (bound desc, l asc): once its head cannot win, nothing can.
      if (!open(gap.l, gap.bound)) { queue.clear(); break; }
      if (splits === SEARCH_BUDGET) break;
      splits += 1;
      queue.pop();
      const mid = gap.l + (gap.r - gap.l) / 2n;
      probe(mid);
      const midOut = receive(amountAt(mid));
      pushGap(gap.l, mid - 1n, midOut === null ? gap.q : midOut);
      pushGap(mid + 1n, gap.r, gap.q);
    }
    // Budget spent before the bound closed: refine again if the search moved the best point.
    if (queue.size() > 0 && bestIndex !== polishedIndex) refineAroundBest();
    const bestGross = bestProfit === NO_QUOTE ? 0n : toWei(bestProfit);
    const bestNet = bestGross - gasCostWei;
    if (bestAmount > 0n && bestNet > 0n && (!winner || bestNet > winner.netProfitWei)) {
      const priorityBidWei = computeProfitShareBidWei(bestNet, bidCap, bidShareBps, minNetProfitWei);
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

// -----------------------------------------------------------------------------
// Exact-BigInt Multi-Tick Uniswap V4 Q64.96 Swap Quoter
// Bit-for-bit parity with rust/apex-core/src/multichain_amm.rs::evm_v3_v4_quote
// -----------------------------------------------------------------------------

function delta0X96(lo, hi, liquidity, roundUp) {
  if (lo === hi) return 0n;
  const num = (liquidity * (hi - lo)) << Q96_SHIFT;
  const y = roundUp ? ceilDivPos(num, hi) : num / hi;
  const q = roundUp ? ceilDivPos(y, lo) : y / lo;
  return q <= MAX_UNITS ? q : null;
}

function delta1X96(lo, hi, liquidity, roundUp) {
  if (lo === hi) return 0n;
  const n = liquidity * (hi - lo);
  const q = n >> Q96_SHIFT;
  const out = roundUp && (n & Q96_MASK) !== 0n ? q + 1n : q;
  return out <= MAX_UNITS ? out : null;
}

function nextSqrtX96FromInput(s, liquidity, amount, zeroForOne) {
  if (amount === 0n) return s;
  if (zeroForOne) {
    const l96 = liquidity << Q96_SHIFT;
    const nxt = ceilDivPos(l96 * s, l96 + amount * s);
    return nxt <= MAX_UNITS ? nxt : null;
  }
  const nxt = s + ((amount << Q96_SHIFT) / liquidity);
  return nxt <= MAX_UNITS ? nxt : null;
}

function normalizeV4Ticks(rawTicks) {
  if (!Array.isArray(rawTicks) || rawTicks.length > MAX_V4_TICKS) {
    throw new RangeError(`ticks must be an array of at most ${MAX_V4_TICKS} entries`);
  }
  return rawTicks.map((t, i) => {
    let sqrtP;
    let net;
    if (Array.isArray(t) && t.length === 2) {
      sqrtP = uint(t[0], `ticks[${i}][0]`, V4_MIN_SQRT_PRICE_X96, V4_MAX_SQRT_PRICE_X96);
      net = toStrictBigInt(t[1], `ticks[${i}][1]`, { min: I128_MIN, max: I128_MAX });
    } else if (t && typeof t === "object") {
      const rawSqrt = t.sqrtPriceX96 ?? t.sqrt_price_x96;
      if (rawSqrt !== undefined && rawSqrt !== null) {
        sqrtP = uint(rawSqrt, `ticks[${i}].sqrtPriceX96`, V4_MIN_SQRT_PRICE_X96, V4_MAX_SQRT_PRICE_X96);
      } else if (t.tick !== undefined && t.tick !== null) {
        sqrtP = tickToSqrtPriceX96(t.tick);
        if (sqrtP < V4_MIN_SQRT_PRICE_X96 || sqrtP > V4_MAX_SQRT_PRICE_X96) {
          throw new RangeError(`ticks[${i}].tick sqrtPriceX96 out of range`);
        }
      } else {
        throw new RangeError(`ticks[${i}] requires sqrtPriceX96 or tick`);
      }
      net = toStrictBigInt(t.liquidityNet ?? t.liquidity_net, `ticks[${i}].liquidityNet`, { min: I128_MIN, max: I128_MAX });
    } else {
      throw new RangeError(`invalid V4 tick at index ${i}`);
    }
    return [sqrtP, net];
  });
}

function parseV4Pool(rawPool, { allowBoundaryLockedLimit = false } = {}) {
  if (!rawPool || typeof rawPool !== "object") {
    throw new TypeError("UniV4 pool must be an object");
  }
  const s0 = uint(rawPool.sqrtPriceX96 ?? rawPool.sqrt_price_x96, "sqrtPriceX96", V4_MIN_SQRT_PRICE_X96, V4_MAX_SQRT_PRICE_X96);
  const liq0 = uint(rawPool.liquidity, "liquidity", 0n, MAX_UNITS);
  const zeroForOne = rawPool.zeroForOne ?? rawPool.zero_for_one;
  if (typeof zeroForOne !== "boolean") throw new RangeError("zeroForOne must be a boolean");
  const feePpm = uint(rawPool.feePpm ?? rawPool.fee_ppm, "feePpm", 0n, PPM - 1n);
  const hookFeePpm = uint(rawPool.hookFeePpm ?? rawPool.hook_fee_ppm ?? 0n, "hookFeePpm", 0n, PPM - 1n);
  const totalFeePpm = feePpm + hookFeePpm;
  if (totalFeePpm >= PPM) throw new RangeError("total fee (feePpm + hookFeePpm) must be below 1,000,000");
  const ticks = normalizeV4Ticks(rawPool.ticks ?? []);
  const rawLimit = rawPool.sqrtPriceLimitX96 ?? rawPool.sqrt_price_limit_x96;
  let limit;
  if (rawLimit !== undefined && rawLimit !== null) {
    limit = uint(rawLimit, "sqrtPriceLimitX96", V4_MIN_SQRT_PRICE_X96, V4_MAX_SQRT_PRICE_X96);
  } else if (ticks.length === 0 && rawPool.tick !== undefined && rawPool.tick !== null
    && rawPool.spacing !== undefined && rawPool.spacing !== null) {
    limit = max(V4_MIN_SQRT_PRICE_LIMIT, min(v4TickPriceLimit({ tick: rawPool.tick, spacing: rawPool.spacing, zeroForOne }), V4_MAX_SQRT_PRICE_X96));
  } else {
    limit = zeroForOne ? V4_MIN_SQRT_PRICE_LIMIT : V4_MAX_SQRT_PRICE_X96;
  }
  const boundaryLocked = zeroForOne ? limit >= s0 : limit <= s0;
  if (boundaryLocked && !allowBoundaryLockedLimit) {
    throw new RangeError("sqrtPriceLimitX96 must lie strictly beyond sqrtPriceX96 in the swap direction");
  }
  let prev = s0;
  for (let idx = 0; idx < ticks.length; idx++) {
    const v = ticks[idx][0];
    const ordered = zeroForOne ? (idx === 0 ? v <= prev : v < prev) : v > prev;
    if (!ordered) throw new RangeError("ticks must run strictly in the swap direction from sqrtPriceX96");
    prev = v;
  }
  return { s0, liq0, zeroForOne, feePpm, hookFeePpm, totalFeePpm, limit, ticks, boundaryLocked };
}

function runUniV4MultiTick(amt, cfg) {
  let s = cfg.s0;
  let liquidity = cfg.liq0;
  let remaining = amt;
  let used = 0n;
  let feeTotal = 0n;
  let hookFeeTotal = 0n;
  let outTotal = 0n;
  let i = 0;
  const { zeroForOne, totalFeePpm, hookFeePpm, limit, ticks } = cfg;

  while (remaining > 0n && s !== limit) {
    const tick = i < ticks.length && (zeroForOne ? ticks[i][0] >= limit : ticks[i][0] <= limit)
      ? ticks[i]
      : null;
    const target = tick === null ? limit : tick[0];
    if (target !== s && liquidity === 0n) {
      if (tick === null) throw new RangeError("zero liquidity where input remains");
      s = target;
    } else if (target !== s) {
      const lessFee = (remaining * (PPM - totalFeePpm)) / PPM;
      const toTarget = zeroForOne
        ? delta0X96(target, s, liquidity, true)
        : delta1X96(s, target, liquidity, true);
      const reached = toTarget !== null && toTarget <= lessFee;
      const next = reached ? target : nextSqrtX96FromInput(s, liquidity, lessFee, zeroForOne);
      const loBound = s < target ? s : target;
      const hiBound = s > target ? s : target;
      if (next === null || next < loBound || next > hiBound) {
        throw new RangeError("internal: next sqrt price invariant failed");
      }
      const stepIn = reached
        ? toTarget
        : zeroForOne
          ? delta0X96(next, s, liquidity, true)
          : delta1X96(s, next, liquidity, true);
      if (stepIn === null || stepIn > remaining) {
        throw new RangeError("internal: step input invariant failed");
      }
      const stepOut = zeroForOne
        ? delta1X96(next, s, liquidity, false)
        : delta0X96(s, next, liquidity, false);
      if (stepOut === null) throw new RangeError("overflow: step output exceeds u128");
      const stepFee = next !== target
        ? remaining - stepIn
        : ceilDivPos(stepIn * totalFeePpm, PPM - totalFeePpm);
      if (stepIn + stepFee > remaining) {
        throw new RangeError("internal: step fee invariant failed");
      }
      let stepHookFee = 0n;
      if (hookFeePpm > 0n && stepFee > 0n) {
        const hf = ceilDivPos(stepFee * hookFeePpm, totalFeePpm);
        stepHookFee = hf < stepFee ? hf : stepFee;
      }
      const spent = stepIn + stepFee;
      remaining -= spent;
      used += spent;
      feeTotal += stepFee;
      hookFeeTotal += stepHookFee;
      outTotal += stepOut;
      if (outTotal > MAX_UNITS) throw new RangeError("overflow: total output exceeds u128");
      s = next;
    }
    if (tick !== null && s === target) {
      const net = tick[1];
      liquidity = zeroForOne ? liquidity - net : liquidity + net;
      if (liquidity < 0n || liquidity > MAX_UNITS) {
        throw new RangeError("crossing a tick drives liquidity out of range");
      }
      i += 1;
    }
  }
  return {
    amountInUsed: used,
    fee: feeTotal,
    hookFee: hookFeeTotal,
    amountOut: outTotal,
    sqrtPriceEndX96: s,
    liquidityEnd: liquidity,
    ticksCrossed: i,
    exhausted: remaining > 0n,
  };
}

/** Exact-BigInt Q64.96 multi-tick UniV4 quote matching rust/apex-core/src/multichain_amm.rs::evm_v3_v4_quote. */
export function quoteUniV4MultiTick(amountIn, rawPool) {
  const amt = uint(amountIn, "amountIn");
  const cfg = parseV4Pool(rawPool, { allowBoundaryLockedLimit: false });
  return runUniV4MultiTick(amt, cfg);
}

/**
 * Pure exact-BigInt multi-tick Uniswap V4 quote function `(amount) => BigInt | null`.
 * Matches single-tick quote bit-for-bit inside the current tick interval, crosses verified
 * initialized ticks cleanly (`liquidity += liquidityNet` / `-= liquidityNet`), and fails
 * closed (`null`) if input exhausts liquidity or crosses past the verified price limit.
 */
export function makeUniV4MultiTickQuote(rawPool) {
  const cfg = parseV4Pool(rawPool, { allowBoundaryLockedLimit: true });
  const detail = (amount) => {
    const amt = uint(amount, "amountIn");
    if (amt === 0n) {
      return {
        amountInUsed: 0n, fee: 0n, hookFee: 0n, amountOut: 0n,
        sqrtPriceEndX96: cfg.s0, liquidityEnd: cfg.liq0, ticksCrossed: 0, exhausted: false,
      };
    }
    if (cfg.boundaryLocked) return null;
    try {
      const res = runUniV4MultiTick(amt, cfg);
      return !res.exhausted && res.amountInUsed === amt ? res : null;
    } catch {
      return null;
    }
  };
  const quote = (amount) => {
    const res = detail(amount);
    return res === null ? null : res.amountOut;
  };
  quote.detail = detail;
  quote.sqrtPriceLimitX96 = cfg.limit;
  quote.ticks = cfg.ticks;
  return quote;
}

// -----------------------------------------------------------------------------
// Cross-DEX Split-Liquidation Exit (Fluid DEX T1 + UniV4 Multi-Tick Simultaneous Split)
// Pure exact-BigInt water-filling + multi-peak golden-section refinement.
// Invariant: split output >= best single-venue quote for every input size.
// -----------------------------------------------------------------------------

function normalizeSplitQuotes(quotes) {
  if (!Array.isArray(quotes) || quotes.length === 0 || quotes.length > MAX_SPLIT_VENUES) {
    throw new RangeError(`quotes must be a non-empty array of at most ${MAX_SPLIT_VENUES} quote functions`);
  }
  return quotes.map((entry, idx) => {
    const fn = typeof entry === "function" ? entry : entry?.quote;
    if (typeof fn !== "function") throw new TypeError(`quotes[${idx}] must be a function or { quote }`);
    return fn;
  });
}

function makeCachedEval(fn) {
  const cache = new Map();
  return (x) => {
    if (x === 0n) return 0n;
    if (cache.has(x)) return cache.get(x);
    const out = fn(x);
    const val = out === null || out === undefined ? null : uint(out, "split quote output");
    cache.set(x, val);
    return val;
  };
}

function findVenueCapacity(evalFn, maxInput, capState = null) {
  if (maxInput === 0n) return { cap: 0n, outAtMax: 0n };
  if (capState?.exactCap !== null && capState?.exactCap !== undefined) {
    if (maxInput <= capState.exactCap) {
      const atMax = evalFn(maxInput);
      if (atMax !== null) {
        return atMax > 0n ? { cap: maxInput, outAtMax: atMax } : { cap: 0n, outAtMax: null };
      }
    } else {
      if (capState.exactCap === 0n) return { cap: 0n, outAtMax: null };
      const outAtCap = evalFn(capState.exactCap);
      return outAtCap !== null && outAtCap > 0n
        ? { cap: capState.exactCap, outAtMax: null }
        : { cap: 0n, outAtMax: null };
    }
  }
  const atMax = evalFn(maxInput);
  if (atMax !== null) {
    if (atMax === 0n) return { cap: 0n, outAtMax: null };
    if (capState && maxInput > capState.knownFeasible) capState.knownFeasible = maxInput;
    return { cap: maxInput, outAtMax: atMax };
  }
  if (evalFn(1n) === null) {
    if (capState) capState.exactCap = 0n;
    return { cap: 0n, outAtMax: null };
  }
  let lo = capState && capState.knownFeasible >= 1n && capState.knownFeasible < maxInput ? capState.knownFeasible : 1n;
  let hi = maxInput;
  while (lo + 1n < hi) {
    const mid = (lo + hi) >> 1n;
    if (evalFn(mid) === null) hi = mid;
    else lo = mid;
  }
  if (capState) {
    capState.exactCap = lo;
    if (lo > capState.knownFeasible) capState.knownFeasible = lo;
  }
  const outAtCap = evalFn(lo);
  if (outAtCap === null || outAtCap === 0n) return { cap: 0n, outAtMax: null };
  return { cap: lo, outAtMax: null };
}

function goldenStep(width) {
  const d = (width * GOLDEN_NUM) / GOLDEN_DEN;
  const half = (width >> 1n) + 1n;
  return d > half ? d : half;
}

function optimizeTwoVenues(total, evalA, evalB, capA, capB, { gridPoints = 12, maxSteps = 28 } = {}) {
  const lo = total > capB ? total - capB : 0n;
  const hi = min(capA, total);
  if (lo > hi) return null;

  const evalPair = (xA) => {
    const xB = total - xA;
    const outA = evalA(xA);
    if (outA === null) return null;
    const outB = evalB(xB);
    if (outB === null) return null;
    return { xA, xB, outA, outB, totalOut: outA + outB };
  };

  let best = null;
  const consider = (res) => {
    if (res !== null && (best === null || res.totalOut > best.totalOut)) best = res;
  };

  consider(evalPair(lo));
  consider(evalPair(hi));
  if (hi - lo <= 8n) {
    for (let x = lo + 1n; x < hi; x++) consider(evalPair(x));
    return best;
  }

  // Coarse grid sweep detects non-concave humps (e.g. UniV4 multi-tick liquidity jumps).
  const steps = BigInt(Math.max(4, Math.min(64, Number(gridPoints) || 16)));
  const samples = [];
  for (let i = 0n; i <= steps; i++) {
    const x = i === steps ? hi : lo + ((hi - lo) * i) / steps;
    if (samples.length && samples[samples.length - 1].x === x) continue;
    const res = evalPair(x);
    consider(res);
    samples.push({ x, res });
  }

  // Refine up to the top 2 competitive local peaks via exact BigInt golden-section search.
  const peaks = [];
  for (let i = 0; i < samples.length; i++) {
    const cur = samples[i].res?.totalOut ?? -1n;
    if (cur < 0n) continue;
    const leftVal = i > 0 ? (samples[i - 1].res?.totalOut ?? -1n) : -1n;
    const rightVal = i + 1 < samples.length ? (samples[i + 1].res?.totalOut ?? -1n) : -1n;
    if (cur >= leftVal && cur >= rightVal) peaks.push({ i, val: cur });
  }
  peaks.sort((a, b) => (b.val > a.val ? 1 : b.val < a.val ? -1 : a.i - b.i));
  const refineList = peaks.length >= 2 && peaks[1].val * 20n >= peaks[0].val * 19n
    ? peaks.slice(0, 2)
    : peaks.slice(0, 1);

  for (const peak of refineList) {
    let a = samples[Math.max(0, peak.i - 1)].x;
    let b = samples[Math.min(samples.length - 1, peak.i + 1)].x;
    if (b - a <= 8n) {
      for (let x = a; x <= b; x++) consider(evalPair(x));
      continue;
    }
    const step0 = goldenStep(b - a);
    let c = b - step0;
    let e = a + step0;
    if (c <= a) c = a + 1n;
    if (e >= b) e = b - 1n;
    if (c >= e) {
      c = a + ((b - a) / 3n);
      e = b - ((b - a) / 3n);
    }
    let fc = evalPair(c);
    let fe = evalPair(e);
    consider(fc);
    consider(fe);
    for (let iter = 0; iter < maxSteps && b - a > 8n; iter++) {
      if ((fc?.totalOut ?? -1n) >= (fe?.totalOut ?? -1n)) {
        b = e;
        e = c;
        fe = fc;
        const w = b - a;
        if (w <= 8n) break;
        const st = goldenStep(w);
        c = b - st;
        if (c <= a || c >= e) c = (a + e) >> 1n;
        if (c <= a || c >= e) break;
        fc = evalPair(c);
        consider(fc);
      } else {
        a = c;
        c = e;
        fc = fe;
        const w = b - a;
        if (w <= 8n) break;
        const st = goldenStep(w);
        e = a + st;
        if (e >= b || e <= c) e = (c + b) >> 1n;
        if (e >= b || e <= c) break;
        fe = evalPair(e);
        consider(fe);
      }
    }
    if (b - a <= 8n) {
      for (let x = a; x <= b; x++) consider(evalPair(x));
    }
  }
  return best;
}

/**
 * Exact-BigInt optimal split exit across 1..16 venues (e.g. Fluid DEX T1 + UniV4 multi-tick).
 * Returns `{ totalOut, allocations, outputs, singleBestOut, singleBestIndex }` or `null`.
 * Invariant: `totalOut >= singleBestOut` and `sum(allocations) === amount`.
 */
export function quoteSplitExit(amount, quotes, { gridPoints = 12, maxSteps = 28, capStates = null } = {}) {
  const fns = normalizeSplitQuotes(quotes);
  const total = uint(amount, "split input amount");
  const k = fns.length;
  if (total === 0n) {
    return {
      totalOut: 0n,
      allocations: Array(k).fill(0n),
      outputs: Array(k).fill(0n),
      singleBestOut: 0n,
      singleBestIndex: 0,
    };
  }
  const evals = fns.map(makeCachedEval);
  const caps = new Array(k);
  let capSum = 0n;
  let singleBestOut = null;
  let singleBestIndex = -1;
  for (let i = 0; i < k; i++) {
    const { cap, outAtMax } = findVenueCapacity(evals[i], total, capStates ? capStates[i] : null);
    caps[i] = cap;
    capSum += cap;
    if (outAtMax !== null && (singleBestOut === null || outAtMax > singleBestOut)) {
      singleBestOut = outAtMax;
      singleBestIndex = i;
    }
  }
  if (capSum < total) return null;

  if (k === 1) {
    return {
      totalOut: singleBestOut,
      allocations: [total],
      outputs: [singleBestOut],
      singleBestOut,
      singleBestIndex: 0,
    };
  }

  let alloc;
  let outs;
  let totalOut;

  if (k === 2) {
    const res = optimizeTwoVenues(total, evals[0], evals[1], caps[0], caps[1], { gridPoints, maxSteps });
    if (res === null) return null;
    alloc = [res.xA, res.xB];
    outs = [res.outA, res.outB];
    totalOut = res.totalOut;
  } else {
    // Progressive exact-BigInt discrete water-filling + 2-pass pairwise exact coordinate refinement.
    alloc = Array(k).fill(0n);
    outs = Array(k).fill(0n);
    let rem = total;

    const allocateStep = (chunk) => {
      let bestIdx = -1;
      let bestDelta = 0n;
      let bestGain = -1n;
      let bestNewOut = 0n;
      for (let i = 0; i < k; i++) {
        const room = caps[i] - alloc[i];
        if (room <= 0n) continue;
        const delta = min(chunk, min(room, rem));
        const nextOut = evals[i](alloc[i] + delta);
        if (nextOut === null) continue;
        const gain = nextOut - outs[i];
        if (bestIdx === -1 || gain * bestDelta > bestGain * delta) {
          bestIdx = i;
          bestDelta = delta;
          bestGain = gain;
          bestNewOut = nextOut;
        }
      }
      if (bestIdx === -1) return false;
      alloc[bestIdx] += bestDelta;
      outs[bestIdx] = bestNewOut;
      rem -= bestDelta;
      return true;
    };

    const coarseChunk = max(1n, total / 32n);
    for (let s = 0; s < 64 && rem > 0n; s++) {
      const chunk = rem >= coarseChunk ? coarseChunk : max(1n, rem / 8n);
      if (!allocateStep(chunk)) return null;
    }
    for (let tail = 0; tail < k + 4 && rem > 0n; tail++) {
      if (!allocateStep(rem)) return null;
    }
    if (rem > 0n) return null;

    for (let pass = 0; pass < 2; pass++) {
      let improved = false;
      for (let i = 0; i < k; i++) {
        for (let j = i + 1; j < k; j++) {
          const pairTotal = alloc[i] + alloc[j];
          if (pairTotal === 0n) continue;
          const res = optimizeTwoVenues(pairTotal, evals[i], evals[j], caps[i], caps[j], {
            gridPoints: Math.min(16, gridPoints),
            maxSteps: Math.min(64, maxSteps),
          });
          if (res !== null && res.totalOut > outs[i] + outs[j]) {
            alloc[i] = res.xA;
            alloc[j] = res.xB;
            outs[i] = res.outA;
            outs[j] = res.outB;
            improved = true;
          }
        }
      }
      if (!improved) break;
    }
    totalOut = outs.reduce((acc, v) => acc + v, 0n);
  }

  // Strictly enforce split >= best single venue (on ties prefer single venue for lower gas).
  if (singleBestOut !== null && singleBestOut >= totalOut) {
    alloc = Array(k).fill(0n);
    outs = Array(k).fill(0n);
    alloc[singleBestIndex] = total;
    outs[singleBestIndex] = singleBestOut;
    totalOut = singleBestOut;
  }

  return { totalOut, allocations: alloc, outputs: outs, singleBestOut, singleBestIndex };
}

/**
 * Pure exact-BigInt cross-DEX split-exit quote function `(amount) => BigInt | null`.
 * Drops directly into `sizeFlashloan({ quote, ... })` and exposes `.detail(amount)`.
 */
export function makeSplitExitQuote(quotes, options = {}) {
  const fns = normalizeSplitQuotes(quotes);
  const memo = new Map();
  const capStates = fns.map(() => ({ exactCap: null, knownFeasible: 0n }));
  const detail = (amount) => {
    const amt = uint(amount, "split input amount");
    if (memo.has(amt)) return memo.get(amt);
    const res = quoteSplitExit(amt, fns, { ...options, capStates });
    if (memo.size >= 4096) memo.clear();
    memo.set(amt, res);
    return res;
  };
  const splitQuote = (amount) => {
    const res = detail(amount);
    return res === null ? null : res.totalOut;
  };
  splitQuote.detail = detail;
  return splitQuote;
}
