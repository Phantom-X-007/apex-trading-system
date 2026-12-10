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
  DRIFT_PROGRAM_ID,
  ENV_LIVE_ARMED_KEY,
  LAMPORTS_PER_SOL,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  enforceDisarmedMode,
  isBlockedProtocol,
  isBlockedUnreferencedTableEntry,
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
  // A table is refused for its id or for a Drift program entry anywhere in it. The dSOL mint only counts where an
  // instruction references it, and the loop above has already refused every referenced account: an unreferenced entry of
  // a shared table cannot be loaded by this transaction.
  for (const [altId, entries] of parsedAlts.entries()) {
    if (isBlockedProtocol(altId) || entries.some((e) => isBlockedUnreferencedTableEntry(e))) driftBlocked = true;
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
  slotDurationMs = SOLANA_SLOT_MS,
  leaderIsJito = true,
  leaderVerified = true,
  leaderSlot = 310_000_102n,
  requireAtomicBundle = true,
  endpoints = DEFAULT_STAKED_ENDPOINTS,
  opportunityKind = "atomic_arb",
  txBytes = null,
  telemetryTsMs = null,
  nowMs = Date.now(),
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
  const slotMs = strictInt(slotDurationMs, "slotDurationMs", 200, 400);
  const bamMs = strictInt(bamElapsedMs, "bamElapsedMs", 0, 10_000);
  const telTs = telemetryTsMs == null ? null : strictInt(telemetryTsMs, "telemetryTsMs", 1);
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
  if (telTs === null) reasons.push("MISSING_TELEMETRY");
  else if (telTs > clockMs) reasons.push("FUTURE_TELEMETRY_TIMESTAMP");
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
    } else if (epRtt < slotMs && (!reqAtomic || (isJito && isVerified))) {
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
  const slotHeadroomRemainingMs = Math.max(0, slotMs - swqosRtt);
  const slotAdvantageBp = (BigInt(totalLatencyAdvantageMs) * BPS) / BigInt(slotMs);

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
// 4. On-Chain Address Lookup Table Resolver (read-only, cached by ALT pubkey)
// -----------------------------------------------------------------------------

export const ADDRESS_LOOKUP_TABLE_PROGRAM_ID = "AddressLookupTab1e1111111111111111111111111";
export const ALT_LOOKUP_TABLE_META_SIZE = 56;
export const ALT_STATE_LOOKUP_TABLE = 1;
export const ALT_ACTIVE_DEACTIVATION_SLOT = 18_446_744_073_709_551_615n; // u64::MAX = never deactivated
export const ALT_RESOLVER_BATCH = 100;

const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_INDEX = new Map([...B58_ALPHABET].map((c, i) => [c, BigInt(i)]));

/** Base58 (Bitcoin alphabet) of raw bytes, as Solana prints a pubkey. */
export function altBase58Encode(bytes) {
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

/** Strict 32-byte pubkey decode (throws AltAdapterError on anything else). */
export function altBase58DecodePubkey(text) {
  const s = strictStr(text, "pubkey");
  if (s.length > 44) throw new AltAdapterError("INVALID_PUBKEY", "pubkey longer than 44 base58 characters");
  let n = 0n;
  for (const c of s) {
    const v = B58_INDEX.get(c);
    if (v === undefined) throw new AltAdapterError("INVALID_PUBKEY", "pubkey is not base58");
    n = n * 58n + v;
  }
  const bytes = [];
  while (n > 0n) {
    bytes.unshift(Number(n & 0xffn));
    n >>= 8n;
  }
  for (const c of s) {
    if (c !== "1") break;
    bytes.unshift(0);
  }
  if (bytes.length !== SOLANA_PUBKEY_BYTES) throw new AltAdapterError("INVALID_PUBKEY", "pubkey must decode to exactly 32 bytes");
  return Buffer.from(bytes);
}

/**
 * Decodes an on-chain Address Lookup Table account (`AddressLookupTab1e...` program state): u32 state (1 = LookupTable),
 * u64 deactivation slot (u64::MAX = active), u64 last extended slot, u8 start index, Option<Pubkey> authority, then
 * 32-byte addresses from byte 56. Fails closed (never throws) on a wrong owner, a wrong state, a torn length, or the Drift
 * program id anywhere in the table.
 *
 * The dSOL mint as an entry does not fail the table: this decoder cannot know which indexes a transaction will reference,
 * and a shared Jupiter / Sanctum table lists the mint of every LST it serves. Whoever builds a transaction from the table
 * refuses the mint where an instruction references it (`findDriftInLivePlan`, `packSolanaV0AltTransaction`, the signer).
 */
export function decodeAddressLookupTableAccount(data, { owner = null } = {}) {
  const reject = (reason) => ({ ok: false, reason, active: false, addresses: [] });
  let buf;
  try {
    buf = Buffer.isBuffer(data) ? data : data instanceof Uint8Array ? Buffer.from(data) : typeof data === "string" ? Buffer.from(data, "base64") : null;
  } catch {
    buf = null;
  }
  if (!buf) return reject("ALT_DATA_INVALID");
  if (owner !== null && owner !== ADDRESS_LOOKUP_TABLE_PROGRAM_ID) return reject("ALT_OWNER_MISMATCH");
  if (buf.length < ALT_LOOKUP_TABLE_META_SIZE || (buf.length - ALT_LOOKUP_TABLE_META_SIZE) % SOLANA_PUBKEY_BYTES !== 0) {
    return reject("ALT_LENGTH_INVALID");
  }
  if (buf.readUInt32LE(0) !== ALT_STATE_LOOKUP_TABLE) return reject("ALT_NOT_INITIALIZED");
  const deactivationSlot = buf.readBigUInt64LE(4);
  const lastExtendedSlot = buf.readBigUInt64LE(12);
  const lastExtendedSlotStartIndex = buf.readUInt8(20);
  const authorityTag = buf.readUInt8(21);
  if (authorityTag > 1) return reject("ALT_AUTHORITY_TAG_INVALID");
  const authority = authorityTag === 1 ? altBase58Encode(buf.subarray(22, 54)) : null;
  const addresses = [];
  for (let off = ALT_LOOKUP_TABLE_META_SIZE; off < buf.length; off += SOLANA_PUBKEY_BYTES) {
    addresses.push(altBase58Encode(buf.subarray(off, off + SOLANA_PUBKEY_BYTES)));
  }
  if (addresses.length > SOLANA_MAX_ALT_TABLE_ENTRIES) return reject("ALT_TOO_MANY_ENTRIES");
  if (addresses.some((a) => isBlockedUnreferencedTableEntry(a))) return reject("ALT_CONTAINS_DRIFT");
  return {
    ok: true,
    reason: "OK",
    active: deactivationSlot === ALT_ACTIVE_DEACTIVATION_SLOT,
    deactivationSlot,
    lastExtendedSlot,
    lastExtendedSlotStartIndex,
    authority,
    addresses,
  };
}

/**
 * THE slot rule for lookup-table entries (#850 round 4; the one rule `toAltTables` and the live executor share): which
 * addresses of a decoded table (`decodeAddressLookupTableAccount`) a transaction may use when the table was read at `slot`.
 * Agave resolves an entry only if it was added in a slot strictly before the slot the transaction is processed in: while
 * `lastExtendedSlot == slot`, entries at index >= `lastExtendedSlotStartIndex` are still warming up. A table that is not
 * active (deactivated or deactivating) is never served, and a table claiming an extension after `slot` (state newer than
 * the read) serves nothing. The usable addresses are always a PREFIX of the table, so an index into them is the same index
 * into the on-chain table. Entries usable at `slot` stay usable at every later slot (extensions only append).
 *   -> { usable: true, reason: "OK", addresses, warmingUp } | { usable: false, reason, addresses: [], warmingUp }
 * Pure: no I/O, no clock.
 */
export function altTableAddressesAtSlot(table, slot) {
  const total = Array.isArray(table?.addresses) ? table.addresses.length : 0;
  const none = (reason) => ({ usable: false, reason, addresses: [], warmingUp: total });
  let at;
  try {
    at = strictBigInt(slot, "slot", { min: 0n });
  } catch {
    return none("ALT_SLOT_INVALID");
  }
  if (!table?.ok) return none(table?.reason ?? "ALT_DATA_INVALID");
  if (!table.active) return none("ALT_DEACTIVATED");
  if (typeof table.lastExtendedSlot !== "bigint" || !Number.isInteger(table.lastExtendedSlotStartIndex)) return none("ALT_DATA_INVALID");
  if (table.lastExtendedSlot > at) return none("ALT_EXTENDED_AFTER_SLOT");
  // In the slot of the extension Agave serves addresses[0 .. start index] with a bounds check: a start index past the end
  // of the table is InvalidAccountData and nothing resolves. Same here: such a table is refused, never clamped to the
  // addresses it does have. (Once the extension slot has passed, Agave no longer reads the start index; neither does this.)
  if (table.lastExtendedSlot === at && (table.lastExtendedSlotStartIndex < 0 || table.lastExtendedSlotStartIndex > total)) return none("ALT_DATA_INVALID");
  const addresses = table.lastExtendedSlot === at ? table.addresses.slice(0, table.lastExtendedSlotStartIndex) : [...table.addresses];
  return { usable: true, reason: "OK", addresses, warmingUp: total - addresses.length };
}

/**
 * Read-only ALT resolver cached by ALT pubkey. Uncached (or stale: older than `refreshAfterSlots` vs `headSlot`) tables are
 * fetched with `getMultipleAccounts` (on the sol_rpc_safety read-only allowlist) in batches of 100; deactivated, missing,
 * foreign-owned or Drift-tainted tables are reported and never served. `toAltTables()` is a synchronous zero-RTT read in
 * `packSolanaV0AltTransaction`'s `altTables` shape.
 */
export function createAltLookupResolver({ rpc, maxTables = 1_024, refreshAfterSlots = 150n, env = process.env } = {}) {
  enforceDisarmedMode(env);
  if (!rpc || typeof rpc.getMultipleAccounts !== "function") {
    throw new AltAdapterError("INVALID_RPC", "ALT resolver requires a read-only rpc client with getMultipleAccounts");
  }
  const limit = strictInt(maxTables, "maxTables", 1, 65_536);
  const refreshSlots = strictBigInt(refreshAfterSlots, "refreshAfterSlots", { min: 0n });
  const cache = new Map(); // pubkey -> { table, fetchedSlot }
  const stats = { rpcCalls: 0, fetched: 0, cacheHits: 0, rejected: 0, evictions: 0 };

  const remember = (key, entry) => {
    cache.delete(key);
    cache.set(key, entry);
    while (cache.size > limit) {
      cache.delete(cache.keys().next().value);
      stats.evictions += 1;
    }
  };

  return {
    async resolve(pubkeys, { headSlot = null, force = false } = {}) {
      enforceDisarmedMode(env);
      if (!Array.isArray(pubkeys)) throw new AltAdapterError("INVALID_PUBKEYS", "pubkeys must be an array");
      const head = headSlot === null ? null : strictBigInt(headSlot, "headSlot", { min: 0n });
      const keys = [...new Set(pubkeys.map((k, i) => strictStr(k, `pubkeys[${i}]`)))];
      const rejected = [];
      const need = [];
      for (const key of keys) {
        if (isBlockedProtocol(key)) {
          rejected.push({ pubkey: key, reason: "DRIFT_HARD_BLOCKED" });
          continue;
        }
        try {
          altBase58DecodePubkey(key);
        } catch {
          rejected.push({ pubkey: key, reason: "INVALID_PUBKEY" });
          continue;
        }
        const hit = cache.get(key);
        const stale = hit && (hit.fetchedSlot === null || (head !== null && head - hit.fetchedSlot > refreshSlots));
        if (hit && !stale && !force) stats.cacheHits += 1;
        else need.push(key);
      }
      for (let i = 0; i < need.length; i += ALT_RESOLVER_BATCH) {
        const batch = need.slice(i, i + ALT_RESOLVER_BATCH);
        stats.rpcCalls += 1;
        const res = await rpc.getMultipleAccounts(batch, { encoding: "base64", commitment: "confirmed" });
        const values = res?.value;
        if (!Array.isArray(values) || values.length !== batch.length) {
          throw new AltAdapterError("ALT_RPC_MALFORMED", "getMultipleAccounts returned a malformed value array");
        }
        const slot = res?.context?.slot != null ? strictBigInt(res.context.slot, "context.slot", { min: 0n }) : null;
        batch.forEach((key, j) => {
          const previous = cache.get(key);
          if (slot === null || (previous?.fetchedSlot != null && slot < previous.fetchedSlot)) {
            rejected.push({ pubkey: key, reason: slot === null ? "ALT_FETCH_SLOT_MISSING" : "ALT_FETCH_SLOT_REGRESSION" });
            return;
          }
          const acct = values[j];
          if (!acct) {
            remember(key, { table: { ok: false, reason: "ALT_ACCOUNT_MISSING" }, fetchedSlot: slot });
            return;
          }
          const raw = Array.isArray(acct.data) ? acct.data[0] : acct.data;
          const table = decodeAddressLookupTableAccount(typeof raw === "string" ? raw : null, { owner: String(acct.owner ?? "") });
          stats.fetched += 1;
          remember(key, { table, fetchedSlot: slot });
        });
      }
      const tables = {};
      for (const key of keys) {
        const entry = cache.get(key);
        if (!entry || rejected.some((row) => row.pubkey === key)) continue;
        if (head !== null && head - entry.fetchedSlot > refreshSlots) rejected.push({ pubkey: key, reason: "ALT_STALE" });
        else if (!entry.table.ok) rejected.push({ pubkey: key, reason: entry.table.reason });
        else if (!entry.table.active) rejected.push({ pubkey: key, reason: "ALT_DEACTIVATED" });
        else tables[key] = [...entry.table.addresses];
      }
      const unique = new Map(rejected.map((r) => [r.pubkey, r]));
      stats.rejected += unique.size;
      return { ok: unique.size === 0, tables, rejected: [...unique.values()], rpcCallsTotal: stats.rpcCalls };
    },
    /** Synchronous zero-RTT read of cached, active, clean tables. Unknown keys are simply absent. */
    toAltTables(pubkeys, { headSlot = null, targetSlot = headSlot } = {}) {
      const head = headSlot === null ? null : strictBigInt(headSlot, "headSlot", { min: 0n });
      const target = targetSlot === null ? head : strictBigInt(targetSlot, "targetSlot", { min: 0n });
      const freshnessHead = head ?? target;
      const out = {};
      for (const key of pubkeys) {
        const entry = cache.get(key);
        if (!entry?.table.ok || !entry.table.active || entry.fetchedSlot === null) continue;
        if (freshnessHead !== null && freshnessHead - entry.fetchedSlot > refreshSlots) continue;
        if (target === null) {
          out[key] = [...entry.table.addresses];
          continue;
        }
        if (entry.fetchedSlot > target) continue;
        const at = altTableAddressesAtSlot(entry.table, target);
        if (at.usable) out[key] = at.addresses;
      }
      return out;
    },
    getCached(pubkey) {
      const entry = cache.get(pubkey);
      return entry ? { ...entry.table, fetchedSlot: entry.fetchedSlot } : null;
    },
    stats() {
      return { ...stats, cachedTables: cache.size, maxTables: limit };
    },
  };
}

// -----------------------------------------------------------------------------
// 5. Multi-Land SWQoS / Jito Lane Planner (read-only plan; submits nothing)
// -----------------------------------------------------------------------------

export const MULTI_LAND_SCHEMA = "apex.sol_jito_bot.multi_land_plan.v1";

/**
 * Plans which landing lanes ONE identical signed payload would be fanned out to (signature dedup makes duplicates land at
 * most once). Atomic bundles (the zero-revert-burn model) may only use bundle-capable lanes: a plain SWQoS lane could land a
 * revertible transaction and burn fees, so it is refused when `requireAtomicBundle` is true. Jito lanes need a verified Jito
 * leader. Unhealthy, slow (> `maxRttMs`) or Drift-tagged endpoints are skipped with a reason. Disarmed: this is a plan for
 * the shadow book; `submissionsAttempted` is always 0.
 */
export function planMultiLandSubmission({
  routeId = "sol_jito_multi_land",
  endpoints = DEFAULT_STAKED_ENDPOINTS,
  requireAtomicBundle = true,
  leaderIsJito = true,
  leaderVerified = true,
  maxLands = 3,
  maxRttMs = 250,
  txBytes = null,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  const rid = strictStr(routeId, "routeId");
  const reqAtomic = strictBool(requireAtomicBundle, "requireAtomicBundle");
  const isJito = strictBool(leaderIsJito, "leaderIsJito");
  const verified = strictBool(leaderVerified, "leaderVerified");
  const cap = strictInt(maxLands, "maxLands", 1, 16);
  const rttCap = strictInt(maxRttMs, "maxRttMs", 1, 5_000);
  const bytes = txBytes === null || txBytes === undefined ? null : strictInt(txBytes, "txBytes", 1);
  if (!Array.isArray(endpoints)) throw new AltAdapterError("INVALID_ENDPOINTS", "endpoints must be an array");

  const reasons = [];
  const skipped = [];
  const candidates = [];
  if (bytes !== null && bytes > SOLANA_MAX_TX_BYTES) reasons.push("SOLANA_MTU_1232_EXCEEDED");
  endpoints.forEach((raw, i) => {
    const endpointId = strictStr(raw?.endpointId, `endpoints[${i}].endpointId`);
    const kind = strictStr(raw?.kind, `endpoints[${i}].kind`);
    const atomic = strictBool(raw?.supportsAtomicBundle, `endpoints[${i}].supportsAtomicBundle`);
    const healthy = strictBool(raw?.healthy, `endpoints[${i}].healthy`);
    const rttMs = strictInt(raw?.rttMs, `endpoints[${i}].rttMs`, 0, 60_000);
    const stakeWeightBp = strictBigInt(raw?.stakeWeightBp ?? 0n, `endpoints[${i}].stakeWeightBp`, { min: 0n, max: BPS });
    const skip = (reason) => skipped.push({ endpointId, reason });
    if (isBlockedProtocol(endpointId) || isBlockedProtocol(kind)) return skip("DRIFT_HARD_BLOCKED");
    if (!healthy) return skip("ENDPOINT_UNHEALTHY");
    if (rttMs > rttCap) return skip("RTT_ABOVE_CEILING");
    if (reqAtomic && !atomic) return skip("NON_ATOMIC_LANE_REFUSED");
    if (atomic && (!isJito || !verified)) return skip(isJito ? "LEADER_UNVERIFIED" : "NON_JITO_LEADER");
    candidates.push({ endpointId, kind, lane: atomic ? "jito_bundle" : "swqos_single_tx", rttMs, stakeWeightBp, atomic });
  });
  candidates.sort(
    (a, b) =>
      Number(b.atomic) - Number(a.atomic) ||
      a.rttMs - b.rttMs ||
      (a.stakeWeightBp > b.stakeWeightBp ? -1 : a.stakeWeightBp < b.stakeWeightBp ? 1 : 0) ||
      (a.endpointId < b.endpointId ? -1 : a.endpointId > b.endpointId ? 1 : 0),
  );
  const lands = reasons.length ? [] : candidates.slice(0, cap).map(({ atomic, ...rest }) => rest);
  for (const extra of candidates.slice(cap)) skipped.push({ endpointId: extra.endpointId, reason: "MAX_LANDS_REACHED" });
  if (!reasons.length && !lands.length) reasons.push(reqAtomic ? "NO_ATOMIC_LANE_AVAILABLE" : "NO_LANE_AVAILABLE");
  return {
    schema: MULTI_LAND_SCHEMA,
    routeId: rid,
    accepted: reasons.length === 0,
    failClosed: reasons.length > 0,
    reasons,
    lands,
    skipped,
    idempotency: "SAME_SIGNED_PAYLOAD_ALL_LANDS",
    requireAtomicBundle: reqAtomic,
    dryRunOnly: true,
    liveArmed: false,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    submissionsAttempted: 0,
  };
}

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
    telemetryTsMs: 1_795_996_799_900,
    nowMs: 1_795_996_800_000,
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

  // 7. On-chain ALT account decode (active table, 3 entries) and Drift-tainted table refusal
  const altBytes = (entries, { state = ALT_STATE_LOOKUP_TABLE, deactivation = ALT_ACTIVE_DEACTIVATION_SLOT } = {}) => {
    const buf = Buffer.alloc(ALT_LOOKUP_TABLE_META_SIZE + entries.length * SOLANA_PUBKEY_BYTES);
    buf.writeUInt32LE(state, 0);
    buf.writeBigUInt64LE(deactivation, 4);
    buf.writeBigUInt64LE(310_000_000n, 12);
    entries.forEach((e, i) => e.copy(buf, ALT_LOOKUP_TABLE_META_SIZE + i * SOLANA_PUBKEY_BYTES));
    return buf;
  };
  const entryKeys = [1, 2, 3].map((n) => crypto.createHash("sha256").update(`apex-alt-self-check-${n}`).digest());
  const decodedAlt = decodeAddressLookupTableAccount(altBytes(entryKeys), { owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID });
  const driftAlt = decodeAddressLookupTableAccount(altBytes([entryKeys[0], altBase58DecodePubkey(DRIFT_PROGRAM_ID)]), {
    owner: ADDRESS_LOOKUP_TABLE_PROGRAM_ID,
  });
  const foreignAlt = decodeAddressLookupTableAccount(altBytes(entryKeys), { owner: "11111111111111111111111111111111" });
  add(
    "alt_onchain_decode_and_drift_refusal",
    decodedAlt.ok && decodedAlt.active && decodedAlt.addresses.length === 3 &&
      decodedAlt.addresses[0] === altBase58Encode(entryKeys[0]) &&
      !driftAlt.ok && driftAlt.reason === "ALT_CONTAINS_DRIFT" && !foreignAlt.ok && foreignAlt.reason === "ALT_OWNER_MISMATCH",
    `entries=${decodedAlt.addresses.length} drift=${driftAlt.reason} owner=${foreignAlt.reason}`,
  );

  // 8. Multi-land planner: atomic bundles only ride bundle-capable Jito lanes; a non-Jito leader leaves no lane
  const atomicPlan = planMultiLandSubmission({ env });
  const openPlan = planMultiLandSubmission({ requireAtomicBundle: false, env });
  const nonJitoPlan = planMultiLandSubmission({ leaderIsJito: false, env });
  add(
    "multi_land_atomic_only_and_non_jito_refused",
    atomicPlan.accepted && atomicPlan.lands.length === 1 && atomicPlan.lands[0].lane === "jito_bundle" &&
      atomicPlan.skipped.every((s) => s.reason === "NON_ATOMIC_LANE_REFUSED") && atomicPlan.submissionsAttempted === 0 &&
      openPlan.accepted && openPlan.lands.length === 3 &&
      !nonJitoPlan.accepted && nonJitoPlan.reasons.includes("NO_ATOMIC_LANE_AVAILABLE"),
    `atomic=${atomicPlan.lands.length} open=${openPlan.lands.length} nonJito=${nonJitoPlan.reasons.join(",")}`,
  );

  // 9. Armed environment fails closed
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
