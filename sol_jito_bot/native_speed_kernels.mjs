/**
 * APEX — Optional Rust N-API speed-kernel loader + exact BigInt JS twins (Pure Lane A, `sol_jito_bot/`).
 *
 * Six hot-path kernels, each with an exact JS twin that runs whenever the native addon is absent, switched off, stale or
 * throwing:
 *   solana_cpmm_quote · solana_clmm_quote · solana_dlmm_quote · solana_cycle_prescreen · solana_optimal_cycle_borrow
 *   eval_jito_ev_lamports
 * (`eval_meme_shield_bitmask` lives in `meme_jito_bot/native_shield_kernel.mjs` so that bot stays self-contained.)
 *
 * The twins are line-for-line ports of the Python twins in `apex/core_bridge.py` (themselves bit-for-bit twins of
 * `rust/apex-core/src/solana_amm.rs` and `speed_stack.rs`): plain BigInt, no float, no clock, no I/O. Outputs round down,
 * required inputs and every fee round up, every refusal is a `SpeedKernelRefusal`. `test/fixtures/native_speed_kernel_parity.v1.json`
 * holds vectors computed by the Python twin; the unit suite holds these twins to them exactly.
 *
 * Native addon contract (optional, not built in this repository yet): `rust/apex-napi/index.mjs` exporting the kernel names
 * above with the PyO3 bindings' argument tuples, plus `speed_stack_contract()` and `solana_amm_contract()`. A family of kernels
 * is routed to native ONLY when that family's contract text equals the text built here from the same constants, so a stale
 * build can never decide. A native throw falls back to the twin (which raises its own refusal for a real one), and
 * `crossCheck: true` runs both and serves the twin on any mismatch. `APEX_RUST_CORE=0` forces the twins.
 *
 * W67 (SPEED-2 / R-230, SPEED-5 / R-233):
 *   - Meteora DLMM `baseFeePowerFactor` (0..9) is the 20th pool field, as in `rust/apex-napi/src/kernels.rs` and the Python
 *     twin: base fee = base_factor * bin_step * 10 * 10^power. A DLMM quote with power > 0 routes to native only when the build
 *     reports `solana_dlmm_fee_power_max() == 9` (the bridge `rust/apex-napi/index.mjs` refuses any other build), else the twin.
 *   - `selfTest: true` runs fixed parity vectors through native and twin once per load; any mismatch or one-sided refusal routes
 *     every kernel back to the twins. The armed runner loads with its keyless scanner env (`scannerEnv`), never the signing env.
 *
 * Nothing here sends, signs or holds a key: it answers numbers, and the runner acts on them.
 */

import fs from "node:fs";
import { fileURLToPath } from "node:url";

import { LiveArmViolationError, enforceDisarmedMode, errText } from "./sol_rpc_safety.mjs";

export const NATIVE_SPEED_SCHEMA = "apex.sol_jito.native_speed_kernels.v1";
export const NATIVE_ADDON_SPECIFIERS = Object.freeze(["../rust/apex-napi/index.mjs"]);
export const NATIVE_DISABLE_SWITCH = "APEX_NAPI_DISABLE";
export const RUST_CORE_SWITCH = "APEX_RUST_CORE";

// ------------------------------------------------------------------------------------------------ integer ranges
export const U16_MAX = (1n << 16n) - 1n;
export const U32_MAX = (1n << 32n) - 1n;
export const U64_MAX = (1n << 64n) - 1n;
export const U128_MAX = (1n << 128n) - 1n;
export const I32_MIN = -(1n << 31n);
export const I32_MAX = (1n << 31n) - 1n;
export const I64_MIN = -(1n << 63n);
export const I64_MAX = (1n << 63n) - 1n;
export const I128_MIN = -(1n << 127n);
export const I128_MAX = (1n << 127n) - 1n;

// ------------------------------------------------------------------------------------------------ speed_stack.rs rules
export const SPEED_STACK_CONTRACT_VERSION = 2;
export const JITO_EV_INVALID = I128_MIN;
const SPEED_STACK_CONTRACT_FIELDS = Object.freeze([
  ["MAX_TOP10_BPS", 3_000n],
  ["MAX_DEV_HOLD_BPS", 2_000n],
  ["MAX_BUNDLER_BPS", 1_000n],
  ["MIN_LIQUIDITY_USD_CENTS", 100_000n],
  ["MAX_TAX_BPS", 500n],
  ["BPS_DENOM", 10_000n],
  ["FAIL_MINT_AUTHORITY_LIVE", 1n << 0n],
  ["FAIL_FREEZE_AUTHORITY_LIVE", 1n << 1n],
  ["FAIL_LP_UNSECURED", 1n << 2n],
  ["FAIL_TOP10_CONCENTRATION", 1n << 3n],
  ["FAIL_DEV_HOLD", 1n << 4n],
  ["FAIL_BUNDLER_SHARE", 1n << 5n],
  ["FAIL_LIQUIDITY_LOW", 1n << 6n],
  ["FAIL_TAX_HIGH", 1n << 7n],
  ["FAIL_HONEYPOT", 1n << 8n],
  ["FAIL_WASH", 1n << 9n],
  ["FAIL_INVALID_INPUT", 1n << 31n],
  ["JITO_EV_INVALID", JITO_EV_INVALID],
  ["MAX_SIG_FIGS", 36n],
  ["MAX_PRICE_DECIMALS", 8n],
]);

/** speed_stack.rs `contract()` text, built from the constants above (the native build must return exactly this). */
export function speedStackContract() {
  return `speed_stack/${SPEED_STACK_CONTRACT_VERSION}${SPEED_STACK_CONTRACT_FIELDS.map(([k, v]) => `;${k}=${v}`).join("")}`;
}

// ------------------------------------------------------------------------------------------------ solana_amm.rs rules
export const SOLANA_AMM_CONTRACT_VERSION = 1;
export const Q64_SHIFT = 64n;
export const Q64 = 1n << Q64_SHIFT;
export const MIN_SQRT_PRICE_X64 = 4_295_048_016n;
export const MAX_SQRT_PRICE_X64 = 79_226_673_521_066_979_257_578_248_091n;
export const CLMM_FEE_DENOM = 1_000_000n;
export const DLMM_FEE_PRECISION = 1_000_000_000n;
export const DLMM_MAX_FEE_RATE = 100_000_000n;
export const DLMM_BASIS_POINT_MAX = 10_000n;
export const DLMM_VARIABLE_FEE_SCALE = 100_000_000_000n;
/** solana_amm.rs `DLMM_MAX_BASE_FEE_POWER` (also `solana_dlmm_fee_power_max()`); not part of the contract text. */
export const DLMM_MAX_BASE_FEE_POWER = 9n;
export const TRANSFER_FEE_BPS_DENOM = 10_000n;
export const FLASH_REFERRAL_BPS_DENOM = 10_000n;
export const MAX_TICKS = 1_024;
export const MAX_BINS = 1_024;
export const MIN_HOPS = 2;
export const MAX_HOPS = 4;
export const GOLDEN_NUM = 618_033_988_749n;
export const GOLDEN_DEN = 1_000_000_000_000n;
export const SEARCH_BRUTE_WIDTH = 4n;
export const CLOSED_FORM_Q = 32n;

const SOLANA_AMM_CONTRACT_FIELDS = Object.freeze([
  ["Q64_SHIFT", Q64_SHIFT],
  ["MIN_SQRT_PRICE_X64", MIN_SQRT_PRICE_X64],
  ["MAX_SQRT_PRICE_X64", MAX_SQRT_PRICE_X64],
  ["CLMM_FEE_DENOM", CLMM_FEE_DENOM],
  ["DLMM_FEE_PRECISION", DLMM_FEE_PRECISION],
  ["DLMM_MAX_FEE_RATE", DLMM_MAX_FEE_RATE],
  ["DLMM_BASIS_POINT_MAX", DLMM_BASIS_POINT_MAX],
  ["DLMM_VARIABLE_FEE_SCALE", DLMM_VARIABLE_FEE_SCALE],
  ["TRANSFER_FEE_BPS_DENOM", TRANSFER_FEE_BPS_DENOM],
  ["FLASH_REFERRAL_BPS_DENOM", FLASH_REFERRAL_BPS_DENOM],
  ["MAX_TICKS", MAX_TICKS],
  ["MAX_BINS", MAX_BINS],
  ["MIN_HOPS", MIN_HOPS],
  ["MAX_HOPS", MAX_HOPS],
  ["GOLDEN_NUM", GOLDEN_NUM],
  ["GOLDEN_DEN", GOLDEN_DEN],
  ["SEARCH_BRUTE_WIDTH", SEARCH_BRUTE_WIDTH],
  ["CLOSED_FORM_Q", CLOSED_FORM_Q],
]);

/** solana_amm.rs `contract()` text, built from the constants above. */
export function solanaAmmContract() {
  return `solana_amm/${SOLANA_AMM_CONTRACT_VERSION}${SOLANA_AMM_CONTRACT_FIELDS.map(([k, v]) => `;${k}=${v}`).join("")}`;
}

export const SPEED_KERNELS = Object.freeze({
  solana_cpmm_quote: "solana_amm",
  solana_clmm_quote: "solana_amm",
  solana_dlmm_quote: "solana_amm",
  solana_cycle_prescreen: "solana_amm",
  solana_optimal_cycle_borrow: "solana_amm",
  eval_jito_ev_lamports: "speed_stack",
});

// ------------------------------------------------------------------------------------------------ strict inputs
export class SpeedKernelRefusal extends Error {
  constructor(message) {
    super(String(message).slice(0, 200));
    this.name = "SpeedKernelRefusal";
    this.code = "KERNEL_REFUSED";
  }
}

const refuse = (message) => {
  throw new SpeedKernelRefusal(message);
};

/** An exact integer (BigInt or safe-integer Number; never a bool, float or string) within [lo, hi]. */
function int(value, what, lo, hi) {
  let v;
  if (typeof value === "bigint") v = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) v = BigInt(value);
  else refuse(`${what} must be an integer from ${lo} to ${hi}`);
  if (v < lo || v > hi) refuse(`${what} must be an integer from ${lo} to ${hi}`);
  return v;
}

function flag(value, what) {
  if (typeof value !== "boolean") refuse(`${what} must be a bool`);
  return value;
}

function items(value, what, { n = null, maxLen = null } = {}) {
  if (!Array.isArray(value)) refuse(`${what} must be an array`);
  if (n !== null && value.length !== n) refuse(`${what} has ${n} fields`);
  if (maxLen !== null && value.length > maxLen) refuse(`${what}: ${value.length} items, at most ${maxLen}`);
  return value;
}

function required(obj, key, what = key) {
  if (!obj || typeof obj !== "object" || obj[key] === undefined) refuse(`${what} is required`);
  return obj[key];
}

const ceilDiv = (a, d) => (a <= 0n ? -((-a) / d) : (a + d - 1n) / d);
const minB = (a, b) => (a < b ? a : b);
const maxB = (a, b) => (a > b ? a : b);
const absB = (a) => (a < 0n ? -a : a);

function isqrt(n) {
  if (n < 0n) refuse("isqrt of a negative");
  if (n < 2n) return n;
  let x = 1n << (BigInt(n.toString(2).length + 1) >> 1n);
  for (;;) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

function transferTuple(p) {
  return [
    int(p.transferFeeInBps ?? 0n, "transferFeeInBps", 0n, U16_MAX),
    int(p.transferFeeInMax ?? U64_MAX, "transferFeeInMax", 0n, U64_MAX),
    int(p.transferFeeOutBps ?? 0n, "transferFeeOutBps", 0n, U16_MAX),
    int(p.transferFeeOutMax ?? U64_MAX, "transferFeeOutMax", 0n, U64_MAX),
  ];
}

/** CPMM pool tuple: [reserveIn, reserveOut, feeNum, feeDen, feeOnOutput, tInBps, tInMax, tOutBps, tOutMax]. */
export function normalizeCpmmPool(p) {
  if (!p || typeof p !== "object") refuse("a CPMM pool must be an object");
  return [
    int(required(p, "reserveIn"), "reserveIn", 0n, U64_MAX),
    int(required(p, "reserveOut"), "reserveOut", 0n, U64_MAX),
    int(required(p, "feeNum"), "feeNum", 0n, U64_MAX),
    int(required(p, "feeDen"), "feeDen", 0n, U64_MAX),
    flag(p.feeOnOutput ?? false, "feeOnOutput"),
    ...transferTuple(p),
  ];
}

/** CLMM pool tuple: [sqrtPriceX64, liquidity, ticks, aToB, feePpm, sqrtPriceLimitX64, segmentFeePpm, ...transfer]. */
export function normalizeClmmPool(p) {
  if (!p || typeof p !== "object") refuse("a CLMM pool must be an object");
  const ticks = items(p.ticks ?? [], "ticks", { maxLen: MAX_TICKS }).map((t) => {
    const row = Array.isArray(t) ? items(t, "a tick", { n: 2 }) : [required(t, "sqrtPriceX64"), required(t, "liquidityNet")];
    return [int(row[0], "tick sqrtPriceX64", 0n, U128_MAX), int(row[1], "tick liquidityNet", I128_MIN, I128_MAX)];
  });
  const segments = items(p.segmentFeePpm ?? [], "segmentFeePpm", { maxLen: MAX_TICKS + 1 }).map((f) =>
    int(f, "segment feePpm", 0n, U32_MAX),
  );
  return [
    int(required(p, "sqrtPriceX64"), "sqrtPriceX64", 0n, U128_MAX),
    int(required(p, "liquidity"), "liquidity", 0n, U128_MAX),
    ticks,
    flag(required(p, "aToB"), "aToB"),
    int(required(p, "feePpm"), "feePpm", 0n, U32_MAX),
    int(required(p, "sqrtPriceLimitX64"), "sqrtPriceLimitX64", 0n, U128_MAX),
    segments,
    ...transferTuple(p),
  ];
}

const DLMM_PARAM_FIELDS = Object.freeze([
  ["baseFactor", 0n, U16_MAX],
  ["filterPeriod", 0n, U16_MAX],
  ["decayPeriod", 0n, U16_MAX],
  ["reductionFactor", 0n, U16_MAX],
  ["variableFeeControl", 0n, U32_MAX],
  ["maxVolatilityAccumulator", 0n, U32_MAX],
  ["volatilityAccumulator", 0n, U32_MAX],
  ["volatilityReference", 0n, U32_MAX],
  ["indexReference", I32_MIN, I32_MAX],
  ["lastUpdateTimestamp", I64_MIN, I64_MAX],
]);

/**
 * DLMM pool tuple (20 fields: the binding's 19, then `baseFeePowerFactor`). Every fee parameter is required: none is assumed,
 * except the base fee power, which defaults to 0 exactly as the Rust binding and the Python twin do (Meteora stores 0 for every
 * pool created before the field existed). A power above 9 is refused, as on chain.
 */
export function normalizeDlmmPool(p) {
  if (!p || typeof p !== "object") refuse("a DLMM pool must be an object");
  const bins = items(required(p, "bins"), "bins", { maxLen: MAX_BINS }).map((b) => {
    const row = Array.isArray(b)
      ? items(b, "a bin", { n: 4 })
      : [required(b, "binId"), required(b, "priceX64"), required(b, "reserveX"), required(b, "reserveY")];
    return [
      int(row[0], "binId", I32_MIN, I32_MAX),
      int(row[1], "bin priceX64", 0n, U128_MAX),
      int(row[2], "bin reserveX", 0n, U64_MAX),
      int(row[3], "bin reserveY", 0n, U64_MAX),
    ];
  });
  return [
    int(required(p, "activeId"), "activeId", I32_MIN, I32_MAX),
    int(required(p, "binStep"), "binStep", 0n, U16_MAX),
    bins,
    flag(required(p, "swapForY"), "swapForY"),
    int(required(p, "clockUnixTs"), "clockUnixTs", I64_MIN, I64_MAX),
    ...DLMM_PARAM_FIELDS.map(([k, lo, hi]) => int(required(p, k), k, lo, hi)),
    ...transferTuple(p),
    int(p.baseFeePowerFactor ?? 0n, "baseFeePowerFactor", 0n, DLMM_MAX_BASE_FEE_POWER),
  ];
}

// ------------------------------------------------------------------------------------------------ twins (core_bridge.py)
function transferFee(amount, bps, maxFee) {
  if (bps === 0n || amount === 0n) return 0n;
  return minB(ceilDiv(amount * bps, TRANSFER_FEE_BPS_DENOM), maxFee);
}

function checkTransfer(inBps, outBps) {
  if (inBps > TRANSFER_FEE_BPS_DENOM || outBps > TRANSFER_FEE_BPS_DENOM) refuse("a transfer fee above 100 %");
}

function cpmmCheck(pool) {
  const [reserveIn, reserveOut, feeNum, feeDen, , inBps, , outBps] = pool;
  if (reserveIn === 0n || reserveOut === 0n) refuse("zero liquidity where input remains");
  if (feeDen === 0n || feeNum >= feeDen) refuse("the pool fee must be below 100 % (fee_num < fee_den)");
  checkTransfer(inBps, outBps);
}

function cpmmRun(amount, pool) {
  const [reserveIn, reserveOut, feeNum, feeDen, onOutput, inBps, inMax, outBps, outMax] = pool;
  const poolIn = amount - transferFee(amount, inBps, inMax);
  let fee;
  let out;
  if (onOutput) {
    const gross = (reserveOut * poolIn) / (reserveIn + poolIn);
    fee = ceilDiv(gross * feeNum, feeDen);
    out = gross - fee;
  } else {
    fee = ceilDiv(poolIn * feeNum, feeDen);
    const after = poolIn - fee;
    out = (reserveOut * after) / (reserveIn + after);
  }
  return [poolIn, fee, out, out - transferFee(out, outBps, outMax)];
}

const sqrtInRange = (v) => v >= MIN_SQRT_PRICE_X64 && v <= MAX_SQRT_PRICE_X64;

function clmmCheck(pool) {
  const [sqrtPrice, , ticks, aToB, feePpm, limit, segmentFees, inBps, , outBps] = pool;
  if (!sqrtInRange(sqrtPrice)) refuse("sqrt price out of range");
  if (!sqrtInRange(limit) || (aToB ? limit >= sqrtPrice : limit <= sqrtPrice)) {
    refuse("the price limit must lie in range, beyond the current price in the swap's direction");
  }
  if (feePpm >= CLMM_FEE_DENOM) refuse("fee_ppm must be below 1,000,000");
  if (ticks.length > MAX_TICKS) refuse("too many ticks");
  let prev = sqrtPrice;
  ticks.forEach(([tickPrice], i) => {
    if (!sqrtInRange(tickPrice)) refuse("tick sqrt price out of range");
    const ordered = aToB ? (i === 0 ? tickPrice <= prev : tickPrice < prev) : tickPrice > prev;
    if (!ordered) refuse("ticks must run strictly in the swap's direction from the current price");
    prev = tickPrice;
  });
  if (segmentFees.length && segmentFees.length !== ticks.length + 1) {
    refuse("segment_fee_ppm needs one fee per stretch (len(ticks) + 1), or none");
  }
  if (segmentFees.some((f) => f >= CLMM_FEE_DENOM)) refuse("segment fee_ppm must be below 1,000,000");
  checkTransfer(inBps, outBps);
}

function deltaA(lo, hi, liquidity, up) {
  const num = (liquidity * (hi - lo)) << Q64_SHIFT;
  const den = lo * hi;
  return up ? ceilDiv(num, den) : num / den;
}

function deltaB(lo, hi, liquidity, up) {
  const num = liquidity * (hi - lo);
  return up ? ceilDiv(num, Q64) : num >> Q64_SHIFT;
}

function clmmStep(s, target, liquidity, remaining, feePpm, aToB) {
  const lessFee = (remaining * (CLMM_FEE_DENOM - feePpm)) / CLMM_FEE_DENOM;
  const toTarget = aToB ? deltaA(target, s, liquidity, true) : deltaB(s, target, liquidity, true);
  const reached = toTarget <= lessFee;
  let nxt;
  if (reached) nxt = target;
  else if (aToB) nxt = s - (lessFee * s * s) / ((liquidity << Q64_SHIFT) + lessFee * s);
  else nxt = s + (lessFee << Q64_SHIFT) / liquidity;
  if (!(minB(s, target) <= nxt && nxt <= maxB(s, target))) refuse("internal: a proved invariant failed");
  const amountIn = reached ? toTarget : aToB ? deltaA(nxt, s, liquidity, true) : deltaB(s, nxt, liquidity, true);
  if (amountIn > remaining) refuse("internal: a proved invariant failed");
  const amountOut = aToB ? deltaB(nxt, s, liquidity, false) : deltaA(s, nxt, liquidity, false);
  if (amountOut > U64_MAX) refuse("overflow: a value does not fit its integer type");
  const fee = nxt !== target ? remaining - amountIn : ceilDiv(amountIn * feePpm, CLMM_FEE_DENOM - feePpm);
  if (amountIn + fee > remaining) refuse("internal: a proved invariant failed");
  return [nxt, amountIn, amountOut, fee];
}

function clmmRun(amount, pool) {
  let [s, liquidity] = pool;
  const [, , ticks, aToB, feePpm, limit, segmentFees, inBps, inMax, outBps, outMax] = pool;
  const poolIn = amount - transferFee(amount, inBps, inMax);
  let remaining = poolIn;
  let used = 0n;
  let fee = 0n;
  let out = 0n;
  let i = 0;
  while (remaining > 0n && s !== limit) {
    const tick =
      i < ticks.length && (aToB ? ticks[i][0] >= limit : ticks[i][0] <= limit) ? ticks[i] : null;
    const target = tick === null ? limit : tick[0];
    if (target !== s && liquidity === 0n) {
      if (tick === null) refuse("zero liquidity where input remains");
      s = target;
    } else if (target !== s) {
      const [nxt, stepIn, stepOut, stepFee] = clmmStep(
        s,
        target,
        liquidity,
        remaining,
        segmentFees.length ? segmentFees[i] : feePpm,
        aToB,
      );
      remaining -= stepIn + stepFee;
      used += stepIn + stepFee;
      fee += stepFee;
      out += stepOut;
      if (out > U64_MAX) refuse("overflow: a value does not fit its integer type");
      s = nxt;
    }
    if (tick !== null && s === target) {
      liquidity = aToB ? liquidity - tick[1] : liquidity + tick[1];
      if (liquidity < 0n || liquidity > U128_MAX) refuse("crossing a tick drives liquidity out of range");
      i += 1;
    }
  }
  return [poolIn, used, fee, out, out - transferFee(out, outBps, outMax), s, liquidity, i, remaining > 0n];
}

function dlmmReady(pool) {
  const [activeId, binStep, bins, swapForY, clock, , filterPeriod, decayPeriod, reductionFactor, , , va, vr0, ir0, lastUpdate, inBps, , outBps] =
    pool;
  let vr = vr0;
  let ir = ir0;
  if (binStep === 0n) refuse("bin_step must be positive");
  if (reductionFactor > DLMM_BASIS_POINT_MAX) refuse("reduction_factor above 10,000");
  if (bins.length > MAX_BINS) refuse("too many bins");
  let prev = null;
  for (const [binId, price] of bins) {
    if (price === 0n) refuse("a bin price must be positive");
    let ordered;
    if (prev === null) ordered = swapForY ? binId <= activeId : binId >= activeId;
    else if (swapForY) ordered = binId < prev[0] && price < prev[1];
    else ordered = binId > prev[0] && price > prev[1];
    if (!ordered) refuse("bins must run strictly in the swap's direction from the active bin");
    prev = [binId, price];
  }
  checkTransfer(inBps, outBps);
  const elapsed = clock - lastUpdate;
  if (!(elapsed >= 0n && elapsed <= I64_MAX)) refuse("the clock is before the pool's last update");
  if (elapsed >= filterPeriod) {
    ir = activeId;
    if (elapsed < decayPeriod) {
      if (va * reductionFactor > U32_MAX) refuse("the decayed volatility reference overflows a u32");
      vr = (va * reductionFactor) / DLMM_BASIS_POINT_MAX;
    } else {
      vr = 0n;
    }
  }
  return [ir, vr];
}

function dlmmFeeRate(va, binStep, baseFactor, control, power = 0n) {
  const variable = control > 0n ? ceilDiv(control * (va * binStep) ** 2n, DLMM_VARIABLE_FEE_SCALE) : 0n;
  // solana_amm.rs `dlmm_ready`: base = base_factor * bin_step * 10 * 10^base_fee_power_factor (only the base fee scales).
  return minB(baseFactor * binStep * 10n * 10n ** power + variable, DLMM_MAX_FEE_RATE);
}

function dlmmBinSwap(remaining, price, reserveOut, rate, swapForY) {
  const maxIn = swapForY ? ceilDiv(reserveOut << Q64_SHIFT, price) : ceilDiv(reserveOut * price, Q64);
  if (maxIn > U64_MAX) refuse("overflow: a value does not fit its integer type");
  const maxFee = ceilDiv(maxIn * rate, DLMM_FEE_PRECISION - rate);
  if (maxIn + maxFee > U64_MAX) refuse("overflow: a value does not fit its integer type");
  if (remaining >= maxIn + maxFee) return [maxIn + maxFee, maxFee, reserveOut];
  const fee = ceilDiv(remaining * rate, DLMM_FEE_PRECISION);
  const after = remaining - fee;
  const out = swapForY ? (after * price) >> Q64_SHIFT : (after << Q64_SHIFT) / price;
  if (out > U64_MAX) refuse("overflow: a value does not fit its integer type");
  return [remaining, fee, minB(out, reserveOut)];
}

function dlmmRun(amount, pool, refs) {
  const [activeId, binStep, bins, swapForY, , baseFactor, , , , control, maxVa, va, , , , inBps, inMax, outBps, outMax, power = 0n] = pool;
  const [ir, vr] = refs;
  const poolIn = amount - transferFee(amount, inBps, inMax);
  let remaining = poolIn;
  let used = 0n;
  let fee = 0n;
  let out = 0n;
  let binsUsed = 0;
  let activeEnd = activeId;
  let vaEnd = va;
  if (remaining > 0n) {
    for (const [binId, price, reserveX, reserveY] of bins) {
      vaEnd = minB(vr + absB(ir - binId) * DLMM_BASIS_POINT_MAX, maxVa);
      activeEnd = binId;
      const reserveOut = swapForY ? reserveY : reserveX;
      if (reserveOut > 0n) {
        const [u, f, o] = dlmmBinSwap(remaining, price, reserveOut, dlmmFeeRate(vaEnd, binStep, baseFactor, control, power), swapForY);
        remaining -= u;
        used += u;
        fee += f;
        binsUsed += 1;
        out += o;
        if (out > U64_MAX) refuse("overflow: a value does not fit its integer type");
      }
      if (remaining === 0n) break;
    }
  }
  return [poolIn, used, fee, out, out - transferFee(out, outBps, outMax), activeEnd, binsUsed, remaining > 0n, vaEnd];
}

function prescreenRun(hops) {
  if (hops.length < MIN_HOPS || hops.length > MAX_HOPS) refuse("a cycle has 2 to 4 hops");
  for (const [price, feeNum, feeDen] of hops) {
    if (price === 0n) refuse("a hop price must be positive");
    if (feeDen === 0n || feeNum >= feeDen) refuse("a hop fee must be below 100 % (fee_num < fee_den)");
  }
  let acc = Q64;
  for (const [price, feeNum, feeDen] of hops) {
    acc = (acc * price) >> Q64_SHIFT;
    if (acc > U128_MAX) refuse("overflow: a value does not fit its integer type");
    acc = (acc * (feeDen - feeNum)) / feeDen;
  }
  return [acc > Q64, acc];
}

function hopReady([kind, pool]) {
  if (kind === "cpmm") {
    cpmmCheck(pool);
    return (x) => cpmmRun(x, pool)[3];
  }
  let run;
  if (kind === "clmm") {
    clmmCheck(pool);
    run = (x) => clmmRun(x, pool);
  } else if (kind === "dlmm") {
    const refs = dlmmReady(pool);
    run = (x) => dlmmRun(x, pool, refs);
  } else {
    refuse("a hop's kind is cpmm, clmm or dlmm");
  }
  return (x) => {
    let q;
    try {
      q = run(x);
    } catch (err) {
      if (err instanceof SpeedKernelRefusal) return null;
      throw err;
    }
    const exhausted = kind === "dlmm" ? q[7] : q[8];
    return exhausted ? null : q[4];
  };
}

function cpmmMobius(pool) {
  const [reserveIn, reserveOut, feeNum, feeDen, onOutput, inBps, , outBps] = pool;
  if (inBps || outBps || feeDen > U32_MAX) return null;
  const g = feeDen - feeNum;
  return [g * reserveOut, feeDen * reserveIn, onOutput ? feeDen : g];
}

function flashFee(borrow, num, den, referralBps) {
  const protocol = ceilDiv(borrow * num, den);
  return protocol + ceilDiv(protocol * referralBps, FLASH_REFERRAL_BPS_DENOM);
}

function closedFormBorrow(hops, ffn, ffd, referralBps) {
  if (hops.length !== 2 || hops.some(([kind]) => kind !== "cpmm")) return null;
  const m1 = cpmmMobius(hops[0][1]);
  const m2 = cpmmMobius(hops[1][1]);
  if (m1 === null || m2 === null) return null;
  const [a1, b1, c1] = m1;
  const [a2, b2, c2] = m2;
  const bigA = a1 * a2;
  const bigB = b1 * b2;
  const bigC = b2 * c1 + c2 * a1;
  const rin = (bigB << CLOSED_FORM_Q) / bigC;
  const rout = (bigA << CLOSED_FORM_Q) / bigC;
  const n = ffn * (FLASH_REFERRAL_BPS_DENOM + referralBps);
  const d = ffd * FLASH_REFERRAL_BPS_DENOM;
  const root = isqrt(((rin * rout) / (d + n)) * d);
  return root > rin ? (root - rin) >> CLOSED_FORM_Q : 0n;
}

function optimalBorrowRun(hops, ffn, ffd, referralBps, borrowMin, borrowMax) {
  if (hops.length < MIN_HOPS || hops.length > MAX_HOPS) refuse("a cycle has 2 to 4 hops");
  if (ffd === 0n || ffn > ffd) refuse("the flash fee must be at most 100 % (flash_fee_num <= flash_fee_den)");
  if (referralBps > FLASH_REFERRAL_BPS_DENOM) refuse("a referral share above 100 %");
  if (borrowMin > borrowMax) refuse("borrow_min above borrow_max");
  const deliver = hops.map(hopReady);
  let evaluations = 0;

  const price = (x) => {
    evaluations += 1;
    let amount = x;
    for (const hop of deliver) {
      amount = hop(amount);
      if (amount === null) return null;
    }
    const fee = flashFee(x, ffn, ffd, referralBps);
    return [amount - x - fee, amount, fee];
  };
  const better = (p, q) => p !== null && (q === null || p[0] > q[0]);
  const central = (r, lo, hi) => 4n * (r - lo) >= hi - lo && 4n * (r - lo) <= 3n * (hi - lo);
  const step = (w) => maxB((w * GOLDEN_NUM) / GOLDEN_DEN, w / 2n + 1n);

  let a = borrowMin;
  let b = borrowMax;
  if (b - a > SEARCH_BRUTE_WIDTH) {
    let x1 = b - step(b - a);
    let x2 = a + step(b - a);
    let f1 = price(x1);
    let f2 = price(x2);
    while (b - a > SEARCH_BRUTE_WIDTH) {
      if (better(f2, f1)) {
        a = x1;
        x1 = x2;
        f1 = f2;
        if (b - a <= SEARCH_BRUTE_WIDTH) break;
        x2 = a + step(b - a);
        if (!(x1 < x2 && central(x1, a, b))) {
          x1 = b - step(b - a);
          f1 = price(x1);
        }
        f2 = price(x2);
      } else {
        b = x2;
        x2 = x1;
        f2 = f1;
        if (b - a <= SEARCH_BRUTE_WIDTH) break;
        x1 = b - step(b - a);
        if (!(x1 < x2 && central(x2, a, b))) {
          x2 = a + step(b - a);
          f2 = price(x2);
        }
        f1 = price(x1);
      }
    }
  }
  let closed = closedFormBorrow(hops, ffn, ffd, referralBps);
  closed = closed === null ? null : minB(maxB(closed, borrowMin), borrowMax);
  let best = null;
  const consider = (x) => {
    const r = price(x);
    if (r !== null && (best === null || r[0] > best[1][0] || (r[0] === best[1][0] && x < best[0]))) best = [x, r];
  };
  for (let x = a; x <= b; x += 1n) consider(x);
  if (closed !== null) consider(closed);
  if (best === null) refuse("no borrow in the range can be filled in full");
  const [borrow, [profit, out, fee]] = best;
  return [borrow, out, fee, profit, evaluations, closed];
}

// ------------------------------------------------------------------------------------------------ native routing
const registry = {
  loaded: false,
  crossCheck: false,
  module: null,
  addon: null,
  families: { speed_stack: false, solana_amm: false },
  dlmmFeePower: false,
  selfTest: null,
  reason: "native addon not loaded (exact JS twins decide)",
  fns: new Map(),
  stats: { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 },
};

// A key-bearing env must never reach the read-only math loader (same key-name rule as `deriveScannerEnv`).
const SECRET_ENV_KEY_RE = /(?:PRIVATE_KEY|KEYPAIR|MNEMONIC|SEED_PHRASE|SECRET_KEY|JITO_AUTH)/i;

/** Copy of `env` without any key-named variable (`deriveScannerEnv`'s rule); used for the module-init auto-load. */
export function keylessEnv(env) {
  const out = {};
  for (const [k, v] of Object.entries(env ?? {})) if (!SECRET_ENV_KEY_RE.test(k)) out[k] = v;
  return out;
}

/** True when the module reports exactly the DLMM fee power range this twin implements (0..9). */
function dlmmFeePowerCapable(mod, viaBridge) {
  if (typeof mod?.solana_dlmm_fee_power_max === "function") {
    try {
      const max = mod.solana_dlmm_fee_power_max();
      return (typeof max === "bigint" || Number.isSafeInteger(max)) && BigInt(max) === DLMM_MAX_BASE_FEE_POWER;
    } catch {
      return false;
    }
  }
  // `rust/apex-napi/index.mjs` refuses to load any binary whose `solana_dlmm_fee_power_max()` is not 9 (it does not re-export
  // the probe), so a loaded bridge is capable; an injected module without the probe is not.
  return viaBridge && mod?.nativeLoaded === true;
}

function safeContract(mod, name) {
  try {
    return typeof mod?.[name] === "function" ? String(mod[name]()) : null;
  } catch {
    return null;
  }
}

/** Resets routing to the JS twins (tests and `APEX_RUST_CORE=0`). */
export function resetNativeSpeedKernels() {
  registry.loaded = false;
  registry.crossCheck = false;
  registry.module = null;
  registry.addon = null;
  registry.families = { speed_stack: false, solana_amm: false };
  registry.dlmmFeePower = false;
  registry.selfTest = null;
  registry.reason = "native addon not loaded (exact JS twins decide)";
  registry.fns = new Map();
  registry.stats = { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 };
}

/**
 * Tries the optional native addon once. Never throws for a missing / broken / stale addon: the twins keep deciding.
 * Honors `APEX_NAPI_DISABLE=1` and `APEX_RUST_CORE=0`.
 * `importFn(urlHref)` is injectable for hermetic tests; `crossCheck` runs native and twin side by side.
 *
 * Armed processes (SPEED-2): pass the runner's keyless, disarmed `scannerEnv` (`deriveScannerEnv`). Whichever env gates the
 * load (`scannerEnv` when given, else `env`) must be disarmed AND carry no key-named variable, so this read-only math loader
 * never sees signing material: a raw armed or key-bearing env throws `LiveArmViolationError`, on every call path.
 * `selfTest: true` runs `runNativeParitySelfTest()` once per load (also on an already-loaded registry) and routes every
 * kernel back to the twins on any mismatch.
 */
export async function loadNativeSpeedKernels({
  env = process.env,
  scannerEnv = null,
  importFn = null,
  specifiers = NATIVE_ADDON_SPECIFIERS,
  baseUrl = import.meta.url,
  crossCheck = false,
  force = false,
  selfTest = false,
} = {}) {
  const gateEnv = scannerEnv !== null ? scannerEnv : env;
  if (!gateEnv || typeof gateEnv !== "object") throw new LiveArmViolationError("native speed kernels need an env object");
  if (Object.keys(gateEnv).some((k) => SECRET_ENV_KEY_RE.test(k))) {
    throw new LiveArmViolationError("native speed kernels take a keyless env (a key-named variable is present)");
  }
  enforceDisarmedMode(gateEnv);
  if (registry.loaded && !force) {
    if (selfTest === true && registry.selfTest === null) runNativeParitySelfTest();
    return nativeSpeedStatus();
  }
  resetNativeSpeedKernels();
  registry.crossCheck = crossCheck === true;
  registry.loaded = true;
  await loadAddon({ env: gateEnv, importFn, specifiers, baseUrl });
  if (selfTest === true) runNativeParitySelfTest();
  return nativeSpeedStatus();
}

async function loadAddon({ env, importFn, specifiers, baseUrl }) {
  if (env?.[NATIVE_DISABLE_SWITCH] === "1") {
    registry.reason = `disabled (${NATIVE_DISABLE_SWITCH}=1): exact JS twins decide`;
    return;
  }
  if (env?.[RUST_CORE_SWITCH] === "0") {
    registry.reason = `switched off (${RUST_CORE_SWITCH}=0): exact JS twins decide`;
    return;
  }
  const load = typeof importFn === "function" ? importFn : (href) => import(href);
  for (const spec of specifiers) {
    let url;
    try {
      url = new URL(spec, baseUrl);
    } catch {
      registry.reason = "native addon specifier invalid";
      continue;
    }
    if (typeof importFn !== "function" && url.protocol === "file:") {
      let present = false;
      try {
        present = fs.statSync(fileURLToPath(url)).isFile();
      } catch {
        present = false;
      }
      if (!present) {
        registry.reason = "native addon not built (rust/apex-napi absent): exact JS twins decide";
        continue;
      }
    }
    let mod;
    try {
      mod = await load(url.href);
    } catch (err) {
      registry.reason = `native addon failed to load (${errText(err, 120)}): exact JS twins decide`;
      continue;
    }
    if (typeof importFn !== "function" ? mod?.nativeLoaded !== true : "nativeLoaded" in (mod ?? {}) && mod.nativeLoaded !== true) {
      registry.module = mod;
      registry.addon = spec;
      registry.reason = `native addon not built (${String(mod?.loadReason ?? "unloaded")}): exact JS twins decide`;
      break;
    }
    registry.families.speed_stack = safeContract(mod, "speed_stack_contract") === speedStackContract();
    registry.families.solana_amm = safeContract(mod, "solana_amm_contract") === solanaAmmContract();
    for (const [name, family] of Object.entries(SPEED_KERNELS)) {
      if (registry.families[family] && typeof mod[name] === "function") registry.fns.set(name, mod[name]);
    }
    // Only the auto-discovered repository bridge (which refuses builds without the 0..9 fee power) counts without the probe.
    registry.dlmmFeePower =
      registry.families.solana_amm && dlmmFeePowerCapable(mod, typeof importFn !== "function" && spec === NATIVE_ADDON_SPECIFIERS[0]);
    registry.module = mod;
    registry.addon = spec;
    registry.reason = registry.fns.size
      ? "native addon contract verified"
      : "native addon contract mismatch (stale build): exact JS twins decide";
    break;
  }
}

export function nativeSpeedStatus() {
  const kernels = {};
  for (const name of Object.keys(SPEED_KERNELS)) kernels[name] = registry.fns.has(name) ? "native" : "js";
  return {
    schema: NATIVE_SPEED_SCHEMA,
    source: registry.fns.size ? "native" : "js",
    nativeLoaded: registry.fns.size > 0,
    loaded: registry.loaded,
    addon: registry.addon,
    reason: registry.reason,
    crossCheck: registry.crossCheck,
    families: { ...registry.families },
    dlmmFeePowerNative: registry.dlmmFeePower && registry.fns.size > 0,
    selfTest: registry.selfTest ? { ...registry.selfTest, mismatches: [...registry.selfTest.mismatches] } : null,
    kernels,
    stats: { ...registry.stats },
    contracts: { speedStack: speedStackContract(), solanaAmm: solanaAmmContract() },
  };
}

const canon = (value) => JSON.stringify(value, (_k, v) => (typeof v === "bigint" ? `${v}n` : v));

/** Native when the kernel is routed and `allowNative`, else (or on a native throw) the exact twin. */
function dispatch(name, buildNativeArgs, fromNative, twin, allowNative = true) {
  const fn = allowNative ? registry.fns.get(name) : undefined;
  if (fn) {
    let nativeRes;
    try {
      const nativeArgs = typeof buildNativeArgs === "function" ? buildNativeArgs() : buildNativeArgs;
      nativeRes = fromNative(fn(...nativeArgs));
      registry.stats.nativeCalls += 1;
    } catch {
      registry.stats.nativeErrors += 1;
      nativeRes = undefined;
    }
    if (nativeRes !== undefined) {
      if (!registry.crossCheck) return { ...nativeRes, impl: "native" };
      registry.stats.parityChecks += 1;
      const jsRes = twin();
      if (canon(jsRes) !== canon(nativeRes)) {
        registry.stats.parityMismatches += 1;
        return { ...jsRes, impl: "js", parityMismatch: true };
      }
      return { ...nativeRes, impl: "native", parityChecked: true };
    }
  }
  registry.stats.jsCalls += 1;
  return { ...twin(), impl: "js" };
}

const big = (v, what) => {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  throw new TypeError(`native ${what} is not an integer`);
};
const num = (v, what) => {
  const b = big(v, what);
  if (b < BigInt(Number.MIN_SAFE_INTEGER) || b > BigInt(Number.MAX_SAFE_INTEGER)) throw new TypeError(`native ${what} out of range`);
  return Number(b);
};
const bool = (v, what) => {
  if (typeof v !== "boolean") throw new TypeError(`native ${what} is not a bool`);
  return v;
};
const tuple = (v, n) => {
  if (!Array.isArray(v) || v.length !== n) throw new TypeError(`native result must be a ${n}-tuple`);
  return v;
};
const isPlainObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

const cpmmNativePool = ([reserveIn, reserveOut, feeNum, feeDen, feeOnOutput, tInBps, tInMax, tOutBps, tOutMax]) => ({
  reserve_in: reserveIn,
  reserve_out: reserveOut,
  fee_num: feeNum,
  fee_den: feeDen,
  fee_on_output: feeOnOutput,
  transfer_fee_in_bps: tInBps,
  transfer_fee_in_max: tInMax,
  transfer_fee_out_bps: tOutBps,
  transfer_fee_out_max: tOutMax,
});

const clmmNativePool = ([
  sqrtPriceX64,
  liquidity,
  ticks,
  aToB,
  feePpm,
  sqrtPriceLimitX64,
  segmentFeePpm,
  tInBps,
  tInMax,
  tOutBps,
  tOutMax,
]) => ({
  sqrt_price_x64: sqrtPriceX64,
  liquidity,
  ticks,
  a_to_b: aToB,
  fee_ppm: feePpm,
  sqrt_price_limit_x64: sqrtPriceLimitX64,
  segment_fee_ppm: segmentFeePpm,
  transfer_fee_in_bps: tInBps,
  transfer_fee_in_max: tInMax,
  transfer_fee_out_bps: tOutBps,
  transfer_fee_out_max: tOutMax,
});

const dlmmNativePool = ([
  activeId,
  binStep,
  bins,
  swapForY,
  clockUnixTs,
  baseFactor,
  filterPeriod,
  decayPeriod,
  reductionFactor,
  variableFeeControl,
  maxVolatilityAccumulator,
  volatilityAccumulator,
  volatilityReference,
  indexReference,
  lastUpdateTimestamp,
  tInBps,
  tInMax,
  tOutBps,
  tOutMax,
  baseFeePowerFactor = 0n,
]) => ({
  active_id: activeId,
  bin_step: binStep,
  bins,
  swap_for_y: swapForY,
  clock_unix_ts: clockUnixTs,
  base_factor: baseFactor,
  filter_period: filterPeriod,
  decay_period: decayPeriod,
  reduction_factor: reductionFactor,
  variable_fee_control: variableFeeControl,
  max_volatility_accumulator: maxVolatilityAccumulator,
  volatility_accumulator: volatilityAccumulator,
  volatility_reference: volatilityReference,
  index_reference: indexReference,
  last_update_timestamp: lastUpdateTimestamp,
  transfer_fee_in_bps: tInBps,
  transfer_fee_in_max: tInMax,
  transfer_fee_out_bps: tOutBps,
  transfer_fee_out_max: tOutMax,
  // 20th field (kernels.rs `parse_dlmm_pool`, optional there, default 0): without it a native quote understates the fee 10^power.
  base_fee_power_factor: baseFeePowerFactor,
});

/** A DLMM tuple with a non-zero fee power may route to native only on a build that implements the power (SPEED-5). */
const dlmmNativeAllowed = (pool) => pool[19] === 0n || registry.dlmmFeePower;

const cpmmObj = ([amountInPool, fee, amountOut, amountOutNet]) => ({ amountInPool, fee, amountOut, amountOutNet });
const clmmObj = ([amountInPool, amountInUsed, fee, amountOut, amountOutNet, sqrtPriceEndX64, liquidityEnd, ticksCrossed, exhausted]) => ({
  amountInPool,
  amountInUsed,
  fee,
  amountOut,
  amountOutNet,
  sqrtPriceEndX64,
  liquidityEnd,
  ticksCrossed: Number(ticksCrossed),
  exhausted,
});
const dlmmObj = ([amountInPool, amountInUsed, fee, amountOut, amountOutNet, activeIdEnd, binsUsed, exhausted, vaEnd]) => ({
  amountInPool,
  amountInUsed,
  fee,
  amountOut,
  amountOutNet,
  activeIdEnd: Number(activeIdEnd),
  binsUsed: Number(binsUsed),
  exhausted,
  volatilityAccumulatorEnd: Number(vaEnd),
});
const borrowObj = ([borrow, amountOut, flashFeeAmt, profit, evaluations, closed]) => ({
  borrow,
  amountOut,
  flashFee: flashFeeAmt,
  profit,
  evaluations: Number(evaluations),
  closedFormBorrow: closed,
  profitable: profit > 0n,
});

// ------------------------------------------------------------------------------------------------ public kernels
/** Exact-input swap through a constant-product pool (Raydium AMM v4 / CPMM, PumpSwap). */
export function solanaCpmmQuote(amountIn, pool) {
  const amount = int(amountIn, "amountIn", 0n, U64_MAX);
  const p = normalizeCpmmPool(pool);
  return dispatch(
    "solana_cpmm_quote",
    () => [amount, cpmmNativePool(p)],
    (r) => {
      if (isPlainObj(r)) {
        return cpmmObj([
          big(r.amount_in_pool, "cpmm.amount_in_pool"),
          big(r.fee, "cpmm.fee"),
          big(r.amount_out, "cpmm.amount_out"),
          big(r.amount_out_net, "cpmm.amount_out_net"),
        ]);
      }
      return cpmmObj(tuple(r, 4).map((v, i) => big(v, `cpmm[${i}]`)));
    },
    () => {
      cpmmCheck(p);
      return cpmmObj(cpmmRun(amount, p));
    },
  );
}

/** Exact-input multi-tick swap through a concentrated-liquidity pool (Orca Whirlpool, Raydium CLMM), Q64.64 sqrt prices. */
export function solanaClmmQuote(amountIn, pool) {
  const amount = int(amountIn, "amountIn", 0n, U64_MAX);
  const p = normalizeClmmPool(pool);
  return dispatch(
    "solana_clmm_quote",
    () => [amount, clmmNativePool(p)],
    (r) => {
      if (isPlainObj(r)) {
        return clmmObj([
          big(r.amount_in_pool, "clmm.amount_in_pool"),
          big(r.amount_in_used, "clmm.amount_in_used"),
          big(r.fee, "clmm.fee"),
          big(r.amount_out, "clmm.amount_out"),
          big(r.amount_out_net, "clmm.amount_out_net"),
          big(r.sqrt_price_end_x64, "clmm.sqrt_price_end_x64"),
          big(r.liquidity_end, "clmm.liquidity_end"),
          num(r.ticks_crossed, "clmm.ticks_crossed"),
          bool(r.exhausted, "clmm.exhausted"),
        ]);
      }
      const t = tuple(r, 9);
      return clmmObj([...t.slice(0, 7).map((v, i) => big(v, `clmm[${i}]`)), num(t[7], "ticksCrossed"), bool(t[8], "exhausted")]);
    },
    () => {
      clmmCheck(p);
      return clmmObj(clmmRun(amount, p));
    },
  );
}

/** Exact-input swap through a Meteora DLMM pool walking bins from the active bin (clock pinned by the caller). */
export function solanaDlmmQuote(amountIn, pool) {
  const amount = int(amountIn, "amountIn", 0n, U64_MAX);
  const p = normalizeDlmmPool(pool);
  return dispatch(
    "solana_dlmm_quote",
    () => [amount, dlmmNativePool(p)],
    (r) => {
      if (isPlainObj(r)) {
        return dlmmObj([
          big(r.amount_in_pool, "dlmm.amount_in_pool"),
          big(r.amount_in_used, "dlmm.amount_in_used"),
          big(r.fee, "dlmm.fee"),
          big(r.amount_out, "dlmm.amount_out"),
          big(r.amount_out_net, "dlmm.amount_out_net"),
          num(r.active_id_end, "dlmm.active_id_end"),
          num(r.bins_used, "dlmm.bins_used"),
          bool(r.exhausted, "dlmm.exhausted"),
          num(r.volatility_accumulator_end, "dlmm.volatility_accumulator_end"),
        ]);
      }
      const t = tuple(r, 9);
      return dlmmObj([
        ...t.slice(0, 5).map((v, i) => big(v, `dlmm[${i}]`)),
        num(t[5], "activeIdEnd"),
        num(t[6], "binsUsed"),
        bool(t[7], "exhausted"),
        num(t[8], "volatilityAccumulatorEnd"),
      ]);
    },
    () => dlmmObj(dlmmRun(amount, p, dlmmReady(p))),
    dlmmNativeAllowed(p),
  );
}

/** Fee-adjusted cycle prescreen over 2-4 hops of [priceQ64, feeNum, feeDen]. */
export function solanaCyclePrescreen(hops) {
  const rows = items(hops, "hops", { maxLen: MAX_HOPS }).map((h) => {
    const row = Array.isArray(h) ? items(h, "a prescreen hop", { n: 3 }) : [required(h, "priceQ64"), required(h, "feeNum"), required(h, "feeDen")];
    return [int(row[0], "priceQ64", 0n, U128_MAX), int(row[1], "feeNum", 0n, U64_MAX), int(row[2], "feeDen", 0n, U64_MAX)];
  });
  return dispatch(
    "solana_cycle_prescreen",
    [rows],
    (r) => {
      if (isPlainObj(r)) {
        return { passed: bool(r.passed, "passed"), productQ64: big(r.product_q64, "product_q64") };
      }
      const t = tuple(r, 2);
      return { passed: bool(t[0], "passed"), productQ64: big(t[1], "productQ64") };
    },
    () => {
      const [passed, productQ64] = prescreenRun(rows);
      return { passed, productQ64 };
    },
  );
}

const HOP_BUILDERS = Object.freeze({ cpmm: normalizeCpmmPool, clmm: normalizeClmmPool, dlmm: normalizeDlmmPool });
const HOP_NATIVE_ENCODERS = Object.freeze({ cpmm: cpmmNativePool, clmm: clmmNativePool, dlmm: dlmmNativePool });

/** Kamino-style flash borrow in [borrowMin, borrowMax] maximising a 2-4 hop cycle's exact net (golden section + closed form). */
export function solanaOptimalCycleBorrow({
  hops,
  flashFeeNum,
  flashFeeDen,
  borrowMax,
  borrowMin = 0n,
  flashReferralBps = 0n,
} = {}) {
  const canonHops = items(hops, "hops", { maxLen: MAX_HOPS }).map((h) => {
    if (!h || typeof h !== "object" || !Object.hasOwn(HOP_BUILDERS, h.kind)) {
      refuse("a hop is an object with kind 'cpmm', 'clmm' or 'dlmm' and that pool's fields");
    }
    return [h.kind, HOP_BUILDERS[h.kind](h)];
  });
  const ffn = int(flashFeeNum, "flashFeeNum", 0n, U64_MAX);
  const ffd = int(flashFeeDen, "flashFeeDen", 0n, U64_MAX);
  const refBps = int(flashReferralBps, "flashReferralBps", 0n, U16_MAX);
  const bMin = int(borrowMin, "borrowMin", 0n, U64_MAX);
  const bMax = int(borrowMax, "borrowMax", 0n, U64_MAX);
  const args = [canonHops, ffn, ffd, refBps, bMin, bMax];
  return dispatch(
    "solana_optimal_cycle_borrow",
    () => [
      canonHops.map(([kind, p]) => ({ kind, ...HOP_NATIVE_ENCODERS[kind](p) })),
      ffn,
      ffd,
      refBps,
      bMin,
      bMax,
    ],
    (r) => {
      if (isPlainObj(r)) {
        return borrowObj([
          big(r.borrow, "borrow"),
          big(r.amount_out, "amount_out"),
          big(r.flash_fee, "flash_fee"),
          big(r.profit, "profit"),
          num(r.evaluations, "evaluations"),
          r.closed_form_borrow === null || r.closed_form_borrow === undefined ? null : big(r.closed_form_borrow, "closed_form_borrow"),
        ]);
      }
      const t = tuple(r, 6);
      return borrowObj([
        big(t[0], "borrow"),
        big(t[1], "amountOut"),
        big(t[2], "flashFee"),
        big(t[3], "profit"),
        num(t[4], "evaluations"),
        t[5] === null || t[5] === undefined ? null : big(t[5], "closedFormBorrow"),
      ]);
    },
    () => borrowObj(optimalBorrowRun(...args)),
    canonHops.every(([kind, p]) => kind !== "dlmm" || dlmmNativeAllowed(p)),
  );
}

/**
 * A Jito bundle's net in exact lamports: gross - tip - priority - base, passed when strictly above the floor. Never throws:
 * a negative cost or floor, a non-integer, or a value / net outside i128 returns `{ passed: false, netLamports: JITO_EV_INVALID }`.
 */
export function evalJitoEvLamports({
  grossEdgeLamports,
  jitoTipLamports,
  priorityFeeLamports,
  baseFeeLamports,
  minNetLamports,
} = {}) {
  const invalid = { passed: false, netLamports: JITO_EV_INVALID, invalid: true };
  let vals;
  try {
    vals = [grossEdgeLamports, jitoTipLamports, priorityFeeLamports, baseFeeLamports, minNetLamports].map((v, i) =>
      int(v, `jito_ev[${i}]`, I128_MIN, I128_MAX),
    );
  } catch {
    registry.stats.jsCalls += 1;
    return { ...invalid, impl: "js" };
  }
  const [gross, tip, prio, base, floor] = vals;
  if (tip < 0n || prio < 0n || base < 0n || floor < 0n) {
    registry.stats.jsCalls += 1;
    return { ...invalid, impl: "js" };
  }
  return dispatch(
    "eval_jito_ev_lamports",
    vals,
    (r) => {
      if (isPlainObj(r)) {
        const net = big(r.net_lamports, "net_lamports");
        return { passed: bool(r.passed, "passed"), netLamports: net, invalid: net === JITO_EV_INVALID };
      }
      const t = tuple(r, 2);
      const net = big(t[1], "net");
      return { passed: bool(t[0], "passed"), netLamports: net, invalid: net === JITO_EV_INVALID };
    },
    () => {
      const net = gross - tip - prio - base;
      if (net <= JITO_EV_INVALID) return invalid;
      return { passed: net > floor, netLamports: net, invalid: false };
    },
  );
}

// ------------------------------------------------------------------------------------------------ startup parity self-test
const SELF_TEST_DLMM_POOL = Object.freeze({
  activeId: 0n,
  binStep: 20n,
  bins: [[0n, Q64, 0n, 2_000_000n]],
  swapForY: true,
  clockUnixTs: 1_000n,
  baseFactor: 1_000n,
  filterPeriod: 30n,
  decayPeriod: 600n,
  reductionFactor: 5_000n,
  variableFeeControl: 0n,
  maxVolatilityAccumulator: 350_000n,
  volatilityAccumulator: 0n,
  volatilityReference: 0n,
  indexReference: 0n,
  lastUpdateTimestamp: 1_000n,
});
const SELF_TEST_CPMM_A = Object.freeze({ reserveIn: 5_000_000_000_000n, reserveOut: 5_060_000_000_000n, feeNum: 25n, feeDen: 10_000n });
const SELF_TEST_CPMM_B = Object.freeze({ reserveIn: 5_000_000_000_000n, reserveOut: 5_000_000_000_000n, feeNum: 25n, feeDen: 10_000n });

/** Fixed vectors covering every routed kernel, DLMM fee power 0 and 2 included (`dlmmPower` vectors need the capability). */
const SELF_TEST_VECTORS = Object.freeze([
  ["cpmm", false, () => solanaCpmmQuote(1_000_000_000n, SELF_TEST_CPMM_A)],
  [
    "cpmm_fee_on_output_transfer",
    false,
    () =>
      solanaCpmmQuote(777_777n, {
        reserveIn: 9_000_000n,
        reserveOut: 11_000_000n,
        feeNum: 30n,
        feeDen: 10_000n,
        feeOnOutput: true,
        transferFeeInBps: 10n,
        transferFeeInMax: 500n,
        transferFeeOutBps: 25n,
        transferFeeOutMax: 10_000n,
      }),
  ],
  [
    "clmm_cross_tick",
    false,
    () =>
      solanaClmmQuote(1_000_000_000n, {
        sqrtPriceX64: Q64,
        liquidity: 1_000_000_000_000n,
        ticks: [[Q64 - (1n << 50n), 100_000_000_000n]],
        aToB: true,
        feePpm: 400n,
        sqrtPriceLimitX64: MIN_SQRT_PRICE_X64 + 1n,
      }),
  ],
  ["dlmm_power_0", false, () => solanaDlmmQuote(1_000_000n, SELF_TEST_DLMM_POOL)],
  ["dlmm_power_2", true, () => solanaDlmmQuote(1_000_000n, { ...SELF_TEST_DLMM_POOL, baseFeePowerFactor: 2n })],
  ["prescreen", false, () => solanaCyclePrescreen([[18_631_211_514_446_647_132n, 25n, 10_000n], [Q64, 25n, 10_000n]])],
  [
    "borrow_cpmm_cycle",
    false,
    () =>
      solanaOptimalCycleBorrow({
        hops: [{ kind: "cpmm", ...SELF_TEST_CPMM_A }, { kind: "cpmm", ...SELF_TEST_CPMM_B }],
        flashFeeNum: 1n,
        flashFeeDen: 10_000n,
        borrowMax: 100_000_000_000n,
      }),
  ],
  [
    "jito_ev",
    false,
    () =>
      evalJitoEvLamports({
        grossEdgeLamports: 450_000n,
        jitoTipLamports: 60_000n,
        priorityFeeLamports: 15_000n,
        baseFeeLamports: 5_000n,
        minNetLamports: 25_000n,
      }),
  ],
]);

/**
 * Startup parity self-test (SPEED-2): every fixed vector runs through native and twin side by side. A value mismatch, or a
 * vector one side refuses and the other answers, routes EVERY kernel back to the exact twins (fail closed). Both refusing is
 * agreement. Operational stats and the cross-check setting are restored afterwards. Never throws for a kernel answer.
 */
export function runNativeParitySelfTest() {
  const result = { ran: false, passed: true, vectors: 0, nativeChecked: 0, mismatches: [] };
  if (!registry.fns.size) {
    registry.selfTest = result;
    return { ...result, mismatches: [] };
  }
  result.ran = true;
  const savedStats = { ...registry.stats };
  const savedCrossCheck = registry.crossCheck;
  registry.crossCheck = true;
  try {
    for (const [label, needsDlmmPower, run] of SELF_TEST_VECTORS) {
      if (needsDlmmPower && !registry.dlmmFeePower) continue;
      result.vectors += 1;
      const before = { ...registry.stats };
      let out = null;
      let refused = false;
      try {
        out = run();
      } catch (err) {
        if (!(err instanceof SpeedKernelRefusal)) throw err;
        refused = true;
      }
      const nativeAnswered = registry.stats.nativeCalls > before.nativeCalls;
      const nativeThrew = registry.stats.nativeErrors > before.nativeErrors;
      if (!nativeAnswered && !nativeThrew) continue; // kernel not routed to native (stale family / not exported)
      result.nativeChecked += 1;
      if (nativeAnswered && refused) result.mismatches.push(`${label}: native answered, twin refused`);
      else if (nativeThrew && !refused) result.mismatches.push(`${label}: native refused, twin answered`);
      else if (out?.parityMismatch === true) result.mismatches.push(`${label}: value mismatch`);
    }
  } catch (err) {
    result.mismatches.push(`self-test error: ${errText(err, 120)}`);
  } finally {
    registry.crossCheck = savedCrossCheck;
    registry.stats = savedStats;
  }
  result.passed = result.mismatches.length === 0;
  registry.selfTest = result;
  if (!result.passed) {
    registry.fns = new Map();
    registry.families = { speed_stack: false, solana_amm: false };
    registry.dlmmFeePower = false;
    registry.reason = `native startup parity self-test failed (${result.mismatches[0].slice(0, 120)}): exact JS twins decide`;
  }
  return { ...result, mismatches: [...result.mismatches] };
}

// Best-effort fail-closed auto-load of `rust/apex-napi/index.mjs` at module init.
// Only attempts when disarmed (`SOL_JITO_LIVE_ARMED` unset or "0") so CLI armed checks exit cleanly; an armed runner loads the
// kernels itself with its keyless scanner env and `selfTest: true` (SPEED-2).
if (!process.env.SOL_JITO_LIVE_ARMED || process.env.SOL_JITO_LIVE_ARMED === "0") {
  try {
    // Key-named variables are stripped first: the loader refuses any env that carries one.
    await loadNativeSpeedKernels({ env: keylessEnv(process.env) });
  } catch {
    resetNativeSpeedKernels();
  }
}
