/**
 * APEX EVM Hidden Edges Bot — shared RPC client, ABI/Multicall3 helpers and safety rails (Wave 17-G, Lane A).
 *
 * Pure Node ESM built-ins only (node:fs, node:path, node:crypto, node:buffer, global fetch). No npm install.
 *
 * What lives here
 *   1. redactUrl()          every log line and error text passes through it: URLs shrink to scheme://host.
 *   2. Fail-closed input validation (BigInt only; no floats on the money path).
 *   3. keccak256 + minimal ABI encoder/decoder + Multicall3 aggregate3 (all BigInt).
 *   4. A READ-ONLY JSON-RPC client with an explicit method allowlist (no eth_sendRawTransaction, ever) and an
 *      endpoint failover wrapper. A JSON-RPC error (a revert) is an answer; only transport failures fail over.
 *   5. HALT kill-switch file + a persisted rolling revert-gas circuit breaker (corrupt state => tripped).
 *   6. Atomic file writes and a size-rotated events.jsonl appender.
 *
 * This build is DRY-RUN ONLY. BROADCAST_CAPABLE is false and nothing here can sign or send a transaction.
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { Buffer } from "node:buffer";
import { fileURLToPath } from "node:url";
import { MULTICALL3_ATTESTATION_EXCEPTIONS, rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";

export { MULTICALL3_ATTESTATION_EXCEPTIONS, rpcProviderKey };

export const SCHEMA_VERSION = "apex.evm_hidden_edges_bot.v1";
export const BROADCAST_CAPABLE = false;

export const WAD = 10n ** 18n;
export const RAY = 10n ** 27n;
export const BPS = 10_000n;
export const USD_MICRO = 1_000_000n;
export const MAX_UINT256 = (1n << 256n) - 1n;
/** Largest input magnitude any validator accepts (10^60): beyond this a value is treated as an overflow / garbage. */
export const MAX_SANE = 10n ** 60n;

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_STATE_DIR = path.resolve(MODULE_DIR, "..", "state", "paper", "evm_hidden_edges_bot");

// ---------------------------------------------------------------------------------------------------------------
// 1. redactUrl — private RPC endpoints carry API keys in userinfo, path or query; fetch errors embed the URL.
//    Every URL in a log line keeps only scheme://host (+ "/***" when anything was stripped).
// ---------------------------------------------------------------------------------------------------------------
const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

function redactToken(token) {
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) return redactCore(token);
  return redactCore(tok) + trailing;
}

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

/** Text (string, Error or any value) with every embedded URL reduced to scheme://host. Never throws. */
export function redactUrl(text) {
  try {
    if (text == null) return "";
    let s;
    if (typeof text === "string") s = text;
    else if (typeof text === "object" && (typeof text.shortMessage === "string" || typeof text.message === "string")) {
      s = text.shortMessage || text.message;
    } else s = String(text);
    return s.replace(URL_TOKEN, redactToken);
  } catch {
    return "[unprintable]";
  }
}

/** Redacted first, truncated second (a cut URL could otherwise keep part of its key). */
export function errText(err, max = 200) {
  return redactUrl(err).slice(0, max);
}

/** BigInt-safe JSON, then redacted: the one serializer used for status files, events and log lines. */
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
// 2. Fail-closed validation. Every public scanner function validates through these.
// ---------------------------------------------------------------------------------------------------------------
export function reqBig(name, v, { min = 0n, max = MAX_SANE } = {}) {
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
  if (!Number.isSafeInteger(v) || v < min || v > max) throw new SafetyError("INVALID_INPUT", `${name} must be an integer in [${min}, ${max}]`);
  return v;
}
export function reqBool(name, v) {
  if (typeof v !== "boolean") throw new SafetyError("INVALID_INPUT", `${name} must be a boolean`);
  return v;
}
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
export function reqAddress(name, v) {
  if (typeof v !== "string" || !ADDRESS_RE.test(v)) throw new SafetyError("INVALID_INPUT", `${name} must be a 0x-prefixed 40-hex address`);
  return v.toLowerCase();
}
const ID_RE = /^[A-Za-z0-9_.:/-]{1,96}$/;
export function reqId(name, v) {
  if (typeof v !== "string" || !ID_RE.test(v)) throw new SafetyError("INVALID_INPUT", `${name} must match [A-Za-z0-9_.:/-]{1,96}`);
  return v;
}
export function reqBytes32(name, v) {
  if (typeof v !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(v)) throw new SafetyError("INVALID_INPUT", `${name} must be 0x + 64 hex`);
  return v.toLowerCase();
}

export function mulDivFloor(a, b, d) {
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  return (a * b) / d;
}
export function mulDivCeil(a, b, d) {
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  const p = a * b;
  return p === 0n ? 0n : (p - 1n) / d + 1n;
}
export function ceilDiv(a, d) {
  if (d <= 0n) throw new SafetyError("INVALID_INPUT", "division by non-positive");
  return a <= 0n ? 0n : (a - 1n) / d + 1n;
}

/** Token amount (raw units) x USD price (1e18-scaled, per whole token) -> USD micro-units, rounded down. */
export function rawToUsdMicro(raw, decimals, priceUsdWad) {
  return (raw * priceUsdWad) / (10n ** BigInt(decimals) * 10n ** 12n);
}

/** "12.5" -> 12500000n at 6 decimals. Decimal digits only: no exponent, no sign, no excess precision. */
export function parseDecimalToScaled(name, str, decimals) {
  if (typeof str === "number" || typeof str === "bigint") str = String(str);
  if (typeof str !== "string") throw new SafetyError("INVALID_INPUT", `${name} must be a decimal string`);
  const m = /^(\d{1,40})(?:\.(\d{1,40}))?$/.exec(str.trim());
  if (!m) throw new SafetyError("INVALID_INPUT", `${name} is not a plain non-negative decimal`);
  const frac = m[2] ?? "";
  if (frac.length > decimals) throw new SafetyError("INVALID_INPUT", `${name} has more than ${decimals} decimals`);
  return BigInt(m[1] + frac.padEnd(decimals, "0"));
}
/** 12500000n at 6 decimals -> "12.5". */
export function formatScaled(v, decimals) {
  const neg = v < 0n;
  const a = neg ? -v : v;
  const s = a.toString().padStart(decimals + 1, "0");
  const whole = s.slice(0, s.length - decimals);
  const frac = s.slice(s.length - decimals).replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}

/** Strict "0"/"1" env switch (unset/"" -> default). Anything else is a configuration error, never a guess. */
export function parseFlag01(name, value, def = false) {
  if (value === undefined || value === null || value === "") return def;
  if (value === "0") return false;
  if (value === "1") return true;
  throw new SafetyError("FLAG_MALFORMED", `${name} must be 0 or 1`);
}
export function parseArmedFlag(value) {
  return parseFlag01("HIDDEN_EDGES_LIVE_ARMED", value, false);
}
/** This Lane A build has no signer and no broadcast path: an armed flag is refused, not honored. */
export function assertDryRunOnly(env) {
  if (parseArmedFlag(env?.HIDDEN_EDGES_LIVE_ARMED)) {
    throw new SafetyError("LIVE_ARMED_REFUSED", "HIDDEN_EDGES_LIVE_ARMED=1 refused: this build is dry-run only (no signer, no broadcast path)");
  }
}

/** Telemetry freshness in ONE clock domain (receipt time vs PC time). Returns null when fresh, else a skip reason. */
export function freshnessSkip(timestampMs, nowMs, maxAgeMs) {
  if (nowMs == null) return null;
  if (timestampMs > nowMs) return "FUTURE_TELEMETRY";
  if (nowMs - timestampMs > maxAgeMs) return "STALE_TELEMETRY";
  return null;
}

// ---------------------------------------------------------------------------------------------------------------
// 3. keccak256 (pure BigInt) + ABI + Multicall3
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
      for (let y = 0; y < 5; y++) B[y + 5 * ((2 * x + 3 * y) % 5)] = rotl64(A[x + 5 * y], KECCAK_ROT[x + 5 * y]);
    }
    for (let y = 0; y < 5; y++) {
      for (let x = 0; x < 5; x++) {
        A[x + 5 * y] = B[x + 5 * y] ^ (~B[((x + 1) % 5) + 5 * y] & MASK64 & B[((x + 2) % 5) + 5 * y]);
      }
    }
    A[0] ^= KECCAK_RC[ir];
  }
}

/** Keccak-256 (Ethereum's pre-NIST padding; NOT node:crypto sha3-256). Input: string (utf8) or Uint8Array. */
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
      if (typeof v !== "string" || !new RegExp(`^0x[0-9a-fA-F]{${t.n * 2}}$`).test(v)) throw new SafetyError("ABI_ENCODE_ERROR", `bytes${t.n} expected`);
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
    } else head += encodeValue(types[i], values[i]);
  }
  return head + tail;
}
/** abiEncode(["address","uint256"], [addr, 5n]) -> "0x…" (no selector). */
export function abiEncode(types, values) {
  return `0x${encodeSeq(types.map(normType), values)}`;
}

function readWord(buf, p) {
  if (!Number.isSafeInteger(p) || p < 0 || p + 32 > buf.length) throw new SafetyError("ABI_DECODE_ERROR", "read out of bounds");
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
    if (len > BigInt(buf.length) || at + 32 + Number(len) > buf.length) throw new SafetyError("ABI_DECODE_ERROR", "bytes length out of bounds");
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
/** Strict decode: any out-of-bounds read, dirty high bit or oversized length throws ABI_DECODE_ERROR. */
export function abiDecode(types, hex) {
  if (typeof hex !== "string" || !/^0x([0-9a-fA-F]{2})*$/.test(hex)) throw new SafetyError("ABI_DECODE_ERROR", "return data is not hex");
  return decodeSeq(types.map(normType), Buffer.from(hex.slice(2), "hex"), 0);
}

/** A contract function: sig + input/output types. fn.data(args) -> calldata; fn.decode(hex) -> array of outputs. */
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

// ---------------------------------------------------------------------------------------------------------------
// 4. JSON-RPC: READ-ONLY allowlist, transport vs answer errors, failover
// ---------------------------------------------------------------------------------------------------------------
export const READ_ONLY_METHODS = Object.freeze(new Set([
  "eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_gasPrice", "eth_getCode",
  "eth_getLogs", "eth_getBalance", "eth_feeHistory", "eth_estimateGas", "eth_maxPriorityFeePerGas", "net_version",
  "eth_getStorageAt", // W69 OEV P2: one pinned storage word (read-only)
]));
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
  /**
   * A JSON-RPC error that answers THIS request. #842 r5: makeRpc builds it from the reply's error object whatever the
   * HTTP status was, with `rpcError` the whole object as parsed (code, message, data: never truncated or replaced) and
   * `httpStatus` the status it came with (metadata only).
   */
  constructor(message, code, data, { rpcError, httpStatus } = {}) {
    super(redactUrl(message));
    this.name = "RpcAnswerError";
    this.code = code;
    this.data = data;
    if (rpcError !== undefined) this.rpcError = rpcError;
    if (httpStatus !== undefined) this.httpStatus = httpStatus;
  }
}
/**
 * #842 r5: makeRpc's typed NO answer: there was no JSON-RPC response for this request (a network failure, a timeout, an
 * HTTP status whose body holds no JSON-RPC response for our id, a batch reply without our entry), or the response is
 * one of the closed-list provider refusals (NO_ANSWER_RPC_SHAPES). `reason` is one of NO_ANSWER_REASON_RE; a closed-list
 * refusal keeps its whole JSON-RPC error object as `rpcError`. classifyProviderOutcome reads the type, never the text.
 */
const NO_ANSWER_REASON_RE = /^(?:NETWORK|TIMEOUT|RATE_LIMITED|ARCHIVE_UNAVAILABLE|LOG_RANGE_LIMIT|BATCH_NO_ENTRY|HTTP_[1-5]\d\d)$/;
export class RpcNoAnswerError extends RpcTransportError {
  constructor(message, reason, { network = true, ...extra } = {}) {
    if (typeof reason !== "string" || !NO_ANSWER_REASON_RE.test(reason)) throw new SafetyError("INVALID_INPUT", `no-answer reason ${String(reason).slice(0, 32)} is not on the closed list`);
    super(message, { network });
    this.name = "RpcNoAnswerError";
    this.noAnswer = reason;
    Object.assign(this, extra);
  }
}
/** #842 r5: a reply that is not a usable JSON-RPC response (an id mismatch, a missing result, null): a REPLY, so an answer. */
export class RpcMalformedReplyError extends RpcTransportError {
  constructor(message) {
    super(message, { network: false });
    this.name = "RpcMalformedReplyError";
  }
}
export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * JSON-RPC quantity: 0x then 1..64 hex digits. W69 r2: leading zeros ("0x01") are the same number, never RPC_MALFORMED
 * (two providers that encode one value differently agree); "0x", a sign, a decimal or > 256 bits are still refused.
 */
export function quantityToBig(q, name = "quantity") {
  if (typeof q !== "string" || !/^0x[0-9a-fA-F]{1,64}$/.test(q)) throw new SafetyError("RPC_MALFORMED", `${name} is not a valid quantity`);
  return BigInt(q);
}
export const toQuantity = (n) => `0x${n.toString(16)}`;

/**
 * W69 r2 (#830): the body of `res` as text, read as a stream that stops at `cap` bytes. A larger body (a
 * content-length over the cap, or more streamed bytes than the cap) is refused with RPC_RESPONSE_TOO_LARGE after at
 * most cap + one network chunk was read, and the rest is cancelled, so transient memory is bounded by the cap, not by
 * the reply. RPC_RESPONSE_TOO_LARGE is an answer (never retried, never failed over: every URL of that provider holds
 * the same data); the borrower index treats it as a range limit and halves the span (isRangeLimitError).
 */
export async function readBodyCapped(res, cap) {
  return (await readBodyCappedCounted(res, cap)).text;
}
/** readBodyCapped, plus `bytes`: the UTF-8 bytes read (the streamed byte count; for a fixture body, its UTF-8 length). */
export async function readBodyCappedCounted(res, cap) {
  const r = await readBodyUpTo(res, cap);
  if (r.text === null) throw new SafetyError("RPC_RESPONSE_TOO_LARGE", `RPC response ${r.declared ? `(content-length ${r.bytes})` : "body"} exceeds the ${cap}-byte cap`);
  return r;
}
/**
 * #842 r6: I/O only. The body of `res` read as a stream that stops once more than `cap` bytes arrived (cap: a positive
 * integer, or Infinity for no cap). Returns { text, bytes }; past the cap (a content-length over it, or more streamed
 * bytes) { text: null, bytes, declared }, with the rest cancelled: transient memory is bounded by the cap plus one
 * network chunk. It never decides what the reply means: classifyHttpReply does.
 */
export async function readBodyUpTo(res, cap) {
  const declared = Number(res.headers?.get?.("content-length"));
  const body = res.body;
  if (Number.isFinite(declared) && declared > cap) {
    try {
      await body?.cancel?.();
    } catch {
      /* best effort */
    }
    return { text: null, bytes: declared, declared: true };
  }
  if (!body || typeof body.getReader !== "function") {
    // a fetch without a stream body (test fixtures): the size is still counted before the text is parsed
    const text = await res.text();
    const bytes = Buffer.byteLength(text, "utf8");
    return bytes > cap ? { text: null, bytes, declared: false } : { text, bytes };
  }
  const reader = body.getReader();
  const dec = new TextDecoder("utf-8");
  let n = 0;
  let text = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    n += value.byteLength;
    if (n > cap) {
      try {
        await reader.cancel();
      } catch {
        /* best effort */
      }
      return { text: null, bytes: n, declared: false };
    }
    text += dec.decode(value, { stream: true });
  }
  return { text: text + dec.decode(), bytes: n };
}

// W69 free-provider hardening (stacked on #830). Measured 2026-12-09 with read-only probes of free endpoints: the widest
// eth_getLogs span (inclusive blocks) each one serves. Wider ranges are refused: Tenderly Base with HTTP 200 -32602
// "invalid params" above 1,001; drpc with HTTP 400 code 35 above 100; blastapi with HTTP 400 -32600 above 10;
// publicnode Ethereum serves 3,000 near the head; flashbots serves 2,000. A ".host" key matches every subdomain. A
// "#maxLogRange=N" URL fragment (N >= MIN_LOG_PAGE_BLOCKS) overrides the default for that one URL and is never sent.
// An unlisted endpoint is not paged until it answers with a range limit; makeRpc then halves its own page.
export const LOG_RANGE_DEFAULTS = Object.freeze([
  ["base.gateway.tenderly.co", 1_000], ["ethereum-rpc.publicnode.com", 3_000], ["rpc.flashbots.net", 2_000], [".drpc.org", 100], [".public.blastapi.io", 10],
]);
export const MIN_LOG_PAGE_BLOCKS = 10;
/** Pages one eth_getLogs may take on one endpoint. More is RPC_LOG_PAGES_EXCEEDED, a range limit: the caller halves. */
export const MAX_LOG_PAGES = 128;
export function maxLogRangeFor(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return null;
  }
  const frag = /^#(?:.*&)?maxLogRange=([^&]*)/.exec(u.hash);
  if (frag) {
    if (!/^\d{1,9}$/.test(frag[1]) || Number(frag[1]) < MIN_LOG_PAGE_BLOCKS) throw new SafetyError("RPC_URL_INVALID", `#maxLogRange must be an integer >= ${MIN_LOG_PAGE_BLOCKS}`);
    return Number(frag[1]);
  }
  const host = u.hostname.toLowerCase();
  return LOG_RANGE_DEFAULTS.find(([k]) => (k.startsWith(".") ? host.endsWith(k) : host === k))?.[1] ?? null;
}
const LOG_RANGE_LIMIT_RE = new RegExp(
  [
    "block range", "range (?:is )?too (?:large|wide|big)", "too (?:large|wide) (?:a )?(?:block )?range",
    "too many (?:blocks|results|logs)", "more than \\d[\\d,]* (?:results|logs|blocks)", "response size",
    "(?:limit|limited) (?:to|exceeded)", "exceed(?:s|ed)? (?:the )?(?:max|maximum|limit)", "max(?:imum)? (?:block )?range",
    "query timeout", "logs? limit", "ranges? over \\d[\\d,]* blocks",
  ].join("|"),
  "i",
);
const BEYOND_HEAD_RE = /beyond (?:the )?(?:current )?head/i;
const ARCHIVE_RE = /archive requests? require|requires? a personal token/i;
/**
 * True when an eth_getLogs failure says the range or its reply is too large. That covers:
 * - RPC_RESPONSE_TOO_LARGE and RPC_LOG_PAGES_EXCEEDED;
 * - a JSON-RPC error with code -32005 or a range-limit message, whether it came in an HTTP 200 or was read from a 4xx
 *   body (drpc 400 "ranges over 100 blocks", blastapi 400 "up to a 10 block range");
 * - Tenderly's bare -32602 "invalid params" (only checked for eth_getLogs, where it is the 1,001-block cap);
 * - HTTP 413.
 * "Block range extends beyond current head block" comes from a lagging provider and counts as no answer. So does an
 * archive refusal (ARCHIVE_UNAVAILABLE, or its words in any answer), checked first: publicnode's longer wording "...
 * for this block range" is never a range limit. Anything else is also no answer, never a range limit.
 */
export function isLogRangeLimitError(err) {
  if (!err || typeof err !== "object") return false;
  // round 2: an archive refusal is no answer, read before any range wording ("... for this block range" would match)
  if (err.code === "ARCHIVE_UNAVAILABLE") return false;
  // #847 r3: an endpoint that refused even the minimum page cannot serve ANY smaller range: no answer, never "halve"
  if (err.code === "LOG_RANGE_REFUSED") return false;
  if (err.code === "RPC_RESPONSE_TOO_LARGE" || err.code === "RPC_LOG_PAGES_EXCEEDED" || err.httpStatus === 413) return true;
  const answer = err instanceof RpcAnswerError || (typeof err.code === "number" && !err.transport) ? err : err.rpcError;
  if (answer) {
    const msg = providerText(answer.message);
    if (BEYOND_HEAD_RE.test(msg) || ARCHIVE_RE.test(msg)) return false;
    return Number(answer.code) === -32005 || LOG_RANGE_LIMIT_RE.test(msg) || (Number(answer.code) === -32602 && /^invalid params\.?$/i.test(msg.trim()));
  }
  return Boolean(err.transport || err.code === "RPC_ALL_ENDPOINTS_FAILED") && /\bHTTP 413\b/.test(String(err.message ?? ""));
}
/** Retry-After in ms: delay-seconds (any non-negative integer; a huge one is Infinity, so past every cap) or an
 * HTTP-date (it has letters; a past date is 0). Anything else: null (the exponential wait alone). */
export function retryAfterMs(v, nowMs) {
  const s = String(v ?? "").trim();
  if (/^\d+$/.test(s)) return Number(s) * 1000;
  const t = /[a-z]/i.test(s) ? Date.parse(s) : NaN;
  return Number.isFinite(t) ? Math.max(0, t - nowMs) : null;
}

/**
 * #876 round 4: the deadline scope of one read on ONE provider. Rounds 2 and 3 checked a shared budget object at the
 * call sites that were handed it; a request issued without it (a fallback URL's chain-id check and its retry) was
 * unbounded, and one issued with another provider's object (the merged client's explicit budget) was cut short by that
 * provider's clock. Now:
 * - a scope belongs to exactly one provider (rpcProviderKey of its URLs) and one read; the gate refuses a scope of
 *   another provider (RPC_SCOPE_PROVIDER_MISMATCH), so no budget can be shared across independent providers;
 * - `ms` (a caller's rateLimitBudget.ms, PINNED_READ_BACKOFF_MAX_MS for a pinned read, or null: no deadline) becomes a
 *   deadline when the provider's first request of the read starts, and is never reset: every URL, chain-id check,
 *   retry, wait and log page of that provider in that read uses the same deadline;
 * - every HTTP request of makeRpc starts in requestGate (its only fetch), which refuses to start one past the deadline:
 *   RPC_RATE_LIMITED, budget-exhausted, no answer (never a disagreement).
 * A caller's `{ ms }` is a spec only: it is read, never written, so each provider of each read gets the full budget.
 * Time is the clock of the client that started the scope, never earlier than the nominal end of the last wait.
 */
export const PINNED_READ_BACKOFF_MAX_MS = 20_000;
let scopeSeq = 0;
class DeadlineScope {
  constructor(ms, provider) {
    this.id = ++scopeSeq;
    this.ms = ms;
    this.provider = provider;
    this.deadlineAt = undefined; // fixed by the first request (scopeStart)
  }
}
/** A new deadline scope for one read on `provider`: `ms` (finite, >= 0) or null for no deadline. */
export function deadlineScope(ms, provider) {
  if (ms !== null && !(Number.isFinite(ms) && ms >= 0)) throw new SafetyError("INVALID_INPUT", "a deadline must be a finite ms >= 0 or null");
  if (typeof provider !== "string" || !provider) throw new SafetyError("INVALID_INPUT", "a deadline scope names its provider");
  return new DeadlineScope(ms, provider);
}
function budgetMs(rateLimitBudget) {
  if (rateLimitBudget == null) return null;
  if (!(typeof rateLimitBudget === "object" && Number.isFinite(rateLimitBudget.ms) && rateLimitBudget.ms >= 0)) throw new SafetyError("INVALID_INPUT", "rateLimitBudget must be { ms }");
  return rateLimitBudget.ms;
}
function scopeStart(s, clock) {
  if (s.deadlineAt === undefined) {
    s.clock = clock;
    s.at = clock();
    s.deadlineAt = s.ms === null ? Infinity : s.at + s.ms;
  }
}
function scopeNow(s) {
  s.at = Math.max(s.at, s.clock());
  return s.at;
}
/** True when `ms` more (a wait) still ends by the scope's deadline. */
const scopeFits = (s, ms) => scopeNow(s) + ms <= s.deadlineAt;
async function scopeSleep(s, sleepImpl, ms) {
  const from = scopeNow(s);
  await sleepImpl(ms);
  s.at = Math.max(s.clock(), from + ms); // a wait counts at least its nominal length
}
/** The provider's read gave no answer because its deadline was spent (no request was started). */
function budgetExhausted(redacted, s, why = "") {
  return new RpcNoAnswerError(`RPC HTTP 429 from ${redacted} (RPC_RATE_LIMITED: the provider's ${s.ms} ms backoff deadline is spent${why}; no answer)`, "RATE_LIMITED", {
    code: "RPC_RATE_LIMITED", httpStatus: 429, final: true, budgetExhausted: true,
  });
}
/**
 * #876 round 4: THE gate of every outgoing HTTP request of a makeRpc client (data reads, chain-id checks, transport
 * retries, 429 retries, log pages). It starts the scope's deadline on its first request, refuses a scope of another
 * provider, refuses to start a request past the deadline (budget-exhausted no-answer), and reports each start to
 * `onRequestStart({ provider, url, method, t, deadlineAt, scope })` (deadlineAt null: no deadline).
 */
function requestGate(scope, { provider, redacted, clock, method, onRequestStart, why }) {
  if (!(scope instanceof DeadlineScope)) throw new SafetyError("INVALID_INPUT", "every request needs a deadline scope");
  if (scope.provider !== provider) throw new SafetyError("RPC_SCOPE_PROVIDER_MISMATCH", `${redacted}: a deadline scope of ${scope.provider} is never used for ${provider}`);
  scopeStart(scope, clock);
  const t = scopeNow(scope);
  if (t > scope.deadlineAt) throw budgetExhausted(redacted, scope, why());
  onRequestStart?.({ provider, url: redacted, method, t, deadlineAt: scope.deadlineAt === Infinity ? null : scope.deadlineAt, scope: scope.id });
}

/**
 * #842 r5: THE closed list of JSON-RPC error bodies that are NOT an answer although they parse as the response to our
 * request: a provider refusing to serve, only on the statuses / methods listed, and only when the error is "clean"
 * (a numeric code other than 3, nothing at any revert-data position, no revert / execution / gas / nonce wording), so an
 * execution error can never spell its way onto the list.
 *   RATE_LIMIT  HTTP 429 or 5xx, any method. code -32011 "request limit reached" (base.org; the #876 fixtures),
 *               code -32005 + limit wording (EIP-1474 "limit exceeded"; Infura "daily request count exceeded"),
 *               code 429 + too-many / rate-limit / capacity wording (Alchemy). On 429 the read is backed off as before
 *               (past the budget: RATE_LIMITED); on 5xx it is HTTP_<status>, retried as a transport failure as before.
 *               The same body in an HTTP 200, or on any other status, is an answer.
 *   ARCHIVE     eth_getLogs, HTTP 4xx (not 429). ARCHIVE_RE wording (publicnode 403 -32602 "Archive requests require a
 *               personal token", measured in #876): ARCHIVE_UNAVAILABLE, final; the next URL is asked.
 *   LOG_RANGE   eth_getLogs, HTTP 4xx (not 429). A range-limit error (isLogRangeLimitError: drpc 400 code 35 "ranges over
 *               100 blocks are not supported on free plan", blastapi 400 -32600 "eth_getLogs is limited to up to a 10
 *               block range", measured in #876): LOG_RANGE_LIMIT, final; the paged reader halves its page, then the next
 *               URL is asked.
 * (The pin-hash refusal, "header not found" & co. without data, is not a transport matter: classifyProviderOutcome.)
 */
export const RATE_LIMIT_RPC_SHAPES = Object.freeze([
  Object.freeze({ code: -32011, re: /request limit reached/i }),
  Object.freeze({ code: -32005, re: /rate.?limit|limit exceeded|request count exceeded|too many requests/i }),
  Object.freeze({ code: 429, re: /too many requests|rate.?limit|capacity/i }),
]);
export const NO_ANSWER_RPC_SHAPES = Object.freeze(["RATE_LIMIT", "ARCHIVE", "LOG_RANGE"]);
const EXECUTION_WORDING_RE = /revert|execution|invalid opcode|out of gas|gas required|insufficient funds|nonce/i;
/**
 * #842 r7: the text of a provider-supplied JSON value, for wording checks and log lines. It never throws: a JSON object
 * can carry members named "toString" / "valueOf" that are not functions, and String() of such an object is a TypeError
 * (Codex r6: a well-formed HTTP 500 error with object-valued diagnostics became a NETWORK failure through that throw).
 * A string is itself, null / undefined is "", anything else is String(v) when that works and "" when it does not.
 */
export function providerText(v) {
  if (typeof v === "string") return v;
  if (v === null || v === undefined) return "";
  try {
    return String(v);
  } catch {
    return "";
  }
}
function cleanProviderError(er) {
  if (!er || typeof er !== "object" || typeof er.code !== "number" || er.code === 3) return false;
  // data first: an error that carries any data is never a closed-list refusal, whatever its diagnostics say
  if (![er.data, er.data?.data, er.data?.originalError?.data, er.error?.data].every((d) => d === undefined || d === null)) return false;
  for (const x of [er, er.data, er.data?.originalError, er.error]) {
    // wording is matched on string fields only
    if (x && typeof x === "object" && (x.code === 3 || (typeof x.message === "string" && EXECUTION_WORDING_RE.test(x.message)))) return false;
  }
  return true;
}
/** The closed-list shape (NO_ANSWER_RPC_SHAPES) of JSON-RPC error `er` in a reply with HTTP `status` to `method`, else null. */
export function noAnswerRpcShape(status, method, er) {
  if (!Number.isInteger(status) || (status >= 200 && status <= 299) || !cleanProviderError(er)) return null;
  const msg = providerText(er.message);
  if ((status === 429 || (status >= 500 && status <= 599)) && RATE_LIMIT_RPC_SHAPES.some((s) => s.code === er.code && s.re.test(msg))) return "RATE_LIMIT";
  if (method !== "eth_getLogs" || status < 400 || status > 499 || status === 429) return null;
  if (ARCHIVE_RE.test(msg)) return "ARCHIVE";
  return isLogRangeLimitError(new RpcAnswerError(msg, er.code)) ? "LOG_RANGE" : null;
}
/**
 * #842 r5: the JSON-RPC response for request `id` in a parsed body. { obj }: a response object for our id (an `error`
 * with our id, or with id null / absent: one request per HTTP call, JSON-RPC 2.0 section 5; a `result` with our id),
 * also as an entry of a batch reply; { missing: true }: a batch reply without our entry; null: no JSON-RPC response.
 */
export function jsonRpcResponseFor(parsed, id) {
  if (Array.isArray(parsed)) {
    const hit = parsed.find((x) => x && typeof x === "object" && !Array.isArray(x) && x.id === id && (x.error != null || "result" in x));
    return hit ? { obj: hit } : { missing: true };
  }
  if (!parsed || typeof parsed !== "object") return null;
  if (parsed.error != null && (parsed.id === id || parsed.id == null)) return { obj: parsed };
  return "result" in parsed && parsed.id === id ? { obj: parsed } : null;
}
const isPlainObject = (x) => x !== null && typeof x === "object" && !Array.isArray(x);
/**
 * #842 r6: the WELL-FORMED JSON-RPC 2.0 response for request `id` in a parsed body (one object, or the first batch entry
 * with our id), else null: `jsonrpc` "2.0", an `id` member, exactly one of `result` / `error`; a result needs our id; an
 * error needs our id (or null: the server could not read it, JSON-RPC 2.0 section 5, one request per HTTP call) and
 * must be an object with an integer `code` and a string `message` (its `data` and any other member: kept untouched).
 */
export function wellFormedJsonRpcResponse(parsed, id) {
  const obj = Array.isArray(parsed) ? parsed.find((x) => isPlainObject(x) && x.id === id) : parsed;
  if (!isPlainObject(obj) || obj.jsonrpc !== "2.0" || !Object.hasOwn(obj, "id")) return null;
  const hasResult = Object.hasOwn(obj, "result");
  if (hasResult === Object.hasOwn(obj, "error")) return null;
  if (hasResult) return obj.id === id ? { result: obj.result } : null;
  const er = obj.error;
  const forUs = obj.id === id || obj.id === null;
  return forUs && isPlainObject(er) && Number.isInteger(er.code) && typeof er.message === "string" ? { error: er } : null;
}
/**
 * #842 r6 (Codex REQUEST_CHANGES at aeef8f09): THE classification of one HTTP reply, for EVERY status. Rounds 4 and 5
 * shared one assumption: that a non-2xx reply could take a second, lighter path next to the 2xx path. Round 4 dropped
 * valid JSON-RPC errors on non-2xx; round 5 accepted them but skipped the 2xx path's byte cap, its byte count (the
 * cumulative eth_getLogs page cap read 0 bytes for a non-2xx result) and any envelope validation (`error: {}`, a string
 * error, a string code vetoed agreeing providers). Now makeRpc's transport only does I/O and asks this pure function,
 * which never throws: `{ status, bodyBytes, byteCount, expectedId, maxBytes, method }` -> exactly one of
 *   { kind: "TOO_LARGE", bytes }      byteCount (the bytes the transport saw, a declared content-length included) over
 *                                     maxBytes (null: no cap). Checked first, before parsing, at every status.
 *   { kind: "RESULT", result, bytes } a well-formed response (wellFormedJsonRpcResponse) carrying a result, any status.
 *   { kind: "RPC_ERROR", error, bytes } a well-formed response carrying an error, any status, the error object kept
 *                                     whole; except a closed-list refusal (noAnswerRpcShape: RATE_LIMIT / ARCHIVE /
 *                                     LOG_RANGE, non-2xx only), which is NO_ANSWER with that `shape` and its `error`.
 *   { kind: "NO_ANSWER", reason }     reason HTTP_<status> (NETWORK when the status is unknown) for a non-2xx reply
 *                                     without a well-formed response for our id: no body / unreadable, HTML, broken
 *                                     JSON, `{}`, another id, no `jsonrpc`, both or neither of result / error, an error
 *                                     that is not { integer code, string message }, a batch without our entry.
 *   2xx replies that are not well-formed keep their pre-r6 meaning exactly (the PR body documents it; changing it is
 *   not behaviour-preserving for callers that read a lax 2xx error): non-JSON / no body -> NO_ANSWER NETWORK; a batch
 *   without our entry -> NO_ANSWER BATCH_NO_ENTRY; an `error` of any shape for our id (or id null / absent) -> RPC_ERROR;
 *   a `result` for our id -> RESULT; anything else -> { kind: "MALFORMED", reason, bytes } (a reply, so an answer:
 *   RpcMalformedReplyError). MALFORMED never occurs on a non-2xx status.
 * `bytes` is returned for every accepted reply and is what the cumulative eth_getLogs page cap adds up.
 */
export function classifyHttpReply({ status, bodyBytes, byteCount = null, expectedId, maxBytes = null, method = null }) {
  const twoxx = Number.isInteger(status) && status >= 200 && status <= 299;
  const known = Number.isInteger(status) && status >= 100 && status <= 599;
  const silent = () => ({ kind: "NO_ANSWER", reason: twoxx || !known ? "NETWORK" : `HTTP_${status}` });
  const none = bodyBytes === null || bodyBytes === undefined;
  const bytes = byteCount ?? (none ? 0 : typeof bodyBytes === "string" ? Buffer.byteLength(bodyBytes, "utf8") : bodyBytes.byteLength);
  // the cap first, at every status: the transport stops reading past it (no text, but the byte count it saw)
  if (maxBytes !== null && bytes > maxBytes) return { kind: "TOO_LARGE", bytes };
  if (none) return silent();
  const text = typeof bodyBytes === "string" ? bodyBytes : new TextDecoder("utf-8").decode(bodyBytes);
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    return silent();
  }
  const w = wellFormedJsonRpcResponse(parsed, expectedId);
  if (w && "error" in w) {
    const shape = noAnswerRpcShape(status, method, w.error);
    return shape ? { kind: "NO_ANSWER", reason: known ? `HTTP_${status}` : "NETWORK", shape, error: w.error } : { kind: "RPC_ERROR", error: w.error, bytes };
  }
  if (w) return { kind: "RESULT", result: w.result, bytes };
  if (!twoxx) return silent();
  // a 2xx reply that is not well-formed: its pre-r6 meaning (rule c)
  const loc = jsonRpcResponseFor(parsed, expectedId);
  if (loc?.missing) return { kind: "NO_ANSWER", reason: "BATCH_NO_ENTRY" };
  if (loc?.obj) return loc.obj.error != null ? { kind: "RPC_ERROR", error: loc.obj.error, bytes } : { kind: "RESULT", result: loc.obj.result, bytes };
  const reason = !parsed || typeof parsed !== "object" ? "malformed response" : parsed.id !== expectedId ? "response id mismatch" : "missing result";
  return { kind: "MALFORMED", reason, bytes };
}

/**
 * W69 hardening. On HTTP 429, a read whose answer is fixed (isPinnedRead, or eth_getLogs over a hex range) is asked
 * again up to rateLimitRetries times. Each wait is exponential with jitter, capped at rateLimitMaxDelayMs, and never
 * shorter than Retry-After. The defaults (6 retries, 500 ms base, 8 s cap: under 20 s per read) are the budget that kept
 * Morpho Ethereum health rounds answered on a live free mevblocker under load (2026-12-10: 3 retries / 2 s still left
 * 7 of 8 rounds SCAN_QUORUM_UNMET). When Retry-After asks for longer than the cap, or the budget is spent, the read
 * fails with RPC_RATE_LIMITED: that endpoint gives no answer this round. Any other 429 is retried as before.
 * Head-read backoff (#876 follow-up): call(method, params, { rateLimitBudget }) gives any read, pinned or not, the
 * same backoff under a wall-clock budget `{ ms }` (round 4: one deadline scope per provider per read, see
 * DeadlineScope; makeFailoverRpc hands its URLs the provider's scope as { deadlineScope }). No request starts past the
 * deadline (requestGate), and a wait (or a Retry-After) that would end past it gives up at once: RPC_RATE_LIMITED.
 * openScanQuorum uses it for the unpinned head read. A pinned read without one gets PINNED_READ_BACKOFF_MAX_MS.
 * `onRequestStart` (tests, telemetry) is called at every request start; see requestGate.
 * #842 r5 (Codex REQUEST_CHANGES at ac61aecf): ONE reply path for every HTTP status. The body is always read (2xx under
 * maxResponseBytes; any other status under max(64 KiB, maxResponseBytes)); when it holds a JSON-RPC response for our
 * id (jsonRpcResponseFor) that is not on the closed list NO_ANSWER_RPC_SHAPES, that response is the provider's answer
 * on ANY status (2xx, 4xx, 429, 5xx): a result, or an RpcAnswerError carrying the whole error object (`rpcError`: code,
 * message, data as parsed) and the status (`httpStatus`), final, never re-sent. Only a reply with NO JSON-RPC response
 * for our id (no body, HTML, `{}`, another id on a non-2xx status, a batch without our entry) or a closed-list refusal
 * is a no-answer, and it is typed: RpcNoAnswerError (`noAnswer`: HTTP_<status>, NETWORK, TIMEOUT, RATE_LIMITED,
 * ARCHIVE_UNAVAILABLE, LOG_RANGE_LIMIT, BATCH_NO_ENTRY). A 2xx reply that is not a usable response (an id mismatch, a
 * missing result, null) is RpcMalformedReplyError: a reply, so an answer.
 */
export function makeRpc(url, {
  fetchImpl = globalThis.fetch, timeoutMs = 8000, retries = 1, retryDelayMs = 150, maxResponseBytes = null, maxLogRange,
  rateLimitRetries = 6, rateLimitBaseMs = 500, rateLimitMaxDelayMs = 8_000, sleepImpl = sleep, random = Math.random, now = Date.now,
  onRequestStart = null,
} = {}) {
  if (typeof url !== "string" || !/^https?:\/\//i.test(url)) throw new SafetyError("RPC_URL_INVALID", "RPC URL must be http(s)");
  if (typeof fetchImpl !== "function") throw new SafetyError("RPC_NO_FETCH", "no fetch implementation");
  if (onRequestStart !== null && typeof onRequestStart !== "function") throw new SafetyError("INVALID_INPUT", "onRequestStart must be a function");
  if (maxResponseBytes !== null && !(Number.isSafeInteger(maxResponseBytes) && maxResponseBytes > 0)) {
    throw new SafetyError("INVALID_INPUT", "maxResponseBytes must be null or a positive safe integer");
  }
  const logRange = maxLogRange === undefined ? maxLogRangeFor(url) : maxLogRange;
  if (logRange !== null && !(Number.isSafeInteger(logRange) && logRange >= MIN_LOG_PAGE_BLOCKS)) throw new SafetyError("INVALID_INPUT", `maxLogRange must be null or an integer >= ${MIN_LOG_PAGE_BLOCKS}`);
  reqInt("rateLimitRetries", rateLimitRetries, { min: 0, max: 10 });
  const target = url.split("#")[0]; // the "#maxLogRange" fragment is configuration, never sent
  const redacted = redactUrl(url);
  const providerKey = rpcProviderKey(url) ?? redacted; // the same key makeFailoverRpc groups this URL under
  let nextId = 1;
  let learned = null; // a smaller log page this endpoint proved it needs (kept only after such a page was answered)
  /** The typed no-answer of a non-2xx reply that carries no JSON-RPC answer for us (`er`: a closed-list error, kept whole). */
  function noAnswerOf(status, shape, er) {
    const w = er != null ? ` (${shape === "ARCHIVE" ? "ARCHIVE_UNAVAILABLE " : ""}${er?.code} ${providerText(er?.message).slice(0, 200)})` : "";
    const msg = `RPC HTTP ${status ?? "?"} from ${redacted}${w}`;
    if (shape === "ARCHIVE") return new RpcNoAnswerError(msg, "ARCHIVE_UNAVAILABLE", { network: false, code: "ARCHIVE_UNAVAILABLE", httpStatus: status, rpcError: er, final: true });
    if (shape === "LOG_RANGE") return new RpcNoAnswerError(msg, "LOG_RANGE_LIMIT", { network: false, httpStatus: status, rpcError: er, final: true });
    const known = status !== null && status >= 100 && status <= 599;
    return new RpcNoAnswerError(msg, known ? `HTTP_${status}` : "NETWORK", {
      network: !known || status >= 500 || status === 429, ...(known ? { httpStatus: status } : {}), ...(shape === "RATE_LIMIT" ? { rpcError: er } : {}),
    });
  }
  /** The ONLY place this client calls fetch: every request starts in requestGate under its provider's scope. */
  function send(scope, body, why) {
    requestGate(scope, { provider: providerKey, redacted, clock: now, method: body.method, onRequestStart, why });
    return fetchImpl(target, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
  }
  /**
   * One JSON-RPC request under `scope` (DeadlineScope); `backoff`: an HTTP 429 that is not an answer is waited out and
   * asked again. #842 r6: I/O only. The body of EVERY reply is read under the one per-response cap (maxResponseBytes;
   * null: none) and classifyHttpReply decides what it is, whatever the status. Returns { verdict, httpStatus } for a
   * RESULT / RPC_ERROR / MALFORMED verdict (each with its byte count); throws RPC_RESPONSE_TOO_LARGE for TOO_LARGE and a
   * typed RpcNoAnswerError for NO_ANSWER.
   */
  async function post(body, scope, backoff) {
    let last;
    let limited = 0;
    const why = () => (limited ? ` after ${limited} backoff retries` : last ? ` (${errText(last, 80)})` : "");
    for (let attempt = 0; attempt <= retries; attempt++) {
      try {
        const res = await send(scope, body, why);
        if (!res) throw new RpcNoAnswerError(`RPC request to ${redacted} failed: no response`, "NETWORK");
        const status = Number.isInteger(res.status) ? res.status : res.ok === true ? 200 : null;
        let read;
        try {
          read = await readBodyUpTo(res, maxResponseBytes ?? Infinity);
        } catch (e) {
          read = { text: null, failed: e }; // the status line came, the body did not
        }
        const v = classifyHttpReply({ status, bodyBytes: read.text, byteCount: read.bytes ?? null, expectedId: body.id, maxBytes: maxResponseBytes, method: body.method });
        if (v.kind === "TOO_LARGE") throw new SafetyError("RPC_RESPONSE_TOO_LARGE", `RPC response ${read.declared ? `(content-length ${v.bytes}) ` : ""}from ${redacted} (HTTP ${status ?? "?"}) exceeds the ${maxResponseBytes}-byte cap`);
        if (v.kind !== "NO_ANSWER") return { verdict: v, httpStatus: status }; // the provider's answer, on any status
        if (v.reason === "BATCH_NO_ENTRY") throw new RpcNoAnswerError(`RPC batch reply from ${redacted} has no entry for request ${body.id}`, "BATCH_NO_ENTRY", { network: false, httpStatus: status, final: true });
        if (v.reason === "NETWORK" && read.failed) throw read.failed; // (a 2xx body that broke off: TIMEOUT / NETWORK below)
        if (v.reason === "NETWORK" && status !== null && status >= 200 && status <= 299) throw new RpcNoAnswerError(`RPC non-JSON response from ${redacted}`, "NETWORK");
        const shape = v.shape ?? null;
        const er = v.error ?? null;
        if (status === 429 && backoff) {
          const expo = rateLimitBaseMs * 2 ** limited;
          const wait = Math.max(retryAfterMs(res.headers?.get?.("retry-after"), now()) ?? 0, Math.min(rateLimitMaxDelayMs, expo / 2 + random() * (expo / 2)));
          // a wait must also END by the deadline
          if (limited < rateLimitRetries && wait <= rateLimitMaxDelayMs && scopeFits(scope, wait)) {
            limited++;
            attempt--; // a rate limit spends the backoff budget, not the transport retries
            await scopeSleep(scope, sleepImpl, wait);
            continue; // (the gate reads the deadline again before the next request)
          }
          throw new RpcNoAnswerError(`RPC HTTP 429 from ${redacted} (RPC_RATE_LIMITED after ${limited} backoff retries)`, "RATE_LIMITED", {
            code: "RPC_RATE_LIMITED", httpStatus: 429, final: true, ...(er !== null ? { rpcError: er } : {}),
          });
        }
        throw noAnswerOf(status, shape, er);
      } catch (e) {
        // an answer (never re-read), a spent deadline, or a gate refusal: thrown as is
        if ((e instanceof SafetyError && (e.code === "RPC_RESPONSE_TOO_LARGE" || e.code === "RPC_SCOPE_PROVIDER_MISMATCH" || e.code === "INVALID_INPUT")) || e?.final) throw e;
        last = e instanceof RpcNoAnswerError ? e : new RpcNoAnswerError(`RPC request to ${redacted} failed: ${errText(e, 120)}`, TRANSPORT_NAMES.has(e?.name) ? "TIMEOUT" : "NETWORK");
        if (attempt < retries) {
          if (!scopeFits(scope, retryDelayMs)) throw budgetExhausted(redacted, scope, ` (${errText(last, 80)})`);
          await scopeSleep(scope, sleepImpl, retryDelayMs);
        }
      }
    }
    throw last;
  }
  /**
   * One request -> { result, bytes }, or a typed outcome: RpcAnswerError (the JSON-RPC error for our id, whole, with
   * httpStatus), RpcMalformedReplyError (a 2xx reply that is not a usable response: an answer), RpcNoAnswerError,
   * RPC_RESPONSE_TOO_LARGE. The verdict is classifyHttpReply's; nothing here reads the body again.
   */
  async function rpcCall(method, params, scope, backoff) {
    const id = nextId++;
    const { verdict: v, httpStatus } = await post({ jsonrpc: "2.0", id, method, params }, scope, backoff);
    if (v.kind === "MALFORMED") throw new RpcMalformedReplyError(`RPC ${v.reason} from ${redacted}`);
    if (v.kind === "RPC_ERROR") {
      const er = v.error;
      const obj = typeof er === "object" ? er : null;
      throw new RpcAnswerError(providerText((obj ? obj.message : er) || "rpc error"), obj?.code, obj?.data, { rpcError: er, httpStatus });
    }
    return { result: v.result, bytes: v.bytes };
  }
  // eth_getLogs over a fixed range is split into pages no wider than this endpoint's range (the measured default, the
  // URL fragment, or what it has learned). Pages go out one after another and are joined in order, so the caller gets
  // the whole range and the quorum still compares the whole range. A range-limit answer halves this endpoint's page,
  // down to MIN_LOG_PAGE_BLOCKS; a refusal at that size is LOG_RANGE_REFUSED (no answer from this URL; the
  // failover client then asks the next URL, round 2). Bounds: at most MAX_LOG_PAGES pages (more is RPC_LOG_PAGES_EXCEEDED, a range limit, so the caller halves its span); with maxResponseBytes, all
  // pages together must fit that one-reply cap (RPC_RESPONSE_TOO_LARGE).
  async function getLogsPaged(f, params, scope) {
    const from = BigInt(f.fromBlock);
    const to = BigInt(f.toBlock);
    const size = learned ?? logRange;
    let page = size === null ? to - from + 1n : BigInt(size);
    let shrunk = false;
    let pages = 0;
    let bytes = 0;
    const logs = [];
    for (let a = from; a <= to;) {
      if (pages + Number((to - a) / page) + 1 > MAX_LOG_PAGES) throw new SafetyError("RPC_LOG_PAGES_EXCEEDED", `${redacted}: [${from}, ${to}] needs more than ${MAX_LOG_PAGES} pages of ${page} blocks`);
      const b = to - a + 1n > page ? a + page - 1n : to;
      let r;
      try {
        r = await rpcCall("eth_getLogs", [{ ...f, fromBlock: toQuantity(a), toBlock: toQuantity(b) }, ...params.slice(1)], scope, true);
      } catch (e) {
        if (!isLogRangeLimitError(e) || e.code === "RPC_RESPONSE_TOO_LARGE") throw e;
        // #847 r3 (Codex finding 3a): a TYPED closed-list no-answer (LOG_RANGE_LIMIT), so its classification survives
        // makeFailoverRpc's RPC_ALL_ENDPOINTS_FAILED wrapper (`causes`): a provider whose every endpoint refused is absent
        if (b - a + 1n <= BigInt(MIN_LOG_PAGE_BLOCKS)) {
          throw new RpcNoAnswerError(`${redacted} refuses eth_getLogs over ${b - a + 1n} blocks (${errText(e, 80)})`, "LOG_RANGE_LIMIT", { network: false, code: "LOG_RANGE_REFUSED", final: true });
        }
        page = (b - a + 1n) / 2n > BigInt(MIN_LOG_PAGE_BLOCKS) ? (b - a + 1n) / 2n : BigInt(MIN_LOG_PAGE_BLOCKS);
        shrunk = true;
        continue;
      }
      if (shrunk && (learned === null || Number(page) < learned)) learned = Number(page);
      if (a === from && b === to) return r.result; // one page: the reply as is
      if (!Array.isArray(r.result)) throw new SafetyError("RPC_MALFORMED", "eth_getLogs page is not an array");
      bytes += r.bytes;
      if (maxResponseBytes !== null && bytes > maxResponseBytes) throw new SafetyError("RPC_RESPONSE_TOO_LARGE", `eth_getLogs pages over [${from}, ${to}] exceed the ${maxResponseBytes}-byte cap`);
      for (const l of r.result) logs.push(l);
      pages++;
      a = b + 1n;
    }
    return logs;
  }
  /**
   * One read. Its deadline scope: `deadlineScope` (makeFailoverRpc: the scope of this URL's provider for this read,
   * shared by that provider's URLs only), else a new scope of this provider from `rateLimitBudget` (`{ ms }`, read,
   * never written), else PINNED_READ_BACKOFF_MAX_MS for a pinned read, else no deadline. With a deadline, 429 is backed
   * off under it; eth_getLogs pages are always backed off.
   */
  async function call(method, params = [], { rateLimitBudget = null, deadlineScope: given = null } = {}) {
    assertReadOnlyMethod(method); // BEFORE any network I/O: a send method can never reach the wire
    const ms = budgetMs(rateLimitBudget);
    if (given !== null && !(given instanceof DeadlineScope && given.provider === providerKey)) throw new SafetyError("RPC_SCOPE_PROVIDER_MISMATCH", `${redacted}: deadlineScope must be a scope of ${providerKey}`);
    const scope = given ?? deadlineScope(ms ?? (isPinnedRead(method, params) ? PINNED_READ_BACKOFF_MAX_MS : null), providerKey);
    const f = method === "eth_getLogs" && Array.isArray(params) ? params[0] : null;
    if (f && typeof f === "object" && BLOCK_NUMBER_RE.test(f.fromBlock) && BLOCK_NUMBER_RE.test(f.toBlock) && BigInt(f.fromBlock) <= BigInt(f.toBlock)) return getLogsPaged(f, params, scope);
    return (await rpcCall(method, params, scope, scope.ms !== null)).result;
  }
  return { call, url: undefined, redacted, provider: providerKey };
}

const HEX_ANY_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const CALL_ERROR_WORDING_RE = /revert|invalid opcode|out of gas|gas required exceeds|insufficient funds|nonce/i;
/**
 * W68 round 5: a JSON-RPC error that belongs to the provider, not to the call (same rules as the live signer's
 * isProviderRpcError in keepers_evm/evm_live_signer.mjs, kept local so the scan plane imports nothing from the signer).
 * Revert data anywhere (even "0x"), code 3, or revert / gas / nonce wording at any nesting level is the call's answer.
 */
export function isProviderAnswerError(error) {
  if (!error || typeof error !== "object") return false;
  for (const d of [error.data, error.data?.data, error.data?.originalError?.data, error.error?.data]) {
    if (typeof d === "string" && HEX_ANY_RE.test(d)) return false;
  }
  for (const e of [error, error.data, error.data?.originalError, error.error]) {
    if (!e || typeof e !== "object") continue;
    if (Number(e.code) === 3 || CALL_ERROR_WORDING_RE.test(providerText(e.message))) return false;
  }
  const code = Number(error.code);
  if (code === -32005 || code === -32603 || code === -32002) return true;
  return /rate.?limit|too many requests|limit exceeded|timeout|timed out|header not found|busy|overloaded|unavailable|internal error|upstream|capacity|try again|temporar/i.test(providerText(error.message));
}

/**
 * #842 r4 (Codex REQUEST_CHANGES at 60e898a5): THE classification of one provider's outcome for a read whose reply is
 * a VOTE (the Morpho Blue liquidation plan's simulation, gas estimate and quote batch). Rounds 2-3 assumed "an error is
 * no answer unless a recogniser lists it as an answer"; an unlisted execution error (code 3 "execution failed", -32000
 * "gas required exceeds allowance") was dropped and the other providers outvoted it. The default is now inverted:
 *   outcome = { ok: true, result } | { ok: false, error }, optionally { pinConfirmed: false } (q.confirmPin failed after
 *   the reply landed).
 *   NO_ANSWER is a CLOSED allow-list (reason):
 *     PIN_UNCONFIRMED  pinConfirmed === false;
 *     RATE_LIMITED     HTTP 429 past the client's backoff budget (code RPC_RATE_LIMITED, a transport error);
 *     HTTP_<status>    an HTTP status whose reply had no JSON-RPC error body (makeRpc's RpcTransportError, no rpcError);
 *     NETWORK          a network failure / non-JSON body (RpcTransportError with network: true, no rpcError);
 *     TIMEOUT          a fetch abort / timeout (error name TimeoutError or AbortError);
 *     ALL_ENDPOINTS    makeFailoverRpc's RPC_ALL_ENDPOINTS_FAILED, only when it carries `causes` and EVERY cause is
 *                      itself a NO_ANSWER (one cause with a JSON-RPC body makes the whole outcome that answer);
 *     PIN_REFUSED      the provider refusing the pinned block hash: a JSON-RPC error whose message the scan quorum's
 *                      own recogniser matches (NOT_CANONICAL_RE: "header not found", "unknown block", "block not
 *                      found", "not currently canonical", "missing trie node"), and that carries NO data at any of the
 *                      revert-data positions, code !== 3 and no "revert" wording (a contract's revert reason can never
 *                      spell its way out of a vote).
 *   EVERYTHING ELSE is an ANSWER: any result of any shape ({ kind: ANSWER, value }), and any error of any code / message
 *   / data, a bare Error, a SafetyError, a malformed envelope ({ kind: ANSWER, error: { code, message, data } }). An
 *   error-as-answer never agrees with a result-as-answer. Pure: no I/O, never throws.
 * #842 r5 (Codex REQUEST_CHANGES at ac61aecf): r4 was right only if the transport handed it the whole truth, and
 * makeRpc's parser discarded a JSON-RPC error that came with HTTP 5xx / 429 (or kept only its code and message on 4xx).
 * makeRpc now types its outcomes and this function keys on the type first: RpcNoAnswerError -> NO_ANSWER with its
 * closed-list reason (HTTP_<status> / NETWORK / TIMEOUT / RATE_LIMITED / ARCHIVE_UNAVAILABLE / LOG_RANGE_LIMIT /
 * BATCH_NO_ENTRY: no JSON-RPC response for our id, or a NO_ANSWER_RPC_SHAPES refusal); RpcMalformedReplyError -> ANSWER;
 * RpcAnswerError -> ANSWER (whatever its httpStatus) unless PIN_REFUSED, read over its whole error object. Untyped
 * errors (other clients, test doubles) keep the r4 rules above.
 */
export function classifyProviderOutcome(outcome) {
  if (outcome?.pinConfirmed === false) return { kind: "NO_ANSWER", reason: "PIN_UNCONFIRMED" };
  if (outcome?.ok === true) return { kind: "ANSWER", value: outcome.result };
  const error = outcome?.error;
  const reason = noAnswerReason(error, 0);
  return reason ? { kind: "NO_ANSWER", reason } : { kind: "ANSWER", error: answerErrorOf(error) };
}
const TRANSPORT_NAMES = new Set(["TimeoutError", "AbortError"]);
function noAnswerReason(e, depth) {
  if (!e || typeof e !== "object") return null;
  // #842 r5: makeRpc's outcomes are typed; the type decides, never the text. A no-answer names its closed-list reason;
  // a malformed reply is a reply; a JSON-RPC error (on ANY HTTP status) is an answer unless it is a pin-hash refusal
  if (e instanceof RpcNoAnswerError) return e.noAnswer;
  if (e instanceof RpcMalformedReplyError) return null;
  if (e instanceof RpcAnswerError) return isPinHashRefusal(e) ? "PIN_REFUSED" : null;
  // (untyped errors: other clients and test doubles, by the round-4 rules below)
  // (a DOMException carries a legacy numeric code: TimeoutError 23, AbortError 20)
  const dom = typeof DOMException === "function" && e instanceof DOMException;
  if (TRANSPORT_NAMES.has(e.name) && (dom || e.code === undefined) && e.rpcError == null && e.data == null) return "TIMEOUT";
  if (e.code === "RPC_ALL_ENDPOINTS_FAILED") {
    const causes = Array.isArray(e.causes) ? e.causes : [];
    return depth === 0 && causes.length && causes.every((c) => noAnswerReason(c, depth + 1) !== null) ? "ALL_ENDPOINTS" : null;
  }
  if (e.transport === true && e.rpcError == null) {
    if (e.code === "RPC_RATE_LIMITED") return "RATE_LIMITED";
    if (Number.isInteger(e.httpStatus)) return `HTTP_${e.httpStatus}`;
    if (e.network === true && e.code === undefined) return "NETWORK";
    return null; // malformed envelope / id mismatch / missing result: a reply, so an answer
  }
  return isPinHashRefusal(e) ? "PIN_REFUSED" : null;
}
function isPinHashRefusal(e) {
  // the JSON-RPC error: a transport error's JSON body (an HTTP 4xx, rpcError), else the error itself (numeric code)
  const body = e.transport === true && e.rpcError && typeof e.rpcError === "object";
  const rpc = body ? e.rpcError : typeof e.code === "number" ? e : null;
  if (!rpc || typeof rpc.code !== "number") return false;
  // (r5: an RpcAnswerError's whole error object, `rpcError`, is read too: nested data anywhere in it is an answer)
  const whole = !body && e instanceof RpcAnswerError && e.rpcError && typeof e.rpcError === "object" ? [e.rpcError] : [];
  for (const x of body ? [rpc, e] : [rpc, ...whole]) {
    for (const d of [x.data, x.data?.data, x.data?.originalError?.data, x.error?.data]) if (d !== undefined && d !== null) return false;
    if (x.code === 3 || /revert/i.test(providerText(x.message))) return false;
  }
  return NOT_CANONICAL_RE.test(providerText(rpc.message));
}
/** The recorded form of an error-as-answer: its JSON-RPC code (or our error code), message (bounded) and data (whole). */
function answerErrorOf(e) {
  if (!e || typeof e !== "object") return { code: null, message: String(e).slice(0, 120), data: null };
  const src = e.code === "RPC_ALL_ENDPOINTS_FAILED" ? (e.causes ?? []).find((c) => noAnswerReason(c, 1) === null) ?? e : e;
  const rpc = src.transport === true && src.rpcError && typeof src.rpcError === "object" ? src.rpcError : src;
  const whole = src instanceof RpcAnswerError && src.rpcError && typeof src.rpcError === "object" ? src.rpcError : {}; // (r5: the whole error object)
  const data = [rpc.data, rpc.data?.data, rpc.data?.originalError?.data, rpc.error?.data, whole.error?.data].find((d) => typeof d === "string") ?? null;
  return { code: rpc.code ?? null, message: providerText(rpc.message).slice(0, 120), data }; // (data whole: the simulation compares it byte for byte)
}

/**
 * #847 r3 (Codex REQUEST_CHANGES at e4c747b5, finding 3): THE outcome of ONE provider's eth_getLogs read in a log quorum,
 * from (its per-endpoint outcomes, its pin confirmation). Rounds 1-2 shared one assumption: that each call site opts into
 * the answer rule, here by testing "is it a range limit?" on the provider's whole outcome BEFORE the pin witness was
 * applied, and by letting the failover wrapper (RPC_ALL_ENDPOINTS_FAILED) stand for its endpoints. Now:
 *   outcome = { ok: true, result } | { ok: false, error }; pinConfirmed === false = a pin witness of this provider failed
 *   (before or after its logs landed); isRangeLimit = the caller's range-limit recogniser (default isLogRangeLimitError).
 *   1. pinConfirmed === false        -> { kind: "NO_ANSWER", reason: "PIN_UNCONFIRMED" }, WHATEVER it returned (logs, an
 *      error, a range limit): a provider off the pinned chain is absent.
 *   2. ok                            -> { kind: "LOGS", value: result }
 *   3. the endpoints' outcomes: the failover wrapper's `causes` (each URL of this provider), else the error itself; each:
 *        RANGE_LIMIT  isRangeLimit(it) (the reply or range is too large: RPC_RESPONSE_TOO_LARGE, RPC_LOG_PAGES_EXCEEDED,
 *                     a -32005 / range-wording answer);
 *        NO_ANSWER    classifyProviderOutcome NO_ANSWER (the closed list: network, timeout, non-JSON-RPC body, RATE_LIMIT /
 *                     ARCHIVE / LOG_RANGE shapes incl. LOG_RANGE_REFUSED at the minimum page, a refused pin hash);
 *        ANSWER       anything else (a JSON-RPC error at any HTTP status, a malformed reply, an untyped error).
 *      any ANSWER endpoint           -> { kind: "ERROR_ANSWER", error } (the first; never agrees with a log list)
 *      else any RANGE_LIMIT endpoint -> { kind: "RANGE_LIMIT", error } (the first; absent unless the quorum needs it)
 *      else                          -> { kind: "NO_ANSWER", reason } (every endpoint gave a closed-list no-answer)
 * Pure, never throws.
 */
export function classifyLogReadOutcome(outcome, { isRangeLimit = isLogRangeLimitError } = {}) {
  if (outcome?.pinConfirmed === false) return { kind: "NO_ANSWER", reason: "PIN_UNCONFIRMED" };
  if (outcome?.ok === true) return { kind: "LOGS", value: outcome.result };
  const error = outcome?.error;
  const causes = error && typeof error === "object" && error.code === "RPC_ALL_ENDPOINTS_FAILED" && Array.isArray(error.causes) && error.causes.length ? error.causes : [error];
  const per = causes.map((e) => {
    let ranged = false;
    try {
      ranged = isRangeLimit(e) === true;
    } catch {
      ranged = false;
    }
    if (ranged) return { kind: "RANGE_LIMIT", e };
    const c = classifyProviderOutcome({ ok: false, error: e });
    return c.kind === "NO_ANSWER" ? { kind: "NO_ANSWER", reason: c.reason, e } : { kind: "ANSWER", e };
  });
  const answer = per.find((x) => x.kind === "ANSWER");
  if (answer) return { kind: "ERROR_ANSWER", error: answer.e };
  const ranged = per.find((x) => x.kind === "RANGE_LIMIT");
  if (ranged) return { kind: "RANGE_LIMIT", error: ranged.e };
  return { kind: "NO_ANSWER", reason: per.length > 1 ? "ALL_ENDPOINTS" : per[0].reason };
}

/** A provider client's identity: the repo's rpcProviderKey rule on its `provider` tag (blank: none, never counted). */
export function providerIdentityOf(p) {
  const s = typeof p?.provider === "string" ? p.provider.trim().toLowerCase() : "";
  if (!s) return null;
  return rpcProviderKey(s) ?? rpcProviderKey(`https://${s}`) ?? s;
}
/**
 * #847 r3 (Codex REQUEST_CHANGES at e4c747b5, finding 2): THE historical anchor vote, shared by every borrower scan
 * (Compound v3, Aave v3; was Compound's own, and the Aave scan kept a lenient copy). Are the index anchors (each
 * { block, hash }) blocks of the pinned chain? Per scan provider of `quorum` (an openScanQuorum), in parallel: one
 * eth_getBlockByNumber per anchor, then quorum.confirmPin(p) AFTER every reply landed; a provider's replies count only
 * when that confirmation succeeds (else PIN_UNCONFIRMED: absent, it can neither confirm an anchor nor report a reorg).
 * Each reply is classified by classifyProviderOutcome: a NO_ANSWER provider is absent; an ANSWER that is a JSON-RPC error
 * (any HTTP status), or a result that is not a block object of that number with a 32-byte hash (type-checked before any
 * pattern), refuses the vote (CURSOR_ANSWER_MISMATCH). A confirmed hash other than the anchor's -> that anchor is gone
 * (the block left the canonical chain: the caller reports REORG_BELOW_CURSOR); fewer than 2 DISTINCT confirmed
 * providers (providerIdentityOf) naming it -> CURSOR_UNCONFIRMED. -> the anchors that are NOT on the pinned chain.
 */
export async function anchorsOnPinnedChain(quorum, anchors) {
  if (!anchors.length) return [];
  const per = await Promise.all((quorum.scanProviders ?? []).map(async (p) => {
    const replies = await Promise.all(anchors.map((k) => Promise.resolve()
      .then(() => p.call("eth_getBlockByNumber", [toQuantity(k.block), false]))
      .then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }))));
    const pinConfirmed = await Promise.resolve().then(() => quorum.confirmPin(p)).then(() => true, () => false);
    return { id: providerIdentityOf(p), got: replies.map((o) => classifyProviderOutcome({ ...o, pinConfirmed })) };
  }));
  const gone = [];
  anchors.forEach((k, i) => {
    const hashes = [];
    for (const { id, got } of per) {
      const c = got[i];
      if (c.kind === "NO_ANSWER") continue;
      const b = c.error ? null : c.value;
      const hash = b && typeof b === "object" && !Array.isArray(b) && typeof b.hash === "string" && BLOCK_HASH_RE.test(b.hash) ? b.hash.toLowerCase() : null;
      let num = null;
      try {
        num = b && typeof b.number === "string" ? quantityToBig(b.number, "block.number") : null;
      } catch {
        num = null;
      }
      if (hash === null || num !== k.block) throw new SafetyError("CURSOR_ANSWER_MISMATCH", `a confirmed provider answered the anchor block ${k.block} read with an error or a malformed block`);
      hashes.push({ id, hash });
    }
    if (hashes.some((h) => h.hash !== k.hash)) {
      gone.push(k);
      return;
    }
    const n = new Set(hashes.map((h) => h.id).filter((x) => x !== null)).size;
    if (n < 2) throw new SafetyError("CURSOR_UNCONFIRMED", `${n} distinct confirmed provider(s) named the anchor block ${k.block}, 2 required`);
  });
  return gone;
}

// W68 round 6: where each state read takes its block parameter (eth_getLogs takes a filter and is never "pinned")
const BLOCK_PARAM_INDEX = Object.freeze({
  eth_call: 1, eth_estimateGas: 1, eth_getBalance: 1, eth_getCode: 1, eth_getTransactionCount: 1, eth_getStorageAt: 2, eth_getBlockByNumber: 0,
});
const BLOCK_NUMBER_RE = /^0x[0-9a-fA-F]{1,16}$/;
const BLOCK_HASH_RE = /^0x[0-9a-fA-F]{64}$/;
/**
 * W68 round 6: true when a read names one exact block (a hex block number, or an EIP-1898 { blockHash } /
 * { blockNumber } object), so every endpoint that answers it answers for the same state. "latest" / "pending" /
 * "safe" / "finalized", a missing tag and every eth_getLogs are not pinned.
 */
export function isPinnedRead(method, params) {
  const at = BLOCK_PARAM_INDEX[method];
  if (at === undefined || !Array.isArray(params)) return false;
  const tag = params[at];
  if (typeof tag === "string") return BLOCK_NUMBER_RE.test(tag);
  if (!tag || typeof tag !== "object") return false;
  return (typeof tag.blockHash === "string" && BLOCK_HASH_RE.test(tag.blockHash)) || (typeof tag.blockNumber === "string" && BLOCK_NUMBER_RE.test(tag.blockNumber));
}

/**
 * Several endpoints behind one read-only interface. Transport failures move to the next endpoint (the primary is
 * retried first again after primaryRetryMs). A JSON-RPC error is an answer and is thrown as is, from the FIRST endpoint
 * that gave it (W68 round 6): no error shape is read to decide a failover, so a caller's signal (eth_getLogs -32005
 * range limit, response-size limit) can never be replaced by a lagging secondary's "beyond head" / "header not found".
 * The one exception is a read pinned to one block (isPinnedRead: a hex number or an EIP-1898 hash): there a provider
 * error (isProviderAnswerError) asks the next endpoint, which can only answer for that same block or fail. eth_getLogs
 * is never pinned; an endpoint that refuses even its minimum eth_getLogs page (LOG_RANGE_REFUSED, #876 round 2) moves to
 * the next endpoint like a transport failure. With expectChainId every endpoint must answer that chain id once or it is never used (fail closed on
 * a mispointed RPC); one that has not answered yet (down) is asked again on its next use.
 * W69: `providers` = one such failover client per DISTINCT provider (rpcProviderKey: one per registrable domain) over
 * that provider's own URLs, for the armed scan quorum (openScanQuorum). Each keeps its own rotation; none notifies.
 * #876 rounds 3-4: a read's 429 backoff deadline (a caller's rateLimitBudget, or PINNED_READ_BACKOFF_MAX_MS for a
 * pinned read) is ONE DeadlineScope per provider, handed to each of its URLs in turn (chain-id checks included), and a
 * fresh one for every other provider; once it has passed, the gate starts no request of that provider (RPC_RATE_LIMITED,
 * budget-exhausted: no answer, never a disagreement), and an independent provider still gets its own full budget.
 */
export function makeFailoverRpc(urls, { expectChainId, onSwitch = () => {}, now = () => Date.now(), primaryRetryMs = 60_000, clientFactory = makeRpc, ...opts } = {}) {
  const list = [...new Set((urls || []).map((u) => String(u || "").trim()).filter(Boolean))];
  if (!list.length) throw new SafetyError("RPC_NO_ENDPOINTS", "at least one RPC URL is required");
  const clients = list.map((u) => clientFactory(u, opts));
  const verified = new Array(list.length).fill(expectChainId === undefined);
  const banned = new Array(list.length).fill(false);
  const failures = new Array(list.length).fill(0);
  const providerOf = list.map((u, i) => rpcProviderKey(u) ?? clients[i].redacted);

  /** The chain-id check of URL i, under the read's scope of i's provider (round 4: it and its retries are gated too). */
  async function verifyChain(i, scope) {
    if (verified[i] || banned[i]) return !banned[i];
    const got = quantityToBig(await (scope === null ? clients[i].call("eth_chainId", []) : clients[i].call("eth_chainId", [], { deadlineScope: scope })), "chainId");
    if (got !== BigInt(expectChainId)) {
      banned[i] = true;
      throw new SafetyError("RPC_WRONG_CHAIN", `${clients[i].redacted} answers chain ${got}, expected ${expectChainId}`);
    }
    verified[i] = true;
    return true;
  }
  /** One read over the endpoints `idxs` (in rotation order from `st.pos`); `notify`: report a switch (onSwitch). */
  async function callOver(idxs, st, method, params, notify, callOpts) {
    assertReadOnlyMethod(method);
    if (st.pos !== 0 && now() - st.at >= primaryRetryMs && !banned[idxs[0]]) st.pos = 0;
    let lastErr;
    const causes = []; // #842 r4: every endpoint failure, so a caller can tell an all-transport failure from an answer
    const pinned = isPinnedRead(method, params);
    let providerAnswer = null; // a pinned read's first provider error in an HTTP 200 (rethrown as is if no endpoint answers)
    let rateLimited = 0; // endpoints that gave RPC_RATE_LIMITED (429 past the backoff budget)
    // round 4: ONE deadline scope per PROVIDER for this read, shared by that provider's URLs only (chain-id checks,
    // retries and pages included): the caller's budget `{ ms }` is applied to each provider afresh (never shared across
    // providers, never written), else PINNED_READ_BACKOFF_MAX_MS for a pinned read, else no deadline (no scope passed)
    const ms = budgetMs(callOpts?.rateLimitBudget) ?? (pinned ? PINNED_READ_BACKOFF_MAX_MS : null);
    const scopes = new Map();
    const scopeFor = (i) => {
      if (ms === null) return null;
      const key = providerOf[i];
      if (!scopes.has(key)) scopes.set(key, deadlineScope(ms, key));
      return scopes.get(key);
    };
    for (let step = 0; step < idxs.length; step++) {
      const k = (st.pos + step) % idxs.length;
      const i = idxs[k];
      if (banned[i]) continue;
      const scope = scopeFor(i);
      try {
        // a URL of a provider whose deadline is spent is refused by the gate before its chain-id check or read starts
        await verifyChain(i, scope);
        const out = scope === null ? (callOpts === undefined ? await clients[i].call(method, params) : await clients[i].call(method, params, callOpts)) : await clients[i].call(method, params, { deadlineScope: scope });
        if (k !== st.pos) {
          if (notify) onSwitch(clients[idxs[st.pos]].redacted, clients[i].redacted);
          st.pos = k;
          st.at = now();
        }
        return out;
      } catch (e) {
        if (e instanceof RpcAnswerError) {
          // an answer, not an outage: thrown as is (every eth_getLogs, every unpinned read, any revert). Only a pinned
          // read's provider error (-32005 rate limit, -32603 internal, -32002 unavailable) asks the next endpoint for
          // the same block. #842 r5: an unpinned read's JSON-RPC error that came with a non-2xx status (until r5 a
          // transport failure) still asks the next endpoint, as before; it stays in `causes`, so it is never dropped
          const non2xx = Number.isInteger(e.httpStatus) && (e.httpStatus < 200 || e.httpStatus > 299);
          if (pinned ? !isProviderAnswerError(e) : !non2xx) throw e;
          failures[i]++;
          if (pinned) providerAnswer ??= e;
          lastErr = e;
          causes.push(e);
          continue;
        }
        if (e instanceof SafetyError && e.code === "RPC_WRONG_CHAIN") {
          lastErr = e;
          causes.push(e);
          continue;
        }
        // round 2: an endpoint that refuses even the minimum eth_getLogs page (LOG_RANGE_REFUSED) cannot serve this
        // range; the next URL (this provider's, then any other) is asked, as an HTTP 4xx refusal was before paging
        if (!(e && e.transport) && !(e instanceof SafetyError && (e.code === "RPC_MALFORMED" || e.code === "LOG_RANGE_REFUSED"))) throw e;
        failures[i]++;
        lastErr = e;
        causes.push(e);
        if (e.code === "RPC_RATE_LIMITED") rateLimited++;
      }
    }
    // every endpoint failed: when one answered a pinned read with a provider error, the first such answer is thrown as is
    if (providerAnswer) throw providerAnswer;
    const all = Object.assign(new SafetyError("RPC_ALL_ENDPOINTS_FAILED", `${idxs.length} endpoint(s) failed: ${errText(lastErr, 140)}`), { causes });
    // (every endpoint asked was rate limited past its backoff: named, so a quorum reports it as no answer)
    throw rateLimited > 0 && rateLimited === idxs.filter((i) => !banned[i]).length ? Object.assign(all, { rateLimited: true }) : all;
  }
  const main = { pos: 0, at: 0 };
  const all = list.map((_, i) => i);
  const groups = new Map();
  list.forEach((u, i) => {
    const key = providerOf[i];
    (groups.get(key) ?? groups.set(key, []).get(key)).push(i);
  });
  const providers = [...groups].map(([provider, idxs]) => {
    const st = { pos: 0, at: 0 };
    return { provider, call: (method, params = [], callOpts) => callOver(idxs, st, method, params, false, callOpts) };
  });
  return {
    call: (method, params = [], callOpts) => callOver(all, main, method, params, true, callOpts),
    providers, endpoints: clients.map((c) => c.redacted), get activeEndpoint() { return clients[main.pos].redacted; }, failures,
  };
}

const HEX_DATA_RE = /^0x([0-9a-fA-F]{2})*$/;
export async function getHead(rpc, callOpts) {
  const b = await (callOpts === undefined ? rpc.call("eth_getBlockByNumber", ["latest", false]) : rpc.call("eth_getBlockByNumber", ["latest", false], callOpts));
  if (!b || typeof b !== "object") throw new SafetyError("RPC_MALFORMED", "latest block missing");
  const number = quantityToBig(b.number, "block.number");
  const timestampS = quantityToBig(b.timestamp, "block.timestamp");
  if (timestampS <= 0n) throw new SafetyError("RPC_MALFORMED", "block.timestamp is zero");
  const baseFeePerGas = b.baseFeePerGas == null ? null : quantityToBig(b.baseFeePerGas, "block.baseFeePerGas");
  if (b.hash != null && (typeof b.hash !== "string" || !BLOCK_HASH_RE.test(b.hash))) throw new SafetyError("RPC_MALFORMED", "block.hash is not 32 bytes");
  return { number, timestampS, baseFeePerGas, hash: b.hash == null ? null : b.hash.toLowerCase() };
}
export async function getGasPriceWei(rpc) {
  const p = quantityToBig(await rpc.call("eth_gasPrice", []), "gasPrice");
  if (p <= 0n) throw new SafetyError("RPC_MALFORMED", "gas price is zero");
  return p;
}
export async function ethCall(rpc, to, data, blockTag = "latest") {
  const out = await rpc.call("eth_call", [{ to, data }, blockTag]);
  if (typeof out !== "string" || !HEX_DATA_RE.test(out)) throw new SafetyError("RPC_MALFORMED", "eth_call result is not hex data");
  return out;
}

// Multicall3's own views, executed first in every quorum batch: the chain, block, timestamp and BASEFEE it ran at.
const MC3_HEADER = ["getChainId()", "getBlockNumber()", "getCurrentBlockTimestamp()", "getBasefee()"].map((sig) => [MULTICALL3_ADDRESS, true, selector(sig)]);
const NOT_CANONICAL_RE = /not currently canonical|unknown block|header not found|block not found|missing trie node/i;
// a provider answering one of these contradicts the others: the read is refused, whoever else answered
const QUORUM_REFUSALS = new Set(["RPC_MALFORMED", "RPC_WRONG_CHAIN", "SCAN_BLOCK_NOT_CANONICAL", "SCAN_HEADER_MISMATCH", "SCAN_HEADER_UNATTESTED", "BASE_FEE_MISMATCH", "BASE_FEE_UNATTESTED", "MULTICALL_LENGTH_MISMATCH"]);
/**
 * Settled per-provider answers -> the answers. Throws a contradiction (QUORUM_REFUSALS, first in provider order), or,
 * when fewer than 2 providers answered, the first named reason (STALE_HEAD, ...) or SCAN_QUORUM_UNMET. A provider
 * that did not answer (down, lagging) is never counted as agreeing.
 * #842 r4: with `answerRefusal` (a code), a rejection that classifyProviderOutcome calls an ANSWER (a JSON-RPC error of
 * any code, a malformed reply) refuses the read under that code too: only a NO_ANSWER rejection is left out.
 */
const PIN_REFUSAL_REASON = "PIN_REFUSED"; // (classifyProviderOutcome's no-answer reason for a refused pin hash)
/**
 * #846 r2 (Codex REQUEST_CHANGES at 7433df49, finding 2): ONE provider's pinned read, issued as several Multicall3
 * chunks, is classified from EVERY chunk outcome it produced (mapSettledLimit: each chunk already issued is awaited,
 * never raced), not from the first rejection to arrive. `outcomes`: per chunk { status: "fulfilled", value } |
 * { status: "rejected", reason } | { status: "skipped" } (never issued: an earlier chunk had failed). The rule:
 *   1. every chunk fulfilled                               -> { kind: "ROWS", rows } (chunk order)
 *   2. else any rejection with a QUORUM_REFUSALS code      -> { kind: "REFUSAL", reason } (first in chunk order): a
 *      contradiction, which refuses the read whoever else answered
 *   3. else any rejection classifyProviderOutcome calls an ANSWER (a JSON-RPC error of any code, a malformed reply)
 *                                                          -> { kind: "ANSWER_ERROR", reason } (first in chunk order):
 *      the provider HAS answered this read and one answer is an error, so the read is refused (an error never agrees
 *      with a result; #847 r3: for every caller, there is no lenient mode)
 *   4. else (results mixed with no-answers / chunks never issued) -> { kind: "NO_ANSWER", reason }: the provider is
 *      ABSENT for the WHOLE read: never partially used, never counted as agreeing on any row.
 * Pure, never throws.
 */
export function classifyChunkedBatch(outcomes) {
  const list = Array.isArray(outcomes) ? outcomes : [];
  if (list.length && list.every((o) => o?.status === "fulfilled")) return { kind: "ROWS", rows: list.map((o) => o.value) };
  const rejected = list.filter((o) => o?.status === "rejected");
  const hard = rejected.find((o) => QUORUM_REFUSALS.has(o.reason?.code));
  if (hard) return { kind: "REFUSAL", reason: hard.reason };
  const answer = rejected.find((o) => classifyProviderOutcome({ ok: false, error: o.reason }).kind === "ANSWER");
  if (answer) return { kind: "ANSWER_ERROR", reason: answer.reason };
  return { kind: "NO_ANSWER", reason: rejected[0]?.reason ?? new SafetyError("SCAN_QUORUM_UNMET", "no chunk of the pinned read was answered") };
}

function quorumAnswers(settled, what, answerRefusal = null) {
  const hard = settled.find((r) => r.status === "rejected" && QUORUM_REFUSALS.has(r.reason?.code));
  if (hard) throw hard.reason;
  if (answerRefusal !== null) {
    for (const r of settled) {
      if (r.status !== "rejected") continue;
      const c = classifyProviderOutcome({ ok: false, error: r.reason });
      if (c.kind === "ANSWER") throw new SafetyError(answerRefusal, `${what}: a provider answered with an error (code ${String(c.error.code).slice(0, 24)} ${c.error.message.slice(0, 60)}), which never agrees with a result`);
    }
  }
  const ok = settled.filter((r) => r.status === "fulfilled").map((r) => r.value);
  if (ok.length >= 2) return ok;
  // #847 r2 (ONE answer rule): a provider that refused the pin's hash (classifyProviderOutcome PIN_REFUSED) is absent,
  // never a veto; only when too few providers are left does the read fail, under the code it always had
  if (settled.some((r) => r.status === "rejected" && classifyProviderOutcome({ ok: false, error: r.reason }).reason === PIN_REFUSAL_REASON)) {
    throw new SafetyError("SCAN_BLOCK_NOT_CANONICAL", `${what}: ${ok.length} distinct provider(s) answered at the pinned block, 2 required; the others refused its hash`);
  }
  const why = settled.find((r) => r.status === "rejected" && r.reason instanceof SafetyError)?.reason ?? settled.find((r) => r.status === "rejected")?.reason;
  if (why instanceof SafetyError && why.code !== "RPC_ALL_ENDPOINTS_FAILED") throw why;
  const limited = settled.filter((r) => r.status === "rejected" && r.reason?.rateLimited === true).length;
  throw new SafetyError("SCAN_QUORUM_UNMET", `${what}: ${ok.length} distinct provider(s) answered, 2 required${limited ? `; ${limited} RPC_RATE_LIMITED (no answer)` : ""}${why ? ` (${errText(why, 100)})` : ""}`);
}

/**
 * W69 attack matrix (armed scans). The scan block and every state read behind a plan come from >= 2 DISTINCT
 * providers (rpc.providers, makeFailoverRpc), all asked in parallel, never from the first URL that answers:
 *   - head: every provider's latest block (with its hash and a fresh timestamp); a provider that is down, stale or
 *     ahead of the clock is no answer (fewer than 2 answers: refused). Two answers at one number with two hashes are
 *     SCAN_BLOCK_NOT_CANONICAL; one hash with two headers SCAN_HEADER_MISMATCH, or BASE_FEE_MISMATCH. A head without a
 *     base fee is BASE_FEE_UNATTESTED (r2: a missing base fee would switch the batch BASEFEE check off). The pin is the
 *     highest block >= 2 answering providers have reached (the second-highest head: with two providers the lower one,
 *     so honest providers a block apart agree on it), named by its hash; a provider below the pin is lagging and is
 *     not asked (never counted). `freshHead` is the newest head answered: the plans TARGET it (minBlockNumber, see the
 *     builders), so a lagging provider can choose which state is read, never which head the signer simulates on;
 *     the pin must be within maxHeadLagS of that newest head (SCAN_PIN_STALE), on top of every head's own clock check;
 *   - callMany(items): one Multicall3 batch per chunk on every answering provider, pinned to that hash (EIP-1898,
 *     requireCanonical) and led by getChainId / getBlockNumber / getCurrentBlockTimestamp / getBasefee (gasPrice = the
 *     pinned base fee, so BASEFEE is the block's): each provider's own execution must state the pinned header (an old
 *     block replayed as the head, a moving head or a spoofed base fee is SCAN_HEADER_MISMATCH / BASE_FEE_MISMATCH), a
 *     provider without that block refuses (SCAN_BLOCK_NOT_CANONICAL), and every row must be the same bytes on every
 *     provider that answered (case-insensitive), else `mismatchCode`. A provider that does not answer is never counted.
 * gasPriceWei (withGasPrice, r2): the pinned block's base fee, never one provider's eth_gasPrice. Every pinned batch on
 * every provider that answers must state that same BASEFEE, so any row priced with it rests on >= 2 agreeing providers;
 * the priority on top is the scanner's configured bid (profit share, capped), sized separately.
 */
/** W69 hardening: pinned Multicall3 chunks in flight per provider in a health round (was 8, which drew HTTP 429 from
 * free endpoints on Morpho Ethereum rounds); a caller passes `concurrency` to change it. */
export const SCAN_QUORUM_CONCURRENCY = 3;
/**
 * Head-read backoff (#876 follow-up, owner decision 2026-12-10): the unpinned head read that opens the quorum gets the
 * HTTP 429 backoff too, under a time budget per provider of min(SCAN_HEAD_BACKOFF_MAX_MS, maxHeadLagS / 3), so 10 s at
 * the default 30 s gate. Past it, that provider gives no answer this round (RPC_RATE_LIMITED, never a disagreement).
 * The freshness gate is measured when each head ARRIVES (nowMs + time spent in this call), and the pin is checked
 * again when the quorum opens: backoff can never hand the scan a pin older than maxHeadLagS (SCAN_PIN_STALE).
 */
export const SCAN_HEAD_BACKOFF_MAX_MS = 10_000;
export async function openScanQuorum(rpc, { chainId, nowMs, maxHeadLagS, withGasPrice = false, chunkSize = 150, concurrency = SCAN_QUORUM_CONCURRENCY, clock = Date.now }) {
  const providers = Array.isArray(rpc?.providers) ? rpc.providers : [];
  if (providers.length < 2) throw new SafetyError("SCAN_QUORUM_UNMET", `${providers.length} distinct scan provider(s); 2 required`);
  reqInt("maxHeadLagS", maxHeadLagS, { min: 1 });
  const t0 = clock();
  const nowSAt = () => BigInt(Math.floor((nowMs + Math.max(0, clock() - t0)) / 1000)); // the PC clock, as nowMs
  const headBudgetMs = Math.min(SCAN_HEAD_BACKOFF_MAX_MS, Math.floor((maxHeadLagS * 1000) / 3));
  const answered = quorumAnswers(await Promise.allSettled(providers.map(async (p) => {
    // #847 r2 (ONE answer rule, the shared classifier decides): the head read's JSON-RPC error at any HTTP status is an
    // ANSWER that never agrees with a head, so it refuses the quorum; only a classified NO_ANSWER provider is absent
    const h = await getHead(p, { rateLimitBudget: { ms: headBudgetMs } }).catch((e) => {
      if ((e instanceof SafetyError && e.code !== "RPC_ALL_ENDPOINTS_FAILED") || classifyProviderOutcome({ ok: false, error: e }).kind !== "ANSWER") throw e;
      throw new SafetyError("SCAN_HEADER_MISMATCH", "a scan provider answered the latest-header read with an error, which never agrees with a head");
    });
    if (h.hash === null) throw new SafetyError("RPC_MALFORMED", "latest block has no hash");
    if (h.baseFeePerGas === null) throw new SafetyError("BASE_FEE_UNATTESTED", `block ${h.number} has no base fee`);
    const lag = nowSAt() - h.timestampS;
    if (lag > BigInt(maxHeadLagS)) throw new SafetyError("STALE_HEAD", `head is ${lag}s behind the PC clock`);
    if (lag < -30n) throw new SafetyError("FUTURE_HEAD", "head timestamp is ahead of the PC clock by more than 30s");
    return { p, h };
  })), "scan head");
  for (const { h: a } of answered) {
    for (const { h: b } of answered) {
      if (a.number === b.number && a.hash !== b.hash) throw new SafetyError("SCAN_BLOCK_NOT_CANONICAL", `scan providers disagree on block ${a.number}`);
      if (a.hash === b.hash && (a.number !== b.number || a.timestampS !== b.timestampS)) throw new SafetyError("SCAN_HEADER_MISMATCH", `scan providers disagree on the header of ${a.hash.slice(0, 18)}`);
      if (a.hash === b.hash && a.baseFeePerGas !== b.baseFeePerGas) throw new SafetyError("BASE_FEE_MISMATCH", `scan providers disagree on the base fee of block ${a.number}`);
    }
  }
  const byNumber = [...answered].sort((x, y) => (x.h.number > y.h.number ? -1 : x.h.number < y.h.number ? 1 : 0));
  const freshHead = byNumber[0].h;
  const head = byNumber[1].h; // the pin: the highest block two providers have
  const heads = byNumber.filter((x) => x.h.number >= head.number); // (a provider below the pin is lagging: not asked)
  if (freshHead.timestampS - head.timestampS > BigInt(maxHeadLagS)) {
    throw new SafetyError("SCAN_PIN_STALE", `pinned block ${head.number} is ${freshHead.timestampS - head.timestampS}s older than the newest scan head ${freshHead.number}`);
  }
  const pinAge = nowSAt() - head.timestampS; // (a head read that backed off: the other provider's head aged meanwhile)
  if (pinAge > BigInt(maxHeadLagS)) throw new SafetyError("SCAN_PIN_STALE", `pinned block ${head.number} is ${pinAge}s behind the PC clock when the scan quorum opens (gate ${maxHeadLagS}s)`);
  const parentNumber = MULTICALL3_ATTESTATION_EXCEPTIONS.get(BigInt(chainId))?.blockNumber === "PARENT_CHAIN";
  const tag = { blockHash: head.hash, requireCanonical: true };
  // chunkHeader (#846 r2, finding 3): calls repeated at the head of EVERY chunk, after Multicall3's own views, so a
  // chunk can attest in the SAME execution the state its rows were read under (e.g. a state override honoured)
  const batchOn = async (p, items, stateOverride = null, chunkHeader = []) => {
    const step = Math.max(1, chunkSize - MC3_HEADER.length - chunkHeader.length);
    const chunks = [];
    for (let i = 0; i < items.length; i += step) chunks.push(items.slice(i, i + step));
    if (!chunks.length) chunks.push([]); // (confirmPin: the pinned header views alone)
    // #846 r2: every chunk outcome is kept (settled, never raced) and ONE rule decides the provider's read
    const outcomes = await mapSettledLimit(chunks, concurrency, async (part) => {
      const chunk = [...chunkHeader, ...part];
      const data = FN_AGGREGATE3.data([[...MC3_HEADER, ...chunk.map((it) => [reqAddress("call.target", it.target), true, it.fn.data(it.args ?? [])])]]);
      const tx = { to: MULTICALL3_ADDRESS, data, gas: "0x1c9c380", gasPrice: toQuantity(head.baseFeePerGas) };
      let raw;
      try {
        raw = await p.call("eth_call", stateOverride ? [tx, tag, stateOverride] : [tx, tag]);
      } catch (e) {
        // #847 r2: the shared classifier decides. A refused pin hash (PIN_REFUSED) is NO ANSWER: rethrown as is, so this
        // provider is simply absent (quorumAnswers); a not-canonical reply the classifier calls an ANSWER contradicts
        if (classifyProviderOutcome({ ok: false, error: e }).kind === "NO_ANSWER") throw e;
        if (NOT_CANONICAL_RE.test(String(e?.message ?? ""))) throw new SafetyError("SCAN_BLOCK_NOT_CANONICAL", `a scan provider does not have block ${head.number} ${head.hash.slice(0, 18)}`);
        throw e;
      }
      if (typeof raw !== "string" || !HEX_DATA_RE.test(raw)) throw new SafetyError("RPC_MALFORMED", "eth_call result is not hex data");
      const [rows] = FN_AGGREGATE3.decode(raw);
      if (rows.length !== chunk.length + MC3_HEADER.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", `${rows.length} results for ${chunk.length + MC3_HEADER.length} calls`);
      const hdr = rows.slice(0, MC3_HEADER.length);
      if (hdr.some(([ok, hex]) => !ok || typeof hex !== "string" || !BLOCK_HASH_RE.test(hex))) throw new SafetyError("SCAN_HEADER_UNATTESTED", "Multicall3 header views missing or reverted");
      const [gotChain, gotNumber, gotTs, gotFee] = hdr.map(([, hex]) => BigInt(hex));
      if (gotChain !== BigInt(chainId)) throw new SafetyError("RPC_WRONG_CHAIN", `batch ran on chain ${gotChain}, expected ${chainId}`);
      if ((!parentNumber && gotNumber !== head.number) || gotTs !== head.timestampS) throw new SafetyError("SCAN_HEADER_MISMATCH", `batch ran at block ${gotNumber} (ts ${gotTs}), pinned ${head.number} (ts ${head.timestampS})`);
      if (gotFee !== head.baseFeePerGas) throw new SafetyError("BASE_FEE_MISMATCH", `batch BASEFEE ${gotFee}, pinned head claims ${head.baseFeePerGas}`);
      return rows.slice(MC3_HEADER.length).map(([ok, returnData]) => ({ ok, returnData: String(returnData).toLowerCase() }));
    });
    const c = classifyChunkedBatch(outcomes);
    if (c.kind !== "ROWS") throw c.reason;
    return c.rows; // per chunk: [chunkHeader rows..., item rows...]
  };
  // #842 r4 / #847 r3: every rejected batch goes through classifyProviderOutcome; an ANSWER (any JSON-RPC error, a
  // malformed reply) refuses the read as mismatchCode, so only a transport / pin-hash no-answer is left out. #847 r3
  // (Codex REQUEST_CHANGES at e4c747b5, finding 1): this is the ONLY mode. Rounds 1-2 made it an opt-in
  // (`strictAnswers`), and every caller that did not opt in (the Aave v3 health scan, the Morpho pre-liquidation
  // watcher, the Euler EVC scanner, the shared indexer's prune) let two agreeing batches outvote an error answer
  // #846 r2: a provider's read is the classifyChunkedBatch verdict over ALL its chunk outcomes (one error answer on any
  // chunk is an answer; results mixed with no-answers leave the provider out of the whole read)
  // stateOverride (W69 OEV P2): the eth_call state-override set (geth 3rd param) applied to every provider's batch
  const decodeRow = (r, it) => {
    if (!r.ok) return { ok: false, error: "CALL_REVERTED", value: null };
    try {
      return { ok: true, value: it.fn.decode(r.returnData) };
    } catch (e) {
      return { ok: false, error: e.code || "DECODE_FAILED", value: null };
    }
  };
  // one pinned read on every answering provider -> { rows (items), chunkHeaders (per chunk, the chunkHeader rows) };
  // every row of every chunk (chunkHeader rows included) must be the same bytes on every provider that answered
  const readMany = async (items, { mismatchCode = "SCAN_STATE_MISMATCH", stateOverride = null, chunkHeader = [] } = {}) => {
    const answers = quorumAnswers(await Promise.allSettled(heads.map(({ p }) => batchOn(p, items, stateOverride, chunkHeader))), "pinned scan read", mismatchCode);
    const [first, ...rest] = answers.map((chunks) => chunks.flat());
    for (const other of rest) {
      const i = other.length !== first.length ? 0 : first.findIndex((r, k) => r.ok !== other[k].ok || r.returnData !== other[k].returnData);
      if (i >= 0) throw new SafetyError(mismatchCode, `scan providers answered call ${i} differently at block ${head.number} ${head.hash.slice(0, 18)}`);
    }
    const rows = [];
    const chunkHeaders = [];
    const chunkOf = []; // item i -> the chunk (index into chunkHeaders) it was read in
    for (const [c, chunk] of answers[0].entries()) {
      chunkHeaders.push(chunk.slice(0, chunkHeader.length).map((r, j) => decodeRow(r, chunkHeader[j])));
      for (const r of chunk.slice(chunkHeader.length)) {
        rows.push(decodeRow(r, items[rows.length]));
        chunkOf.push(c);
      }
    }
    return { rows, chunkHeaders, chunkOf };
  };
  const callMany = async (items, opts = {}) => (items.length ? (await readMany(items, { ...opts, chunkHeader: [] })).rows : []);
  // callManyAttested (#846 r2, finding 3): callMany whose every chunk also runs `chunkHeader` (>= 1 call) first; the
  // caller checks each chunk's own header rows before using that chunk's rows (never inferred from another chunk)
  const callManyAttested = async (items, { chunkHeader, ...opts } = {}) => {
    if (!Array.isArray(chunkHeader) || !chunkHeader.length || chunkHeader.length > 8) throw new SafetyError("INVALID_INPUT", "chunkHeader must hold 1..8 calls");
    return readMany(items, { ...opts, chunkHeader });
  };
  // scanProviders (W69 indexer quorum): the providers at or past the pin, the only ones asked for its ranges' logs.
  // The pin's hash is the second-highest head's own word until a pinned batch confirms it: callMany does on every
  // answering provider; a raw read (eth_getLogs by number) does not, so its caller asks confirmPin(p) of each provider
  // it counts (r2: one header-only pinned batch, the same EIP-1898 requireCanonical + header check; a provider on
  // another branch at the pin refuses SCAN_BLOCK_NOT_CANONICAL or SCAN_HEADER_MISMATCH).
  const confirmPin = (p) => batchOn(p, []).then(() => true);
  return { head, freshHead, gasPriceWei: withGasPrice ? head.baseFeePerGas : null, providers: heads.length, scanProviders: heads.map(({ p }) => p), callMany, callManyAttested, confirmPin };
}

/**
 * Multicall3.aggregate3 over many calls, chunked, all pinned to one block tag. Each call allows failure; the
 * returned array keeps input order. Throws if the reply length does not match the request (fail closed).
 * Chunks are independent reads of the same pinned block, so up to `concurrency` of them are in flight at once (a
 * 2,000-borrower scan is 28 chunks: 28 sequential round trips before, 4 waves now); any failed chunk fails the call.
 */
export async function multicall3(rpc, calls, { blockTag = "latest", address = MULTICALL3_ADDRESS, chunkSize = 150, concurrency = 8 } = {}) {
  const chunks = [];
  for (let i = 0; i < calls.length; i += chunkSize) chunks.push(calls.slice(i, i + chunkSize));
  const parts = await mapLimit(chunks, concurrency, async (chunk) => {
    const data = FN_AGGREGATE3.data([chunk.map((c) => [reqAddress("call.target", c.target), true, c.callData])]);
    const raw = await ethCall(rpc, address, data, blockTag);
    const [rows] = FN_AGGREGATE3.decode(raw);
    if (rows.length !== chunk.length) throw new SafetyError("MULTICALL_LENGTH_MISMATCH", `${rows.length} results for ${chunk.length} calls`);
    return rows.map(([success, returnData]) => ({ success, returnData }));
  });
  return parts.flat();
}
/**
 * #846 r2: ordered async map with at most `limit` calls in flight that SETTLES: after the first rejection no new item
 * starts, every item already started is awaited, and each outcome is returned in input order ({ status: "fulfilled",
 * value } | { status: "rejected", reason } | { status: "skipped" } for an item never started). Never rejects.
 */
export async function mapSettledLimit(items, limit, fn) {
  reqInt("limit", limit, { min: 1, max: 64 });
  const out = items.map(() => ({ status: "skipped" }));
  let next = 0;
  let failed = false;
  const worker = async () => {
    while (!failed && next < items.length) {
      const k = next++;
      try {
        out[k] = { status: "fulfilled", value: await fn(items[k], k) };
      } catch (reason) {
        out[k] = { status: "rejected", reason };
        failed = true;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return out;
}
/** Ordered async map with at most `limit` calls in flight. The first rejection stops new work and rejects the whole map. */
export async function mapLimit(items, limit, fn) {
  reqInt("limit", limit, { min: 1, max: 64 });
  const out = new Array(items.length);
  let next = 0;
  let failed = false;
  const worker = async () => {
    for (let k = next++; k < items.length && !failed; k = next++) {
      try {
        out[k] = await fn(items[k], k);
      } catch (e) {
        failed = true;
        throw e;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return out;
}
/** callMany(rpc, [{target, fn, args}]) -> [{ok, value, error?}] with each output decoded strictly. */
export async function callMany(rpc, items, opts = {}) {
  if (!items.length) return [];
  const raw = await multicall3(rpc, items.map((it) => ({ target: it.target, callData: it.fn.data(it.args ?? []) })), opts);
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
// 5. Persistence, HALT kill switch, rolling revert-gas circuit breaker (fail closed)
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

/** Append one JSON line; when the file would exceed maxBytes, rotate events.jsonl -> .1 -> .2 ... (keep N). */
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
/** HALT present (or unreadable) => halted. Fail closed: only a definite ENOENT means "not halted". */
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
 * Rolling revert-gas breaker. Every (simulated or real) revert records the gas it burned, in USD micro-units.
 * Trips -> writes the HALT file (stays halted until the operator deletes it) when either
 *   - rolling revert gas inside windowS exceeds maxRollingRevertGasUsdMicro, or
 *   - maxConsecutiveReverts reverts happen in a row.
 * A missing state file is a fresh start; an unreadable or corrupt one counts as TRIPPED.
 */
export function createCircuitBreaker({
  stateDir,
  maxRollingRevertGasUsdMicro = 25n * USD_MICRO,
  windowS = 3600,
  maxConsecutiveReverts = 3,
  now = () => Date.now(),
} = {}) {
  if (!stateDir) throw new SafetyError("INVALID_INPUT", "stateDir required");
  reqBig("maxRollingRevertGasUsdMicro", maxRollingRevertGasUsdMicro);
  reqInt("windowS", windowS, { min: 1 });
  reqInt("maxConsecutiveReverts", maxConsecutiveReverts, { min: 1 });
  const file = path.join(stateDir, "breaker_state.json");

  function load() {
    let raw;
    try {
      raw = fs.readFileSync(file, "utf8");
    } catch (e) {
      if (e.code === "ENOENT") return { reverts: [], consecutive: 0 };
      throw new SafetyError("BREAKER_STATE_UNREADABLE", e.code || "read failed");
    }
    let j;
    try {
      j = JSON.parse(raw);
    } catch {
      throw new SafetyError("BREAKER_STATE_CORRUPT", "not JSON");
    }
    if (!j || j.schema !== SCHEMA_VERSION || !Array.isArray(j.reverts) || !Number.isSafeInteger(j.consecutive) || j.consecutive < 0) {
      throw new SafetyError("BREAKER_STATE_CORRUPT", "bad shape");
    }
    const reverts = j.reverts.map((r) => {
      if (!r || !Number.isSafeInteger(r.ts) || r.ts < 0 || typeof r.gasUsdMicro !== "string" || !/^\d{1,40}$/.test(r.gasUsdMicro)) {
        throw new SafetyError("BREAKER_STATE_CORRUPT", "bad revert entry");
      }
      return { ts: r.ts, gasUsdMicro: BigInt(r.gasUsdMicro) };
    });
    return { reverts, consecutive: j.consecutive };
  }
  function save(state) {
    atomicWriteFileSync(file, safeJson({ schema: SCHEMA_VERSION, reverts: state.reverts.map((r) => ({ ts: r.ts, gasUsdMicro: r.gasUsdMicro })), consecutive: state.consecutive }));
  }
  function evaluate(state, ts) {
    const live = state.reverts.filter((r) => ts - r.ts <= windowS * 1000);
    const rolling = live.reduce((s, r) => s + r.gasUsdMicro, 0n);
    const reasons = [];
    if (rolling > maxRollingRevertGasUsdMicro) reasons.push("ROLLING_REVERT_GAS_EXCEEDED");
    if (state.consecutive >= maxConsecutiveReverts) reasons.push("CONSECUTIVE_REVERTS");
    return { tripped: reasons.length > 0, reasons, rollingRevertGasUsdMicro: rolling, consecutiveReverts: state.consecutive, revertsInWindow: live.length, live };
  }
  function failClosed(e) {
    const code = e?.code || "BREAKER_ERROR";
    try {
      writeHalt(stateDir, `circuit breaker fail-closed: ${code}`);
    } catch {
      /* the returned status is still tripped */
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
  function recordRevert({ gasUsdMicro }) {
    try {
      reqBig("gasUsdMicro", gasUsdMicro);
      const ts = now();
      const state = load();
      state.reverts = state.reverts.filter((r) => ts - r.ts <= windowS * 1000);
      state.reverts.push({ ts, gasUsdMicro });
      state.consecutive += 1;
      save(state);
      const { live: _live, ...ev } = evaluate(state, ts);
      if (ev.tripped) writeHalt(stateDir, `circuit breaker tripped: ${ev.reasons.join(",")} rolling_usd_micro=${ev.rollingRevertGasUsdMicro}`);
      return ev;
    } catch (e) {
      return failClosed(e);
    }
  }
  function recordSuccess() {
    try {
      const state = load();
      state.consecutive = 0;
      state.reverts = state.reverts.filter((r) => now() - r.ts <= windowS * 1000);
      save(state);
      const { live: _live, ...ev } = evaluate(state, now());
      return ev;
    } catch (e) {
      return failClosed(e);
    }
  }
  return { status, recordRevert, recordSuccess, file };
}

// ---------------------------------------------------------------------------------------------------------------
// 6. Tiny .env reader (no dotenv) + file helpers for operator-supplied JSON
// ---------------------------------------------------------------------------------------------------------------
/** Parse KEY=VALUE lines. Never overrides variables already in the environment. */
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
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) val = val.slice(1, -1);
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
  if (!st.isFile() || st.size > maxBytes) throw new SafetyError("INPUT_FILE_INVALID", `${name}: not a regular file under ${maxBytes} bytes`);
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
  return typeof a === "string" && a.length === 42 ? `${a.slice(0, 6)}…${a.slice(-4)}` : "0x?";
}
