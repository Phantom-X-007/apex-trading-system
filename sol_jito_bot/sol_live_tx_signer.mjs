/**
 * APEX Wave 58 PR-B9 (Lane B) — Zero-dependency Solana Ed25519 signer and v0 `VersionedTransaction` builder.
 *
 * Pure module: Node 22 built-ins only (`node:crypto`, plus `node:fs` to read a keypair file). No network I/O.
 *
 * What it does
 *   - Base58 (Bitcoin / Solana alphabet) and compact-u16 ("shortvec") codecs.
 *   - Ed25519 keypair loading from `APEX_SOL_PRIVATE_KEY` or `APEX_SOL_KEYPAIR_FILE`: a 64-byte Solana JSON array
 *     `[n0,...,n63]` (32-byte seed + 32-byte public key), a base58 64-byte secret key, or a 32-byte seed (JSON array or
 *     base58). The public key is derived through `node:crypto` (PKCS#8 -> SPKI) and must equal the embedded half of a
 *     64-byte key. Key material lives only inside the signer closure: it is never logged, thrown, serialized or
 *     returned, and every intermediate buffer is zero-filled.
 *   - Instruction builders: ComputeBudget `SetComputeUnitLimit` (0x02 + u32le) / `SetComputeUnitPrice` (0x03 + u64le),
 *     System `transfer` (u32le 2 + u64le lamports) to a verified Jito tip account, Kamino KLend
 *     `flash_borrow_reserve_liquidity` / `flash_repay_reserve_liquidity`, MarginFi `lending_account_start_flashloan` /
 *     `lending_account_end_flashloan` / `lending_account_borrow` / `lending_account_repay` (Anchor discriminators
 *     `sha256("global:<name>")[0..8]`), and generic swap instructions in the Jupiter v6 `/swap-instructions` JSON shape.
 *   - v0 message compilation (canonical key order: writable signers, readonly signers, writable non-signers, readonly
 *     non-signers; Address Lookup Table extraction for non-signer, non-program keys), serialization, Ed25519 signing with
 *     `crypto.sign(null, messageBytes, privateKey)`, self-verification, and the wire form
 *     `[compact_u16(1), signature(64), ...messageBytes]` with the deterministic pre-send id `txSignature = base58(sig)`.
 *
 * Hard lines enforced BEFORE anything is signed (each one throws, nothing is returned half-built)
 *   - Hard Line 5: Drift (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`, any "drift" label) is refused when it is a
 *     program id, any instruction account, a lookup-table key, ANY lookup-table entry (referenced or not), inside raw
 *     instruction data, or one of the caller's route / venue labels (`DriftBlockedError`).
 *   - Atomic envelope: one leading ComputeBudget limit + price, the Jito tip System transfer LAST (so a bundle that does
 *     not land burns 0 lamports), exactly one tip, only the payer signs, every program allow-listed per position, flash
 *     borrow / repay paired (KLend `borrow_instruction_index`, MarginFi `end_index`), helper instructions restricted to
 *     the payer's own accounts (ATA creation, WSOL sync / close back to the payer).
 *   - Size: the signed transaction must fit the 1,232-byte packet; compute units <= 1,400,000.
 *
 * Units: lamports (1 SOL = 1e9) and token base units are exact BigInt; compute-unit price is micro-lamports per CU.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { DRIFT_PROGRAM_ID, isBlockedProtocol } from "./sol_rpc_safety.mjs";
import { JITO_MAINNET_TIP_ACCOUNTS } from "./jito_tip_engine.mjs";
import { decodeJupiterRouteArgs } from "./quote_parity_and_canary.mjs";

export const SIGNER_SCHEMA = "apex.sol_jito.live_tx_signer.v1";
export const DRIFT_DSOL_MINT = "Dso1bDeDjCQxTrWHqUUi63oBvV7Mdm6WaobLbQ7gnPQ";
export { DRIFT_PROGRAM_ID };

// -----------------------------------------------------------------------------
// Program ids & limits
// -----------------------------------------------------------------------------

export const SYSTEM_PROGRAM_ID = "11111111111111111111111111111111";
export const COMPUTE_BUDGET_PROGRAM_ID = "ComputeBudget111111111111111111111111111111";
export const SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";
export const ASSOCIATED_TOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL";
export const SYSVAR_INSTRUCTIONS_ID = "Sysvar1nstructions1111111111111111111111111";
export const WSOL_MINT = "So11111111111111111111111111111111111111112";

export const KLEND_PROGRAM_ID = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD";
export const MARGINFI_PROGRAM_ID = "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA";
export const SAVE_PROGRAM_ID = "So1endDq2YkqhipRh3WViPa8hdiSpxWy6z3Z6tMCpAo";

export const JUPITER_V6_PROGRAM_ID = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4";
export const ORCA_WHIRLPOOL_PROGRAM_ID = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
export const RAYDIUM_CLMM_PROGRAM_ID = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK";
export const RAYDIUM_AMM_V4_PROGRAM_ID = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8";
export const RAYDIUM_CPMM_PROGRAM_ID = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C";
export const RAYDIUM_LAUNCHLAB_PROGRAM_ID = "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj";
export const METEORA_DLMM_PROGRAM_ID = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo";
export const PHOENIX_PROGRAM_ID = "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY";
export const SANCTUM_INFINITY_PROGRAM_ID = "5ocnV1qiCgaQR8Jb8xWnVbApfaygJ8tNoZfgPwsgx9kx";
export const PUMP_FUN_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P";
export const PUMPSWAP_PROGRAM_ID = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA";

/** Public mainnet Jito tip accounts (the only accounts a tip transfer may pay). */
export const JITO_TIP_ACCOUNTS = JITO_MAINNET_TIP_ACCOUNTS;
const JITO_TIP_SET = new Set(JITO_TIP_ACCOUNTS);

/** Swap / route programs a live transaction may invoke at top level (Drift is never on any list). */
export const SWAP_PROGRAM_IDS = Object.freeze(
  new Set([
    JUPITER_V6_PROGRAM_ID,
    ORCA_WHIRLPOOL_PROGRAM_ID,
    RAYDIUM_CLMM_PROGRAM_ID,
    RAYDIUM_AMM_V4_PROGRAM_ID,
    RAYDIUM_CPMM_PROGRAM_ID,
    RAYDIUM_LAUNCHLAB_PROGRAM_ID,
    METEORA_DLMM_PROGRAM_ID,
    PHOENIX_PROGRAM_ID,
    SANCTUM_INFINITY_PROGRAM_ID,
    PUMP_FUN_PROGRAM_ID,
    PUMPSWAP_PROGRAM_ID,
  ]),
);
/** Lending programs allowed BETWEEN a flash borrow and its repay (liquidations from verified upstream encoders). */
export const LENDING_PROGRAM_IDS = Object.freeze(new Set([KLEND_PROGRAM_ID, MARGINFI_PROGRAM_ID, SAVE_PROGRAM_ID]));
export const TOKEN_PROGRAM_IDS = Object.freeze(new Set([SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID]));

export const SOLANA_MAX_TX_BYTES = 1232;
export const SOLANA_MAX_COMPUTE_UNITS = 1_400_000n;
export const MIN_JITO_TIP_LAMPORTS = 1_000n;
export const SIGNATURE_BYTES = 64;
export const PUBKEY_BYTES = 32;
export const MAX_TX_ACCOUNT_KEYS = 256;
export const MAX_INSTRUCTIONS = 64;
export const DEFAULT_MAX_PRIORITY_FEE_LAMPORTS = 50_000_000n; // 0.05 SOL ceiling on ceil(cu * price / 1e6)

const U64_MAX = (1n << 64n) - 1n;
const U32_MAX = 0xffff_ffff;
const MICRO_LAMPORTS_PER_LAMPORT = 1_000_000n;
export const KLEND_FRACTION_ONE = 1n << 60n;

// -----------------------------------------------------------------------------
// Errors (messages never carry key material, URLs or raw instruction bytes)
// -----------------------------------------------------------------------------

export class SolanaSignerError extends Error {
  constructor(code, message) {
    super(`${code}: ${String(message).slice(0, 240)}`);
    this.name = "SolanaSignerError";
    this.code = code;
  }
}

export class DriftBlockedError extends SolanaSignerError {
  constructor(where) {
    super("BLOCKED_PROTOCOL_DRIFT", `Drift is permanently blocked (Hard Line 5): found in ${String(where).slice(0, 120)}`);
    this.name = "DriftBlockedError";
  }
}

export class SolanaKeypairError extends SolanaSignerError {
  constructor(code, message) {
    super(code, message);
    this.name = "SolanaKeypairError";
  }
}

// -----------------------------------------------------------------------------
// Base58 (Bitcoin alphabet) — byte-array algorithm, no BigInt, bounded input
// -----------------------------------------------------------------------------

const B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_MAP = new Int16Array(128).fill(-1);
for (let i = 0; i < B58_ALPHABET.length; i++) B58_MAP[B58_ALPHABET.charCodeAt(i)] = i;

function toBuffer(input, label = "bytes") {
  if (Buffer.isBuffer(input)) return input;
  if (input instanceof Uint8Array) return Buffer.from(input.buffer, input.byteOffset, input.byteLength);
  if (Array.isArray(input) && input.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) return Buffer.from(input);
  throw new SolanaSignerError("INVALID_BYTES", `${label} must be a Buffer, Uint8Array or byte array`);
}

export function base58Encode(input) {
  const bytes = toBuffer(input);
  if (bytes.length === 0) return "";
  let zeros = 0;
  while (zeros < bytes.length && bytes[zeros] === 0) zeros += 1;
  const size = Math.floor(((bytes.length - zeros) * 138) / 100) + 1;
  const digits = new Uint8Array(size);
  let length = 0;
  for (let i = zeros; i < bytes.length; i++) {
    let carry = bytes[i];
    let j = 0;
    for (let k = size - 1; (carry !== 0 || j < length) && k >= 0; k--, j++) {
      carry += 256 * digits[k];
      digits[k] = carry % 58;
      carry = Math.floor(carry / 58);
    }
    length = j;
  }
  let it = size - length;
  while (it < size && digits[it] === 0) it += 1;
  let out = "1".repeat(zeros);
  for (; it < size; it++) out += B58_ALPHABET[digits[it]];
  return out;
}

export function base58Decode(text, { maxChars = 2048 } = {}) {
  if (typeof text !== "string" || text.length === 0 || text.length > maxChars) {
    throw new SolanaSignerError("INVALID_BASE58", `base58 input must be a non-empty string of <= ${maxChars} chars`);
  }
  let zeros = 0;
  while (zeros < text.length && text[zeros] === "1") zeros += 1;
  const size = Math.floor(((text.length - zeros) * 733) / 1000) + 1;
  const bytes = new Uint8Array(size);
  let length = 0;
  for (let i = zeros; i < text.length; i++) {
    const code = text.charCodeAt(i);
    const value = code < 128 ? B58_MAP[code] : -1;
    if (value < 0) throw new SolanaSignerError("INVALID_BASE58", "base58 input has a character outside the alphabet");
    let carry = value;
    let j = 0;
    for (let k = size - 1; (carry !== 0 || j < length) && k >= 0; k--, j++) {
      carry += 58 * bytes[k];
      bytes[k] = carry & 0xff;
      carry >>= 8;
    }
    length = j;
  }
  let it = size - length;
  while (it < size && bytes[it] === 0) it += 1;
  const out = Buffer.alloc(zeros + (size - it));
  out.set(bytes.subarray(it), zeros);
  return out;
}

/** Strict 32-byte public key decode (32-44 base58 chars, exactly 32 bytes). */
export function decodePubkey(value, label = "pubkey") {
  if (typeof value !== "string" || value.length < 32 || value.length > 44) {
    throw new SolanaSignerError("INVALID_PUBKEY", `${label} must be a 32-44 char base58 public key`);
  }
  const bytes = base58Decode(value, { maxChars: 44 });
  if (bytes.length !== PUBKEY_BYTES) throw new SolanaSignerError("INVALID_PUBKEY", `${label} must decode to exactly 32 bytes`);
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

// -----------------------------------------------------------------------------
// compact-u16 ("shortvec")
// -----------------------------------------------------------------------------

export function encodeShortVec(n) {
  if (!Number.isInteger(n) || n < 0 || n > 0xffff) {
    throw new SolanaSignerError("INVALID_SHORTVEC", `compact-u16 out of range: ${String(n).slice(0, 16)}`);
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

/** Canonical compact-u16 decode: at most 3 bytes, value <= 0xffff, no zero-padded aliases. */
export function decodeShortVec(buf, offset = 0) {
  const bytes = toBuffer(buf);
  let value = 0;
  for (let i = 0; i < 3; i++) {
    if (offset + i >= bytes.length) throw new SolanaSignerError("TRUNCATED", "compact-u16 runs past end of buffer");
    const b = bytes[offset + i];
    value |= (b & 0x7f) << (7 * i);
    if ((b & 0x80) === 0) {
      if (i > 0 && b === 0) throw new SolanaSignerError("INVALID_SHORTVEC", "non-canonical compact-u16");
      if (value > 0xffff) throw new SolanaSignerError("INVALID_SHORTVEC", "compact-u16 exceeds u16");
      return { value, next: offset + i + 1 };
    }
  }
  throw new SolanaSignerError("INVALID_SHORTVEC", "compact-u16 longer than 3 bytes");
}

// -----------------------------------------------------------------------------
// Little-endian integer encoders (exact BigInt)
// -----------------------------------------------------------------------------

function exactBigInt(value, label, { min = 0n, max = U64_MAX } = {}) {
  let out;
  if (typeof value === "bigint") out = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) out = BigInt(value);
  else if (typeof value === "string" && /^(?:0|[1-9]\d{0,19})$/.test(value.trim())) out = BigInt(value.trim());
  else throw new SolanaSignerError("INVALID_AMOUNT", `${label} must be an exact non-negative integer`);
  if (out < min || out > max) throw new SolanaSignerError("INVALID_AMOUNT", `${label} out of range [${min}, ${max}]`);
  return out;
}

function u64le(value, label) {
  const buf = Buffer.alloc(8);
  buf.writeBigUInt64LE(exactBigInt(value, label));
  return buf;
}

function u32le(value, label) {
  const n = Number(exactBigInt(value, label, { max: BigInt(U32_MAX) }));
  const buf = Buffer.alloc(4);
  buf.writeUInt32LE(n);
  return buf;
}

// -----------------------------------------------------------------------------
// Ed25519 curve membership, PDAs and associated token accounts
// -----------------------------------------------------------------------------

const ED_P = 2n ** 255n - 19n;
function fmod(a) {
  const r = a % ED_P;
  return r >= 0n ? r : r + ED_P;
}
function fpow(base, exp) {
  let r = 1n;
  let b = fmod(base);
  let e = exp;
  while (e > 0n) {
    if (e & 1n) r = (r * b) % ED_P;
    b = (b * b) % ED_P;
    e >>= 1n;
  }
  return r;
}
const ED_D = fmod(-121665n * fpow(121666n, ED_P - 2n));

/**
 * True when the 32 bytes decompress to an Edwards25519 point (curve25519-dalek `CompressedEdwardsY::decompress`
 * semantics: the y coordinate is the low 255 bits reduced mod p; on the curve iff (y^2 - 1) / (d y^2 + 1) is a square).
 */
export function isOnEd25519Curve(bytes) {
  const b = toBuffer(bytes, "point");
  if (b.length !== 32) throw new SolanaSignerError("INVALID_POINT", "point must be 32 bytes");
  let y = 0n;
  for (let i = 31; i >= 0; i--) y = (y << 8n) | BigInt(i === 31 ? b[i] & 0x7f : b[i]);
  y = fmod(y);
  const y2 = (y * y) % ED_P;
  const u = fmod(y2 - 1n);
  const v = fmod(ED_D * y2 + 1n);
  if (u === 0n) return true;
  const w = (u * fpow(v, ED_P - 2n)) % ED_P;
  return fpow(w, (ED_P - 1n) / 2n) === 1n;
}

const PDA_MARKER = Buffer.from("ProgramDerivedAddress", "utf8");
const ADDRESS_CACHE_LIMIT = 2_048;
const pdaAddresses = new Map();
const ataAddresses = new Map();

function readAddressCache(cache, key) {
  const value = cache.get(key);
  if (value !== undefined) {
    cache.delete(key);
    cache.set(key, value);
  }
  return value;
}

function rememberAddress(cache, key, value) {
  cache.set(key, value);
  if (cache.size > ADDRESS_CACHE_LIMIT) cache.delete(cache.keys().next().value);
  return value;
}

function seedBuffer(seed, i) {
  const buf = typeof seed === "string" ? Buffer.from(seed, "utf8") : toBuffer(seed, `seed[${i}]`);
  if (buf.length > 32) throw new SolanaSignerError("INVALID_SEEDS", `seed[${i}] exceeds 32 bytes`);
  return buf;
}

function deriveAddress(seedBytes, programBytes) {
  const hash = crypto
    .createHash("sha256")
    .update(Buffer.concat([...seedBytes, programBytes, PDA_MARKER]))
    .digest();
  return isOnEd25519Curve(hash) ? null : base58Encode(hash);
}

/** Solana `create_program_address`: sha256(seeds || program_id || "ProgramDerivedAddress"), refused when on the curve. */
export function createProgramAddress(seeds, programId) {
  if (!Array.isArray(seeds) || seeds.length > 16) throw new SolanaSignerError("INVALID_SEEDS", "at most 16 seeds");
  const address = deriveAddress(seeds.map(seedBuffer), decodePubkey(programId, "programId"));
  if (address === null) throw new SolanaSignerError("PDA_ON_CURVE", "derived address is on the ed25519 curve");
  return address;
}

function findDerivedAddress(seedBytes, programBytes) {
  for (let bump = 255; bump >= 0; bump--) {
    const address = deriveAddress([...seedBytes, Buffer.of(bump)], programBytes);
    if (address !== null) return { address, bump };
  }
  throw new SolanaSignerError("PDA_NOT_FOUND", "no viable bump seed");
}

/** Solana `find_program_address`: the first off-curve address for bump 255 down to 0. */
export function findProgramAddress(seeds, programId) {
  if (!Array.isArray(seeds) || seeds.length > 15) throw new SolanaSignerError("INVALID_SEEDS", "at most 15 seeds before the bump");
  const inputs = [...seeds];
  if (inputs.length > 15) throw new SolanaSignerError("INVALID_SEEDS", "at most 15 seeds before the bump");
  // Snapshot bytes so the cache key and hash see the same seeds, even for shared buffers.
  const seedBytes = inputs.map((seed, i) => Buffer.copyBytesFrom(seedBuffer(seed, i)));
  const programBytes = decodePubkey(programId, "programId");
  const key = JSON.stringify([programId, ...seedBytes.map((seed) => seed.toString("hex"))]);
  const result = readAddressCache(pdaAddresses, key)
    ?? rememberAddress(pdaAddresses, key, findDerivedAddress(seedBytes, programBytes));
  return { ...result };
}

/** Associated token account of `owner` for `mint` under `tokenProgram` (classic SPL Token by default). */
export function getAssociatedTokenAddress({ owner, mint, tokenProgram = SPL_TOKEN_PROGRAM_ID }) {
  if (!TOKEN_PROGRAM_IDS.has(tokenProgram)) throw new SolanaSignerError("INVALID_TOKEN_PROGRAM", "token program must be SPL Token or Token-2022");
  // The ATA program is fixed. Only exact, previously validated public key strings can hit this cache.
  const key = typeof owner === "string" && owner.length <= 44 && typeof mint === "string" && mint.length <= 44
    ? `${owner}:${mint}:${tokenProgram}`
    : null;
  const cached = readAddressCache(ataAddresses, key);
  if (cached !== undefined) return cached;
  const { address } = findDerivedAddress(
    [decodePubkey(owner, "owner"), decodePubkey(tokenProgram, "tokenProgram"), decodePubkey(mint, "mint")],
    decodePubkey(ASSOCIATED_TOKEN_PROGRAM_ID, "programId"),
  );
  return rememberAddress(ataAddresses, key, address);
}

// -----------------------------------------------------------------------------
// Ed25519 keypair loading (APEX_SOL_PRIVATE_KEY / APEX_SOL_KEYPAIR_FILE)
// -----------------------------------------------------------------------------

const PKCS8_ED25519_PREFIX = Buffer.from("302e020100300506032b657004220420", "hex");
const SPKI_ED25519_PREFIX = Buffer.from("302a300506032b6570032100", "hex");
const INSPECT = Symbol.for("nodejs.util.inspect.custom");
export const KEY_ENV = "APEX_SOL_PRIVATE_KEY";
export const KEY_FILE_ENV = "APEX_SOL_KEYPAIR_FILE";
const MAX_KEY_TEXT_CHARS = 4096;

function spkiToPublicKeyObject(pubBytes) {
  return crypto.createPublicKey({ key: Buffer.concat([SPKI_ED25519_PREFIX, pubBytes]), format: "der", type: "spki" });
}

/**
 * Builds a signer from a 32-byte Ed25519 seed. The private KeyObject stays in this closure; the returned object exposes
 * only the public key, `sign(message)` and `verify(message, signature)`, and prints / serializes as its public key.
 */
export function solanaSignerFromSeed(seed) {
  const s = toBuffer(seed, "seed");
  if (s.length !== 32) throw new SolanaKeypairError("KEYPAIR_INVALID", "Ed25519 seed must be exactly 32 bytes");
  const der = Buffer.concat([PKCS8_ED25519_PREFIX, s]);
  let privateKey;
  try {
    privateKey = crypto.createPrivateKey({ key: der, format: "der", type: "pkcs8" });
  } catch {
    throw new SolanaKeypairError("KEYPAIR_INVALID", "Ed25519 seed was rejected by node:crypto");
  } finally {
    der.fill(0);
  }
  const spki = crypto.createPublicKey(privateKey).export({ format: "der", type: "spki" });
  if (spki.length !== SPKI_ED25519_PREFIX.length + 32 || !spki.subarray(0, SPKI_ED25519_PREFIX.length).equals(SPKI_ED25519_PREFIX)) {
    throw new SolanaKeypairError("KEYPAIR_INVALID", "derived public key has an unexpected SPKI layout");
  }
  const publicKeyBytes = Buffer.from(spki.subarray(SPKI_ED25519_PREFIX.length));
  const publicKeyObject = spkiToPublicKeyObject(publicKeyBytes);
  const publicKey = base58Encode(publicKeyBytes);
  const signer = {
    publicKey,
    get publicKeyBytes() {
      return Buffer.from(publicKeyBytes);
    },
    sign(message) {
      const sig = crypto.sign(null, toBuffer(message, "message"), privateKey);
      if (sig.length !== SIGNATURE_BYTES) throw new SolanaSignerError("SIGNATURE_INVALID", "Ed25519 signature must be 64 bytes");
      return sig;
    },
    verify(message, signature) {
      try {
        return crypto.verify(null, toBuffer(message, "message"), publicKeyObject, toBuffer(signature, "signature"));
      } catch {
        return false;
      }
    },
    toJSON() {
      return { publicKey };
    },
    toString() {
      return `SolanaSigner(${publicKey})`;
    },
    [INSPECT]() {
      return `SolanaSigner(${publicKey})`;
    },
  };
  return Object.freeze(signer);
}

function parseKeyText(text) {
  const t = String(text).trim();
  if (!t || t.length > MAX_KEY_TEXT_CHARS) return null;
  if (t.startsWith("[")) {
    let arr;
    try {
      arr = JSON.parse(t);
    } catch {
      return null;
    }
    if (!Array.isArray(arr) || !arr.every((n) => Number.isInteger(n) && n >= 0 && n <= 255)) return null;
    return Buffer.from(arr);
  }
  if (!/^[1-9A-HJ-NP-Za-km-z]+$/.test(t)) return null;
  try {
    return base58Decode(t, { maxChars: 128 });
  } catch {
    return null;
  }
}

/** Signer from raw key bytes: 64 bytes (seed || public key, checked) or a 32-byte seed. Zero-fills its copies. */
export function solanaSignerFromSecretBytes(bytes) {
  const raw = toBuffer(bytes, "secret");
  if (raw.length !== 64 && raw.length !== 32) {
    throw new SolanaKeypairError("KEYPAIR_INVALID", "expected a 64-byte Solana secret key or a 32-byte Ed25519 seed");
  }
  const seed = Buffer.from(raw.subarray(0, 32));
  try {
    const signer = solanaSignerFromSeed(seed);
    if (raw.length === 64) {
      const embedded = raw.subarray(32, 64);
      if (!crypto.timingSafeEqual(signer.publicKeyBytes, Buffer.from(embedded))) {
        throw new SolanaKeypairError("KEYPAIR_PUBKEY_MISMATCH", "the 64-byte key's public half does not match its seed");
      }
    }
    return signer;
  } finally {
    seed.fill(0);
  }
}

/** Key-file rule text shared by errors and help: POSIX owner + mode, and the Windows exception said out loud. */
export const KEY_FILE_RULE =
  "a non-symlink regular file <= 4096 bytes; POSIX: owned by this user, mode 0600 (mode & 0o077 == 0); " +
  "on Windows the owner/mode rule is skipped (restrict the file's ACL instead)";

/**
 * W62 B5: reads a small key file without following a symlink: lstat (a symlink is refused), regular file <= 4 KiB, POSIX
 * owner == this process and mode & 0o077 == 0, then open with O_NOFOLLOW and fstat the descriptor (same file index, so a
 * swap between the checks is refused). `name` is the variable named in errors; the contents are never echoed.
 */
export function readKeyFileText(file, name, { fsImpl = fs, platform = process.platform, uid = typeof process.getuid === "function" ? process.getuid() : null } = {}) {
  const resolved = path.resolve(file);
  let st;
  try {
    st = fsImpl.lstatSync(resolved);
  } catch {
    throw new SolanaKeypairError("KEY_FILE_UNREADABLE", `${name} does not point to a readable file`);
  }
  if (st.isSymbolicLink()) throw new SolanaKeypairError("KEY_FILE_SYMLINK", `${name} must not be a symlink: it must be ${KEY_FILE_RULE}`);
  if (!st.isFile() || st.size > MAX_KEY_TEXT_CHARS) {
    throw new SolanaKeypairError("KEY_FILE_INVALID", `${name} must be ${KEY_FILE_RULE}`);
  }
  if (platform !== "win32") {
    if (uid === null || st.uid !== uid) throw new SolanaKeypairError("KEY_FILE_OWNER_MISMATCH", `${name} must be ${KEY_FILE_RULE}`);
    if ((st.mode & 0o077) !== 0) {
      throw new SolanaKeypairError("KEY_FILE_PERMISSIONS_TOO_OPEN", `${name} is too open: it must be ${KEY_FILE_RULE}`);
    }
  }
  let fd;
  try {
    fd = fsImpl.openSync(resolved, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
  } catch {
    throw new SolanaKeypairError("KEY_FILE_UNREADABLE", `${name} could not be read`);
  }
  try {
    let ft;
    try {
      ft = fsImpl.fstatSync(fd);
    } catch {
      throw new SolanaKeypairError("KEY_FILE_UNREADABLE", `${name} could not be read`);
    }
    // Windows lstat reports dev 0 while fstat reports the volume serial: compare the file index there, dev + ino on POSIX
    if (!ft.isFile() || ft.ino !== st.ino || (platform !== "win32" && ft.dev !== st.dev) || ft.size > MAX_KEY_TEXT_CHARS) {
      throw new SolanaKeypairError("KEY_FILE_CHANGED", `${name} changed while it was being read`);
    }
    try {
      return fsImpl.readFileSync(fd, "utf8");
    } catch {
      throw new SolanaKeypairError("KEY_FILE_UNREADABLE", `${name} could not be read`);
    }
  } finally {
    try {
      fsImpl.closeSync(fd);
    } catch {
      // best effort
    }
  }
}

/**
 * Loads the operator signer. Exactly one of `keyEnv` / `keyFileEnv` (default `APEX_SOL_PRIVATE_KEY` /
 * `APEX_SOL_KEYPAIR_FILE`, sol_jito_bot's own key; meme_jito_bot passes its own MEME_JITO_* names) must be set. A key
 * file must satisfy KEY_FILE_RULE (readKeyFileText). Errors are fixed strings: the key, its length class and the file
 * contents are never echoed.
 */
export function loadSolanaKeypair({ env = process.env, fsImpl = fs, platform = process.platform, uid, keyEnv = KEY_ENV, keyFileEnv = KEY_FILE_ENV } = {}) {
  const inline = typeof env?.[keyEnv] === "string" && env[keyEnv].trim() !== "" ? env[keyEnv] : null;
  const filePath = typeof env?.[keyFileEnv] === "string" && env[keyFileEnv].trim() !== "" ? env[keyFileEnv].trim() : null;
  if (inline && filePath) throw new SolanaKeypairError("KEY_SOURCE_AMBIGUOUS", `set only one of ${keyEnv} or ${keyFileEnv}`);
  if (!inline && !filePath) throw new SolanaKeypairError("KEY_MISSING", `${keyEnv} or ${keyFileEnv} is required when armed`);
  let text = inline;
  if (filePath) text = readKeyFileText(filePath, keyFileEnv, { fsImpl, platform, ...(uid !== undefined ? { uid } : {}) });
  const raw = parseKeyText(text);
  if (!raw) {
    throw new SolanaKeypairError(
      "KEYPAIR_INVALID",
      "key must be a 64-byte JSON array, a base58 64-byte secret key, or a 32-byte seed (JSON array or base58)",
    );
  }
  try {
    return solanaSignerFromSecretBytes(raw);
  } finally {
    raw.fill(0);
  }
}

// -----------------------------------------------------------------------------
// Instructions: internal shape { programId, keys: [{ pubkey, isSigner, isWritable }], data: Buffer }
// -----------------------------------------------------------------------------

function meta(pubkey, isSigner, isWritable, label = "account") {
  decodePubkey(pubkey, label);
  return Object.freeze({ pubkey, isSigner: Boolean(isSigner), isWritable: Boolean(isWritable) });
}

function instruction(programId, keys, data) {
  decodePubkey(programId, "programId");
  return Object.freeze({ programId, keys: Object.freeze([...keys]), data: Buffer.from(data) });
}

const BASE64_RE = /^[A-Za-z0-9+/]*={0,2}$/;

/**
 * Normalizes one instruction: the internal shape, or the Jupiter v6 `/swap-instructions` JSON shape
 * `{ programId, accounts: [{ pubkey, isSigner, isWritable }], data: "<base64>" }`. Strict types, canonical base64,
 * every key a valid 32-byte public key, data <= 1232 bytes. Drift is refused here too.
 */
export function normalizeInstruction(ix, label = "instruction") {
  if (!ix || typeof ix !== "object") throw new SolanaSignerError("INVALID_INSTRUCTION", `${label} must be an object`);
  const programId = ix.programId;
  if (typeof programId !== "string") throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.programId must be a base58 string`);
  if (isDriftKey(programId)) throw new DriftBlockedError(`${label}.programId`);
  const rawKeys = Array.isArray(ix.keys) ? ix.keys : Array.isArray(ix.accounts) ? ix.accounts : null;
  if (!rawKeys || rawKeys.length > MAX_TX_ACCOUNT_KEYS) {
    throw new SolanaSignerError("INVALID_INSTRUCTION", `${label} needs a keys/accounts array of <= ${MAX_TX_ACCOUNT_KEYS}`);
  }
  const keys = rawKeys.map((k, i) => {
    if (!k || typeof k.pubkey !== "string" || typeof k.isSigner !== "boolean" || typeof k.isWritable !== "boolean") {
      throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.keys[${i}] needs pubkey + boolean isSigner/isWritable`);
    }
    if (isDriftKey(k.pubkey)) throw new DriftBlockedError(`${label}.keys[${i}]`);
    return meta(k.pubkey, k.isSigner, k.isWritable, `${label}.keys[${i}]`);
  });
  let data;
  if (Buffer.isBuffer(ix.data) || ix.data instanceof Uint8Array) data = Buffer.from(ix.data);
  else if (typeof ix.data === "string") {
    if (!BASE64_RE.test(ix.data) || ix.data.length % 4 !== 0) throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.data is not canonical base64`);
    data = Buffer.from(ix.data, "base64");
    if (data.toString("base64") !== ix.data) throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.data is not canonical base64`);
  } else if (ix.data === undefined || ix.data === null) data = Buffer.alloc(0);
  else throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.data must be bytes or base64`);
  if (data.length > SOLANA_MAX_TX_BYTES) throw new SolanaSignerError("INVALID_INSTRUCTION", `${label}.data exceeds ${SOLANA_MAX_TX_BYTES} bytes`);
  return instruction(programId, keys, data);
}

/** JSON-safe view of an instruction (Jupiter shape, data as base64). */
export function instructionToJson(ix) {
  return {
    programId: ix.programId,
    accounts: ix.keys.map((k) => ({ pubkey: k.pubkey, isSigner: k.isSigner, isWritable: k.isWritable })),
    data: Buffer.from(ix.data).toString("base64"),
  };
}

export function anchorDiscriminator(name) {
  return crypto.createHash("sha256").update(`global:${name}`).digest().subarray(0, 8);
}

export const ANCHOR_DISCRIMINATORS = Object.freeze({
  klendFlashBorrowReserveLiquidity: anchorDiscriminator("flash_borrow_reserve_liquidity"),
  klendFlashRepayReserveLiquidity: anchorDiscriminator("flash_repay_reserve_liquidity"),
  // W69: the verified Kamino liquidation encoder's instructions (klend_liquidation_encoder.mjs)
  klendRefreshReserve: anchorDiscriminator("refresh_reserve"),
  klendRefreshObligation: anchorDiscriminator("refresh_obligation"),
  klendLiquidateV2: anchorDiscriminator("liquidate_obligation_and_redeem_reserve_collateral_v2"),
  marginfiLendingAccountStartFlashloan: anchorDiscriminator("lending_account_start_flashloan"),
  marginfiLendingAccountEndFlashloan: anchorDiscriminator("lending_account_end_flashloan"),
  marginfiLendingAccountBorrow: anchorDiscriminator("lending_account_borrow"),
  marginfiLendingAccountRepay: anchorDiscriminator("lending_account_repay"),
});

export function setComputeUnitLimitIx(units) {
  const cu = exactBigInt(units, "computeUnitLimit", { min: 1n, max: SOLANA_MAX_COMPUTE_UNITS });
  return instruction(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([2]), u32le(cu, "computeUnitLimit")]));
}

export function setComputeUnitPriceIx(microLamports) {
  return instruction(COMPUTE_BUDGET_PROGRAM_ID, [], Buffer.concat([Buffer.from([3]), u64le(microLamports, "computeUnitPrice")]));
}

export function systemTransferIx({ from, to, lamports }) {
  const amount = exactBigInt(lamports, "lamports", { min: 1n });
  return instruction(
    SYSTEM_PROGRAM_ID,
    [meta(from, true, true, "from"), meta(to, false, true, "to")],
    Buffer.concat([u32le(2, "systemInstruction"), u64le(amount, "lamports")]),
  );
}

/** The in-transaction Jito tip: a System transfer from the payer to a public mainnet tip account (>= 1,000 lamports). */
export function jitoTipIx({ payer, tipAccount, lamports }) {
  if (!JITO_TIP_SET.has(tipAccount)) throw new SolanaSignerError("TIP_ACCOUNT_NOT_VERIFIED", "tip account is not a public Jito tip account");
  const amount = exactBigInt(lamports, "tipLamports", { min: MIN_JITO_TIP_LAMPORTS });
  return systemTransferIx({ from: payer, to: tipAccount, lamports: amount });
}

function klendFlashKeys(a, liquidityRole) {
  // FlashBorrowReserveLiquidity / FlashRepayReserveLiquidity (12 accounts, no referrer: both optional slots carry the
  // program id, so the protocol fee is exact and nothing is shared).
  return [
    meta(a.userTransferAuthority, true, false, "userTransferAuthority"),
    meta(a.lendingMarketAuthority, false, false, "lendingMarketAuthority"),
    meta(a.lendingMarket, false, false, "lendingMarket"),
    meta(a.reserve, false, true, "reserve"),
    meta(a.reserveLiquidityMint, false, false, "reserveLiquidityMint"),
    meta(a.reserveLiquiditySupply, false, true, "reserveLiquiditySupply"),
    meta(a.userLiquidity, false, true, liquidityRole),
    meta(a.reserveLiquidityFeeReceiver, false, true, "reserveLiquidityFeeReceiver"),
    meta(KLEND_PROGRAM_ID, false, false, "referrerTokenState"),
    meta(KLEND_PROGRAM_ID, false, false, "referrerAccount"),
    meta(SYSVAR_INSTRUCTIONS_ID, false, false, "sysvarInstructions"),
    meta(a.tokenProgram ?? SPL_TOKEN_PROGRAM_ID, false, false, "tokenProgram"),
  ];
}

/** Kamino KLend `flash_borrow_reserve_liquidity(liquidity_amount: u64)`. */
export function kaminoFlashBorrowIx(accounts) {
  const amount = exactBigInt(accounts?.liquidityAmount, "liquidityAmount", { min: 1n });
  return instruction(
    KLEND_PROGRAM_ID,
    klendFlashKeys(accounts, "userDestinationLiquidity"),
    Buffer.concat([ANCHOR_DISCRIMINATORS.klendFlashBorrowReserveLiquidity, u64le(amount, "liquidityAmount")]),
  );
}

/** Kamino KLend `flash_repay_reserve_liquidity(liquidity_amount: u64, borrow_instruction_index: u8)`. */
export function kaminoFlashRepayIx(accounts) {
  const amount = exactBigInt(accounts?.liquidityAmount, "liquidityAmount", { min: 1n });
  const index = exactBigInt(accounts?.borrowInstructionIndex, "borrowInstructionIndex", { max: 255n });
  return instruction(
    KLEND_PROGRAM_ID,
    klendFlashKeys(accounts, "userSourceLiquidity"),
    Buffer.concat([ANCHOR_DISCRIMINATORS.klendFlashRepayReserveLiquidity, u64le(amount, "liquidityAmount"), Buffer.from([Number(index)])]),
  );
}

/** MarginFi `lending_account_start_flashloan(end_index: u64)`: [marginfi_account (w), authority (s), ixs_sysvar]. */
export function marginfiStartFlashloanIx({ marginfiAccount, authority, endIndex }) {
  return instruction(
    MARGINFI_PROGRAM_ID,
    [meta(marginfiAccount, false, true, "marginfiAccount"), meta(authority, true, false, "authority"), meta(SYSVAR_INSTRUCTIONS_ID, false, false, "ixsSysvar")],
    Buffer.concat([ANCHOR_DISCRIMINATORS.marginfiLendingAccountStartFlashloan, u64le(exactBigInt(endIndex, "endIndex", { max: 255n }), "endIndex")]),
  );
}

/** MarginFi `lending_account_end_flashloan()`: [marginfi_account (w), authority (s), ...health-check remaining accounts]. */
export function marginfiEndFlashloanIx({ marginfiAccount, authority, remainingAccounts = [] }) {
  const rest = remainingAccounts.map((k, i) => meta(k.pubkey, false, Boolean(k.isWritable), `remainingAccounts[${i}]`));
  return instruction(
    MARGINFI_PROGRAM_ID,
    [meta(marginfiAccount, false, true, "marginfiAccount"), meta(authority, true, false, "authority"), ...rest],
    ANCHOR_DISCRIMINATORS.marginfiLendingAccountEndFlashloan,
  );
}

function orderedAccounts(accounts, label) {
  if (!Array.isArray(accounts) || accounts.length === 0 || accounts.length > 32) {
    throw new SolanaSignerError("INVALID_INSTRUCTION", `${label} needs 1-32 IDL-ordered account metas`);
  }
  return accounts.map((k, i) => meta(k.pubkey, k.isSigner === true, k.isWritable === true, `${label}[${i}]`));
}

/** MarginFi `lending_account_borrow(amount: u64)` with IDL-ordered accounts from a verified resolver. */
export function marginfiBorrowIx({ accounts, amount }) {
  return instruction(
    MARGINFI_PROGRAM_ID,
    orderedAccounts(accounts, "marginfiBorrow.accounts"),
    Buffer.concat([ANCHOR_DISCRIMINATORS.marginfiLendingAccountBorrow, u64le(exactBigInt(amount, "amount", { min: 1n }), "amount")]),
  );
}

/** MarginFi `lending_account_repay(amount: u64, repay_all: Option<bool>)` with IDL-ordered accounts. */
export function marginfiRepayIx({ accounts, amount, repayAll = null }) {
  const option = repayAll === null || repayAll === undefined ? Buffer.from([0]) : Buffer.from([1, repayAll ? 1 : 0]);
  return instruction(
    MARGINFI_PROGRAM_ID,
    orderedAccounts(accounts, "marginfiRepay.accounts"),
    Buffer.concat([ANCHOR_DISCRIMINATORS.marginfiLendingAccountRepay, u64le(exactBigInt(amount, "amount", { min: 1n }), "amount"), option]),
  );
}

// -----------------------------------------------------------------------------
// Composers: the canonical atomic envelopes
// -----------------------------------------------------------------------------

function budgetPrefix(computeUnitLimit, computeUnitPriceMicroLamports) {
  return [setComputeUnitLimitIx(computeUnitLimit), setComputeUnitPriceIx(computeUnitPriceMicroLamports ?? 0n)];
}

/**
 * `[CU limit, CU price, ...setup, flash borrow, ...middle, flash repay, tip]` (KLend) or
 * `[CU limit, CU price, ...setup, start(end_index), borrow, ...middle, repay, end, tip]` (MarginFi).
 * The borrow / end indexes are computed here from the final positions and re-verified by `validateAtomicLayout`.
 */
export function composeFlashArbInstructions({
  payer,
  computeUnitLimit,
  computeUnitPriceMicroLamports = 0n,
  flashProvider,
  borrowLamports,
  klend = null,
  marginfi = null,
  setupInstructions = [],
  middleInstructions = [],
  tip,
}) {
  const setup = setupInstructions.map((ix, i) => normalizeInstruction(ix, `setup[${i}]`));
  const middle = middleInstructions.map((ix, i) => normalizeInstruction(ix, `middle[${i}]`));
  if (!middle.length) throw new SolanaSignerError("NO_MIDDLE_INSTRUCTIONS", "a flash arb needs at least one swap / liquidation instruction");
  const head = [...budgetPrefix(computeUnitLimit, computeUnitPriceMicroLamports), ...setup];
  const tipIx = jitoTipIx({ payer, tipAccount: tip?.account, lamports: tip?.lamports });
  const provider = String(flashProvider ?? "").toLowerCase();
  if (provider === "klend") {
    if (!klend) throw new SolanaSignerError("FLASH_ACCOUNTS_MISSING", "klend flash accounts are required");
    const accounts = { ...klend, userTransferAuthority: payer, liquidityAmount: borrowLamports };
    const borrowIndex = head.length;
    return [...head, kaminoFlashBorrowIx(accounts), ...middle, kaminoFlashRepayIx({ ...accounts, borrowInstructionIndex: borrowIndex }), tipIx];
  }
  if (provider === "marginfi") {
    if (!marginfi) throw new SolanaSignerError("FLASH_ACCOUNTS_MISSING", "marginfi flash accounts are required");
    const borrow = marginfiBorrowIx({ accounts: marginfi.borrowAccounts, amount: borrowLamports });
    const repay = marginfiRepayIx({ accounts: marginfi.repayAccounts, amount: marginfi.repayLamports ?? borrowLamports, repayAll: marginfi.repayAll ?? null });
    const endIndex = head.length + 1 + 1 + middle.length + 1; // start, borrow, middle..., repay -> end
    const start = marginfiStartFlashloanIx({ marginfiAccount: marginfi.marginfiAccount, authority: payer, endIndex });
    const end = marginfiEndFlashloanIx({ marginfiAccount: marginfi.marginfiAccount, authority: payer, remainingAccounts: marginfi.endRemainingAccounts ?? [] });
    return [...head, start, borrow, ...middle, repay, end, tipIx];
  }
  throw new SolanaSignerError("UNVERIFIED_FLASH_PROVIDER", "flash provider must be klend or marginfi");
}

/** SPL Token / Token-2022 `TransferChecked` instruction tag (data = [12, amount u64 LE, decimals u8]). */
export const TOKEN_TRANSFER_CHECKED_TAG = 12;

/**
 * W69 round 9: an on-chain balance ASSERTION, not a transfer. A `TransferChecked` of `minUnits` from the owner's
 * associated token account to ITSELF: SPL Token and Token-2022 both check `source.amount < amount -> InsufficientFunds`
 * (and the mint and decimals) BEFORE their `if self_transfer { return Ok(()) }`, and a successful self-transfer writes
 * nothing (Token-2022's `test_self_transfer` asserts both). So the transaction it is in fails on chain unless the account
 * still holds at least `minUnits`: a sell sized from a balance of B that carries this with B can never execute after any
 * other sell of that account has landed. Uses only the token program the account already belongs to; moves nothing.
 */
export function tokenBalanceAssertIx({ owner, mint, tokenProgram = SPL_TOKEN_PROGRAM_ID, minUnits, decimals, account = null }) {
  if (!TOKEN_PROGRAM_IDS.has(tokenProgram)) throw new SolanaSignerError("INVALID_INSTRUCTION", "balance assert needs SPL Token or Token-2022");
  const units = exactBigInt(minUnits, "minUnits");
  if (units < 1n || units > U64_MAX) throw new SolanaSignerError("INVALID_INSTRUCTION", "balance assert minUnits must be 1..u64 max");
  if (!Number.isInteger(decimals) || decimals < 0 || decimals > 255) throw new SolanaSignerError("INVALID_INSTRUCTION", "balance assert decimals must be a u8");
  // `account` (the caller's recorded ATA) skips one derivation; validateAtomicLayout re-derives it before anything is signed
  const ata = account ?? getAssociatedTokenAddress({ owner, mint, tokenProgram });
  const data = Buffer.alloc(10);
  data[0] = TOKEN_TRANSFER_CHECKED_TAG;
  data.writeBigUInt64LE(units, 1);
  data[9] = decimals;
  return normalizeInstruction({
    programId: tokenProgram,
    keys: [
      { pubkey: ata, isSigner: false, isWritable: true },
      { pubkey: mint, isSigner: false, isWritable: false },
      { pubkey: ata, isSigner: false, isWritable: true },
      { pubkey: owner, isSigner: true, isWritable: true },
    ],
    data,
  }, "balanceAssert");
}

/** `[CU limit, CU price, ...setup, ...swaps, ...cleanup, tip]` for a single-signer swap (meme entry / exit). */
export function composeSwapInstructions({
  payer,
  computeUnitLimit,
  computeUnitPriceMicroLamports = 0n,
  setupInstructions = [],
  swapInstructions = [],
  cleanupInstructions = [],
  tip,
}) {
  const swaps = swapInstructions.map((ix, i) => normalizeInstruction(ix, `swap[${i}]`));
  if (!swaps.length) throw new SolanaSignerError("NO_SWAP_INSTRUCTIONS", "at least one swap instruction is required");
  return [
    ...budgetPrefix(computeUnitLimit, computeUnitPriceMicroLamports),
    ...setupInstructions.map((ix, i) => normalizeInstruction(ix, `setup[${i}]`)),
    ...swaps,
    ...cleanupInstructions.map((ix, i) => normalizeInstruction(ix, `cleanup[${i}]`)),
    jitoTipIx({ payer, tipAccount: tip?.account, lamports: tip?.lamports }),
  ];
}

// -----------------------------------------------------------------------------
// Hard Line 5: Drift guard over everything that could reach the signed bytes
// -----------------------------------------------------------------------------

const DRIFT_BYTES = decodePubkey(DRIFT_PROGRAM_ID, "DRIFT_PROGRAM_ID");
const DRIFT_DSOL_BYTES = decodePubkey(DRIFT_DSOL_MINT, "DRIFT_DSOL_MINT");

function isDriftKey(key) {
  if (key === null || key === undefined) return false;
  const s = String(key).trim();
  return s === DRIFT_PROGRAM_ID || s === DRIFT_DSOL_MINT || s.toLowerCase() === "dsol" || isBlockedProtocol(s);
}

/** Throws DriftBlockedError if Drift or dSOL appears in any program id, account, lookup table key / entry, data or label. */
export function assertNoDrift({ instructions = [], addressLookupTables = [], labels = [] } = {}) {
  for (const [i, label] of labels.entries()) {
    if (label !== null && label !== undefined && isDriftKey(label)) throw new DriftBlockedError(`labels[${i}]`);
  }
  instructions.forEach((ix, i) => {
    if (isDriftKey(ix.programId)) throw new DriftBlockedError(`instructions[${i}].programId`);
    ix.keys.forEach((k, j) => {
      if (isDriftKey(k.pubkey)) throw new DriftBlockedError(`instructions[${i}].keys[${j}]`);
    });
    const raw = Buffer.from(ix.data);
    if (raw.includes(DRIFT_BYTES) || raw.includes(DRIFT_DSOL_BYTES)) throw new DriftBlockedError(`instructions[${i}].data`);
  });
  addressLookupTables.forEach((t, i) => {
    if (isDriftKey(t?.key)) throw new DriftBlockedError(`addressLookupTables[${i}].key`);
    (t?.addresses ?? []).forEach((a, j) => {
      if (isDriftKey(a)) throw new DriftBlockedError(`addressLookupTables[${i}].addresses[${j}]`);
    });
  });
  return true;
}

// -----------------------------------------------------------------------------
// Atomic envelope validation (independent of the composers: it re-derives everything)
// -----------------------------------------------------------------------------

function readU64(buf, off) {
  return buf.length >= off + 8 ? buf.readBigUInt64LE(off) : null;
}

function discOf(data) {
  return data.length >= 8 ? data.subarray(0, 8) : Buffer.alloc(0);
}

function classify(ix, index) {
  const d = ix.data;
  const base = { ix, index, programId: ix.programId };
  if (ix.programId === COMPUTE_BUDGET_PROGRAM_ID) {
    if (d.length === 5 && d[0] === 2) return { ...base, kind: "cu_limit", value: BigInt(d.readUInt32LE(1)) };
    if (d.length === 9 && d[0] === 3) return { ...base, kind: "cu_price", value: d.readBigUInt64LE(1) };
    if (d.length === 5 && d[0] === 4) return { ...base, kind: "cu_data_limit", value: BigInt(d.readUInt32LE(1)) };
    return { ...base, kind: "cu_unexpected" };
  }
  if (ix.programId === SYSTEM_PROGRAM_ID) {
    if (d.length === 12 && d.readUInt32LE(0) === 2) return { ...base, kind: "system_transfer", lamports: d.readBigUInt64LE(4) };
    return { ...base, kind: "system_other" };
  }
  if (ix.programId === KLEND_PROGRAM_ID) {
    const disc = discOf(d);
    if (disc.equals(ANCHOR_DISCRIMINATORS.klendFlashBorrowReserveLiquidity) && d.length === 16) return { ...base, kind: "klend_borrow", amount: readU64(d, 8) };
    if (disc.equals(ANCHOR_DISCRIMINATORS.klendFlashRepayReserveLiquidity) && d.length === 17) {
      return { ...base, kind: "klend_repay", amount: readU64(d, 8), borrowInstructionIndex: d[16] };
    }
    // W69: refreshes move no tokens; liquidate v2 = [liquidity_amount, min_received_liquidity_amount, ltv_override] (u64 x3),
    // accounts 0 liquidator (signer), 13 user_source_liquidity, 15 user_destination_liquidity (klend-interface liquidate.rs).
    if ((disc.equals(ANCHOR_DISCRIMINATORS.klendRefreshReserve) || disc.equals(ANCHOR_DISCRIMINATORS.klendRefreshObligation)) && d.length === 8) return { ...base, kind: "klend_refresh" };
    if (disc.equals(ANCHOR_DISCRIMINATORS.klendLiquidateV2) && d.length === 32 && ix.keys.length >= 25) {
      return { ...base, kind: "klend_liquidate", amount: readU64(d, 8), minReceived: readU64(d, 16), ltvOverride: readU64(d, 24) };
    }
    return { ...base, kind: "lending_other" };
  }
  if (ix.programId === MARGINFI_PROGRAM_ID) {
    const disc = discOf(d);
    if (disc.equals(ANCHOR_DISCRIMINATORS.marginfiLendingAccountStartFlashloan) && d.length === 16) return { ...base, kind: "mfi_start", endIndex: readU64(d, 8) };
    if (disc.equals(ANCHOR_DISCRIMINATORS.marginfiLendingAccountEndFlashloan) && d.length === 8) return { ...base, kind: "mfi_end" };
    if (disc.equals(ANCHOR_DISCRIMINATORS.marginfiLendingAccountBorrow) && d.length === 16) return { ...base, kind: "mfi_borrow", amount: readU64(d, 8) };
    if (disc.equals(ANCHOR_DISCRIMINATORS.marginfiLendingAccountRepay) && (d.length === 17 || d.length === 18)) return { ...base, kind: "mfi_repay", amount: readU64(d, 8) };
    return { ...base, kind: "lending_other" };
  }
  if (ix.programId === SAVE_PROGRAM_ID) return { ...base, kind: "lending_other" };
  if (TOKEN_PROGRAM_IDS.has(ix.programId)) {
    if (d.length === 1 && d[0] === 17) return { ...base, kind: "token_sync_native" };
    if (d.length === 1 && d[0] === 9) return { ...base, kind: "token_close" };
    // W69 round 9: a self TransferChecked is a balance assertion (tokenBalanceAssertIx); validateAtomicLayout decides
    if (d.length === 10 && d[0] === TOKEN_TRANSFER_CHECKED_TAG && ix.keys.length === 4 && ix.keys[0].pubkey === ix.keys[2].pubkey) {
      return { ...base, kind: "token_balance_assert", minUnits: readU64(d, 1), decimals: d[9] };
    }
    return { ...base, kind: "token_other" };
  }
  if (ix.programId === ASSOCIATED_TOKEN_PROGRAM_ID) {
    if (d.length === 0 || (d.length === 1 && (d[0] === 0 || d[0] === 1))) return { ...base, kind: "ata_create" };
    return { ...base, kind: "ata_other" };
  }
  if (SWAP_PROGRAM_IDS.has(ix.programId)) return { ...base, kind: "swap" };
  return { ...base, kind: "unknown" };
}

const FLASH_KINDS = new Set(["klend_borrow", "klend_repay", "mfi_start", "mfi_end", "mfi_borrow", "mfi_repay"]);
const LENDING_KINDS = new Set(["lending_other", "klend_refresh", "klend_liquidate"]);

/**
 * Validates the atomic envelope of a normalized instruction list. `kind` is "flash_arb" (KLend / MarginFi flash loan
 * around swaps or a liquidation) or "swap" (meme entry / exit). Returns an analysis; throws SolanaSignerError otherwise.
 */
export function validateAtomicLayout(instructions, {
  payer,
  kind,
  expectedTip = null,
  maxPriorityFeeLamports = DEFAULT_MAX_PRIORITY_FEE_LAMPORTS,
} = {}) {
  const fail = (code, msg) => {
    throw new SolanaSignerError(code, msg);
  };
  decodePubkey(payer, "payer");
  if (kind !== "flash_arb" && kind !== "swap") fail("INVALID_LAYOUT_KIND", "layout kind must be flash_arb or swap");
  if (!Array.isArray(instructions) || instructions.length < 4 || instructions.length > MAX_INSTRUCTIONS) {
    fail("INVALID_INSTRUCTION_COUNT", `expected 4-${MAX_INSTRUCTIONS} instructions`);
  }
  const wsolAta = getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT });
  const items = instructions.map((ix, i) => classify(ix, i));
  const invoked = new Set(items.map((c) => c.programId));

  // Signers and program-id writability.
  for (const c of items) {
    for (const k of c.ix.keys) {
      if (k.isSigner && k.pubkey !== payer) fail("FOREIGN_SIGNER_REQUIRED", `instruction #${c.index} requires a signer other than the payer`);
      if (k.isWritable && invoked.has(k.pubkey)) fail("PROGRAM_ID_WRITABLE", `instruction #${c.index} marks an invoked program writable`);
    }
  }

  // Leading ComputeBudget prefix.
  let p = 0;
  const budget = { limit: null, price: null, dataLimit: null };
  while (p < items.length && items[p].programId === COMPUTE_BUDGET_PROGRAM_ID) {
    const c = items[p];
    if (c.kind === "cu_limit") {
      if (budget.limit !== null) fail("COMPUTE_BUDGET_DUPLICATE", "duplicate SetComputeUnitLimit");
      budget.limit = c.value;
    } else if (c.kind === "cu_price") {
      if (budget.price !== null) fail("COMPUTE_BUDGET_DUPLICATE", "duplicate SetComputeUnitPrice");
      budget.price = c.value;
    } else if (c.kind === "cu_data_limit") {
      if (budget.dataLimit !== null) fail("COMPUTE_BUDGET_DUPLICATE", "duplicate SetLoadedAccountsDataSizeLimit");
      budget.dataLimit = c.value;
    } else fail("COMPUTE_BUDGET_UNEXPECTED", "unexpected ComputeBudget instruction");
    p += 1;
  }
  if (items.slice(p).some((c) => c.programId === COMPUTE_BUDGET_PROGRAM_ID)) fail("COMPUTE_BUDGET_NOT_LEADING", "ComputeBudget instructions must lead the transaction");
  if (budget.limit === null || budget.price === null) fail("COMPUTE_BUDGET_MISSING", "SetComputeUnitLimit and SetComputeUnitPrice must lead the transaction");
  if (budget.limit < 1n || budget.limit > SOLANA_MAX_COMPUTE_UNITS) fail("COMPUTE_UNITS_OUT_OF_RANGE", "compute unit limit must be 1..1,400,000");
  const priorityFeeLamports = (budget.limit * budget.price + MICRO_LAMPORTS_PER_LAMPORT - 1n) / MICRO_LAMPORTS_PER_LAMPORT;
  if (priorityFeeLamports > exactBigInt(maxPriorityFeeLamports, "maxPriorityFeeLamports")) {
    fail("PRIORITY_FEE_ABOVE_CAP", `priority fee ${priorityFeeLamports} exceeds cap ${maxPriorityFeeLamports}`);
  }

  // The tip: last, exactly one, payer -> verified Jito tip account.
  const tip = items[items.length - 1];
  if (tip.kind !== "system_transfer") fail("TIP_NOT_LAST", "the Jito tip transfer must be the last instruction");
  const [tipFrom, tipTo] = tip.ix.keys;
  if (tip.ix.keys.length !== 2 || tipFrom.pubkey !== payer || !tipFrom.isSigner || !tipFrom.isWritable || !tipTo.isWritable) {
    fail("TIP_TRANSFER_INVALID", "tip transfer must be [payer (signer, writable), tip account (writable)]");
  }
  if (!JITO_TIP_SET.has(tipTo.pubkey)) fail("TIP_ACCOUNT_NOT_VERIFIED", "tip recipient is not a public Jito tip account");
  if (tip.lamports < MIN_JITO_TIP_LAMPORTS) fail("TIP_BELOW_MINIMUM", "Jito tip must be >= 1,000 lamports");
  if (expectedTip) {
    if (expectedTip.account && expectedTip.account !== tipTo.pubkey) fail("TIP_ACCOUNT_MISMATCH", "tip recipient differs from the expected account");
    if (expectedTip.lamports !== undefined && exactBigInt(expectedTip.lamports, "expectedTip.lamports") !== tip.lamports) {
      fail("TIP_AMOUNT_MISMATCH", "tip amount differs from the expected amount");
    }
  }

  // Body (between the budget prefix and the tip).
  const body = items.slice(p, -1);
  for (const c of body) {
    if (c.kind === "system_transfer") {
      const [from, to] = c.ix.keys;
      if (JITO_TIP_SET.has(to?.pubkey)) fail("MULTIPLE_TIPS", "only the final instruction may pay a Jito tip account");
      if (c.ix.keys.length !== 2 || from.pubkey !== payer || to.pubkey !== wsolAta) {
        fail("SYSTEM_TRANSFER_FORBIDDEN", "non-tip System transfers may only wrap SOL into the payer's own WSOL account");
      }
    } else if (c.kind === "system_other") fail("SYSTEM_INSTRUCTION_FORBIDDEN", `instruction #${c.index} is a forbidden System instruction`);
    else if (c.kind === "token_sync_native") {
      if (c.ix.keys[0]?.pubkey !== wsolAta) fail("TOKEN_INSTRUCTION_FORBIDDEN", "sync_native must target the payer's WSOL account");
    } else if (c.kind === "token_close") {
      const [account, dest, owner] = c.ix.keys;
      if (account?.pubkey !== wsolAta || dest?.pubkey !== payer || owner?.pubkey !== payer) {
        fail("TOKEN_INSTRUCTION_FORBIDDEN", "close_account may only close the payer's WSOL account back to the payer");
      }
    } else if (c.kind === "token_balance_assert") {
      // W69 round 9: only in a swap, only the payer's own associated token account for that mint, authorized by the payer
      const [account, mint, , authority] = c.ix.keys;
      if (kind !== "swap" || authority.pubkey !== payer || !authority.isSigner || c.minUnits === null || c.minUnits < 1n
        || getAssociatedTokenAddress({ owner: payer, mint: mint.pubkey, tokenProgram: c.programId }) !== account.pubkey) {
        fail("TOKEN_INSTRUCTION_FORBIDDEN", `instruction #${c.index} is a forbidden top-level token instruction`);
      }
    } else if (c.kind === "token_other" || c.kind === "ata_other") {
      fail("TOKEN_INSTRUCTION_FORBIDDEN", `instruction #${c.index} is a forbidden top-level token instruction`);
    } else if (c.kind === "ata_create") {
      const [funding, ata, owner, mint, , tokenProgram] = c.ix.keys;
      if (c.ix.keys.length < 6 || funding.pubkey !== payer || owner.pubkey !== payer) {
        fail("ATA_INSTRUCTION_FORBIDDEN", "associated-token creation must be funded by and owned by the payer");
      }
      if (getAssociatedTokenAddress({ owner: payer, mint: mint.pubkey, tokenProgram: tokenProgram.pubkey }) !== ata.pubkey) {
        fail("ATA_ADDRESS_MISMATCH", "associated-token account does not match the payer's derived address");
      }
    } else if (c.kind === "unknown") fail("UNALLOWLISTED_PROGRAM", `instruction #${c.index} invokes a program that is not allow-listed`);
  }

  const analysis = {
    kind,
    computeUnitLimit: budget.limit,
    computeUnitPriceMicroLamports: budget.price,
    priorityFeeLamports,
    tipIndex: tip.index,
    tipAccount: tipTo.pubkey,
    tipLamports: tip.lamports,
    swapIndexes: body.filter((c) => c.kind === "swap").map((c) => c.index),
    wsolAta,
    balanceAsserts: body.filter((c) => c.kind === "token_balance_assert")
      .map((c) => ({ index: c.index, account: c.ix.keys[0].pubkey, mint: c.ix.keys[1].pubkey, tokenProgram: c.programId, minUnits: c.minUnits, decimals: c.decimals })),
  };

  if (kind === "swap") {
    if (body.some((c) => FLASH_KINDS.has(c.kind) || LENDING_KINDS.has(c.kind))) fail("LENDING_IN_SWAP", "a swap transaction may not touch lending programs");
    if (!analysis.swapIndexes.length) fail("NO_SWAP_INSTRUCTIONS", "at least one allow-listed swap instruction is required");
    return analysis;
  }

  // flash_arb
  const flash = body.filter((c) => FLASH_KINDS.has(c.kind));
  const isKlend = flash.some((c) => c.kind.startsWith("klend_"));
  const isMfi = flash.some((c) => c.kind.startsWith("mfi_"));
  if (isKlend === isMfi) fail("FLASH_SEQUENCE_INVALID", "exactly one flash provider (klend or marginfi) is required");
  let borrowPos;
  let closePos;
  if (isKlend) {
    if (flash.length !== 2 || flash[0].kind !== "klend_borrow" || flash[1].kind !== "klend_repay") {
      fail("FLASH_SEQUENCE_INVALID", "klend needs exactly one flash borrow followed by one flash repay");
    }
    const [b, r] = flash;
    if (r.borrowInstructionIndex !== b.index) fail("FLASH_BORROW_INDEX_MISMATCH", "repay borrow_instruction_index does not point at the borrow");
    if (r.amount !== b.amount) fail("FLASH_AMOUNT_MISMATCH", "repay amount differs from the borrow amount");
    const bk = b.ix.keys;
    const rk = r.ix.keys;
    if (bk.length !== 12 || rk.length !== 12) fail("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash instructions carry exactly 12 accounts");
    if (bk[0].pubkey !== payer || rk[0].pubkey !== payer) fail("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash authority must be the payer");
    for (const i of [1, 2, 3, 4, 5, 6, 7]) {
      if (bk[i].pubkey !== rk[i].pubkey) fail("FLASH_RESERVE_MISMATCH", `klend borrow/repay account #${i} differs`);
    }
    for (const side of [bk, rk]) {
      if (side[8].pubkey !== KLEND_PROGRAM_ID || side[9].pubkey !== KLEND_PROGRAM_ID) fail("FLASH_REFERRER_FORBIDDEN", "klend flash may not carry a referrer");
      if (side[10].pubkey !== SYSVAR_INSTRUCTIONS_ID) fail("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash needs the instructions sysvar");
      if (!TOKEN_PROGRAM_IDS.has(side[11].pubkey)) fail("FLASH_ACCOUNT_LAYOUT_INVALID", "klend flash token program must be SPL Token or Token-2022");
    }
    borrowPos = b.index;
    closePos = r.index;
    analysis.flashProvider = "klend";
    analysis.borrowLamports = b.amount;
    analysis.flashReserve = bk[3].pubkey;
  } else {
    const names = flash.map((c) => c.kind).join(",");
    if (names !== "mfi_start,mfi_borrow,mfi_repay,mfi_end") fail("FLASH_SEQUENCE_INVALID", "marginfi needs start, borrow, repay, end in order");
    const [start, borrow, repay, end] = flash;
    if (start.endIndex !== BigInt(end.index)) fail("FLASH_BORROW_INDEX_MISMATCH", "start_flashloan end_index does not point at end_flashloan");
    if (borrow.index !== start.index + 1) fail("FLASH_SEQUENCE_INVALID", "marginfi borrow must follow start_flashloan");
    if (repay.index !== end.index - 1) fail("FLASH_SEQUENCE_INVALID", "marginfi repay must precede end_flashloan");
    if (repay.amount < borrow.amount) fail("FLASH_AMOUNT_MISMATCH", "marginfi repay is below the borrow");
    if (start.ix.keys[1]?.pubkey !== payer || end.ix.keys[1]?.pubkey !== payer || start.ix.keys[0]?.pubkey !== end.ix.keys[0]?.pubkey) {
      fail("FLASH_ACCOUNT_LAYOUT_INVALID", "marginfi start/end must share the account and be authorized by the payer");
    }
    if (start.ix.keys[2]?.pubkey !== SYSVAR_INSTRUCTIONS_ID) fail("FLASH_ACCOUNT_LAYOUT_INVALID", "marginfi start needs the instructions sysvar");
    borrowPos = borrow.index;
    closePos = end.index;
    analysis.flashProvider = "marginfi";
    analysis.borrowLamports = borrow.amount;
  }
  if (closePos !== tip.index - 1) fail("FLASH_REPAY_NOT_BEFORE_TIP", "the flash repay / end must immediately precede the tip");
  const before = body.filter((c) => c.index < (isKlend ? borrowPos : borrowPos - 1));
  if (before.some((c) => c.kind !== "ata_create" && c.kind !== "system_transfer" && c.kind !== "token_sync_native")) {
    fail("FLASH_SEQUENCE_INVALID", "only account setup may precede the flash borrow");
  }
  const middle = body.filter((c) => c.index > borrowPos && c.index < (isKlend ? closePos : closePos - 1));
  if (!middle.some((c) => c.kind === "swap" || c.kind === "lending_other" || c.kind === "klend_liquidate")) {
    fail("NO_MIDDLE_INSTRUCTIONS", "a flash arb needs a swap or liquidation between borrow and repay");
  }
  if (middle.some((c) => FLASH_KINDS.has(c.kind))) fail("NESTED_FLASH_FORBIDDEN", "flash instructions may not nest");
  return analysis;
}

// -----------------------------------------------------------------------------
// On-chain profit floor (R-219): the FINAL swap's encoded minimum-out must cover repay + tip + fee + minimum profit
// -----------------------------------------------------------------------------

const ORCA_SWAP_DISC = anchorDiscriminator("swap");

function unverifiable(msg) {
  throw new SolanaSignerError("PROFIT_FLOOR_UNVERIFIABLE", msg);
}

/**
 * Decodes one exact-in swap into `{ entrypoint, source, sourceMint, keys, inAmount, minOut }` (exact integers), or
 * throws PROFIT_FLOOR_UNVERIFIABLE. Jupiter v6 `route` / `shared_accounts_route`: args parsed from the front by
 * `decodeJupiterRouteArgs` (allow-listed swap variants, no trailing bytes: Anchor ignores leftovers, so a fake tail
 * appended after the real one is refused); minimum = floor(quoted_out * (10,000 - slippage_bps) / 10,000), the lowest
 * any rounding can give; `route` accounts 1 authority, 2 source, 3 destination, 4 optional destination, 5 destination
 * mint; `shared_accounts_route` 2 authority, 3 source, 7 source mint. Orca Whirlpool `swap` (`amount u64 |
 * other_amount_threshold u64 | sqrt_price_limit u128 | amount_specified_is_input | a_to_b`) exact-in only: input
 * account a_to_b ? 3 : 5, minimum = other_amount_threshold. Anything else has no decodable exact input.
 */
function decodeExactInSwap(ix, payer) {
  const d = ix.data;
  const k = ix.keys.map((x) => x.pubkey);
  if (ix.programId === JUPITER_V6_PROGRAM_ID) {
    let a;
    try {
      a = decodeJupiterRouteArgs(d);
    } catch (err) {
      unverifiable(`Jupiter swap args not decodable (${err?.reason ?? "malformed"})`);
    }
    if (a.platformFeeBps !== 0n || a.slippageBps > 10_000n) unverifiable("Jupiter swap carries a platform fee or invalid slippage");
    const shared = a.entrypoint === "shared_accounts_route";
    if (k.length < (shared ? 13 : 9) || k[shared ? 2 : 1] !== payer) unverifiable("Jupiter swap is not authorized by the payer");
    if (!shared && k[4] !== JUPITER_V6_PROGRAM_ID && k[4] !== k[3]) {
      unverifiable("Jupiter route uses an unmodeled optional destination account");
    }
    const minOut = (a.quotedOutAmount * (10_000n - a.slippageBps)) / 10_000n;
    return {
      entrypoint: a.entrypoint,
      source: k[shared ? 3 : 2],
      destination: k[shared ? 6 : 3],
      sourceMint: shared ? k[7] : null,
      destinationMint: k[shared ? 8 : 5],
      keys: k,
      inAmount: a.inAmount,
      minOut,
    };
  }
  if (ix.programId === ORCA_WHIRLPOOL_PROGRAM_ID && d.length === 42 && discOf(d).equals(ORCA_SWAP_DISC) && d[40] <= 1 && d[41] <= 1) {
    if (d[40] !== 1) unverifiable("Whirlpool swap is exact-out (its input depends on on-chain state)");
    if (k.length < 7 || k[1] !== payer) unverifiable("Whirlpool swap is not authorized by the payer");
    const aToB = d[41] === 1;
    return {
      entrypoint: "whirlpool_swap",
      aToB,
      source: k[aToB ? 3 : 5],
      destination: k[aToB ? 5 : 3],
      sourceMint: null,
      destinationMint: null,
      keys: k,
      inAmount: d.readBigUInt64LE(8),
      minOut: d.readBigUInt64LE(16),
    };
  }
  return unverifiable("not an exact-in swap encoding with a decodable input and minimum-out");
}

/**
 * Exact on-chain minimum WSOL out of the final swap, whose output must land in the payer's WSOL account, or throws.
 * Accepted: Jupiter v6 `route` (destination 3 = WSOL ATA, optional destination 4 = None or the WSOL ATA, mint 5 =
 * WSOL) and Orca Whirlpool exact-in `swap` (output account a_to_b ? 5 : 3); see `decodeExactInSwap`.
 */
export function swapMinOutToWsol(ix, { payer }) {
  const wsolAta = getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT });
  const s = decodeExactInSwap(ix, payer);
  const k = s.keys;
  if (s.entrypoint === "route") {
    if (k[3] !== wsolAta || (k[4] !== JUPITER_V6_PROGRAM_ID && k[4] !== wsolAta) || k[5] !== WSOL_MINT) {
      unverifiable("final Jupiter route does not pay WSOL into the payer's WSOL account");
    }
  } else if (s.entrypoint === "whirlpool_swap") {
    if (k[s.aToB ? 5 : 3] !== wsolAta) unverifiable("final Whirlpool swap does not pay the payer's WSOL account");
  } else {
    unverifiable(`the final swap must be Jupiter \`route\` or an Orca exact-in swap, not ${s.entrypoint}`);
  }
  return s.minOut;
}

/**
 * Converts a decoded Kamino KLend reserve `flashLoanFeeSf` (u64, 2^60 scaled fraction) to its exact ceiling in whole
 * basis points. Refuses `u64::MAX` (flash loans disabled on the reserve) and any value above `2^60`.
 */
export function klendFlashFeeSfToBpsCeil(flashLoanFeeSf) {
  const sf = exactBigInt(flashLoanFeeSf, "onchainFlashLoanFeeSf", { min: 0n, max: U64_MAX });
  if (sf === U64_MAX) throw new SolanaSignerError("KLEND_FLASH_LOAN_DISABLED", "KLend reserve flashLoanFeeSf is u64::MAX (disabled)");
  if (sf > KLEND_FRACTION_ONE) throw new SolanaSignerError("KLEND_FLASH_FEE_INVALID", "KLend reserve flashLoanFeeSf exceeds 2^60");
  if (sf === 0n) return 0n;
  return (sf * 10_000n + KLEND_FRACTION_ONE - 1n) / KLEND_FRACTION_ONE;
}

/**
 * Refuses (throws) unless:
 *   (a) if optional on-chain KLend flash-fee telemetry (`expectedFlashFeeBps` or `onchainFlashLoanFeeSf`) is provided,
 *       the reserve is enabled and its on-chain fee does not exceed configured `flashFeeBps` (`SOL_JITO_KLEND_FLASH_FEE_BPS`),
 *       otherwise throws `KLEND_FLASH_FEE_EXCEEDS_CONFIG` / `KLEND_FLASH_LOAN_DISABLED` (SOLJITO-8);
 *   (b) every swap / lending instruction inside the flash window is a decodable exact-in swap whose input from EVERY
 *       source account is bounded by proceeds already guaranteed into that exact account inside this flash window
 *       (starting only from the flash borrow in the payer's WSOL ATA, so no leg can draw on retained WSOL or retained
 *       LST inventory from earlier blocks; positive non-WSOL residual dust `>= 0` left in an intermediate LST ATA by
 *       exact-in rounding is explicitly allowed and NEVER credited toward the WSOL floor);
 *   (c) the LAST swap encodes an on-chain minimum WSOL out >= `requiredOutLamports` (exact integers, 100% hard WSOL),
 *       so a bundle that would lose reverts on chain.
 * Returns `{ index, minOutLamports, requiredOutLamports, wsolInLamports, nonWsolResidualFloorUnits }`.
 */
export function assertFlashArbProfitFloor(
  instructions,
  { payer, requiredOutLamports, flashFeeBps = null, expectedFlashFeeBps = null, onchainFlashLoanFeeSf = null } = {},
) {
  const required = exactBigInt(requiredOutLamports, "requiredOutLamports", { min: 1n });
  const items = instructions.map((ix, i) => classify(normalizeInstruction(ix, `instructions[${i}]`), i));
  const borrow = items.findIndex((c) => c.kind === "klend_borrow" || c.kind === "mfi_borrow");
  const repay = items.findIndex((c) => c.kind === "klend_repay" || c.kind === "mfi_repay");
  if (borrow < 0 || repay <= borrow) unverifiable("no flash borrow / repay window");
  if (expectedFlashFeeBps !== null && expectedFlashFeeBps !== undefined) {
    const onchainBps = exactBigInt(expectedFlashFeeBps, "expectedFlashFeeBps", { min: 0n, max: 10_000n });
    if (flashFeeBps === null || flashFeeBps === undefined || flashFeeBps === "") {
      throw new SolanaSignerError("PROFIT_FLOOR_UNCOMPUTABLE", "flashFeeBps is required to verify expectedFlashFeeBps");
    }
    const configuredBps = exactBigInt(flashFeeBps, "flashFeeBps", { min: 0n, max: 10_000n });
    if (onchainBps > configuredBps) {
      throw new SolanaSignerError(
        "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
        `on-chain KLend flash fee ${onchainBps} bps exceeds configured SOL_JITO_KLEND_FLASH_FEE_BPS ${configuredBps} bps`,
      );
    }
  }
  if (onchainFlashLoanFeeSf !== null && onchainFlashLoanFeeSf !== undefined) {
    const sfBps = klendFlashFeeSfToBpsCeil(onchainFlashLoanFeeSf);
    if (flashFeeBps === null || flashFeeBps === undefined || flashFeeBps === "") {
      throw new SolanaSignerError("PROFIT_FLOOR_UNCOMPUTABLE", "flashFeeBps is required to verify onchainFlashLoanFeeSf");
    }
    const configuredBps = exactBigInt(flashFeeBps, "flashFeeBps", { min: 0n, max: 10_000n });
    if (sfBps > configuredBps) {
      throw new SolanaSignerError(
        "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
        `on-chain KLend flash fee ${sfBps} bps exceeds configured SOL_JITO_KLEND_FLASH_FEE_BPS ${configuredBps} bps`,
      );
    }
  }
  // W69: klend refreshes move no tokens and are not legs; a klend liquidation is (see below).
  const legs = items.slice(borrow + 1, repay).filter((c) => c.kind === "swap" || c.kind === "lending_other" || c.kind === "klend_liquidate");
  const last = legs.at(-1);
  if (last?.kind !== "swap") unverifiable("the flash window does not end with a swap");
  const wsolAta = getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT });
  const available = new Map([[wsolAta, items[borrow].amount]]);
  let wsolIn = 0n;
  for (const c of legs) {
    if (c.kind === "klend_liquidate") {
      // W69: repays <= liquidity_amount from user_source_liquidity (debited in full) and klend reverts unless the payer's
      // user_destination_liquidity receives >= min_received_liquidity_amount (LiquidationRewardTooSmall): only that is credited.
      const k = c.ix.keys.map((x) => x.pubkey);
      if (k[0] !== payer || c.ltvOverride !== 0n || c.amount === null || c.amount < 1n || c.minReceived === null) {
        unverifiable(`klend liquidation #${c.index} must be the payer's, with an amount and no LTV override`);
      }
      const have = available.get(k[13]) ?? 0n;
      if (c.amount > have) unverifiable(`liquidation #${c.index} repays ${c.amount} from ${k[13]} > ${have} guaranteed available in this flash window`);
      available.set(k[13], have - c.amount);
      if (k[13] === wsolAta) wsolIn += c.amount;
      available.set(k[15], (available.get(k[15]) ?? 0n) + c.minReceived);
      continue;
    }
    if (c.kind !== "swap") unverifiable(`instruction #${c.index} in the flash window is not a decodable exact-in swap`);
    const s = decodeExactInSwap(c.ix, payer);
    if (s.inAmount <= 0n) unverifiable(`swap #${c.index} has zero input`);
    const have = available.get(s.source) ?? 0n;
    if (s.inAmount > have) {
      unverifiable(`swap #${c.index} spends ${s.inAmount} from ${s.source} > ${have} guaranteed available in this flash window`);
    }
    available.set(s.source, have - s.inAmount);
    if (s.source === wsolAta || s.sourceMint === WSOL_MINT) wsolIn += s.inAmount;
    available.set(s.destination, (available.get(s.destination) ?? 0n) + s.minOut);
  }
  if (wsolIn > items[borrow].amount) unverifiable(`swaps in the flash window spend ${wsolIn} WSOL > the ${items[borrow].amount} borrowed`);
  const minOut = swapMinOutToWsol(last.ix, { payer });
  if (minOut < required) throw new SolanaSignerError("PROFIT_FLOOR_NOT_MET", `final swap minimum-out ${minOut} < required ${required}`);
  const nonWsolResidualFloorUnits = {};
  for (const [acct, rem] of available.entries()) {
    if (acct !== wsolAta && rem > 0n) nonWsolResidualFloorUnits[acct] = rem;
  }
  return { index: last.index, minOutLamports: minOut, requiredOutLamports: required, wsolInLamports: wsolIn, nonWsolResidualFloorUnits };
}

// -----------------------------------------------------------------------------
// v0 message compilation & serialization
// -----------------------------------------------------------------------------

function normalizeLookupTables(tables) {
  if (!Array.isArray(tables) || tables.length > 32) throw new SolanaSignerError("INVALID_LOOKUP_TABLES", "at most 32 lookup tables");
  const seen = new Set();
  return tables.map((t, i) => {
    if (!t || typeof t.key !== "string" || !Array.isArray(t.addresses) || t.addresses.length > 256) {
      throw new SolanaSignerError("INVALID_LOOKUP_TABLES", `lookup table #${i} needs a key and <= 256 addresses`);
    }
    decodePubkey(t.key, `addressLookupTables[${i}].key`);
    if (seen.has(t.key)) throw new SolanaSignerError("INVALID_LOOKUP_TABLES", "duplicate lookup table key");
    seen.add(t.key);
    t.addresses.forEach((a, j) => decodePubkey(a, `addressLookupTables[${i}].addresses[${j}]`));
    return { key: t.key, addresses: [...t.addresses] };
  });
}

/**
 * Compiles a v0 message. The payer is static key #0 (writable signer); invoked program ids and signers stay static;
 * every other key found in a supplied lookup table is loaded from the first table that holds it.
 */
export function compileV0Message({ payer, instructions, recentBlockhash, addressLookupTables = [] }) {
  decodePubkey(payer, "payer");
  decodePubkey(recentBlockhash, "recentBlockhash");
  const ixs = instructions.map((ix, i) => normalizeInstruction(ix, `instructions[${i}]`));
  if (ixs.length === 0 || ixs.length > MAX_INSTRUCTIONS) throw new SolanaSignerError("INVALID_INSTRUCTION_COUNT", `1-${MAX_INSTRUCTIONS} instructions`);
  const tables = normalizeLookupTables(addressLookupTables);

  const metas = new Map();
  const touch = (pubkey, { isSigner = false, isWritable = false, isInvoked = false }) => {
    const m = metas.get(pubkey) ?? { pubkey, isSigner: false, isWritable: false, isInvoked: false };
    m.isSigner ||= isSigner;
    m.isWritable ||= isWritable;
    m.isInvoked ||= isInvoked;
    metas.set(pubkey, m);
  };
  touch(payer, { isSigner: true, isWritable: true });
  for (const ix of ixs) {
    touch(ix.programId, { isInvoked: true });
    for (const k of ix.keys) touch(k.pubkey, k);
  }
  for (const m of metas.values()) {
    if (m.isInvoked && m.isWritable) throw new SolanaSignerError("PROGRAM_ID_WRITABLE", "an invoked program may not be writable");
  }

  const loadedWritable = [];
  const loadedReadonly = [];
  const lookups = [];
  for (const t of tables) {
    const writableIndexes = [];
    const readonlyIndexes = [];
    for (const m of [...metas.values()]) {
      // Signers, invoked programs and Jito tip accounts always stay static (Jito does not credit a tip paid to an
      // account loaded from a lookup table).
      if (m.isSigner || m.isInvoked || m.pubkey === payer || JITO_TIP_SET.has(m.pubkey)) continue;
      const idx = t.addresses.indexOf(m.pubkey);
      if (idx < 0) continue;
      if (m.isWritable) {
        writableIndexes.push(idx);
        loadedWritable.push(m.pubkey);
      } else {
        readonlyIndexes.push(idx);
        loadedReadonly.push(m.pubkey);
      }
      metas.delete(m.pubkey);
    }
    if (writableIndexes.length || readonlyIndexes.length) lookups.push({ accountKey: t.key, writableIndexes, readonlyIndexes });
  }

  const all = [...metas.values()];
  const groups = [
    all.filter((m) => m.isSigner && m.isWritable),
    all.filter((m) => m.isSigner && !m.isWritable),
    all.filter((m) => !m.isSigner && m.isWritable),
    all.filter((m) => !m.isSigner && !m.isWritable),
  ];
  const staticAccountKeys = groups.flat().map((m) => m.pubkey);
  if (staticAccountKeys[0] !== payer) throw new SolanaSignerError("PAYER_NOT_FIRST", "payer must be static key #0");
  const header = {
    numRequiredSignatures: groups[0].length + groups[1].length,
    numReadonlySignedAccounts: groups[1].length,
    numReadonlyUnsignedAccounts: groups[3].length,
  };
  const resolved = [...staticAccountKeys, ...loadedWritable, ...loadedReadonly];
  if (resolved.length > MAX_TX_ACCOUNT_KEYS) throw new SolanaSignerError("TOO_MANY_ACCOUNTS", `${resolved.length} resolved accounts`);
  const indexOf = new Map(resolved.map((k, i) => [k, i]));
  const compiledInstructions = ixs.map((ix) => {
    const programIdIndex = indexOf.get(ix.programId);
    if (programIdIndex === undefined || programIdIndex >= staticAccountKeys.length) {
      throw new SolanaSignerError("PROGRAM_ID_NOT_STATIC", "program ids must be static account keys");
    }
    return { programIdIndex, accountKeyIndexes: ix.keys.map((k) => indexOf.get(k.pubkey)), data: Buffer.from(ix.data) };
  });
  return {
    version: 0,
    header,
    staticAccountKeys,
    recentBlockhash,
    compiledInstructions,
    addressTableLookups: lookups,
    resolvedAccountKeys: resolved,
  };
}

export function serializeV0Message(msg) {
  const byte = (n, label) => {
    if (!Number.isInteger(n) || n < 0 || n > 255) throw new SolanaSignerError("INVALID_MESSAGE", `${label} must be a u8`);
    return n;
  };
  const parts = [
    Buffer.from([
      0x80,
      byte(msg.header.numRequiredSignatures, "numRequiredSignatures"),
      byte(msg.header.numReadonlySignedAccounts, "numReadonlySignedAccounts"),
      byte(msg.header.numReadonlyUnsignedAccounts, "numReadonlyUnsignedAccounts"),
    ]),
    encodeShortVec(msg.staticAccountKeys.length),
    ...msg.staticAccountKeys.map((k) => decodePubkey(k, "staticAccountKey")),
    decodePubkey(msg.recentBlockhash, "recentBlockhash"),
    encodeShortVec(msg.compiledInstructions.length),
  ];
  for (const ix of msg.compiledInstructions) {
    parts.push(Buffer.from([byte(ix.programIdIndex, "programIdIndex")]));
    parts.push(encodeShortVec(ix.accountKeyIndexes.length));
    parts.push(Buffer.from(ix.accountKeyIndexes.map((i) => byte(i, "accountKeyIndex"))));
    parts.push(encodeShortVec(ix.data.length));
    parts.push(Buffer.from(ix.data));
  }
  parts.push(encodeShortVec(msg.addressTableLookups.length));
  for (const l of msg.addressTableLookups) {
    parts.push(decodePubkey(l.accountKey, "lookupTableKey"));
    parts.push(encodeShortVec(l.writableIndexes.length));
    parts.push(Buffer.from(l.writableIndexes.map((i) => byte(i, "writableIndex"))));
    parts.push(encodeShortVec(l.readonlyIndexes.length));
    parts.push(Buffer.from(l.readonlyIndexes.map((i) => byte(i, "readonlyIndex"))));
  }
  return Buffer.concat(parts);
}

/** Parses a v0 message (strict: v0 prefix, canonical shortvecs, no trailing bytes). */
export function decodeV0Message(input) {
  const bytes = toBuffer(input, "message");
  let off = 0;
  const need = (n, what) => {
    if (n < 0 || off + n > bytes.length) throw new SolanaSignerError("TRUNCATED", `message truncated while reading ${what}`);
  };
  need(1, "version");
  if (bytes[off] !== 0x80) throw new SolanaSignerError("NOT_V0_MESSAGE", "only v0 messages are accepted");
  off += 1;
  need(3, "header");
  const header = { numRequiredSignatures: bytes[off], numReadonlySignedAccounts: bytes[off + 1], numReadonlyUnsignedAccounts: bytes[off + 2] };
  off += 3;
  let sv = decodeShortVec(bytes, off);
  off = sv.next;
  need(sv.value * 32, "static keys");
  const staticAccountKeys = [];
  for (let i = 0; i < sv.value; i++, off += 32) staticAccountKeys.push(base58Encode(bytes.subarray(off, off + 32)));
  need(32, "recent blockhash");
  const recentBlockhash = base58Encode(bytes.subarray(off, off + 32));
  off += 32;
  sv = decodeShortVec(bytes, off);
  off = sv.next;
  const compiledInstructions = [];
  for (let i = 0; i < sv.value; i++) {
    need(1, "program index");
    const programIdIndex = bytes[off];
    off += 1;
    let c = decodeShortVec(bytes, off);
    off = c.next;
    need(c.value, "account indexes");
    const accountKeyIndexes = [...bytes.subarray(off, off + c.value)];
    off += c.value;
    c = decodeShortVec(bytes, off);
    off = c.next;
    need(c.value, "instruction data");
    const data = Buffer.from(bytes.subarray(off, off + c.value));
    off += c.value;
    compiledInstructions.push({ programIdIndex, accountKeyIndexes, data });
  }
  sv = decodeShortVec(bytes, off);
  off = sv.next;
  const addressTableLookups = [];
  for (let i = 0; i < sv.value; i++) {
    need(32, "lookup key");
    const accountKey = base58Encode(bytes.subarray(off, off + 32));
    off += 32;
    let c = decodeShortVec(bytes, off);
    off = c.next;
    need(c.value, "writable indexes");
    const writableIndexes = [...bytes.subarray(off, off + c.value)];
    off += c.value;
    c = decodeShortVec(bytes, off);
    off = c.next;
    need(c.value, "readonly indexes");
    const readonlyIndexes = [...bytes.subarray(off, off + c.value)];
    off += c.value;
    addressTableLookups.push({ accountKey, writableIndexes, readonlyIndexes });
  }
  if (off !== bytes.length) throw new SolanaSignerError("TRAILING_BYTES", "trailing bytes after the message");
  return { version: 0, header, staticAccountKeys, recentBlockhash, compiledInstructions, addressTableLookups };
}

/** Parses a signed wire transaction: `{ signatures, messageBytes, message, byteLength }`. */
export function decodeV0Transaction(input) {
  const bytes = typeof input === "string" ? Buffer.from(input, "base64") : toBuffer(input, "transaction");
  const sv = decodeShortVec(bytes, 0);
  const end = sv.next + sv.value * SIGNATURE_BYTES;
  if (end > bytes.length) throw new SolanaSignerError("TRUNCATED", "signature array runs past the transaction");
  const signatures = [];
  for (let i = 0; i < sv.value; i++) signatures.push(Buffer.from(bytes.subarray(sv.next + i * 64, sv.next + (i + 1) * 64)));
  const messageBytes = Buffer.from(bytes.subarray(end));
  return { signatures, messageBytes, message: decodeV0Message(messageBytes), byteLength: bytes.length };
}

/**
 * Verifies every signature of a wire transaction against its static signer keys. Returns `{ ok, txSignature, payer }`;
 * `txSignature` is base58 of signature #0, the id Solana and Jito index the transaction by.
 */
export function verifySignedV0Transaction(input) {
  const tx = decodeV0Transaction(input);
  const n = tx.message.header.numRequiredSignatures;
  if (n < 1 || tx.signatures.length !== n || tx.message.staticAccountKeys.length < n) {
    return { ok: false, reason: "SIGNATURE_COUNT_MISMATCH", txSignature: null, payer: tx.message.staticAccountKeys[0] ?? null };
  }
  for (let i = 0; i < n; i++) {
    const pub = spkiToPublicKeyObject(decodePubkey(tx.message.staticAccountKeys[i], "signer"));
    let ok = false;
    try {
      ok = crypto.verify(null, tx.messageBytes, pub, tx.signatures[i]);
    } catch {
      ok = false;
    }
    if (!ok) return { ok: false, reason: "SIGNATURE_INVALID", txSignature: base58Encode(tx.signatures[0]), payer: tx.message.staticAccountKeys[0] };
  }
  return { ok: true, reason: "OK", txSignature: base58Encode(tx.signatures[0]), payer: tx.message.staticAccountKeys[0], message: tx.message };
}

// -----------------------------------------------------------------------------
// The one signing entry point
// -----------------------------------------------------------------------------

function assertSigner(signer) {
  if (!signer || typeof signer.publicKey !== "string" || typeof signer.sign !== "function") {
    throw new SolanaSignerError("SIGNER_MISSING", "a loaded Solana signer is required");
  }
  decodePubkey(signer.publicKey, "signer.publicKey");
  return signer;
}

/**
 * Builds, validates and signs one atomic v0 transaction. Order of operations (every step throws on failure, and the
 * signature is only produced after all of them pass):
 *   1. normalize instructions and lookup tables;
 *   2. Hard Line 5 Drift guard over programs, accounts, lookup tables (all entries), data and labels;
 *   3. atomic envelope validation (`validateAtomicLayout`);
 *   4. v0 compilation, serialization, 1,232-byte size check, Drift bytes re-check on the final message;
 *   5. Ed25519 sign + self-verify; eager base64 and `txSignature = base58(signature)`, lazy full-wire base58.
 */
export function buildSignedV0Transaction({
  signer,
  instructions,
  recentBlockhash,
  addressLookupTables = [],
  layout = "flash_arb",
  expectedTip = null,
  labels = [],
  maxPriorityFeeLamports = DEFAULT_MAX_PRIORITY_FEE_LAMPORTS,
  maxTxBytes = SOLANA_MAX_TX_BYTES,
} = {}) {
  const s = assertSigner(signer);
  if (!Array.isArray(instructions)) throw new SolanaSignerError("INVALID_INSTRUCTION_COUNT", "instructions must be an array");
  const ixs = instructions.map((ix, i) => normalizeInstruction(ix, `instructions[${i}]`));
  const tables = normalizeLookupTables(addressLookupTables);
  assertNoDrift({ instructions: ixs, addressLookupTables: tables, labels });
  const analysis = validateAtomicLayout(ixs, { payer: s.publicKey, kind: layout, expectedTip, maxPriorityFeeLamports });
  const message = compileV0Message({ payer: s.publicKey, instructions: ixs, recentBlockhash, addressLookupTables: tables });
  if (message.header.numRequiredSignatures !== 1) throw new SolanaSignerError("SINGLE_SIGNER_REQUIRED", "only the payer may sign");
  const messageBytes = serializeV0Message(message);
  if (messageBytes.includes(DRIFT_BYTES) || messageBytes.includes(DRIFT_DSOL_BYTES)) throw new DriftBlockedError("compiled message bytes");
  const txBytes = 1 + SIGNATURE_BYTES + messageBytes.length;
  if (txBytes > maxTxBytes) throw new SolanaSignerError("TX_TOO_LARGE", `signed transaction is ${txBytes} bytes (> ${maxTxBytes})`);
  const signature = s.sign(messageBytes);
  if (!s.verify(messageBytes, signature)) throw new SolanaSignerError("SIGNATURE_INVALID", "self-verification failed");
  const wire = Buffer.concat([encodeShortVec(1), signature, messageBytes]);
  let wireBase58;
  return Object.freeze({
    schema: SIGNER_SCHEMA,
    txSignature: base58Encode(signature),
    payer: s.publicKey,
    recentBlockhash,
    base64: wire.toString("base64"),
    get base58() {
      wireBase58 ??= base58Encode(wire);
      return wireBase58;
    },
    serializedBytes: wire.length,
    messageSha256: crypto.createHash("sha256").update(messageBytes).digest("hex"),
    header: { ...message.header },
    staticAccountKeys: [...message.staticAccountKeys],
    addressTableLookups: message.addressTableLookups.map((l) => ({ ...l })),
    resolvedAccountKeys: [...message.resolvedAccountKeys],
    analysis,
  });
}
