/**
 * APEX Wave 68 Track 4 — HyperCore L1Read Precompile Decoder, Multi-DEX HyperEVM
 * Split-Route Basis Optimizer & Dual-Block (2M Small / 30M Big) Auction Scheduler.
 *
 * Pure Lane A (`hypercore_evm_arb/`), 100% READ-ONLY / NON-SIGNING:
 *   - LIVE_ORDER_CAPABLE = false, LIVE_BROADCAST_CAPABLE = false
 *   - Zero network calls, zero keys, zero external dependencies
 *   - Exact BigInt arithmetic throughout (zero Number precision loss above 2^53)
 *   - Fail closed on zero/stale/truncated/non-32-byte-aligned precompile responses,
 *     inverted/locked BBO, stale L1 block lag, thin spreads below 1-block adverse
 *     selection buffer, duplicate pool IDs, or gas/profit budget violations.
 */
import {
  BPS,
  BROADCAST_CAPABLE,
  HYPEREVM_CHAIN_ID,
  MAX_UINT160,
  MAX_UINT32,
  MAX_UINT64,
  PPM,
  Q96,
  SafetyError,
  WAD,
  abiEncode,
  abiWord,
  ceilDiv,
  maxBig,
  minBig,
  reqAddress,
  reqInt,
} from "./rpc_safety.mjs";
import {
  DEFAULT_BUFFER_Z_SCALE100,
  DEFAULT_SIGMA_1D_BP,
  MAX_COREWRITER_DELAY_MS,
  computeAdverseMoveBuffer,
} from "./corewriter_async_buffer.mjs";

export const SCHEMA = "apex.hypercore_evm_arb.basis_overdrive.v1";
export const LIVE_ORDER_CAPABLE = false;
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false
export const READ_ONLY_NON_SIGNING = true;
export { HYPEREVM_CHAIN_ID, BPS, PPM, WAD, Q96, MAX_UINT32, MAX_UINT64, MAX_UINT160 };

// -----------------------------------------------------------------------------
// 1. Exact-BigInt HyperEVM L1Read Precompile ABI Encoder & Decoder (0x0800..0x080f)
// -----------------------------------------------------------------------------

export const L1READ_PRECOMPILES = Object.freeze({
  position: "0x0000000000000000000000000000000000000800",
  spotBalance: "0x0000000000000000000000000000000000000801",
  vaultEquity: "0x0000000000000000000000000000000000000802",
  withdrawable: "0x0000000000000000000000000000000000000803",
  delegations: "0x0000000000000000000000000000000000000804",
  delegatorSummary: "0x0000000000000000000000000000000000000805",
  markPx: "0x0000000000000000000000000000000000000806",
  oraclePx: "0x0000000000000000000000000000000000000807",
  spotPx: "0x0000000000000000000000000000000000000808",
  l1BlockNumber: "0x0000000000000000000000000000000000000809",
  perpAssetInfo: "0x000000000000000000000000000000000000080a",
  spotInfo: "0x000000000000000000000000000000000000080b",
  tokenInfo: "0x000000000000000000000000000000000000080c",
  tokenSupply: "0x000000000000000000000000000000000000080d",
  bbo: "0x000000000000000000000000000000000000080e",
  accountMarginSummary: "0x000000000000000000000000000000000000080f",
});

export const SPOT_BBO_ASSET_OFFSET = 10_000n;
const MAX_UINT8 = 255n;
const MAX_UINT16 = 65_535n;
const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;
const PRINTABLE_SYMBOL_RE = /^[\x21-\x7e]{1,64}$/;

const isPosBig = (v) => typeof v === "bigint" && v > 0n;
const isNonNegBig = (v) => typeof v === "bigint" && v >= 0n;

function toUint32BigStrict(name, v) {
  let b;
  if (typeof v === "bigint") {
    b = v;
  } else if (typeof v === "number" && Number.isSafeInteger(v)) {
    b = BigInt(v);
  } else {
    throw new SafetyError("INVALID_PRECOMPILE_INDEX", `${name} must be a uint32 BigInt or safe integer`);
  }
  if (b < 0n || b > MAX_UINT32) {
    throw new SafetyError("INVALID_PRECOMPILE_INDEX", `${name} out of uint32 range`);
  }
  return b;
}

function toUint64BigStrict(name, v) {
  if (typeof v !== "bigint" || v < 0n || v > MAX_UINT64) {
    throw new SafetyError("INVALID_INPUT", `${name} must be a uint64 BigInt`);
  }
  return v;
}

/** Spot BBO asset index on HyperCore is 10_000 + spotIdx (pure BigInt). */
export function l1SpotBboAssetIndex(spotIdx) {
  const s = toUint32BigStrict("spotIdx", spotIdx);
  const idx = s + SPOT_BBO_ASSET_OFFSET;
  if (idx > MAX_UINT32) {
    throw new SafetyError("INVALID_PRECOMPILE_INDEX", "spot BBO index overflows uint32");
  }
  return idx;
}

// --- L1Read Calldata Encoders (raw ABI params, no 4-byte function selector) ---

export function encodeL1ReadMarkPxCall(perpIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("perpIdx", perpIdx);
  return {
    kind: "markPx",
    target: reqAddress("l1read.markPx", addresses.markPx ?? L1READ_PRECOMPILES.markPx),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadOraclePxCall(perpIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("perpIdx", perpIdx);
  return {
    kind: "oraclePx",
    target: reqAddress("l1read.oraclePx", addresses.oraclePx ?? L1READ_PRECOMPILES.oraclePx),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadSpotPxCall(spotIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("spotIdx", spotIdx);
  return {
    kind: "spotPx",
    target: reqAddress("l1read.spotPx", addresses.spotPx ?? L1READ_PRECOMPILES.spotPx),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadL1BlockNumberCall(addresses = L1READ_PRECOMPILES) {
  return {
    kind: "l1BlockNumber",
    target: reqAddress("l1read.l1BlockNumber", addresses.l1BlockNumber ?? L1READ_PRECOMPILES.l1BlockNumber),
    allowFailure: true,
    callData: "0x",
  };
}

export function encodeL1ReadPerpAssetInfoCall(perpIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("perpIdx", perpIdx);
  return {
    kind: "perpAssetInfo",
    target: reqAddress("l1read.perpAssetInfo", addresses.perpAssetInfo ?? L1READ_PRECOMPILES.perpAssetInfo),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadSpotInfoCall(spotIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("spotIdx", spotIdx);
  return {
    kind: "spotInfo",
    target: reqAddress("l1read.spotInfo", addresses.spotInfo ?? L1READ_PRECOMPILES.spotInfo),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadBboCall(assetIdx, addresses = L1READ_PRECOMPILES) {
  const idx = toUint32BigStrict("assetIdx", assetIdx);
  return {
    kind: "bbo",
    target: reqAddress("l1read.bbo", addresses.bbo ?? L1READ_PRECOMPILES.bbo),
    allowFailure: true,
    callData: abiEncode(["uint32"], [idx]),
  };
}

export function encodeL1ReadPositionCall(user, perpIdx, addresses = L1READ_PRECOMPILES) {
  const addr = reqAddress("user", user);
  const idx = toUint32BigStrict("perpIdx", perpIdx);
  if (idx > MAX_UINT16) throw new SafetyError("INVALID_PRECOMPILE_INDEX", "position perpIdx must fit uint16");
  return {
    kind: "position",
    target: reqAddress("l1read.position", addresses.position ?? L1READ_PRECOMPILES.position),
    allowFailure: true,
    callData: abiEncode(["address", "uint16"], [addr, idx]),
  };
}

export function encodeL1ReadSpotBalanceCall(user, tokenIdx, addresses = L1READ_PRECOMPILES) {
  const addr = reqAddress("user", user);
  const tok = toUint64BigStrict("tokenIdx", typeof tokenIdx === "bigint" ? tokenIdx : BigInt(reqInt("tokenIdx", tokenIdx, { min: 0 })));
  return {
    kind: "spotBalance",
    target: reqAddress("l1read.spotBalance", addresses.spotBalance ?? L1READ_PRECOMPILES.spotBalance),
    allowFailure: true,
    callData: abiEncode(["address", "uint64"], [addr, tok]),
  };
}

// --- L1Read Return-Payload ABI Encoders (for offline replay & deterministic round-trip fixtures) ---

export function encodeUint64Return(value) {
  return abiEncode(["uint64"], [toUint64BigStrict("value", value)]);
}

export function encodeBboReturn(bidRaw, askRaw) {
  return abiEncode(["uint64", "uint64"], [toUint64BigStrict("bidRaw", bidRaw), toUint64BigStrict("askRaw", askRaw)]);
}

export function encodePerpAssetInfoReturn({ coin, marginTableId, szDecimals, maxLeverage, onlyIsolated }) {
  if (typeof coin !== "string" || !PRINTABLE_SYMBOL_RE.test(coin)) {
    throw new SafetyError("INVALID_INPUT", "coin must be a printable non-empty symbol");
  }
  const mt = toUint32BigStrict("marginTableId", marginTableId);
  const sz = BigInt(reqInt("szDecimals", typeof szDecimals === "bigint" ? Number(szDecimals) : szDecimals, { min: 0, max: 6 }));
  const lev = BigInt(reqInt("maxLeverage", typeof maxLeverage === "bigint" ? Number(maxLeverage) : maxLeverage, { min: 1, max: 200 }));
  if (typeof onlyIsolated !== "boolean") {
    throw new SafetyError("INVALID_INPUT", "onlyIsolated must be boolean");
  }
  return abiEncode(
    [{ tuple: ["string", "uint32", "uint8", "uint8", "bool"] }],
    [[coin, mt, sz, lev, onlyIsolated]],
  );
}

export function encodeSpotInfoReturn({ name, tokens }) {
  if (typeof name !== "string" || !PRINTABLE_SYMBOL_RE.test(name)) {
    throw new SafetyError("INVALID_INPUT", "spotInfo.name must be a printable non-empty symbol");
  }
  if (!Array.isArray(tokens) || tokens.length !== 2) {
    throw new SafetyError("INVALID_INPUT", "spotInfo.tokens must be a 2-element uint64 tuple");
  }
  const t0 = toUint64BigStrict("tokens[0]", tokens[0]);
  const t1 = toUint64BigStrict("tokens[1]", tokens[1]);
  return abiEncode(
    [{ tuple: ["string", { tuple: ["uint64", "uint64"] }] }],
    [[name, [t0, t1]]],
  );
}

// --- Exact Pure-BigInt Price Normalization to 1e18 WAD ---

/**
 * Normalize raw HyperCore perp uint64 price (scaled by 10^(6 - szDecimals)) to 1e18 WAD.
 * Exact BigInt: raw / 10^(6 - szDecimals) * 10^18 === raw * 10^(12 + szDecimals).
 */
export function scalePerpRawPxToWad(rawPx, szDecimals) {
  if (!Number.isSafeInteger(szDecimals) || szDecimals < 0 || szDecimals > 6) {
    return { ok: false, error: "INVALID_SZ_DECIMALS", raw: null, scaleDecimals: null, wad: null };
  }
  if (typeof rawPx !== "bigint") {
    return { ok: false, error: "NON_BIGINT_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx < 0n) {
    return { ok: false, error: "NEGATIVE_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx === 0n) {
    return { ok: false, error: "ZERO_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx > MAX_UINT64) {
    return { ok: false, error: "UINT64_OVERFLOW", raw: null, scaleDecimals: null, wad: null };
  }
  const scaleExp = 12n + BigInt(szDecimals);
  return {
    ok: true,
    error: null,
    raw: rawPx,
    scaleDecimals: 6 - szDecimals,
    wad: rawPx * 10n ** scaleExp,
  };
}

/**
 * Normalize raw HyperCore spot uint64 price (scaled by 10^(8 - szDecimals)) to 1e18 WAD.
 * Exact BigInt: raw / 10^(8 - szDecimals) * 10^18 === raw * 10^(10 + szDecimals).
 */
export function scaleSpotRawPxToWad(rawPx, szDecimals) {
  if (!Number.isSafeInteger(szDecimals) || szDecimals < 0 || szDecimals > 8) {
    return { ok: false, error: "INVALID_SZ_DECIMALS", raw: null, scaleDecimals: null, wad: null };
  }
  if (typeof rawPx !== "bigint") {
    return { ok: false, error: "NON_BIGINT_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx < 0n) {
    return { ok: false, error: "NEGATIVE_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx === 0n) {
    return { ok: false, error: "ZERO_PRICE", raw: null, scaleDecimals: null, wad: null };
  }
  if (rawPx > MAX_UINT64) {
    return { ok: false, error: "UINT64_OVERFLOW", raw: null, scaleDecimals: null, wad: null };
  }
  const scaleExp = 10n + BigInt(szDecimals);
  return {
    ok: true,
    error: null,
    raw: rawPx,
    scaleDecimals: 8 - szDecimals,
    wad: rawPx * 10n ** scaleExp,
  };
}

// --- Fail-Closed 32-Byte-Aligned ABI Return Validators & Decoders ---

function validateAlignedAbiPayload(returnData, { minWords = 1, exactWords = null } = {}) {
  if (typeof returnData !== "string" || !HEX_DATA_RE.test(returnData)) {
    return { ok: false, error: "MALFORMED_HEX", byteLen: 0, wordCount: 0 };
  }
  const hexLen = returnData.length - 2;
  if (hexLen === 0) {
    return { ok: false, error: "EMPTY_PRECOMPILE_RESPONSE", byteLen: 0, wordCount: 0 };
  }
  const byteLen = hexLen / 2;
  if (byteLen % 32 !== 0) {
    return { ok: false, error: "NON_32_BYTE_ALIGNED", byteLen, wordCount: 0 };
  }
  const wordCount = byteLen / 32;
  if (exactWords !== null) {
    if (wordCount < exactWords) {
      return { ok: false, error: "TRUNCATED_RESPONSE", byteLen, wordCount };
    }
    if (wordCount > exactWords) {
      return { ok: false, error: "UNEXPECTED_WORD_COUNT", byteLen, wordCount };
    }
  } else if (wordCount < minWords) {
    return { ok: false, error: "TRUNCATED_RESPONSE", byteLen, wordCount };
  }
  return { ok: true, error: null, byteLen, wordCount };
}

function decodeStrictUint64Word(returnData, zeroError = "ZERO_PRICE") {
  const chk = validateAlignedAbiPayload(returnData, { exactWords: 1 });
  if (!chk.ok) return { ok: false, error: chk.error, raw: null };
  const w = abiWord(returnData, 0);
  if (w === null) return { ok: false, error: "DECODE_FAILED", raw: null };
  if (w >> 64n !== 0n) return { ok: false, error: "UINT64_OVERFLOW", raw: null };
  if (w === 0n) return { ok: false, error: zeroError, raw: 0n };
  return { ok: true, error: null, raw: w };
}

export function decodeL1ReadMarkPx(returnData, szDecimals) {
  const dec = decodeStrictUint64Word(returnData, "ZERO_PRICE");
  if (!dec.ok) return { ok: false, error: dec.error, raw: dec.raw, scaleDecimals: null, wad: null };
  return scalePerpRawPxToWad(dec.raw, szDecimals);
}

export function decodeL1ReadOraclePx(returnData, szDecimals) {
  const dec = decodeStrictUint64Word(returnData, "ZERO_PRICE");
  if (!dec.ok) return { ok: false, error: dec.error, raw: dec.raw, scaleDecimals: null, wad: null };
  return scalePerpRawPxToWad(dec.raw, szDecimals);
}

export function decodeL1ReadSpotPx(returnData, szDecimals) {
  const dec = decodeStrictUint64Word(returnData, "ZERO_PRICE");
  if (!dec.ok) return { ok: false, error: dec.error, raw: dec.raw, scaleDecimals: null, wad: null };
  return scaleSpotRawPxToWad(dec.raw, szDecimals);
}

/**
 * Check HyperCore L1 block freshness, monotonicity, and lag against an expected head block.
 * Pure exact BigInt (zero Number truncation above 2^53).
 */
export function checkL1BlockLagAndFreshness({
  l1BlockNumber,
  expectedL1BlockNumber = null,
  maxL1BlockLag = null,
  prevL1BlockNumber = null,
  prevSeenAtMs = null,
  nowMs = null,
  maxStallMs = null,
} = {}) {
  if (typeof l1BlockNumber !== "bigint" || l1BlockNumber <= 0n || l1BlockNumber > MAX_UINT64) {
    return { ok: false, reason: "ZERO_OR_INVALID_L1_BLOCK", lagBlocks: null };
  }
  if (prevL1BlockNumber !== null && prevL1BlockNumber !== undefined) {
    if (typeof prevL1BlockNumber !== "bigint" || prevL1BlockNumber < 0n) {
      return { ok: false, reason: "INVALID_PREV_L1_BLOCK", lagBlocks: null };
    }
    if (l1BlockNumber < prevL1BlockNumber) {
      return { ok: false, reason: "L1_BLOCK_REGRESSED", lagBlocks: prevL1BlockNumber - l1BlockNumber };
    }
    if (l1BlockNumber === prevL1BlockNumber && prevSeenAtMs !== null && nowMs !== null && maxStallMs !== null) {
      const prevT = typeof prevSeenAtMs === "bigint" ? prevSeenAtMs : BigInt(prevSeenAtMs);
      const nowT = typeof nowMs === "bigint" ? nowMs : BigInt(nowMs);
      const maxS = typeof maxStallMs === "bigint" ? maxStallMs : BigInt(maxStallMs);
      if (nowT < prevT) {
        return { ok: false, reason: "L1_CLOCK_SKEW", lagBlocks: 0n };
      }
      if (maxS >= 0n && nowT - prevT > maxS) {
        return { ok: false, reason: "L1_BLOCK_STALLED", lagBlocks: 0n };
      }
    }
  }
  let lagBlocks = 0n;
  if (expectedL1BlockNumber !== null && expectedL1BlockNumber !== undefined) {
    if (typeof expectedL1BlockNumber !== "bigint" || expectedL1BlockNumber <= 0n) {
      return { ok: false, reason: "INVALID_EXPECTED_L1_BLOCK", lagBlocks: null };
    }
    if (expectedL1BlockNumber > l1BlockNumber) {
      lagBlocks = expectedL1BlockNumber - l1BlockNumber;
      const limit = maxL1BlockLag === null || maxL1BlockLag === undefined ? 5n : maxL1BlockLag;
      if (typeof limit !== "bigint" || limit < 0n) {
        return { ok: false, reason: "INVALID_MAX_L1_BLOCK_LAG", lagBlocks };
      }
      if (lagBlocks > limit) {
        return { ok: false, reason: "STALE_L1_BLOCK_LAG", lagBlocks };
      }
    }
  }
  return { ok: true, reason: null, lagBlocks };
}

export function decodeL1ReadL1BlockNumber(returnData, freshnessOpts = null) {
  const dec = decodeStrictUint64Word(returnData, "ZERO_L1_BLOCK");
  if (!dec.ok) {
    return { ok: false, error: dec.error, l1BlockNumber: null, lagBlocks: null };
  }
  if (freshnessOpts) {
    const chk = checkL1BlockLagAndFreshness({ ...freshnessOpts, l1BlockNumber: dec.raw });
    if (!chk.ok) {
      return { ok: false, error: chk.reason, l1BlockNumber: dec.raw, lagBlocks: chk.lagBlocks };
    }
    return { ok: true, error: null, l1BlockNumber: dec.raw, lagBlocks: chk.lagBlocks };
  }
  return { ok: true, error: null, l1BlockNumber: dec.raw, lagBlocks: 0n };
}

/**
 * Decode HyperCore L1Read `bbo(uint32 assetIdx)` -> `(uint64 bid, uint64 ask)`.
 * Fails closed on non-32-byte-aligned / truncated / overflowed words, zero bid/ask, or bid >= ask.
 */
export function decodeL1ReadBbo(returnData, { marketKind = "perp", szDecimals = 0 } = {}) {
  const fail = (error, extra = {}) => ({
    ok: false,
    error,
    marketKind,
    bidRaw: null,
    askRaw: null,
    bidWad: null,
    askWad: null,
    midWad: null,
    spreadWad: null,
    spreadBps: null,
    ...extra,
  });
  if (marketKind !== "perp" && marketKind !== "spot") {
    return fail("INVALID_MARKET_KIND");
  }
  const chk = validateAlignedAbiPayload(returnData, { exactWords: 2 });
  if (!chk.ok) return fail(chk.error);
  const bidRaw = abiWord(returnData, 0);
  const askRaw = abiWord(returnData, 1);
  if (bidRaw === null || askRaw === null) return fail("DECODE_FAILED");
  if (bidRaw >> 64n !== 0n || askRaw >> 64n !== 0n) return fail("UINT64_OVERFLOW");
  if (bidRaw === 0n) return fail("ZERO_BID", { bidRaw, askRaw });
  if (askRaw === 0n) return fail("ZERO_ASK", { bidRaw, askRaw });
  if (bidRaw >= askRaw) return fail("INVERTED_OR_LOCKED_BBO", { bidRaw, askRaw });

  const normBid = marketKind === "perp" ? scalePerpRawPxToWad(bidRaw, szDecimals) : scaleSpotRawPxToWad(bidRaw, szDecimals);
  const normAsk = marketKind === "perp" ? scalePerpRawPxToWad(askRaw, szDecimals) : scaleSpotRawPxToWad(askRaw, szDecimals);
  if (!normBid.ok) return fail(normBid.error, { bidRaw, askRaw });
  if (!normAsk.ok) return fail(normAsk.error, { bidRaw, askRaw });
  if (normBid.wad >= normAsk.wad) return fail("INVERTED_OR_LOCKED_BBO", { bidRaw, askRaw });

  const midWad = (normBid.wad + normAsk.wad) / 2n;
  const spreadWad = normAsk.wad - normBid.wad;
  const spreadBps = (spreadWad * BPS) / midWad;
  return {
    ok: true,
    error: null,
    marketKind,
    bidRaw,
    askRaw,
    bidWad: normBid.wad,
    askWad: normAsk.wad,
    midWad,
    spreadWad,
    spreadBps,
  };
}

function decodeStrictAbiString(returnData, byteOffset, totalBytes) {
  if (byteOffset < 0 || byteOffset % 32 !== 0 || byteOffset + 32 > totalBytes) {
    return { ok: false, error: "INVALID_STRING_OFFSET", value: null };
  }
  const lenBig = abiWord(returnData, byteOffset / 32);
  if (lenBig === null || lenBig === 0n || lenBig > 64n) {
    return { ok: false, error: lenBig === 0n ? "EMPTY_STRING" : "INVALID_STRING_LENGTH", value: null };
  }
  const len = Number(lenBig);
  const paddedBytes = Math.ceil(len / 32) * 32;
  if (byteOffset + 32 + paddedBytes > totalBytes) {
    return { ok: false, error: "TRUNCATED_STRING_DATA", value: null };
  }
  const hexStart = 2 + (byteOffset + 32) * 2;
  const dataHex = returnData.slice(hexStart, hexStart + len * 2);
  const padHex = returnData.slice(hexStart + len * 2, hexStart + paddedBytes * 2);
  if (!/^0*$/.test(padHex)) {
    return { ok: false, error: "NON_ZERO_STRING_PADDING", value: null };
  }
  const value = Buffer.from(dataHex, "hex").toString("utf8");
  if (!PRINTABLE_SYMBOL_RE.test(value)) {
    return { ok: false, error: "INVALID_SYMBOL_STRING", value: null };
  }
  return { ok: true, error: null, value, endByte: byteOffset + 32 + paddedBytes };
}

/**
 * Decode HyperCore L1Read `perpAssetInfo(uint32)` (`0x080a`):
 * `struct PerpAssetInfo { string coin; uint32 marginTableId; uint8 szDecimals; uint8 maxLeverage; bool onlyIsolated; }`
 */
export function decodeL1ReadPerpAssetInfo(returnData) {
  const fail = (error) => ({
    ok: false,
    error,
    coin: null,
    marginTableId: null,
    szDecimals: null,
    maxLeverage: null,
    onlyIsolated: null,
  });
  const chk = validateAlignedAbiPayload(returnData, { minWords: 7 });
  if (!chk.ok) return fail(chk.error);
  const outerOffset = abiWord(returnData, 0);
  if (outerOffset !== 32n) return fail("INVALID_TUPLE_OFFSET");

  // Tuple body starts at word 1 (byte 32): [coinRelOffset, marginTableId, szDecimals, maxLeverage, onlyIsolated]
  const coinRelOffset = abiWord(returnData, 1);
  const marginTableId = abiWord(returnData, 2);
  const szDecimalsBig = abiWord(returnData, 3);
  const maxLeverageBig = abiWord(returnData, 4);
  const onlyIsolatedBig = abiWord(returnData, 5);

  if (coinRelOffset === null || coinRelOffset < 160n || coinRelOffset > BigInt(chk.byteLen - 32) || coinRelOffset % 32n !== 0n) {
    return fail("INVALID_STRING_OFFSET");
  }
  if (marginTableId === null || marginTableId >> 32n !== 0n) return fail("UINT32_OVERFLOW");
  if (szDecimalsBig === null || szDecimalsBig > MAX_UINT8 || szDecimalsBig > 6n) return fail("INVALID_SZ_DECIMALS");
  if (maxLeverageBig === null || maxLeverageBig === 0n || maxLeverageBig > 200n) return fail("INVALID_MAX_LEVERAGE");
  if (onlyIsolatedBig !== 0n && onlyIsolatedBig !== 1n) return fail("INVALID_BOOL");

  const coinDec = decodeStrictAbiString(returnData, 32 + Number(coinRelOffset), chk.byteLen);
  if (!coinDec.ok) return fail(coinDec.error);
  if (coinDec.endByte !== chk.byteLen) return fail("TRAILING_BYTES_IN_RESPONSE");

  return {
    ok: true,
    error: null,
    coin: coinDec.value,
    marginTableId,
    szDecimals: Number(szDecimalsBig),
    maxLeverage: Number(maxLeverageBig),
    onlyIsolated: onlyIsolatedBig === 1n,
  };
}

/**
 * Decode HyperCore L1Read `spotInfo(uint32)` (`0x080b`):
 * `struct SpotInfo { string name; uint64[2] tokens; }`
 */
export function decodeL1ReadSpotInfo(returnData) {
  const fail = (error) => ({
    ok: false,
    error,
    name: null,
    tokens: null,
    baseToken: null,
    quoteToken: null,
  });
  const chk = validateAlignedAbiPayload(returnData, { minWords: 5 });
  if (!chk.ok) return fail(chk.error);
  const outerOffset = abiWord(returnData, 0);
  if (outerOffset !== 32n) return fail("INVALID_TUPLE_OFFSET");

  // Tuple body starts at word 1 (byte 32): [nameRelOffset, tokens[0], tokens[1]]
  const nameRelOffset = abiWord(returnData, 1);
  const baseToken = abiWord(returnData, 2);
  const quoteToken = abiWord(returnData, 3);

  if (nameRelOffset === null || nameRelOffset < 96n || nameRelOffset > BigInt(chk.byteLen - 32) || nameRelOffset % 32n !== 0n) {
    return fail("INVALID_STRING_OFFSET");
  }
  if (baseToken === null || quoteToken === null || baseToken >> 64n !== 0n || quoteToken >> 64n !== 0n) {
    return fail("UINT64_OVERFLOW");
  }
  if (baseToken === quoteToken) return fail("IDENTICAL_SPOT_TOKENS");

  const nameDec = decodeStrictAbiString(returnData, 32 + Number(nameRelOffset), chk.byteLen);
  if (!nameDec.ok) return fail(nameDec.error);
  if (nameDec.endByte !== chk.byteLen) return fail("TRAILING_BYTES_IN_RESPONSE");

  return {
    ok: true,
    error: null,
    name: nameDec.value,
    tokens: [baseToken, quoteToken],
    baseToken,
    quoteToken,
  };
}

/**
 * Decode and cross-validate a full L1Read precompile response bundle fail-closed.
 * Any malformed, truncated, non-32-byte-aligned, inverted BBO, or stale L1 block fails closed (`ok: false`).
 */
export function decodeL1ReadBundle({
  l1BlockNumberHex,
  markPxHex = null,
  oraclePxHex = null,
  spotPxHex = null,
  bboHex = null,
  perpAssetInfoHex = null,
  spotInfoHex = null,
  marketKind = "perp",
  szDecimals = null,
  expectedL1BlockNumber = null,
  prevL1BlockNumber = null,
  maxL1BlockLag = 5n,
  prevSeenAtMs = null,
  nowMs = null,
  maxStallMs = null,
} = {}) {
  const errors = [];
  const l1Block = decodeL1ReadL1BlockNumber(l1BlockNumberHex, {
    expectedL1BlockNumber,
    prevL1BlockNumber,
    maxL1BlockLag,
    prevSeenAtMs,
    nowMs,
    maxStallMs,
  });
  if (!l1Block.ok) errors.push(`l1BlockNumber:${l1Block.error}`);

  let perpAssetInfo = null;
  if (perpAssetInfoHex !== null) {
    perpAssetInfo = decodeL1ReadPerpAssetInfo(perpAssetInfoHex);
    if (!perpAssetInfo.ok) errors.push(`perpAssetInfo:${perpAssetInfo.error}`);
  }

  let spotInfo = null;
  if (spotInfoHex !== null) {
    spotInfo = decodeL1ReadSpotInfo(spotInfoHex);
    if (!spotInfo.ok) errors.push(`spotInfo:${spotInfo.error}`);
  }

  const effectiveSzDecimals =
    szDecimals !== null && szDecimals !== undefined
      ? szDecimals
      : perpAssetInfo?.ok
        ? perpAssetInfo.szDecimals
        : null;

  if (perpAssetInfo?.ok && szDecimals !== null && szDecimals !== undefined && szDecimals !== perpAssetInfo.szDecimals) {
    errors.push("szDecimals:MISMATCH_WITH_PERP_ASSET_INFO");
  }

  let markPx = null;
  if (markPxHex !== null) {
    markPx = decodeL1ReadMarkPx(markPxHex, effectiveSzDecimals);
    if (!markPx.ok) errors.push(`markPx:${markPx.error}`);
  }

  let oraclePx = null;
  if (oraclePxHex !== null) {
    oraclePx = decodeL1ReadOraclePx(oraclePxHex, effectiveSzDecimals);
    if (!oraclePx.ok) errors.push(`oraclePx:${oraclePx.error}`);
  }

  let spotPx = null;
  if (spotPxHex !== null) {
    spotPx = decodeL1ReadSpotPx(spotPxHex, effectiveSzDecimals);
    if (!spotPx.ok) errors.push(`spotPx:${spotPx.error}`);
  }

  let bbo = null;
  if (bboHex !== null) {
    bbo = decodeL1ReadBbo(bboHex, { marketKind, szDecimals: effectiveSzDecimals });
    if (!bbo.ok) errors.push(`bbo:${bbo.error}`);
  }

  const ok = errors.length === 0;
  return {
    ok,
    errors,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    l1BlockNumber: l1Block.ok ? l1Block.l1BlockNumber : null,
    l1BlockLag: l1Block.lagBlocks,
    szDecimals: effectiveSzDecimals,
    perpAssetInfo,
    spotInfo,
    markPxWad: ok && markPx?.ok ? markPx.wad : null,
    oraclePxWad: ok && oraclePx?.ok ? oraclePx.wad : null,
    spotPxWad: ok && spotPx?.ok ? spotPx.wad : null,
    bbo: ok && bbo?.ok ? bbo : null,
  };
}

// -----------------------------------------------------------------------------
// 2. Multi-DEX HyperEVM Split-Route <-> HyperCore L1 Basis Optimizer (Exact BigInt)
// -----------------------------------------------------------------------------

export const DEFAULT_CORE_PERP_TAKER_FEE_PPM = 450n; // exact 0.045% = 4.5 bps
export const DEFAULT_CORE_SPOT_TAKER_FEE_PPM = 700n; // exact 0.070% = 7.0 bps

export const BASIS_DIRECTIONS = Object.freeze({
  BUY_HYPEREVM_SELL_HYPERCORE: "BUY_HYPEREVM_SELL_HYPERCORE",
  BUY_HYPERCORE_SELL_HYPEREVM: "BUY_HYPERCORE_SELL_HYPEREVM",
});

// Uniswap V3 TickMath exact sqrtPriceX96 bounds
export const MIN_SQRT_RATIO = 4_295_128_739n;
export const MAX_SQRT_RATIO = 1_461_446_703_485_210_103_287_273_052_203_988_822_378_723_970_342n;

const mulDivUp = (a, b, d) => {
  const p = a * b;
  return p === 0n ? 0n : (p - 1n) / d + 1n;
};

// Exact Uniswap V3 SqrtPriceMath in pure BigInt
function nextSqrtFromAmount0RoundingUp(sqrtP, liquidity, amount, add) {
  if (amount === 0n) return sqrtP;
  const num1 = liquidity << 96n;
  const product = amount * sqrtP;
  if (add) return mulDivUp(num1, sqrtP, num1 + product);
  if (num1 <= product) return null;
  return mulDivUp(num1, sqrtP, num1 - product);
}

function nextSqrtFromAmount1RoundingDown(sqrtP, liquidity, amount, add) {
  if (add) return sqrtP + ((amount << 96n) / liquidity);
  const q = mulDivUp(amount, Q96, liquidity);
  if (sqrtP <= q) return null;
  return sqrtP - q;
}

function amount0Delta(sqrtA, sqrtB, liquidity, roundUp) {
  let a = sqrtA;
  let b = sqrtB;
  if (a > b) [a, b] = [b, a];
  if (a <= 0n) return null;
  const n1 = liquidity << 96n;
  const n2 = b - a;
  return roundUp ? ceilDiv(mulDivUp(n1, n2, b), a) : (n1 * n2) / b / a;
}

function amount1Delta(sqrtA, sqrtB, liquidity, roundUp) {
  let a = sqrtA;
  let b = sqrtB;
  if (a > b) [a, b] = [b, a];
  return roundUp ? mulDivUp(liquidity, b - a, Q96) : (liquidity * (b - a)) / Q96;
}

function resolvePoolFeePpm(pool) {
  if (pool.feePpm !== undefined && pool.feePpm !== null) {
    if (!isNonNegBig(pool.feePpm) || pool.feePpm >= PPM) return null;
    return pool.feePpm;
  }
  if (pool.feeBps !== undefined && pool.feeBps !== null) {
    if (!isNonNegBig(pool.feeBps) || pool.feeBps >= BPS) return null;
    return pool.feeBps * 100n;
  }
  if (pool.feeBp !== undefined && pool.feeBp !== null) {
    if (!isNonNegBig(pool.feeBp) || pool.feeBp >= BPS) return null;
    return pool.feeBp * 100n;
  }
  return null;
}

/** Exact Uniswap V2 / HyperSwap V2 / Laminar V2 constant-product exact-input quote. */
export function quoteHyperEvmV2ExactIn({ reserveIn, reserveOut, feePpm }, amountIn) {
  if (!isPosBig(reserveIn) || !isPosBig(reserveOut) || !isNonNegBig(feePpm) || feePpm >= PPM) return null;
  if (amountIn === 0n) return 0n;
  if (!isPosBig(amountIn)) return null;
  const inAfterFee = amountIn * (PPM - feePpm);
  return (reserveOut * inAfterFee) / (reserveIn * PPM + inAfterFee);
}

/** Exact Uniswap V2 constant-product exact-output quote (minimum input yielding >= amountOut). */
export function quoteHyperEvmV2ExactOut({ reserveIn, reserveOut, feePpm }, amountOut) {
  if (!isPosBig(reserveIn) || !isPosBig(reserveOut) || !isNonNegBig(feePpm) || feePpm >= PPM) return null;
  if (amountOut === 0n) return 0n;
  if (!isPosBig(amountOut) || amountOut >= reserveOut) return null;
  return ceilDiv(reserveIn * amountOut * PPM, (reserveOut - amountOut) * (PPM - feePpm));
}

function validateV3Ranges(sqrtPriceX96, zeroForOne, ranges) {
  if (!isPosBig(sqrtPriceX96) || sqrtPriceX96 < MIN_SQRT_RATIO || sqrtPriceX96 > MAX_SQRT_RATIO) return false;
  if (!Array.isArray(ranges) || ranges.length === 0) return false;
  let cur = sqrtPriceX96;
  let hasLiq = false;
  for (const r of ranges) {
    if (!r || !isNonNegBig(r.liquidity) || !isPosBig(r.sqrtTargetX96)) return false;
    if (r.sqrtTargetX96 < MIN_SQRT_RATIO || r.sqrtTargetX96 > MAX_SQRT_RATIO) return false;
    if (zeroForOne ? r.sqrtTargetX96 >= cur : r.sqrtTargetX96 <= cur) return false;
    if (r.liquidity > 0n) hasLiq = true;
    cur = r.sqrtTargetX96;
  }
  return hasLiq;
}

/**
 * Exact-BigInt multi-tick Uniswap V3 / Algebra (HyperSwap V3, PRJX, KittenSwap, Laminar V3)
 * exact-input swap across initialized tick ranges. Returns null when ranges cannot absorb `amountIn`.
 */
export function quoteHyperEvmV3ExactIn({ sqrtPriceX96, feePpm, zeroForOne, ranges }, amountIn) {
  if (!isNonNegBig(feePpm) || feePpm >= PPM || typeof zeroForOne !== "boolean") return null;
  if (!validateV3Ranges(sqrtPriceX96, zeroForOne, ranges)) return null;
  if (amountIn === 0n) return 0n;
  if (!isPosBig(amountIn)) return null;

  let sqrt = sqrtPriceX96;
  let remaining = amountIn;
  let out = 0n;

  for (const { liquidity, sqrtTargetX96: target } of ranges) {
    if (remaining === 0n) break;
    if (liquidity === 0n) {
      sqrt = target;
      continue;
    }
    const lessFee = (remaining * (PPM - feePpm)) / PPM;
    if (lessFee === 0n) {
      remaining = 0n;
      break;
    }
    const toTarget = zeroForOne
      ? amount0Delta(target, sqrt, liquidity, true)
      : amount1Delta(sqrt, target, liquidity, true);
    if (toTarget === null) return null;

    let next;
    let stepIn;
    if (lessFee >= toTarget) {
      next = target;
      stepIn = toTarget;
    } else {
      next = zeroForOne
        ? nextSqrtFromAmount0RoundingUp(sqrt, liquidity, lessFee, true)
        : nextSqrtFromAmount1RoundingDown(sqrt, liquidity, lessFee, true);
      if (next === null || next < MIN_SQRT_RATIO || next > MAX_SQRT_RATIO) return null;
      stepIn = zeroForOne
        ? amount0Delta(next, sqrt, liquidity, true)
        : amount1Delta(sqrt, next, liquidity, true);
    }
    const stepOut = zeroForOne
      ? amount1Delta(next, sqrt, liquidity, false)
      : amount0Delta(sqrt, next, liquidity, false);
    if (stepIn === null || stepOut === null) return null;

    const feeAmount = next !== target ? remaining - stepIn : mulDivUp(stepIn, feePpm, PPM - feePpm);
    out += stepOut;
    sqrt = next;
    if (next !== target || stepIn + feeAmount >= remaining) {
      remaining = 0n;
      break;
    }
    remaining -= stepIn + feeAmount;
  }

  return remaining === 0n ? out : null;
}

/** Exact-BigInt multi-tick V3 exact-output swap (minimum input yielding >= amountOut); null if depth insufficient. */
export function quoteHyperEvmV3ExactOut({ sqrtPriceX96, feePpm, zeroForOne, ranges }, amountOut) {
  if (!isNonNegBig(feePpm) || feePpm >= PPM || typeof zeroForOne !== "boolean") return null;
  if (!validateV3Ranges(sqrtPriceX96, zeroForOne, ranges)) return null;
  if (amountOut === 0n) return 0n;
  if (!isPosBig(amountOut)) return null;

  let sqrt = sqrtPriceX96;
  let remainingOut = amountOut;
  let totalIn = 0n;

  for (const { liquidity, sqrtTargetX96: target } of ranges) {
    if (remainingOut === 0n) break;
    if (liquidity === 0n) {
      sqrt = target;
      continue;
    }
    const availOut = zeroForOne
      ? amount1Delta(target, sqrt, liquidity, false)
      : amount0Delta(sqrt, target, liquidity, false);
    if (availOut === null) return null;

    let next;
    let stepOut;
    if (remainingOut >= availOut) {
      next = target;
      stepOut = availOut;
    } else {
      next = zeroForOne
        ? nextSqrtFromAmount1RoundingDown(sqrt, liquidity, remainingOut, false)
        : nextSqrtFromAmount0RoundingUp(sqrt, liquidity, remainingOut, false);
      if (next === null || next < MIN_SQRT_RATIO || next > MAX_SQRT_RATIO) return null;
      stepOut = remainingOut;
    }
    const stepInNet = zeroForOne
      ? amount0Delta(next, sqrt, liquidity, true)
      : amount1Delta(sqrt, next, liquidity, true);
    if (stepInNet === null) return null;
    const feeAmount = mulDivUp(stepInNet, feePpm, PPM - feePpm);
    totalIn += stepInNet + feeAmount;
    sqrt = next;
    remainingOut -= stepOut;
  }

  return remainingOut === 0n ? totalIn : null;
}

function normalizeDirectionalPool(pool) {
  if (!pool || typeof pool !== "object") return { ok: false, error: "INVALID_POOL_OBJECT" };
  const id = typeof pool.id === "string" && pool.id.trim() ? pool.id.trim() : null;
  if (!id) return { ok: false, error: "INVALID_POOL_ID" };
  const dex = typeof pool.dex === "string" && pool.dex.trim() ? pool.dex.trim() : "HyperEVM";
  const kind = pool.kind === "algebra" ? "v3" : pool.kind;
  const feePpm = resolvePoolFeePpm(pool);
  if (feePpm === null) return { ok: false, error: "INVALID_POOL_FEE" };

  if (kind === "v2") {
    if (!isPosBig(pool.reserveIn) || !isPosBig(pool.reserveOut)) {
      return { ok: false, error: "INVALID_V2_RESERVES" };
    }
    return {
      ok: true,
      pool: { id, dex, kind: "v2", reserveIn: pool.reserveIn, reserveOut: pool.reserveOut, feePpm },
    };
  }
  if (kind === "v3") {
    if (typeof pool.zeroForOne !== "boolean" || !validateV3Ranges(pool.sqrtPriceX96, pool.zeroForOne, pool.ranges)) {
      return { ok: false, error: "INVALID_V3_POOL" };
    }
    return {
      ok: true,
      pool: { id, dex, kind: "v3", sqrtPriceX96: pool.sqrtPriceX96, zeroForOne: pool.zeroForOne, ranges: pool.ranges, feePpm },
    };
  }
  return { ok: false, error: "UNSUPPORTED_POOL_KIND" };
}

export function quoteHyperEvmPoolExactIn(pool, amountIn) {
  if (amountIn === 0n) return 0n;
  if (!isPosBig(amountIn)) return null;
  if (pool.kind === "v2") return quoteHyperEvmV2ExactIn(pool, amountIn);
  if (pool.kind === "v3" || pool.kind === "algebra") return quoteHyperEvmV3ExactIn(pool, amountIn);
  return null;
}

function memoizeQuote(pool) {
  const cache = new Map();
  return (x) => {
    const k = x.toString();
    let v = cache.get(k);
    if (v === undefined && !cache.has(k)) {
      v = quoteHyperEvmPoolExactIn(pool, x);
      cache.set(k, v);
    }
    return v;
  };
}

function waterFillSplit(venues, amountIn, { chunks = 48, workLimit = 100_000, refineBits = 32 } = {}) {
  const n = venues.length;
  const alloc = new Array(n).fill(0n);
  const out = new Array(n).fill(0n);
  let budget = workLimit;
  let step = amountIn / BigInt(chunks);
  if (step === 0n) step = 1n;
  let remaining = amountIn;
  let chunk = step;

  while (remaining > 0n) {
    if (budget <= 0) return null;
    const c = remaining < chunk ? remaining : chunk;
    let pick = -1;
    let pickOut = 0n;
    let pickGain = 0n;
    for (let i = 0; i < n; i++) {
      budget -= 1;
      const next = venues[i].quote(alloc[i] + c);
      if (next === null) continue;
      const gain = next - out[i];
      if (pick < 0 || gain > pickGain) {
        pick = i;
        pickOut = next;
        pickGain = gain;
      }
    }
    if (pick < 0) {
      if (c === 1n) return null;
      chunk = c / 2n;
      continue;
    }
    alloc[pick] += c;
    out[pick] = pickOut;
    remaining -= c;
  }

  // Pairwise transfer refinement with halving step sizes
  const minStepShift = amountIn >> BigInt(refineBits);
  const minStep = minStepShift > 0n ? minStepShift : 1n;
  for (let s = step; s >= minStep && budget > 0; s /= 2n) {
    let improved = true;
    while (improved && budget > 0) {
      improved = false;
      for (let i = 0; i < n && budget > 0; i++) {
        if (alloc[i] < s) continue;
        budget -= 1;
        const fromOut = venues[i].quote(alloc[i] - s);
        if (fromOut === null) continue;
        for (let j = 0; j < n && budget > 0; j++) {
          if (j === i) continue;
          budget -= 1;
          const toOut = venues[j].quote(alloc[j] + s);
          if (toOut === null || fromOut + toOut <= out[i] + out[j]) continue;
          alloc[i] -= s;
          alloc[j] += s;
          out[i] = fromOut;
          out[j] = toOut;
          improved = true;
          break;
        }
      }
    }
  }

  // Reject any split where an active leg produced zero output
  for (let i = 0; i < n; i++) {
    if (alloc[i] > 0n && out[i] <= 0n) return null;
  }

  const total = out.reduce((acc, v) => acc + v, 0n);
  return { alloc, out, total, exhausted: budget <= 0 };
}

/**
 * Exact-BigInt multi-DEX HyperEVM split-route swap optimizer across V2 + multi-tick V3/Algebra pools.
 * Mathematically guarantees `amountOut >= bestSinglePoolOut` (and `sum(leg.amountIn) === amountIn`).
 */
export function splitRouteHyperEvmSwap({
  amountIn,
  pools,
  chunks = 48,
  workLimit = 100_000,
  refineBits = 32,
} = {}) {
  const fail = (error) => ({
    ok: false,
    error,
    amountIn: isPosBig(amountIn) ? amountIn : null,
    amountOut: 0n,
    bestSinglePoolOut: 0n,
    bestSinglePoolId: null,
    splitGainRaw: 0n,
    splitGainBps: 0n,
    legs: [],
    usedSplit: false,
  });

  if (!isPosBig(amountIn)) return fail("INVALID_AMOUNT_IN");
  if (!Array.isArray(pools) || pools.length === 0) return fail("NO_POOLS");
  if (!Number.isSafeInteger(chunks) || chunks < 1 || !Number.isSafeInteger(workLimit) || workLimit < 1) {
    return fail("INVALID_SOLVER_PARAMS");
  }

  const seenIds = new Set();
  const normalized = [];
  for (const raw of pools) {
    const norm = normalizeDirectionalPool(raw);
    if (!norm.ok) return fail(norm.error);
    if (seenIds.has(norm.pool.id)) return fail("DUPLICATE_POOL_ID");
    seenIds.add(norm.pool.id);
    normalized.push(norm.pool);
  }

  const venues = normalized.map((pool) => ({ pool, quote: memoizeQuote(pool) }));

  // Evaluate every single pool all-in first (guarantees splitOut >= bestSinglePoolOut)
  let bestSingle = null;
  let bestSingleIdx = -1;
  for (let i = 0; i < venues.length; i++) {
    const out = venues[i].quote(amountIn);
    if (out !== null && out > 0n && (bestSingle === null || out > bestSingle.amountOut)) {
      bestSingle = { poolId: venues[i].pool.id, dex: venues[i].pool.dex, amountOut: out };
      bestSingleIdx = i;
    }
  }

  let chosenAlloc = null;
  let chosenOut = null;
  let chosenTotal = 0n;
  let usedSplit = false;

  if (bestSingle !== null) {
    chosenAlloc = new Array(venues.length).fill(0n);
    chosenOut = new Array(venues.length).fill(0n);
    chosenAlloc[bestSingleIdx] = amountIn;
    chosenOut[bestSingleIdx] = bestSingle.amountOut;
    chosenTotal = bestSingle.amountOut;
  }

  if (venues.length > 1) {
    const wf = waterFillSplit(venues, amountIn, { chunks, workLimit, refineBits });
    if (wf && wf.total > 0n && wf.total > chosenTotal) {
      chosenAlloc = wf.alloc;
      chosenOut = wf.out;
      chosenTotal = wf.total;
      usedSplit = wf.alloc.filter((a) => a > 0n).length > 1;
    }
  }

  if (!chosenAlloc || chosenTotal <= 0n) {
    return fail("NO_FEASIBLE_ROUTE");
  }

  const legs = [];
  for (let i = 0; i < venues.length; i++) {
    if (chosenAlloc[i] === 0n) continue;
    legs.push({
      poolId: venues[i].pool.id,
      dex: venues[i].pool.dex,
      kind: venues[i].pool.kind,
      feePpm: venues[i].pool.feePpm,
      amountIn: chosenAlloc[i],
      amountOut: chosenOut[i],
    });
  }

  const bestSinglePoolOut = bestSingle ? bestSingle.amountOut : 0n;
  const splitGainRaw = chosenTotal - bestSinglePoolOut;
  const splitGainBps = bestSinglePoolOut > 0n ? (splitGainRaw * BPS) / bestSinglePoolOut : 0n;

  return {
    ok: true,
    error: null,
    amountIn,
    amountOut: chosenTotal,
    bestSinglePoolOut,
    bestSinglePoolId: bestSingle ? bestSingle.poolId : null,
    splitGainRaw,
    splitGainBps,
    legs,
    usedSplit,
  };
}

// --- HyperCore L1 Orderbook Depth Ladder Simulator (Exact BigInt, Conservative Rounding) ---

function normalizeOrderbookLevels(levels, side) {
  if (!Array.isArray(levels) || levels.length === 0) return { ok: false, error: `EMPTY_${side}_LADDER`, levels: null };
  const out = [];
  let prevPx = null;
  for (const lvl of levels) {
    if (!lvl || !isPosBig(lvl.priceWad) || !isPosBig(lvl.sizeBaseRaw)) {
      return { ok: false, error: `INVALID_${side}_LEVEL`, levels: null };
    }
    if (prevPx !== null) {
      if (side === "BID" && lvl.priceWad > prevPx) return { ok: false, error: "NON_MONOTONIC_BID_LADDER", levels: null };
      if (side === "ASK" && lvl.priceWad < prevPx) return { ok: false, error: "NON_MONOTONIC_ASK_LADDER", levels: null };
    }
    prevPx = lvl.priceWad;
    out.push({ priceWad: lvl.priceWad, sizeBaseRaw: lvl.sizeBaseRaw });
  }
  return { ok: true, error: null, levels: out };
}

/**
 * Simulate selling `baseAmountRaw` into HyperCore L1 bid ladder (walking highest bid downward).
 * Proceeds are floored per level and HyperCore taker fee is ceiled (strictly conservative).
 */
export function simulateHyperCoreSellLadder({
  bids,
  baseAmountRaw,
  baseDecimals,
  quoteDecimals,
  takerFeePpm = DEFAULT_CORE_PERP_TAKER_FEE_PPM,
}) {
  if (!isPosBig(baseAmountRaw)) return { ok: false, error: "INVALID_BASE_AMOUNT" };
  if (!Number.isSafeInteger(baseDecimals) || baseDecimals < 0 || baseDecimals > 36) return { ok: false, error: "INVALID_BASE_DECIMALS" };
  if (!Number.isSafeInteger(quoteDecimals) || quoteDecimals < 0 || quoteDecimals > 36) return { ok: false, error: "INVALID_QUOTE_DECIMALS" };
  if (!isNonNegBig(takerFeePpm) || takerFeePpm >= PPM) return { ok: false, error: "INVALID_CORE_TAKER_FEE" };

  const norm = normalizeOrderbookLevels(bids, "BID");
  if (!norm.ok) return { ok: false, error: norm.error };

  const baseScale = 10n ** BigInt(baseDecimals);
  const quoteScale = 10n ** BigInt(quoteDecimals);
  let remaining = baseAmountRaw;
  let grossQuote = 0n;
  let levelsConsumed = 0;

  for (const lvl of norm.levels) {
    if (remaining === 0n) break;
    const fill = remaining < lvl.sizeBaseRaw ? remaining : lvl.sizeBaseRaw;
    grossQuote += (fill * lvl.priceWad * quoteScale) / (WAD * baseScale);
    remaining -= fill;
    levelsConsumed += 1;
  }

  if (remaining > 0n) {
    return { ok: false, error: "INSUFFICIENT_CORE_BID_DEPTH", unfilledBaseRaw: remaining };
  }
  const takerFeeQuote = ceilDiv(grossQuote * takerFeePpm, PPM);
  const netQuoteProceeds = grossQuote - takerFeeQuote;
  const avgExecPriceWad = (grossQuote * WAD * baseScale) / (baseAmountRaw * quoteScale);
  return {
    ok: true,
    error: null,
    filledBaseRaw: baseAmountRaw,
    grossQuoteProceeds: grossQuote,
    takerFeeQuote,
    netQuoteProceeds,
    avgExecPriceWad,
    levelsConsumed,
  };
}

/**
 * Simulate buying `baseAmountRaw` from HyperCore L1 ask ladder (walking lowest ask upward).
 * Cost is ceiled per level and HyperCore taker fee is ceiled (strictly conservative).
 */
export function simulateHyperCoreBuyLadder({
  asks,
  baseAmountRaw,
  baseDecimals,
  quoteDecimals,
  takerFeePpm = DEFAULT_CORE_PERP_TAKER_FEE_PPM,
}) {
  if (!isPosBig(baseAmountRaw)) return { ok: false, error: "INVALID_BASE_AMOUNT" };
  if (!Number.isSafeInteger(baseDecimals) || baseDecimals < 0 || baseDecimals > 36) return { ok: false, error: "INVALID_BASE_DECIMALS" };
  if (!Number.isSafeInteger(quoteDecimals) || quoteDecimals < 0 || quoteDecimals > 36) return { ok: false, error: "INVALID_QUOTE_DECIMALS" };
  if (!isNonNegBig(takerFeePpm) || takerFeePpm >= PPM) return { ok: false, error: "INVALID_CORE_TAKER_FEE" };

  const norm = normalizeOrderbookLevels(asks, "ASK");
  if (!norm.ok) return { ok: false, error: norm.error };

  const baseScale = 10n ** BigInt(baseDecimals);
  const quoteScale = 10n ** BigInt(quoteDecimals);
  let remaining = baseAmountRaw;
  let grossQuote = 0n;
  let levelsConsumed = 0;

  for (const lvl of norm.levels) {
    if (remaining === 0n) break;
    const fill = remaining < lvl.sizeBaseRaw ? remaining : lvl.sizeBaseRaw;
    grossQuote += ceilDiv(fill * lvl.priceWad * quoteScale, WAD * baseScale);
    remaining -= fill;
    levelsConsumed += 1;
  }

  if (remaining > 0n) {
    return { ok: false, error: "INSUFFICIENT_CORE_ASK_DEPTH", unfilledBaseRaw: remaining };
  }
  const takerFeeQuote = ceilDiv(grossQuote * takerFeePpm, PPM);
  const totalQuoteCost = grossQuote + takerFeeQuote;
  const avgExecPriceWad = ceilDiv(grossQuote * WAD * baseScale, baseAmountRaw * quoteScale);
  return {
    ok: true,
    error: null,
    filledBaseRaw: baseAmountRaw,
    grossQuoteCost: grossQuote,
    takerFeeQuote,
    totalQuoteCost,
    avgExecPriceWad,
    levelsConsumed,
  };
}

// --- CoreWriter Latency, Staleness & 1-Block Adverse Selection Guard ---

/**
 * Evaluates CoreWriter L1 staleness, block lag, settlement latency bounds, and
 * 1-block adverse selection buffer (in exact BigInt bps).
 */
export function evaluateCoreWriterLatencyGuard({
  l1BlockNumber = null,
  expectedL1BlockNumber = null,
  prevL1BlockNumber = null,
  maxL1BlockLag = 5n,
  quoteTsMs = null,
  nowMs = null,
  maxQuoteAgeMs = 5_000,
  coreWriterDelayMs = 1_000, // 1 HyperEVM small block minimum
  sigma1dBp = DEFAULT_SIGMA_1D_BP,
  zScale100 = DEFAULT_BUFFER_Z_SCALE100,
  extraJumpCushionBp = 0n,
  adverseSelectionBufferBpsOverride = null,
} = {}) {
  const reasons = [];

  // 1. L1 block lag & monotonicity guard
  let l1LagBlocks = 0n;
  if (l1BlockNumber !== null && l1BlockNumber !== undefined) {
    const blk = checkL1BlockLagAndFreshness({
      l1BlockNumber,
      expectedL1BlockNumber,
      prevL1BlockNumber,
      maxL1BlockLag,
    });
    if (!blk.ok) reasons.push(`COREWRITER_${blk.reason}`);
    if (blk.lagBlocks !== null) l1LagBlocks = blk.lagBlocks;
  }

  // 2. Telemetry age guard (strict clock domain, reject future/stale)
  if (quoteTsMs !== null && nowMs !== null) {
    const qTs = typeof quoteTsMs === "bigint" ? quoteTsMs : BigInt(quoteTsMs);
    const nTs = typeof nowMs === "bigint" ? nowMs : BigInt(nowMs);
    const maxAge = typeof maxQuoteAgeMs === "bigint" ? maxQuoteAgeMs : BigInt(maxQuoteAgeMs);
    if (qTs < 0n || nTs < 0n || maxAge < 0n) reasons.push("COREWRITER_INVALID_TIMESTAMP");
    else if (qTs > nTs) reasons.push("COREWRITER_FUTURE_TELEMETRY");
    else if (nTs - qTs > maxAge) reasons.push("COREWRITER_STALE_TELEMETRY");
  }

  // 3. CoreWriter async settlement delay bounds (refuse <= 0ms or > 10s)
  if (!Number.isSafeInteger(coreWriterDelayMs) || coreWriterDelayMs <= 0 || coreWriterDelayMs > MAX_COREWRITER_DELAY_MS) {
    reasons.push("COREWRITER_DELAY_OUT_OF_BOUNDS");
  }

  // 4. 1-block adverse selection buffer (exact BigInt bps via integer sqrt volatility scaling)
  let adverseSelectionBufferBps = 0n;
  if (adverseSelectionBufferBpsOverride !== null && adverseSelectionBufferBpsOverride !== undefined) {
    if (!isNonNegBig(adverseSelectionBufferBpsOverride) || adverseSelectionBufferBpsOverride >= BPS) {
      reasons.push("COREWRITER_INVALID_ADVERSE_BUFFER");
    } else {
      adverseSelectionBufferBps = adverseSelectionBufferBpsOverride;
    }
  } else if (Number.isSafeInteger(coreWriterDelayMs) && coreWriterDelayMs > 0 && coreWriterDelayMs <= MAX_COREWRITER_DELAY_MS) {
    const buf = computeAdverseMoveBuffer({
      totalDelayMs: coreWriterDelayMs,
      sigma1dBp,
      zScale100,
      residualNotionalUsdMicro: 0n,
      extraJumpCushionBp,
    });
    adverseSelectionBufferBps = buf.adverseMoveBufferBp;
  }

  return {
    ok: reasons.length === 0,
    reasons,
    l1LagBlocks,
    coreWriterDelayMs,
    adverseSelectionBufferBps,
  };
}

function orientPoolsForDirection(pools, direction) {
  const isBuyEvm = direction === BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE;
  const seenIds = new Set();
  const oriented = [];
  for (const p of pools) {
    if (!p || typeof p !== "object") return { ok: false, error: "INVALID_POOL_OBJECT", pools: [] };
    const id = typeof p.id === "string" && p.id.trim() ? p.id.trim() : null;
    if (!id) return { ok: false, error: "INVALID_POOL_ID", pools: [] };
    if (seenIds.has(id)) return { ok: false, error: "DUPLICATE_POOL_ID", pools: [] };
    seenIds.add(id);

    const feePpm = resolvePoolFeePpm(p);
    if (feePpm === null) return { ok: false, error: "INVALID_POOL_FEE", pools: [] };
    const dex = typeof p.dex === "string" && p.dex.trim() ? p.dex.trim() : "HyperEVM";
    const kind = p.kind === "algebra" ? "v3" : p.kind;

    if (kind === "v2") {
      const baseRes = p.baseReserve;
      const quoteRes = p.quoteReserve;
      if (!isPosBig(baseRes) || !isPosBig(quoteRes)) {
        return { ok: false, error: "INVALID_V2_RESERVES", pools: [] };
      }
      oriented.push({
        id,
        dex,
        kind: "v2",
        feePpm,
        reserveIn: isBuyEvm ? quoteRes : baseRes,
        reserveOut: isBuyEvm ? baseRes : quoteRes,
      });
    } else if (kind === "v3") {
      const baseIsToken0 = p.baseIsToken0 !== undefined ? p.baseIsToken0 : true;
      if (typeof baseIsToken0 !== "boolean") return { ok: false, error: "INVALID_V3_POOL", pools: [] };
      // If base is token0: buying base on EVM (quote->base) is token1->token0 (zeroForOne=false, price goes up).
      // Selling base on EVM (base->quote) is token0->token1 (zeroForOne=true, price goes down).
      const zeroForOne = isBuyEvm ? !baseIsToken0 : baseIsToken0;
      let ranges = null;
      if (zeroForOne) {
        if (Array.isArray(p.rangesDown)) ranges = p.rangesDown;
        else if (Array.isArray(p.ranges) && p.zeroForOne === true) ranges = p.ranges;
        else if (isPosBig(p.liquidity) && isPosBig(p.sqrtLowerX96)) ranges = [{ liquidity: p.liquidity, sqrtTargetX96: p.sqrtLowerX96 }];
      } else {
        if (Array.isArray(p.rangesUp)) ranges = p.rangesUp;
        else if (Array.isArray(p.ranges) && p.zeroForOne === false) ranges = p.ranges;
        else if (isPosBig(p.liquidity) && isPosBig(p.sqrtUpperX96)) ranges = [{ liquidity: p.liquidity, sqrtTargetX96: p.sqrtUpperX96 }];
      }
      if (!ranges) continue; // pool has no liquidity initialized in this swap direction
      if (!validateV3Ranges(p.sqrtPriceX96, zeroForOne, ranges)) {
        return { ok: false, error: "INVALID_V3_POOL", pools: [] };
      }
      oriented.push({
        id,
        dex,
        kind: "v3",
        feePpm,
        sqrtPriceX96: p.sqrtPriceX96,
        zeroForOne,
        ranges,
      });
    } else {
      return { ok: false, error: "UNSUPPORTED_POOL_KIND", pools: [] };
    }
  }
  if (oriented.length === 0) return { ok: false, error: "NO_DIRECTIONAL_POOL_LIQUIDITY", pools: [] };
  return { ok: true, error: null, pools: oriented };
}

function buildLogGrid(minVal, maxVal, stepsPerOctave = 2) {
  const pts = [];
  if (minVal > maxVal) return pts;
  let cur = minVal;
  while (cur < maxVal) {
    pts.push(cur);
    if (stepsPerOctave === 2) {
      const mid = cur + cur / 2n;
      if (mid > cur && mid < maxVal) pts.push(mid);
    }
    const next = cur * 2n;
    if (next <= cur) break;
    cur = next;
  }
  pts.push(maxVal);
  return pts;
}

function resolveCoreTakerFeePpm({ marketKind = "perp", coreTakerFeePpm = null, coreTakerFeeBps = null }) {
  if (coreTakerFeePpm !== null && coreTakerFeePpm !== undefined) {
    return isNonNegBig(coreTakerFeePpm) && coreTakerFeePpm < PPM ? coreTakerFeePpm : null;
  }
  if (coreTakerFeeBps !== null && coreTakerFeeBps !== undefined) {
    return isNonNegBig(coreTakerFeeBps) && coreTakerFeeBps < BPS ? coreTakerFeeBps * 100n : null;
  }
  if (marketKind === "perp") return DEFAULT_CORE_PERP_TAKER_FEE_PPM;
  if (marketKind === "spot") return DEFAULT_CORE_SPOT_TAKER_FEE_PPM;
  return null;
}

function quoteToWeiFloor(quoteAmount, nativePriceInQuoteWad, quoteScale) {
  if (quoteAmount >= 0n) {
    return (quoteAmount * WAD * WAD) / (nativePriceInQuoteWad * quoteScale);
  }
  return -ceilDiv(-quoteAmount * WAD * WAD, nativePriceInQuoteWad * quoteScale);
}

function weiToQuoteCeil(weiAmount, nativePriceInQuoteWad, quoteScale) {
  if (weiAmount === 0n) return 0n;
  return ceilDiv(weiAmount * nativePriceInQuoteWad * quoteScale, WAD * WAD);
}

function evaluateSingleDirectionBasis({
  direction,
  marketKind,
  baseDecimals,
  quoteDecimals,
  bbo,
  bids,
  asks,
  pools,
  coreTakerFeePpm,
  baseSwapGasUnits,
  extraLegGasUnits,
  gasPriceWei,
  nativePriceInQuoteWad,
  rebalanceBufferBps,
  rebalanceFixedQuote,
  coreWriterGuard,
  lotSizeRaw,
  maxTradeBaseRaw,
  maxTradeQuoteRaw,
  minNetProfitWei,
  searchChunks,
  finalChunks,
}) {
  const isBuyEvm = direction === BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE;
  const orientedRes = orientPoolsForDirection(pools, direction);
  if (!orientedRes.ok) {
    return { ok: false, error: orientedRes.error, direction };
  }
  const dirPools = orientedRes.pools;
  const baseScale = 10n ** BigInt(baseDecimals);
  const quoteScale = 10n ** BigInt(quoteDecimals);

  const ladder = isBuyEvm ? bids : asks;
  const normLadder = normalizeOrderbookLevels(ladder, isBuyEvm ? "BID" : "ASK");
  if (!normLadder.ok) return { ok: false, error: normLadder.error, direction };
  const levels = normLadder.levels;

  // Cross-check ladder top-of-book against BBO
  if (isBuyEvm && levels[0].priceWad > bbo.bidWad) {
    return { ok: false, error: "BID_LADDER_ABOVE_BBO_BID", direction };
  }
  if (!isBuyEvm && levels[0].priceWad < bbo.askWad) {
    return { ok: false, error: "ASK_LADDER_BELOW_BBO_ASK", direction };
  }

  const totalBookBase = levels.reduce((s, l) => s + l.sizeBaseRaw, 0n);
  const effectiveMaxBase = maxTradeBaseRaw !== null ? minBig(totalBookBase, maxTradeBaseRaw) : totalBookBase;
  if (effectiveMaxBase <= 0n) return { ok: false, error: "ZERO_BOOK_DEPTH", direction };

  // Evaluate a specific input size (quoteIn for BUY_HYPEREVM, baseIn for BUY_HYPERCORE)
  const evalAtSize = (sizeIn, chunks, refineBits) => {
    const effectiveSizeIn = !isBuyEvm && lotSizeRaw > 1n ? (sizeIn / lotSizeRaw) * lotSizeRaw : sizeIn;
    if (effectiveSizeIn <= 0n) return null;
    if (!isBuyEvm && effectiveSizeIn > effectiveMaxBase) return null;

    const split = splitRouteHyperEvmSwap({ amountIn: effectiveSizeIn, pools: dirPools, chunks, refineBits });
    if (!split.ok) return null;

    // Evaluate both the optimal split route and the best single-pool route after per-leg gas
    const candidates = [{ route: split, isBestSingleFallback: false }];
    if (split.usedSplit && split.bestSinglePoolId !== null && split.bestSinglePoolOut > 0n) {
      const singlePool = dirPools.find((p) => p.id === split.bestSinglePoolId);
      if (singlePool) {
        candidates.push({
          route: {
            ok: true,
            amountIn: effectiveSizeIn,
            amountOut: split.bestSinglePoolOut,
            bestSinglePoolOut: split.bestSinglePoolOut,
            bestSinglePoolId: split.bestSinglePoolId,
            splitGainRaw: 0n,
            splitGainBps: 0n,
            legs: [{
              poolId: singlePool.id,
              dex: singlePool.dex,
              kind: singlePool.kind,
              feePpm: singlePool.feePpm,
              amountIn: effectiveSizeIn,
              amountOut: split.bestSinglePoolOut,
            }],
            usedSplit: false,
          },
          isBestSingleFallback: true,
        });
      }
    }

    let bestEval = null;
    for (const { route } of candidates) {
      const activeLegs = route.legs.length;
      const gasUnits = baseSwapGasUnits + BigInt(Math.max(0, activeLegs - 1)) * extraLegGasUnits;
      const gasCostWei = gasUnits * gasPriceWei;
      const gasCostQuote = weiToQuoteCeil(gasCostWei, nativePriceInQuoteWad, quoteScale);

      if (isBuyEvm) {
        const quoteIn = effectiveSizeIn;
        const rawBaseOut = route.amountOut;
        const cappedBase = rawBaseOut > effectiveMaxBase ? effectiveMaxBase : rawBaseOut;
        const tradableBase = lotSizeRaw > 1n ? (cappedBase / lotSizeRaw) * lotSizeRaw : cappedBase;
        if (tradableBase <= 0n) continue;

        const coreSell = simulateHyperCoreSellLadder({
          bids: levels,
          baseAmountRaw: tradableBase,
          baseDecimals,
          quoteDecimals,
          takerFeePpm: coreTakerFeePpm,
        });
        if (!coreSell.ok) continue;

        const grossProfitBeforeCoreFeeQuote = coreSell.grossQuoteProceeds - quoteIn;
        const profitAfterFeesQuote = coreSell.netQuoteProceeds - quoteIn;
        const grossSpreadBps = grossProfitBeforeCoreFeeQuote > 0n
          ? (grossProfitBeforeCoreFeeQuote * BPS) / quoteIn
          : -ceilDiv(-grossProfitBeforeCoreFeeQuote * BPS, quoteIn);
        const netSpreadAfterFeesBps = profitAfterFeesQuote > 0n
          ? (profitAfterFeesQuote * BPS) / quoteIn
          : -ceilDiv(-profitAfterFeesQuote * BPS, quoteIn);

        const rebalanceBufferQuote = ceilDiv(quoteIn * rebalanceBufferBps, BPS) + rebalanceFixedQuote;
        const adverseBufferQuote = ceilDiv(quoteIn * coreWriterGuard.adverseSelectionBufferBps, BPS);
        const profitBeforeAdverseQuote = profitAfterFeesQuote - gasCostQuote - rebalanceBufferQuote;
        const netProfitQuote = profitBeforeAdverseQuote - adverseBufferQuote;
        const netProfitWei = quoteToWeiFloor(netProfitQuote, nativePriceInQuoteWad, quoteScale);

        const cand = {
          direction,
          sizeIn: quoteIn,
          baseSizeRaw: tradableBase,
          quoteNotionalRaw: quoteIn,
          splitOut: route.amountOut,
          bestSinglePoolOut: split.bestSinglePoolOut,
          unconstrainedSplitOut: split.amountOut,
          splitGainRaw: route.amountOut - split.bestSinglePoolOut,
          splitGainBps: split.bestSinglePoolOut > 0n ? ((route.amountOut - split.bestSinglePoolOut) * BPS) / split.bestSinglePoolOut : 0n,
          usedSplit: route.usedSplit,
          legs: route.legs,
          coreExec: coreSell,
          gasUnits,
          gasCostWei,
          gasCostQuote,
          rebalanceBufferQuote,
          adverseSelectionBufferBps: coreWriterGuard.adverseSelectionBufferBps,
          adverseSelectionBufferQuote: adverseBufferQuote,
          grossSpreadBps,
          netSpreadAfterFeesBps,
          profitBeforeAdverseQuote,
          netProfitQuote,
          netProfitWei,
        };
        if (bestEval === null || cand.netProfitQuote > bestEval.netProfitQuote) {
          bestEval = cand;
        }
      } else {
        const baseIn = effectiveSizeIn;
        const coreBuy = simulateHyperCoreBuyLadder({
          asks: levels,
          baseAmountRaw: baseIn,
          baseDecimals,
          quoteDecimals,
          takerFeePpm: coreTakerFeePpm,
        });
        if (!coreBuy.ok) continue;

        const evmQuoteOut = route.amountOut;
        const quoteNotional = coreBuy.totalQuoteCost;
        const grossProfitBeforeCoreFeeQuote = evmQuoteOut - coreBuy.grossQuoteCost;
        const profitAfterFeesQuote = evmQuoteOut - coreBuy.totalQuoteCost;
        const grossSpreadBps = grossProfitBeforeCoreFeeQuote > 0n
          ? (grossProfitBeforeCoreFeeQuote * BPS) / coreBuy.grossQuoteCost
          : -ceilDiv(-grossProfitBeforeCoreFeeQuote * BPS, coreBuy.grossQuoteCost);
        const netSpreadAfterFeesBps = profitAfterFeesQuote > 0n
          ? (profitAfterFeesQuote * BPS) / quoteNotional
          : -ceilDiv(-profitAfterFeesQuote * BPS, quoteNotional);

        const rebalanceBufferQuote = ceilDiv(quoteNotional * rebalanceBufferBps, BPS) + rebalanceFixedQuote;
        const adverseBufferQuote = ceilDiv(quoteNotional * coreWriterGuard.adverseSelectionBufferBps, BPS);
        const profitBeforeAdverseQuote = profitAfterFeesQuote - gasCostQuote - rebalanceBufferQuote;
        const netProfitQuote = profitBeforeAdverseQuote - adverseBufferQuote;
        const netProfitWei = quoteToWeiFloor(netProfitQuote, nativePriceInQuoteWad, quoteScale);

        const cand = {
          direction,
          sizeIn: baseIn,
          baseSizeRaw: baseIn,
          quoteNotionalRaw: quoteNotional,
          splitOut: route.amountOut,
          bestSinglePoolOut: split.bestSinglePoolOut,
          unconstrainedSplitOut: split.amountOut,
          splitGainRaw: route.amountOut - split.bestSinglePoolOut,
          splitGainBps: split.bestSinglePoolOut > 0n ? ((route.amountOut - split.bestSinglePoolOut) * BPS) / split.bestSinglePoolOut : 0n,
          usedSplit: route.usedSplit,
          legs: route.legs,
          coreExec: coreBuy,
          gasUnits,
          gasCostWei,
          gasCostQuote,
          rebalanceBufferQuote,
          adverseSelectionBufferBps: coreWriterGuard.adverseSelectionBufferBps,
          adverseSelectionBufferQuote: adverseBufferQuote,
          grossSpreadBps,
          netSpreadAfterFeesBps,
          profitBeforeAdverseQuote,
          netProfitQuote,
          netProfitWei,
        };
        if (bestEval === null || cand.netProfitQuote > bestEval.netProfitQuote) {
          bestEval = cand;
        }
      }
    }
    return bestEval;
  };

  // Build search domain [minSize, maxSize] + exact ladder breakpoints
  let minSize;
  let maxSize;
  const breakpoints = [];

  if (isBuyEvm) {
    const fullSell = simulateHyperCoreSellLadder({
      bids: levels,
      baseAmountRaw: effectiveMaxBase,
      baseDecimals,
      quoteDecimals,
      takerFeePpm: coreTakerFeePpm,
    });
    const bookCapQuote = fullSell.ok ? fullSell.netQuoteProceeds : 0n;
    maxSize = maxTradeQuoteRaw !== null && bookCapQuote > 0n
      ? minBig(bookCapQuote, maxTradeQuoteRaw)
      : (maxTradeQuoteRaw ?? bookCapQuote);
    if (maxSize <= 0n) return { ok: false, error: "ZERO_SEARCH_BOUND", direction };
    minSize = maxBig(1n, quoteScale / 1_000n);
    if (minSize > maxSize) minSize = 1n;

    // Tighten upper bound to exact quoteIn that buys effectiveMaxBase on HyperEVM (avoids overspending into capped book)
    const capProbe = splitRouteHyperEvmSwap({ amountIn: maxSize, pools: dirPools, chunks: Math.min(12, searchChunks), refineBits: 6 });
    if (capProbe.ok && capProbe.amountOut > effectiveMaxBase) {
      let loQ = minSize;
      let hiQ = maxSize;
      for (let b = 0; b < 24 && hiQ - loQ > 1n; b++) {
        const midQ = (loQ + hiQ) / 2n;
        const p = splitRouteHyperEvmSwap({ amountIn: midQ, pools: dirPools, chunks: Math.min(12, searchChunks), refineBits: 6 });
        if (p.ok && p.amountOut >= effectiveMaxBase) hiQ = midQ;
        else loQ = midQ;
      }
      breakpoints.push(loQ, hiQ);
      maxSize = hiQ;
    }

    // Exact quote-equivalent cumulative bid ladder breakpoints
    let cumBase = 0n;
    let cumQuote = 0n;
    for (let i = 0; i < levels.length && i < 24; i++) {
      const addBase = minBig(levels[i].sizeBaseRaw, effectiveMaxBase - cumBase);
      if (addBase <= 0n) break;
      cumBase += addBase;
      cumQuote += (addBase * levels[i].priceWad * quoteScale) / (WAD * baseScale);
      if (cumQuote >= minSize && cumQuote <= maxSize) breakpoints.push(cumQuote);
    }
  } else {
    maxSize = effectiveMaxBase;
    if (maxTradeQuoteRaw !== null) {
      // Conservative upper bound on base buyable with maxTradeQuoteRaw at top ask
      const capByQuote = (maxTradeQuoteRaw * WAD * baseScale) / (levels[0].priceWad * quoteScale);
      if (capByQuote > 0n) maxSize = minBig(maxSize, capByQuote);
    }
    if (maxSize <= 0n) return { ok: false, error: "ZERO_SEARCH_BOUND", direction };
    minSize = maxBig(lotSizeRaw, baseScale / 10_000n);
    if (minSize > maxSize) minSize = lotSizeRaw > 0n && lotSizeRaw <= maxSize ? lotSizeRaw : 1n;

    let cumBase = 0n;
    for (let i = 0; i < levels.length && i < 24; i++) {
      cumBase += levels[i].sizeBaseRaw;
      const capped = minBig(cumBase, maxSize);
      if (capped >= minSize) breakpoints.push(capped);
      if (cumBase >= maxSize) break;
    }
  }

  const rawGrid = [...buildLogGrid(minSize, maxSize, 2), ...breakpoints];
  const uniqueGrid = [...new Set(rawGrid.filter((x) => x >= minSize && x <= maxSize).map((x) => x.toString()))]
    .map((s) => BigInt(s))
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

  let bestIdx = -1;
  let bestCand = null;
  let bestBeforeAdverse = null;
  const gridResults = new Array(uniqueGrid.length).fill(null);

  for (let i = 0; i < uniqueGrid.length; i++) {
    const res = evalAtSize(uniqueGrid[i], searchChunks, 8);
    gridResults[i] = res;
    if (!res) continue;
    if (bestBeforeAdverse === null || res.profitBeforeAdverseQuote > bestBeforeAdverse.profitBeforeAdverseQuote) {
      bestBeforeAdverse = res;
    }
    if (bestCand === null || res.netProfitQuote > bestCand.netProfitQuote) {
      bestCand = res;
      bestIdx = i;
    }
  }

  // Exact-BigInt ternary refinement around winning bracket [lo, hi]
  if (bestIdx >= 0) {
    let lo = bestIdx > 0 ? uniqueGrid[bestIdx - 1] : minSize;
    let hi = bestIdx + 1 < uniqueGrid.length ? uniqueGrid[bestIdx + 1] : maxSize;
    for (let iter = 0; iter < 18 && hi - lo > 3n; iter++) {
      const third = (hi - lo) / 3n;
      const m1 = lo + third;
      const m2 = hi - third;
      const r1 = evalAtSize(m1, searchChunks, 10);
      const r2 = evalAtSize(m2, searchChunks, 10);
      const p1 = r1 ? r1.netProfitQuote : -(1n << 200n);
      const p2 = r2 ? r2.netProfitQuote : -(1n << 200n);
      if (r1 && (bestCand === null || r1.netProfitQuote > bestCand.netProfitQuote)) bestCand = r1;
      if (r2 && (bestCand === null || r2.netProfitQuote > bestCand.netProfitQuote)) bestCand = r2;
      if (r1 && (bestBeforeAdverse === null || r1.profitBeforeAdverseQuote > bestBeforeAdverse.profitBeforeAdverseQuote)) {
        bestBeforeAdverse = r1;
      }
      if (r2 && (bestBeforeAdverse === null || r2.profitBeforeAdverseQuote > bestBeforeAdverse.profitBeforeAdverseQuote)) {
        bestBeforeAdverse = r2;
      }
      if (p1 < p2) lo = m1;
      else hi = m2;
    }
  }

  // Re-evaluate winning size at high split-router precision
  if (bestCand !== null) {
    const refined = evalAtSize(bestCand.sizeIn, finalChunks, 32);
    if (refined && refined.netProfitQuote >= bestCand.netProfitQuote) {
      bestCand = refined;
    }
  }

  if (bestCand === null) {
    return { ok: false, error: "NO_FEASIBLE_TRADE_SIZE", direction };
  }

  // Check thin-spread adverse selection rejection explicitly
  const thinSpreadRejected =
    (coreWriterGuard.adverseSelectionBufferBps > 0n &&
      bestCand.grossSpreadBps > 0n &&
      bestCand.grossSpreadBps < coreWriterGuard.adverseSelectionBufferBps) ||
    (bestCand.netProfitQuote <= 0n && bestBeforeAdverse !== null && bestBeforeAdverse.profitBeforeAdverseQuote > 0n);

  if (bestCand.netProfitQuote <= 0n || bestCand.netProfitWei < minNetProfitWei || bestCand.netProfitWei <= 0n) {
    const reason = thinSpreadRejected
      ? "THIN_SPREAD_BELOW_ADVERSE_SELECTION_BUFFER"
      : bestCand.netProfitQuote > 0n
        ? "NET_PROFIT_BELOW_MIN_WEI"
        : "NO_PROFITABLE_BASIS_OPPORTUNITY";
    return {
      ok: false,
      error: reason,
      direction,
      marketKind,
      coreTakerFeePpm,
      coreWriterGuard,
      bestCandidate: bestCand,
    };
  }

  if (coreWriterGuard.adverseSelectionBufferBps > 0n && bestCand.grossSpreadBps < coreWriterGuard.adverseSelectionBufferBps) {
    return {
      ok: false,
      error: "THIN_SPREAD_BELOW_ADVERSE_SELECTION_BUFFER",
      direction,
      marketKind,
      coreTakerFeePpm,
      coreWriterGuard,
      bestCandidate: bestCand,
    };
  }

  return {
    ok: true,
    error: null,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    direction,
    marketKind,
    coreTakerFeePpm,
    coreWriterGuard,
    ...bestCand,
  };
}

/**
 * Multi-DEX HyperEVM Split-Route <-> HyperCore L1 Basis Optimizer.
 *
 * Optimizes exact-BigInt trade size and cross-DEX split allocation across HyperSwap V2/V3,
 * KittenSwap, PRJX, and Laminar against HyperCore L1 BBO + depth ladder + exact taker fee
 * (`450 ppm` perps / `700 ppm` spot, configurable), gas cost, optional inventory rebalance buffer,
 * and CoreWriter latency/staleness 1-block adverse selection guard.
 */
export function optimizeHyperCoreBasisArb({
  direction = "AUTO", // "AUTO" | "BUY_HYPEREVM_SELL_HYPERCORE" | "BUY_HYPERCORE_SELL_HYPEREVM"
  marketKind = "perp", // "perp" (0.045% = 450 ppm) | "spot" (0.070% = 700 ppm)
  baseDecimals = 18,
  quoteDecimals = 6,
  bbo,
  bids = null,
  asks = null,
  pools = [],
  coreTakerFeePpm = null,
  coreTakerFeeBps = null,
  baseSwapGasUnits = 260_000n,
  extraLegGasUnits = 110_000n,
  gasPriceWei = 100_000_000n, // 0.1 gwei HyperEVM
  nativePriceInQuoteWad = 25n * WAD, // HYPE price in quote WAD (e.g. $25 USDC)
  rebalanceBufferBps = 0n,
  rebalanceFixedQuote = 0n,
  lotSizeRaw = 1n,
  maxTradeBaseRaw = null,
  maxTradeQuoteRaw = null,
  minNetProfitWei = 1n,
  coreWriter = {},
  searchChunks = 24,
  finalChunks = 48,
} = {}) {
  const fail = (error, extra = {}) => ({
    ok: false,
    error,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    ...extra,
  });

  if (!bbo || !isPosBig(bbo.bidWad) || !isPosBig(bbo.askWad)) {
    return fail("INVALID_BBO");
  }
  if (bbo.bidWad >= bbo.askWad) {
    return fail("INVERTED_OR_LOCKED_BBO");
  }
  if (!Number.isSafeInteger(baseDecimals) || baseDecimals < 0 || baseDecimals > 36) return fail("INVALID_BASE_DECIMALS");
  if (!Number.isSafeInteger(quoteDecimals) || quoteDecimals < 0 || quoteDecimals > 36) return fail("INVALID_QUOTE_DECIMALS");
  if (!isPosBig(baseSwapGasUnits) || !isNonNegBig(extraLegGasUnits) || !isPosBig(gasPriceWei)) return fail("INVALID_GAS_PARAMS");
  if (!isPosBig(nativePriceInQuoteWad)) return fail("INVALID_NATIVE_PRICE");
  if (!isNonNegBig(rebalanceBufferBps) || rebalanceBufferBps >= BPS || !isNonNegBig(rebalanceFixedQuote)) {
    return fail("INVALID_REBALANCE_BUFFER");
  }
  if (!isPosBig(lotSizeRaw)) return fail("INVALID_LOT_SIZE");
  if (!isPosBig(minNetProfitWei)) return fail("INVALID_MIN_NET_PROFIT_WEI");
  if (maxTradeBaseRaw !== null && !isPosBig(maxTradeBaseRaw)) return fail("INVALID_MAX_TRADE_BASE");
  if (maxTradeQuoteRaw !== null && !isPosBig(maxTradeQuoteRaw)) return fail("INVALID_MAX_TRADE_QUOTE");
  if (!Array.isArray(pools) || pools.length === 0) return fail("NO_POOLS");

  const resolvedCoreFeePpm = resolveCoreTakerFeePpm({ marketKind, coreTakerFeePpm, coreTakerFeeBps });
  if (resolvedCoreFeePpm === null) return fail("INVALID_CORE_TAKER_FEE");

  // CoreWriter latency, staleness, and 1-block adverse selection guard
  const coreWriterGuard = evaluateCoreWriterLatencyGuard(coreWriter);
  if (!coreWriterGuard.ok) {
    return fail(coreWriterGuard.reasons[0], { coreWriterGuard });
  }

  // Build default 1-level ladders from BBO + bboSizeBaseRaw if explicit ladders are omitted
  const effBids = bids ?? (isPosBig(bbo.bidSizeBaseRaw) ? [{ priceWad: bbo.bidWad, sizeBaseRaw: bbo.bidSizeBaseRaw }] : null);
  const effAsks = asks ?? (isPosBig(bbo.askSizeBaseRaw) ? [{ priceWad: bbo.askWad, sizeBaseRaw: bbo.askSizeBaseRaw }] : null);

  const directionsToRun =
    direction === "AUTO"
      ? [BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE, BASIS_DIRECTIONS.BUY_HYPERCORE_SELL_HYPEREVM]
      : direction === BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE || direction === BASIS_DIRECTIONS.BUY_HYPERCORE_SELL_HYPEREVM
        ? [direction]
        : null;
  if (!directionsToRun) return fail("INVALID_DIRECTION");

  const results = [];
  for (const dir of directionsToRun) {
    const ladderPresent = dir === BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE ? Boolean(effBids) : Boolean(effAsks);
    if (!ladderPresent) {
      results.push({ ok: false, error: dir === BASIS_DIRECTIONS.BUY_HYPEREVM_SELL_HYPERCORE ? "MISSING_BID_LADDER" : "MISSING_ASK_LADDER", direction: dir });
      continue;
    }
    const r = evaluateSingleDirectionBasis({
      direction: dir,
      marketKind,
      baseDecimals,
      quoteDecimals,
      bbo,
      bids: effBids,
      asks: effAsks,
      pools,
      coreTakerFeePpm: resolvedCoreFeePpm,
      baseSwapGasUnits,
      extraLegGasUnits,
      gasPriceWei,
      nativePriceInQuoteWad,
      rebalanceBufferBps,
      rebalanceFixedQuote,
      coreWriterGuard,
      lotSizeRaw,
      maxTradeBaseRaw,
      maxTradeQuoteRaw,
      minNetProfitWei,
      searchChunks,
      finalChunks,
    });
    results.push(r);
  }

  const winners = results.filter((r) => r.ok);
  if (winners.length > 0) {
    winners.sort((a, b) => (a.netProfitWei === b.netProfitWei ? 0 : a.netProfitWei > b.netProfitWei ? -1 : 1));
    return { ...winners[0], evaluatedDirections: results.length };
  }

  // Prefer surfacing explicit validation / thin-spread reasons over generic NO_PROFITABLE_BASIS_OPPORTUNITY
  const hardErr = results.find((r) => r.error === "DUPLICATE_POOL_ID" || r.error.startsWith("INVALID_") || r.error.includes("NON_MONOTONIC"));
  if (hardErr) return fail(hardErr.error, { direction: hardErr.direction, coreWriterGuard, evaluated: results });

  const thinSpread = results.find((r) => r.error === "THIN_SPREAD_BELOW_ADVERSE_SELECTION_BUFFER");
  if (thinSpread) {
    return fail("THIN_SPREAD_BELOW_ADVERSE_SELECTION_BUFFER", {
      direction: thinSpread.direction,
      coreWriterGuard,
      bestCandidate: thinSpread.bestCandidate ?? null,
      evaluated: results,
    });
  }

  return fail(results[0]?.error ?? "NO_PROFITABLE_BASIS_OPPORTUNITY", {
    direction: results[0]?.direction ?? direction,
    coreWriterGuard,
    bestCandidate: results[0]?.bestCandidate ?? null,
    evaluated: results,
  });
}

// -----------------------------------------------------------------------------
// 3. HyperEVM Dual-Block Auction Scheduler: 1s Small (2M Gas) vs 60s Big (30M Gas)
// -----------------------------------------------------------------------------

export const HYPEREVM_SMALL_BLOCK_GAS_LIMIT = 2_000_000n;
export const HYPEREVM_SMALL_BLOCK_SAFETY_CEILING = 1_800_000n;
export const HYPEREVM_SMALL_BLOCK_INTERVAL_MS = 1_000;

export const HYPEREVM_BIG_BLOCK_GAS_LIMIT = 30_000_000n;
export const HYPEREVM_BIG_BLOCK_SAFETY_CEILING = 28_000_000n;
export const HYPEREVM_BIG_BLOCK_INTERVAL_MS = 60_000;

export const BLOCK_LANES = Object.freeze({
  SMALL_BLOCK_FAST: "SMALL_BLOCK_FAST",
  BIG_BLOCK_CASCADE: "BIG_BLOCK_CASCADE",
  REJECTED: "REJECTED",
});

const URGENCY_RANK = Object.freeze({
  IMMEDIATE: 0,
  URGENT: 0,
  HIGH: 1,
  NORMAL: 2,
  LOW: 3,
});

const cmpBig = (a, b) => (a === b ? 0 : a < b ? -1 : 1);

/**
 * Exact cross-multiplied profit-density comparator (`netProfitWei / gasUnits` descending).
 * Zero floating-point division; tie-breaks by `netProfitWei` descending, then `id` ascending.
 */
export function compareProfitDensity(a, b) {
  const cross = cmpBig(b.netProfitWei * a.gasUnits, a.netProfitWei * b.gasUnits);
  if (cross !== 0) return cross;
  const prof = cmpBig(b.netProfitWei, a.netProfitWei);
  if (prof !== 0) return prof;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

/**
 * Computes exact EIP-1559 priority fee bid in pure BigInt wei.
 *
 * Hard invariants enforced fail-closed:
 *   1. `minNetProfitWei >= 1n`
 *   2. `priorityBidWei = maxPriorityFeePerGasWei * gasUnits`
 *   3. `totalTxCostWei = effectiveBaseFeePerGasWei * gasUnits + priorityBidWei <= maxTxCostWei`
 *   4. `netProfitWei - priorityBidWei >= minNetProfitWei >= 1n`
 */
export function computeEip1559PriorityBid({
  gasUnits,
  baseFeePerGasWei = 100_000_000n, // 0.1 gwei HyperEVM default
  netProfitWei,
  maxTxCostWei,
  minNetProfitWei = 1n,
  bidShareBps = 2_500n,
  minPriorityFeePerGasWei = 0n,
  maxPriorityFeePerGasWeiCap = null,
  baseFeeBufferBps = 0n,
} = {}) {
  const fail = (error) => ({
    ok: false,
    error,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    gasUnits: isPosBig(gasUnits) ? gasUnits : null,
    maxPriorityFeePerGasWei: null,
    maxFeePerGasWei: null,
    priorityBidWei: null,
    totalTxCostWei: null,
    netProfitAfterBidWei: null,
  });

  if (!isPosBig(gasUnits)) return fail("INVALID_GAS_UNITS");
  if (!isNonNegBig(baseFeePerGasWei)) return fail("INVALID_BASE_FEE");
  if (typeof netProfitWei !== "bigint") return fail("INVALID_NET_PROFIT");
  if (!isPosBig(maxTxCostWei)) return fail("INVALID_MAX_TX_COST");
  if (!isPosBig(minNetProfitWei)) return fail("MIN_NET_PROFIT_MUST_BE_AT_LEAST_1_WEI");
  if (!isNonNegBig(bidShareBps) || bidShareBps > BPS) return fail("INVALID_BID_SHARE_BPS");
  if (!isNonNegBig(minPriorityFeePerGasWei)) return fail("INVALID_MIN_PRIORITY_FEE");
  if (!isNonNegBig(baseFeeBufferBps) || baseFeeBufferBps > BPS) return fail("INVALID_BASE_FEE_BUFFER_BPS");
  if (maxPriorityFeePerGasWeiCap !== null && !isNonNegBig(maxPriorityFeePerGasWeiCap)) {
    return fail("INVALID_MAX_PRIORITY_CAP");
  }

  const effectiveBaseFeePerGasWei = ceilDiv(baseFeePerGasWei * (BPS + baseFeeBufferBps), BPS);
  const baseFeeCostWei = gasUnits * effectiveBaseFeePerGasWei;
  if (baseFeeCostWei > maxTxCostWei) return fail("BASE_FEE_EXCEEDS_MAX_TX_COST");
  if (netProfitWei < minNetProfitWei) return fail("NET_PROFIT_BELOW_MIN_NET_FLOOR");

  const profitHeadroomWei = netProfitWei - minNetProfitWei;
  const txCostHeadroomWei = maxTxCostWei - baseFeeCostWei;
  let maxAllowedPriorityWei = minBig(profitHeadroomWei, txCostHeadroomWei);
  if (maxPriorityFeePerGasWeiCap !== null) {
    maxAllowedPriorityWei = minBig(maxAllowedPriorityWei, gasUnits * maxPriorityFeePerGasWeiCap);
  }

  const targetPriorityWei = (profitHeadroomWei * bidShareBps) / BPS;
  const clampedPriorityWei = minBig(targetPriorityWei, maxAllowedPriorityWei);
  let maxPriorityFeePerGasWei = clampedPriorityWei / gasUnits;

  if (minPriorityFeePerGasWei > 0n && maxPriorityFeePerGasWei < minPriorityFeePerGasWei) {
    if (minPriorityFeePerGasWei * gasUnits <= maxAllowedPriorityWei) {
      maxPriorityFeePerGasWei = minPriorityFeePerGasWei;
    } else {
      return fail("MIN_PRIORITY_FEE_EXCEEDS_BUDGET");
    }
  }

  const priorityBidWei = maxPriorityFeePerGasWei * gasUnits;
  const maxFeePerGasWei = effectiveBaseFeePerGasWei + maxPriorityFeePerGasWei;
  const totalTxCostWei = baseFeeCostWei + priorityBidWei;
  const netProfitAfterBidWei = netProfitWei - priorityBidWei;

  // Fail-closed defense-in-depth invariant checks
  if (totalTxCostWei > maxTxCostWei) return fail("TX_COST_CAP_VIOLATED");
  if (netProfitAfterBidWei < minNetProfitWei || netProfitAfterBidWei < 1n) {
    return fail("MIN_NET_PROFIT_FLOOR_VIOLATED");
  }

  return {
    ok: true,
    error: null,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    gasUnits,
    baseFeePerGasWei,
    effectiveBaseFeePerGasWei,
    maxPriorityFeePerGasWei,
    maxFeePerGasWei,
    baseFeeCostWei,
    priorityBidWei,
    totalTxCostWei,
    maxTxCostWei,
    netProfitWei,
    netProfitAfterBidWei,
    minNetProfitWei,
    bidShareBps,
  };
}

/**
 * Classifies a single HyperEVM opportunity into `SMALL_BLOCK_FAST` (1s, <= 1.8M gas),
 * `BIG_BLOCK_CASCADE` (60s, <= 28M gas), or `REJECTED`.
 */
export function classifyDualBlockOpportunity(
  opp,
  {
    smallBlockSafetyCeiling = HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
    bigBlockSafetyCeiling = HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
    bigBlockIntervalMs = HYPEREVM_BIG_BLOCK_INTERVAL_MS,
  } = {},
) {
  if (!opp || typeof opp !== "object" || typeof opp.id !== "string" || !opp.id.trim()) {
    return { lane: BLOCK_LANES.REJECTED, reason: "INVALID_OPPORTUNITY_ID" };
  }
  if (!isPosBig(opp.gasUnits)) {
    return { lane: BLOCK_LANES.REJECTED, reason: "INVALID_GAS_UNITS" };
  }
  if (typeof opp.netProfitWei !== "bigint" || opp.netProfitWei <= 0n) {
    return { lane: BLOCK_LANES.REJECTED, reason: "NON_POSITIVE_NET_PROFIT" };
  }
  if (opp.gasUnits > bigBlockSafetyCeiling) {
    return { lane: BLOCK_LANES.REJECTED, reason: "EXCEEDS_BIG_BLOCK_SAFETY_CEILING" };
  }

  const urgency = String(opp.urgency ?? "NORMAL").toUpperCase();
  const isCascade = opp.isCascade === true || String(opp.kind ?? "").toUpperCase() === "CASCADE" || opp.forceBigBlock === true;

  if (opp.gasUnits > smallBlockSafetyCeiling) {
    if (
      opp.maxInclusionDelayMs !== undefined &&
      opp.maxInclusionDelayMs !== null &&
      Number.isSafeInteger(opp.maxInclusionDelayMs) &&
      opp.maxInclusionDelayMs < bigBlockIntervalMs
    ) {
      return { lane: BLOCK_LANES.REJECTED, reason: "URGENT_EXCEEDS_SMALL_BLOCK_GAS_CAP" };
    }
    return {
      lane: BLOCK_LANES.BIG_BLOCK_CASCADE,
      reason: "EXCEEDS_SMALL_BLOCK_1_8M_CEILING",
      urgency,
    };
  }

  if (isCascade) {
    return {
      lane: BLOCK_LANES.BIG_BLOCK_CASCADE,
      reason: "CASCADE_BATCH_ASSIGNED_TO_BIG_BLOCK",
      urgency,
    };
  }

  return {
    lane: BLOCK_LANES.SMALL_BLOCK_FAST,
    reason: "FITS_SMALL_BLOCK_1_8M_FAST_LANE",
    urgency,
  };
}

/**
 * Packs `BIG_BLOCK_CASCADE` candidates by exact cross-multiplied `netProfitWei / gasUnits`
 * within the `28_000_000n` safety ceiling (strictly under HyperEVM's `30_000_000n` big-block limit)
 * using exact branch-and-bound seeded by the density-greedy packing.
 */
export function packBigBlockCascade(
  candidates,
  {
    bigBlockGasLimit = HYPEREVM_BIG_BLOCK_GAS_LIMIT,
    bigBlockSafetyCeiling = HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
    cascadeOverheadGas = 0n,
    maxBatchCount = 64,
    baseFeePerGasWei = 100_000_000n,
    maxTxCostWei = 10n * WAD,
    minNetProfitWei = 1n,
    bigBlockBidShareBps = 1_000n,
    minPriorityFeePerGasWei = 0n,
    maxPriorityFeePerGasWeiCap = null,
    baseFeeBufferBps = 0n,
    nodeLimit = 100_000,
  } = {},
) {
  const empty = (error = null) => ({
    ok: error === null,
    error,
    lane: BLOCK_LANES.BIG_BLOCK_CASCADE,
    blockIntervalMs: HYPEREVM_BIG_BLOCK_INTERVAL_MS,
    blockGasLimit: bigBlockGasLimit,
    safetyGasCeiling: bigBlockSafetyCeiling,
    packed: [],
    excluded: [],
    count: 0,
    totalGasUnits: 0n,
    totalNetProfitWei: 0n,
    batchBid: null,
    exact: true,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  });

  if (!Array.isArray(candidates)) return empty("INVALID_CANDIDATES");
  if (!isPosBig(bigBlockGasLimit) || !isPosBig(bigBlockSafetyCeiling) || bigBlockSafetyCeiling > bigBlockGasLimit) {
    return empty("INVALID_BIG_BLOCK_GAS_LIMITS");
  }
  if (!isNonNegBig(cascadeOverheadGas) || cascadeOverheadGas >= bigBlockSafetyCeiling) {
    return empty("OVERHEAD_EXCEEDS_BIG_BLOCK_CEILING");
  }
  if (!Number.isSafeInteger(maxBatchCount) || maxBatchCount < 1 || !Number.isSafeInteger(nodeLimit) || nodeLimit < 1) {
    return empty("INVALID_PACK_CONFIG");
  }
  if (!isNonNegBig(baseFeePerGasWei) || !isPosBig(maxTxCostWei) || !isNonNegBig(minPriorityFeePerGasWei) || !isNonNegBig(baseFeeBufferBps) || baseFeeBufferBps > BPS) {
    return empty("INVALID_BID_PARAMS");
  }

  const effectiveBaseFeePerGasWei = ceilDiv(baseFeePerGasWei * (BPS + baseFeeBufferBps), BPS);
  const minGasPricePerGasWei = effectiveBaseFeePerGasWei + minPriorityFeePerGasWei;
  const gasCapByTxCost = minGasPricePerGasWei > 0n ? maxTxCostWei / minGasPricePerGasWei : bigBlockSafetyCeiling;
  const effectiveGasCeiling = minBig(bigBlockSafetyCeiling, gasCapByTxCost);
  if (effectiveGasCeiling <= cascadeOverheadGas) {
    return empty("BASE_FEE_EXCEEDS_MAX_TX_COST");
  }

  const room = effectiveGasCeiling - cascadeOverheadGas;
  const seen = new Set();
  const valid = [];
  const excluded = [];

  for (const c of candidates) {
    if (!c || typeof c.id !== "string" || !c.id.trim() || seen.has(c.id)) {
      excluded.push({ id: c?.id ?? "unknown", reason: "DUPLICATE_OR_INVALID_ID" });
      continue;
    }
    if (!isPosBig(c.gasUnits) || typeof c.netProfitWei !== "bigint" || c.netProfitWei <= 0n) {
      excluded.push({ id: c.id, reason: "INVALID_GAS_OR_PROFIT" });
      continue;
    }
    if (c.gasUnits > room) {
      excluded.push({ id: c.id, reason: c.gasUnits > bigBlockSafetyCeiling - cascadeOverheadGas ? "EXCEEDS_BIG_BLOCK_SAFETY_CEILING" : "EXCEEDS_MAX_TX_COST_GAS_CAP" });
      continue;
    }
    if (minPriorityFeePerGasWei > 0n && c.netProfitWei <= c.gasUnits * minPriorityFeePerGasWei) {
      excluded.push({ id: c.id, reason: "PROFIT_BELOW_MIN_PRIORITY_COST" });
      continue;
    }
    seen.add(c.id);
    valid.push(c);
  }

  if (valid.length === 0) {
    return { ...empty(null), excluded };
  }

  // Exact cross-multiplied density order: netProfitWei / gasUnits descending
  valid.sort(compareProfitDensity);

  // Seed best with exact density-greedy solution so even under nodeLimit we beat/equal greedy
  let bestProfit = 0n;
  let bestPick = [];
  {
    let left = room;
    for (let i = 0; i < valid.length && bestPick.length < maxBatchCount; i++) {
      if (valid[i].gasUnits <= left) {
        bestPick.push(i);
        bestProfit += valid[i].netProfitWei;
        left -= valid[i].gasUnits;
      }
    }
  }

  // Branch-and-bound with exact fractional-knapsack upper bound
  let nodes = 0;
  const upperBound = (idx, left, acc) => {
    let total = acc;
    let rem = left;
    for (let k = idx; k < valid.length; k++) {
      if (valid[k].gasUnits <= rem) {
        total += valid[k].netProfitWei;
        rem -= valid[k].gasUnits;
      } else {
        return total + ceilDiv(valid[k].netProfitWei * rem, valid[k].gasUnits);
      }
    }
    return total;
  };

  const curPick = [];
  const dfs = (i, left, count, acc) => {
    if (++nodes > nodeLimit) return;
    if (acc > bestProfit) {
      bestProfit = acc;
      bestPick = [...curPick];
    }
    if (i >= valid.length || count >= maxBatchCount || upperBound(i, left, acc) <= bestProfit) return;
    if (valid[i].gasUnits <= left) {
      curPick.push(i);
      dfs(i + 1, left - valid[i].gasUnits, count + 1, acc + valid[i].netProfitWei);
      curPick.pop();
    }
    dfs(i + 1, left, count, acc);
  };
  dfs(0, room, 0, 0n);

  const pickedSet = new Set(bestPick);
  const packed = bestPick.map((idx) => valid[idx]);
  for (let i = 0; i < valid.length; i++) {
    if (!pickedSet.has(i)) excluded.push({ id: valid[i].id, reason: "EXCLUDED_BY_BIG_BLOCK_PACKING" });
  }

  const totalGasUnits = cascadeOverheadGas + packed.reduce((s, x) => s + x.gasUnits, 0n);
  const totalNetProfitWei = packed.reduce((s, x) => s + x.netProfitWei, 0n);

  const batchBid = computeEip1559PriorityBid({
    gasUnits: totalGasUnits,
    baseFeePerGasWei,
    netProfitWei: totalNetProfitWei,
    maxTxCostWei,
    minNetProfitWei,
    bidShareBps: bigBlockBidShareBps,
    minPriorityFeePerGasWei,
    maxPriorityFeePerGasWeiCap,
    baseFeeBufferBps,
  });

  if (!batchBid.ok) {
    return {
      ...empty(batchBid.error),
      excluded: [...excluded, ...packed.map((p) => ({ id: p.id, reason: batchBid.error }))],
      batchBid,
      exact: nodes <= nodeLimit,
    };
  }

  return {
    ok: true,
    error: null,
    lane: BLOCK_LANES.BIG_BLOCK_CASCADE,
    blockIntervalMs: HYPEREVM_BIG_BLOCK_INTERVAL_MS,
    blockGasLimit: bigBlockGasLimit,
    safetyGasCeiling: bigBlockSafetyCeiling,
    packed,
    excluded,
    count: packed.length,
    totalGasUnits,
    totalNetProfitWei,
    batchBid,
    exact: nodes <= nodeLimit,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}

/**
 * Full HyperEVM Dual-Block Auction Scheduler:
 *   - Routes fast/urgent <= 1.8M gas opportunities into 1s `SMALL_BLOCK_FAST` (2M limit)
 *     with fast-inclusion EIP-1559 priority bids.
 *   - Routes > 1.8M gas & multi-borrower cascade batches into 60s `BIG_BLOCK_CASCADE` (30M limit)
 *     packed by exact cross-multiplied `netProfitWei / gasUnits` within the 28M safety ceiling.
 *   - Strictly honors `maxTxCostWei` and `netProfitWei - priorityBidWei >= minNetProfitWei >= 1n`.
 */
export function scheduleDualBlockAuction(
  opportunities = [],
  {
    smallBlockGasLimit = HYPEREVM_SMALL_BLOCK_GAS_LIMIT,
    smallBlockSafetyCeiling = HYPEREVM_SMALL_BLOCK_SAFETY_CEILING,
    bigBlockGasLimit = HYPEREVM_BIG_BLOCK_GAS_LIMIT,
    bigBlockSafetyCeiling = HYPEREVM_BIG_BLOCK_SAFETY_CEILING,
    baseFeePerGasWei = 100_000_000n,
    maxTxCostWei = 1n * WAD,
    bigBlockMaxTxCostWei = null,
    minNetProfitWei = 1n,
    smallBlockNormalBidShareBps = 2_500n,
    smallBlockUrgentBidShareBps = 4_000n,
    bigBlockBidShareBps = 1_000n,
    minPriorityFeePerGasWei = 0n,
    maxPriorityFeePerGasWeiCap = null,
    baseFeeBufferBps = 0n,
    cascadeOverheadGas = 0n,
    maxBigBlockBatchCount = 64,
  } = {},
) {
  if (!Array.isArray(opportunities)) {
    return {
      ok: false,
      error: "INVALID_OPPORTUNITIES_ARRAY",
      liveOrderCapable: LIVE_ORDER_CAPABLE,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    };
  }
  if (
    !isPosBig(smallBlockGasLimit) ||
    !isPosBig(smallBlockSafetyCeiling) ||
    smallBlockSafetyCeiling > smallBlockGasLimit ||
    !isPosBig(bigBlockGasLimit) ||
    !isPosBig(bigBlockSafetyCeiling) ||
    bigBlockSafetyCeiling > bigBlockGasLimit ||
    smallBlockSafetyCeiling >= bigBlockSafetyCeiling
  ) {
    return {
      ok: false,
      error: "INVALID_DUAL_BLOCK_GAS_LIMITS",
      liveOrderCapable: LIVE_ORDER_CAPABLE,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    };
  }
  if (!isPosBig(minNetProfitWei)) {
    return {
      ok: false,
      error: "MIN_NET_PROFIT_MUST_BE_AT_LEAST_1_WEI",
      liveOrderCapable: LIVE_ORDER_CAPABLE,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    };
  }

  const seenIds = new Set();
  const smallCandidates = [];
  const bigCandidates = [];
  const rejected = [];

  for (const opp of opportunities) {
    if (!opp || typeof opp !== "object" || typeof opp.id !== "string" || !opp.id.trim()) {
      rejected.push({ id: "unknown", lane: BLOCK_LANES.REJECTED, reason: "INVALID_OPPORTUNITY_ID" });
      continue;
    }
    if (seenIds.has(opp.id)) {
      rejected.push({ id: opp.id, lane: BLOCK_LANES.REJECTED, reason: "DUPLICATE_OPPORTUNITY_ID" });
      continue;
    }
    seenIds.add(opp.id);

    const cls = classifyDualBlockOpportunity(opp, {
      smallBlockSafetyCeiling,
      bigBlockSafetyCeiling,
      bigBlockIntervalMs: HYPEREVM_BIG_BLOCK_INTERVAL_MS,
    });
    if (cls.lane === BLOCK_LANES.REJECTED) {
      rejected.push({ id: opp.id, lane: BLOCK_LANES.REJECTED, reason: cls.reason, gasUnits: opp.gasUnits ?? null, netProfitWei: opp.netProfitWei ?? null });
    } else if (cls.lane === BLOCK_LANES.SMALL_BLOCK_FAST) {
      smallCandidates.push({ ...opp, urgency: cls.urgency, classificationReason: cls.reason });
    } else {
      bigCandidates.push({ ...opp, urgency: cls.urgency, classificationReason: cls.reason });
    }
  }

  // Rank small-block fast lane: urgency tier asc -> exact profit density desc -> netProfitWei desc -> id asc
  smallCandidates.sort((a, b) => {
    const ua = URGENCY_RANK[a.urgency] ?? URGENCY_RANK.NORMAL;
    const ub = URGENCY_RANK[b.urgency] ?? URGENCY_RANK.NORMAL;
    if (ua !== ub) return ua - ub;
    return compareProfitDensity(a, b);
  });

  const smallScheduled = [];
  const smallDeferred = [];
  let smallGasUsed = 0n;
  let smallTotalNetWei = 0n;
  let smallTotalPriorityBidWei = 0n;
  let smallTotalNetAfterBidWei = 0n;

  for (const item of smallCandidates) {
    const bidShare =
      item.urgency === "URGENT" || item.urgency === "IMMEDIATE"
        ? smallBlockUrgentBidShareBps
        : smallBlockNormalBidShareBps;
    const itemMaxTxCost = item.maxTxCostWei ?? maxTxCostWei;
    const itemMinNet = item.minNetProfitWei ?? minNetProfitWei;

    const bid = computeEip1559PriorityBid({
      gasUnits: item.gasUnits,
      baseFeePerGasWei,
      netProfitWei: item.netProfitWei,
      maxTxCostWei: itemMaxTxCost,
      minNetProfitWei: itemMinNet,
      bidShareBps: bidShare,
      minPriorityFeePerGasWei,
      maxPriorityFeePerGasWeiCap,
      baseFeeBufferBps,
    });

    if (!bid.ok) {
      rejected.push({ id: item.id, lane: BLOCK_LANES.REJECTED, reason: bid.error, gasUnits: item.gasUnits, netProfitWei: item.netProfitWei });
      continue;
    }

    if (smallGasUsed + item.gasUnits <= smallBlockSafetyCeiling) {
      smallGasUsed += item.gasUnits;
      smallTotalNetWei += item.netProfitWei;
      smallTotalPriorityBidWei += bid.priorityBidWei;
      smallTotalNetAfterBidWei += bid.netProfitAfterBidWei;
      smallScheduled.push({
        id: item.id,
        lane: BLOCK_LANES.SMALL_BLOCK_FAST,
        urgency: item.urgency,
        gasUnits: item.gasUnits,
        netProfitWei: item.netProfitWei,
        bid,
      });
    } else {
      smallDeferred.push({
        id: item.id,
        lane: BLOCK_LANES.SMALL_BLOCK_FAST,
        urgency: item.urgency,
        gasUnits: item.gasUnits,
        netProfitWei: item.netProfitWei,
        reason: "DEFERRED_NEXT_1S_SMALL_BLOCK",
        bid,
      });
    }
  }

  // Pack big-block cascade lane (60s cadence, <= 28M safety ceiling)
  const bigBlockCascade = packBigBlockCascade(bigCandidates, {
    bigBlockGasLimit,
    bigBlockSafetyCeiling,
    cascadeOverheadGas,
    maxBatchCount: maxBigBlockBatchCount,
    baseFeePerGasWei,
    maxTxCostWei: bigBlockMaxTxCostWei ?? maxTxCostWei,
    minNetProfitWei,
    bigBlockBidShareBps,
    minPriorityFeePerGasWei,
    maxPriorityFeePerGasWeiCap,
    baseFeeBufferBps,
  });

  return {
    ok: true,
    error: null,
    schema: SCHEMA,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    armed: false,
    smallBlockFast: {
      lane: BLOCK_LANES.SMALL_BLOCK_FAST,
      blockIntervalMs: HYPEREVM_SMALL_BLOCK_INTERVAL_MS,
      blockGasLimit: smallBlockGasLimit,
      safetyGasCeiling: smallBlockSafetyCeiling,
      scheduled: smallScheduled,
      deferred: smallDeferred,
      count: smallScheduled.length,
      totalGasUnits: smallGasUsed,
      totalNetProfitWei: smallTotalNetWei,
      totalPriorityBidWei: smallTotalPriorityBidWei,
      totalNetAfterBidWei: smallTotalNetAfterBidWei,
    },
    bigBlockCascade,
    rejected,
    summary: {
      inputCount: opportunities.length,
      smallBlockScheduledCount: smallScheduled.length,
      smallBlockDeferredCount: smallDeferred.length,
      bigBlockPackedCount: bigBlockCascade.count,
      rejectedCount: rejected.length,
    },
  };
}

// -----------------------------------------------------------------------------
// 4. End-to-End Read-Only Basis Overdrive Planner (Decode -> Optimize -> Schedule)
// -----------------------------------------------------------------------------

/**
 * Pure read-only planning pipeline combining:
 *   1. L1Read precompile ABI decoding & staleness check
 *   2. Multi-DEX HyperEVM split-route <-> HyperCore L1 basis optimization
 *   3. Dual-block (1s 2M small vs 60s 30M big) EIP-1559 auction scheduling
 */
export function planHyperCoreBasisOverdrive({
  l1ReadBundle = null,
  basisRequests = [],
  extraCascadeOpportunities = [],
  schedulerConfig = {},
} = {}) {
  let decodedL1 = null;
  if (l1ReadBundle !== null) {
    decodedL1 = decodeL1ReadBundle(l1ReadBundle);
    if (!decodedL1.ok) {
      return {
        ok: false,
        error: `L1READ_DECODE_FAILED:${decodedL1.errors[0] ?? "UNKNOWN"}`,
        schema: SCHEMA,
        liveOrderCapable: LIVE_ORDER_CAPABLE,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        decodedL1,
        basisPlans: [],
        schedule: null,
      };
    }
  }

  const basisPlans = [];
  const auctionInputs = [];

  for (let i = 0; i < basisRequests.length; i++) {
    const req = basisRequests[i];
    const reqId = typeof req?.id === "string" && req.id.trim() ? req.id.trim() : `basis_${i}`;
    const bbo = req.bbo ?? (decodedL1?.bbo ? { ...decodedL1.bbo, bidSizeBaseRaw: req.bidSizeBaseRaw, askSizeBaseRaw: req.askSizeBaseRaw } : null);
    const coreWriter = {
      ...(decodedL1?.l1BlockNumber ? { l1BlockNumber: decodedL1.l1BlockNumber } : {}),
      ...(req.coreWriter ?? {}),
    };

    const plan = optimizeHyperCoreBasisArb({ ...req, bbo, coreWriter });
    basisPlans.push({ id: reqId, ...plan });
    if (plan.ok) {
      auctionInputs.push({
        id: reqId,
        kind: req.kind ?? "ARB",
        urgency: req.urgency ?? "URGENT",
        isCascade: req.isCascade === true,
        gasUnits: plan.gasUnits,
        netProfitWei: plan.netProfitWei,
        maxInclusionDelayMs: req.maxInclusionDelayMs ?? null,
        maxTxCostWei: req.maxTxCostWei,
        minNetProfitWei: req.minNetProfitWei,
      });
    }
  }

  for (const extra of extraCascadeOpportunities) {
    auctionInputs.push(extra);
  }

  const schedule = scheduleDualBlockAuction(auctionInputs, schedulerConfig);

  return {
    ok: schedule.ok,
    error: schedule.error,
    schema: SCHEMA,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    armed: false,
    decodedL1,
    basisPlans,
    schedule,
  };
}
