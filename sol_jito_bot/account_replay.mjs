/**
 * APEX Wave 27 — PR 2 (Pure Lane A):
 * Read-Only Solana Account-Delta Replay Recorder, Canonical Dependency Digest,
 * and Clean-Room Exact BigInt Multi-Tick / Multi-Bin Parity Verifier.
 *
 * Security & Lane A Invariants:
 *   - ZERO external npm dependencies (Node 22 ESM built-ins ONLY).
 *   - STRICTLY DISARMED: `LIVE_BROADCAST_CAPABLE === false`; `SOL_JITO_LIVE_ARMED=0` enforced.
 *   - FAIL-CLOSED DRIFT EXCLUSION: Drift (`drift` / `drift_v2` / `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`)
 *     is strictly blocked across pool catalogs, accounts, updates, and quotes.
 *   - STRICT PATH GUARD: replay artifacts write ONLY under `state/paper/sol_jito_bot/replays/`;
 *     `state/mainnet/*`, `state/testnet/*`, path traversal (`..`), and symlink escapes fail closed.
 *   - ZERO SECRETS / RPC URLS PERSISTED: forbidden credential/URL keys and unredacted URLs are
 *     rejected fail-closed before any replay artifact is written or accepted.
 *   - CLOCK-PINNED DETERMINISM: dynamic fees and Token-2022 epochs read strictly from the
 *     recorded `SysvarClock` account snapshot (NEVER host `Date.now()`).
 *   - CLEAN-ROOM IMPLEMENTATION: all binary codecs and exact BigInt Q64.64 CLMM/DLMM/Token-2022
 *     math are implemented from scratch from public Solana protocol specifications.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  BlockedProtocolError,
  DEFAULT_STATE_DIR,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE,
  assertProtocolAllowed,
  atomicWriteJson,
  enforceDisarmedMode,
  isBlockedProtocol,
  mulDivDown,
  mulDivUp,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

export { LIVE_BROADCAST_CAPABLE, BlockedProtocolError, DRIFT_PROGRAM_ID };

export const REPLAY_SCHEMA = "apex.sol_jito.account_replay.v1";
export const REPLAY_SCHEMA_VERSION = 1;
export const GOLDEN_FIXTURE_SCHEMA = "apex.sol_jito.golden_solana_pools.v1";
export const DEFAULT_REPLAY_DIR = path.join(DEFAULT_STATE_DIR, "replays");
export const DEFAULT_GOLDEN_FIXTURE_PATH = path.join(
  __dirname,
  "test",
  "fixtures",
  "golden_solana_pools.v1.json",
);

// -----------------------------------------------------------------------------
// Solana Well-Known Program IDs, Sysvars & Constants
// -----------------------------------------------------------------------------

export const SYSVAR_CLOCK_ADDRESS = "SysvarC1ock11111111111111111111111111111111";
export const SYSVAR_OWNER_ID = "Sysvar1111111111111111111111111111111111111";
export const SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";

export const ORCA_WHIRLPOOL_PROGRAM_ID = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
export const RAYDIUM_CLMM_PROGRAM_ID = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK";
export const METEORA_DLMM_PROGRAM_ID = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo";

export const VENUE_PROGRAM_IDS = Object.freeze({
  orca_whirlpool: ORCA_WHIRLPOOL_PROGRAM_ID,
  raydium_clmm: RAYDIUM_CLMM_PROGRAM_ID,
  meteora_dlmm: METEORA_DLMM_PROGRAM_ID,
});

export const Q64 = 1n << 64n;
export const Q128 = 1n << 128n;
export const CLMM_FEE_RATE_DENOMINATOR = 1_000_000n;
export const CLMM_MAX_FEE_RATE = 100_000n; // 10%
export const MIN_TICK_INDEX = -443636;
export const MAX_TICK_INDEX = 443636;
export const MIN_SQRT_PRICE_X64 = 4_295_048_016n;
export const MAX_SQRT_PRICE_X64 = 79_226_673_515_401_279_992_447_579_055n;

export const ORCA_TICK_ARRAY_SIZE = 88;
export const RAYDIUM_TICK_ARRAY_SIZE = 60;
export const RAYDIUM_DEFAULT_BITMAP_HALF = 512;
export const RAYDIUM_EXTENSION_BITMAP_WORDS = 8;
export const RAYDIUM_EXTENSION_BITMAP_GROUPS = 14;
export const METEORA_MAX_BIN_PER_ARRAY = 70;
export const METEORA_FEE_PRECISION = 1_000_000_000n;
export const METEORA_MAX_FEE_RATE = 100_000_000n;
export const METEORA_VARIABLE_FEE_SCALE = 100_000_000_000n;
export const BASIS_POINT_MAX = 10_000n;

export const TOKEN_2022_EXTENSIONS = Object.freeze({
  UNINITIALIZED: 0,
  TRANSFER_FEE_CONFIG: 1,
  TRANSFER_FEE_AMOUNT: 2,
  MINT_CLOSE_AUTHORITY: 3,
  TRANSFER_HOOK: 14,
  METADATA_POINTER: 18,
  TOKEN_METADATA: 19,
});

export const SUPPORTED_TOKEN_2022_EXTENSIONS = Object.freeze(
  new Set([
    TOKEN_2022_EXTENSIONS.TRANSFER_FEE_CONFIG,
    TOKEN_2022_EXTENSIONS.MINT_CLOSE_AUTHORITY,
    TOKEN_2022_EXTENSIONS.METADATA_POINTER,
    TOKEN_2022_EXTENSIONS.TOKEN_METADATA,
  ]),
);

// -----------------------------------------------------------------------------
// Anchor Account Discriminators (sha256("account:<Name>")[0..8])
// -----------------------------------------------------------------------------

export function anchorAccountDiscriminator(accountName) {
  return crypto
    .createHash("sha256")
    .update(`account:${String(accountName)}`, "utf8")
    .digest()
    .subarray(0, 8);
}

export const ORCA_DISCRIMINATORS = Object.freeze({
  WHIRLPOOL: anchorAccountDiscriminator("Whirlpool"),
  TICK_ARRAY: anchorAccountDiscriminator("TickArray"),
  DYNAMIC_TICK_ARRAY: anchorAccountDiscriminator("DynamicTickArray"),
  ORACLE: anchorAccountDiscriminator("Oracle"),
});

export const RAYDIUM_DISCRIMINATORS = Object.freeze({
  POOL_STATE: anchorAccountDiscriminator("PoolState"),
  AMM_CONFIG: anchorAccountDiscriminator("AmmConfig"),
  TICK_ARRAY_STATE: anchorAccountDiscriminator("TickArrayState"),
  TICK_ARRAY_BITMAP_EXTENSION: anchorAccountDiscriminator("TickArrayBitmapExtension"),
});

export const METEORA_DISCRIMINATORS = Object.freeze({
  LB_PAIR: anchorAccountDiscriminator("LbPair"),
  BIN_ARRAY: anchorAccountDiscriminator("BinArray"),
});

// -----------------------------------------------------------------------------
// Typed Fail-Closed Replay Errors
// -----------------------------------------------------------------------------

export class ReplayPathViolationError extends Error {
  constructor(message) {
    super(message);
    this.name = "ReplayPathViolationError";
    this.code = "REPLAY_PATH_VIOLATION";
  }
}

export class ReplayValidationError extends Error {
  constructor(message, code = "REPLAY_VALIDATION_ERROR") {
    super(message);
    this.name = "ReplayValidationError";
    this.code = code;
  }
}

export class ReplaySecretLeakError extends Error {
  constructor(message) {
    super(message);
    this.name = "ReplaySecretLeakError";
    this.code = "REPLAY_SECRET_LEAK";
  }
}

// -----------------------------------------------------------------------------
// Base58, Hashing, Strict Base64 & Little-Endian BigInt Buffer Helpers
// -----------------------------------------------------------------------------

const BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const BASE58_MAP = new Map(
  Array.from(BASE58_ALPHABET, (ch, idx) => [ch, BigInt(idx)]),
);

export function base58Encode(input) {
  const bytes = Buffer.isBuffer(input) ? input : Buffer.from(input);
  let leadingZeros = 0;
  while (leadingZeros < bytes.length && bytes[leadingZeros] === 0) {
    leadingZeros += 1;
  }
  let num = 0n;
  for (let i = leadingZeros; i < bytes.length; i++) {
    num = (num << 8n) | BigInt(bytes[i]);
  }
  const chars = [];
  while (num > 0n) {
    const rem = Number(num % 58n);
    chars.push(BASE58_ALPHABET[rem]);
    num /= 58n;
  }
  for (let i = 0; i < leadingZeros; i++) {
    chars.push("1");
  }
  return chars.reverse().join("");
}

export function base58Decode(str, expectedLength = 32) {
  if (typeof str !== "string" || str.length === 0) {
    throw new ReplayValidationError("Invalid Base58 pubkey: empty string");
  }
  let leadingZeros = 0;
  while (leadingZeros < str.length && str[leadingZeros] === "1") {
    leadingZeros += 1;
  }
  let num = 0n;
  for (let i = leadingZeros; i < str.length; i++) {
    const digit = BASE58_MAP.get(str[i]);
    if (digit === undefined) {
      throw new ReplayValidationError(`Invalid Base58 character in pubkey: ${str.slice(0, 16)}`);
    }
    num = num * 58n + digit;
  }
  const tail = [];
  while (num > 0n) {
    tail.push(Number(num & 0xffn));
    num >>= 8n;
  }
  tail.reverse();
  const out = Buffer.alloc(leadingZeros + tail.length);
  for (let i = 0; i < tail.length; i++) {
    out[leadingZeros + i] = tail[i];
  }
  if (expectedLength !== null && out.length !== expectedLength) {
    throw new ReplayValidationError(
      `Invalid Base58 pubkey length (${out.length}, expected ${expectedLength}): ${str.slice(0, 16)}`,
    );
  }
  return out;
}

export function deterministicPubkey(label) {
  const digest = crypto.createHash("sha256").update(`apex:sol:pubkey:${String(label)}`, "utf8").digest();
  return base58Encode(digest);
}

export function sha256Hex(input) {
  return crypto.createHash("sha256").update(input).digest("hex");
}

const STRICT_BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

export function decodeStrictBase64(b64, label = "dataBase64") {
  if (typeof b64 !== "string") {
    throw new ReplayValidationError(`${label} must be a base64 string`);
  }
  if (b64.length === 0) return Buffer.alloc(0);
  if (b64.length % 4 !== 0 || !STRICT_BASE64_RE.test(b64)) {
    throw new ReplayValidationError(`${label} is not valid canonical base64`);
  }
  return Buffer.from(b64, "base64");
}

function readU128LE(buf, offset) {
  const lo = buf.readBigUInt64LE(offset);
  const hi = buf.readBigUInt64LE(offset + 8);
  return (hi << 64n) | lo;
}

function writeU128LE(buf, value, offset) {
  const v = toStrictBigInt(value, "u128", { min: 0n, max: (1n << 128n) - 1n });
  buf.writeBigUInt64LE(v & 0xffffffffffffffffn, offset);
  buf.writeBigUInt64LE(v >> 64n, offset + 8);
}

function readI128LE(buf, offset) {
  const u = readU128LE(buf, offset);
  return u >= 1n << 127n ? u - (1n << 128n) : u;
}

function writeI128LE(buf, value, offset) {
  const min = -(1n << 127n);
  const max = (1n << 127n) - 1n;
  const v = toStrictBigInt(value, "i128", { min, max });
  const u = v < 0n ? v + (1n << 128n) : v;
  writeU128LE(buf, u, offset);
}

function writePubkey(buf, pubkeyBase58, offset) {
  const bytes = base58Decode(pubkeyBase58, 32);
  bytes.copy(buf, offset);
}

function readPubkey(buf, offset) {
  return base58Encode(buf.subarray(offset, offset + 32));
}

function canonicalCompareStr(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function floorDivInt(a, b) {
  return Math.floor(a / b);
}

function absBigInt(v) {
  return v < 0n ? -v : v;
}

// -----------------------------------------------------------------------------
// Strict Fail-Closed Replay Path Guard & Zero-Secret Enforcement
// -----------------------------------------------------------------------------

const FORBIDDEN_STATE_SEGMENT_RE = /(?:^|[\\/])state[\\/](?:mainnet|testnet)(?:[\\/]|$)/i;
const FORBIDDEN_SECRET_KEYS = new Set([
  "rpcurl",
  "rpcurls",
  "rpcendpoint",
  "rpcendpoints",
  "endpoint",
  "endpoints",
  "apikey",
  "api_key",
  "authorization",
  "headers",
  "secret",
  "privatekey",
  "private_key",
  "mnemonic",
  "seedphrase",
  "seed_phrase",
  "password",
  "jitoauth",
  "x_jito_auth",
  "x-jito-auth",
  "bearertoken",
  "access_token",
]);

const FORBIDDEN_SECRET_VALUE_PATTERNS = [
  /\b(?:https?|wss?):\/\//i,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/i,
  /\b(?:api[-_]?key|x[-_]jito[-_]auth|private[-_]?key|secret)\s*[:=]/i,
  /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b/,
  /\b0x[0-9a-fA-F]{64}\b/,
  /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/,
];

function findExistingAncestor(targetPath) {
  let cur = path.resolve(targetPath);
  while (!fs.existsSync(cur)) {
    const parent = path.dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }
  return cur;
}

function isStrictSubPath(parentDir, candidatePath) {
  const rel = path.relative(parentDir, candidatePath);
  if (!rel || rel === "." || rel === "..") return false;
  if (rel.startsWith(`..${path.sep}`) || rel.startsWith("../")) return false;
  if (path.isAbsolute(rel)) return false;
  return true;
}

/**
 * Resolves and validates a replay output path fail-closed.
 *   - Writes strictly under `baseDir` (default: `state/paper/sol_jito_bot/replays/`).
 *   - Unconditionally refuses `state/mainnet/*`, `state/testnet/*`, NUL bytes,
 *     path traversal (`..`), paths escaping `baseDir`, and symlink escapes.
 */
export function resolveSafeReplayPath(targetPath, { baseDir = DEFAULT_REPLAY_DIR } = {}) {
  if (typeof targetPath !== "string" || !targetPath.trim()) {
    throw new ReplayPathViolationError("Replay target path must be a non-empty string");
  }
  if (targetPath.includes("\0")) {
    throw new ReplayPathViolationError("Replay target path contains forbidden NUL byte");
  }

  const rawNormalized = targetPath.trim();
  if (/^[A-Za-z]:(?![\\/])/.test(rawNormalized) || /^(?:\\\\|\/\/)/.test(rawNormalized)) {
    throw new ReplayPathViolationError(
      `Drive-relative or UNC replay paths are strictly forbidden: ${redactUrl(rawNormalized).slice(0, 120)}`,
    );
  }
  const rawSegments = rawNormalized.split(/[\\/]+/);
  if (rawSegments.some((seg) => seg === "..")) {
    throw new ReplayPathViolationError(
      `Replay path traversal ('..') is strictly forbidden: ${redactUrl(rawNormalized).slice(0, 120)}`,
    );
  }
  if (FORBIDDEN_STATE_SEGMENT_RE.test(rawNormalized)) {
    throw new ReplayPathViolationError(
      `Refusing replay write touching protected mainnet/testnet state path: ${redactUrl(rawNormalized).slice(0, 120)}`,
    );
  }

  const resolvedBase = path.resolve(String(baseDir));
  if (FORBIDDEN_STATE_SEGMENT_RE.test(resolvedBase)) {
    throw new ReplayPathViolationError(
      `Refusing replay base directory under protected mainnet/testnet state: ${redactUrl(resolvedBase).slice(0, 120)}`,
    );
  }

  const resolvedTarget = path.isAbsolute(rawNormalized)
    ? path.resolve(rawNormalized)
    : path.resolve(resolvedBase, rawNormalized);

  if (FORBIDDEN_STATE_SEGMENT_RE.test(resolvedTarget)) {
    throw new ReplayPathViolationError(
      `Refusing resolved replay path under protected mainnet/testnet state: ${redactUrl(resolvedTarget).slice(0, 120)}`,
    );
  }
  if (!isStrictSubPath(resolvedBase, resolvedTarget)) {
    throw new ReplayPathViolationError(
      `Replay output path must reside strictly under ${resolvedBase} (got ${redactUrl(resolvedTarget).slice(0, 120)})`,
    );
  }

  // Symlink escape defense: verify existing ancestor resolves inside real baseDir
  if (fs.existsSync(resolvedBase)) {
    const realBase = fs.realpathSync(resolvedBase);
    const existingAncestor = findExistingAncestor(resolvedTarget);
    const realAncestor = fs.realpathSync(existingAncestor);
    if (realAncestor !== realBase && !isStrictSubPath(realBase, realAncestor)) {
      throw new ReplayPathViolationError(
        `Replay path symlink escape detected outside ${realBase}`,
      );
    }
    if (fs.existsSync(resolvedTarget)) {
      const stat = fs.lstatSync(resolvedTarget);
      if (stat.isSymbolicLink()) {
        throw new ReplayPathViolationError("Refusing to write replay artifact through a symlink");
      }
      if (stat.isDirectory()) {
        throw new ReplayPathViolationError("Replay target path must be a file, not a directory");
      }
    }
  }

  return resolvedTarget;
}

/**
 * Recursively asserts that a replay/fixture object contains zero RPC URLs,
 * API keys, Bearer tokens, or forbidden credential fields.
 */
export function assertNoSecretsOrUrls(value, context = "replay") {
  const seen = new Set();

  function walk(node, pathLabel) {
    if (node == null) return;
    if (typeof node === "string") {
      for (const pat of FORBIDDEN_SECRET_VALUE_PATTERNS) {
        if (pat.test(node)) {
          throw new ReplaySecretLeakError(
            `Forbidden URL or secret pattern detected in ${pathLabel}`,
          );
        }
      }
      return;
    }
    if (typeof node !== "object") return;
    if (Buffer.isBuffer(node) || node instanceof Uint8Array) return;
    if (seen.has(node)) return;
    seen.add(node);

    if (Array.isArray(node)) {
      for (let i = 0; i < node.length; i++) {
        walk(node[i], `${pathLabel}[${i}]`);
      }
      return;
    }

    for (const [k, v] of Object.entries(node)) {
      const normKey = k.toLowerCase();
      if (FORBIDDEN_SECRET_KEYS.has(normKey)) {
        throw new ReplaySecretLeakError(
          `Forbidden secret/RPC field '${k}' must never be persisted in ${pathLabel}`,
        );
      }
      if (k === "dataBase64" || k === "data") {
        // Pure base64 binary blobs are validated separately by decodeStrictBase64
        if (typeof v === "string" && v.length > 0 && !STRICT_BASE64_RE.test(v)) {
          walk(v, `${pathLabel}.${k}`);
        }
        continue;
      }
      walk(v, `${pathLabel}.${k}`);
    }
  }

  walk(value, context);
}

/**
 * Fails closed (`BlockedProtocolError`) if any pool, mint, account address, or owner touches Drift.
 */
export function assertReplayAccountsAllowed(replay, context = "account_replay") {
  if (!replay || typeof replay !== "object") {
    throw new ReplayValidationError(`${context}: replay object is required`);
  }
  for (const pool of replay.poolCatalog ?? []) {
    assertProtocolAllowed(pool?.id, `${context}.poolCatalog.id`);
    assertProtocolAllowed(pool?.venue, `${context}.poolCatalog.venue`);
    assertProtocolAllowed(pool?.programId, `${context}.poolCatalog.programId`);
    assertProtocolAllowed(pool?.mintA, `${context}.poolCatalog.mintA`);
    assertProtocolAllowed(pool?.mintB, `${context}.poolCatalog.mintB`);
  }
  for (const acc of replay.baseAccounts ?? []) {
    assertProtocolAllowed(acc?.address, `${context}.baseAccounts.address`);
    assertProtocolAllowed(acc?.owner, `${context}.baseAccounts.owner`);
  }
  for (const miss of replay.baseMissing ?? []) {
    assertProtocolAllowed(miss?.address, `${context}.baseMissing.address`);
  }
  for (const upd of replay.updates ?? []) {
    assertProtocolAllowed(upd?.address, `${context}.updates.address`);
    assertProtocolAllowed(upd?.owner, `${context}.updates.owner`);
  }
}

// -----------------------------------------------------------------------------
// Canonical SHA-256 Dependency Digest
// -----------------------------------------------------------------------------

function normalizeDigestEntry(raw, label = "entry") {
  if (!raw || typeof raw !== "object") {
    throw new ReplayValidationError(`${label} must be an object`);
  }
  const address = String(raw.address ?? "").trim();
  if (!address) {
    throw new ReplayValidationError(`${label}.address is required`);
  }
  assertProtocolAllowed(address, `${label}.address`);

  const missing = Boolean(raw.missing || (raw.owner == null && raw.data == null && raw.dataBase64 == null && raw.dataSha256 == null));
  if (missing) {
    const missingSlot =
      raw.slot != null
        ? toStrictBigInt(raw.slot, `${label}.slot`, { min: 0n }).toString()
        : raw.missingSlot != null
          ? toStrictBigInt(raw.missingSlot, `${label}.missingSlot`, { min: 0n }).toString()
          : null;
    return {
      address,
      missing: true,
      slot: missingSlot,
      owner: null,
      lamports: null,
      executable: false,
      dataLen: 0,
      dataSha256: null,
    };
  }

  const owner = String(raw.owner ?? "").trim();
  if (!owner) {
    throw new ReplayValidationError(`${label}.owner is required for present account ${address}`);
  }
  assertProtocolAllowed(owner, `${label}.owner`);

  const slot = toStrictBigInt(raw.slot, `${label}.slot`, { min: 0n }).toString();
  const lamports = toStrictBigInt(raw.lamports ?? 0n, `${label}.lamports`, { min: 0n }).toString();
  const executable = Boolean(raw.executable);

  let dataBuf = null;
  if (Buffer.isBuffer(raw.data)) {
    dataBuf = raw.data;
  } else if (raw.data instanceof Uint8Array) {
    dataBuf = Buffer.from(raw.data);
  } else if (typeof raw.dataBase64 === "string") {
    dataBuf = decodeStrictBase64(raw.dataBase64, `${label}.dataBase64`);
  } else if (typeof raw.data === "string") {
    dataBuf = decodeStrictBase64(raw.data, `${label}.data`);
  }

  let dataSha256;
  let dataLen;
  if (dataBuf !== null) {
    dataSha256 = sha256Hex(dataBuf);
    dataLen = dataBuf.length;
    if (typeof raw.dataSha256 === "string" && raw.dataSha256 !== dataSha256) {
      throw new ReplayValidationError(
        `${label}.dataSha256 mismatch for ${address}: expected ${raw.dataSha256}, got ${dataSha256}`,
        "DATA_SHA256_MISMATCH",
      );
    }
  } else if (typeof raw.dataSha256 === "string" && /^[0-9a-f]{64}$/.test(raw.dataSha256)) {
    dataSha256 = raw.dataSha256;
    dataLen = Number.isInteger(raw.dataLen) && raw.dataLen >= 0 ? raw.dataLen : 0;
  } else {
    throw new ReplayValidationError(`${label} requires Buffer data, dataBase64, or valid dataSha256`);
  }

  return {
    address,
    missing: false,
    slot,
    owner,
    lamports,
    executable,
    dataLen,
    dataSha256,
  };
}

/**
 * Computes a canonical, order-independent SHA-256 dependency digest over a set of
 * Solana account snapshots / missing markers.
 *
 * Accepts either:
 *   - An array of account snapshot entries
 *   - An AccountReplayStore (created by `createAccountReplayStore`)
 *   - A `Map<address, snapshot>`
 */
export function computeDependencyDigest(source, addresses = null) {
  let entries;
  if (source && typeof source.exportEntriesForDigest === "function") {
    entries = source.exportEntriesForDigest(addresses);
  } else if (source instanceof Map) {
    const keys = addresses ? [...new Set(addresses.map(String))] : [...source.keys()];
    entries = keys.map((addr) => {
      const snap = source.get(addr);
      if (!snap) return { address: addr, missing: true, slot: null };
      return { address: addr, ...snap };
    });
  } else if (Array.isArray(source)) {
    const seen = new Set();
    entries = [];
    const filterSet = addresses ? new Set(addresses.map(String)) : null;
    for (let i = 0; i < source.length; i++) {
      const item = source[i];
      const addr = String(item?.address ?? "").trim();
      if (!addr) {
        throw new ReplayValidationError(`entries[${i}].address is required`);
      }
      if (seen.has(addr)) {
        throw new ReplayValidationError(`Duplicate address in dependency digest input: ${addr}`);
      }
      seen.add(addr);
      if (!filterSet || filterSet.has(addr)) {
        entries.push(item);
      }
    }
    if (filterSet) {
      for (const addr of filterSet) {
        if (!seen.has(addr)) {
          entries.push({ address: addr, missing: true, slot: null });
        }
      }
    }
  } else {
    throw new TypeError("computeDependencyDigest expects an Array, Map, or AccountReplayStore");
  }

  const canonical = entries
    .map((e, i) => normalizeDigestEntry(e, `dependency[${i}]`))
    .sort((a, b) => canonicalCompareStr(a.address, b.address));

  return sha256Hex(JSON.stringify(canonical));
}

// -----------------------------------------------------------------------------
// Clean-Room Exact BigInt Q64.64 Tick Math (First-Principles 100-Digit Constants)
// -----------------------------------------------------------------------------

// floor(1.0001^(2^i / 2) * 2^128) for i = 0..18
const TICK_POS_RATIO_Q128 = Object.freeze([
  0x1000346d6ff11672ae55ad00f5c38565cn,
  0x100068db8bac710cb295e9e1b089a0275n,
  0x1000d1b9c68abe5f76b30fb7581b74fb7n,
  0x1001a37e4a234cb0830516e519450a145n,
  0x100347278ab0e92ada25ab46019279f8fn,
  0x10068efb00a525480a5d7fdc2ccf5998fn,
  0x100d20a63b4173839df9daaa568442ce5n,
  0x101a4c11c742dd7729738df5e966396f0n,
  0x1034c35c31f64cfa6dc0d6de43d0881d3n,
  0x106a34b78c8aaffbf81bed5a32b0fce74n,
  0x10d72a6a46ccd8bce9ae771b16294a7ean,
  0x11b9a258e63928596dc757faa33154df6n,
  0x13a2e2bda04f8379f3cd17be5c343d452n,
  0x181954be69e0da8fe77f2ab42e87cf511n,
  0x244c2655d185a02908025287709061f74n,
  0x525816eeb9f935b1c616779e807e264b2n,
  0x1a7c8d00b551684ff4d31ae06501b81fa7n,
  0x2bd893d0b2df7c97884590c66cde3d18ca0n,
  0x78278e1e19e448cf8b95d2152dccf4128f29dn,
]);

// floor(1.0001^(-2^i / 2) * 2^128) for i = 0..18
const TICK_NEG_RATIO_Q128 = Object.freeze([
  0xfffcb933bd6fad37aa2d162d1a594001n,
  0xfff97272373d413259a46990580e2139n,
  0xfff2e50f5f656932ef12357cf3c7fdcbn,
  0xffe5caca7e10e4e61c3624eaa0941ccfn,
  0xffcb9843d60f6159c9db58835c926643n,
  0xff973b41fa98c081472e6896dfb254bfn,
  0xff2ea16466c96a3843ec78b326b52860n,
  0xfe5dee046a99a2a811c461f1969c3052n,
  0xfcbe86c7900a88aedcffc83b479aa3a3n,
  0xf987a7253ac413176f2b074cf7815e53n,
  0xf3392b0822b70005940c7a398e4b70f2n,
  0xe7159475a2c29b7443b29c7fa6e889d8n,
  0xd097f3bdfd2022b8845ad8f792aa5825n,
  0xa9f746462d870fdf8a65dc1f90e061e4n,
  0x70d869a156d2a1b890bb3df62baf32f6n,
  0x31be135f97d08fd981231505542fcfa5n,
  0x9aa508b5b7a84e1c677de54f3e99bc8n,
  0x5d6af8dedb81196699c329225ee604n,
  0x2216e584f5fa1ea926041bedfe97n,
]);

/** Exact clean-room Q64.64 sqrt price for any integer tick in [-443636, 443636]. */
export function tickToSqrtPriceX64(tick) {
  if (!Number.isInteger(tick) || tick < MIN_TICK_INDEX || tick > MAX_TICK_INDEX) {
    throw new RangeError(`tick (${tick}) out of valid CLMM bounds [${MIN_TICK_INDEX}, ${MAX_TICK_INDEX}]`);
  }
  if (tick === 0) return Q64;
  const absTick = Math.abs(tick);
  const table = tick > 0 ? TICK_POS_RATIO_Q128 : TICK_NEG_RATIO_Q128;
  let ratio = Q128;
  for (let bit = 0; bit < table.length; bit++) {
    if ((absTick & (1 << bit)) !== 0) {
      ratio = (ratio * table[bit]) >> 128n;
    }
  }
  return ratio >> 64n;
}

/** Exact clean-room Q64.64 bin price `(1 + binStep / 10_000)^binId * 2^64` for Meteora DLMM. */
export function getBinPriceX64(binId, binStep) {
  if (!Number.isInteger(binId) || Math.abs(binId) > 500_000) {
    throw new RangeError(`binId (${binId}) out of valid range`);
  }
  const step = toStrictBigInt(binStep, "binStep", { min: 1n, max: 10_000n });
  if (binId === 0) return Q64;

  const absId = Math.abs(binId);
  let base = ((BASIS_POINT_MAX + step) << 128n) / BASIS_POINT_MAX;
  let acc = Q128;
  let exp = absId;
  while (exp > 0) {
    if ((exp & 1) === 1) {
      acc = (acc * base) >> 128n;
    }
    exp >>= 1;
    if (exp > 0) {
      base = (base * base) >> 128n;
    }
  }

  if (binId > 0) {
    return acc >> 64n;
  }
  // Invert in Q128: (2^256 / acc) >> 64
  return ((Q128 * Q128) / acc) >> 64n;
}

// -----------------------------------------------------------------------------
// Binary Codecs: SysvarClock & SPL Token / Token-2022 Mint
// -----------------------------------------------------------------------------

export function encodeSysvarClock({
  slot,
  epochStartTimestamp = 0n,
  epoch,
  leaderScheduleEpoch = null,
  unixTimestamp,
}) {
  const buf = Buffer.alloc(40);
  const s = toStrictBigInt(slot, "clock.slot", { min: 0n });
  const est = toStrictBigInt(epochStartTimestamp, "clock.epochStartTimestamp");
  const ep = toStrictBigInt(epoch, "clock.epoch", { min: 0n });
  const lse = toStrictBigInt(leaderScheduleEpoch ?? ep + 1n, "clock.leaderScheduleEpoch", { min: 0n });
  const ts = toStrictBigInt(unixTimestamp, "clock.unixTimestamp", { min: 0n });
  buf.writeBigUInt64LE(s, 0);
  buf.writeBigInt64LE(est, 8);
  buf.writeBigUInt64LE(ep, 16);
  buf.writeBigUInt64LE(lse, 24);
  buf.writeBigInt64LE(ts, 32);
  return buf;
}

export function decodeSysvarClock(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 40) {
    throw new ReplayValidationError("SysvarClock data must be at least 40 bytes", "INVALID_SYSVAR_CLOCK");
  }
  return {
    slot: buf.readBigUInt64LE(0),
    epochStartTimestamp: buf.readBigInt64LE(8),
    epoch: buf.readBigUInt64LE(16),
    leaderScheduleEpoch: buf.readBigUInt64LE(24),
    unixTimestamp: buf.readBigInt64LE(32),
  };
}

/**
 * Encodes a standard SPL Token (82B) or SPL Token-2022 Mint with TLV extensions
 * (`TransferFeeConfig`, etc.) matching the real Solana SPL Token-2022 binary layout.
 */
export function encodeSplMint({
  decimals,
  supply = 1_000_000_000_000n,
  isInitialized = true,
  transferFeeConfig = null,
  extraExtensions = [],
} = {}) {
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 18) {
    throw new RangeError(`Invalid mint decimals: ${decimals}`);
  }
  const tlvChunks = [];
  if (transferFeeConfig) {
    const val = Buffer.alloc(108);
    if (transferFeeConfig.configAuthority) {
      writePubkey(val, transferFeeConfig.configAuthority, 0);
    }
    if (transferFeeConfig.withdrawAuthority) {
      writePubkey(val, transferFeeConfig.withdrawAuthority, 32);
    }
    val.writeBigUInt64LE(
      toStrictBigInt(transferFeeConfig.withheldAmount ?? 0n, "withheldAmount", { min: 0n }),
      64,
    );
    const writeTier = (tier, offset) => {
      val.writeBigUInt64LE(toStrictBigInt(tier.epoch, "transferFee.epoch", { min: 0n }), offset);
      val.writeBigUInt64LE(toStrictBigInt(tier.maximumFee, "transferFee.maximumFee", { min: 0n }), offset + 8);
      const bps = Number(
        toStrictBigInt(tier.transferFeeBasisPoints, "transferFee.bps", { min: 0n, max: BASIS_POINT_MAX }),
      );
      val.writeUInt16LE(bps, offset + 16);
    };
    writeTier(transferFeeConfig.olderTransferFee, 72);
    writeTier(transferFeeConfig.newerTransferFee, 90);

    const hdr = Buffer.alloc(4);
    hdr.writeUInt16LE(TOKEN_2022_EXTENSIONS.TRANSFER_FEE_CONFIG, 0);
    hdr.writeUInt16LE(val.length, 2);
    tlvChunks.push(hdr, val);
  }

  for (const ext of extraExtensions) {
    const data = Buffer.isBuffer(ext.data) ? ext.data : Buffer.alloc(ext.length ?? 0);
    const hdr = Buffer.alloc(4);
    hdr.writeUInt16LE(ext.type, 0);
    hdr.writeUInt16LE(data.length, 2);
    tlvChunks.push(hdr, data);
  }

  const baseSize = tlvChunks.length > 0 ? 166 : 82;
  const base = Buffer.alloc(baseSize);
  base.writeUInt32LE(0, 0);
  base.writeBigUInt64LE(toStrictBigInt(supply, "mint.supply", { min: 0n }), 36);
  base.writeUInt8(decimals, 44);
  base.writeUInt8(isInitialized ? 1 : 0, 45);
  base.writeUInt32LE(0, 46);
  if (tlvChunks.length > 0) {
    base.writeUInt8(1, 165); // AccountType::Mint = 1
  }
  return tlvChunks.length > 0 ? Buffer.concat([base, ...tlvChunks]) : base;
}

export function decodeSplMint(buf, owner) {
  if (!Buffer.isBuffer(buf) || buf.length < 82) {
    throw new ReplayValidationError("SPL Mint account must be at least 82 bytes", "INVALID_MINT_LAYOUT");
  }
  if (owner !== SPL_TOKEN_PROGRAM_ID && owner !== SPL_TOKEN_2022_PROGRAM_ID) {
    throw new ReplayValidationError(`Unsupported mint owner program: ${owner}`, "UNSUPPORTED_TOKEN_PROGRAM");
  }
  const supply = buf.readBigUInt64LE(36);
  const decimals = buf.readUInt8(44);
  const isInitialized = buf.readUInt8(45) === 1;
  if (!isInitialized) {
    throw new ReplayValidationError("Mint account is not initialized", "UNINITIALIZED_MINT");
  }

  const isToken2022 = owner === SPL_TOKEN_2022_PROGRAM_ID;
  const extensionTypes = [];
  let transferFeeConfig = null;

  if (isToken2022 && buf.length > 82) {
    if (buf.length < 166 || buf.readUInt8(165) !== 1) {
      throw new ReplayValidationError(
        "Malformed Token-2022 Mint extension header (expected AccountType::Mint = 1 at byte 165)",
        "INVALID_TOKEN2022_MINT",
      );
    }
    let cursor = 166;
    while (cursor + 4 <= buf.length) {
      const extType = buf.readUInt16LE(cursor);
      const extLen = buf.readUInt16LE(cursor + 2);
      cursor += 4;
      if (extType === TOKEN_2022_EXTENSIONS.UNINITIALIZED && extLen === 0) break;
      if (cursor + extLen > buf.length) {
        throw new ReplayValidationError(
          `Truncated Token-2022 TLV extension type=${extType}`,
          "TRUNCATED_TOKEN2022_TLV",
        );
      }
      if (!SUPPORTED_TOKEN_2022_EXTENSIONS.has(extType)) {
        throw new ReplayValidationError(
          `Unsupported Token-2022 mint extension type=${extType} rejected fail-closed`,
          "UNSUPPORTED_TOKEN2022_EXTENSION",
        );
      }
      extensionTypes.push(extType);
      if (extType === TOKEN_2022_EXTENSIONS.TRANSFER_FEE_CONFIG) {
        if (extLen !== 108) {
          throw new ReplayValidationError(
            `TransferFeeConfig TLV length must be 108 bytes (got ${extLen})`,
            "INVALID_TRANSFER_FEE_CONFIG",
          );
        }
        const readTier = (off) => ({
          epoch: buf.readBigUInt64LE(off),
          maximumFee: buf.readBigUInt64LE(off + 8),
          transferFeeBasisPoints: BigInt(buf.readUInt16LE(off + 16)),
        });
        transferFeeConfig = Object.freeze({
          configAuthority: readPubkey(buf, cursor),
          withdrawAuthority: readPubkey(buf, cursor + 32),
          withheldAmount: buf.readBigUInt64LE(cursor + 64),
          olderTransferFee: Object.freeze(readTier(cursor + 72)),
          newerTransferFee: Object.freeze(readTier(cursor + 90)),
        });
      }
      cursor += extLen;
    }
  }

  return Object.freeze({
    decimals,
    supply,
    isInitialized,
    isToken2022,
    extensionTypes: Object.freeze(extensionTypes),
    transferFeeConfig,
  });
}

/**
 * Exact SPL Token-2022 epoch-aware ceiling-rounded transfer fee calculation.
 *   - Uses `newerTransferFee` iff `epoch >= newerTransferFee.epoch`, else `olderTransferFee`.
 *   - Rounds fee UP (ceiling) via exact BigInt division and caps at `maximumFee`.
 */
export function calculateToken2022TransferFee(transferFeeConfig, epoch, preFeeAmount) {
  const ep = toStrictBigInt(epoch, "epoch", { min: 0n });
  const amount = toStrictBigInt(preFeeAmount, "preFeeAmount", { min: 0n });
  if (!transferFeeConfig) {
    return {
      activeTier: "none",
      appliedEpoch: ep,
      basisPoints: 0n,
      maximumFee: 0n,
      fee: 0n,
      postFeeAmount: amount,
    };
  }
  const useNewer = ep >= transferFeeConfig.newerTransferFee.epoch;
  const active = useNewer ? transferFeeConfig.newerTransferFee : transferFeeConfig.olderTransferFee;
  const bps = toStrictBigInt(active.transferFeeBasisPoints, "transferFeeBasisPoints", {
    min: 0n,
    max: BASIS_POINT_MAX,
  });
  const maxFee = toStrictBigInt(active.maximumFee, "maximumFee", { min: 0n });

  let fee = 0n;
  if (amount > 0n && bps > 0n) {
    if (bps >= BASIS_POINT_MAX) {
      fee = amount < maxFee ? amount : maxFee;
    } else {
      const rawFee = mulDivUp(amount, bps, BASIS_POINT_MAX);
      fee = rawFee > maxFee ? maxFee : rawFee;
    }
  }
  if (fee > amount) fee = amount;

  return {
    activeTier: useNewer ? "newer" : "older",
    appliedEpoch: active.epoch,
    basisPoints: bps,
    maximumFee: maxFee,
    fee,
    postFeeAmount: amount - fee,
  };
}

// -----------------------------------------------------------------------------
// Binary Codecs: Orca Whirlpool (Pool, Fixed TickArray, DynamicTickArray, Oracle)
// -----------------------------------------------------------------------------

export function encodeOrcaWhirlpool({
  whirlpoolsConfig = deterministicPubkey("orca-config"),
  whirlpoolBump = 255,
  tickSpacing,
  feeTierIndexSeed = null,
  feeRate,
  protocolFeeRate = 300,
  liquidity,
  sqrtPrice,
  tickCurrentIndex,
  tokenMintA,
  tokenVaultA = deterministicPubkey("orca-vault-a"),
  tokenMintB,
  tokenVaultB = deterministicPubkey("orca-vault-b"),
}) {
  const buf = Buffer.alloc(653);
  ORCA_DISCRIMINATORS.WHIRLPOOL.copy(buf, 0);
  writePubkey(buf, whirlpoolsConfig, 8);
  buf.writeUInt8(whirlpoolBump & 0xff, 40);
  buf.writeUInt16LE(tickSpacing, 41);
  const seedVal = feeTierIndexSeed ?? tickSpacing;
  buf.writeUInt16LE(seedVal, 43);
  buf.writeUInt16LE(Number(toStrictBigInt(feeRate, "orca.feeRate", { min: 0n, max: 65535n })), 45);
  buf.writeUInt16LE(protocolFeeRate, 47);
  writeU128LE(buf, liquidity, 49);
  writeU128LE(buf, sqrtPrice, 65);
  buf.writeInt32LE(tickCurrentIndex, 81);
  writePubkey(buf, tokenMintA, 101);
  writePubkey(buf, tokenVaultA, 133);
  writePubkey(buf, tokenMintB, 181);
  writePubkey(buf, tokenVaultB, 213);
  return buf;
}

export function decodeOrcaWhirlpool(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 269) {
    throw new ReplayValidationError("Orca Whirlpool account too short", "ORCA_POOL_DECODE_FAILED");
  }
  if (!buf.subarray(0, 8).equals(ORCA_DISCRIMINATORS.WHIRLPOOL)) {
    throw new ReplayValidationError("Orca Whirlpool discriminator mismatch", "ORCA_DISCRIMINATOR_MISMATCH");
  }
  const tickSpacing = buf.readUInt16LE(41);
  const feeTierIndex = buf.readUInt16LE(43);
  if (tickSpacing <= 0) {
    throw new ReplayValidationError("Orca Whirlpool tickSpacing must be > 0");
  }
  return Object.freeze({
    whirlpoolsConfig: readPubkey(buf, 8),
    whirlpoolBump: buf.readUInt8(40),
    tickSpacing,
    feeTierIndex,
    isAdaptiveFee: feeTierIndex !== tickSpacing,
    feeRate: BigInt(buf.readUInt16LE(45)),
    protocolFeeRate: BigInt(buf.readUInt16LE(47)),
    liquidity: readU128LE(buf, 49),
    sqrtPrice: readU128LE(buf, 65),
    tickCurrentIndex: buf.readInt32LE(81),
    tokenMintA: readPubkey(buf, 101),
    tokenVaultA: readPubkey(buf, 133),
    tokenMintB: readPubkey(buf, 181),
    tokenVaultB: readPubkey(buf, 213),
  });
}

export function encodeOrcaFixedTickArray({ startTickIndex, whirlpool, tickSpacing, ticks = [] }) {
  const buf = Buffer.alloc(9988);
  ORCA_DISCRIMINATORS.TICK_ARRAY.copy(buf, 0);
  buf.writeInt32LE(startTickIndex, 8);
  for (const t of ticks) {
    const offsetIndex = (t.tickIndex - startTickIndex) / tickSpacing;
    if (!Number.isInteger(offsetIndex) || offsetIndex < 0 || offsetIndex >= ORCA_TICK_ARRAY_SIZE) {
      throw new RangeError(`Tick ${t.tickIndex} out of Fixed TickArray range starting at ${startTickIndex}`);
    }
    const base = 12 + offsetIndex * 113;
    buf.writeUInt8(t.initialized === false ? 0 : 1, base);
    writeI128LE(buf, t.liquidityNet, base + 1);
    writeU128LE(buf, t.liquidityGross ?? absBigInt(toStrictBigInt(t.liquidityNet, "liquidityNet")), base + 17);
  }
  writePubkey(buf, whirlpool, 9956);
  return buf;
}

export function encodeOrcaDynamicTickArray({ startTickIndex, whirlpool, tickSpacing, ticks = [] }) {
  const bySlot = new Map();
  let tickBitmap = 0n;
  for (const t of ticks) {
    if (t.initialized === false) continue;
    const offsetIndex = (t.tickIndex - startTickIndex) / tickSpacing;
    if (!Number.isInteger(offsetIndex) || offsetIndex < 0 || offsetIndex >= ORCA_TICK_ARRAY_SIZE) {
      throw new RangeError(`Tick ${t.tickIndex} out of DynamicTickArray range starting at ${startTickIndex}`);
    }
    bySlot.set(offsetIndex, t);
    tickBitmap |= 1n << BigInt(offsetIndex);
  }

  const header = Buffer.alloc(60);
  ORCA_DISCRIMINATORS.DYNAMIC_TICK_ARRAY.copy(header, 0);
  header.writeInt32LE(startTickIndex, 8);
  writePubkey(header, whirlpool, 12);
  writeU128LE(header, tickBitmap, 44);

  const chunks = [header];
  for (let i = 0; i < ORCA_TICK_ARRAY_SIZE; i++) {
    const t = bySlot.get(i);
    if (!t) {
      chunks.push(Buffer.from([0])); // DynamicTick::Uninitialized
    } else {
      const rec = Buffer.alloc(113);
      rec.writeUInt8(1, 0); // DynamicTick::Initialized
      writeI128LE(rec, t.liquidityNet, 1);
      writeU128LE(rec, t.liquidityGross ?? absBigInt(toStrictBigInt(t.liquidityNet, "liquidityNet")), 17);
      chunks.push(rec);
    }
  }
  return Buffer.concat(chunks);
}

export function decodeOrcaTickArray(buf, tickSpacing) {
  if (!Buffer.isBuffer(buf) || buf.length < 60) {
    throw new ReplayValidationError("Orca TickArray buffer too short", "ORCA_TICK_ARRAY_TOO_SHORT");
  }
  const disc = buf.subarray(0, 8);
  if (disc.equals(ORCA_DISCRIMINATORS.TICK_ARRAY)) {
    if (buf.length < 9988) {
      throw new ReplayValidationError("Fixed Orca TickArray must be 9988 bytes", "ORCA_FIXED_TICK_ARRAY_TRUNCATED");
    }
    const startTickIndex = buf.readInt32LE(8);
    const whirlpool = readPubkey(buf, 9956);
    const ticks = new Map();
    for (let i = 0; i < ORCA_TICK_ARRAY_SIZE; i++) {
      const base = 12 + i * 113;
      const initialized = buf.readUInt8(base) === 1;
      if (initialized) {
        const tickIndex = startTickIndex + i * tickSpacing;
        ticks.set(
          tickIndex,
          Object.freeze({
            tickIndex,
            initialized: true,
            liquidityNet: readI128LE(buf, base + 1),
            liquidityGross: readU128LE(buf, base + 17),
          }),
        );
      }
    }
    return Object.freeze({ kind: "fixed", startTickIndex, whirlpool, ticks });
  }

  if (disc.equals(ORCA_DISCRIMINATORS.DYNAMIC_TICK_ARRAY)) {
    const startTickIndex = buf.readInt32LE(8);
    const whirlpool = readPubkey(buf, 12);
    const tickBitmap = readU128LE(buf, 44);
    const ticks = new Map();
    let cursor = 60;
    for (let i = 0; i < ORCA_TICK_ARRAY_SIZE; i++) {
      if (cursor >= buf.length) {
        throw new ReplayValidationError("Truncated Orca DynamicTickArray", "ORCA_DYNAMIC_TICK_ARRAY_TRUNCATED");
      }
      const tag = buf.readUInt8(cursor);
      cursor += 1;
      const bitSet = ((tickBitmap >> BigInt(i)) & 1n) === 1n;
      if (tag === 0) {
        if (bitSet) {
          throw new ReplayValidationError(
            "Orca DynamicTickArray bitmap/tag mismatch (bit set for Uninitialized tick)",
            "ORCA_DYNAMIC_TICK_BITMAP_MISMATCH",
          );
        }
      } else if (tag === 1) {
        if (!bitSet) {
          throw new ReplayValidationError(
            "Orca DynamicTickArray bitmap/tag mismatch (bit clear for Initialized tick)",
            "ORCA_DYNAMIC_TICK_BITMAP_MISMATCH",
          );
        }
        if (cursor + 112 > buf.length) {
          throw new ReplayValidationError(
            "Truncated Initialized DynamicTick payload",
            "ORCA_DYNAMIC_TICK_ARRAY_TRUNCATED",
          );
        }
        const tickIndex = startTickIndex + i * tickSpacing;
        ticks.set(
          tickIndex,
          Object.freeze({
            tickIndex,
            initialized: true,
            liquidityNet: readI128LE(buf, cursor),
            liquidityGross: readU128LE(buf, cursor + 16),
          }),
        );
        cursor += 112;
      } else {
        throw new ReplayValidationError(
          `Unknown Orca DynamicTick variant tag: ${tag}`,
          "ORCA_DYNAMIC_TICK_BAD_TAG",
        );
      }
    }
    return Object.freeze({ kind: "dynamic", startTickIndex, whirlpool, tickBitmap, ticks });
  }

  throw new ReplayValidationError(
    `Unknown Orca TickArray discriminator: ${disc.toString("hex")}`,
    "ORCA_TICK_ARRAY_BAD_DISCRIMINATOR",
  );
}

export function encodeOrcaOracle({
  whirlpool,
  tradeEnableTimestamp = 0n,
  filterPeriod = 60,
  decayPeriod = 600,
  reductionFactor = 5000,
  adaptiveFeeControlFactor = 40_000,
  maxVolatilityAccumulator = 350_000,
  tickGroupSize = 64,
  majorSwapThresholdTicks = 256,
  lastReferenceUpdateTimestamp = 0n,
  lastMajorSwapTimestamp = 0n,
  volatilityReference = 0,
  tickGroupIndexReference = 0,
  volatilityAccumulator = 0,
}) {
  const buf = Buffer.alloc(148);
  ORCA_DISCRIMINATORS.ORACLE.copy(buf, 0);
  writePubkey(buf, whirlpool, 8);
  buf.writeBigUInt64LE(toStrictBigInt(tradeEnableTimestamp, "tradeEnableTimestamp", { min: 0n }), 40);
  buf.writeUInt16LE(filterPeriod, 48);
  buf.writeUInt16LE(decayPeriod, 50);
  buf.writeUInt16LE(reductionFactor, 52);
  buf.writeUInt32LE(adaptiveFeeControlFactor, 54);
  buf.writeUInt32LE(maxVolatilityAccumulator, 58);
  buf.writeUInt16LE(tickGroupSize, 62);
  buf.writeUInt16LE(majorSwapThresholdTicks, 64);
  buf.writeBigUInt64LE(
    toStrictBigInt(lastReferenceUpdateTimestamp, "lastReferenceUpdateTimestamp", { min: 0n }),
    76,
  );
  buf.writeBigUInt64LE(toStrictBigInt(lastMajorSwapTimestamp, "lastMajorSwapTimestamp", { min: 0n }), 84);
  buf.writeUInt32LE(volatilityReference, 92);
  buf.writeInt32LE(tickGroupIndexReference, 96);
  buf.writeUInt32LE(volatilityAccumulator, 100);
  return buf;
}

export function decodeOrcaOracle(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 148) {
    throw new ReplayValidationError("Orca Oracle account must be >= 148 bytes", "ORCA_ORACLE_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(ORCA_DISCRIMINATORS.ORACLE)) {
    throw new ReplayValidationError("Orca Oracle discriminator mismatch", "ORCA_ORACLE_BAD_DISCRIMINATOR");
  }
  return Object.freeze({
    whirlpool: readPubkey(buf, 8),
    tradeEnableTimestamp: buf.readBigUInt64LE(40),
    adaptiveFeeConstants: Object.freeze({
      filterPeriod: BigInt(buf.readUInt16LE(48)),
      decayPeriod: BigInt(buf.readUInt16LE(50)),
      reductionFactor: BigInt(buf.readUInt16LE(52)),
      adaptiveFeeControlFactor: BigInt(buf.readUInt32LE(54)),
      maxVolatilityAccumulator: BigInt(buf.readUInt32LE(58)),
      tickGroupSize: buf.readUInt16LE(62),
      majorSwapThresholdTicks: buf.readUInt16LE(64),
    }),
    adaptiveFeeVariables: Object.freeze({
      lastReferenceUpdateTimestamp: buf.readBigUInt64LE(76),
      lastMajorSwapTimestamp: buf.readBigUInt64LE(84),
      volatilityReference: BigInt(buf.readUInt32LE(92)),
      tickGroupIndexReference: buf.readInt32LE(96),
      volatilityAccumulator: BigInt(buf.readUInt32LE(100)),
    }),
  });
}

// -----------------------------------------------------------------------------
// Binary Codecs: Raydium CLMM (Clean-Room, Zero GPL Code)
// -----------------------------------------------------------------------------

export function encodeRaydiumAmmConfig({
  bump = 255,
  index = 0,
  owner = deterministicPubkey("raydium-config-owner"),
  protocolFeeRate = 120_000,
  tradeFeeRate = 2500,
  tickSpacing = 1,
  fundFeeRate = 40_000,
}) {
  const buf = Buffer.alloc(117);
  RAYDIUM_DISCRIMINATORS.AMM_CONFIG.copy(buf, 0);
  buf.writeUInt8(bump & 0xff, 8);
  buf.writeUInt16LE(index, 9);
  writePubkey(buf, owner, 11);
  buf.writeUInt32LE(protocolFeeRate, 43);
  buf.writeUInt32LE(Number(toStrictBigInt(tradeFeeRate, "raydium.tradeFeeRate", { min: 0n })), 47);
  buf.writeUInt16LE(tickSpacing, 51);
  buf.writeUInt32LE(fundFeeRate, 53);
  return buf;
}

export function decodeRaydiumAmmConfig(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 57) {
    throw new ReplayValidationError("Raydium AmmConfig buffer too short", "RAYDIUM_CONFIG_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(RAYDIUM_DISCRIMINATORS.AMM_CONFIG)) {
    throw new ReplayValidationError("Raydium AmmConfig discriminator mismatch", "RAYDIUM_CONFIG_BAD_DISCRIMINATOR");
  }
  return Object.freeze({
    bump: buf.readUInt8(8),
    index: buf.readUInt16LE(9),
    owner: readPubkey(buf, 11),
    protocolFeeRate: BigInt(buf.readUInt32LE(43)),
    tradeFeeRate: BigInt(buf.readUInt32LE(47)),
    tickSpacing: buf.readUInt16LE(51),
    fundFeeRate: BigInt(buf.readUInt32LE(53)),
  });
}

export function encodeRaydiumPoolState({
  ammConfig,
  tokenMint0,
  tokenMint1,
  tickSpacing,
  mintDecimals0 = 9,
  mintDecimals1 = 6,
  status = 0,
  liquidity,
  sqrtPriceX64,
  tickCurrent,
  defaultInitializedArrayIndices = [],
  dynamicFeeInfo = {},
}) {
  const buf = Buffer.alloc(321);
  RAYDIUM_DISCRIMINATORS.POOL_STATE.copy(buf, 0);
  writePubkey(buf, ammConfig, 8);
  writePubkey(buf, tokenMint0, 40);
  writePubkey(buf, tokenMint1, 72);
  buf.writeUInt16LE(tickSpacing, 104);
  buf.writeUInt8(mintDecimals0, 106);
  buf.writeUInt8(mintDecimals1, 107);
  buf.writeUInt8(status, 108);
  writeU128LE(buf, liquidity, 109);
  writeU128LE(buf, sqrtPriceX64, 125);
  buf.writeInt32LE(tickCurrent, 141);

  const words = new BigUint64Array(16);
  for (const idx of defaultInitializedArrayIndices) {
    const bitPos = idx + RAYDIUM_DEFAULT_BITMAP_HALF;
    if (bitPos < 0 || bitPos >= 1024) {
      throw new RangeError(`Default Raydium bitmap index ${idx} out of [-512, 511]`);
    }
    words[Math.floor(bitPos / 64)] |= 1n << BigInt(bitPos % 64);
  }
  for (let i = 0; i < 16; i++) {
    buf.writeBigUInt64LE(words[i], 145 + i * 8);
  }

  const dfi = dynamicFeeInfo || {};
  buf.writeUInt8(dfi.enabled ? 1 : 0, 273);
  buf.writeUInt16LE(dfi.filterPeriod ?? 60, 274);
  buf.writeUInt16LE(dfi.decayPeriod ?? 600, 276);
  buf.writeUInt16LE(dfi.reductionFactor ?? 5000, 278);
  buf.writeUInt32LE(dfi.variableFeeControl ?? 0, 280);
  buf.writeUInt32LE(dfi.maxVolatilityAccumulator ?? 350_000, 284);
  buf.writeUInt32LE(dfi.volatilityAccumulator ?? 0, 288);
  buf.writeUInt32LE(dfi.volatilityReference ?? 0, 292);
  buf.writeInt32LE(dfi.tickReference ?? tickCurrent, 296);
  buf.writeBigInt64LE(toStrictBigInt(dfi.lastUpdateTimestamp ?? 0n, "dynamicFeeInfo.lastUpdateTimestamp"), 300);
  return buf;
}

export function decodeRaydiumPoolState(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 321) {
    throw new ReplayValidationError("Raydium PoolState buffer too short", "RAYDIUM_POOL_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(RAYDIUM_DISCRIMINATORS.POOL_STATE)) {
    throw new ReplayValidationError("Raydium PoolState discriminator mismatch", "RAYDIUM_POOL_BAD_DISCRIMINATOR");
  }
  const tickArrayBitmap = [];
  for (let i = 0; i < 16; i++) {
    tickArrayBitmap.push(buf.readBigUInt64LE(145 + i * 8));
  }
  return Object.freeze({
    ammConfig: readPubkey(buf, 8),
    tokenMint0: readPubkey(buf, 40),
    tokenMint1: readPubkey(buf, 72),
    tickSpacing: buf.readUInt16LE(104),
    mintDecimals0: buf.readUInt8(106),
    mintDecimals1: buf.readUInt8(107),
    status: buf.readUInt8(108),
    liquidity: readU128LE(buf, 109),
    sqrtPriceX64: readU128LE(buf, 125),
    tickCurrent: buf.readInt32LE(141),
    tickArrayBitmap: Object.freeze(tickArrayBitmap),
    dynamicFeeInfo: Object.freeze({
      enabled: buf.readUInt8(273) === 1,
      filterPeriod: BigInt(buf.readUInt16LE(274)),
      decayPeriod: BigInt(buf.readUInt16LE(276)),
      reductionFactor: BigInt(buf.readUInt16LE(278)),
      variableFeeControl: BigInt(buf.readUInt32LE(280)),
      maxVolatilityAccumulator: BigInt(buf.readUInt32LE(284)),
      volatilityAccumulator: BigInt(buf.readUInt32LE(288)),
      volatilityReference: BigInt(buf.readUInt32LE(292)),
      tickReference: buf.readInt32LE(296),
      lastUpdateTimestamp: buf.readBigInt64LE(300),
    }),
  });
}

/**
 * Immutable deep-clone of Raydium PoolState for quoting.
 * Prevents per-quote mutation of `dynamicFeeInfo` from leaking back into cached decoded state
 * and guarantees quoting order `A->B then B->A` === `B->A then A->B` bit-for-bit!
 */
export function cloneRaydiumPoolStateForQuote(decodedPoolState) {
  if (!decodedPoolState || typeof decodedPoolState !== "object") {
    throw new TypeError("cloneRaydiumPoolStateForQuote requires a decoded Raydium pool state");
  }
  return {
    ...decodedPoolState,
    tickArrayBitmap: Array.isArray(decodedPoolState.tickArrayBitmap)
      ? [...decodedPoolState.tickArrayBitmap]
      : [],
    dynamicFeeInfo: decodedPoolState.dynamicFeeInfo
      ? { ...decodedPoolState.dynamicFeeInfo }
      : null,
  };
}

export function encodeRaydiumBitmapExtension({
  poolId,
  positiveArrayIndices = [],
  negativeArrayIndices = [],
}) {
  const buf = Buffer.alloc(1832);
  RAYDIUM_DISCRIMINATORS.TICK_ARRAY_BITMAP_EXTENSION.copy(buf, 0);
  writePubkey(buf, poolId, 8);

  const posWords = Array.from({ length: RAYDIUM_EXTENSION_BITMAP_GROUPS }, () => new BigUint64Array(8));
  for (const idx of positiveArrayIndices) {
    if (!Number.isInteger(idx) || idx < RAYDIUM_DEFAULT_BITMAP_HALF) {
      throw new RangeError(`Positive bitmap extension index must be >= 512 (got ${idx})`);
    }
    const rel = idx - RAYDIUM_DEFAULT_BITMAP_HALF;
    const group = Math.floor(rel / 512);
    const bitInGroup = rel % 512;
    if (group >= RAYDIUM_EXTENSION_BITMAP_GROUPS) {
      throw new RangeError(`Positive bitmap extension index ${idx} exceeds max group`);
    }
    posWords[group][Math.floor(bitInGroup / 64)] |= 1n << BigInt(bitInGroup % 64);
  }
  for (let g = 0; g < RAYDIUM_EXTENSION_BITMAP_GROUPS; g++) {
    for (let w = 0; w < 8; w++) {
      buf.writeBigUInt64LE(posWords[g][w], 40 + (g * 8 + w) * 8);
    }
  }

  const negWords = Array.from({ length: RAYDIUM_EXTENSION_BITMAP_GROUPS }, () => new BigUint64Array(8));
  for (const idx of negativeArrayIndices) {
    if (!Number.isInteger(idx) || idx >= -RAYDIUM_DEFAULT_BITMAP_HALF) {
      throw new RangeError(`Negative bitmap extension index must be < -512 (got ${idx})`);
    }
    const rel = Math.abs(idx) - RAYDIUM_DEFAULT_BITMAP_HALF - 1;
    const group = Math.floor(rel / 512);
    const bitInGroup = rel % 512;
    if (group >= RAYDIUM_EXTENSION_BITMAP_GROUPS) {
      throw new RangeError(`Negative bitmap extension index ${idx} exceeds max group`);
    }
    negWords[group][Math.floor(bitInGroup / 64)] |= 1n << BigInt(bitInGroup % 64);
  }
  for (let g = 0; g < RAYDIUM_EXTENSION_BITMAP_GROUPS; g++) {
    for (let w = 0; w < 8; w++) {
      buf.writeBigUInt64LE(negWords[g][w], 936 + (g * 8 + w) * 8);
    }
  }
  return buf;
}

export function decodeRaydiumBitmapExtension(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 1832) {
    throw new ReplayValidationError(
      "Raydium TickArrayBitmapExtension must be >= 1832 bytes",
      "RAYDIUM_BITMAP_EXT_TOO_SHORT",
    );
  }
  if (!buf.subarray(0, 8).equals(RAYDIUM_DISCRIMINATORS.TICK_ARRAY_BITMAP_EXTENSION)) {
    throw new ReplayValidationError(
      "Raydium TickArrayBitmapExtension discriminator mismatch",
      "RAYDIUM_BITMAP_EXT_BAD_DISCRIMINATOR",
    );
  }
  const positiveTickArrayBitmap = [];
  for (let g = 0; g < RAYDIUM_EXTENSION_BITMAP_GROUPS; g++) {
    const words = [];
    for (let w = 0; w < 8; w++) {
      words.push(buf.readBigUInt64LE(40 + (g * 8 + w) * 8));
    }
    positiveTickArrayBitmap.push(Object.freeze(words));
  }
  const negativeTickArrayBitmap = [];
  for (let g = 0; g < RAYDIUM_EXTENSION_BITMAP_GROUPS; g++) {
    const words = [];
    for (let w = 0; w < 8; w++) {
      words.push(buf.readBigUInt64LE(936 + (g * 8 + w) * 8));
    }
    negativeTickArrayBitmap.push(Object.freeze(words));
  }
  return Object.freeze({
    poolId: readPubkey(buf, 8),
    positiveTickArrayBitmap: Object.freeze(positiveTickArrayBitmap),
    negativeTickArrayBitmap: Object.freeze(negativeTickArrayBitmap),
  });
}

export function isRaydiumTickArrayInitializedInBitmaps(poolState, bitmapExtension, arrayIndex) {
  if (arrayIndex >= -RAYDIUM_DEFAULT_BITMAP_HALF && arrayIndex < RAYDIUM_DEFAULT_BITMAP_HALF) {
    const bitPos = arrayIndex + RAYDIUM_DEFAULT_BITMAP_HALF;
    const word = poolState.tickArrayBitmap[Math.floor(bitPos / 64)] ?? 0n;
    return { initialized: ((word >> BigInt(bitPos % 64)) & 1n) === 1n, fromExtension: false };
  }
  if (!bitmapExtension) {
    return { initialized: false, fromExtension: true };
  }
  if (arrayIndex >= RAYDIUM_DEFAULT_BITMAP_HALF) {
    const rel = arrayIndex - RAYDIUM_DEFAULT_BITMAP_HALF;
    const group = Math.floor(rel / 512);
    const bitInGroup = rel % 512;
    const words = bitmapExtension.positiveTickArrayBitmap[group];
    if (!words) return { initialized: false, fromExtension: true };
    const word = words[Math.floor(bitInGroup / 64)] ?? 0n;
    return { initialized: ((word >> BigInt(bitInGroup % 64)) & 1n) === 1n, fromExtension: true };
  }
  const rel = Math.abs(arrayIndex) - RAYDIUM_DEFAULT_BITMAP_HALF - 1;
  const group = Math.floor(rel / 512);
  const bitInGroup = rel % 512;
  const words = bitmapExtension.negativeTickArrayBitmap[group];
  if (!words) return { initialized: false, fromExtension: true };
  const word = words[Math.floor(bitInGroup / 64)] ?? 0n;
  return { initialized: ((word >> BigInt(bitInGroup % 64)) & 1n) === 1n, fromExtension: true };
}

export function encodeRaydiumTickArray({ poolId, startTickIndex, tickSpacing, ticks = [] }) {
  const buf = Buffer.alloc(48 + RAYDIUM_TICK_ARRAY_SIZE * 36);
  RAYDIUM_DISCRIMINATORS.TICK_ARRAY_STATE.copy(buf, 0);
  writePubkey(buf, poolId, 8);
  buf.writeInt32LE(startTickIndex, 40);
  let count = 0;
  for (const t of ticks) {
    const offsetIndex = (t.tickIndex - startTickIndex) / tickSpacing;
    if (!Number.isInteger(offsetIndex) || offsetIndex < 0 || offsetIndex >= RAYDIUM_TICK_ARRAY_SIZE) {
      throw new RangeError(`Tick ${t.tickIndex} out of Raydium TickArray range starting at ${startTickIndex}`);
    }
    const base = 48 + offsetIndex * 36;
    buf.writeInt32LE(t.tickIndex, base);
    writeI128LE(buf, t.liquidityNet, base + 4);
    const gross = t.liquidityGross ?? absBigInt(toStrictBigInt(t.liquidityNet, "liquidityNet"));
    writeU128LE(buf, gross, base + 20);
    if (gross > 0n) count += 1;
  }
  buf.writeUInt8(count, 44);
  return buf;
}

export function decodeRaydiumTickArray(buf, tickSpacing) {
  const expectedLen = 48 + RAYDIUM_TICK_ARRAY_SIZE * 36;
  if (!Buffer.isBuffer(buf) || buf.length < expectedLen) {
    throw new ReplayValidationError("Raydium TickArrayState buffer too short", "RAYDIUM_TICK_ARRAY_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(RAYDIUM_DISCRIMINATORS.TICK_ARRAY_STATE)) {
    throw new ReplayValidationError(
      "Raydium TickArrayState discriminator mismatch",
      "RAYDIUM_TICK_ARRAY_BAD_DISCRIMINATOR",
    );
  }
  const poolId = readPubkey(buf, 8);
  const startTickIndex = buf.readInt32LE(40);
  const initializedTickCount = buf.readUInt8(44);
  const ticks = new Map();
  for (let i = 0; i < RAYDIUM_TICK_ARRAY_SIZE; i++) {
    const base = 48 + i * 36;
    const tickIndex = buf.readInt32LE(base);
    const liquidityNet = readI128LE(buf, base + 4);
    const liquidityGross = readU128LE(buf, base + 20);
    if (liquidityGross > 0n) {
      const expectedTick = startTickIndex + i * tickSpacing;
      if (tickIndex !== expectedTick) {
        throw new ReplayValidationError(
          `Raydium TickArray tick index mismatch at slot ${i}: got ${tickIndex}, expected ${expectedTick}`,
          "RAYDIUM_TICK_INDEX_MISMATCH",
        );
      }
      ticks.set(
        tickIndex,
        Object.freeze({ tickIndex, initialized: true, liquidityNet, liquidityGross }),
      );
    }
  }
  return Object.freeze({ poolId, startTickIndex, initializedTickCount, ticks });
}

// -----------------------------------------------------------------------------
// Binary Codecs & Strict Directional Ordering: Meteora DLMM
// -----------------------------------------------------------------------------

export function binIdToBinArrayIndex(binId) {
  if (!Number.isInteger(binId)) {
    throw new TypeError(`binId must be an integer, got ${binId}`);
  }
  return floorDivInt(binId, METEORA_MAX_BIN_PER_ARRAY);
}

/**
 * Strict directional bin-array ordering for Meteora DLMM:
 *   - `swapForY === true` (X -> Y, moving down): keeps `index <= activeArrayIndex`, sorted DESC.
 *   - `swapForY === false` (Y -> X, moving up): keeps `index >= activeArrayIndex`, sorted ASC.
 *   - Opposite-side arrays are strictly omitted (or rejected fail-closed when `rejectOppositeSide: true`).
 *
 * Accepts entries as `[index, value]` tuples OR objects with `{ index }`.
 */
export function orderDirectionalBinArrays(
  entries,
  activeBinId,
  swapForY,
  { rejectOppositeSide = false } = {},
) {
  if (!Array.isArray(entries)) {
    throw new TypeError("orderDirectionalBinArrays requires an array of entries");
  }
  const activeArrayIndex = binIdToBinArrayIndex(activeBinId);
  const isTuple = entries.length > 0 && Array.isArray(entries[0]);
  const getIndex = (entry) => {
    const raw = isTuple ? entry[0] : entry?.index;
    const n = typeof raw === "bigint" ? Number(raw) : raw;
    if (!Number.isSafeInteger(n)) {
      throw new ReplayValidationError(`Invalid bin array index: ${String(raw)}`);
    }
    return n;
  };

  const kept = [];
  for (const entry of entries) {
    const idx = getIndex(entry);
    const allowed = swapForY ? idx <= activeArrayIndex : idx >= activeArrayIndex;
    if (!allowed) {
      if (rejectOppositeSide) {
        throw new ReplayValidationError(
          `Opposite-side Meteora bin array index=${idx} forbidden for activeArrayIndex=${activeArrayIndex} (swapForY=${swapForY})`,
          "OPPOSITE_SIDE_BIN_ARRAY_FORBIDDEN",
        );
      }
      continue;
    }
    kept.push({ idx, entry });
  }

  kept.sort((a, b) => (swapForY ? b.idx - a.idx : a.idx - b.idx));
  return kept.map((item) => item.entry);
}

export function encodeMeteoraLbPair({
  tokenXMint,
  tokenYMint,
  reserveX = deterministicPubkey("meteora-reserve-x"),
  reserveY = deterministicPubkey("meteora-reserve-y"),
  activeId,
  binStep,
  status = 0,
  baseFactor = 5000,
  filterPeriod = 30,
  decayPeriod = 600,
  reductionFactor = 5000,
  variableFeeControl = 40_000,
  maxVolatilityAccumulator = 350_000,
  baseFeePowerFactor = 0,
  volatilityAccumulator = 0,
  volatilityReference = 0,
  indexReference = null,
  lastUpdateTimestamp = 0n,
}) {
  const buf = Buffer.alloc(184);
  METEORA_DISCRIMINATORS.LB_PAIR.copy(buf, 0);
  writePubkey(buf, tokenXMint, 8);
  writePubkey(buf, tokenYMint, 40);
  writePubkey(buf, reserveX, 72);
  writePubkey(buf, reserveY, 104);
  buf.writeInt32LE(activeId, 136);
  buf.writeUInt16LE(binStep, 140);
  buf.writeUInt8(status, 142);
  buf.writeUInt16LE(baseFactor, 144);
  buf.writeUInt16LE(filterPeriod, 146);
  buf.writeUInt16LE(decayPeriod, 148);
  buf.writeUInt16LE(reductionFactor, 150);
  buf.writeUInt32LE(variableFeeControl, 152);
  buf.writeUInt32LE(maxVolatilityAccumulator, 156);
  buf.writeUInt8(baseFeePowerFactor, 160);
  buf.writeUInt32LE(volatilityAccumulator, 164);
  buf.writeUInt32LE(volatilityReference, 168);
  buf.writeInt32LE(indexReference ?? activeId, 172);
  buf.writeBigInt64LE(toStrictBigInt(lastUpdateTimestamp, "lbPair.lastUpdateTimestamp"), 176);
  return buf;
}

export function decodeMeteoraLbPair(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 184) {
    throw new ReplayValidationError("Meteora LbPair buffer too short", "METEORA_LBPAIR_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(METEORA_DISCRIMINATORS.LB_PAIR)) {
    throw new ReplayValidationError("Meteora LbPair discriminator mismatch", "METEORA_LBPAIR_BAD_DISCRIMINATOR");
  }
  return Object.freeze({
    tokenXMint: readPubkey(buf, 8),
    tokenYMint: readPubkey(buf, 40),
    reserveX: readPubkey(buf, 72),
    reserveY: readPubkey(buf, 104),
    activeId: buf.readInt32LE(136),
    binStep: buf.readUInt16LE(140),
    status: buf.readUInt8(142),
    parameters: Object.freeze({
      baseFactor: BigInt(buf.readUInt16LE(144)),
      filterPeriod: BigInt(buf.readUInt16LE(146)),
      decayPeriod: BigInt(buf.readUInt16LE(148)),
      reductionFactor: BigInt(buf.readUInt16LE(150)),
      variableFeeControl: BigInt(buf.readUInt32LE(152)),
      maxVolatilityAccumulator: BigInt(buf.readUInt32LE(156)),
      baseFeePowerFactor: BigInt(buf.readUInt8(160)),
    }),
    vParameters: Object.freeze({
      volatilityAccumulator: BigInt(buf.readUInt32LE(164)),
      volatilityReference: BigInt(buf.readUInt32LE(168)),
      indexReference: buf.readInt32LE(172),
      lastUpdateTimestamp: buf.readBigInt64LE(176),
    }),
  });
}

export function encodeMeteoraBinArray({ index, lbPair, binStep, bins = [] }) {
  const buf = Buffer.alloc(48 + METEORA_MAX_BIN_PER_ARRAY * 32);
  METEORA_DISCRIMINATORS.BIN_ARRAY.copy(buf, 0);
  buf.writeBigInt64LE(toStrictBigInt(index, "binArray.index"), 8);
  writePubkey(buf, lbPair, 16);

  const lowerBinId = Number(index) * METEORA_MAX_BIN_PER_ARRAY;
  for (const b of bins) {
    const offset = b.binId - lowerBinId;
    if (!Number.isInteger(offset) || offset < 0 || offset >= METEORA_MAX_BIN_PER_ARRAY) {
      throw new RangeError(`Bin ${b.binId} out of BinArray index=${index} range [${lowerBinId}, ${lowerBinId + 69}]`);
    }
    const base = 48 + offset * 32;
    buf.writeBigUInt64LE(toStrictBigInt(b.amountX ?? 0n, "bin.amountX", { min: 0n }), base);
    buf.writeBigUInt64LE(toStrictBigInt(b.amountY ?? 0n, "bin.amountY", { min: 0n }), base + 8);
    const priceX64 = b.priceX64 != null ? toStrictBigInt(b.priceX64, "bin.priceX64", { min: 1n }) : getBinPriceX64(b.binId, binStep);
    writeU128LE(buf, priceX64, base + 16);
  }
  return buf;
}

export function decodeMeteoraBinArray(buf) {
  const expectedLen = 48 + METEORA_MAX_BIN_PER_ARRAY * 32;
  if (!Buffer.isBuffer(buf) || buf.length < expectedLen) {
    throw new ReplayValidationError("Meteora BinArray buffer too short", "METEORA_BIN_ARRAY_TOO_SHORT");
  }
  if (!buf.subarray(0, 8).equals(METEORA_DISCRIMINATORS.BIN_ARRAY)) {
    throw new ReplayValidationError("Meteora BinArray discriminator mismatch", "METEORA_BIN_ARRAY_BAD_DISCRIMINATOR");
  }
  const indexBig = buf.readBigInt64LE(8);
  const index = Number(indexBig);
  const lbPair = readPubkey(buf, 16);
  const lowerBinId = index * METEORA_MAX_BIN_PER_ARRAY;
  const bins = new Map();
  for (let i = 0; i < METEORA_MAX_BIN_PER_ARRAY; i++) {
    const base = 48 + i * 32;
    const amountX = buf.readBigUInt64LE(base);
    const amountY = buf.readBigUInt64LE(base + 8);
    const priceX64 = readU128LE(buf, base + 16);
    if (amountX > 0n || amountY > 0n) {
      const binId = lowerBinId + i;
      bins.set(binId, Object.freeze({ binId, amountX, amountY, priceX64 }));
    }
  }
  return Object.freeze({ index, lbPair, lowerBinId, upperBinId: lowerBinId + METEORA_MAX_BIN_PER_ARRAY - 1, bins });
}

// -----------------------------------------------------------------------------
// Replay Schema Validation & Account Replay Store
// -----------------------------------------------------------------------------

export function validateReplaySchema(replay) {
  if (!replay || typeof replay !== "object") {
    throw new ReplayValidationError("Replay payload must be a JSON object");
  }
  if (replay.schemaVersion !== REPLAY_SCHEMA_VERSION) {
    throw new ReplayValidationError(
      `Unsupported replay schemaVersion: ${String(replay.schemaVersion)} (expected ${REPLAY_SCHEMA_VERSION})`,
      "UNSUPPORTED_SCHEMA_VERSION",
    );
  }
  if (replay.truncated === true) {
    throw new ReplayValidationError(
      "Replay stream is marked truncated; refusing to report parity fail-closed",
      "REPLAY_TRUNCATED",
    );
  }
  if (replay.liveBroadcastCapable === true) {
    throw new ReplayValidationError(
      "Replay payload must keep liveBroadcastCapable === false",
      "LIVE_BROADCAST_FORBIDDEN",
    );
  }
  if (!Array.isArray(replay.poolCatalog)) {
    throw new ReplayValidationError("replay.poolCatalog must be an array");
  }
  if (!Array.isArray(replay.baseAccounts)) {
    throw new ReplayValidationError("replay.baseAccounts must be an array");
  }
  if (replay.baseMissing !== undefined && !Array.isArray(replay.baseMissing)) {
    throw new ReplayValidationError("replay.baseMissing must be an array when present");
  }
  if (!Array.isArray(replay.updates)) {
    throw new ReplayValidationError("replay.updates must be an array");
  }

  // Zero-secret and fail-closed Drift checks
  assertNoSecretsOrUrls(replay, "replay");
  assertReplayAccountsAllowed(replay, "replay");

  // Strict monotonic update sequence validation
  let prevSeq = 0;
  for (let i = 0; i < replay.updates.length; i++) {
    const upd = replay.updates[i];
    if (!upd || typeof upd !== "object") {
      throw new ReplayValidationError(`replay.updates[${i}] must be an object`);
    }
    if (!Number.isSafeInteger(upd.seq) || upd.seq <= prevSeq) {
      throw new ReplayValidationError(
        `replay.updates[${i}].seq (${upd.seq}) must be strictly increasing (> ${prevSeq})`,
        "NON_MONOTONIC_UPDATE_SEQ",
      );
    }
    prevSeq = upd.seq;
    if (!Number.isSafeInteger(upd.elapsedMs) || upd.elapsedMs < 0) {
      throw new ReplayValidationError(`replay.updates[${i}].elapsedMs must be a non-negative integer`);
    }
    toStrictBigInt(upd.slot, `updates[${i}].slot`, { min: 0n });
    toStrictBigInt(upd.lamports ?? 0n, `updates[${i}].lamports`, { min: 0n });
  }

  return true;
}

export function createAccountReplayStore(replay) {
  validateReplaySchema(replay);

  const pools = new Map();
  for (const entry of replay.poolCatalog) {
    const id = String(entry.id ?? "").trim();
    const venue = String(entry.venue ?? "").trim();
    const venueProgramId = Object.hasOwn(VENUE_PROGRAM_IDS, venue) ? VENUE_PROGRAM_IDS[venue] : null; // own keys only
    const programId = String(entry.programId ?? venueProgramId ?? "").trim();
    if (!id || !venueProgramId || programId !== venueProgramId) {
      throw new ReplayValidationError(
        `Unsupported or mismatched poolCatalog entry: id=${id} venue=${venue} programId=${programId}`,
      );
    }
    pools.set(
      id,
      Object.freeze({
        ...entry,
        id,
        venue,
        programId,
      }),
    );
  }

  const accounts = new Map();
  const missing = new Map();
  const decodedCache = new Map();
  let lastAppliedSeq = 0;
  let updatesApplied = 0;
  let staleUpdatesIgnored = 0;

  for (const raw of replay.baseAccounts) {
    const address = String(raw.address).trim();
    if (accounts.has(address)) {
      throw new ReplayValidationError(`Duplicate address in baseAccounts: ${address}`);
    }
    const slot = toStrictBigInt(raw.slot, `baseAccounts[${address}].slot`, { min: 0n });
    const lamports = toStrictBigInt(raw.lamports ?? 0n, `baseAccounts[${address}].lamports`, { min: 0n });
    const owner = String(raw.owner).trim();
    const b64 = raw.dataBase64 !== undefined ? raw.dataBase64 : raw.data;
    const data = decodeStrictBase64(b64, `baseAccounts[${address}].dataBase64`);
    const dataSha256 = sha256Hex(data);
    if (raw.dataSha256 && raw.dataSha256 !== dataSha256) {
      throw new ReplayValidationError(
        `baseAccounts[${address}].dataSha256 mismatch`,
        "DATA_SHA256_MISMATCH",
      );
    }
    accounts.set(
      address,
      Object.freeze({
        address,
        slot,
        owner,
        lamports,
        executable: Boolean(raw.executable),
        data,
        dataSha256,
      }),
    );
  }

  for (const rawMiss of replay.baseMissing ?? []) {
    const address = String(rawMiss.address).trim();
    const slot =
      rawMiss.slot != null
        ? toStrictBigInt(rawMiss.slot, `baseMissing[${address}].slot`, { min: 0n })
        : 0n;
    if (!accounts.has(address)) {
      missing.set(address, slot);
    }
  }

  function applyUpdate(upd) {
    assertProtocolAllowed(upd.address, "update.address");
    assertProtocolAllowed(upd.owner, "update.owner");
    const address = String(upd.address).trim();
    const slot = toStrictBigInt(upd.slot, `update[${upd.seq}].slot`, { min: 0n });
    const existing = accounts.get(address);
    const existingMissingSlot = missing.get(address);
    const prevSlot = existing ? existing.slot : existingMissingSlot !== undefined ? existingMissingSlot : -1n;

    if (prevSlot > slot) {
      staleUpdatesIgnored += 1;
      lastAppliedSeq = Math.max(lastAppliedSeq, upd.seq);
      return { applied: false, reason: "STALE_SLOT_UPDATE_IGNORED" };
    }

    const b64 = upd.dataBase64 !== undefined ? upd.dataBase64 : upd.data;
    if (b64 === null || upd.owner === null) {
      accounts.delete(address);
      missing.set(address, slot);
      updatesApplied += 1;
      lastAppliedSeq = Math.max(lastAppliedSeq, upd.seq);
      return { applied: true, missing: true };
    }

    const owner = String(upd.owner).trim();
    const lamports = toStrictBigInt(upd.lamports ?? 0n, `update[${upd.seq}].lamports`, { min: 0n });
    const data = decodeStrictBase64(b64, `update[${upd.seq}].dataBase64`);
    const dataSha256 = sha256Hex(data);
    if (upd.dataSha256 && upd.dataSha256 !== dataSha256) {
      throw new ReplayValidationError(
        `update[${upd.seq}] (${address}) dataSha256 mismatch`,
        "DATA_SHA256_MISMATCH",
      );
    }

    missing.delete(address);
    accounts.set(
      address,
      Object.freeze({
        address,
        slot,
        owner,
        lamports,
        executable: Boolean(upd.executable),
        data,
        dataSha256,
      }),
    );
    updatesApplied += 1;
    lastAppliedSeq = Math.max(lastAppliedSeq, upd.seq);
    return { applied: true, missing: false };
  }

  const store = {
    replay,
    pools,
    getPool(poolId) {
      return pools.get(poolId) ?? null;
    },
    getAccount(address) {
      return accounts.get(address) ?? null;
    },
    isMissing(address) {
      return missing.has(address);
    },
    allAccounts() {
      return [...accounts.values()];
    },
    allAddresses() {
      return [...new Set([...accounts.keys(), ...missing.keys()])].sort(canonicalCompareStr);
    },
    getDecodedCached(address, decoderKey, decodeFn) {
      const acc = accounts.get(address);
      if (!acc) return null;
      const cacheKey = `${address}|${decoderKey}|${acc.owner}|${acc.dataSha256}`;
      if (decodedCache.has(cacheKey)) {
        return decodedCache.get(cacheKey);
      }
      const decoded = decodeFn(acc);
      decodedCache.set(cacheKey, decoded);
      return decoded;
    },
    applyUpdate,
    applyUpdatesThrough(maxSeq) {
      for (const upd of replay.updates) {
        if (upd.seq <= lastAppliedSeq) continue;
        if (upd.seq > maxSeq) break;
        applyUpdate(upd);
      }
    },
    exportEntriesForDigest(addresses = null) {
      const targetAddrs = addresses
        ? [...new Set(addresses.map(String))]
        : [...new Set([...accounts.keys(), ...missing.keys()])];
      return targetAddrs.map((addr) => {
        const acc = accounts.get(addr);
        if (acc) {
          return {
            address: acc.address,
            missing: false,
            slot: acc.slot,
            owner: acc.owner,
            lamports: acc.lamports,
            executable: acc.executable,
            data: acc.data,
            dataSha256: acc.dataSha256,
          };
        }
        return {
          address: addr,
          missing: true,
          slot: missing.has(addr) ? missing.get(addr) : null,
        };
      });
    },
    dependencyDigest(addresses = null) {
      return computeDependencyDigest(store, addresses);
    },
    stats() {
      return {
        poolCount: pools.size,
        accountCount: accounts.size,
        missingCount: missing.size,
        lastAppliedSeq,
        updatesApplied,
        staleUpdatesIgnored,
        decodedCacheEntries: decodedCache.size,
      };
    },
  };

  return store;
}

// -----------------------------------------------------------------------------
// Clean-Room Exact BigInt CLMM Swap Core (Shared by Orca Whirlpool & Raydium CLMM)
// -----------------------------------------------------------------------------

function computeClmmStepExactIn({
  sqrtPriceCurrent,
  sqrtPriceTarget,
  liquidity,
  amountRemaining,
  feeRatePpm,
  aToB,
}) {
  if (liquidity <= 0n || amountRemaining <= 0n) {
    return {
      sqrtPriceNext: sqrtPriceTarget,
      amountIn: 0n,
      amountOut: 0n,
      feeAmount: 0n,
      reachedTarget: true,
    };
  }
  const effectiveFee = feeRatePpm >= CLMM_MAX_FEE_RATE ? CLMM_MAX_FEE_RATE : feeRatePpm;
  const keepFee = CLMM_FEE_RATE_DENOMINATOR - effectiveFee;
  const amountRemainingLessFee = mulDivDown(amountRemaining, keepFee, CLMM_FEE_RATE_DENOMINATOR);

  if (aToB) {
    // Price decreases from sqrtPriceCurrent down to sqrtPriceTarget
    const maxAmountIn = mulDivUp(
      liquidity * (sqrtPriceCurrent - sqrtPriceTarget),
      Q64,
      sqrtPriceCurrent * sqrtPriceTarget,
    );
    if (amountRemainingLessFee >= maxAmountIn) {
      const feeAmount =
        effectiveFee === 0n ? 0n : mulDivUp(maxAmountIn, effectiveFee, keepFee);
      const amountOut = mulDivDown(liquidity, sqrtPriceCurrent - sqrtPriceTarget, Q64);
      return {
        sqrtPriceNext: sqrtPriceTarget,
        amountIn: maxAmountIn,
        amountOut,
        feeAmount,
        reachedTarget: true,
      };
    }
    const denom = (liquidity << 64n) + amountRemainingLessFee * sqrtPriceCurrent;
    let sqrtPriceNext = mulDivUp(liquidity << 64n, sqrtPriceCurrent, denom);
    if (sqrtPriceNext < sqrtPriceTarget) sqrtPriceNext = sqrtPriceTarget;
    if (sqrtPriceNext > sqrtPriceCurrent) sqrtPriceNext = sqrtPriceCurrent;
    const amountOut = mulDivDown(liquidity, sqrtPriceCurrent - sqrtPriceNext, Q64);
    return {
      sqrtPriceNext,
      amountIn: amountRemainingLessFee,
      amountOut,
      feeAmount: amountRemaining - amountRemainingLessFee,
      reachedTarget: false,
    };
  }

  // B -> A: price increases from sqrtPriceCurrent up to sqrtPriceTarget
  const maxAmountIn = mulDivUp(liquidity, sqrtPriceTarget - sqrtPriceCurrent, Q64);
  if (amountRemainingLessFee >= maxAmountIn) {
    const feeAmount =
      effectiveFee === 0n ? 0n : mulDivUp(maxAmountIn, effectiveFee, keepFee);
    const amountOut = mulDivDown(
      liquidity * (sqrtPriceTarget - sqrtPriceCurrent),
      Q64,
      sqrtPriceCurrent * sqrtPriceTarget,
    );
    return {
      sqrtPriceNext: sqrtPriceTarget,
      amountIn: maxAmountIn,
      amountOut,
      feeAmount,
      reachedTarget: true,
    };
  }
  const deltaSqrt = (amountRemainingLessFee << 64n) / liquidity;
  let sqrtPriceNext = sqrtPriceCurrent + deltaSqrt;
  if (sqrtPriceNext > sqrtPriceTarget) sqrtPriceNext = sqrtPriceTarget;
  const amountOut = mulDivDown(
    liquidity * (sqrtPriceNext - sqrtPriceCurrent),
    Q64,
    sqrtPriceCurrent * sqrtPriceNext,
  );
  return {
    sqrtPriceNext,
    amountIn: amountRemainingLessFee,
    amountOut,
    feeAmount: amountRemaining - amountRemainingLessFee,
    reachedTarget: false,
  };
}

// -----------------------------------------------------------------------------
// Clean-Room Venue Quoters (Orca Whirlpool, Raydium CLMM, Meteora DLMM)
// -----------------------------------------------------------------------------

function requireClockFromStore(store, dependencyAddresses) {
  const clockAddr = store.replay.clockAddress || SYSVAR_CLOCK_ADDRESS;
  const clockAcc = store.getAccount(clockAddr);
  if (!clockAcc || clockAcc.owner !== SYSVAR_OWNER_ID) {
    throw new ReplayValidationError(
      `SysvarClock account (${clockAddr}) missing or invalid owner`,
      "CLOCK_MISSING_OR_INVALID",
    );
  }
  dependencyAddresses.add(clockAddr);
  return store.getDecodedCached(clockAddr, "sysvar-clock", (acc) => decodeSysvarClock(acc.data));
}

function quoteOrcaWhirlpool(store, poolEntry, { inputMint, outputMint, effectiveAmountIn, dependencyAddresses }) {
  const poolAcc = store.getAccount(poolEntry.id);
  if (!poolAcc || poolAcc.owner !== ORCA_WHIRLPOOL_PROGRAM_ID) {
    throw new ReplayValidationError("Orca Whirlpool account missing or owner mismatch", "ORCA_POOL_MISSING");
  }
  dependencyAddresses.add(poolEntry.id);
  const pool = store.getDecodedCached(poolEntry.id, "orca-whirlpool", (acc) => decodeOrcaWhirlpool(acc.data));

  const aToB = inputMint === pool.tokenMintA && outputMint === pool.tokenMintB;
  const bToA = inputMint === pool.tokenMintB && outputMint === pool.tokenMintA;
  if (!aToB && !bToA) {
    throw new ReplayValidationError("Input/output mints do not match Orca Whirlpool", "MINT_PAIR_MISMATCH");
  }

  // Hydrate all Orca Fixed + DynamicTickArray accounts belonging to this whirlpool
  const tickArraysByStart = new Map();
  const arrayKindsTouched = new Set();
  for (const acc of store.allAccounts()) {
    if (acc.owner !== ORCA_WHIRLPOOL_PROGRAM_ID || acc.address === poolEntry.id) continue;
    if (acc.data.length < 8) continue;
    const disc = acc.data.subarray(0, 8);
    if (!disc.equals(ORCA_DISCRIMINATORS.TICK_ARRAY) && !disc.equals(ORCA_DISCRIMINATORS.DYNAMIC_TICK_ARRAY)) {
      continue;
    }
    const decoded = store.getDecodedCached(acc.address, `orca-ta:${pool.tickSpacing}`, (a) =>
      decodeOrcaTickArray(a.data, pool.tickSpacing),
    );
    if (decoded.whirlpool !== poolEntry.id) continue;
    tickArraysByStart.set(decoded.startTickIndex, { address: acc.address, ...decoded });
  }

  // Adaptive-Fee Oracle PDA + SysvarClock (NEVER Date.now()!)
  let clock = null;
  let oracle = null;
  let oracleAddress = null;
  let volRef = 0n;
  let tickGroupRef = 0;
  let adaptiveFeeApplied = false;

  if (pool.isAdaptiveFee) {
    clock = requireClockFromStore(store, dependencyAddresses);
    for (const acc of store.allAccounts()) {
      if (acc.owner !== ORCA_WHIRLPOOL_PROGRAM_ID || acc.data.length < 148) continue;
      if (!acc.data.subarray(0, 8).equals(ORCA_DISCRIMINATORS.ORACLE)) continue;
      const candidate = store.getDecodedCached(acc.address, "orca-oracle", (a) => decodeOrcaOracle(a.data));
      if (candidate.whirlpool === poolEntry.id) {
        oracle = candidate;
        oracleAddress = acc.address;
        break;
      }
    }
    if (!oracle) {
      throw new ReplayValidationError(
        "Adaptive-fee Orca Whirlpool requires hydrated Oracle PDA account",
        "ORCA_ORACLE_MISSING",
      );
    }
    dependencyAddresses.add(oracleAddress);
    if (clock.unixTimestamp < oracle.tradeEnableTimestamp) {
      throw new ReplayValidationError("Orca adaptive-fee pool trading not yet enabled at clock timestamp");
    }
    const c = oracle.adaptiveFeeConstants;
    const v = oracle.adaptiveFeeVariables;
    const currentGroup = floorDivInt(pool.tickCurrentIndex, c.tickGroupSize);
    const elapsed =
      clock.unixTimestamp > v.lastReferenceUpdateTimestamp
        ? clock.unixTimestamp - v.lastReferenceUpdateTimestamp
        : 0n;
    if (elapsed >= c.decayPeriod) {
      volRef = 0n;
      tickGroupRef = currentGroup;
    } else if (elapsed >= c.filterPeriod) {
      volRef = mulDivDown(v.volatilityAccumulator, c.reductionFactor, BASIS_POINT_MAX);
      tickGroupRef = currentGroup;
    } else {
      volRef = v.volatilityReference;
      tickGroupRef = v.tickGroupIndexReference;
    }
    adaptiveFeeApplied = true;
  }

  const ticksPerArray = ORCA_TICK_ARRAY_SIZE * pool.tickSpacing;
  const startOfTick = (tick) => floorDivInt(tick, ticksPerArray) * ticksPerArray;

  // Collect initialized ticks across directional tick arrays
  let curStart = startOfTick(pool.tickCurrentIndex);
  const directionalArrays = [];
  for (let hop = 0; hop < 8; hop++) {
    const arr = tickArraysByStart.get(curStart);
    if (!arr) break;
    directionalArrays.push(arr);
    dependencyAddresses.add(arr.address);
    curStart = aToB ? curStart - ticksPerArray : curStart + ticksPerArray;
  }
  if (directionalArrays.length === 0) {
    throw new ReplayValidationError("Current Orca TickArray missing from replay store", "ORCA_TICK_ARRAY_MISSING");
  }

  const allTicks = [];
  for (const arr of directionalArrays) {
    for (const t of arr.ticks.values()) {
      allTicks.push({ ...t, arrayKind: arr.kind, arrayAddress: arr.address, startTickIndex: arr.startTickIndex });
    }
  }
  allTicks.sort((a, b) => (aToB ? b.tickIndex - a.tickIndex : a.tickIndex - b.tickIndex));

  let amountRemaining = effectiveAmountIn;
  let totalAmountOut = 0n;
  let totalFeeAmount = 0n;
  let sqrtPriceCurrent = pool.sqrtPrice;
  let tickCurrent = pool.tickCurrentIndex;
  let liquidity = pool.liquidity;
  let ticksCrossed = 0;
  let maxAdaptiveFeeRate = 0n;
  const arraysTouched = [];
  const touchedAddressSet = new Set();

  const recordArrayTouch = (arr) => {
    if (!touchedAddressSet.has(arr.address)) {
      touchedAddressSet.add(arr.address);
      arrayKindsTouched.add(arr.kind);
      arraysTouched.push({ address: arr.address, kind: arr.kind, startTickIndex: arr.startTickIndex });
    }
  };
  recordArrayTouch(directionalArrays[0]);

  const computeEffectiveFeeRate = (activeTick) => {
    if (!oracle) return pool.feeRate;
    const c = oracle.adaptiveFeeConstants;
    const groupIdx = floorDivInt(activeTick, c.tickGroupSize);
    const deltaGroups = BigInt(Math.abs(groupIdx - tickGroupRef));
    let volAcc = volRef + deltaGroups * BASIS_POINT_MAX;
    if (volAcc > c.maxVolatilityAccumulator) volAcc = c.maxVolatilityAccumulator;
    const crossed = volAcc * BigInt(c.tickGroupSize);
    const adaptiveRate = mulDivUp(
      c.adaptiveFeeControlFactor * crossed,
      crossed,
      100_000n * BASIS_POINT_MAX * BASIS_POINT_MAX,
    );
    if (adaptiveRate > maxAdaptiveFeeRate) maxAdaptiveFeeRate = adaptiveRate;
    const total = pool.feeRate + adaptiveRate;
    return total > CLMM_MAX_FEE_RATE ? CLMM_MAX_FEE_RATE : total;
  };

  for (let guard = 0; guard < 256 && amountRemaining > 0n; guard++) {
    const nextTick = allTicks.find((t) => (aToB ? t.tickIndex <= tickCurrent : t.tickIndex > tickCurrent));
    if (!nextTick) {
      throw new ReplayValidationError(
        "Insufficient initialized Orca tick coverage to complete full-fill swap",
        "ORCA_INSUFFICIENT_TICK_COVERAGE",
      );
    }
    const targetSqrt = tickToSqrtPriceX64(nextTick.tickIndex);
    const stepFeeRate = computeEffectiveFeeRate(tickCurrent);
    const step = computeClmmStepExactIn({
      sqrtPriceCurrent,
      sqrtPriceTarget: targetSqrt,
      liquidity,
      amountRemaining,
      feeRatePpm: stepFeeRate,
      aToB,
    });

    amountRemaining -= step.amountIn + step.feeAmount;
    totalAmountOut += step.amountOut;
    totalFeeAmount += step.feeAmount;
    sqrtPriceCurrent = step.sqrtPriceNext;

    const ownerArr = tickArraysByStart.get(nextTick.startTickIndex);
    if (ownerArr) recordArrayTouch(ownerArr);

    if (step.reachedTarget && sqrtPriceCurrent === targetSqrt) {
      ticksCrossed += 1;
      liquidity = aToB ? liquidity - nextTick.liquidityNet : liquidity + nextTick.liquidityNet;
      if (liquidity < 0n) {
        throw new ReplayValidationError("Negative Orca liquidity after tick crossing", "ORCA_NEGATIVE_LIQUIDITY");
      }
      tickCurrent = aToB ? nextTick.tickIndex - 1 : nextTick.tickIndex;
    } else {
      break;
    }
  }

  if (amountRemaining > 0n) {
    throw new ReplayValidationError("Orca swap did not consume full input", "ORCA_PARTIAL_FILL");
  }

  return {
    poolAmountOut: totalAmountOut,
    feeAmount: totalFeeAmount,
    ticksOrBinsCrossed: ticksCrossed,
    arraysTouched,
    clock,
    meta: {
      aToB,
      adaptiveFeeApplied,
      oracleAddress,
      maxAdaptiveFeeRate: maxAdaptiveFeeRate.toString(),
      arrayKindsTouched: [...arrayKindsTouched].sort(canonicalCompareStr),
      finalTick: tickCurrent,
      finalSqrtPriceX64: sqrtPriceCurrent.toString(),
    },
  };
}

function quoteRaydiumClmm(store, poolEntry, { inputMint, outputMint, effectiveAmountIn, dependencyAddresses }) {
  const poolAcc = store.getAccount(poolEntry.id);
  if (!poolAcc || poolAcc.owner !== RAYDIUM_CLMM_PROGRAM_ID) {
    throw new ReplayValidationError("Raydium PoolState missing or owner mismatch", "RAYDIUM_POOL_MISSING");
  }
  dependencyAddresses.add(poolEntry.id);

  // Decode cached base poolState (frozen!) and ALWAYS deep-clone before quoting
  // so mutable dynamicFeeInfo updates can NEVER pollute subsequent quotes or flip A->B vs B->A!
  const cachedPoolState = store.getDecodedCached(poolEntry.id, "raydium-pool", (acc) =>
    decodeRaydiumPoolState(acc.data),
  );
  const poolState = cloneRaydiumPoolStateForQuote(cachedPoolState);

  if ((poolState.status & 16) !== 0) {
    throw new ReplayValidationError("Raydium pool swap disabled by status bit", "RAYDIUM_SWAP_DISABLED");
  }

  const zeroForOne = inputMint === poolState.tokenMint0 && outputMint === poolState.tokenMint1;
  const oneForZero = inputMint === poolState.tokenMint1 && outputMint === poolState.tokenMint0;
  if (!zeroForOne && !oneForZero) {
    throw new ReplayValidationError("Input/output mints do not match Raydium PoolState", "MINT_PAIR_MISMATCH");
  }

  const clock = requireClockFromStore(store, dependencyAddresses);

  const configAcc = store.getAccount(poolState.ammConfig);
  if (!configAcc || configAcc.owner !== RAYDIUM_CLMM_PROGRAM_ID) {
    throw new ReplayValidationError("Raydium AmmConfig account missing or invalid owner", "RAYDIUM_CONFIG_MISSING");
  }
  dependencyAddresses.add(poolState.ammConfig);
  const config = store.getDecodedCached(poolState.ammConfig, "raydium-config", (acc) =>
    decodeRaydiumAmmConfig(acc.data),
  );

  // Locate optional/required TickArrayBitmapExtension PDA belonging to this pool
  let bitmapExt = null;
  let bitmapExtAddress = null;
  const tickArraysByIndex = new Map();
  const ticksPerArray = RAYDIUM_TICK_ARRAY_SIZE * poolState.tickSpacing;

  for (const acc of store.allAccounts()) {
    if (acc.owner !== RAYDIUM_CLMM_PROGRAM_ID || acc.address === poolEntry.id || acc.address === poolState.ammConfig) {
      continue;
    }
    if (acc.data.length < 8) continue;
    const disc = acc.data.subarray(0, 8);
    if (disc.equals(RAYDIUM_DISCRIMINATORS.TICK_ARRAY_BITMAP_EXTENSION)) {
      const candidate = store.getDecodedCached(acc.address, "raydium-bitmap-ext", (a) =>
        decodeRaydiumBitmapExtension(a.data),
      );
      if (candidate.poolId === poolEntry.id) {
        bitmapExt = candidate;
        bitmapExtAddress = acc.address;
      }
    } else if (disc.equals(RAYDIUM_DISCRIMINATORS.TICK_ARRAY_STATE)) {
      const candidate = store.getDecodedCached(acc.address, `raydium-ta:${poolState.tickSpacing}`, (a) =>
        decodeRaydiumTickArray(a.data, poolState.tickSpacing),
      );
      if (candidate.poolId === poolEntry.id) {
        const arrayIndex = floorDivInt(candidate.startTickIndex, ticksPerArray);
        tickArraysByIndex.set(arrayIndex, { address: acc.address, arrayIndex, ...candidate });
      }
    }
  }
  if (bitmapExtAddress) {
    dependencyAddresses.add(bitmapExtAddress);
  }

  // Walk directional bitmap indices consulting PoolState.tickArrayBitmap + TickArrayBitmapExtension
  const startArrayIndex = floorDivInt(poolState.tickCurrent, ticksPerArray);
  let bitmapExtensionUsed = false;
  const directionalArrays = [];
  for (let stepIdx = 0; stepIdx < 16; stepIdx++) {
    const candidateIdx = zeroForOne ? startArrayIndex - stepIdx : startArrayIndex + stepIdx;
    const bitInfo = isRaydiumTickArrayInitializedInBitmaps(poolState, bitmapExt, candidateIdx);
    if (bitInfo.fromExtension && !bitmapExt) {
      throw new ReplayValidationError(
        `Tick array index ${candidateIdx} requires TickArrayBitmapExtension PDA which is missing`,
        "RAYDIUM_BITMAP_EXT_MISSING",
      );
    }
    if (!bitInfo.initialized) continue;
    if (bitInfo.fromExtension) bitmapExtensionUsed = true;
    const arr = tickArraysByIndex.get(candidateIdx);
    if (!arr) {
      throw new ReplayValidationError(
        `Raydium TickArrayState index=${candidateIdx} marked initialized in bitmap but missing from store`,
        "RAYDIUM_TICK_ARRAY_MISSING",
      );
    }
    directionalArrays.push(arr);
    dependencyAddresses.add(arr.address);
  }
  if (directionalArrays.length === 0) {
    throw new ReplayValidationError("No initialized directional Raydium tick arrays found", "RAYDIUM_NO_TICK_ARRAYS");
  }

  // Mutate ONLY the cloned dynamicFeeInfo during quoting (never cachedPoolState.dynamicFeeInfo!)
  const dfi = poolState.dynamicFeeInfo;
  if (dfi && dfi.enabled) {
    const elapsed =
      clock.unixTimestamp > dfi.lastUpdateTimestamp
        ? clock.unixTimestamp - dfi.lastUpdateTimestamp
        : 0n;
    if (elapsed >= dfi.decayPeriod) {
      dfi.volatilityReference = 0n;
      dfi.tickReference = poolState.tickCurrent;
    } else if (elapsed >= dfi.filterPeriod) {
      dfi.volatilityReference = mulDivDown(dfi.volatilityAccumulator, dfi.reductionFactor, BASIS_POINT_MAX);
      dfi.tickReference = poolState.tickCurrent;
    }
    dfi.lastUpdateTimestamp = clock.unixTimestamp;
  }

  const allTicks = [];
  for (const arr of directionalArrays) {
    for (const t of arr.ticks.values()) {
      allTicks.push({ ...t, arrayIndex: arr.arrayIndex, arrayAddress: arr.address, startTickIndex: arr.startTickIndex });
    }
  }
  allTicks.sort((a, b) => (zeroForOne ? b.tickIndex - a.tickIndex : a.tickIndex - b.tickIndex));

  let amountRemaining = effectiveAmountIn;
  let totalAmountOut = 0n;
  let totalFeeAmount = 0n;
  let sqrtPriceCurrent = poolState.sqrtPriceX64;
  let tickCurrent = poolState.tickCurrent;
  let liquidity = poolState.liquidity;
  let ticksCrossed = 0;
  const arraysTouched = [];
  const touchedSet = new Set();

  const recordTouch = (arr) => {
    if (!touchedSet.has(arr.address)) {
      touchedSet.add(arr.address);
      arraysTouched.push({ address: arr.address, arrayIndex: arr.arrayIndex, startTickIndex: arr.startTickIndex });
    }
  };
  recordTouch(directionalArrays[0]);

  const computeRaydiumStepFeeRate = (activeTick) => {
    let dynamicRate = 0n;
    if (dfi && dfi.enabled) {
      const deltaTicks = BigInt(Math.abs(activeTick - dfi.tickReference));
      let volAcc = dfi.volatilityReference + deltaTicks * BASIS_POINT_MAX;
      if (volAcc > dfi.maxVolatilityAccumulator) volAcc = dfi.maxVolatilityAccumulator;
      // Intentionally mutate cloned dfi.volatilityAccumulator just like live Raydium swapInternal
      dfi.volatilityAccumulator = volAcc;
      dynamicRate = mulDivUp(
        dfi.variableFeeControl * volAcc * volAcc,
        1n,
        100_000n * BASIS_POINT_MAX * BASIS_POINT_MAX,
      );
    }
    const total = config.tradeFeeRate + dynamicRate;
    return total > CLMM_MAX_FEE_RATE ? CLMM_MAX_FEE_RATE : total;
  };

  for (let guard = 0; guard < 256 && amountRemaining > 0n; guard++) {
    const nextTick = allTicks.find((t) => (zeroForOne ? t.tickIndex <= tickCurrent : t.tickIndex > tickCurrent));
    if (!nextTick) {
      throw new ReplayValidationError(
        "Insufficient Raydium tick coverage to complete full-fill swap",
        "RAYDIUM_INSUFFICIENT_TICK_COVERAGE",
      );
    }
    const targetSqrt = tickToSqrtPriceX64(nextTick.tickIndex);
    const stepFeeRate = computeRaydiumStepFeeRate(tickCurrent);
    const step = computeClmmStepExactIn({
      sqrtPriceCurrent,
      sqrtPriceTarget: targetSqrt,
      liquidity,
      amountRemaining,
      feeRatePpm: stepFeeRate,
      aToB: zeroForOne,
    });

    amountRemaining -= step.amountIn + step.feeAmount;
    totalAmountOut += step.amountOut;
    totalFeeAmount += step.feeAmount;
    sqrtPriceCurrent = step.sqrtPriceNext;

    const ownerArr = tickArraysByIndex.get(nextTick.arrayIndex);
    if (ownerArr) recordTouch(ownerArr);

    if (step.reachedTarget && sqrtPriceCurrent === targetSqrt) {
      ticksCrossed += 1;
      liquidity = zeroForOne ? liquidity - nextTick.liquidityNet : liquidity + nextTick.liquidityNet;
      if (liquidity < 0n) {
        throw new ReplayValidationError("Negative Raydium liquidity after tick crossing", "RAYDIUM_NEGATIVE_LIQUIDITY");
      }
      tickCurrent = zeroForOne ? nextTick.tickIndex - 1 : nextTick.tickIndex;
    } else {
      break;
    }
  }

  if (amountRemaining > 0n) {
    throw new ReplayValidationError("Raydium swap did not consume full input", "RAYDIUM_PARTIAL_FILL");
  }

  return {
    poolAmountOut: totalAmountOut,
    feeAmount: totalFeeAmount,
    ticksOrBinsCrossed: ticksCrossed,
    arraysTouched,
    clock,
    meta: {
      zeroForOne,
      bitmapExtensionUsed,
      bitmapExtensionAddress: bitmapExtAddress,
      mutatedClonedVolatilityAccumulator: dfi ? dfi.volatilityAccumulator.toString() : "0",
      cachedVolatilityAccumulatorUnchanged: cachedPoolState.dynamicFeeInfo.volatilityAccumulator.toString(),
      finalTick: tickCurrent,
      finalSqrtPriceX64: sqrtPriceCurrent.toString(),
    },
  };
}

function quoteMeteoraDlmm(
  store,
  poolEntry,
  { inputMint, outputMint, effectiveAmountIn, dependencyAddresses, rejectOppositeSideBinArrays = false },
) {
  const poolAcc = store.getAccount(poolEntry.id);
  if (!poolAcc || poolAcc.owner !== METEORA_DLMM_PROGRAM_ID) {
    throw new ReplayValidationError("Meteora LbPair missing or owner mismatch", "METEORA_LBPAIR_MISSING");
  }
  dependencyAddresses.add(poolEntry.id);

  const lbPair = store.getDecodedCached(poolEntry.id, "meteora-lbpair", (acc) =>
    decodeMeteoraLbPair(acc.data),
  );
  if (lbPair.status !== 0) {
    throw new ReplayValidationError("Meteora LbPair swap disabled", "METEORA_POOL_DISABLED");
  }

  const swapForY = inputMint === lbPair.tokenXMint && outputMint === lbPair.tokenYMint;
  const swapForX = inputMint === lbPair.tokenYMint && outputMint === lbPair.tokenXMint;
  if (!swapForY && !swapForX) {
    throw new ReplayValidationError("Input/output mints do not match Meteora LbPair", "MINT_PAIR_MISMATCH");
  }

  // Pin variable volatility fee strictly to SysvarClock.unixTimestamp (NEVER Date.now()!)
  const clock = requireClockFromStore(store, dependencyAddresses);

  const rawBinArrays = [];
  for (const acc of store.allAccounts()) {
    if (acc.owner !== METEORA_DLMM_PROGRAM_ID || acc.address === poolEntry.id) continue;
    if (acc.data.length < 48 || !acc.data.subarray(0, 8).equals(METEORA_DISCRIMINATORS.BIN_ARRAY)) continue;
    const decoded = store.getDecodedCached(acc.address, "meteora-bin-array", (a) => decodeMeteoraBinArray(a.data));
    if (decoded.lbPair !== poolEntry.id) continue;
    rawBinArrays.push({ address: acc.address, ...decoded });
  }

  // Strict directional filtering & traversal ordering (omits or rejects opposite-side arrays)
  const directionalArrays = orderDirectionalBinArrays(rawBinArrays, lbPair.activeId, swapForY, {
    rejectOppositeSide: rejectOppositeSideBinArrays,
  });
  if (directionalArrays.length === 0) {
    throw new ReplayValidationError("No directional Meteora bin arrays available", "METEORA_BIN_ARRAYS_EMPTY");
  }
  for (const arr of directionalArrays) {
    dependencyAddresses.add(arr.address);
  }

  const p = lbPair.parameters;
  const v = lbPair.vParameters;
  const binStepBig = BigInt(lbPair.binStep);
  const rawBaseFee = p.baseFactor * binStepBig * 10n * (10n ** p.baseFeePowerFactor);
  const baseFeeRate = rawBaseFee > METEORA_MAX_FEE_RATE ? METEORA_MAX_FEE_RATE : rawBaseFee;

  // Compute volatility reference strictly from SysvarClock.unixTimestamp (zero Date.now() calls)
  const elapsed =
    clock.unixTimestamp > v.lastUpdateTimestamp
      ? clock.unixTimestamp - v.lastUpdateTimestamp
      : 0n;
  let volRef;
  let idxRef;
  if (elapsed >= p.decayPeriod) {
    volRef = 0n;
    idxRef = lbPair.activeId;
  } else if (elapsed >= p.filterPeriod) {
    volRef = mulDivDown(v.volatilityAccumulator, p.reductionFactor, BASIS_POINT_MAX);
    idxRef = lbPair.activeId;
  } else {
    volRef = v.volatilityReference;
    idxRef = v.indexReference;
  }

  // Build ordered list of eligible bins from directional arrays only
  const orderedBins = [];
  for (const arr of directionalArrays) {
    const binsInArr = [...arr.bins.values()]
      .filter((b) => (swapForY ? b.binId <= lbPair.activeId && b.amountY > 0n : b.binId >= lbPair.activeId && b.amountX > 0n))
      .sort((a, b) => (swapForY ? b.binId - a.binId : a.binId - b.binId));
    for (const b of binsInArr) {
      orderedBins.push({ ...b, arrayIndex: arr.index, arrayAddress: arr.address });
    }
  }

  let amountRemaining = effectiveAmountIn;
  let totalAmountOut = 0n;
  let totalFeeAmount = 0n;
  let binsCrossed = 0;
  let maxVariableFeeRate = 0n;
  const arraysTouched = [];
  const touchedSet = new Set();

  for (const bin of orderedBins) {
    if (amountRemaining <= 0n) break;
    const deltaBins = BigInt(Math.abs(bin.binId - idxRef));
    let volAcc = volRef + deltaBins * BASIS_POINT_MAX;
    if (volAcc > p.maxVolatilityAccumulator) volAcc = p.maxVolatilityAccumulator;

    const vFactor = volAcc * binStepBig;
    const variableFeeRate = mulDivUp(vFactor * vFactor, p.variableFeeControl, METEORA_VARIABLE_FEE_SCALE);
    if (variableFeeRate > maxVariableFeeRate) maxVariableFeeRate = variableFeeRate;
    const totalFeeRate =
      baseFeeRate + variableFeeRate > METEORA_MAX_FEE_RATE
        ? METEORA_MAX_FEE_RATE
        : baseFeeRate + variableFeeRate;

    if (!touchedSet.has(bin.arrayAddress)) {
      touchedSet.add(bin.arrayAddress);
      arraysTouched.push({ address: bin.arrayAddress, index: bin.arrayIndex });
    }

    const keepFee = METEORA_FEE_PRECISION - totalFeeRate;
    const maxInNet = swapForY
      ? mulDivUp(bin.amountY, Q64, bin.priceX64)
      : mulDivUp(bin.amountX, bin.priceX64, Q64);
    const maxFee = totalFeeRate === 0n ? 0n : mulDivUp(maxInNet, totalFeeRate, keepFee);
    const maxInGross = maxInNet + maxFee;

    if (amountRemaining >= maxInGross) {
      amountRemaining -= maxInGross;
      totalFeeAmount += maxFee;
      totalAmountOut += swapForY ? bin.amountY : bin.amountX;
      binsCrossed += 1;
    } else {
      const fee = mulDivUp(amountRemaining, totalFeeRate, METEORA_FEE_PRECISION);
      const inNet = amountRemaining - fee;
      let out = swapForY
        ? mulDivDown(inNet, bin.priceX64, Q64)
        : mulDivDown(inNet, Q64, bin.priceX64);
      const avail = swapForY ? bin.amountY : bin.amountX;
      if (out > avail) out = avail;
      totalFeeAmount += fee;
      totalAmountOut += out;
      amountRemaining = 0n;
      binsCrossed += 1;
      break;
    }
  }

  if (amountRemaining > 0n) {
    throw new ReplayValidationError(
      "Insufficient directional Meteora bin liquidity to complete full-fill swap",
      "METEORA_INSUFFICIENT_LIQUIDITY",
    );
  }

  const omittedOppositeIndices = rawBinArrays
    .map((a) => a.index)
    .filter((idx) => (swapForY ? idx > binIdToBinArrayIndex(lbPair.activeId) : idx < binIdToBinArrayIndex(lbPair.activeId)))
    .sort((a, b) => a - b);

  return {
    poolAmountOut: totalAmountOut,
    feeAmount: totalFeeAmount,
    ticksOrBinsCrossed: binsCrossed,
    arraysTouched,
    clock,
    meta: {
      swapForY,
      activeBinId: lbPair.activeId,
      activeArrayIndex: binIdToBinArrayIndex(lbPair.activeId),
      directionalArrayIndices: directionalArrays.map((a) => a.index),
      omittedOppositeArrayIndices: omittedOppositeIndices,
      baseFeeRate: baseFeeRate.toString(),
      maxVariableFeeRate: maxVariableFeeRate.toString(),
      clockElapsedSec: elapsed.toString(),
      clockPinnedUnixTimestamp: clock.unixTimestamp.toString(),
    },
  };
}

// -----------------------------------------------------------------------------
// Unified Offline Pool Quoter (With Token-2022 Epoch-Aware Transfer Fees)
// -----------------------------------------------------------------------------

export function quotePoolFromStore(
  store,
  { poolId, inputMint, outputMint, amountIn, rejectOppositeSideBinArrays = false },
) {
  assertProtocolAllowed(poolId, "quote.poolId");
  assertProtocolAllowed(inputMint, "quote.inputMint");
  assertProtocolAllowed(outputMint, "quote.outputMint");

  const poolEntry = store.getPool(poolId);
  if (!poolEntry) {
    throw new ReplayValidationError(`Pool ${poolId} not found in replay poolCatalog`, "POOL_NOT_FOUND");
  }
  if (inputMint === outputMint) {
    throw new ReplayValidationError("inputMint and outputMint must differ", "SAME_MINT");
  }
  const grossIn = toStrictBigInt(amountIn, "amountIn", { min: 1n });
  const dependencyAddresses = new Set([poolEntry.id, inputMint, outputMint]);

  const inputMintAcc = store.getAccount(inputMint);
  const outputMintAcc = store.getAccount(outputMint);
  if (!inputMintAcc || !outputMintAcc) {
    throw new ReplayValidationError("Input or output mint account missing from replay store", "MINT_MISSING");
  }
  const decodedInputMint = store.getDecodedCached(inputMint, "spl-mint", (acc) =>
    decodeSplMint(acc.data, acc.owner),
  );
  const decodedOutputMint = store.getDecodedCached(outputMint, "spl-mint", (acc) =>
    decodeSplMint(acc.data, acc.owner),
  );

  let clock = null;
  let inputFeeCalc = {
    activeTier: "none",
    appliedEpoch: null,
    basisPoints: 0n,
    maximumFee: 0n,
    fee: 0n,
    postFeeAmount: grossIn,
  };
  if (decodedInputMint.transferFeeConfig || decodedOutputMint.transferFeeConfig) {
    clock = requireClockFromStore(store, dependencyAddresses);
  }
  if (decodedInputMint.transferFeeConfig) {
    inputFeeCalc = calculateToken2022TransferFee(decodedInputMint.transferFeeConfig, clock.epoch, grossIn);
  }
  if (inputFeeCalc.postFeeAmount <= 0n) {
    throw new ReplayValidationError(
      "Input amount exhausted by Token-2022 transfer fee",
      "INPUT_EXHAUSTED_BY_TRANSFER_FEE",
    );
  }

  let venueResult;
  if (poolEntry.venue === "orca_whirlpool") {
    venueResult = quoteOrcaWhirlpool(store, poolEntry, {
      inputMint,
      outputMint,
      effectiveAmountIn: inputFeeCalc.postFeeAmount,
      dependencyAddresses,
    });
  } else if (poolEntry.venue === "raydium_clmm") {
    venueResult = quoteRaydiumClmm(store, poolEntry, {
      inputMint,
      outputMint,
      effectiveAmountIn: inputFeeCalc.postFeeAmount,
      dependencyAddresses,
    });
  } else if (poolEntry.venue === "meteora_dlmm") {
    venueResult = quoteMeteoraDlmm(store, poolEntry, {
      inputMint,
      outputMint,
      effectiveAmountIn: inputFeeCalc.postFeeAmount,
      dependencyAddresses,
      rejectOppositeSideBinArrays,
    });
  } else {
    throw new ReplayValidationError(`Unsupported venue: ${poolEntry.venue}`, "UNSUPPORTED_VENUE");
  }

  const effectiveClock = venueResult.clock || clock;
  let outputFeeCalc = {
    activeTier: "none",
    appliedEpoch: null,
    basisPoints: 0n,
    maximumFee: 0n,
    fee: 0n,
    postFeeAmount: venueResult.poolAmountOut,
  };
  if (decodedOutputMint.transferFeeConfig) {
    outputFeeCalc = calculateToken2022TransferFee(
      decodedOutputMint.transferFeeConfig,
      effectiveClock.epoch,
      venueResult.poolAmountOut,
    );
  }
  if (outputFeeCalc.postFeeAmount <= 0n) {
    throw new ReplayValidationError("Net output after transfer fee is zero", "ZERO_NET_OUTPUT");
  }

  const sortedDeps = [...dependencyAddresses].sort(canonicalCompareStr);
  const dependencyDigest = store.dependencyDigest(sortedDeps);

  return {
    ok: true,
    venue: poolEntry.venue,
    poolId: poolEntry.id,
    inputMint,
    outputMint,
    amountIn: grossIn,
    effectiveAmountIn: inputFeeCalc.postFeeAmount,
    poolAmountOut: venueResult.poolAmountOut,
    amountOut: outputFeeCalc.postFeeAmount,
    feeAmount: venueResult.feeAmount,
    inputTransferFee: inputFeeCalc.fee,
    outputTransferFee: outputFeeCalc.fee,
    inputTransferFeeTier: inputFeeCalc.activeTier,
    outputTransferFeeTier: outputFeeCalc.activeTier,
    clockSlot: effectiveClock ? effectiveClock.slot : null,
    clockEpoch: effectiveClock ? effectiveClock.epoch : null,
    clockUnixTimestamp: effectiveClock ? effectiveClock.unixTimestamp : null,
    ticksOrBinsCrossed: venueResult.ticksOrBinsCrossed,
    arraysTouched: venueResult.arraysTouched,
    dependencyAddresses: sortedDeps,
    dependencyDigest,
    meta: venueResult.meta,
  };
}

// -----------------------------------------------------------------------------
// Offline Account-Delta Replay Verifier & Golden Fixture Parity Harness
// -----------------------------------------------------------------------------

function evaluateReplayPass(replay, checkpoints) {
  const store = createAccountReplayStore(replay);
  const baseDependencyDigest = store.dependencyDigest();

  const sortedCheckpoints = [...checkpoints].sort((a, b) => (a.afterSeq ?? 0) - (b.afterSeq ?? 0));
  const results = [];

  for (const cp of sortedCheckpoints) {
    const afterSeq = cp.afterSeq ?? 0;
    if (afterSeq > 0) {
      store.applyUpdatesThrough(afterSeq);
    }
    const storeDigest = store.dependencyDigest();
    const quoteResults = [];
    for (const q of cp.quotes ?? []) {
      const qr = quotePoolFromStore(store, {
        poolId: q.poolId,
        inputMint: q.inputMint,
        outputMint: q.outputMint,
        amountIn: q.amountIn,
        rejectOppositeSideBinArrays: Boolean(q.rejectOppositeSideBinArrays),
      });
      quoteResults.push({ query: q, quote: qr });
    }
    results.push({
      id: cp.id ?? `seq_${afterSeq}`,
      afterSeq,
      storeDigest,
      expectedStoreDigest: cp.expectedStoreDigest ?? null,
      quotes: quoteResults,
    });
  }

  // Drain any trailing updates so finalDependencyDigest covers the full replay stream
  const maxSeq = replay.updates.length ? replay.updates[replay.updates.length - 1].seq : 0;
  if (maxSeq > 0) {
    store.applyUpdatesThrough(maxSeq);
  }
  const finalDependencyDigest = store.dependencyDigest();

  return {
    baseDependencyDigest,
    finalDependencyDigest,
    stats: store.stats(),
    checkpoints: results,
  };
}

/**
 * Deterministically replays a `schemaVersion: 1` account snapshot + ordered account-delta stream
 * across `repetitions` independent offline runs and proves:
 *   - 0 output mismatches (across runs AND against every ground-truth `expectedAmountOut`)
 *   - 0 dependency-digest mismatches (across runs AND against `baseDependencyDigest` / `finalDependencyDigest` / checkpoint digests)
 */
export function replayAccountDeltas(replay, checkpoints = null, { repetitions = 2 } = {}) {
  validateReplaySchema(replay);
  if (!Number.isInteger(repetitions) || repetitions < 1 || repetitions > 20) {
    throw new RangeError("repetitions must be an integer between 1 and 20");
  }

  const effectiveCheckpoints = Array.isArray(checkpoints)
    ? checkpoints
    : Array.isArray(replay.checkpoints)
      ? replay.checkpoints
      : [];

  const passes = [];
  for (let r = 0; r < repetitions; r++) {
    passes.push(evaluateReplayPass(replay, effectiveCheckpoints));
  }

  const baseline = passes[0];
  let quotesEvaluated = 0;
  let exactAmountMatches = 0;
  let outputMismatches = 0;
  let dependencyDigestMatches = 0;
  let dependencyDigestMismatches = 0;
  const failures = [];

  // Check declared top-level base & final digests if present
  if (replay.baseDependencyDigest) {
    if (baseline.baseDependencyDigest === replay.baseDependencyDigest) {
      dependencyDigestMatches += 1;
    } else {
      dependencyDigestMismatches += 1;
      failures.push(
        `baseDependencyDigest mismatch: expected ${replay.baseDependencyDigest}, got ${baseline.baseDependencyDigest}`,
      );
    }
  }
  if (replay.finalDependencyDigest) {
    if (baseline.finalDependencyDigest === replay.finalDependencyDigest) {
      dependencyDigestMatches += 1;
    } else {
      dependencyDigestMismatches += 1;
      failures.push(
        `finalDependencyDigest mismatch: expected ${replay.finalDependencyDigest}, got ${baseline.finalDependencyDigest}`,
      );
    }
  }

  // Verify checkpoint expectations on baseline + cross-run determinism across all repetitions
  for (let c = 0; c < baseline.checkpoints.length; c++) {
    const baseCp = baseline.checkpoints[c];
    if (baseCp.expectedStoreDigest) {
      if (baseCp.storeDigest === baseCp.expectedStoreDigest) {
        dependencyDigestMatches += 1;
      } else {
        dependencyDigestMismatches += 1;
        failures.push(
          `checkpoint[${baseCp.id}] storeDigest mismatch: expected ${baseCp.expectedStoreDigest}, got ${baseCp.storeDigest}`,
        );
      }
    }

    for (let qi = 0; qi < baseCp.quotes.length; qi++) {
      const { query, quote } = baseCp.quotes[qi];
      quotesEvaluated += 1;

      if (query.expectedAmountOut !== undefined && query.expectedAmountOut !== null) {
        const expectedOut = toStrictBigInt(query.expectedAmountOut, "expectedAmountOut", { min: 0n });
        if (quote.amountOut === expectedOut) {
          exactAmountMatches += 1;
        } else {
          outputMismatches += 1;
          failures.push(
            `checkpoint[${baseCp.id}].quote[${query.id ?? qi}] amountOut mismatch: expected ${expectedOut}, got ${quote.amountOut}`,
          );
        }
      } else {
        exactAmountMatches += 1;
      }

      if (query.expectedInputTransferFee !== undefined && query.expectedInputTransferFee !== null) {
        const expInFee = toStrictBigInt(query.expectedInputTransferFee, "expectedInputTransferFee", { min: 0n });
        if (quote.inputTransferFee !== expInFee) {
          outputMismatches += 1;
          failures.push(
            `checkpoint[${baseCp.id}].quote[${query.id ?? qi}] inputTransferFee mismatch: expected ${expInFee}, got ${quote.inputTransferFee}`,
          );
        }
      }

      if (query.expectedOutputTransferFee !== undefined && query.expectedOutputTransferFee !== null) {
        const expOutFee = toStrictBigInt(query.expectedOutputTransferFee, "expectedOutputTransferFee", { min: 0n });
        if (quote.outputTransferFee !== expOutFee) {
          outputMismatches += 1;
          failures.push(
            `checkpoint[${baseCp.id}].quote[${query.id ?? qi}] outputTransferFee mismatch: expected ${expOutFee}, got ${quote.outputTransferFee}`,
          );
        }
      }

      if (query.expectedDependencyDigest) {
        if (quote.dependencyDigest === query.expectedDependencyDigest) {
          dependencyDigestMatches += 1;
        } else {
          dependencyDigestMismatches += 1;
          failures.push(
            `checkpoint[${baseCp.id}].quote[${query.id ?? qi}] dependencyDigest mismatch: expected ${query.expectedDependencyDigest}, got ${quote.dependencyDigest}`,
          );
        }
      }
    }
  }

  // Compare every subsequent repetition against baseline bit-for-bit
  for (let r = 1; r < passes.length; r++) {
    const run = passes[r];
    if (run.baseDependencyDigest !== baseline.baseDependencyDigest) {
      dependencyDigestMismatches += 1;
      failures.push(`run[${r}] baseDependencyDigest diverged from run[0]`);
    } else {
      dependencyDigestMatches += 1;
    }
    if (run.finalDependencyDigest !== baseline.finalDependencyDigest) {
      dependencyDigestMismatches += 1;
      failures.push(`run[${r}] finalDependencyDigest diverged from run[0]`);
    } else {
      dependencyDigestMatches += 1;
    }

    for (let c = 0; c < baseline.checkpoints.length; c++) {
      const baseCp = baseline.checkpoints[c];
      const runCp = run.checkpoints[c];
      if (runCp.storeDigest !== baseCp.storeDigest) {
        dependencyDigestMismatches += 1;
        failures.push(`run[${r}] checkpoint[${baseCp.id}] storeDigest diverged`);
      } else {
        dependencyDigestMatches += 1;
      }

      for (let qi = 0; qi < baseCp.quotes.length; qi++) {
        const bq = baseCp.quotes[qi].quote;
        const rq = runCp.quotes[qi].quote;
        if (
          rq.amountOut !== bq.amountOut ||
          rq.feeAmount !== bq.feeAmount ||
          rq.inputTransferFee !== bq.inputTransferFee ||
          rq.outputTransferFee !== bq.outputTransferFee
        ) {
          outputMismatches += 1;
          failures.push(`run[${r}] checkpoint[${baseCp.id}].quote[${qi}] output diverged from run[0]`);
        }
        if (rq.dependencyDigest !== bq.dependencyDigest) {
          dependencyDigestMismatches += 1;
          failures.push(`run[${r}] checkpoint[${baseCp.id}].quote[${qi}] dependencyDigest diverged from run[0]`);
        } else {
          dependencyDigestMatches += 1;
        }
      }
    }
  }

  return {
    ok: outputMismatches === 0 && dependencyDigestMismatches === 0 && failures.length === 0,
    schemaVersion: REPLAY_SCHEMA_VERSION,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    repetitions,
    updatesApplied: baseline.stats.updatesApplied,
    staleUpdatesIgnored: baseline.stats.staleUpdatesIgnored,
    quotesEvaluated,
    exactAmountMatches,
    outputMismatches,
    dependencyDigestMatches,
    dependencyDigestMismatches,
    baseDependencyDigest: baseline.baseDependencyDigest,
    finalDependencyDigest: baseline.finalDependencyDigest,
    checkpoints: baseline.checkpoints,
    failures,
  };
}

/**
 * Verifies a complete Golden Multi-Tick & Multi-Bin Parity Fixture bundle
 * (all 4 real-world Solana quoting traps: Orca Whirlpool DynamicTickArray+Oracle,
 * Raydium CLMM BitmapExtension+dynamicFeeInfo immutability, Meteora DLMM directional
 * bin-array ordering+Clock-pinned variable fees, Token-2022 epoch-boundary transfer fees).
 */
export function verifyGoldenReplayFixture(
  fixtureOrPath = DEFAULT_GOLDEN_FIXTURE_PATH,
  { repetitions = 3 } = {},
) {
  let fixture;
  if (typeof fixtureOrPath === "string") {
    const raw = fs.readFileSync(fixtureOrPath, "utf8");
    fixture = JSON.parse(raw);
  } else if (fixtureOrPath && typeof fixtureOrPath === "object") {
    fixture = fixtureOrPath;
  } else {
    throw new TypeError("verifyGoldenReplayFixture expects a file path or parsed fixture object");
  }

  if (fixture.schema !== GOLDEN_FIXTURE_SCHEMA || fixture.schemaVersion !== REPLAY_SCHEMA_VERSION) {
    throw new ReplayValidationError(
      `Unsupported golden fixture schema: ${String(fixture.schema)} v${String(fixture.schemaVersion)}`,
    );
  }
  if (!Array.isArray(fixture.scenarios) || fixture.scenarios.length === 0) {
    throw new ReplayValidationError("Golden fixture must contain a non-empty scenarios array");
  }
  assertNoSecretsOrUrls(fixture, "goldenFixture");

  const scenarioReports = [];
  let totalQuotesEvaluated = 0;
  let totalOutputMismatches = 0;
  let totalDependencyDigestMismatches = 0;
  let totalOrderInvarianceMismatches = 0;
  const failures = [];

  for (const scenario of fixture.scenarios) {
    const report = replayAccountDeltas(scenario.replay, scenario.checkpoints, { repetitions });
    totalQuotesEvaluated += report.quotesEvaluated;
    totalOutputMismatches += report.outputMismatches;
    totalDependencyDigestMismatches += report.dependencyDigestMismatches;
    for (const f of report.failures) {
      failures.push(`[${scenario.id}] ${f}`);
    }

    // Raydium order-invariance proof: quote A->B then B->A vs B->A then A->B on shared decoded cache
    let orderInvarianceChecked = false;
    let orderInvarianceOk = true;
    if (scenario.verifyBidirectionalOrderInvariance) {
      orderInvarianceChecked = true;
      for (const cp of scenario.checkpoints ?? []) {
        const raydiumQuotes = (cp.quotes ?? []).filter((q) => q.direction === "aToB" || q.direction === "bToA");
        const qAtoB = raydiumQuotes.find((q) => q.direction === "aToB");
        const qBtoA = raydiumQuotes.find((q) => q.direction === "bToA");
        if (!qAtoB || !qBtoA) continue;

        const storeAB = createAccountReplayStore(scenario.replay);
        const storeBA = createAccountReplayStore(scenario.replay);
        if ((cp.afterSeq ?? 0) > 0) {
          storeAB.applyUpdatesThrough(cp.afterSeq);
          storeBA.applyUpdatesThrough(cp.afterSeq);
        }

        const resAB_first = quotePoolFromStore(storeAB, qAtoB);
        const resAB_second = quotePoolFromStore(storeAB, qBtoA);

        const resBA_first = quotePoolFromStore(storeBA, qBtoA);
        const resBA_second = quotePoolFromStore(storeBA, qAtoB);

        if (
          resAB_first.amountOut !== resBA_second.amountOut ||
          resAB_second.amountOut !== resBA_first.amountOut ||
          resAB_first.feeAmount !== resBA_second.feeAmount ||
          resAB_second.feeAmount !== resBA_first.feeAmount
        ) {
          orderInvarianceOk = false;
          totalOrderInvarianceMismatches += 1;
          failures.push(
            `[${scenario.id}][${cp.id}] Raydium quoting order A->B vs B->A diverged (cached dynamicFeeInfo mutation leak!)`,
          );
        }
      }
    }

    scenarioReports.push({
      id: scenario.id,
      trap: scenario.trap,
      ok: report.ok && orderInvarianceOk,
      quotesEvaluated: report.quotesEvaluated,
      outputMismatches: report.outputMismatches,
      dependencyDigestMismatches: report.dependencyDigestMismatches,
      baseDependencyDigest: report.baseDependencyDigest,
      finalDependencyDigest: report.finalDependencyDigest,
      orderInvarianceChecked,
      orderInvarianceOk,
      checkpoints: report.checkpoints,
    });
  }

  return {
    ok:
      totalOutputMismatches === 0 &&
      totalDependencyDigestMismatches === 0 &&
      totalOrderInvarianceMismatches === 0 &&
      failures.length === 0,
    schema: fixture.schema,
    schemaVersion: fixture.schemaVersion,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    repetitions,
    scenariosVerified: scenarioReports.length,
    totalQuotesEvaluated,
    totalOutputMismatches,
    totalDependencyDigestMismatches,
    totalOrderInvarianceMismatches,
    scenarioReports,
    failures,
  };
}

// -----------------------------------------------------------------------------
// Replay Artifact Persistence & Read-Only Snapshot Recording Helper
// -----------------------------------------------------------------------------

/**
 * Atomically persists a validated, Drift-free, zero-secret `schemaVersion: 1` replay JSON
 * strictly under `state/paper/sol_jito_bot/replays/` (refusing `state/mainnet/*` and path traversal).
 */
export function writeReplayArtifact(
  targetPath,
  replay,
  { baseDir = DEFAULT_REPLAY_DIR, env = process.env } = {},
) {
  enforceDisarmedMode(env);
  validateReplaySchema(replay);
  const safePath = resolveSafeReplayPath(targetPath, { baseDir });

  // Verify base & final digests before persisting
  const store = createAccountReplayStore(replay);
  const computedBaseDigest = store.dependencyDigest();
  if (replay.updates.length > 0) {
    store.applyUpdatesThrough(replay.updates[replay.updates.length - 1].seq);
  }
  const computedFinalDigest = store.dependencyDigest();

  if (replay.baseDependencyDigest && replay.baseDependencyDigest !== computedBaseDigest) {
    throw new ReplayValidationError(
      `Replay baseDependencyDigest mismatch before write: declared ${replay.baseDependencyDigest}, computed ${computedBaseDigest}`,
      "DEPENDENCY_DIGEST_MISMATCH",
    );
  }
  if (replay.finalDependencyDigest && replay.finalDependencyDigest !== computedFinalDigest) {
    throw new ReplayValidationError(
      `Replay finalDependencyDigest mismatch before write: declared ${replay.finalDependencyDigest}, computed ${computedFinalDigest}`,
      "DEPENDENCY_DIGEST_MISMATCH",
    );
  }

  const normalizedPayload = {
    ...replay,
    schema: REPLAY_SCHEMA,
    schemaVersion: REPLAY_SCHEMA_VERSION,
    liveBroadcastCapable: false,
    truncated: false,
    baseDependencyDigest: computedBaseDigest,
    finalDependencyDigest: computedFinalDigest,
  };

  assertNoSecretsOrUrls(normalizedPayload, "writeReplayArtifact");
  atomicWriteJson(safePath, normalizedPayload, 2);

  return {
    path: safePath,
    baseDependencyDigest: normalizedPayload.baseDependencyDigest,
    finalDependencyDigest: normalizedPayload.finalDependencyDigest,
    baseAccountCount: normalizedPayload.baseAccounts.length,
    updatesCount: normalizedPayload.updates.length,
  };
}

/**
 * Reads and validates a persisted replay artifact from disk.
 */
export function readReplayArtifact(filePath) {
  const raw = fs.readFileSync(filePath, "utf8");
  const parsed = JSON.parse(raw);
  validateReplaySchema(parsed);
  return parsed;
}

/**
 * Helper to build a sanitized account record object for `schemaVersion: 1` replays.
 */
export function makeReplayAccountRecord({
  address,
  slot,
  owner,
  lamports = 2_039_280n,
  executable = false,
  data,
}) {
  assertProtocolAllowed(address, "makeReplayAccountRecord.address");
  assertProtocolAllowed(owner, "makeReplayAccountRecord.owner");
  const buf = Buffer.isBuffer(data) ? data : decodeStrictBase64(data, "data");
  return {
    address: String(address),
    slot: toStrictBigInt(slot, "slot", { min: 0n }).toString(),
    owner: String(owner),
    lamports: toStrictBigInt(lamports, "lamports", { min: 0n }).toString(),
    executable: Boolean(executable),
    dataBase64: buf.toString("base64"),
    dataSha256: sha256Hex(buf),
  };
}

/**
 * Helper to build an ordered account-delta update entry for `schemaVersion: 1` replays.
 */
export function makeReplayUpdateRecord({
  seq,
  elapsedMs,
  address,
  slot,
  owner = null,
  lamports = 0n,
  executable = false,
  data = null,
}) {
  assertProtocolAllowed(address, "makeReplayUpdateRecord.address");
  if (owner !== null) assertProtocolAllowed(owner, "makeReplayUpdateRecord.owner");
  if (!Number.isSafeInteger(seq) || seq < 1) {
    throw new RangeError("update seq must be an integer >= 1");
  }
  if (!Number.isSafeInteger(elapsedMs) || elapsedMs < 0) {
    throw new RangeError("update elapsedMs must be an integer >= 0");
  }
  const slotStr = toStrictBigInt(slot, "update.slot", { min: 0n }).toString();
  if (data === null || owner === null) {
    return {
      seq,
      elapsedMs,
      address: String(address),
      slot: slotStr,
      owner: null,
      lamports: "0",
      executable: false,
      dataBase64: null,
      dataSha256: null,
    };
  }
  const buf = Buffer.isBuffer(data) ? data : decodeStrictBase64(data, "update.data");
  return {
    seq,
    elapsedMs,
    address: String(address),
    slot: slotStr,
    owner: String(owner),
    lamports: toStrictBigInt(lamports, "update.lamports", { min: 0n }).toString(),
    executable: Boolean(executable),
    dataBase64: buf.toString("base64"),
    dataSha256: sha256Hex(buf),
  };
}
