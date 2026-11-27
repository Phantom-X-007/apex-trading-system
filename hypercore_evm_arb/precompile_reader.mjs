/**
 * APEX Wave 20-B — HyperCore Precompile & HyperEVM DEX Single-Multicall3 Reader (Pure BigInt).
 *
 * Encodes and decodes HyperEVM (chain 999) native HyperCore L1 read precompiles alongside HyperEVM DEX pool
 * state reads (`slot0()`, `globalState()`, `getReserves()`, `querySwap()`, `liquidity()`) in ONE batched
 * Multicall3 `aggregate3` call so every HyperCore price and every DEX pool price reflect the exact same block.
 *
 * Precompile addresses (configurable via options):
 *   - markPx(uint32 perpIdx)    -> 0x0000000000000000000000000000000000000807 -> uint64
 *   - oraclePx(uint32 perpIdx)  -> 0x0000000000000000000000000000000000000808 -> uint64
 *   - spotPx(uint32 spotIdx)    -> 0x0000000000000000000000000000000000000809 -> uint64
 *   - bbo(uint32 assetIdx)      -> 0x000000000000000000000000000000000000080e -> (uint64 bid, uint64 ask)
 *
 * Exact scale normalization into 1e18 WAD (pure BigInt, zero floats):
 *   - Perp price: raw / 10^(6 - szDecimals)     => wad = raw * 10^(12 + szDecimals)     (0 <= szDecimals <= 6)
 *   - Spot price: raw / 10^(8 - baseSzDecimals) => wad = raw * 10^(10 + baseSzDecimals) (0 <= baseSzDecimals <= 8)
 *
 * Fail-closed invariants:
 *   - Zero, negative, overflowed (> uint64), truncated, or reverted precompile reads fail closed (`ok: false`).
 *   - Crossed or locked BBO (`bid >= ask`), `bid <= 0n`, or `ask <= 0n` fail closed (`ok: false`).
 *   - Zero/invalid `sqrtPriceX96`, zero `getReserves()`, or zero WOOFi `querySwap` output fail closed (`ok: false`).
 */
import {
  MAX_UINT112,
  MAX_UINT128,
  MAX_UINT160,
  MAX_UINT32,
  MAX_UINT64,
  MULTICALL3_ADDRESS,
  Q192,
  Q96,
  SafetyError,
  WAD,
  abiEncode,
  abiFn,
  abiWord,
  isqrt,
  multicall3,
  reqAddress,
  reqInt,
} from "./rpc_safety.mjs";

export const PRECOMPILE_ADDRESSES = Object.freeze({
  markPx: "0x0000000000000000000000000000000000000807",
  oraclePx: "0x0000000000000000000000000000000000000808",
  spotPx: "0x0000000000000000000000000000000000000809",
  bbo: "0x000000000000000000000000000000000000080e",
});

/** Spot assets in HyperCore bbo(uint32 assetIdx) use 10000 + spotIdx. */
export const SPOT_BBO_INDEX_OFFSET = 10_000;

export const FN_SLOT0 = abiFn("slot0()", [], ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]);
export const FN_GLOBAL_STATE = abiFn("globalState()", [], ["uint160", "int24", "uint16", "uint8", "uint16", "bool"]);
export const FN_GET_RESERVES = abiFn("getReserves()", [], ["uint112", "uint112", "uint32"]);
export const FN_LIQUIDITY = abiFn("liquidity()", [], ["uint128"]);
export const FN_WOOFI_QUERY_SWAP = abiFn("querySwap(address,address,uint256)", ["address", "address", "uint256"], ["uint256"]);

const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;

// ---------------------------------------------------------------------------------------------------------------
// 1. HyperCore Read Precompile Pure-BigInt Encoders (raw ABI-encoded uint32, no 4-byte selector)
// ---------------------------------------------------------------------------------------------------------------
export function validateUint32Index(name, idx) {
  const v = typeof idx === "bigint" ? idx : Number.isSafeInteger(idx) ? BigInt(idx) : null;
  if (v === null || v < 0n || v > MAX_UINT32) {
    throw new SafetyError("INVALID_PRECOMPILE_INDEX", `${name} must be a uint32 (0..${MAX_UINT32})`);
  }
  return v;
}

/** Encode raw 32-byte ABI calldata for HyperCore read precompiles taking `(uint32)`. */
export function encodeUint32Arg(idx, name = "index") {
  const v = validateUint32Index(name, idx);
  return abiEncode(["uint32"], [v]);
}

export function encodeMarkPxCall(perpIdx, addresses = PRECOMPILE_ADDRESSES) {
  return {
    kind: "markPx",
    target: reqAddress("precompile.markPx", addresses.markPx),
    allowFailure: true,
    callData: encodeUint32Arg(perpIdx, "perpIdx"),
  };
}

export function encodeOraclePxCall(perpIdx, addresses = PRECOMPILE_ADDRESSES) {
  return {
    kind: "oraclePx",
    target: reqAddress("precompile.oraclePx", addresses.oraclePx),
    allowFailure: true,
    callData: encodeUint32Arg(perpIdx, "perpIdx"),
  };
}

export function encodeSpotPxCall(spotIdx, addresses = PRECOMPILE_ADDRESSES) {
  return {
    kind: "spotPx",
    target: reqAddress("precompile.spotPx", addresses.spotPx),
    allowFailure: true,
    callData: encodeUint32Arg(spotIdx, "spotIdx"),
  };
}

export function encodeBboCall(assetIdx, addresses = PRECOMPILE_ADDRESSES) {
  return {
    kind: "bbo",
    target: reqAddress("precompile.bbo", addresses.bbo),
    allowFailure: true,
    callData: encodeUint32Arg(assetIdx, "assetIdx"),
  };
}

export function spotBboAssetIndex(spotIdx) {
  const s = validateUint32Index("spotIdx", spotIdx);
  const idx = s + BigInt(SPOT_BBO_INDEX_OFFSET);
  if (idx > MAX_UINT32) throw new SafetyError("INVALID_PRECOMPILE_INDEX", "spot BBO index overflows uint32");
  return Number(idx);
}

// ---------------------------------------------------------------------------------------------------------------
// 2. Exact Pure-BigInt Decimal Scaling to 1e18 WAD (Zero Floats)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Normalize raw HyperCore perp precompile price (scaled by 10^(6 - szDecimals)) to 1e18 WAD.
 * Fails closed on negative, zero, non-BigInt, > uint64, or out-of-range szDecimals.
 */
export function normalizePerpPxToWad(rawPx, szDecimals) {
  reqInt("szDecimals", szDecimals, { min: 0, max: 6 });
  if (typeof rawPx !== "bigint") return { ok: false, error: "INVALID_TYPE", wad: null };
  if (rawPx < 0n) return { ok: false, error: "NEGATIVE_PRICE", wad: null };
  if (rawPx === 0n) return { ok: false, error: "ZERO_PRICE", wad: null };
  if (rawPx > MAX_UINT64) return { ok: false, error: "UINT64_OVERFLOW", wad: null };
  // raw / 10^(6 - szDecimals) * 10^18 === raw * 10^(12 + szDecimals)
  const scaleExp = 12 + szDecimals;
  const wad = rawPx * 10n ** BigInt(scaleExp);
  return { ok: true, error: null, raw: rawPx, scaleDecimals: 6 - szDecimals, wad };
}

/**
 * Normalize raw HyperCore spot precompile price (scaled by 10^(8 - baseSzDecimals)) to 1e18 WAD.
 * Fails closed on negative, zero, non-BigInt, > uint64, or out-of-range baseSzDecimals.
 */
export function normalizeSpotPxToWad(rawPx, baseSzDecimals) {
  reqInt("baseSzDecimals", baseSzDecimals, { min: 0, max: 8 });
  if (typeof rawPx !== "bigint") return { ok: false, error: "INVALID_TYPE", wad: null };
  if (rawPx < 0n) return { ok: false, error: "NEGATIVE_PRICE", wad: null };
  if (rawPx === 0n) return { ok: false, error: "ZERO_PRICE", wad: null };
  if (rawPx > MAX_UINT64) return { ok: false, error: "UINT64_OVERFLOW", wad: null };
  // raw / 10^(8 - baseSzDecimals) * 10^18 === raw * 10^(10 + baseSzDecimals)
  const scaleExp = 10 + baseSzDecimals;
  const wad = rawPx * 10n ** BigInt(scaleExp);
  return { ok: true, error: null, raw: rawPx, scaleDecimals: 8 - baseSzDecimals, wad };
}

/** Helper to encode a WAD price back into raw HyperCore uint64 (for tests / offline sample fixtures). */
export function wadToPerpRawPx(wad, szDecimals) {
  reqInt("szDecimals", szDecimals, { min: 0, max: 6 });
  if (typeof wad !== "bigint" || wad <= 0n) throw new SafetyError("INVALID_INPUT", "wad must be positive BigInt");
  const factor = 10n ** BigInt(12 + szDecimals);
  const raw = wad / factor;
  if (raw <= 0n || raw > MAX_UINT64) throw new SafetyError("INVALID_INPUT", "raw perp px out of uint64 range");
  return raw;
}

export function wadToSpotRawPx(wad, baseSzDecimals) {
  reqInt("baseSzDecimals", baseSzDecimals, { min: 0, max: 8 });
  if (typeof wad !== "bigint" || wad <= 0n) throw new SafetyError("INVALID_INPUT", "wad must be positive BigInt");
  const factor = 10n ** BigInt(10 + baseSzDecimals);
  const raw = wad / factor;
  if (raw <= 0n || raw > MAX_UINT64) throw new SafetyError("INVALID_INPUT", "raw spot px out of uint64 range");
  return raw;
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Fail-Closed HyperCore Precompile Decoders
// ---------------------------------------------------------------------------------------------------------------
function decodeSingleUint64Return(returnData) {
  if (typeof returnData !== "string" || !HEX_DATA_RE.test(returnData)) {
    return { ok: false, error: "MALFORMED_HEX", raw: null };
  }
  if (returnData.length !== 2 + 64) {
    return { ok: false, error: "INVALID_WORD_LENGTH", raw: null };
  }
  const w = abiWord(returnData, 0);
  if (w === null) return { ok: false, error: "DECODE_FAILED", raw: null };
  if (w >> 64n !== 0n) return { ok: false, error: "UINT64_OVERFLOW", raw: null };
  if (w === 0n) return { ok: false, error: "ZERO_PRICE", raw: null };
  return { ok: true, error: null, raw: w };
}

export function decodeMarkPx(returnData, szDecimals) {
  const dec = decodeSingleUint64Return(returnData);
  if (!dec.ok) return { ok: false, error: dec.error, raw: null, wad: null };
  return normalizePerpPxToWad(dec.raw, szDecimals);
}

export function decodeOraclePx(returnData, szDecimals) {
  const dec = decodeSingleUint64Return(returnData);
  if (!dec.ok) return { ok: false, error: dec.error, raw: null, wad: null };
  return normalizePerpPxToWad(dec.raw, szDecimals);
}

export function decodeSpotPx(returnData, baseSzDecimals) {
  const dec = decodeSingleUint64Return(returnData);
  if (!dec.ok) return { ok: false, error: dec.error, raw: null, wad: null };
  return normalizeSpotPxToWad(dec.raw, baseSzDecimals);
}

/**
 * Decode HyperCore `bbo(uint32 assetIdx)` returning `(uint64 bid, uint64 ask)`.
 * Mode is `"spot"` (`10^(8 - baseSzDecimals)`) or `"perp"` (`10^(6 - szDecimals)`).
 * Fails closed on:
 *   - non-64-byte returnData or overflowed uint64 words
 *   - bid <= 0n or ask <= 0n
 *   - crossed or locked book (`bid >= ask`)
 */
export function decodeBbo(returnData, { marketKind = "spot", szDecimals = 0 } = {}) {
  if (marketKind !== "spot" && marketKind !== "perp") {
    throw new SafetyError("INVALID_INPUT", `unsupported BBO marketKind: ${marketKind}`);
  }
  if (typeof returnData !== "string" || !HEX_DATA_RE.test(returnData)) {
    return { ok: false, error: "MALFORMED_HEX", bidRaw: null, askRaw: null, bidWad: null, askWad: null, midWad: null };
  }
  if (returnData.length !== 2 + 128) {
    return { ok: false, error: "INVALID_BBO_LENGTH", bidRaw: null, askRaw: null, bidWad: null, askWad: null, midWad: null };
  }
  const bidRaw = abiWord(returnData, 0);
  const askRaw = abiWord(returnData, 1);
  if (bidRaw === null || askRaw === null) {
    return { ok: false, error: "DECODE_FAILED", bidRaw: null, askRaw: null, bidWad: null, askWad: null, midWad: null };
  }
  if (bidRaw >> 64n !== 0n || askRaw >> 64n !== 0n) {
    return { ok: false, error: "UINT64_OVERFLOW", bidRaw: null, askRaw: null, bidWad: null, askWad: null, midWad: null };
  }
  if (bidRaw === 0n) {
    return { ok: false, error: "ZERO_BID", bidRaw, askRaw, bidWad: null, askWad: null, midWad: null };
  }
  if (askRaw === 0n) {
    return { ok: false, error: "ZERO_ASK", bidRaw, askRaw, bidWad: null, askWad: null, midWad: null };
  }
  if (bidRaw >= askRaw) {
    return { ok: false, error: "CROSSED_BBO", bidRaw, askRaw, bidWad: null, askWad: null, midWad: null };
  }
  const normBid = marketKind === "spot" ? normalizeSpotPxToWad(bidRaw, szDecimals) : normalizePerpPxToWad(bidRaw, szDecimals);
  const normAsk = marketKind === "spot" ? normalizeSpotPxToWad(askRaw, szDecimals) : normalizePerpPxToWad(askRaw, szDecimals);
  if (!normBid.ok || !normAsk.ok) {
    return {
      ok: false,
      error: normBid.error || normAsk.error,
      bidRaw,
      askRaw,
      bidWad: null,
      askWad: null,
      midWad: null,
    };
  }
  if (normBid.wad >= normAsk.wad) {
    return { ok: false, error: "CROSSED_BBO", bidRaw, askRaw, bidWad: null, askWad: null, midWad: null };
  }
  const midWad = (normBid.wad + normAsk.wad) / 2n;
  return {
    ok: true,
    error: null,
    marketKind,
    bidRaw,
    askRaw,
    bidWad: normBid.wad,
    askWad: normAsk.wad,
    midWad,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// 4. HyperEVM DEX Pool Encoders & Pure-BigInt WAD Decoders (V3 slot0, Algebra globalState, V2 getReserves, WOOFi)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Convert Uniswap V3 / Algebra `sqrtPriceX96` into exact 1e18 WAD quote-per-base price (pure BigInt).
 */
export function sqrtPriceX96ToPriceWad(sqrtPriceX96, { baseDecimals, quoteDecimals, baseIsToken0 = true }) {
  reqInt("baseDecimals", baseDecimals, { min: 0, max: 36 });
  reqInt("quoteDecimals", quoteDecimals, { min: 0, max: 36 });
  if (typeof sqrtPriceX96 !== "bigint" || sqrtPriceX96 <= 0n || sqrtPriceX96 > MAX_UINT160) {
    return { ok: false, error: "INVALID_SQRT_PRICE", priceWad: null };
  }
  const sq = sqrtPriceX96 * sqrtPriceX96;
  const baseScale = 10n ** BigInt(baseDecimals);
  const quoteScale = 10n ** BigInt(quoteDecimals);
  let priceWad;
  if (baseIsToken0) {
    priceWad = (sq * WAD * baseScale) / (Q192 * quoteScale);
  } else {
    priceWad = (Q192 * WAD * baseScale) / (sq * quoteScale);
  }
  if (priceWad <= 0n) return { ok: false, error: "ZERO_COMPUTED_PRICE", priceWad: null };
  return { ok: true, error: null, priceWad };
}

/** Inverse helper (pure BigInt isqrt) to build exact `sqrtPriceX96` fixtures from a WAD price. */
export function wadPriceToSqrtPriceX96(priceWad, { baseDecimals, quoteDecimals, baseIsToken0 = true }) {
  reqInt("baseDecimals", baseDecimals, { min: 0, max: 36 });
  reqInt("quoteDecimals", quoteDecimals, { min: 0, max: 36 });
  if (typeof priceWad !== "bigint" || priceWad <= 0n) {
    throw new SafetyError("INVALID_INPUT", "priceWad must be positive BigInt");
  }
  const baseScale = 10n ** BigInt(baseDecimals);
  const quoteScale = 10n ** BigInt(quoteDecimals);
  let sq;
  if (baseIsToken0) {
    sq = (priceWad * Q192 * quoteScale) / (WAD * baseScale);
  } else {
    sq = (Q192 * WAD * baseScale) / (priceWad * quoteScale);
  }
  const s = isqrt(sq);
  if (s <= 0n || s > MAX_UINT160) throw new SafetyError("INVALID_INPUT", "computed sqrtPriceX96 out of uint160 range");
  return s;
}

/** Word-level decode of V3 `slot0()` (works for both 7-word UniV3 and 6-word Slipstream/Hybra V4). */
export function decodeSlot0Price(returnData, { baseDecimals, quoteDecimals, baseIsToken0 = true }) {
  const w0 = abiWord(returnData, 0);
  if (w0 === null || w0 === 0n || w0 > MAX_UINT160) {
    return { ok: false, error: "INVALID_SQRT_PRICE", sqrtPriceX96: null, tick: null, priceWad: null };
  }
  const w1 = abiWord(returnData, 1);
  let tick = null;
  if (w1 !== null) {
    const t = BigInt.asIntN(256, w1);
    if (t >= -(1n << 23n) && t < 1n << 23n) tick = Number(t);
  }
  const px = sqrtPriceX96ToPriceWad(w0, { baseDecimals, quoteDecimals, baseIsToken0 });
  if (!px.ok) return { ok: false, error: px.error, sqrtPriceX96: w0, tick, priceWad: null };
  return { ok: true, error: null, sqrtPriceX96: w0, tick, priceWad: px.priceWad };
}

/** Word-level decode of Algebra `globalState()` (KittenSwap / Nest): extracts sqrtPriceX96, tick, and dynamic feePpm. */
export function decodeGlobalStatePrice(returnData, { baseDecimals, quoteDecimals, baseIsToken0 = true }) {
  const head = decodeSlot0Price(returnData, { baseDecimals, quoteDecimals, baseIsToken0 });
  if (!head.ok) return { ...head, dynamicFeePpm: null };
  const w2 = abiWord(returnData, 2);
  let dynamicFeePpm = null;
  if (w2 !== null && w2 >= 0n && w2 <= 100_000n) {
    dynamicFeePpm = w2;
  }
  return { ...head, dynamicFeePpm };
}

/** Decode Uniswap V2 / HyperSwap V2 / Laminar V2 `getReserves()` into exact 1e18 WAD price. */
export function decodeGetReservesPrice(returnData, { baseDecimals, quoteDecimals, baseIsToken0 = true }) {
  reqInt("baseDecimals", baseDecimals, { min: 0, max: 36 });
  reqInt("quoteDecimals", quoteDecimals, { min: 0, max: 36 });
  const r0 = abiWord(returnData, 0);
  const r1 = abiWord(returnData, 1);
  if (r0 === null || r1 === null || r0 > MAX_UINT112 || r1 > MAX_UINT112) {
    return { ok: false, error: "INVALID_RESERVES", reserve0: null, reserve1: null, priceWad: null };
  }
  if (r0 === 0n || r1 === 0n) {
    return { ok: false, error: "ZERO_RESERVES", reserve0: r0, reserve1: r1, priceWad: null };
  }
  const baseReserve = baseIsToken0 ? r0 : r1;
  const quoteReserve = baseIsToken0 ? r1 : r0;
  const priceWad = (quoteReserve * WAD * 10n ** BigInt(baseDecimals)) / (baseReserve * 10n ** BigInt(quoteDecimals));
  if (priceWad <= 0n) return { ok: false, error: "ZERO_COMPUTED_PRICE", reserve0: r0, reserve1: r1, priceWad: null };
  return { ok: true, error: null, reserve0: r0, reserve1: r1, priceWad };
}

/** Decode WOOFi `querySwap(fromToken, toToken, fromAmount)` return value into exact 1e18 WAD price. */
export function decodeWoofiQueryPrice(returnData, { fromAmount, baseDecimals, quoteDecimals }) {
  reqInt("baseDecimals", baseDecimals, { min: 0, max: 36 });
  reqInt("quoteDecimals", quoteDecimals, { min: 0, max: 36 });
  if (typeof fromAmount !== "bigint" || fromAmount <= 0n) {
    return { ok: false, error: "INVALID_FROM_AMOUNT", toAmount: null, priceWad: null };
  }
  const toAmount = abiWord(returnData, 0);
  if (toAmount === null || toAmount === 0n) {
    return { ok: false, error: "ZERO_WOOFI_QUOTE", toAmount, priceWad: null };
  }
  const priceWad = (toAmount * WAD * 10n ** BigInt(baseDecimals)) / (fromAmount * 10n ** BigInt(quoteDecimals));
  if (priceWad <= 0n) return { ok: false, error: "ZERO_COMPUTED_PRICE", toAmount, priceWad: null };
  return { ok: true, error: null, toAmount, priceWad };
}

export function decodeLiquidityValue(returnData) {
  const w = abiWord(returnData, 0);
  if (w === null || w > MAX_UINT128) return null;
  return w;
}

export function encodePoolReadCall(pool) {
  const target = reqAddress("pool.address", pool.address);
  switch (pool.poolKind) {
    case "v3":
      return { target, allowFailure: true, callData: FN_SLOT0.data([]) };
    case "algebra":
      return { target, allowFailure: true, callData: FN_GLOBAL_STATE.data([]) };
    case "v2":
      return { target, allowFailure: true, callData: FN_GET_RESERVES.data([]) };
    case "woofi": {
      const fromToken = reqAddress("pool.baseToken", pool.baseToken);
      const toToken = reqAddress("pool.quoteToken", pool.quoteToken);
      const probeAmount = pool.probeAmount ?? 10n ** BigInt(pool.baseDecimals);
      return { target, allowFailure: true, callData: FN_WOOFI_QUERY_SWAP.data([fromToken, toToken, probeAmount]) };
    }
    default:
      throw new SafetyError("UNSUPPORTED_POOL_KIND", String(pool.poolKind));
  }
}

// ---------------------------------------------------------------------------------------------------------------
// 5. Unified Single-Multicall3 Snapshot Builder & Decoder (HyperCore Precompiles + HyperEVM Pools)
// ---------------------------------------------------------------------------------------------------------------
/**
 * Execute ONE batched Multicall3 `aggregate3` call containing all configured HyperCore precompile reads
 * (`markPx`, `oraclePx`, `spotPx`, `bbo`) AND all configured HyperEVM DEX pool reads (`slot0`, `globalState`,
 * `getReserves`, `querySwap`, plus optional `liquidity()`).
 *
 * Every read is decoded fail-closed with pure BigInt WAD math.
 */
export async function readCoreAndPoolsSnapshot(
  rpc,
  { assets = [], pools = [], precompileAddresses = PRECOMPILE_ADDRESSES, multicallAddress = MULTICALL3_ADDRESS, blockTag = "latest", chunkSize = 200 } = {},
) {
  const calls = [];
  const assetSlots = [];
  const poolSlots = [];

  for (const asset of assets) {
    const slot = { asset, markIdx: null, oracleIdx: null, spotIdx: null, bboIdx: null };
    if (asset.perpIdx != null) {
      slot.markIdx = calls.length;
      calls.push(encodeMarkPxCall(asset.perpIdx, precompileAddresses));
      slot.oracleIdx = calls.length;
      calls.push(encodeOraclePxCall(asset.perpIdx, precompileAddresses));
    }
    if (asset.spotIdx != null) {
      slot.spotIdx = calls.length;
      calls.push(encodeSpotPxCall(asset.spotIdx, precompileAddresses));
    }
    if (asset.bboAssetIdx != null) {
      slot.bboIdx = calls.length;
      calls.push(encodeBboCall(asset.bboAssetIdx, precompileAddresses));
    }
    assetSlots.push(slot);
  }

  for (const pool of pools) {
    const slot = { pool, priceIdx: calls.length, liquidityIdx: null };
    calls.push(encodePoolReadCall(pool));
    if (pool.readLiquidity && (pool.poolKind === "v3" || pool.poolKind === "algebra")) {
      slot.liquidityIdx = calls.length;
      calls.push({ target: reqAddress("pool.address", pool.address), allowFailure: true, callData: FN_LIQUIDITY.data([]) });
    }
    poolSlots.push(slot);
  }

  const rawResults = await multicall3(rpc, calls, { blockTag, address: multicallAddress, chunkSize });

  const coreAssets = {};
  for (const slot of assetSlots) {
    const { asset } = slot;
    const errors = [];

    let mark = null;
    if (slot.markIdx !== null) {
      const r = rawResults[slot.markIdx];
      mark = r.success ? decodeMarkPx(r.returnData, asset.szDecimals) : { ok: false, error: "PRECOMPILE_CALL_FAILED", raw: null, wad: null };
      if (!mark.ok) errors.push(`markPx:${mark.error}`);
    }

    let oracle = null;
    if (slot.oracleIdx !== null) {
      const r = rawResults[slot.oracleIdx];
      oracle = r.success ? decodeOraclePx(r.returnData, asset.szDecimals) : { ok: false, error: "PRECOMPILE_CALL_FAILED", raw: null, wad: null };
      if (!oracle.ok) errors.push(`oraclePx:${oracle.error}`);
    }

    let spot = null;
    if (slot.spotIdx !== null) {
      const r = rawResults[slot.spotIdx];
      const dec = asset.baseSzDecimals ?? asset.szDecimals ?? 0;
      spot = r.success ? decodeSpotPx(r.returnData, dec) : { ok: false, error: "PRECOMPILE_CALL_FAILED", raw: null, wad: null };
      if (!spot.ok) errors.push(`spotPx:${spot.error}`);
    }

    let bbo = null;
    if (slot.bboIdx !== null) {
      const r = rawResults[slot.bboIdx];
      const bboMarketKind = asset.bboMarketKind ?? (asset.bboAssetIdx >= SPOT_BBO_INDEX_OFFSET ? "spot" : "perp");
      const bboSzDec = bboMarketKind === "spot" ? (asset.baseSzDecimals ?? asset.szDecimals ?? 0) : (asset.szDecimals ?? 0);
      bbo = r.success
        ? decodeBbo(r.returnData, { marketKind: bboMarketKind, szDecimals: bboSzDec })
        : { ok: false, error: "PRECOMPILE_CALL_FAILED", bidRaw: null, askRaw: null, bidWad: null, askWad: null, midWad: null };
      if (!bbo.ok) errors.push(`bbo:${bbo.error}`);
    }

    const bboOk = slot.bboIdx === null ? true : Boolean(bbo?.ok);
    const hasUsablePrice = Boolean(bbo?.ok || mark?.ok || oracle?.ok || spot?.ok);
    coreAssets[asset.assetId] = {
      assetId: asset.assetId,
      pair: asset.pair,
      ok: bboOk && hasUsablePrice && errors.length === 0,
      bboOk: Boolean(bbo?.ok),
      errors,
      markPxWad: mark?.ok ? mark.wad : null,
      oraclePxWad: oracle?.ok ? oracle.wad : null,
      spotPxWad: spot?.ok ? spot.wad : null,
      bboBidWad: bbo?.ok ? bbo.bidWad : null,
      bboAskWad: bbo?.ok ? bbo.askWad : null,
      bboMidWad: bbo?.ok ? bbo.midWad : null,
      raw: {
        mark: mark?.raw ?? null,
        oracle: oracle?.raw ?? null,
        spot: spot?.raw ?? null,
        bboBid: bbo?.bidRaw ?? null,
        bboAsk: bbo?.askRaw ?? null,
      },
    };
  }

  const poolStates = [];
  for (const slot of poolSlots) {
    const { pool } = slot;
    const r = rawResults[slot.priceIdx];
    let decoded;
    if (!r.success) {
      decoded = { ok: false, error: "POOL_CALL_FAILED", priceWad: null };
    } else if (pool.poolKind === "v3") {
      decoded = decodeSlot0Price(r.returnData, pool);
    } else if (pool.poolKind === "algebra") {
      decoded = decodeGlobalStatePrice(r.returnData, pool);
    } else if (pool.poolKind === "v2") {
      decoded = decodeGetReservesPrice(r.returnData, pool);
    } else if (pool.poolKind === "woofi") {
      const probeAmount = pool.probeAmount ?? 10n ** BigInt(pool.baseDecimals);
      decoded = decodeWoofiQueryPrice(r.returnData, { fromAmount: probeAmount, baseDecimals: pool.baseDecimals, quoteDecimals: pool.quoteDecimals });
    } else {
      decoded = { ok: false, error: "UNSUPPORTED_POOL_KIND", priceWad: null };
    }

    let liquidity = null;
    if (slot.liquidityIdx !== null) {
      const lr = rawResults[slot.liquidityIdx];
      if (lr.success) liquidity = decodeLiquidityValue(lr.returnData);
    }

    // Dynamic Algebra fee overrides static feeBp if readable (converted ceiling to bps)
    let effectiveFeeBp = pool.feeBp;
    if (decoded.ok && decoded.dynamicFeePpm != null && decoded.dynamicFeePpm > 0n) {
      effectiveFeeBp = (decoded.dynamicFeePpm + 99n) / 100n;
    }

    poolStates.push({
      poolId: pool.poolId,
      pair: pool.pair,
      dex: pool.dex,
      poolKind: pool.poolKind,
      address: pool.address.toLowerCase(),
      ok: decoded.ok,
      error: decoded.error ?? null,
      priceWad: decoded.priceWad ?? null,
      feeBp: effectiveFeeBp,
      flashNotionalUsdMicro: pool.flashNotionalUsdMicro ?? null,
      liquidity,
      tick: decoded.tick ?? null,
    });
  }

  return {
    totalSubcalls: calls.length,
    coreAssets,
    poolStates,
  };
}
