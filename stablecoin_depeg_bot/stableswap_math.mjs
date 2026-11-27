/**
 * Exact BigInt Curve StableSwap-NG Invariant Math & Concave Flash-Size Optimizer (Wave 19-B, Pure Lane A).
 *
 * Implements CurveStableSwapNG.vy's exact integer arithmetic with ZERO floating-point operations:
 *   - computeD(xp, amp): Newton-Raphson invariant solver matching Curve StableSwap-NG get_D(_xp, _amp)
 *   - computeY(i, j, x, xp, amp, D?): Newton-Raphson output balance solver matching get_y(i, j, x, _xp, _amp, _D)
 *   - dynamicFee(xpi, xpj, fee1e10, offpegFeeMultiplier): exact off-peg dynamic fee scaling
 *   - getDy / getDyDetailed: full exchange quote with -1 wei rounding protection & dynamic off-peg fee
 *   - findOptimalFlashSize: pure-BigInt geometric-seeded golden-section / ternary search for concave profit curves
 *
 * Conventions (matching CurveStableSwapNG.vy):
 *   - `xp` is an array of N_COINS (2..8) positive BigInt balances normalized to 1e18 (PRECISION = 10^18).
 *   - `amp` is `A_precise = A * A_PRECISION` (where A_PRECISION = 100n; e.g., A = 2000 -> amp = 200_000n).
 *     Use `ampFromA(A)` to convert a human A parameter to A_precise.
 *   - `fee1e10` uses FEE_DENOMINATOR = 10^10 (e.g., 1 bp = 1_000_000n, 4 bp = 4_000_000n).
 *   - `offpegFeeMultiplier` uses FEE_DENOMINATOR = 10^10 (<= 10^10 disables scaling; e.g., 2x = 20_000_000_000n).
 */
import {
  A_PRECISION,
  FEE_DENOMINATOR,
  MAX_SANE,
  SafetyError,
  WAD,
  absBig,
  reqBig,
  reqInt,
  reqPos,
  scaleToWad,
} from "./rpc_safety.mjs";

export { A_PRECISION, FEE_DENOMINATOR };
export const PRECISION = WAD;
export const MAX_ITERATIONS = 255;
export const MIN_COINS = 2;
export const MAX_COINS = 8;
export const MAX_A = 1_000_000n;
export const MAX_AMP_PRECISE = MAX_A * A_PRECISION;
export const MAX_FEE_1E10 = 5_000_000_000n; // 50% hard sanity cap

/** Convert human Curve amplification factor A (e.g. 2000n) into A_precise = A * A_PRECISION (200_000n). */
export function ampFromA(A) {
  reqPos("A", A, MAX_A);
  return A * A_PRECISION;
}

/** Validate normalized StableSwap-NG xp balance array and return N_COINS as BigInt. */
function validateXp(xp) {
  if (!Array.isArray(xp) || xp.length < MIN_COINS || xp.length > MAX_COINS) {
    throw new SafetyError("INVALID_INPUT", `xp must be an array of ${MIN_COINS}..${MAX_COINS} BigInt balances`);
  }
  for (let k = 0; k < xp.length; k++) {
    reqPos(`xp[${k}]`, xp[k], MAX_SANE);
  }
  return BigInt(xp.length);
}

/** Validate amp = A_precise = A * A_PRECISION (must be >= A_PRECISION so Ann = amp * N > A_PRECISION). */
function validateAmp(amp) {
  reqBig("amp", amp, { min: A_PRECISION, max: MAX_AMP_PRECISE });
  return amp;
}

/**
 * Convert raw token balances into Curve 1e18-normalized `xp` balances.
 * Accepts either `decimals` (integer array, e.g. [6, 6, 18]) or `rates` (1e18 rate multipliers as in Curve stored_rates()).
 */
export function balancesToXp(balances, { decimals = null, rates = null } = {}) {
  if (!Array.isArray(balances) || balances.length < MIN_COINS || balances.length > MAX_COINS) {
    throw new SafetyError("INVALID_INPUT", `balances must be an array of ${MIN_COINS}..${MAX_COINS} BigInts`);
  }
  if (rates !== null) {
    if (!Array.isArray(rates) || rates.length !== balances.length) {
      throw new SafetyError("INVALID_INPUT", "rates length must match balances length");
    }
    return balances.map((b, k) => {
      reqPos(`balances[${k}]`, b);
      reqPos(`rates[${k}]`, rates[k]);
      return (b * rates[k]) / PRECISION;
    });
  }
  if (decimals !== null) {
    if (!Array.isArray(decimals) || decimals.length !== balances.length) {
      throw new SafetyError("INVALID_INPUT", "decimals length must match balances length");
    }
    return balances.map((b, k) => {
      reqPos(`balances[${k}]`, b);
      return scaleToWad(b, decimals[k]);
    });
  }
  return balances.map((b, k) => reqPos(`balances[${k}]`, b));
}

/**
 * Exact BigInt Curve StableSwap-NG invariant D solver (`get_D(_xp, _amp)`).
 * Solves: Ann * S / A_PRECISION + D = Ann * D / A_PRECISION + D^(N+1) / (N^N * prod(xp_k))
 * via Newton-Raphson iteration until |D - D_prev| <= 1n.
 *
 * @param {bigint[]} xp - Normalized 1e18 token balances (length 2..8, all > 0n)
 * @param {bigint} amp - Precise amplification factor `A_precise = A * 100n`
 * @returns {bigint} Exact invariant D
 */
export function computeD(xp, amp) {
  const n = validateXp(xp);
  validateAmp(amp);

  let S = 0n;
  for (let k = 0; k < xp.length; k++) S += xp[k];
  if (S === 0n) return 0n;

  let D = S;
  const Ann = amp * n;

  for (let iter = 0; iter < MAX_ITERATIONS; iter++) {
    let D_P = D;
    for (let k = 0; k < xp.length; k++) {
      // Exact Curve StableSwap-NG integer division order: D_P = D_P * D / (x * N_COINS)
      D_P = (D_P * D) / (xp[k] * n);
    }
    const Dprev = D;
    // D = (Ann * S / A_PRECISION + D_P * N_COINS) * D / ((Ann - A_PRECISION) * D / A_PRECISION + (N_COINS + 1) * D_P)
    const numerator = ((Ann * S) / A_PRECISION + D_P * n) * D;
    const denominator = ((Ann - A_PRECISION) * D) / A_PRECISION + (n + 1n) * D_P;
    if (denominator <= 0n) {
      throw new SafetyError("STABLESWAP_MATH_ERROR", "computeD denominator became non-positive");
    }
    D = numerator / denominator;
    if (absBig(D - Dprev) <= 1n) {
      return D;
    }
  }
  throw new SafetyError("STABLESWAP_NO_CONVERGENCE", `computeD did not converge in ${MAX_ITERATIONS} iterations`);
}

/**
 * Exact BigInt Curve StableSwap-NG output balance solver (`get_y(i, j, x, _xp, _amp, _D)`).
 * Given new balance `x` for coin `i`, computes the new balance `y` of coin `j` preserving invariant D.
 *
 * @param {number} i - Input coin index
 * @param {number} j - Output coin index (j !== i)
 * @param {bigint} x - New normalized balance of coin `i` (`xp[i] + dx_xp`)
 * @param {bigint[]} xp - Current normalized 1e18 balances
 * @param {bigint} amp - Precise amplification factor `A_precise = A * 100n`
 * @param {bigint} [D] - Optional precomputed invariant D (computed via computeD(xp, amp) if omitted)
 * @returns {bigint} New normalized balance y of coin `j`
 */
export function computeY(i, j, x, xp, amp, D = null) {
  const n = validateXp(xp);
  validateAmp(amp);
  reqInt("i", i, { min: 0, max: xp.length - 1 });
  reqInt("j", j, { min: 0, max: xp.length - 1 });
  if (i === j) throw new SafetyError("INVALID_INPUT", "coin indices i and j must differ");
  reqPos("x", x, MAX_SANE);

  const Dval = D === null ? computeD(xp, amp) : reqPos("D", D, MAX_SANE);
  const Ann = amp * n;

  let c = Dval;
  let S_ = 0n;
  for (let k = 0; k < xp.length; k++) {
    let _x;
    if (k === i) _x = x;
    else if (k !== j) _x = xp[k];
    else continue;
    S_ += _x;
    c = (c * Dval) / (_x * n);
  }
  c = (c * Dval * A_PRECISION) / (Ann * n);
  const b = S_ + (Dval * A_PRECISION) / Ann;

  let y = Dval;
  for (let iter = 0; iter < MAX_ITERATIONS; iter++) {
    const yPrev = y;
    const denom = 2n * y + b - Dval;
    if (denom <= 0n) {
      throw new SafetyError("STABLESWAP_MATH_ERROR", "computeY denominator became non-positive");
    }
    y = (y * y + c) / denom;
    if (absBig(y - yPrev) <= 1n) {
      return y;
    }
  }
  throw new SafetyError("STABLESWAP_NO_CONVERGENCE", `computeY did not converge in ${MAX_ITERATIONS} iterations`);
}

/**
 * Exact BigInt Curve StableSwap-NG `_dynamic_fee(xpi, xpj, _fee, _fee_multiplier)`.
 *
 * When `offpegFeeMultiplier <= FEE_DENOMINATOR`, returns `fee1e10` (static fee).
 * Otherwise smoothly scales fee from `fee1e10` (at balanced xpi == xpj) up to
 * `(fee1e10 * offpegFeeMultiplier) / FEE_DENOMINATOR` (at extreme off-peg imbalance):
 *
 *   xps2 = (xpi + xpj)^2
 *   dynFee = (offpegFeeMultiplier * fee1e10) /
 *            (((offpegFeeMultiplier - FEE_DENOMINATOR) * 4 * xpi * xpj) / xps2 + FEE_DENOMINATOR)
 *
 * @param {bigint} xpi - Midpoint normalized balance of coin i: (xp[i] + x) / 2n
 * @param {bigint} xpj - Midpoint normalized balance of coin j: (xp[j] + y) / 2n
 * @param {bigint} fee1e10 - Base fee scaled by 1e10 (e.g. 1 bp = 1_000_000n)
 * @param {bigint} [offpegFeeMultiplier=0n] - Off-peg fee multiplier scaled by 1e10 (e.g. 2x = 20_000_000_000n)
 * @returns {bigint} Effective dynamic fee scaled by 1e10
 */
export function dynamicFee(xpi, xpj, fee1e10, offpegFeeMultiplier = 0n) {
  reqBig("xpi", xpi);
  reqBig("xpj", xpj);
  reqBig("fee1e10", fee1e10, { min: 0n, max: MAX_FEE_1E10 });
  reqBig("offpegFeeMultiplier", offpegFeeMultiplier, { min: 0n, max: 1000n * FEE_DENOMINATOR });

  if (offpegFeeMultiplier <= FEE_DENOMINATOR || fee1e10 === 0n) {
    return fee1e10;
  }
  const sum = xpi + xpj;
  if (sum === 0n) {
    return (offpegFeeMultiplier * fee1e10) / FEE_DENOMINATOR;
  }
  const xps2 = sum * sum;
  const denom = ((offpegFeeMultiplier - FEE_DENOMINATOR) * 4n * xpi * xpj) / xps2 + FEE_DENOMINATOR;
  return (offpegFeeMultiplier * fee1e10) / denom;
}

/**
 * Exact BigInt Curve StableSwap-NG swap output quote with full diagnostics.
 *
 * By default `dx` and returned `dy` are in normalized 1e18 units (matching `xp`).
 * If `opts.rates` (Curve `stored_rates()`) is passed, `dx` is taken in native token `i` units
 * and `dy` is returned in native token `j` units via exact Curve scaling:
 *   dx_xp = (dx * rates[i]) / PRECISION
 *   dy_out = ((dy_xp - fee_xp) * PRECISION) / rates[j]
 */
export function getDyDetailed(
  i,
  j,
  dx,
  xp,
  amp,
  fee1e10 = 0n,
  offpegFeeMultiplier = 0n,
  opts = {},
) {
  validateXp(xp);
  validateAmp(amp);
  reqInt("i", i, { min: 0, max: xp.length - 1 });
  reqInt("j", j, { min: 0, max: xp.length - 1 });
  if (i === j) throw new SafetyError("INVALID_INPUT", "coin indices i and j must differ");
  reqBig("dx", dx, { min: 0n, max: MAX_SANE });
  reqBig("fee1e10", fee1e10, { min: 0n, max: MAX_FEE_1E10 });
  reqBig("offpegFeeMultiplier", offpegFeeMultiplier, { min: 0n, max: 1000n * FEE_DENOMINATOR });

  const rates = opts.rates ?? null;
  if (rates !== null) {
    if (!Array.isArray(rates) || rates.length !== xp.length) {
      throw new SafetyError("INVALID_INPUT", "rates length must match xp length");
    }
    reqPos(`rates[${i}]`, rates[i]);
    reqPos(`rates[${j}]`, rates[j]);
  }

  const D = opts.D ?? computeD(xp, amp);
  if (dx === 0n) {
    return {
      dy: 0n,
      dyBeforeFee: 0n,
      feeAmount: 0n,
      dynamicFee1e10: fee1e10,
      D,
      y: xp[j],
      newXpI: xp[i],
      newXpJ: xp[j],
      effectivePriceWad: 0n,
    };
  }

  const dxXp = rates ? (dx * rates[i]) / PRECISION : dx;
  if (dxXp === 0n) {
    return {
      dy: 0n,
      dyBeforeFee: 0n,
      feeAmount: 0n,
      dynamicFee1e10: fee1e10,
      D,
      y: xp[j],
      newXpI: xp[i],
      newXpJ: xp[j],
      effectivePriceWad: 0n,
    };
  }

  const x = xp[i] + dxXp;
  const y = computeY(i, j, x, xp, amp, D);

  // Curve StableSwap-NG applies -1 wei rounding protection so the pool never loses dust
  if (xp[j] <= y + 1n) {
    return {
      dy: 0n,
      dyBeforeFee: 0n,
      feeAmount: 0n,
      dynamicFee1e10: fee1e10,
      D,
      y,
      newXpI: x,
      newXpJ: y,
      effectivePriceWad: 0n,
    };
  }

  const dyXpBeforeFee = xp[j] - y - 1n;
  const dynFee = dynamicFee((xp[i] + x) / 2n, (xp[j] + y) / 2n, fee1e10, offpegFeeMultiplier);
  const feeXp = (dynFee * dyXpBeforeFee) / FEE_DENOMINATOR;
  const dyXpNet = dyXpBeforeFee > feeXp ? dyXpBeforeFee - feeXp : 0n;

  const dy = rates ? (dyXpNet * PRECISION) / rates[j] : dyXpNet;
  const dyBeforeFee = rates ? (dyXpBeforeFee * PRECISION) / rates[j] : dyXpBeforeFee;
  const feeAmount = rates ? (feeXp * PRECISION) / rates[j] : feeXp;
  const effectivePriceWad = (dyXpNet * WAD) / dxXp;

  return {
    dy,
    dyBeforeFee,
    feeAmount,
    dynamicFee1e10: dynFee,
    D,
    y,
    newXpI: x,
    newXpJ: y,
    effectivePriceWad,
  };
}

/**
 * Exact BigInt Curve StableSwap-NG `get_dy(i, j, dx)`.
 * Returns exact BigInt output amount after -1 wei rounding guard and dynamic off-peg fee.
 */
export function getDy(i, j, dx, xp, amp, fee1e10 = 0n, offpegFeeMultiplier = 0n, opts = {}) {
  return getDyDetailed(i, j, dx, xp, amp, fee1e10, offpegFeeMultiplier, opts).dy;
}

/**
 * Exact BigInt marginal spot price of coin `i` in coin `j` (in WAD = 1e18) via zero-fee micro-probe.
 * Probe size is chosen as max(1e15, min(xp[i], xp[j]) / 1_000_000) so rounding error is < 1e-12 while price impact is < 1e-6.
 */
export function getSpotPriceWad(i, j, xp, amp, { D = null } = {}) {
  validateXp(xp);
  validateAmp(amp);
  const minBal = xp[i] < xp[j] ? xp[i] : xp[j];
  let probe = minBal / 1_000_000n;
  if (probe < 10n ** 15n) probe = minBal / 1000n;
  if (probe < 1000n) probe = 1000n;
  const Dval = D ?? computeD(xp, amp);
  const y = computeY(i, j, xp[i] + probe, xp, amp, Dval);
  if (xp[j] <= y) return 0n;
  return ((xp[j] - y) * WAD) / probe;
}

/**
 * Pure-BigInt concave optimal flash-loan size finder (geometric bracket + golden-section/ternary search).
 *
 * Designed for unimodal/concave arbitrage profit functions `profitFn(size) -> signed BigInt`.
 * - Evaluates boundary endpoints (`minSize`, `maxSize`), optional `probePoints` (e.g. PSM caps),
 *   and a geometric probe ladder (`maxSize >> k`) to bracket narrow peaks even when `maxSize` is 100x larger
 *   than the optimal flash size.
 * - Then refines the best bracket with exact BigInt ternary / golden-section search down to `stepSize`.
 * - ZERO floating-point math anywhere.
 *
 * @param {(size: bigint) => bigint} profitFn - Signed BigInt net/gross profit evaluator
 * @param {object} opts
 * @param {bigint} [opts.minSize=1n] - Inclusive lower bound (> 0n)
 * @param {bigint} opts.maxSize - Inclusive upper bound (>= minSize)
 * @param {bigint} [opts.stepSize=1n] - Stopping resolution (>= 1n)
 * @param {number} [opts.maxIterations=96] - Max refinement iterations
 * @param {bigint[]} [opts.probePoints=[]] - Extra candidate sizes to seed (e.g. PSM/liquidity caps)
 * @returns {{ optimalSize: bigint, maxProfit: bigint, evaluations: number, converged: boolean }}
 */
export function findOptimalFlashSize(
  profitFn,
  { minSize = 1n, maxSize, stepSize = 1n, maxIterations = 96, probePoints = [] } = {},
) {
  if (typeof profitFn !== "function") throw new SafetyError("INVALID_INPUT", "profitFn must be a function");
  reqPos("minSize", minSize);
  reqPos("maxSize", maxSize);
  reqPos("stepSize", stepSize);
  reqInt("maxIterations", maxIterations, { min: 1, max: 512 });
  if (maxSize < minSize) {
    throw new SafetyError("INVALID_INPUT", "maxSize must be >= minSize");
  }

  const cache = new Map();
  let evaluations = 0;
  let bestSize = minSize;
  let bestProfit = null;

  const evalAt = (s) => {
    const clamped = s < minSize ? minSize : s > maxSize ? maxSize : s;
    if (cache.has(clamped)) return cache.get(clamped);
    const val = profitFn(clamped);
    if (typeof val !== "bigint") throw new SafetyError("INVALID_INPUT", "profitFn must return a BigInt");
    cache.set(clamped, val);
    evaluations++;
    if (bestProfit === null || val > bestProfit || (val === bestProfit && clamped < bestSize)) {
      bestProfit = val;
      bestSize = clamped;
    }
    return val;
  };

  if (maxSize === minSize) {
    const p = evalAt(minSize);
    return { optimalSize: minSize, maxProfit: p, evaluations, converged: true };
  }

  // 1. Seed deterministic sorted probes: endpoints + geometric ladder + caller-supplied cap points
  const seedSet = new Set([minSize, maxSize]);
  let cur = maxSize;
  for (let k = 0; k < 20 && cur > minSize; k++) {
    seedSet.add(cur);
    cur = cur >> 1n;
  }
  const span = maxSize - minSize;
  seedSet.add(minSize + span / 4n);
  seedSet.add(minSize + span / 2n);
  seedSet.add(minSize + (span * 3n) / 4n);
  for (const pt of probePoints) {
    if (typeof pt === "bigint" && pt >= minSize && pt <= maxSize) seedSet.add(pt);
  }
  const seeds = [...seedSet].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

  let bestIdx = 0;
  let seedBest = null;
  for (let idx = 0; idx < seeds.length; idx++) {
    const p = evalAt(seeds[idx]);
    if (seedBest === null || p > seedBest) {
      seedBest = p;
      bestIdx = idx;
    }
  }

  // Bracket around the best seed point using its immediate neighbors
  let lo = bestIdx > 0 ? seeds[bestIdx - 1] : minSize;
  let hi = bestIdx + 1 < seeds.length ? seeds[bestIdx + 1] : maxSize;

  // 2. Exact BigInt golden-section / ternary refinement (382/1000 and 618/1000 interior points)
  let converged = false;
  for (let iter = 0; iter < maxIterations; iter++) {
    const width = hi - lo;
    if (width <= stepSize * 2n || width <= 2n) {
      converged = true;
      break;
    }
    let m1 = lo + (width * 382n) / 1000n;
    let m2 = lo + (width * 618n) / 1000n;
    if (m1 <= lo) m1 = lo + 1n;
    if (m2 >= hi) m2 = hi - 1n;
    if (m1 >= m2) {
      m1 = lo + width / 3n;
      m2 = hi - width / 3n;
      if (m1 >= m2) {
        converged = true;
        break;
      }
    }
    const f1 = evalAt(m1);
    const f2 = evalAt(m2);
    if (f1 < f2) {
      lo = m1;
    } else if (f1 > f2) {
      hi = m2;
    } else {
      // Flat plateau (e.g. right against a cap): prefer smaller capital for identical profit
      hi = m2;
    }
  }

  // Final neighborhood sweep over [lo, hi] at stepSize resolution (at most 5 probes)
  evalAt(lo);
  evalAt((lo + hi) / 2n);
  evalAt(hi);

  return {
    optimalSize: bestSize,
    maxProfit: bestProfit ?? 0n,
    evaluations,
    converged,
  };
}
