/**
 * APEX Stablecoin Depeg, Curve StableSwap-NG & Protocol PSM Bot — shared read-only EVM RPC client,
 * pure-BigInt ABI/Multicall3 helpers, URL + secret-token redaction, STABLE_DEPEG_LIVE_ARMED=0 guard,
 * HALT kill switch, and persisted rolling revert-gas circuit breaker (Wave 19-B, Pure Lane A).
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: Node 20+/22 ESM built-ins plus the repo's own keepers_evm/evm_rpc.mjs (rpcProviderKey).
 * STRICTLY DISARMED: BROADCAST_CAPABLE === false, STABLE_DEPEG_LIVE_ARMED=0 enforced,
 * read-only JSON-RPC allowlist throws before any network I/O on write/send/signing methods.
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { Buffer } from "node:buffer";
import { fileURLToPath } from "node:url";
import { rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";

export const SCHEMA_VERSION = "apex.stablecoin_depeg_bot.v1";
export const BROADCAST_CAPABLE = false;

export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const BPS = 10_000n;
export const FEE_DENOMINATOR = 10n ** 10n;
export const A_PRECISION = 100n;
export const USD_MICRO = 1_000_000n;
export const Q96 = 1n << 96n;
export const Q192 = 1n << 192n;
export const MAX_UINT256 = (1n << 256n) - 1n;
export const MAX_SANE = 10n ** 60n;

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_STATE_DIR = path.resolve(MODULE_DIR, "..", "state", "paper", "stablecoin_depeg_bot");

// ---------------------------------------------------------------------------------------------------------------
// 1. URL redaction, secret-token scrubbing & safe BigInt JSON serialization
// ---------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

const SECRET_SCRUB_PATTERNS = [
  // Bearer / Basic authorization headers & inline auth tokens
  [/\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi, "$1 ***"],
  // Common vendor API tokens (OpenAI/Anthropic sk-, GitHub PAT, AWS AKIA)
  [/\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b/g, "sk-***"],
  [/\bgh[pousr]_[A-Za-z0-9]{12,}\b/g, "gh_***"],
  [/\bAKIA[0-9A-Z]{16}\b/g, "AKIA***"],
  // Explicit key/secret/token/api-key/password key-value pairs in headers, logs, or error bodies
  [
    /(\b(?:api[_-]?key|x-api-key|access[_-]?token|auth[_-]?token|private[_-]?key|secret(?:[_-]?key)?|password|apikey)\s*[:=]\s*["']?)[^\s"',;})\\]{4,}/gi,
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
// 2. Fail-closed BigInt validators, exact arithmetic & STABLE_DEPEG_LIVE_ARMED=0 guard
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
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  const p = a * b;
  if (p >= 0n) return p / d;
  return -((-p + d - 1n) / d);
}

export function mulDivCeil(a, b, d) {
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  const p = a * b;
  if (p === 0n) return 0n;
  if (p > 0n) return (p - 1n) / d + 1n;
  return -((-p) / d);
}

export function ceilDiv(a, d) {
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  return a <= 0n ? 0n : (a - 1n) / d + 1n;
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

/** Scale an unsigned integer with `decimals` decimal places into WAD (1e18). */
export function scaleToWad(raw, decimals) {
  reqBig("raw", raw);
  reqInt("decimals", decimals, { min: 0, max: 36 });
  if (decimals === 18) return raw;
  if (decimals < 18) return raw * 10n ** BigInt(18 - decimals);
  return raw / 10n ** BigInt(decimals - 18);
}

/** Scale an integer with `decimals` decimal places into USD micro-units (1e6). */
export function scaleToUsdMicro(raw, decimals) {
  reqBig("raw", raw);
  reqInt("decimals", decimals, { min: 0, max: 36 });
  if (decimals === 6) return raw;
  if (decimals < 6) return raw * 10n ** BigInt(6 - decimals);
  return raw / 10n ** BigInt(decimals - 6);
}

/** Convert an integer token amount from `fromDecimals` to `toDecimals` (floor). */
export function scaleTokenAmount(raw, fromDecimals, toDecimals) {
  reqBig("raw", raw);
  reqInt("fromDecimals", fromDecimals, { min: 0, max: 36 });
  reqInt("toDecimals", toDecimals, { min: 0, max: 36 });
  if (fromDecimals === toDecimals) return raw;
  if (toDecimals > fromDecimals) return raw * 10n ** BigInt(toDecimals - fromDecimals);
  return raw / 10n ** BigInt(fromDecimals - toDecimals);
}

/** Parse plain non-negative decimal string ("12.5") into exact BigInt scaled by 10^decimals. */
export function parseDecimalToScaled(name, str, decimals) {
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

/** Format scaled BigInt (e.g. 12500000n at 6 decimals -> "12.5"). */
export function formatScaled(v, decimals) {
  const neg = v < 0n;
  const a = neg ? -v : v;
  const s = a.toString().padStart(decimals + 1, "0");
  const whole = s.slice(0, s.length - decimals);
  const frac = s.slice(s.length - decimals).replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}

export function parseFlag01(name, value, def = false) {
  if (value === undefined || value === null || value === "") return def;
  if (value === "0") return false;
  if (value === "1") return true;
  throw new SafetyError("FLAG_MALFORMED", `${name} must be 0 or 1`);
}

/**
 * STRICTLY DISARMED ENFORCEMENT:
 * STABLE_DEPEG_LIVE_ARMED must be "0" (or unset/empty, which defaults to "0").
 * Any value !== "0" (including "1", "true", "yes", " 0 ", malformed) fails closed with SafetyError
 * BEFORE any network I/O or scanning occurs.
 */
export function assertDisarmed(env = process.env) {
  const raw = env?.STABLE_DEPEG_LIVE_ARMED;
  if (raw === undefined || raw === null || raw === "" || raw === "0") return false;
  throw new SafetyError(
    "LIVE_ARMED_REFUSED",
    "STABLE_DEPEG_LIVE_ARMED must be 0: this Lane A build is strictly disarmed (read-only, no signer, no broadcast)",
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
 * Exact BigInt EIP-1559 execution gas cost in USD micro-units (1e6), ceiling-rounded so gas is never underestimated.
 * gasCostUsdMicro = ceil((gasUnits * (baseFeeWei + priorityFeeWei) * nativeTokenUsdMicro) / 1e18) + l1DataFeeUsdMicro
 */
export function computeEip1559GasCostUsdMicro({
  gasUnits,
  baseFeeWei,
  priorityFeeWei = 0n,
  nativeTokenUsdMicro,
  l1DataFeeUsdMicro = 0n,
}) {
  reqPos("gasUnits", gasUnits);
  reqBig("baseFeeWei", baseFeeWei);
  reqBig("priorityFeeWei", priorityFeeWei);
  reqPos("nativeTokenUsdMicro", nativeTokenUsdMicro);
  reqBig("l1DataFeeUsdMicro", l1DataFeeUsdMicro);
  const effectiveGasPriceWei = baseFeeWei + priorityFeeWei;
  if (effectiveGasPriceWei <= 0n) {
    throw new SafetyError("INVALID_INPUT", "effectiveGasPriceWei (baseFeeWei + priorityFeeWei) must be > 0");
  }
  const execGasUsdMicro = ceilDiv(gasUnits * effectiveGasPriceWei * nativeTokenUsdMicro, WAD);
  return execGasUsdMicro + l1DataFeeUsdMicro;
}

// ---------------------------------------------------------------------------------------------------------------
// 3. Pure-BigInt Keccak-256, ABI encoder/decoder, Multicall3 & Curve/CLMM/PSM read-only ABI helpers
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
const word = (n) => n.toString(16).padStart(64, "0");

function toBigStrict(name, v) {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  throw new SafetyError("ABI_ENCODE_ERROR", `${name} must be a BigInt`);
}

function padBytes(hex) {
  const padded = Math.ceil(hex.length / 64) * 64;
  return hex.padEnd(padded, "0");
}

function encodeValue(t, v) {
  switch (t.kind) {
    case "uint": {
      const x = toBigStrict("uint", v);
      if (x < 0n || x >= 1n << BigInt(t.bits)) throw new SafetyError("ABI_ENCODE_ERROR", `uint${t.bits} out of range`);
      return word(x);
    }
    case "int": {
      const x = toBigStrict("int", v);
      const lim = 1n << BigInt(t.bits - 1);
      if (x < -lim || x >= lim) throw new SafetyError("ABI_ENCODE_ERROR", `int${t.bits} out of range`);
      return word(x < 0n ? (1n << 256n) + x : x);
    }
    case "address":
      return word(BigInt(reqAddress("address", v)));
    case "bool":
      if (typeof v !== "boolean") throw new SafetyError("ABI_ENCODE_ERROR", "bool expected");
      return word(v ? 1n : 0n);
    case "bytesN": {
      if (typeof v !== "string" || !new RegExp(`^0x[0-9a-fA-F]{${t.n * 2}}$`).test(v)) {
        throw new SafetyError("ABI_ENCODE_ERROR", `bytes${t.n} expected`);
      }
      return v.slice(2).toLowerCase().padEnd(64, "0");
    }
    case "bytes": {
      if (typeof v !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(v)) throw new SafetyError("ABI_ENCODE_ERROR", "bytes expected");
      const body = v.slice(2).toLowerCase();
      return word(BigInt(body.length / 2)) + padBytes(body);
    }
    case "string": {
      const body = Buffer.from(String(v), "utf8").toString("hex");
      return word(BigInt(body.length / 2)) + padBytes(body);
    }
    case "array":
      if (!Array.isArray(v)) throw new SafetyError("ABI_ENCODE_ERROR", "array expected");
      return word(BigInt(v.length)) + encodeSeq(v.map(() => t.of), v);
    case "tuple":
      if (!Array.isArray(v)) throw new SafetyError("ABI_ENCODE_ERROR", "tuple expected");
      return encodeSeq(t.of, v);
    default:
      throw new SafetyError("ABI_TYPE_UNSUPPORTED", t.kind);
  }
}

function encodeSeq(types, values) {
  if (types.length !== values.length) throw new SafetyError("ABI_ENCODE_ERROR", "arity mismatch");
  const hs = types.reduce((s, t) => s + headSize(t), 0);
  let head = "";
  let tail = "";
  for (let i = 0; i < types.length; i++) {
    if (isDyn(types[i])) {
      head += word(BigInt(hs + tail.length / 2));
      tail += encodeValue(types[i], values[i]);
    } else {
      head += encodeValue(types[i], values[i]);
    }
  }
  return head + tail;
}

export function abiEncode(types, values) {
  return `0x${encodeSeq(types.map(normType), values)}`;
}

function readWord(buf, p) {
  if (!Number.isSafeInteger(p) || p < 0 || p + 32 > buf.length) {
    throw new SafetyError("ABI_DECODE_ERROR", "read out of bounds");
  }
  return BigInt(`0x${buf.subarray(p, p + 32).toString("hex")}`);
}

function decodeStatic(t, buf, p) {
  switch (t.kind) {
    case "uint": {
      const x = readWord(buf, p);
      if (x >= 1n << BigInt(t.bits)) throw new SafetyError("ABI_DECODE_ERROR", `uint${t.bits} overflow`);
      return x;
    }
    case "int": {
      const raw = readWord(buf, p);
      const x = raw >= 1n << 255n ? raw - (1n << 256n) : raw;
      const lim = 1n << BigInt(t.bits - 1);
      if (x < -lim || x >= lim) throw new SafetyError("ABI_DECODE_ERROR", `int${t.bits} overflow`);
      return x;
    }
    case "address": {
      const x = readWord(buf, p);
      if (x >> 160n) throw new SafetyError("ABI_DECODE_ERROR", "address has dirty high bits");
      return `0x${x.toString(16).padStart(40, "0")}`;
    }
    case "bool": {
      const x = readWord(buf, p);
      if (x > 1n) throw new SafetyError("ABI_DECODE_ERROR", "bool out of range");
      return x === 1n;
    }
    case "bytesN":
      readWord(buf, p);
      return `0x${buf.subarray(p, p + t.n).toString("hex")}`;
    case "tuple":
      return decodeSeq(t.of, buf, p);
    default:
      throw new SafetyError("ABI_TYPE_UNSUPPORTED", t.kind);
  }
}

function decodeDynamic(t, buf, at) {
  if (t.kind === "bytes" || t.kind === "string") {
    const len = readWord(buf, at);
    if (len > BigInt(buf.length) || at + 32 + Number(len) > buf.length) {
      throw new SafetyError("ABI_DECODE_ERROR", "bytes length out of bounds");
    }
    const raw = buf.subarray(at + 32, at + 32 + Number(len));
    return t.kind === "string" ? raw.toString("utf8") : `0x${raw.toString("hex")}`;
  }
  if (t.kind === "array") {
    const n = readWord(buf, at);
    if (n * 32n > BigInt(buf.length)) throw new SafetyError("ABI_DECODE_ERROR", "array length out of bounds");
    return decodeSeq(new Array(Number(n)).fill(t.of), buf, at + 32);
  }
  if (t.kind === "tuple") return decodeSeq(t.of, buf, at);
  throw new SafetyError("ABI_TYPE_UNSUPPORTED", t.kind);
}

function decodeSeq(types, buf, base) {
  const out = [];
  let p = base;
  for (const t of types) {
    if (isDyn(t)) {
      const ofs = readWord(buf, p);
      if (ofs > BigInt(buf.length)) throw new SafetyError("ABI_DECODE_ERROR", "offset out of bounds");
      out.push(decodeDynamic(t, buf, base + Number(ofs)));
      p += 32;
    } else {
      out.push(decodeStatic(t, buf, p));
      p += headSize(t);
    }
  }
  return out;
}

export function abiDecode(types, hex) {
  if (typeof hex !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(hex)) {
    throw new SafetyError("ABI_DECODE_ERROR", "return data is not hex");
  }
  return decodeSeq(types.map(normType), Buffer.from(hex.slice(2), "hex"), 0);
}

export function defineFn(sig, inTypes, outTypes) {
  const sel = selector(sig);
  return {
    sig,
    selector: sel,
    inTypes,
    outTypes,
    data: (args = []) => sel + abiEncode(inTypes, args).slice(2),
    decode: (hex) => abiDecode(outTypes, hex),
  };
}

export const MULTICALL3_ADDRESS = "0xca11bde05977b3631167028862be2a173976ca11";

export const FN_AGGREGATE3 = defineFn(
  "aggregate3((address,bool,bytes)[])",
  [{ array: { tuple: ["address", "bool", "bytes"] } }],
  [{ array: { tuple: ["bool", "bytes"] } }],
);

// Curve StableSwap-NG read-only ABI descriptors
export const FN_CURVE_A_PRECISE = defineFn("A_precise()", [], ["uint256"]);
export const FN_CURVE_A = defineFn("A()", [], ["uint256"]);
export const FN_CURVE_FEE = defineFn("fee()", [], ["uint256"]);
export const FN_CURVE_OFFPEG_FEE_MULT = defineFn("offpeg_fee_multiplier()", [], ["uint256"]);
export const FN_CURVE_BALANCES = defineFn("balances(uint256)", ["uint256"], ["uint256"]);
export const FN_CURVE_GET_BALANCES = defineFn("get_balances()", [], ["uint256[]"]);
export const FN_CURVE_STORED_RATES = defineFn("stored_rates()", [], ["uint256[]"]);
export const FN_CURVE_GET_DY = defineFn("get_dy(int128,int128,uint256)", ["int128", "int128", "uint256"], ["uint256"]);
export const FN_CURVE_COINS = defineFn("coins(uint256)", ["uint256"], ["address"]);

// UniV3 / CLMM 1bp pool read-only ABI descriptors
export const FN_SLOT0 = defineFn("slot0()", [], ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]);
export const FN_LIQUIDITY = defineFn("liquidity()", [], ["uint128"]);
export const FN_FEE = defineFn("fee()", [], ["uint24"]);

// ERC-20 read-only ABI descriptors
export const FN_BALANCE_OF = defineFn("balanceOf(address)", ["address"], ["uint256"]);
export const FN_DECIMALS = defineFn("decimals()", [], ["uint8"]);

// Protocol PSM read-only ABI descriptors (Sky LitePSM, Aave GHO GSM, Bucket/Felix PSM)
export const FN_PSM_TIN = defineFn("tin()", [], ["uint256"]);
export const FN_PSM_TOUT = defineFn("tout()", [], ["uint256"]);
export const FN_PSM_POCKET = defineFn("pocket()", [], ["address"]);
export const FN_GSM_EXPOSURE_CAP = defineFn("getExposureCap()", [], ["uint128"]);
export const FN_GSM_AVAILABLE_UNDERLYING = defineFn("getAvailableUnderlyingExposure()", [], ["uint128"]);
export const FN_GSM_IS_FROZEN = defineFn("getIsFrozen()", [], ["bool"]);
export const FN_GSM_IS_SEIZED = defineFn("getIsSeized()", [], ["bool"]);

// ---------------------------------------------------------------------------------------------------------------
// 4. Read-only JSON-RPC client with strict allowlist & endpoint failover
// ---------------------------------------------------------------------------------------------------------------
export const READ_ONLY_METHODS = Object.freeze(new Set([
  "eth_chainId",
  "eth_blockNumber",
  "eth_getBlockByNumber",
  "eth_call",
  "eth_gasPrice",
  "eth_getCode",
  "eth_getLogs",
  "eth_getBalance",
  "eth_feeHistory",
  "eth_estimateGas",
  "eth_maxPriorityFeePerGas",
  "net_version",
]));

/** Fail-closed guard: any method outside READ_ONLY_METHODS throws BEFORE any network I/O. */
export function assertReadOnlyMethod(method) {
  if (typeof method !== "string" || !READ_ONLY_METHODS.has(method)) {
    throw new SafetyError("RPC_METHOD_FORBIDDEN", `${String(method).slice(0, 48)} is not on the read-only allowlist`);
  }
}

export class RpcTransportError extends Error {
  constructor(message, { network = false } = {}) {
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

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function quantityToBig(q, name = "quantity") {
  if (typeof q !== "string" || !/^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/.test(q)) {
    throw new SafetyError("RPC_MALFORMED", `${name} is not a valid quantity`);
  }
  return BigInt(q);
}

export const toQuantity = (n) => `0x${n.toString(16)}`;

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

  return { call, url: undefined, redacted };
}

export function makeFailoverRpc(
  urls,
  { expectChainId, onSwitch = () => {}, now = () => Date.now(), primaryRetryMs = 60_000, clientFactory = makeRpc, ...opts } = {},
) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) throw new SafetyError("RPC_NO_ENDPOINTS", "at least one RPC URL is required");
  const clients = list.map((u) => clientFactory(u, opts));
  const verified = new Array(list.length).fill(expectChainId === undefined);
  const banned = new Array(list.length).fill(false);
  let active = 0;
  let lastSwitchAt = 0;
  const failures = new Array(list.length).fill(0);

  async function verifyChain(i) {
    if (verified[i] || banned[i]) return !banned[i];
    const got = quantityToBig(await clients[i].call("eth_chainId", []), "chainId");
    if (got !== BigInt(expectChainId)) {
      banned[i] = true;
      throw new SafetyError("RPC_WRONG_CHAIN", `${clients[i].redacted} answers chain ${got}, expected ${expectChainId}`);
    }
    verified[i] = true;
    return true;
  }

  async function call(method, params = []) {
    assertReadOnlyMethod(method);
    if (active !== 0 && now() - lastSwitchAt >= primaryRetryMs && !banned[0]) active = 0;
    let lastErr;
    for (let step = 0; step < list.length; step++) {
      const i = (active + step) % list.length;
      if (banned[i]) continue;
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
          lastErr = e;
          continue;
        }
        if (!(e && e.transport) && !(e instanceof SafetyError && e.code === "RPC_MALFORMED")) throw e;
        failures[i]++;
        lastErr = e;
      }
    }
    throw new SafetyError("RPC_ALL_ENDPOINTS_FAILED", `${list.length} endpoint(s) failed: ${errText(lastErr, 140)}`);
  }

  // W69 attack matrix: one read client per DISTINCT provider (registrable domain, keepers_evm rpcProviderKey) over this
  // list's own endpoints, for the quorum reads (pinQuorumScan / quorumAt). A provider asks its own endpoints in order on
  // a transport failure only. Nothing but a proven chain id is remembered between calls: a provider that is down now is
  // asked again on the next call (never benched for the life of the process).
  const groups = new Map();
  list.forEach((u, i) => {
    const key = rpcProviderKey(u);
    if (key) groups.set(key, [...(groups.get(key) ?? []), i]);
  });
  const providers = Object.freeze([...groups].map(([provider, idxs]) => Object.freeze({
    provider,
    async call(method, params = []) {
      assertReadOnlyMethod(method);
      let lastErr;
      for (const i of idxs) {
        if (banned[i]) continue;
        try {
          await verifyChain(i);
          return await clients[i].call(method, params);
        } catch (e) {
          if (e instanceof RpcAnswerError) throw e;
          lastErr = e;
          if (e instanceof SafetyError && e.code === "RPC_WRONG_CHAIN") continue;
          if (!(e && e.transport) && !(e instanceof SafetyError && e.code === "RPC_MALFORMED")) throw e;
          failures[i]++;
        }
      }
      throw lastErr ?? new SafetyError("RPC_ALL_ENDPOINTS_FAILED", `provider ${provider}: no usable endpoint`);
    },
  })));

  return {
    call,
    // the chain every endpoint is verified against (eth_chainId) before its first read; undefined when unpinned
    chainId: expectChainId === undefined ? undefined : Number(expectChainId),
    endpoints: clients.map((c) => c.redacted),
    providers,
    get activeEndpoint() {
      return clients[active].redacted;
    },
    failures,
  };
}

const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;
const BLOCK_HASH_RE = /^0x[0-9a-fA-F]{64}$/;

export async function getHead(rpc) {
  const b = await rpc.call("eth_getBlockByNumber", ["latest", false]);
  if (!b || typeof b !== "object") throw new SafetyError("RPC_MALFORMED", "latest block missing");
  const number = quantityToBig(b.number, "block.number");
  const timestampS = quantityToBig(b.timestamp, "block.timestamp");
  if (timestampS <= 0n) throw new SafetyError("RPC_MALFORMED", "block.timestamp is zero");
  const baseFeePerGas = b.baseFeePerGas == null ? null : quantityToBig(b.baseFeePerGas, "block.baseFeePerGas");
  const hash = typeof b.hash === "string" && BLOCK_HASH_RE.test(b.hash) ? b.hash.toLowerCase() : null;
  return { number, hash, timestampS, baseFeePerGas };
}

export async function getGasPriceWei(rpc) {
  const p = quantityToBig(await rpc.call("eth_gasPrice", []), "gasPrice");
  if (p <= 0n) throw new SafetyError("RPC_MALFORMED", "gas price is zero");
  return p;
}

export async function getEip1559FeeWei(rpc, head = null) {
  // The tip read does not depend on the head: both start together (one round trip, not two). A failed or malformed tip
  // (some L2 / alt-EVM RPCs omit eth_maxPriorityFeePerGas) resolves to null, so it can never reject unhandled when the
  // head read throws first.
  const tipRead = Promise.resolve()
    .then(() => rpc.call("eth_maxPriorityFeePerGas", []))
    .then((tipHex) => quantityToBig(tipHex, "maxPriorityFeePerGas"))
    .catch(() => null);
  const blk = head ?? (await getHead(rpc));
  if (blk.baseFeePerGas != null && blk.baseFeePerGas > 0n) {
    const priorityFeeWei = (await tipRead) ?? 100_000_000n; // 0.1 gwei conservative fallback tip
    return { baseFeeWei: blk.baseFeePerGas, priorityFeeWei, blockNumber: blk.number, blockHash: blk.hash ?? null, blockTimestampS: blk.timestampS };
  }
  const gasPriceWei = await getGasPriceWei(rpc);
  return { baseFeeWei: gasPriceWei, priorityFeeWei: 0n, blockNumber: blk.number, blockHash: blk.hash ?? null, blockTimestampS: blk.timestampS };
}

export async function ethCall(rpc, to, data, blockTag = "latest") {
  const out = await rpc.call("eth_call", [{ to, data }, blockTag]);
  if (typeof out !== "string" || !HEX_DATA_RE.test(out)) {
    throw new SafetyError("RPC_MALFORMED", "eth_call result is not hex data");
  }
  return out;
}

export async function multicall3(rpc, calls, { blockTag = "latest", address = MULTICALL3_ADDRESS, chunkSize = 150 } = {}) {
  const out = [];
  for (let i = 0; i < calls.length; i += chunkSize) {
    const chunk = calls.slice(i, i + chunkSize);
    const data = FN_AGGREGATE3.data([chunk.map((c) => [reqAddress("call.target", c.target), true, c.callData])]);
    const raw = await ethCall(rpc, address, data, blockTag);
    const [rows] = FN_AGGREGATE3.decode(raw);
    if (rows.length !== chunk.length) {
      throw new SafetyError("MULTICALL_LENGTH_MISMATCH", `${rows.length} results for ${chunk.length} calls`);
    }
    for (const [success, returnData] of rows) out.push({ success, returnData });
  }
  return out;
}

export async function callMany(rpc, items, opts = {}) {
  if (!items.length) return [];
  if (rpc?.quorum) return callManyQuorum(rpc.quorum, items, opts);
  const raw = await multicall3(
    rpc,
    items.map((it) => ({ target: it.target, callData: it.fn.data(it.args ?? []) })),
    opts,
  );
  return raw.map((r, i) => {
    if (!r.success) return { ok: false, error: "CALL_REVERTED", value: null };
    try {
      return { ok: true, value: items[i].fn.decode(r.returnData) };
    } catch (e) {
      return { ok: false, error: e.code || "DECODE_FAILED", value: null };
    }
  });
}

// ---------------------------------------------------------------------------------------------------------------
// 4b. W69 attack matrix: >= 2-provider pinned-block quorum reads (stablecoin_depeg_bot FORKED_HEAD / BASE_FEE_SPOOF /
//     REORG_BETWEEN_READS). The priced inputs are read at ONE block hash on every distinct provider in parallel and the
//     answers are compared value by value; the header (hash, time, base fee) is taken only where providers agree.
// ---------------------------------------------------------------------------------------------------------------
/** True when `rpc` (makeFailoverRpc) spans at least two distinct providers, so every read can be a quorum read. */
export const hasQuorumProviders = (rpc) => Array.isArray(rpc?.providers) && rpc.providers.length >= 2;

/** A JSON-RPC quantity in any equivalent encoding ("0x04" == "0x4"); null when it is not one. */
const lenientQuantity = (q) => (typeof q === "string" && /^0x[0-9a-fA-F]{1,64}$/.test(q) ? BigInt(q) : null);

/** A header as compared across providers: { number, hash, timestampS, baseFeePerGas } or null (not a usable header). */
function quorumHeader(b) {
  if (!b || typeof b !== "object") return null;
  const number = lenientQuantity(b.number);
  const timestampS = lenientQuantity(b.timestamp);
  const baseFeePerGas = b.baseFeePerGas == null ? null : lenientQuantity(b.baseFeePerGas);
  if (number === null || timestampS === null || timestampS <= 0n || typeof b.hash !== "string" || !BLOCK_HASH_RE.test(b.hash)) return null;
  if (b.baseFeePerGas != null && baseFeePerGas === null) return null;
  return { number, hash: b.hash.toLowerCase(), timestampS, baseFeePerGas };
}

/**
 * Pin the scan block on >= 2 distinct providers (rpc.providers), all in parallel:
 *   1. every provider's latest header; N = the highest block at least TWO providers have reached (honest providers one
 *      block apart confirm at the lower common block; a laggard below N is left out, never counted);
 *   2. block N from every provider whose head is past N (only those; none when all agree on the height);
 *   3. every answer for N must be the same block: another number or hash is SCAN_BLOCK_NOT_CANONICAL; the same hash
 *      with another timestamp or baseFeePerGas is SCAN_HEADER_MISMATCH; fewer than 2 distinct providers answering N is
 *      SCAN_BLOCK_UNCONFIRMED (a missing answer is never agreement); fewer than 2 usable heads is SCAN_QUORUM_UNMET.
 * The base fee is therefore never one endpoint's claim: it is the value every confirming provider gives for that hash.
 * Returns { number, hash, timestampS, baseFeePerGas, providers: [provider keys that confirmed] }.
 */
export async function pinQuorumBlock(rpc) {
  const providers = hasQuorumProviders(rpc) ? rpc.providers : [];
  if (providers.length < 2) throw new SafetyError("SCAN_QUORUM_UNMET", `${providers.length} distinct provider(s) configured, 2 required`);
  const heads = await Promise.allSettled(providers.map((p) => p.call("eth_getBlockByNumber", ["latest", false])));
  const usable = [];
  heads.forEach((h, i) => {
    const hdr = h.status === "fulfilled" ? quorumHeader(h.value) : null;
    if (hdr) usable.push({ p: providers[i], hdr });
  });
  if (usable.length < 2) {
    const why = heads.find((h) => h.status === "rejected")?.reason;
    throw new SafetyError("SCAN_QUORUM_UNMET", `${usable.length} of ${providers.length} provider(s) answered a usable head${why ? ` (${errText(why, 100)})` : ""}`);
  }
  const n = usable.map((u) => u.hdr.number).sort((a, b) => (a > b ? -1 : a < b ? 1 : 0))[1];
  const atN = await Promise.all(usable.filter((u) => u.hdr.number >= n).map(async (u) => {
    if (u.hdr.number === n) return { provider: u.p.provider, hdr: u.hdr };
    let b;
    try {
      b = await u.p.call("eth_getBlockByNumber", [toQuantity(n), false]);
    } catch {
      return null; // no answer (never agreement)
    }
    if (b === null || b === undefined) return null;
    return { provider: u.p.provider, hdr: quorumHeader(b), raw: true };
  }));
  const got = atN.filter(Boolean);
  const want = got.find((g) => g.hdr && g.hdr.number === n)?.hdr ?? null;
  for (const g of got) {
    if (!g.hdr || g.hdr.number !== n || g.hdr.hash !== want?.hash) {
      throw new SafetyError("SCAN_BLOCK_NOT_CANONICAL", `provider ${String(g.provider).slice(0, 48)} has block ${n} as ${String(g.hdr?.hash ?? "malformed").slice(0, 18)}…, another provider as ${String(want?.hash).slice(0, 18)}…`);
    }
    if (g.hdr.timestampS !== want.timestampS || g.hdr.baseFeePerGas !== want.baseFeePerGas) {
      throw new SafetyError("SCAN_HEADER_MISMATCH", `block ${n} ${want.hash.slice(0, 18)}…: provider ${String(g.provider).slice(0, 48)} claims timestamp ${g.hdr.timestampS} / baseFeePerGas ${g.hdr.baseFeePerGas}, another ${want.timestampS} / ${want.baseFeePerGas}`);
    }
  }
  const confirmed = [...new Set(got.map((g) => g.provider))];
  if (confirmed.length < 2) throw new SafetyError("SCAN_BLOCK_UNCONFIRMED", `block ${n} confirmed by ${confirmed.length} distinct provider(s), 2 required`);
  return { number: n, hash: want.hash, timestampS: want.timestampS, baseFeePerGas: want.baseFeePerGas, providers: confirmed };
}

/**
 * A read view of `rpc` pinned to `pin` ({ number, hash }): callMany through it runs ONE aggregate3 per chunk at
 * { blockHash, requireCanonical: true } on every distinct provider in parallel (see callManyQuorum). `codes`: the
 * refusal codes of this plane ({ disagreement, unmet }). `cacheKey` is the underlying client (per-client caches).
 */
export function quorumAt(rpc, pin, { disagreement = "SCAN_STATE_DISAGREEMENT", unmet = "SCAN_QUORUM_UNMET" } = {}) {
  if (!hasQuorumProviders(rpc)) throw new SafetyError(unmet, "a quorum read needs >= 2 distinct providers");
  if (typeof pin?.number !== "bigint" || typeof pin?.hash !== "string" || !BLOCK_HASH_RE.test(pin.hash)) throw new SafetyError(unmet, "a quorum read needs a pinned (number, hash)");
  return Object.freeze({
    chainId: rpc.chainId,
    cacheKey: rpc,
    quorum: Object.freeze({ providers: rpc.providers, pin: { number: pin.number, hash: pin.hash.toLowerCase() }, disagreement, unmet }),
    call: async (method) => {
      throw new SafetyError("QUORUM_VIEW_CALL_ONLY", `${String(method).slice(0, 40)}: a pinned quorum view only serves callMany`);
    },
  });
}

/**
 * The scan's pinned head over >= 2 providers: pinQuorumBlock, the fee data the scanner prices gas with, and the quorum
 * read view at that block. Returns { feeData, view, pin }. No fee input is one provider's word (W69 review round 2):
 *   - base fee: the baseFeePerGas every confirming provider reports for the pinned hash. A header without one (or 0) is
 *     SCAN_BASE_FEE_UNATTESTED: eth_gasPrice is one node's quote, not block data, and is never read here.
 *   - priority fee: `priorityFeeWei`, the caller's per-chain constant (SUPPORTED_CHAINS[chain].defaultPriorityFeeWei).
 *     eth_maxPriorityFeePerGas is a node-local estimate, not consensus data, so nothing can attest it; honest providers
 *     routinely quote different values, so requiring agreement would refuse honest cycles; and with two providers every
 *     aggregate (max, min, mean) moves when one of them does (max lets one provider remove opportunities, min lets it
 *     add them). A constant is the only scan tip no provider can move. It ranks and sizes plans only: the signer still
 *     bids its own live fee under its cap, and the executor's on-chain minProfit check still binds.
 */
export async function pinQuorumScan(rpc, { priorityFeeWei } = {}) {
  if (typeof priorityFeeWei !== "bigint" || priorityFeeWei < 0n) throw new SafetyError("SCAN_PRIORITY_FEE_UNSET", "the quorum scan needs the chain's constant priority fee");
  const pin = await pinQuorumBlock(rpc);
  if (pin.baseFeePerGas === null || pin.baseFeePerGas <= 0n) {
    throw new SafetyError("SCAN_BASE_FEE_UNATTESTED", `block ${pin.number} ${pin.hash.slice(0, 18)}… carries no baseFeePerGas the providers agree on (${pin.baseFeePerGas ?? "absent"})`);
  }
  const feeData = { baseFeeWei: pin.baseFeePerGas, priorityFeeWei, blockNumber: pin.number, blockHash: pin.hash, blockTimestampS: pin.timestampS };
  return { feeData, view: quorumAt(rpc, pin), pin };
}

const canonValue = (v) => JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? `n${x}` : typeof x === "string" ? x.toLowerCase() : x));

/**
 * callMany over a quorumAt view. Every distinct provider answers each chunk at the pinned hash in parallel; at least 2
 * must answer (else `unmet`: a missing answer is never agreement). Per subcall, the DECODED values are compared across
 * providers (so equivalent encodings agree, and provider A is compared with provider B, never with itself):
 *   - every answer decodes to the same value -> that value;
 *   - a decoded value against another value, or against a revert -> `disagreement` (the whole read is refused);
 *   - a decoded value against an undecodable answer (a null / empty field) -> `disagreement` too: the empty answer is
 *     never coerced, never outvoted into agreement, and never read as "absent" (W69 review round 2);
 *   - every answer reverts, or every answer is undecodable -> { ok: false } (the caller's own typed refusal); a revert
 *     against an undecodable answer is a `disagreement`.
 * A numeric `blockTag` must be the pinned block's own number (the read runs at the hash either way).
 */
async function callManyQuorum(q, items, { blockTag = "latest", address = MULTICALL3_ADDRESS, chunkSize = 150 } = {}) {
  if (blockTag !== "latest" && blockTag !== undefined && blockTag !== null) {
    const n = typeof blockTag === "string" ? lenientQuantity(blockTag) : typeof blockTag === "bigint" ? blockTag : null;
    if (n !== q.pin.number) throw new SafetyError(q.unmet, `a read at ${String(blockTag).slice(0, 24)} is not the pinned block ${q.pin.number}`);
  }
  const tag = { blockHash: q.pin.hash, requireCanonical: true };
  const out = [];
  for (let off = 0; off < items.length; off += chunkSize) {
    const chunk = items.slice(off, off + chunkSize);
    const data = FN_AGGREGATE3.data([chunk.map((it) => [reqAddress("call.target", it.target), true, it.fn.data(it.args ?? [])])]);
    const settled = await Promise.allSettled(q.providers.map((p) => p.call("eth_call", [{ to: address, data }, tag])));
    const answers = [];
    let firstErr = null;
    settled.forEach((s, i) => {
      try {
        if (s.status !== "fulfilled") throw s.reason;
        if (typeof s.value !== "string" || !HEX_DATA_RE.test(s.value)) throw new SafetyError("RPC_MALFORMED", "eth_call result is not hex data");
        const [rows] = FN_AGGREGATE3.decode(s.value);
        if (rows.length !== chunk.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", `${rows.length} results for ${chunk.length} calls`);
        answers.push({ provider: q.providers[i].provider, rows });
      } catch (e) {
        firstErr = firstErr ?? e;
      }
    });
    if (answers.length < 2) {
      throw new SafetyError(q.unmet, `${answers.length} of ${q.providers.length} provider(s) answered the read at block ${q.pin.number}${firstErr ? ` (${errText(firstErr, 100)})` : ""}`);
    }
    chunk.forEach((it, k) => {
      const per = answers.map(({ provider, rows }) => {
        const [success, returnData] = rows[k];
        if (!success) return { provider, kind: "REVERT" };
        try {
          return { provider, kind: "OK", value: it.fn.decode(returnData) };
        } catch (e) {
          return { provider, kind: "MALFORMED", error: e?.code || "DECODE_FAILED" };
        }
      });
      // every provider must give the same KIND of answer, and the same decoded value: a value against a revert or an
      // empty / undecodable answer is a disagreement (W69 review round 2), never "absent" (a skipped lender) and never
      // outvoted into the value; only when ALL agree on no value does the caller see { ok: false }
      const key = (r) => (r.kind === "OK" ? `OK:${canonValue(r.value)}` : r.kind);
      const other = per.find((r) => key(r) !== key(per[0]));
      if (other) {
        throw new SafetyError(q.disagreement, `block ${q.pin.number}: providers ${String(per[0].provider).slice(0, 48)} (${per[0].kind}) and ${String(other.provider).slice(0, 48)} (${other.kind}) disagree on call ${off + k} (${String(it.target).slice(0, 42)})`);
      }
      out.push(per[0].kind === "OK" ? { ok: true, value: per[0].value } : { ok: false, error: per[0].kind === "MALFORMED" ? "RPC_MALFORMED" : "CALL_REVERTED", value: null });
    });
  }
  return out;
}

// ---------------------------------------------------------------------------------------------------------------
// 5. Atomic persistence, size-rotated events.jsonl, HALT kill switch & persisted rolling revert-gas breaker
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

/** HALT present or unreadable => halted (fail closed: only definite ENOENT is unhalted). */
export function checkHalt(stateDir) {
  try {
    if (!fs.existsSync(stateDir)) return { halted: false, reason: null };
    let text;
    try {
      text = fs.readFileSync(haltFile(stateDir), "utf8");
    } catch (e) {
      if (e.code === "ENOENT") return { halted: false, reason: null };
      return { halted: true, reason: "HALT_CHECK_ERROR" };
    }
    return { halted: true, reason: errText(text.trim() || "HALT file present", 160) };
  } catch {
    return { halted: true, reason: "HALT_CHECK_ERROR" };
  }
}

export function writeHalt(stateDir, reason) {
  atomicWriteFileSync(haltFile(stateDir), `${errText(reason, 200)}\n`);
}

/**
 * KEEPERS-B-8: rollups whose sequencer includes (and charges) a reverted transaction, so a lost race there is a priced
 * event, not a fault. Only an allowlisted rollup in "sequencer" / "public" mode is on the cost lane; Ethereum mainnet,
 * every other chain, relays mode and a missing / unknown mode fail closed to the strict lane.
 */
export const L2_COST_BREAKER_CHAIN_IDS = Object.freeze(new Set([10, 130, 480, 8453, 42161, 59144, 81457, 534352]));
export function revertLaneFor(chainId, submitMode) {
  return L2_COST_BREAKER_CHAIN_IDS.has(Number(chainId)) && (submitMode === "sequencer" || submitMode === "public") ? "l2" : "strict";
}
const BREAKER_DAY_MS = 86_400_000;

/**
 * Atomic persisted rolling revert-gas circuit breaker. Corrupt or unreadable state fails closed (tripped + HALT).
 *   - strict lane (default: Ethereum mainnet relay routes and every non-L2 chain): trips and LATCHES the HALT file when
 *     rolling revert gas in windowS > maxRollingRevertGasUsdMicro OR strict consecutive reverts >= maxConsecutiveReverts.
 *   - l2 lane (KEEPERS-B-8): trips on the same rolling USD cap OR >= l2MaxConsecutiveReverts L2 reverts in the window
 *     not yet cleared by an L2 success, pages through onAlert and auto-clears as the window rolls (no HALT file). It
 *     still latches the HALT file when strict-lane reverts helped exceed the rolling USD cap, when the strict
 *     consecutive count is reached, or on the l2MaxCooldownsPerDay-th L2 cooldown inside 24 h.
 *   - recordSuccess({ lane }): "strict" clears only the strict consecutive count, "l2" only the L2 streak, null both.
 */
export function createCircuitBreaker({
  stateDir,
  maxRollingRevertGasUsdMicro = 25n * USD_MICRO,
  windowS = 3600,
  maxConsecutiveReverts = 3,
  l2MaxConsecutiveReverts = 10,
  l2MaxCooldownsPerDay = 3,
  onAlert = null,
  now = () => Date.now(),
} = {}) {
  if (!stateDir) throw new SafetyError("INVALID_INPUT", "stateDir required");
  reqBig("maxRollingRevertGasUsdMicro", maxRollingRevertGasUsdMicro);
  reqInt("windowS", windowS, { min: 1 });
  reqInt("maxConsecutiveReverts", maxConsecutiveReverts, { min: 1 });
  reqInt("l2MaxConsecutiveReverts", l2MaxConsecutiveReverts, { min: 1 });
  reqInt("l2MaxCooldownsPerDay", l2MaxCooldownsPerDay, { min: 1 });
  const file = path.join(stateDir, "breaker_state.json");
  const isTs = (t) => Number.isSafeInteger(t) && t >= 0;
  const inWindow = (ts) => (r) => ts - r.ts <= windowS * 1000 && r.ts <= ts;

  function load() {
    let raw;
    try {
      raw = fs.readFileSync(file, "utf8");
    } catch (e) {
      if (e.code === "ENOENT") return { reverts: [], consecutive: 0, l2Cooldowns: [] };
      throw new SafetyError("BREAKER_STATE_UNREADABLE", e.code || "read failed");
    }
    let j;
    try {
      j = JSON.parse(raw);
    } catch {
      throw new SafetyError("BREAKER_STATE_CORRUPT", "not JSON");
    }
    if (
      !j ||
      j.schema !== SCHEMA_VERSION ||
      !Array.isArray(j.reverts) ||
      !Number.isSafeInteger(j.consecutive) ||
      j.consecutive < 0 ||
      (j.l2Cooldowns !== undefined && !(Array.isArray(j.l2Cooldowns) && j.l2Cooldowns.every(isTs)))
    ) {
      throw new SafetyError("BREAKER_STATE_CORRUPT", "bad shape");
    }
    const reverts = j.reverts.map((r) => {
      if (
        !r ||
        !isTs(r.ts) ||
        typeof r.gasUsdMicro !== "string" ||
        !/^\d{1,40}$/.test(r.gasUsdMicro) ||
        (r.lane !== undefined && r.lane !== "strict" && r.lane !== "l2") ||
        (r.cleared !== undefined && typeof r.cleared !== "boolean")
      ) {
        throw new SafetyError("BREAKER_STATE_CORRUPT", "bad revert entry");
      }
      return { ts: r.ts, gasUsdMicro: BigInt(r.gasUsdMicro), lane: r.lane ?? "strict", cleared: r.cleared === true };
    });
    return { reverts, consecutive: j.consecutive, l2Cooldowns: j.l2Cooldowns ?? [] };
  }

  function save(state) {
    atomicWriteFileSync(
      file,
      safeJson({
        schema: SCHEMA_VERSION,
        reverts: state.reverts.map((r) => ({ ts: r.ts, gasUsdMicro: r.gasUsdMicro, lane: r.lane, cleared: r.cleared })),
        consecutive: state.consecutive,
        l2Cooldowns: state.l2Cooldowns,
      }),
    );
  }

  function evaluate(state, ts) {
    const live = state.reverts.filter(inWindow(ts));
    const rolling = live.reduce((s, r) => s + r.gasUsdMicro, 0n);
    const l2Streak = live.filter((r) => r.lane === "l2" && !r.cleared).length;
    const reasons = [];
    if (rolling > maxRollingRevertGasUsdMicro) reasons.push("ROLLING_REVERT_GAS_EXCEEDED");
    if (state.consecutive >= maxConsecutiveReverts) reasons.push("CONSECUTIVE_REVERTS");
    if (l2Streak >= l2MaxConsecutiveReverts) reasons.push("L2_CONSECUTIVE_REVERTS");
    return {
      tripped: reasons.length > 0,
      reasons,
      rollingRevertGasUsdMicro: rolling,
      consecutiveReverts: state.consecutive,
      l2ConsecutiveReverts: l2Streak,
      revertsInWindow: live.length,
      live,
    };
  }

  function failClosed(e) {
    const code = e?.code || "BREAKER_ERROR";
    try {
      writeHalt(stateDir, `circuit breaker fail-closed: ${code}`);
    } catch {
      /* status remains tripped */
    }
    return { tripped: true, reasons: [code], rollingRevertGasUsdMicro: 0n, consecutiveReverts: 0, revertsInWindow: 0 };
  }

  function status() {
    try {
      const { live: _live, ...rest } = evaluate(load(), now());
      return rest;
    } catch (e) {
      return { tripped: true, reasons: [e?.code || "BREAKER_ERROR"], rollingRevertGasUsdMicro: 0n, consecutiveReverts: 0, revertsInWindow: 0 };
    }
  }

  function recordRevert({ gasUsdMicro, lane = "strict" }) {
    try {
      reqBig("gasUsdMicro", gasUsdMicro);
      if (lane !== "strict" && lane !== "l2") throw new SafetyError("INVALID_INPUT", "revert lane must be strict or l2");
      const ts = now();
      const state = load();
      const wasTripped = evaluate(state, ts).tripped;
      state.reverts = state.reverts.filter(inWindow(ts));
      state.reverts.push({ ts, gasUsdMicro, lane, cleared: false });
      if (lane === "strict") state.consecutive += 1;
      state.l2Cooldowns = state.l2Cooldowns.filter((t) => t <= ts && ts - t < BREAKER_DAY_MS);
      const { live, ...ev } = evaluate(state, ts);
      if (ev.tripped && lane === "l2" && !wasTripped) state.l2Cooldowns.push(ts);
      const strictSpend = ev.reasons.includes("ROLLING_REVERT_GAS_EXCEEDED") && live.some((r) => r.lane === "strict");
      const latched = ev.tripped && (
        lane === "strict" || ev.reasons.includes("CONSECUTIVE_REVERTS") || strictSpend || state.l2Cooldowns.length >= l2MaxCooldownsPerDay
      );
      save(state);
      if (latched) {
        writeHalt(stateDir, `circuit breaker tripped: ${ev.reasons.join(",")} lane=${lane} rolling_usd_micro=${ev.rollingRevertGasUsdMicro}`);
      }
      const out = { ...ev, lane, latched, l2CooldownsToday: state.l2Cooldowns.length, clearsByMs: ev.tripped && !latched ? ts + windowS * 1000 : null };
      if (ev.tripped && lane === "l2" && typeof onAlert === "function") {
        try {
          onAlert({ type: latched ? "L2_REVERT_COOLDOWN_CAP_LATCHED" : "L2_REVERT_COOLDOWN", page: true, ...out });
        } catch {
          /* paging never blocks the breaker */
        }
      }
      return out;
    } catch (e) {
      return failClosed(e);
    }
  }

  function recordSuccess({ lane = null } = {}) {
    try {
      if (lane !== null && lane !== "strict" && lane !== "l2") throw new SafetyError("INVALID_INPUT", "success lane must be strict, l2 or null");
      const ts = now();
      const state = load();
      if (lane !== "l2") state.consecutive = 0; // an L2 fill never clears the mainnet strict count
      const clearL2 = lane !== "strict"; // a mainnet fill never clears the L2 streak
      state.reverts = state.reverts.filter(inWindow(ts)).map((r) => (clearL2 && r.lane === "l2" ? { ...r, cleared: true } : r));
      save(state);
      const { live: _live, ...ev } = evaluate(state, ts);
      return ev;
    } catch (e) {
      return failClosed(e);
    }
  }

  return { status, recordRevert, recordSuccess, file };
}

// ---------------------------------------------------------------------------------------------------------------
// 6. Lightweight .env reader (zero deps) & JSON helpers
// ---------------------------------------------------------------------------------------------------------------
export function loadEnvFile(file, env = process.env) {
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch (e) {
    if (e.code === "ENOENT") return false;
    throw new SafetyError("ENV_FILE_UNREADABLE", e.code || "read failed");
  }
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (!/^[A-Z][A-Z0-9_]*$/.test(key)) continue;
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    if (env[key] === undefined) env[key] = val;
  }
  return true;
}

export function readJsonFile(name, file, { maxBytes = 5 * 1024 * 1024 } = {}) {
  let st;
  try {
    st = fs.statSync(file);
  } catch (e) {
    throw new SafetyError("INPUT_FILE_MISSING", `${name}: ${e.code || "stat failed"}`);
  }
  if (!st.isFile() || st.size > maxBytes) {
    throw new SafetyError("INPUT_FILE_INVALID", `${name}: not a regular file under ${maxBytes} bytes`);
  }
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    throw new SafetyError("INPUT_FILE_INVALID", `${name}: not valid JSON`);
  }
}

export function splitList(value) {
  return String(value ?? "").split(",").map((s) => s.trim()).filter(Boolean);
}

export function maskAddress(a) {
  return typeof a === "string" && a.length === 42 ? `${a.slice(0, 6)}...${a.slice(-4)}` : "0x?";
}
