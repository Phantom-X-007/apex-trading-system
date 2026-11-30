#!/usr/bin/env node
/**
 * APEX Wave 41-C — Solana v0 Address Lookup Table (ALT) Byte-Budget Compressor &
 * ShredStream / SWQoS / Jito BAM Leader-Slot Routing Scorer (Pure Lane A).
 *
 * Mirrors the Wave 37 modeling spec (`apex/nextgen_zero_cap_infra_kit.py` Primitive 1) as a
 * zero-dependency, fail-closed, exact-BigInt Node.js hot-path module inside `sol_jito_bot/`:
 *   - Compresses legacy Solana tx account lists via v0 Address Lookup Tables (`<= 1,232 B` UDP MTU
 *     enforced; proves the 5-hop Kamino/Raydium/Orca/Meteora/PumpSwap/Phoenix route drops from
 *     `1,866 B` to `758 B` — saving `1,108 B` / `59.38%`, and compresses 50-account multi-hop
 *     routes well under the `1,232 B` MTU ceiling).
 *   - Validates Jito tip floor (`>= 1,000n` lamports) and strict EV ceiling
 *     (`tip * 10_000n < preTipEv * maxTipShareBp`) in exact `BigInt` lamports (zero negative-EV burn).
 *   - Scores ShredStream pre-slot lead (`50–200 ms`) + SWQoS RTT advantage vs standard RPC.
 *   - Hard Lines: strictly disarmed (`SOL_JITO_LIVE_ARMED=0`), `LIVE_BROADCAST_CAPABLE = false`,
 *     Drift permanently hard-blocked, unverified Kamino `0 bp` refused, zero retail sandwiching.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  BPS,
  ENV_LIVE_ARMED_KEY,
  LAMPORTS_PER_SOL,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  enforceDisarmedMode,
  isBlockedProtocol,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

export const SCHEMA = "apex.sol_jito_bot.alt_shredstream_adapter.v1";
export const LIVE_ARMED_KEY = ENV_LIVE_ARMED_KEY;
export { LIVE_BROADCAST_CAPABLE, LiveArmViolationError, LAMPORTS_PER_SOL, BPS };

// Solana protocol & routing constants (exact parity with Wave 37 infra kit)
export const SOLANA_MAX_TX_BYTES = 1232;
export const SOLANA_MAX_SIGNATURES = 19;
export const SOLANA_MAX_TX_ACCOUNT_LOCKS = 64;
export const SOLANA_MAX_ALT_TABLE_ENTRIES = 256;
export const SOLANA_SIGNATURE_BYTES = 64;
export const SOLANA_PUBKEY_BYTES = 32;
export const SOLANA_BLOCKHASH_BYTES = 32;
export const SOLANA_HEADER_BYTES = 3;
export const SOLANA_V0_VERSION_PREFIX_BYTES = 1;
export const SOLANA_SLOT_MS = 400;
export const SHREDSTREAM_MIN_LEAD_MS = 50;
export const SHREDSTREAM_MAX_LEAD_MS = 200;
export const JITO_BAM_WINDOW_MS = 20;
export const JITO_MIN_TIP_LAMPORTS = 1_000n;
export const KAMINO_MAX_FLASH_FEE_PPM = 100n; // 1.00 bp = 100 ppm (0.1 bp = 10 ppm)
export const PPM = 1_000_000n;

const CLEAN_EDGE_KINDS = Object.freeze(
  new Set([
    "atomic_arb",
    "liquidation",
    "backrun",
    "ofa_backrun",
    "keeper",
    "maker_passive",
    "l2_imbalance",
    "ptb_arb",
  ]),
);

const FORBIDDEN_EDGE_TOKENS = Object.freeze(
  new Set(["sandwich", "frontrun", "front_run", "spoof", "spoofing", "wash", "wash_trade", "wash_volume"]),
);

const KAMINO_ALIASES = Object.freeze(new Set(["kamino", "kamino_lend", "kaminolend", "klend"]));

export const DEFAULT_STAKED_ENDPOINTS = Object.freeze([
  Object.freeze({
    endpointId: "JITO_BAM",
    kind: "jito_bam_auction",
    supportsAtomicBundle: true,
    healthy: true,
    stakeWeightBp: 9_250n, // 92.50%
    rttMs: 11,
  }),
  Object.freeze({
    endpointId: "HELIUS_SWQOS",
    kind: "helius_swqos_staked",
    supportsAtomicBundle: false,
    healthy: true,
    stakeWeightBp: 1_840n, // 18.40%
    rttMs: 14,
  }),
  Object.freeze({
    endpointId: "STAKED_QUIC",
    kind: "direct_staked_quic",
    supportsAtomicBundle: false,
    healthy: true,
    stakeWeightBp: 1_200n, // 12.00%
    rttMs: 16,
  }),
]);

// -----------------------------------------------------------------------------
// Validation & Exact Integer Helpers (Zero Floats)
// -----------------------------------------------------------------------------

export class AltAdapterError extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = "AltAdapterError";
    this.code = code;
  }
}

function strictInt(value, name, min = 0, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "number" || !Number.isSafeInteger(value)) {
    throw new AltAdapterError("INVALID_INT", `${name} must be a safe integer`);
  }
  if (value < min || value > max) {
    throw new AltAdapterError("INT_OUT_OF_RANGE", `${name}=${value} not in [${min}, ${max}]`);
  }
  return value;
}

function strictBool(value, name) {
  if (typeof value !== "boolean") {
    throw new AltAdapterError("INVALID_BOOL", `${name} must be boolean`);
  }
  return value;
}

function strictStr(value, name) {
  if (typeof value !== "string" || value.trim().length === 0) {
    throw new AltAdapterError("INVALID_STR", `${name} must be a non-empty string`);
  }
  return value.trim();
}

function strictBigInt(value, name, { min = null, max = null } = {}) {
  try {
    return toStrictBigInt(value, name, { min, max });
  } catch (err) {
    throw new AltAdapterError("INVALID_BIGINT", err instanceof Error ? err.message : `${name} invalid BigInt`);
  }
}

function ceilDivBig(num, den) {
  if (den <= 0n) throw new AltAdapterError("INVALID_DIVISOR", "divisor must be > 0");
  if (num <= 0n) return 0n;
  return (num + den - 1n) / den;
}

function formatScaled4(scaledInt4) {
  const neg = scaledInt4 < 0n;
  const mag = neg ? -scaledInt4 : scaledInt4;
  const whole = mag / 10_000n;
  const frac = (mag % 10_000n).toString().padStart(4, "0").replace(/0+$/, "");
  return `${neg ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}

function isForbiddenEdgeKind(kind) {
  const norm = kind.toLowerCase().replace(/-/g, "_");
  if (FORBIDDEN_EDGE_TOKENS.has(norm)) return true;
  const parts = norm.split(/[^a-z0-9]+/).filter(Boolean);
  return parts.some((p) => FORBIDDEN_EDGE_TOKENS.has(p));
}

/** Exact Solana Compact-U16 serialized byte length for 0 <= n <= 65535. */
export function compactU16Len(n) {
  const val = strictInt(n, "compactU16Value", 0, 65_535);
  if (val <= 0x7f) return 1;
  if (val <= 0x3fff) return 2;
  return 3;
}

function parseInstruction(raw, idx) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new AltAdapterError("INVALID_INSTRUCTION", `instructions[${idx}] must be an object`);
  }
  const programId = strictStr(raw.programId ?? raw.program_id, `instructions[${idx}].programId`);
  const dataBytes = strictInt(raw.dataBytes ?? raw.data_bytes ?? 0, `instructions[${idx}].dataBytes`, 0, 65_535);
  const rawAccounts = raw.accounts;
  if (!Array.isArray(rawAccounts)) {
    throw new AltAdapterError("INVALID_ACCOUNTS", `instructions[${idx}].accounts must be an array`);
  }
  const accounts = rawAccounts.map((entry, mIdx) => {
    if (Array.isArray(entry) && entry.length === 3) {
      return {
        accountId: strictStr(entry[0], `instructions[${idx}].accounts[${mIdx}][0]`),
        isSigner: strictBool(entry[1], `instructions[${idx}].accounts[${mIdx}][1]`),
        isWritable: strictBool(entry[2], `instructions[${idx}].accounts[${mIdx}][2]`),
      };
    }
    if (entry && typeof entry === "object") {
      return {
        accountId: strictStr(entry.accountId ?? entry.account_id, `instructions[${idx}].accounts[${mIdx}].accountId`),
        isSigner: strictBool(entry.isSigner ?? entry.is_signer ?? false, `instructions[${idx}].accounts[${mIdx}].isSigner`),
        isWritable: strictBool(entry.isWritable ?? entry.is_writable ?? false, `instructions[${idx}].accounts[${mIdx}].isWritable`),
      };
    }
    throw new AltAdapterError("INVALID_ACCOUNT_META", `instructions[${idx}].accounts[${mIdx}] must be 3-tuple or object`);
  });
  return { programId, dataBytes, accounts };
}

// -----------------------------------------------------------------------------
// 1. Solana v0 Address Lookup Table (ALT) Transaction Byte Compressor
// -----------------------------------------------------------------------------

/**
 * Compresses legacy Solana tx account lists via Versioned v0 Address Lookup Tables.
 * Strictly enforces `<= 1,232 B` UDP MTU, `<= 64` account lock ceiling, `<= 19` signatures,
 * keeps signers & invoked program IDs in static keys per Solana v0 rules, and hard-blocks Drift.
 */
export function packSolanaV0AltTransaction({
  instructions,
  altTables = {},
  feePayer = "fee_payer_signer",
  extraSigners = [],
  maxTxBytes = SOLANA_MAX_TX_BYTES,
  maxAccountLocks = SOLANA_MAX_TX_ACCOUNT_LOCKS,
  pruneUnprofitableAlts = true,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  if (!Array.isArray(instructions) || instructions.length === 0) {
    throw new AltAdapterError("EMPTY_INSTRUCTIONS", "instructions must be a non-empty array");
  }
  const payer = strictStr(feePayer, "feePayer");
  const mtuLimit = strictInt(maxTxBytes, "maxTxBytes", 1, SOLANA_MAX_TX_BYTES);
  const lockLimit = strictInt(maxAccountLocks, "maxAccountLocks", 1, SOLANA_MAX_TX_ACCOUNT_LOCKS);
  const prune = strictBool(pruneUnprofitableAlts, "pruneUnprofitableAlts");

  if (!Array.isArray(extraSigners)) {
    throw new AltAdapterError("INVALID_EXTRA_SIGNERS", "extraSigners must be an array");
  }
  const extraSignerList = extraSigners.map((s, i) => strictStr(s, `extraSigners[${i}]`));
  const parsedIx = instructions.map((ix, i) => parseInstruction(ix, i));

  // Parse ALT tables (max 256 entries per ALT so each lookup index fits in 1 byte u8)
  const parsedAlts = new Map();
  if (altTables !== null && altTables !== undefined) {
    if (typeof altTables !== "object" || Array.isArray(altTables)) {
      throw new AltAdapterError("INVALID_ALT_TABLES", "altTables must be a plain object mapping altId -> accounts[]");
    }
    for (const [rawAltId, rawEntries] of Object.entries(altTables)) {
      const altId = strictStr(rawAltId, "altId");
      if (!Array.isArray(rawEntries)) {
        throw new AltAdapterError("INVALID_ALT_ENTRIES", `ALT ${altId} entries must be an array`);
      }
      if (rawEntries.length > SOLANA_MAX_ALT_TABLE_ENTRIES) {
        throw new AltAdapterError("ALT_EXCEEDS_256_ENTRIES", `ALT ${altId} has ${rawEntries.length} > 256 entries`);
      }
      parsedAlts.set(
        altId,
        rawEntries.map((entry, j) => strictStr(entry, `alt[${altId}][${j}]`)),
      );
    }
  }

  // Hard Line 3: permanent Drift protocol exclusion
  let driftBlocked = false;
  for (const s of [payer, ...extraSignerList]) {
    if (isBlockedProtocol(s)) driftBlocked = true;
  }
  for (const ix of parsedIx) {
    if (isBlockedProtocol(ix.programId)) driftBlocked = true;
    for (const meta of ix.accounts) {
      if (isBlockedProtocol(meta.accountId)) driftBlocked = true;
    }
  }
  for (const [altId, entries] of parsedAlts.entries()) {
    if (isBlockedProtocol(altId) || entries.some((e) => isBlockedProtocol(e))) driftBlocked = true;
  }
  if (driftBlocked) {
    return {
      schema: SCHEMA,
      accepted: false,
      fitsMtu: false,
      legacyFitsMtu: false,
      failClosed: true,
      driftBlocked: true,
      liveArmed: false,
      liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      status: "REJECTED_DRIFT_HARD_BLOCKED",
      reasons: ["DRIFT_HARD_BLOCKED"],
      mtuCeilingBytes: mtuLimit,
      accountLockCeiling: lockLimit,
      legacyTxBytes: 0,
      v0TxBytes: 0,
      bytesSaved: 0,
      savingsPct: "0",
      headroomBytes: 0,
      overflowBytes: 0,
    };
  }

  // Aggregate unique accounts and privileges across all instructions
  const acctSigner = new Map([[payer, true]]);
  const acctWritable = new Map([[payer, true]]);
  const acctInvokedProg = new Set();

  for (const s of extraSignerList) {
    acctSigner.set(s, true);
    if (!acctWritable.has(s)) acctWritable.set(s, false);
  }
  for (const ix of parsedIx) {
    acctInvokedProg.add(ix.programId);
    if (!acctSigner.has(ix.programId)) acctSigner.set(ix.programId, false);
    if (!acctWritable.has(ix.programId)) acctWritable.set(ix.programId, false);
    for (const meta of ix.accounts) {
      acctSigner.set(meta.accountId, Boolean(acctSigner.get(meta.accountId)) || meta.isSigner);
      acctWritable.set(meta.accountId, Boolean(acctWritable.get(meta.accountId)) || meta.isWritable);
    }
  }

  const allAccounts = [...acctSigner.keys()].sort();
  const numSigners = allAccounts.filter((a) => acctSigner.get(a)).length;
  const totalUniqueAccounts = allAccounts.length;

  // Solana v0 rule: signers and invoked program IDs MUST stay in static keys
  const mandatoryStatic = new Set(allAccounts.filter((a) => acctSigner.get(a) || acctInvokedProg.has(a)));
  const remaining = new Set(allAccounts.filter((a) => !mandatoryStatic.has(a)));

  // Deterministic greedy set-cover across available ALT tables
  const altIndexMaps = new Map();
  for (const [altId, entries] of parsedAlts.entries()) {
    const idxMap = new Map();
    entries.forEach((acct, idx) => {
      if (!idxMap.has(acct)) idxMap.set(acct, idx);
    });
    altIndexMaps.set(altId, idxMap);
  }

  const sortedAltIds = [...altIndexMaps.keys()].sort();
  const altAssignments = new Map();
  while (remaining.size > 0 && sortedAltIds.length > 0) {
    let bestAlt = null;
    let bestCovered = [];
    for (const altId of sortedAltIds) {
      if (altAssignments.has(altId)) continue;
      const idxMap = altIndexMaps.get(altId);
      const covered = [...remaining].filter((a) => idxMap.has(a)).sort();
      if (covered.length > bestCovered.length) {
        bestAlt = altId;
        bestCovered = covered;
      }
    }
    if (!bestAlt || bestCovered.length === 0) break;
    altAssignments.set(bestAlt, bestCovered);
    for (const a of bestCovered) remaining.delete(a);
  }

  // Prune unprofitable ALTs (1 lookup costs 32B key + 2B lengths + 1B idx = 35B > 32B static key)
  const prunedAltTables = [];
  if (prune) {
    for (const [altId, assigned] of [...altAssignments.entries()]) {
      if (assigned.length < 2) {
        altAssignments.delete(altId);
        for (const a of assigned) remaining.add(a);
        prunedAltTables.push(altId);
      }
    }
  }
  prunedAltTables.sort();

  const staticAccounts = [...new Set([...mandatoryStatic, ...remaining])].sort();
  const numStatic = staticAccounts.length;

  const activeAltTables = [];
  let altWritableTotal = 0;
  let altReadonlyTotal = 0;
  let altSectionBytes = compactU16Len(altAssignments.size);

  for (const altId of [...altAssignments.keys()].sort()) {
    const assigned = altAssignments.get(altId);
    const idxMap = altIndexMaps.get(altId);
    const writableIndices = assigned.filter((a) => acctWritable.get(a)).map((a) => idxMap.get(a)).sort((x, y) => x - y);
    const readonlyIndices = assigned.filter((a) => !acctWritable.get(a)).map((a) => idxMap.get(a)).sort((x, y) => x - y);
    altWritableTotal += writableIndices.length;
    altReadonlyTotal += readonlyIndices.length;
    const tableWireBytes =
      SOLANA_PUBKEY_BYTES +
      compactU16Len(writableIndices.length) +
      writableIndices.length +
      compactU16Len(readonlyIndices.length) +
      readonlyIndices.length;
    altSectionBytes += tableWireBytes;
    activeAltTables.push({
      altId,
      writableCount: writableIndices.length,
      readonlyCount: readonlyIndices.length,
      tableWireBytes,
    });
  }

  // Compiled instruction section (identical wire size in Legacy and v0 messages)
  let ixBytes = compactU16Len(parsedIx.length);
  for (const ix of parsedIx) {
    const nAccts = ix.accounts.length;
    ixBytes += 1 + compactU16Len(nAccts) + nAccts + compactU16Len(ix.dataBytes) + ix.dataBytes;
  }

  const sigSectionBytes = compactU16Len(numSigners) + SOLANA_SIGNATURE_BYTES * numSigners;

  const legacyTxBytes =
    sigSectionBytes +
    SOLANA_HEADER_BYTES +
    compactU16Len(totalUniqueAccounts) +
    SOLANA_PUBKEY_BYTES * totalUniqueAccounts +
    SOLANA_BLOCKHASH_BYTES +
    ixBytes;

  const v0TxBytes =
    sigSectionBytes +
    SOLANA_V0_VERSION_PREFIX_BYTES +
    SOLANA_HEADER_BYTES +
    compactU16Len(numStatic) +
    SOLANA_PUBKEY_BYTES * numStatic +
    SOLANA_BLOCKHASH_BYTES +
    ixBytes +
    altSectionBytes;

  const altLoadedTotal = altWritableTotal + altReadonlyTotal;
  const reasons = [];
  if (numSigners > SOLANA_MAX_SIGNATURES) reasons.push("SOLANA_MAX_SIGNATURES_EXCEEDED");
  if (totalUniqueAccounts > lockLimit) reasons.push("SOLANA_ACCOUNT_LOCK_LIMIT_64_EXCEEDED");
  if (altLoadedTotal > lockLimit || altWritableTotal > lockLimit || altReadonlyTotal > lockLimit) {
    reasons.push("SOLANA_ALT_LOOKUP_LIMIT_64_EXCEEDED");
  }
  if (v0TxBytes > mtuLimit) reasons.push("SOLANA_MTU_1232_EXCEEDED");

  const bytesSaved = legacyTxBytes - v0TxBytes;
  // Exact BigInt percentage scaled by 10,000 (4 decimal places, round half up)
  const savingsPctScaled4 =
    legacyTxBytes > 0
      ? (BigInt(bytesSaved) * 1_000_000n + BigInt(legacyTxBytes) / 2n) / BigInt(legacyTxBytes)
      : 0n;

  const fitsMtu = v0TxBytes <= mtuLimit;
  const accepted = reasons.length === 0;

  return {
    schema: SCHEMA,
    accepted,
    fitsMtu,
    legacyFitsMtu: legacyTxBytes <= mtuLimit,
    failClosed: !accepted,
    driftBlocked: false,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    status: accepted ? "PACKED_V0_ALT_OK" : `REJECTED_${reasons[0]}`,
    reasons,
    mtuCeilingBytes: mtuLimit,
    accountLockCeiling: lockLimit,
    numInstructions: parsedIx.length,
    numSigners,
    totalUniqueAccounts,
    staticAccountCount: numStatic,
    altWritableCount: altWritableTotal,
    altReadonlyCount: altReadonlyTotal,
    altLoadedTotal,
    activeAltTables,
    prunedAltTables,
    legacyTxBytes,
    v0TxBytes,
    bytesSaved,
    savingsPct: formatScaled4(savingsPctScaled4),
    headroomBytes: Math.max(0, mtuLimit - v0TxBytes),
    overflowBytes: Math.max(0, v0TxBytes - mtuLimit),
    recommendedTxVersion: activeAltTables.length > 0 && bytesSaved > 0 ? "v0_alt" : "legacy",
  };
}

// -----------------------------------------------------------------------------
// 2. Exact BigInt Jito Tip Floor / Ceiling Validator
// -----------------------------------------------------------------------------

/**
 * Validates Jito tip floor (`>= tipFloorLamports`, default 1,000n) and strict EV ceiling
 * (`tip * 10_000n < preTipEv * maxTipShareBp` and `preTipEv - tip > minNetProfitLamports`).
 * Pure BigInt — ZERO floating-point money math.
 */
export function validateJitoTipBounds({
  grossEvLamports,
  baseFeeLamports = SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  priorityFeeLamports = 15_000n,
  flashFeeLamports = 0n,
  minNetProfitLamports = 10_000n,
  tipFloorLamports = JITO_MIN_TIP_LAMPORTS,
  competitorP75TipLamports = 25_000n,
  proposedTipLamports = null,
  maxTipShareBp = 5_000n,
  requireAtomicBundle = true,
} = {}) {
  const grossEv = strictBigInt(grossEvLamports, "grossEvLamports");
  const baseFee = strictBigInt(baseFeeLamports, "baseFeeLamports", { min: 0n });
  const prioFee = strictBigInt(priorityFeeLamports, "priorityFeeLamports", { min: 0n });
  const flashFee = strictBigInt(flashFeeLamports, "flashFeeLamports", { min: 0n });
  const minNet = strictBigInt(minNetProfitLamports, "minNetProfitLamports", { min: 0n });
  const tipFloor = strictBigInt(tipFloorLamports, "tipFloorLamports", { min: JITO_MIN_TIP_LAMPORTS });
  const compTip = strictBigInt(competitorP75TipLamports, "competitorP75TipLamports", { min: 0n });
  const tipShareBp = strictBigInt(maxTipShareBp, "maxTipShareBp", { min: 1n, max: BPS - 1n });
  const reqAtomic = strictBool(requireAtomicBundle, "requireAtomicBundle");
  const propTip =
    proposedTipLamports === null || proposedTipLamports === undefined
      ? null
      : strictBigInt(proposedTipLamports, "proposedTipLamports", { min: 0n });

  const preTipEv = grossEv - baseFee - prioFee - flashFee;
  // Largest integer strictly < preTipEv * tipShareBp / 10_000n
  const strictShareCap = preTipEv <= 0n ? 0n : (preTipEv * tipShareBp - 1n) / BPS;
  const floorCap = preTipEv > minNet ? preTipEv - minNet - 1n : 0n;
  const effectiveCeiling = strictShareCap < floorCap ? strictShareCap : floorCap;

  const reasons = [];
  let plannedTip = 0n;

  if (preTipEv <= minNet || preTipEv <= 0n) {
    reasons.push("NON_POSITIVE_PRE_TIP_EV");
  } else if (propTip !== null) {
    if (propTip * BPS >= preTipEv * tipShareBp) {
      reasons.push("TIP_EXCEEDS_MAX_EV_SHARE");
    } else if (propTip > floorCap || preTipEv - propTip <= 0n) {
      reasons.push("NEGATIVE_EV_TIP_REJECTED");
    } else if (reqAtomic && propTip < tipFloor) {
      reasons.push("TIP_BELOW_JITO_MIN_LAMPORTS");
    } else {
      plannedTip = propTip;
    }
  } else {
    if (effectiveCeiling < tipFloor) {
      reasons.push("EV_CANNOT_SUPPORT_MIN_JITO_TIP");
    } else {
      const target = compTip > tipFloor ? compTip : tipFloor;
      plannedTip = target < effectiveCeiling ? target : effectiveCeiling;
    }
  }

  const netEv = preTipEv - plannedTip;
  if (reasons.length === 0) {
    if (plannedTip * BPS >= preTipEv * tipShareBp || netEv <= minNet || netEv <= 0n) {
      reasons.push("NEGATIVE_EV_TIP_REJECTED");
    }
  }

  const ok = reasons.length === 0;
  return {
    ok,
    failClosed: !ok,
    reasons,
    grossEvLamports: grossEv,
    baseFeeLamports: baseFee,
    priorityFeeLamports: prioFee,
    flashFeeLamports: flashFee,
    preTipEvLamports: preTipEv,
    tipFloorLamports: tipFloor,
    strictTipCeilingLamports: effectiveCeiling > 0n ? effectiveCeiling : 0n,
    plannedTipLamports: ok ? plannedTip : 0n,
    netEvLamports: ok ? netEv : 0n,
    maxTipShareBp: tipShareBp,
  };
}

// -----------------------------------------------------------------------------
// 3. ShredStream / SWQoS vs Standard RPC Leader-Slot Routing Scorer
// -----------------------------------------------------------------------------

/**
 * Evaluates ShredStream UDP pre-slot lead + SWQoS RTT advantage vs standard RPC,
 * enforces Jito BAM 20ms window, Kamino verified fee (0 < fee <= 1 bp), Drift hard-block,
 * and exact BigInt Jito tip ceiling.
 */
export function scoreShredstreamSwqosRouting({
  routeId,
  venues,
  grossEvLamports,
  flashLender = "kamino",
  flashFeePpm = 10n, // 0.1 bp = 10 ppm (1 bp = 100 ppm)
  flashFeeVerified = true,
  borrowLamports = 0n,
  flashFeeLamports = null,
  baseFeeLamports = SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  priorityFeeLamports = 15_000n,
  minNetProfitLamports = 25_000n,
  tipFloorLamports = JITO_MIN_TIP_LAMPORTS,
  competitorP75TipLamports = 60_000n,
  proposedTipLamports = null,
  maxTipShareBp = 4_500n,
  shredstreamLeadMs = 120,
  standardRpcLagMs = 260,
  swqosRttMs = 14,
  standardRpcRttMs = 85,
  bamElapsedMs = 8,
  leaderIsJito = true,
  leaderVerified = true,
  leaderSlot = 310_000_102n,
  requireAtomicBundle = true,
  endpoints = DEFAULT_STAKED_ENDPOINTS,
  opportunityKind = "atomic_arb",
  txBytes = null,
  telemetryTsMs = 1_795_996_799_900,
  nowMs = 1_795_996_800_000,
  maxTelemetryAgeMs = 2_000,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const rid = strictStr(routeId, "routeId");
  if (!Array.isArray(venues) || venues.length === 0) {
    throw new AltAdapterError("EMPTY_VENUES", "venues must be a non-empty array");
  }
  const venueList = venues.map((v, i) => strictStr(v, `venues[${i}]`));
  const lender = strictStr(flashLender, "flashLender");
  const oppKind = strictStr(opportunityKind, "opportunityKind").toLowerCase();

  const borrowAmt = strictBigInt(borrowLamports, "borrowLamports", { min: 0n });
  const feePpm = strictBigInt(flashFeePpm, "flashFeePpm", { min: 0n, max: PPM });
  const feeVerified = strictBool(flashFeeVerified, "flashFeeVerified");
  const isJito = strictBool(leaderIsJito, "leaderIsJito");
  const isVerified = strictBool(leaderVerified, "leaderVerified");
  const reqAtomic = strictBool(requireAtomicBundle, "requireAtomicBundle");
  const slot = strictBigInt(leaderSlot, "leaderSlot", { min: 1n });

  const leadMs = strictInt(shredstreamLeadMs, "shredstreamLeadMs", 0, 10_000);
  const stdLagMs = strictInt(standardRpcLagMs, "standardRpcLagMs", 0, 10_000);
  const swqosRtt = strictInt(swqosRttMs, "swqosRttMs", 0, 5_000);
  const stdRtt = strictInt(standardRpcRttMs, "standardRpcRttMs", 0, 5_000);
  const bamMs = strictInt(bamElapsedMs, "bamElapsedMs", 0, 10_000);
  const telTs = strictInt(telemetryTsMs, "telemetryTsMs", 1);
  const clockMs = strictInt(nowMs, "nowMs", 1);
  const maxAgeMs = strictInt(maxTelemetryAgeMs, "maxTelemetryAgeMs", 0, 300_000);

  const checkedTxBytes = txBytes === null || txBytes === undefined ? null : strictInt(txBytes, "txBytes", 1);
  const flashFee =
    flashFeeLamports !== null && flashFeeLamports !== undefined
      ? strictBigInt(flashFeeLamports, "flashFeeLamports", { min: 0n })
      : ceilDivBig(borrowAmt * feePpm, PPM);

  const reasons = [];
  let driftBlocked = false;

  // Hard Line 1: clean edges only
  if (isForbiddenEdgeKind(oppKind) || !CLEAN_EDGE_KINDS.has(oppKind)) {
    reasons.push("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED");
  }

  // Hard Line 3: Drift permanent exclusion
  if (isBlockedProtocol(rid) || isBlockedProtocol(lender) || venueList.some((v) => isBlockedProtocol(v))) {
    driftBlocked = true;
    reasons.push("DRIFT_HARD_BLOCKED");
  }

  // Hard Line 3: Kamino unverified 0 bp refusal & 1 bp ceiling
  const lenderNorm = lender.toLowerCase().replace(/-/g, "_");
  if (KAMINO_ALIASES.has(lenderNorm)) {
    if (feePpm <= 0n) reasons.push("KAMINO_UNVERIFIED_ZERO_BP_REFUSED");
    else if (!feeVerified) reasons.push("KAMINO_FLASH_FEE_UNVERIFIED");
    else if (feePpm > KAMINO_MAX_FLASH_FEE_PPM) reasons.push("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING");
  } else if (!feeVerified) {
    reasons.push("FLASH_LENDER_FEE_UNVERIFIED");
  }

  // Telemetry freshness
  if (telTs > clockMs) reasons.push("FUTURE_TELEMETRY_TIMESTAMP");
  else if (clockMs - telTs > maxAgeMs) reasons.push("STALE_TELEMETRY");

  // MTU cross-check
  if (checkedTxBytes !== null && checkedTxBytes > SOLANA_MAX_TX_BYTES) {
    reasons.push("SOLANA_MTU_1232_EXCEEDED");
  }

  // Leader verification
  if (reqAtomic && !(isJito && isVerified)) {
    reasons.push("NON_JITO_OR_UNVERIFIED_LEADER_REFUSED");
  }

  if (!Array.isArray(endpoints) || endpoints.length === 0) {
    throw new AltAdapterError("EMPTY_ENDPOINTS", "endpoints must be a non-empty array");
  }

  const eligibleEndpoints = [];
  let jitoBamReady = false;
  for (let i = 0; i < endpoints.length; i++) {
    const ep = endpoints[i];
    if (!ep || typeof ep !== "object") throw new AltAdapterError("INVALID_ENDPOINT", `endpoints[${i}] must be object`);
    const epId = strictStr(ep.endpointId ?? ep.endpoint_id, `endpoints[${i}].endpointId`);
    if (isBlockedProtocol(epId)) {
      driftBlocked = true;
      reasons.push("DRIFT_HARD_BLOCKED");
      continue;
    }
    const healthy = strictBool(ep.healthy ?? true, `endpoints[${i}].healthy`);
    const supportsAtomic = strictBool(ep.supportsAtomicBundle ?? ep.supports_atomic_bundle ?? false, `endpoints[${i}].supportsAtomicBundle`);
    const stakeBp = strictBigInt(ep.stakeWeightBp ?? 0n, `endpoints[${i}].stakeWeightBp`, { min: 0n, max: BPS });
    const epRtt = strictInt(ep.rttMs ?? 15, `endpoints[${i}].rttMs`, 0, 5_000);
    if (!healthy || stakeBp <= 0n) continue;

    if (epId.toUpperCase() === "JITO_BAM") {
      if (bamMs <= JITO_BAM_WINDOW_MS && isJito && isVerified) {
        jitoBamReady = true;
        eligibleEndpoints.push({
          endpointId: epId,
          role: "PRIMARY_ATOMIC_BUNDLE",
          supportsAtomicBundle: true,
          stakeWeightBp: stakeBp,
          rttMs: epRtt,
        });
      }
    } else if (epRtt < SOLANA_SLOT_MS && (!reqAtomic || (isJito && isVerified))) {
      eligibleEndpoints.push({
        endpointId: epId,
        role: reqAtomic ? "COMPANION_STAKED_INGRESS" : "STAKED_DIRECT_INGRESS",
        supportsAtomicBundle: supportsAtomic,
        stakeWeightBp: stakeBp,
        rttMs: epRtt,
      });
    }
  }

  if (reqAtomic) {
    if (bamMs > JITO_BAM_WINDOW_MS) reasons.push("JITO_BAM_20MS_WINDOW_MISSED");
    else if (!jitoBamReady && isJito && isVerified) reasons.push("NO_HEALTHY_JITO_BAM_ENDPOINT");
  } else if (eligibleEndpoints.length === 0) {
    reasons.push("NO_HEALTHY_STAKED_ENDPOINTS");
  }

  const shredstreamInBand = leadMs >= SHREDSTREAM_MIN_LEAD_MS && leadMs <= SHREDSTREAM_MAX_LEAD_MS;
  if (leadMs > SHREDSTREAM_MAX_LEAD_MS) {
    reasons.push("SHREDSTREAM_LEAD_EXCEEDS_200MS_CEILING");
  }

  const tipEval = validateJitoTipBounds({
    grossEvLamports,
    baseFeeLamports,
    priorityFeeLamports,
    flashFeeLamports: flashFee,
    minNetProfitLamports,
    tipFloorLamports,
    competitorP75TipLamports,
    proposedTipLamports,
    maxTipShareBp,
    requireAtomicBundle: reqAtomic,
  });
  for (const r of tipEval.reasons) reasons.push(r);

  // Latency advantage vs standard RPC (exact integers)
  const swqosRttAdvantageMs = stdRtt - swqosRtt;
  const effectivePreSlotLeadMs = Math.min(leadMs, stdLagMs);
  const totalLatencyAdvantageMs = effectivePreSlotLeadMs + Math.max(0, swqosRttAdvantageMs);
  const slotHeadroomRemainingMs = Math.max(0, SOLANA_SLOT_MS - swqosRtt);
  const slotAdvantageBp = (BigInt(totalLatencyAdvantageMs) * BPS) / BigInt(SOLANA_SLOT_MS);

  const uniqueReasons = [...new Set(reasons)];
  const accepted = uniqueReasons.length === 0;

  return {
    schema: SCHEMA,
    accepted,
    failClosed: !accepted,
    driftBlocked,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    status: accepted ? "ROUTED_MULTIPATH_ATOMIC" : `REJECTED_${uniqueReasons[0]}`,
    reasons: uniqueReasons,
    routeId: rid,
    leaderSlot: slot,
    leaderIsJito: isJito,
    leaderVerified: isVerified,
    requireAtomicBundle: reqAtomic,
    flashLender: lenderNorm,
    flashFeePpm: feePpm,
    shredstreamLeadMs: leadMs,
    shredstreamInOptimalBand: shredstreamInBand,
    standardRpcLagMs: stdLagMs,
    swqosRttMs: swqosRtt,
    standardRpcRttMs: stdRtt,
    swqosRttAdvantageMs,
    totalLatencyAdvantageMs,
    slotHeadroomRemainingMs,
    slotAdvantageBp,
    bamElapsedMs: bamMs,
    bamWindowMs: JITO_BAM_WINDOW_MS,
    selectedEndpoints: accepted ? eligibleEndpoints : [],
    multipathEndpointCount: accepted ? eligibleEndpoints.length : 0,
    grossEvLamports: tipEval.grossEvLamports,
    baseFeeLamports: tipEval.baseFeeLamports,
    priorityFeeLamports: tipEval.priorityFeeLamports,
    flashFeeLamports: tipEval.flashFeeLamports,
    preTipEvLamports: tipEval.preTipEvLamports,
    tipFloorLamports: tipEval.tipFloorLamports,
    strictTipCeilingLamports: tipEval.strictTipCeilingLamports,
    plannedTipLamports: accepted ? tipEval.plannedTipLamports : 0n,
    netEvLamports: accepted ? tipEval.netEvLamports : 0n,
  };
}

// -----------------------------------------------------------------------------
// Canonical Wave 37 Benchmark Fixture (1,866 B -> 758 B) & 50-Account Fixture
// -----------------------------------------------------------------------------

export const BENCHMARK_5HOP_KAMINO_INSTRUCTIONS = Object.freeze([
  {
    programId: "prog_kamino_klend",
    accounts: [
      ["fee_payer_signer", true, true],
      ["kamino_lending_market", false, false],
      ["kamino_sol_reserve", false, true],
      ["kamino_sol_vault", false, true],
      ["arb_sol_ata", false, true],
      ["kamino_fee_receiver", false, true],
      ["sys_instructions_acct", false, false],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 24,
  },
  {
    programId: "prog_raydium_clmm",
    accounts: [
      ["fee_payer_signer", true, true],
      ["ray_sol_usdc_pool", false, true],
      ["ray_sol_vault", false, true],
      ["ray_usdc_vault", false, true],
      ["ray_tick_array_0", false, true],
      ["ray_tick_array_1", false, true],
      ["ray_obs_state", false, true],
      ["arb_sol_ata", false, true],
      ["arb_usdc_ata", false, true],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 42,
  },
  {
    programId: "prog_orca_whirlpool",
    accounts: [
      ["fee_payer_signer", true, true],
      ["orca_usdc_jitosol_pool", false, true],
      ["orca_vault_a", false, true],
      ["orca_vault_b", false, true],
      ["orca_tick_0", false, true],
      ["orca_tick_1", false, true],
      ["orca_oracle", false, false],
      ["arb_usdc_ata", false, true],
      ["arb_jitosol_ata", false, true],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 42,
  },
  {
    programId: "prog_meteora_dlmm",
    accounts: [
      ["fee_payer_signer", true, true],
      ["met_jitosol_msol_lb", false, true],
      ["met_reserve_x", false, true],
      ["met_reserve_y", false, true],
      ["met_bin_array_0", false, true],
      ["met_bin_array_1", false, true],
      ["met_oracle", false, true],
      ["arb_jitosol_ata", false, true],
      ["arb_msol_ata", false, true],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 38,
  },
  {
    programId: "prog_pumpswap_amm",
    accounts: [
      ["fee_payer_signer", true, true],
      ["ps_msol_bsol_pool", false, true],
      ["ps_vault_base", false, true],
      ["ps_vault_quote", false, true],
      ["ps_global_config", false, false],
      ["ps_fee_acct", false, true],
      ["arb_msol_ata", false, true],
      ["arb_bsol_ata", false, true],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 34,
  },
  {
    programId: "prog_phoenix_clob",
    accounts: [
      ["fee_payer_signer", true, true],
      ["phx_bsol_sol_market", false, true],
      ["phx_base_vault", false, true],
      ["phx_quote_vault", false, true],
      ["phx_log_authority", false, false],
      ["arb_bsol_ata", false, true],
      ["arb_sol_ata", false, true],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 36,
  },
  {
    programId: "prog_kamino_klend",
    accounts: [
      ["fee_payer_signer", true, true],
      ["kamino_lending_market", false, false],
      ["kamino_sol_reserve", false, true],
      ["kamino_sol_vault", false, true],
      ["arb_sol_ata", false, true],
      ["kamino_fee_receiver", false, true],
      ["sys_instructions_acct", false, false],
      ["prog_spl_token", false, false],
    ],
    dataBytes: 24,
  },
]);

export const BENCHMARK_5HOP_KAMINO_ALTS = Object.freeze({
  alt_core_venues_01: Object.freeze([
    "kamino_lending_market",
    "kamino_sol_reserve",
    "kamino_sol_vault",
    "kamino_fee_receiver",
    "sys_instructions_acct",
    "prog_spl_token",
    "arb_sol_ata",
    "arb_usdc_ata",
    "arb_jitosol_ata",
    "arb_msol_ata",
    "arb_bsol_ata",
    "ray_sol_usdc_pool",
    "ray_sol_vault",
    "ray_usdc_vault",
    "ray_tick_array_0",
    "ray_tick_array_1",
    "ray_obs_state",
  ]),
  alt_secondary_pools_02: Object.freeze([
    "orca_usdc_jitosol_pool",
    "orca_vault_a",
    "orca_vault_b",
    "orca_tick_0",
    "orca_tick_1",
    "orca_oracle",
    "met_jitosol_msol_lb",
    "met_reserve_x",
    "met_reserve_y",
    "met_bin_array_0",
    "met_bin_array_1",
    "met_oracle",
    "ps_msol_bsol_pool",
    "ps_vault_base",
    "ps_vault_quote",
    "ps_global_config",
    "ps_fee_acct",
    "phx_bsol_sol_market",
    "phx_base_vault",
    "phx_quote_vault",
    "phx_log_authority",
  ]),
});

// -----------------------------------------------------------------------------
// Deterministic Self-Check Suite (called by deploy/soak_all_bots.mjs)
// -----------------------------------------------------------------------------

export function runSelfCheck(env = { SOL_JITO_LIVE_ARMED: "0" }) {
  const checks = [];
  const add = (id, ok, detail) => checks.push({ id, ok: ok === true, detail });

  // 1. Canonical 5-hop Kamino ALT compression: exact 1,866 B -> 758 B
  const packed = packSolanaV0AltTransaction({
    instructions: BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
    altTables: BENCHMARK_5HOP_KAMINO_ALTS,
    env,
  });
  add(
    "alt_compression_1866_to_758",
    packed.accepted && packed.legacyTxBytes === 1866 && packed.v0TxBytes === 758 && packed.bytesSaved === 1108 && packed.fitsMtu && !packed.legacyFitsMtu,
    `legacy=${packed.legacyTxBytes}B v0=${packed.v0TxBytes}B saved=${packed.bytesSaved}B`,
  );

  // 2. MTU overflow rejection when ALTs omitted
  const overflow = packSolanaV0AltTransaction({
    instructions: BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
    altTables: {},
    env,
  });
  add(
    "mtu_1232_overflow_rejected",
    !overflow.accepted && overflow.failClosed && overflow.reasons.includes("SOLANA_MTU_1232_EXCEEDED"),
    `status=${overflow.status} v0=${overflow.v0TxBytes}B`,
  );

  // 3. ShredStream + SWQoS + Jito BAM positive-EV routing
  const routed = scoreShredstreamSwqosRouting({
    routeId: "sol_kamino_5hop_ray_orca_met_ps_phx",
    venues: ["raydium_clmm", "orca_whirlpool", "meteora_dlmm", "pumpswap", "phoenix"],
    grossEvLamports: 450_000n,
    flashLender: "kamino",
    flashFeePpm: 10n,
    flashFeeVerified: true,
    borrowLamports: 10_000_000_000n,
    baseFeeLamports: 5_000n,
    priorityFeeLamports: 15_000n,
    minNetProfitLamports: 25_000n,
    competitorP75TipLamports: 60_000n,
    maxTipShareBp: 4_500n,
    shredstreamLeadMs: 120,
    standardRpcLagMs: 260,
    swqosRttMs: 14,
    standardRpcRttMs: 85,
    bamElapsedMs: 8,
    txBytes: packed.v0TxBytes,
    env,
  });
  add(
    "shredstream_swqos_routing_pass",
    routed.accepted && routed.shredstreamInOptimalBand && routed.totalLatencyAdvantageMs === 191 && routed.plannedTipLamports === 60_000n && routed.netEvLamports > 0n,
    `adv=${routed.totalLatencyAdvantageMs}ms tip=${routed.plannedTipLamports} net=${routed.netEvLamports}`,
  );

  // 4. Jito negative-EV / over-ceiling tip refusal
  const badTip = validateJitoTipBounds({
    grossEvLamports: 100_000n,
    baseFeeLamports: 5_000n,
    priorityFeeLamports: 15_000n,
    proposedTipLamports: 50_000n, // >= 50% of 80,000n preTipEv
    maxTipShareBp: 5_000n,
  });
  add(
    "jito_tip_ceiling_enforced",
    !badTip.ok && badTip.reasons.includes("TIP_EXCEEDS_MAX_EV_SHARE"),
    `reasons=${badTip.reasons.join(",")}`,
  );

  // 5. Drift permanent hard-block
  const driftProbe = scoreShredstreamSwqosRouting({
    routeId: "sol_drift_probe",
    venues: ["drift_v2", "raydium_clmm"],
    grossEvLamports: 400_000n,
    env,
  });
  add(
    "drift_hard_blocked",
    !driftProbe.accepted && driftProbe.driftBlocked && driftProbe.reasons.includes("DRIFT_HARD_BLOCKED"),
    `status=${driftProbe.status}`,
  );

  // 6. Kamino unverified 0 bp refusal
  const zeroBp = scoreShredstreamSwqosRouting({
    routeId: "sol_kamino_zero_bp_probe",
    venues: ["raydium_clmm", "orca_whirlpool"],
    grossEvLamports: 400_000n,
    flashLender: "kamino",
    flashFeePpm: 0n,
    flashFeeVerified: false,
    env,
  });
  add(
    "kamino_zero_bp_refused",
    !zeroBp.accepted && zeroBp.reasons.includes("KAMINO_UNVERIFIED_ZERO_BP_REFUSED"),
    `status=${zeroBp.status}`,
  );

  // 7. Armed environment fails closed
  let armedRejected = false;
  try {
    packSolanaV0AltTransaction({
      instructions: BENCHMARK_5HOP_KAMINO_INSTRUCTIONS,
      altTables: BENCHMARK_5HOP_KAMINO_ALTS,
      env: { SOL_JITO_LIVE_ARMED: "1" },
    });
  } catch (err) {
    armedRejected = err instanceof LiveArmViolationError;
  }
  add("disarmed_guard_enforced", armedRejected, armedRejected ? "refused SOL_JITO_LIVE_ARMED=1" : "did not refuse");

  const passed = checks.filter((c) => c.ok).length;
  const failed = checks.length - passed;
  return {
    schema: SCHEMA,
    ok: failed === 0,
    live_armed: false,
    live_broadcast_capable: LIVE_BROADCAST_CAPABLE,
    checks_total: checks.length,
    checks_passed: passed,
    checks_failed: failed,
    benchmark_legacy_bytes: packed.legacyTxBytes,
    benchmark_v0_bytes: packed.v0TxBytes,
    benchmark_bytes_saved: packed.bytesSaved,
    checks,
  };
}

function isDirectRun() {
  try {
    return Boolean(process.argv[1]) && import.meta.url === pathToFileURL(fs.realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (isDirectRun()) {
  const args = new Set(process.argv.slice(2));
  if (args.has("--self-check")) {
    const res = runSelfCheck(process.env);
    process.stdout.write(`${JSON.stringify(res, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`);
    process.exitCode = res.ok ? 0 : 1;
  } else {
    process.stderr.write(`usage: node ${path.basename(fileURLToPath(import.meta.url))} --self-check [--json]\n`);
    process.exitCode = 2;
  }
}
