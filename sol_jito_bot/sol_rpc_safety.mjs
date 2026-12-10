/**
 * APEX Wave 19-A — Standalone Solana Jito Read-Only RPC Safety, URL/Secret Redaction,
 * Disarmed Guard (SOL_JITO_LIVE_ARMED=0), Drift Protocol Blocklist, Exact BigInt Math,
 * HALT Kill-Switch & Atomic Persisted Rolling-Failure Breaker.
 *
 * Pure Lane A standalone module:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + global fetch ONLY).
 *   - STRICTLY DISARMED: SOL_JITO_LIVE_ARMED must be "0" (or unset -> disarmed); any other
 *     value exits non-zero / throws LiveArmViolationError BEFORE any network I/O.
 *   - STRICT READ-ONLY SOLANA JSON-RPC ALLOWLIST: ONLY getSlot, getBlockHeight,
 *     getLatestBlockhash, getAccountInfo, getMultipleAccounts, getRecentPrioritizationFees,
 *     getGenesisHash, simulateTransaction are permitted. sendTransaction / sendBundle (and every
 *     other signing, broadcast or mutating method) throw ReadOnlyRpcError BEFORE any network I/O.
 *   - EXPLICIT PROTOCOL BLOCKLIST: Drift (drift / drift_v2 / program ID, $285M exploit)
 *     is strictly excluded fail-closed across all scanners and planners.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { rpcProviderKey } from "../keepers_evm/evm_rpc.mjs";

export { rpcProviderKey };

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export const REPO_ROOT = path.resolve(__dirname, "..");
export const DEFAULT_STATE_DIR = path.join(REPO_ROOT, "state", "paper", "sol_jito_bot");
export const DEFAULT_HALT_FILE = path.join(DEFAULT_STATE_DIR, "HALT");

export const LIVE_BROADCAST_CAPABLE = false;
export const ENV_LIVE_ARMED_KEY = "SOL_JITO_LIVE_ARMED";

// -----------------------------------------------------------------------------
// Exact Solana & Fixed-Point BigInt Constants
// -----------------------------------------------------------------------------

export const LAMPORTS_PER_SOL = 1_000_000_000n;
export const MICRO_LAMPORTS_PER_LAMPORT = 1_000_000n;
export const USD_MICROS = 1_000_000n;
export const BPS = 10_000n;
export const RATE_SCALE = 1_000_000_000n; // 1e9 (9-decimal SOL / LST rate precision)

export const SOL_BASE_SIGNATURE_FEE_LAMPORTS = 5_000n;
export const SOL_MAX_TX_COMPUTE_UNITS = 1_400_000n;
export const DEFAULT_MAX_SLOT_LAG = 10n;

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
    super(
      `Solana RPC method blocked by strict read-only allowlist: ${String(method ?? "<empty>").slice(0, 64)}`,
    );
    this.name = "ReadOnlyRpcError";
    this.code = "READ_ONLY_RPC_VIOLATION";
    this.method = String(method ?? "");
  }
}

export class BlockedProtocolError extends Error {
  constructor(protocol, context = "venue") {
    super(
      `Protocol explicitly blocked by APEX safety policy (Drift $285M exploit exclusion) in ${context}: ${String(protocol ?? "<empty>").slice(0, 64)}`,
    );
    this.name = "BlockedProtocolError";
    this.code = "BLOCKED_PROTOCOL_DRIFT";
    this.protocol = String(protocol ?? "");
    this.context = String(context ?? "venue");
  }
}

export class SolRpcHeadRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${errText(detail, 180)}` : ""}`);
    this.name = "SolRpcHeadRefusal";
    this.code = code;
  }
}

// -----------------------------------------------------------------------------
// Disarmed Mode Enforcement (SOL_JITO_LIVE_ARMED=0)
// -----------------------------------------------------------------------------

/**
 * Strictly enforces Pure Lane A disarmed posture:
 *   - If `SOL_JITO_LIVE_ARMED` is unset (`undefined`), defaults to disarmed ("0") unless
 *     `requireExplicitZero` is true.
 *   - Any set value strictly `!== "0"` (including `"1"`, `"true"`, `""`, `"0 "`, etc.)
 *     throws `LiveArmViolationError` immediately before any network I/O.
 */
export function enforceDisarmedMode(env = process.env, { requireExplicitZero = false } = {}) {
  if (env == null || typeof env !== "object") {
    throw new LiveArmViolationError(
      `Environment object missing; cannot verify ${ENV_LIVE_ARMED_KEY}=0`,
    );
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
      `${ENV_LIVE_ARMED_KEY} must be "0" in Pure Lane A dry-run mode (fail-closed exit before network I/O)`,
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
// Strict Read-Only Solana JSON-RPC Allowlist
// -----------------------------------------------------------------------------

export const READ_ONLY_SOL_RPC_METHODS = Object.freeze(
  new Set([
    "getSlot",
    "getBlockHeight",
    "getLatestBlockhash",
    "getAccountInfo",
    "getMultipleAccounts",
    "getRecentPrioritizationFees",
    // Wave 27: pure read of the cluster's genesis hash, so a runner can prove it is talking to Solana mainnet
    // (5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d) before it trusts any other answer. Takes no params, signs and
    // sends nothing, and mutates no account or cluster state.
    "getGenesisHash",
    "simulateTransaction",
    // W69: pure read (is this blockhash still valid on this node?) so a head seen at a lower slot on one provider can be
    // confirmed by a provider already ahead of it. Signs, sends and mutates nothing.
    "isBlockhashValid",
  ]),
);

/** Throws ReadOnlyRpcError BEFORE any network I/O if method is not in the 9-method read-only allowlist. */
export function assertReadOnlyRpcMethod(method) {
  if (typeof method !== "string" || !READ_ONLY_SOL_RPC_METHODS.has(method)) {
    throw new ReadOnlyRpcError(method);
  }
  return method;
}

// -----------------------------------------------------------------------------
// Explicit Protocol Blocklist (Drift $285M Exploit — Non-Negotiable Fail-Closed)
// -----------------------------------------------------------------------------

export const DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH";

export const BLOCKED_PROTOCOL_IDS = Object.freeze(
  new Set([
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "drift-protocol",
    "drift_lend",
    "drift_perp",
    "drift_spot",
    DRIFT_PROGRAM_ID.toLowerCase(),
  ]),
);

/**
 * Hard Line 5 also covers Drift's staked SOL (dSOL): a Drift product even though a Sanctum SPL stake pool issues it. The
 * mint lives here, next to the program id, so every consumer of `isBlockedProtocol` (signer, executor, scanners, feeder,
 * verifier, parity gate) refuses it without its own copy of the rule.
 */
export const DRIFT_DSOL_MINT = "Dso1bDeDjCQxTrWHqUUi63oBvV7Mdm6WaobLbQ7gnPQ";

const BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";

/** Strict base58 -> 32-byte key. Used once at load for the two blocked keys; throws on anything that is not 32 bytes. */
function decodeBlockedKey(text) {
  let n = 0n;
  for (const ch of text) {
    const digit = BASE58_ALPHABET.indexOf(ch);
    if (digit < 0) throw new RangeError("blocked key is not base58");
    n = n * 58n + BigInt(digit);
  }
  const hex = n.toString(16);
  const body = Buffer.from(hex.length % 2 ? `0${hex}` : hex, "hex");
  let zeros = 0;
  while (zeros < text.length && text[zeros] === "1") zeros += 1;
  const out = Buffer.concat([Buffer.alloc(zeros), body]);
  if (out.length !== 32) throw new RangeError("blocked key is not 32 bytes");
  return out;
}

const DRIFT_PROGRAM_ID_BYTES = decodeBlockedKey(DRIFT_PROGRAM_ID);
const DRIFT_DSOL_MINT_BYTES = decodeBlockedKey(DRIFT_DSOL_MINT);
const DRIFT_PROGRAM_ID_LOWER = DRIFT_PROGRAM_ID.toLowerCase();
const DRIFT_NAME_RE = /(?:^|[^a-z0-9])drift(?:[^a-z0-9]|v\d|lend|perp|spot|amm|vault|protocol|$)/;
// The symbol as a whole token: "dSOL", " dsol ", "dSOL/SOL", "SOL-dSOL". Never a substring of a longer word or address.
const DSOL_SYMBOL_RE = /(?:^|[^a-z0-9])dsol(?:[^a-z0-9]|$)/;
const MAX_BYTE_ARRAY_SCAN = 65_536;

/**
 * Raw-byte forms of a key or payload: Buffer / typed array / DataView / ArrayBuffer, the JSON form of a Buffer
 * (`{ type: "Buffer", data: [...] }`) and a plain array of byte values. Returns a Buffer view, or null when the value is
 * not bytes.
 */
function asByteView(value) {
  if (ArrayBuffer.isView(value)) return Buffer.from(value.buffer, value.byteOffset, value.byteLength);
  if (value instanceof ArrayBuffer) return Buffer.from(value);
  if (Array.isArray(value)) {
    if (value.length < 32 || value.length > MAX_BYTE_ARRAY_SCAN) return null;
    for (const b of value) if (!Number.isInteger(b) || b < 0 || b > 255) return null;
    return Buffer.from(value);
  }
  if (value && value.type === "Buffer" && Array.isArray(value.data)) return asByteView(value.data);
  return null;
}

/** True when a byte payload contains the Drift program id or the dSOL mint as 32 raw bytes (anywhere in it). */
export function bytesTouchDrift(bytes) {
  const view = Buffer.isBuffer(bytes) ? bytes : asByteView(bytes);
  if (!view || view.length < 32) return false;
  return view.includes(DRIFT_PROGRAM_ID_BYTES) || view.includes(DRIFT_DSOL_MINT_BYTES);
}

/**
 * Drift's staked SOL by identity: the symbol (trimmed, any case), the exact mint string, or the mint as 32 raw bytes.
 * Base58 is case-sensitive, so the mint is never case-folded: a re-cased mint is a different (or invalid) address.
 */
export function isDriftStakedSol(symbolOrMint) {
  if (symbolOrMint == null) return false;
  if (typeof symbolOrMint === "object") {
    const view = asByteView(symbolOrMint);
    if (view) return view.length === 32 && view.equals(DRIFT_DSOL_MINT_BYTES);
  }
  const s = String(symbolOrMint).trim();
  return s === DRIFT_DSOL_MINT || s.toLowerCase() === "dsol";
}

/**
 * Returns true if the candidate venue / protocol / program / mint / symbol identifier is Drift's. Fails closed on:
 *   - any variant containing "drift", or the Drift mainnet program id (any case);
 *   - Drift's staked SOL: the exact, case-sensitive dSOL mint (alone or inside a longer id) and the symbol `dsol` as a
 *     whole token (trimmed, any case);
 *   - either 32-byte key supplied as raw bytes (Buffer, typed array, byte array, JSON Buffer).
 */
export function isBlockedProtocol(value) {
  if (value == null) return false;
  if (typeof value === "object") {
    const view = asByteView(value);
    if (view) {
      if (bytesTouchDrift(view)) return true;
      // An identifier handed over as text bytes is still checked as text. A binary payload is not text: reading an
      // amount or a discriminator as letters would refuse a healthy instruction by coincidence.
      if (view.length > 256 || !view.every((b) => b >= 0x20 && b <= 0x7e)) return false;
      value = view.toString("latin1");
    }
  }
  const raw = String(value).trim();
  if (!raw) return false;
  if (raw.includes(DRIFT_DSOL_MINT)) return true;
  const lower = raw.toLowerCase();
  if (BLOCKED_PROTOCOL_IDS.has(lower)) return true;
  if (lower.includes(DRIFT_PROGRAM_ID_LOWER)) return true;
  // Catch drift_v2, drift-amm, driftLend, etc. without false positives on unrelated IDs.
  if (DRIFT_NAME_RE.test(lower)) return true;
  if (lower.startsWith("drift")) return true;
  if (DSOL_SYMBOL_RE.test(lower)) return true;
  return false;
}

/**
 * True when a lookup-table ENTRY fails its whole table, whether or not a transaction references it: the Drift program id
 * (or any Drift-named id). Such a table was built for Drift routes and no healthy route needs it.
 *
 * The exact dSOL mint is deliberately not one of these. A shared Jupiter / Sanctum table lists the mint of every LST it
 * serves, and a transaction can only load an entry whose index it references. Every consumer therefore refuses the dSOL
 * mint where it is referenced (an instruction account or program id, checked by `isBlockedProtocol` /
 * `findBlockedProtocolPath`), never for merely sitting in a table.
 */
export function isBlockedUnreferencedTableEntry(address) {
  return isBlockedProtocol(address) && address !== DRIFT_DSOL_MINT;
}

const ENCODED_BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;
const ENCODED_HEX_RE = /^(?:0[xX])?(?:[0-9a-fA-F]{2})+$/;
const HEX_PREFIX_RE = /^0[xX]/;
const MAX_SCANNED_STRING = 262_144;
export const BLOCKED_SCAN_BUDGET_EXCEEDED = "<scan budget exceeded>";

/** A string that could carry >= 32 encoded bytes (instruction data, a serialized message): decode it and look inside. */
function encodedBytesTouchDrift(text) {
  if (text.length < 44) return false;
  if (text.length % 4 === 0 && ENCODED_BASE64_RE.test(text) && bytesTouchDrift(Buffer.from(text, "base64"))) return true;
  if (text.length >= 64 && ENCODED_HEX_RE.test(text)) {
    return bytesTouchDrift(Buffer.from(HEX_PREFIX_RE.test(text) ? text.slice(2) : text, "hex"));
  }
  return false;
}

/**
 * Bounded deep walk of a whole candidate / config / instruction list. Returns the path of the first Drift or dSOL hit
 * (`"execution.middleInstructions[1].accounts[9].pubkey"`), or null when clean. Looks at every string leaf, every object
 * key, every byte payload, and inside base64 / hex strings (so a mint hidden in instruction data is seen). A value too
 * deep or too large to scan is refused, not waved through: the walk returns `BLOCKED_SCAN_BUDGET_EXCEEDED`.
 */
export function findBlockedProtocolPath(value, { maxDepth = 10, maxNodes = 65_536 } = {}) {
  let nodes = 0;
  const walk = (v, where, depth) => {
    if (v == null) return null;
    nodes += 1;
    if (nodes > maxNodes || depth > maxDepth) return BLOCKED_SCAN_BUDGET_EXCEEDED;
    const t = typeof v;
    if (t === "string") {
      if (v.length > MAX_SCANNED_STRING) return BLOCKED_SCAN_BUDGET_EXCEEDED;
      return isBlockedProtocol(v) || encodedBytesTouchDrift(v) ? where : null;
    }
    if (t !== "object") return null;
    const view = asByteView(v);
    if (view) return isBlockedProtocol(view) ? where : null;
    if (Array.isArray(v)) {
      for (let i = 0; i < v.length; i += 1) {
        const hit = walk(v[i], `${where}[${i}]`, depth + 1);
        if (hit !== null) return hit;
      }
      return null;
    }
    const entries = v instanceof Map ? v.entries() : v instanceof Set ? [...v].entries() : Object.entries(v);
    for (const [k, child] of entries) {
      const at = where ? `${where}.${String(k).slice(0, 64)}` : String(k).slice(0, 64);
      if (typeof k === "string" && isBlockedProtocol(k)) return `${at}(key)`;
      const hit = walk(child, at, depth + 1);
      if (hit !== null) return hit;
    }
    return null;
  };
  return walk(value, "", 0);
}

/** Throws BlockedProtocolError immediately if any supplied identifier touches Drift. */
export function assertProtocolAllowed(value, context = "venue") {
  if (isBlockedProtocol(value)) {
    throw new BlockedProtocolError(value, context);
  }
  return value;
}

// -----------------------------------------------------------------------------
// URL & Secret-Token Redaction (Never Throws)
// -----------------------------------------------------------------------------

const URL_TOKEN_RE = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const CREDENTIAL_KV_RE =
  /(\b(?:api[-_]?key|apikey|(?:access[-_]?)?token|auth(?:orization)?|x[-_]jito[-_]auth|jito[-_]uuid|secret|password|private[-_]?key|mnemonic|seed[-_]?phrase)\s*[:=]\s*)(?!Bearer\s+\*\*\*)(?:"[^"]*"|'[^']*'|[^\s&#,;]+)/gi;
const HEX64_RE = /\b0x[0-9a-fA-F]{64}\b/g;
const SK_TOKEN_RE = /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b/g;
const KEYPAIR_ARRAY_RE = /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/g;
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
 * Scrubs embedded URLs (Helius ?api-key=..., Triton/QuickNode path tokens, user:pass@host),
 * Bearer tokens, Jito auth headers, key/secret/token KV pairs, 0x64 hex keys, sk- tokens,
 * and 64-byte Solana JSON keypair arrays. Never throws.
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
      .replace(CREDENTIAL_KV_RE, "$1***")
      .replace(HEX64_RE, "0x***")
      .replace(SK_TOKEN_RE, "sk-***")
      .replace(KEYPAIR_ARRAY_RE, "[***KEYPAIR_REDACTED***]");
  } catch {
    return "[unprintable]";
  }
}

/** Redacts BEFORE slicing so truncated URLs/tokens can never leak trailing credentials. */
export function errText(err, max = 220) {
  return redactUrl(err).slice(0, max);
}

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// -----------------------------------------------------------------------------
// Exact Fixed-Point BigInt Arithmetic & Slot Freshness Helpers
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
 * Strictly parse an integer into BigInt (accepts BigInt, safe integer Number, or integer string).
 * Fails closed on booleans, null, undefined, NaN, Infinity, floats, or out-of-range values.
 */
export function toStrictBigInt(value, label = "value", { min = null, max = null } = {}) {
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
    if (!s || !SIGNED_INT_STR_RE.test(s)) {
      throw new RangeError(`${label} is not a valid integer string: ${redactUrl(s).slice(0, 64)}`);
    }
    out = BigInt(s);
  } else {
    throw new TypeError(
      `${label} must be BigInt, safe integer, or integer string (got ${typeof value})`,
    );
  }
  if (min !== null && out < min) {
    throw new RangeError(`${label} (${out}) must be >= ${min}`);
  }
  if (max !== null && out > max) {
    throw new RangeError(`${label} (${out}) must be <= ${max}`);
  }
  return out;
}

export function formatBigIntDecimal(value, decimals = 9, maxFrac = 6) {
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

export function formatLamportsAsSol(lamports, maxFrac = 9) {
  return formatBigIntDecimal(lamports, 9, maxFrac);
}

export function formatUsdMicros(usdMicros, maxFrac = 4) {
  return formatBigIntDecimal(usdMicros, 6, maxFrac);
}

/** Exact conversion: USD-micros -> lamports (rounded DOWN for revenue conservatism). */
export function usdMicrosToLamportsDown(usdMicros, solPriceUsdMicros) {
  const usd = toStrictBigInt(usdMicros, "usdMicros", { min: 0n });
  const px = toStrictBigInt(solPriceUsdMicros, "solPriceUsdMicros", { min: 1n });
  return mulDivDown(usd, LAMPORTS_PER_SOL, px);
}

/** Exact conversion: USD-micros -> lamports (rounded UP for cost conservatism). */
export function usdMicrosToLamportsUp(usdMicros, solPriceUsdMicros) {
  const usd = toStrictBigInt(usdMicros, "usdMicros", { min: 0n });
  const px = toStrictBigInt(solPriceUsdMicros, "solPriceUsdMicros", { min: 1n });
  return mulDivUp(usd, LAMPORTS_PER_SOL, px);
}

/** Exact conversion: lamports -> USD-micros (rounded DOWN for profit reporting). */
export function lamportsToUsdMicrosDown(lamports, solPriceUsdMicros) {
  const lam = toStrictBigInt(lamports, "lamports", { min: 0n });
  const px = toStrictBigInt(solPriceUsdMicros, "solPriceUsdMicros", { min: 1n });
  return mulDivDown(lam, px, LAMPORTS_PER_SOL);
}

/**
 * Exact BigInt slot-age freshness check. Fails closed on missing, negative, future-skewed,
 * or stale (`currentSlot - dataSlot > maxSlotLag`) slots.
 */
export function checkSlotFreshness({
  dataSlot,
  currentSlot,
  maxSlotLag = DEFAULT_MAX_SLOT_LAG,
  label = "dataSlot",
}) {
  let dSlot;
  let cSlot;
  let maxLag;
  try {
    dSlot = toStrictBigInt(dataSlot, label, { min: 1n });
    cSlot = toStrictBigInt(currentSlot, "currentSlot", { min: 1n });
    maxLag = toStrictBigInt(maxSlotLag, "maxSlotLag", { min: 0n });
  } catch (err) {
    return {
      ok: false,
      reason: "INVALID_SLOT_INPUT",
      detail: errText(err, 160),
      slotLag: null,
    };
  }
  if (dSlot > cSlot) {
    return {
      ok: false,
      reason: "FUTURE_SLOT_SKEW",
      detail: `${label} (${dSlot}) exceeds currentSlot (${cSlot})`,
      slotLag: dSlot - cSlot,
    };
  }
  const slotLag = cSlot - dSlot;
  if (slotLag > maxLag) {
    return {
      ok: false,
      reason: "STALE_SLOT",
      detail: `${label} lag ${slotLag} slots exceeds maxSlotLag ${maxLag}`,
      slotLag,
    };
  }
  return {
    ok: true,
    reason: "OK",
    slotLag,
    dataSlot: dSlot,
    currentSlot: cSlot,
    maxSlotLag: maxLag,
  };
}

// -----------------------------------------------------------------------------
// JSON Serialization (BigInt-Safe), Atomic Durable I/O & Log Rotation
// -----------------------------------------------------------------------------

export function serializeJsonSafe(value, indent = 2) {
  return JSON.stringify(
    value,
    (_key, v) => (typeof v === "bigint" ? v.toString() : v),
    indent,
  );
}

export function ensureDir(dirPath) {
  fs.mkdirSync(dirPath, { recursive: true });
}

/**
 * Atomic write via temp-file + fsync + rename in the same directory.
 * Retries transient Windows EPERM/EBUSY rename locks briefly before failing closed.
 */
export function atomicWriteFile(filePath, content) {
  const dir = path.dirname(filePath);
  ensureDir(dir);
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmpPath = `${filePath}.${process.pid}.${nonce}.tmp`;
  let fd = null;
  try {
    fd = fs.openSync(tmpPath, "w", 0o600);
    fs.writeSync(fd, content, 0, "utf8");
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;

    let lastErr = null;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        fs.renameSync(tmpPath, filePath);
        return;
      } catch (err) {
        lastErr = err;
        if (err && (err.code === "EPERM" || err.code === "EBUSY" || err.code === "EACCES")) {
          // Brief synchronous backoff for transient AV/indexer lock on Windows
          const waitUntil = Date.now() + 15 * (attempt + 1);
          while (Date.now() < waitUntil) {
            // bounded tiny spin
          }
          continue;
        }
        throw err;
      }
    }
    throw lastErr;
  } catch (err) {
    if (fd !== null) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore
      }
    }
    try {
      if (fs.existsSync(tmpPath)) fs.unlinkSync(tmpPath);
    } catch {
      // ignore
    }
    throw err;
  }
}

export function atomicWriteJson(filePath, data, indent = 2) {
  const payload = `${redactUrl(serializeJsonSafe(data, indent))}\n`;
  atomicWriteFile(filePath, payload);
}

export function appendRotatedEvent(
  eventsPath,
  eventObj,
  { maxBytes = 2 * 1024 * 1024, maxFiles = 5 } = {},
) {
  const dir = path.dirname(eventsPath);
  ensureDir(dir);
  try {
    if (fs.existsSync(eventsPath)) {
      const stat = fs.statSync(eventsPath);
      if (stat.size >= maxBytes) {
        for (let i = maxFiles - 1; i >= 1; i--) {
          const src = i === 1 ? eventsPath : `${eventsPath}.${i - 1}`;
          const dst = `${eventsPath}.${i}`;
          if (fs.existsSync(src)) {
            fs.renameSync(src, dst);
          }
        }
      }
    }
  } catch {
    // Non-fatal rotation error; still attempt append below
  }
  const line = `${redactUrl(serializeJsonSafe(eventObj, 0))}\n`;
  fs.appendFileSync(eventsPath, line, { encoding: "utf8", mode: 0o600 });
}

// -----------------------------------------------------------------------------
// W69: cross-provider head quorum (slot, blockhash, block height, priority fees)
// -----------------------------------------------------------------------------

/** A blockhash is valid for this many blocks after its own (lastValidBlockHeight = its block height + 150). */
const BLOCKHASH_VALIDITY_BLOCKS = 150n;
/** getBlockHeight is a separate call: its bank may be this many slots off the blockhash context slot, per read. */
const HEAD_HEIGHT_READ_SKEW = 4n; // 2 slots per read, the getSlot skew tolerance, for each of the two providers compared
const cmpBig = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const headRefuse = (code, detail) => {
  throw new SolRpcHeadRefusal(code, detail);
};

/**
 * #850 round 3: THE provider identity (one rule for the armed preflight, the endpoint grouping, the Kamino feed, the
 * account-reply validator and the executor). `x` is an RPC URL or a provider label: trimmed, then keepers_evm's
 * `rpcProviderKey` (lower-cased registrable domain; a bare host or label is read as `https://<it>`), so case, whitespace,
 * a trailing slash, a different path or port and two subdomains of one registrable domain are ONE provider. null for
 * anything that names no host (non-string, blank, unparseable): such an entry is never a witness.
 */
export function providerIdentity(x) {
  if (typeof x !== "string") return null;
  const s = x.trim();
  if (!s) return null;
  return rpcProviderKey(/^[a-z][a-z0-9+.-]*:\/\//i.test(s) ? s : `https://${s}`);
}

/** Distinct providers among `urls` (registrable domain, the same key keepers_evm's armed preflight uses). */
export function distinctSolRpcHosts(urls) {
  const hosts = new Set();
  for (const u of Array.isArray(urls) ? urls : []) {
    const k = providerIdentity(u);
    if (k) hosts.add(k);
  }
  return hosts;
}

/** Endpoint indices grouped by provider in configured order: failover stays inside one provider, never across two. */
export function groupSolRpcProviders(urls) {
  const byKey = new Map();
  (Array.isArray(urls) ? urls : []).forEach((u, idx) => {
    const key = providerIdentity(u) ?? String(u).toLowerCase();
    if (!byKey.has(key)) byKey.set(key, { provider: key, indices: [] });
    byKey.get(key).indices.push(idx);
  });
  return [...byKey.values()];
}

// -----------------------------------------------------------------------------
// #850 round 3: the ONE quorum account read every Kamino plan-feeding read goes through (the feed's and the executor's)
// -----------------------------------------------------------------------------

/** A quorum account read that cannot rest on >= 2 distinct providers at one slot, byte-equal. */
export class SolQuorumReadRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${errText(detail, 240)}` : ""}`);
    this.name = "SolQuorumReadRefusal";
    this.code = code;
  }
}
const quorumRefuse = (code, detail) => {
  throw new SolQuorumReadRefusal(code, detail);
};
/** The floor of every plan-feeding read: answers from at least this many DISTINCT providers (`providerIdentity`). */
export const MIN_QUORUM_PROVIDERS = 2;
/** Discard codes a re-read may cure (a provider still catching up to the pin); every other code refuses at once. */
const REREAD_CURABLE = new Set(["RPC_QUORUM_UNMET", "REPLY_BELOW_MIN_SLOT"]);

/**
 * The providers a quorum read is asked on (`given`: a client's `providers` list, read once). Every entry needs a `call`
 * and a `providerIdentity`; fewer than 2 entries, an unidentifiable one or two with one identity is RPC_QUORUM_UNMET
 * (PROVIDERS_INSUFFICIENT) before any request. Returns `[{ provider: identity, call }]`.
 */
export function quorumProviderList(given, label = "read") {
  const list = Array.isArray(given) ? [...given] : [];
  const ids = list.map((p) => providerIdentity(p?.provider));
  const distinct = new Set(ids.filter(Boolean)).size;
  if (list.some((p) => typeof p?.call !== "function") || ids.some((id) => !id) || distinct !== list.length || distinct < MIN_QUORUM_PROVIDERS) {
    quorumRefuse("RPC_QUORUM_UNMET", `${label}: PROVIDERS_INSUFFICIENT (${distinct} distinct of ${list.length} provider entr${list.length === 1 ? "y" : "ies"}; ${MIN_QUORUM_PROVIDERS} distinct required)`);
  }
  return list.map((p, i) => ({ provider: ids[i], call: p.call }));
}

/** The head bound of a read: `headSlot - maxSlotLag`, at least slot 1; null without a head. */
export function quorumHeadFloor(headSlot, maxSlotLag) {
  if (headSlot === null || headSlot === undefined) return null;
  const floor = BigInt(headSlot) - BigInt(maxSlotLag);
  return floor > 0n ? floor : 1n;
}

const sameAccount = (a, b) => (a === null || b === null ? a === b : a.owner === b.owner && a.data.equals(b.data));

/**
 * THE validator for every account-read reply a plan may rest on (W69 #845 round 3). A reply is USED only if it carries a
 * context slot >= `headFloor` and >= `minContextSlot` (the pin this read sent) and a `providerIdentity`; any other reply is
 * a named no-answer, never compared, never returned: STALE_SLOT, REPLY_BELOW_MIN_SLOT, PROVIDER_UNIDENTIFIED (#850 round 3:
 * an unnamed reply is no witness) or the provider's own error code. The used replies must come from >= `quorum` (never
 * fewer than 2) DISTINCT identities, sit at ONE context slot and be byte-equal.
 *   replies: [{ provider, slot: bigint, accounts: [{ owner, data } | null] } | { provider, err }]
 *   -> { ok: true, slot, accounts, used, providers (the distinct identities of the used replies), discarded }
 *    | { ok: false, code, detail, retrySlot (a higher slot to pin a re-read to, else null), discarded }
 * Pure: no I/O, no clock.
 */
export function validateQuorumAccountReplies(replies, { minContextSlot = null, headFloor = null, quorum = MIN_QUORUM_PROVIDERS } = {}) {
  const need = Math.max(MIN_QUORUM_PROVIDERS, Number(quorum) || 0);
  const min = minContextSlot === null || minContextSlot === undefined ? null : BigInt(minContextSlot);
  const floor = headFloor === null || headFloor === undefined ? null : BigInt(headFloor);
  const used = [];
  const discarded = [];
  for (const [i, r] of (Array.isArray(replies) ? replies : []).entries()) {
    const id = providerIdentity(r?.provider);
    const slot = typeof r?.slot === "bigint" && r.slot > 0n && Array.isArray(r.accounts) ? r.slot : null;
    if (slot === null) discarded.push({ i, code: typeof r?.err?.code === "string" ? r.err.code : "RPC_FAILED", slot: null, detail: errText(r?.err ?? "no context slot", 80) });
    else if (!id) discarded.push({ i, code: "PROVIDER_UNIDENTIFIED", slot, detail: `reply #${i} names no provider` });
    else if (floor !== null && slot < floor) discarded.push({ i, code: "STALE_SLOT", slot, detail: `slot ${slot} is below the head bound ${floor}` });
    else if (min !== null && slot < min) discarded.push({ i, code: "REPLY_BELOW_MIN_SLOT", slot, detail: `slot ${slot} is below the requested minContextSlot ${min}` });
    // #850 round 4: the record is built from computed values only (a caller's extra `id` / `i` / `slot` never overrides them)
    else used.push({ i, id, slot, accounts: r.accounts });
  }
  const no = (code, detail, retrySlot = null) => ({ ok: false, code, detail, retrySlot, discarded });
  const hi = used.reduce((m, v) => (m === null || v.slot > m ? v.slot : m), null);
  const answeredSlots = new Set([...used, ...discarded].filter((v) => v.slot !== null).map((v) => v.slot));
  const distinct = new Set(used.map((v) => v.id)).size;
  if (distinct < need) {
    const stale = discarded.find((d) => d.code === "STALE_SLOT");
    if (stale) return no("STALE_SLOT", stale.detail);
    // a used reply plus a lower no-answer: the providers stand at different slots (re-read pinned to the used one)
    if (hi !== null && answeredSlots.size > 1) return no("PROVIDER_SLOT_MISMATCH", `slots ${[...answeredSlots].sort((a, b) => (a < b ? -1 : 1)).join(" / ")}`, hi);
    const named = discarded.find((d) => d.code !== "RPC_FAILED" && d.code !== "PROVIDER_UNIDENTIFIED");
    return named ? no(named.code, named.detail) : no("RPC_QUORUM_UNMET", `${distinct} distinct of ${discarded.length + used.length} provider(s) gave a usable answer (${need} required)`);
  }
  if (used.some((v) => v.slot !== hi)) return no("PROVIDER_SLOT_MISMATCH", `slots ${[...new Set(used.map((v) => v.slot))].join(" / ")}`, hi);
  for (const v of used) {
    if (v.accounts.length !== used[0].accounts.length || v.accounts.some((a, k) => !sameAccount(a, used[0].accounts[k]))) return no("PROVIDER_DISAGREEMENT", `different bytes at slot ${hi}`);
  }
  return { ok: true, slot: hi, accounts: used[0].accounts, used: used.map((v) => v.i), providers: [...new Set(used.map((v) => v.id))], discarded };
}

const quorumAccountOf = (v) => (v && Array.isArray(v.data) && v.data[1] === "base64" ? { owner: String(v.owner ?? ""), data: Buffer.from(String(v.data[0]), "base64") } : null);
const quorumCtxSlot = (res) => (Number.isSafeInteger(res?.context?.slot) && res.context.slot > 0 ? BigInt(res.context.slot) : quorumRefuse("RPC_MALFORMED", "context.slot"));

/**
 * One getMultipleAccounts answered by EVERY used provider of `providers` (`quorumProviderList`, re-checked at every read) at
 * ONE context slot, byte for byte on every account. Every read is pinned with `minContextSlot` (first max(headFloor,
 * minSlot), then the highest used slot) and judged by `validateQuorumAccountReplies` against THAT read's pin and the head
 * bound. Providers at different slots are asked again at the highest one; at most `attempts` reads, then the last read's
 * named refusal (`SolQuorumReadRefusal`). -> { slot, accounts: [{ owner, data: Buffer } | null], providers, used, discarded }
 */
export async function readQuorumAccountsAtOneSlot(providers, keys, { headFloor = null, minSlot = null, label = "quorum read", attempts = 4, retryMs = 150 } = {}) {
  const floor = headFloor === null || headFloor === undefined ? null : BigInt(headFloor);
  const least = minSlot === null || minSlot === undefined ? null : BigInt(minSlot);
  let pin = floor !== null && (least === null || floor > least) ? floor : least;
  let last = null;
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (attempt > 0 && retryMs > 0) await new Promise((r) => setTimeout(r, retryMs));
    const quorum = quorumProviderList(providers, label);
    const params = [keys, { encoding: "base64", commitment: "confirmed", ...(pin ? { minContextSlot: Number(pin) } : {}) }];
    const settled = await Promise.allSettled(quorum.map(async (p) => {
      const res = await p.call("getMultipleAccounts", params);
      if (!Array.isArray(res?.value) || res.value.length !== keys.length) quorumRefuse("RPC_MALFORMED", "getMultipleAccounts");
      return { slot: quorumCtxSlot(res), accounts: res.value.map(quorumAccountOf) };
    }));
    const replies = settled.map((r, i) => ({ provider: quorum[i].provider, ...(r.status === "fulfilled" ? r.value : { err: r.reason }) }));
    const v = validateQuorumAccountReplies(replies, { minContextSlot: pin, headFloor: floor });
    if (v.ok) return v;
    last = v;
    if (v.retrySlot !== null) {
      if (pin === null || v.retrySlot > pin) pin = v.retrySlot;
      continue;
    }
    // the first read has no higher pin of ours to wait for; a re-read may still be waiting for a provider to catch up
    if (attempt === 0 || !REREAD_CURABLE.has(v.code)) quorumRefuse(v.code, `${label}: ${v.detail}`);
  }
  return quorumRefuse(last.code, `${label}: no usable answer at one slot in ${attempts} reads (${last.detail})`);
}

/**
 * An anchor account, then the anchor and the accounts it names (`dependentsOf(anchorAccount) -> keys`) at ONE slot >= the
 * anchor read (the Kamino plan read: obligation, then obligation + market + Clock + reserves). -> the second read plus `keys`.
 */
export async function readAnchoredQuorumAccounts(providers, anchorKey, dependentsOf, { headFloor = null, label = "plan read", attempts, retryMs } = {}) {
  const anchor = await readQuorumAccountsAtOneSlot(providers, [anchorKey], { headFloor, label: `${label} (anchor)`, attempts, retryMs });
  const keys = [anchorKey, ...dependentsOf(anchor.accounts[0])];
  const got = await readQuorumAccountsAtOneSlot(providers, keys, { headFloor, minSlot: anchor.slot, label, attempts, retryMs });
  return { ...got, keys };
}

function parseLatestBlockhashPayload(res) {
  const val = res?.value ?? res;
  if (!val || typeof val.blockhash !== "string" || !val.blockhash) throw new Error("Malformed getLatestBlockhash response");
  return {
    blockhash: val.blockhash,
    lastValidBlockHeight: toStrictBigInt(val.lastValidBlockHeight, "lastValidBlockHeight", { min: 0n }),
    contextSlot: res?.context?.slot != null ? toStrictBigInt(res.context.slot, "contextSlot", { min: 0n }) : null,
  };
}

/** One provider's fee window: every row parsed exactly, one row per slot, never empty (an empty window is not "fee 0"). */
function parseFeeWindow(rows) {
  if (!Array.isArray(rows) || !rows.length) headRefuse("HEAD_FEE_WINDOW_INCOMPLETE", "empty prioritization fee window");
  const slots = new Set();
  const fees = [];
  let maxSlot = 0n;
  for (const row of rows) {
    const slot = toStrictBigInt(row?.slot, "fee.slot", { min: 0n });
    if (slots.has(slot)) headRefuse("HEAD_FEE_WINDOW_INCOMPLETE", `duplicate fee slot ${slot}`);
    slots.add(slot);
    if (slot > maxSlot) maxSlot = slot;
    fees.push(toStrictBigInt(row?.prioritizationFee, "fee.prioritizationFee", { min: 0n }));
  }
  fees.sort(cmpBig);
  const pick = (num, den) => fees[Math.floor(((fees.length - 1) * num) / den)];
  return { samples: fees.length, maxSlot, p50: pick(1, 2), p75: pick(3, 4) };
}

/**
 * Fee windows of >= 2 providers: each within `maxSlotLag` of the newest window, the same length (+-2 rows), and p50 / p75
 * within 2x + 1,000 micro-lamports / CU of each other. The lower middle value is used (the lower one with 2 providers).
 */
function quorumFees(windows, maxSlotLag) {
  const newest = windows.reduce((m, w) => (w.maxSlot > m ? w.maxSlot : m), 0n);
  const fresh = windows.filter((w) => newest - w.maxSlot <= maxSlotLag);
  if (fresh.length < 2) headRefuse("STALE_HEAD", `fewer than 2 fee windows within ${maxSlotLag} slots of ${newest}`);
  const mid = Math.floor((fresh.length - 1) / 2);
  const sorted = (k) => fresh.map((w) => w[k]).sort(k === "samples" ? (a, b) => a - b : cmpBig);
  const [samples, p50, p75] = [sorted("samples"), sorted("p50"), sorted("p75")];
  if (samples.at(-1) - samples[0] > 2) headRefuse("HEAD_FEE_WINDOW_INCOMPLETE", `fee window ${samples[0]} vs ${samples.at(-1)} rows`);
  for (const [name, v] of [["p50", p50], ["p75", p75]]) {
    if (v.at(-1) > v[0] * 2n + 1_000n) headRefuse("HEAD_FEE_DISAGREEMENT", `${name} ${v[0]}..${v.at(-1)} micro-lamports/CU`);
  }
  return { recentFeeSamples: samples[mid], p50MicroLamportsPerCu: p50[mid], p75MicroLamportsPerCu: p75[mid] };
}

/**
 * Runs `read(provider)` on every provider in parallel. >= 2 answers are returned; otherwise the first provider's own named
 * refusal is thrown (a hostile provider's lie is refused by name), else HEAD_QUORUM_UNMET. Nothing is cached between calls:
 * a provider that was down for one read is asked again on the next.
 */
async function settleProviders(providerCalls, read) {
  const n = Array.isArray(providerCalls) ? providerCalls.length : 0;
  if (n < 2) headRefuse("HEAD_QUORUM_UNMET", `${n} distinct provider(s) configured`);
  const settled = await Promise.allSettled(providerCalls.map(read));
  const ok = settled.filter((s) => s.status === "fulfilled").map((s) => s.value);
  if (ok.length >= 2) return ok;
  const named = settled.find((s) => s.status === "rejected" && !s.reason?.isTransport);
  if (named) throw named.reason;
  return headRefuse("HEAD_QUORUM_UNMET", `${ok.length} of ${n} distinct provider(s) answered`);
}

/** Awaits every read (no unobserved rejection) and throws the first failure. */
async function allOrThrow(promises) {
  const settled = await Promise.allSettled(promises);
  const failed = settled.find((s) => s.status === "rejected");
  if (failed) throw failed.reason;
  return settled.map((s) => s.value);
}

/** Priority-fee percentiles confirmed by >= 2 distinct providers (one parallel round trip). */
export async function fetchQuorumSolFees(providerCalls, { maxSlotLag = DEFAULT_MAX_SLOT_LAG } = {}) {
  const windows = await settleProviders(providerCalls, async (p) => parseFeeWindow(await p.call("getRecentPrioritizationFees", [])));
  return quorumFees(windows, maxSlotLag);
}

/**
 * The chain head confirmed by >= 2 distinct providers. Round trip 1 (all providers in parallel): block height, latest
 * blockhash with its context slot, and optionally getSlot and the fee window. Each answer must carry its context slot, its
 * getSlot within 2 slots of it, and a block height <= its own lastValidBlockHeight (BLOCKHASH_EXPIRED). Providers more than
 * `maxSlotLag` slots behind the newest are dropped (STALE_HEAD below 2). The head is the LOWEST remaining context slot:
 * providers at that slot must report the same blockhash, and each provider ahead of it must confirm that blockhash with
 * `isBlockhashValid` pinned at that slot (round trip 2, only when the providers are not on the same slot). Honest providers
 * one slot apart are therefore confirmed at the lower slot, not refused.
 */
export async function fetchQuorumSolHead(
  providerCalls,
  { commitment = "confirmed", withSlot = false, withFees = false, maxSlotLag = DEFAULT_MAX_SLOT_LAG } = {},
) {
  const views = await settleProviders(providerCalls, async (p) => {
    const [heightRaw, latestRaw, slotRaw, feesRaw] = await allOrThrow([
      p.call("getBlockHeight", [{ commitment }]),
      p.call("getLatestBlockhash", [{ commitment }]),
      withSlot ? p.call("getSlot", [{ commitment }]) : null,
      withFees ? p.call("getRecentPrioritizationFees", []) : null,
    ]);
    const latest = parseLatestBlockhashPayload(latestRaw);
    if (latest.contextSlot === null || latest.contextSlot < 1n) headRefuse("HEAD_CONTEXT_SLOT_MISSING", "getLatestBlockhash without context.slot");
    // getBlockHeight is a separate call that may be answered from an older bank: it is floored at the height this
    // provider's own blockhash response implies, so a lagging height read is harmless and only an inflated one can differ.
    const implied = latest.lastValidBlockHeight > BLOCKHASH_VALIDITY_BLOCKS ? latest.lastValidBlockHeight - BLOCKHASH_VALIDITY_BLOCKS : 0n;
    const readHeight = toStrictBigInt(heightRaw, "blockHeight", { min: 0n });
    const height = readHeight > implied ? readHeight : implied;
    if (withSlot) {
      const slot = toStrictBigInt(slotRaw, "slot", { min: 1n });
      const skew = slot > latest.contextSlot ? slot - latest.contextSlot : latest.contextSlot - slot;
      if (skew > 2n) headRefuse("HEAD_SLOT_SKEW", `getSlot ${slot} vs blockhash context slot ${latest.contextSlot}`);
    }
    if (height > latest.lastValidBlockHeight) headRefuse("BLOCKHASH_EXPIRED", `block height ${height} > lastValidBlockHeight ${latest.lastValidBlockHeight}`);
    return { p, latest, height, fees: withFees ? parseFeeWindow(feesRaw) : null };
  });
  const top = views.reduce((m, v) => (v.latest.contextSlot > m ? v.latest.contextSlot : m), 0n);
  const fresh = views.filter((v) => top - v.latest.contextSlot <= maxSlotLag);
  if (fresh.length < 2) headRefuse("STALE_HEAD", `fewer than 2 providers within ${maxSlotLag} slots of ${top}`);
  const base = fresh.reduce((m, v) => (v.latest.contextSlot < m.latest.contextSlot ? v : m));
  const { blockhash, lastValidBlockHeight, contextSlot } = base.latest;
  for (const v of fresh) {
    if (v.latest.contextSlot === contextSlot && (v.latest.blockhash !== blockhash || v.latest.lastValidBlockHeight !== lastValidBlockHeight)) {
      headRefuse("HEAD_PROVIDER_DISAGREEMENT", `blockhash conflict at slot ${contextSlot}`);
    }
  }
  // isBlockhashValid confirms the blockhash, not the head metadata. Both are corroborated by chain arithmetic instead: block
  // height grows by at most one per slot and never shrinks, so a provider d slots ahead of the confirmed slot reports a
  // lastValidBlockHeight in [base, base + d], and two providers' block heights differ by at most their slot spread plus
  // the read skew of the separate getBlockHeight call. Anything outside those bands is HEAD_PROVIDER_DISAGREEMENT.
  let corroboratedExpiry = lastValidBlockHeight;
  let [minHeight, maxHeight, maxSlot] = [base.height, base.height, contextSlot];
  for (const v of fresh) {
    const [d, lv] = [v.latest.contextSlot - contextSlot, v.latest.lastValidBlockHeight];
    if (lv < lastValidBlockHeight || lv > lastValidBlockHeight + d) headRefuse("HEAD_PROVIDER_DISAGREEMENT", `lastValidBlockHeight ${lv} at slot ${contextSlot}+${d} vs ${lastValidBlockHeight}`);
    if (lv > corroboratedExpiry) corroboratedExpiry = lv;
    if (v.height < minHeight) minHeight = v.height;
    if (v.height > maxHeight) maxHeight = v.height;
    if (v.latest.contextSlot > maxSlot) maxSlot = v.latest.contextSlot;
  }
  if (maxHeight - minHeight > maxSlot - contextSlot + HEAD_HEIGHT_READ_SKEW) headRefuse("HEAD_PROVIDER_DISAGREEMENT", `block heights ${minHeight}..${maxHeight} across slots ${contextSlot}..${maxSlot}`);
  // Two providers at the confirmed slot agree on its exact expiry. With one, its value is bounded by the band and the HIGHEST
  // value in it is used: with at most one faulty provider that is never below the true expiry, so the journal never marks a
  // still-landable transaction EXPIRED early (a retry would then double-execute). It is at most d blocks late, which only
  // lets a bundle be signed that cannot land (no fee, no revert burn). The block height is the highest seen (fewest blocks
  // left); one provider can raise it only inside the band, which only refuses sooner.
  if (fresh.filter((v) => v.latest.contextSlot === contextSlot).length >= 2) corroboratedExpiry = lastValidBlockHeight;
  const ahead = fresh.filter((v) => v.latest.contextSlot > contextSlot);
  const verdicts = await Promise.allSettled(
    ahead.map((v) => v.p.call("isBlockhashValid", [blockhash, { commitment, minContextSlot: Number(contextSlot) }])),
  );
  for (const r of verdicts) {
    // a missing / malformed answer is never agreement
    if (r.status !== "fulfilled" || typeof r.value?.value !== "boolean") headRefuse("HEAD_QUORUM_UNMET", "a provider ahead of the common slot did not answer isBlockhashValid");
    // ... and an answer without its own context slot at or past the confirmed slot is no confirmation either
    let answeredAt = null;
    try {
      answeredAt = toStrictBigInt(r.value.context?.slot, "isBlockhashValid context.slot", { min: 1n });
    } catch {
      answeredAt = null;
    }
    if (answeredAt === null || answeredAt < contextSlot) headRefuse("HEAD_QUORUM_UNMET", `isBlockhashValid answered without a context slot >= ${contextSlot}`);
    if (r.value.value !== true) headRefuse("HEAD_PROVIDER_DISAGREEMENT", `blockhash of slot ${contextSlot} is not valid on a provider ahead of it`);
  }
  if (maxHeight > lastValidBlockHeight) headRefuse("BLOCKHASH_EXPIRED", `block height ${maxHeight} > lastValidBlockHeight ${lastValidBlockHeight}`);
  return {
    slot: contextSlot,
    contextSlot,
    blockHeight: maxHeight,
    blockhash,
    lastValidBlockHeight: corroboratedExpiry,
    ...(withFees ? quorumFees(fresh.map((v) => v.fees), maxSlotLag) : {}),
  };
}

// -----------------------------------------------------------------------------
// Read-Only Solana JSON-RPC Failover Client
// -----------------------------------------------------------------------------

function parseHttpEndpoints(urls) {
  const list = Array.isArray(urls)
    ? urls
    : typeof urls === "string"
      ? urls.split(/[,\s]+/)
      : [];
  const cleaned = [];
  for (const raw of list) {
    const s = String(raw || "").trim();
    if (!s) continue;
    let parsed;
    try {
      parsed = new URL(s);
    } catch {
      throw new RangeError(`Invalid Solana RPC URL: ${redactUrl(s)}`);
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new RangeError(`Unsupported Solana RPC URL scheme: ${redactUrl(s)}`);
    }
    cleaned.push(s);
  }
  return cleaned;
}

/**
 * Creates a strictly read-only Solana JSON-RPC failover client.
 *   - Enforces `enforceDisarmedMode(env)` and `assertReadOnlyRpcMethod(method)` BEFORE any fetch().
 *   - `sendTransaction` and `sendBundle` throw ReadOnlyRpcError before touching the network.
 *   - Scrubs all URLs and tokens from every thrown error or status object.
 */
export function createSolanaReadOnlyRpcClient({
  rpcUrls,
  timeoutMs = 8000,
  fetchImpl = globalThis.fetch,
  nowFn = Date.now,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  const endpoints = parseHttpEndpoints(rpcUrls);
  if (!endpoints.length) {
    throw new RangeError("At least one http(s) Solana RPC URL is required");
  }
  if (typeof fetchImpl !== "function") {
    throw new TypeError("fetch implementation is required for Solana JSON-RPC client");
  }
  let reqId = 0;
  let activeIndex = 0;
  const cooldownUntil = endpoints.map(() => 0);
  const redactedUrls = endpoints.map((u) => redactUrl(u));

  const providerGroups = groupSolRpcProviders(endpoints);

  async function callIndices(indices, method, params = [], rotateActive = false) {
    enforceDisarmedMode(env);
    assertReadOnlyRpcMethod(method);
    const errors = [];

    for (let offset = 0; offset < indices.length; offset++) {
      const idx = rotateActive ? indices[(activeIndex + offset) % indices.length] : indices[offset];
      const endpoint = endpoints[idx];
      const safeUrl = redactedUrls[idx];
      if (nowFn() < cooldownUntil[idx]) {
        errors.push(safeUrl + ": HTTP 429 cooldown active");
        continue;
      }
      const id = ++reqId;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const res = await fetchImpl(endpoint, {
          method: "POST",
          headers: {
            "content-type": "application/json",
            accept: "application/json",
          },
          body: JSON.stringify({
            jsonrpc: "2.0",
            id,
            method,
            params,
          }),
          signal: controller.signal,
        });
        if (res.status === 429) {
          const now = nowFn();
          const retry = res.headers?.get?.("retry-after")?.trim();
          const delay = retry && /^\d+$/.test(retry) ? Number(retry) * 1000 : Date.parse(retry ?? "") - now;
          const until = now + (Number.isFinite(delay) && delay >= 0 ? delay : 1_000);
          cooldownUntil[idx] = Math.max(cooldownUntil[idx], until);
        }
        if (!res.ok) {
          throw new Error(`HTTP ${res.status} from ${safeUrl}`);
        }
        const json = await res.json();
        if (!json || typeof json !== "object") {
          throw new Error(`Malformed JSON-RPC response from ${safeUrl}`);
        }
        if (json.error) {
          const code = json.error.code ?? "UNKNOWN";
          const msg = redactUrl(json.error.message ?? "RPC error");
          throw new Error(`RPC error ${code} from ${safeUrl}: ${msg}`);
        }
        if (rotateActive) activeIndex = idx;
        return json.result;
      } catch (err) {
        errors.push(`${safeUrl}: ${errText(err, 140)}`);
      } finally {
        clearTimeout(timer);
      }
    }

    throw Object.assign(
      new Error(`All ${indices.length} Solana read-only RPC endpoint(s) failed for ${method}: ${errors.join(" | ")}`),
      { isTransport: true },
    );
  }

  const allIndices = endpoints.map((_, i) => i);
  const call = (method, params = []) => callIndices(allIndices, method, params, true);
  const providerCalls = providerGroups.map((g) => ({
    provider: g.provider,
    call: (method, params = []) => callIndices(g.indices, method, params, false),
  }));

  return {
    redactedUrls,
    providers: providerCalls,
    call,
    async getSlot(commitment = "confirmed") {
      const raw = await call("getSlot", [{ commitment }]);
      return toStrictBigInt(raw, "slot", { min: 0n });
    },
    async getBlockHeight(commitment = "confirmed") {
      const raw = await call("getBlockHeight", [{ commitment }]);
      return toStrictBigInt(raw, "blockHeight", { min: 0n });
    },
    async getLatestBlockhash(commitment = "confirmed") {
      const res = await call("getLatestBlockhash", [{ commitment }]);
      return parseLatestBlockhashPayload(res);
    },
    async getAccountInfo(pubkey, opts = { encoding: "base64", commitment: "confirmed" }) {
      return call("getAccountInfo", [String(pubkey), opts]);
    },
    async getMultipleAccounts(pubkeys, opts = { encoding: "base64", commitment: "confirmed" }) {
      if (!Array.isArray(pubkeys)) throw new TypeError("pubkeys must be an array");
      return call("getMultipleAccounts", [pubkeys.map(String), opts]);
    },
    async getRecentPrioritizationFees(accountKeys = []) {
      const params = Array.isArray(accountKeys) && accountKeys.length ? [accountKeys.map(String)] : [];
      const rows = await call("getRecentPrioritizationFees", params);
      if (!Array.isArray(rows)) return [];
      return rows.map((row) => ({
        slot: toStrictBigInt(row.slot, "fee.slot", { min: 0n }),
        prioritizationFee: toStrictBigInt(row.prioritizationFee, "fee.prioritizationFee", {
          min: 0n,
        }),
      }));
    },
    async simulateTransaction(encodedTx, opts = { encoding: "base64", commitment: "processed" }) {
      return call("simulateTransaction", [String(encodedTx), opts]);
    },
    /** W69: blockhash + block height confirmed by >= 2 distinct providers (the speed-stack cache's refresh). */
    async fetchQuorumBlockhash(commitment = "confirmed") {
      return fetchQuorumSolHead(providerCalls, { commitment });
    },
    /** W69: priority-fee percentiles confirmed by >= 2 distinct providers. */
    async fetchQuorumPrioritizationFees() {
      return fetchQuorumSolFees(providerCalls);
    },
    /** W69: the scan head (slot, blockhash, block height, fees) confirmed by >= 2 distinct providers, or a named refusal. */
    async fetchChainHead(commitment = "confirmed") {
      const { contextSlot: _contextSlot, ...head } = await fetchQuorumSolHead(providerCalls, { commitment, withSlot: true, withFees: true });
      return head;
    },
    // Defense-in-depth fail-closed traps
    async sendTransaction() {
      throw new ReadOnlyRpcError("sendTransaction");
    },
    async sendBundle() {
      throw new ReadOnlyRpcError("sendBundle");
    },
  };
}

// -----------------------------------------------------------------------------
// HALT Kill-Switch & Atomic Persisted Rolling-Failure Breaker
// -----------------------------------------------------------------------------

function defaultBreakerState() {
  return {
    schema: "apex.sol_jito.breaker.v1",
    consecutiveFailures: 0,
    events: [], // [{ tsMs, kind, detail, revertBurnLamports }]
    totalRevertBurnLamports: "0",
    updatedUtc: new Date(0).toISOString(),
  };
}

/**
 * Atomic persisted rolling-failure breaker + HALT file kill-switch.
 *   - Fails closed if `haltPath` (`state/paper/sol_jito_bot/HALT`) exists.
 *   - Fails closed if persisted state JSON is corrupt/unreadable.
 *   - Fails closed if consecutive failures >= `maxConsecutiveFailures`,
 *     rolling window failures >= `maxRollingFailures`, or ANY non-zero revert tip burn is observed
 *     (breaching the Jito atomic zero-revert-burn invariant!).
 */
export function createSolanaSafetyBreaker({
  statePath = path.join(DEFAULT_STATE_DIR, "breaker_state.json"),
  haltPath = DEFAULT_HALT_FILE,
  windowS = 3600,
  maxRollingFailures = 10,
  maxConsecutiveFailures = 4,
  nowFn = () => Date.now(),
} = {}) {
  const windowMs = Math.max(1, Math.trunc(windowS)) * 1000;

  function loadState() {
    if (!fs.existsSync(statePath)) {
      return { ok: true, state: defaultBreakerState() };
    }
    try {
      const raw = fs.readFileSync(statePath, "utf8");
      const parsed = JSON.parse(raw);
      if (
        !parsed ||
        typeof parsed !== "object" ||
        !Array.isArray(parsed.events) ||
        !Number.isInteger(parsed.consecutiveFailures) ||
        parsed.consecutiveFailures < 0
      ) {
        return { ok: false, reason: "BREAKER_STATE_CORRUPT", state: null };
      }
      const totalRevertBurn = toStrictBigInt(parsed.totalRevertBurnLamports ?? "0", "burn", {
        min: 0n,
      });
      return {
        ok: true,
        state: {
          schema: "apex.sol_jito.breaker.v1",
          consecutiveFailures: parsed.consecutiveFailures,
          events: parsed.events.filter(
            (e) => e && typeof e === "object" && Number.isFinite(e.tsMs),
          ),
          totalRevertBurnLamports: totalRevertBurn.toString(),
          updatedUtc: typeof parsed.updatedUtc === "string" ? parsed.updatedUtc : new Date().toISOString(),
        },
      };
    } catch (err) {
      return {
        ok: false,
        reason: "BREAKER_STATE_CORRUPT",
        detail: errText(err, 160),
        state: null,
      };
    }
  }

  function pruneAndPersist(state, nowMs) {
    const cutoff = nowMs - windowMs;
    const kept = state.events.filter((e) => e.tsMs >= cutoff);
    const next = {
      schema: "apex.sol_jito.breaker.v1",
      consecutiveFailures: state.consecutiveFailures,
      events: kept,
      totalRevertBurnLamports: state.totalRevertBurnLamports,
      updatedUtc: new Date(nowMs).toISOString(),
    };
    atomicWriteJson(statePath, next, 2);
    return next;
  }

  /** `preloaded` is a `loadState()` result read in this same synchronous call (saves a second read + parse). */
  function check(preloaded = null) {
    const nowMs = nowFn();
    if (fs.existsSync(haltPath)) {
      return {
        ok: false,
        halted: true,
        reason: "HALT_FILE_PRESENT",
        haltPath,
        consecutiveFailures: 0,
        rollingFailures: 0,
        totalRevertBurnLamports: "0",
      };
    }
    const loaded = preloaded ?? loadState();
    if (!loaded.ok) {
      return {
        ok: false,
        halted: true,
        reason: loaded.reason,
        detail: loaded.detail || "Breaker state file failed integrity check",
        haltPath,
        consecutiveFailures: 0,
        rollingFailures: 0,
        totalRevertBurnLamports: "0",
      };
    }
    const state = loaded.state;
    const cutoff = nowMs - windowMs;
    const recent = state.events.filter((e) => e.tsMs >= cutoff);
    const burnLamports = toStrictBigInt(state.totalRevertBurnLamports, "totalRevertBurnLamports", {
      min: 0n,
    });
    if (burnLamports > 0n) {
      return {
        ok: false,
        halted: true,
        reason: "NON_ZERO_REVERT_BURN_INVARIANT_BREACH",
        haltPath,
        consecutiveFailures: state.consecutiveFailures,
        rollingFailures: recent.length,
        totalRevertBurnLamports: burnLamports.toString(),
      };
    }
    if (state.consecutiveFailures >= maxConsecutiveFailures) {
      return {
        ok: false,
        halted: true,
        reason: "MAX_CONSECUTIVE_FAILURES_TRIPPED",
        haltPath,
        consecutiveFailures: state.consecutiveFailures,
        rollingFailures: recent.length,
        totalRevertBurnLamports: burnLamports.toString(),
      };
    }
    if (recent.length >= maxRollingFailures) {
      return {
        ok: false,
        halted: true,
        reason: "MAX_ROLLING_FAILURES_TRIPPED",
        haltPath,
        consecutiveFailures: state.consecutiveFailures,
        rollingFailures: recent.length,
        totalRevertBurnLamports: burnLamports.toString(),
      };
    }
    return {
      ok: true,
      halted: false,
      reason: "OK",
      haltPath,
      consecutiveFailures: state.consecutiveFailures,
      rollingFailures: recent.length,
      maxRollingFailures,
      maxConsecutiveFailures,
      windowS,
      totalRevertBurnLamports: burnLamports.toString(),
    };
  }

  function recordFailure({ kind = "RPC_ERROR", detail = "", revertBurnLamports = 0n } = {}) {
    const nowMs = nowFn();
    const burn = toStrictBigInt(revertBurnLamports, "revertBurnLamports", { min: 0n });
    const loaded = loadState();
    const state = loaded.ok ? loaded.state : defaultBreakerState();
    const prevBurn = toStrictBigInt(state.totalRevertBurnLamports, "prevBurn", { min: 0n });
    state.consecutiveFailures += 1;
    state.totalRevertBurnLamports = (prevBurn + burn).toString();
    state.events.push({
      tsMs: nowMs,
      kind: String(kind).slice(0, 64),
      detail: redactUrl(detail).slice(0, 160),
      revertBurnLamports: burn.toString(),
    });
    pruneAndPersist(state, nowMs);
    return check();
  }

  function recordSuccess() {
    const nowMs = nowFn();
    const loaded = loadState();
    if (!loaded.ok) return check();
    const state = loaded.state;
    // Hot path (every healthy scan runs this before a candidate is priced): when the persisted state already says "no
    // consecutive failure" and holds no event to prune, the fsync + rename would only move `updatedUtc`. Skip it; a failure,
    // a reset or a prune still persists atomically, and the first success still creates the file.
    const cutoff = nowMs - windowMs;
    if (state.consecutiveFailures === 0 && state.events.every((e) => e.tsMs >= cutoff) && fs.existsSync(statePath)) return check(loaded);
    state.consecutiveFailures = 0;
    pruneAndPersist(state, nowMs);
    return check();
  }

  return {
    statePath,
    haltPath,
    check: () => check(), // callers always get a fresh read; `preloaded` stays internal
    recordFailure,
    recordSuccess,
  };
}

// -----------------------------------------------------------------------------
// Coalesced Single-Flight Polling Loop & Dry-Run Guard
// -----------------------------------------------------------------------------

export function createCoalescedLoop(fn, { onError = null } = {}) {
  let running = false;
  let queued = false;
  let active = null;

  function trigger() {
    if (running) {
      queued = true;
      return Promise.resolve();
    }
    running = true;
    const run = drain().finally(() => {
      if (active === run) active = null;
    });
    active = run;
    return run;
  }

  /** W68 round 6: resolves once no cycle is running (immediately when idle). Never rejects. */
  async function idle() {
    while (active) await active.catch(() => {});
  }

  async function drain() {
    try {
      do {
        queued = false;
        try {
          await fn();
        } catch (err) {
          if (typeof onError === "function") {
            onError(err);
          }
        }
      } while (queued);
    } finally {
      running = false;
    }
  }

  return {
    trigger,
    idle,
    isRunning: () => running,
  };
}

/**
 * Pure Lane A dry-run guard: verifies disarmed posture, breaker status, Drift blocklist,
 * and ensures zero bundles/transactions are ever broadcast.
 */
export function evaluateDryRunGuard({ opportunity, env = process.env, breaker = null } = {}) {
  enforceDisarmedMode(env);
  if (breaker) {
    const status = breaker.check();
    if (!status.ok) {
      return {
        allowedToBroadcast: false,
        dryRunPlanned: false,
        reason: status.reason,
        broadcastsAttempted: 0,
      };
    }
  }
  const venueFields = [
    opportunity?.protocol,
    opportunity?.dexVenue,
    opportunity?.flashProvider,
    opportunity?.swapVenue,
  ];
  for (const v of venueFields) {
    if (isBlockedProtocol(v)) {
      return {
        allowedToBroadcast: false,
        dryRunPlanned: false,
        reason: "BLOCKED_PROTOCOL_DRIFT",
        broadcastsAttempted: 0,
      };
    }
  }
  return {
    allowedToBroadcast: false,
    dryRunPlanned: Boolean(opportunity?.executable),
    reason: opportunity?.executable ? "DRY_RUN_BUNDLE_PLANNED_NOT_SENT" : opportunity?.reason || "NOT_EXECUTABLE",
    broadcastsAttempted: 0,
    revertTipBurnLamports: 0n,
  };
}
