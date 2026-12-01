/**
 * APEX Sui DeepBook V3 CLOB Exact-BigInt Pre-Screener & Optional Rust N-API Hook (Pure Lane A).
 *
 * Bit-for-bit twin of `rust/apex-core/src/multichain_amm.rs::mc_sui_deepbook_clob_quote` and
 * `apex/core_bridge.py::_mc_sui_deepbook_clob_quote_py`:
 *   - Exact `BigInt` Q64.64 fixed-point level walking, `lot_size` floor rounding, and `min_size`
 *     abort detection BEFORE burning any `devInspectTransactionBlock` / GraphQL `simulateTransaction` RTT!
 *   - Optional contract-verified N-API kernel hook stub ready to plug into PR #4A's compiled
 *     `mc_sui_deepbook_clob_quote` Rust kernel when present (zero external npm dependencies).
 */

import { redactUrl } from './sui_rpc.mjs';

export const DEEPBOOK_PRESCREEN_SCHEMA = 'apex.sui_mev_bot.deepbook_v3_prescreen.v1';

export const MC_Q64_SHIFT = 64n;
export const MC_Q64_ONE = 1n << MC_Q64_SHIFT;
export const MC_FEE_PPM_DENOM = 1_000_000n;
export const MC_MAX_LEVELS = 1_024;
export const U128_MAX = (1n << 128n) - 1n;
export const MULTICHAIN_AMM_CONTRACT_VERSION = 2;

export const MULTICHAIN_AMM_CONTRACT = [
  `multichain_amm/${MULTICHAIN_AMM_CONTRACT_VERSION}`,
  'MC_Q64_SHIFT=64',
  'MC_Q96_SHIFT=96',
  'MC_MIN_SQRT_PRICE_X96=4295128739',
  'MC_MAX_SQRT_PRICE_X96=170141183460469231731687303715884105727',
  'MC_FEE_PPM_DENOM=1000000',
  'MC_MIN_COINS=2',
  'MC_MAX_COINS=4',
  'MC_CURVE_A_PRECISION=100',
  'MC_CURVE_MAX_A_PRECISE=100000000',
  'MC_CURVE_MAX_ITERATIONS=255',
  'MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM=100000000',
  'MC_WOOFI_SCALE=1000000000000000000',
  'MC_WOOFI_FEE_RATE_DENOM=100000',
  'MC_MAX_TICKS=1024',
  'MC_MAX_LEVELS=1024',
  'MC_MIN_HOPS=2',
  'MC_MAX_HOPS=4',
  'MC_GOLDEN_NUM=618033988749',
  'MC_GOLDEN_DEN=1000000000000',
  'MC_SEARCH_BRUTE_WIDTH=4',
].join(';');

export class DeepBookV3Error extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = 'DeepBookV3Error';
    this.code = code;
  }
}

function toStrictU128(value, label, min = 0n, max = U128_MAX) {
  let n;
  if (typeof value === 'bigint') {
    n = value;
  } else if (typeof value === 'string' && /^[0-9]{1,40}$/.test(value.trim())) {
    n = BigInt(value.trim());
  } else if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) {
    n = BigInt(value);
  } else {
    throw new DeepBookV3Error('DEEPBOOK_INVALID_INPUT', `Invalid ${label}`);
  }
  if (n < min || n > max) {
    throw new DeepBookV3Error('DEEPBOOK_OUT_OF_RANGE', `${label} out of range`);
  }
  return n;
}

function ceilDiv(a, b) {
  if (a === 0n) return 0n;
  return (a + b - 1n) / b;
}

function normalizePool(rawPool) {
  if (!rawPool || typeof rawPool !== 'object') {
    throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', 'DeepBook pool must be an object');
  }
  const sellBase = rawPool.sellBase ?? rawPool.sell_base;
  if (typeof sellBase !== 'boolean') {
    throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', 'sellBase must be boolean');
  }
  const takerFeePpm = toStrictU128(
    rawPool.takerFeePpm ?? rawPool.taker_fee_ppm ?? 0n,
    'takerFeePpm',
    0n,
    MC_FEE_PPM_DENOM - 1n,
  );
  const lotSize = toStrictU128(rawPool.lotSize ?? rawPool.lot_size, 'lotSize', 1n);
  const minSize = toStrictU128(rawPool.minSize ?? rawPool.min_size, 'minSize', 1n);
  if (minSize < lotSize || minSize % lotSize !== 0n) {
    throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', 'min_size must be a positive multiple of lot_size');
  }
  const rawLevels = rawPool.levels;
  if (!Array.isArray(rawLevels) || rawLevels.length > MC_MAX_LEVELS) {
    throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', 'levels must be an array with <= 1,024 entries');
  }
  const levels = [];
  let prevPrice = null;
  for (let i = 0; i < rawLevels.length; i += 1) {
    const item = rawLevels[i];
    let price;
    let qty;
    if (Array.isArray(item) && item.length === 2) {
      price = toStrictU128(item[0], `levels[${i}].priceQ64`, 1n);
      qty = toStrictU128(item[1], `levels[${i}].qty`, 1n);
    } else if (item && typeof item === 'object') {
      price = toStrictU128(item.priceQ64 ?? item.price_q64 ?? item.price, `levels[${i}].priceQ64`, 1n);
      qty = toStrictU128(item.qty ?? item.quantity, `levels[${i}].qty`, 1n);
    } else {
      throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', `Invalid book level at index ${i}`);
    }
    if (qty % lotSize !== 0n) {
      throw new DeepBookV3Error('DEEPBOOK_INVALID_BOOK', 'level qty must be a positive multiple of lot_size');
    }
    if (prevPrice !== null) {
      const ordered = sellBase ? price < prevPrice : price > prevPrice;
      if (!ordered) {
        throw new DeepBookV3Error(
          'DEEPBOOK_INVALID_BOOK',
          'levels must be strictly monotonic in price for the swap direction',
        );
      }
    }
    prevPrice = price;
    levels.push([price, qty]);
  }
  return { levels, sellBase, takerFeePpm, lotSize, minSize };
}

// -----------------------------------------------------------------------------
// Optional N-API Rust Kernel Hook Stub (Ready for PR #4A mc_sui_deepbook_clob_quote)
// -----------------------------------------------------------------------------

let registeredNativeKernel = null;

/**
 * Registers an optional compiled Rust N-API module exposing `mc_sui_deepbook_clob_quote`
 * and `multichain_amm_contract`. Verifies the contract line verbatim before enabling.
 */
export function registerDeepBookNativeKernel(addon) {
  if (!addon || typeof addon !== 'object') {
    throw new DeepBookV3Error('NATIVE_KERNEL_INVALID', 'Native N-API addon must be an object');
  }
  if (typeof addon.mc_sui_deepbook_clob_quote !== 'function') {
    throw new DeepBookV3Error('NATIVE_KERNEL_MISSING_FN', 'Addon missing mc_sui_deepbook_clob_quote');
  }
  if (typeof addon.multichain_amm_contract !== 'function') {
    throw new DeepBookV3Error('NATIVE_KERNEL_MISSING_CONTRACT', 'Addon missing multichain_amm_contract');
  }
  const actualContract = String(addon.multichain_amm_contract());
  if (actualContract !== MULTICHAIN_AMM_CONTRACT) {
    throw new DeepBookV3Error(
      'NATIVE_KERNEL_CONTRACT_MISMATCH',
      'Native N-API multichain_amm_contract does not match JS twin contract',
    );
  }
  registeredNativeKernel = addon;
  return Object.freeze({
    registered: true,
    kernel: 'rust_napi',
    contract: MULTICHAIN_AMM_CONTRACT,
  });
}

export function unregisterDeepBookNativeKernel() {
  registeredNativeKernel = null;
  return Object.freeze({
    registered: false,
    kernel: 'js_bigint',
    contract: MULTICHAIN_AMM_CONTRACT,
  });
}

export function getDeepBookKernelStatus() {
  return Object.freeze({
    schema: DEEPBOOK_PRESCREEN_SCHEMA,
    activeKernel: registeredNativeKernel ? 'rust_napi' : 'js_bigint',
    nativeRegistered: registeredNativeKernel !== null,
    nativeSymbol: 'mc_sui_deepbook_clob_quote',
    contractVersion: MULTICHAIN_AMM_CONTRACT_VERSION,
    contract: MULTICHAIN_AMM_CONTRACT,
  });
}

function invokeNativeDeepBook(amountIn, pool) {
  const tupleArgs = [pool.levels, pool.sellBase, pool.takerFeePpm, pool.lotSize, pool.minSize];
  const raw = registeredNativeKernel.mc_sui_deepbook_clob_quote(amountIn, tupleArgs);
  if (Array.isArray(raw) && raw.length === 6) {
    return {
      amountInUsed: toStrictU128(raw[0], 'native.amountInUsed'),
      fee: toStrictU128(raw[1], 'native.fee'),
      amountOut: toStrictU128(raw[2], 'native.amountOut'),
      levelsUsed: Number(toStrictU128(raw[3], 'native.levelsUsed', 0n, BigInt(MC_MAX_LEVELS))),
      lastPriceQ64: toStrictU128(raw[4], 'native.lastPriceQ64'),
      bookExhausted: Boolean(raw[5]),
      kernel: 'rust_napi',
    };
  }
  if (raw && typeof raw === 'object') {
    return {
      amountInUsed: toStrictU128(raw.amountInUsed ?? raw.amount_in_used, 'native.amountInUsed'),
      fee: toStrictU128(raw.fee, 'native.fee'),
      amountOut: toStrictU128(raw.amountOut ?? raw.amount_out, 'native.amountOut'),
      levelsUsed: Number(toStrictU128(raw.levelsUsed ?? raw.levels_used, 'native.levelsUsed', 0n, BigInt(MC_MAX_LEVELS))),
      lastPriceQ64: toStrictU128(raw.lastPriceQ64 ?? raw.last_price_q64, 'native.lastPriceQ64'),
      bookExhausted: Boolean(raw.bookExhausted ?? raw.exhausted),
      kernel: 'rust_napi',
    };
  }
  throw new DeepBookV3Error('NATIVE_KERNEL_BAD_RETURN', 'Unexpected native DeepBook kernel result');
}

// -----------------------------------------------------------------------------
// Exact BigInt DeepBook V3 CLOB Book-Walk Quote (Bit-Exact Twin of Rust Kernel)
// -----------------------------------------------------------------------------

function quoteDeepBookJsBigInt(amountIn, pool) {
  const { levels, sellBase, takerFeePpm: feeRate, lotSize, minSize } = pool;
  if (amountIn === 0n) {
    return {
      amountInUsed: 0n,
      fee: 0n,
      amountOut: 0n,
      levelsUsed: 0,
      lastPriceQ64: 0n,
      baseFilledTotal: 0n,
      bookExhausted: false,
      kernel: 'js_bigint',
    };
  }

  if (sellBase) {
    const totalRawFee = ceilDiv(amountIn * feeRate, MC_FEE_PPM_DENOM);
    if (totalRawFee > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'fee overflow');
    const totalRawBase = amountIn - totalRawFee;
    const roundedLots = (totalRawBase / lotSize) * lotSize;
    if (roundedLots < minSize) {
      throw new DeepBookV3Error(
        roundedLots === 0n ? 'DEEPBOOK_LOT_SIZE_DUST_ABORT' : 'DEEPBOOK_BELOW_MIN_SIZE',
        'Order cannot fill DeepBook V3 minimum base size after lot_size rounding',
      );
    }
  }

  let remaining = amountIn;
  let used = 0n;
  let fee = 0n;
  let out = 0n;
  let levelsUsed = 0;
  let lastPriceQ64 = 0n;
  let baseFilledTotal = 0n;
  let stoppedOnPartial = false;

  for (const [price, qty] of levels) {
    const maxInNet = sellBase ? qty : ceilDiv(qty * price, MC_Q64_ONE);
    if (maxInNet > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'level input overflow');
    const maxFee = ceilDiv(maxInNet * feeRate, MC_FEE_PPM_DENOM - feeRate);
    if (maxFee > U128_MAX || maxInNet + maxFee > U128_MAX) {
      throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'level fee overflow');
    }
    const withFee = maxInNet + maxFee;

    if (remaining >= withFee) {
      const stepOut = sellBase ? (qty * price) >> MC_Q64_SHIFT : qty;
      if (stepOut > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'step output overflow');
      remaining -= withFee;
      used += withFee;
      fee += maxFee;
      out += stepOut;
      baseFilledTotal += qty;
      if (out > U128_MAX || baseFilledTotal > U128_MAX) {
        throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'cumulative output overflow');
      }
      levelsUsed += 1;
      lastPriceQ64 = price;
      if (remaining === 0n) break;
    } else {
      const rawFee = ceilDiv(remaining * feeRate, MC_FEE_PPM_DENOM);
      if (rawFee > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'partial fee overflow');
      const netIn = remaining - rawFee;
      let rawBase;
      if (sellBase) {
        rawBase = netIn < qty ? netIn : qty;
      } else {
        const qBase = (netIn << MC_Q64_SHIFT) / price;
        if (qBase > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'partial base overflow');
        rawBase = qBase < qty ? qBase : qty;
      }
      const baseFilled = (rawBase / lotSize) * lotSize;
      stoppedOnPartial = true;
      if (baseFilled === 0n) break;
      const reqNet = sellBase ? baseFilled : ceilDiv(baseFilled * price, MC_Q64_ONE);
      if (reqNet > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'partial net overflow');
      const stepFee = ceilDiv(reqNet * feeRate, MC_FEE_PPM_DENOM - feeRate);
      if (stepFee > U128_MAX || reqNet + stepFee > U128_MAX) {
        throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'partial step fee overflow');
      }
      const stepUsed = reqNet + stepFee;
      if (stepUsed > remaining) {
        throw new DeepBookV3Error('DEEPBOOK_INVARIANT_FAILED', 'stepUsed exceeded remaining input');
      }
      const stepOut = sellBase ? (baseFilled * price) >> MC_Q64_SHIFT : baseFilled;
      if (stepOut > U128_MAX) throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'partial output overflow');
      remaining -= stepUsed;
      used += stepUsed;
      fee += stepFee;
      out += stepOut;
      baseFilledTotal += baseFilled;
      if (out > U128_MAX || baseFilledTotal > U128_MAX) {
        throw new DeepBookV3Error('DEEPBOOK_OVERFLOW', 'cumulative output overflow');
      }
      levelsUsed += 1;
      lastPriceQ64 = price;
      break;
    }
  }

  const bookExhausted = (!stoppedOnPartial) && remaining > 0n;
  if (baseFilledTotal < minSize && (!bookExhausted || !sellBase)) {
    throw new DeepBookV3Error(
      baseFilledTotal === 0n ? 'DEEPBOOK_LOT_SIZE_DUST_ABORT' : 'DEEPBOOK_BELOW_MIN_SIZE',
      'DeepBook fill below min_size',
    );
  }

  return {
    amountInUsed: used,
    fee,
    amountOut: out,
    levelsUsed,
    lastPriceQ64,
    baseFilledTotal,
    bookExhausted,
    kernel: 'js_bigint',
  };
}

/**
 * Quotes an exact DeepBook V3 CLOB fill using the registered contract-verified Rust N-API kernel
 * when available, otherwise the bit-exact pure JS `BigInt` implementation.
 */
export function quoteDeepBookV3Clob(amountIn, rawPool) {
  const amount = toStrictU128(amountIn, 'amountIn', 0n);
  const pool = normalizePool(rawPool);
  if (registeredNativeKernel) {
    try {
      const nativeRes = invokeNativeDeepBook(amount, pool);
      return Object.freeze({
        ok: true,
        ...nativeRes,
        lotSize: pool.lotSize,
        minSize: pool.minSize,
      });
    } catch (err) {
      if (err instanceof DeepBookV3Error) throw err;
      const msg = String(err?.message ?? '');
      const code = /min_size/i.test(msg)
        ? 'DEEPBOOK_BELOW_MIN_SIZE'
        : /lot_size/i.test(msg)
          ? 'DEEPBOOK_LOT_SIZE_DUST_ABORT'
          : 'DEEPBOOK_NATIVE_ABORT';
      throw new DeepBookV3Error(code, msg || 'Native DeepBook kernel aborted');
    }
  }
  const result = quoteDeepBookJsBigInt(amount, pool);
  return Object.freeze({
    ok: true,
    ...result,
    lotSize: pool.lotSize,
    minSize: pool.minSize,
  });
}

/**
 * Local zero-RTT pre-screen for candidates carrying DeepBook V3 orderbook metadata
 * (`entry.deepbookPool` or `entry.clob` or `entry.plan.deepbookQuote`).
 * Rejects guaranteed lot_size / min_size aborts, exhausted books, and sub-threshold outputs
 * BEFORE wasting a `devInspectTransactionBlock` / GraphQL `simulateTransaction` RPC RTT!
 */
export function prescreenDeepBookCandidate(entry) {
  const spec = entry?.deepbookPool ?? entry?.clob ?? entry?.plan?.deepbookQuote ?? null;
  if (!spec) {
    return Object.freeze({
      schema: DEEPBOOK_PRESCREEN_SCHEMA,
      passed: true,
      skipped: true,
      reason: 'NO_CLOB_PRESCREEN_METADATA',
      kernel: registeredNativeKernel ? 'rust_napi' : 'js_bigint',
      quote: null,
    });
  }

  try {
    const amountIn = spec.amountIn ?? spec.amount_in ?? entry?.plan?.flash?.amount;
    const requireFullFill = spec.requireFullFill !== false;
    const quote = quoteDeepBookV3Clob(amountIn, spec);

    if (requireFullFill && quote.bookExhausted) {
      return Object.freeze({
        schema: DEEPBOOK_PRESCREEN_SCHEMA,
        passed: false,
        skipped: false,
        reason: 'DEEPBOOK_BOOK_EXHAUSTED',
        kernel: quote.kernel,
        quote,
      });
    }

    if (spec.minOutUnits !== undefined && spec.minOutUnits !== null) {
      const minOut = toStrictU128(spec.minOutUnits, 'minOutUnits', 1n);
      if (quote.amountOut < minOut) {
        return Object.freeze({
          schema: DEEPBOOK_PRESCREEN_SCHEMA,
          passed: false,
          skipped: false,
          reason: 'DEEPBOOK_INSUFFICIENT_OUTPUT',
          kernel: quote.kernel,
          quote,
        });
      }
    }

    return Object.freeze({
      schema: DEEPBOOK_PRESCREEN_SCHEMA,
      passed: true,
      skipped: false,
      reason: 'DEEPBOOK_PRESCREEN_PASS',
      kernel: quote.kernel,
      quote,
    });
  } catch (err) {
    const reason = err instanceof DeepBookV3Error ? err.code : 'DEEPBOOK_INVALID_BOOK';
    return Object.freeze({
      schema: DEEPBOOK_PRESCREEN_SCHEMA,
      passed: false,
      skipped: false,
      reason,
      kernel: registeredNativeKernel ? 'rust_napi' : 'js_bigint',
      quote: null,
    });
  }
}
