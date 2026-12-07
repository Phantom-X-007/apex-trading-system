/**
 * APEX Wave 18-A — Read-Only EVM JSON-RPC Failover Client, Pure-BigInt Multicall3 ABI,
 * URL/Secret Redaction, Disarmed Enforcement, HALT Kill-Switch & Rolling Revert-Gas Breaker.
 *
 * Pure Lane A standalone module:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + global fetch ONLY).
 *   - STRICTLY DISARMED: UNIV4_FLUID_LIVE_ARMED must be "0" (or unset -> disarmed); any other
 *     value fails closed immediately. LIVE_BROADCAST_CAPABLE is hard-coded false.
 *   - STRICT READ-ONLY RPC ALLOWLIST: throws ReadOnlyRpcError BEFORE any fetch() on any
 *     state-mutating, signing, or transaction-broadcast JSON-RPC method.
 *   - EXACT BIGINT ARITHMETIC everywhere; fails closed on malformed, negative, stale, or
 *     overflow inputs. Every URL and error string is scrubbed via redactUrl().
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export const REPO_ROOT = path.resolve(__dirname, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "univ4_fluid_bot");
export const DEFAULT_HALT_FILE = path.join(DEFAULT_STATE_DIR, "HALT");

export const LIVE_BROADCAST_CAPABLE = false;
export const ENV_LIVE_ARMED_KEY = "UNIV4_FLUID_LIVE_ARMED";

// -----------------------------------------------------------------------------
// Exact Fixed-Point BigInt Constants
// -----------------------------------------------------------------------------

export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const GWEI = 10n ** 9n;
export const USD_MICROS = 10n ** 6n;
export const BPS = 10_000n;
export const FEE_PPM = 1_000_000n;
export const Q96 = 1n << 96n;
export const Q192 = 1n << 192n;
export const MAX_UINT256 = (1n << 256n) - 1n;
export const MAX_INT256 = (1n << 255n) - 1n;
export const MIN_INT256 = -(1n << 255n);
export const MAX_UINT160 = (1n << 160n) - 1n;
export const MAX_UINT128 = (1n << 128n) - 1n;
export const MAX_UINT24 = (1n << 24n) - 1n;
export const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";

// Canonical Multicall3 address deployed across Ethereum, Arbitrum, Base, Polygon, HyperEVM, etc.
export const MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11";
// keccak256("aggregate3((address,bool,bytes)[])")[0..4]
export const MULTICALL3_AGGREGATE3_SELECTOR = "0x82ad56cb";

export const ERROR_STRING_SELECTOR = "0x08c379a0"; // Error(string)
export const PANIC_UINT256_SELECTOR = "0x4e487b71"; // Panic(uint256)

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const BYTES32_RE = /^0x[0-9a-fA-F]{64}$/;
const SELECTOR_RE = /^0x[0-9a-fA-F]{8}$/;
const HEX_RE = /^0x[0-9a-fA-F]*$/;
const HEX_NONEMPTY_RE = /^0x[0-9a-fA-F]+$/;
const DECIMAL_RE = /^([+-])?(\d+)(?:\.(\d+))?$/;
const BIGINT_STR_RE = /^\d{1,78}$/;
const SIGNED_INT_STR_RE = /^[+-]?\d{1,78}$/;

// -----------------------------------------------------------------------------
// Typed Fail-Closed Safety Errors
// -----------------------------------------------------------------------------

export class LiveArmViolationError extends Error {
  constructor(message) {
    super(message);
    this.name = "LiveArmViolationError";
    this.code = "LIVE_ARM_FORBIDDEN";
  }
}

export class ReadOnlyRpcError extends Error {
  constructor(method) {
    super(`RPC method blocked by strict read-only allowlist: ${String(method ?? "<empty>").slice(0, 64)}`);
    this.name = "ReadOnlyRpcError";
    this.code = "READ_ONLY_RPC_VIOLATION";
    this.method = String(method ?? "");
  }
}

// -----------------------------------------------------------------------------
// Disarmed Mode Enforcement (UNIV4_FLUID_LIVE_ARMED=0)
// -----------------------------------------------------------------------------

/**
 * Strictly enforces Lane A disarmed posture:
 *   - If `UNIV4_FLUID_LIVE_ARMED` is unset (`undefined`), defaults to disarmed ("0") unless
 *     `requireExplicitZero` is true.
 *   - Any set value strictly `!== "0"` (including `"1"`, `"true"`, `""`, `"0 "`, etc.) throws
 *     `LiveArmViolationError` immediately (fail-closed).
 */
export function enforceDisarmedMode(env = process.env, { requireExplicitZero = false } = {}) {
  if (env == null || typeof env !== "object") {
    throw new LiveArmViolationError("Environment object missing; cannot verify UNIV4_FLUID_LIVE_ARMED=0");
  }
  const raw = env[ENV_LIVE_ARMED_KEY];
  if (raw === undefined) {
    if (requireExplicitZero) {
      throw new LiveArmViolationError(`${ENV_LIVE_ARMED_KEY} must be explicitly set to "0"`);
    }
    return {
      armed: false,
      value: "0",
      mode: "DISARMED_DRY_RUN_ONLY",
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    };
  }
  if (raw !== "0") {
    throw new LiveArmViolationError(
      `${ENV_LIVE_ARMED_KEY} must be "0" in Pure Lane A dry-run mode (fail-closed exit)`,
    );
  }
  return {
    armed: false,
    value: "0",
    mode: "DISARMED_DRY_RUN_ONLY",
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  };
}

// -----------------------------------------------------------------------------
// Strict Read-Only JSON-RPC Allowlist
// -----------------------------------------------------------------------------

export const READ_ONLY_RPC_METHODS = Object.freeze(
  new Set([
    "eth_call",
    "eth_blockNumber",
    "eth_chainId",
    "eth_getBlockByNumber",
    "eth_getCode",
    "eth_getStorageAt",
    "eth_getBalance",
    "eth_gasPrice",
    "eth_maxPriorityFeePerGas",
    "eth_feeHistory",
    "eth_estimateGas",
    "eth_getLogs",
    "net_version",
  ]),
);

/** Throws ReadOnlyRpcError before any network activity if method is not strictly read-only. */
export function assertReadOnlyRpcMethod(method) {
  if (typeof method !== "string" || !READ_ONLY_RPC_METHODS.has(method)) {
    throw new ReadOnlyRpcError(method);
  }
  return method;
}

// -----------------------------------------------------------------------------
// URL & Credential Redaction (never throws)
// -----------------------------------------------------------------------------

const URL_TOKEN_RE = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const CREDENTIAL_KV_RE =
  /(\b(?:api[-_]?key|apikey|(?:access[-_]?)?token|auth(?:orization)?|secret|password|private[-_]?key)\s*[:=]\s*)(?!Bearer\s+\*\*\*)(?:"[^"]*"|'[^']*'|[^\s&#,;]+)/gi;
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
 * Scrubs all embedded URLs down to `scheme://host` (or `scheme://host/***`), masks Bearer tokens,
 * and scrubs key/token/secret query or key-value fields. Never throws.
 */
export function redactUrl(input) {
  try {
    if (input == null) return "";
    let s;
    if (typeof input === "string") {
      s = input;
    } else if (
      typeof input === "object" &&
      (typeof input.shortMessage === "string" || typeof input.message === "string")
    ) {
      s = input.shortMessage || input.message;
    } else {
      s = String(input);
    }
    return s
      .replace(URL_TOKEN_RE, redactUrlToken)
      .replace(BEARER_RE, "Bearer ***")
      .replace(CREDENTIAL_KV_RE, "$1***");
  } catch {
    return "[unprintable]";
  }
}

/** Always redacts BEFORE slicing so truncated URLs can never leak trailing path/query tokens. */
export function errText(err, max = 200) {
  return redactUrl(err).slice(0, max);
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// -----------------------------------------------------------------------------
// Exact Fixed-Point BigInt Arithmetic Helpers
// -----------------------------------------------------------------------------

/** Exact integer floor square root for BigInt n >= 0n via Newton-Raphson. */
export function isqrt(n) {
  if (typeof n !== "bigint") throw new TypeError("isqrt requires a BigInt");
  if (n < 0n) throw new RangeError("isqrt requires non-negative BigInt");
  if (n < 2n) return n;
  let x = 1n << BigInt((n.toString(2).length + 1) >> 1);
  for (;;) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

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
  if (prod === 0n) return 0n;
  return (prod + d - 1n) / d;
}

export function minBigInt(...values) {
  if (!values.length) throw new RangeError("minBigInt requires at least one argument");
  let best = values[0];
  if (typeof best !== "bigint") throw new TypeError("minBigInt requires BigInt arguments");
  for (let i = 1; i < values.length; i++) {
    const v = values[i];
    if (typeof v !== "bigint") throw new TypeError("minBigInt requires BigInt arguments");
    if (v < best) best = v;
  }
  return best;
}

export function maxBigInt(...values) {
  if (!values.length) throw new RangeError("maxBigInt requires at least one argument");
  let best = values[0];
  if (typeof best !== "bigint") throw new TypeError("maxBigInt requires BigInt arguments");
  for (let i = 1; i < values.length; i++) {
    const v = values[i];
    if (typeof v !== "bigint") throw new TypeError("maxBigInt requires BigInt arguments");
    if (v > best) best = v;
  }
  return best;
}

/**
 * Strictly parse an integer value into BigInt (accepts BigInt, safe integer Number, or integer string).
 * Fails closed on booleans, null, undefined, NaN, Infinity, floats, or out-of-range values.
 */
export function toStrictBigInt(value, label = "value", { min = null, max = null, allowHex = false } = {}) {
  let out;
  if (typeof value === "bigint") {
    out = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new RangeError(`${label} must be a safe integer, got ${value}`);
    }
    out = BigInt(value);
  } else if (typeof value === "string") {
    const s = value.trim();
    if (!s) throw new RangeError(`${label} must not be empty`);
    if (allowHex && HEX_NONEMPTY_RE.test(s)) {
      out = BigInt(s);
    } else if (SIGNED_INT_STR_RE.test(s)) {
      out = BigInt(s);
    } else {
      throw new RangeError(`${label} is not a valid integer string: ${redactUrl(s).slice(0, 64)}`);
    }
  } else {
    throw new TypeError(`${label} must be BigInt, safe integer, or integer string (got ${typeof value})`);
  }
  if (min !== null && out < min) {
    throw new RangeError(`${label} (${out}) must be >= ${min}`);
  }
  if (max !== null && out > max) {
    throw new RangeError(`${label} (${out}) must be <= ${max}`);
  }
  return out;
}

/**
 * Parse a finite decimal string, safe number, or BigInt into a scaled BigInt with `decimals` places.
 * Fails closed on booleans, null, undefined, NaN/Inf, excess precision, or negative values (unless allowed).
 */
export function parseDecimalToBigInt(value, decimals = 18, { allowNegative = false } = {}) {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 36) {
    throw new RangeError(`invalid decimals: ${decimals}`);
  }
  if (typeof value === "boolean" || value === null || value === undefined) {
    throw new TypeError(`invalid decimal input type: ${typeof value}`);
  }
  if (typeof value === "bigint") {
    if (!allowNegative && value < 0n) throw new RangeError("negative decimal value rejected");
    return value * 10n ** BigInt(decimals);
  }
  let raw;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new RangeError(`non-finite number rejected: ${value}`);
    raw = value.toString();
    if (/[eE]/.test(raw)) {
      raw = value.toFixed(Math.min(decimals, 20));
    }
  } else if (typeof value === "string") {
    raw = value.trim();
  } else {
    throw new TypeError(`unsupported decimal input type: ${typeof value}`);
  }
  const m = DECIMAL_RE.exec(raw);
  if (!m) {
    throw new RangeError(`malformed decimal string: ${redactUrl(raw).slice(0, 64)}`);
  }
  const neg = m[1] === "-";
  const intPart = m[2];
  const fracRaw = m[3] || "";
  if (fracRaw.length > decimals) {
    // Reject silent precision loss if extra non-zero digits exist beyond `decimals`
    const extra = fracRaw.slice(decimals);
    if (/[1-9]/.test(extra)) {
      throw new RangeError(`decimal precision exceeds ${decimals} places: ${redactUrl(raw).slice(0, 64)}`);
    }
  }
  const fracPart = fracRaw.slice(0, decimals).padEnd(decimals, "0");
  const mag = BigInt(intPart + fracPart);
  const signed = neg && mag !== 0n ? -mag : mag;
  if (!allowNegative && signed < 0n) {
    throw new RangeError("negative decimal value rejected");
  }
  return signed;
}

/** Format a fixed-point BigInt with `decimals` places into a clean JSON-safe decimal string. */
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
  const n = toStrictBigInt(value, "hexQuantity", { min: 0n });
  return `0x${n.toString(16)}`;
}

// -----------------------------------------------------------------------------
// Exact EIP-1559 Gas Costing in BigInt (wei & USD-micros)
// -----------------------------------------------------------------------------

/**
 * Compute exact EIP-1559 gas cost in wei and USD-micros (1e6 = $1.00).
 * Costs round UP (mulDivUp) so profitability is never overstated.
 */
export function computeEip1559GasCost({
  gasUnits,
  baseFeePerGasWei,
  priorityFeePerGasWei = 0n,
  maxFeePerGasWei = null,
  nativePriceUsdMicros,
  l1DataFeeUsdMicros = 0n,
}) {
  const gas = toStrictBigInt(gasUnits, "gasUnits", { min: 0n });
  const baseFee = toStrictBigInt(baseFeePerGasWei, "baseFeePerGasWei", { min: 0n });
  const prioFee = toStrictBigInt(priorityFeePerGasWei, "priorityFeePerGasWei", { min: 0n });
  const nativePx = toStrictBigInt(nativePriceUsdMicros, "nativePriceUsdMicros", { min: 1n });
  const l1Fee = toStrictBigInt(l1DataFeeUsdMicros, "l1DataFeeUsdMicros", { min: 0n });

  let effectiveGasPriceWei = baseFee + prioFee;
  if (maxFeePerGasWei !== null && maxFeePerGasWei !== undefined) {
    const maxFee = toStrictBigInt(maxFeePerGasWei, "maxFeePerGasWei", { min: 0n });
    if (maxFee < baseFee) {
      return {
        ok: false,
        reason: "MAX_FEE_BELOW_BASE_FEE",
        gasUnits: gas,
        effectiveGasPriceWei: 0n,
        gasCostWei: 0n,
        gasCostUsdMicros: 0n,
      };
    }
    if (maxFee < effectiveGasPriceWei) {
      effectiveGasPriceWei = maxFee;
    }
  }

  const gasCostWei = gas * effectiveGasPriceWei;
  const execGasUsdMicros = mulDivUp(gasCostWei, nativePx, WAD);
  const gasCostUsdMicros = execGasUsdMicros + l1Fee;
  return {
    ok: true,
    reason: null,
    gasUnits: gas,
    effectiveGasPriceWei,
    gasCostWei,
    execGasUsdMicros,
    l1DataFeeUsdMicros: l1Fee,
    gasCostUsdMicros,
  };
}

/** Convert wei (1e18) to USD-micros (1e6), rounding UP for costs or DOWN for revenues. */
export function weiToUsdMicros(wei, nativePriceUsdMicros, { roundUp = true } = {}) {
  const w = toStrictBigInt(wei, "wei", { min: 0n });
  const px = toStrictBigInt(nativePriceUsdMicros, "nativePriceUsdMicros", { min: 1n });
  return roundUp ? mulDivUp(w, px, WAD) : mulDivDown(w, px, WAD);
}

/** Convert USD-micros (1e6) to wei (1e18), rounding DOWN by default (conservative bids). */
export function usdMicrosToWei(usdMicros, nativePriceUsdMicros, { roundUp = false } = {}) {
  const u = toStrictBigInt(usdMicros, "usdMicros", { min: 0n });
  const px = toStrictBigInt(nativePriceUsdMicros, "nativePriceUsdMicros", { min: 1n });
  return roundUp ? mulDivUp(u, WAD, px) : mulDivDown(u, WAD, px);
}

// -----------------------------------------------------------------------------
// Pure-BigInt ABI Encoding & Fail-Closed Decoding (including Multicall3)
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

export function padUint256(value) {
  const n = toStrictBigInt(value, "uint256", { min: 0n, max: MAX_UINT256, allowHex: true });
  return n.toString(16).padStart(64, "0");
}

export function padInt256(value) {
  const n = toStrictBigInt(value, "int256", { min: MIN_INT256, max: MAX_INT256 });
  const twos = n < 0n ? (1n << 256n) + n : n;
  return twos.toString(16).padStart(64, "0");
}

export function padAddress(addr) {
  return normalizeAddress(addr).slice(2).padStart(64, "0");
}

export function padBytes32(value) {
  if (value instanceof Uint8Array) {
    if (value.length !== 32) throw new RangeError(`padBytes32 expected 32 bytes, got ${value.length}`);
    return Buffer.from(value).toString("hex");
  }
  return normalizeBytes32(value).slice(2);
}

export function padBool(flag) {
  if (typeof flag !== "boolean") throw new TypeError("padBool requires boolean");
  return padUint256(flag ? 1n : 0n);
}

export function encodeCall(selector, ...words) {
  if (!isValidSelector(selector)) {
    throw new RangeError(`invalid 4-byte selector: ${redactUrl(String(selector)).slice(0, 32)}`);
  }
  return `${selector.toLowerCase()}${words.join("")}`;
}

function normalizeHexBytes(hex, label = "hex payload") {
  if (typeof hex !== "string" || !HEX_RE.test(hex)) {
    throw new RangeError(`${label} is not valid 0x-prefixed hex`);
  }
  const body = hex.slice(2).toLowerCase();
  if (body.length % 2 !== 0) {
    throw new RangeError(`${label} has odd hex nibble length`);
  }
  return body;
}

export function decodeUint256At(hex, wordIndex = 0) {
  if (!Number.isInteger(wordIndex) || wordIndex < 0) {
    throw new RangeError("wordIndex must be a non-negative integer");
  }
  const body = normalizeHexBytes(hex, "ABI payload");
  const start = wordIndex * 64;
  if (body.length < start + 64) {
    throw new RangeError(`ABI payload truncated at word ${wordIndex}`);
  }
  return BigInt(`0x${body.slice(start, start + 64)}`);
}

export function decodeInt256At(hex, wordIndex = 0) {
  return BigInt.asIntN(256, decodeUint256At(hex, wordIndex));
}

export function decodeAddressAt(hex, wordIndex = 0) {
  const w = decodeUint256At(hex, wordIndex);
  if (w >> 160n !== 0n) {
    throw new RangeError(`ABI word ${wordIndex} is not a clean 160-bit address`);
  }
  return `0x${w.toString(16).padStart(40, "0")}`;
}

export function decodeBoolAt(hex, wordIndex = 0) {
  const w = decodeUint256At(hex, wordIndex);
  if (w !== 0n && w !== 1n) {
    throw new RangeError(`ABI word ${wordIndex} is not a clean boolean (${w})`);
  }
  return w === 1n;
}

function toSafeByteOffset(wordBig, maxBytes, label) {
  if (wordBig < 0n || wordBig > BigInt(maxBytes)) {
    throw new RangeError(`${label} out of bounds (${wordBig} > ${maxBytes})`);
  }
  return Number(wordBig);
}

/**
 * Pure-BigInt ABI encoding for Multicall3 `aggregate3((address target, bool allowFailure, bytes callData)[])`.
 */
export function encodeAggregate3(calls) {
  if (!Array.isArray(calls)) throw new TypeError("encodeAggregate3 expects an array of calls");
  const encodedTuples = [];
  for (let i = 0; i < calls.length; i++) {
    const c = calls[i];
    if (!c || typeof c !== "object") throw new TypeError(`aggregate3 call[${i}] must be an object`);
    const targetWord = padAddress(c.target);
    const allowFailure = c.allowFailure === undefined ? true : Boolean(c.allowFailure);
    const allowWord = padBool(allowFailure);
    const rawBytes = normalizeHexBytes(c.callData ?? "0x", `call[${i}].callData`);
    const byteLen = rawBytes.length / 2;
    const paddedHexLen = Math.ceil(rawBytes.length / 64) * 64;
    const paddedData = rawBytes.padEnd(paddedHexLen, "0");
    // Tuple layout: word0=target, word1=allowFailure, word2=offset(96), word3=byteLen, word4..=paddedData
    encodedTuples.push(`${targetWord}${allowWord}${padUint256(96n)}${padUint256(BigInt(byteLen))}${paddedData}`);
  }

  const count = BigInt(encodedTuples.length);
  const heads = [];
  let cursorBytes = BigInt(encodedTuples.length) * 32n;
  for (const tup of encodedTuples) {
    heads.push(padUint256(cursorBytes));
    cursorBytes += BigInt(tup.length / 2);
  }

  return encodeCall(
    MULTICALL3_AGGREGATE3_SELECTOR,
    padUint256(32n),
    padUint256(count),
    ...heads,
    ...encodedTuples,
  );
}

/**
 * Pure-BigInt fail-closed ABI decoder for Multicall3 `aggregate3` return: `(bool success, bytes returnData)[]`.
 * Strictly checks 32-byte alignment, bounds, boolean hygiene, and payload truncation.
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

/** Fail-safe redacted decoder for Solidity Error(string) / Panic(uint256) revert payloads. */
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
      if (offset + 32 > totalBytes) return "Error(truncated)";
      const len = Number(BigInt(`0x${body.slice(offset * 2, (offset + 32) * 2)}`));
      const start = offset + 32;
      if (start + len > totalBytes) return "Error(truncated)";
      const msg = Buffer.from(body.slice(start * 2, (start + len) * 2), "hex").toString("utf8");
      return `Error(${redactUrl(msg).slice(0, 120)})`;
    }
    if (selector === PANIC_UINT256_SELECTOR) {
      const code = decodeUint256At(payload, 0);
      return `Panic(0x${code.toString(16)})`;
    }
  } catch {
    // fall through
  }
  return `CustomError(${selector})`;
}

// -----------------------------------------------------------------------------
// Read-Only JSON-RPC Client & Multi-Endpoint Failover
// -----------------------------------------------------------------------------

function transportError(message, { cause = null, network = false } = {}) {
  const err = new Error(redactUrl(message));
  err.transport = true;
  err.network = network;
  if (cause) err.cause = cause;
  return err;
}

function attachReadOnlyHelpers(client) {
  async function ethCall(to, data, blockTag = "latest") {
    const target = normalizeAddress(to, "ethCall target");
    if (typeof data !== "string" || !HEX_RE.test(data)) {
      throw new RangeError("ethCall data must be valid 0x-prefixed hex");
    }
    return client.call("eth_call", [{ to: target, data }, blockTag]);
  }

  async function multicall3(
    calls,
    {
      blockTag = "latest",
      chunkSize = 200,
      multicallAddress = MULTICALL3_ADDRESS,
      allowFallbackBatch = true,
      concurrency = 4,
    } = {},
  ) {
    if (!Array.isArray(calls)) throw new TypeError("multicall3 expects an array of calls");
    if (calls.length === 0) return [];
    const size = Math.max(1, Math.floor(Number(chunkSize) || 200));
    const width = Math.max(1, Math.floor(Number(concurrency) || 1));
    const out = new Array(calls.length);

    // Chunks are independent reads at one block tag: up to `concurrency` of them share a round trip.
    const runChunk = async (offset) => {
      const slice = calls.slice(offset, offset + size);
      try {
        const callData = encodeAggregate3(slice);
        const raw = await ethCall(multicallAddress, callData, blockTag);
        const decoded = decodeAggregate3(raw, { maxResults: slice.length + 1 });
        if (decoded.length !== slice.length) {
          throw new RangeError(`Multicall3 returned ${decoded.length} items, expected ${slice.length}`);
        }
        for (let i = 0; i < decoded.length; i++) {
          out[offset + i] = decoded[i];
        }
      } catch (err) {
        if (!allowFallbackBatch) throw err;
        const reqs = slice.map((c) => [
          "eth_call",
          [{ to: normalizeAddress(c.target, "multicall target"), data: c.callData ?? "0x" }, blockTag],
        ]);
        const batchRes = await client.batch(reqs);
        for (let i = 0; i < slice.length; i++) {
          const item = batchRes[i];
          out[offset + i] = item?.ok
            ? { success: true, returnData: typeof item.result === "string" ? item.result : "0x" }
            : { success: false, returnData: typeof item?.error?.data === "string" ? item.error.data : "0x" };
        }
      }
    };
    const offsets = [];
    for (let offset = 0; offset < calls.length; offset += size) offsets.push(offset);
    for (let i = 0; i < offsets.length; i += width) await Promise.all(offsets.slice(i, i + width).map(runChunk));
    return out;
  }

  async function getLatestBlockSummary() {
    const blk = await client.call("eth_getBlockByNumber", ["latest", false]);
    if (!blk || typeof blk !== "object") {
      throw transportError(`RPC returned empty latest block (${client.redacted})`, { network: false });
    }
    const blockNumber = hexToBigInt(blk.number, { maxBits: 64 });
    const timestampS = hexToBigInt(blk.timestamp, { maxBits: 64 });
    const baseFeePerGasWei = blk.baseFeePerGas ? hexToBigInt(blk.baseFeePerGas, { maxBits: 128 }) : 0n;
    const gasLimit = blk.gasLimit ? hexToBigInt(blk.gasLimit, { maxBits: 64 }) : 0n;
    return {
      blockNumber,
      timestampS,
      timestampMs: timestampS * 1000n,
      baseFeePerGasWei,
      gasLimit,
    };
  }

  return {
    ...client,
    ethCall,
    multicall3,
    getLatestBlockSummary,
  };
}

/**
 * Single-endpoint strictly read-only JSON-RPC client.
 * Blocks any non-allowlisted RPC method BEFORE invoking `fetchImpl`.
 */
export function makeReadOnlyRpc(
  url,
  {
    timeoutMs = 8000,
    retries = 3,
    backoffMs = 150,
    userAgent = "APEX-UNIV4-FLUID-BOT/1.0",
    fetchImpl = globalThis.fetch,
    sleepImpl = sleep,
  } = {},
) {
  const endpoint = String(url || "").trim();
  if (!endpoint) throw new RangeError("makeReadOnlyRpc requires a non-empty URL");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const redacted = redactUrl(endpoint);
  let nextId = 1;
  let batchSupported = true;

  async function post(payload) {
    for (let attempt = 0; attempt <= retries; attempt++) {
      let res;
      try {
        res = await fetchImpl(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json", "User-Agent": userAgent },
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(timeoutMs),
        });
      } catch (err) {
        if (attempt === retries) {
          throw transportError(`RPC transport error (${redacted}): ${errText(err, 120)}`, {
            cause: err,
            network: true,
          });
        }
        await sleepImpl(backoffMs * (attempt + 1));
        continue;
      }

      let text;
      try {
        text = await res.text();
      } catch (err) {
        if (attempt === retries) {
          throw transportError(`RPC body read error (${redacted}): ${errText(err, 120)}`, {
            cause: err,
            network: true,
          });
        }
        await sleepImpl(backoffMs * (attempt + 1));
        continue;
      }

      const rateLimited =
        res.status === 429 || text.includes('"code":-32005') || /rate\s*limit/i.test(text);
      if (rateLimited) {
        if (attempt === retries) {
          throw transportError(`RPC rate limited (${redacted}) after ${retries + 1} attempts`, {
            network: true,
          });
        }
        await sleepImpl(backoffMs * 2 ** attempt);
        continue;
      }

      if (res.status >= 500) {
        if (attempt === retries) {
          throw transportError(`RPC HTTP ${res.status} (${redacted}): ${redactUrl(text).slice(0, 100)}`, {
            network: true,
          });
        }
        await sleepImpl(backoffMs * (attempt + 1));
        continue;
      }

      try {
        return JSON.parse(text);
      } catch {
        throw transportError(`RPC non-JSON response (${redacted}): status ${res.status}`, {
          network: res.status >= 500,
        });
      }
    }
    throw transportError(`RPC retries exhausted (${redacted})`, { network: true });
  }

  async function call(method, params = []) {
    // STRICT READ-ONLY GATE: enforced BEFORE any network call!
    assertReadOnlyRpcMethod(method);
    const reqId = nextId++;
    const out = await post({ jsonrpc: "2.0", id: reqId, method, params });
    if (!out || typeof out !== "object" || Array.isArray(out)) {
      throw transportError(`RPC malformed envelope (${redacted})`, { network: false });
    }
    if (out.error) {
      const e = new Error(redactUrl(out.error.message || "JSON-RPC error"));
      e.code = out.error.code;
      e.data = out.error.data;
      e.rpcError = true;
      throw e;
    }
    if (!Object.prototype.hasOwnProperty.call(out, "result")) {
      throw transportError(`RPC missing result (${redacted})`, { network: false });
    }
    return out.result;
  }

  async function batch(reqs) {
    if (!Array.isArray(reqs)) throw new TypeError("batch expects an array of [method, params]");
    if (reqs.length === 0) return [];
    // Validate EVERY method in the batch BEFORE touching the network!
    for (const req of reqs) {
      if (!Array.isArray(req) || req.length < 1) {
        throw new TypeError("each batch entry must be [method, params]");
      }
      assertReadOnlyRpcMethod(req[0]);
    }

    if (batchSupported && reqs.length > 1) {
      const payload = reqs.map(([m, p = []]) => ({ jsonrpc: "2.0", id: nextId++, method: m, params: p }));
      try {
        const out = await post(payload);
        if (Array.isArray(out)) {
          const byId = new Map(out.map((r) => [r.id, r]));
          return payload.map((req) => {
            const r = byId.get(req.id);
            return r && !r.error && Object.prototype.hasOwnProperty.call(r, "result")
              ? { ok: true, result: r.result }
              : { ok: false, error: r?.error ? { ...r.error, message: redactUrl(r.error.message) } : { message: "missing" } };
          });
        }
        batchSupported = false;
      } catch (err) {
        if (err?.network) {
          return reqs.map(() => ({ ok: false, error: { message: errText(err, 120), transport: true } }));
        }
      }
    }

    const results = [];
    for (const [m, p = []] of reqs) {
      try {
        results.push({ ok: true, result: await call(m, p) });
      } catch (err) {
        if (err instanceof ReadOnlyRpcError) throw err;
        results.push({
          ok: false,
          error: {
            message: errText(err, 120),
            code: err.code,
            data: err.data,
            transport: Boolean(err.transport),
          },
        });
      }
    }
    return results;
  }

  return attachReadOnlyHelpers({ call, batch, redacted });
}

/**
 * Multi-endpoint failover wrapper around `makeReadOnlyRpc`.
 * Enforces read-only method allowlist upfront; fails over ONLY on transport failures.
 */
export function makeFailoverReadOnlyRpc(
  urls,
  {
    onSwitch = () => {},
    now = () => Date.now(),
    primaryRetryMs = 60_000,
    clientFactory = makeReadOnlyRpc,
    expectedChainId = null,
    ...opts
  } = {},
) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) {
    throw new RangeError("makeFailoverReadOnlyRpc requires at least one RPC URL");
  }
  const clients = list.map((u) => clientFactory(u, opts));
  const byProvider = new Map();
  list.forEach((u, idx) => {
    const key = rpcProviderKey(u);
    if (key && !byProvider.has(key)) byProvider.set(key, clients[idx]);
  });
  const providers = Object.freeze([...byProvider.values()]);
  let active = 0;
  let lastPrimaryProbeAt = 0;

  // With `expectedChainId` an endpoint is used, and so settled on, only after it has itself reported that chain id.
  // One that reports another chain is dead for the life of the client; one that could not be asked is asked again.
  const expected = expectedChainId === null || expectedChainId === undefined ? null : BigInt(expectedChainId);
  const chainVerified = clients.map(() => expected === null);
  const wrongChain = clients.map(() => false);
  async function requireChain(idx) {
    if (chainVerified[idx]) return;
    if (!wrongChain[idx]) {
      let got = null;
      try {
        got = BigInt(await clients[idx].call("eth_chainId", []));
      } catch (err) {
        if (err?.transport) throw err;
      }
      if (got === expected) {
        chainVerified[idx] = true;
        return;
      }
      wrongChain[idx] = true;
    }
    throw transportError(`RPC endpoint is not on chain ${expected} (${clients[idx].redacted ?? redactUrl(list[idx])})`);
  }

  function order() {
    let start = active;
    if (active !== 0 && now() - lastPrimaryProbeAt >= primaryRetryMs) {
      lastPrimaryProbeAt = now();
      start = 0;
    }
    return clients.map((_, i) => (start + i) % clients.length);
  }

  function settle(idx, err) {
    if (idx === active) return;
    const prev = active;
    active = idx;
    if (idx !== 0) lastPrimaryProbeAt = now();
    try {
      onSwitch({
        from: clients[prev].redacted ?? redactUrl(list[prev]),
        to: clients[idx].redacted ?? redactUrl(list[idx]),
        reason: err ? errText(err, 120) : "primary_recovered",
      });
    } catch {
      // telemetry callback must not break RPC flow
    }
  }

  async function call(method, params = []) {
    assertReadOnlyRpcMethod(method);
    let lastErr = null;
    for (const idx of order()) {
      try {
        await requireChain(idx);
        const res = await clients[idx].call(method, params);
        settle(idx, lastErr);
        return res;
      } catch (err) {
        if (err instanceof ReadOnlyRpcError || !err?.transport) {
          if (!(err instanceof ReadOnlyRpcError)) settle(idx, lastErr);
          throw err;
        }
        lastErr = err;
      }
    }
    throw lastErr;
  }

  async function batch(reqs) {
    if (!Array.isArray(reqs)) throw new TypeError("batch expects an array");
    if (!reqs.length) return [];
    for (const req of reqs) {
      if (!Array.isArray(req) || req.length < 1) throw new TypeError("invalid batch entry");
      assertReadOnlyRpcMethod(req[0]);
    }
    let last = null;
    let lastErr = null;
    for (const idx of order()) {
      let res;
      try {
        await requireChain(idx);
        res = await clients[idx].batch(reqs);
      } catch (err) {
        if (!err?.transport) throw err;
        res = reqs.map(() => ({ ok: false, error: err }));
      }
      const down = res.length > 0 && res.every((r) => !r.ok && r.error?.transport);
      if (!down) {
        settle(idx, lastErr);
        return res;
      }
      last = res;
      lastErr = new Error(res[0]?.error?.message || "transport");
    }
    return last;
  }

  return attachReadOnlyHelpers({
    call,
    batch,
    providers,
    redactedUrls: clients.map((c, i) => c.redacted ?? redactUrl(list[i])),
    get redacted() {
      return clients[active].redacted ?? redactUrl(list[active]);
    },
    activeIndex: () => active,
  });
}

// -----------------------------------------------------------------------------
// Atomic JSON Persistence & Fail-Closed Rolling Revert-Gas Circuit Breaker
// -----------------------------------------------------------------------------

export function serializeJsonSafe(obj, indent = 2) {
  return JSON.stringify(
    obj,
    (_k, v) => (typeof v === "bigint" ? v.toString() : v),
    indent,
  );
}

/** Atomically write JSON via sibling temp file + fs.renameSync (Windows-safe unique suffix). */
export function atomicWriteJson(filePath, obj) {
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true });
  const suffix = crypto.randomBytes(4).toString("hex");
  const tmp = `${filePath}.${process.pid}.${Date.now()}.${suffix}.tmp`;
  try {
    const content = redactUrl(`${serializeJsonSafe(obj, 2)}\n`);
    fs.writeFileSync(tmp, content, "utf8");
    fs.renameSync(tmp, filePath);
  } catch (err) {
    try {
      if (fs.existsSync(tmp)) fs.unlinkSync(tmp);
    } catch {
      // ignore cleanup error
    }
    throw err;
  }
}

export const BREAKER_SCHEMA = "APEX_UNIV4_FLUID_BREAKER_V1";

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
      typeof item.gasUsdMicros !== "string" ||
      !BIGINT_STR_RE.test(item.gasUsdMicros)
    ) {
      return { error: "invalid revertWindow entry" };
    }
    revertWindow.push({ t: item.t, gasUsdMicros: item.gasUsdMicros });
  }
  return {
    consecutiveReverts: rawObj.consecutiveReverts,
    tripped: rawObj.tripped ? redactUrl(rawObj.tripped).slice(0, 300) : null,
    haltWritten: rawObj.haltWritten,
    revertWindow,
  };
}

/**
 * Fail-closed circuit breaker with atomic persisted rolling revert-gas budget (exact BigInt USD-micros)
 * and HALT kill-switch file (`state/paper/univ4_fluid_bot/HALT`).
 */
export function createSafetyBreaker({
  statePath = path.join(DEFAULT_STATE_DIR, "breaker_state.json"),
  haltPath = DEFAULT_HALT_FILE,
  maxRollingGasUsd = "5.00",
  windowS = 3600,
  maxConsecutiveReverts = 3,
  now = () => Date.now(),
} = {}) {
  const maxRollingGasUsdMicros =
    typeof maxRollingGasUsd === "bigint"
      ? toStrictBigInt(maxRollingGasUsd, "maxRollingGasUsd", { min: 0n })
      : parseDecimalToBigInt(maxRollingGasUsd, 6, { allowNegative: false });
  const windowSec = Number(windowS);
  if (!Number.isFinite(windowSec) || windowSec < 1) {
    throw new RangeError("windowS must be a finite number >= 1");
  }
  const windowMs = Math.floor(windowSec * 1000);
  const maxStreak = Number(maxConsecutiveReverts);
  if (!Number.isInteger(maxStreak) || maxStreak < 1) {
    throw new RangeError("maxConsecutiveReverts must be an integer >= 1");
  }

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
      const suffix = crypto.randomBytes(4).toString("hex");
      const tmp = `${haltPath}.${process.pid}.${suffix}.tmp`;
      const body =
        `${new Date(now()).toISOString()} ${redactUrl(reason)}\n` +
        "Remove this HALT file after owner investigation to resume.\n";
      fs.writeFileSync(tmp, body, "utf8");
      fs.renameSync(tmp, haltPath);
      return fs.existsSync(haltPath);
    } catch {
      return false;
    }
  }

  function save() {
    if (!statePath) return true;
    if (state.corrupt) return false; // preserve corrupt file intact as forensic evidence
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
    state.revertWindow = state.revertWindow.filter((e) => e.t >= cutoff);
  }

  function rollingGasUsdMicros() {
    pruneWindow();
    let total = 0n;
    for (const entry of state.revertWindow) {
      total += BigInt(entry.gasUsdMicros);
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

  function recordRevert({ gasUsdMicros = 0n, reason = "REVERT" } = {}) {
    const gasMicros =
      typeof gasUsdMicros === "bigint"
        ? toStrictBigInt(gasUsdMicros, "gasUsdMicros", { min: 0n })
        : parseDecimalToBigInt(gasUsdMicros, 6, { allowNegative: false });
    state.consecutiveReverts += 1;
    state.revertWindow.push({ t: now(), gasUsdMicros: gasMicros.toString() });
    const rolling = rollingGasUsdMicros();
    if (rolling >= maxRollingGasUsdMicros) {
      return trip(
        `ROLLING_REVERT_GAS_EXCEEDED: $${formatBigIntDecimal(rolling, 6, 4)} >= $${formatBigIntDecimal(maxRollingGasUsdMicros, 6, 4)} in ${windowSec}s`,
      );
    }
    if (state.consecutiveReverts >= maxStreak) {
      return trip(
        `MAX_CONSECUTIVE_REVERTS_EXCEEDED: ${state.consecutiveReverts} >= ${maxStreak} (${redactUrl(reason).slice(0, 80)})`,
      );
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

  function check() {
    const haltExists = Boolean(haltPath && fs.existsSync(haltPath));

    // If breaker previously wrote HALT (non-corrupt) and owner explicitly removed it, resume cleanly.
    if (state.tripped && !state.corrupt && state.haltWritten && !haltExists) {
      state.tripped = null;
      state.haltWritten = false;
      state.consecutiveReverts = 0;
      state.revertWindow = [];
      save();
    }

    if (state.tripped && !state.haltWritten) {
      state.haltWritten = writeHalt(state.tripped);
      save();
    }

    const rolling = rollingGasUsdMicros();
    let ok = true;
    let reason = null;
    if (state.corrupt) {
      ok = false;
      reason = state.corrupt;
    } else if (haltExists) {
      ok = false;
      reason = state.tripped ? `HALT_ACTIVE: ${state.tripped}` : "HALT_FILE_PRESENT";
    } else if (state.tripped) {
      ok = false;
      reason = state.tripped;
    } else if (state.persistError) {
      ok = false;
      reason = state.persistError;
    } else if (rolling > 0n && rolling >= maxRollingGasUsdMicros) {
      ok = false;
      reason = `ROLLING_REVERT_GAS_EXCEEDED: $${formatBigIntDecimal(rolling, 6, 4)}`;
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
      rollingGasUsdMicros: rolling,
      rollingGasUsd: formatBigIntDecimal(rolling, 6, 6),
      maxRollingGasUsdMicros,
      maxRollingGasUsd: formatBigIntDecimal(maxRollingGasUsdMicros, 6, 6),
      windowS: windowSec,
    };
  }

  load();
  return {
    check,
    recordRevert,
    recordSuccess,
    trip,
    rollingGasUsdMicros,
    statePath: statePath || null,
    haltPath: haltPath || null,
  };
}
