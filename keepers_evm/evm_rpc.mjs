/**
 * APEX Wave 17-C — Pure Node 22 EVM JSON-RPC, Multicall3, Minimal ABI & Safety Primitives.
 *
 * Pure Lane A standalone module:
 *   - ZERO external runtime dependencies (Node built-ins + global fetch only).
 *   - ZERO private keys, signing, or transaction broadcasting.
 *   - Exact BigInt arithmetic everywhere; fails closed on malformed, truncated, or stale RPC data.
 *   - Every URL and error string is scrubbed via redactUrl() before logging or propagation.
 */

import fs from "node:fs";
import path from "node:path";

// -----------------------------------------------------------------------------
// Exact Fixed-Point BigInt Constants
// -----------------------------------------------------------------------------

export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const RAD = 10n ** 45n;
export const GWEI = 10n ** 9n;
export const BPS = 10_000n;
export const MAX_UINT256 = (1n << 256n) - 1n;
export const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";

// Canonical Multicall3 address deployed identically across Ethereum, Base, Arbitrum, etc.
export const MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11";
// Keccak-256("aggregate3((address,bool,bytes)[])")[0..4]
export const MULTICALL3_AGGREGATE3_SELECTOR = "0x82ad56cb";

// Standard Solidity revert selectors
export const ERROR_STRING_SELECTOR = "0x08c379a0"; // Error(string)
export const PANIC_UINT256_SELECTOR = "0x4e487b71"; // Panic(uint256)

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const BYTES32_RE = /^0x[0-9a-fA-F]{64}$/;
const SELECTOR_RE = /^0x[0-9a-fA-F]{8}$/;
const HEX_RE = /^0x[0-9a-fA-F]*$/;
const HEX_NONEMPTY_RE = /^0x[0-9a-fA-F]+$/;
const DECIMAL_RE = /^([+-])?(\d+)(?:\.(\d+))?$/;
const BIGINT_STR_RE = /^\d{1,78}$/;

// -----------------------------------------------------------------------------
// URL & Secret Redaction (never throws)
// -----------------------------------------------------------------------------

const URL_TOKEN_RE = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const SAFE_HOST_RE = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

function redactCoreUrl(tok) {
  const i = tok.indexOf("://");
  const scheme = tok.slice(0, i).toLowerCase();
  const rest = tok.slice(i + 3);
  const end = rest.search(/[/?#;]/);
  let authority = end < 0 ? rest : rest.slice(0, end);
  const tail = end < 0 ? "" : rest.slice(end);
  let stripped = Boolean(tail && tail !== "/");
  const at = authority.lastIndexOf("@");
  let ambiguous = false;
  if (at >= 0) {
    authority = authority.slice(at + 1);
    stripped = true;
    ambiguous = tail.split(/[?#]/)[0].includes("@");
  }
  const host = !ambiguous && SAFE_HOST_RE.test(authority) ? authority : "***";
  if (host === "***") stripped = true;
  return stripped ? `${scheme}://${host}/***` : `${scheme}://${host}`;
}

function redactUrlToken(token) {
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) {
    return redactCoreUrl(token);
  }
  return redactCoreUrl(tok) + trailing;
}

/**
 * Redacts all embedded URLs down to `scheme://host` (or `scheme://host/***`) and strips Bearer tokens.
 * Accepts strings, Error instances, or arbitrary values; never throws.
 */
export function redactUrl(input) {
  try {
    if (input == null) return "";
    let s;
    if (typeof input === "string") {
      s = input;
    } else if (typeof input === "object" && (typeof input.shortMessage === "string" || typeof input.message === "string")) {
      s = input.shortMessage || input.message;
    } else {
      s = String(input);
    }
    return s.replace(URL_TOKEN_RE, redactUrlToken).replace(BEARER_RE, "Bearer ***");
  } catch {
    return "[unprintable]";
  }
}

/** Always redacts before slicing so truncated URLs can never retain API tokens. */
export function errText(err, max = 200) {
  return redactUrl(err).slice(0, max);
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Run `fn(item, index)` over `items` with at most `limit` in flight and return the results in input order. The first
 * throw rejects the whole call (the scanners' existing all-or-nothing contract); nothing is left unhandled.
 */
export async function mapLimit(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const worker = async () => {
    while (next < items.length) {
      const i = next++;
      out[i] = await fn(items[i], i);
    }
  };
  await Promise.all(Array.from({ length: Math.max(1, Math.min(Math.floor(limit) || 1, items.length)) }, worker));
  return out;
}

/**
 * Independent reads that were already issued (one round trip), awaited IN ORDER: the first failure in list order is the
 * one reported, exactly as when they ran one after another (so a wrong chain is always CHAIN_ID_MISMATCH, never a
 * decode error of a read that raced it). A later rejection is never left unhandled.
 */
export async function allInOrder(promises) {
  for (const p of promises) if (p && typeof p.catch === "function") p.catch(() => {});
  const out = [];
  for (const p of promises) out.push(await p);
  return out;
}

/** Simulations a scanner keeps in flight at once (each is one eth_call + eth_estimateGas pair). */
export const SCAN_SIM_CONCURRENCY = 8;

/**
 * eth_call + eth_estimateGas of one candidate in the SAME round trip. Both must succeed; when both fail the eth_call
 * error wins (it carries the revert data), so the reported reason is the one the sequential code reported.
 */
export async function simulateCallAndGas(rpc, tx, blockTag = "latest") {
  const [ret, gas] = await Promise.allSettled([rpc.eth_call(tx, blockTag), rpc.eth_estimateGas(tx, blockTag)]);
  if (ret.status === "rejected") throw ret.reason;
  if (gas.status === "rejected") throw gas.reason;
  return { ret: ret.value, gas: gas.value };
}

// -----------------------------------------------------------------------------
// Exact Fixed-Point BigInt Arithmetic Helpers
// -----------------------------------------------------------------------------

export function mulDivDown(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint") {
    throw new TypeError("mulDivDown requires BigInt arguments");
  }
  if (a < 0n || b < 0n || d <= 0n) {
    throw new RangeError("mulDivDown requires a >= 0, b >= 0, d > 0");
  }
  return (a * b) / d;
}

export function mulDivUp(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint") {
    throw new TypeError("mulDivUp requires BigInt arguments");
  }
  if (a < 0n || b < 0n || d <= 0n) {
    throw new RangeError("mulDivUp requires a >= 0, b >= 0, d > 0");
  }
  const prod = a * b;
  return prod === 0n ? 0n : (prod + d - 1n) / d;
}

/** Convert wei amount to USD (18-decimal WAD), rounding UP so costs are never understated. */
export function weiToUsdWadCeil(wei, ethPriceUsdWad) {
  if (typeof wei !== "bigint" || typeof ethPriceUsdWad !== "bigint") {
    throw new TypeError("weiToUsdWadCeil requires BigInt arguments");
  }
  if (wei < 0n || ethPriceUsdWad <= 0n) {
    throw new RangeError("weiToUsdWadCeil requires wei >= 0 and ethPriceUsdWad > 0");
  }
  return mulDivUp(wei, ethPriceUsdWad, WAD);
}

/** Convert token raw amount to USD (18-decimal WAD), rounding DOWN so rewards are never overstated. */
export function tokenToUsdWadFloor(rawAmount, decimals, tokenPriceUsdWad) {
  if (typeof rawAmount !== "bigint" || typeof tokenPriceUsdWad !== "bigint") {
    throw new TypeError("tokenToUsdWadFloor requires BigInt arguments");
  }
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 36) {
    throw new RangeError(`tokenToUsdWadFloor invalid decimals: ${decimals}`);
  }
  if (rawAmount < 0n || tokenPriceUsdWad < 0n) {
    throw new RangeError("tokenToUsdWadFloor requires non-negative amount and price");
  }
  const scale = 10n ** BigInt(decimals);
  return mulDivDown(rawAmount, tokenPriceUsdWad, scale);
}

/**
 * Strictly parse a decimal string, finite number, or BigInt into fixed-point BigInt with `decimals` places.
 * Fails closed on boolean, null, NaN, Infinity, malformed strings, or excess precision.
 */
export function parseDecimalToBigInt(value, decimals = 18, { allowNegative = false } = {}) {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 45) {
    throw new RangeError(`invalid decimals: ${decimals}`);
  }
  if (typeof value === "bigint") {
    if (!allowNegative && value < 0n) throw new RangeError("negative BigInt rejected");
    return value;
  }
  if (typeof value === "boolean" || value == null) {
    throw new TypeError("expected decimal string, finite number, or BigInt");
  }
  let s;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new RangeError("non-finite number rejected");
    s = value.toFixed(Math.min(decimals, 12));
    if (s.includes(".")) s = s.replace(/0+$/, "").replace(/\.$/, "");
    if (!s || s === "-0") s = "0";
  } else if (typeof value === "string") {
    s = value.trim();
  } else {
    throw new TypeError(`unsupported numeric type: ${typeof value}`);
  }
  const m = DECIMAL_RE.exec(s);
  if (!m) throw new RangeError(`malformed decimal string: ${redactUrl(s).slice(0, 64)}`);
  const neg = m[1] === "-";
  const intPart = m[2];
  const fracPart = m[3] || "";
  if (fracPart.length > decimals) {
    throw new RangeError(`decimal precision (${fracPart.length}) exceeds scale (${decimals})`);
  }
  const paddedFrac = fracPart.padEnd(decimals, "0");
  const mag = BigInt(intPart + paddedFrac);
  const signed = neg && mag !== 0n ? -mag : mag;
  if (!allowNegative && signed < 0n) {
    throw new RangeError("negative decimal value rejected");
  }
  return signed;
}

/** Format a fixed-point BigInt with `decimals` into a clean JSON-safe decimal string. */
export function formatBigIntDecimal(value, decimals = 18, maxFrac = 6) {
  if (typeof value !== "bigint") throw new TypeError("formatBigIntDecimal requires BigInt");
  const neg = value < 0n;
  const abs = neg ? -value : value;
  const scale = 10n ** BigInt(decimals);
  const intPart = abs / scale;
  if (decimals === 0 || maxFrac === 0) {
    return `${neg && intPart > 0n ? "-" : ""}${intPart.toString()}`;
  }
  const fracRaw = (abs % scale).toString().padStart(decimals, "0");
  const clipped = fracRaw.slice(0, Math.min(decimals, maxFrac)).replace(/0+$/, "");
  if (!clipped) {
    return `${neg && intPart > 0n ? "-" : ""}${intPart.toString()}`;
  }
  return `${neg ? "-" : ""}${intPart.toString()}.${clipped}`;
}

export function hexToBigInt(hex, { maxBits = 256 } = {}) {
  if (typeof hex !== "string" || !HEX_NONEMPTY_RE.test(hex)) {
    throw new RangeError(`invalid hex quantity: ${redactUrl(String(hex)).slice(0, 64)}`);
  }
  const v = BigInt(hex);
  if (v < 0n || (maxBits != null && v >= 1n << BigInt(maxBits))) {
    throw new RangeError(`hex quantity exceeds uint${maxBits}`);
  }
  return v;
}

export function toHexQuantity(value) {
  let n;
  if (typeof value === "bigint") n = value;
  else if (typeof value === "number" && Number.isSafeInteger(value) && value >= 0) n = BigInt(value);
  else throw new TypeError("toHexQuantity requires a non-negative BigInt or safe integer");
  if (n < 0n) throw new RangeError("toHexQuantity requires non-negative value");
  return `0x${n.toString(16)}`;
}

// -----------------------------------------------------------------------------
// Minimal Pure-BigInt ABI Encoding & Fail-Closed Decoding
// -----------------------------------------------------------------------------

export function isValidAddress(addr) {
  return typeof addr === "string" && ADDRESS_RE.test(addr);
}

export function normalizeAddress(addr, label = "address") {
  if (!isValidAddress(addr)) {
    throw new RangeError(`invalid EVM ${label}: expected 0x + 40 hex chars`);
  }
  return addr.toLowerCase();
}

export function isValidBytes32(value) {
  return typeof value === "string" && BYTES32_RE.test(value);
}

export function normalizeBytes32(value, label = "bytes32") {
  if (!isValidBytes32(value)) {
    throw new RangeError(`invalid ${label}: expected 0x + 64 hex chars`);
  }
  return value.toLowerCase();
}

export function isValidSelector(sel) {
  return typeof sel === "string" && SELECTOR_RE.test(sel);
}

/** Encode an ASCII identifier (e.g. Maker/Sky ilk "ETH-A") into right-zero-padded bytes32 hex. */
export function stringToBytes32Hex(ascii) {
  if (typeof ascii !== "string" || ascii.length === 0 || ascii.length > 32) {
    throw new RangeError("stringToBytes32Hex expects 1..32 ASCII bytes");
  }
  const bytes = Buffer.from(ascii, "utf8");
  if (bytes.length > 32) {
    throw new RangeError("stringToBytes32Hex UTF-8 encoding exceeds 32 bytes");
  }
  const padded = Buffer.alloc(32);
  bytes.copy(padded, 0);
  return `0x${padded.toString("hex")}`;
}

/** Encode uint256 as 64 lowercase hex characters (no 0x prefix). Fails closed on negative/overflow/invalid. */
export function padUint256(value) {
  let n;
  if (typeof value === "bigint") {
    n = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value < 0) {
      throw new RangeError(`padUint256 invalid number: ${value}`);
    }
    n = BigInt(value);
  } else if (typeof value === "string") {
    const s = value.trim();
    if (/^0x[0-9a-fA-F]+$/.test(s)) n = BigInt(s);
    else if (/^\d+$/.test(s)) n = BigInt(s);
    else throw new RangeError(`padUint256 malformed string: ${redactUrl(s).slice(0, 64)}`);
  } else {
    throw new TypeError(`padUint256 unsupported type: ${typeof value}`);
  }
  if (n < 0n || n > MAX_UINT256) {
    throw new RangeError("padUint256 out of [0, 2^256 - 1] range");
  }
  return n.toString(16).padStart(64, "0");
}

/** Encode EVM address as 64 lowercase hex characters (left-padded with 12 zero bytes, no 0x prefix). */
export function padAddress(addr) {
  const norm = normalizeAddress(addr);
  return norm.slice(2).padStart(64, "0");
}

/** Encode bytes32 as 64 lowercase hex characters (no 0x prefix). */
export function padBytes32(value) {
  if (value instanceof Uint8Array) {
    if (value.length !== 32) throw new RangeError(`padBytes32 expected 32 bytes, got ${value.length}`);
    return Buffer.from(value).toString("hex");
  }
  const norm = normalizeBytes32(value);
  return norm.slice(2);
}

/** Encode bool as 64 lowercase hex characters (strict boolean). */
export function padBool(value) {
  if (typeof value !== "boolean") {
    throw new TypeError(`padBool requires boolean, got ${typeof value}`);
  }
  return padUint256(value ? 1n : 0n);
}

/** Validate and normalize raw hex bytes (even length, 0x-prefixed) -> lowercase hex without 0x. */
export function normalizeHexBytes(hex, label = "bytes") {
  if (typeof hex !== "string" || !HEX_RE.test(hex) || (hex.length - 2) % 2 !== 0) {
    throw new RangeError(`invalid ${label}: expected even-length 0x hex`);
  }
  return hex.slice(2).toLowerCase();
}

/** Encode ABI dynamic `bytes` payload (length word + right-zero-padded 32-byte words, no 0x). */
export function encodeDynamicBytes(hex) {
  const body = normalizeHexBytes(hex, "dynamic bytes");
  const byteLen = body.length / 2;
  const paddedLen = Math.ceil(body.length / 64) * 64;
  return padUint256(BigInt(byteLen)) + body.padEnd(paddedLen, "0");
}

/** Combine a 4-byte selector with pre-encoded 32-byte hex words/chunks. */
export function encodeCall(selector, ...encodedChunks) {
  if (!isValidSelector(selector)) {
    throw new RangeError(`invalid 4-byte selector: ${redactUrl(String(selector)).slice(0, 32)}`);
  }
  let out = selector.toLowerCase();
  for (const chunk of encodedChunks) {
    if (typeof chunk !== "string" || !/^[0-9a-fA-F]*$/.test(chunk) || chunk.length % 2 !== 0) {
      throw new RangeError("encodeCall received non-hex or odd-length chunk");
    }
    out += chunk.toLowerCase();
  }
  return out;
}

/**
 * Decode the uint256 at 32-byte `wordIndex` from ABI return data.
 * Fails closed (throws) on non-hex, odd-length, empty, negative index, or truncated data.
 */
export function decodeUint256At(hex, wordIndex = 0) {
  if (!Number.isInteger(wordIndex) || wordIndex < 0) {
    throw new RangeError(`decodeUint256At invalid wordIndex: ${wordIndex}`);
  }
  const body = normalizeHexBytes(hex, "ABI return data");
  const start = wordIndex * 64;
  const end = start + 64;
  if (body.length < end) {
    throw new RangeError(`ABI return data too short for word ${wordIndex}: got ${body.length / 2} bytes, need ${end / 2}`);
  }
  return BigInt(`0x${body.slice(start, end)}`);
}

/** Decode an ABI address word, failing closed if any of the upper 12 bytes are non-zero. */
export function decodeAddressAt(hex, wordIndex = 0) {
  const body = normalizeHexBytes(hex, "ABI return data");
  const start = wordIndex * 64;
  const end = start + 64;
  if (body.length < end) {
    throw new RangeError(`ABI return data too short for address at word ${wordIndex}`);
  }
  const word = body.slice(start, end);
  if (word.slice(0, 24) !== "0".repeat(24)) {
    throw new RangeError(`ABI address at word ${wordIndex} has non-zero upper padding bits`);
  }
  return `0x${word.slice(24)}`;
}

/** Decode an ABI bool word, failing closed if the word is neither 0 nor 1. */
export function decodeBoolAt(hex, wordIndex = 0) {
  const v = decodeUint256At(hex, wordIndex);
  if (v !== 0n && v !== 1n) {
    throw new RangeError(`ABI bool at word ${wordIndex} has invalid value ${v}`);
  }
  return v === 1n;
}

/** Decode a 32-byte value at `wordIndex` as `0x` + 64 lowercase hex chars. */
export function decodeBytes32At(hex, wordIndex = 0) {
  const body = normalizeHexBytes(hex, "ABI return data");
  const start = wordIndex * 64;
  const end = start + 64;
  if (body.length < end) {
    throw new RangeError(`ABI return data too short for bytes32 at word ${wordIndex}`);
  }
  return `0x${body.slice(start, end)}`;
}

function toSafeByteOffset(val, maxBytes, label) {
  if (val < 0n || val > BigInt(maxBytes)) {
    throw new RangeError(`${label} out of bounds: ${val} > ${maxBytes}`);
  }
  return Number(val);
}

/**
 * ABI-encode Multicall3 `aggregate3((address target, bool allowFailure, bytes callData)[])`.
 * Accepts `calls`: Array<{ target: string, allowFailure?: boolean, callData: string }>.
 */
export function encodeAggregate3(calls) {
  if (!Array.isArray(calls)) {
    throw new TypeError("encodeAggregate3 expects an array of call descriptors");
  }
  const encodedTuples = calls.map((c, idx) => {
    if (!c || typeof c !== "object") {
      throw new TypeError(`encodeAggregate3 call[${idx}] must be an object`);
    }
    const targetHex = padAddress(c.target);
    const allowFailureHex = padBool(c.allowFailure ?? true);
    const callDataBlock = encodeDynamicBytes(c.callData);
    // Tuple head: word 0 = target, word 1 = allowFailure, word 2 = offset to callData (96 = 0x60)
    return targetHex + allowFailureHex + padUint256(96n) + callDataBlock;
  });

  const count = BigInt(encodedTuples.length);
  const headSectionBytes = count * 32n;
  const heads = [];
  let runningBytes = headSectionBytes;
  for (const tup of encodedTuples) {
    heads.push(padUint256(runningBytes));
    runningBytes += BigInt(tup.length / 2);
  }

  // Outer head: word 0 = offset to array (32 = 0x20)
  // Array body: length + per-tuple offsets + tuple encodings
  return encodeCall(
    MULTICALL3_AGGREGATE3_SELECTOR,
    padUint256(32n),
    padUint256(count),
    ...heads,
    ...encodedTuples,
  );
}

/**
 * ABI-decode Multicall3 `aggregate3` output: `((bool success, bytes returnData)[])`.
 * Strictly validates all offsets, lengths, bounds, and booleans (fails closed on corrupt payloads).
 */
export function decodeAggregate3(hex, { maxResults = 4096 } = {}) {
  const body = normalizeHexBytes(hex, "aggregate3 return data");
  const totalBytes = body.length / 2;
  if (totalBytes < 64) {
    throw new RangeError(`aggregate3 return data truncated (${totalBytes} bytes)`);
  }

  const readWordAtByte = (bytePos, label) => {
    if (bytePos < 0 || bytePos + 32 > totalBytes) {
      throw new RangeError(`${label} exceeds payload length (${bytePos + 32} > ${totalBytes})`);
    }
    return BigInt(`0x${body.slice(bytePos * 2, (bytePos + 32) * 2)}`);
  };

  const arrayOffset = toSafeByteOffset(readWordAtByte(0, "array offset"), totalBytes - 32, "array offset");
  if (arrayOffset % 32 !== 0) {
    throw new RangeError(`aggregate3 array offset not 32-byte aligned: ${arrayOffset}`);
  }

  const countBig = readWordAtByte(arrayOffset, "array length");
  if (countBig > BigInt(maxResults)) {
    throw new RangeError(`aggregate3 result count ${countBig} exceeds safety limit ${maxResults}`);
  }
  const count = Number(countBig);
  const headsBase = arrayOffset + 32;
  if (headsBase + count * 32 > totalBytes) {
    throw new RangeError(`aggregate3 heads section truncated for ${count} results`);
  }

  const results = [];
  for (let i = 0; i < count; i++) {
    const relTupleOffset = toSafeByteOffset(
      readWordAtByte(headsBase + i * 32, `tuple[${i}] offset`),
      totalBytes,
      `tuple[${i}] offset`,
    );
    const tupleStart = headsBase + relTupleOffset;
    if (tupleStart + 64 > totalBytes) {
      throw new RangeError(`aggregate3 tuple[${i}] head truncated`);
    }

    const successWord = readWordAtByte(tupleStart, `tuple[${i}].success`);
    if (successWord !== 0n && successWord !== 1n) {
      throw new RangeError(`aggregate3 tuple[${i}].success invalid bool word ${successWord}`);
    }
    const success = successWord === 1n;

    const relBytesOffset = toSafeByteOffset(
      readWordAtByte(tupleStart + 32, `tuple[${i}].returnData offset`),
      totalBytes,
      `tuple[${i}].returnData offset`,
    );
    const bytesLenPos = tupleStart + relBytesOffset;
    const dataLen = toSafeByteOffset(
      readWordAtByte(bytesLenPos, `tuple[${i}].returnData length`),
      totalBytes,
      `tuple[${i}].returnData length`,
    );
    const dataStart = bytesLenPos + 32;
    if (dataStart + dataLen > totalBytes) {
      throw new RangeError(`aggregate3 tuple[${i}].returnData truncated`);
    }
    const returnData = `0x${body.slice(dataStart * 2, (dataStart + dataLen) * 2)}`;
    results.push({ success, returnData });
  }
  return results;
}

/** Best-effort fail-safe decoder for Solidity Error(string) / Panic(uint256) revert payloads. */
export function decodeRevertReason(hex) {
  if (typeof hex !== "string" || !HEX_RE.test(hex) || hex.length < 10) {
    return "EVM_REVERT_NO_DATA";
  }
  const lower = hex.toLowerCase();
  const selector = lower.slice(0, 10);
  const payload = `0x${lower.slice(10)}`;
  try {
    if (selector === ERROR_STRING_SELECTOR) {
      const offset = Number(decodeUint256At(payload, 0));
      const body = payload.slice(2);
      const totalBytes = body.length / 2;
      if (offset + 32 > totalBytes) return `Error(truncated)`;
      const len = Number(BigInt(`0x${body.slice(offset * 2, (offset + 32) * 2)}`));
      const start = offset + 32;
      if (start + len > totalBytes) return `Error(truncated)`;
      const msg = Buffer.from(body.slice(start * 2, (start + len) * 2), "hex").toString("utf8");
      return `Error(${redactUrl(msg).slice(0, 120)})`;
    }
    if (selector === PANIC_UINT256_SELECTOR) {
      const code = decodeUint256At(payload, 0);
      return `Panic(0x${code.toString(16)})`;
    }
  } catch {
    // fall through to selector summary
  }
  return `CustomError(${selector})`;
}

// -----------------------------------------------------------------------------
// EVM JSON-RPC Client + Multi-Endpoint Failover
// -----------------------------------------------------------------------------

function transportError(message, { cause = null, network = false } = {}) {
  const err = new Error(redactUrl(message));
  err.transport = true;
  err.network = network;
  if (cause) err.cause = cause;
  return err;
}

function attachEvmHelpers(baseRpc) {
  async function eth_chainId() {
    const raw = await baseRpc.call("eth_chainId", []);
    return hexToBigInt(raw, { maxBits: 64 });
  }

  async function verifyChainId(expectedChainId) {
    const expected = BigInt(expectedChainId);
    const actual = await eth_chainId();
    if (actual !== expected) {
      throw new Error(`CHAIN_ID_MISMATCH: expected ${expected}, got ${actual} from ${baseRpc.redacted}`);
    }
    return actual;
  }

  async function eth_blockNumber() {
    const raw = await baseRpc.call("eth_blockNumber", []);
    return hexToBigInt(raw, { maxBits: 64 });
  }

  async function eth_getBlockByNumber(blockTag = "latest", fullTx = false) {
    const tag = typeof blockTag === "bigint" || typeof blockTag === "number" ? toHexQuantity(blockTag) : String(blockTag);
    const blk = await baseRpc.call("eth_getBlockByNumber", [tag, Boolean(fullTx)]);
    if (!blk || typeof blk !== "object" || typeof blk.number !== "string" || typeof blk.timestamp !== "string") {
      throw new Error(`MALFORMED_BLOCK_RESPONSE from ${baseRpc.redacted}`);
    }
    return {
      ...blk,
      number: hexToBigInt(blk.number, { maxBits: 64 }),
      timestamp: hexToBigInt(blk.timestamp, { maxBits: 64 }),
      baseFeePerGas: blk.baseFeePerGas != null ? hexToBigInt(blk.baseFeePerGas, { maxBits: 256 }) : null,
      gasLimit: blk.gasLimit != null ? hexToBigInt(blk.gasLimit, { maxBits: 64 }) : null,
    };
  }

  async function eth_gasPrice() {
    const raw = await baseRpc.call("eth_gasPrice", []);
    return hexToBigInt(raw, { maxBits: 256 });
  }

  async function eth_call(tx, blockTag = "latest") {
    if (!tx || typeof tx !== "object" || !isValidAddress(tx.to)) {
      throw new RangeError("eth_call requires tx.to to be a valid EVM address");
    }
    const cleanTx = { to: normalizeAddress(tx.to), data: `0x${normalizeHexBytes(tx.data || "0x", "tx.data")}` };
    if (tx.from != null) cleanTx.from = normalizeAddress(tx.from, "tx.from");
    if (tx.gas != null) cleanTx.gas = typeof tx.gas === "string" ? tx.gas : toHexQuantity(tx.gas);
    if (tx.value != null) cleanTx.value = typeof tx.value === "string" ? tx.value : toHexQuantity(tx.value);
    const tag = typeof blockTag === "bigint" || typeof blockTag === "number" ? toHexQuantity(blockTag) : String(blockTag);
    const raw = await baseRpc.call("eth_call", [cleanTx, tag]);
    if (typeof raw !== "string" || !HEX_RE.test(raw) || (raw.length - 2) % 2 !== 0) {
      throw new Error(`MALFORMED_ETH_CALL_RESPONSE from ${baseRpc.redacted}`);
    }
    return raw.toLowerCase();
  }

  async function eth_estimateGas(tx, blockTag = "latest") {
    if (!tx || typeof tx !== "object" || !isValidAddress(tx.to)) {
      throw new RangeError("eth_estimateGas requires tx.to to be a valid EVM address");
    }
    const cleanTx = { to: normalizeAddress(tx.to), data: `0x${normalizeHexBytes(tx.data || "0x", "tx.data")}` };
    if (tx.from != null) cleanTx.from = normalizeAddress(tx.from, "tx.from");
    if (tx.value != null) cleanTx.value = typeof tx.value === "string" ? tx.value : toHexQuantity(tx.value);
    const params = blockTag ? [cleanTx, typeof blockTag === "bigint" || typeof blockTag === "number" ? toHexQuantity(blockTag) : String(blockTag)] : [cleanTx];
    const raw = await baseRpc.call("eth_estimateGas", params);
    const gas = hexToBigInt(raw, { maxBits: 64 });
    if (gas === 0n) throw new Error("MALFORMED_ESTIMATE_GAS_ZERO");
    return gas;
  }

  async function eth_getCode(address, blockTag = "latest") {
    const addr = normalizeAddress(address);
    const tag = typeof blockTag === "bigint" || typeof blockTag === "number" ? toHexQuantity(blockTag) : String(blockTag);
    const raw = await baseRpc.call("eth_getCode", [addr, tag]);
    if (typeof raw !== "string" || !HEX_RE.test(raw)) {
      throw new Error(`MALFORMED_GET_CODE_RESPONSE from ${baseRpc.redacted}`);
    }
    return raw.toLowerCase();
  }

  async function multicall3(calls, { multicallAddress = MULTICALL3_ADDRESS, blockTag = "latest", gas = null } = {}) {
    if (!Array.isArray(calls)) throw new TypeError("multicall3 expects calls array");
    if (calls.length === 0) return [];
    const data = encodeAggregate3(calls);
    const tx = { to: normalizeAddress(multicallAddress, "multicall3"), data };
    if (gas != null) tx.gas = gas;
    const raw = await eth_call(tx, blockTag);
    const decoded = decodeAggregate3(raw);
    if (decoded.length !== calls.length) {
      throw new Error(`MULTICALL3_LENGTH_MISMATCH: expected ${calls.length}, got ${decoded.length}`);
    }
    return decoded;
  }

  return Object.assign(baseRpc, {
    eth_chainId,
    verifyChainId,
    eth_blockNumber,
    eth_getBlockByNumber,
    eth_gasPrice,
    eth_call,
    eth_estimateGas,
    eth_getCode,
    multicall3,
  });
}

/**
 * Pure Node 22 JSON-RPC 2.0 client over global `fetch`.
 * Retries transient network errors and 429 / -32005 rate limits; redacts URLs in every error.
 */
export function makeEvmRpc(
  url,
  {
    timeoutMs = 8000,
    retries = 3,
    retryBaseMs = 150,
    fetchImpl = globalThis.fetch,
    userAgent = "APEX-Keepers-EVM/1.0",
  } = {},
) {
  const cleanUrl = String(url || "").trim();
  if (!/^https?:\/\/\S+$/i.test(cleanUrl)) {
    throw new RangeError(`makeEvmRpc requires a valid http(s) URL, got ${redactUrl(cleanUrl)}`);
  }
  if (typeof fetchImpl !== "function") {
    throw new TypeError("makeEvmRpc requires a fetch implementation");
  }
  const redacted = redactUrl(cleanUrl);
  let nextId = 1;

  async function post(payload) {
    for (let attempt = 0; attempt <= retries; attempt++) {
      let res;
      try {
        res = await fetchImpl(cleanUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json", "User-Agent": userAgent },
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(timeoutMs),
        });
      } catch (err) {
        if (attempt === retries) {
          throw transportError(`RPC transport error (${redacted}): ${errText(err, 120)}`, { cause: err, network: true });
        }
        await sleep(retryBaseMs * (attempt + 1));
        continue;
      }

      let text;
      try {
        text = await res.text();
      } catch (err) {
        if (attempt === retries) {
          throw transportError(`RPC body error (${redacted}): ${errText(err, 120)}`, { cause: err, network: true });
        }
        await sleep(retryBaseMs * (attempt + 1));
        continue;
      }

      const rateLimited = res.status === 429 || text.includes('"code":-32005') || /rate limit/i.test(text);
      if (rateLimited) {
        if (attempt === retries) {
          throw transportError(`RPC ${res.status} (${redacted}): rate limited after ${retries + 1} attempts`, { network: true });
        }
        await sleep(retryBaseMs * 2 ** attempt);
        continue;
      }

      if (res.status >= 500) {
        if (attempt === retries) {
          throw transportError(`RPC HTTP ${res.status} (${redacted})`, { network: true });
        }
        await sleep(retryBaseMs * (attempt + 1));
        continue;
      }

      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch {
        throw transportError(`RPC non-JSON response (${redacted}): status ${res.status}`, { network: res.status >= 500 });
      }
      return parsed;
    }
    throw transportError(`RPC retries exhausted (${redacted})`, { network: true });
  }

  async function call(method, params = []) {
    if (typeof method !== "string" || !method) throw new TypeError("RPC method required");
    const reqId = nextId++;
    const out = await post({ jsonrpc: "2.0", id: reqId, method, params });
    if (!out || typeof out !== "object" || Array.isArray(out)) {
      throw transportError(`RPC malformed response envelope (${redacted})`, { network: false });
    }
    // A reply answers this request only when it carries this request's id (an error may carry a null id).
    if (out.id !== reqId && !(out.error && out.id == null)) {
      throw transportError(`RPC response id mismatch (${redacted})`, { network: false });
    }
    if (out.error) {
      const e = new Error(redactUrl(out.error.message || "JSON-RPC error"));
      e.code = out.error.code;
      e.data = out.error.data;
      e.rpcError = true;
      throw e;
    }
    if (!Object.prototype.hasOwnProperty.call(out, "result")) {
      throw transportError(`RPC missing result field (${redacted})`, { network: false });
    }
    return out.result;
  }

  return attachEvmHelpers({ call, redacted });
}

/**
 * URL list -> { active, lastPrimaryProbeAt, probing, epoch }: which endpoint answered last, kept for the process
 * lifetime. `epoch` counts routing changes: a request only moves `active` when no change happened since it started.
 */
const FAILOVER_HEALTH = new Map();

/** JSON-RPC methods that are never sent to an endpoint before its own chain id has been checked. */
const RPC_WRITE_METHOD_RE = /^eth_send/;

/** Forget every remembered failover state (tests; an operator who swapped an endpoint restarts the process anyway). */
export function resetFailoverHealth() {
  FAILOVER_HEALTH.clear();
}

/**
 * Multi-endpoint failover wrapper around `makeEvmRpc`.
 * Fails over ONLY on transport errors; deterministic EVM reverts / JSON-RPC errors propagate immediately.
 *
 * With more than one endpoint the next endpoint IS the retry: a call first gives every endpoint one attempt (no
 * in-place retries or backoff sleeps on a dead one) and only when all of them fail falls back to the full per-endpoint
 * retry policy. Which endpoint is healthy is remembered in `health` (shared by every client built over the same URL
 * list: keeper_runner builds a fresh client each cycle), and a demoted primary is re-probed off the hot path with one
 * `eth_chainId` every `primaryRetryMs`, never by routing a live read to it.
 *
 * Chain binding. Once the expected chain is known (`expectedChainId` here, or the first `verifyChainId(n)` call), an
 * endpoint serves a request only after ITS OWN `eth_chainId` returned that chain (asked once per endpoint per client,
 * and again by every `verifyChainId`). An endpoint on another chain is skipped like a dead one and never promoted;
 * when no endpoint on the expected chain answers, the call fails with CHAIN_ID_MISMATCH, never with another chain's
 * data. Scanners issue `verifyChainId` first and their other reads in the same turn, so those reads are bound too.
 *
 * Routing epoch. A request records `state.epoch` when it starts and may only move `active` while the epoch is still
 * the same, so a slow answer to a request issued before a promotion (or a demotion) cannot undo it.
 */
export function makeFailoverEvmRpc(
  urls,
  {
    onSwitch = () => {},
    now = () => Date.now(),
    primaryRetryMs = 60_000,
    clientFactory = makeEvmRpc,
    health = FAILOVER_HEALTH,
    expectedChainId = null,
    ...opts
  } = {},
) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) {
    throw new RangeError("makeFailoverEvmRpc requires at least one RPC URL");
  }
  const clients = list.map((u) => clientFactory(u, opts));
  const multi = list.length > 1;
  // one attempt per endpoint for the first pass (a single endpoint keeps its own retry policy)
  const fast = multi ? list.map((u) => clientFactory(u, { ...opts, retries: 0 })) : clients;
  const key = list.join("\n");
  const state = health.get(key) ?? { active: 0, lastPrimaryProbeAt: 0, probing: false, epoch: 0 };
  state.epoch ??= 0;
  health.set(key, state);

  const order = () => clients.map((_, i) => (state.active + i) % clients.length);
  const redactedOf = (idx) => clients[idx].redacted ?? redactUrl(list[idx]);

  // Chain binding (see the doc comment): the chain this client must read, and what each endpoint itself reported.
  let expected = expectedChainId == null ? null : BigInt(expectedChainId);
  const chains = new Map(); // endpoint index -> { chain: bigint | undefined, promise }
  const servedUnbound = new Set(); // endpoints that answered this client before it knew its chain

  /** Ask endpoint `idx` for its chain id now (replaces what this client knew about it); a failed read is forgotten. */
  function readChain(pool, idx) {
    const entry = { chain: undefined, promise: null };
    entry.promise = pool[idx].call("eth_chainId", []).then((raw) => {
      entry.chain = hexToBigInt(raw, { maxBits: 64 });
      return entry.chain;
    });
    entry.promise.catch(() => {
      if (chains.get(idx) === entry) chains.delete(idx);
    });
    chains.set(idx, entry);
    return entry;
  }

  function assertChain(idx, chain, want) {
    if (chain === want) return;
    const err = new Error(`CHAIN_ID_MISMATCH: expected ${want}, got ${chain} from ${redactedOf(idx)}`);
    err.chainMismatch = true;
    throw err;
  }

  /** One request to endpoint `idx`; with a known chain its answer is used only if that endpoint is on that chain. */
  async function attempt(pool, idx, method, params, want) {
    if (want === null) return pool[idx].call(method, params);
    const entry = chains.get(idx) ?? readChain(pool, idx);
    if (entry.chain !== undefined) {
      assertChain(idx, entry.chain, want);
      return pool[idx].call(method, params);
    }
    // The check is still in flight: a read leaves with it (same round trip) and is discarded unless the check passes.
    const data = RPC_WRITE_METHOD_RE.test(method) ? null : pool[idx].call(method, params);
    data?.catch(() => {});
    assertChain(idx, await entry.promise, want);
    return data ?? pool[idx].call(method, params);
  }

  /**
   * Off the hot path: ask the demoted primary for its chain id; it is promoted for the NEXT call only when it answers
   * with the chain this client reads (the expected chain, else the chain the serving endpoint reports right now).
   */
  function probePrimary() {
    if (state.active === 0 || state.probing || now() - state.lastPrimaryProbeAt < primaryRetryMs) return;
    state.lastPrimaryProbeAt = now();
    state.probing = true;
    const epoch = state.epoch;
    const want = expected;
    const serving = state.active;
    const chainOf = (idx) => fast[idx].call("eth_chainId", []).then((raw) => hexToBigInt(raw, { maxBits: 64 }));
    Promise.resolve()
      .then(() => Promise.all([chainOf(0), want ?? chainOf(serving)]))
      .then(([primaryChain, reference]) => {
        if (primaryChain === reference) settle(0, null, epoch);
      })
      .catch(() => {})
      .finally(() => {
        state.probing = false;
      });
  }

  function settle(idx, err, epoch) {
    // `epoch` is the routing epoch the request started in: an answer from before a later switch changes nothing
    if (idx === state.active || epoch !== state.epoch) return;
    const prev = state.active;
    state.active = idx;
    state.epoch += 1;
    if (idx !== 0) state.lastPrimaryProbeAt = now();
    try {
      onSwitch({
        from: clients[prev].redacted ?? redactUrl(list[prev]),
        to: clients[idx].redacted ?? redactUrl(list[idx]),
        reason: err ? errText(err, 120) : "primary_recovered",
      });
    } catch {
      // telemetry callback errors never disrupt RPC execution
    }
  }

  /**
   * Run `run(pool, idx)` on the endpoints in order; a transport failure or a wrong chain moves on to the next one.
   * `unbound` marks a request made before the chain is known: the endpoint that answers it is remembered, so a later
   * `verifyChainId` can refuse a client that already returned another chain's data.
   */
  async function route(run, unbound = false) {
    probePrimary();
    const epoch = state.epoch;
    let lastErr = null;
    let mismatch = null;
    // pass 1: one attempt per endpoint, healthy one first; pass 2 (all failed): the full per-endpoint retry policy
    for (const pool of multi && (opts.retries ?? 3) > 0 ? [fast, clients] : [fast]) {
      for (const idx of order()) {
        try {
          const res = await run(pool, idx);
          if (unbound) servedUnbound.add(idx);
          settle(idx, lastErr, epoch);
          return res;
        } catch (err) {
          if (err?.chainMismatch) {
            mismatch ??= err;
          } else if (!err?.transport) {
            if (unbound) servedUnbound.add(idx);
            settle(idx, lastErr, epoch);
            throw err;
          }
          lastErr = err;
        }
      }
    }
    // no endpoint on the expected chain answered: the chain verdict outranks any transport error
    throw mismatch ?? lastErr;
  }

  function call(method, params = []) {
    const want = expected;
    return route((pool, idx) => attempt(pool, idx, method, params, want), want === null);
  }

  const rpc = attachEvmHelpers({
    call,
    redactedUrls: clients.map((_, i) => redactedOf(i)),
    get redacted() {
      return redactedOf(state.active);
    },
    activeIndex: () => state.active,
  });

  /**
   * Binds this client to `expectedChainId` (synchronously, so reads issued in the same turn are bound too) and resolves
   * once an endpoint has freshly reported that chain. Rejects with CHAIN_ID_MISMATCH when none on that chain answers,
   * and also when an endpoint that answered this client BEFORE it was bound is not on that chain (what it returned
   * then may already be part of this cycle's decision); such an endpoint that cannot be asked fails the call too.
   */
  rpc.verifyChainId = async (expectedChainId) => {
    const want = BigInt(expectedChainId);
    expected = want; // no await above: reads issued right after this call are already bound
    const chain = await route(async (pool, idx) => {
      const reported = await readChain(pool, idx).promise;
      assertChain(idx, reported, want);
      return reported;
    });
    for (const idx of [...servedUnbound]) {
      const entry = chains.get(idx) ?? readChain(fast, idx);
      assertChain(idx, entry.chain ?? (await entry.promise), want);
      servedUnbound.delete(idx);
    }
    return chain;
  };
  return rpc;
}

// -----------------------------------------------------------------------------
// Atomic File Persistence + Fail-Closed Keeper Circuit Breaker
// -----------------------------------------------------------------------------

/** Atomically write JSON via sibling temp file + rename. */
export function atomicWriteJson(filePath, obj) {
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true });
  const tmp = `${filePath}.${process.pid}.${Date.now()}.${Math.random().toString(16).slice(2, 8)}.tmp`;
  fs.writeFileSync(tmp, `${JSON.stringify(obj, null, 2)}\n`, "utf8");
  fs.renameSync(tmp, filePath);
}

const BREAKER_SCHEMA = "APEX_KEEPERS_EVM_BREAKER_V1";

function parsePersistedBreaker(rawObj) {
  if (!rawObj || typeof rawObj !== "object" || Array.isArray(rawObj)) {
    return { error: "breaker state is not a JSON object" };
  }
  if (rawObj.schema !== BREAKER_SCHEMA) {
    return { error: `unexpected schema: ${String(rawObj.schema)}` };
  }
  if (!Number.isInteger(rawObj.consecutiveReverts) || rawObj.consecutiveReverts < 0) {
    return { error: "invalid consecutiveReverts" };
  }
  if (rawObj.tripped !== null && typeof rawObj.tripped !== "string") {
    return { error: "invalid tripped field" };
  }
  if (typeof rawObj.haltWritten !== "boolean") {
    return { error: "invalid haltWritten field" };
  }
  if (!Array.isArray(rawObj.revertWindow) || rawObj.revertWindow.length > 50_000) {
    return { error: "invalid revertWindow array" };
  }
  const revertWindow = [];
  for (const item of rawObj.revertWindow) {
    if (
      !item ||
      typeof item !== "object" ||
      typeof item.t !== "number" ||
      !Number.isFinite(item.t) ||
      item.t < 0 ||
      typeof item.gasUsdWad !== "string" ||
      !BIGINT_STR_RE.test(item.gasUsdWad)
    ) {
      return { error: "invalid revertWindow entry" };
    }
    revertWindow.push({ t: item.t, gasUsdWad: item.gasUsdWad });
  }
  return {
    consecutiveReverts: rawObj.consecutiveReverts,
    tripped: rawObj.tripped ? redactUrl(rawObj.tripped).slice(0, 300) : null,
    haltWritten: rawObj.haltWritten,
    revertWindow,
  };
}

/**
 * Fail-closed circuit breaker with atomic persisted state and HALT kill-switch file.
 *
 * Invariants:
 *   1. If `haltPath` exists on disk (written by breaker OR manually by owner), check() returns ok=false.
 *   2. If `statePath` exists and is corrupt/unreadable, breaker fails closed, writes HALT, and NEVER overwrites evidence.
 *   3. Rolling revert gas is tracked in exact BigInt WAD (1e18 USD) over `windowS`.
 *   4. Consecutive reverts >= `maxConsecutiveReverts` or rolling revert gas >= `maxRollingGasUsd` trips HALT.
 */
export function createKeeperBreaker({
  statePath,
  haltPath,
  maxRollingGasUsd = 5,
  windowS = 3600,
  maxConsecutiveReverts = 3,
  now = () => Date.now(),
} = {}) {
  const maxRollingGasUsdWad = parseDecimalToBigInt(maxRollingGasUsd, 18);
  const windowMs = Math.max(1, Number(windowS) || 3600) * 1000;
  const maxStreak = Math.max(1, Math.floor(Number(maxConsecutiveReverts) || 3));

  const state = {
    consecutiveReverts: 0,
    revertWindow: [],
    tripped: null,
    haltWritten: false,
    corrupt: null,
    persistError: null,
  };

  function writeHalt(reason) {
    if (!haltPath) return false;
    try {
      fs.mkdirSync(path.dirname(haltPath), { recursive: true });
      const msg = `${new Date(now()).toISOString()} ${redactUrl(reason)}\nRemove this HALT file after investigation to resume.\n`;
      fs.writeFileSync(haltPath, msg, "utf8");
      return fs.existsSync(haltPath);
    } catch {
      return false;
    }
  }

  function save() {
    if (!statePath) return true;
    if (state.corrupt) return false; // preserve corrupt file as forensic evidence
    try {
      atomicWriteJson(statePath, {
        schema: BREAKER_SCHEMA,
        updatedUtc: new Date(now()).toISOString(),
        consecutiveReverts: state.consecutiveReverts,
        tripped: state.tripped,
        haltWritten: state.haltWritten,
        revertWindow: state.revertWindow,
      });
      state.persistError = null;
      return true;
    } catch (err) {
      state.persistError = `BREAKER_STATE_UNWRITABLE: ${errText(err, 120)}`;
      return false;
    }
  }

  function markCorrupt(why) {
    const reason = `BREAKER_STATE_CORRUPT: ${why}`;
    state.corrupt = reason;
    if (!state.tripped) state.tripped = reason;
    state.haltWritten = writeHalt(reason);
  }

  function load() {
    if (!statePath) return;
    let raw;
    try {
      raw = fs.readFileSync(statePath, "utf8");
    } catch (err) {
      if (err?.code === "ENOENT") {
        state.corrupt = null;
        return;
      }
      markCorrupt(`unreadable (${err?.code || "error"})`);
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch {
      markCorrupt("invalid JSON");
      return;
    }
    const validated = parsePersistedBreaker(parsed);
    if (validated.error) {
      markCorrupt(validated.error);
      return;
    }
    state.corrupt = null;
    state.consecutiveReverts = validated.consecutiveReverts;
    state.revertWindow = validated.revertWindow;
    state.tripped = validated.tripped;
    state.haltWritten = validated.haltWritten;
  }

  function pruneWindow() {
    const cutoff = now() - windowMs;
    const before = state.revertWindow.length;
    state.revertWindow = state.revertWindow.filter((e) => e.t >= cutoff);
    return state.revertWindow.length !== before;
  }

  function rollingGasUsdWad() {
    pruneWindow();
    let total = 0n;
    for (const entry of state.revertWindow) {
      total += BigInt(entry.gasUsdWad);
    }
    return total;
  }

  function trip(reason) {
    const clean = redactUrl(reason || "BREAKER_TRIPPED").slice(0, 300);
    state.tripped = clean;
    state.haltWritten = writeHalt(clean);
    save();
    return check();
  }

  function recordRevert({ gasUsdWad = 0n, reason = "REVERT" } = {}) {
    const gasWad = typeof gasUsdWad === "bigint" ? gasUsdWad : parseDecimalToBigInt(gasUsdWad, 18);
    if (gasWad < 0n) throw new RangeError("recordRevert gasUsdWad must be non-negative");
    state.consecutiveReverts += 1;
    state.revertWindow.push({ t: now(), gasUsdWad: gasWad.toString() });
    const rolling = rollingGasUsdWad();
    if (rolling >= maxRollingGasUsdWad && maxRollingGasUsdWad >= 0n) {
      trip(
        `ROLLING_REVERT_GAS_EXCEEDED: ${formatBigIntDecimal(rolling, 18, 4)} >= ${formatBigIntDecimal(maxRollingGasUsdWad, 18, 4)} USD in ${windowMs / 1000}s`,
      );
      return check();
    }
    if (state.consecutiveReverts >= maxStreak) {
      trip(`MAX_CONSECUTIVE_REVERTS_EXCEEDED: ${state.consecutiveReverts} >= ${maxStreak} (${redactUrl(reason).slice(0, 80)})`);
      return check();
    }
    save();
    return check();
  }

  function recordSuccess() {
    state.consecutiveReverts = 0;
    pruneWindow();
    save();
    return check();
  }

  /** HALT by stat: ENOENT is the only "absent"; any other error (EACCES, EIO, ...) counts as present (fail closed). */
  function probeHaltFile() {
    if (!haltPath) return { exists: false, error: null };
    try {
      fs.statSync(haltPath);
      return { exists: true, error: null };
    } catch (err) {
      return err?.code === "ENOENT" ? { exists: false, error: null } : { exists: true, error: `HALT_PROBE_ERROR:${err?.code || "ERROR"}` };
    }
  }

  function check() {
    const haltProbe = probeHaltFile();
    const haltExists = haltProbe.exists;

    // If breaker previously wrote HALT (non-corrupt) and owner explicitly removed it, resume cleanly.
    if (state.tripped && !state.corrupt && state.haltWritten && !haltExists) {
      state.tripped = null;
      state.haltWritten = false;
      state.consecutiveReverts = 0;
      state.revertWindow = [];
      save();
    }

    // If tripped but HALT failed to write earlier, retry writing it and stay halted.
    if (state.tripped && !state.haltWritten) {
      state.haltWritten = writeHalt(state.tripped);
      save();
    }

    const rolling = rollingGasUsdWad();
    let ok = true;
    let reason = null;
    if (state.corrupt) {
      ok = false;
      reason = state.corrupt;
    } else if (haltExists) {
      ok = false;
      reason = haltProbe.error ?? (state.tripped ? `HALT_ACTIVE: ${state.tripped}` : "HALT_FILE_PRESENT");
    } else if (state.tripped) {
      ok = false;
      reason = state.tripped;
    } else if (state.persistError) {
      ok = false;
      reason = state.persistError;
    } else if (rolling > 0n && rolling >= maxRollingGasUsdWad) {
      ok = false;
      reason = `ROLLING_REVERT_GAS_EXCEEDED: ${formatBigIntDecimal(rolling, 18, 4)} USD`;
    }

    return {
      ok,
      reason,
      halted: haltExists || Boolean(state.tripped),
      haltFileExists: haltExists,
      tripped: state.tripped,
      corrupt: state.corrupt,
      persistError: state.persistError,
      consecutiveReverts: state.consecutiveReverts,
      maxConsecutiveReverts: maxStreak,
      rollingGasUsdWad: rolling,
      rollingGasUsd: formatBigIntDecimal(rolling, 18, 6),
      maxRollingGasUsd: formatBigIntDecimal(maxRollingGasUsdWad, 18, 6),
      windowS: windowMs / 1000,
    };
  }

  load();
  return {
    check,
    recordRevert,
    recordSuccess,
    trip,
    rollingGasUsdWad,
    statePath: statePath || null,
    haltPath: haltPath || null,
  };
}
