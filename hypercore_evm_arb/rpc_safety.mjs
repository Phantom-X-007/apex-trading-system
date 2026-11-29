/**
 * APEX Wave 20-B — HyperCore <-> HyperEVM Read-Only RPC Safety, Pure-BigInt ABI/Multicall3 & Persistence Layer.
 *
 * Pure Lane A, strictly disarmed and read-only:
 *   - Enforces HYPERCORE_ARB_LIVE_ARMED=0 before any network or disk I/O (any other value throws SafetyError -> exit 2).
 *   - Strict 5-method read-only JSON-RPC allowlist: eth_chainId, eth_blockNumber, eth_getBlockByNumber, eth_gasPrice,
 *     eth_call ONLY. Any other RPC method (including any send/sign/tx/account method) throws BEFORE fetch().
 *   - Enforces chainId === 999 (HyperEVM) on every endpoint before forwarding read calls.
 *   - Pure-BigInt Keccak-256, ABI encoder/decoder, and Multicall3 aggregate3 batching with zero external dependencies.
 *   - URL redaction + secret scrubbing, HALT kill switch, persisted rolling breaker, atomic JSON & rotated JSONL.
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: Node 20+/22 ESM built-ins only.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));

export const SCHEMA_VERSION = "APEX_HYPERCORE_EVM_ARB_V1";
export const BROADCAST_CAPABLE = false;
export const HYPEREVM_CHAIN_ID = 999n;
export const MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11";

export const WAD = 10n ** 18n;
export const USD_MICRO = 10n ** 6n;
export const BPS = 10_000n;
export const PPM = 1_000_000n;
export const Q96 = 1n << 96n;
export const Q192 = 1n << 192n;
export const MAX_UINT256 = (1n << 256n) - 1n;
export const MAX_UINT160 = (1n << 160n) - 1n;
export const MAX_UINT128 = (1n << 128n) - 1n;
export const MAX_UINT112 = (1n << 112n) - 1n;
export const MAX_UINT64 = (1n << 64n) - 1n;
export const MAX_UINT32 = (1n << 32n) - 1n;
export const MAX_SANE = 10n ** 48n;

export const DEFAULT_STATE_DIR = path.resolve(MODULE_DIR, "..", "state", "paper", "hypercore_evm_arb");

/**
 * STRICT READ-ONLY RPC ALLOWLIST:
 * Only these 5 read-only JSON-RPC methods may ever reach fetch().
 */
export const READ_ONLY_RPC_METHODS = Object.freeze(
  new Set([
    "eth_chainId",
    "eth_blockNumber",
    "eth_getBlockByNumber",
    "eth_gasPrice",
    "eth_call",
  ]),
);

// ---------------------------------------------------------------------------------------------------------------
// 1. URL redaction, secret-token scrubbing & safe BigInt JSON serialization
// ---------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

const SECRET_SCRUB_PATTERNS = [
  [/\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi, "$1 ***"],
  [/\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b/g, "sk-***"],
  [/\bgh[pousr]_[A-Za-z0-9]{12,}\b/g, "gh_***"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "AKIA***"],
  [
    /(\b(?:api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token|private[_-]?key|hl_mainnet_agent_key|hl_testnet_key|apex_[a-z0-9_]*key|apex_token|secret(?:[_-]?key)?|password|apikey)\s*[:=]\s*["']?)[^\s"',;})\\]{4,}/gi,
    "$1***",
  ],
];

function redactCore(tok) {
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
  const host = !ambiguous && SAFE_HOST.test(authority) ? authority : "***";
  if (host === "***") stripped = true;
  return stripped ? `${scheme}://${host}/***` : `${scheme}://${host}`;
}

function redactToken(token) {
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) return redactCore(token);
  return redactCore(tok) + trailing;
}

/** Scrub bearer tokens, vendor API keys, and key=secret pairs from any string. Never throws. */
export function scrubSecrets(text) {
  try {
    if (text == null) return "";
    let out = String(text);
    for (const [pat, rep] of SECRET_SCRUB_PATTERNS) {
      out = out.replace(pat, rep);
    }
    return out;
  } catch {
    return "[unprintable]";
  }
}

/**
 * Reduce every embedded URL in text or Error to scheme://host (plus /*** when stripped)
 * AND scrub bearer/API/key tokens. Never throws.
 */
export function redactUrl(text) {
  try {
    if (text == null) return "";
    let s;
    if (typeof text === "string") s = text;
    else if (typeof text === "object" && (typeof text.shortMessage === "string" || typeof text.message === "string")) {
      s = text.shortMessage || text.message;
    } else {
      s = String(text);
    }
    return scrubSecrets(s.replace(URL_TOKEN, redactToken));
  } catch {
    return "[unprintable]";
  }
}

/** Redact and scrub first, truncate second so a sliced URL or token can never leak. */
export function errText(err, max = 220) {
  return redactUrl(err).slice(0, max);
}

/** BigInt-safe canonical JSON string, redacted & secret-scrubbed through redactUrl(). */
export function safeJson(value) {
  return redactUrl(JSON.stringify(value, (_k, v) => (typeof v === "bigint" ? v.toString() : v)));
}

export class SafetyError extends Error {
  constructor(code, message = "") {
    super(`${code}${message ? `: ${redactUrl(message)}` : ""}`);
    this.name = "SafetyError";
    this.code = code;
  }
}

// ---------------------------------------------------------------------------------------------------------------
// 2. Fail-closed BigInt validators, exact arithmetic & HYPERCORE_ARB_LIVE_ARMED=0 guard
// ---------------------------------------------------------------------------------------------------------------
export function reqBig(name, v, { min = 0n, max = MAX_SANE } = {}) {
  if (typeof v !== "bigint") throw new SafetyError("INVALID_INPUT", `${name} must be a BigInt`);
  if (v < min || v > max) throw new SafetyError("INVALID_INPUT", `${name} out of range [${min}, ${max}]`);
  return v;
}

export function reqSignedBig(name, v, { min = -MAX_SANE, max = MAX_SANE } = {}) {
  if (typeof v !== "bigint") throw new SafetyError("INVALID_INPUT", `${name} must be a BigInt`);
  if (v < min || v > max) throw new SafetyError("INVALID_INPUT", `${name} out of range [${min}, ${max}]`);
  return v;
}

export function reqPos(name, v, max = MAX_SANE) {
  return reqBig(name, v, { min: 1n, max });
}

export function reqBps(name, v, { max = BPS - 1n } = {}) {
  return reqBig(name, v, { min: 0n, max });
}

export function reqInt(name, v, { min = 0, max = Number.MAX_SAFE_INTEGER } = {}) {
  if (!Number.isSafeInteger(v) || v < min || v > max) {
    throw new SafetyError("INVALID_INPUT", `${name} must be a safe integer in [${min}, ${max}]`);
  }
  return v;
}

export function reqBool(name, v) {
  if (typeof v !== "boolean") throw new SafetyError("INVALID_INPUT", `${name} must be a boolean`);
  return v;
}

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
export function reqAddress(name, v) {
  if (typeof v !== "string" || !ADDRESS_RE.test(v)) {
    throw new SafetyError("INVALID_INPUT", `${name} must be a 0x-prefixed 40-hex address`);
  }
  return v.toLowerCase();
}

const ID_RE = /^[A-Za-z0-9_.:/-]{1,96}$/;
export function reqId(name, v) {
  if (typeof v !== "string" || !ID_RE.test(v)) {
    throw new SafetyError("INVALID_INPUT", `${name} must match [A-Za-z0-9_.:/-]{1,96}`);
  }
  return v;
}

export function absBig(v) {
  return v < 0n ? -v : v;
}

export function minBig(...vals) {
  if (!vals.length) throw new SafetyError("INVALID_INPUT", "minBig requires at least one value");
  let out = vals[0];
  for (let i = 1; i < vals.length; i++) if (vals[i] < out) out = vals[i];
  return out;
}

export function maxBig(...vals) {
  if (!vals.length) throw new SafetyError("INVALID_INPUT", "maxBig requires at least one value");
  let out = vals[0];
  for (let i = 1; i < vals.length; i++) if (vals[i] > out) out = vals[i];
  return out;
}

export function mulDivFloor(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint" || d <= 0n) {
    throw new SafetyError("INVALID_INPUT", "mulDivFloor requires BigInts with positive denominator");
  }
  const p = a * b;
  if (p >= 0n) return p / d;
  return -((-p + d - 1n) / d);
}

export function mulDivCeil(a, b, d) {
  if (typeof a !== "bigint" || typeof b !== "bigint" || typeof d !== "bigint" || d <= 0n) {
    throw new SafetyError("INVALID_INPUT", "mulDivCeil requires BigInts with positive denominator");
  }
  const p = a * b;
  if (p === 0n) return 0n;
  if (p > 0n) return (p - 1n) / d + 1n;
  return -((-p) / d);
}

export function ceilDiv(a, d) {
  if (typeof a !== "bigint" || typeof d !== "bigint" || d <= 0n) {
    throw new SafetyError("INVALID_INPUT", "ceilDiv requires BigInts with positive denominator");
  }
  return a <= 0n ? 0n : (a - 1n) / d + 1n;
}

/** Symmetric signed basis points: sign(num) * floor(|num| * 10000 / den). */
export function signedBps(num, den) {
  if (typeof num !== "bigint" || typeof den !== "bigint" || den <= 0n) {
    throw new SafetyError("INVALID_INPUT", "signedBps requires BigInts with positive denominator");
  }
  if (num === 0n) return 0n;
  const mag = (absBig(num) * BPS) / den;
  return num < 0n ? -mag : mag;
}

/** Exact floor integer square root for non-negative BigInt (Newton's method). */
export function isqrt(n) {
  if (typeof n !== "bigint" || n < 0n) throw new SafetyError("INVALID_INPUT", "isqrt requires non-negative BigInt");
  if (n < 2n) return n;
  const bits = BigInt(n.toString(2).length);
  let x = 1n << ((bits + 1n) >> 1n);
  while (true) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}

/** Parse plain non-negative decimal string ("25.125") into exact BigInt scaled by 10^decimals. */
export function parseDecimalToScaled(name, str, decimals) {
  reqInt("decimals", decimals, { min: 0, max: 36 });
  if (typeof str === "bigint") str = str.toString();
  else if (typeof str === "number") {
    if (!Number.isFinite(str)) throw new SafetyError("INVALID_INPUT", `${name} must be finite`);
    str = String(str);
  }
  if (typeof str !== "string") throw new SafetyError("INVALID_INPUT", `${name} must be a decimal string`);
  const m = /^(\d{1,40})(?:\.(\d{1,40}))?$/.exec(str.trim());
  if (!m) throw new SafetyError("INVALID_INPUT", `${name} is not a plain non-negative decimal`);
  const frac = m[2] ?? "";
  if (frac.length > decimals) throw new SafetyError("INVALID_INPUT", `${name} has more than ${decimals} decimals`);
  return BigInt(m[1] + frac.padEnd(decimals, "0"));
}

/** Format scaled BigInt (e.g. 25_125000n at 6 decimals -> "25.125"). */
export function formatScaled(v, decimals) {
  const neg = v < 0n;
  const a = neg ? -v : v;
  const s = a.toString().padStart(decimals + 1, "0");
  const whole = s.slice(0, s.length - decimals);
  const frac = s.slice(s.length - decimals).replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}

/**
 * STRICTLY DISARMED ENFORCEMENT:
 * HYPERCORE_ARB_LIVE_ARMED must be "0" (or unset/empty, which defaults to "0").
 * Any value !== "0" (including "1", "true", "yes", " 0 ", "00") fails closed with SafetyError
 * BEFORE any network I/O or scanning occurs.
 */
export function assertDisarmed(env = process.env) {
  const raw = env?.HYPERCORE_ARB_LIVE_ARMED;
  if (raw === undefined || raw === null || raw === "" || raw === "0") return false;
  throw new SafetyError(
    "LIVE_ARMED_REFUSED",
    "HYPERCORE_ARB_LIVE_ARMED must be 0: this Lane A build is strictly disarmed (read-only, no signer, no broadcast)",
  );
}

/** Fail-closed freshness check in one clock domain (ms BigInt or safe integer). Returns null if fresh, else skip code. */
export function freshnessSkip(timestampMs, nowMs, maxAgeMs) {
  if (nowMs == null) return null;
  const ts = typeof timestampMs === "bigint" ? timestampMs : BigInt(timestampMs);
  const now = typeof nowMs === "bigint" ? nowMs : BigInt(nowMs);
  const maxAge = typeof maxAgeMs === "bigint" ? maxAgeMs : BigInt(maxAgeMs);
  if (ts < 0n || now < 0n || maxAge < 0n) return "INVALID_TIMESTAMP";
  if (ts > now) return "FUTURE_TELEMETRY";
  if (now - ts > maxAge) return "STALE_TELEMETRY";
  return null;
}

/**
 * Exact BigInt execution gas cost in USD micro-units (1e6), ceiling-rounded so gas is never underestimated.
 * gasCostUsdMicro = ceil((gasUnits * gasPriceWei * hypeUsdMicro) / 1e18)
 */
export function computeGasCostUsdMicro({ gasUnits, gasPriceWei, hypeUsdMicro }) {
  reqPos("gasUnits", gasUnits);
  reqPos("gasPriceWei", gasPriceWei);
  reqPos("hypeUsdMicro", hypeUsdMicro);
  return ceilDiv(gasUnits * gasPriceWei * hypeUsdMicro, WAD);
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Pure-BigInt Keccak-256, ABI encoder/decoder & Multicall3 aggregate3 helper
// ---------------------------------------------------------------------------------------------------------------
const MASK64 = (1n << 64n) - 1n;
const KECCAK_RC = (() => {
  const bit = (t) => {
    const tm = t % 255;
    if (tm === 0) return 1;
    let R = 1;
    for (let i = 1; i <= tm; i++) {
      R <<= 1;
      if (R & 0x100) R ^= 0x171;
    }
    return R & 1;
  };
  const out = [];
  for (let ir = 0; ir < 24; ir++) {
    let rc = 0n;
    for (let j = 0; j <= 6; j++) if (bit(j + 7 * ir)) rc |= 1n << BigInt((1 << j) - 1);
    out.push(rc);
  }
  return out;
})();

const KECCAK_ROT = (() => {
  const rot = new Array(25).fill(0);
  let x = 1;
  let y = 0;
  for (let t = 0; t < 24; t++) {
    rot[x + 5 * y] = (((t + 1) * (t + 2)) / 2) % 64;
    [x, y] = [y, (2 * x + 3 * y) % 5];
  }
  return rot;
})();

const rotl64 = (v, n) => (n === 0 ? v : ((v << BigInt(n)) | (v >> BigInt(64 - n))) & MASK64);

function keccakF(A) {
  for (let ir = 0; ir < 24; ir++) {
    const C = [0n, 0n, 0n, 0n, 0n];
    for (let x = 0; x < 5; x++) C[x] = A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20];
    for (let x = 0; x < 5; x++) {
      const D = C[(x + 4) % 5] ^ rotl64(C[(x + 1) % 5], 1);
      for (let y = 0; y < 5; y++) A[x + 5 * y] ^= D;
    }
    const B = new Array(25).fill(0n);
    for (let x = 0; x < 5; x++) {
      for (let y = 0; y < 5; y++) {
        B[y + 5 * ((2 * x + 3 * y) % 5)] = rotl64(A[x + 5 * y], KECCAK_ROT[x + 5 * y]);
      }
    }
    for (let y = 0; y < 5; y++) {
      for (let x = 0; x < 5; x++) {
        A[x + 5 * y] = B[x + 5 * y] ^ (~B[((x + 1) % 5) + 5 * y] & MASK64 & B[((x + 2) % 5) + 5 * y]);
      }
    }
    A[0] ^= KECCAK_RC[ir];
  }
}

/** Ethereum Keccak-256 (0x01 padding, distinct from NIST SHA3-256). */
export function keccak256(input) {
  const data = typeof input === "string" ? Buffer.from(input, "utf8") : Buffer.from(input);
  const rate = 136;
  const padLen = rate - (data.length % rate);
  const padded = Buffer.alloc(data.length + padLen);
  data.copy(padded);
  padded[data.length] ^= 0x01;
  padded[padded.length - 1] ^= 0x80;
  const A = new Array(25).fill(0n);
  for (let off = 0; off < padded.length; off += rate) {
    for (let i = 0; i < rate / 8; i++) A[i] ^= padded.readBigUInt64LE(off + i * 8);
    keccakF(A);
  }
  const out = Buffer.alloc(32);
  for (let i = 0; i < 4; i++) out.writeBigUInt64LE(A[i], i * 8);
  return `0x${out.toString("hex")}`;
}

const SELECTOR_CACHE = new Map();
export function selector(sig) {
  let s = SELECTOR_CACHE.get(sig);
  if (!s) {
    s = keccak256(sig).slice(0, 10);
    SELECTOR_CACHE.set(sig, s);
  }
  return s;
}

function normType(t) {
  if (typeof t === "string") {
    if (t.endsWith("[]")) return { kind: "array", of: normType(t.slice(0, -2)) };
    if (t === "address" || t === "bool" || t === "bytes" || t === "string") return { kind: t };
    let m = /^uint(\d*)$/.exec(t);
    if (m) {
      const bits = m[1] === "" ? 256 : Number(m[1]);
      if (bits < 8 || bits > 256 || bits % 8) throw new SafetyError("ABI_TYPE_UNSUPPORTED", t);
      return { kind: "uint", bits };
    }
    m = /^int(\d*)$/.exec(t);
    if (m) {
      const bits = m[1] === "" ? 256 : Number(m[1]);
      if (bits < 8 || bits > 256 || bits % 8) throw new SafetyError("ABI_TYPE_UNSUPPORTED", t);
      return { kind: "int", bits };
    }
    m = /^bytes(\d+)$/.exec(t);
    if (m && Number(m[1]) >= 1 && Number(m[1]) <= 32) return { kind: "bytesN", n: Number(m[1]) };
    throw new SafetyError("ABI_TYPE_UNSUPPORTED", String(t));
  }
  if (t && typeof t === "object") {
    if (Array.isArray(t.tuple)) return { kind: "tuple", of: t.tuple.map(normType) };
    if (t.array !== undefined) return { kind: "array", of: normType(t.array) };
  }
  throw new SafetyError("ABI_TYPE_UNSUPPORTED", "unrecognized type descriptor");
}

const isDyn = (t) => t.kind === "bytes" || t.kind === "string" || t.kind === "array" || (t.kind === "tuple" && t.of.some(isDyn));
const headSize = (t) => (isDyn(t) || t.kind !== "tuple" ? 32 : t.of.reduce((s, x) => s + headSize(x), 0));
const wordHex = (n) => n.toString(16).padStart(64, "0");

function toBigStrict(name, v) {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  throw new SafetyError("ABI_ENCODE_ERROR", `${name} must be a BigInt or safe integer`);
}

function padBytesRight(hex) {
  const padded = Math.ceil(hex.length / 64) * 64;
  return hex.padEnd(padded, "0");
}

function encodeValue(t, v) {
  switch (t.kind) {
    case "uint": {
      const x = toBigStrict(`uint${t.bits}`, v);
      if (x < 0n || x >= 1n << BigInt(t.bits)) throw new SafetyError("ABI_ENCODE_ERROR", `uint${t.bits} out of range`);
      return wordHex(x);
    }
    case "int": {
      const x = toBigStrict(`int${t.bits}`, v);
      const lim = 1n << BigInt(t.bits - 1);
      if (x < -lim || x >= lim) throw new SafetyError("ABI_ENCODE_ERROR", `int${t.bits} out of range`);
      return wordHex(x < 0n ? (1n << 256n) + x : x);
    }
    case "address": {
      const a = reqAddress("address", v);
      return a.slice(2).padStart(64, "0");
    }
    case "bool": {
      if (typeof v !== "boolean") throw new SafetyError("ABI_ENCODE_ERROR", "bool value must be boolean");
      return wordHex(v ? 1n : 0n);
    }
    case "bytesN": {
      if (typeof v !== "string" || !/^0x[0-9a-fA-F]*$/.test(v)) throw new SafetyError("ABI_ENCODE_ERROR", `bytes${t.n} hex invalid`);
      const raw = v.slice(2).toLowerCase();
      if (raw.length !== t.n * 2) throw new SafetyError("ABI_ENCODE_ERROR", `bytes${t.n} wrong length`);
      return raw.padEnd(64, "0");
    }
    case "bytes": {
      if (typeof v !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(v)) {
        throw new SafetyError("ABI_ENCODE_ERROR", "bytes value must be even-length 0x hex");
      }
      const raw = v.slice(2).toLowerCase();
      return wordHex(BigInt(raw.length / 2)) + padBytesRight(raw);
    }
    case "string": {
      if (typeof v !== "string") throw new SafetyError("ABI_ENCODE_ERROR", "string value must be string");
      const raw = Buffer.from(v, "utf8").toString("hex");
      return wordHex(BigInt(raw.length / 2)) + padBytesRight(raw);
    }
    case "tuple": {
      if (!Array.isArray(v) || v.length !== t.of.length) {
        throw new SafetyError("ABI_ENCODE_ERROR", `tuple length mismatch (expected ${t.of.length})`);
      }
      return encodeTupleBody(t.of, v);
    }
    case "array": {
      if (!Array.isArray(v)) throw new SafetyError("ABI_ENCODE_ERROR", "array value must be Array");
      const elemTypes = v.map(() => t.of);
      return wordHex(BigInt(v.length)) + encodeTupleBody(elemTypes, v);
    }
    default:
      throw new SafetyError("ABI_TYPE_UNSUPPORTED", t.kind);
  }
}

function encodeTupleBody(types, values) {
  const heads = new Array(types.length);
  const tails = [];
  const headTotalBytes = types.reduce((s, t) => s + headSize(t), 0);
  let tailOffsetBytes = headTotalBytes;
  for (let i = 0; i < types.length; i++) {
    const t = types[i];
    if (isDyn(t)) {
      heads[i] = wordHex(BigInt(tailOffsetBytes));
      const enc = encodeValue(t, values[i]);
      tails.push(enc);
      tailOffsetBytes += enc.length / 2;
    } else {
      heads[i] = encodeValue(t, values[i]);
    }
  }
  return heads.join("") + tails.join("");
}

/** Pure-BigInt Solidity ABI encoder. Returns 0x-prefixed hex. */
export function abiEncode(types, values) {
  if (!Array.isArray(types) || !Array.isArray(values) || types.length !== values.length) {
    throw new SafetyError("ABI_ENCODE_ERROR", "types/values length mismatch");
  }
  const norm = types.map(normType);
  return `0x${encodeTupleBody(norm, values)}`;
}

function readWord(hex, byteOff) {
  const start = byteOff * 2;
  const end = start + 64;
  if (byteOff < 0 || end > hex.length) {
    throw new SafetyError("ABI_DECODE_ERROR", `truncated ABI payload at offset ${byteOff}`);
  }
  return BigInt(`0x${hex.slice(start, end)}`);
}

function readSafeOffset(hex, baseByte, slotByte) {
  const rel = readWord(hex, slotByte);
  const maxBytes = BigInt(hex.length / 2);
  if (rel > maxBytes || BigInt(baseByte) + rel > maxBytes) {
    throw new SafetyError("ABI_DECODE_ERROR", `ABI offset out of bounds (${rel})`);
  }
  return baseByte + Number(rel);
}

function decodeValue(t, hex, baseByte, posByte) {
  switch (t.kind) {
    case "uint": {
      const w = readWord(hex, posByte);
      if (t.bits < 256 && w >> BigInt(t.bits) !== 0n) {
        throw new SafetyError("ABI_DECODE_ERROR", `uint${t.bits} high bits non-zero`);
      }
      return w;
    }
    case "int": {
      const w = readWord(hex, posByte);
      const signed = BigInt.asIntN(256, w);
      const lim = 1n << BigInt(t.bits - 1);
      if (signed < -lim || signed >= lim) {
        throw new SafetyError("ABI_DECODE_ERROR", `int${t.bits} out of range`);
      }
      return signed;
    }
    case "address": {
      const w = readWord(hex, posByte);
      if (w >> 160n !== 0n) throw new SafetyError("ABI_DECODE_ERROR", "address high bits non-zero");
      return `0x${w.toString(16).padStart(40, "0")}`;
    }
    case "bool": {
      const w = readWord(hex, posByte);
      if (w !== 0n && w !== 1n) throw new SafetyError("ABI_DECODE_ERROR", "bool word is not 0 or 1");
      return w === 1n;
    }
    case "bytesN": {
      readWord(hex, posByte);
      const raw = hex.slice(posByte * 2, posByte * 2 + 64);
      const tail = raw.slice(t.n * 2);
      if (!/^0*$/.test(tail)) throw new SafetyError("ABI_DECODE_ERROR", `bytes${t.n} non-zero right padding`);
      return `0x${raw.slice(0, t.n * 2)}`;
    }
    case "bytes": {
      const lenBig = readWord(hex, posByte);
      const maxBytes = BigInt(hex.length / 2);
      if (lenBig > maxBytes || BigInt(posByte + 32) + lenBig > maxBytes) {
        throw new SafetyError("ABI_DECODE_ERROR", "bytes length exceeds payload");
      }
      const len = Number(lenBig);
      const start = (posByte + 32) * 2;
      return `0x${hex.slice(start, start + len * 2)}`;
    }
    case "string": {
      const bytesHex = decodeValue({ kind: "bytes" }, hex, baseByte, posByte);
      return Buffer.from(bytesHex.slice(2), "hex").toString("utf8");
    }
    case "tuple": {
      return decodeTupleBody(t.of, hex, posByte);
    }
    case "array": {
      const lenBig = readWord(hex, posByte);
      const maxItems = BigInt(Math.floor((hex.length / 2 - (posByte + 32)) / 32));
      if (lenBig > maxItems) throw new SafetyError("ABI_DECODE_ERROR", "array length exceeds payload");
      const len = Number(lenBig);
      const elemTypes = Array.from({ length: len }, () => t.of);
      return decodeTupleBody(elemTypes, hex, posByte + 32);
    }
    default:
      throw new SafetyError("ABI_TYPE_UNSUPPORTED", t.kind);
  }
}

function decodeTupleBody(types, hex, baseByte) {
  const out = new Array(types.length);
  let cursor = baseByte;
  for (let i = 0; i < types.length; i++) {
    const t = types[i];
    if (isDyn(t)) {
      const target = readSafeOffset(hex, baseByte, cursor);
      out[i] = decodeValue(t, hex, baseByte, target);
      cursor += 32;
    } else {
      out[i] = decodeValue(t, hex, baseByte, cursor);
      cursor += headSize(t);
    }
  }
  return out;
}

/** Pure-BigInt Solidity ABI decoder. Accepts 0x-prefixed hex. */
export function abiDecode(types, hexData) {
  if (typeof hexData !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(hexData)) {
    throw new SafetyError("ABI_DECODE_ERROR", "returnData is not valid even-length 0x hex");
  }
  const norm = types.map(normType);
  const body = hexData.slice(2).toLowerCase();
  return decodeTupleBody(norm, body, 0);
}

/** Read a single 32-byte ABI word at index `idx` as BigInt, or null if truncated/invalid. */
export function abiWord(hexData, idx) {
  if (typeof hexData !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(hexData)) return null;
  const start = 2 + 64 * idx;
  const end = start + 64;
  if (hexData.length < end) return null;
  return BigInt(`0x${hexData.slice(start, end)}`);
}

/** Build a typed function encoder/decoder descriptor from canonical Solidity signature and output types. */
export function abiFn(signature, inputTypes, outputTypes) {
  const sel = selector(signature);
  return Object.freeze({
    signature,
    selector: sel,
    data(args = []) {
      const encoded = inputTypes.length ? abiEncode(inputTypes, args).slice(2) : "";
      return `${sel}${encoded}`;
    },
    decode(hexData) {
      return abiDecode(outputTypes, hexData);
    },
  });
}

export const FN_AGGREGATE3 = abiFn(
  "aggregate3((address,bool,bytes)[])",
  [{ array: { tuple: ["address", "bool", "bytes"] } }],
  [{ array: { tuple: ["bool", "bytes"] } }],
);

// ---------------------------------------------------------------------------------------------------------------
// 4. Strictly Read-Only Chain-999 Failover JSON-RPC Client & Multicall3 Batching
// ---------------------------------------------------------------------------------------------------------------
export class RpcTransportError extends Error {
  constructor(message, { network = true } = {}) {
    super(redactUrl(message));
    this.name = "RpcTransportError";
    this.transport = true;
    this.network = network;
  }
}

export class RpcAnswerError extends Error {
  constructor(message, code, data) {
    super(redactUrl(message));
    this.name = "RpcAnswerError";
    this.code = code;
    this.data = data;
  }
}

/** Throws SafetyError BEFORE any network I/O if `method` is not in the 5-method read-only allowlist. */
export function assertReadOnlyMethod(method) {
  if (typeof method !== "string" || !READ_ONLY_RPC_METHODS.has(method)) {
    throw new SafetyError(
      "RPC_METHOD_FORBIDDEN",
      `method "${String(method)}" is blocked: only [${[...READ_ONLY_RPC_METHODS].join(", ")}] are allowed`,
    );
  }
  return method;
}

const QUANTITY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]*)$/;
export function quantityToBig(q, name = "quantity") {
  if (typeof q !== "string" || !QUANTITY_RE.test(q)) {
    throw new SafetyError("RPC_MALFORMED", `${name} is not a valid hex quantity`);
  }
  return BigInt(q);
}

export const toQuantity = (n) => `0x${reqBig("quantity", n, { min: 0n, max: MAX_UINT256 }).toString(16)}`;

export function makeRpc(url, { fetchImpl = globalThis.fetch, timeoutMs = 8000, retries = 1, retryDelayMs = 150 } = {}) {
  if (typeof url !== "string" || !/^https?:\/\//i.test(url)) {
    throw new SafetyError("RPC_URL_INVALID", "RPC URL must be http(s)");
  }
  if (typeof fetchImpl !== "function") throw new SafetyError("RPC_NO_FETCH", "no fetch implementation");
  const redacted = redactUrl(url);
  let nextId = 1;

  async function post(body) {
    let last;
    for (let attempt = 0; attempt <= retries; attempt++) {
      try {
        const res = await fetchImpl(url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(timeoutMs),
        });
        if (!res || !res.ok) {
          throw new RpcTransportError(`RPC HTTP ${res?.status ?? "?"} from ${redacted}`, {
            network: !res || res.status >= 500 || res.status === 429,
          });
        }
        const text = await res.text();
        try {
          return JSON.parse(text);
        } catch {
          throw new RpcTransportError(`RPC non-JSON response from ${redacted}`, { network: true });
        }
      } catch (e) {
        last = e instanceof RpcTransportError
          ? e
          : new RpcTransportError(`RPC request to ${redacted} failed: ${errText(e, 120)}`, { network: true });
        if (attempt < retries) await sleep(retryDelayMs);
      }
    }
    throw last;
  }

  async function call(method, params = []) {
    assertReadOnlyMethod(method);
    const id = nextId++;
    const out = await post({ jsonrpc: "2.0", id, method, params });
    if (!out || typeof out !== "object" || Array.isArray(out)) {
      throw new RpcTransportError(`RPC malformed response from ${redacted}`);
    }
    if (out.id !== id) throw new RpcTransportError(`RPC response id mismatch from ${redacted}`);
    if (out.error) throw new RpcAnswerError(out.error.message || "rpc error", out.error.code, out.error.data);
    if (!("result" in out) || out.result === undefined) {
      throw new RpcTransportError(`RPC missing result from ${redacted}`);
    }
    return out.result;
  }

  return { call, redacted };
}

/**
 * Failover read-only RPC client pinned to HyperEVM chainId === 999 by default.
 * Rejects non-allowlisted methods BEFORE fetch() and bans any endpoint reporting wrong chainId.
 */
export function makeFailoverRpc(
  urls,
  {
    expectChainId = HYPEREVM_CHAIN_ID,
    onSwitch = () => {},
    now = () => Date.now(),
    primaryRetryMs = 60_000,
    clientFactory = makeRpc,
    ...opts
  } = {},
) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) throw new SafetyError("RPC_NO_ENDPOINTS", "at least one RPC URL is required");
  const expectedBig = expectChainId === null ? null : BigInt(expectChainId);
  const clients = list.map((u) => clientFactory(u, opts));
  const verified = new Array(list.length).fill(expectedBig === null);
  const banned = new Array(list.length).fill(false);
  const failures = new Array(list.length).fill(0);
  let active = 0;
  let lastSwitchAt = 0;

  async function verifyChain(i) {
    if (verified[i] || banned[i]) return !banned[i];
    const got = quantityToBig(await clients[i].call("eth_chainId", []), "chainId");
    if (got !== expectedBig) {
      banned[i] = true;
      throw new SafetyError("RPC_WRONG_CHAIN", `${clients[i].redacted} answers chain ${got}, expected ${expectedBig}`);
    }
    verified[i] = true;
    return true;
  }

  async function call(method, params = []) {
    assertReadOnlyMethod(method);
    if (active !== 0 && now() - lastSwitchAt >= primaryRetryMs && !banned[0]) active = 0;
    let lastErr = null;
    let wrongChainCount = 0;
    let triedCount = 0;
    for (let step = 0; step < list.length; step++) {
      const i = (active + step) % list.length;
      if (banned[i]) continue;
      triedCount++;
      try {
        await verifyChain(i);
        const out = await clients[i].call(method, params);
        if (i !== active) {
          onSwitch(clients[active].redacted, clients[i].redacted);
          active = i;
          lastSwitchAt = now();
        }
        return out;
      } catch (e) {
        if (e instanceof RpcAnswerError) throw e;
        if (e instanceof SafetyError && e.code === "RPC_WRONG_CHAIN") {
          wrongChainCount++;
          lastErr = e;
          continue;
        }
        if (!(e && e.transport) && !(e instanceof SafetyError && e.code === "RPC_MALFORMED")) throw e;
        failures[i]++;
        lastErr = e;
      }
    }
    if (wrongChainCount > 0 && wrongChainCount === triedCount) {
      throw lastErr;
    }
    if (banned.every(Boolean)) {
      throw new SafetyError("RPC_WRONG_CHAIN", `all ${list.length} endpoint(s) banned for wrong chain (expected ${expectedBig})`);
    }
    throw new SafetyError("RPC_ALL_ENDPOINTS_FAILED", `${list.length} endpoint(s) failed: ${errText(lastErr, 140)}`);
  }

  return {
    call,
    endpoints: clients.map((c) => c.redacted),
    get activeEndpoint() {
      return clients[active].redacted;
    },
    failures,
  };
}

const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;

export async function getBlockNumber(rpc) {
  return quantityToBig(await rpc.call("eth_blockNumber", []), "blockNumber");
}

export async function getHead(rpc) {
  const b = await rpc.call("eth_getBlockByNumber", ["latest", false]);
  if (!b || typeof b !== "object") throw new SafetyError("RPC_MALFORMED", "latest block missing");
  const number = quantityToBig(b.number, "block.number");
  const timestampS = quantityToBig(b.timestamp, "block.timestamp");
  if (timestampS <= 0n) throw new SafetyError("RPC_MALFORMED", "block.timestamp is zero");
  const baseFeePerGas = b.baseFeePerGas == null ? null : quantityToBig(b.baseFeePerGas, "block.baseFeePerGas");
  return { number, timestampS, timestampMs: timestampS * 1000n, baseFeePerGas };
}

export async function getGasPriceWei(rpc) {
  const p = quantityToBig(await rpc.call("eth_gasPrice", []), "gasPrice");
  if (p <= 0n) throw new SafetyError("RPC_MALFORMED", "gas price is zero");
  return p;
}

export async function ethCall(rpc, to, data, blockTag = "latest") {
  reqAddress("to", to);
  if (typeof data !== "string" || !HEX_DATA_RE.test(data)) {
    throw new SafetyError("INVALID_INPUT", "eth_call data must be 0x hex");
  }
  const out = await rpc.call("eth_call", [{ to, data }, blockTag]);
  if (typeof out !== "string" || !HEX_DATA_RE.test(out)) {
    throw new SafetyError("RPC_MALFORMED", "eth_call result is not hex data");
  }
  return out;
}

/**
 * Batch arbitrary read calls (HyperCore precompiles + HyperEVM DEX pool calls) into Multicall3.aggregate3.
 * Default chunkSize = 200 so a full HyperCore + HyperEVM snapshot lands in a single atomic eth_call!
 */
export async function multicall3(rpc, calls, { blockTag = "latest", address = MULTICALL3_ADDRESS, chunkSize = 200 } = {}) {
  if (!Array.isArray(calls)) throw new SafetyError("INVALID_INPUT", "calls must be an array");
  if (!calls.length) return [];
  reqInt("chunkSize", chunkSize, { min: 1, max: 1000 });
  const out = [];
  for (let i = 0; i < calls.length; i += chunkSize) {
    const chunk = calls.slice(i, i + chunkSize);
    const data = FN_AGGREGATE3.data([
      chunk.map((c) => [reqAddress("call.target", c.target), c.allowFailure !== false, c.callData]),
    ]);
    const raw = await ethCall(rpc, address, data, blockTag);
    const [rows] = FN_AGGREGATE3.decode(raw);
    if (rows.length !== chunk.length) {
      throw new SafetyError("MULTICALL_LENGTH_MISMATCH", `${rows.length} results for ${chunk.length} calls`);
    }
    for (const [success, returnData] of rows) out.push({ success, returnData });
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// 5. Atomic persistence, size-rotated events.jsonl, HALT kill switch & persisted rolling circuit breaker
// ---------------------------------------------------------------------------------------------------------------
export function atomicWriteFileSync(file, data) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
  const fd = fs.openSync(tmp, "w");
  try {
    fs.writeSync(fd, data);
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
  try {
    fs.renameSync(tmp, file);
  } catch (e) {
    try {
      fs.unlinkSync(tmp);
    } catch {
      /* best effort */
    }
    throw e;
  }
}

export function appendEvent(file, event, { maxBytes = 5 * 1024 * 1024, keep = 3 } = {}) {
  const line = `${safeJson(event)}\n`;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  let size = 0;
  try {
    size = fs.statSync(file).size;
  } catch (e) {
    if (e.code !== "ENOENT") throw e;
  }
  if (size > 0 && size + line.length > maxBytes) {
    for (let i = keep - 1; i >= 1; i--) {
      try {
        fs.renameSync(`${file}.${i}`, `${file}.${i + 1}`);
      } catch (e) {
        if (e.code !== "ENOENT") throw e;
      }
    }
    fs.renameSync(file, `${file}.1`);
    try {
      fs.unlinkSync(`${file}.${keep + 1}`);
    } catch {
      /* none */
    }
  }
  fs.appendFileSync(file, line);
}

export const haltFile = (stateDir) => path.join(stateDir, "HALT");

/** HALT present or unreadable => halted (fail closed). */
export function checkHalt(stateDir) {
  const file = haltFile(stateDir);
  try {
    const st = fs.statSync(file);
    if (!st.isFile()) return { halted: true, reason: "HALT_NON_FILE_PRESENT" };
    const text = fs.readFileSync(file, "utf8").trim();
    return { halted: true, reason: redactUrl(text || "HALT_FILE_PRESENT").slice(0, 160) };
  } catch (e) {
    if (e.code === "ENOENT") return { halted: false, reason: null };
    return { halted: true, reason: `HALT_UNREADABLE: ${errText(e, 120)}` };
  }
}

export function writeHalt(stateDir, reason) {
  atomicWriteFileSync(haltFile(stateDir), `${redactUrl(String(reason || "BREAKER_TRIPPED"))}\n`);
}

export function readJsonFile(file) {
  const text = fs.readFileSync(file, "utf8");
  return JSON.parse(text);
}

/**
 * Persisted rolling error/revert circuit breaker.
 * Corrupt or unreadable state file fails closed (`tripped: true`).
 * Tripping persists state AND writes HALT inside `stateDir`.
 */
export function createCircuitBreaker({
  stateDir,
  maxRevertGasUsdMicro = 25n * USD_MICRO,
  revertWindowMs = 3_600_000,
  maxConsecutiveReverts = 3,
  now = () => Date.now(),
}) {
  reqBig("maxRevertGasUsdMicro", maxRevertGasUsdMicro, { min: 0n });
  reqInt("revertWindowMs", revertWindowMs, { min: 1_000, max: 7 * 86_400_000 });
  reqInt("maxConsecutiveReverts", maxConsecutiveReverts, { min: 1, max: 1000 });
  const file = path.join(stateDir, "breaker_state.json");

  function emptyState() {
    return { tripped: false, reason: null, consecutiveReverts: 0, events: [] };
  }

  function load() {
    try {
      const raw = readJsonFile(file);
      if (!raw || typeof raw !== "object" || typeof raw.tripped !== "boolean" || !Array.isArray(raw.events)) {
        return { tripped: true, reason: "BREAKER_STATE_CORRUPT", consecutiveReverts: maxConsecutiveReverts, events: [] };
      }
      const events = [];
      for (const ev of raw.events) {
        if (!ev || typeof ev.ts !== "number" || !Number.isFinite(ev.ts) || typeof ev.gasUsdMicro !== "string" || !/^\d+$/.test(ev.gasUsdMicro)) {
          return { tripped: true, reason: "BREAKER_STATE_CORRUPT", consecutiveReverts: maxConsecutiveReverts, events: [] };
        }
        events.push({ ts: ev.ts, gasUsdMicro: BigInt(ev.gasUsdMicro), reason: String(ev.reason || "") });
      }
      const consecutive = Number.isSafeInteger(raw.consecutiveReverts) && raw.consecutiveReverts >= 0 ? raw.consecutiveReverts : 0;
      return { tripped: raw.tripped, reason: raw.reason ? String(raw.reason) : null, consecutiveReverts: consecutive, events };
    } catch (e) {
      if (e.code === "ENOENT") return emptyState();
      return { tripped: true, reason: `BREAKER_STATE_CORRUPT: ${errText(e, 80)}`, consecutiveReverts: maxConsecutiveReverts, events: [] };
    }
  }

  function save(st) {
    atomicWriteFileSync(
      file,
      safeJson({
        schema: SCHEMA_VERSION,
        tripped: st.tripped,
        reason: st.reason,
        consecutiveReverts: st.consecutiveReverts,
        events: st.events.map((ev) => ({ ts: ev.ts, gasUsdMicro: ev.gasUsdMicro.toString(), reason: redactUrl(ev.reason) })),
      }),
    );
  }

  function prune(st, tsNow) {
    const cutoff = tsNow - revertWindowMs;
    st.events = st.events.filter((ev) => ev.ts >= cutoff && ev.ts <= tsNow + 60_000);
    return st;
  }

  function rollingGas(st) {
    return st.events.reduce((s, ev) => s + ev.gasUsdMicro, 0n);
  }

  function status() {
    const tsNow = now();
    const st = prune(load(), tsNow);
    const gas = rollingGas(st);
    let tripped = st.tripped;
    let reason = st.reason;
    if (!tripped && maxRevertGasUsdMicro > 0n && gas >= maxRevertGasUsdMicro) {
      tripped = true;
      reason = `ROLLING_REVERT_GAS_EXCEEDED (${formatScaled(gas, 6)} >= ${formatScaled(maxRevertGasUsdMicro, 6)} USD)`;
    }
    if (!tripped && st.consecutiveReverts >= maxConsecutiveReverts) {
      tripped = true;
      reason = `CONSECUTIVE_REVERTS_EXCEEDED (${st.consecutiveReverts} >= ${maxConsecutiveReverts})`;
    }
    return {
      tripped,
      reason,
      consecutiveReverts: st.consecutiveReverts,
      rollingRevertGasUsdMicro: gas,
      rollingRevertGasUsd: formatScaled(gas, 6),
      windowCount: st.events.length,
    };
  }

  function recordRevert({ gasUsdMicro = 0n, reason = "REVERT" } = {}) {
    reqBig("gasUsdMicro", gasUsdMicro, { min: 0n });
    const tsNow = now();
    const st = prune(load(), tsNow);
    st.events.push({ ts: tsNow, gasUsdMicro, reason: redactUrl(reason).slice(0, 120) });
    st.consecutiveReverts += 1;
    const gas = rollingGas(st);
    if (!st.tripped && maxRevertGasUsdMicro > 0n && gas >= maxRevertGasUsdMicro) {
      st.tripped = true;
      st.reason = `ROLLING_REVERT_GAS_EXCEEDED (${formatScaled(gas, 6)} >= ${formatScaled(maxRevertGasUsdMicro, 6)} USD)`;
    } else if (!st.tripped && st.consecutiveReverts >= maxConsecutiveReverts) {
      st.tripped = true;
      st.reason = `CONSECUTIVE_REVERTS_EXCEEDED (${st.consecutiveReverts} >= ${maxConsecutiveReverts})`;
    }
    save(st);
    if (st.tripped) writeHalt(stateDir, st.reason);
    return status();
  }

  function recordSuccess() {
    const tsNow = now();
    const st = prune(load(), tsNow);
    if (st.tripped) return status();
    if (st.consecutiveReverts !== 0) {
      st.consecutiveReverts = 0;
      save(st);
    }
    return status();
  }

  return { file, status, recordRevert, recordSuccess };
}

// ---------------------------------------------------------------------------------------------------------------
// 6. Coalesced non-overlapping async runner & small utilities
// ---------------------------------------------------------------------------------------------------------------
export function createCoalescedRunner(task, { onError = () => {} } = {}) {
  let running = null;
  let queued = false;
  const stats = { runs: 0, coalesced: 0 };

  async function loop() {
    try {
      do {
        queued = false;
        stats.runs += 1;
        try {
          await task();
        } catch (err) {
          try {
            onError(err);
          } catch {
            /* logging errors must not stop loop */
          }
        }
      } while (queued);
    } finally {
      running = null;
    }
  }

  function trigger() {
    if (running) {
      if (!queued) stats.coalesced += 1;
      queued = true;
      return running;
    }
    running = loop();
    return running;
  }

  return { trigger, isRunning: () => Boolean(running), stats: () => ({ ...stats }) };
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function splitList(raw) {
  return String(raw || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

/** Lightweight .env loader (never overwrites existing env vars). */
export function loadEnvFile(filePath, env = process.env) {
  let text;
  try {
    text = fs.readFileSync(filePath, "utf8");
  } catch (e) {
    if (e.code === "ENOENT") return false;
    throw e;
  }
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    if (env[key] === undefined) env[key] = val;
  }
  return true;
}
