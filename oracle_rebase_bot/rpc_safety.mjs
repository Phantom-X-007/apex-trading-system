/**
 * APEX Oracle-Lag, Rebase-Block & Pendle Bot — shared read-only RPC client, pure-BigInt ABI/Multicall3
 * helpers, URL redaction, HALT kill switch, and rolling revert-gas circuit breaker (Wave 18-B, Pure Lane A).
 *
 * ZERO EXTERNAL RUNTIME DEPENDENCIES: pure Node 20+/22 ESM built-ins only.
 * STRICTLY DISARMED: BROADCAST_CAPABLE === false, ORACLE_REBASE_LIVE_ARMED=0 enforced,
 * read-only JSON-RPC allowlist throws before any network I/O on write/send methods.
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { Buffer } from "node:buffer";
import { fileURLToPath } from "node:url";

export const SCHEMA_VERSION = "apex.oracle_rebase_bot.v1";
export const BROADCAST_CAPABLE = false;

export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const BPS = 10_000n;
export const USD_MICRO = 1_000_000n;
export const Q96 = 1n << 96n;
export const Q192 = 1n << 192n;
export const SECONDS_PER_YEAR = 31_536_000n; // 365 * 86400
export const MAX_UINT256 = (1n << 256n) - 1n;
export const MAX_SANE = 10n ** 60n;

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_STATE_DIR = path.resolve(MODULE_DIR, "..", "state", "paper", "oracle_rebase_bot");

// ---------------------------------------------------------------------------------------------------------------
// 1. URL redaction & safe BigInt JSON serialization (every log/error/status/event passes through redactUrl)
// ---------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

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

/** Reduce every embedded URL in text or Error to scheme://host (plus /*** when anything was stripped). Never throws. */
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
    return s.replace(URL_TOKEN, redactToken);
  } catch {
    return "[unprintable]";
  }
}

/** Redact first, truncate second so a sliced URL can never preserve an API token. */
export function errText(err, max = 220) {
  return redactUrl(err).slice(0, max);
}

/** BigInt-safe canonical JSON string, redacted through redactUrl(). */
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
// 2. Fail-closed BigInt validators, exact arithmetic & ORACLE_REBASE_LIVE_ARMED=0 guard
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

export function reqBytes32(name, v) {
  if (typeof v !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(v)) {
    throw new SafetyError("INVALID_INPUT", `${name} must be 0x + 64 hex`);
  }
  return v.toLowerCase();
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
 * ORACLE_REBASE_LIVE_ARMED must be "0" (or unset/empty, which defaults to "0").
 * Any value !== "0" (including "1", "true", "yes", " 0 ", malformed) fails closed with SafetyError.
 */
export function assertDisarmed(env = process.env) {
  const raw = env?.ORACLE_REBASE_LIVE_ARMED;
  if (raw === undefined || raw === null || raw === "" || raw === "0") return false;
  throw new SafetyError(
    "LIVE_ARMED_REFUSED",
    "ORACLE_REBASE_LIVE_ARMED must be 0: this Lane A build is strictly disarmed (read-only, no signer, no broadcast)",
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

// ---------------------------------------------------------------------------------------------------------------
// 3. Pure-BigInt keccak256, ABI encoder/decoder, Multicall3 & Oracle/ERC-4626/Pendle ABI helpers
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

export function eventTopic(sig) {
  return keccak256(sig);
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

// Chainlink / RedStone AggregatorV3Interface
export const FN_LATEST_ROUND_DATA = defineFn(
  "latestRoundData()",
  [],
  ["uint80", "int256", "uint256", "uint256", "uint80"],
);
export const FN_DECIMALS = defineFn("decimals()", [], ["uint8"]);

// Pyth IPyth.getPriceUnsafe(bytes32) -> (int64 price, uint64 conf, int32 expo, uint256 publishTime)
export const FN_PYTH_GET_PRICE_UNSAFE = defineFn(
  "getPriceUnsafe(bytes32)",
  ["bytes32"],
  [{ tuple: ["int64", "uint64", "int32", "uint256"] }],
);

// ERC-4626 & LST exchange-rate interfaces
export const FN_CONVERT_TO_ASSETS = defineFn("convertToAssets(uint256)", ["uint256"], ["uint256"]);
export const FN_GET_POOLED_ETH_BY_SHARES = defineFn("getPooledEthByShares(uint256)", ["uint256"], ["uint256"]);
export const FN_GET_RATE = defineFn("getRate()", [], ["uint256"]);

// DEX spot price readers
export const FN_SLOT0 = defineFn("slot0()", [], ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]);
export const FN_GET_RESERVES = defineFn("getReserves()", [], ["uint112", "uint112", "uint32"]);

// Pendle Market & Oracle read helpers
export const FN_PENDLE_EXPIRY = defineFn("expiry()", [], ["uint256"]);
export const FN_PENDLE_GET_PT_TO_SY_RATE = defineFn("getPtToSyRate(address,uint32)", ["address", "uint32"], ["uint256"]);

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
  // The endpoint's own HTTP `Date` header, captured PER RESPONSE: the latest answer's header, or null when that answer
  // carried none (an earlier header is never carried forward). The endpoint vouches for itself here, so head liveness
  // uses it REFUSE-ONLY: it may raise the "now" anchor (exposing a head older than the endpoint's own clock), it can
  // never admit a head (createHeadLiveness).
  let serverTime = null;
  const noteServerTime = (res) => {
    const ms = Date.parse(String(res?.headers?.get?.("date") ?? ""));
    serverTime = Number.isFinite(ms) && ms > 1_000_000_000_000 ? { timeS: BigInt(Math.floor(ms / 1_000)), monoMs: performance.now() } : null;
  };

  async function post(body) {
    let last;
    for (let attempt = 0; attempt <= retries; attempt++) {
      try {
        serverTime = null; // a failed attempt leaves no header behind
        const res = await fetchImpl(url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
          signal: AbortSignal.timeout(timeoutMs),
        });
        if (!res || !res.ok) {
          // #816 round 5: some nodes / gateways send a JSON-RPC error answer (e.g. an explicit revert) with a non-2xx
          // status. A well-formed error answer for THIS request id is the node's answer, never a transport fault.
          let answer = null;
          try {
            const parsed = res && typeof res.text === "function" ? JSON.parse(await res.text()) : null;
            const e = parsed?.error;
            // only a CALL-shaped error (code 3, revert data, execution-failure wording) is promoted to an answer; a
            // provider fault (429 / 5xx rate limit, overload) stays a transport fault so retry and failover still apply
            if (parsed && typeof parsed === "object" && !Array.isArray(parsed) && parsed.id === body.id && e && typeof e === "object"
              && (Number(e.code) === 3 || e.data !== undefined || /revert|invalid opcode|invalid jump|out of gas|stack (?:underflow|overflow)|max code size|vm execution|execution error/i.test(String(e.message ?? "")))) answer = parsed;
          } catch { answer = null; }
          if (answer) return answer;
          throw new RpcTransportError(`RPC HTTP ${res?.status ?? "?"} from ${redacted}`, {
            network: !res || res.status >= 500 || res.status === 429,
          });
        }
        noteServerTime(res);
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

  return { call, url: undefined, redacted, serverTime: () => serverTime };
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

  return {
    call,
    // every endpoint's eth_chainId is checked against expectChainId before its first answer is used (verifyChain)
    verifiedChainId: expectChainId === undefined ? null : Number(expectChainId),
    serverTime: () => (typeof clients[active].serverTime === "function" ? clients[active].serverTime() : null),
    endpoints: clients.map((c) => c.redacted),
    get activeEndpoint() {
      return clients[active].redacted;
    },
    failures,
  };
}

const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;

export async function getHead(rpc) {
  const b = await rpc.call("eth_getBlockByNumber", ["latest", false]);
  if (!b || typeof b !== "object") throw new SafetyError("RPC_MALFORMED", "latest block missing");
  const number = quantityToBig(b.number, "block.number");
  const timestampS = quantityToBig(b.timestamp, "block.timestamp");
  if (timestampS <= 0n) throw new SafetyError("RPC_MALFORMED", "block.timestamp is zero");
  const baseFeePerGas = b.baseFeePerGas == null ? null : quantityToBig(b.baseFeePerGas, "block.baseFeePerGas");
  return { number, timestampS, baseFeePerGas };
}

export async function getGasPriceWei(rpc) {
  const p = quantityToBig(await rpc.call("eth_gasPrice", []), "gasPrice");
  if (p <= 0n) throw new SafetyError("RPC_MALFORMED", "gas price is zero");
  return p;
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

// Multicall3 exposes its own block: read with the data, the head and every value come from ONE block in ONE round trip.
export const FN_MC_GET_BLOCK_NUMBER = defineFn("getBlockNumber()", [], ["uint256"]);
export const FN_MC_GET_BLOCK_TIMESTAMP = defineFn("getCurrentBlockTimestamp()", [], ["uint256"]);
/**
 * ALLOWLIST of chains where the single-call fast path may read the head inside Multicall3. A chain is listed only when
 * the EVM `block.number` / `block.timestamp` seen by a contract are verified to be that chain's own block height and
 * time. Multicall3 `getBlockNumber()` returns `block.number` and `getCurrentBlockTimestamp()` returns `block.timestamp`
 * (mds1/multicall3 src/Multicall3.sol). Every other chain, an unknown or missing chain id included, takes the two-step
 * pinned path (eth_getBlockByNumber, then the reads pinned to that block), which needs no such assumption.
 *   1        Ethereum mainnet: the reference EVM; NUMBER / TIMESTAMP are the block's own header fields.
 *   10, 130, 480, 34443, 57073, 7777777
 *            OP Mainnet, Unichain, World Chain, Mode, Ink, Zora: listed as OP Stack mainnet L2s in
 *            ethereum-optimism/superchain-registry chainList.json. OP Stack: docs.optimism.io/stack/differences lists
 *            COINBASE, PREVRANDAO, ORIGIN and CALLER as the only opcodes that differ from Ethereum, and the derivation
 *            spec (ethereum-optimism/specs protocol/derivation.md) sets block.timestamp = prev_l2_timestamp + l2_block_time.
 * Deliberately NOT listed (read on 2026-12-06):
 *   Arbitrum One / Nova / Sepolia and every Orbit chain (ApeChain 33139, Xai 660279, ...): `block.number` is "the block
 *     of the first non-Arbitrum ancestor chain" (docs.arbitrum.io, "Block gas limit, numbers and time").
 *   Base, zkSync Era, Linea, Scroll, Blast, Mantle, HyperEVM, Avalanche and anything else: not verified here.
 */
export const MULTICALL_HEAD_FAST_PATH_CHAIN_IDS = Object.freeze(new Set([1, 10, 130, 480, 34443, 57073, 7777777]));
const NO_MULTICALL_HEAD = new WeakSet(); // rpc clients whose Multicall3 did not answer the head calls

/**
 * `items` plus the head they were read at: { head: { number, timestampS, baseFeePerGas }, replies }. Fast path (only on
 * MULTICALL_HEAD_FAST_PATH_CHAIN_IDS): one aggregate3 at "latest" carrying getBlockNumber() + getCurrentBlockTimestamp()
 * in front of the items (one round trip, one block). Two-step path (the same atomic snapshot): eth_getBlockByNumber,
 * then the items pinned to that block.
 */
export async function callManyWithHead(rpc, items, { chainId = null, chunkSize = 150 } = {}) {
  if (MULTICALL_HEAD_FAST_PATH_CHAIN_IDS.has(chainId) && items.length + 2 <= chunkSize && !NO_MULTICALL_HEAD.has(rpc)) {
    const headItems = [FN_MC_GET_BLOCK_NUMBER, FN_MC_GET_BLOCK_TIMESTAMP].map((fn) => ({ target: MULTICALL3_ADDRESS, fn }));
    const [num, ts, ...replies] = await callMany(rpc, [...headItems, ...items], { chunkSize });
    if (num.ok && ts.ok && num.value[0] > 0n && ts.value[0] > 0n) {
      return { head: { number: num.value[0], timestampS: ts.value[0], baseFeePerGas: null }, replies };
    }
    NO_MULTICALL_HEAD.add(rpc);
  }
  const head = await getHead(rpc);
  return { head, replies: await callMany(rpc, items, { blockTag: toQuantity(head.number) }) };
}

// ---- Verified scan chain -----------------------------------------------------------------------------------------
/** Chain names the scanners and routes use; any other name is UNKNOWN and fails closed. */
export const CHAIN_IDS_BY_NAME = Object.freeze({
  ethereum: 1, mainnet: 1, sepolia: 11155111, hyperevm: 999,
  arbitrum: 42161, "arbitrum-one": 42161, base: 8453, optimism: 10, unichain: 130, linea: 59144, scroll: 534352,
  blast: 81457, mantle: 5000, zksync: 324, mode: 34443, zora: 7777777, ink: 57073, "world-chain": 480,
});
const CHAIN_NAME_BY_ID = new Map(Object.entries(CHAIN_IDS_BY_NAME).filter(([n]) => n !== "mainnet" && n !== "arbitrum-one").map(([n, id]) => [id, n]));
/** Canonical name of a chain id (`chain-<id>` when the id has no name here). */
export const chainNameForId = (chainId) => CHAIN_NAME_BY_ID.get(chainId) ?? `chain-${chainId}`;

/**
 * A scanner's display name for its chain. The chain itself is `chainId` (verified against the RPC); a configured name
 * that belongs to a DIFFERENT known chain is refused, and an unset name is derived from the id.
 */
export function scannerChainName(key, raw, chainId) {
  const name = String(raw ?? "").trim().toLowerCase();
  if (!name) return chainNameForId(chainId);
  if (Object.hasOwn(CHAIN_IDS_BY_NAME, name) && CHAIN_IDS_BY_NAME[name] !== chainId) {
    throw new SafetyError("BAD_CONFIG", `${key}=${name.slice(0, 24)} names chain ${CHAIN_IDS_BY_NAME[name]} but the scanner chain id is ${chainId}`);
  }
  return name;
}

const PROBED_CHAIN_ID = new WeakMap(); // rpc client -> Promise<number> from its own eth_chainId answer

/**
 * The chain this RPC client was VERIFIED to be, as a number. A failover client built with `expectChainId` checks every
 * endpoint's eth_chainId before it uses that endpoint's first answer and exposes the pinned id as `verifiedChainId`;
 * any other client is asked eth_chainId once. A plan's chain is this value: never a label on a row, a route or a config
 * name. Throws RPC_WRONG_CHAIN when it differs from `expectChainId`.
 */
export async function verifiedChainIdOf(rpc, expectChainId) {
  if (!Number.isSafeInteger(expectChainId) || expectChainId <= 0) throw new SafetyError("BAD_CONFIG", "scanner chainId must be a positive integer");
  let got = rpc?.verifiedChainId;
  if (!Number.isSafeInteger(got)) {
    let probe = PROBED_CHAIN_ID.get(rpc);
    if (!probe) {
      probe = Promise.resolve().then(() => rpc.call("eth_chainId", [])).then((q) => Number(quantityToBig(q, "chainId")));
      PROBED_CHAIN_ID.set(rpc, probe);
      probe.catch(() => PROBED_CHAIN_ID.delete(rpc));
    }
    got = await probe;
  }
  if (got !== expectChainId) throw new SafetyError("RPC_WRONG_CHAIN", `RPC answers chain ${got}, scanner is configured for ${expectChainId}`);
  return got;
}

/**
 * A row's own chain claim against the verified scan chain. A row may omit `chain` / `chainId`; when it states one, a
 * malformed id, an unknown name, or a chain other than the verified one refuses that row. Returns a skip code or null.
 */
export function rowChainSkip(row, verifiedChainId) {
  if (row?.chainId !== undefined && row.chainId !== null && row.chainId !== verifiedChainId) return "ROW_CHAIN_MISMATCH";
  if (row?.chain === undefined || row.chain === null) return null;
  const name = typeof row.chain === "string" ? row.chain.trim().toLowerCase() : "";
  if (!Object.hasOwn(CHAIN_IDS_BY_NAME, name)) return "ROW_CHAIN_UNKNOWN";
  return CHAIN_IDS_BY_NAME[name] === verifiedChainId ? null : "ROW_CHAIN_MISMATCH";
}

/** Opportunity ids must be unique within one scan (decisions, routes and rate history are per opportunity). */
export function assertUniqueOpportunityIds(ids, label) {
  const seen = new Set();
  for (const id of ids) {
    const k = String(id).toLowerCase();
    if (seen.has(k)) throw new SafetyError("INPUT_FILE_INVALID", `${label}: duplicate opportunityId ${redactUrl(String(id)).slice(0, 48)}`);
    seen.add(k);
  }
}

// ---- Head liveness -----------------------------------------------------------------------------------------------
export const HEAD_MAX_AHEAD_MS = 15_000n;

/**
 * PC-clock window on a head, REFUSE-ONLY: it can add a refusal, it is never what admits a plan (createHeadLiveness
 * decides that). A head older than maxAgeMs by the PC clock, or more than HEAD_MAX_AHEAD_MS in front of it, means the
 * RPC or the PC clock is wrong, and either way the read is refused. Throws SafetyError STALE_HEAD /
 * HEAD_AHEAD_OF_CLOCK / INVALID_HEAD.
 */
export function assertHeadLive(head, nowMs, maxAgeMs) {
  const headMs = typeof head?.timestampS === "bigint" && head.timestampS > 0n ? head.timestampS * 1_000n : null;
  if (headMs === null || !Number.isFinite(Number(nowMs)) || Number(nowMs) <= 0) {
    throw new SafetyError("INVALID_HEAD", "head timestamp or local clock is not usable");
  }
  const now = BigInt(Math.floor(Number(nowMs)));
  if (headMs > now + HEAD_MAX_AHEAD_MS) {
    throw new SafetyError("HEAD_AHEAD_OF_CLOCK", `block ${head.number} is ${headMs - now} ms ahead of the local clock`);
  }
  if (now - headMs > BigInt(maxAgeMs)) {
    throw new SafetyError("STALE_HEAD", `block ${head.number} is ${now - headMs} ms old (max ${maxAgeMs}); RPC lagging or sequencer down`);
  }
  return head;
}

/**
 * Head liveness for one RPC client. Design (round 3): nothing the RPC under test says about itself, and nothing this
 * PC's clock says, can PROVE a head is current; they can only show it is not. So the signals are split in two:
 *
 * REFUSE-ONLY (each may veto a head; none can admit one):
 *   1. HEAD_REGRESSED: a NEWER block number never carries an OLDER block time than the newest block seen on this
 *      client (a different fork or chain). An older block than the newest seen is not an error (scanners share a
 *      client, load-balanced endpoints answer a block apart); line 2 bounds how old it may be.
 *   2. Monotonic age floor (no wall clock): the largest `eventTimeMs - monotonicMs` over the blocks first seen on this
 *      client in the last HEAD_ANCHOR_WINDOW_MS (10 min; the newest block seen is always kept), over every witness
 *      handed in with THIS read, and over `refuseOnly` times (the RPC's own HTTP Date header of the answer that carried
 *      the read). Each such event had already happened when we learned of it, so true-now is at least that anchor plus
 *      the monotonic clock, and a head is AT LEAST `anchor + monotonicNow - blockTime` old. Above maxAgeMs ->
 *      STALE_HEAD. Catches a frozen head (for as long as it stays frozen), a failover to a lagging endpoint, and a head
 *      older than a publisher's or the endpoint's own clock, whatever the PC clock says. Times handed in are never
 *      remembered, so one bad value cannot poison later reads.
 *   3. PC-clock window (assertHeadLive): block time more than maxAgeMs behind or HEAD_MAX_AHEAD_MS ahead of the PC
 *      clock -> STALE_HEAD / HEAD_AHEAD_OF_CLOCK.
 *
 * POSITIVE PROOF, required to admit (else HEAD_LIVENESS_UNPROVEN): at least one `witnesses` entry, a time from a
 * publisher INDEPENDENT of the RPC (a live Pyth Hermes publish_time), with the head within maxAgeMs of the publisher's
 * time plus how long we have held it. The stream that supplies witnesses (createLiveRefPriceStreamAdapter
 * .trustedTimes) hands over only frames that were received within maxRefAgeMs, are strictly newer than every
 * publish_time of the snapshot replayed on connect, and pass the same PC-clock checks as the prices it serves; this
 * function additionally ignores a witness held longer than maxAgeMs. A newer block arriving (HEAD_ADVANCED) and the
 * RPC Date header admit nothing. The accepted cost: with no Hermes stream the bot plans nothing.
 *
 * Bound: an admitted head is at most maxAgeMs older than the publisher's clock at its last frame; against true time
 * that is maxAgeMs plus the publisher-to-us delivery latency (sub-second to ~2 s for live Hermes), and line 3 caps it
 * at maxAgeMs minus the PC skew.
 */
export const HEAD_ANCHOR_WINDOW_MS = 600_000n;

/** A `{ timeS, heldMs }` time handed in with one read, or null when it is not usable. */
function heldTime(t) {
  if (typeof t?.timeS !== "bigint" || typeof t?.heldMs !== "bigint" || t.timeS <= 0n || t.heldMs < 0n) return null;
  return { timeMs: t.timeS * 1_000n, heldMs: t.heldMs };
}

export function createHeadLiveness({ monoMs = () => performance.now() } = {}) {
  // Sliding-window maximum of (block time - monotonic time) over blocks first seen: a deque with strictly decreasing
  // offsets, front = the maximum inside the window. The newest block's entry is the back and is never dropped.
  const seen = [];
  let last = null; // { number, timestampS }
  const monoNow = () => BigInt(Math.floor(monoMs()));
  return {
    /**
     * `witnesses`: independent publisher times [{ timeS: BigInt seconds, heldMs: BigInt ms since we received it }]
     * (may admit, and raise the anchor). `refuseOnly`: the same shape (the RPC Date header); raises the anchor only.
     */
    admit(head, { pcNowMs, maxAgeMs, witnesses = [], refuseOnly = [] }) {
      const maxAge = BigInt(maxAgeMs);
      if (typeof head?.number !== "bigint" || typeof head?.timestampS !== "bigint" || head.timestampS <= 0n) {
        throw new SafetyError("INVALID_HEAD", "head number or timestamp is not usable");
      }
      const m = monoNow();
      const headMs = head.timestampS * 1_000n;
      if (last && head.number > last.number && head.timestampS < last.timestampS) {
        throw new SafetyError("HEAD_REGRESSED", `block ${head.number} is dated before block ${last.number} already seen on this client`);
      }
      const headOffset = headMs - m;
      if (!last || head.number > last.number) {
        last = { number: head.number, timestampS: head.timestampS };
        while (seen.length > 0 && seen[seen.length - 1].offset <= headOffset) seen.pop();
        seen.push({ m, offset: headOffset });
      }
      // evict AFTER the push: an expired sole entry is dropped on the read that brings its successor, not one read later
      while (seen.length > 1 && m - seen[0].m > HEAD_ANCHOR_WINDOW_MS) seen.shift();
      const anchorMs = seen[0].offset;
      let anchorNow = anchorMs;
      let witnessed = false;
      const raise = (t) => {
        const offset = t.timeMs - (m - t.heldMs);
        if (offset > anchorNow) anchorNow = offset;
      };
      for (const raw of Array.isArray(refuseOnly) ? refuseOnly : []) {
        const t = heldTime(raw);
        if (t) raise(t);
      }
      for (const raw of Array.isArray(witnesses) ? witnesses : []) {
        const t = heldTime(raw);
        if (!t || t.heldMs > maxAge) continue;
        raise(t);
        const gap = headMs - (t.timeMs + t.heldMs);
        if (gap <= maxAge && -gap <= maxAge) witnessed = true;
      }
      const ageFloorMs = anchorNow - headOffset;
      if (ageFloorMs > maxAge) {
        const by = anchorNow > anchorMs ? "against a publisher or endpoint time in hand" : "by the monotonic clock";
        throw new SafetyError("STALE_HEAD", `block ${head.number} is at least ${ageFloorMs} ms old ${by} (max ${maxAge}); RPC lagging or sequencer down`);
      }
      assertHeadLive(head, pcNowMs, maxAge);
      if (!witnessed) {
        throw new SafetyError("HEAD_LIVENESS_UNPROVEN", `block ${head.number}: no fresh publish time from an independent publisher (Pyth Hermes) within ${maxAge} ms of it; the RPC and the PC clock cannot prove a head current`);
      }
      return { ageFloorMs, evidence: "INDEPENDENT_WITNESS" };
    },
  };
}

const HEAD_LIVENESS_BY_RPC = new WeakMap();
/** The liveness tracker of an RPC client (one per client object, for the life of the process). */
export function headLivenessFor(rpc) {
  let t = HEAD_LIVENESS_BY_RPC.get(rpc);
  if (!t) HEAD_LIVENESS_BY_RPC.set(rpc, (t = createHeadLiveness()));
  return t;
}

/**
 * One scanner read: the VERIFIED chain, the head, the replies read at that head, and the head-liveness verdict (throws
 * when the chain is wrong or the head is not admitted). `trustedTimes` are the independent-publisher witnesses (a
 * Hermes stream's trustedTimes()); the endpoint's own Date header of the answer is added REFUSE-ONLY. `read` overrides
 * how head + replies are fetched (chunked scans).
 */
export async function readAtLiveHead(rpc, items, { chainId, nowMs, maxHeadAgeMs, trustedTimes = [], headLiveness = null, read = null }) {
  const [verified, { head, replies }] = await Promise.all([
    verifiedChainIdOf(rpc, chainId),
    read ? read() : callManyWithHead(rpc, items, { chainId }),
  ]);
  const refuseOnly = [];
  const st = typeof rpc?.serverTime === "function" ? rpc.serverTime() : null;
  if (st && typeof st.timeS === "bigint" && Number.isFinite(st.monoMs)) {
    refuseOnly.push({ timeS: st.timeS, heldMs: BigInt(Math.max(0, Math.floor(performance.now() - st.monoMs))) });
  }
  const witnesses = Array.isArray(trustedTimes) ? trustedTimes : [];
  const liveness = (headLiveness ?? headLivenessFor(rpc)).admit(head, { pcNowMs: nowMs, maxAgeMs: maxHeadAgeMs, witnesses, refuseOnly });
  return { chainId: verified, head, replies, liveness };
}

/** Read-only HTTP JSON fetch for public reference feeds (e.g. Hyperliquid allMids). Never leaks URLs. */
export async function fetchPublicJson(url, { method = "GET", body = undefined, fetchImpl = globalThis.fetch, timeoutMs = 6000 } = {}) {
  if (typeof url !== "string" || !/^https?:\/\//i.test(url)) {
    throw new SafetyError("FEED_URL_INVALID", "feed URL must be http(s)");
  }
  if (method !== "GET" && method !== "POST") {
    throw new SafetyError("FEED_METHOD_FORBIDDEN", "only GET or read-only info POST is allowed");
  }
  if (typeof fetchImpl !== "function") throw new SafetyError("FEED_NO_FETCH", "no fetch implementation");
  const redacted = redactUrl(url);
  try {
    const res = await fetchImpl(url, {
      method,
      headers: body !== undefined ? { "content-type": "application/json" } : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!res || !res.ok) throw new RpcTransportError(`feed HTTP ${res?.status ?? "?"} from ${redacted}`, { network: true });
    const text = await res.text();
    try {
      return JSON.parse(text);
    } catch {
      throw new RpcTransportError(`feed non-JSON response from ${redacted}`, { network: true });
    }
  } catch (e) {
    if (e instanceof RpcTransportError) throw e;
    throw new RpcTransportError(`feed request to ${redacted} failed: ${errText(e, 120)}`, { network: true });
  }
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
