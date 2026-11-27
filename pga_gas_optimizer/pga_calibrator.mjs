// APEX Wave 18-C: EIP-1559 Nash-equilibrium PGA tip calibrator (pure functions, ZERO I/O, ZERO dependencies).
//
// Pure Lane A / advisory only (PGA_LIVE_CAPABLE = false): this module never signs, never sends, never reads a key,
// never touches the network and never reads a clock (callers pass nowMs / observedMs). Every wei / gwei / bps /
// USD-micros quantity is an exact BigInt; the only float that is ever read is the RPC's own `gasUsedRatio`, which is
// converted once, at the boundary, to integer basis points (a utilisation ratio, not money).
//
// Math (matches apex/mev_gas_and_pga_game_theory.py, Regime 1/2 "symmetric k-rival first-price PGA"):
//   V      = grossProfitWei - baseFeeWei * estGas                       net surplus BEFORE any priority tip
//   cost   = tip * estGas                                               what the tip burns
//   s      = cost / V                                                   bid share of the pre-tip surplus
//   P_win  = f_inc * G(tip)^n                                           n = competitorCount (rivals, NOT counting us)
//   EV     = P_win * (V - cost) - (1 - P_win) * R(tip)                  R(tip) = (baseFee + tip) * estGas * revertBp / 1e4
//
//   Python parity: its `rival_count` k counts ALL bidders including us, so k = competitorCount + 1 and
//   P_win = f_lat * s^(k-1) = f_inc * s^competitorCount. With R = 0 the first-order condition gives the Bayes-Nash share
//   s_bn = (k-1)/k = n/(n+1); with a constant revert gas R0 it gives s_adj = s_bn * (1 + R0/V). Both are used as search
//   candidates and reported (`bayesNashTipWei`, `revertAdjustedBayesNashTipWei`).
//
//   G(tip) is the CDF of ONE rival's tip: "symmetric" G = s, "empirical" = piecewise-linear over the median
//   eth_feeHistory reward percentiles, "conservative" (default) = min of both (never more optimistic than either).
//
// Hard caps on the tip (all exact): maxBidShareBp of V, maxGasGwei on the effective gas price, the profit floor
// (win branch must keep >= minNetProfitUsdMicros) and, on HyperEVM 999, the 2.5M-gas small-block ceiling.
//
// Decisions: BID | BACKOFF_GAS_WAR | REJECT_NEGATIVE_EV | REJECT_GAS_CAP. Corrupt / stale / negative / overflowing input
// does NOT map to a decision: it throws PgaInputError (fail closed, nothing is advised).

export const SCHEMA = "apex.pga_gas_optimizer.calibration.v1";
export const PGA_LIVE_CAPABLE = false;

export const BPS = 10_000n;
export const GWEI = 1_000_000_000n;
export const E18 = 10n ** 18n;
export const UINT128_MAX = (1n << 128n) - 1n;

export const HYPEREVM_CHAIN_ID = 999;
export const HYPEREVM_MAX_TX_GAS = 2_500_000n; // small-block ceiling (Python HYPEREVM_MAX_TX_GAS)
export const MAX_EST_GAS = 1_000_000_000n; // Python _MAX_GAS_LIMIT
export const MAX_COMPETITORS = 64;
export const DEFAULT_MAX_AGE_MS = 5_000; // Python DEFAULT_MAX_AGE_MS
export const SEARCH_GRID = 200n;
export const EXHAUSTIVE_RANGE = 2_048n; // tip ranges this small are scanned wei by wei

export const DECISION = Object.freeze({
  BID: "BID",
  BACKOFF_GAS_WAR: "BACKOFF_GAS_WAR",
  REJECT_NEGATIVE_EV: "REJECT_NEGATIVE_EV",
  REJECT_GAS_CAP: "REJECT_GAS_CAP",
});
export const MODELS = Object.freeze(["conservative", "empirical", "symmetric"]);

export const DEFAULT_WAR_PARAMS = Object.freeze({
  surgeRatioBp: 15_000, // latest top-percentile tip >= 1.5x the median of the earlier blocks ...
  risingRun: 3, // ... or this many strictly rising blocks in a row (both only count above the EV threshold)
  revertStreak: 3, // consecutive trailing reverts of OUR transactions
  revertRateBp: 5_000, // revert share of the recent window ...
  revertRateMinSamples: 4, // ... once this many outcomes are known
  cooldownBlocks: 5, // advised backoff length
});

export class PgaInputError extends Error {
  constructor(message) {
    super(message);
    this.name = "PgaInputError";
  }
}

// --------------------------------------------------------------------------- strict parsing

const DEC_RE = /^(0|[1-9][0-9]{0,38})$/;
const HEX_QUANTITY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/; // JSON-RPC QUANTITY: no leading zeros, <= 128 bits
const GWEI_RE = /^(0|[1-9][0-9]{0,15})(\.[0-9]{1,9})?$/;
const FORBIDDEN_KEY_RE = /(private|secret|mnemonic|seed|passphrase|password|apikey|api_key|token|credential)/i;

const isPlainObject = (v) =>
  v !== null && typeof v === "object" && !Array.isArray(v) && [Object.prototype, null].includes(Object.getPrototypeOf(v));

/** Strict non-negative integer: bigint | safe-integer number | canonical decimal or 0x hex string. Never a float/bool. */
export function toBig(value, name, { min = 0n, max = UINT128_MAX } = {}) {
  let v;
  if (typeof value === "bigint") v = value;
  else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) throw new PgaInputError(`${name} must be a safe integer (got ${String(value)})`);
    v = BigInt(value);
  } else if (typeof value === "string") {
    if (DEC_RE.test(value) || HEX_QUANTITY_RE.test(value)) v = BigInt(value);
    else throw new PgaInputError(`${name} is not a canonical non-negative integer string`);
  } else throw new PgaInputError(`${name} must be a bigint, safe integer or integer string (got ${typeof value})`);
  if (v < min || v > max) throw new PgaInputError(`${name} out of range [${min}, ${max}]`);
  return v;
}

const toInt = (value, name, min, max) => Number(toBig(value, name, { min: BigInt(min), max: BigInt(max) }));

/** JSON-RPC QUANTITY ("0x0", "0x1a"); anything else (leading zeros, upper 0X, negative, >128 bit, non-string) is corrupt. */
export function hexQuantity(value, name) {
  if (typeof value !== "string" || !HEX_QUANTITY_RE.test(value)) throw new PgaInputError(`${name} is not a valid hex QUANTITY`);
  return BigInt(value);
}

/** "12" | "0.25" | 12 | 12n gwei -> wei (exact, up to 9 decimals; fractional gwei must be a string, never a float). */
export function gweiToWei(value, name) {
  let text;
  if (typeof value === "bigint") text = value.toString();
  else if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value < 0) throw new PgaInputError(`${name} must be a non-negative integer (use a string for fractional gwei)`);
    text = String(value);
  } else if (typeof value === "string") text = value;
  else throw new PgaInputError(`${name} must be a gwei string or integer`);
  if (!GWEI_RE.test(text)) throw new PgaInputError(`${name} is not a valid gwei amount`);
  const [whole, frac = ""] = text.split(".");
  return BigInt(whole) * GWEI + BigInt(frac.padEnd(9, "0"));
}

export const floorDiv = (a, b) => {
  const q = a / b;
  return a % b !== 0n && a < 0n !== b < 0n ? q - 1n : q;
};
export const ceilDiv = (a, b) => -floorDiv(-a, b);
const minBig = (...xs) => xs.reduce((m, x) => (x < m ? x : m));
const maxBig = (a, b) => (a > b ? a : b);
const cmpBig = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

export function medianBig(values) {
  if (!values.length) throw new PgaInputError("median of an empty series");
  const s = [...values].sort(cmpBig);
  const mid = s.length >> 1;
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2n;
}

/** Recursively turns bigint into decimal strings so the result is JSON-safe and lossless. */
export function toJsonSafe(value) {
  if (typeof value === "bigint") return value.toString();
  if (Array.isArray(value)) return value.map(toJsonSafe);
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, toJsonSafe(v)]));
  if (typeof value === "number" && !Number.isFinite(value)) throw new PgaInputError("non-finite number in output");
  return value;
}

/** Bayes-Nash bid share n/(n+1) in bps (Python s_bn = (k-1)/k with k = n+1). */
export const bayesNashShareBp = (competitorCount) => {
  const n = BigInt(competitorCount);
  return (n * BPS) / (n + 1n);
};

// --------------------------------------------------------------------------- eth_feeHistory

function validatePercentiles(p) {
  if (!Array.isArray(p) || p.length < 1 || p.length > 9) throw new PgaInputError("percentiles must be an array of 1..9 integers");
  let prev = 0;
  for (const x of p) {
    if (!Number.isSafeInteger(x) || x < 1 || x > 99 || x <= prev) throw new PgaInputError("percentiles must be strictly ascending integers in 1..99");
    prev = x;
  }
  return Object.freeze([...p]);
}

/**
 * Exact parse of an eth_feeHistory result. Fail closed on anything that is not a perfectly formed answer:
 * baseFeePerGas must have blockCount+1 entries, reward must be blockCount rows of exactly percentiles.length
 * non-decreasing hex QUANTITYs, gasUsedRatio finite in [0,1].
 */
export function parseFeeHistory(raw, { percentiles, maxBlocks = 1024 } = {}) {
  if (!isPlainObject(raw)) throw new PgaInputError("feeHistory must be an object");
  const pct = validatePercentiles(percentiles);
  const oldestBlock = hexQuantity(raw.oldestBlock, "feeHistory.oldestBlock");
  if (!Array.isArray(raw.baseFeePerGas) || !Array.isArray(raw.gasUsedRatio) || !Array.isArray(raw.reward)) {
    throw new PgaInputError("feeHistory needs baseFeePerGas, gasUsedRatio and reward arrays");
  }
  const n = raw.gasUsedRatio.length;
  if (n < 1 || n > maxBlocks) throw new PgaInputError(`feeHistory block count ${n} outside 1..${maxBlocks}`);
  if (raw.baseFeePerGas.length !== n + 1) throw new PgaInputError("feeHistory.baseFeePerGas must have blockCount+1 entries");
  if (raw.reward.length !== n) throw new PgaInputError("feeHistory.reward must have blockCount rows");
  const baseFeePerGas = raw.baseFeePerGas.map((x, i) => hexQuantity(x, `feeHistory.baseFeePerGas[${i}]`));
  const gasUsedRatioBps = raw.gasUsedRatio.map((r, i) => {
    if (typeof r !== "number" || !Number.isFinite(r) || r < 0 || r > 1) throw new PgaInputError(`feeHistory.gasUsedRatio[${i}] must be a finite number in [0,1]`);
    return BigInt(Math.round(r * 10_000));
  });
  const reward = raw.reward.map((row, i) => {
    if (!Array.isArray(row) || row.length !== pct.length) throw new PgaInputError(`feeHistory.reward[${i}] must have ${pct.length} entries`);
    const vals = row.map((x, j) => hexQuantity(x, `feeHistory.reward[${i}][${j}]`));
    for (let j = 1; j < vals.length; j++) if (vals[j] < vals[j - 1]) throw new PgaInputError(`feeHistory.reward[${i}] percentiles are not non-decreasing`);
    return Object.freeze(vals);
  });
  return Object.freeze({ oldestBlock, blockCount: n, baseFeePerGas, gasUsedRatioBps, reward, percentiles: pct });
}

/** Per-percentile median and latest tips, the projected next base fee, and the top-percentile tip series. */
export function summarizeFeeHistory(fh) {
  const n = fh.blockCount;
  const medianTipsWei = fh.percentiles.map((_, j) => medianBig(fh.reward.map((row) => row[j])));
  const top = fh.percentiles.length - 1;
  return Object.freeze({
    percentiles: fh.percentiles,
    blockCount: n,
    nextBaseFeeWei: fh.baseFeePerGas[n], // the n+1-th entry IS the next block's base fee
    latestBaseFeeWei: fh.baseFeePerGas[n - 1],
    medianTipsWei,
    latestTipsWei: fh.reward[n - 1],
    topTipSeriesWei: fh.reward.map((row) => row[top]),
    avgGasUsedBps: fh.gasUsedRatioBps.reduce((a, b) => a + b, 0n) / BigInt(n),
  });
}

// --------------------------------------------------------------------------- gas-war spiral detector

/**
 * A gas war = the top-of-block tip is running away ABOVE the largest tip we would profitably pay (surge vs the
 * earlier blocks, or a strictly rising run), or our own transactions keep reverting (streak / rate).
 * `topTips` is oldest -> newest; `recentReverts` is oldest -> newest booleans (true = our tx reverted).
 */
export function detectGasWar({ topTips, tipThresholdWei, recentReverts = [], params = {} }) {
  const p = { ...DEFAULT_WAR_PARAMS, ...params };
  const reasons = [];
  const n = topTips.length;
  const latest = n ? topTips[n - 1] : 0n;
  const prior = n > 1 ? topTips.slice(0, n - 1) : [];
  const priorMedian = prior.length ? medianBig(prior) : 0n;
  const aboveThreshold = latest > tipThresholdWei;
  if (aboveThreshold && prior.length) {
    const surged = priorMedian === 0n ? latest > 0n : latest * BPS >= priorMedian * BigInt(p.surgeRatioBp);
    if (surged) reasons.push("TIP_SURGE_ABOVE_EV_THRESHOLD");
    let run = 0;
    for (let i = n - 1; i > 0 && topTips[i] > topTips[i - 1]; i--) run++;
    if (run >= p.risingRun) reasons.push("TIP_ESCALATION_ABOVE_EV_THRESHOLD");
  }
  const window = recentReverts.slice(-32);
  let streak = 0;
  for (let i = window.length - 1; i >= 0 && window[i] === true; i--) streak++;
  const reverted = window.filter((x) => x === true).length;
  const revertRateBps = window.length ? (BigInt(reverted) * BPS) / BigInt(window.length) : 0n;
  if (streak >= p.revertStreak) reasons.push("CONSECUTIVE_REVERTS");
  else if (window.length >= p.revertRateMinSamples && revertRateBps >= BigInt(p.revertRateBp)) reasons.push("HIGH_REVERT_RATE");
  return {
    detected: reasons.length > 0,
    reasons,
    cooldownBlocks: p.cooldownBlocks,
    latestTopTipWei: latest,
    priorMedianTopTipWei: priorMedian,
    tipThresholdWei,
    revertStreak: streak,
    revertRateBps,
  };
}

// --------------------------------------------------------------------------- input normalisation

function normalizeWarParams(w) {
  if (w === undefined) return {};
  if (!isPlainObject(w)) throw new PgaInputError("war must be an object");
  const out = {};
  for (const k of Object.keys(w)) {
    if (!(k in DEFAULT_WAR_PARAMS)) throw new PgaInputError(`unknown war parameter ${k}`);
    out[k] = toInt(w[k], `war.${k}`, 1, 1_000_000);
  }
  return out;
}

export function normalizeInput(input) {
  if (!isPlainObject(input)) throw new PgaInputError("input must be an object");
  for (const k of Object.keys(input)) {
    if (FORBIDDEN_KEY_RE.test(k)) throw new PgaInputError(`forbidden credential-like key rejected: ${k}`);
  }
  for (const k of ["chainId", "grossProfitWei", "estGas", "baseFeeWei", "feeHistory", "feeHistoryPercentiles", "competitorCount",
    "revertGasFractionBp", "nativePriceUsdMicros", "maxGasGwei", "observedMs", "nowMs"]) {
    if (input[k] === undefined || input[k] === null) throw new PgaInputError(`missing required input ${k}`);
  }
  const model = input.model ?? "conservative";
  if (!MODELS.includes(model)) throw new PgaInputError(`model must be one of ${MODELS.join("|")}`);
  const recentReverts = input.recentReverts ?? [];
  if (!Array.isArray(recentReverts) || recentReverts.length > 4096 || recentReverts.some((x) => typeof x !== "boolean")) {
    throw new PgaInputError("recentReverts must be an array of booleans");
  }
  const chainId = toInt(input.chainId, "chainId", 1, Number.MAX_SAFE_INTEGER);
  let smallBlockCapGas = null;
  if (input.smallBlockCapGas !== undefined && input.smallBlockCapGas !== null) smallBlockCapGas = toBig(input.smallBlockCapGas, "smallBlockCapGas", { min: 1n, max: MAX_EST_GAS });
  if (chainId === HYPEREVM_CHAIN_ID) smallBlockCapGas = smallBlockCapGas === null ? HYPEREVM_MAX_TX_GAS : minBig(smallBlockCapGas, HYPEREVM_MAX_TX_GAS);
  const decisionLatencyMs = toInt(input.decisionLatencyMs ?? 0, "decisionLatencyMs", 0, 3_600_000);
  const blockTimeMs = toInt(input.blockTimeMs ?? 1_000, "blockTimeMs", 1, 3_600_000);
  const observedMs = toInt(input.observedMs, "observedMs", 0, Number.MAX_SAFE_INTEGER);
  const nowMs = toInt(input.nowMs, "nowMs", 0, Number.MAX_SAFE_INTEGER);
  const maxAgeMs = toInt(input.maxAgeMs ?? DEFAULT_MAX_AGE_MS, "maxAgeMs", 1, 600_000);
  if (observedMs > nowMs) throw new PgaInputError(`future-dated telemetry rejected (observedMs ${observedMs} > nowMs ${nowMs})`);
  if (nowMs - observedMs > maxAgeMs) throw new PgaInputError(`stale telemetry rejected (age ${nowMs - observedMs}ms > ${maxAgeMs}ms)`);
  const maxGasWei = gweiToWei(input.maxGasGwei, "maxGasGwei");
  if (maxGasWei === 0n) throw new PgaInputError("maxGasGwei must be > 0");
  return Object.freeze({
    chainId,
    grossProfitWei: toBig(input.grossProfitWei, "grossProfitWei"),
    estGas: toBig(input.estGas, "estGas", { min: 1n, max: MAX_EST_GAS }),
    baseFeeWei: toBig(input.baseFeeWei, "baseFeeWei"),
    feeHistory: input.feeHistory,
    feeHistoryPercentiles: input.feeHistoryPercentiles,
    competitorCount: toInt(input.competitorCount, "competitorCount", 0, MAX_COMPETITORS),
    revertGasFractionBp: toBig(input.revertGasFractionBp, "revertGasFractionBp", { max: BPS }),
    nativePriceUsdMicros: toBig(input.nativePriceUsdMicros, "nativePriceUsdMicros", { min: 1n, max: 10n ** 18n }),
    maxGasWei,
    maxBidShareBp: toBig(input.maxBidShareBp ?? 5_000n, "maxBidShareBp", { min: 1n, max: BPS }),
    minNetProfitUsdMicros: toBig(input.minNetProfitUsdMicros ?? 0n, "minNetProfitUsdMicros", { max: 10n ** 18n }),
    minTipWei: toBig(input.minTipWei ?? 0n, "minTipWei"),
    baseFeeHeadroomBp: toBig(input.baseFeeHeadroomBp ?? 2_500n, "baseFeeHeadroomBp", { max: 100_000n }),
    tailMultipleBp: toBig(input.tailMultipleBp ?? 20_000n, "tailMultipleBp", { min: BPS, max: 1_000_000n }),
    decisionLatencyMs,
    blockTimeMs,
    observedMs,
    nowMs,
    maxAgeMs,
    recentReverts,
    war: normalizeWarParams(input.war),
    model,
    smallBlockCapGas,
  });
}

// --------------------------------------------------------------------------- rival tip CDFs (exact rationals [num, den])

function buildEmpiricalKnots(percentiles, medianTips, tailMultipleBp) {
  const knots = [{ tip: 0n, p: 0n }];
  percentiles.forEach((pc, j) => knots.push({ tip: medianTips[j], p: BigInt(pc) * 100n }));
  const last = medianTips[medianTips.length - 1];
  const scaled = (last * tailMultipleBp) / BPS;
  knots.push({ tip: scaled > last ? scaled : last + 1n, p: BPS });
  return knots;
}

function empiricalCdf(knots, tip) {
  let idx = 0;
  for (let i = 0; i < knots.length && knots[i].tip <= tip; i++) idx = i;
  if (idx === knots.length - 1) return [1n, 1n];
  const a = knots[idx];
  const b = knots[idx + 1];
  const w = b.tip - a.tip; // > 0: idx is the LAST knot at or below `tip`
  return [a.p * w + (b.p - a.p) * (tip - a.tip), BPS * w];
}

const minRational = ([an, ad], [bn, bd]) => (an * bd <= bn * ad ? [an, ad] : [bn, bd]);

function makeEvaluator(c, knots, surplusWei) {
  const N = BigInt(c.competitorCount);
  const inclusionBps = c.decisionLatencyMs >= c.blockTimeMs ? 0n : BPS - ceilDiv(BigInt(c.decisionLatencyMs) * BPS, BigInt(c.blockTimeMs));
  const cdf = (tip, cost) => {
    const sym = [cost, surplusWei];
    if (c.model === "symmetric") return sym;
    const emp = empiricalCdf(knots, tip);
    return c.model === "empirical" ? emp : minRational(emp, sym);
  };
  const evaluate = (tip) => {
    const cost = tip * c.estGas;
    const winNet = surplusWei - cost;
    const [gn, gd] = cdf(tip, cost);
    const pNum = inclusionBps * gn ** N;
    const pDen = BPS * gd ** N;
    const revertNum = (c.baseFeeWei + tip) * c.estGas * c.revertGasFractionBp; // revert gas cost = revertNum / BPS
    return { tip, cost, winNet, pNum, pDen, revertNum, evNum: pNum * winNet * BPS - (pDen - pNum) * revertNum, evDen: pDen * BPS };
  };
  return { evaluate, inclusionBps };
}

const evBetter = (a, b) => a.evNum * b.evDen > b.evNum * a.evDen;
const evEqual = (a, b) => a.evNum * b.evDen === b.evNum * a.evDen;

/** Global grid + knot/Nash candidates, then local refinement down to every integer wei around the incumbent. */
function searchBestTip(evaluate, tipMin, tipMax, extras) {
  if (tipMax - tipMin <= EXHAUSTIVE_RANGE) {
    // Tiny range: every integer wei is evaluated, so the optimum is exact (lowest tip wins ties).
    let top = evaluate(tipMin);
    for (let t = tipMin + 1n; t <= tipMax; t++) {
      const e = evaluate(t);
      if (evBetter(e, top)) top = e;
    }
    return top;
  }
  const clamp = (x) => maxBig(tipMin, minBig(tipMax, x));
  const set = new Set([tipMin, tipMax]);
  for (let i = 0n; i <= SEARCH_GRID; i++) set.add(tipMin + ((tipMax - tipMin) * i) / SEARCH_GRID);
  for (const x of extras) set.add(clamp(x));
  const cands = [...set].sort(cmpBig);
  let best = null;
  let bi = 0;
  cands.forEach((t, i) => {
    const e = evaluate(t);
    if (best === null || evBetter(e, best)) {
      best = e;
      bi = i;
    }
  });
  const consider = (t) => {
    const e = evaluate(t);
    if (evBetter(e, best) || (evEqual(e, best) && e.tip < best.tip)) best = e;
  };
  let lo = cands[Math.max(0, bi - 1)];
  let hi = cands[Math.min(cands.length - 1, bi + 1)];
  for (let round = 0; round < 64; round++) {
    const width = hi - lo;
    if (width <= 2n * SEARCH_GRID) {
      for (let t = lo; t <= hi; t++) consider(t);
      break;
    }
    const step = width / SEARCH_GRID;
    for (let t = lo; t <= hi; t += step) consider(t);
    consider(hi);
    lo = maxBig(lo, best.tip - step);
    hi = minBig(hi, best.tip + step);
  }
  return best;
}

// --------------------------------------------------------------------------- calibration

function prepare(rawInput) {
  const c = normalizeInput(rawInput);
  const fh = parseFeeHistory(c.feeHistory, { percentiles: c.feeHistoryPercentiles });
  const summary = summarizeFeeHistory(fh);
  const baseCostWei = c.baseFeeWei * c.estGas;
  const surplusWei = c.grossProfitWei - baseCostWei; // V (may be <= 0)
  const minProfitWei = ceilDiv(c.minNetProfitUsdMicros * E18, c.nativePriceUsdMicros);
  const gasCapTipWei = c.maxGasWei - c.baseFeeWei; // may be negative
  const shareCapTipWei = surplusWei > 0n ? (surplusWei * c.maxBidShareBp) / (BPS * c.estGas) : 0n;
  const profitCapTipWei = surplusWei - minProfitWei > 0n ? (surplusWei - minProfitWei) / c.estGas : 0n;
  const tipCapWei = minBig(shareCapTipWei, gasCapTipWei, profitCapTipWei);
  const bindingCap = gasCapTipWei <= shareCapTipWei && gasCapTipWei <= profitCapTipWei ? "GAS_CAP"
    : shareCapTipWei <= profitCapTipWei ? "SHARE_CAP" : "PROFIT_FLOOR";
  const knots = buildEmpiricalKnots(summary.percentiles, summary.medianTipsWei, c.tailMultipleBp);
  const { evaluate, inclusionBps } = makeEvaluator(c, knots, surplusWei);
  return { c, summary, baseCostWei, surplusWei, minProfitWei, gasCapTipWei, shareCapTipWei, profitCapTipWei, tipCapWei, bindingCap, knots, evaluate, inclusionBps };
}

const pWinPpm = (e) => (e.pNum * 1_000_000n) / e.pDen;
const usd = (wei, priceMicros) => floorDiv(wei * priceMicros, E18);

function publicEval(p, e) {
  const evWei = floorDiv(e.evNum, e.evDen);
  return {
    tipWei: e.tip,
    tipCostWei: e.cost,
    winNetWei: e.winNet,
    pWinPpm: pWinPpm(e),
    revertCostWei: e.revertNum / BPS,
    expectedValueWei: evWei,
    expectedValueUsdMicros: floorDiv(e.evNum * p.c.nativePriceUsdMicros, e.evDen * E18),
    evNumerator: e.evNum,
    evDenominator: e.evDen,
  };
}

function base(p, decision, reasons, extra = {}) {
  const { c, summary } = p;
  return {
    schema: SCHEMA,
    decision,
    bid: decision === DECISION.BID,
    reasons,
    chainId: c.chainId,
    maxPriorityFeePerGasWei: null,
    maxFeePerGasWei: null,
    caps: {
      shareCapTipWei: p.shareCapTipWei,
      gasCapTipWei: p.gasCapTipWei,
      profitCapTipWei: p.profitCapTipWei,
      tipCapWei: p.tipCapWei,
      bindingCap: p.bindingCap,
      maxGasWei: c.maxGasWei,
      smallBlockCapGas: c.smallBlockCapGas,
    },
    market: {
      percentiles: [...summary.percentiles],
      medianTipsWei: [...summary.medianTipsWei],
      latestTipsWei: [...summary.latestTipsWei],
      nextBaseFeeWei: summary.nextBaseFeeWei,
      avgGasUsedBps: summary.avgGasUsedBps,
    },
    inputs: {
      model: c.model,
      competitorCount: c.competitorCount,
      estGas: c.estGas,
      baseFeeWei: c.baseFeeWei,
      grossProfitWei: c.grossProfitWei,
      surplusBeforeTipWei: p.surplusWei,
      grossProfitUsdMicros: usd(c.grossProfitWei, c.nativePriceUsdMicros),
      inclusionBps: p.inclusionBps,
    },
    ...extra,
  };
}

/** Calibrate one opportunity. Throws PgaInputError on bad input; otherwise returns an explicit decision. */
export function calibrate(rawInput) {
  const p = prepare(rawInput);
  const { c } = p;
  // 1. Hard gas ceilings (cannot even submit): HyperEVM small block, gas-price cap below the base fee.
  if (c.smallBlockCapGas !== null && c.estGas > c.smallBlockCapGas) {
    return base(p, DECISION.REJECT_GAS_CAP, ["GAS_LIMIT_EXCEEDS_SMALL_BLOCK_CAP"]);
  }
  if (p.gasCapTipWei < c.minTipWei) return base(p, DECISION.REJECT_GAS_CAP, ["GAS_PRICE_CAP_BELOW_BASE_FEE_PLUS_MIN_TIP"]);
  // 2. No surplus / no room for a tip.
  if (p.surplusWei <= 0n) return base(p, DECISION.REJECT_NEGATIVE_EV, ["NO_SURPLUS_BEFORE_TIP"]);
  if (p.surplusWei <= p.minProfitWei) return base(p, DECISION.REJECT_NEGATIVE_EV, ["BELOW_MIN_NET_PROFIT"]);
  if (p.tipCapWei < c.minTipWei) return base(p, DECISION.REJECT_NEGATIVE_EV, ["NO_TIP_ROOM_UNDER_SHARE_CAP"]);
  // 3. Gas-war spiral: never chase a runaway auction.
  const war = detectGasWar({ topTips: p.summary.topTipSeriesWei, tipThresholdWei: p.tipCapWei, recentReverts: c.recentReverts, params: c.war });
  if (war.detected) return base(p, DECISION.BACKOFF_GAS_WAR, war.reasons, { gasWar: war });
  // 4. Exact EV search over [minTip, tipCap].
  const n = BigInt(c.competitorCount);
  const V = p.surplusWei;
  const nashTip = (V * n) / ((n + 1n) * c.estGas); // R = 0:     s_bn = n/(n+1)
  const R0Num = c.baseFeeWei * c.estGas * c.revertGasFractionBp; // R0 = R0Num / BPS (revert gas at zero tip)
  const adjTip = (n * (V * BPS + R0Num)) / ((n + 1n) * BPS * c.estGas); // s_adj = s_bn * (1 + R0 / V)
  const extras = [nashTip, nashTip + 1n, adjTip, adjTip + 1n];
  for (const k of p.knots) extras.push(k.tip, k.tip + 1n);
  const best = searchBestTip(p.evaluate, c.minTipWei, p.tipCapWei, extras);
  const pub = publicEval(p, best);
  const nash = { bayesNashShareBp: bayesNashShareBp(c.competitorCount), bayesNashTipWei: nashTip, revertAdjustedBayesNashTipWei: adjTip, gasWar: war };
  if (best.evNum <= 0n || best.pNum <= 0n) {
    return base(p, DECISION.REJECT_NEGATIVE_EV, [p.inclusionBps === 0n ? "STALE_LATENCY_MISS" : "NON_POSITIVE_EXPECTED_VALUE"], { best: pub, ...nash });
  }
  const headroomFee = c.baseFeeWei + ceilDiv(c.baseFeeWei * c.baseFeeHeadroomBp, BPS);
  const maxFeePerGasWei = minBig(c.maxGasWei, headroomFee + best.tip);
  const out = base(p, DECISION.BID, [], {
    maxPriorityFeePerGasWei: best.tip,
    maxFeePerGasWei,
    effectiveGasPriceWei: c.baseFeeWei + best.tip,
    best: pub,
    ...nash,
  });
  return out;
}

/** Exact EV bookkeeping for ANY tip (used by tests to brute-force the optimizer and by keepers to what-if a tip). */
export function evaluateAtTip(rawInput, tipWei) {
  const p = prepare(rawInput);
  if (p.surplusWei <= 0n) throw new PgaInputError("no surplus before tip");
  const tip = toBig(tipWei, "tipWei");
  if (tip * p.c.estGas > p.surplusWei) throw new PgaInputError("tip cost exceeds the pre-tip surplus");
  return publicEval(p, p.evaluate(tip));
}
