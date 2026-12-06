/**
 * APEX Wave 27 (PR 4) — Unsigned Solana v0 Atomic-Arbitrage Bundle Verifier.
 *
 * Pure Lane A standalone module (zero external npm deps: Node 22 built-ins + local APEX modules).
 *
 *   STRICTLY UNSIGNED   The verifier never loads key material, never signs, and never calls any
 *                       send/broadcast RPC. A transaction that carries any non-zero signature byte
 *                       is rejected. Result objects always report `signaturesCreated: 0`,
 *                       `privateKeysLoaded: 0`, `broadcastsAttempted: 0`.
 *   READ-ONLY RPC       The only RPC methods touched are `getMultipleAccounts` (pre-state) and
 *                       `simulateTransaction` (`sigVerify: false`, `replaceRecentBlockhash: true`),
 *                       both on the `sol_rpc_safety.mjs` 7-method read-only allowlist. The injected
 *                       client is never asked for anything else.
 *   FAIL-CLOSED ORDER   Every hard invariant is checked on the exact bytes that would be simulated
 *                       BEFORE the first RPC call. A pre-sim violation performs zero network I/O.
 *
 * Pre-sim invariants (all collected; first one is the headline `reason`):
 *   - declared `computeUnits` is an exact BigInt in [1n, 1_400_000n] and equals the on-wire
 *     `SetComputeUnitLimit`; `SetComputeUnitPrice` equals the declared price.
 *   - serialized transaction length <= 1232 bytes (Solana packet MTU) and base64 <= 1644 chars.
 *   - `numRequiredSignatures === 1`; the only signer is the declared fee payer; every signature
 *     slot is all-zero (unsigned).
 *   - Drift (`DRIFT_PROGRAM_ID` and any "drift" tag) is absent from the plan, every instruction,
 *     every static / ALT-resolved account key, every entry of every supplied Address Lookup Table
 *     (referenced or not), and the raw message bytes.
 *   - exactly one tip: a top-level, static-key System transfer from the payer to a rotated account
 *     of `JITO_MAINNET_TIP_ACCOUNTS`, last in the transaction, amount == declared tip.
 *   - instruction order is `[flash borrow, swap+, flash repay, tip]` (Kamino klend) or
 *     `[start, borrow, swap+, repay, end, tip]` (MarginFi), every program id is allow-listed and
 *     static, klend repay `borrow_instruction_index` points at the real borrow instruction.
 *
 * Post-sim invariants (exact BigInt):
 *   - `sim.err === null`, `unitsConsumed <= 1_400_000n` and `<=` the declared compute-unit limit,
 *     no Drift program in the simulation logs.
 *   - `netProfitLamports = Δ(payer SOL) + Δ(payer WSOL)` from pre/post balances (the simulated
 *     post-state already contains the tx fee, the Jito tip and the real flash fee) and
 *     `netProfitLamports >= minProfitLamports`, the tip account delta equals the declared tip,
 *     and no other payer-owned token account the plan touches ends below its starting balance
 *     (mirror of `ApexAtomicFlashExecutor` I1/I2).
 */

import crypto from "node:crypto";

import {
  BPS,
  DEFAULT_MAX_SLOT_LAG,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  createSolanaReadOnlyRpcClient,
  enforceDisarmedMode,
  errText,
  isBlockedProtocol,
  isBlockedUnreferencedTableEntry,
  mulDivUp,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";
import {
  DEFAULT_MAX_TIP_SHARE_BP,
  JITO_MAINNET_TIP_ACCOUNTS,
  JITO_MIN_TIP_LAMPORTS,
  computeSolanaTxFeeLamports,
  selectJitoTipAccount,
} from "./jito_tip_engine.mjs";
import { VERIFIED_LENDING_PROTOCOLS } from "./lending_liq_scanner.mjs";
import { SANCTUM_INFINITY_PROGRAM_ID, VERIFIED_CLMM_VENUES } from "./lst_clmm_scanner.mjs";

// -----------------------------------------------------------------------------
// Constants
// -----------------------------------------------------------------------------

export const UNSIGNED_VERIFIER_SCHEMA = "apex.sol_jito.unsigned_tx_verifier.v1";

/** Solana packet MTU (1280 IPv6 MTU - 40 IPv6 header - 8 fragment header). */
export const SOLANA_MAX_TX_BYTES = 1232;
/** `ceil(1232 / 3) * 4`: longest legal base64 transaction string. */
export const SOLANA_MAX_BASE64_TX_CHARS = 1644;
export const SIGNATURE_BYTES = 64;
export const PUBKEY_BYTES = 32;
export const MAX_RESOLVED_ACCOUNTS = 256;

export const SYSTEM_PROGRAM_ID = "11111111111111111111111111111111";
export const COMPUTE_BUDGET_PROGRAM_ID = "ComputeBudget111111111111111111111111111111";
export const SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";
export const SYSVAR_INSTRUCTIONS_ID = "Sysvar1nstructions1111111111111111111111111";
export const WSOL_MINT = "So11111111111111111111111111111111111111112";
export const KAMINO_MAIN_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
export const JUPITER_V6_PROGRAM_ID = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4";
export const PUMPSWAP_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA";

export const ALLOWED_KLEND_MARKETS = Object.freeze(new Set([KAMINO_MAIN_MARKET]));

const KLEND_PROGRAM_ID = VERIFIED_LENDING_PROTOCOLS.klend.programId;
const MARGINFI_PROGRAM_ID = VERIFIED_LENDING_PROTOCOLS.marginfi.programId;

export const ALLOWED_FLASH_PROVIDERS = Object.freeze({
  klend: KLEND_PROGRAM_ID,
  marginfi: MARGINFI_PROGRAM_ID,
});

/** Swap programs a candidate bundle may invoke at top level (everything else is rejected). */
export const ALLOWED_SWAP_PROGRAM_IDS = Object.freeze(
  new Set([
    VERIFIED_CLMM_VENUES.orca_whirlpool.programId,
    VERIFIED_CLMM_VENUES.raydium_clmm.programId,
    VERIFIED_CLMM_VENUES.meteora_dlmm.programId,
    VERIFIED_CLMM_VENUES.phoenix.programId,
    SANCTUM_INFINITY_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
    JUPITER_V6_PROGRAM_ID,
  ]),
);

const TIP_ACCOUNT_SET = new Set(JITO_MAINNET_TIP_ACCOUNTS);
const TOKEN_PROGRAM_IDS = new Set([SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID]);
const SPL_TOKEN_ACCOUNT_MIN_LEN = 165;
const SPL_TOKEN_AMOUNT_OFFSET = 64;
const SPL_TOKEN_STATE_OFFSET = 108;
const U64_MAX = (1n << 64n) - 1n;
const KAMINO_FRACTION_ONE = 1n << 60n;
const MAX_PLAN_SCAN_NODES = 5_000;

function anchorDiscriminator(name) {
  return crypto.createHash("sha256").update(`global:${name}`).digest().subarray(0, 8);
}

export const DISCRIMINATORS = Object.freeze({
  klendFlashBorrow: anchorDiscriminator("flash_borrow_reserve_liquidity"),
  klendFlashRepay: anchorDiscriminator("flash_repay_reserve_liquidity"),
  marginfiStartFlashloan: anchorDiscriminator("lending_account_start_flashloan"),
  marginfiEndFlashloan: anchorDiscriminator("lending_account_end_flashloan"),
  marginfiBorrow: anchorDiscriminator("lending_account_borrow"),
  marginfiRepay: anchorDiscriminator("lending_account_repay"),
});

/** Fixed result flags: this module can never sign or broadcast. */
const SAFETY_FLAGS = Object.freeze({
  schema: UNSIGNED_VERIFIER_SCHEMA,
  liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
  broadcastsAttempted: 0,
  signaturesCreated: 0,
  privateKeysLoaded: 0,
});

export class UnsignedTxVerifierError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "UnsignedTxVerifierError";
    this.code = code;
  }
}

// -----------------------------------------------------------------------------
// Base58 / compact-u16 helpers (BigInt, bounded)
// -----------------------------------------------------------------------------

const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_INDEX = new Map([...B58_ALPHABET].map((ch, i) => [ch, BigInt(i)]));
const MAX_BASE58_INPUT_CHARS = 128;

export function base58Encode(bytes) {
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

export function base58Decode(text) {
  if (typeof text !== "string" || text.length === 0 || text.length > MAX_BASE58_INPUT_CHARS) {
    throw new UnsignedTxVerifierError("INVALID_BASE58", "base58 input must be a short non-empty string");
  }
  let n = 0n;
  for (const ch of text) {
    const v = B58_INDEX.get(ch);
    if (v === undefined) {
      throw new UnsignedTxVerifierError("INVALID_BASE58", "base58 input has an invalid character");
    }
    n = n * 58n + v;
  }
  const bytes = [];
  while (n > 0n) {
    bytes.push(Number(n & 0xffn));
    n >>= 8n;
  }
  bytes.reverse();
  let zeros = 0;
  for (const ch of text) {
    if (ch !== "1") break;
    zeros += 1;
  }
  return Buffer.from([...new Array(zeros).fill(0), ...bytes]);
}

/** Strict 32-byte base58 public key decode (32-44 chars, exact 32 bytes). */
export function decodePubkey(value, label = "pubkey") {
  if (typeof value !== "string" || value.length < 32 || value.length > 44) {
    throw new UnsignedTxVerifierError("INVALID_PUBKEY", `${label} must be a 32-44 char base58 string`);
  }
  const bytes = base58Decode(value);
  if (bytes.length !== PUBKEY_BYTES) {
    throw new UnsignedTxVerifierError("INVALID_PUBKEY", `${label} must decode to exactly 32 bytes`);
  }
  return bytes;
}

export function isValidPubkey(value) {
  try {
    decodePubkey(value);
    return true;
  } catch {
    return false;
  }
}

export function encodeShortVec(n) {
  if (!Number.isInteger(n) || n < 0 || n > 0xffff) {
    throw new UnsignedTxVerifierError("INVALID_SHORTVEC", `compact-u16 out of range: ${String(n)}`);
  }
  const out = [];
  let v = n;
  for (;;) {
    const low = v & 0x7f;
    v >>= 7;
    if (v === 0) {
      out.push(low);
      break;
    }
    out.push(low | 0x80);
  }
  return Buffer.from(out);
}

function readShortVec(buf, offset) {
  let value = 0;
  for (let i = 0; i < 3; i++) {
    if (offset + i >= buf.length) {
      throw new UnsignedTxVerifierError("TRUNCATED_MESSAGE", "compact-u16 runs past end of buffer");
    }
    const b = buf[offset + i];
    value |= (b & 0x7f) << (7 * i);
    if ((b & 0x80) === 0) {
      if (i > 0 && b === 0) {
        throw new UnsignedTxVerifierError("INVALID_SHORTVEC", "non-canonical compact-u16 (alias)");
      }
      if (value > 0xffff) {
        throw new UnsignedTxVerifierError("INVALID_SHORTVEC", "compact-u16 exceeds u16");
      }
      return { value, next: offset + i + 1 };
    }
  }
  throw new UnsignedTxVerifierError("INVALID_SHORTVEC", "compact-u16 longer than 3 bytes");
}

// -----------------------------------------------------------------------------
// v0 message / transaction codec (unsigned only: signature slots are zero placeholders)
// -----------------------------------------------------------------------------

function assertByte(n, label) {
  if (!Number.isInteger(n) || n < 0 || n > 255) {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", `${label} must be an integer 0..255`);
  }
  return n;
}

function assertMessageShape(msg) {
  if (!msg || typeof msg !== "object") {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", "message must be an object");
  }
  const { header, staticAccountKeys, compiledInstructions, addressTableLookups } = msg;
  if (!header || typeof header !== "object") {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", "message.header missing");
  }
  if (!Array.isArray(staticAccountKeys) || staticAccountKeys.length > 256) {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", "staticAccountKeys must be an array of <= 256 keys");
  }
  if (!Array.isArray(compiledInstructions) || compiledInstructions.length > 256) {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", "compiledInstructions must be an array of <= 256");
  }
  if (!Array.isArray(addressTableLookups) || addressTableLookups.length > 64) {
    throw new UnsignedTxVerifierError("MALFORMED_MESSAGE", "addressTableLookups must be an array of <= 64");
  }
  return msg;
}

export function serializeV0Message(msg) {
  const m = assertMessageShape(msg);
  const parts = [
    Buffer.from([
      0x80,
      assertByte(m.header.numRequiredSignatures, "numRequiredSignatures"),
      assertByte(m.header.numReadonlySignedAccounts, "numReadonlySignedAccounts"),
      assertByte(m.header.numReadonlyUnsignedAccounts, "numReadonlyUnsignedAccounts"),
    ]),
    encodeShortVec(m.staticAccountKeys.length),
  ];
  for (const k of m.staticAccountKeys) parts.push(decodePubkey(k, "staticAccountKey"));
  parts.push(decodePubkey(m.recentBlockhash, "recentBlockhash"));
  parts.push(encodeShortVec(m.compiledInstructions.length));
  for (const ix of m.compiledInstructions) {
    const data = Buffer.from(ix.data ?? []);
    parts.push(Buffer.from([assertByte(ix.programIdIndex, "programIdIndex")]));
    parts.push(encodeShortVec(ix.accountKeyIndexes.length));
    parts.push(Buffer.from(ix.accountKeyIndexes.map((i) => assertByte(i, "accountKeyIndex"))));
    parts.push(encodeShortVec(data.length));
    parts.push(data);
  }
  parts.push(encodeShortVec(m.addressTableLookups.length));
  for (const l of m.addressTableLookups) {
    parts.push(decodePubkey(l.accountKey, "lookupTableKey"));
    parts.push(encodeShortVec(l.writableIndexes.length));
    parts.push(Buffer.from(l.writableIndexes.map((i) => assertByte(i, "writableIndex"))));
    parts.push(encodeShortVec(l.readonlyIndexes.length));
    parts.push(Buffer.from(l.readonlyIndexes.map((i) => assertByte(i, "readonlyIndex"))));
  }
  return Buffer.concat(parts);
}

/** Wire transaction with all-zero signature placeholders (this module never produces a signature). */
export function serializeUnsignedV0Transaction(msg) {
  const body = serializeV0Message(msg);
  const nSigs = msg.header.numRequiredSignatures;
  return Buffer.concat([encodeShortVec(nSigs), Buffer.alloc(nSigs * SIGNATURE_BYTES), body]);
}

export function decodeV0Message(input) {
  const bytes = Buffer.from(input);
  let off = 0;
  const need = (n, what) => {
    if (n < 0 || off + n > bytes.length) {
      throw new UnsignedTxVerifierError("TRUNCATED_MESSAGE", `message truncated while reading ${what}`);
    }
  };
  need(1, "version prefix");
  const prefix = bytes[off++];
  if ((prefix & 0x80) === 0) {
    throw new UnsignedTxVerifierError("NOT_V0_MESSAGE", "legacy (unversioned) messages are rejected");
  }
  if ((prefix & 0x7f) !== 0) {
    throw new UnsignedTxVerifierError("NOT_V0_MESSAGE", `unsupported message version ${prefix & 0x7f}`);
  }
  need(3, "header");
  const header = {
    numRequiredSignatures: bytes[off++],
    numReadonlySignedAccounts: bytes[off++],
    numReadonlyUnsignedAccounts: bytes[off++],
  };
  let sv = readShortVec(bytes, off);
  off = sv.next;
  need(sv.value * PUBKEY_BYTES, "static account keys");
  const staticAccountKeys = [];
  for (let i = 0; i < sv.value; i++) {
    staticAccountKeys.push(base58Encode(bytes.subarray(off, off + PUBKEY_BYTES)));
    off += PUBKEY_BYTES;
  }
  need(PUBKEY_BYTES, "recent blockhash");
  const recentBlockhash = base58Encode(bytes.subarray(off, off + PUBKEY_BYTES));
  off += PUBKEY_BYTES;

  sv = readShortVec(bytes, off);
  off = sv.next;
  const compiledInstructions = [];
  for (let i = 0; i < sv.value; i++) {
    need(1, "program id index");
    const programIdIndex = bytes[off++];
    let c = readShortVec(bytes, off);
    off = c.next;
    need(c.value, "instruction account indexes");
    const accountKeyIndexes = Array.from(bytes.subarray(off, off + c.value));
    off += c.value;
    c = readShortVec(bytes, off);
    off = c.next;
    need(c.value, "instruction data");
    const data = Buffer.from(bytes.subarray(off, off + c.value));
    off += c.value;
    compiledInstructions.push({ programIdIndex, accountKeyIndexes, data });
  }

  sv = readShortVec(bytes, off);
  off = sv.next;
  const addressTableLookups = [];
  for (let i = 0; i < sv.value; i++) {
    need(PUBKEY_BYTES, "lookup table key");
    const accountKey = base58Encode(bytes.subarray(off, off + PUBKEY_BYTES));
    off += PUBKEY_BYTES;
    let c = readShortVec(bytes, off);
    off = c.next;
    need(c.value, "writable lookup indexes");
    const writableIndexes = Array.from(bytes.subarray(off, off + c.value));
    off += c.value;
    c = readShortVec(bytes, off);
    off = c.next;
    need(c.value, "readonly lookup indexes");
    const readonlyIndexes = Array.from(bytes.subarray(off, off + c.value));
    off += c.value;
    addressTableLookups.push({ accountKey, writableIndexes, readonlyIndexes });
  }
  if (off !== bytes.length) {
    throw new UnsignedTxVerifierError("TRAILING_BYTES", `${bytes.length - off} trailing byte(s) after message`);
  }
  return {
    version: 0,
    header,
    staticAccountKeys,
    recentBlockhash,
    compiledInstructions,
    addressTableLookups,
  };
}

export function decodeV0Transaction(input) {
  const bytes = Buffer.from(input);
  const sv = readShortVec(bytes, 0);
  const sigEnd = sv.next + sv.value * SIGNATURE_BYTES;
  if (sigEnd > bytes.length) {
    throw new UnsignedTxVerifierError("TRUNCATED_MESSAGE", "signature array runs past end of transaction");
  }
  const signatures = [];
  for (let i = 0; i < sv.value; i++) {
    const start = sv.next + i * SIGNATURE_BYTES;
    signatures.push(Buffer.from(bytes.subarray(start, start + SIGNATURE_BYTES)));
  }
  const rawMessage = Buffer.from(bytes.subarray(sigEnd));
  return { signatures, rawMessage, message: decodeV0Message(rawMessage), byteLength: bytes.length };
}

function isStaticWritable(header, staticCount, index) {
  if (index < header.numRequiredSignatures) {
    return index < header.numRequiredSignatures - header.numReadonlySignedAccounts;
  }
  return index < staticCount - header.numReadonlyUnsignedAccounts;
}

/** Resolves static keys + lookup-table keys in runtime order (static, ALT writable, ALT readonly). */
export function resolveMessageAccountKeys(message, lookupTables = []) {
  const tables = new Map();
  for (const t of lookupTables) tables.set(t.key, t.addresses);
  const loadedWritable = [];
  const loadedReadonly = [];
  for (const lookup of message.addressTableLookups) {
    const addresses = tables.get(lookup.accountKey);
    if (!addresses) {
      throw new UnsignedTxVerifierError(
        "ALT_UNRESOLVED",
        `lookup table ${lookup.accountKey} referenced by the message was not supplied`,
      );
    }
    for (const i of lookup.writableIndexes) {
      if (i >= addresses.length) {
        throw new UnsignedTxVerifierError("ALT_INDEX_OUT_OF_RANGE", `writable index ${i} >= table size`);
      }
      loadedWritable.push(addresses[i]);
    }
    for (const i of lookup.readonlyIndexes) {
      if (i >= addresses.length) {
        throw new UnsignedTxVerifierError("ALT_INDEX_OUT_OF_RANGE", `readonly index ${i} >= table size`);
      }
      loadedReadonly.push(addresses[i]);
    }
  }
  return {
    staticKeys: message.staticAccountKeys,
    loadedWritable,
    loadedReadonly,
    all: [...message.staticAccountKeys, ...loadedWritable, ...loadedReadonly],
  };
}

// -----------------------------------------------------------------------------
// Exact flash-fee helper
// -----------------------------------------------------------------------------

/**
 * Kamino klend flash-borrow fee for a reserve (no referrer): `ceil(amount * flashLoanFeeSf / 2^60)`.
 * `flashLoanFeeSf` is the reserve's 60-bit scaled fraction; `u64::MAX` means flash loans are
 * disabled for the reserve and fails closed. The simulated post-state remains the authority; this
 * value only feeds the gross-profit decomposition and the pre-sim plan sanity checks.
 */
export function computeKaminoFlashFeeLamports({ amountLamports, flashLoanFeeSf }) {
  if (typeof amountLamports !== "bigint" || typeof flashLoanFeeSf !== "bigint") {
    throw new TypeError("amountLamports and flashLoanFeeSf must be BigInt");
  }
  if (amountLamports < 0n) throw new RangeError("amountLamports must be >= 0");
  if (flashLoanFeeSf < 0n || flashLoanFeeSf > U64_MAX) {
    throw new RangeError("flashLoanFeeSf must be a u64");
  }
  if (flashLoanFeeSf === U64_MAX) {
    throw new RangeError("Kamino flash loans are disabled for this reserve (flashLoanFeeSf = u64::MAX)");
  }
  return mulDivUp(amountLamports, flashLoanFeeSf, KAMINO_FRACTION_ONE);
}

// -----------------------------------------------------------------------------
// Plan normalization (strict BigInt: no numbers, strings or booleans for money fields)
// -----------------------------------------------------------------------------

function strictBigIntField(plan, name, { min = null, max = null, fallback, code = "INVALID_PLAN_FIELD" }) {
  const raw = plan[name];
  if (raw === undefined && fallback !== undefined) return { ok: true, value: fallback };
  if (typeof raw !== "bigint") {
    return { ok: false, code, detail: `${name} must be an exact BigInt (got ${raw === null ? "null" : typeof raw})` };
  }
  if (min !== null && raw < min) return { ok: false, code, detail: `${name} (${raw}) must be >= ${min}` };
  if (max !== null && raw > max) return { ok: false, code, detail: `${name} (${raw}) must be <= ${max}` };
  return { ok: true, value: raw };
}

function normalizePlan(plan) {
  const violations = [];
  const out = {};
  const add = (code, detail) => violations.push({ code, detail: redactUrl(detail).slice(0, 240) });
  if (!plan || typeof plan !== "object") {
    return { ok: false, violations: [{ code: "MISSING_PLAN", detail: "plan object is required" }] };
  }

  // Compute units: dedicated codes so a bad/oversized limit is unmistakable.
  if (typeof plan.computeUnits !== "bigint" || plan.computeUnits <= 0n) {
    add(
      "INVALID_COMPUTE_UNITS",
      `computeUnits must be an exact BigInt >= 1n (got ${typeof plan.computeUnits === "bigint" ? plan.computeUnits : typeof plan.computeUnits})`,
    );
  } else if (plan.computeUnits > SOL_MAX_TX_COMPUTE_UNITS) {
    add(
      "COMPUTE_UNITS_EXCEED_LIMIT",
      `computeUnits ${plan.computeUnits} exceeds Solana transaction limit ${SOL_MAX_TX_COMPUTE_UNITS}`,
    );
  } else {
    out.computeUnits = plan.computeUnits;
  }

  const bigintFields = [
    ["microLamportsPerCu", { min: 0n, fallback: 0n }],
    ["borrowLamports", { min: 1n }],
    ["flashFeeLamports", { min: 0n }],
    ["tipLamports", { min: JITO_MIN_TIP_LAMPORTS }],
    ["minProfitLamports", { min: 1n }],
    ["maxTipShareBp", { min: 1n, max: 9_500n, fallback: DEFAULT_MAX_TIP_SHARE_BP }],
    ["maxSlotLag", { min: 0n, fallback: DEFAULT_MAX_SLOT_LAG }],
  ];
  for (const [name, opts] of bigintFields) {
    const r = strictBigIntField(plan, name, opts);
    if (r.ok) out[name] = r.value;
    else add(r.code, r.detail);
  }
  if (plan.tipAccountSeed !== undefined) {
    const r = strictBigIntField(plan, "tipAccountSeed", { min: 0n });
    if (r.ok) out.tipAccountSeed = r.value;
    else add(r.code, r.detail);
  }

  const provider = typeof plan.flashProvider === "string" ? plan.flashProvider.trim().toLowerCase() : "";
  if (!Object.hasOwn(ALLOWED_FLASH_PROVIDERS, provider)) {
    add("UNVERIFIED_FLASH_PROVIDER", `flashProvider must be one of ${Object.keys(ALLOWED_FLASH_PROVIDERS).join(", ")}`);
  } else {
    out.flashProvider = provider;
  }

  for (const name of ["payer", "tipAccount"]) {
    if (isValidPubkey(plan[name])) out[name] = plan[name];
    else add("INVALID_PLAN_FIELD", `${name} must be a base58 public key`);
  }
  const listField = (name, { min, max }) => {
    const raw = plan[name] ?? (min === 0 ? [] : undefined);
    if (!Array.isArray(raw) || raw.length < min || raw.length > max || !raw.every(isValidPubkey)) {
      add("INVALID_PLAN_FIELD", `${name} must be ${min}-${max} base58 public keys`);
      return null;
    }
    if (new Set(raw).size !== raw.length) {
      add("INVALID_PLAN_FIELD", `${name} must not contain duplicates`);
      return null;
    }
    return [...raw];
  };
  const wsol = listField("wsolAccounts", { min: 1, max: 4 });
  if (wsol) out.wsolAccounts = wsol;
  const intermediates = listField("intermediateTokenAccounts", { min: 0, max: 8 });
  if (intermediates) out.intermediateTokenAccounts = intermediates;

  if (plan.hops !== undefined) {
    if (!Array.isArray(plan.hops) || plan.hops.length > 16 || !plan.hops.every((h) => h && isValidPubkey(h.programId))) {
      add("INVALID_PLAN_FIELD", "hops must be an array of <= 16 objects with a base58 programId");
    } else {
      out.hops = plan.hops.map((h) => ({ ...h }));
    }
  }
  if (plan.postStateIncludesTxFee !== undefined && typeof plan.postStateIncludesTxFee !== "boolean") {
    add("INVALID_PLAN_FIELD", "postStateIncludesTxFee must be a boolean when supplied");
  } else {
    out.postStateIncludesTxFee = plan.postStateIncludesTxFee ?? true;
  }
  out.planId = typeof plan.planId === "string" ? plan.planId.slice(0, 64) : null;

  // Strict tip recipient allow-list (plan level) + deterministic rotation when a seed is supplied.
  if (out.tipAccount && !TIP_ACCOUNT_SET.has(out.tipAccount)) {
    add("TIP_RECIPIENT_NOT_ALLOWLISTED", "plan.tipAccount is not in JITO_MAINNET_TIP_ACCOUNTS");
  } else if (out.tipAccount && out.tipAccountSeed !== undefined && selectJitoTipAccount(out.tipAccountSeed) !== out.tipAccount) {
    add("TIP_ROTATION_MISMATCH", "plan.tipAccount does not match the rotated account for tipAccountSeed");
  }
  return { ok: violations.length === 0, plan: out, violations };
}

function scanBlocked(value, path, hits, state = { nodes: 0 }, depth = 0) {
  if (state.nodes++ > MAX_PLAN_SCAN_NODES || depth > 8) return;
  if (typeof value === "string") {
    if (isBlockedProtocol(value)) hits.push(path);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((v, i) => scanBlocked(v, `${path}[${i}]`, hits, state, depth + 1));
    return;
  }
  if (value && typeof value === "object" && !(value instanceof Uint8Array)) {
    for (const [k, v] of Object.entries(value)) {
      if (isBlockedProtocol(k)) hits.push(`${path}.${k}(key)`);
      scanBlocked(v, `${path}.${k}`, hits, state, depth + 1);
    }
  }
}

const DRIFT_KEY_BYTES = base58Decode(DRIFT_PROGRAM_ID);

function normalizeLookupTables(lookupTables) {
  if (!Array.isArray(lookupTables) || lookupTables.length > 64) {
    throw new UnsignedTxVerifierError("INVALID_LOOKUP_TABLES", "lookupTables must be an array of <= 64 tables");
  }
  const seen = new Set();
  return lookupTables.map((t) => {
    if (!t || !isValidPubkey(t.key) || !Array.isArray(t.addresses) || t.addresses.length > 256) {
      throw new UnsignedTxVerifierError("INVALID_LOOKUP_TABLES", "each table needs a base58 key and <= 256 addresses");
    }
    if (seen.has(t.key)) {
      throw new UnsignedTxVerifierError("INVALID_LOOKUP_TABLES", "duplicate lookup table key");
    }
    seen.add(t.key);
    if (!t.addresses.every(isValidPubkey)) {
      throw new UnsignedTxVerifierError("INVALID_LOOKUP_TABLES", "lookup table contains an invalid address");
    }
    return { key: t.key, addresses: [...t.addresses] };
  });
}

function strictBase64Decode(text) {
  if (typeof text !== "string" || text.length === 0) {
    throw new UnsignedTxVerifierError("INVALID_TX_ENCODING", "base64 transaction must be a non-empty string");
  }
  if (text.length > SOLANA_MAX_BASE64_TX_CHARS) {
    throw new UnsignedTxVerifierError("TX_TOO_LARGE", `base64 transaction has ${text.length} chars (> ${SOLANA_MAX_BASE64_TX_CHARS})`);
  }
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(text) || text.length % 4 !== 0) {
    throw new UnsignedTxVerifierError("INVALID_TX_ENCODING", "transaction is not canonical base64");
  }
  return Buffer.from(text, "base64");
}

function readU64(buf, off) {
  return buf.readBigUInt64LE(off);
}

// -----------------------------------------------------------------------------
// Pre-simulation invariants (pure, zero I/O)
// -----------------------------------------------------------------------------

function classifyInstruction(ix, ctx) {
  const programKey = ctx.all[ix.programIdIndex];
  const base = { ix, programKey, accountKeys: ix.accountKeyIndexes.map((i) => ctx.all[i]), index: ix.index };
  const data = ix.data;
  if (programKey === COMPUTE_BUDGET_PROGRAM_ID) {
    if (data.length < 1) return { ...base, kind: "compute_budget", sub: "unexpected" };
    if (data[0] === 2 && data.length === 5) return { ...base, kind: "compute_budget", sub: "limit", value: BigInt(data.readUInt32LE(1)) };
    if (data[0] === 3 && data.length === 9) return { ...base, kind: "compute_budget", sub: "price", value: readU64(data, 1) };
    if (data[0] === 4 && data.length === 5) return { ...base, kind: "compute_budget", sub: "loaded_data_limit", value: BigInt(data.readUInt32LE(1)) };
    return { ...base, kind: "compute_budget", sub: "unexpected" };
  }
  if (programKey === SYSTEM_PROGRAM_ID) {
    if (data.length === 12 && data.readUInt32LE(0) === 2) {
      return { ...base, kind: "system_transfer", lamports: readU64(data, 4) };
    }
    return { ...base, kind: "system_other" };
  }
  if (programKey === KLEND_PROGRAM_ID) {
    const disc = data.subarray(0, 8);
    if (disc.equals(DISCRIMINATORS.klendFlashBorrow) && data.length === 16) {
      return { ...base, kind: "klend_borrow", amount: readU64(data, 8) };
    }
    if (disc.equals(DISCRIMINATORS.klendFlashRepay) && data.length === 17) {
      return { ...base, kind: "klend_repay", amount: readU64(data, 8), borrowInstructionIndex: data[16] };
    }
    return { ...base, kind: "lender_other" };
  }
  if (programKey === MARGINFI_PROGRAM_ID) {
    const disc = data.subarray(0, 8);
    if (disc.equals(DISCRIMINATORS.marginfiStartFlashloan) && data.length === 16) {
      return { ...base, kind: "mfi_start", endIndex: readU64(data, 8) };
    }
    if (disc.equals(DISCRIMINATORS.marginfiEndFlashloan) && data.length === 8) return { ...base, kind: "mfi_end" };
    if (disc.equals(DISCRIMINATORS.marginfiBorrow) && data.length >= 16) {
      return { ...base, kind: "mfi_borrow", amount: readU64(data, 8) };
    }
    if (disc.equals(DISCRIMINATORS.marginfiRepay) && data.length >= 16) {
      return { ...base, kind: "mfi_repay", amount: readU64(data, 8) };
    }
    return { ...base, kind: "lender_other" };
  }
  if (ALLOWED_SWAP_PROGRAM_IDS.has(programKey)) return { ...base, kind: "swap" };
  return { ...base, kind: "unknown" };
}

function checkKlendFlashAccounts(borrow, repay, plan, add) {
  const b = borrow.accountKeys;
  const r = repay.accountKeys;
  if (b.length !== 12 || r.length !== 12) {
    add("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash borrow/repay must carry exactly 12 accounts (no remaining accounts)");
    return;
  }
  if (b[0] !== plan.payer || r[0] !== plan.payer) add("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash authority must be the payer");
  if (!ALLOWED_KLEND_MARKETS.has(b[2]) || r[2] !== b[2]) {
    add("LENDING_MARKET_NOT_ALLOWLISTED", "klend flash instructions must use an allow-listed lending market (Kamino Main Market)");
  }
  if (r[3] !== b[3]) add("FLASH_RESERVE_MISMATCH", "flash repay reserve differs from flash borrow reserve");
  if (b[4] !== WSOL_MINT || r[4] !== WSOL_MINT) add("FLASH_ASSET_NOT_WSOL", "flash reserve liquidity mint must be WSOL");
  if (r[5] !== b[5]) add("FLASH_RESERVE_MISMATCH", "flash repay destination liquidity differs from borrow source liquidity");
  if (!plan.wsolAccounts.includes(b[6]) || r[6] !== b[6]) {
    add("FLASH_USER_ACCOUNT_MISMATCH", "flash borrow destination / repay source must be the same declared WSOL account");
  }
  if (r[7] !== b[7]) add("FLASH_RESERVE_MISMATCH", "flash fee receiver differs between borrow and repay");
  for (const side of [b, r]) {
    if (side[8] !== KLEND_PROGRAM_ID || side[9] !== KLEND_PROGRAM_ID) {
      add("FLASH_REFERRER_FORBIDDEN", "klend flash instructions must not carry a referrer (exact protocol-fee accounting)");
    }
    if (side[10] !== SYSVAR_INSTRUCTIONS_ID) add("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash sysvar account must be the instructions sysvar");
    if (side[11] !== SPL_TOKEN_PROGRAM_ID) add("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash token program must be the SPL Token program");
  }
}

function validateInstructionSequence(classified, plan, add, analysis) {
  const core = classified.filter((c) => c.kind !== "compute_budget");
  const lastBudgetIndex = classified.reduce((acc, c) => (c.kind === "compute_budget" ? c.index : acc), -1);
  if (core.length > 0 && lastBudgetIndex > core[0].index) {
    add("COMPUTE_BUDGET_NOT_LEADING", "ComputeBudget instructions must precede every other instruction");
  }
  for (const c of classified) {
    if (c.kind === "unknown") add("UNALLOWLISTED_PROGRAM", `instruction #${c.index} invokes a program that is not allow-listed`);
    else if (c.kind === "system_other") add("UNEXPECTED_SYSTEM_PROGRAM_INSTRUCTION", `instruction #${c.index} is a System program instruction other than the Jito tip transfer`);
    else if (c.kind === "lender_other") add("UNEXPECTED_LENDER_INSTRUCTION", `instruction #${c.index} is not a recognized flash-loan instruction`);
  }
  const transfers = classified.filter((c) => c.kind === "system_transfer");
  if (transfers.length > 1) add("MULTIPLE_TIP_TRANSFERS", `${transfers.length} System transfers found; exactly one Jito tip transfer is allowed`);

  const isKlend = plan.flashProvider === "klend";
  const minCore = isKlend ? 4 : 6;
  if (core.length < minCore) {
    add("FLASH_SEQUENCE_INVALID", `expected at least ${minCore} non-ComputeBudget instructions, found ${core.length}`);
    return;
  }
  const tip = core[core.length - 1];
  if (tip.kind !== "system_transfer") {
    add("TIP_NOT_LAST", "the Jito tip System transfer must be the last instruction");
  } else {
    analysis.tipIndex = tip.index;
  }

  let swaps;
  if (isKlend) {
    const borrow = core[0];
    const repay = core[core.length - 2];
    swaps = core.slice(1, -2);
    if (borrow.kind !== "klend_borrow") add("FLASH_BORROW_NOT_FIRST", "first non-ComputeBudget instruction must be klend flash_borrow_reserve_liquidity");
    if (repay.kind !== "klend_repay") add("FLASH_REPAY_NOT_BEFORE_TIP", "klend flash_repay_reserve_liquidity must immediately precede the tip");
    if (borrow.kind === "klend_borrow" && repay.kind === "klend_repay") {
      analysis.borrowIndex = borrow.index;
      analysis.repayIndex = repay.index;
      if (borrow.amount !== plan.borrowLamports) {
        add("FLASH_AMOUNT_MISMATCH", `on-wire borrow ${borrow.amount} != declared borrowLamports ${plan.borrowLamports}`);
      }
      if (repay.amount !== borrow.amount) {
        add("FLASH_AMOUNT_MISMATCH", `repay liquidity_amount ${repay.amount} != borrow ${borrow.amount}`);
      }
      if (repay.borrowInstructionIndex !== borrow.index) {
        add("FLASH_BORROW_INDEX_MISMATCH", `repay borrow_instruction_index ${repay.borrowInstructionIndex} != actual borrow index ${borrow.index}`);
      }
      checkKlendFlashAccounts(borrow, repay, plan, add);
    }
  } else {
    const start = core[0];
    const borrow = core[1];
    const repay = core[core.length - 3];
    const end = core[core.length - 2];
    swaps = core.slice(2, -3);
    if (start.kind !== "mfi_start") add("FLASH_BORROW_NOT_FIRST", "first non-ComputeBudget instruction must be marginfi lending_account_start_flashloan");
    if (borrow.kind !== "mfi_borrow") add("FLASH_SEQUENCE_INVALID", "marginfi lending_account_borrow must follow start_flashloan");
    if (repay.kind !== "mfi_repay") add("FLASH_REPAY_NOT_BEFORE_TIP", "marginfi lending_account_repay must precede end_flashloan");
    if (end.kind !== "mfi_end") add("FLASH_SEQUENCE_INVALID", "marginfi lending_account_end_flashloan must immediately precede the tip");
    if (start.kind === "mfi_start" && end.kind === "mfi_end") {
      analysis.borrowIndex = start.index;
      analysis.repayIndex = end.index;
      if (start.endIndex !== BigInt(end.index)) {
        add("FLASH_BORROW_INDEX_MISMATCH", `start_flashloan end_index ${start.endIndex} != actual end index ${end.index}`);
      }
    }
    if (borrow.kind === "mfi_borrow" && borrow.amount !== plan.borrowLamports) {
      add("FLASH_AMOUNT_MISMATCH", `on-wire borrow ${borrow.amount} != declared borrowLamports ${plan.borrowLamports}`);
    }
    if (borrow.kind === "mfi_borrow" && repay.kind === "mfi_repay" && repay.amount < borrow.amount) {
      add("FLASH_AMOUNT_MISMATCH", `repay ${repay.amount} < borrow ${borrow.amount}`);
    }
    for (const c of [start, borrow, repay, end]) {
      if (!c.accountKeys.includes(plan.payer)) add("FLASH_ACCOUNT_LAYOUT_INVALID", `marginfi instruction #${c.index} does not reference the payer`);
    }
  }

  if (swaps.length < 1) add("NO_SWAP_INSTRUCTIONS", "at least one allow-listed swap instruction is required between borrow and repay");
  for (const s of swaps) {
    if (s.kind !== "swap" && s.kind !== "unknown" && s.kind !== "system_other" && s.kind !== "lender_other") {
      add("FLASH_SEQUENCE_INVALID", `instruction #${s.index} (${s.kind}) is not allowed between flash borrow and repay`);
    }
  }
  analysis.swapIndexes = swaps.filter((s) => s.kind === "swap").map((s) => s.index);
  analysis.swapProgramIds = swaps.filter((s) => s.kind === "swap").map((s) => s.programKey);
  if (plan.hops) {
    const declared = plan.hops.map((h) => h.programId);
    if (declared.length !== analysis.swapProgramIds.length || declared.some((p, i) => p !== analysis.swapProgramIds[i])) {
      add("HOP_PROGRAM_MISMATCH", "plan.hops program ids do not match the on-wire swap instruction program ids");
    }
  }

  // Tip transfer shape.
  if (tip.kind === "system_transfer") {
    const [from, to] = tip.accountKeys;
    if (tip.accountKeys.length !== 2 || from !== plan.payer) {
      add("TIP_TRANSFER_INVALID", "tip transfer must have exactly [payer, recipient] accounts");
    }
    if (!TIP_ACCOUNT_SET.has(to)) {
      add("TIP_RECIPIENT_NOT_ALLOWLISTED", "on-wire tip recipient is not in JITO_MAINNET_TIP_ACCOUNTS");
    } else if (to !== plan.tipAccount) {
      add("TIP_RECIPIENT_MISMATCH", "on-wire tip recipient differs from plan.tipAccount");
    }
    if (tip.ix.accountKeyIndexes[1] >= analysis.staticKeyCount) {
      add("TIP_ACCOUNT_IN_ALT", "the tip recipient must be a static account key, never an Address Lookup Table entry");
    }
    if (tip.lamports !== plan.tipLamports) {
      add("TIP_AMOUNT_MISMATCH", `on-wire tip ${tip.lamports} != declared tipLamports ${plan.tipLamports}`);
    }
  }
}

/**
 * Pure pre-simulation verifier. Never touches the network. Returns `{ ok, reason, violations, ... }`;
 * `ok === true` means the exact serialized bytes may be handed to read-only `simulateTransaction`.
 */
export function verifyPreSimInvariants({ plan, unsignedTx, lookupTables = [] } = {}) {
  const violations = [];
  const add = (code, detail) => violations.push({ code, detail: redactUrl(detail).slice(0, 240) });
  const finish = (extra = {}) => ({
    ...SAFETY_FLAGS,
    stage: "PRE_SIM_INVARIANTS",
    ok: violations.length === 0,
    reason: violations.length ? violations[0].code : "OK",
    detail: violations.length ? violations[0].detail : "",
    violations,
    rpcCallsMade: 0,
    ...extra,
  });

  // 1. Drift anywhere in the plan or the supplied message struct.
  const driftHits = [];
  scanBlocked(plan, "plan", driftHits);
  if (unsignedTx && typeof unsignedTx === "object" && unsignedTx.message) {
    scanBlocked(unsignedTx.message, "message", driftHits);
  }
  for (const hit of driftHits) add("BLOCKED_PROTOCOL_DRIFT", `Drift tag/identifier found at ${hit}`);

  // 2. Strict plan validation (exact BigInt money fields, allow-listed tip, provider).
  const normalized = normalizePlan(plan);
  for (const v of normalized.violations) violations.push(v);
  // An invalid plan cannot anchor any on-wire cross-check: stop before touching the transaction.
  if (!normalized.ok) return finish();
  const p = normalized.plan;

  // 3. Transaction bytes (struct input is serialized first so we always verify exact wire bytes).
  let txBytes;
  let tables;
  try {
    tables = normalizeLookupTables(lookupTables);
    if (!unsignedTx || typeof unsignedTx !== "object") {
      throw new UnsignedTxVerifierError("MISSING_TX", "unsignedTx is required");
    }
    if (typeof unsignedTx.base64 === "string") txBytes = strictBase64Decode(unsignedTx.base64);
    else if (unsignedTx.bytes instanceof Uint8Array) txBytes = Buffer.from(unsignedTx.bytes);
    else if (unsignedTx.message) txBytes = serializeUnsignedV0Transaction(unsignedTx.message);
    else throw new UnsignedTxVerifierError("MISSING_TX", "unsignedTx needs base64, bytes or message");
  } catch (err) {
    add(err.code || "INVALID_TX", errText(err, 200));
    return finish();
  }
  const serializedBytes = txBytes.length;
  if (serializedBytes > SOLANA_MAX_TX_BYTES) {
    add("TX_TOO_LARGE", `serialized transaction is ${serializedBytes} bytes (> ${SOLANA_MAX_TX_BYTES})`);
    return finish({ serializedBytes });
  }

  let decoded;
  try {
    decoded = decodeV0Transaction(txBytes);
  } catch (err) {
    add(err.code || "INVALID_TX", errText(err, 200));
    return finish({ serializedBytes });
  }
  const { message, signatures, rawMessage } = decoded;
  const header = message.header;

  // 4. Signer topology and strictly-unsigned guarantee.
  if (header.numRequiredSignatures !== 1) {
    add("NUM_REQUIRED_SIGNATURES_NOT_ONE", `numRequiredSignatures is ${header.numRequiredSignatures}, must be exactly 1`);
  }
  if (signatures.length !== header.numRequiredSignatures) {
    add("SIGNATURE_COUNT_MISMATCH", `${signatures.length} signature slot(s) != header.numRequiredSignatures ${header.numRequiredSignatures}`);
  }
  if (signatures.some((s) => s.some((b) => b !== 0))) {
    add("SIGNATURE_PRESENT", "transaction carries a non-zero signature; the verifier only accepts unsigned transactions");
  }
  if (
    header.numRequiredSignatures + header.numReadonlyUnsignedAccounts > message.staticAccountKeys.length ||
    header.numReadonlySignedAccounts >= Math.max(header.numRequiredSignatures, 1)
  ) {
    add("INVALID_MESSAGE_HEADER", "message header is inconsistent with the static account key count");
  }
  if (message.staticAccountKeys[0] !== p.payer) {
    add("PAYER_MISMATCH", "static key #0 (fee payer / only signer) differs from plan.payer");
  }

  // 5. Account resolution + Drift scan over EVERYTHING (static, ALT-resolved, whole ALT contents, raw bytes).
  let ctx;
  try {
    ctx = resolveMessageAccountKeys(message, tables);
  } catch (err) {
    add(err.code || "ALT_UNRESOLVED", errText(err, 200));
    return finish({ serializedBytes });
  }
  if (new Set(ctx.all).size !== ctx.all.length) {
    add("DUPLICATE_ACCOUNT_KEY", "an account key appears more than once across static and lookup-table accounts");
  }
  if (ctx.all.length > MAX_RESOLVED_ACCOUNTS) {
    add("TOO_MANY_ACCOUNTS", `${ctx.all.length} resolved accounts`);
  }
  ctx.all.forEach((k, i) => {
    if (k === DRIFT_PROGRAM_ID || isBlockedProtocol(k)) add("BLOCKED_PROTOCOL_DRIFT", `Drift account key at resolved index ${i}`);
  });
  // Whole-table rule: a blocked table key, or the Drift program id at any index, loaded or not. The dSOL mint is refused
  // where the message loads it (it is then in `ctx.all`, checked just above), not for sitting in a shared table at an
  // index this message never references.
  for (const t of tables) {
    if (isBlockedProtocol(t.key)) add("BLOCKED_PROTOCOL_DRIFT", `Drift identifier used as lookup table key ${t.key}`);
    t.addresses.forEach((a, i) => {
      if (a === DRIFT_PROGRAM_ID || isBlockedUnreferencedTableEntry(a)) add("BLOCKED_PROTOCOL_DRIFT", `Drift address in lookup table ${t.key} entry #${i}`);
    });
  }
  if (rawMessage.includes(DRIFT_KEY_BYTES)) add("BLOCKED_PROTOCOL_DRIFT", "Drift program id bytes present in the raw message");

  // 6. Instruction decoding, program allow-list, sequence, compute budget and tip.
  const analysis = { staticKeyCount: message.staticAccountKeys.length, serializedBytes };
  const classified = [];
  let structurallyValid = true;
  message.compiledInstructions.forEach((ix, index) => {
    if (ix.programIdIndex >= message.staticAccountKeys.length) {
      add("PROGRAM_ID_FROM_ALT", `instruction #${index} program id index ${ix.programIdIndex} is not a static key`);
      structurallyValid = false;
      return;
    }
    if (ix.accountKeyIndexes.some((i) => i >= ctx.all.length)) {
      add("INSTRUCTION_ACCOUNT_INDEX_OUT_OF_RANGE", `instruction #${index} references an account index outside the resolved key list`);
      structurallyValid = false;
      return;
    }
    classified.push(classifyInstruction({ ...ix, index }, ctx));
  });

  const limits = classified.filter((c) => c.kind === "compute_budget" && c.sub === "limit");
  const prices = classified.filter((c) => c.kind === "compute_budget" && c.sub === "price");
  if (classified.some((c) => c.kind === "compute_budget" && c.sub === "unexpected")) {
    add("UNEXPECTED_COMPUTE_BUDGET_INSTRUCTION", "only SetComputeUnitLimit, SetComputeUnitPrice and SetLoadedAccountsDataSizeLimit are allowed");
  }
  if (limits.length !== 1) {
    add("COMPUTE_UNIT_LIMIT_MISSING", `exactly one SetComputeUnitLimit is required (found ${limits.length})`);
  } else {
    if (limits[0].value > SOL_MAX_TX_COMPUTE_UNITS) {
      add("COMPUTE_UNITS_EXCEED_LIMIT", `on-wire SetComputeUnitLimit ${limits[0].value} exceeds ${SOL_MAX_TX_COMPUTE_UNITS}`);
    }
    if (limits[0].value !== p.computeUnits) {
      add("COMPUTE_UNITS_MISMATCH", `on-wire SetComputeUnitLimit ${limits[0].value} != declared computeUnits ${p.computeUnits}`);
    }
  }
  if (prices.length > 1) add("COMPUTE_UNIT_PRICE_DUPLICATE", "at most one SetComputeUnitPrice is allowed");
  const onWirePrice = prices.length === 1 ? prices[0].value : 0n;
  if (onWirePrice !== p.microLamportsPerCu) {
    add("COMPUTE_UNIT_PRICE_MISMATCH", `on-wire price ${onWirePrice} != declared microLamportsPerCu ${p.microLamportsPerCu}`);
  }

  if (structurallyValid) {
    validateInstructionSequence(classified, p, add, analysis);
  } else {
    add("FLASH_SEQUENCE_INVALID", "instruction sequence could not be validated because the message is structurally invalid");
  }

  // 7. Exact tx fee from the declared limit/price (base signature fee + ceil(cu * price / 1e6)).
  const fee = computeSolanaTxFeeLamports({
    signatureCount: 1n,
    computeUnits: p.computeUnits,
    microLamportsPerCu: p.microLamportsPerCu,
  });
  const txFeeLamports = fee.ok ? fee.totalTxFeeLamports : null;

  const simAddresses = [];
  for (const a of [p.payer, ...(p.wsolAccounts ?? []), ...(p.intermediateTokenAccounts ?? []), p.tipAccount]) {
    if (a && !simAddresses.includes(a)) simAddresses.push(a);
  }

  const base64 = txBytes.toString("base64");
  return finish({
    serializedBytes,
    base64,
    plan: p,
    message,
    resolvedAccountKeys: ctx.all,
    simAddresses,
    analysis,
    txFeeLamports,
  });
}

// -----------------------------------------------------------------------------
// Exact balance-delta accounting (SOL + WSOL) from pre/post balance snapshots
// -----------------------------------------------------------------------------

function decodeAccountInfo(info, label) {
  if (info === null || info === undefined) return null;
  if (typeof info !== "object" || !Array.isArray(info.data) || info.data[1] !== "base64" || typeof info.data[0] !== "string") {
    throw new UnsignedTxVerifierError("MALFORMED_ACCOUNT_INFO", `${label} must be a base64-encoded account`);
  }
  return {
    lamports: toStrictBigInt(info.lamports, `${label}.lamports`, { min: 0n }),
    owner: String(info.owner),
    data: Buffer.from(info.data[0], "base64"),
  };
}

function decodeTokenAccount(decoded) {
  if (!decoded || !TOKEN_PROGRAM_IDS.has(decoded.owner) || decoded.data.length < SPL_TOKEN_ACCOUNT_MIN_LEN) return null;
  return {
    mint: base58Encode(decoded.data.subarray(0, 32)),
    owner: base58Encode(decoded.data.subarray(32, 64)),
    amount: readU64(decoded.data, SPL_TOKEN_AMOUNT_OFFSET),
    state: decoded.data[SPL_TOKEN_STATE_OFFSET],
  };
}

/**
 * Builds Solana-RPC-`meta`-shaped balance arrays (`preBalances`, `postBalances`, `preTokenBalances`,
 * `postTokenBalances`) from `getMultipleAccounts` pre-state and `simulateTransaction` post-state
 * (both base64 account lists in `accountKeys` order).
 */
export function buildBalanceMeta({ accountKeys, preAccounts, postAccounts }) {
  if (![preAccounts, postAccounts].every((a) => Array.isArray(a) && a.length === accountKeys.length)) {
    throw new UnsignedTxVerifierError("SNAPSHOT_LENGTH_MISMATCH", "pre/post account snapshots must match the requested addresses");
  }
  const meta = { accountKeys: [...accountKeys], preBalances: [], postBalances: [], preTokenBalances: [], postTokenBalances: [] };
  accountKeys.forEach((key, i) => {
    const pre = decodeAccountInfo(preAccounts[i], `pre[${i}]`);
    const post = decodeAccountInfo(postAccounts[i], `post[${i}]`);
    if (!pre || !post) {
      throw new UnsignedTxVerifierError("SNAPSHOT_ACCOUNT_MISSING", `account ${key} missing from the ${!pre ? "pre" : "post"}-simulation snapshot`);
    }
    meta.preBalances.push(pre.lamports);
    meta.postBalances.push(post.lamports);
    const preTok = decodeTokenAccount(pre);
    const postTok = decodeTokenAccount(post);
    if (preTok) meta.preTokenBalances.push({ accountIndex: i, mint: preTok.mint, owner: preTok.owner, amount: preTok.amount, state: preTok.state });
    if (postTok) meta.postTokenBalances.push({ accountIndex: i, mint: postTok.mint, owner: postTok.owner, amount: postTok.amount, state: postTok.state });
  });
  return meta;
}

function tokenAmount(entry) {
  return toStrictBigInt(entry.uiTokenAmount?.amount ?? entry.amount, "tokenBalance.amount", { min: 0n });
}

/**
 * Exact BigInt `SOL + WSOL` delta for `payer`:
 *   Δsol  = postBalances[payer] - preBalances[payer]
 *   Δwsol = Σ (post - pre) over payer-owned WSOL token accounts
 * Any other payer-owned token account whose balance decreases is reported in `decreasedTokens`.
 * Fails closed on length mismatches, missing/reassigned token accounts and invalid WSOL accounts.
 */
export function computeNetBalanceDelta({
  accountKeys,
  preBalances,
  postBalances,
  preTokenBalances = [],
  postTokenBalances = [],
  payer,
  wsolMint = WSOL_MINT,
  wsolAccounts = null,
}) {
  const n = accountKeys.length;
  if (preBalances.length !== n || postBalances.length !== n) {
    throw new UnsignedTxVerifierError("SNAPSHOT_LENGTH_MISMATCH", "balance arrays must match accountKeys length");
  }
  const payerIndex = accountKeys.indexOf(payer);
  if (payerIndex < 0) throw new UnsignedTxVerifierError("PAYER_NOT_IN_SNAPSHOT", "payer is not part of the balance snapshot");
  const lamports = (v, label) => toStrictBigInt(v, label, { min: 0n });
  const solDeltaLamports = lamports(postBalances[payerIndex], "postBalances[payer]") - lamports(preBalances[payerIndex], "preBalances[payer]");

  const postByIndex = new Map(postTokenBalances.map((t) => [t.accountIndex, t]));
  let wsolDeltaRaw = 0n;
  const tokenDeltas = [];
  const decreasedTokens = [];
  const seenWsol = new Set();
  for (const pre of preTokenBalances) {
    const post = postByIndex.get(pre.accountIndex);
    if (!post) {
      throw new UnsignedTxVerifierError("TOKEN_ACCOUNT_MISSING_POST", `token account #${pre.accountIndex} disappeared in the simulated post-state`);
    }
    if (post.mint !== pre.mint || post.owner !== pre.owner) {
      throw new UnsignedTxVerifierError("TOKEN_ACCOUNT_REASSIGNED", `token account #${pre.accountIndex} changed mint or owner`);
    }
    if (pre.owner !== payer) continue;
    const delta = tokenAmount(post) - tokenAmount(pre);
    const address = accountKeys[pre.accountIndex];
    tokenDeltas.push({ accountIndex: pre.accountIndex, address, mint: pre.mint, delta });
    if (pre.mint === wsolMint) {
      wsolDeltaRaw += delta;
      seenWsol.add(address);
    } else if (delta < 0n) {
      decreasedTokens.push({ address, mint: pre.mint, delta });
    }
  }
  if (wsolAccounts) {
    for (const a of wsolAccounts) {
      if (!seenWsol.has(a)) {
        throw new UnsignedTxVerifierError("WSOL_ACCOUNT_INVALID", `declared WSOL account ${a} is not a payer-owned WSOL token account in the snapshot`);
      }
    }
  }
  return {
    solDeltaLamports,
    wsolDeltaRaw,
    netDeltaLamports: solDeltaLamports + wsolDeltaRaw,
    tokenDeltas,
    decreasedTokens,
    payerIndex,
  };
}

// -----------------------------------------------------------------------------
// Post-simulation verification (pure; consumes already-fetched RPC results)
// -----------------------------------------------------------------------------

/**
 * @param {object} preSim        `ok` result of `verifyPreSimInvariants`
 * @param {object} preState      `getMultipleAccounts` result `{ context: { slot }, value: [...] }`
 * @param {object} simResponse   `simulateTransaction` result `{ context: { slot }, value: {...} }`
 */
export function evaluateSimulationResult({ preSim, preState, simResponse }) {
  const violations = [];
  const add = (code, detail) => violations.push({ code, detail: redactUrl(detail).slice(0, 240) });
  const p = preSim.plan;
  const finish = (extra = {}) => ({
    ...SAFETY_FLAGS,
    stage: violations.length ? "POST_SIM_VERIFY" : "VERIFIED",
    ok: violations.length === 0,
    reason: violations.length ? violations[0].code : "OK",
    detail: violations.length ? violations[0].detail : "",
    violations,
    ...extra,
  });

  const sim = simResponse?.value;
  if (!sim || typeof sim !== "object") {
    add("MALFORMED_SIMULATION_RESPONSE", "simulateTransaction returned no value object");
    return finish();
  }
  const logs = Array.isArray(sim.logs) ? sim.logs : [];
  const logDrift = logs.findIndex((l) => typeof l === "string" && isBlockedProtocol(l));
  if (logDrift >= 0) add("BLOCKED_PROTOCOL_DRIFT_IN_SIMULATION", `Drift program referenced in simulation log line #${logDrift}`);
  if (sim.err === undefined) {
    add("MALFORMED_SIMULATION_RESPONSE", "simulateTransaction value.err is missing");
  } else if (sim.err !== null) {
    add("SIMULATION_ERROR", `simulation failed: ${redactUrl(JSON.stringify(sim.err)).slice(0, 160)}`);
  }

  let unitsConsumed = null;
  try {
    unitsConsumed = toStrictBigInt(sim.unitsConsumed, "unitsConsumed", { min: 0n });
    if (unitsConsumed > SOL_MAX_TX_COMPUTE_UNITS) add("UNITS_CONSUMED_EXCEED_LIMIT", `unitsConsumed ${unitsConsumed} > ${SOL_MAX_TX_COMPUTE_UNITS}`);
    if (unitsConsumed > p.computeUnits) add("UNITS_CONSUMED_EXCEED_DECLARED", `unitsConsumed ${unitsConsumed} > declared ${p.computeUnits}`);
  } catch (err) {
    add("MISSING_UNITS_CONSUMED", errText(err, 160));
  }
  if (violations.length) return finish({ unitsConsumed });

  let preSlot;
  let simSlot;
  try {
    preSlot = toStrictBigInt(preState?.context?.slot, "preState.context.slot", { min: 1n });
    simSlot = toStrictBigInt(simResponse?.context?.slot, "simulation.context.slot", { min: 1n });
  } catch (err) {
    add("MISSING_CONTEXT_SLOT", errText(err, 160));
    return finish({ unitsConsumed });
  }
  const freshness = checkSlotFreshness({ dataSlot: preSlot, currentSlot: simSlot, maxSlotLag: p.maxSlotLag, label: "preStateSlot" });
  if (!freshness.ok) {
    add(`PRE_STATE_${freshness.reason}`, freshness.detail);
    return finish({ unitsConsumed });
  }

  let deltas;
  let meta;
  try {
    meta = buildBalanceMeta({
      accountKeys: preSim.simAddresses,
      preAccounts: preState?.value,
      postAccounts: sim.accounts,
    });
    deltas = computeNetBalanceDelta({
      ...meta,
      payer: p.payer,
      wsolAccounts: p.wsolAccounts,
    });
  } catch (err) {
    add(err.code || "BALANCE_SNAPSHOT_INVALID", errText(err, 200));
    return finish({ unitsConsumed });
  }

  const tipIdx = meta.accountKeys.indexOf(p.tipAccount);
  const tipDelta = meta.postBalances[tipIdx] - meta.preBalances[tipIdx];
  if (tipDelta !== p.tipLamports) {
    add("TIP_DELTA_MISMATCH", `tip account delta ${tipDelta} != declared tipLamports ${p.tipLamports}`);
  }
  for (const dec of deltas.decreasedTokens) {
    add("TOKEN_BALANCE_DECREASED", `payer token account ${dec.address} (${dec.mint}) decreased by ${-dec.delta}`);
  }
  const txFeeLamports = preSim.txFeeLamports;
  const netProfitLamports = p.postStateIncludesTxFee ? deltas.netDeltaLamports : deltas.netDeltaLamports - txFeeLamports;
  const grossProfitLamports = netProfitLamports + p.tipLamports + p.flashFeeLamports + txFeeLamports;
  // Atomic zero-loss gate first (mirror of EVM I1: profit >= minProfit, minProfit > 0), then tip share.
  if (netProfitLamports < p.minProfitLamports) {
    add("NET_PROFIT_BELOW_MINIMUM", `netProfitLamports ${netProfitLamports} < minProfitLamports ${p.minProfitLamports}`);
  }
  let effectiveTipShareBp = null;
  if (netProfitLamports + p.tipLamports > 0n) {
    effectiveTipShareBp = mulDivUp(p.tipLamports, BPS, netProfitLamports + p.tipLamports);
    if (effectiveTipShareBp > p.maxTipShareBp) {
      add("TIP_SHARE_EXCEEDS_CAP", `effective tip share ${effectiveTipShareBp} bp > cap ${p.maxTipShareBp} bp`);
    }
  }

  return finish({
    planId: p.planId,
    serializedBytes: preSim.serializedBytes,
    unitsConsumed,
    computeUnits: p.computeUnits,
    solDeltaLamports: deltas.solDeltaLamports,
    wsolDeltaRaw: deltas.wsolDeltaRaw,
    observedDeltaLamports: deltas.netDeltaLamports,
    txFeeLamports,
    tipLamports: p.tipLamports,
    flashFeeLamports: p.flashFeeLamports,
    grossProfitLamports,
    netProfitLamports,
    minProfitLamports: p.minProfitLamports,
    effectiveTipShareBp,
    preStateSlot: preSlot,
    simulationSlot: simSlot,
    tokenDeltas: deltas.tokenDeltas,
  });
}

// -----------------------------------------------------------------------------
// Orchestrator: pre-sim invariants -> read-only pre-state -> unsigned simulation -> verification
// -----------------------------------------------------------------------------

/**
 * Verifies an unsigned candidate atomic bundle end-to-end using ONLY read-only RPC.
 * Throws `LiveArmViolationError` (via `enforceDisarmedMode`) when `SOL_JITO_LIVE_ARMED` is not "0";
 * every other failure is returned as `{ ok: false, reason, violations }`.
 */
export async function verifyUnsignedAtomicBundle({
  plan,
  unsignedTx,
  lookupTables = [],
  rpcClient = null,
  rpcUrls = null,
  fetchImpl = globalThis.fetch,
  commitment = "confirmed",
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);

  const preSim = verifyPreSimInvariants({ plan, unsignedTx, lookupTables });
  if (!preSim.ok) return { ...preSim, rpcCalls: { getMultipleAccounts: 0, simulateTransaction: 0 } };

  const rpcCalls = { getMultipleAccounts: 0, simulateTransaction: 0 };
  const fail = (stage, reason, detail, extra = {}) => ({
    ...SAFETY_FLAGS,
    stage,
    ok: false,
    reason,
    detail: redactUrl(detail).slice(0, 240),
    violations: [{ code: reason, detail: redactUrl(detail).slice(0, 240) }],
    serializedBytes: preSim.serializedBytes,
    rpcCalls,
    ...extra,
  });

  let client = rpcClient;
  try {
    client = client ?? createSolanaReadOnlyRpcClient({ rpcUrls, fetchImpl, env });
  } catch (err) {
    return fail("RPC_CLIENT", "RPC_CLIENT_INVALID", errText(err, 200));
  }
  if (!client || typeof client.getMultipleAccounts !== "function" || typeof client.simulateTransaction !== "function") {
    return fail("RPC_CLIENT", "RPC_CLIENT_INVALID", "rpcClient must expose getMultipleAccounts and simulateTransaction");
  }

  let preState;
  try {
    rpcCalls.getMultipleAccounts += 1;
    preState = await client.getMultipleAccounts(preSim.simAddresses, { encoding: "base64", commitment });
  } catch (err) {
    return fail("RPC_PRE_STATE", "PRE_STATE_RPC_FAILED", errText(err, 200));
  }
  let preSlot;
  try {
    preSlot = toStrictBigInt(preState?.context?.slot, "preState.context.slot", { min: 1n });
  } catch (err) {
    return fail("RPC_PRE_STATE", "MISSING_CONTEXT_SLOT", errText(err, 200));
  }

  let simResponse;
  try {
    rpcCalls.simulateTransaction += 1;
    simResponse = await client.simulateTransaction(preSim.base64, {
      encoding: "base64",
      commitment,
      sigVerify: false,
      replaceRecentBlockhash: true,
      minContextSlot: Number(preSlot),
      accounts: { encoding: "base64", addresses: preSim.simAddresses },
    });
  } catch (err) {
    return fail("SIMULATION", "SIMULATION_RPC_FAILED", errText(err, 200));
  }

  const result = evaluateSimulationResult({ preSim, preState, simResponse });
  return { ...result, rpcCalls, analysis: preSim.analysis };
}
