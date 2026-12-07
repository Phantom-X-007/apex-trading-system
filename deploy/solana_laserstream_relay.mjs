#!/usr/bin/env node
/**
 * APEX Wave 27 — PR 5: Dedicated Read-Only Solana LaserStream / Yellowstone Decoding Relay
 * (Pure Lane A, `deploy/`, zero external npm dependencies, pure Node 22 ESM, zero ts-node overhead).
 *
 * Architectural goals:
 *   1. Single shared account-state cache (`SharedAccountStateCache`) eliminating 3x worker duplication:
 *      - Computes and caches `dataSha256` ONCE on write (never re-hashing unchanged buffers on read or
 *        slot-only metadata refreshes).
 *      - Assigns compact globally monotonic `versionId` (`BigInt`) per accepted account update plus
 *        `contentVersionId` (`BigInt`) per content/owner mutation.
 *      - Strictly enforces monotonic slot ordering per account (never regresses an account to an older slot).
 *      - Tracks chain slot-liveness heartbeat (`checkSlotLiveness`) separately from host wall-clock receipt time.
 *   2. Fail-closed safety & zero-trust invariants:
 *      - Strictly disarmed read-only (`LIVE_BROADCAST_CAPABLE = false`; refuses any non-"0" arming flag).
 *      - Strictly drops Drift (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH` / `drift*`) fail-closed.
 *      - Strict secret redaction on all URLs, gRPC `x-token`/API keys, Bearer tokens, keypairs, and hex/base58 keys.
 *      - Fail-closed `GLOBAL_HALT` shutdown (`<root>/state/paper/GLOBAL_HALT` and optional local `HALT`).
 *   3. Dual-bot fan-out from one decoded stream:
 *      - `sol_jito_bot/`: ordered decoded CLMM/DLMM/CLOB/LST/lending account deltas + shared snapshot reads.
 *      - `meme_jito_bot/`: exact schema-compatible `feed.jsonl` frames via atomic append + fsync.
 *   4. Bounded queue coalescing/backpressure metrics and injectable transport so live LaserStream /
 *      Yellowstone streaming and deterministic offline replays share the exact same hot path.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import http2 from "node:http2";
import net from "node:net";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  atomicWriteFileSync,
  probeFile,
  redactUrl as fleetRedactUrl,
  scrubDeep as fleetScrubDeep,
  scrubSecrets as fleetScrubSecrets,
} from "./fleet_supervisor.mjs";
import {
  BlockedProtocolError,
  DEFAULT_MAX_SLOT_LAG,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  ReadOnlyRpcError,
  assertReadOnlyRpcMethod,
  enforceDisarmedMode,
  isBlockedProtocol,
  redactUrl as solRedactUrl,
  serializeJsonSafe,
  toStrictBigInt,
} from "../sol_jito_bot/sol_rpc_safety.mjs";
import {
  assertDisarmed as assertMemeDisarmed,
  availableBy,
  counter,
  jsonExact,
  normalizeEventFrame,
  parseFeedJson,
  scrubSecrets as memeScrubSecrets,
  stamp,
  stampOrder,
} from "../meme_jito_bot/meme_rpc_jito.mjs";
import { DeadAt24hProbeScheduler } from "./shield_calibration_probe.mjs";

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const DEFAULT_ROOT = path.resolve(MODULE_DIR, "..");

export const RELAY_VERSION = "w27pr5.1";
export const RELAY_SCHEMA = "apex.solana_laserstream_relay.v1";
export const RELAY_STATUS_SCHEMA = "apex.solana_laserstream_relay.status.v1";
export const SOL_DELTA_SCHEMA = "apex.sol_jito.account_delta.v1";
export const RELAY_ARM_ENV = "SOL_RELAY_LIVE_ARMED";
export const SYSVAR_CLOCK_PUBKEY = "SysvarC1ock11111111111111111111111111111111";

export const EXIT = Object.freeze({ OK: 0, FAILED: 1, USAGE: 2, GLOBAL_HALT: 3 });

export {
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  ReadOnlyRpcError,
  assertReadOnlyRpcMethod,
  isBlockedProtocol,
};

// ------------------------------------------------------------------------------------------------------------------
// Verified Solana Program Registry (Drift explicitly excluded fail-closed)
// ------------------------------------------------------------------------------------------------------------------
export const VERIFIED_SOLANA_PROGRAMS = Object.freeze({
  whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc: Object.freeze({
    venue: "orca_whirlpool",
    category: "clmm",
    target: "sol_jito_bot",
  }),
  CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK: Object.freeze({
    venue: "raydium_clmm",
    category: "clmm",
    target: "sol_jito_bot",
  }),
  LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo: Object.freeze({
    venue: "meteora_dlmm",
    category: "dlmm",
    target: "sol_jito_bot",
  }),
  PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY: Object.freeze({
    venue: "phoenix",
    category: "clob",
    target: "sol_jito_bot",
  }),
  "5ocnV1qiCgaQR8Jb8xWnVbApfaygJ8tNoZfgPwsgx9kx": Object.freeze({
    venue: "sanctum_infinity",
    category: "lst",
    target: "sol_jito_bot",
  }),
  KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD: Object.freeze({
    venue: "klend",
    category: "lending",
    target: "sol_jito_bot",
  }),
  MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA: Object.freeze({
    venue: "marginfi",
    category: "lending",
    target: "sol_jito_bot",
  }),
  So1endDq2YkqhipRh3WViPa8hdiSpxWy6z3Z6tMCpAo: Object.freeze({
    venue: "save",
    category: "lending",
    target: "sol_jito_bot",
  }),
  "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P": Object.freeze({
    venue: "pump.fun",
    category: "meme_launch",
    target: "meme_jito_bot",
  }),
  pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA: Object.freeze({
    venue: "pumpswap",
    category: "meme_amm",
    target: "meme_jito_bot",
  }),
  LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj: Object.freeze({
    venue: "letsbonk",
    category: "meme_launch",
    target: "meme_jito_bot",
  }),
  [SYSVAR_CLOCK_PUBKEY]: Object.freeze({
    venue: "sysvar_clock",
    category: "clock",
    target: "shared",
  }),
});

export const SUPPORTED_STREAM_PROVIDERS = Object.freeze(
  new Set(["helius-laserstream", "yellowstone", "relay"]),
);

// ------------------------------------------------------------------------------------------------------------------
// Disarmed Read-Only Enforcement
// ------------------------------------------------------------------------------------------------------------------
export function enforceRelayDisarmed(env = process.env) {
  enforceDisarmedMode(env);
  try {
    assertMemeDisarmed(env);
  } catch (err) {
    throw new LiveArmViolationError(redactRelaySecrets(err?.message ?? "MEME_JITO_LIVE_ARMED must be 0"));
  }
  const raw = env?.[RELAY_ARM_ENV];
  if (raw !== undefined && raw !== "0") {
    throw new LiveArmViolationError(
      `${RELAY_ARM_ENV} must be "0" in read-only relay mode (fail-closed before transport/I/O)`,
    );
  }
  return Object.freeze({
    armed: false,
    mode: "DISARMED_READ_ONLY_RELAY",
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  });
}

// ------------------------------------------------------------------------------------------------------------------
// Strict Secret & Credential Redaction (Never Throws)
// ------------------------------------------------------------------------------------------------------------------
const GRPC_KV_SECRET_RE =
  /(\b(?:x[-_]?token|grpc[-_]?token|laserstream[-_]?(?:api[-_]?)?key|yellowstone[-_]?token|helius[-_]?(?:api[-_]?)?key|api[-_]?key|apikey|authorization|x[-_]?jito[-_]?auth|jito[-_]?uuid|access[-_]?token|secret|password|passphrase|private[-_]?key|mnemonic|seed[-_]?phrase)["']?\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|\[[^\]]*\]|[^\s&#,;}\]]+)/gi;
const BEARER_AUTH_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi;
const BASIC_AUTH_RE = /\bBasic\s+[A-Za-z0-9+/=]{8,}/gi;
const BASE58_SECRET_RE = /(?<![A-Za-z0-9])[1-9A-HJ-NP-Za-km-z]{64,}(?![A-Za-z0-9])/g;
const BARE_HEX64_RE = /(?<![A-Za-z0-9])[0-9a-fA-F]{64,}(?![A-Za-z0-9])/g;
const KEYPAIR_ARRAY_RE = /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/g;
const SENSITIVE_KEY_RE =
  /(secret|token|x[-_]?token|password|passphrase|private[-_]?key|api[-_]?key|authorization|mnemonic|seed[-_]?phrase|credential|keypair|jito[-_]?auth|laserstream[-_]?key)/i;
const SAFE_HASH_KEY_RE = /^(?:dataSha256|snapshotSha256|sha256|hash|digest|engineSha256)$/i;

/** Scrubs URLs (http/ws/grpc), x-token/API keys, Bearer/Basic headers, hex/base58 keys & keypair arrays. */
export function redactRelaySecrets(input) {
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
    // Scrub multi-token auth schemes BEFORE generic key=value redactors can eat only the scheme word.
    s = s
      .replace(BEARER_AUTH_RE, "Bearer [REDACTED]")
      .replace(BASIC_AUTH_RE, "Basic [REDACTED]");
    s = fleetScrubSecrets(s);
    s = solRedactUrl(s);
    s = memeScrubSecrets(s);
    s = s
      .replace(GRPC_KV_SECRET_RE, "$1[REDACTED]")
      .replace(KEYPAIR_ARRAY_RE, "[REDACTED_KEYPAIR]")
      .replace(BASE58_SECRET_RE, "[REDACTED_BASE58]")
      .replace(BARE_HEX64_RE, "[REDACTED_HEX64]");
    return s;
  } catch {
    return "[unprintable]";
  }
}

export function redactEndpoint(url) {
  if (url == null || url === "") return null;
  return fleetRedactUrl(String(url));
}

export function safeRelayError(err, maxLen = 220) {
  return redactRelaySecrets(err).slice(0, Math.max(0, Math.trunc(maxLen)));
}

/** Deep JSON-safe secret scrubber that preserves SHA-256 content hashes under explicitly safe hash keys. */
export function scrubRelayDeep(value, depth = 0) {
  if (depth > 8) return "[TRUNCATED]";
  if (value === null || value === undefined) return null;
  switch (typeof value) {
    case "string":
      return redactRelaySecrets(value);
    case "number":
      return Number.isFinite(value) ? value : null;
    case "boolean":
      return value;
    case "bigint":
      return value.toString();
    case "object": {
      if (value instanceof Error) return safeRelayError(value, 240);
      if (value instanceof Date) return Number.isFinite(value.getTime()) ? value.toISOString() : null;
      if (Buffer.isBuffer(value) || value instanceof Uint8Array) return `[Buffer:${value.byteLength}]`;
      if (Array.isArray(value)) return value.slice(0, 250).map((v) => scrubRelayDeep(v, depth + 1));
      const out = {};
      for (const [k, v] of Object.entries(value).slice(0, 250)) {
        if (SENSITIVE_KEY_RE.test(k) && v !== null && v !== undefined) {
          out[k] = "[REDACTED]";
        } else if (SAFE_HASH_KEY_RE.test(k) && typeof v === "string" && /^[0-9a-f]{64}$/i.test(v)) {
          out[k] = v.toLowerCase();
        } else {
          out[k] = scrubRelayDeep(v, depth + 1);
        }
      }
      return out;
    }
    default:
      return null;
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Fail-Closed Drift Exclusion Guard
// ------------------------------------------------------------------------------------------------------------------
export function inspectDriftBlock(candidate) {
  if (!candidate || typeof candidate !== "object") return { blocked: false, field: null, value: null };
  const checks = [
    ["address", candidate.address],
    ["pubkey", candidate.pubkey],
    ["owner", candidate.owner],
    ["programId", candidate.programId],
    ["protocol", candidate.protocol],
    ["venue", candidate.venue],
    ["flashProvider", candidate.flashProvider],
    ["swapVenue", candidate.swapVenue],
    ["dexVenue", candidate.dexVenue],
    ["sanctumVenue", candidate.sanctumVenue],
    ["decoded.protocol", candidate.decoded?.protocol],
    ["decoded.programId", candidate.decoded?.programId],
    ["decoded.venue", candidate.decoded?.venue],
    ["decoded.flashProvider", candidate.decoded?.flashProvider],
    ["decoded.swapVenue", candidate.decoded?.swapVenue],
    ["launch.venue", candidate.launch?.venue],
    ["launch.asset", candidate.launch?.asset],
    ["launch.deployer", candidate.launch?.deployer],
  ];
  for (const [field, val] of checks) {
    if (val !== undefined && val !== null && isBlockedProtocol(val)) {
      return { blocked: true, field, value: redactRelaySecrets(String(val)).slice(0, 64) };
    }
  }
  return { blocked: false, field: null, value: null };
}

// ------------------------------------------------------------------------------------------------------------------
// Pure Node 22 Binary & Structured Solana Account Decoders (Zero External Deps)
// ------------------------------------------------------------------------------------------------------------------
function readUint128LE(buf, offset) {
  const lo = buf.readBigUInt64LE(offset);
  const hi = buf.readBigUInt64LE(offset + 8);
  return (hi << 64n) | lo;
}

export function normalizeAccountBuffer(data) {
  if (Buffer.isBuffer(data)) return data;
  if (data instanceof Uint8Array) return Buffer.from(data.buffer, data.byteOffset, data.byteLength);
  if (typeof data === "string") return Buffer.from(data, "base64");
  if (Array.isArray(data)) return Buffer.from(data);
  throw new TypeError("Account data must be a Buffer, Uint8Array, byte array, or base64 string");
}

function defaultSha256Hex(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

/**
 * Decodes known Solana program account bytes into canonical read-only structures.
 * Fails closed on Drift program/account identifiers. Never throws uncaught exceptions.
 */
export function decodeSolanaAccount({ address, owner, data, decodedHint = null, customDecoders = null }) {
  const drift = inspectDriftBlock({ address, owner, decoded: decodedHint });
  if (drift.blocked) {
    throw new BlockedProtocolError(drift.value, drift.field);
  }
  const meta = VERIFIED_SOLANA_PROGRAMS[owner] || VERIFIED_SOLANA_PROGRAMS[address] || {
    venue: "unknown",
    category: "unknown",
    target: "sol_jito_bot",
  };
  const buf = normalizeAccountBuffer(data);

  try {
    if (customDecoders && typeof customDecoders.get === "function" && customDecoders.has(owner)) {
      const fn = customDecoders.get(owner);
      const custom = fn({ address, owner, data: buf, meta, decodedHint });
      return { venue: meta.venue, category: meta.category, target: meta.target, decoded: custom, decodeError: null };
    }

    if (address === SYSVAR_CLOCK_PUBKEY || meta.venue === "sysvar_clock") {
      if (buf.byteLength >= 40) {
        return {
          venue: "sysvar_clock",
          category: "clock",
          target: "shared",
          decoded: Object.freeze({
            kind: "sysvar_clock",
            slot: buf.readBigUInt64LE(0),
            epochStartTimestamp: buf.readBigInt64LE(8),
            epoch: buf.readBigUInt64LE(16),
            leaderScheduleEpoch: buf.readBigUInt64LE(24),
            unixTimestamp: buf.readBigInt64LE(32),
          }),
          decodeError: null,
        };
      }
    }

    if (meta.venue === "orca_whirlpool" && buf.byteLength >= 85) {
      const tickSpacing = buf.readUInt16LE(41);
      const feeRatePpm = buf.readUInt16LE(45);
      const protocolFeeRate = buf.readUInt16LE(47);
      const liquidity = readUint128LE(buf, 49);
      const sqrtPriceX64 = readUint128LE(buf, 65);
      const tickCurrentIndex = buf.readInt32LE(81);
      return {
        venue: meta.venue,
        category: meta.category,
        target: meta.target,
        decoded: Object.freeze({
          kind: "orca_whirlpool",
          tickSpacing,
          feeRatePpm,
          protocolFeeRate,
          liquidity,
          sqrtPriceX64,
          tickCurrentIndex,
          ...(decodedHint && typeof decodedHint === "object" ? decodedHint : {}),
        }),
        decodeError: null,
      };
    }

    if (meta.venue === "raydium_clmm" && buf.byteLength >= 273) {
      const mintDecimals0 = buf.readUInt8(233);
      const mintDecimals1 = buf.readUInt8(234);
      const tickSpacing = buf.readUInt16LE(235);
      const liquidity = readUint128LE(buf, 237);
      const sqrtPriceX64 = readUint128LE(buf, 253);
      const tickCurrent = buf.readInt32LE(269);
      return {
        venue: meta.venue,
        category: meta.category,
        target: meta.target,
        decoded: Object.freeze({
          kind: "raydium_clmm",
          mintDecimals0,
          mintDecimals1,
          tickSpacing,
          liquidity,
          sqrtPriceX64,
          tickCurrent,
          ...(decodedHint && typeof decodedHint === "object" ? decodedHint : {}),
        }),
        decodeError: null,
      };
    }

    if (meta.venue === "meteora_dlmm" && buf.byteLength >= 82) {
      const baseFactor = buf.readUInt16LE(8);
      const volatilityAccumulator = buf.readUInt32LE(40);
      const activeId = buf.readInt32LE(76);
      const binStep = buf.readUInt16LE(80);
      return {
        venue: meta.venue,
        category: meta.category,
        target: meta.target,
        decoded: Object.freeze({
          kind: "meteora_dlmm",
          baseFactor,
          volatilityAccumulator,
          activeId,
          binStep,
          ...(decodedHint && typeof decodedHint === "object" ? decodedHint : {}),
        }),
        decodeError: null,
      };
    }

    if (decodedHint && typeof decodedHint === "object") {
      return {
        venue: meta.venue,
        category: meta.category,
        target: meta.target,
        decoded: Object.freeze({ kind: meta.venue, ...decodedHint }),
        decodeError: null,
      };
    }

    return {
      venue: meta.venue,
      category: meta.category,
      target: meta.target,
      decoded: Object.freeze({ kind: meta.venue, rawBytes: buf.byteLength }),
      decodeError: null,
    };
  } catch (err) {
    return {
      venue: meta.venue,
      category: meta.category,
      target: meta.target,
      decoded: null,
      decodeError: safeRelayError(err, 180),
    };
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Standalone Slot-Liveness Heartbeat Evaluator (Separated from Wall-Clock Receipt Time)
// ------------------------------------------------------------------------------------------------------------------
/**
 * Evaluates chain slot-liveness strictly separate from host wall-clock receipt time:
 *   - `wallReceiptAgeMs = nowMs - lastReceiptAtMs` (whether transport bytes are arriving)
 *   - `slotAdvanceAgeMs = nowMs - lastSlotAdvanceAtMs` (whether on-chain slot actually progressed)
 * A live transport emitting heartbeats/frames at a frozen slot will have small `wallReceiptAgeMs`
 * yet fail closed with `SLOT_STALLED` once `slotAdvanceAgeMs > maxSlotSilenceMs`.
 */
export function checkSlotLiveness(
  state,
  {
    nowMs = Date.now(),
    referenceSlot = null,
    maxSlotLag = DEFAULT_MAX_SLOT_LAG,
    maxSlotSilenceMs = 15_000,
    maxWallSilenceMs = 15_000,
    futureToleranceMs = 5_000,
    account = null,
    clockMaxAgeMs = 2_500,
    requireAccountWithinSlotLag = false,
  } = {},
) {
  const base = {
    clockSeparated: true,
    headSlot: state?.headSlot ?? null,
    referenceSlot: null,
    slotLag: null,
    slotAdvanceAgeMs: null,
    wallReceiptAgeMs: null,
    streamAlive: false,
    slotAdvancing: false,
  };

  if (
    !state ||
    state.headSlot === null ||
    state.headSlot === undefined ||
    !Number.isFinite(state.lastSlotAdvanceAtMs) ||
    !Number.isFinite(state.lastReceiptAtMs)
  ) {
    return { ok: false, reason: "NO_SLOT_OBSERVED", detail: "No chain slot observed yet", ...base };
  }

  let headSlot;
  let maxLag;
  let refSlot = null;
  try {
    headSlot = toStrictBigInt(state.headSlot, "headSlot", { min: 1n });
    maxLag = toStrictBigInt(maxSlotLag, "maxSlotLag", { min: 0n });
    if (referenceSlot !== null && referenceSlot !== undefined) {
      refSlot = toStrictBigInt(referenceSlot, "referenceSlot", { min: 1n });
    }
  } catch (err) {
    return { ok: false, reason: "INVALID_SLOT_INPUT", detail: safeRelayError(err, 160), ...base };
  }

  if (!Number.isFinite(nowMs)) {
    return { ok: false, reason: "INVALID_CLOCK", detail: "nowMs must be finite", ...base, headSlot };
  }

  const rawWallAge = nowMs - state.lastReceiptAtMs;
  const rawSlotAge = nowMs - state.lastSlotAdvanceAtMs;
  const wallReceiptAgeMs = Math.max(0, rawWallAge);
  const slotAdvanceAgeMs = Math.max(0, rawSlotAge);

  if (rawWallAge < -futureToleranceMs || rawSlotAge < -futureToleranceMs) {
    return {
      ok: false,
      reason: "FUTURE_CLOCK_SKEW",
      detail: `Local wall clock regressed (wallAge=${rawWallAge}ms, slotAge=${rawSlotAge}ms)`,
      ...base,
      headSlot,
      referenceSlot: refSlot,
      wallReceiptAgeMs: rawWallAge,
      slotAdvanceAgeMs: rawSlotAge,
    };
  }

  const streamAlive = wallReceiptAgeMs <= maxWallSilenceMs;
  const slotAdvancing = slotAdvanceAgeMs <= maxSlotSilenceMs;

  if (!streamAlive) {
    return {
      ok: false,
      reason: "STREAM_SILENT",
      detail: `No stream message received for ${wallReceiptAgeMs}ms (limit ${maxWallSilenceMs}ms)`,
      ...base,
      headSlot,
      referenceSlot: refSlot,
      wallReceiptAgeMs,
      slotAdvanceAgeMs,
      streamAlive: false,
      slotAdvancing,
    };
  }

  if (!slotAdvancing) {
    return {
      ok: false,
      reason: "SLOT_STALLED",
      detail: `Chain headSlot ${headSlot} has not advanced for ${slotAdvanceAgeMs}ms despite receipt ${wallReceiptAgeMs}ms ago`,
      ...base,
      headSlot,
      referenceSlot: refSlot,
      wallReceiptAgeMs,
      slotAdvanceAgeMs,
      streamAlive: true,
      slotAdvancing: false,
    };
  }

  let slotLag = 0n;
  if (refSlot !== null) {
    if (headSlot > refSlot) {
      return {
        ok: false,
        reason: "FUTURE_SLOT_SKEW",
        detail: `Stream headSlot (${headSlot}) exceeds referenceSlot (${refSlot})`,
        ...base,
        headSlot,
        referenceSlot: refSlot,
        slotLag: headSlot - refSlot,
        wallReceiptAgeMs,
        slotAdvanceAgeMs,
        streamAlive: true,
        slotAdvancing: true,
      };
    }
    slotLag = refSlot - headSlot;
    if (slotLag > maxLag) {
      return {
        ok: false,
        reason: "SLOT_LAG_EXCEEDED",
        detail: `Stream headSlot lag ${slotLag} exceeds maxSlotLag ${maxLag}`,
        ...base,
        headSlot,
        referenceSlot: refSlot,
        slotLag,
        wallReceiptAgeMs,
        slotAdvanceAgeMs,
        streamAlive: true,
        slotAdvancing: true,
      };
    }
  }

  let accountInfo = {};
  if (account !== null && account !== undefined) {
    const accountAgeMs = Math.max(0, nowMs - account.updatedAtMs);
    const accountSlotLag = headSlot >= account.slot ? headSlot - account.slot : 0n;
    accountInfo = {
      accountAddress: account.address,
      accountSlot: account.slot,
      accountVersionId: account.versionId,
      accountSlotLag,
      accountReceiptAgeMs: accountAgeMs,
    };
    if (account.address === SYSVAR_CLOCK_PUBKEY && accountAgeMs > clockMaxAgeMs) {
      return {
        ok: false,
        reason: "CLOCK_STALE",
        detail: `SysvarClock age ${accountAgeMs}ms exceeds strict ${clockMaxAgeMs}ms budget`,
        ...base,
        headSlot,
        referenceSlot: refSlot,
        slotLag,
        wallReceiptAgeMs,
        slotAdvanceAgeMs,
        streamAlive: true,
        slotAdvancing: true,
        ...accountInfo,
      };
    }
    if (requireAccountWithinSlotLag && accountSlotLag > maxLag) {
      return {
        ok: false,
        reason: "ACCOUNT_SLOT_LAG_EXCEEDED",
        detail: `Account ${account.address} slot lag ${accountSlotLag} exceeds ${maxLag}`,
        ...base,
        headSlot,
        referenceSlot: refSlot,
        slotLag,
        wallReceiptAgeMs,
        slotAdvanceAgeMs,
        streamAlive: true,
        slotAdvancing: true,
        ...accountInfo,
      };
    }
  }

  return {
    ok: true,
    reason: "OK",
    detail: "Chain slot heartbeat advancing within liveness and lag budgets",
    ...base,
    headSlot,
    referenceSlot: refSlot,
    slotLag,
    wallReceiptAgeMs,
    slotAdvanceAgeMs,
    streamAlive: true,
    slotAdvancing: true,
    ...accountInfo,
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Single Shared Account-State Cache (Zero 3x Duplication, Single Hash on Write, Monotonic Slot & VersionId)
// ------------------------------------------------------------------------------------------------------------------
export class SharedAccountStateCache {
  constructor({
    maxAccounts = 50_000,
    maxBytes = 128 * 1024 * 1024,
    maxSlotLag = DEFAULT_MAX_SLOT_LAG,
    maxSlotSilenceMs = 15_000,
    maxWallSilenceMs = 15_000,
    clockMaxAgeMs = 2_500,
    hashFn = defaultSha256Hex,
    nowFn = () => Date.now(),
    customDecoders = null,
  } = {}) {
    if (!Number.isSafeInteger(maxAccounts) || maxAccounts < 1) {
      throw new RangeError("maxAccounts must be a positive safe integer");
    }
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 1024) {
      throw new RangeError("maxBytes must be a safe integer >= 1024");
    }
    if (typeof hashFn !== "function") {
      throw new TypeError("hashFn must be a function");
    }
    this.maxAccounts = maxAccounts;
    this.maxBytes = maxBytes;
    this.maxSlotLag = toStrictBigInt(maxSlotLag, "maxSlotLag", { min: 0n });
    this.maxSlotSilenceMs = maxSlotSilenceMs;
    this.maxWallSilenceMs = maxWallSilenceMs;
    this.clockMaxAgeMs = clockMaxAgeMs;
    this._hashFn = hashFn;
    this._nowFn = nowFn;
    this._customDecoders = customDecoders;

    this._entries = new Map();
    this._invalidated = new Map();
    this._totalDataBytes = 0;
    this._nextVersionId = 0n;
    this._nextContentVersionId = 0n;

    // Chain slot progression (strictly separate from wall-clock receipt time)
    this._headSlot = null;
    this._lastSlotAdvanceAtMs = null;
    this._lastReceiptAtMs = null;
    this._lastHeartbeatSlot = null;

    this._stats = {
      writesAccepted: 0,
      writesNew: 0,
      writesContentChanged: 0,
      writesMetadataRefresh: 0,
      writesDuplicateSameSlot: 0,
      slotRegressionsRejected: 0,
      writeVersionRegressionsRejected: 0,
      driftRejected: 0,
      invalidInputsRejected: 0,
      hashComputations: 0,
      hashCacheHits: 0,
      evictions: 0,
      heartbeatsRecorded: 0,
      heartbeatSlotRegressions: 0,
      slotAdvances: 0,
    };
  }

  get size() {
    return this._entries.size;
  }

  get totalDataBytes() {
    return this._totalDataBytes;
  }

  get headSlot() {
    return this._headSlot;
  }

  get latestVersionId() {
    return this._nextVersionId;
  }

  _recordSlotObservation(slot, receivedAtMs) {
    this._lastReceiptAtMs = receivedAtMs;
    if (this._headSlot === null || slot > this._headSlot) {
      this._headSlot = slot;
      this._lastSlotAdvanceAtMs = receivedAtMs;
      this._stats.slotAdvances++;
      return true;
    }
    return false;
  }

  _touchLru(address, entry) {
    this._entries.delete(address);
    this._entries.set(address, entry);
  }

  _evictIfNeeded() {
    while (this._entries.size > this.maxAccounts || this._totalDataBytes > this.maxBytes) {
      const oldest = this._entries.entries().next().value;
      if (!oldest) break;
      const [addr, entry] = oldest;
      this._entries.delete(addr);
      this._invalidated.delete(addr);
      this._totalDataBytes -= entry.dataLength;
      this._stats.evictions++;
    }
  }

  _publicView(entry) {
    if (!entry) return null;
    return Object.freeze({
      address: entry.address,
      owner: entry.owner,
      venue: entry.venue,
      category: entry.category,
      target: entry.target,
      slot: entry.slot,
      writeVersion: entry.writeVersion,
      lamports: entry.lamports,
      executable: entry.executable,
      data: entry.data,
      dataLength: entry.dataLength,
      dataSha256: entry.dataSha256,
      versionId: entry.versionId,
      contentVersionId: entry.contentVersionId,
      updatedAtMs: entry.updatedAtMs,
      providerTimestampMs: entry.providerTimestampMs,
      decoded: entry.decoded,
      decodeError: entry.decodeError,
    });
  }

  /**
   * Records a chain slot heartbeat independently of account writes.
   * Updates wall-clock receipt time on every call, but advances `headSlot` / `lastSlotAdvanceAtMs`
   * ONLY when `slot` strictly increases (so frozen-slot heartbeats trip `SLOT_STALLED`).
   */
  recordHeartbeat({ slot, receivedAtMs = this._nowFn(), providerTimestampMs = null } = {}) {
    let parsedSlot;
    try {
      parsedSlot = toStrictBigInt(slot, "heartbeat.slot", { min: 1n });
    } catch (err) {
      this._stats.invalidInputsRejected++;
      return { ok: false, reason: "INVALID_HEARTBEAT_SLOT", detail: safeRelayError(err, 160) };
    }
    if (!Number.isFinite(receivedAtMs)) {
      this._stats.invalidInputsRejected++;
      return { ok: false, reason: "INVALID_RECEIPT_TIME", detail: "receivedAtMs must be finite" };
    }
    this._stats.heartbeatsRecorded++;
    const regressed = this._headSlot !== null && parsedSlot < this._headSlot;
    if (regressed) this._stats.heartbeatSlotRegressions++;
    this._lastHeartbeatSlot = parsedSlot;
    const slotAdvanced = this._recordSlotObservation(parsedSlot, receivedAtMs);
    return {
      ok: !regressed,
      reason: regressed ? "HEARTBEAT_SLOT_REGRESSION" : "OK",
      slot: parsedSlot,
      headSlot: this._headSlot,
      slotAdvanced,
      receivedAtMs,
      providerTimestampMs: Number.isFinite(providerTimestampMs) ? providerTimestampMs : null,
    };
  }

  /**
   * Upserts one account snapshot into the single shared cache.
   * - Rejects Drift accounts/owners fail-closed.
   * - Enforces strict per-account monotonic slot ordering (rejects older slots).
   * - Computes `dataSha256` ONCE on new/mutated data; reuses cached hash & Buffer on unchanged refreshes.
   * - Assigns globally monotonic `versionId` (`BigInt`) on every accepted update.
   */
  upsert(update) {
    if (!update || typeof update !== "object") {
      this._stats.invalidInputsRejected++;
      return { accepted: false, blocked: false, reason: "INVALID_UPDATE_OBJECT" };
    }

    const address = typeof update.address === "string"
      ? update.address.trim()
      : typeof update.pubkey === "string"
        ? update.pubkey.trim()
        : "";
    const owner = typeof update.owner === "string" ? update.owner.trim() : "";

    const drift = inspectDriftBlock({ ...update, address, owner });
    if (drift.blocked) {
      this._stats.driftRejected++;
      return {
        accepted: false,
        blocked: true,
        reason: "BLOCKED_PROTOCOL_DRIFT",
        blockedField: drift.field,
        detail: `Rejected Drift update fail-closed (${drift.field})`,
      };
    }

    if (!address || !owner) {
      this._stats.invalidInputsRejected++;
      return {
        accepted: false,
        blocked: false,
        reason: "MISSING_ADDRESS_OR_OWNER",
        detail: "Account update requires non-empty address and owner",
      };
    }

    let slot;
    let lamports;
    let writeVersion = null;
    let buf;
    try {
      slot = toStrictBigInt(update.slot, "account.slot", { min: 1n });
      lamports = toStrictBigInt(update.lamports ?? 0n, "account.lamports", { min: 0n });
      if (update.writeVersion !== undefined && update.writeVersion !== null) {
        writeVersion = toStrictBigInt(update.writeVersion, "account.writeVersion", { min: 0n });
      }
      buf = normalizeAccountBuffer(update.data ?? Buffer.alloc(0));
    } catch (err) {
      this._stats.invalidInputsRejected++;
      return {
        accepted: false,
        blocked: false,
        reason: "INVALID_ACCOUNT_FIELDS",
        detail: safeRelayError(err, 180),
      };
    }

    const receivedAtMs = Number.isFinite(update.receivedAtMs) ? update.receivedAtMs : this._nowFn();
    const providerTimestampMs = Number.isFinite(update.providerTimestampMs) ? update.providerTimestampMs : null;
    const executable = Boolean(update.executable);
    const previous = this._entries.get(address);
    const gap = this._invalidated.get(address);
    if (gap && (slot < gap.slot || (slot === gap.slot && gap.writeVersion != null &&
        (writeVersion === null || writeVersion < gap.writeVersion)))) {
      return { accepted: false, blocked: false, reason: "ACCOUNT_BEFORE_CONTINUITY_GAP", address };
    }

    // 1. Strict monotonic slot ordering: NEVER regress an account to an older slot!
    if (previous && slot < previous.slot) {
      this._stats.slotRegressionsRejected++;
      return {
        accepted: false,
        blocked: false,
        reason: "SLOT_REGRESSION",
        address,
        currentSlot: previous.slot,
        rejectedSlot: slot,
        versionId: previous.versionId,
        dataSha256: previous.dataSha256,
      };
    }

    // 2. Same-slot writeVersion ordering guard (if writeVersion supplied)
    if (
      previous &&
      slot === previous.slot &&
      previous.writeVersion !== null &&
      (writeVersion === null || writeVersion < previous.writeVersion)
    ) {
      this._stats.writeVersionRegressionsRejected++;
      return {
        accepted: false,
        blocked: false,
        reason: "WRITE_VERSION_REGRESSION",
        address,
        currentSlot: previous.slot,
        currentWriteVersion: previous.writeVersion,
        rejectedWriteVersion: writeVersion,
      };
    }

    const bytesEqual = Boolean(previous && previous.owner === owner && previous.data.equals(buf));
    const hasExplicitDecodedOverride =
      update.decoded !== undefined && update.decoded !== null && !bytesEqual;

    // 3. Idempotent same-slot identical-content delivery (zero re-hash, no version churn)
    if (
      previous &&
      slot === previous.slot &&
      !gap && bytesEqual &&
      (writeVersion === null || previous.writeVersion === null || writeVersion === previous.writeVersion)
    ) {
      this._recordSlotObservation(slot, receivedAtMs);
      this._stats.writesDuplicateSameSlot++;
      this._stats.hashCacheHits++;
      return {
        accepted: true,
        duplicate: true,
        contentChanged: false,
        entry: this._publicView(previous),
      };
    }

    // 4. Compute SHA-256 ONCE on write ONLY when content/owner actually changed (or new account)
    let dataRef;
    let dataSha256;
    let contentVersionId;
    let decodedResult;
    const contentChanged = !bytesEqual || hasExplicitDecodedOverride;

    if (!contentChanged && previous) {
      dataRef = previous.data;
      dataSha256 = previous.dataSha256;
      contentVersionId = previous.contentVersionId;
      decodedResult = {
        venue: previous.venue,
        category: previous.category,
        target: previous.target,
        decoded: previous.decoded,
        decodeError: previous.decodeError,
      };
      this._stats.hashCacheHits++;
      this._stats.writesMetadataRefresh++;
    } else {
      dataRef = buf;
      dataSha256 = String(this._hashFn(dataRef));
      this._stats.hashComputations++;
      contentVersionId = ++this._nextContentVersionId;
      decodedResult = decodeSolanaAccount({
        address,
        owner,
        data: dataRef,
        decodedHint: update.decoded ?? null,
        customDecoders: this._customDecoders,
      });
      if (previous) {
        this._totalDataBytes -= previous.dataLength;
        this._stats.writesContentChanged++;
      } else {
        this._stats.writesNew++;
      }
      this._totalDataBytes += dataRef.byteLength;
    }

    const versionId = ++this._nextVersionId;
    const entry = {
      address,
      owner,
      venue: decodedResult.venue,
      category: decodedResult.category,
      target: decodedResult.target,
      slot,
      writeVersion,
      lamports,
      executable,
      data: dataRef,
      dataLength: dataRef.byteLength,
      dataSha256,
      versionId,
      contentVersionId,
      updatedAtMs: receivedAtMs,
      providerTimestampMs,
      decoded: decodedResult.decoded,
      decodeError: decodedResult.decodeError,
    };

    this._touchLru(address, entry);
    this._invalidated.delete(address);
    this._evictIfNeeded();
    this._recordSlotObservation(slot, receivedAtMs);
    this._stats.writesAccepted++;

    return {
      accepted: true,
      duplicate: false,
      contentChanged,
      entry: this._publicView(entry),
    };
  }

  /** Hide invalidated dependencies while retaining their monotonic watermarks for recovery. */
  invalidate(address = null, watermark = null) {
    if (address === null) {
      this._lastReceiptAtMs = null;
      this._lastSlotAdvanceAtMs = null;
      this._lastHeartbeatSlot = null;
      for (const key of this._entries.keys()) this.invalidate(key);
      return;
    }
    const entry = this._entries.get(address);
    const prior = this._invalidated.get(address) ?? entry;
    let next = prior;
    if (watermark && (!prior || watermark.slot > prior.slot ||
        (watermark.slot === prior.slot && (watermark.writeVersion ?? -1n) > (prior.writeVersion ?? -1n)))) {
      next = watermark;
    }
    if (next) {
      this._invalidated.set(address, { slot: next.slot, writeVersion: next.writeVersion });
      while (this._invalidated.size > this.maxAccounts) {
        const oldest = this._invalidated.keys().next().value;
        const evicted = this._entries.get(oldest);
        if (evicted) {
          this._entries.delete(oldest);
          this._totalDataBytes -= evicted.dataLength;
        }
        this._invalidated.delete(oldest);
      }
    }
  }

  /** Zero-copy, zero-rehash read of a cached account snapshot. */
  get(address) {
    const entry = this._entries.get(address);
    if (!entry || this._invalidated.has(address)) return null;
    this._stats.hashCacheHits++;
    return this._publicView(entry);
  }

  /** Alias matching snapshot naming used by subscribers. */
  getSnapshot(address) {
    return this.get(address);
  }

  /** Zero-rehash cached SHA-256 lookup. */
  getDataSha256(address) {
    const entry = this._entries.get(address);
    if (!entry || this._invalidated.has(address)) return null;
    this._stats.hashCacheHits++;
    return entry.dataSha256;
  }

  getSlot(address) {
    return this._invalidated.has(address) ? null : this._entries.get(address)?.slot ?? null;
  }

  has(address) {
    return !this._invalidated.has(address) && this._entries.has(address);
  }

  getMultiple(addresses = null) {
    const out = [];
    if (addresses === null) {
      for (const entry of this._entries.values()) {
        if (this._invalidated.has(entry.address)) continue;
        this._stats.hashCacheHits++;
        out.push(this._publicView(entry));
      }
      return out;
    }
    for (const addr of addresses) {
      const entry = this._entries.get(addr);
      if (entry && !this._invalidated.has(addr)) {
        this._stats.hashCacheHits++;
        out.push(this._publicView(entry));
      }
    }
    return out;
  }

  checkSlotLiveness({
    nowMs = this._nowFn(),
    referenceSlot = null,
    maxSlotLag = this.maxSlotLag,
    maxSlotSilenceMs = this.maxSlotSilenceMs,
    maxWallSilenceMs = this.maxWallSilenceMs,
    address = null,
    requireAccountWithinSlotLag = false,
  } = {}) {
    let account = null;
    if (address !== null && address !== undefined) {
      account = this.has(address) ? this._entries.get(address) : null;
      if (!account) {
        return {
          ok: false,
          reason: "ACCOUNT_NOT_FOUND",
          detail: `Account ${redactRelaySecrets(String(address)).slice(0, 64)} not in shared cache`,
          clockSeparated: true,
          headSlot: this._headSlot,
          referenceSlot,
          slotLag: null,
          slotAdvanceAgeMs:
            this._lastSlotAdvanceAtMs !== null ? Math.max(0, nowMs - this._lastSlotAdvanceAtMs) : null,
          wallReceiptAgeMs:
            this._lastReceiptAtMs !== null ? Math.max(0, nowMs - this._lastReceiptAtMs) : null,
          streamAlive:
            this._lastReceiptAtMs !== null && nowMs - this._lastReceiptAtMs <= maxWallSilenceMs,
          slotAdvancing:
            this._lastSlotAdvanceAtMs !== null && nowMs - this._lastSlotAdvanceAtMs <= maxSlotSilenceMs,
        };
      }
    }
    return checkSlotLiveness(
      {
        headSlot: this._headSlot,
        lastSlotAdvanceAtMs: this._lastSlotAdvanceAtMs,
        lastReceiptAtMs: this._lastReceiptAtMs,
      },
      {
        nowMs,
        referenceSlot,
        maxSlotLag,
        maxSlotSilenceMs,
        maxWallSilenceMs,
        account,
        clockMaxAgeMs: this.clockMaxAgeMs,
        requireAccountWithinSlotLag,
      },
    );
  }

  getStats() {
    const totalHashLookups = this._stats.hashComputations + this._stats.hashCacheHits;
    return {
      accounts: this._entries.size,
      invalidatedAccounts: this._invalidated.size,
      maxAccounts: this.maxAccounts,
      totalDataBytes: this._totalDataBytes,
      maxBytes: this.maxBytes,
      headSlot: this._headSlot,
      lastHeartbeatSlot: this._lastHeartbeatSlot,
      latestVersionId: this._nextVersionId,
      latestContentVersionId: this._nextContentVersionId,
      ...this._stats,
      hashCacheHitRate: totalHashLookups > 0 ? this._stats.hashCacheHits / totalHashLookups : 1,
    };
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Atomic Meme Feed Emitter (Exact `meme_jito_bot` `feed.jsonl` Contract)
// ------------------------------------------------------------------------------------------------------------------
const MARKET_KEY = (launch) => [launch.chain, launch.venue, launch.asset].join("|");

function cleanFeedJsonLine(frame) {
  const raw = jsonExact(frame);
  return raw.replace(/"(?:[^"\\]|\\.)*"/g, (token) => JSON.stringify(redactRelaySecrets(JSON.parse(token))));
}

function validateAndNormalizeMemeFrame(input, defaultProvider = "helius-laserstream") {
  if (!input || typeof input !== "object") {
    throw new Error("Meme feed frame must be an object");
  }
  const drift = inspectDriftBlock(input);
  if (drift.blocked) {
    throw new BlockedProtocolError(drift.value, drift.field);
  }

  const provider = SUPPORTED_STREAM_PROVIDERS.has(input.provider) ? input.provider : defaultProvider;
  const wrapNorm = (item) =>
    normalizeEventFrame(item?.provider ? item : { provider, event: item });

  const launch = wrapNorm(input.launch);
  const decision = stamp(input.decision);
  if (!Array.isArray(input.events)) {
    throw new Error("Meme feed frame requires events array");
  }
  const events = input.events.map((ev) => {
    const evDrift = inspectDriftBlock(ev);
    if (evDrift.blocked) throw new BlockedProtocolError(evDrift.value, evDrift.field);
    return wrapNorm(ev);
  });

  // Causal verification: every event receipt must be <= decision watermark
  if (!availableBy(launch.seen ?? launch.at, decision)) {
    throw new Error("Launch observation exceeds frame decision watermark");
  }
  for (const ev of events) {
    if (!availableBy(ev.seen ?? ev.at, decision)) {
      throw new Error("Future event observation exceeds frame decision watermark");
    }
  }

  let quote = undefined;
  if (input.quote !== undefined && input.quote !== null) {
    const qAt = stamp(input.quote.at);
    if (!availableBy(qAt, decision)) {
      throw new Error("Executable quote exceeds frame decision watermark");
    }
    if (!availableBy(launch.at, qAt)) {
      throw new Error("Executable quote predates launch");
    }
    const qFields = [
      "askLamports",
      "bidLamports",
      "priceUnits",
      "lotUnits",
      "askDepthUnits",
      "bidDepthUnits",
      "feeBps",
      "networkFeeLamports",
      "tipLamports",
    ];
    const normalizedQuote = { ref: String(input.quote.ref), at: qAt };
    for (let i = 0; i < qFields.length; i++) {
      const k = qFields[i];
      const v = toStrictBigInt(input.quote[k], `quote.${k}`, { min: i < 4 ? 1n : 0n });
      normalizedQuote[k] = v.toString();
    }
    if (BigInt(normalizedQuote.bidLamports) > BigInt(normalizedQuote.askLamports)) {
      throw new Error("Quote bidLamports exceeds askLamports");
    }
    if (BigInt(normalizedQuote.feeBps) > 10_000n) {
      throw new Error("Quote feeBps exceeds 10000");
    }
    quote = normalizedQuote;
  }

  // Convert BigInt fields in launch & events to exact decimal strings per `feed.jsonl` contract
  const frameOut = {
    ...input,
    provider,
    launch: {
      ...launch,
      supply: toStrictBigInt(launch.supply, "launch.supply", { min: 1n }).toString(),
      metadataBps: toStrictBigInt(launch.metadataBps, "launch.metadataBps", { min: 0n, max: 10_000n }).toString(),
    },
    decision,
    events,
    complete: Boolean(input.complete),
  };
  if (quote !== undefined) frameOut.quote = quote;
  else delete frameOut.quote;

  const line = cleanFeedJsonLine(frameOut);
  // Mechanical self-check using meme_jito_bot's exact parser (rejects floats & unsafe ints!)
  const parsed = parseFeedJson(line);
  return { frame: parsed, line, marketKey: MARKET_KEY(launch), decision };
}

// ------------------------------------------------------------------------------------------------------------------
// Async Batched Tape Writer (durable feed.jsonl without per-frame fsync on the hot path)
// ------------------------------------------------------------------------------------------------------------------
export const FEED_DURABILITY = Object.freeze({ ASYNC_BATCHED: "async-batched", SYNC_FSYNC: "sync-fsync" });

/**
 * Appends complete NDJSON lines to one file off the hot path. `append()` only queues bytes in memory (no syscall);
 * a timer (or `maxBatchBytes`) flushes the whole queue with ONE write loop and ONE fsync per batch on a file descriptor
 * kept open. Every write is whole lines, so readers that consume up to the last newline never see a partial frame.
 * Fail-closed: a torn tail on open (file not ending in a newline), an I/O error or a queue past `maxQueueBytes` puts the
 * writer in FAILED, and every later `append()` is refused (`ok: false`) so callers stop instead of silently losing tape.
 */
export class AsyncBatchedTapeWriter {
  constructor({
    filePath,
    flushIntervalMs = 25,
    maxBatchBytes = 1_048_576,
    maxQueueBytes = 64 * 1_048_576,
    fsyncMode = "batch",
    fsImpl = fs.promises,
  } = {}) {
    if (typeof filePath !== "string" || !filePath) throw new TypeError("AsyncBatchedTapeWriter requires a filePath");
    if (!Number.isSafeInteger(flushIntervalMs) || flushIntervalMs < 1 || flushIntervalMs > 60_000) {
      throw new RangeError("flushIntervalMs must be an integer in [1, 60000]");
    }
    if (fsyncMode !== "batch" && fsyncMode !== "none") throw new RangeError('fsyncMode must be "batch" or "none"');
    this.filePath = path.resolve(filePath);
    this.flushIntervalMs = flushIntervalMs;
    this.maxBatchBytes = Math.max(1_024, Math.trunc(maxBatchBytes));
    this.maxQueueBytes = Math.max(this.maxBatchBytes, Math.trunc(maxQueueBytes));
    this.fsyncMode = fsyncMode;
    this.fsImpl = fsImpl;
    this._queue = [];
    this._queuedBytes = 0;
    this._handle = null;
    this._timer = null;
    this._chain = Promise.resolve();
    this._failed = null;
    this._closed = false;
    this._stats = { linesQueued: 0, linesFlushed: 0, bytesFlushed: 0, flushes: 0, fsyncs: 0, maxBatchLines: 0, maxQueueBytesSeen: 0 };
  }

  get failed() {
    return this._failed;
  }

  /** Queues one complete line (newline added). Synchronous, no I/O. */
  append(line) {
    if (this._closed) return { ok: false, reason: "TAPE_WRITER_CLOSED" };
    if (this._failed) return { ok: false, reason: this._failed.code };
    const text = String(line);
    if (text.includes("\n")) return { ok: false, reason: "TAPE_LINE_CONTAINS_NEWLINE" };
    const buf = Buffer.from(`${text}\n`, "utf8");
    if (this._queuedBytes + buf.length > this.maxQueueBytes) {
      this._fail("TAPE_QUEUE_OVERFLOW", "tape queue exceeded maxQueueBytes (disk slower than the stream)");
      return { ok: false, reason: "TAPE_QUEUE_OVERFLOW" };
    }
    this._queue.push(buf);
    this._queuedBytes += buf.length;
    this._stats.linesQueued += 1;
    if (this._queuedBytes > this._stats.maxQueueBytesSeen) this._stats.maxQueueBytesSeen = this._queuedBytes;
    if (this._queuedBytes >= this.maxBatchBytes) void this.flush().catch(() => {});
    else this._schedule();
    return { ok: true, queuedBytes: this._queuedBytes };
  }

  _schedule() {
    if (this._timer || this._closed) return;
    this._timer = setTimeout(() => {
      this._timer = null;
      void this.flush().catch(() => {});
    }, this.flushIntervalMs);
    this._timer.unref?.();
  }

  _fail(code, message) {
    if (this._failed) return;
    const err = new Error(`${code}: ${message}`);
    err.code = code;
    this._failed = err;
  }

  async _open() {
    if (this._handle) return this._handle;
    await this.fsImpl.mkdir(path.dirname(this.filePath), { recursive: true });
    const handle = await this.fsImpl.open(this.filePath, "a+", 0o600);
    try {
      const st = await handle.stat();
      if (st.size > 0) {
        const tail = Buffer.alloc(1);
        await handle.read(tail, 0, 1, st.size - 1);
        if (tail[0] !== 0x0a) {
          const err = new Error("TAPE_TORN_TAIL: feed.jsonl does not end in a newline; refusing to append after a partial frame");
          err.code = "TAPE_TORN_TAIL";
          throw err;
        }
      }
    } catch (err) {
      await handle.close().catch(() => {});
      throw err;
    }
    this._handle = handle;
    return handle;
  }

  /** Writes everything queued so far (one write loop + one fsync). Resolves once durable; serialised across callers. */
  flush() {
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
    const run = async () => {
      if (this._failed) throw this._failed;
      if (!this._queue.length) return { flushed: 0 };
      const parts = this._queue;
      const lines = parts.length;
      this._queue = [];
      this._queuedBytes = 0;
      const buf = parts.length === 1 ? parts[0] : Buffer.concat(parts);
      try {
        const handle = await this._open();
        let offset = 0;
        while (offset < buf.length) {
          const { bytesWritten } = await handle.write(buf, offset, buf.length - offset);
          if (!bytesWritten) throw new Error("tape append made no progress");
          offset += bytesWritten;
        }
        if (this.fsyncMode === "batch") {
          await handle.sync();
          this._stats.fsyncs += 1;
        }
      } catch (err) {
        this._fail(err?.code === "TAPE_TORN_TAIL" ? "TAPE_TORN_TAIL" : "TAPE_IO_ERROR", safeRelayError(err, 160));
        throw this._failed;
      }
      this._stats.flushes += 1;
      this._stats.linesFlushed += lines;
      this._stats.bytesFlushed += buf.length;
      if (lines > this._stats.maxBatchLines) this._stats.maxBatchLines = lines;
      return { flushed: lines };
    };
    this._chain = this._chain.then(run, run);
    return this._chain;
  }

  async close() {
    let flushError = null;
    try {
      await this.flush();
    } catch (err) {
      flushError = err;
    }
    this._closed = true;
    if (this._handle) {
      const h = this._handle;
      this._handle = null;
      await h.close().catch(() => {});
    }
    if (flushError) throw flushError;
    return this.getStats();
  }

  getStats() {
    return {
      filePath: this.filePath,
      fsyncMode: this.fsyncMode,
      flushIntervalMs: this.flushIntervalMs,
      queuedBytes: this._queuedBytes,
      failed: this._failed ? this._failed.code : null,
      ...this._stats,
    };
  }
}

export class MemeFeedEmitter {
  constructor({
    feedPath = null,
    defaultProvider = "helius-laserstream",
    durability = FEED_DURABILITY.ASYNC_BATCHED,
    tapeFlushIntervalMs = 25,
    tapeWriter = null,
  } = {}) {
    if (durability !== FEED_DURABILITY.ASYNC_BATCHED && durability !== FEED_DURABILITY.SYNC_FSYNC) {
      throw new RangeError(`feed durability must be "${FEED_DURABILITY.ASYNC_BATCHED}" or "${FEED_DURABILITY.SYNC_FSYNC}"`);
    }
    this.feedPath = feedPath ? path.resolve(feedPath) : null;
    this.durability = durability;
    this.defaultProvider = SUPPORTED_STREAM_PROVIDERS.has(defaultProvider)
      ? defaultProvider
      : "helius-laserstream";
    this._tape =
      this.feedPath && durability === FEED_DURABILITY.ASYNC_BATCHED
        ? tapeWriter ?? new AsyncBatchedTapeWriter({ filePath: this.feedPath, flushIntervalMs: tapeFlushIntervalMs })
        : null;
    this._lastDecisionMs = -1;
    this._marketWatermarks = new Map();
    this._emittedCount = 0;
    this._rejectedCount = 0;
    this._driftRejectedCount = 0;
    this._bytesAppended = 0;
  }

  /** Resolves once every accepted frame is durable on disk (no-op without a feed path or in sync mode). */
  async flush() {
    if (this._tape) await this._tape.flush();
    return this.getStats();
  }

  async close() {
    if (this._tape) await this._tape.close();
    return this.getStats();
  }

  emit(rawFrame) {
    if (this._tape?.failed) {
      this._rejectedCount++;
      return { ok: false, blocked: false, reason: "TAPE_WRITER_FAILED", detail: safeRelayError(this._tape.failed, 180) };
    }
    let validated;
    try {
      validated = validateAndNormalizeMemeFrame(rawFrame, this.defaultProvider);
    } catch (err) {
      this._rejectedCount++;
      if (err instanceof BlockedProtocolError) this._driftRejectedCount++;
      return {
        ok: false,
        blocked: err instanceof BlockedProtocolError,
        reason: err instanceof BlockedProtocolError ? "BLOCKED_PROTOCOL_DRIFT" : "INVALID_MEME_FRAME",
        detail: safeRelayError(err, 180),
      };
    }

    const { frame, line, marketKey, decision } = validated;

    // Enforce meme_jito_runner nondecreasing global decision.ms & strictly increasing per-market watermark
    if (decision.ms < this._lastDecisionMs) {
      this._rejectedCount++;
      return {
        ok: false,
        blocked: false,
        reason: "DECISION_TIME_REGRESSION",
        detail: `decision.ms (${decision.ms}) < lastDecisionMs (${this._lastDecisionMs})`,
      };
    }
    const prevMarket = this._marketWatermarks.get(marketKey);
    if (prevMarket && (!availableBy(prevMarket, decision) || stampOrder(prevMarket, decision) >= 0)) {
      this._rejectedCount++;
      return {
        ok: false,
        blocked: false,
        reason: "MARKET_WATERMARK_REGRESSION",
        detail: `Market ${marketKey} watermark did not strictly advance`,
      };
    }

    // Durable tape. Default: queue the complete line for the async batched writer (no syscall on the hot path).
    // Opt-in legacy `sync-fsync`: atomic complete-line append + fsync per frame (never truncates or replaces the inode).
    if (this._tape) {
      const queued = this._tape.append(line);
      if (!queued.ok) {
        this._rejectedCount++;
        return { ok: false, blocked: false, reason: "TAPE_WRITER_FAILED", detail: queued.reason };
      }
    } else if (this.feedPath) {
      fs.mkdirSync(path.dirname(this.feedPath), { recursive: true });
      const buf = Buffer.from(`${line}\n`, "utf8");
      const fd = fs.openSync(this.feedPath, "a", 0o600);
      try {
        let offset = 0;
        while (offset < buf.length) {
          const written = fs.writeSync(fd, buf, offset, buf.length - offset);
          if (!written) throw new Error("Atomic feed.jsonl append made no progress");
          offset += written;
        }
        fs.fsyncSync(fd);
      } finally {
        fs.closeSync(fd);
      }
      this._bytesAppended += buf.byteLength;
    }

    this._lastDecisionMs = decision.ms;
    this._marketWatermarks.set(marketKey, decision);
    this._emittedCount++;
    return { ok: true, frame, line, marketKey, decision };
  }

  getStats() {
    const tape = this._tape ? this._tape.getStats() : null;
    return {
      feedPath: this.feedPath,
      durability: this.feedPath ? this.durability : null,
      emittedCount: this._emittedCount,
      rejectedCount: this._rejectedCount,
      driftRejectedCount: this._driftRejectedCount,
      trackedMarkets: this._marketWatermarks.size,
      lastDecisionMs: this._lastDecisionMs >= 0 ? this._lastDecisionMs : null,
      // Bytes durably on disk (async mode: flushed + fsynced batches only).
      bytesAppended: tape ? tape.bytesFlushed : this._bytesAppended,
      ...(tape ? { tape } : {}),
    };
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Low-Latency Event Bus (in-process ring buffer + optional loopback NDJSON fan-out)
// ------------------------------------------------------------------------------------------------------------------
export const EVENT_BUS_SCHEMA = "apex.solana_laserstream_relay.event_bus.v1";
export const BUS_TOPICS = Object.freeze({
  SOL_DELTA: "sol_delta",
  MEME_FRAME: "meme_frame",
  HEARTBEAT: "heartbeat",
  LOGS: "logs",
});
const BUS_TOPIC_SET = new Set(Object.values(BUS_TOPICS));
const LOOPBACK_BUS_HOSTS = new Set(["127.0.0.1", "::1", "localhost"]);

function busWireValue(value, depth = 0) {
  if (depth > 8) return null;
  if (typeof value === "bigint") return value.toString();
  if (Buffer.isBuffer(value) || value instanceof Uint8Array) return Buffer.from(value).toString("base64");
  if (Array.isArray(value)) return value.map((v) => busWireValue(v, depth + 1));
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) out[k === "data" && (Buffer.isBuffer(v) || v instanceof Uint8Array) ? "dataBase64" : k] = busWireValue(v, depth + 1);
    return out;
  }
  if (typeof value === "number" && !Number.isFinite(value)) return null;
  return value;
}

/**
 * Zero-copy in-process fan-out for the relay's decoded stream. `publish()` is synchronous: it stamps a monotonic `seq`,
 * stores the event in a fixed-capacity ring (oldest overwritten, counted), and calls in-process subscribers directly
 * (a throwing subscriber is counted, never propagated). `readSince(seq)` lets a consumer catch up from the ring and reports
 * a gap when it fell further behind than the ring holds. NDJSON serialisation happens only while loopback socket clients
 * are attached; a client whose kernel buffer passes `maxClientBufferBytes` is disconnected, so a slow reader can never
 * block or grow the hot path. Socket clients are read-only (inbound bytes are discarded) and loopback-only.
 */
export function createLowLatencyEventBus({ capacity = 8_192, maxClientBufferBytes = 8 * 1_048_576 } = {}) {
  if (!Number.isSafeInteger(capacity) || capacity < 16 || capacity > 1_048_576) {
    throw new RangeError("event bus capacity must be an integer in [16, 1048576]");
  }
  const ring = new Array(capacity);
  let head = 0; // next write index
  let size = 0;
  let seq = 0;
  const subscribers = new Set();
  const clients = new Set();
  const servers = new Set();
  const stats = {
    published: 0,
    overwritten: 0,
    subscriberErrors: 0,
    deliveredInProcess: 0,
    socketLinesWritten: 0,
    socketBytesWritten: 0,
    slowClientsDropped: 0,
    clientsAccepted: 0,
    byTopic: Object.fromEntries([...BUS_TOPIC_SET].map((t) => [t, 0])),
  };

  const wireLine = (event) =>
    `${JSON.stringify(
      event.topic === BUS_TOPICS.MEME_FRAME && typeof event.line === "string"
        ? { seq: event.seq, topic: event.topic, line: event.line }
        : { seq: event.seq, topic: event.topic, payload: scrubRelayDeep(busWireValue(event.payload)) },
    )}\n`;

  function publish(topic, payload, { line = null } = {}) {
    if (!BUS_TOPIC_SET.has(topic)) throw new RangeError(`Unknown event bus topic: ${redactRelaySecrets(String(topic)).slice(0, 32)}`);
    seq += 1;
    const event = Object.freeze({ seq, topic, payload, line: typeof line === "string" ? line : null });
    if (size === capacity) stats.overwritten += 1;
    else size += 1;
    ring[head] = event;
    head = (head + 1) % capacity;
    stats.published += 1;
    stats.byTopic[topic] += 1;
    for (const sub of subscribers) {
      if (sub.topics && !sub.topics.has(topic)) continue;
      try {
        sub.handler(event);
        stats.deliveredInProcess += 1;
      } catch {
        stats.subscriberErrors += 1;
      }
    }
    if (clients.size) {
      const text = wireLine(event);
      for (const client of clients) {
        if (client.topics && !client.topics.has(topic)) continue;
        if (client.socket.destroyed) {
          clients.delete(client);
          continue;
        }
        client.socket.write(text);
        stats.socketLinesWritten += 1;
        stats.socketBytesWritten += text.length;
        if (client.socket.writableLength > maxClientBufferBytes) {
          stats.slowClientsDropped += 1;
          clients.delete(client);
          client.socket.destroy();
        }
      }
    }
    return seq;
  }

  function subscribe(handler, { topics = null } = {}) {
    if (typeof handler !== "function") throw new TypeError("event bus subscriber must be a function");
    const sub = { handler, topics: Array.isArray(topics) ? new Set(topics) : null };
    subscribers.add(sub);
    return () => subscribers.delete(sub);
  }

  function readSince(afterSeq = 0, { topics = null, limit = capacity } = {}) {
    const after = Number.isSafeInteger(afterSeq) && afterSeq >= 0 ? afterSeq : 0;
    const oldestSeq = size ? seq - size + 1 : seq + 1;
    const filter = Array.isArray(topics) ? new Set(topics) : null;
    const events = [];
    const start = Math.max(after + 1, oldestSeq);
    for (let s = start; s <= seq && events.length < limit; s++) {
      const event = ring[(head - (seq - s) - 1 + capacity * 2) % capacity];
      if (!filter || filter.has(event.topic)) events.push(event);
    }
    return { events, gap: after + 1 < oldestSeq && after < seq, oldestSeq: size ? oldestSeq : null, latestSeq: seq };
  }

  /**
   * Serves the bus as NDJSON over a loopback TCP port or a local socket / named pipe. Non-loopback hosts are refused before
   * a socket opens. Resolves to `{ address, close }`.
   */
  function attachLoopbackServer({ port = 0, host = "127.0.0.1", socketPath = null, maxClients = 8, topics = null, env = process.env } = {}) {
    try {
      enforceRelayDisarmed(env);
    } catch (err) {
      return Promise.reject(err);
    }
    if (socketPath === null && !LOOPBACK_BUS_HOSTS.has(String(host))) {
      return Promise.reject(new RangeError("event bus server must bind a loopback host (127.0.0.1 / ::1) or a local socket"));
    }
    if (socketPath === null && (!Number.isSafeInteger(port) || port < 0 || port > 65_535)) {
      return Promise.reject(new RangeError("event bus port must be an integer in [0, 65535]"));
    }
    const topicFilter = Array.isArray(topics) ? new Set(topics) : null;
    const server = net.createServer((socket) => {
      if (clients.size >= maxClients) {
        socket.destroy();
        return;
      }
      socket.setNoDelay?.(true);
      const client = { socket, topics: topicFilter, server };
      clients.add(client);
      stats.clientsAccepted += 1;
      socket.on("data", () => {}); // read-only bus: inbound bytes are discarded
      socket.on("error", () => clients.delete(client));
      socket.on("close", () => clients.delete(client));
    });
    servers.add(server);
    return new Promise((resolve, reject) => {
      server.once("error", (err) => {
        servers.delete(server);
        reject(new Error(`event bus server failed: ${safeRelayError(err, 160)}`));
      });
      const onListening = () => {
        const addr = server.address();
        resolve({
          address: typeof addr === "string" ? { socketPath: addr } : { host: addr.address, port: addr.port },
          close: () =>
            new Promise((done) => {
              servers.delete(server);
              for (const c of clients) {
                if (c.server !== server) continue;
                clients.delete(c);
                c.socket.destroy();
              }
              server.close(() => done());
            }),
        });
      };
      if (socketPath !== null) server.listen(socketPath, onListening);
      else server.listen(port, host, onListening);
    });
  }

  async function close() {
    for (const c of clients) c.socket.destroy();
    clients.clear();
    await Promise.all([...servers].map((s) => new Promise((done) => s.close(() => done()))));
    servers.clear();
    subscribers.clear();
  }

  return {
    schema: EVENT_BUS_SCHEMA,
    capacity,
    publish,
    subscribe,
    readSince,
    attachLoopbackServer,
    close,
    get latestSeq() {
      return seq;
    },
    getStats() {
      return {
        schema: EVENT_BUS_SCHEMA,
        capacity,
        retained: size,
        latestSeq: seq,
        subscribers: subscribers.size,
        socketClients: clients.size,
        servers: servers.size,
        ...stats,
        byTopic: { ...stats.byTopic },
      };
    },
  };
}

/** Loopback NDJSON bus reader (tests, tools, other local consumers). Resolves with every parsed message when closed. */
export function readLoopbackEventBus({ port = null, host = "127.0.0.1", socketPath = null, onMessage = null, maxLineBytes = 1_048_576 } = {}) {
  if (socketPath === null && !LOOPBACK_BUS_HOSTS.has(String(host))) {
    return { done: Promise.reject(new RangeError("event bus client must target a loopback host")), close() {} };
  }
  const socket = socketPath !== null ? net.connect({ path: socketPath }) : net.connect({ port, host });
  socket.setEncoding("utf8");
  const messages = [];
  let buffer = "";
  const done = new Promise((resolve, reject) => {
    socket.on("data", (chunk) => {
      buffer += chunk;
      if (buffer.length > maxLineBytes && !buffer.includes("\n")) {
        socket.destroy(new Error("event bus line exceeds maxLineBytes"));
        return;
      }
      let nl = buffer.indexOf("\n");
      while (nl >= 0) {
        const raw = buffer.slice(0, nl);
        buffer = buffer.slice(nl + 1);
        nl = buffer.indexOf("\n");
        if (!raw) continue;
        try {
          const msg = JSON.parse(raw);
          messages.push(msg);
          if (typeof onMessage === "function") onMessage(msg);
        } catch {
          /* malformed line ignored */
        }
      }
    });
    socket.once("error", (err) => reject(new Error(safeRelayError(err, 160))));
    socket.once("close", () => resolve(messages));
  });
  return {
    socket,
    done,
    ready: new Promise((resolve) => socket.once("connect", resolve)),
    close: () => socket.end(),
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Injectable Transports (Offline Replay & LaserStream / Yellowstone Stream Adapter)
// ------------------------------------------------------------------------------------------------------------------
/**
 * Deterministic replay transport sharing the exact same hot path as live streaming.
 * Each item in `frames` has `{ kind: "account" | "meme" | "heartbeat", payload }`.
 */
export function createReplayTransport({ frames = [], paceMs = 0 } = {}) {
  let stopped = false;
  let timer = null;

  return {
    name: "offline-replay",
    async connect(handlers) {
      stopped = false;
      for (let i = 0; i < frames.length; i++) {
        if (stopped) break;
        const item = frames[i];
        if (!item || typeof item !== "object") continue;
        if (item.kind === "account") {
          handlers.onAccount(item.payload);
        } else if (item.kind === "meme") {
          handlers.onMemeFrame(item.payload);
        } else if (item.kind === "heartbeat") {
          handlers.onHeartbeat(item.payload);
        }
        if (paceMs > 0 && i + 1 < frames.length && !stopped) {
          await new Promise((resolve) => {
            timer = setTimeout(resolve, paceMs);
          });
        }
      }
      if (!stopped && typeof handlers.onEnd === "function") {
        handlers.onEnd();
      }
    },
    async disconnect() {
      stopped = true;
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
    },
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Live Streaming Transports (Node 22 built-ins only: global WebSocket, node:http2)
// ------------------------------------------------------------------------------------------------------------------
export const WS_READ_ONLY_SUBSCRIBE_METHODS = Object.freeze(
  new Set([
    "accountSubscribe",
    "programSubscribe",
    "logsSubscribe",
    "slotSubscribe",
    "accountUnsubscribe",
    "programUnsubscribe",
    "logsUnsubscribe",
    "slotUnsubscribe",
  ]),
);
export const STREAM_COMMITMENTS = Object.freeze(new Set(["processed", "confirmed", "finalized"]));
const LOOPBACK_STREAM_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);
const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_INDEX = new Map([...B58_ALPHABET].map((c, i) => [c, BigInt(i)]));

export function base58EncodeBytes(bytes) {
  const buf = Buffer.from(bytes);
  let n = 0n;
  for (const b of buf) n = (n << 8n) | BigInt(b);
  let out = "";
  while (n > 0n) {
    out = B58_ALPHABET[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const b of buf) {
    if (b !== 0) break;
    out = `1${out}`;
  }
  return out;
}

/** Strict 32-byte Solana pubkey check (base58, exactly 32 bytes). */
export function isSolanaPubkey(value) {
  if (typeof value !== "string" || value.length < 32 || value.length > 44) return false;
  let n = 0n;
  for (const c of value) {
    const v = B58_INDEX.get(c);
    if (v === undefined) return false;
    n = n * 58n + v;
  }
  let lead = 0;
  for (const c of value) {
    if (c !== "1") break;
    lead += 1;
  }
  let len = 0;
  while (n > 0n) {
    n >>= 8n;
    len += 1;
  }
  return lead + len === 32;
}

/**
 * Validates a live stream endpoint: `allowed` schemes only, the plain variant only on loopback, no URL credentials.
 * Returns the parsed URL; errors never contain the raw URL (query / path tokens stay redacted).
 */
export function validateStreamEndpoint(endpoint, { secure, plain }) {
  if (typeof endpoint !== "string" || !endpoint.trim()) throw new RangeError("stream endpoint is required");
  let url;
  try {
    url = new URL(endpoint.trim());
  } catch {
    throw new RangeError("stream endpoint is not a valid URL");
  }
  if (url.username || url.password) throw new RangeError(`credentials in the stream URL are refused (${redactEndpoint(endpoint)})`);
  if (url.protocol === secure) return url;
  if (url.protocol === plain && LOOPBACK_STREAM_HOSTS.has(url.hostname)) return url;
  throw new RangeError(`stream endpoint must be ${secure}// (${plain}// only on loopback): ${redactEndpoint(endpoint)}`);
}

function validateSubscriptionKeys(list, label) {
  const keys = [...new Set((Array.isArray(list) ? list : []).map((k) => String(k).trim()).filter(Boolean))];
  for (const key of keys) {
    if (isBlockedProtocol(key)) throw new BlockedProtocolError(key, label);
    if (!isSolanaPubkey(key)) throw new RangeError(`${label} entry is not a 32-byte base58 pubkey`);
  }
  return keys;
}

function streamCommitment(commitment) {
  if (!STREAM_COMMITMENTS.has(commitment)) throw new RangeError("commitment must be processed, confirmed or finalized");
  return commitment;
}

function createStreamGuards(nowFn) {
  const lastAccountSlot = new Map();
  let lastHeartbeatSlot = -1n;
  const stats = { messages: 0, accounts: 0, heartbeats: 0, logs: 0, slotRegressionsDropped: 0, driftDropped: 0, malformedDropped: 0, oversizedDropped: 0 };
  return {
    stats,
    /** true when the account update may pass (monotonic slot per account, Drift dropped). */
    admitAccount(update) {
      if (isBlockedProtocol(update.address) || isBlockedProtocol(update.owner)) {
        stats.driftDropped += 1;
        return false;
      }
      let slot;
      try {
        slot = toStrictBigInt(update.slot, "slot", { min: 1n });
      } catch {
        stats.malformedDropped += 1;
        return false;
      }
      const prev = lastAccountSlot.get(update.address);
      if (prev !== undefined && slot < prev) {
        stats.slotRegressionsDropped += 1;
        return false;
      }
      lastAccountSlot.set(update.address, slot);
      if (lastAccountSlot.size > 65_536) lastAccountSlot.delete(lastAccountSlot.keys().next().value);
      stats.accounts += 1;
      return true;
    },
    admitHeartbeat(slotRaw) {
      let slot;
      try {
        slot = toStrictBigInt(slotRaw, "slot", { min: 0n });
      } catch {
        stats.malformedDropped += 1;
        return false;
      }
      if (slot < lastHeartbeatSlot) {
        stats.slotRegressionsDropped += 1;
        return false;
      }
      lastHeartbeatSlot = slot;
      stats.heartbeats += 1;
      return true;
    },
    now: nowFn,
  };
}

// Mere connection or subscription acknowledgements do not demonstrate a stable feed.
function trackReconnectHealth(handlers, nowFn) {
  let first = null;
  let last = null;
  let count = 0;
  const observe = (handler) => (message) => {
    const now = nowFn();
    if (last === null || now - last > 5_000 || now < last) {
      first = now;
      count = 0;
    }
    last = now;
    count++;
    handler?.(message);
  };
  return {
    handlers: { ...handlers, onAccount: observe(handlers.onAccount), onHeartbeat: observe(handlers.onHeartbeat) },
    sustained: () => count >= 3 && last - first >= 5_000 && nowFn() - last <= 5_000,
  };
}

// Reconnect backoff deliberately keeps the event loop alive (an unref'd timer would let the process exit mid-backoff);
// disconnect() aborts it immediately.
const sleepMs = (ms, signal) =>
  new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const t = setTimeout(resolve, ms);
    signal?.addEventListener?.("abort", () => {
      clearTimeout(t);
      resolve();
    });
  });

/**
 * Live Solana JSON-RPC PubSub transport over the Node 22 global `WebSocket` (injectable for hermetic tests).
 * Subscribes read-only (`accountSubscribe` / `programSubscribe` base64, `logsSubscribe` mentions, `slotSubscribe`); every
 * outbound method is checked against `WS_READ_ONLY_SUBSCRIBE_METHODS` before `send`. Drift accounts / programs are refused
 * at construction and dropped if they ever arrive; per-account and heartbeat slots are strictly monotonic. Reconnects
 * with bounded exponential backoff and resubscribes. `connect()` resolves only when the transport is stopped (relay
 * `stop()` / GLOBAL_HALT) or reconnects are exhausted. Endpoint and `xToken` never appear in errors or status.
 */
export function createSolanaWsTransport({
  endpoint,
  accounts = [],
  programs = [],
  logsMentions = [],
  subscribeSlots = true,
  commitment = "processed",
  provider = "helius-laserstream",
  xToken = null,
  WebSocketImpl = globalThis.WebSocket,
  maxReconnects = 5,
  reconnectBaseMs = 250,
  reconnectMaxMs = 5_000,
  maxMessageBytes = 8 * 1_048_576,
  nowFn = () => Date.now(),
} = {}) {
  const url = validateStreamEndpoint(endpoint, { secure: "wss:", plain: "ws:" });
  const accountKeys = validateSubscriptionKeys(accounts, "accounts");
  const programKeys = validateSubscriptionKeys(programs, "programs");
  const mentionKeys = validateSubscriptionKeys(logsMentions, "logsMentions");
  const level = streamCommitment(commitment);
  if (typeof WebSocketImpl !== "function") throw new TypeError("a WebSocket implementation is required (Node 22 global WebSocket)");
  if (!accountKeys.length && !programKeys.length && !mentionKeys.length && !subscribeSlots) {
    throw new RangeError("live WS transport needs at least one subscription");
  }
  const safeEndpoint = redactEndpoint(url.href);
  const guards = createStreamGuards(nowFn);
  const subscriptions = new Map(); // subscription id -> { kind, key }
  const pending = new Map(); // request id -> { kind, key }
  const stats = { connects: 0, reconnects: 0, subscribeErrors: 0, transportErrors: 0 };
  let stopped = false;
  let ws = null;
  let reqId = 0;
  const abort = new AbortController();

  const requests = () => [
    ...accountKeys.map((key) => ({ method: "accountSubscribe", params: [key, { encoding: "base64", commitment: level }], kind: "account", key })),
    ...programKeys.map((key) => ({ method: "programSubscribe", params: [key, { encoding: "base64", commitment: level }], kind: "program", key })),
    ...mentionKeys.map((key) => ({ method: "logsSubscribe", params: [{ mentions: [key] }, { commitment: level }], kind: "logs", key })),
    ...(subscribeSlots ? [{ method: "slotSubscribe", params: [], kind: "slot", key: null }] : []),
  ];

  const send = (socket, method, params, meta) => {
    if (!WS_READ_ONLY_SUBSCRIBE_METHODS.has(method)) throw new ReadOnlyRpcError(method);
    const id = ++reqId;
    pending.set(id, meta);
    socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
  };

  const accountFromWire = (value, address, slot) => {
    const data = Array.isArray(value?.data) ? value.data[0] : null;
    if (typeof data !== "string" || typeof value?.owner !== "string") return null;
    return {
      address,
      owner: value.owner,
      slot,
      lamports: value.lamports,
      data: Buffer.from(data, "base64"),
      receivedAtMs: nowFn(),
    };
  };

  function handleMessage(raw, handlers) {
    let text;
    if (typeof raw === "string") text = raw;
    else if (raw instanceof ArrayBuffer) text = Buffer.from(raw).toString("utf8");
    else if (ArrayBuffer.isView(raw)) text = Buffer.from(raw.buffer, raw.byteOffset, raw.byteLength).toString("utf8");
    else {
      guards.stats.malformedDropped += 1;
      return;
    }
    if (text.length > maxMessageBytes) {
      guards.stats.oversizedDropped += 1;
      return;
    }
    let msg;
    try {
      msg = JSON.parse(text);
    } catch {
      guards.stats.malformedDropped += 1;
      return;
    }
    guards.stats.messages += 1;
    if (msg && msg.id !== undefined && pending.has(msg.id)) {
      const meta = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) {
        stats.subscribeErrors += 1;
        handlers.onError?.(new Error(`subscribe ${meta.kind} refused: ${safeRelayError(msg.error?.message ?? "error", 120)}`));
      } else subscriptions.set(msg.result, meta);
      return;
    }
    const params = msg?.params;
    const meta = params ? subscriptions.get(params.subscription) : null;
    if (!params || !meta) {
      guards.stats.malformedDropped += 1;
      return;
    }
    const result = params.result;
    if (msg.method === "slotNotification") {
      if (guards.admitHeartbeat(result?.slot)) handlers.onHeartbeat({ slot: result.slot, receivedAtMs: nowFn() });
      return;
    }
    const slot = result?.context?.slot;
    if (msg.method === "accountNotification" && meta.kind === "account") {
      const update = accountFromWire(result?.value, meta.key, slot);
      if (!update) guards.stats.malformedDropped += 1;
      else if (guards.admitAccount(update)) handlers.onAccount(update);
      return;
    }
    if (msg.method === "programNotification" && meta.kind === "program") {
      const value = result?.value;
      const update = typeof value?.pubkey === "string" ? accountFromWire(value.account, value.pubkey, slot) : null;
      if (!update) guards.stats.malformedDropped += 1;
      else if (guards.admitAccount(update)) handlers.onAccount(update);
      return;
    }
    if (msg.method === "logsNotification" && meta.kind === "logs") {
      const value = result?.value ?? {};
      const logs = Array.isArray(value.logs) ? value.logs.slice(0, 256).map((l) => String(l).slice(0, 512)) : [];
      if (logs.some((l) => isBlockedProtocol(l.split(/\s+/)[1] ?? "")) || logs.some((l) => l.includes(DRIFT_PROGRAM_ID))) {
        guards.stats.driftDropped += 1;
        return;
      }
      guards.stats.logs += 1;
      handlers.onLogs?.({ slot, signature: typeof value.signature === "string" ? value.signature : null, err: value.err ?? null, logs, mention: meta.key, receivedAtMs: nowFn() });
      return;
    }
    guards.stats.malformedDropped += 1;
  }

  function openOnce(handlers) {
    const health = trackReconnectHealth(handlers, nowFn);
    handlers = health.handlers;
    return new Promise((resolve) => {
      let socket;
      try {
        socket = xToken ? new WebSocketImpl(url.href, { headers: { "x-token": xToken } }) : new WebSocketImpl(url.href);
      } catch (err) {
        stats.transportErrors += 1;
        handlers.onError?.(new Error(`WS connect failed for ${safeEndpoint}: ${safeRelayError(err, 140)}`));
        resolve({ opened: false });
        return;
      }
      ws = socket;
      let opened = false;
      try {
        socket.binaryType = "arraybuffer";
      } catch {
        /* optional */
      }
      socket.addEventListener("open", () => {
        opened = true;
        stats.connects += 1;
        subscriptions.clear();
        pending.clear();
        try {
          for (const r of requests()) send(socket, r.method, r.params, { kind: r.kind, key: r.key });
        } catch (err) {
          handlers.onError?.(new Error(safeRelayError(err, 160)));
          socket.close(1011);
        }
      });
      socket.addEventListener("message", (ev) => {
        if (!stopped) handleMessage(ev?.data, handlers);
      });
      socket.addEventListener("error", (ev) => {
        stats.transportErrors += 1;
        if (!stopped) handlers.onError?.(new Error(`WS error from ${safeEndpoint}: ${safeRelayError(ev?.message ?? ev?.error ?? "error", 140)}`));
      });
      socket.addEventListener("close", () => {
        if (ws === socket) ws = null;
        resolve({ opened, sustained: health.sustained() });
      });
    });
  }

  return {
    name: `${provider}:live-ws`,
    safeEndpoint,
    async connect(handlers) {
      stopped = false;
      let attempt = 0;
      while (!stopped) {
        const { sustained } = await openOnce(handlers);
        handlers.onDisconnect?.();
        if (stopped) break;
        attempt = sustained ? 1 : attempt + 1;
        if (attempt > maxReconnects) {
          handlers.onError?.(new Error(`WS stream to ${safeEndpoint} closed; reconnect attempts exhausted`));
          break;
        }
        stats.reconnects += 1;
        await sleepMs(Math.min(reconnectMaxMs, reconnectBaseMs * 2 ** Math.max(0, attempt - 1)), abort.signal);
      }
      if (typeof handlers.onEnd === "function") handlers.onEnd();
    },
    async disconnect() {
      stopped = true;
      abort.abort();
      const socket = ws;
      ws = null;
      if (socket) {
        try {
          socket.close(1000);
        } catch {
          /* best effort */
        }
      }
    },
    getStats() {
      return { ...stats, ...guards.stats, activeSubscriptions: subscriptions.size, safeEndpoint };
    },
  };
}

// --- Minimal protobuf wire codec for the Yellowstone geyser subset the relay uses -----------------------------------
// Field numbers follow the public yellowstone-grpc `geyser.proto` (SubscribeRequest: accounts=1, slots=2, commitment=6,
// ping=9; SubscribeUpdate: filters=1, account=2, slot=3, ping=6, pong=9, created_at=11; SubscribeUpdateAccount:
// account=1, slot=2, is_startup=3; SubscribeUpdateAccountInfo: pubkey=1, lamports=2, owner=3, executable=4, rent_epoch=5,
// data=6, write_version=7). They must be re-verified against the provider's proto during the live shadow soak; the
// codec is injectable (`encodeRequest` / `decodeUpdate`) so a provider variant never needs a relay change.
export const GEYSER_COMMITMENT = Object.freeze({ processed: 0, confirmed: 1, finalized: 2 });
export const GEYSER_SUBSCRIBE_PATH = "/geyser.Geyser/Subscribe";
const GRPC_MAX_FRAME_BYTES = 16 * 1_048_576;

function pbVarint(value) {
  let v = BigInt(value);
  if (v < 0n) throw new RangeError("negative varint");
  const out = [];
  do {
    let byte = Number(v & 0x7fn);
    v >>= 7n;
    if (v > 0n) byte |= 0x80;
    out.push(byte);
  } while (v > 0n);
  return Buffer.from(out);
}
const pbTag = (field, wire) => pbVarint((field << 3) | wire);
const pbBytes = (field, buf) => Buffer.concat([pbTag(field, 2), pbVarint(buf.length), buf]);
const pbString = (field, s) => pbBytes(field, Buffer.from(String(s), "utf8"));
const pbUint = (field, v) => Buffer.concat([pbTag(field, 0), pbVarint(v)]);

/** Encodes a geyser SubscribeRequest: one accounts filter (account / owner lists), optional slots filter, commitment. */
export function encodeGeyserSubscribeRequest({ accounts = [], owners = [], slots = true, commitment = "processed", pingId = null } = {}) {
  const parts = [];
  if (accounts.length || owners.length) {
    const filter = Buffer.concat([...accounts.map((a) => pbString(2, a)), ...owners.map((o) => pbString(3, o))]);
    parts.push(pbBytes(1, Buffer.concat([pbString(1, "apex_accounts"), pbBytes(2, filter)])));
  }
  if (slots) parts.push(pbBytes(2, Buffer.concat([pbString(1, "apex_slots"), pbBytes(2, Buffer.alloc(0))])));
  parts.push(pbUint(6, GEYSER_COMMITMENT[streamCommitment(commitment)]));
  if (pingId !== null) parts.push(pbBytes(9, pbUint(1, pingId)));
  return Buffer.concat(parts);
}

function pbRead(buf) {
  const fields = [];
  let i = 0;
  const varint = () => {
    let result = 0n;
    let shift = 0n;
    for (;;) {
      if (i >= buf.length) throw new RangeError("truncated varint");
      const byte = buf[i++];
      result |= BigInt(byte & 0x7f) << shift;
      if (!(byte & 0x80)) return result;
      shift += 7n;
      if (shift > 70n) throw new RangeError("varint too long");
    }
  };
  while (i < buf.length) {
    const key = varint();
    const field = Number(key >> 3n);
    const wire = Number(key & 7n);
    if (wire === 0) fields.push({ field, wire, value: varint() });
    else if (wire === 2) {
      const len = Number(varint());
      if (len < 0 || i + len > buf.length) throw new RangeError("truncated length-delimited field");
      fields.push({ field, wire, value: buf.subarray(i, i + len) });
      i += len;
    } else if (wire === 1) {
      if (i + 8 > buf.length) throw new RangeError("truncated fixed64");
      fields.push({ field, wire, value: buf.readBigUInt64LE(i) });
      i += 8;
    } else if (wire === 5) {
      if (i + 4 > buf.length) throw new RangeError("truncated fixed32");
      fields.push({ field, wire, value: BigInt(buf.readUInt32LE(i)) });
      i += 4;
    } else throw new RangeError(`unsupported protobuf wire type ${wire}`);
  }
  return fields;
}
const pbFirst = (fields, n) => fields.find((f) => f.field === n)?.value;

/** Decodes the geyser SubscribeUpdate subset: `{ kind: "account" | "slot" | "ping" | "other", ... }` (throws on torn bytes). */
export function decodeGeyserSubscribeUpdate(buf) {
  const top = pbRead(Buffer.from(buf));
  const createdAt = pbFirst(top, 11);
  let providerTimestampMs = null;
  if (createdAt) {
    const ts = pbRead(createdAt);
    const seconds = pbFirst(ts, 1) ?? 0n;
    const nanos = pbFirst(ts, 2) ?? 0n;
    providerTimestampMs = Number(seconds * 1000n + nanos / 1_000_000n);
  }
  const account = pbFirst(top, 2);
  if (account) {
    const outer = pbRead(account);
    const info = pbFirst(outer, 1);
    if (!info) throw new RangeError("account update without account info");
    const f = pbRead(info);
    const pubkey = pbFirst(f, 1);
    const owner = pbFirst(f, 3);
    if (!Buffer.isBuffer(pubkey) || pubkey.length !== 32 || !Buffer.isBuffer(owner) || owner.length !== 32) {
      throw new RangeError("account update with a malformed pubkey / owner");
    }
    return {
      kind: "account",
      address: base58EncodeBytes(pubkey),
      owner: base58EncodeBytes(owner),
      lamports: pbFirst(f, 2) ?? 0n,
      data: Buffer.from(pbFirst(f, 6) ?? Buffer.alloc(0)),
      writeVersion: pbFirst(f, 7) ?? null,
      slot: pbFirst(outer, 2) ?? 0n,
      isStartup: (pbFirst(outer, 3) ?? 0n) === 1n,
      providerTimestampMs,
    };
  }
  const slot = pbFirst(top, 3);
  if (slot) {
    const f = pbRead(slot);
    return { kind: "slot", slot: pbFirst(f, 1) ?? 0n, parent: pbFirst(f, 2) ?? null, status: Number(pbFirst(f, 3) ?? 0n), providerTimestampMs };
  }
  if (pbFirst(top, 6) || pbFirst(top, 9)) return { kind: "ping", providerTimestampMs };
  return { kind: "other", providerTimestampMs };
}

/** Test / tooling helper: encodes a SubscribeUpdate for an account or slot (the inverse of the decoder subset). */
export function encodeGeyserSubscribeUpdate(update) {
  const created = update.providerTimestampMs != null
    ? [pbBytes(11, Buffer.concat([pbUint(1, BigInt(update.providerTimestampMs) / 1000n), pbUint(2, (BigInt(update.providerTimestampMs) % 1000n) * 1_000_000n)]))]
    : [];
  if (update.kind === "account") {
    const info = Buffer.concat([
      pbBytes(1, Buffer.from(update.pubkeyBytes)),
      pbUint(2, update.lamports ?? 0n),
      pbBytes(3, Buffer.from(update.ownerBytes)),
      pbBytes(6, Buffer.from(update.data ?? Buffer.alloc(0))),
      ...(update.writeVersion != null ? [pbUint(7, update.writeVersion)] : []),
    ]);
    return Buffer.concat([pbString(1, "apex_accounts"), pbBytes(2, Buffer.concat([pbBytes(1, info), pbUint(2, update.slot)])), ...created]);
  }
  if (update.kind === "slot") return Buffer.concat([pbString(1, "apex_slots"), pbBytes(3, pbUint(1, update.slot)), ...created]);
  return Buffer.concat([pbBytes(6, Buffer.alloc(0)), ...created]);
}

/** gRPC length-prefixed message framing (uncompressed only). */
export function grpcFrame(message) {
  const head = Buffer.alloc(5);
  head.writeUInt8(0, 0);
  head.writeUInt32BE(message.length, 1);
  return Buffer.concat([head, message]);
}

/** Incremental gRPC frame parser; compressed frames and frames above 16 MiB fail closed. */
export function createGrpcFrameParser(onMessage) {
  let buffer = Buffer.alloc(0);
  return (chunk) => {
    buffer = buffer.length ? Buffer.concat([buffer, chunk]) : Buffer.from(chunk);
    while (buffer.length >= 5) {
      const compressed = buffer.readUInt8(0);
      const len = buffer.readUInt32BE(1);
      if (compressed !== 0) throw new RangeError("compressed gRPC frames are not supported");
      if (len > GRPC_MAX_FRAME_BYTES) throw new RangeError("gRPC frame exceeds 16 MiB");
      if (buffer.length < 5 + len) break;
      const msg = buffer.subarray(5, 5 + len);
      buffer = buffer.subarray(5 + len);
      onMessage(msg);
    }
  };
}

/**
 * Live Yellowstone / LaserStream gRPC transport over `node:http2` (no npm deps, no protobuf runtime). Opens one
 * bidirectional `geyser.Geyser/Subscribe` stream, writes the framed SubscribeRequest, and decodes account / slot updates
 * through the same guards as the WS transport (monotonic slots, Drift dropped). `x-token` goes only in the request
 * header and never in an error or status. https only (h2c only on loopback). Injectable `http2Impl` and codec.
 */
export function createYellowstoneGrpcTransport({
  endpoint,
  xToken = null,
  accounts = [],
  owners = [],
  subscribeSlots = true,
  commitment = "processed",
  provider = "yellowstone",
  http2Impl = http2,
  path: grpcPath = GEYSER_SUBSCRIBE_PATH,
  pingIntervalMs = 10_000,
  encodeRequest = encodeGeyserSubscribeRequest,
  decodeUpdate = decodeGeyserSubscribeUpdate,
  maxReconnects = 5,
  reconnectBaseMs = 250,
  reconnectMaxMs = 5_000,
  nowFn = () => Date.now(),
} = {}) {
  const url = validateStreamEndpoint(endpoint, { secure: "https:", plain: "http:" });
  const accountKeys = validateSubscriptionKeys(accounts, "accounts");
  const ownerKeys = validateSubscriptionKeys(owners, "owners");
  const level = streamCommitment(commitment);
  const safeEndpoint = redactEndpoint(url.href);
  const guards = createStreamGuards(nowFn);
  const stats = { connects: 0, reconnects: 0, transportErrors: 0, grpcStatusErrors: 0, pings: 0 };
  let stopped = false;
  let session = null;
  let stream = null;
  const abort = new AbortController();

  function openOnce(handlers) {
    const health = trackReconnectHealth(handlers, nowFn);
    handlers = health.handlers;
    return new Promise((resolve) => {
      let opened = false;
      let pinger = null;
      let finished = false;
      const finish = () => {
        if (finished) return;
        finished = true;
        if (pinger) clearInterval(pinger);
        pinger = null;
        try {
          stream?.close?.();
        } catch {
          /* best effort */
        }
        try {
          session?.close?.();
        } catch {
          /* best effort */
        }
        stream = null;
        session = null;
        resolve({ opened, sustained: health.sustained() });
      };
      try {
        session = http2Impl.connect(url.origin);
      } catch (err) {
        stats.transportErrors += 1;
        handlers.onError?.(new Error(`gRPC connect failed for ${safeEndpoint}: ${safeRelayError(err, 140)}`));
        resolve({ opened: false });
        return;
      }
      session.on("error", (err) => {
        stats.transportErrors += 1;
        if (!stopped) handlers.onError?.(new Error(`gRPC session error from ${safeEndpoint}: ${safeRelayError(err, 140)}`));
      });
      const headers = {
        ":method": "POST",
        ":path": grpcPath,
        "content-type": "application/grpc",
        te: "trailers",
        ...(xToken ? { "x-token": xToken } : {}),
      };
      stream = session.request(headers, { endStream: false });
      const parse = createGrpcFrameParser((msg) => {
        let update;
        try {
          update = decodeUpdate(msg);
        } catch {
          guards.stats.malformedDropped += 1;
          return;
        }
        guards.stats.messages += 1;
        if (update.kind === "account") {
          const acct = {
            address: update.address,
            owner: update.owner,
            slot: update.slot,
            lamports: update.lamports,
            data: update.data,
            ...(update.writeVersion !== null && update.writeVersion !== undefined ? { writeVersion: update.writeVersion } : {}),
            receivedAtMs: nowFn(),
            ...(update.providerTimestampMs !== null ? { providerTimestampMs: update.providerTimestampMs } : {}),
          };
          if (guards.admitAccount(acct)) handlers.onAccount(acct);
        } else if (update.kind === "slot") {
          if (guards.admitHeartbeat(update.slot)) {
            handlers.onHeartbeat({ slot: update.slot, receivedAtMs: nowFn(), providerTimestampMs: update.providerTimestampMs ?? undefined });
          }
        }
      });
      stream.on("response", (h) => {
        const status = Number(h[":status"]);
        const ctype = String(h["content-type"] ?? "");
        if (status !== 200 || !ctype.startsWith("application/grpc")) {
          stats.grpcStatusErrors += 1;
          handlers.onError?.(new Error(`gRPC stream refused by ${safeEndpoint} (HTTP ${status})`));
          finish();
          return;
        }
        opened = true;
        stats.connects += 1;
      });
      stream.on("trailers", (t) => {
        const code = Number(t["grpc-status"] ?? 0);
        if (code !== 0 && !stopped) {
          stats.grpcStatusErrors += 1;
          handlers.onError?.(new Error(`gRPC status ${code} from ${safeEndpoint}: ${safeRelayError(String(t["grpc-message"] ?? ""), 120)}`));
        }
      });
      stream.on("data", (chunk) => {
        if (stopped) return;
        try {
          parse(chunk);
        } catch (err) {
          guards.stats.malformedDropped += 1;
          handlers.onError?.(new Error(`gRPC framing error from ${safeEndpoint}: ${safeRelayError(err, 120)}`));
          finish();
        }
      });
      stream.on("error", (err) => {
        stats.transportErrors += 1;
        if (!stopped) handlers.onError?.(new Error(`gRPC stream error from ${safeEndpoint}: ${safeRelayError(err, 140)}`));
      });
      // The request side of the bidi stream stays open for pings, so the server ending its side (`end`) must finish the
      // attempt too; waiting for `close` alone would hang forever on a half-closed stream.
      stream.on("end", finish);
      stream.on("close", finish);
      try {
        stream.write(grpcFrame(encodeRequest({ accounts: accountKeys, owners: ownerKeys, slots: subscribeSlots, commitment: level })));
      } catch (err) {
        handlers.onError?.(new Error(`gRPC subscribe failed: ${safeRelayError(err, 140)}`));
        finish();
        return;
      }
      if (pingIntervalMs > 0) {
        let pingId = 0;
        pinger = setInterval(() => {
          try {
            stream?.write(grpcFrame(encodeRequest({ accounts: accountKeys, owners: ownerKeys, slots: subscribeSlots, commitment: level, pingId: ++pingId })));
            stats.pings += 1;
          } catch {
            /* stream closing */
          }
        }, pingIntervalMs);
        pinger.unref?.();
      }
    });
  }

  return {
    name: `${provider}:live-grpc`,
    safeEndpoint,
    async connect(handlers) {
      stopped = false;
      let attempt = 0;
      while (!stopped) {
        const { sustained } = await openOnce(handlers);
        handlers.onDisconnect?.();
        if (stopped) break;
        attempt = sustained ? 1 : attempt + 1;
        if (attempt > maxReconnects) {
          handlers.onError?.(new Error(`gRPC stream to ${safeEndpoint} closed; reconnect attempts exhausted`));
          break;
        }
        stats.reconnects += 1;
        await sleepMs(Math.min(reconnectMaxMs, reconnectBaseMs * 2 ** Math.max(0, attempt - 1)), abort.signal);
      }
      if (typeof handlers.onEnd === "function") handlers.onEnd();
    },
    async disconnect() {
      stopped = true;
      abort.abort();
      try {
        stream?.close?.();
      } catch {
        /* best effort */
      }
      try {
        session?.close?.();
      } catch {
        /* best effort */
      }
    },
    getStats() {
      return { ...stats, ...guards.stats, safeEndpoint };
    },
  };
}

/**
 * Injectable LaserStream / Yellowstone gRPC stream transport wrapper.
 * Never logs or exposes `xToken` / `apiKey` or endpoint query/path tokens in errors or status.
 * Without a `streamFactory` it delegates to the built-in live transports: `wss://` / loopback `ws://` endpoints use
 * `createSolanaWsTransport`, `https://` / loopback `http://` endpoints use `createYellowstoneGrpcTransport`.
 */
export function createYellowstoneStreamTransport({
  endpoint,
  xToken = null,
  provider = "helius-laserstream",
  subscribeRequest = null,
  streamFactory,
  ...liveOptions
} = {}) {
  if (typeof streamFactory !== "function") {
    let scheme = "";
    try {
      scheme = new URL(String(endpoint)).protocol;
    } catch {
      throw new TypeError("createYellowstoneStreamTransport requires an injectable streamFactory or a valid live endpoint");
    }
    const subs = subscribeRequest && typeof subscribeRequest === "object" ? subscribeRequest : {};
    if (scheme === "wss:" || scheme === "ws:") {
      return createSolanaWsTransport({ endpoint, xToken, provider, ...subs, ...liveOptions });
    }
    if (scheme === "https:" || scheme === "http:") {
      return createYellowstoneGrpcTransport({ endpoint, xToken, provider, ...subs, ...liveOptions });
    }
    throw new TypeError("createYellowstoneStreamTransport: endpoint must be wss:// (PubSub) or https:// (gRPC)");
  }
  const safeEndpoint = redactEndpoint(endpoint);
  let activeStream = null;
  let closed = false;

  return {
    name: provider,
    safeEndpoint,
    async connect(handlers) {
      closed = false;
      try {
        activeStream = await streamFactory({
          endpoint,
          xToken,
          provider,
          subscribeRequest,
          onData(msg) {
            if (closed || !msg || typeof msg !== "object") return;
            if (msg.slot != null && !msg.account && !msg.memeFrame) {
              handlers.onHeartbeat({
                slot: msg.slot,
                receivedAtMs: msg.receivedAtMs,
                providerTimestampMs: msg.providerTimestampMs,
              });
              return;
            }
            if (msg.account) {
              handlers.onAccount({ ...msg.account, slot: msg.account.slot ?? msg.slot });
            }
            if (msg.memeFrame) {
              handlers.onMemeFrame(msg.memeFrame);
            }
          },
          onError(err) {
            if (!closed && typeof handlers.onError === "function") {
              handlers.onError(new Error(safeRelayError(err, 220)));
            }
          },
        });
      } catch (err) {
        throw new Error(`Stream connect failed for ${safeEndpoint || "relay"}: ${safeRelayError(err, 180)}`);
      }
    },
    async disconnect() {
      closed = true;
      if (activeStream) {
        const handle = activeStream;
        activeStream = null;
        try {
          if (typeof handle.cancel === "function") await handle.cancel();
          else if (typeof handle.close === "function") await handle.close();
          else if (typeof handle.disconnect === "function") await handle.disconnect();
        } catch {
          /* best effort clean shutdown */
        }
      }
    },
  };
}

// ------------------------------------------------------------------------------------------------------------------
// Main Relay Orchestrator (Shared Cache + Dual Fan-Out + Bounded Queue + GLOBAL_HALT)
// ------------------------------------------------------------------------------------------------------------------
export class SolanaLaserstreamRelay {
  constructor({
    root = DEFAULT_ROOT,
    stateRoot = null,
    relayStateDir = null,
    globalHaltPath = null,
    relayHaltPath = null,
    memeFeedPath = null,
    provider = "helius-laserstream",
    endpoint = null,
    transport = null,
    cache = null,
    maxQueueDepth = 4_096,
    maxDepthSamples = 2_048,
    haltPollMs = 250,
    haltProbeMinIntervalMs = 0,
    statusIntervalMs = 1_000,
    probe = probeFile,
    nowFn = () => Date.now(),
    env = process.env,
    persistStatus = false,
    onEvent = null,
    eventBus = null,
    eventBusCapacity = 8_192,
    feedDurability = FEED_DURABILITY.ASYNC_BATCHED,
    tapeFlushIntervalMs = 25,
    calibrationProbePool = null,
    calibrationOffsetsMs = undefined,
  } = {}) {
    // Hard fail-closed disarmed guard BEFORE any I/O or subscription setup
    enforceRelayDisarmed(env);

    if (!Number.isSafeInteger(maxQueueDepth) || maxQueueDepth < 1) {
      throw new RangeError("maxQueueDepth must be a positive safe integer");
    }

    this.root = path.resolve(root);
    this.stateRoot = path.resolve(stateRoot ?? path.join(this.root, "state", "paper"));
    this.relayStateDir = path.resolve(relayStateDir ?? path.join(this.stateRoot, "sol_laserstream_relay"));
    this.globalHaltPath = path.resolve(globalHaltPath ?? path.join(this.stateRoot, "GLOBAL_HALT"));
    this.relayHaltPath = path.resolve(relayHaltPath ?? path.join(this.relayStateDir, "HALT"));
    this.statusPath = path.join(this.relayStateDir, "relay_status.json");
    this.provider = SUPPORTED_STREAM_PROVIDERS.has(provider) ? provider : "helius-laserstream";
    this.endpoint = redactEndpoint(endpoint);
    this.transport = transport;
    this.probe = probe;
    this.nowFn = nowFn;
    this.env = env;
    this.persistStatus = Boolean(persistStatus);
    this.onEvent = typeof onEvent === "function" ? onEvent : null;
    this.haltPollMs = Math.max(10, Math.trunc(haltPollMs));
    this.haltProbeMinIntervalMs = Math.max(0, Math.trunc(haltProbeMinIntervalMs));
    // W69: with persistStatus the status file is rewritten at this cadence (its `heartbeat_ms` is the fleet supervisor's
    // deadman for the supervised relay: a hung process stops it, a crash removes the writer).
    this.statusIntervalMs = Math.max(100, Math.trunc(statusIntervalMs));
    this._lastStatusWriteMs = -Infinity;
    this._lastHaltProbeAtMs = -Infinity;
    this.maxQueueDepth = maxQueueDepth;
    this.maxDepthSamples = maxDepthSamples;

    this.cache = cache ?? new SharedAccountStateCache({ nowFn });
    this.memeEmitter = new MemeFeedEmitter({
      feedPath: memeFeedPath,
      defaultProvider: this.provider,
      durability: feedDurability,
      tapeFlushIntervalMs,
    });
    // W62 LB11: read-only pool probes near T0 + 24 h so `dead_at_24h.v1` labels become determinate (off without a reader).
    this.calibrationProbePool = typeof calibrationProbePool === "function" ? calibrationProbePool : null;
    this.calibration = this.calibrationProbePool
      ? new DeadAt24hProbeScheduler({
        ...(calibrationOffsetsMs ? { offsetsMs: calibrationOffsetsMs } : {}),
        decisionFloorMs: () => this.memeEmitter.getStats().lastDecisionMs ?? 0,
      })
      : null;
    // In-process ring-buffer fan-out (always on, zero I/O); loopback NDJSON only when a server is attached.
    this.eventBus = eventBus ?? createLowLatencyEventBus({ capacity: eventBusCapacity });
    this._ownsEventBus = !eventBus;
    this._busServers = [];
    this._logsSeen = 0;

    this.state = "INIT";
    this.startedAtMs = null;
    this.stoppedAtMs = null;
    this.haltReason = null;
    this.haltError = null;
    this._haltTimer = null;
    this._solSubscribers = new Set();
    this._memeSubscribers = new Set();
    this._deltaSeq = 0n;

    // Bounded coalescing queue for backpressure tracking
    this._pendingAccounts = new Map(); // address -> latest monotonic update
    this._pendingMemeFrames = [];
    this._queueDepthSamples = [];
    this._backpressure = {
      capacity: maxQueueDepth,
      enqueuedTotal: 0,
      processedTotal: 0,
      coalescedTotal: 0,
      droppedBackpressureTotal: 0,
      maxQueueDepthObserved: 0,
      overflowPolicy: "coalesce_accounts_drop_oldest",
    };

    this._fanOut = {
      solDeltasDelivered: 0,
      solSubscriberErrors: 0,
      memeFramesEmitted: 0,
      memeDeltasDelivered: 0,
      memeSubscriberErrors: 0,
      driftDroppedTotal: 0,
      transportErrors: 0,
      busPublished: 0,
      busErrors: 0,
    };
  }

  _publish(topic, payload, options) {
    try {
      this.eventBus.publish(topic, payload, options);
      this._fanOut.busPublished++;
    } catch (err) {
      this._fanOut.busErrors++;
      this._emitEvent("EVENT_BUS_ERROR", { error: safeRelayError(err, 160) });
    }
  }

  /** Serves this relay's event bus as loopback NDJSON (127.0.0.1 / ::1 TCP or a local socket). */
  async attachEventBusServer(options = {}) {
    const server = await this.eventBus.attachLoopbackServer({ ...options, env: this.env });
    this._busServers.push(server);
    return server;
  }

  get currentQueueDepth() {
    return this._pendingAccounts.size + this._pendingMemeFrames.length;
  }

  _recordQueueSample() {
    const depth = this.currentQueueDepth;
    if (depth > this._backpressure.maxQueueDepthObserved) {
      this._backpressure.maxQueueDepthObserved = depth;
    }
    if (this._queueDepthSamples.length < this.maxDepthSamples) {
      this._queueDepthSamples.push({ tsMs: this.nowFn(), depth });
    }
  }

  _emitEvent(type, fields = {}) {
    if (!this.onEvent) return;
    try {
      this.onEvent(
        scrubRelayDeep({
          schema: RELAY_SCHEMA,
          tsMs: this.nowFn(),
          type,
          state: this.state,
          ...fields,
        }),
      );
    } catch {
      /* observer failure must never break relay */
    }
  }

  _writeStatusIfEnabled() {
    if (!this.persistStatus) return;
    this._lastStatusWriteMs = this.nowFn();
    try {
      const payload = `${serializeJsonSafe(this.getStatus(), 2)}\n`;
      atomicWriteFileSync(this.statusPath, payload, 0o600);
    } catch {
      /* non-fatal status write error */
    }
  }

  /**
   * Fail-closed probe for GLOBAL_HALT or local relay HALT.
   * Only ENOENT means absent; any other filesystem error fails closed as halted.
   */
  checkGlobalHalt({ force = true } = {}) {
    if (this.state === "GLOBAL_HALTED") {
      return { halted: true, reason: this.haltReason || "GLOBAL_HALT", error: this.haltError, path: this.globalHaltPath };
    }
    const now = this.nowFn();
    if (!force && this.haltProbeMinIntervalMs > 0 && now - this._lastHaltProbeAtMs < this.haltProbeMinIntervalMs) {
      return { halted: false, reason: null, error: null, path: null };
    }
    this._lastHaltProbeAtMs = now;
    const g = this.probe(this.globalHaltPath);
    if (g.present) {
      return {
        halted: true,
        reason: g.error ? `GLOBAL_HALT_PROBE_${g.error}` : "GLOBAL_HALT",
        error: g.error,
        path: this.globalHaltPath,
      };
    }
    const local = this.probe(this.relayHaltPath);
    if (local.present) {
      return {
        halted: true,
        reason: local.error ? `RELAY_HALT_PROBE_${local.error}` : "RELAY_HALT",
        error: local.error,
        path: this.relayHaltPath,
      };
    }
    return { halted: false, reason: null, error: null, path: null };
  }

  /** Subscribe a `sol_jito_bot` consumer to ordered account deltas backed by the single shared cache. */
  subscribeSolJito(handler, filter = {}) {
    if (typeof handler !== "function") throw new TypeError("sol_jito subscriber must be a function");
    const sub = {
      handler,
      categories: Array.isArray(filter.categories) ? new Set(filter.categories) : null,
      venues: Array.isArray(filter.venues) ? new Set(filter.venues) : null,
      addresses: Array.isArray(filter.addresses) ? new Set(filter.addresses) : null,
    };
    this._solSubscribers.add(sub);
    return () => this._solSubscribers.delete(sub);
  }

  /** Subscribe a `meme_jito_bot` consumer to validated `feed.jsonl`-schema frames. */
  subscribeMemeJito(handler) {
    if (typeof handler !== "function") throw new TypeError("meme_jito subscriber must be a function");
    this._memeSubscribers.add(handler);
    return () => this._memeSubscribers.delete(handler);
  }

  /** Direct zero-copy, zero-rehash snapshot read for `sol_jito_bot` consumers. */
  getSolJitoSnapshot(addresses = null) {
    return this.cache.getMultiple(addresses);
  }

  checkSlotLiveness(opts = {}) {
    return this.cache.checkSlotLiveness(opts);
  }

  recordHeartbeat(heartbeat) {
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { ok: false, reason: halt.reason };
    }
    const res = this.cache.recordHeartbeat(heartbeat);
    if (res && res.ok !== false) this._publish(BUS_TOPICS.HEARTBEAT, { slot: heartbeat?.slot ?? null, receivedAtMs: heartbeat?.receivedAtMs ?? null });
    return res;
  }

  /** Read-only program log notification (live WS `logsSubscribe`): Drift dropped, everything else fanned out on the bus. */
  recordLogs(event) {
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { ok: false, reason: halt.reason };
    }
    if (!event || typeof event !== "object") return { ok: false, reason: "INVALID_LOGS_EVENT" };
    const logs = Array.isArray(event.logs) ? event.logs : [];
    if (isBlockedProtocol(event.mention) || logs.some((l) => String(l).includes(DRIFT_PROGRAM_ID))) {
      this._fanOut.driftDroppedTotal++;
      return { ok: false, blocked: true, reason: "BLOCKED_PROTOCOL_DRIFT" };
    }
    this._logsSeen++;
    this._publish(BUS_TOPICS.LOGS, event);
    return { ok: true };
  }

  /**
   * Enqueues an account update into the bounded coalescing queue (keeping highest monotonic slot).
   * Rejects Drift immediately before queueing.
   */
  enqueueAccountUpdate(update) {
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { enqueued: false, reason: halt.reason };
    }
    const drift = inspectDriftBlock(update);
    if (drift.blocked) {
      this._fanOut.driftDroppedTotal++;
      this.cache._stats.driftRejected++;
      this._emitEvent("DRIFT_BLOCKED", { field: drift.field, value: drift.value });
      return { enqueued: false, blocked: true, reason: "BLOCKED_PROTOCOL_DRIFT" };
    }

    const address = typeof update?.address === "string"
      ? update.address.trim()
      : typeof update?.pubkey === "string"
        ? update.pubkey.trim()
        : "";
    if (!address) return { enqueued: false, reason: "MISSING_ADDRESS" };

    let nextSlot;
    let nextWriteVersion = null;
    try {
      nextSlot = toStrictBigInt(update.slot, "account.slot", { min: 1n });
    } catch {
      return { enqueued: false, reason: "INVALID_SLOT" };
    }
    try {
      if (update.writeVersion != null) nextWriteVersion = toStrictBigInt(update.writeVersion, "account.writeVersion", { min: 0n });
    } catch {
      return { enqueued: false, reason: "INVALID_WRITE_VERSION" };
    }
    const pending = { ...update, address, _parsedSlot: nextSlot, _parsedWriteVersion: nextWriteVersion };

    const queued = this._pendingAccounts.get(address);
    if (queued) {
      if (nextSlot < queued._parsedSlot) {
        this.cache._stats.slotRegressionsRejected++;
        return { enqueued: false, reason: "SLOT_REGRESSION" };
      }
      if (nextSlot === queued._parsedSlot && queued._parsedWriteVersion !== null &&
          (nextWriteVersion === null || nextWriteVersion <= queued._parsedWriteVersion)) {
        if (nextWriteVersion !== queued._parsedWriteVersion) this.cache._stats.writeVersionRegressionsRejected++;
        return { enqueued: false, reason: nextWriteVersion === queued._parsedWriteVersion ? "DUPLICATE_WRITE_VERSION" : "WRITE_VERSION_REGRESSION" };
      }
      this._pendingAccounts.set(address, pending);
      this._backpressure.coalescedTotal++;
      this._backpressure.enqueuedTotal++;
      this._recordQueueSample();
      return { enqueued: true, coalesced: true, queueDepth: this.currentQueueDepth };
    }

    if (this.currentQueueDepth >= this.maxQueueDepth) {
      const oldestKey = this._pendingAccounts.keys().next().value;
      if (oldestKey !== undefined) {
        this.dropPendingAccount(oldestKey);
        this._backpressure.droppedBackpressureTotal++;
      } else if (this._pendingMemeFrames.length > 0) {
        this._pendingMemeFrames.shift();
        this._backpressure.droppedBackpressureTotal++;
      }
    }

    this._pendingAccounts.set(address, pending);
    this._backpressure.enqueuedTotal++;
    this._recordQueueSample();
    return { enqueued: true, coalesced: false, queueDepth: this.currentQueueDepth };
  }

  dropPendingAccount(address, reason = "QUEUE_OVERFLOW") {
    const update = this._pendingAccounts.get(address);
    this._pendingAccounts.delete(address);
    this.invalidateAccount(address, reason, { slot: update._parsedSlot, writeVersion: update._parsedWriteVersion });
  }

  invalidateAccount(address, reason, watermark = null) {
    const entry = this.cache.get(address);
    this.cache.invalidate(address, watermark);
    if (!entry) return;
    this.publishSolDelta(Object.freeze({
      schema: SOL_DELTA_SCHEMA, seq: ++this._deltaSeq, provider: this.provider,
      address, venue: entry.venue, category: entry.category, slot: watermark?.slot ?? entry.slot,
      writeVersion: watermark?.writeVersion ?? entry.writeVersion, missing: true, reason,
    }));
  }

  invalidateStream() {
    for (const address of this._pendingAccounts.keys()) this.dropPendingAccount(address, "STREAM_DISCONNECTED");
    for (const entry of this.cache.getMultiple()) this.invalidateAccount(entry.address, "STREAM_DISCONNECTED");
    this._pendingMemeFrames.length = 0;
    this.cache.invalidate();
  }

  enqueueMemeFrame(frame) {
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { enqueued: false, reason: halt.reason };
    }
    const drift = inspectDriftBlock(frame);
    if (drift.blocked) {
      this._fanOut.driftDroppedTotal++;
      this._emitEvent("DRIFT_BLOCKED", { field: drift.field, value: drift.value });
      return { enqueued: false, blocked: true, reason: "BLOCKED_PROTOCOL_DRIFT" };
    }
    if (this.currentQueueDepth >= this.maxQueueDepth) {
      if (this._pendingMemeFrames.length > 0) {
        this._pendingMemeFrames.shift();
      } else {
        const oldestKey = this._pendingAccounts.keys().next().value;
        if (oldestKey !== undefined) this.dropPendingAccount(oldestKey);
      }
      this._backpressure.droppedBackpressureTotal++;
    }
    this._pendingMemeFrames.push(frame);
    this._backpressure.enqueuedTotal++;
    this._recordQueueSample();
    return { enqueued: true, queueDepth: this.currentQueueDepth };
  }

  /** Drains up to `maxBatch` queued account updates and meme frames through the shared hot path. */
  drainQueue(maxBatch = 256) {
    const limit = Math.max(1, Math.trunc(maxBatch));
    let processed = 0;
    const results = [];

    while (processed < limit && this._pendingAccounts.size > 0) {
      const first = this._pendingAccounts.entries().next().value;
      if (!first) break;
      const [addr, update] = first;
      this._pendingAccounts.delete(addr);
      const res = this.ingestAccountUpdate(update);
      results.push({ kind: "account", result: res });
      this._backpressure.processedTotal++;
      processed++;
    }

    while (processed < limit && this._pendingMemeFrames.length > 0) {
      const frame = this._pendingMemeFrames.shift();
      const res = this.ingestMemeFrame(frame);
      results.push({ kind: "meme", result: res });
      this._backpressure.processedTotal++;
      processed++;
    }

    this._recordQueueSample();
    return { processed, remaining: this.currentQueueDepth, results };
  }

  /**
   * Synchronously ingests one decoded account update into the single shared cache and fans out
   * ordered delta events to matching `sol_jito_bot` subscribers.
   */
  ingestAccountUpdate(update) {
    if (this.state === "GLOBAL_HALTED" || this.state === "STOPPED") {
      return { accepted: false, reason: this.haltReason || "RELAY_STOPPED" };
    }
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { accepted: false, reason: halt.reason };
    }

    const res = this.cache.upsert(update);
    if (!res.accepted) {
      if (res.reason === "BLOCKED_PROTOCOL_DRIFT") {
        this._fanOut.driftDroppedTotal++;
        this._emitEvent("DRIFT_BLOCKED", { field: res.blockedField, detail: res.detail });
      }
      return res;
    }

    if (res.duplicate) {
      return res;
    }

    const entry = res.entry;
    const delta = Object.freeze({
      schema: SOL_DELTA_SCHEMA,
      seq: ++this._deltaSeq,
      provider: this.provider,
      address: entry.address,
      owner: entry.owner,
      venue: entry.venue,
      category: entry.category,
      slot: entry.slot,
      writeVersion: entry.writeVersion,
      versionId: entry.versionId,
      contentVersionId: entry.contentVersionId,
      dataSha256: entry.dataSha256,
      contentChanged: res.contentChanged,
      lamports: entry.lamports,
      dataLength: entry.dataLength,
      data: entry.data,
      receivedAtMs: entry.updatedAtMs,
      providerTimestampMs: entry.providerTimestampMs,
      decoded: entry.decoded,
    });

    this.publishSolDelta(delta);
    return { ...res, delta };
  }

  publishSolDelta(delta) {
    this._publish(BUS_TOPICS.SOL_DELTA, delta);
    for (const sub of this._solSubscribers) {
      if (sub.categories && !sub.categories.has(delta.category)) continue;
      if (sub.venues && !sub.venues.has(delta.venue)) continue;
      if (sub.addresses && !sub.addresses.has(delta.address)) continue;
      try {
        sub.handler(delta);
        this._fanOut.solDeltasDelivered++;
      } catch (err) {
        this._fanOut.solSubscriberErrors++;
        this._emitEvent("SOL_SUBSCRIBER_ERROR", { error: safeRelayError(err, 180) });
      }
    }
  }

  /**
   * Validates, atomically appends to `feed.jsonl` (if configured), and fans out one launch/trade
   * event frame to `meme_jito_bot` subscribers.
   */
  ingestMemeFrame(rawFrame) {
    if (this.state === "GLOBAL_HALTED" || this.state === "STOPPED") {
      return { ok: false, reason: this.haltReason || "RELAY_STOPPED" };
    }
    const halt = this.checkGlobalHalt({ force: false });
    if (halt.halted) {
      void this._triggerHalt(halt.reason, halt.error);
      return { ok: false, reason: halt.reason };
    }

    const res = this.memeEmitter.emit(rawFrame);
    if (!res.ok) {
      if (res.reason === "BLOCKED_PROTOCOL_DRIFT") {
        this._fanOut.driftDroppedTotal++;
        this._emitEvent("DRIFT_BLOCKED", { detail: res.detail });
      }
      return res;
    }

    this._fanOut.memeFramesEmitted++;
    this.calibration?.track(res.frame.launch, res.frame);
    this._publish(BUS_TOPICS.MEME_FRAME, res.frame, { line: res.line });
    for (const handler of this._memeSubscribers) {
      try {
        handler(res.frame, res.line);
        this._fanOut.memeDeltasDelivered++;
      } catch (err) {
        this._fanOut.memeSubscriberErrors++;
        this._emitEvent("MEME_SUBSCRIBER_ERROR", { error: safeRelayError(err, 180) });
      }
    }
    return res;
  }

  /** Run the shield-calibration probes due now (no-op without a pool reader or while halted). */
  async runCalibrationProbes(nowMs = this.nowFn()) {
    if (!this.calibration || this.state === "GLOBAL_HALTED" || this.state === "STOPPED") return null;
    return this.calibration.runDue({
      nowMs, probePool: this.calibrationProbePool, ingest: (frame) => this.ingestMemeFrame(frame), provider: this.provider,
    });
  }

  async _triggerHalt(reason, error = null) {
    if (this.state === "GLOBAL_HALTED") return;
    this.state = "GLOBAL_HALTED";
    this.haltReason = reason;
    this.haltError = error;
    this.stoppedAtMs = this.nowFn();
    this._pendingAccounts.clear();
    this._pendingMemeFrames.length = 0;
    if (this._haltTimer) {
      clearInterval(this._haltTimer);
      this._haltTimer = null;
    }
    if (this.transport && typeof this.transport.disconnect === "function") {
      try {
        await this.transport.disconnect();
      } catch {
        /* best effort disconnect */
      }
    }
    // Frames accepted before the halt stay durable: flush the tape (never drop accepted lines).
    try {
      await this.memeEmitter.flush();
    } catch (err) {
      this._emitEvent("TAPE_FLUSH_ERROR", { error: safeRelayError(err, 160) });
    }
    this._emitEvent("GLOBAL_HALT_SHUTDOWN", { reason, error });
    this._writeStatusIfEnabled();
  }

  async start() {
    enforceRelayDisarmed(this.env);
    const halt = this.checkGlobalHalt();
    if (halt.halted) {
      await this._triggerHalt(halt.reason, halt.error);
      return { ok: false, halted: true, reason: halt.reason, exitCode: EXIT.GLOBAL_HALT };
    }

    this.state = "RUNNING";
    this.startedAtMs = this.nowFn();
    this._emitEvent("RELAY_STARTED", { provider: this.provider, endpoint: this.endpoint });
    this._writeStatusIfEnabled();

    this._haltTimer = setInterval(() => {
      const check = this.checkGlobalHalt();
      if (check.halted) {
        void this._triggerHalt(check.reason, check.error);
        return;
      }
      if (this.persistStatus && this.nowFn() - this._lastStatusWriteMs >= this.statusIntervalMs) this._writeStatusIfEnabled();
      if (this.calibration?.pending()) {
        void this.runCalibrationProbes().catch(() => {});
      }
    }, Math.min(this.haltPollMs, this.statusIntervalMs));
    if (typeof this._haltTimer.unref === "function") {
      this._haltTimer.unref();
    }

    if (this.transport && typeof this.transport.connect === "function") {
      await this.transport.connect({
        onAccount: (update) => {
          this.enqueueAccountUpdate(update);
          this.drainQueue(64);
        },
        onMemeFrame: (frame) => {
          this.enqueueMemeFrame(frame);
          this.drainQueue(64);
        },
        onHeartbeat: (hb) => {
          this.recordHeartbeat(hb);
        },
        onLogs: (ev) => {
          this.recordLogs(ev);
        },
        onError: (err) => {
          this._fanOut.transportErrors++;
          this._emitEvent("TRANSPORT_ERROR", { error: safeRelayError(err, 220) });
        },
        onDisconnect: () => {
          this.invalidateStream();
          this._emitEvent("TRANSPORT_DISCONNECTED", {});
        },
        onEnd: () => {
          this._emitEvent("TRANSPORT_ENDED", {});
        },
      });
    }

    this._writeStatusIfEnabled();
    return {
      ok: this.state !== "GLOBAL_HALTED",
      halted: this.state === "GLOBAL_HALTED",
      reason: this.haltReason,
      exitCode: this.state === "GLOBAL_HALTED" ? EXIT.GLOBAL_HALT : EXIT.OK,
    };
  }

  async stop(reason = "shutdown") {
    if (this._haltTimer) {
      clearInterval(this._haltTimer);
      this._haltTimer = null;
    }
    if (this.transport && typeof this.transport.disconnect === "function") {
      try {
        await this.transport.disconnect();
      } catch {
        /* best effort */
      }
    }
    if (this.state !== "GLOBAL_HALTED") {
      this.state = "STOPPED";
      this.stoppedAtMs = this.nowFn();
    }
    try {
      await this.memeEmitter.close();
    } catch (err) {
      this.tapeError = safeRelayError(err, 160);
      this._emitEvent("TAPE_FLUSH_ERROR", { error: this.tapeError });
    }
    while (this._busServers.length) {
      const server = this._busServers.pop();
      try {
        await server.close();
      } catch {
        /* best effort */
      }
    }
    if (this._ownsEventBus) await this.eventBus.close();
    this._emitEvent("RELAY_STOPPED", { reason });
    this._writeStatusIfEnabled();
    return this.getStatus();
  }

  getQueueDepthSamples() {
    return this._queueDepthSamples.slice();
  }

  getStatus() {
    const liveness = this.cache.checkSlotLiveness({ nowMs: this.nowFn() });
    const rssBytes = process.memoryUsage().rss;
    return scrubRelayDeep({
      schema: RELAY_STATUS_SCHEMA,
      version: RELAY_VERSION,
      heartbeat_ms: this.nowFn(),
      state: this.state,
      mode: "DISARMED_READ_ONLY_RELAY",
      disarmed: true,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      provider: this.provider,
      endpoint: this.endpoint,
      startedAtMs: this.startedAtMs,
      stoppedAtMs: this.stoppedAtMs,
      halt: {
        halted: this.state === "GLOBAL_HALTED",
        reason: this.haltReason,
        error: this.haltError,
      },
      liveness,
      cache: this.cache.getStats(),
      backpressure: {
        ...this._backpressure,
        currentQueueDepth: this.currentQueueDepth,
        sampleCount: this._queueDepthSamples.length,
      },
      fanOut: {
        solSubscribers: this._solSubscribers.size,
        memeSubscribers: this._memeSubscribers.size,
        ...this._fanOut,
        memeFeed: this.memeEmitter.getStats(),
        logsSeen: this._logsSeen,
      },
      calibration: this.calibration ? this.calibration.getStats() : null,
      eventBus: this.eventBus.getStats(),
      ...(this.tapeError ? { tapeError: this.tapeError } : {}),
      ...(this.transport && typeof this.transport.getStats === "function" ? { transport: this.transport.getStats() } : {}),
      memory: {
        rssBytes,
        rssMb: Number((rssBytes / (1024 * 1024)).toFixed(2)),
      },
    });
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Sample Fixture Builder (for `--sample` / `--once` smoke verification)
// ------------------------------------------------------------------------------------------------------------------
export function buildSampleRelayFrames(baseSlot = 310_000_100n, epochMs = 1_800_000_000_000) {
  const clockBuf = Buffer.alloc(40);
  clockBuf.writeBigUInt64LE(baseSlot, 0);
  clockBuf.writeBigInt64LE(BigInt(Math.floor(epochMs / 1000)) - 10_000n, 8);
  clockBuf.writeBigUInt64LE(715n, 16);
  clockBuf.writeBigUInt64LE(716n, 24);
  clockBuf.writeBigInt64LE(BigInt(Math.floor(epochMs / 1000)), 32);

  const orcaBuf = Buffer.alloc(128);
  orcaBuf.writeUInt16LE(64, 41);
  orcaBuf.writeUInt16LE(400, 45);
  orcaBuf.writeUInt16LE(1300, 47);
  orcaBuf.writeBigUInt64LE(5_000_000_000_000n, 49);
  orcaBuf.writeBigUInt64LE(0n, 57);
  orcaBuf.writeBigUInt64LE(0n, 65);
  orcaBuf.writeBigUInt64LE(1n, 73);
  orcaBuf.writeInt32LE(120, 81);

  const at = (slot, offsetMs, index = 0) => ({ slot: Number(slot), ms: epochMs + offsetMs, index });
  const launch = {
    kind: "launch",
    ref: "relay-sample-launch",
    at: at(baseSlot, 0),
    chain: "solana",
    venue: "pump.fun",
    asset: "SampleMintRelay1111111111111111111111111111",
    deployer: "SampleDevRelay11111111111111111111111111111",
    supply: "1000000000",
    earlierSuccess: true,
    socialsPresent: true,
    metadataBps: "9200",
  };
  const auth = {
    kind: "authority",
    ref: "relay-sample-auth",
    at: at(baseSlot, 0, 1),
    mintLive: false,
    freezeLive: false,
    lpLocked: true,
  };

  return [
    {
      kind: "account",
      payload: {
        address: SYSVAR_CLOCK_PUBKEY,
        owner: SYSVAR_CLOCK_PUBKEY,
        slot: baseSlot,
        lamports: 1_169_280n,
        data: clockBuf,
        receivedAtMs: epochMs,
      },
    },
    {
      kind: "account",
      payload: {
        address: "OrcaPoolJitoSol11111111111111111111111111111",
        owner: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
        slot: baseSlot + 1n,
        lamports: 5_000_000n,
        data: orcaBuf,
        receivedAtMs: epochMs + 400,
        decoded: { lstSymbol: "JitoSOL", dexSpotSolPerLst: "1157800000" },
      },
    },
    {
      kind: "meme",
      payload: {
        provider: "helius-laserstream",
        launch,
        decision: at(baseSlot + 1n, 415),
        events: [auth],
        complete: true,
      },
    },
  ];
}

// ------------------------------------------------------------------------------------------------------------------
// CLI Entrypoint
// ------------------------------------------------------------------------------------------------------------------
export const RELAY_MODES = Object.freeze(["replay", "sample", "live-ws", "live-grpc"]);
export const DEFAULT_ENDPOINT_ENV = "SOL_RELAY_ENDPOINT";
export const DEFAULT_X_TOKEN_ENV = "SOL_RELAY_X_TOKEN";
const ENV_NAME_RE = /^[A-Z_][A-Z0-9_]{0,63}$/;

function splitKeys(raw, flag) {
  if (!raw) throw new RangeError(`${flag} requires a comma-separated list`);
  return String(raw)
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

export function parseRelayCliArgs(argv = []) {
  const opts = {
    once: false,
    sample: false,
    json: false,
    root: DEFAULT_ROOT,
    stateDir: null,
    memeFeed: null,
    help: false,
    mode: "replay",
    endpoint: null,
    endpointEnv: DEFAULT_ENDPOINT_ENV,
    xTokenEnv: DEFAULT_X_TOKEN_ENV,
    accounts: [],
    programs: [],
    logsMentions: [],
    commitment: "processed",
    durationSec: null,
    eventBusPort: null,
    eventBusSocket: null,
    feedDurability: FEED_DURABILITY.ASYNC_BATCHED,
    tapeFlushMs: 25,
  };
  const value = (i, flag) => {
    const v = argv[i];
    if (v === undefined || v === null || String(v).startsWith("--")) throw new RangeError(`${flag} requires a value`);
    return String(v);
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = String(argv[i]);
    if (arg === "--once") opts.once = true;
    else if (arg === "--sample") {
      opts.sample = true;
      opts.once = true;
      opts.mode = "sample";
    } else if (arg === "--json") opts.json = true;
    else if (arg === "--help" || arg === "-h") opts.help = true;
    else if (arg === "--root") opts.root = path.resolve(value(++i, "--root"));
    else if (arg === "--state-dir") opts.stateDir = path.resolve(value(++i, "--state-dir"));
    else if (arg === "--meme-feed") opts.memeFeed = path.resolve(value(++i, "--meme-feed"));
    else if (arg === "--mode") {
      const m = value(++i, "--mode");
      if (!RELAY_MODES.includes(m)) throw new RangeError(`--mode must be one of ${RELAY_MODES.join(", ")}`);
      opts.mode = m;
      if (m === "sample") {
        opts.sample = true;
        opts.once = true;
      }
    } else if (arg === "--endpoint") opts.endpoint = value(++i, "--endpoint");
    else if (arg === "--endpoint-env" || arg === "--x-token-env") {
      const name = value(++i, arg);
      if (!ENV_NAME_RE.test(name)) throw new RangeError(`${arg} must name an environment variable`);
      if (arg === "--endpoint-env") opts.endpointEnv = name;
      else opts.xTokenEnv = name;
    } else if (arg === "--accounts") opts.accounts = splitKeys(value(++i, arg), arg);
    else if (arg === "--programs") opts.programs = splitKeys(value(++i, arg), arg);
    else if (arg === "--logs-mentions") opts.logsMentions = splitKeys(value(++i, arg), arg);
    else if (arg === "--commitment") {
      const c = value(++i, arg);
      if (!STREAM_COMMITMENTS.has(c)) throw new RangeError("--commitment must be processed, confirmed or finalized");
      opts.commitment = c;
    } else if (arg === "--duration-sec") {
      const n = Number(value(++i, arg));
      if (!Number.isFinite(n) || n <= 0 || n > 86_400) throw new RangeError("--duration-sec must be in (0, 86400]");
      opts.durationSec = n;
    } else if (arg === "--event-bus-port") {
      const n = Number(value(++i, arg));
      if (!Number.isSafeInteger(n) || n < 0 || n > 65_535) throw new RangeError("--event-bus-port must be 0-65535");
      opts.eventBusPort = n;
    } else if (arg === "--event-bus-socket") opts.eventBusSocket = value(++i, arg);
    else if (arg === "--feed-durability") {
      const d = value(++i, arg);
      if (d !== FEED_DURABILITY.ASYNC_BATCHED && d !== FEED_DURABILITY.SYNC_FSYNC) {
        throw new RangeError(`--feed-durability must be ${FEED_DURABILITY.ASYNC_BATCHED} or ${FEED_DURABILITY.SYNC_FSYNC}`);
      }
      opts.feedDurability = d;
    } else if (arg === "--tape-flush-ms") {
      const n = Number(value(++i, arg));
      if (!Number.isSafeInteger(n) || n < 1 || n > 60_000) throw new RangeError("--tape-flush-ms must be 1-60000");
      opts.tapeFlushMs = n;
    } else {
      throw new RangeError(`Unknown option: ${redactRelaySecrets(arg).slice(0, 64)}`);
    }
  }
  if (opts.eventBusPort !== null && opts.eventBusSocket !== null) {
    throw new RangeError("use one of --event-bus-port or --event-bus-socket");
  }
  if (opts.mode.startsWith("live-") && opts.sample) throw new RangeError("--sample cannot be combined with a live mode");
  return opts;
}

export const RELAY_USAGE =
  "Usage: node deploy/solana_laserstream_relay.mjs [--sample | --mode replay|sample|live-ws|live-grpc] [--once]\n" +
  "       [--endpoint-env NAME (default SOL_RELAY_ENDPOINT) | --endpoint URL] [--x-token-env NAME (default SOL_RELAY_X_TOKEN)]\n" +
  "       [--accounts K1,K2] [--programs P1,P2] [--logs-mentions K1] [--commitment processed|confirmed|finalized]\n" +
  "       [--duration-sec N] [--event-bus-port N | --event-bus-socket PATH] [--meme-feed FILE]\n" +
  "       [--feed-durability async-batched|sync-fsync] [--tape-flush-ms N] [--root DIR] [--state-dir DIR] [--json]\n" +
  "Live modes are read-only and disarmed (SOL_RELAY_LIVE_ARMED / SOL_JITO_LIVE_ARMED / MEME_JITO_LIVE_ARMED must be 0).\n" +
  "Prefer --endpoint-env over --endpoint so provider tokens never appear in the process list.\n";

/**
 * W69: the supervised relay (deploy/fleet_supervisor.mjs `sol_laserstream_relay`) takes its settings from its scoped env,
 * as CLI defaults that explicit arguments override: SOL_RELAY_STREAM, SOL_RELAY_EVENT_BUS_PORT | SOL_RELAY_EVENT_BUS_SOCKET,
 * SOL_RELAY_PROGRAMS, SOL_RELAY_ACCOUNTS, SOL_RELAY_LOGS_MENTIONS, SOL_RELAY_COMMITMENT, SOL_RELAY_MEME_FEED, and
 * APEX_FLEET_STATE_DIR as the status directory (relay_status.json, rewritten every second). Endpoint and x-token stay in
 * SOL_RELAY_ENDPOINT / SOL_RELAY_X_TOKEN (read by name, never put on the command line).
 */
export function relayArgvFromEnv(env = process.env) {
  const out = [];
  const val = (k) => (env?.[k] === undefined || env?.[k] === null ? "" : String(env[k]).trim());
  const pairs = [
    ["SOL_RELAY_STREAM", "--mode"],
    ["SOL_RELAY_EVENT_BUS_PORT", "--event-bus-port"],
    ["SOL_RELAY_EVENT_BUS_SOCKET", "--event-bus-socket"],
    ["SOL_RELAY_PROGRAMS", "--programs"],
    ["SOL_RELAY_ACCOUNTS", "--accounts"],
    ["SOL_RELAY_LOGS_MENTIONS", "--logs-mentions"],
    ["SOL_RELAY_COMMITMENT", "--commitment"],
    ["SOL_RELAY_MEME_FEED", "--meme-feed"],
    ["APEX_FLEET_STATE_DIR", "--state-dir"],
  ];
  for (const [k, flag] of pairs) if (val(k)) out.push(flag, val(k));
  return out;
}

/** Builds the transport for a parsed CLI (`transportFactory` lets tests inject a fake live transport). */
export function buildRelayTransport(opts, env = process.env, { transportFactory = null } = {}) {
  if (!opts.mode.startsWith("live-")) {
    return createReplayTransport({ frames: opts.sample ? buildSampleRelayFrames() : [] });
  }
  const endpoint = opts.endpoint ?? env?.[opts.endpointEnv] ?? null;
  if (!endpoint) throw new RangeError(`live mode needs an endpoint (set ${opts.endpointEnv} or pass --endpoint)`);
  const xToken = env?.[opts.xTokenEnv] ? String(env[opts.xTokenEnv]) : null;
  if (typeof transportFactory === "function") return transportFactory({ mode: opts.mode, endpoint, xToken, opts });
  if (opts.mode === "live-ws") {
    return createSolanaWsTransport({
      endpoint,
      xToken,
      accounts: opts.accounts,
      programs: opts.programs,
      logsMentions: opts.logsMentions,
      commitment: opts.commitment,
    });
  }
  return createYellowstoneGrpcTransport({
    endpoint,
    xToken,
    accounts: opts.accounts,
    owners: opts.programs,
    commitment: opts.commitment,
  });
}

export async function main(argv = process.argv.slice(2), env = process.env, deps = {}) {
  const stdout = deps.stdout ?? process.stdout;
  let opts;
  let transport;
  try {
    // Disarmed guard FIRST: a non-"0" arming flag exits 2 before any argument parsing, network or disk I/O.
    enforceRelayDisarmed(env);
    const supervised = env?.APEX_FLEET_SUPERVISED === "1";
    opts = parseRelayCliArgs(supervised ? [...relayArgvFromEnv(env), ...argv] : argv);
    if (opts.help) {
      stdout.write(RELAY_USAGE);
      return EXIT.OK;
    }
    // A supervised relay with no live stream would exit at once (replay of nothing) and leave the bots polling unnoticed.
    if (supervised && !opts.mode.startsWith("live-")) throw new RangeError("the supervised relay needs SOL_RELAY_STREAM=live-grpc or live-ws");
    transport = buildRelayTransport(opts, env, deps);
  } catch (err) {
    process.stderr.write(`[solana_laserstream_relay] ${safeRelayError(err, 220)}\n`);
    return EXIT.USAGE;
  }

  const relay = new SolanaLaserstreamRelay({
    root: opts.root,
    relayStateDir: opts.stateDir,
    memeFeedPath: opts.memeFeed,
    provider: opts.mode === "live-grpc" ? "yellowstone" : "helius-laserstream",
    endpoint: opts.mode.startsWith("live-") ? (opts.endpoint ?? env?.[opts.endpointEnv] ?? null) : null,
    transport,
    env,
    persistStatus: Boolean(opts.stateDir),
    feedDurability: opts.feedDurability,
    tapeFlushIntervalMs: opts.tapeFlushMs,
  });

  if (opts.eventBusPort !== null || opts.eventBusSocket !== null) {
    try {
      const server = await relay.attachEventBusServer(
        opts.eventBusSocket !== null ? { socketPath: opts.eventBusSocket } : { port: opts.eventBusPort },
      );
      process.stderr.write(`[solana_laserstream_relay] event bus on ${JSON.stringify(server.address)}\n`);
    } catch (err) {
      process.stderr.write(`[solana_laserstream_relay] ${safeRelayError(err, 220)}\n`);
      await relay.stop("event_bus_failed");
      return EXIT.FAILED;
    }
  }

  let durationTimer = null;
  const signals = [];
  let stoppedBy = null;
  const stopWith = (reason) => {
    stoppedBy = reason;
    void relay.stop(reason);
  };
  if (opts.durationSec !== null) {
    durationTimer = setTimeout(() => stopWith("duration_elapsed"), Math.round(opts.durationSec * 1000));
  }
  if (opts.mode.startsWith("live-")) {
    for (const sig of ["SIGINT", "SIGTERM"]) {
      const h = () => stopWith(sig.toLowerCase());
      process.once(sig, h);
      signals.push([sig, h]);
    }
  }

  const startRes = await relay.start();
  if (durationTimer) clearTimeout(durationTimer);
  for (const [sig, h] of signals) process.removeListener(sig, h);
  const status = await relay.stop(startRes.halted ? "global_halt" : opts.mode.startsWith("live-") ? "stream_ended" : "once_complete");
  if (opts.json || opts.once || opts.mode.startsWith("live-")) {
    stdout.write(`${serializeJsonSafe(status, opts.json ? 0 : 2)}\n`);
  }
  if (startRes.exitCode === EXIT.OK && status.tapeError) return EXIT.FAILED;
  // W69: a supervised live stream that ended is a failure (the supervisor restarts it with backoff), never a clean
  // COMPLETED that would leave the bots on their poll fallback for good.
  if (startRes.exitCode === EXIT.OK && env?.APEX_FLEET_SUPERVISED === "1" && opts.mode.startsWith("live-") && stoppedBy === null) return EXIT.FAILED;
  return startRes.exitCode;
}

const isMain =
  process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url;
if (isMain) {
  const code = await main();
  process.exitCode = code;
}
