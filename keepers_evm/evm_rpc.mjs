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
// Multicall3's own views, read INSIDE every scan batch to attest which chain and block served it (see `attestBatch`).
export const MULTICALL3_GET_CHAIN_ID_SELECTOR = "0x3408e470"; // getChainId() -> block.chainid
export const MULTICALL3_GET_BLOCK_NUMBER_SELECTOR = "0x42cbb15c"; // getBlockNumber() -> block.number
export const MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR = "0x27e86d6e"; // getLastBlockHash() -> blockhash(block.number - 1)

/**
 * Chains where Multicall3's `block.number` is NOT the chain's own block number. Arbitrum Nitro (One, Nova, Sepolia; Orbit
 * chains inherit it) returns the parent chain's block number there, AND its `blockhash()` is an ArbOS pseudo-random value,
 * not the L2 parent hash: the parent-hash attestation cannot hold, so a scan batch on these chains is refused rather than
 * guessed. An Orbit chain missing from this list is refused anyway (its block number never matches the scan head).
 * Every chain not listed must attest chain id, block number and parent hash.
 */
export const MULTICALL3_ATTESTATION_EXCEPTIONS = Object.freeze(new Map([
  [42161n, Object.freeze({ blockNumber: "PARENT_CHAIN", parentHash: "UNRELIABLE" })],
  [42170n, Object.freeze({ blockNumber: "PARENT_CHAIN", parentHash: "UNRELIABLE" })],
  [421614n, Object.freeze({ blockNumber: "PARENT_CHAIN", parentHash: "UNRELIABLE" })],
]));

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
 * error wins (it carries the revert data), so the reported reason is the one the sequential code reported. On a scan
 * (`openScan`) both run at the scan's block hash.
 */
export async function simulateCallAndGas(rpc, tx, blockTag = rpc.blockTag ?? "latest") {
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
// EVM JSON-RPC: endpoint transport, scans (one endpoint, one block), chain-bound clients
// -----------------------------------------------------------------------------
//
// The rules everything below enforces (review of 713d3dc2):
//   1. Routing memory is across cycles, verification is per scan. Which endpoint is dead or behind is remembered, so
//      it is not retried every cycle. Trust is not: every scan starts by reading the chain id of the endpoint that
//      will serve it, in the same round trip as its head block.
//   2. One scan, one endpoint, one block. Every read and simulation of a scan goes to the endpoint verified at its
//      start and is pinned to the head block's HASH (EIP-1898, requireCanonical). There is no failover inside a
//      scan: a failed or refused read fails that item or scan, and the NEXT scan starts on another endpoint.
//   3. No unbound use. A client reads only for the chain id it was built with (or the one a scan names); without one
//      it refuses. Nothing but the opening chain-id check and head read is ever sent to an endpoint that has not
//      reported the expected chain in this scan, and these clients never send a transaction at all.
//   4. (review r3 of 28d9b0b3) The chain-id check and the head read are separate HTTP requests, so a load balancer may
//      answer them from different backends. Every Multicall3 batch of a scan therefore attests ITSELF: its first three
//      calls are Multicall3.getChainId() / getBlockNumber() / getLastBlockHash(), answered by the backend that executed
//      the batch, and must equal the expected chain id, the scan's block number and the head's parentHash. A batch that
//      fails is refused whole and poisons the scan (zero extra round trips: same eth_call). Arbitrum-family chains are
//      refused (`MULTICALL3_ATTESTATION_EXCEPTIONS`). Routing memory is keyed by chain id + URL list.

function transportError(message, { cause = null, network = false } = {}) {
  const err = new Error(redactUrl(message));
  err.transport = true;
  err.network = network;
  if (cause) err.cause = cause;
  return err;
}

/** A request this module will not make; nothing was sent. `err.refused` names the rule. */
function refusal(code, detail) {
  const err = new Error(`${code}: ${detail}`);
  err.refused = code;
  return err;
}

function chainMismatch(expected, actual, from) {
  const err = new Error(`CHAIN_ID_MISMATCH: expected ${expected}, got ${actual} from ${from}`);
  err.chainMismatch = true;
  return err;
}

/**
 * The only JSON-RPC methods a scan sends, with the index of the method's block parameter (pinned to the scan's block
 * hash) or null for a method addressed by hash. Every other method is refused before any request is made, whatever
 * it is called (eth_send*, personal_*, wallet_*, eth_gasPrice, ...): this module never sends a transaction.
 */
const RPC_READ_METHODS = new Map([
  ["eth_call", 1],
  ["eth_estimateGas", 1],
  ["eth_getCode", 1],
  ["eth_getBalance", 1],
  ["eth_getTransactionCount", 1],
  ["eth_getStorageAt", 2],
  ["eth_getBlockByHash", null],
  ["eth_getTransactionByHash", null],
  ["eth_getTransactionReceipt", null],
]);
/** Answered from the scan's own verified head, without a request. */
const RPC_HEAD_METHODS = new Set(["eth_chainId", "eth_blockNumber"]);

function assertReadMethod(method) {
  if (typeof method !== "string" || !method) throw new TypeError("RPC method required");
  if (!RPC_READ_METHODS.has(method) && !RPC_HEAD_METHODS.has(method)) {
    throw refusal("RPC_METHOD_REFUSED", `${redactUrl(method).slice(0, 48)} is not a read this client sends (it never sends a transaction)`);
  }
}

/** EIP-1898 block parameter: the state of exactly this block, and only while that block is canonical. */
export function blockHashTag(blockHash) {
  return Object.freeze({ blockHash: normalizeBytes32(blockHash, "block hash"), requireCanonical: true });
}

function wireBlockTag(tag) {
  if (typeof tag === "bigint" || typeof tag === "number") return toHexQuantity(tag);
  if (tag && typeof tag === "object") return { ...blockHashTag(tag.blockHash) };
  return String(tag);
}

function parseBlock(blk, from) {
  if (!blk || typeof blk !== "object" || typeof blk.number !== "string" || typeof blk.timestamp !== "string") {
    throw new Error(`MALFORMED_BLOCK_RESPONSE from ${from}`);
  }
  return {
    ...blk,
    number: hexToBigInt(blk.number, { maxBits: 64 }),
    timestamp: hexToBigInt(blk.timestamp, { maxBits: 64 }),
    baseFeePerGas: blk.baseFeePerGas != null ? hexToBigInt(blk.baseFeePerGas, { maxBits: 256 }) : null,
    gasLimit: blk.gasLimit != null ? hexToBigInt(blk.gasLimit, { maxBits: 64 }) : null,
  };
}

/** The head a scan is pinned to must be a mined block with a hash (a node always returns one for `latest`). */
function scanHead(block, from) {
  if (!block || typeof block !== "object" || typeof block.number !== "bigint" || typeof block.timestamp !== "bigint" || !isValidBytes32(block.hash)) {
    throw new Error(`MALFORMED_BLOCK_RESPONSE: head block without a number, timestamp or hash from ${from}`);
  }
  if (block.parentHash != null && !isValidBytes32(block.parentHash)) {
    throw new Error(`MALFORMED_BLOCK_RESPONSE: head block parentHash is not 32 bytes from ${from}`);
  }
  return { ...block, hash: block.hash.toLowerCase(), ...(block.parentHash != null ? { parentHash: block.parentHash.toLowerCase() } : {}) };
}

function attestationError(detail, from) {
  const err = new Error(`MULTICALL_ATTESTATION_FAILED: ${detail} (batch from ${from} refused as a whole)`);
  err.attestationFailed = true;
  return err;
}

/**
 * The three attestation reads prepended to a scan batch (`multicall` is the contract the batch is sent to: the reads
 * are its own views). Refuses, before anything is sent, a chain whose Multicall3 cannot attest the parent hash or a
 * head without a parent hash: such a batch could not be told apart from one served by another chain or block.
 */
function attestationCalls(chainId, block, multicall) {
  const semantics = MULTICALL3_ATTESTATION_EXCEPTIONS.get(chainId);
  if (semantics?.parentHash === "UNRELIABLE") {
    throw refusal("MULTICALL_ATTESTATION_UNSUPPORTED", `chain ${chainId}: Multicall3 blockhash() is not the chain's parent hash, so a scan batch cannot be attested`);
  }
  if (!isValidBytes32(block.parentHash)) {
    throw refusal("MULTICALL_ATTESTATION_UNSUPPORTED", `scan head ${block.number} has no parentHash to attest against`);
  }
  return [
    { target: multicall, allowFailure: false, callData: MULTICALL3_GET_CHAIN_ID_SELECTOR },
    { target: multicall, allowFailure: false, callData: MULTICALL3_GET_BLOCK_NUMBER_SELECTOR },
    { target: multicall, allowFailure: false, callData: MULTICALL3_GET_LAST_BLOCK_HASH_SELECTOR },
  ];
}

/**
 * Check the attestation results of one batch: the chain id, block number and parent hash the batch was EXECUTED at must
 * be the scan's (chain id from configuration, block number and parent hash from the head the scan pinned). The block
 * number is skipped only on an allowlisted chain (`MULTICALL3_ATTESTATION_EXCEPTIONS`). Throws on any mismatch.
 */
function attestBatch(results, { chainId, block, from }) {
  const [rChain, rNumber, rParent] = results;
  if (!rChain?.success || !rNumber?.success || !rParent?.success) throw attestationError("an attestation read failed", from);
  let chain;
  let number;
  let parent;
  try {
    chain = decodeUint256At(rChain.returnData, 0);
    number = decodeUint256At(rNumber.returnData, 0);
    parent = decodeBytes32At(rParent.returnData, 0).toLowerCase();
  } catch (err) {
    throw attestationError(`malformed attestation (${errText(err, 80)})`, from);
  }
  if (chain !== chainId) {
    const err = attestationError(`batch executed on chain ${chain}, scan expects chain ${chainId}`, from);
    err.chainMismatch = true;
    throw err;
  }
  if (MULTICALL3_ATTESTATION_EXCEPTIONS.get(chainId)?.blockNumber !== "PARENT_CHAIN" && number !== block.number) {
    throw attestationError(`batch executed at block ${number}, scan head is block ${block.number}`, from);
  }
  if (parent !== block.parentHash) {
    throw attestationError(`batch executed on parent ${parent}, scan head's parent is ${block.parentHash}`, from);
  }
}

/** Typed eth_* helpers over one `call(method, params)` function (no routing, no verification). */
function attachEvmHelpers(baseRpc) {
  async function eth_chainId() {
    const raw = await baseRpc.call("eth_chainId", []);
    return hexToBigInt(raw, { maxBits: 64 });
  }

  async function eth_blockNumber() {
    const raw = await baseRpc.call("eth_blockNumber", []);
    return hexToBigInt(raw, { maxBits: 64 });
  }

  async function eth_getBlockByNumber(blockTag = "latest", fullTx = false) {
    return parseBlock(await baseRpc.call("eth_getBlockByNumber", [wireBlockTag(blockTag), Boolean(fullTx)]), baseRpc.redacted);
  }

  async function eth_call(tx, blockTag = "latest") {
    if (!tx || typeof tx !== "object" || !isValidAddress(tx.to)) {
      throw new RangeError("eth_call requires tx.to to be a valid EVM address");
    }
    const cleanTx = { to: normalizeAddress(tx.to), data: `0x${normalizeHexBytes(tx.data || "0x", "tx.data")}` };
    if (tx.from != null) cleanTx.from = normalizeAddress(tx.from, "tx.from");
    if (tx.gas != null) cleanTx.gas = typeof tx.gas === "string" ? tx.gas : toHexQuantity(tx.gas);
    if (tx.value != null) cleanTx.value = typeof tx.value === "string" ? tx.value : toHexQuantity(tx.value);
    const raw = await baseRpc.call("eth_call", [cleanTx, wireBlockTag(blockTag)]);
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
    const raw = await baseRpc.call("eth_estimateGas", blockTag ? [cleanTx, wireBlockTag(blockTag)] : [cleanTx]);
    const gas = hexToBigInt(raw, { maxBits: 64 });
    if (gas === 0n) throw new Error("MALFORMED_ESTIMATE_GAS_ZERO");
    return gas;
  }

  async function eth_getCode(address, blockTag = "latest") {
    const addr = normalizeAddress(address);
    const raw = await baseRpc.call("eth_getCode", [addr, wireBlockTag(blockTag)]);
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

  return Object.assign(baseRpc, { eth_chainId, eth_blockNumber, eth_getBlockByNumber, eth_call, eth_estimateGas, eth_getCode, multicall3 });
}

/**
 * One endpoint: JSON-RPC 2.0 over `fetch`, nothing else (internal; `makeEvmRpc` / `makeFailoverEvmRpc` decide what may
 * be sent to it). Retries transient network errors and 429 / -32005 rate limits; redacts the URL in every error.
 */
function makeEndpoint(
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
      return { parsed, httpDateS: httpDateSOf(res) };
    }
    throw transportError(`RPC retries exhausted (${redacted})`, { network: true });
  }

  /** `call`, plus the HTTP `Date` of the response that answered it (null when absent or unparseable). */
  async function callMeta(method, params = []) {
    if (typeof method !== "string" || !method) throw new TypeError("RPC method required");
    const reqId = nextId++;
    const { parsed: out, httpDateS } = await post({ jsonrpc: "2.0", id: reqId, method, params });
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
    return { result: out.result, httpDateS };
  }

  const call = async (method, params = []) => (await callMeta(method, params)).result;

  return { call, callMeta, redacted };
}

/**
 * The HTTP `Date` of one response, in whole seconds, or null (no header, or one `Date.parse` cannot read). It is the
 * endpoint's own clock: `openScan` uses it only to REFUSE a head older than its age limit, never to admit one.
 */
function httpDateSOf(res) {
  let raw = null;
  try {
    const h = res?.headers;
    if (h && typeof h.get === "function") raw = h.get("date");
    else if (h && typeof h === "object") raw = h.date ?? h.Date ?? null;
  } catch {
    raw = null;
  }
  if (typeof raw !== "string" || !raw.trim()) return null;
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

/**
 * A deterministic answer about the transaction (a revert, out of gas, ...), as opposed to the endpoint failing or
 * refusing the pinned block. Only the latter sends the next scan to another endpoint.
 */
function isExecutionError(err) {
  if (!err?.rpcError) return false;
  if (err.code === 3 || (typeof err.data === "string" && err.data.length > 2)) return true;
  return /revert|out of gas|gas required exceeds|exceeds (block )?gas limit|insufficient funds|invalid opcode|invalid jump|stack (under|over)flow/i.test(String(err.message));
}

function isEndpointFault(err) {
  if (!err || err.refused) return false;
  if (err.transport || err.attestationFailed) return true;
  if (err.rpcError) return !isExecutionError(err);
  return /^(MALFORMED_|MULTICALL3_LENGTH_MISMATCH)/.test(String(err.message));
}

/**
 * One scan: a verified chain id, one head block and one endpoint (`reader`: the typed helpers of that endpoint). Every
 * read is pinned to the head's hash; a caller may name no other block. `eth_chainId` / `eth_blockNumber` /
 * `eth_getBlockByNumber("latest")` are answered from the verified head; `eth_gasPrice` cannot be pinned and is refused.
 */
function makeScan(reader, { chainId, block, endpoint, nowS = null, onReadError = null, onStaleHead = null, attest = false, headEvidence = null, onAttested = null, onWithholdEvidence = null, onAnchorVerdict = null }) {
  // set by openScan when the endpoint's `Date` or the monotonic anchor puts this head in the future: its attested
  // batches then never raise the chain's floor or anchor (a lying or forked endpoint cannot idle an honest one)
  let evidenceWithheld = false;
  const blockTag = blockHashTag(block.hash);
  const pin = (tag, what) => {
    if (tag == null || tag === "latest" || tag === blockTag) return blockTag;
    if (typeof tag === "object" && String(tag.blockHash).toLowerCase() === blockTag.blockHash) return blockTag;
    throw refusal("SCAN_PIN_VIOLATION", `${what} at a block other than this scan's head ${blockTag.blockHash}`);
  };
  // A failed attestation poisons the scan: nothing more is read through it (the next scan starts on another endpoint).
  let attestFailure = null;
  let attested = false;
  const read = (fn) => {
    let p;
    try {
      if (attestFailure) throw refusal("SCAN_ATTESTATION_FAILED", `an earlier batch of this scan failed its attestation: ${errText(attestFailure, 160)}`);
      p = Promise.resolve(fn());
    } catch (err) {
      p = Promise.reject(err);
    }
    if (onReadError) p.catch(onReadError);
    return p;
  };
  /**
   * A Multicall3 batch of an attested scan carries its own attestation as its first three calls (`getChainId`,
   * `getBlockNumber`, `getLastBlockHash`): the same eth_call, so the same backend and execution context answer them as
   * the data, at zero extra round trips. A batch whose attestation fails is refused whole; the caller sees only its own
   * results, in its own order.
   */
  const attestedMulticall = async (calls, opts, at, provisional = false) => {
    const target = normalizeAddress(opts.multicallAddress ?? MULTICALL3_ADDRESS, "multicall3");
    const head = attestationCalls(chainId, block, target);
    const res = await reader.multicall3([...head, ...calls], { ...opts, blockTag: at });
    try {
      attestBatch(res.slice(0, head.length), { chainId, block, from: endpoint });
    } catch (err) {
      attestFailure ??= err;
      throw err;
    }
    // the head is now evidence for later scans of this chain (floor + anchor); `provisional`: the slow-clock batch of a
    // head only the wall clock refused (see recordAttestedHead)
    if (!attested && !evidenceWithheld) onAttested?.({ provisional });
    attested = true;
    return res.slice(head.length);
  };
  return {
    chainId,
    block,
    blockTag,
    endpoint,
    redacted: endpoint,
    nowS,
    attests: attest,
    /** true once a batch of this scan passed its in-batch attestation */
    get attested() {
      return attested;
    },
    /** What this process already knew about the chain's head when this scan opened (see `makeFailoverEvmRpc`). */
    headEvidence,
    /**
     * One Multicall3 batch carrying only the three attestation reads (attested scans only): lets a head the wall clock
     * refused as FUTURE_BLOCK_TIMESTAMP still raise the chain's floor and anchor. Never makes the scan usable.
     */
    ...(attest ? { attestHead: () => read(() => attestedMulticall([], {}, blockTag, true)) } : {}),
    reportStaleHead: () => onStaleHead?.(),
    /**
     * openScan's verdict: was this head refused by the monotonic anchor ALONE (`blocked`: { reason, leadS, ageS }) or
     * not (null)? Returns the chain's record ({ ..., sinceMs, lastMs }: since when, by this client's wall clock), or
     * null; undefined when no client keeps one.
     */
    reportAnchorVerdict: (blocked) => (onAnchorVerdict ? onAnchorVerdict(blocked) : undefined),
    /** This head never raises the chain's floor or anchor (see openScan); one-way. */
    withholdEvidence: () => {
      evidenceWithheld = true;
      onWithholdEvidence?.();
    },
    get evidenceWithheld() {
      return evidenceWithheld;
    },
    eth_chainId: async () => chainId,
    verifyChainId: async (expected) => {
      if (BigInt(expected) !== chainId) throw chainMismatch(BigInt(expected), chainId, endpoint);
      return chainId;
    },
    eth_blockNumber: async () => block.number,
    eth_getBlockByNumber: async (tag = "latest") => {
      pin(tag, "eth_getBlockByNumber");
      return { ...block };
    },
    eth_gasPrice: async () => {
      throw refusal("UNPINNED_READ_REFUSED", "eth_gasPrice cannot be pinned to the scan block");
    },
    eth_call: async (tx, tag) => {
      const at = pin(tag, "eth_call");
      return read(() => reader.eth_call(tx, at));
    },
    eth_estimateGas: async (tx, tag) => {
      const at = pin(tag, "eth_estimateGas");
      return read(() => reader.eth_estimateGas(tx, at));
    },
    eth_getCode: async (address, tag) => {
      const at = pin(tag, "eth_getCode");
      return read(() => reader.eth_getCode(address, at));
    },
    multicall3: async (calls, opts = {}) => {
      const at = pin(opts.blockTag, "multicall3");
      if (attest && Array.isArray(calls) && calls.length > 0) return read(() => attestedMulticall(calls, opts, at));
      return read(() => reader.multicall3(calls, { ...opts, blockTag: at }));
    },
    call: async (method, params = []) => {
      assertReadMethod(method);
      if (method === "eth_chainId") return toHexQuantity(chainId);
      if (method === "eth_blockNumber") return toHexQuantity(block.number);
      if (typeof reader.call !== "function") throw refusal("RPC_METHOD_REFUSED", `${method} has no raw transport on this client`);
      const at = RPC_READ_METHODS.get(method);
      const wire = Array.isArray(params) ? [...params] : [];
      if (at !== null) {
        if (wire.length < at) throw new RangeError(`${method} needs ${at} parameter(s) before its block`);
        wire[at] = { ...pin(wire[at], method) };
      }
      return read(() => reader.call(method, wire));
    },
  };
}

/**
 * Open a scan on `rpc` for `expectedChainId`: chain-id check and head block in one round trip, then every read through
 * the returned scan is served by that one endpoint at that one block hash. `rpc` is a client of this module
 * (`beginScan`) or any single-endpoint object with `verifyChainId` + `eth_getBlockByNumber` + the read helpers.
 *
 * Head freshness is judged once, for every scanner alike; a scanner must skip every item of a scan whose `staleReason`
 * is not null. Every source below may only REFUSE a head; none can admit one another source refused:
 *   - HEAD_REGRESSED: the head is more than `HEAD_REORG_TOLERANCE_BLOCKS` below the highest attested head this process
 *     has seen on the chain (whichever endpoint served either).
 *   - STALE_HEAD: older than `maxHeadAgeS` on the monotonic anchor (the freshest attested head's `timestamp − monotonic
 *     now`, decayed by `MONOTONIC_DRIFT_PER_S`): catches a stale head while this PC's wall clock is wrong, once one fresh
 *     head was attested.
 *   - FUTURE_HEAD_ANCHOR: the head leads the anchor (drifted toward newer heads) by more than `anchorFutureLeadS`.
 *   Review r6: the anchor never refuses ALONE against contrary evidence. A head a second chain-verified host
 *   corroborates, or whose own response `Date` says it is current with this PC's wall clock agreeing, is not
 *   FUTURE_HEAD_ANCHOR; one its own current `Date` (wall clock agreeing) vouches for is not STALE_HEAD; the client
 *   resets the anchor to that head once attested (`headEvidence.anchorFutureOverride` / `anchorStaleOverride`). A
 *   head refused by the anchor alone is reported (`anchorBlocked`: reason, lead / age, `sinceMs`) so the caller can
 *   surface it; so is a HEAD_REGRESSED head every clock calls current (review r7: a poisoned floor is never silent).
 *   - STALE_HEAD_HTTP_DATE / FUTURE_HEAD_HTTP_DATE: older than `maxHeadAgeS`, or more than `FUTURE_SKEW_S` ahead,
 *     against the `Date` header of the response that carried the head (per response; absent -> nothing).
 *   - STALE_BLOCK_TELEMETRY / FUTURE_BLOCK_TIMESTAMP: older than `maxHeadAgeS`, or more than `FUTURE_SKEW_S` ahead, on
 *     the wall clock (`nowS` when given, else the client's own).
 * With no evidence at all (a cold start on one endpoint without a `Date` header) the wall clock is the only judge.
 * A head the endpoint's `Date` or the anchor puts in the future never becomes evidence (its batches never raise the
 * chain's floor or anchor). A head ONLY the wall clock refuses as FUTURE_BLOCK_TIMESTAMP still gets one
 * attestation-only batch (this PC's clock may be slow), so it can serve later scans as evidence. A head without `baseFeePerGas` is refused (the fee would have to
 * come from `eth_gasPrice`, which cannot be pinned) unless `requireBaseFee` is false.
 */
export async function openScan(rpc, { expectedChainId, nowS = null, maxHeadAgeS = 30, requireBaseFee = true } = {}) {
  if (!rpc) throw new TypeError("openScan requires an rpc client");
  if (expectedChainId == null) throw refusal("RPC_CHAIN_UNBOUND", "a scan needs the chain id it expects");
  const want = BigInt(expectedChainId);
  let scan;
  if (typeof rpc.beginScan === "function") {
    scan = await rpc.beginScan({ expectedChainId: want, maxHeadAgeS });
  } else {
    const [, head] = await allInOrder([rpc.verifyChainId(want), rpc.eth_getBlockByNumber("latest", false)]);
    // a scan handed in as `rpc` keeps its own clock and head evidence (and its reads keep its pin and attestation: they
    // go through it)
    scan = makeScan(rpc, {
      chainId: want, block: scanHead(head, rpc.redacted ?? "rpc"), endpoint: rpc.redacted ?? "rpc", nowS: rpc.nowS ?? null, headEvidence: rpc.headEvidence ?? null,
      // routing and evidence belong to the wrapped scan: a stale head reported here re-routes ITS client's next scan,
      // and a head refused as future here never becomes evidence through the wrapped scan's attested batches
      onStaleHead: () => rpc.reportStaleHead?.(),
      onWithholdEvidence: () => rpc.withholdEvidence?.(),
      // the anchor-blocked record belongs to the scan that opened the head (its own age limit): a wrapping scanner with
      // another age limit never overwrites it
    });
  }
  if (requireBaseFee && typeof scan.block.baseFeePerGas !== "bigint") {
    throw new Error(`HEAD_BASE_FEE_MISSING: head block ${scan.block.number} from ${scan.endpoint} has no baseFeePerGas (eth_gasPrice is not read: it cannot be pinned to the scan block)`);
  }
  const clock = nowS != null ? nowS : scan.nowS;
  const clockS = clock == null ? null : Math.floor(Number(typeof clock === "function" ? clock() : clock));
  const maxAge = Number(maxHeadAgeS);
  const ts = Number(scan.block.timestamp);
  let headAgeS = null;
  let clockReason = null;
  if (clockS !== null) {
    if (!Number.isFinite(clockS)) throw new RangeError("openScan nowS must be a finite number of seconds");
    headAgeS = clockS - ts;
    if (headAgeS < -FUTURE_SKEW_S) clockReason = "FUTURE_BLOCK_TIMESTAMP";
    else if (headAgeS > maxAge) clockReason = "STALE_BLOCK_TELEMETRY";
  }
  const ev = scan.headEvidence ?? null;
  const anchorAgeS = ev && Number.isFinite(ev.anchorAgeS) ? ev.anchorAgeS : null;
  const anchorLeadS = ev && Number.isFinite(ev.anchorLeadS) ? ev.anchorLeadS : null;
  const httpDateAgeS = ev && Number.isFinite(ev.httpDateS) ? ev.httpDateS - ts : null;
  // The clocks independent of this PC's wall clock: the endpoint's own `Date` and the monotonic anchor. A head either
  // of them puts in the future never becomes evidence (never raises the chain's floor or anchor), whatever is reported.
  // Review r6 P1-2: the anchor's own verdict stands only when nothing contradicts it: a head its own current `Date` or
  // a second host corroborates is not "future" by the anchor (`anchorFutureOverride`), and a head its own current
  // `Date` vouches for is not "stale" by it (`anchorStaleOverride`); the client then resets the anchor to that head.
  const httpDateFuture = httpDateAgeS !== null && httpDateAgeS < -FUTURE_SKEW_S;
  // W68 review r2: more than FUTURE_SKEW_S ahead of a distinct provider's own sound Date (`witnessDateFuture`, see
  // makeFailoverEvmRpc). It only adds a refusal (FUTURE_HEAD_HTTP_DATE) and never moves the evidence: a head every other
  // check admits is still attested (provisional evidence) exactly where e45980b2 recorded it, so a hostile witness that
  // refuses honest heads cannot freeze the floor and anchor and let a later fork or stale head through.
  const witnessFuture = ev?.witnessDateFuture === true;
  const anchorFutureRaw = anchorLeadS !== null && anchorLeadS > anchorFutureLeadS(maxAge);
  const anchorStaleRaw = anchorAgeS !== null && anchorAgeS > maxAge;
  const anchorFuture = anchorFutureRaw && !ev?.anchorFutureOverride;
  const anchorStale = anchorStaleRaw && !ev?.anchorStaleOverride;
  let staleReason = null;
  if (ev?.regressed === true) staleReason = "HEAD_REGRESSED";
  else if (anchorStale) staleReason = "STALE_HEAD";
  else if (anchorFuture) staleReason = "FUTURE_HEAD_ANCHOR";
  else if (httpDateAgeS !== null && httpDateAgeS > maxAge) staleReason = "STALE_HEAD_HTTP_DATE";
  else if (httpDateFuture) staleReason = "FUTURE_HEAD_HTTP_DATE";
  else staleReason = clockReason;
  // the verdict without the witness Date: what the evidence follows
  const evidenceReason = staleReason;
  if (staleReason === null && witnessFuture) staleReason = "FUTURE_HEAD_HTTP_DATE";
  // Evidence comes only from a head this scan admits, or one only the wall clock refused as future (below). A refused
  // head read by a caller that does not check `staleReason` (e.g. Sky auction discovery) never moves the evidence: a
  // stale head would set the anchor low (fresh heads would then look "future"), a future one would set floor and
  // anchor high (honest heads would then look regressed / stale).
  // Review r7 P1-2a: a head the wall clock refuses as future while the anchor's RAW verdict also called it future (an
  // override, e.g. corroborating hosts, cleared only the anchor's verdict) is two clocks against it: never evidence,
  // never attested, never an anchor reset (a one-cycle glitch of two endpoints to a forked head would otherwise poison
  // the chain's floor and anchor for the life of the process).
  // relaxed only by a CORROBORATED skew above FUTURE_SKEW_S (a null skew is not a licence: review r9c P1)
  const anchorWallValid = Boolean(ev && !(Number.isFinite(ev.anchorWallSkewS) && ev.anchorWallSkewS > FUTURE_SKEW_S));
  const wallAndAnchorFuture =
    evidenceReason === "FUTURE_BLOCK_TIMESTAMP" &&
    (anchorFutureRaw || (anchorLeadS !== null && (anchorLeadS > FUTURE_SKEW_S || (anchorWallValid && anchorLeadS > 0))) ||
      // review r9d: a wall clock already measured within FUTURE_SKEW_S of an attested head (and not stepped backward since)
      // is not a slow clock, and a cold-start wall-future head disputed by a distinct wall-agreeing provider is two clocks too
      (ev !== null && ((Number.isFinite(ev.anchorWallSkewS) && ev.anchorWallSkewS <= FUTURE_SKEW_S) || ev.coldWallDisputed === true)));
  if (httpDateFuture || anchorFuture || wallAndAnchorFuture || (evidenceReason !== null && evidenceReason !== "FUTURE_BLOCK_TIMESTAMP")) scan.withholdEvidence?.();
  // only the WALL clock says "future" (Date and anchor do not): this PC's clock may be slow, so the head may still
  // become evidence through one attestation-only batch; so does a head only the witness Date refuses (above)
  const attestOnly = (evidenceReason === "FUTURE_BLOCK_TIMESTAMP" && !wallAndAnchorFuture) || (evidenceReason === null && witnessFuture);
  if (attestOnly && typeof scan.attestHead === "function" && !scan.attested) {
    // one batch, on a scan that is refused anyway: its failure only feeds routing (onReadError)
    await scan.attestHead().catch(() => {});
  }
  if (staleReason) scan.reportStaleHead?.(); // routing only: the next scan asks every endpoint for its head
  // Refused by the anchor ALONE (neither the endpoint's `Date` nor the wall clock refuses this head): kept per chain,
  // with since when, so a caller can surface it (keeper_runner: headEvidence.anchorBlocked, unhealthy status) and an
  // anchor wedge is never silent.
  const httpDateReason = (httpDateAgeS !== null && (httpDateAgeS > maxAge || httpDateFuture)) || witnessFuture;
  // Review r7 P1-2b: HEAD_REGRESSED with every clock agreeing the head is current is the same kind of wedge (a floor
  // poisoned by a future head refuses every honest head for the life of the process): surfaced the same way, so the
  // status goes unhealthy, heartbeat_ms freezes and the supervisor's deadman restart clears the in-memory evidence.
  const anchorOnly = (staleReason === "STALE_HEAD" || staleReason === "FUTURE_HEAD_ANCHOR" || staleReason === "HEAD_REGRESSED") && !httpDateReason && clockReason === null;
  const verdict = anchorOnly ? { reason: staleReason, leadS: anchorLeadS, ageS: anchorAgeS } : null;
  const kept = typeof scan.reportAnchorVerdict === "function" ? scan.reportAnchorVerdict(verdict) : undefined;
  const anchorBlocked = verdict ? (kept && typeof kept === "object" ? kept : { ...verdict, sinceMs: null, lastMs: null }) : null;
  return Object.assign(scan, { clockS, headAgeS, staleReason, anchorAgeS, anchorLeadS, httpDateAgeS, anchorBlocked });
}

/** A head more than this many seconds ahead of a clock (wall clock, endpoint `Date`) is in the future. */
export const FUTURE_SKEW_S = 15;

/**
 * How far a head may lead the monotonic anchor before the anchor calls it "future": the anchor is the timestamp of an
 * attested head that was itself up to `maxAgeS` old when it was attested (an admitted scan's age limit), so a fresh
 * head legitimately leads it by up to `maxAgeS`; beyond that plus `FUTURE_SKEW_S` the head is ahead of real time.
 */
export function anchorFutureLeadS(maxAgeS = 30) {
  const m = Number(maxAgeS);
  return (Number.isFinite(m) && m > 0 ? m : 30) + FUTURE_SKEW_S;
}

/**
 * A price read on-chain (`priceBlockHash`: the block of the scan it was read in) applies only to state of the SAME block:
 * a scanner handed a price from another scan refuses the whole scan. null = not an on-chain read (an operator's static
 * override, or a direct caller that prices nothing on-chain), nothing to compare.
 */
export function assertPriceOnScanBlock(scan, priceBlockHash, label = "ETH/USD") {
  if (priceBlockHash == null) return;
  const want = isValidBytes32(priceBlockHash) ? priceBlockHash.toLowerCase() : null;
  if (want === null || want !== String(scan?.block?.hash ?? "").toLowerCase()) {
    throw refusal("PRICE_BLOCK_MISMATCH", `${label} was read at block ${redactUrl(String(priceBlockHash)).slice(0, 66)}, this scan is pinned to ${scan?.block?.hash}`);
  }
}

/**
 * (chain id, URL list) -> routing memory (see `makeFailoverEvmRpc`), kept for the process lifetime. It holds no trust.
 * Keyed by the chain id too: clients of two chains over the same URL list never share which endpoint is active, dead or
 * on the wrong chain (what is "wrong" depends on the chain asked for).
 */
const FAILOVER_HEALTH = new Map();

/** The routing-memory key of a client: its chain id and its URL list. */
export function failoverHealthKey(expectedChainId, urls) {
  return `chain:${expectedChainId == null ? "unbound" : BigInt(expectedChainId).toString()}\n${urls.join("\n")}`;
}

/**
 * Multi-label public suffixes under which the registrable domain is THREE labels (built in: no network, no PSL
 * download). Any other host's registrable domain is its last two labels. A suffix missing here only merges more
 * hosts into one provider (fewer witnesses: fail-closed), never splits one provider into two.
 */
const MULTI_LABEL_PUBLIC_SUFFIXES = new Set([
  "co.uk", "org.uk", "ac.uk", "gov.uk", "ltd.uk", "plc.uk", "me.uk", "net.uk",
  "com.au", "net.au", "org.au", "edu.au", "gov.au", "id.au", "asn.au",
  "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp", "ad.jp", "ed.jp", "gr.jp", "lg.jp",
  "co.nz", "net.nz", "org.nz", "ac.nz", "govt.nz",
  "co.kr", "or.kr", "ne.kr", "re.kr", "ac.kr", "go.kr",
  "co.in", "net.in", "org.in", "firm.in", "gen.in", "ind.in", "ac.in",
  "com.br", "net.br", "org.br", "com.cn", "net.cn", "org.cn", "com.hk", "net.hk", "org.hk",
  "com.sg", "net.sg", "org.sg", "edu.sg", "com.tw", "net.tw", "org.tw", "co.za", "org.za", "net.za",
  "com.mx", "com.ar", "com.tr", "net.tr", "org.tr", "co.id", "or.id", "web.id", "com.my", "net.my",
  "co.il", "org.il", "com.ua", "co.th", "in.th", "com.vn", "com.ph", "com.pk", "com.ng", "co.ke",
  "com.eg", "com.sa", "com.co", "com.pe", "com.ec", "co.ve", "com.uy", "com.py", "com.bo", "co.cr",
]);

/** RFC 2606 / RFC 6761 names: never a real provider (offline fixtures), so each full hostname stays its own witness. */
const RESERVED_TLDS = new Set(["invalid", "test", "example", "localhost", "local"]);
const RESERVED_SECOND_LEVEL = new Set(["example.com", "example.net", "example.org"]);

/**
 * Provider identity of an RPC URL (PR #731 review r7 P1-1): the registrable domain (eTLD+1, with the small built-in
 * multi-label suffix list above), lower-cased, so two subdomains of ONE provider (a.base.quiknode.pro and
 * b.base.quiknode.pro; eth-mainnet.g.alchemy.com and eth-us-east.g.alchemy.com; rpc.ankr.com and premium.ankr.com) are
 * one witness. An IP literal is its own identity; an RFC 2606 / 6761 reserved name (`.invalid`, `.test`, `.example`,
 * `localhost`, example.com/net/org) keeps its full hostname. null for an unparseable URL.
 * Offline residual: two registrable domains served by ONE provider (a cross-domain CNAME, a shared load balancer, a
 * white-label reseller) still count as two witnesses; nothing offline can see that.
 */
export function rpcProviderKey(url) {
  let host;
  try {
    host = new URL(String(url)).hostname.toLowerCase();
  } catch {
    return null;
  }
  host = host.replace(/\.+$/, "");
  if (!host) return null;
  if (host.startsWith("[") || /^\d{1,3}(\.\d{1,3}){3}$/.test(host)) return host; // IPv6 / IPv4 literal
  const labels = host.split(".");
  if (labels.length <= 2) return host;
  if (RESERVED_TLDS.has(labels.at(-1)) || RESERVED_SECOND_LEVEL.has(labels.slice(-2).join("."))) return host;
  const take = MULTI_LABEL_PUBLIC_SUFFIXES.has(labels.slice(-2).join(".")) ? 3 : 2;
  return labels.slice(-take).join(".");
}

/** A verified endpoint this many blocks behind the freshest verified head is still preferred by configured order. */
const PREFERRED_MAX_LAG_BLOCKS = 1n;

/** A head this many blocks below the highest attested head of its chain is a reorg, not a regression. */
export const HEAD_REORG_TOLERANCE_BLOCKS = 2n;

/**
 * How fast the monotonic anchor decays (seconds per second of monotonic time): this PC's monotonic clock may run at a
 * slightly different rate than the chain's (crystal drift is tens of ppm; 1,000 ppm leaves a wide margin). After one
 * day without a fresher attested head the anchor admits heads up to 86 s older than it otherwise would.
 */
export const MONOTONIC_DRIFT_PER_S = 0.001;

/**
 * Shortest interval between two blocks of an honest chain, per chain id (seconds). A lower bound used only to judge
 * whether two heads can be blocks of ONE chain (`headsOnOneChain`). Ethereum and its testnets: 12 s slots (a missed
 * slot only widens the gap). OP-stack Base / Optimism and their testnets: 2 s. On a chain not listed the plausibility
 * checks are off: its head evidence behaves exactly as without them. The client option `minBlockTimeS` sets a bound
 * (on a listed chain only a SMALLER one: a larger bound would make honest heads of one chain look like two chains).
 */
export const CHAIN_MIN_BLOCK_TIME_S = Object.freeze(new Map([
  [1n, 12], [11155111n, 12], [17000n, 12], [560048n, 12],
  [8453n, 2], [84532n, 2], [10n, 2], [11155420n, 2],
]));

/** Timestamp slack of `headsOnOneChain` beyond one block time (whole-second timestamps; a fork's unaligned clock). */
export const HEAD_CHAIN_TS_SLACK_S = 2;

/**
 * Can heads `a` and `b` ({ number, timestamp }) both be blocks of one honest chain whose blocks are at least
 * `minBlockTimeS` apart? Their numbers must not advance faster than their timestamps allow (one block time plus
 * HEAD_CHAIN_TS_SLACK_S of slack), timestamps never run backwards as the number grows (consensus: a child's timestamp is
 * never below its parent's), and one number carries one time (within HEAD_CHAIN_TS_SLACK_S: a reorg sibling of a slot /
 * sequencer chain keeps its slot's time). Pure: the chain's own clock only, never this PC's (a monotonic clock stops
 * during suspend). A missing or non-positive bound answers true (nothing is judged).
 */
export function headsOnOneChain(a, b, minBlockTimeS) {
  const m = Number(minBlockTimeS);
  if (!(Number.isFinite(m) && m > 0)) return true;
  const na = BigInt(a.number);
  const nb = BigInt(b.number);
  const [hi, lo] = na >= nb ? [a, b] : [b, a];
  const dn = Number(na >= nb ? na - nb : nb - na);
  const dts = Number(hi.timestamp) - Number(lo.timestamp);
  if (!Number.isFinite(dts)) return false;
  if (dn === 0) return Math.abs(dts) <= HEAD_CHAIN_TS_SLACK_S;
  return dts >= 0 && dn * m <= dts + m + HEAD_CHAIN_TS_SLACK_S;
}

/**
 * The plausibility bound of chain `chainId`: the table's, or the client's `minBlockTimeS` when given (on a listed chain
 * never above the table's: a too-large bound would call two honest heads of one chain two chains); null if none.
 */
function minBlockTimeOf(chainId, override) {
  const table = CHAIN_MIN_BLOCK_TIME_S.get(BigInt(chainId)) ?? null;
  if (override == null) return table;
  return table === null ? override : Math.min(override, table);
}

/**
 * Per-chain head evidence (in `FAILOVER_HEALTH` under `headEvidenceKey(chainId)`, shared by every client of that chain
 * whatever its URL list): the highest attested block number and the monotonic anchor. Raised only by heads that passed
 * an in-batch attestation; never lowered while the process lives (except by an anchor reset, as before).
 *
 * Two layers (W68 head plausibility, docs/pending/keepers_head_plausibility.md):
 *   - `base`: evidence from heads a scan admitted ({ maxNumber, anchorOffsetS, anchorMonoS });
 *   - `prov.heads`: up to PROVISIONAL_HEADS_KEPT heads only the wall clock (or a witness `Date`) refused (openScan's
 *     attestation-only batch) on a chain with a plausibility bound, each { number, timestamp, offsetS, monoS, floor,
 *     anchor } (`floor` / `anchor`: whether it counts as one; an anchor reset voids provisional anchors).
 * `maxNumber` / `anchorOffsetS` / `anchorMonoS` are always both layers combined, and every check reads them: it refuses
 * exactly what one layer would. A confirmed head folds every provisional head on its chain (`headsOnOneChain`) into
 * `base`. A provisional head is never removed: one scan whose own corroboration shows it cannot be a block of the
 * scanned chain, or is ahead of real time, leaves it out of THAT scan's verdicts only (see makeFailoverEvmRpc).
 */
export function headEvidenceKey(chainId) {
  return `head-evidence:chain:${BigInt(chainId).toString()}`;
}

/** Provisional heads kept per chain: the highest number and the highest anchors (older ones add nothing). */
export const PROVISIONAL_HEADS_KEPT = 4;

/** Larger key = the higher anchor at every later monotonic time (both decay at MONOTONIC_DRIFT_PER_S). */
const anchorKey = (a) => a.offsetS + MONOTONIC_DRIFT_PER_S * a.monoS;

/** `base` combined with provisional `heads`: { maxNumber, anchorOffsetS, anchorMonoS } (floor max, higher anchor). */
function combineLayers(base, heads) {
  let maxNumber = base.maxNumber;
  let top = base.anchorOffsetS === null ? null : { offsetS: base.anchorOffsetS, monoS: base.anchorMonoS };
  for (const p of heads) {
    if (p.floor && (maxNumber === null || p.number > maxNumber)) maxNumber = p.number;
    if (p.anchor && (top === null || anchorKey(p) > anchorKey(top))) top = p;
  }
  return { maxNumber, anchorOffsetS: top ? top.offsetS : null, anchorMonoS: top ? top.monoS : null };
}

/** Set the combined fields from the two layers (invariant: always equal to base combined with prov). */
function syncMergedEvidence(ev) {
  Object.assign(ev, combineLayers(ev.base, ev.prov.heads));
  if (ev.anchorOffsetS === null) {
    ev.anchorWallSkewS = null;
    ev.anchorWallMonoS = null;
  }
  if (ev.anchorWallSkewS === null || !ev.prov.heads.includes(ev.skewFrom)) ev.skewFrom = null;
}

function chainHeadEvidence(health, chainId) {
  const key = headEvidenceKey(chainId);
  const ev = health.get(key) ?? {};
  if (typeof ev.maxNumber !== "bigint") ev.maxNumber = null;
  if (!Number.isFinite(ev.anchorOffsetS) || !Number.isFinite(ev.anchorMonoS)) {
    ev.anchorOffsetS = null;
    ev.anchorMonoS = null;
    ev.anchorWallSkewS = null;
    ev.anchorWallMonoS = null;
  } else if (!Number.isFinite(ev.anchorWallSkewS) || !Number.isFinite(ev.anchorWallMonoS)) {
    ev.anchorWallSkewS = null;
    ev.anchorWallMonoS = null;
  }
  // the layers must combine to the fields every check reads; evidence written without them (an older record, a test)
  // is all base
  const merged = { maxNumber: ev.maxNumber, anchorOffsetS: ev.anchorOffsetS, anchorMonoS: ev.anchorMonoS };
  const layered = Boolean(ev.base && typeof ev.base === "object" && ev.prov && Array.isArray(ev.prov.heads));
  const combined = layered ? combineLayers(ev.base, ev.prov.heads) : null;
  if (!combined || combined.maxNumber !== merged.maxNumber || combined.anchorOffsetS !== merged.anchorOffsetS || combined.anchorMonoS !== merged.anchorMonoS) {
    ev.base = { ...merged };
    ev.prov = { heads: [] };
  }
  if (ev.anchorWallSkewS === null || !ev.prov.heads.includes(ev.skewFrom)) ev.skewFrom = null;
  health.set(key, ev);
  return ev;
}

/** The anchor (freshest attested `timestamp − monotonic now`) as of monotonic time `monoS`, decayed; null if none. */
function anchorAt(ev, monoS) {
  if (ev.anchorOffsetS === null) return null;
  return ev.anchorOffsetS - MONOTONIC_DRIFT_PER_S * Math.max(0, monoS - ev.anchorMonoS);
}

/** The anchor as of `monoS`, drifted the other way (toward newer heads): the bound a "future" verdict uses; null if none. */
function anchorUpAt(ev, monoS) {
  if (ev.anchorOffsetS === null) return null;
  return ev.anchorOffsetS + MONOTONIC_DRIFT_PER_S * Math.max(0, monoS - ev.anchorMonoS);
}

/**
 * Keep the provisional head with the highest number, the one that set the wall skew (`keep`: its skew stays disputable
 * with it) and the highest anchors, at most PROVISIONAL_HEADS_KEPT.
 */
function pruneProvisional(heads, keep = null) {
  if (heads.length <= PROVISIONAL_HEADS_KEPT) return heads;
  const floors = heads.filter((p) => p.floor);
  const top = floors.length ? floors.reduce((a, b) => (b.number > a.number ? b : a)) : null;
  const pinned = [...new Set([top, heads.includes(keep) ? keep : null].filter(Boolean))];
  const byAnchor = heads.filter((p) => !pinned.includes(p) && p.anchor).sort((a, b) => anchorKey(b) - anchorKey(a));
  return [...pinned, ...byAnchor.slice(0, PROVISIONAL_HEADS_KEPT - pinned.length)];
}

/**
 * Record an attested head. `provisional`: only the wall clock (or a witness `Date`) refused it (openScan's
 * attestation-only batch); on a chain with a plausibility bound (`minBlockTimeS`) it goes to `prov`, else to `base` as
 * before. Nothing is ever removed from the evidence (review r2 of fdffe8d8: a provisional head dropped for good stopped
 * masking e45980b2's weaker single-`Date` paths, which then admitted stale heads). `unconfirmed`: provisional heads this
 * head does not confirm (their time runs ahead of corroborated real time; see makeFailoverEvmRpc).
 */
function recordAttestedHead(ev, block, monoS, { reset = false, wallS = null, skewCorroborated = false, provisional = false, minBlockTimeS = null, unconfirmed = null } = {}) {
  const { base, prov } = ev;
  // (a reset never reaches a provisional head: every override needs the wall clock to agree with the head)
  const layered = provisional && !reset && Number(minBlockTimeS) > 0;
  const offset = Number(block.timestamp) - monoS;
  const anchor = anchorAt(ev, monoS);
  const head = { number: block.number, timestamp: Number(block.timestamp), offsetS: offset, monoS, floor: true, anchor: false };
  if (!layered && (base.maxNumber === null || block.number > base.maxNumber)) base.maxNumber = block.number;
  // reset: other evidence overrode the anchor's verdict on this head (see makeFailoverEvmRpc); the anchor restarts here
  const skew = Number.isFinite(wallS) ? Number(block.timestamp) - wallS : null;
  const recordableSkew = skew !== null && (skew <= FUTURE_SKEW_S || skewCorroborated);
  const setSkew = () => {
    ev.anchorWallSkewS = skew;
    ev.anchorWallMonoS = wallS - monoS;
    ev.skewFrom = layered ? head : null;
  };
  if (reset || anchor === null || offset > anchor) {
    if (layered) {
      head.anchor = true;
    } else {
      base.anchorOffsetS = offset;
      base.anchorMonoS = monoS;
      // the overridden history (provisional anchors included) is not trusted over the evidence that contradicted it
      if (reset) for (const p of prov.heads) p.anchor = false;
    }
    // a skew that RELAXES the wall-clock fork checks (> FUTURE_SKEW_S) is recorded only when a distinct provider agreed
    // on this head's time; a lone wall-future head (e.g. a cold-start fork) leaves the previous skew in place
    if (skew === null) {
      ev.anchorWallSkewS = null;
      ev.anchorWallMonoS = null;
      ev.skewFrom = null;
    } else if (recordableSkew) {
      setSkew();
    }
  } else {
    // each layer keeps its own sliding maximum under a higher anchor of the other one
    const baseAnchor = anchorAt({ anchorOffsetS: base.anchorOffsetS, anchorMonoS: base.anchorMonoS }, monoS);
    if (layered) head.anchor = true;
    else if (baseAnchor === null || offset > baseAnchor) {
      base.anchorOffsetS = offset;
      base.anchorMonoS = monoS;
    }
    // review r9c P1: a skew still unknown (lone cold-start head) is learned from the next recordable attested head
    if (ev.anchorWallSkewS === null && recordableSkew) setSkew();
  }
  if (layered) {
    prov.heads = pruneProvisional([...prov.heads, head], ev.skewFrom);
  } else if (Number(minBlockTimeS) > 0 && prov.heads.length) {
    // a confirmed head that reached a provisional head's number on its chain confirms it (the slow-PC-clock case:
    // nothing changes; until then a later scan may still be exempt from it - a fork ahead in time and number stays so)
    const confirmed = prov.heads.filter((p) => head.number >= p.number && headsOnOneChain(p, head, minBlockTimeS) && !(Array.isArray(unconfirmed) && unconfirmed.includes(p)));
    for (const p of confirmed) {
      if (p.floor && (base.maxNumber === null || p.number > base.maxNumber)) base.maxNumber = p.number;
      if (p.anchor && (base.anchorOffsetS === null || anchorKey(p) > anchorKey({ offsetS: base.anchorOffsetS, monoS: base.anchorMonoS }))) {
        base.anchorOffsetS = p.offsetS;
        base.anchorMonoS = p.monoS;
      }
    }
    prov.heads = prov.heads.filter((p) => !confirmed.includes(p));
  }
  syncMergedEvidence(ev);
}

/**
 * Keep (per chain) whether the latest scan was refused by the monotonic anchor ALONE: `blocked` = { reason, leadS,
 * ageS } or null. The first such scan sets `sinceMs` (this client's wall clock), later ones keep it; a scan the anchor
 * alone does not refuse clears it. Returns the record (a copy), or null.
 */
function noteAnchorBlocked(ev, blocked, nowMs) {
  if (!blocked) {
    ev.anchorBlocked = null;
    return null;
  }
  const sinceMs = ev.anchorBlocked && Number.isFinite(ev.anchorBlocked.sinceMs) ? ev.anchorBlocked.sinceMs : Math.floor(Number(nowMs));
  ev.anchorBlocked = { ...blocked, sinceMs, lastMs: Math.floor(Number(nowMs)) };
  return { ...ev.anchorBlocked };
}

/** Forget every remembered routing state (tests; an operator who swapped an endpoint restarts the process anyway). */
export function resetFailoverHealth() {
  FAILOVER_HEALTH.clear();
}

function routingState(health, key, count) {
  const coldStart = !health.has(key);
  const state = health.get(key) ?? {};
  state.active = Number.isInteger(state.active) && state.active >= 0 && state.active < count ? state.active : 0;
  // counts routing changes; a BigInt, so it stays exact however long the process lives
  state.epoch = typeof state.epoch === "bigint" ? state.epoch : Number.isFinite(state.epoch) ? BigInt(Math.trunc(state.epoch)) : 0n;
  // a cold start with more than one endpoint asks every endpoint for its head (one round trip, all in parallel)
  state.compare = coldStart ? count > 1 : state.compare === true;
  if (!Array.isArray(state.notices)) state.notices = [];
  if (!Array.isArray(state.endpoints) || state.endpoints.length !== count) {
    state.endpoints = Array.from({ length: count }, () => ({ penaltyUntil: 0, probeAt: 0, probing: false, warnedAt: -Infinity }));
  }
  health.set(key, state);
  return state;
}

/**
 * Chain-bound read client over one or more endpoints of ONE chain (`expectedChainId`, from configuration).
 *
 * Scans. `beginScan()` opens a scan (see `openScan`): the endpoint routing points at gets its chain-id check and head
 * read in one round trip, and that endpoint alone then serves the scan, pinned to the head's hash. Only while a scan
 * is being opened may another endpoint be tried (nothing has been read yet): one attempt each, the full per-endpoint
 * retry policy only when all of them fail. A scan's own reads keep the endpoint's retry policy but never move to
 * another endpoint.
 *
 * Direct reads (`rpc.eth_call(...)`, `rpc.eth_blockNumber()`, ...) are a scan too: the first one opens a step (chain
 * check + head), reads issued while that step still has a read in flight share it, and the next read after it went
 * idle opens a new step. So a direct read costs two round trips and is pinned like any other.
 *
 * Routing memory (`health`, shared by every client built for the same chain id over the same URL list; keeper_runner
 * builds a fresh client each cycle). An endpoint that fails, hangs, reports another chain or refuses a pinned read is not chosen for
 * `primaryRetryMs` while another endpoint verifies; an endpoint ahead of the active one in the list is re-checked in
 * the background with one `eth_chainId` every `primaryRetryMs`. When the serving endpoint's head was stale or its scan
 * failed, the NEXT scan asks every endpoint at once and takes the freshest verified head (configured order wins
 * within one block); so does the first scan of a cold start with more than one URL (one round trip: 2 extra requests
 * per extra URL, once; a warm cycle adds none). Nothing remembered here is trust: whatever is chosen is verified again
 * by the scan it serves.
 *
 * Head evidence (per chain id, in `health` under `headEvidenceKey`, whatever the URL list): every head that passed an
 * in-batch attestation raises the chain's floor (highest block number) and its monotonic anchor (`timestamp −
 * monotonicNow()/1000`, sliding maximum decayed by `MONOTONIC_DRIFT_PER_S`). A scan carries, as `headEvidence`, what
 * was known when it opened plus its head response's HTTP `Date`; `openScan` turns them into refusals only.
 * `monotonicNow` (ms, default `performance.now()`) and `now` (wall ms, also the retry timers) are injectable.
 *
 * `onSwitch({ from, to, reason })` reports a routing change; an endpoint found on another chain is also reported at
 * most once per `primaryRetryMs` with `kind: "endpoint_refused"`, so a misconfigured URL stays visible.
 */
export function makeFailoverEvmRpc(
  urls,
  {
    onSwitch = () => {},
    now = () => Date.now(),
    monotonicNow = () => performance.now(),
    primaryRetryMs = 60_000,
    clientFactory = makeEndpoint,
    health = FAILOVER_HEALTH,
    expectedChainId = null,
    minBlockTimeS = null,
    ...opts
  } = {},
) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) {
    throw new RangeError("makeFailoverEvmRpc requires at least one RPC URL");
  }
  if (minBlockTimeS != null && !(Number.isFinite(Number(minBlockTimeS)) && Number(minBlockTimeS) > 0)) {
    throw new RangeError("makeFailoverEvmRpc minBlockTimeS must be a positive number of seconds");
  }
  const minBlockTimeOverride = minBlockTimeS == null ? null : Number(minBlockTimeS);
  // review r2 (fdffe8d8): a bound above the table's for a listed chain is refused outright (open() also clamps it, for
  // a client bound to no chain at construction)
  const tableBound = expectedChainId == null ? null : CHAIN_MIN_BLOCK_TIME_S.get(BigInt(expectedChainId)) ?? null;
  if (minBlockTimeOverride !== null && tableBound !== null && minBlockTimeOverride > tableBound) {
    throw new RangeError(`makeFailoverEvmRpc minBlockTimeS ${minBlockTimeOverride} exceeds chain ${BigInt(expectedChainId)}'s ${tableBound} s bound`);
  }
  const full = list.map((u) => clientFactory(u, opts));
  const multi = list.length > 1;
  // one witness per provider (registrable domain: rpcProviderKey; an unparseable URL is its own witness)
  const hostOf = list.map((u) => rpcProviderKey(u) ?? u.toLowerCase());
  // opening a scan gives each endpoint one attempt (a single endpoint keeps its own retry policy)
  const fast = multi ? list.map((u) => clientFactory(u, { ...opts, retries: 0 })) : full;
  const redactedOf = (idx) => full[idx].redacted ?? redactUrl(list[idx]);
  const readers = full.map((ep, idx) => attachEvmHelpers({ call: (method, params) => ep.call(method, params), redacted: redactedOf(idx) }));
  const expected = expectedChainId == null ? null : BigInt(expectedChainId);
  const state = routingState(health, failoverHealthKey(expected, list), list.length);
  const eps = state.endpoints;
  const everyIdx = eps.map((_, idx) => idx);

  const emit = (event) => {
    try {
      onSwitch(event);
    } catch {
      // telemetry callback errors never disrupt RPC execution
    }
  };

  /** `to` of a refusal notice: the endpoint that serves instead (null when the refused one is all routing has). */
  const servingInstead = (idx) => (state.active === idx ? null : redactedOf(state.active));

  /** An endpoint on another chain: reported now (`deliver`) or by the next scan that opens, at most once per interval. */
  function noteWrongChain(idx, err, deliver) {
    if (now() - eps[idx].warnedAt < primaryRetryMs) return;
    eps[idx].warnedAt = now();
    const notice = { idx, from: redactedOf(idx), reason: errText(err, 120) };
    if (deliver) emit({ from: notice.from, to: servingInstead(idx), reason: notice.reason, kind: "endpoint_refused" });
    else state.notices.push(notice);
  }

  function penalise(idx) {
    eps[idx].penaltyUntil = eps[idx].probeAt = now() + primaryRetryMs;
  }

  /** One round trip: each endpoint in `idxs` gets its chain-id check and its head read together. */
  async function ask(pool, idxs, want, failures) {
    const send = (idx, method, params) => {
      try {
        return Promise.resolve(pool[idx].call(method, params));
      } catch (err) {
        return Promise.reject(err);
      }
    };
    // the head's own response carries the endpoint's HTTP `Date` (a client without `callMeta` reports none)
    const sendHead = (idx) => {
      const ep = pool[idx];
      if (typeof ep.callMeta !== "function") return send(idx, "eth_getBlockByNumber", ["latest", false]).then((result) => ({ result, httpDateS: null }));
      try {
        return Promise.resolve(ep.callMeta("eth_getBlockByNumber", ["latest", false]));
      } catch (err) {
        return Promise.reject(err);
      }
    };
    const reads = idxs.map((idx) => {
      const chain = send(idx, "eth_chainId", []);
      const head = sendHead(idx);
      head.catch(() => {});
      return { chain, head };
    });
    const verified = [];
    await Promise.all(idxs.map(async (idx, k) => {
      try {
        const chain = hexToBigInt(await reads[k].chain, { maxBits: 64 });
        if (chain !== want) throw chainMismatch(want, chain, redactedOf(idx)); // its head is never looked at
        const { result, httpDateS } = (await reads[k].head) ?? {};
        verified.push({ idx, block: scanHead(parseBlock(result, redactedOf(idx)), redactedOf(idx)), httpDateS: Number.isFinite(httpDateS) ? httpDateS : null });
        failures.delete(idx);
      } catch (err) {
        failures.set(idx, err);
      }
    }));
    return verified;
  }

  /** Off the hot path: one `eth_chainId` to an endpoint ahead of the active one. Its answer only changes routing. */
  function probe(want) {
    const t = now();
    const idx = eps.findIndex((ep, i) => i < state.active && !ep.probing && t >= ep.probeAt);
    if (idx < 0) return;
    const ep = eps[idx];
    ep.probing = true;
    ep.probeAt = t + primaryRetryMs;
    Promise.resolve()
      .then(() => fast[idx].call("eth_chainId", []))
      .then((raw) => {
        const chain = hexToBigInt(raw, { maxBits: 64 });
        if (chain !== want) throw chainMismatch(want, chain, redactedOf(idx));
        ep.penaltyUntil = 0;
        state.compare = true; // the next scan asks it for real, together with the others
      })
      .catch((err) => {
        ep.penaltyUntil = now() + primaryRetryMs;
        if (err?.chainMismatch) noteWrongChain(idx, err, false);
      })
      .finally(() => {
        ep.probing = false;
      });
  }

  /**
   * Open one scan for chain `want`: choose the endpoint, verify it, pin its head. `maxHeadAgeS`: the age limit of the
   * scan being opened (its anchor "future" bound, see anchorFutureLeadS; default 30 s for direct reads).
   */
  async function open(want, { maxHeadAgeS = 30 } = {}) {
    const maxAge = Number.isFinite(Number(maxHeadAgeS)) && Number(maxHeadAgeS) > 0 ? Number(maxHeadAgeS) : 30;
    const futureLead = anchorFutureLeadS(maxAge);
    for (const notice of state.notices.splice(0)) emit({ from: notice.from, to: servingInstead(notice.idx), reason: notice.reason, kind: "endpoint_refused" });
    if (multi) probe(want);
    const epoch = state.epoch;
    const startActive = state.active;
    const failures = new Map();
    const comparing = multi && state.compare;
    let verified = comparing ? [] : await ask(fast, [startActive], want, failures);
    let askedAll = !multi;
    if (!verified.length && multi) {
      verified = await ask(fast, everyIdx.filter((idx) => !failures.has(idx)), want, failures);
      askedAll = true;
      if (!verified.length && (opts.retries ?? 3) > 0) {
        for (const idx of [startActive, ...everyIdx.filter((i) => i !== startActive)]) {
          if (failures.get(idx)?.chainMismatch) continue; // it answered: it is another chain
          verified = await ask(full, [idx], want, failures);
          if (verified.length) break;
        }
      }
    }
    // What the process already knows about this chain's head (it may only refuse this scan: see openScan)
    const chainEv = chainHeadEvidence(health, want);
    const readMonoS = () => {
      const m = Number(monotonicNow()) / 1000;
      if (!Number.isFinite(m)) throw new RangeError("makeFailoverEvmRpc monotonicNow must return finite milliseconds");
      return m;
    };
    let monoS = verified.length ? readMonoS() : 0;
    // W68 head plausibility (docs/pending/keepers_head_plausibility.md): provisional evidence = heads only the wall
    // clock refused (see recordAttestedHead); null bound = the checks are off for this chain (evidence as before)
    const minBt = minBlockTimeOf(want, minBlockTimeOverride);
    const provHeads = chainEv.prov.heads;
    // provisional head `p` alone refuses head `v`: as a floor (HEAD_REGRESSED) or as an anchor (STALE_HEAD)
    const provStales = (p, v) => p.anchor && p.offsetS - MONOTONIC_DRIFT_PER_S * Math.max(0, monoS - p.monoS) - (Number(v.block.timestamp) - monoS) > maxAge;
    const provRefuses = (p, v) => (p.floor && v.block.number + HEAD_REORG_TOLERANCE_BLOCKS < p.number) || provStales(p, v);
    // provisional evidence would refuse this head: a warm scan asks the other endpoints too (only then: nothing is
    // added while no provisional head is pending or none refuses), so this open can see whether its head is exempt
    const provBlocks = (v) => minBt !== null && provHeads.some((p) => provRefuses(p, v));
    // How far a head leads the anchor, drifted toward admitting newer heads (a future verdict needs the anchor to be
    // sure too); null before any head of this chain was attested.
    const leadOf = (v) => {
      const up = anchorUpAt(chainEv, monoS);
      return up === null ? null : Number(v.block.timestamp) - monoS - up;
    };
    // Review r6 P1-2: the anchor ALONE never refuses a head that other evidence says is current. When the anchor calls a
    // verified head "future" and this open asked only some endpoints, the others are asked now (one round trip, only
    // on that path): a second host that agrees on the head is that evidence.
    // Review r8 P1-1: the same applies when the head's own Date puts it in the future, or when this PC's wall clock AND
    // the monotonic anchor both put it ahead (wall > FUTURE_SKEW_S and anchor lead > FUTURE_SKEW_S, still inside the
    // anchor's own future bound): a warm scan that asked only the active endpoint asks the others before any future
    // check can stand, so a lone glitching endpoint is never chosen nor attested over an honest one. A slow PC clock
    // alone (the anchor agrees with the head) adds no request: healthy warm cycles still ask one endpoint.
    const tsOf = (v) => Number(v.block.timestamp);
    const dateFuture = (v) => v.httpDateS !== null && tsOf(v) - v.httpDateS > FUTURE_SKEW_S;
    let wallS = Number(now()) / 1000;
    const effectiveWallSkew = () => {
      if (!Number.isFinite(chainEv.anchorWallSkewS)) return null;
      if (!Number.isFinite(chainEv.anchorWallMonoS) || !Number.isFinite(wallS)) return chainEv.anchorWallSkewS;
      return chainEv.anchorWallSkewS + (chainEv.anchorWallMonoS - (wallS - monoS));
    };
    const skewNow = effectiveWallSkew();
    const wallSkewBase = skewNow !== null && skewNow > FUTURE_SKEW_S ? skewNow : 0;
    const anchorWallKnownValid = skewNow !== null && skewNow <= FUTURE_SKEW_S;
    // the active head itself jumped ahead (its Date, the anchor, or the wall clock against a wall-valid anchor)
    const activeJumpedFuture = (v) => {
      const lead = leadOf(v) ?? -Infinity;
      const wallAhead = Number.isFinite(wallS) && tsOf(v) - wallS > FUTURE_SKEW_S;
      return dateFuture(v) || lead > futureLead || (wallAhead && (lead > FUTURE_SKEW_S || (anchorWallKnownValid && lead > 0)));
    };
    const futureSuspect = (v) =>
      activeJumpedFuture(v) ||
      (Number.isFinite(wallS) && chainEv.anchorOffsetS !== null && tsOf(v) - wallS > FUTURE_SKEW_S && tsOf(v) - wallS - wallSkewBase > FUTURE_SKEW_S);
    if (verified.length && multi && !askedAll && (verified.some(futureSuspect) || verified.some(provBlocks))) {
      const asked = new Set([...verified.map((v) => v.idx), ...failures.keys()]);
      const tAsk = now();
      // a penalised endpoint is skipped only for the steady slow-clock check; a head that itself jumped ahead asks every
      // endpoint (review r9c P2: a briefly-failed honest backup must not be hidden for the whole penalty window)
      const ignorePenalty = verified.some(activeJumpedFuture) || verified.some(provBlocks);
      const rest = everyIdx.filter((idx) => !asked.has(idx) && (ignorePenalty || tAsk >= eps[idx].penaltyUntil));
      if (rest.length) {
        verified = [...verified, ...(await ask(fast, rest, want, failures))];
        monoS = readMonoS();
        wallS = Number(now()) / 1000;
      }
      askedAll = rest.length === everyIdx.length - asked.size;
    }
    for (const idx of failures.keys()) penalise(idx);
    if (!verified.length) {
      state.compare = multi;
      for (const [idx, err] of failures) if (err.chainMismatch) noteWrongChain(idx, err, true);
      const errors = everyIdx.filter((idx) => failures.has(idx)).map((idx) => failures.get(idx));
      // no endpoint on the expected chain answered: the chain verdict outranks any transport error
      throw errors.find((err) => err.chainMismatch) ?? errors.at(-1);
    }

    // fixed now: the anchor as of this open
    const anchor = anchorAt(chainEv, monoS);
    // the head's own `Date` puts it in the future / says it is current (neither future nor older than maxAge by it).
    // A lone endpoint's `Date` is not independent of its head (a lying fork sends both), so it vouches for the head
    // only while this PC's wall clock does not contradict it either (`dateVouches`): an anchor wedge (VM pause,
    // stale cold-start anchor) has a correct wall clock; a fork that lies about its `Date` needs a wrong one too.
    const dateCurrent = (v) => v.httpDateS !== null && !dateFuture(v) && v.httpDateS - tsOf(v) <= maxAge;
    const wallAgrees = (v) => Number.isFinite(wallS) && tsOf(v) - wallS <= FUTURE_SKEW_S && wallS - tsOf(v) <= maxAge;
    const dateVouches = (v) => dateCurrent(v) && wallAgrees(v);
    // another chain-verified host (distinct provider: one registrable domain is one witness) agrees on the head's
    // time, neither head is future by its own Date, and this PC's wall clock does not contradict it either (review
    // r7 P1-2a: two endpoints glitching to one future / forked head must not outvote the anchor AND the wall clock)
    const corroborated = (v) => !dateFuture(v) && wallAgrees(v) && verified.some((w) => hostOf[w.idx] !== hostOf[v.idx] && !dateFuture(w) && Math.abs(tsOf(w) - tsOf(v)) <= maxAge);
    /** Why the anchor's "future" verdict on `v` does not stand ("HTTP_DATE" | "HOSTS"), else null. */
    const futureOverride = (v) => (dateVouches(v) ? "HTTP_DATE" : corroborated(v) ? "HOSTS" : null);
    const anchorFutureOf = (v) => (leadOf(v) ?? -Infinity) > futureLead && futureOverride(v) === null;
    // A head its own `Date` or the monotonic anchor (unless other evidence overrides it, above) puts in the future (a
    // fork or a lying endpoint) is never preferred over a verified head neither puts there. This PC's wall clock does
    // not demote a head: a slow PC clock makes every fresh head look "future" and a stale one look valid, which a
    // wall-clock preference would invert.
    // Review r7 P1-2a: the wall clock demotes a head it puts in the future only while ANOTHER verified head's own
    // current Date agrees with the wall clock (two independent clocks against one head; covers a cold start, where
    // there is no anchor yet, e.g. a Date-less backup serving a forked +24 h head next to an honest host).
    const anchorCurrent = (w) =>
      anchor !== null &&
      anchor - (tsOf(w) - monoS) <= maxAge &&
      (leadOf(w) ?? -Infinity) <= futureLead &&
      (chainEv.maxNumber === null || w.block.number + HEAD_REORG_TOLERANCE_BLOCKS >= chainEv.maxNumber);
    const wallFutureVouched = (v) =>
      Number.isFinite(wallS) &&
      tsOf(v) - wallS > FUTURE_SKEW_S &&
      // review r9f: the host-witness branch also needs the ANCHOR to put v ahead - the slow wall clock alone must not
      // demote the freshest head in favour of a backup the anchor only vouches for within its own lag
      verified.some((w) => w.idx !== v.idx && (dateVouches(w) || (hostOf[w.idx] !== hostOf[v.idx] && !dateFuture(w) && wallAgrees(w) && anchorCurrent(w) && (leadOf(v) ?? -Infinity) > FUTURE_SKEW_S)));
    const futureDated = (v) => dateFuture(v) || anchorFutureOf(v) || wallFutureVouched(v);
    const dated = verified.filter((v) => !futureDated(v));
    const eligible = dated.length ? dated : verified;
    let freshest = eligible[0].block.number;
    for (const v of eligible) if (v.block.number > freshest) freshest = v.block.number;
    const t = now();
    const chosen = eligible
      .filter((v) => v.block.number + PREFERRED_MAX_LAG_BLOCKS >= freshest)
      .sort((a, b) => Number(t < eps[a.idx].penaltyUntil) - Number(t < eps[b.idx].penaltyUntil) || a.idx - b.idx)[0];
    eps[chosen.idx].penaltyUntil = 0;
    if (askedAll) state.compare = false;
    const activeErr = failures.get(startActive);
    if (chosen.idx !== state.active && state.epoch === epoch) {
      state.active = chosen.idx;
      state.epoch += 1n;
      if (activeErr?.chainMismatch) eps[startActive].warnedAt = now(); // the switch event below reports it
      const activeHead = verified.find((v) => v.idx === startActive)?.block.number;
      const why = activeErr
        ? errText(activeErr, 120)
        : chosen.idx < startActive
          ? "primary_recovered"
          : activeHead !== undefined && activeHead + PREFERRED_MAX_LAG_BLOCKS >= freshest ? "previous_scan_failed" : "fresher_head";
      emit({ from: redactedOf(startActive), to: redactedOf(chosen.idx), reason: why });
    }
    for (const [idx, err] of failures) if (err.chainMismatch) noteWrongChain(idx, err, true);

    const scanEpoch = state.epoch;
    const idx = chosen.idx;
    // Review r2 (fdffe8d8): an HTTP `Date` is untrusted input from a possibly hostile endpoint. Everything below may only
    // REFUSE more than e45980b2 did, or help an honest head when its own endpoint AND an independent provider agree.
    //
    // A `Date` is SOUND for its own head when that head is current by it, this PC's wall clock agreeing (`dateVouches`),
    // and it is not behind that head's own timestamp beyond the chain slack (a server clock behind the block it serves
    // is slow or forged: `Date = ts - 15` dates any 15 s older head "current").
    const dateSound = (v) => dateVouches(v) && v.httpDateS >= tsOf(v) - HEAD_CHAIN_TS_SLACK_S;
    // how many blocks a witness may trail the head it dates (the reorg tolerance; a sub-second chain's whole-second
    // timestamps put HEAD_CHAIN_TS_SLACK_S / minBt blocks in its slack)
    const witnessLagBlocks = minBt !== null && minBt > 0 ? BigInt(Math.max(Number(HEAD_REORG_TOLERANCE_BLOCKS), Math.ceil(HEAD_CHAIN_TS_SLACK_S / minBt))) : HEAD_REORG_TOLERANCE_BLOCKS;
    // a witness the evidence does not already call regressed (a regressed endpoint's `Date` says nothing about the head)
    const notRegressed = (w) => chainEv.maxNumber === null || w.block.number + HEAD_REORG_TOLERANCE_BLOCKS >= chainEv.maxNumber;
    // A head more than FUTURE_SKEW_S ahead of a DISTINCT provider's own sound `Date` (that `Date` within FUTURE_SKEW_S of
    // this PC's wall clock, that provider not regressed) is ahead of real time by a clock this PC does not own - a wall
    // clock a few seconds fast must not let a +20 s fork pass a cold start next to an honest host. REFUSAL ONLY: it never
    // changes which head is chosen (review r2 1A-1D: a hostile backup's slow `Date` demoted every honest head and won
    // the cold start with its own fork). It never fires on a head that is not ahead of the wall clock, one its own sound
    // `Date` dates current within FUTURE_SKEW_S of the wall clock, or one a distinct provider serves next to it.
    const nearOnChain = (w, q) => Math.abs(tsOf(w) - tsOf(q)) <= FUTURE_SKEW_S && headsOnOneChain(w.block, q.block, minBt);
    const dateNearWall = (v) => dateSound(v) && Math.abs(v.httpDateS - wallS) <= FUTURE_SKEW_S;
    const hostSupport = (q) => wallAgrees(q) && !dateFuture(q) && verified.some((w) => hostOf[w.idx] !== hostOf[q.idx] && !dateFuture(w) && wallAgrees(w) && nearOnChain(w, q));
    const witnessDateFuture = (v) =>
      Number.isFinite(wallS) &&
      tsOf(v) > wallS &&
      !dateNearWall(v) &&
      !hostSupport(v) &&
      verified.some((w) => hostOf[w.idx] !== hostOf[v.idx] && dateNearWall(w) && notRegressed(w) && tsOf(v) - w.httpDateS > FUTURE_SKEW_S);
    // Corroborated real time for head `q` (seconds, or null): q's OWN sound `Date` and at least one DISTINCT provider's
    // sound `Date`, that provider serving q's chain, not trailing q beyond `witnessLagBlocks` nor regressed, both Dates
    // dating q current and agreeing within FUTURE_SKEW_S. The LARGER Date is returned: one slow or forged-old `Date`
    // never lowers it below the other (an honest server's clock), and a forged-new one only makes later heads look
    // older (refused, never admitted). A lone endpoint's `Date`, or a `Date` of another endpoint than q's, never counts.
    const dateSupportS = (q) => {
      if (minBt === null) return null;
      if (!dateSound(q)) return null;
      let best = null;
      for (const x of verified) {
        if (hostOf[x.idx] === hostOf[q.idx] || !dateSound(x) || !notRegressed(x)) continue;
        if (!headsOnOneChain(x.block, q.block, minBt) || x.block.number + witnessLagBlocks < q.block.number) continue;
        if (x.httpDateS - tsOf(q) > maxAge || tsOf(q) - x.httpDateS > FUTURE_SKEW_S || Math.abs(x.httpDateS - q.httpDateS) > FUTURE_SKEW_S) continue;
        best = Math.max(best ?? q.httpDateS, x.httpDateS, q.httpDateS);
      }
      return best;
    };
    // Provisional evidence the chosen head Q is EXEMPT from in this scan only (left out of Q's verdicts; never removed
    // from the evidence: the next scan judges its head against it again, so an exemption has to be re-earned by that
    // scan's own corroboration). A wall-refused head is never exempt (both supports need the wall clock to agree with it):
    //   - a provisional head P that cannot be a block of Q's chain, when a distinct provider serves Q's chain next to Q
    //     (`hostSupport`, no `Date` involved): P's FLOOR (it is not on this chain, so its number says nothing here);
    //   - with corroborated real time D (`dateSupportS`: Q's own and a distinct provider's sound Dates): a P whose time
    //     runs more than FUTURE_SKEW_S ahead of D (ahead of real time while either of those two clocks is honest: never
    //     an honest block): all of it; a P whose ANCHOR alone calls Q stale (Q is current by both Dates): its anchor.
    //     P's floor never yields to a `Date` otherwise (a `Date` bounds a head's age, not whether a newer block exists).
    const supportDateS = minBt === null || !provHeads.length ? null : dateSupportS(chosen);
    // how far a provisional head's time (its timestamp carried forward on the monotonic clock) runs ahead of that Date
    const provAheadOfDate = (p) => p.offsetS - MONOTONIC_DRIFT_PER_S * Math.max(0, monoS - p.monoS) + monoS - supportDateS;
    const exempt = [];
    if (minBt !== null) {
      for (const p of provHeads) {
        const ahead = supportDateS !== null && provAheadOfDate(p) > FUTURE_SKEW_S;
        const floor = p.floor && (ahead || (!headsOnOneChain(p, chosen.block, minBt) && hostSupport(chosen)));
        const anchor = p.anchor && (ahead || (supportDateS !== null && provStales(p, chosen)));
        if (floor || anchor) exempt.push({ head: p, floor, anchor });
      }
    }
    // a provisional head whose time runs ahead of that Date at all is not confirmed by this head (it stays provisional)
    const unconfirmed = supportDateS === null ? [] : provHeads.filter((p) => provAheadOfDate(p) > HEAD_CHAIN_TS_SLACK_S);
    // the chosen head's verdicts read the evidence without what it is exempt from
    const kept = (p) => {
      const d = exempt.find((x) => x.head === p);
      if (!d) return p;
      const left = { ...p, floor: p.floor && !d.floor, anchor: p.anchor && !d.anchor };
      return left.floor || left.anchor ? left : null;
    };
    const verdictEv = exempt.length ? combineLayers(chainEv.base, provHeads.map(kept).filter(Boolean)) : chainEv;
    const floorNumber = verdictEv.maxNumber;
    const verdictAnchor = anchorAt(verdictEv, monoS);
    const verdictAnchorUp = anchorUpAt(verdictEv, monoS);
    const anchorAgeS = verdictAnchor === null ? null : verdictAnchor - (tsOf(chosen) - monoS);
    const anchorLeadS = verdictAnchorUp === null ? null : tsOf(chosen) - monoS - verdictAnchorUp;
    // the anchor's verdicts on the chosen head that other evidence overrides (openScan then does not refuse on them):
    // "future" by its own current Date (wall clock agreeing) or a second host; "stale" by its own current Date (wall
    // clock agreeing) only: two hosts can lag alike
    const anchorFutureOverride = anchorLeadS !== null && anchorLeadS > futureLead ? futureOverride(chosen) : null;
    const anchorStaleOverride = anchorAgeS !== null && anchorAgeS > maxAge && dateVouches(chosen) ? "HTTP_DATE" : null;
    // an overridden anchor is RESET to this head once it is attested (not merely raised or decayed): its own history
    // is not trusted over the evidence that contradicted it
    // (never for a head admitted on an exemption: e45980b2 refused it on that provisional evidence, so it must not erase
    // it either)
    const resetAnchor = (anchorFutureOverride !== null || anchorStaleOverride !== null) && !exempt.length;
    const skewCorroborated = verified.some((w) => hostOf[w.idx] !== hostOf[chosen.idx] && Math.abs(tsOf(w) - tsOf(chosen)) <= FUTURE_SKEW_S);
    const coldWallDisputed =
      Number.isFinite(wallS) &&
      tsOf(chosen) - wallS > FUTURE_SKEW_S &&
      verified.some((w) => hostOf[w.idx] !== hostOf[chosen.idx] && !dateFuture(w) && wallAgrees(w) && tsOf(chosen) - tsOf(w) <= futureLead);
    const headEvidence = Object.freeze({
      floorNumber,
      regressed: floorNumber !== null && chosen.block.number + HEAD_REORG_TOLERANCE_BLOCKS < floorNumber,
      // the head's age on the anchor's clock (null before any head of this chain was attested), decayed toward
      // admitting older heads (a stale verdict needs the anchor to be sure)
      anchorAgeS,
      // how far the head leads the anchor, the anchor drifted toward admitting newer heads (a future verdict needs the
      // anchor to be sure too); see anchorFutureLeadS
      anchorLeadS,
      anchorFutureOverride,
      anchorStaleOverride,
      anchorWallSkewS: effectiveWallSkew(),
      coldWallDisputed,
      // ahead of a distinct provider's own sound Date (openScan refuses it as FUTURE_HEAD_HTTP_DATE; its evidence still
      // follows every other verdict: a head they admit is attested as provisional evidence)
      witnessDateFuture: witnessDateFuture(chosen),
      // provisional evidence (heads only the wall clock refused) this head is exempt from in this scan (left out of its
      // verdicts above; kept as evidence)
      provisionalExempt: exempt.length,
      httpDateS: chosen.httpDateS,
    });
    return makeScan(readers[idx], {
      chainId: want,
      block: chosen.block,
      endpoint: redactedOf(idx),
      attest: true, // every Multicall3 batch of the scan attests its own chain id, block number and parent hash
      headEvidence,
      onAttested: ({ provisional = false } = {}) =>
        recordAttestedHead(chainEv, chosen.block, monoS, {
          reset: resetAnchor,
          wallS,
          skewCorroborated,
          provisional,
          minBlockTimeS: minBt,
          unconfirmed,
        }),
      // openScan's verdict on whether the anchor ALONE refused this head: kept per chain (since when) until a scan of
      // the chain is no longer refused by the anchor alone; returned so the caller can surface it (never silent)
      onAnchorVerdict: (blocked) => noteAnchorBlocked(chainEv, blocked, now()),
      nowS: () => Math.floor(now() / 1000),
      // a read of this scan failed or was refused: nothing moves now; the next scan starts on another endpoint.
      // (An answer that arrives after routing already changed says nothing about the current route.)
      onReadError: (err) => {
        if (!isEndpointFault(err) || state.epoch !== scanEpoch) return;
        penalise(idx);
        state.compare = multi;
      },
      onStaleHead: () => {
        if (state.epoch === scanEpoch) state.compare = multi;
      },
    });
  }

  const unbound = () => refusal("RPC_CHAIN_UNBOUND", "this client was built without expectedChainId; nothing is read through it");

  /** The chain a scan or check runs for: the client's own, or the one named when the client has none. */
  function bind(chain) {
    if (chain == null) {
      if (expected === null) throw unbound();
      return expected;
    }
    const want = BigInt(chain);
    if (expected !== null && want !== expected) {
      throw refusal("CHAIN_ID_MISMATCH", `this client is bound to chain ${expected}; chain ${want} was asked of it`);
    }
    return want;
  }

  // The step serving direct reads: opened by the first read, shared while one of its reads is in flight, then dropped.
  let step = null;
  function viaStep(use) {
    if (expected === null) return Promise.reject(unbound());
    const s = step ?? (step = { scan: open(expected), users: 0 });
    s.users += 1;
    return s.scan.then(use).finally(() => {
      s.users -= 1;
      if (s.users === 0 && step === s) step = null;
    });
  }

  return {
    expectedChainId: expected,
    redactedUrls: everyIdx.map(redactedOf),
    get redacted() {
      return redactedOf(state.active);
    },
    activeIndex: () => state.active,
    beginScan: async ({ expectedChainId: scanChain = null, maxHeadAgeS = 30 } = {}) => open(bind(scanChain), { maxHeadAgeS }),
    /** A fresh check of the endpoint that would serve now (one round trip); nothing is kept from it. */
    verifyChainId: async (chain) => (await open(bind(chain))).chainId,
    call: async (method, params = []) => {
      assertReadMethod(method);
      return viaStep((scan) => scan.call(method, params));
    },
    eth_chainId: () => viaStep((scan) => scan.eth_chainId()),
    eth_blockNumber: () => viaStep((scan) => scan.eth_blockNumber()),
    eth_getBlockByNumber: (tag = "latest") => viaStep((scan) => scan.eth_getBlockByNumber(tag)),
    eth_gasPrice: () => viaStep((scan) => scan.eth_gasPrice()),
    eth_call: (tx, tag) => viaStep((scan) => scan.eth_call(tx, tag)),
    eth_estimateGas: (tx, tag) => viaStep((scan) => scan.eth_estimateGas(tx, tag)),
    eth_getCode: (address, tag) => viaStep((scan) => scan.eth_getCode(address, tag)),
    multicall3: (calls, mcOpts) => viaStep((scan) => scan.multicall3(calls, mcOpts)),
  };
}

/** The chain-bound read client over a single endpoint (same rules as `makeFailoverEvmRpc`, its own retry policy). */
export function makeEvmRpc(url, opts = {}) {
  const cleanUrl = String(url || "").trim();
  if (!/^https?:\/\/\S+$/i.test(cleanUrl)) {
    throw new RangeError(`makeEvmRpc requires a valid http(s) URL, got ${redactUrl(cleanUrl)}`);
  }
  return makeFailoverEvmRpc([cleanUrl], { health: new Map(), ...opts });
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
