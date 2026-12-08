/**
 * APEX W67 (Lane B) — live READ-ONLY Solana pool / reserve snapshot writer for `sol_jito_bot`.
 *
 * `live_opportunity_producer.mjs` (PR #700) prices KLend flash-loan LST round trips from an `apex.sol_jito_bot.live_pool_snapshot.v1`
 * document, but nothing decoded on-chain accounts into that document. This module does, with zero npm dependencies:
 *   1. Exact binary decoders (BigInt for every u64 / u128 / i128; no float touches a price, reserve or fee) for
 *        Orca Whirlpool + TickArray, Meteora DLMM LbPair + BinArray, Raydium CLMM PoolState + AmmConfig + TickArrayState,
 *        SPL stake pool (and the Sanctum single / multi-validator forks) StakePool, Kamino KLend Reserve, SPL token accounts
 *        and the Clock sysvar.
 *      Every decoder fails closed on the wrong owner program, discriminator / account type, length or an uninitialized state,
 *      and any Drift program or Drift-owned account is refused (Hard Line 5).
 *   2. `fetchLivePoolSnapshot`: a two-phase, read-only `getMultipleAccounts` fetch (<= 100 accounts per call). Phase A reads the
 *      pools to learn the current tick / active bin; phase B re-reads the pools together with the tick / bin arrays, vaults,
 *      stake pools, the KLend reserve and the Clock, pinned with `minContextSlot`. Only phase B is decoded; its chunks must sit
 *      within `maxSlotSpread` slots (default 2, else `SNAPSHOT_SLOT_SKEW`) and within `maxSlotLag` of the head slot.
 *      Only `getMultipleAccounts`, `getSlot` and `getEpochInfo` may be called: anything else throws before `fetch`.
 *   3. `buildLivePoolSnapshot`: the PR #700 document (`asOfMs`, `slot`, `kaminoWsolReserve`, `lsts[].sanctum`, `lsts[].pools[]`
 *      with exact `buy` (WSOL -> LST) / `sell` (LST -> WSOL) kernel views), plus additive fields the producer ignores:
 *      `observedAtMs`, `flashLoanFeeBps` (exact ceiling of the 2^60-scaled fee), `lstMint`, `fairLamportsPerLstWad`, and
 *      spread telemetry (DEX mid vs stake-pool fair value, and DEX -> DEX WSOL -> LST -> WSOL, gross and fee-adjusted bps).
 *   4. `writeLivePoolSnapshotAtomic`: temp file (O_EXCL | O_NOFOLLOW, 0600) -> write -> fsync -> rename, refusing a symlinked
 *      target, so the producer never reads a torn document.
 * The tick-boundary sqrt prices are computed from first principles (floor(sqrt(1.0001^tick) * 2^64) at 192 fractional bits),
 * not from the programs' own bit tables: they agree exactly at tick 0 and MIN_TICK and sit a few Q64.64 units off at the extreme
 * MAX_TICK (6 units, ~1e-28 relative), far below one lamport of output. Meteora bins use their stored on-chain price.
 * The pool's current sqrt price and liquidity always come straight from the account. The kernel views stop at the
 * edge of the fetched, contiguous tick / bin arrays (the limit price), so no quote ever extrapolates past observed liquidity.
 *
 * READ-ONLY: no key is read, nothing is signed or sent. `LIVE_BROADCAST_CAPABLE = false`.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { BPS, DRIFT_PROGRAM_ID, RATE_SCALE, errText, groupSolRpcProviders, isBlockedProtocol, toStrictBigInt } from "./sol_rpc_safety.mjs";
import { KAMINO_FLASH_LOANS_DISABLED_SF, KAMINO_FRACTION_ONE, KAMINO_MAIN_MARKET, KAMINO_U64_MAX } from "./lending_liq_scanner.mjs";
import { DRIFT_DSOL_MINT, SUPPORTED_LSTS, VERIFIED_CLMM_VENUES, isDriftStakedSol as isDriftLst } from "./lst_clmm_scanner.mjs";

export const POOL_SNAPSHOT_SCHEMA = "apex.sol_jito_bot.live_pool_snapshot.v1";
export const SNAPSHOT_WRITER_SCHEMA = "apex.sol_jito_bot.live_pool_snapshot_writer.v1";
export const LIVE_BROADCAST_CAPABLE = false;
export const LIVE_ORDER_CAPABLE = false;

// -----------------------------------------------------------------------------
// Program ids, mints and limits
// -----------------------------------------------------------------------------

export const ORCA_WHIRLPOOL_PROGRAM_ID = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
export const METEORA_DLMM_PROGRAM_ID = "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo";
export const RAYDIUM_CLMM_PROGRAM_ID = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK";
export const KLEND_PROGRAM_ID = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD";
export const SPL_STAKE_POOL_PROGRAM_ID = "SPoo1Ku8WFXoNDMHPsrGSTSG1Y47rzgn41SLUNakuHy";
export const SANCTUM_SINGLE_VALIDATOR_STAKE_POOL_PROGRAM_ID = "SP12tWFxD9oJsVWNavTTBZvMbA6gkAmxtVgxdqvyvhY";
export const SANCTUM_MULTI_VALIDATOR_STAKE_POOL_PROGRAM_ID = "SPMBzsVUuoHA4Jm6KunbsotaahvVikZs1JyTn6iJbTG";
export const STAKE_POOL_PROGRAM_IDS = Object.freeze(
  new Set([SPL_STAKE_POOL_PROGRAM_ID, SANCTUM_SINGLE_VALIDATOR_STAKE_POOL_PROGRAM_ID, SANCTUM_MULTI_VALIDATOR_STAKE_POOL_PROGRAM_ID]),
);
export const SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const SPL_TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";
export const SYSVAR_PROGRAM_ID = "Sysvar1111111111111111111111111111111111111";
export const SYSVAR_CLOCK_ADDRESS = "SysvarC1ock11111111111111111111111111111111";
export const WSOL_MINT = "So11111111111111111111111111111111111111112";
/**
 * Hard Line 5: Drift's staked SOL (dSOL) is a Drift product even though it is issued through a Sanctum SPL pool. It stays in
 * the shared LST catalog, but the scanner, this writer and the producer refuse it by symbol and by mint (one predicate).
 */
export { DRIFT_DSOL_MINT, isDriftLst };

export const VENUE_PROGRAM_IDS = Object.freeze({
  orca_whirlpool: ORCA_WHIRLPOOL_PROGRAM_ID,
  raydium_clmm: RAYDIUM_CLMM_PROGRAM_ID,
  meteora_dlmm: METEORA_DLMM_PROGRAM_ID,
});
export const VENUE_KINDS = Object.freeze({ orca_whirlpool: "clmm", raydium_clmm: "clmm", meteora_dlmm: "dlmm" });

export const MAX_ACCOUNTS_PER_CALL = 100;
export const DEFAULT_MAX_SLOT_SPREAD = 2n;
export const DEFAULT_MAX_SLOT_LAG = 10n;
/** W69: a quorum snapshot whose Clock sysvar is further than this from the PC clock is refused (Clock has 1 s resolution). */
export const DEFAULT_MAX_CHAIN_AGE_MS = 6_000;
export const DEFAULT_ARRAY_RADIUS = 2;
export const MAX_ARRAY_RADIUS = 6;
export const MAX_SNAPSHOT_LSTS = 16;
export const MAX_SNAPSHOT_POOLS_PER_LST = 16;
export const MAX_SNAPSHOT_FEE_BP = 500n; // the producer's own Sanctum fee bound
const MAX_ACCOUNT_BYTES = 16 * 1024;

const WAD = 1_000_000_000_000_000_000n;
const U128_MAX = (1n << 128n) - 1n;
export const DLMM_MAX_BIN_STEP = 10_000n;
export const DLMM_MAX_ABS_BIN_ID = 443_636n;
const CLMM_FEE_DENOM = 1_000_000n;
const DLMM_FEE_PRECISION = 1_000_000_000n;
const DLMM_MAX_FEE_RATE = 100_000_000n;
const DLMM_VARIABLE_FEE_SCALE = 100_000_000_000n;
const DLMM_MAX_BASE_FEE_POWER = 9n;
export const CLMM_MIN_TICK = -443_636;
export const CLMM_MAX_TICK = 443_636;
export const ORCA_TICK_ARRAY_SIZE = 88;
export const RAYDIUM_TICK_ARRAY_SIZE = 60;
export const DLMM_BINS_PER_ARRAY = 70n;

/** Typed refusal: `code` is stable for callers and tests; `message` never carries an RPC URL (redacted). */
export class SnapshotRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${errText(detail, 200)}` : ""}`);
    this.name = "SnapshotRefusal";
    this.code = code;
  }
}
const refuse = (code, detail) => {
  throw new SnapshotRefusal(code, detail);
};

// -----------------------------------------------------------------------------
// Base58 (pure BigInt) and Anchor discriminators
// -----------------------------------------------------------------------------

const B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const B58_INDEX = new Map([...B58].map((c, i) => [c, BigInt(i)]));
const PUBKEY_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

export function base58Encode(bytes) {
  const buf = Buffer.from(bytes);
  let n = 0n;
  for (const b of buf) n = (n << 8n) | BigInt(b);
  let out = "";
  while (n > 0n) {
    out = B58[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const b of buf) {
    if (b !== 0) break;
    out = `1${out}`;
  }
  return out;
}

export function base58Decode(text, expectedLength = null) {
  if (typeof text !== "string" || !text.length || text.length > 128) refuse("INVALID_BASE58", "not a base58 string");
  let n = 0n;
  for (const c of text) {
    const v = B58_INDEX.get(c);
    if (v === undefined) refuse("INVALID_BASE58", "non-base58 character");
    n = n * 58n + v;
  }
  const bytes = [];
  while (n > 0n) {
    bytes.unshift(Number(n & 0xffn));
    n >>= 8n;
  }
  for (const c of text) {
    if (c !== "1") break;
    bytes.unshift(0);
  }
  if (expectedLength !== null && bytes.length !== expectedLength) refuse("INVALID_BASE58", `expected ${expectedLength} bytes`);
  return Buffer.from(bytes);
}

/** A 32-byte base58 public key, refused when malformed or Drift. */
export function assertPubkey(value, what = "pubkey") {
  const s = String(value ?? "").trim();
  if (isBlockedProtocol(s)) refuse("BLOCKED_PROTOCOL_DRIFT", what);
  if (!PUBKEY_RE.test(s)) refuse("INVALID_PUBKEY", what);
  base58Decode(s, 32);
  return s;
}

export function anchorAccountDiscriminator(name) {
  return crypto.createHash("sha256").update(`account:${name}`).digest().subarray(0, 8);
}

export const DISCRIMINATORS = Object.freeze({
  whirlpool: anchorAccountDiscriminator("Whirlpool"),
  orcaTickArray: anchorAccountDiscriminator("TickArray"),
  lbPair: anchorAccountDiscriminator("LbPair"),
  binArray: anchorAccountDiscriminator("BinArray"),
  raydiumPoolState: anchorAccountDiscriminator("PoolState"),
  raydiumAmmConfig: anchorAccountDiscriminator("AmmConfig"),
  raydiumTickArray: anchorAccountDiscriminator("TickArrayState"),
  klendReserve: anchorAccountDiscriminator("Reserve"),
});

// -----------------------------------------------------------------------------
// Program-derived addresses (ed25519 off-curve check, pure BigInt)
// -----------------------------------------------------------------------------

const ED_P = (1n << 255n) - 19n;
function modPow(b, e, m) {
  let r = 1n;
  let x = ((b % m) + m) % m;
  let k = e;
  while (k > 0n) {
    if (k & 1n) r = (r * x) % m;
    x = (x * x) % m;
    k >>= 1n;
  }
  return r;
}
const ED_D = (((-121665n * modPow(121666n, ED_P - 2n, ED_P)) % ED_P) + ED_P) % ED_P;

/** True when the 32 bytes decompress to an ed25519 point (curve25519-dalek semantics: y reduced mod p, sign bit ignored). */
export function isOnEd25519Curve(bytes) {
  const b = Buffer.from(bytes);
  if (b.length !== 32) return false;
  let y = 0n;
  for (let i = 31; i >= 0; i--) y = (y << 8n) | BigInt(i === 31 ? b[i] & 0x7f : b[i]);
  y %= ED_P;
  const y2 = (y * y) % ED_P;
  const u = (y2 - 1n + ED_P) % ED_P;
  const v = (ED_D * y2 + 1n) % ED_P;
  const x2 = (u * modPow(v, ED_P - 2n, ED_P)) % ED_P;
  return x2 === 0n || modPow(x2, (ED_P - 1n) / 2n, ED_P) === 1n;
}

export function findProgramAddress(seeds, programId) {
  const program = base58Decode(assertPubkey(programId, "programId"), 32);
  for (const s of seeds) if (Buffer.from(s).length > 32) refuse("INVALID_PDA_SEED", "a seed is longer than 32 bytes");
  for (let bump = 255; bump >= 0; bump--) {
    const h = crypto.createHash("sha256");
    for (const s of seeds) h.update(Buffer.from(s));
    h.update(Buffer.from([bump]));
    h.update(program);
    h.update(Buffer.from("ProgramDerivedAddress"));
    const digest = h.digest();
    if (!isOnEd25519Curve(digest)) return { address: base58Encode(digest), bump };
  }
  return refuse("PDA_NOT_FOUND");
}

const i32Be = (v) => {
  const b = Buffer.alloc(4);
  b.writeInt32BE(Number(v));
  return b;
};
const i64Le = (v) => {
  const b = Buffer.alloc(8);
  b.writeBigInt64LE(BigInt(v));
  return b;
};

export const orcaTickArrayAddress = (whirlpool, startTickIndex) =>
  findProgramAddress([Buffer.from("tick_array"), base58Decode(whirlpool, 32), Buffer.from(String(startTickIndex))], ORCA_WHIRLPOOL_PROGRAM_ID)
    .address;
export const raydiumTickArrayAddress = (pool, startTickIndex) =>
  findProgramAddress([Buffer.from("tick_array"), base58Decode(pool, 32), i32Be(startTickIndex)], RAYDIUM_CLMM_PROGRAM_ID).address;
export const meteoraBinArrayAddress = (lbPair, index) =>
  findProgramAddress([Buffer.from("bin_array"), base58Decode(lbPair, 32), i64Le(index)], METEORA_DLMM_PROGRAM_ID).address;

// -----------------------------------------------------------------------------
// Exact fixed-point price math (first principles, 192 fractional bits)
// -----------------------------------------------------------------------------

const FP = 192n;
const FP_ONE = 1n << FP;
function isqrt(n) {
  if (n < 2n) return n;
  let x = 1n << ((BigInt(n.toString(2).length) + 1n) >> 1n);
  for (;;) {
    const y = (x + n / x) >> 1n;
    if (y >= x) return x;
    x = y;
  }
}
function powFixed(base, exp) {
  let r = FP_ONE;
  let b = base;
  let e = exp;
  while (e > 0n) {
    if (e & 1n) r = (r * b) >> FP;
    b = (b * b) >> FP;
    e >>= 1n;
  }
  return r;
}
/** floor(base^exp * 2^64) for a fixed-point base > 1 and a signed integer exponent. */
function powToQ64(base, exp) {
  const e = BigInt(exp);
  const mag = powFixed(base, e < 0n ? -e : e);
  return e >= 0n ? mag >> (FP - 64n) : (FP_ONE << FP) / mag >> (FP - 64n);
}
const SQRT_1_0001_FP = isqrt((10_001n << (2n * FP)) / 10_000n);
const tickCache = new Map();

/** floor(sqrt(1.0001^tick) * 2^64), tick in [-443636, 443636]. */
export function sqrtPriceX64FromTick(tick) {
  const t = Number(tick);
  if (!Number.isSafeInteger(t) || t < CLMM_MIN_TICK || t > CLMM_MAX_TICK) refuse("TICK_OUT_OF_RANGE", String(tick));
  let v = tickCache.get(t);
  if (v === undefined) {
    v = powToQ64(SQRT_1_0001_FP, t);
    if (tickCache.size > 100_000) tickCache.clear();
    tickCache.set(t, v);
  }
  return v;
}

/** floor((1 + binStep / 10,000)^binId * 2^64): Meteora's Q64.64 bin price (used only when a bin stores no price). */
export function dlmmPriceX64FromBinId(binId, binStep) {
  const step = BigInt(binStep);
  if (step <= 0n || step > DLMM_MAX_BIN_STEP) refuse("INVALID_BIN_STEP");
  const id = BigInt(binId);
  if (id < -DLMM_MAX_ABS_BIN_ID || id > DLMM_MAX_ABS_BIN_ID) refuse("BIN_ID_OUT_OF_RANGE", String(binId));
  const base = ((10_000n + step) << FP) / 10_000n;
  const price = powToQ64(base, id);
  if (price < 1n || price > U128_MAX) refuse("BIN_PRICE_OUT_OF_RANGE", String(binId));
  return price;
}

/** A bin price the kernel accepts: 1 <= priceX64 <= u128::MAX. */
export const isKernelBinPrice = (p) => typeof p === "bigint" && p >= 1n && p <= U128_MAX;

/** A pool's current tick must already lie in [MIN_TICK, MAX_TICK]: refused, never clamped. */
export function assertCurrentTick(tick, what = "tickCurrent") {
  const t = BigInt(tick);
  if (t < BigInt(CLMM_MIN_TICK) || t > BigInt(CLMM_MAX_TICK)) refuse("TICK_OUT_OF_RANGE", what);
  return t;
}

const floorDiv = (a, b) => {
  const q = a / b;
  return (a % b !== 0n && (a < 0n) !== (b < 0n)) ? q - 1n : q;
};
const ceilDivPos = (a, b) => (a + b - 1n) / b;

// -----------------------------------------------------------------------------
// Binary readers
// -----------------------------------------------------------------------------

function reader(buf) {
  return {
    u8: (o) => BigInt(buf.readUInt8(o)),
    u16: (o) => BigInt(buf.readUInt16LE(o)),
    u32: (o) => BigInt(buf.readUInt32LE(o)),
    i32: (o) => BigInt(buf.readInt32LE(o)),
    u64: (o) => buf.readBigUInt64LE(o),
    i64: (o) => buf.readBigInt64LE(o),
    u128: (o) => buf.readBigUInt64LE(o) + (buf.readBigUInt64LE(o + 8) << 64n),
    i128: (o) => {
      const v = buf.readBigUInt64LE(o) + (buf.readBigUInt64LE(o + 8) << 64n);
      return v >= 1n << 127n ? v - (1n << 128n) : v;
    },
    pk: (o) => base58Encode(buf.subarray(o, o + 32)),
  };
}

/** Normalises `{ data: Buffer, owner }` (or an RPC base64 value) and checks owner, length range and Drift. */
function accountBytes(account, { owner, minLength, exactLength = null, what }) {
  if (!account || typeof account !== "object") refuse("ACCOUNT_MISSING", what);
  const accOwner = String(account.owner ?? "");
  if (isBlockedProtocol(accOwner) || accOwner === DRIFT_PROGRAM_ID) refuse("BLOCKED_PROTOCOL_DRIFT", `${what} owner`);
  const owners = owner instanceof Set ? owner : new Set([owner]);
  if (!owners.has(accOwner)) refuse("WRONG_OWNER", what);
  const data = Buffer.isBuffer(account.data) ? account.data : null;
  if (!data) refuse("ACCOUNT_DATA_INVALID", what);
  if (exactLength !== null ? data.length !== exactLength : data.length < minLength) refuse("ACCOUNT_LENGTH_MISMATCH", what);
  return data;
}

function checkDiscriminator(data, disc, what) {
  if (!data.subarray(0, 8).equals(disc)) refuse("WRONG_DISCRIMINATOR", what);
}

// -----------------------------------------------------------------------------
// Orca Whirlpool
// -----------------------------------------------------------------------------

export const WHIRLPOOL_ACCOUNT_LENGTH = 653;
export const ORCA_TICK_ARRAY_ACCOUNT_LENGTH = 9988;
const ORCA_TICK_BYTES = 113;

export function decodeWhirlpool(account) {
  const data = accountBytes(account, { owner: ORCA_WHIRLPOOL_PROGRAM_ID, exactLength: WHIRLPOOL_ACCOUNT_LENGTH, what: "whirlpool" });
  checkDiscriminator(data, DISCRIMINATORS.whirlpool, "whirlpool");
  const r = reader(data);
  const tickSpacing = r.u16(41);
  const feeTierIndex = r.u16(43);
  const out = {
    whirlpoolsConfig: r.pk(8),
    tickSpacing,
    feeTierIndex,
    feeRate: r.u16(45),
    protocolFeeRate: r.u16(47),
    liquidity: r.u128(49),
    sqrtPrice: r.u128(65),
    tickCurrentIndex: r.i32(81),
    tokenMintA: r.pk(101),
    tokenVaultA: r.pk(133),
    tokenMintB: r.pk(181),
    tokenVaultB: r.pk(213),
  };
  if (tickSpacing === 0n) refuse("UNINITIALIZED_ACCOUNT", "whirlpool tickSpacing is 0");
  if (out.sqrtPrice === 0n) refuse("UNINITIALIZED_ACCOUNT", "whirlpool sqrtPrice is 0");
  assertCurrentTick(out.tickCurrentIndex, "whirlpool tickCurrentIndex");
  if (out.feeRate >= CLMM_FEE_DENOM) refuse("INVALID_FEE", "whirlpool feeRate");
  // Adaptive-fee pools charge a variable fee held in a separate Oracle account: no exact view without it, so refuse.
  if (feeTierIndex !== tickSpacing) refuse("ORCA_ADAPTIVE_FEE_UNSUPPORTED", "whirlpool feeTierIndex != tickSpacing");
  return out;
}

export function decodeOrcaTickArray(account, { whirlpool, tickSpacing } = {}) {
  const data = accountBytes(account, { owner: ORCA_WHIRLPOOL_PROGRAM_ID, exactLength: ORCA_TICK_ARRAY_ACCOUNT_LENGTH, what: "tickArray" });
  checkDiscriminator(data, DISCRIMINATORS.orcaTickArray, "orca tickArray");
  const r = reader(data);
  const startTickIndex = r.i32(8);
  const pool = r.pk(12 + ORCA_TICK_ARRAY_SIZE * ORCA_TICK_BYTES);
  if (whirlpool !== undefined && pool !== whirlpool) refuse("TICK_ARRAY_POOL_MISMATCH", "orca");
  const spacing = BigInt(tickSpacing ?? 1n);
  if (spacing <= 0n || startTickIndex % (spacing * BigInt(ORCA_TICK_ARRAY_SIZE)) !== 0n) refuse("TICK_ARRAY_MISALIGNED", "orca");
  const ticks = [];
  for (let i = 0; i < ORCA_TICK_ARRAY_SIZE; i++) {
    const o = 12 + i * ORCA_TICK_BYTES;
    const initialized = data[o];
    if (initialized > 1) refuse("ACCOUNT_DATA_INVALID", "orca tick initialized flag");
    if (initialized === 1) {
      ticks.push({ tickIndex: startTickIndex + BigInt(i) * spacing, liquidityNet: r.i128(o + 1), liquidityGross: r.u128(o + 17) });
    }
  }
  return { whirlpool: pool, startTickIndex, ticks };
}

// -----------------------------------------------------------------------------
// Raydium CLMM
// -----------------------------------------------------------------------------

export const RAYDIUM_POOL_ACCOUNT_LENGTH = 1544;
export const RAYDIUM_AMM_CONFIG_ACCOUNT_LENGTH = 117;
export const RAYDIUM_TICK_ARRAY_ACCOUNT_LENGTH = 10240;
const RAYDIUM_TICK_BYTES = 168;
export const RAYDIUM_STATUS_SWAP_DISABLED_BIT = 1n << 4n;

export function decodeRaydiumPoolState(account) {
  const data = accountBytes(account, { owner: RAYDIUM_CLMM_PROGRAM_ID, exactLength: RAYDIUM_POOL_ACCOUNT_LENGTH, what: "raydium pool" });
  checkDiscriminator(data, DISCRIMINATORS.raydiumPoolState, "raydium pool");
  const r = reader(data);
  const out = {
    ammConfig: r.pk(9),
    tokenMint0: r.pk(73),
    tokenMint1: r.pk(105),
    tokenVault0: r.pk(137),
    tokenVault1: r.pk(169),
    mintDecimals0: r.u8(233),
    mintDecimals1: r.u8(234),
    tickSpacing: r.u16(235),
    liquidity: r.u128(237),
    sqrtPriceX64: r.u128(253),
    tickCurrent: r.i32(269),
    status: r.u8(389),
    openTime: r.u64(1080),
  };
  if (out.tickSpacing === 0n || out.sqrtPriceX64 === 0n) refuse("UNINITIALIZED_ACCOUNT", "raydium pool");
  assertCurrentTick(out.tickCurrent, "raydium tickCurrent");
  if (out.status & RAYDIUM_STATUS_SWAP_DISABLED_BIT) refuse("POOL_SWAP_DISABLED", "raydium status");
  return out;
}

export function decodeRaydiumAmmConfig(account) {
  const data = accountBytes(account, { owner: RAYDIUM_CLMM_PROGRAM_ID, exactLength: RAYDIUM_AMM_CONFIG_ACCOUNT_LENGTH, what: "raydium ammConfig" });
  checkDiscriminator(data, DISCRIMINATORS.raydiumAmmConfig, "raydium ammConfig");
  const r = reader(data);
  const out = { index: r.u16(9), protocolFeeRate: r.u32(43), tradeFeeRate: r.u32(47), tickSpacing: r.u16(51), fundFeeRate: r.u32(53) };
  if (out.tradeFeeRate >= CLMM_FEE_DENOM) refuse("INVALID_FEE", "raydium tradeFeeRate");
  return out;
}

export function decodeRaydiumTickArray(account, { pool, tickSpacing } = {}) {
  const data = accountBytes(account, { owner: RAYDIUM_CLMM_PROGRAM_ID, exactLength: RAYDIUM_TICK_ARRAY_ACCOUNT_LENGTH, what: "raydium tickArray" });
  checkDiscriminator(data, DISCRIMINATORS.raydiumTickArray, "raydium tickArray");
  const r = reader(data);
  const poolId = r.pk(8);
  if (pool !== undefined && poolId !== pool) refuse("TICK_ARRAY_POOL_MISMATCH", "raydium");
  const startTickIndex = r.i32(40);
  const spacing = BigInt(tickSpacing ?? 1n);
  if (spacing <= 0n || startTickIndex % (spacing * BigInt(RAYDIUM_TICK_ARRAY_SIZE)) !== 0n) refuse("TICK_ARRAY_MISALIGNED", "raydium");
  const ticks = [];
  for (let i = 0; i < RAYDIUM_TICK_ARRAY_SIZE; i++) {
    const o = 44 + i * RAYDIUM_TICK_BYTES;
    const liquidityGross = r.u128(o + 20);
    if (liquidityGross === 0n) continue;
    const tickIndex = r.i32(o);
    if (tickIndex !== startTickIndex + BigInt(i) * spacing) refuse("TICK_ARRAY_INCONSISTENT", "raydium tick index");
    ticks.push({ tickIndex, liquidityNet: r.i128(o + 4), liquidityGross });
  }
  return { pool: poolId, startTickIndex, ticks };
}

// -----------------------------------------------------------------------------
// Meteora DLMM
// -----------------------------------------------------------------------------

export const LB_PAIR_ACCOUNT_LENGTH = 904;
export const BIN_ARRAY_ACCOUNT_LENGTH = 10136;
const DLMM_BIN_BYTES = 144;

export function decodeLbPair(account) {
  const data = accountBytes(account, { owner: METEORA_DLMM_PROGRAM_ID, exactLength: LB_PAIR_ACCOUNT_LENGTH, what: "lbPair" });
  checkDiscriminator(data, DISCRIMINATORS.lbPair, "lbPair");
  const r = reader(data);
  const out = {
    parameters: {
      baseFactor: r.u16(8),
      filterPeriod: r.u16(10),
      decayPeriod: r.u16(12),
      reductionFactor: r.u16(14),
      variableFeeControl: r.u32(16),
      maxVolatilityAccumulator: r.u32(20),
      minBinId: r.i32(24),
      maxBinId: r.i32(28),
      protocolShare: r.u16(32),
      baseFeePowerFactor: r.u8(34),
    },
    vParameters: {
      volatilityAccumulator: r.u32(40),
      volatilityReference: r.u32(44),
      indexReference: r.i32(48),
      lastUpdateTimestamp: r.i64(56),
    },
    pairType: r.u8(75),
    activeId: r.i32(76),
    binStep: r.u16(80),
    status: r.u8(82),
    activationType: r.u8(86),
    tokenXMint: r.pk(88),
    tokenYMint: r.pk(120),
    reserveX: r.pk(152),
    reserveY: r.pk(184),
    activationPoint: r.u64(816),
    tokenMintXProgramFlag: r.u8(880),
    tokenMintYProgramFlag: r.u8(881),
  };
  if (out.binStep === 0n) refuse("UNINITIALIZED_ACCOUNT", "lbPair binStep is 0");
  if (out.binStep > DLMM_MAX_BIN_STEP) refuse("INVALID_BIN_STEP", "lbPair binStep > 10,000");
  if (out.activeId < -DLMM_MAX_ABS_BIN_ID || out.activeId > DLMM_MAX_ABS_BIN_ID) refuse("BIN_ID_OUT_OF_RANGE", "lbPair activeId");
  if (out.status !== 0n) refuse("POOL_DISABLED", "lbPair status");
  if (out.activationType > 1n) refuse("ACCOUNT_DATA_INVALID", "lbPair activationType");
  if (out.parameters.baseFeePowerFactor > DLMM_MAX_BASE_FEE_POWER) refuse("INVALID_FEE", "lbPair baseFeePowerFactor > 9");
  if (out.parameters.reductionFactor > BPS) refuse("INVALID_FEE", "lbPair reductionFactor");
  if (out.activeId < out.parameters.minBinId || out.activeId > out.parameters.maxBinId) refuse("ACCOUNT_DATA_INVALID", "lbPair activeId");
  // Token-2022 mints may carry transfer fees / hooks the kernel views do not model: refuse rather than misprice.
  if (out.tokenMintXProgramFlag !== 0n || out.tokenMintYProgramFlag !== 0n) refuse("TOKEN_2022_UNSUPPORTED", "lbPair");
  return out;
}

export function decodeBinArray(account, { lbPair } = {}) {
  const data = accountBytes(account, { owner: METEORA_DLMM_PROGRAM_ID, exactLength: BIN_ARRAY_ACCOUNT_LENGTH, what: "binArray" });
  checkDiscriminator(data, DISCRIMINATORS.binArray, "binArray");
  const r = reader(data);
  const index = r.i64(8);
  const pair = r.pk(24);
  if (lbPair !== undefined && pair !== lbPair) refuse("BIN_ARRAY_POOL_MISMATCH");
  const bins = [];
  for (let i = 0n; i < DLMM_BINS_PER_ARRAY; i++) {
    const o = 56 + Number(i) * DLMM_BIN_BYTES;
    bins.push({ binId: index * DLMM_BINS_PER_ARRAY + i, reserveX: r.u64(o), reserveY: r.u64(o + 8), storedPriceX64: r.u128(o + 16) });
  }
  return { lbPair: pair, index, bins };
}

// -----------------------------------------------------------------------------
// SPL stake pool (Borsh, variable length) and fair value
// -----------------------------------------------------------------------------

function borshCursor(data) {
  let o = 0;
  const need = (n) => {
    if (o + n > data.length) refuse("ACCOUNT_LENGTH_MISMATCH", "stake pool truncated");
  };
  const c = {
    u8() {
      need(1);
      return BigInt(data[o++]);
    },
    u64() {
      need(8);
      const v = data.readBigUInt64LE(o);
      o += 8;
      return v;
    },
    i64() {
      need(8);
      const v = data.readBigInt64LE(o);
      o += 8;
      return v;
    },
    pk() {
      need(32);
      const v = base58Encode(data.subarray(o, o + 32));
      o += 32;
      return v;
    },
    optionPk() {
      const tag = c.u8();
      if (tag === 0n) return null;
      if (tag !== 1n) refuse("ACCOUNT_DATA_INVALID", "stake pool option tag");
      return c.pk();
    },
    fee() {
      const denominator = c.u64();
      const numerator = c.u64();
      if (denominator !== 0n && numerator > denominator) refuse("INVALID_FEE", "stake pool fee above 100 %");
      return { numerator, denominator };
    },
    futureFee() {
      const tag = c.u8();
      if (tag === 0n) return null;
      if (tag !== 1n && tag !== 2n) refuse("ACCOUNT_DATA_INVALID", "stake pool FutureEpoch tag");
      return { phase: tag === 1n ? "one" : "two", fee: c.fee() };
    },
    get offset() {
      return o;
    },
  };
  return c;
}

export function decodeStakePool(account) {
  const data = accountBytes(account, { owner: STAKE_POOL_PROGRAM_IDS, minLength: 346, what: "stakePool" });
  const c = borshCursor(data);
  if (c.u8() !== 1n) refuse("WRONG_ACCOUNT_TYPE", "stakePool account_type != StakePool");
  const out = {
    manager: c.pk(),
    staker: c.pk(),
    stakeDepositAuthority: c.pk(),
    stakeWithdrawBumpSeed: c.u8(),
    validatorList: c.pk(),
    reserveStake: c.pk(),
    poolMint: c.pk(),
    managerFeeAccount: c.pk(),
    tokenProgramId: c.pk(),
    totalLamports: c.u64(),
    poolTokenSupply: c.u64(),
    lastUpdateEpoch: c.u64(),
    lockup: { unixTimestamp: c.i64(), epoch: c.u64(), custodian: c.pk() },
    epochFee: c.fee(),
    nextEpochFee: c.futureFee(),
    preferredDepositValidatorVoteAddress: c.optionPk(),
    preferredWithdrawValidatorVoteAddress: c.optionPk(),
    stakeDepositFee: c.fee(),
    stakeWithdrawalFee: c.fee(),
    nextStakeWithdrawalFee: c.futureFee(),
    stakeReferralFee: c.u8(),
    solDepositAuthority: c.optionPk(),
    solDepositFee: c.fee(),
    solReferralFee: c.u8(),
    solWithdrawAuthority: c.optionPk(),
    solWithdrawalFee: c.fee(),
    nextSolWithdrawalFee: c.futureFee(),
    lastEpochPoolTokenSupply: c.u64(),
    lastEpochTotalLamports: c.u64(),
  };
  if (out.tokenProgramId !== SPL_TOKEN_PROGRAM_ID) refuse("TOKEN_2022_UNSUPPORTED", "stake pool mint program");
  if (out.poolTokenSupply === 0n || out.totalLamports === 0n) refuse("UNINITIALIZED_ACCOUNT", "stake pool is empty");
  return out;
}

/** Exact ceiling in basis points of a stake-pool `Fee` (denominator 0 = no fee, as on chain). */
export function stakePoolFeeBpsCeil(fee) {
  if (!fee || fee.denominator === 0n || fee.numerator === 0n) return 0n;
  return ceilDivPos(fee.numerator * BPS, fee.denominator);
}

/** Fair value of one LST in lamports, WAD (1e18) and 1e9 (`navSolPerLst`) scaled, both floored (the redemption rate). */
export function stakePoolFairValue(pool) {
  return {
    fairLamportsPerLstWad: (pool.totalLamports * WAD) / pool.poolTokenSupply,
    navSolPerLst: (pool.totalLamports * RATE_SCALE) / pool.poolTokenSupply,
  };
}

// -----------------------------------------------------------------------------
// Kamino KLend Reserve
// -----------------------------------------------------------------------------

export const KLEND_RESERVE_ACCOUNT_LENGTH = 8624;
const KLEND_CONFIG_OFFSET = 4856;

export function decodeKlendReserve(account) {
  const data = accountBytes(account, { owner: KLEND_PROGRAM_ID, exactLength: KLEND_RESERVE_ACCOUNT_LENGTH, what: "klend reserve" });
  checkDiscriminator(data, DISCRIMINATORS.klendReserve, "klend reserve");
  const r = reader(data);
  const out = {
    version: r.u64(8),
    lastUpdateSlot: r.u64(16),
    lastUpdateStale: r.u8(24),
    lendingMarket: r.pk(32),
    liquidity: {
      mintPubkey: r.pk(128),
      supplyVault: r.pk(160),
      feeVault: r.pk(192),
      availableAmount: r.u64(224),
      borrowedAmountSf: r.u128(232),
      mintDecimals: r.u64(272),
      tokenProgram: r.pk(408),
    },
    config: {
      status: r.u8(KLEND_CONFIG_OFFSET),
      fees: { borrowFeeSf: r.u64(KLEND_CONFIG_OFFSET + 40), flashLoanFeeSf: r.u64(KLEND_CONFIG_OFFSET + 48) },
    },
  };
  if (out.lendingMarket === base58Encode(Buffer.alloc(32))) refuse("UNINITIALIZED_ACCOUNT", "klend reserve has no market");
  return out;
}

/** Exact ceil(flashLoanFeeSf * 10,000 / 2^60), or null when flash loans are disabled (u64::MAX sentinel). */
export function flashLoanFeeBpsCeil(flashLoanFeeSf) {
  const sf = toStrictBigInt(flashLoanFeeSf, "flashLoanFeeSf", { min: 0n, max: KAMINO_U64_MAX });
  if (sf === KAMINO_FLASH_LOANS_DISABLED_SF) return null;
  return ceilDivPos(sf * BPS, KAMINO_FRACTION_ONE);
}

// -----------------------------------------------------------------------------
// SPL token accounts and the Clock sysvar
// -----------------------------------------------------------------------------

export function decodeTokenAccount(account) {
  const data = accountBytes(account, {
    owner: new Set([SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID]),
    minLength: 165,
    what: "token account",
  });
  if (String(account.owner) === SPL_TOKEN_PROGRAM_ID && data.length !== 165) refuse("ACCOUNT_LENGTH_MISMATCH", "token account");
  const r = reader(data);
  const state = data[108];
  if (state === 0) refuse("UNINITIALIZED_ACCOUNT", "token account");
  if (state > 2) refuse("ACCOUNT_DATA_INVALID", "token account state");
  return { mint: r.pk(0), owner: r.pk(32), amount: r.u64(64), frozen: state === 2, tokenProgram: String(account.owner) };
}

export function decodeClock(account) {
  const data = accountBytes(account, { owner: SYSVAR_PROGRAM_ID, exactLength: 40, what: "clock" });
  const r = reader(data);
  return { slot: r.u64(0), epochStartTimestamp: r.i64(8), epoch: r.u64(16), leaderScheduleEpoch: r.u64(24), unixTimestamp: r.i64(32) };
}

// -----------------------------------------------------------------------------
// Kernel views (exact-input WSOL -> LST `buy`, LST -> WSOL `sell`)
// -----------------------------------------------------------------------------

/** Start ticks of the arrays around `tickCurrent` (offsets -radius..+radius), clamped to the valid tick range. */
export function tickArrayStarts(tickCurrent, tickSpacing, arraySize, radius) {
  const span = BigInt(tickSpacing) * BigInt(arraySize);
  const current = floorDiv(BigInt(tickCurrent), span) * span;
  const starts = [];
  for (let k = -radius; k <= radius; k++) {
    const s = current + BigInt(k) * span;
    if (s + span <= BigInt(CLMM_MIN_TICK) || s > BigInt(CLMM_MAX_TICK)) continue;
    starts.push(s);
  }
  return { current, span, starts };
}

export function binArrayIndexes(activeId, radius) {
  const current = floorDiv(BigInt(activeId), DLMM_BINS_PER_ARRAY);
  const out = [];
  for (let k = -radius; k <= radius; k++) out.push(current + BigInt(k));
  return { current, indexes: out };
}

const clampTick = (t) => (t < BigInt(CLMM_MIN_TICK) ? BigInt(CLMM_MIN_TICK) : t > BigInt(CLMM_MAX_TICK) ? BigInt(CLMM_MAX_TICK) : t);

/**
 * CLMM view in one direction. `arrays` maps array start -> decoded tick list (or null when missing). Coverage runs from the
 * array holding the current tick through contiguous present arrays; the limit price is the far edge of that coverage.
 */
export function buildClmmView({ sqrtPriceX64, liquidity, tickCurrent, feePpm, aToB, arrays, current, span }) {
  assertCurrentTick(tickCurrent);
  if (!arrays.has(current) || arrays.get(current) === null) return { view: null, reason: "CURRENT_TICK_ARRAY_MISSING" };
  let edge = current;
  const step = aToB ? -span : span;
  while (arrays.get(edge + step)) edge += step;
  const boundTick = clampTick(aToB ? edge : edge + span);
  const limit = sqrtPriceX64FromTick(boundTick);
  if (aToB ? limit >= sqrtPriceX64 : limit <= sqrtPriceX64) return { view: null, reason: "NO_ROOM_IN_DIRECTION" };
  const ticks = [];
  for (const [start, list] of arrays) {
    if (!list) continue;
    if (aToB ? start < edge || start > current : start < current || start > edge) continue;
    for (const t of list) {
      if (aToB ? t.tickIndex > tickCurrent || t.tickIndex < boundTick : t.tickIndex <= tickCurrent || t.tickIndex >= boundTick) continue;
      ticks.push(t);
    }
  }
  ticks.sort((a, b) => (aToB ? (a.tickIndex > b.tickIndex ? -1 : 1) : a.tickIndex < b.tickIndex ? -1 : 1));
  const viewTicks = [];
  for (const t of ticks) {
    let p = sqrtPriceX64FromTick(t.tickIndex);
    // First-principles tick prices may sit one Q64 unit off the program's own: keep them in the swap's direction.
    if (aToB && p > sqrtPriceX64) p = sqrtPriceX64;
    if (!aToB && p <= sqrtPriceX64) p = sqrtPriceX64 + 1n;
    const prev = viewTicks.length ? BigInt(viewTicks[viewTicks.length - 1].sqrtPriceX64) : null;
    if (prev !== null && (aToB ? p >= prev : p <= prev)) return { view: null, reason: "TICK_PRICE_ORDER" };
    viewTicks.push({ sqrtPriceX64: p, liquidityNet: t.liquidityNet });
  }
  if (viewTicks.length > 1_024) return { view: null, reason: "TOO_MANY_TICKS" };
  return {
    view: { sqrtPriceX64, liquidity, ticks: viewTicks, aToB, feePpm, sqrtPriceLimitX64: limit },
    coverageTick: boundTick,
    reason: "OK",
  };
}

/** DLMM view in one direction: the active bin, then bins of contiguous present arrays in the swap's direction. */
export function buildDlmmView({ pair, binArrays, clockUnixTs, swapForY }) {
  const { current } = binArrayIndexes(pair.activeId, 0);
  if (!binArrays.get(current)) return { view: null, reason: "ACTIVE_BIN_ARRAY_MISSING" };
  const step = swapForY ? -1n : 1n;
  const bins = [];
  let reason = "OK";
  walk: for (let idx = current; binArrays.get(idx); idx += step) {
    const list = [...binArrays.get(idx).bins];
    if (swapForY) list.reverse();
    for (const b of list) {
      if (swapForY ? b.binId > pair.activeId : b.binId < pair.activeId) continue;
      if (b.binId < pair.parameters.minBinId || b.binId > pair.parameters.maxBinId) break walk;
      // Coverage ends where a bin id or its price leaves the kernel's range (1 <= priceX64 <= u128::MAX): never emit a bin
      // the exact kernel would refuse.
      if (b.binId < -DLMM_MAX_ABS_BIN_ID || b.binId > DLMM_MAX_ABS_BIN_ID) {
        reason = "BIN_RANGE_END";
        break walk;
      }
      let priceX64 = b.storedPriceX64;
      if (priceX64 === 0n) {
        try {
          priceX64 = dlmmPriceX64FromBinId(b.binId, pair.binStep);
        } catch {
          reason = "BIN_RANGE_END";
          break walk;
        }
      }
      if (!isKernelBinPrice(priceX64)) {
        reason = "BIN_RANGE_END";
        break walk;
      }
      const prev = bins.length ? bins[bins.length - 1] : null;
      if (prev && (swapForY ? priceX64 >= prev.priceX64 : priceX64 <= prev.priceX64)) return { view: null, reason: "BIN_PRICE_ORDER" };
      bins.push({ binId: b.binId, priceX64, reserveX: b.reserveX, reserveY: b.reserveY });
      if (bins.length >= 1_024) break walk;
    }
  }
  if (!bins.length) return { view: null, reason: "NO_BINS" };
  if (clockUnixTs < pair.vParameters.lastUpdateTimestamp) return { view: null, reason: "CLOCK_BEFORE_POOL_UPDATE" };
  const p = pair.parameters;
  const v = pair.vParameters;
  return {
    view: {
      activeId: pair.activeId,
      binStep: pair.binStep,
      bins,
      swapForY,
      clockUnixTs,
      baseFactor: p.baseFactor,
      filterPeriod: p.filterPeriod,
      decayPeriod: p.decayPeriod,
      reductionFactor: p.reductionFactor,
      variableFeeControl: p.variableFeeControl,
      maxVolatilityAccumulator: p.maxVolatilityAccumulator,
      volatilityAccumulator: v.volatilityAccumulator,
      volatilityReference: v.volatilityReference,
      indexReference: v.indexReference,
      lastUpdateTimestamp: v.lastUpdateTimestamp,
      baseFeePowerFactor: p.baseFeePowerFactor,
    },
    reason,
  };
}

/** Current DLMM total fee rate (1e9 precision) from the stored volatility accumulator (telemetry only). */
export function dlmmFeeRate(pair) {
  const p = pair.parameters;
  const va = pair.vParameters.volatilityAccumulator;
  const variable = p.variableFeeControl > 0n ? ceilDivPos(p.variableFeeControl * (va * pair.binStep) ** 2n, DLMM_VARIABLE_FEE_SCALE) : 0n;
  const base = p.baseFactor * pair.binStep * 10n * 10n ** p.baseFeePowerFactor;
  return base + variable > DLMM_MAX_FEE_RATE ? DLMM_MAX_FEE_RATE : base + variable;
}

/** WAD-scaled SOL per LST at a CLMM mid (raw units; both mints 9 decimals). */
export function clmmMidSolPerLstWad(sqrtPriceX64, wsolIsA) {
  const p2 = sqrtPriceX64 * sqrtPriceX64; // price(B per A) * 2^128
  return wsolIsA ? (WAD << 128n) / p2 : (p2 * WAD) >> 128n;
}
export function dlmmMidSolPerLstWad(priceX64, wsolIsX) {
  return wsolIsX ? (WAD << 64n) / priceX64 : (priceX64 * WAD) >> 64n;
}

const signedBps = (num, den) => floorDiv(num * BPS, den);

// -----------------------------------------------------------------------------
// Configuration
// -----------------------------------------------------------------------------

function blockedDeep(value, depth = 0) {
  if (depth > 6) return false;
  if (typeof value === "string") return isBlockedProtocol(value) || isDriftLst(value);
  if (Array.isArray(value)) return value.some((v) => blockedDeep(v, depth + 1));
  if (value && typeof value === "object") return Object.entries(value).some(([k, v]) => isBlockedProtocol(k) || isDriftLst(k) || blockedDeep(v, depth + 1));
  return false;
}

/**
 * Validates a writer config (all before any network I/O):
 *   { kaminoWsolReserve: { address, referralFeeBps? },
 *     lsts: [{ lstSymbol, stakePool: { address }, sanctum?: { venue?, unstakeFeeBp?, mintFeeBp? },
 *              pools: [{ dexVenue, address, computeUnits?, arrayRadius? }] }],
 *     maxSlotSpread?, maxSlotLag?, commitment? }
 */
export function normalizeWriterConfig(cfg) {
  if (!cfg || typeof cfg !== "object") refuse("CONFIG_INVALID", "config must be an object");
  if (blockedDeep(cfg)) refuse("BLOCKED_PROTOCOL_DRIFT", "config names Drift");
  const kr = cfg.kaminoWsolReserve;
  if (!kr || typeof kr !== "object") refuse("CONFIG_INVALID", "kaminoWsolReserve.address is required");
  const reserve = {
    address: assertPubkey(kr.address, "kaminoWsolReserve.address"),
    referralFeeBps: toStrictBigInt(kr.referralFeeBps ?? 0n, "referralFeeBps", { min: 0n, max: BPS }),
  };
  if (!Array.isArray(cfg.lsts) || !cfg.lsts.length || cfg.lsts.length > MAX_SNAPSHOT_LSTS) {
    refuse("CONFIG_INVALID", `lsts must hold 1..${MAX_SNAPSHOT_LSTS} entries`);
  }
  const seen = new Set();
  const lsts = cfg.lsts.map((e, i) => {
    const symbol = String(e?.lstSymbol ?? "");
    if (isDriftLst(symbol)) refuse("BLOCKED_PROTOCOL_DRIFT", `lsts[${i}] is Drift's dSOL (Hard Line 5)`);
    const meta = Object.hasOwn(SUPPORTED_LSTS, symbol) ? SUPPORTED_LSTS[symbol] : null;
    if (!meta) refuse("UNSUPPORTED_LST", `lsts[${i}]`);
    if (isDriftLst(meta.mint)) refuse("BLOCKED_PROTOCOL_DRIFT", `lsts[${i}] mint is Drift's dSOL (Hard Line 5)`);
    if (meta.decimals !== 9) refuse("UNSUPPORTED_LST", `lsts[${i}] decimals`);
    if (seen.has(symbol)) refuse("CONFIG_INVALID", `duplicate lst ${symbol}`);
    seen.add(symbol);
    const s = e.sanctum ?? {};
    const venue = String(s.venue ?? "sanctum_infinity").trim().toLowerCase();
    if (venue !== "sanctum_infinity" && venue !== "sanctum_reserve") refuse("CONFIG_INVALID", `lsts[${i}].sanctum.venue`);
    if (!Array.isArray(e.pools) || e.pools.length > MAX_SNAPSHOT_POOLS_PER_LST) refuse("CONFIG_INVALID", `lsts[${i}].pools`);
    const poolAddrs = new Set();
    const pools = e.pools.map((p, j) => {
      const venueId = String(p?.dexVenue ?? "").trim().toLowerCase();
      // Own keys only: `VENUE_KINDS["constructor"]` / `["__proto__"]` are truthy on a plain lookup and would pass as a venue.
      if (!Object.hasOwn(VENUE_KINDS, venueId) || !Object.hasOwn(VERIFIED_CLMM_VENUES, venueId) || !Object.hasOwn(VENUE_PROGRAM_IDS, venueId)) {
        refuse("UNSUPPORTED_VENUE", `lsts[${i}].pools[${j}]`);
      }
      const address = assertPubkey(p.address, `lsts[${i}].pools[${j}].address`);
      if (poolAddrs.has(address)) refuse("CONFIG_INVALID", `duplicate pool ${address}`);
      poolAddrs.add(address);
      const radius = Number(p.arrayRadius ?? DEFAULT_ARRAY_RADIUS);
      if (!Number.isSafeInteger(radius) || radius < 0 || radius > MAX_ARRAY_RADIUS) refuse("CONFIG_INVALID", "arrayRadius");
      return {
        dexVenue: venueId,
        kind: VENUE_KINDS[venueId],
        programId: VENUE_PROGRAM_IDS[venueId],
        address,
        arrayRadius: radius,
        computeUnits: p.computeUnits === undefined ? null : toStrictBigInt(p.computeUnits, "computeUnits", { min: 1n, max: 1_400_000n }),
      };
    });
    return {
      lstSymbol: symbol,
      lstMint: meta.mint,
      stakePool: { address: assertPubkey(e?.stakePool?.address, `lsts[${i}].stakePool.address`) },
      sanctum: {
        venue,
        unstakeFeeBp: toStrictBigInt(s.unstakeFeeBp ?? 0n, "unstakeFeeBp", { min: 0n, max: MAX_SNAPSHOT_FEE_BP }),
        mintFeeBp: toStrictBigInt(s.mintFeeBp ?? 0n, "mintFeeBp", { min: 0n, max: MAX_SNAPSHOT_FEE_BP }),
      },
      pools,
    };
  });
  const commitment = String(cfg.commitment ?? "confirmed");
  if (commitment !== "confirmed" && commitment !== "finalized" && commitment !== "processed") refuse("CONFIG_INVALID", "commitment");
  return Object.freeze({
    reserve,
    lsts,
    commitment,
    maxSlotSpread: toStrictBigInt(cfg.maxSlotSpread ?? DEFAULT_MAX_SLOT_SPREAD, "maxSlotSpread", { min: 0n, max: 150n }),
    maxSlotLag: toStrictBigInt(cfg.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG, "maxSlotLag", { min: 0n, max: 150n }),
  });
}

// -----------------------------------------------------------------------------
// Read-only JSON-RPC
// -----------------------------------------------------------------------------

export const SNAPSHOT_READ_ONLY_RPC_METHODS = Object.freeze(new Set(["getMultipleAccounts", "getSlot", "getEpochInfo"]));

/** Throws BEFORE any network I/O for every method outside the 3-method read-only allowlist. */
export function assertSnapshotRpcMethod(method) {
  if (typeof method !== "string" || !SNAPSHOT_READ_ONLY_RPC_METHODS.has(method)) {
    refuse("READ_ONLY_RPC_VIOLATION", `method ${String(method).slice(0, 40)} is not in the snapshot allowlist`);
  }
  return method;
}

function parseRpcUrl(raw) {
  let u;
  try {
    u = new URL(String(raw).trim());
  } catch {
    return refuse("CONFIG_INVALID", "an RPC URL is malformed");
  }
  const local = u.hostname === "localhost" || u.hostname === "127.0.0.1" || u.hostname === "[::1]";
  if (u.protocol !== "https:" && !(u.protocol === "http:" && local)) refuse("CONFIG_INVALID", "RPC URLs must be https (http only on localhost)");
  return u.toString();
}

/**
 * Minimal read-only JSON-RPC client. Every call is allowlisted before `fetch`. `call` tries every URL in order; `providers`
 * (W69) has one `{ provider, call }` per distinct provider (keepers_evm rpcProviderKey), failing over only inside it, so
 * fetchLivePoolSnapshot can read each provider independently and compare them.
 */
export function createSnapshotRpcClient({ rpcUrls, fetchImpl = globalThis.fetch, timeoutMs = 4_000 } = {}) {
  const urls = (Array.isArray(rpcUrls) ? rpcUrls : String(rpcUrls ?? "").split(","))
    .map((s) => String(s).trim())
    .filter(Boolean)
    .map(parseRpcUrl);
  if (!urls.length) refuse("CONFIG_INVALID", "at least one RPC URL is required");
  if (typeof fetchImpl !== "function") refuse("CONFIG_INVALID", "fetch implementation is required");
  let id = 0;
  async function callUrls(list, method, params = []) {
    assertSnapshotRpcMethod(method);
    const errors = [];
    for (const url of list) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const res = await fetchImpl(url, {
          method: "POST",
          headers: { "content-type": "application/json", accept: "application/json" },
          body: JSON.stringify({ jsonrpc: "2.0", id: ++id, method, params }),
          signal: controller.signal,
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const json = await res.json();
        if (!json || typeof json !== "object") throw new Error("malformed JSON-RPC response");
        if (json.error) throw new Error(`RPC error ${json.error.code ?? "?"}: ${json.error.message ?? ""}`);
        return json.result;
      } catch (err) {
        errors.push(errText(err, 120));
      } finally {
        clearTimeout(timer);
      }
    }
    return refuse("RPC_FAILED", `${method}: ${errors.join(" | ")}`);
  }
  const providers = groupSolRpcProviders(urls).map((g) =>
    Object.freeze({ provider: g.provider, call: (method, params) => callUrls(g.indices.map((i) => urls[i]), method, params) }),
  );
  return Object.freeze({ providers: Object.freeze(providers), call: (method, params) => callUrls(urls, method, params) });
}

function wrapRpc(rpc) {
  if (!rpc || typeof rpc.call !== "function") refuse("CONFIG_INVALID", "an rpc client with call() is required");
  return async (method, params) => {
    assertSnapshotRpcMethod(method);
    return rpc.call(method, params);
  };
}

const BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

function decodeRpcAccount(value, address) {
  if (value === null) return null;
  if (!value || typeof value !== "object" || !Array.isArray(value.data) || value.data[1] !== "base64") {
    refuse("RPC_MALFORMED", `account ${address}`);
  }
  if (typeof value.data[0] !== "string") refuse("RPC_MALFORMED", `account ${address} data is not a string`);
  const b64 = value.data[0];
  if (b64.length > Math.ceil(MAX_ACCOUNT_BYTES / 3) * 4) refuse("ACCOUNT_TOO_LARGE", address);
  if (b64.length % 4 !== 0 || !BASE64_RE.test(b64)) refuse("RPC_MALFORMED", `account ${address} data is not strict base64`);
  const owner = String(value.owner ?? "");
  if (owner === DRIFT_PROGRAM_ID || isBlockedProtocol(owner)) refuse("BLOCKED_PROTOCOL_DRIFT", `account ${address} is Drift-owned`);
  return { address, owner, data: Buffer.from(b64, "base64"), executable: value.executable === true };
}

/** Chunked `getMultipleAccounts` (<= 100 per call). Returns `{ accounts: Map(address -> account|null), slots: bigint[] }`. */
export async function getAccountsChunked(call, addresses, { commitment = "confirmed", minContextSlot = null } = {}) {
  const unique = [...new Set(addresses)];
  for (const a of unique) assertPubkey(a, "account address");
  const accounts = new Map();
  const slots = [];
  for (let i = 0; i < unique.length; i += MAX_ACCOUNTS_PER_CALL) {
    const keys = unique.slice(i, i + MAX_ACCOUNTS_PER_CALL);
    const opts = { encoding: "base64", commitment };
    if (minContextSlot !== null) {
      const m = BigInt(minContextSlot);
      if (m < 0n || m > BigInt(Number.MAX_SAFE_INTEGER)) refuse("RPC_MALFORMED", "minContextSlot beyond a safe integer");
      opts.minContextSlot = Number(m);
    }
    const res = await call("getMultipleAccounts", [keys, opts]);
    const slot = toStrictBigInt(res?.context?.slot, "context.slot", { min: 1n });
    if (!Array.isArray(res?.value) || res.value.length !== keys.length) refuse("RPC_MALFORMED", "getMultipleAccounts value length");
    keys.forEach((k, j) => accounts.set(k, decodeRpcAccount(res.value[j], k)));
    slots.push(slot);
  }
  return { accounts, slots };
}

// -----------------------------------------------------------------------------
// Snapshot build (pure: decoded accounts in, document out)
// -----------------------------------------------------------------------------

const venueMints = (venue, d) =>
  venue === "orca_whirlpool"
    ? { a: d.tokenMintA, b: d.tokenMintB, vaultA: d.tokenVaultA, vaultB: d.tokenVaultB }
    : venue === "raydium_clmm"
      ? { a: d.tokenMint0, b: d.tokenMint1, vaultA: d.tokenVault0, vaultB: d.tokenVault1 }
      : { a: d.tokenXMint, b: d.tokenYMint, vaultA: d.reserveX, vaultB: d.reserveY };

/** Array addresses a decoded pool needs for its kernel views. */
export function poolArrayPlan(pool, decoded) {
  if (pool.dexVenue === "orca_whirlpool") {
    const { starts } = tickArrayStarts(decoded.tickCurrentIndex, decoded.tickSpacing, ORCA_TICK_ARRAY_SIZE, pool.arrayRadius);
    return starts.map((s) => ({ key: s, address: orcaTickArrayAddress(pool.address, s) }));
  }
  if (pool.dexVenue === "raydium_clmm") {
    const { starts } = tickArrayStarts(decoded.tickCurrent, decoded.tickSpacing, RAYDIUM_TICK_ARRAY_SIZE, pool.arrayRadius);
    return starts.map((s) => ({ key: s, address: raydiumTickArrayAddress(pool.address, s) }));
  }
  const { indexes } = binArrayIndexes(decoded.activeId, pool.arrayRadius);
  return indexes.map((i) => ({ key: i, address: meteoraBinArrayAddress(pool.address, i) }));
}

function decodePoolAccount(pool, account) {
  if (pool.dexVenue === "orca_whirlpool") return decodeWhirlpool(account);
  if (pool.dexVenue === "raydium_clmm") return decodeRaydiumPoolState(account);
  return decodeLbPair(account);
}

/**
 * Builds the `live_pool_snapshot.v1` document from one consistent account set. Pool-level problems become `rejections`
 * (that pool is left out); reserve, clock or stake-pool problems refuse the LST / the whole snapshot.
 */
export function buildLivePoolSnapshot({ config, accounts, accountSlots = new Map(), slot, slotSpread = 0n, observedAtMs, headSlot = null }) {
  const cfg = config;
  const get = (a) => accounts.get(a) ?? null;
  const slotOf = (a) => accountSlots.get(a) ?? slot;
  const clock = decodeClock(get(SYSVAR_CLOCK_ADDRESS));
  const rejections = [];

  const kr = decodeKlendReserve(get(cfg.reserve.address));
  if (kr.lendingMarket !== KAMINO_MAIN_MARKET) refuse("KLEND_MARKET_UNVERIFIED", "reserve is not on the Kamino Main Market");
  if (kr.liquidity.mintPubkey !== WSOL_MINT) refuse("KLEND_RESERVE_NOT_WSOL");
  if (kr.config.status !== 0n) refuse("KLEND_RESERVE_NOT_ACTIVE");
  if (kr.liquidity.mintDecimals !== 9n || kr.liquidity.tokenProgram !== SPL_TOKEN_PROGRAM_ID) {
    refuse("KLEND_RESERVE_TOKEN_MISMATCH", "WSOL reserve must be 9-decimal SPL Token");
  }
  const feeBps = flashLoanFeeBpsCeil(kr.config.fees.flashLoanFeeSf);
  const kaminoWsolReserve = {
    address: cfg.reserve.address,
    lendingMarket: kr.lendingMarket,
    liquidityMint: kr.liquidity.mintPubkey,
    availableLiquidityLamports: kr.liquidity.availableAmount,
    flashLoanFeeSf: kr.config.fees.flashLoanFeeSf,
    flashLoanFeeBps: feeBps,
    flashLoansEnabled: feeBps !== null,
    referralFeeBps: cfg.reserve.referralFeeBps,
    reserveLastUpdateSlot: kr.lastUpdateSlot,
    slot: slotOf(cfg.reserve.address),
  };

  const lsts = [];
  const direct = [];
  const dexToDex = [];
  for (const l of cfg.lsts) {
    let sp;
    let fair;
    try {
      if (isDriftLst(l.lstSymbol) || isDriftLst(l.lstMint)) refuse("BLOCKED_PROTOCOL_DRIFT", "dSOL (Hard Line 5)");
      sp = decodeStakePool(get(l.stakePool.address));
      if (isDriftLst(sp.poolMint)) refuse("BLOCKED_PROTOCOL_DRIFT", "stake pool mints dSOL (Hard Line 5)");
      if (sp.poolMint !== l.lstMint) refuse("STAKE_POOL_MINT_MISMATCH");
      if (sp.lastUpdateEpoch < clock.epoch) refuse("STAKE_POOL_NOT_UPDATED", `last ${sp.lastUpdateEpoch} < epoch ${clock.epoch}`);
      fair = stakePoolFairValue(sp);
      if (fair.fairLamportsPerLstWad < 1n || fair.navSolPerLst < 1n || fair.navSolPerLst > KAMINO_U64_MAX) {
        refuse("STAKE_POOL_FAIR_VALUE_OUT_OF_RANGE");
      }
    } catch (err) {
      if (err?.code === "BLOCKED_PROTOCOL_DRIFT") throw err;
      rejections.push({ reason: err?.code ?? "STAKE_POOL_INVALID", where: l.lstSymbol, detail: errText(err, 120) });
      continue;
    }
    const depositFeeBp = stakePoolFeeBpsCeil(sp.solDepositFee);
    const withdrawFeeBp = stakePoolFeeBpsCeil(sp.solWithdrawalFee);
    const unstakeFeeBp = l.sanctum.unstakeFeeBp > withdrawFeeBp ? l.sanctum.unstakeFeeBp : withdrawFeeBp;
    const mintFeeBp = l.sanctum.mintFeeBp > depositFeeBp ? l.sanctum.mintFeeBp : depositFeeBp;
    if (unstakeFeeBp > MAX_SNAPSHOT_FEE_BP || mintFeeBp > MAX_SNAPSHOT_FEE_BP) {
      rejections.push({ reason: "SANCTUM_FEE_ABOVE_BOUND", where: l.lstSymbol });
      continue;
    }
    const pools = [];
    for (const p of l.pools) {
      try {
        const d = decodePoolAccount(p, get(p.address));
        const m = venueMints(p.dexVenue, d);
        if (isDriftLst(m.a) || isDriftLst(m.b)) refuse("BLOCKED_PROTOCOL_DRIFT", "pool trades dSOL (Hard Line 5)");
        const poolSlots = [slotOf(p.address)];
        const wsolIsA = m.a === WSOL_MINT && m.b === l.lstMint;
        if (!wsolIsA && !(m.b === WSOL_MINT && m.a === l.lstMint)) refuse("POOL_MINT_MISMATCH");
        const vaults = {};
        for (const [side, addr, mint] of [["a", m.vaultA, m.a], ["b", m.vaultB, m.b]]) {
          const acc = get(addr);
          if (!acc) refuse("VAULT_MISSING", side);
          const tok = decodeTokenAccount(acc);
          if (tok.tokenProgram !== SPL_TOKEN_PROGRAM_ID) refuse("TOKEN_2022_UNSUPPORTED", `vault ${side}`);
          if (tok.mint !== mint) refuse("VAULT_MINT_MISMATCH", side);
          poolSlots.push(slotOf(addr));
          if (tok.frozen) refuse("VAULT_FROZEN", side);
          vaults[side] = { address: addr, amount: tok.amount };
        }
        const plan = poolArrayPlan(p, d);
        let buy;
        let sell;
        let feePpm;
        let midSolPerLstWad;
        if (p.kind === "clmm") {
          const isOrca = p.dexVenue === "orca_whirlpool";
          if (!isOrca) {
            if (d.mintDecimals0 !== 9n || d.mintDecimals1 !== 9n) refuse("MINT_DECIMALS_MISMATCH");
            if (clock.unixTimestamp < d.openTime) refuse("POOL_NOT_ACTIVATED", "raydium openTime");
            const cfgAcc = decodeRaydiumAmmConfig(get(d.ammConfig));
            if (cfgAcc.tickSpacing !== d.tickSpacing) refuse("AMM_CONFIG_MISMATCH");
            poolSlots.push(slotOf(d.ammConfig));
            feePpm = cfgAcc.tradeFeeRate;
          } else {
            feePpm = d.feeRate;
          }
          const spacing = d.tickSpacing;
          const tickCurrent = isOrca ? d.tickCurrentIndex : d.tickCurrent;
          const sqrtPriceX64 = isOrca ? d.sqrtPrice : d.sqrtPriceX64;
          const lo = sqrtPriceX64FromTick(assertCurrentTick(tickCurrent));
          const hi = sqrtPriceX64FromTick(clampTick(tickCurrent + 1n));
          // The pool's sqrt price must sit in [tick, tick + 1) (one Q64 unit of slack for first-principles rounding).
          if (sqrtPriceX64 + 1n < lo || sqrtPriceX64 > hi + 1n) refuse("SQRT_PRICE_TICK_INCONSISTENT");
          const size = isOrca ? ORCA_TICK_ARRAY_SIZE : RAYDIUM_TICK_ARRAY_SIZE;
          const { current, span } = tickArrayStarts(tickCurrent, spacing, size, 0);
          const arrays = new Map();
          for (const { key, address } of plan) {
            const acc = get(address);
            if (!acc) {
              arrays.set(key, null);
              continue;
            }
            const ta = isOrca
              ? decodeOrcaTickArray(acc, { whirlpool: p.address, tickSpacing: spacing })
              : decodeRaydiumTickArray(acc, { pool: p.address, tickSpacing: spacing });
            if (ta.startTickIndex !== key) refuse("TICK_ARRAY_MISALIGNED", "start index");
            arrays.set(key, ta.ticks);
            poolSlots.push(slotOf(address));
          }
          const common = { sqrtPriceX64, liquidity: d.liquidity, tickCurrent, feePpm, arrays, current, span };
          // buy = WSOL in: a -> b when WSOL is token A / 0.
          buy = buildClmmView({ ...common, aToB: wsolIsA });
          sell = buildClmmView({ ...common, aToB: !wsolIsA });
          midSolPerLstWad = clmmMidSolPerLstWad(sqrtPriceX64, wsolIsA);
        } else {
          const binArrays = new Map();
          for (const { key, address } of plan) {
            const acc = get(address);
            binArrays.set(key, acc ? decodeBinArray(acc, { lbPair: p.address }) : null);
            if (acc && binArrays.get(key).index !== key) refuse("BIN_ARRAY_MISALIGNED");
            if (acc) poolSlots.push(slotOf(address));
          }
          if (d.activationType === 0n ? BigInt(slot) < d.activationPoint : clock.unixTimestamp < d.activationPoint) {
            refuse("POOL_NOT_ACTIVATED");
          }
          buy = buildDlmmView({ pair: d, binArrays, clockUnixTs: clock.unixTimestamp, swapForY: wsolIsA });
          sell = buildDlmmView({ pair: d, binArrays, clockUnixTs: clock.unixTimestamp, swapForY: !wsolIsA });
          const active = binArrays.get(binArrayIndexes(d.activeId, 0).current)?.bins.find((b) => b.binId === d.activeId);
          if (!active) refuse("ACTIVE_BIN_ARRAY_MISSING");
          const priceX64 = active.storedPriceX64 > 0n ? active.storedPriceX64 : dlmmPriceX64FromBinId(d.activeId, d.binStep);
          if (!isKernelBinPrice(priceX64)) refuse("BIN_PRICE_OUT_OF_RANGE", "active bin");
          midSolPerLstWad = dlmmMidSolPerLstWad(priceX64, wsolIsA);
          feePpm = ceilDivPos(dlmmFeeRate(d) * CLMM_FEE_DENOM, DLMM_FEE_PRECISION);
        }
        if (!buy.view && !sell.view) refuse("NO_KERNEL_VIEW", `${buy.reason}/${sell.reason}`);
        // A zero mid would divide by zero in the spread telemetry below: reject this pool only.
        if (midSolPerLstWad < 1n) refuse("MID_PRICE_OUT_OF_RANGE");
        const feeBpCeil = ceilDivPos(feePpm, 100n);
        const entry = {
          dexVenue: p.dexVenue,
          kind: p.kind,
          address: p.address,
          programId: p.programId,
          slot: poolSlots.reduce((x, y) => (y < x ? y : x)),
          wsolIsTokenA: wsolIsA,
          feePpm,
          feeBpCeil,
          midSolPerLstWad,
          vaults,
          coverage: { buy: buy.reason, sell: sell.reason },
        };
        if (p.computeUnits !== null) entry.computeUnits = p.computeUnits;
        if (buy.view) entry.buy = buy.view;
        if (sell.view) entry.sell = sell.view;
        pools.push(entry);
        const spreadBps = signedBps(midSolPerLstWad - fair.fairLamportsPerLstWad, fair.fairLamportsPerLstWad);
        direct.push({
          lstSymbol: l.lstSymbol,
          dexVenue: p.dexVenue,
          address: p.address,
          dexMidSolPerLstWad: midSolPerLstWad,
          fairLamportsPerLstWad: fair.fairLamportsPerLstWad,
          spreadBps,
          // Buy on the DEX below fair value, redeem through Sanctum / premium: mint at fair, sell on the DEX.
          discountNetBps: -spreadBps - feeBpCeil - unstakeFeeBp,
          premiumNetBps: spreadBps - feeBpCeil - mintFeeBp,
        });
      } catch (err) {
        if (err?.code === "BLOCKED_PROTOCOL_DRIFT") throw err;
        rejections.push({ reason: err?.code ?? "POOL_INVALID", where: `${l.lstSymbol}/${p.dexVenue}/${p.address}`, detail: errText(err, 120) });
      }
    }
    for (const a of pools) {
      for (const b of pools) {
        if (a === b) continue;
        const gross = signedBps(b.midSolPerLstWad - a.midSolPerLstWad, a.midSolPerLstWad);
        dexToDex.push({
          lstSymbol: l.lstSymbol,
          buyVenue: a.dexVenue,
          buyPool: a.address,
          sellVenue: b.dexVenue,
          sellPool: b.address,
          grossBps: gross,
          netBps: gross - a.feeBpCeil - b.feeBpCeil,
        });
      }
    }
    lsts.push({
      lstSymbol: l.lstSymbol,
      lstMint: l.lstMint,
      fairLamportsPerLstWad: fair.fairLamportsPerLstWad,
      stakePool: {
        address: l.stakePool.address,
        programId: String(get(l.stakePool.address).owner),
        totalLamports: sp.totalLamports,
        poolTokenSupply: sp.poolTokenSupply,
        lastUpdateEpoch: sp.lastUpdateEpoch,
        solDepositFeeBpCeil: depositFeeBp,
        solWithdrawalFeeBpCeil: withdrawFeeBp,
        epochFee: sp.epochFee,
      },
      sanctum: {
        venue: l.sanctum.venue,
        navSolPerLst: fair.navSolPerLst,
        unstakeFeeBp,
        mintFeeBp,
        slot: slotOf(l.stakePool.address),
      },
      pools,
    });
  }
  lsts.sort((a, b) => (a.lstSymbol < b.lstSymbol ? -1 : a.lstSymbol > b.lstSymbol ? 1 : 0));
  return {
    schema: POOL_SNAPSHOT_SCHEMA,
    writerSchema: SNAPSHOT_WRITER_SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    asOfMs: observedAtMs,
    observedAtMs,
    slot,
    slotSpread,
    headSlot,
    clock: { slot: clock.slot, epoch: clock.epoch, unixTimestamp: clock.unixTimestamp },
    kaminoWsolReserve,
    lsts,
    spreads: { direct, dexToDex },
    rejections,
  };
}

// -----------------------------------------------------------------------------
// Live fetch (read-only, single-slot consistent)
// -----------------------------------------------------------------------------

/**
 * One provider's view: phase A (pools), phase B (everything, pinned at or after phase A's slot) and that provider's head.
 * Refuses skew, staleness against its own head and a Clock outside its own chunk slots.
 */
async function fetchSnapshotView(call, cfg) {
  const commitment = cfg.commitment;
  const pools = cfg.lsts.flatMap((l) => l.pools);

  // Phase A: pools only (current tick / active bin -> array addresses).
  const phaseA = await getAccountsChunked(call, [SYSVAR_CLOCK_ADDRESS, ...pools.map((p) => p.address)], { commitment });
  const minSlotA = phaseA.slots.reduce((a, b) => (b < a ? b : a));
  const wanted = [SYSVAR_CLOCK_ADDRESS, cfg.reserve.address];
  for (const l of cfg.lsts) wanted.push(l.stakePool.address);
  for (const p of pools) {
    wanted.push(p.address);
    const acc = phaseA.accounts.get(p.address);
    if (!acc) continue;
    let d;
    try {
      d = decodePoolAccount(p, acc);
    } catch (err) {
      if (err?.code === "BLOCKED_PROTOCOL_DRIFT") throw err;
      continue; // rejected again (with its reason) in phase B
    }
    const m = venueMints(p.dexVenue, d);
    wanted.push(m.vaultA, m.vaultB);
    if (p.dexVenue === "raydium_clmm") wanted.push(d.ammConfig);
    for (const { address } of poolArrayPlan(p, d)) wanted.push(address);
  }

  // Phase B: everything, pinned at or after phase A's slot. Only phase B is decoded.
  const phaseB = await getAccountsChunked(call, wanted, { commitment, minContextSlot: minSlotA });
  const minSlot = phaseB.slots.reduce((a, b) => (b < a ? b : a));
  const maxSlot = phaseB.slots.reduce((a, b) => (b > a ? b : a));
  if (maxSlot - minSlot > cfg.maxSlotSpread) refuse("SNAPSHOT_SLOT_SKEW", `chunk slots ${minSlot}..${maxSlot}`);
  // minContextSlot pins phase B at or after phase A: an answer behind it is a lagging / lying node.
  if (minSlot < minSlotA) refuse("SNAPSHOT_SLOT_SKEW", `phase B slot ${minSlot} behind phase A ${minSlotA}`);
  const head = toStrictBigInt(await call("getSlot", [{ commitment }]), "head slot", { min: 1n });
  if (maxSlot > head) refuse("SNAPSHOT_SLOT_SKEW", `snapshot slot ${maxSlot} is ahead of head ${head}`);
  if (head - minSlot > cfg.maxSlotLag) refuse("SNAPSHOT_STALE", `head ${head} - snapshot ${minSlot} > ${cfg.maxSlotLag}`);
  const clock = phaseB.accounts.get(SYSVAR_CLOCK_ADDRESS);
  if (!clock) refuse("ACCOUNT_MISSING", "clock sysvar");
  const clockSlot = decodeClock(clock).slot;
  if (clockSlot < minSlot || clockSlot > maxSlot) refuse("SNAPSHOT_SLOT_SKEW", "clock sysvar outside the chunk slots");
  const ordered = [...new Set(wanted)];
  const accountSlots = new Map();
  ordered.forEach((a, i) => accountSlots.set(a, phaseB.slots[Math.floor(i / MAX_ACCOUNTS_PER_CALL)]));
  return { accounts: phaseB.accounts, accountSlots, ordered, minSlot, maxSlot, head };
}

/** Same account on two providers: both absent, or the same owner, executable flag and DECODED bytes (never the encoding). */
const sameAccount = (a, b) =>
  a === null || b === null ? a === b : a.owner === b.owner && a.executable === b.executable && a.data.equals(b.data);

/**
 * W69 #822 review fix 2: the Clock sysvars of the quorum views, as the KLend feed checks them (checkProviderClocks). Every
 * two views whose Clocks sit at the same slot (the Clock's own slot or its read's context slot) carry byte-identical Clocks,
 * in EVERY same-slot group, not only the lowest (round 3); against the lowest Clock, slot, epoch and unix time never go
 * back and time advances <= 1 s per slot (+1 s).
 */
function checkViewClocks(views) {
  const clocks = views.map((v) => {
    const acc = v.accounts.get(SYSVAR_CLOCK_ADDRESS);
    return { acc, c: decodeClock(acc), ctx: v.accountSlots.get(SYSVAR_CLOCK_ADDRESS) };
  });
  for (let i = 0; i < clocks.length; i++) {
    for (let j = i + 1; j < clocks.length; j++) {
      const [a, b] = [clocks[i], clocks[j]];
      if ((a.c.slot === b.c.slot || a.ctx === b.ctx) && !sameAccount(a.acc, b.acc)) {
        refuse("SNAPSHOT_PROVIDER_DISAGREEMENT", `different Clock sysvars at slot ${a.c.slot === b.c.slot ? a.c.slot : a.ctx}`);
      }
    }
  }
  const base = clocks.reduce((m, v) => (v.c.slot < m.c.slot ? v : m));
  for (const v of clocks) {
    if (v === base || v.c.slot === base.c.slot || v.ctx === base.ctx) continue; // same slot: byte-identical above
    const dSlot = v.c.slot - base.c.slot;
    const dTime = v.c.unixTimestamp - base.c.unixTimestamp;
    if (v.c.epoch < base.c.epoch || dTime < 0n || dTime > dSlot + 1n) {
      refuse("SNAPSHOT_PROVIDER_DISAGREEMENT", `Clock not monotonic between slots ${base.c.slot} / ${v.c.slot} (time +${dTime} s)`);
    }
  }
}

/**
 * W69 quorum: every distinct provider builds its own view in parallel. Views more than maxSlotLag behind the newest head
 * are dropped (SNAPSHOT_STALE below 2). The snapshot is the view at the LOWEST remaining slot, and every other view must
 * list the same accounts with identical bytes (the Clock excepted: it moves every slot and is checked by checkViewClocks), so an
 * honest provider one slot ahead confirms it whenever the priced state did not change in between. One answering provider
 * is never a quorum: a lie is refused by the hostile view's own code, a silence as SNAPSHOT_QUORUM_UNMET.
 */
async function quorumSnapshotView(providers, cfg) {
  if (providers.length < 2) refuse("SNAPSHOT_QUORUM_UNMET", `${providers.length} distinct snapshot RPC provider(s) configured`);
  const settled = await Promise.allSettled(providers.map((p) => fetchSnapshotView(wrapRpc(p), cfg)));
  const views = settled.filter((r) => r.status === "fulfilled").map((r) => r.value);
  if (views.length < 2) {
    const named = settled.find((r) => r.status === "rejected" && r.reason?.code !== "RPC_FAILED");
    if (named) throw named.reason;
    refuse("SNAPSHOT_QUORUM_UNMET", `${views.length} of ${providers.length} snapshot provider(s) answered`);
  }
  const head = views.reduce((m, v) => (v.head > m ? v.head : m), 0n);
  const fresh = views.filter((v) => head - v.minSlot <= cfg.maxSlotLag);
  if (fresh.length < 2) refuse("SNAPSHOT_STALE", `fewer than 2 provider views within ${cfg.maxSlotLag} slots of head ${head}`);
  const base = fresh.reduce((m, v) => (v.minSlot < m.minSlot ? v : m));
  const wanted = new Set(base.ordered);
  for (const v of fresh) {
    if (v === base) continue;
    if (v.ordered.length !== wanted.size || v.ordered.some((a) => !wanted.has(a))) {
      refuse("SNAPSHOT_PROVIDER_DISAGREEMENT", "providers derive different account sets from their pools");
    }
    for (const a of base.ordered) {
      if (a !== SYSVAR_CLOCK_ADDRESS && !sameAccount(base.accounts.get(a) ?? null, v.accounts.get(a) ?? null)) {
        refuse("SNAPSHOT_PROVIDER_DISAGREEMENT", `account ${a} differs between providers (slots ${base.minSlot} / ${v.minSlot})`);
      }
    }
  }
  checkViewClocks(fresh);
  return { ...base, head };
}

/**
 * Fetches and builds one snapshot. With `rpcUrls` (or an `rpc` exposing `providers`, as createSnapshotRpcClient does) every
 * distinct provider is read in parallel and the snapshot needs >= 2 of them to agree (quorumSnapshotView); the head is the
 * quorum's newest head. A bare `{ call(method, params) }` (fixtures) is read as one view. Throws `SnapshotRefusal` on skew,
 * staleness, disagreement, reserve / clock problems or Drift.
 */
export async function fetchLivePoolSnapshot({
  config,
  rpc = null,
  rpcUrls = null,
  fetchImpl = globalThis.fetch,
  nowMs = Date.now,
  maxChainAgeMs = DEFAULT_MAX_CHAIN_AGE_MS,
} = {}) {
  const cfg = config && Object.isFrozen(config) && config.reserve ? config : normalizeWriterConfig(config);
  const client = rpc ?? createSnapshotRpcClient({ rpcUrls, fetchImpl });
  const quorum = Array.isArray(client?.providers);
  const view = quorum ? await quorumSnapshotView(client.providers, cfg) : await fetchSnapshotView(wrapRpc(client), cfg);
  if (quorum) {
    // The chain's own time (the Clock read with the accounts) bounds the state's age: the PC time of the fetch alone would
    // re-stamp a lagging provider's old state as current.
    const chainMs = Number(decodeClock(view.accounts.get(SYSVAR_CLOCK_ADDRESS)).unixTimestamp) * 1_000;
    const ageMs = nowMs() - chainMs;
    if (!Number.isFinite(ageMs) || ageMs > maxChainAgeMs) refuse("SNAPSHOT_STALE", `chain time ${ageMs} ms behind the PC clock > ${maxChainAgeMs} ms`);
    if (-ageMs > maxChainAgeMs) refuse("SNAPSHOT_FUTURE_DATED", `chain time ${-ageMs} ms ahead of the PC clock`);
  }
  return buildLivePoolSnapshot({
    config: cfg,
    accounts: view.accounts,
    accountSlots: view.accountSlots,
    slot: view.minSlot,
    slotSpread: view.maxSlot - view.minSlot,
    observedAtMs: nowMs(),
    headSlot: view.head,
  });
}

// -----------------------------------------------------------------------------
// Serialisation and the crash-safe atomic writer
// -----------------------------------------------------------------------------

export function serializeSnapshot(doc) {
  if (!doc || typeof doc !== "object" || doc.schema !== POOL_SNAPSHOT_SCHEMA) refuse("SNAPSHOT_SCHEMA_MISMATCH");
  if (!Number.isSafeInteger(doc.asOfMs)) refuse("SNAPSHOT_SCHEMA_MISMATCH", "asOfMs");
  return `${JSON.stringify(doc, (_k, v) => (typeof v === "bigint" ? v.toString() : v))}\n`;
}

const O_NOFOLLOW = fs.constants.O_NOFOLLOW ?? 0;

/**
 * Refuses a symlink in any existing ancestor of `dir` before the writer creates anything under it. The first component below
 * the filesystem root is OS-managed and exempt (macOS links /var and /tmp into /private); everything deeper is checked.
 */
export function assertNoSymlinkAncestors(dir, fsImpl = fs) {
  const abs = path.resolve(dir);
  const root = path.parse(abs).root;
  const parts = abs.slice(root.length).split(path.sep).filter(Boolean);
  let cur = root;
  for (let i = 0; i < parts.length; i++) {
    cur = path.join(cur, parts[i]);
    const st = lstatOrNull(cur, fsImpl);
    if (!st) return; // the rest does not exist yet: mkdir creates real directories
    if (i === 0) continue;
    if (st.isSymbolicLink()) refuse("SNAPSHOT_PATH_UNSAFE", "an ancestor of the output directory is a symlink");
    if (!st.isDirectory()) refuse("SNAPSHOT_PATH_UNSAFE", "an ancestor of the output directory is not a directory");
  }
}

function lstatOrNull(p, fsImpl) {
  try {
    return fsImpl.lstatSync(p);
  } catch (err) {
    if (err?.code === "ENOENT") return null;
    throw err;
  }
}

/**
 * Atomic write: temp file in the target directory (O_CREAT | O_EXCL | O_NOFOLLOW, mode 0600) -> write -> fsync -> rename.
 * Refuses a symlinked or non-regular target. Readers see the previous document or the new one, never a torn file.
 */
export function writeLivePoolSnapshotAtomic(filePath, doc, { fsImpl = fs } = {}) {
  if (typeof filePath !== "string" || !filePath.trim()) refuse("CONFIG_INVALID", "an output file path is required");
  const target = path.resolve(filePath);
  const payload = serializeSnapshot(doc);
  const dir = path.dirname(target);
  assertNoSymlinkAncestors(dir, fsImpl);
  fsImpl.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const dirStat = lstatOrNull(dir, fsImpl);
  if (!dirStat || dirStat.isSymbolicLink() || !dirStat.isDirectory()) refuse("SNAPSHOT_PATH_UNSAFE", "output directory");
  const existing = lstatOrNull(target, fsImpl);
  if (existing && (existing.isSymbolicLink() || !existing.isFile())) refuse("SNAPSHOT_PATH_UNSAFE", "output is a symlink or not a file");
  const tmp = `${target}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`;
  let fd = null;
  try {
    fd = fsImpl.openSync(tmp, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | O_NOFOLLOW, 0o600);
    const bytes = Buffer.from(payload, "utf8");
    let off = 0;
    while (off < bytes.length) off += fsImpl.writeSync(fd, bytes, off, bytes.length - off);
    try {
      fsImpl.fchmodSync(fd, 0o600);
    } catch (err) {
      if (process.platform !== "win32") throw err; // only Windows may lack POSIX mode bits
    }
    fsImpl.fsyncSync(fd);
    fsImpl.closeSync(fd);
    fd = null;
    let lastErr = null;
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        const again = lstatOrNull(target, fsImpl);
        if (again && (again.isSymbolicLink() || !again.isFile())) refuse("SNAPSHOT_PATH_UNSAFE", "output became a symlink");
        fsImpl.renameSync(tmp, target);
        lastErr = null;
        break;
      } catch (err) {
        lastErr = err;
        if (!(err?.code === "EPERM" || err?.code === "EBUSY" || err?.code === "EACCES")) throw err;
        const until = Date.now() + 10 * (attempt + 1);
        while (Date.now() < until) {
          // bounded spin for a transient Windows indexer / AV lock
        }
      }
    }
    if (lastErr) throw lastErr;
    try {
      const dfd = fsImpl.openSync(dir, "r");
      try {
        fsImpl.fsyncSync(dfd);
      } finally {
        fsImpl.closeSync(dfd);
      }
    } catch {
      // Directory fsync is unsupported on Windows; the rename is still atomic there.
    }
    return { file: target, bytes: bytes.length, sha256: crypto.createHash("sha256").update(bytes).digest("hex") };
  } catch (err) {
    if (fd !== null) {
      try {
        fsImpl.closeSync(fd);
      } catch {
        // ignore
      }
    }
    try {
      fsImpl.unlinkSync(tmp);
    } catch {
      // ignore
    }
    throw err;
  }
}

/** Reads a written snapshot back (refuses symlinks and other schemas). Integers stay decimal strings, as the producer expects. */
export function readLivePoolSnapshotFile(filePath, { fsImpl = fs, maxBytes = 8 * 1024 * 1024 } = {}) {
  // Windows has no O_NOFOLLOW (0): the lstat refusal covers it there; on POSIX the open itself refuses a symlink (ELOOP).
  const pre = fsImpl.lstatSync(filePath);
  if (pre.isSymbolicLink()) refuse("SNAPSHOT_PATH_UNSAFE");
  let fd;
  try {
    fd = fsImpl.openSync(filePath, fs.constants.O_RDONLY | O_NOFOLLOW);
  } catch (err) {
    if (err?.code === "ELOOP") refuse("SNAPSHOT_PATH_UNSAFE");
    throw err;
  }
  let text;
  try {
    const st = fsImpl.fstatSync(fd);
    if (!st.isFile() || st.size > maxBytes) refuse("SNAPSHOT_PATH_UNSAFE");
    // POSIX: the opened file must be the one lstat saw (Windows reports differing ino values for lstat vs fstat).
    if (process.platform !== "win32" && (pre.ino !== st.ino || pre.dev !== st.dev)) {
      refuse("SNAPSHOT_PATH_UNSAFE", "file replaced between lstat and open");
    }
    const buf = Buffer.alloc(st.size);
    let off = 0;
    while (off < st.size) {
      const n = fsImpl.readSync(fd, buf, off, st.size - off, off);
      if (n === 0) break;
      off += n;
    }
    text = buf.subarray(0, off).toString("utf8");
  } finally {
    fsImpl.closeSync(fd);
  }
  const doc = JSON.parse(text);
  if (!doc || doc.schema !== POOL_SNAPSHOT_SCHEMA) refuse("SNAPSHOT_SCHEMA_MISMATCH");
  return doc;
}

// -----------------------------------------------------------------------------
// CLI: node sol_jito_bot/live_pool_snapshot_writer.mjs --config cfg.json --out snapshot.json [--once] [--interval-ms 400]
//        [--status FILE]
// Config / output default to SOL_JITO_SNAPSHOT_CONFIG / SOL_JITO_POOL_SNAPSHOT_FILE. RPC URLs come from
// SOL_JITO_SNAPSHOT_RPC_URLS (comma separated); they are never printed. W69: supervisable (deploy/fleet_supervisor.mjs
// `sol_snapshot_writer`): every loop iteration rewrites a status heartbeat (`--status`, else
// $APEX_FLEET_STATE_DIR/writer_status.json) with `heartbeat_ms`, the last good slot and the failure streak; SIGINT / SIGTERM
// end the loop (exit 0). A failed fetch writes NO snapshot: the old file ages past the reader's max age
// (`POOL_SNAPSHOT_STALE`), so a consumer never prices a stale document as fresh.
// -----------------------------------------------------------------------------

export const WRITER_STATUS_SCHEMA = "apex.sol_jito_bot.live_pool_snapshot_writer.status.v1";
// Same rule as the supervisor's sidecar env: this read-only process refuses to run with an arming flag that is not "0"
// or with a signing key in its env (it never needs either; their presence means the env scoping is wrong).
const ARMED_ENV_RE = /(?:^|_)ARMED$/i;
// W69 r2: a key-file PATH is refused too (SOL_RELAY_KEYFILE, *_KEY_PATH, *_SIGNER_FILE, *_WALLET_PATH), as in the supervisor.
const KEY_ENV_RE = /PRIVATE_?KEY|KEY_?PAIR|MNEMONIC|SEED_?PHRASE|SECRET_?KEY|SIGN(?:ER|ING)_?KEY|KEY_?(?:FILE|PATH)|(?:SIGNER|SIGNING|WALLET)_(?:FILE|PATH)/i;

export function assertWriterEnvReadOnly(env = process.env) {
  for (const [k, v] of Object.entries(env ?? {})) {
    if (v === undefined || v === null) continue;
    const val = String(v).trim();
    if (ARMED_ENV_RE.test(k) && val !== "" && val !== "0") refuse("ENV_NOT_READ_ONLY", `${k} must be unset or 0 for the read-only writer`);
    if (KEY_ENV_RE.test(k) && val !== "") refuse("ENV_NOT_READ_ONLY", `${k}: the read-only writer never receives a signing key`);
  }
}

export function parseWriterArgs(argv) {
  const out = { once: false, intervalMs: 400, config: null, out: null, status: null };
  const value = (i, flag) => {
    const v = argv[i];
    if (v === undefined || String(v).startsWith("--")) refuse("CONFIG_INVALID", `${flag} requires a value`);
    return String(v);
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === "--once") out.once = true;
    else if (a === "--config") out.config = value(++i, a);
    else if (a === "--out") out.out = value(++i, a);
    else if (a === "--status") out.status = value(++i, a);
    else if (a === "--interval-ms") out.intervalMs = Number.parseInt(value(++i, a), 10);
    else refuse("CONFIG_INVALID", `unknown argument ${String(a).slice(0, 40)}`);
  }
  if (!Number.isSafeInteger(out.intervalMs) || out.intervalMs < 100 || out.intervalMs > 60_000) refuse("CONFIG_INVALID", "--interval-ms");
  return out;
}

function writeStatusAtomic(file, status) {
  const tmp = `${file}.${process.pid}.tmp`;
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  fs.writeFileSync(tmp, `${JSON.stringify(status)}\n`, { mode: 0o600 });
  fs.renameSync(tmp, file);
}

/**
 * Runs the writer loop. `deps` (tests): `rpc`, `nowFn`, `sleep`, `signals` (an EventEmitter standing in for process),
 * `stdout`, `maxIterations`. Resolves to the exit code: 0 (stopped / --once ok), 1 (--once failed), 2 (refused config / env).
 */
export async function runSnapshotWriter(argv = process.argv.slice(2), env = process.env, deps = {}) {
  const stdout = deps.stdout ?? process.stdout;
  const nowFn = deps.nowFn ?? Date.now;
  const sleep = deps.sleep ?? ((ms, signal) => new Promise((r) => {
    const t = setTimeout(r, ms);
    signal?.addEventListener("abort", () => { clearTimeout(t); r(); }, { once: true });
  }));
  let args;
  let config;
  let rpc;
  let outFile;
  let statusFile;
  try {
    assertWriterEnvReadOnly(env);
    args = parseWriterArgs(argv);
    const configPath = args.config ?? env.SOL_JITO_SNAPSHOT_CONFIG;
    outFile = args.out ?? env.SOL_JITO_POOL_SNAPSHOT_FILE;
    if (!configPath || !outFile) refuse("CONFIG_INVALID", "--config and --out (or SOL_JITO_SNAPSHOT_CONFIG / SOL_JITO_POOL_SNAPSHOT_FILE) are required");
    config = normalizeWriterConfig(JSON.parse(fs.readFileSync(configPath, "utf8")));
    rpc = deps.rpc ?? createSnapshotRpcClient({ rpcUrls: env.SOL_JITO_SNAPSHOT_RPC_URLS });
    statusFile = args.status ?? (env.APEX_FLEET_STATE_DIR ? path.join(String(env.APEX_FLEET_STATE_DIR), "writer_status.json") : null);
  } catch (err) {
    stdout.write(`${JSON.stringify({ ok: false, code: err?.code ?? "CONFIG_INVALID", detail: errText(err, 200) })}\n`);
    return 2;
  }
  const stop = new AbortController();
  const signals = deps.signals ?? (args.once ? null : process);
  const onSignal = () => stop.abort();
  for (const sig of ["SIGINT", "SIGTERM"]) signals?.once?.(sig, onSignal);
  const status = { schema: WRITER_STATUS_SCHEMA, heartbeat_ms: null, pid: process.pid, iterations: 0, ok: 0, failures: 0,
    consecutiveFailures: 0, lastOkMs: null, lastSlot: null, lastCode: null, liveBroadcastCapable: false };
  let code = 0;
  try {
    for (let i = 0; !stop.signal.aborted && (deps.maxIterations === undefined || i < deps.maxIterations); i++) {
      const started = nowFn();
      status.iterations += 1;
      try {
        const doc = await fetchLivePoolSnapshot({ config, rpc, nowMs: nowFn });
        const w = writeLivePoolSnapshotAtomic(outFile, doc);
        Object.assign(status, { ok: status.ok + 1, consecutiveFailures: 0, lastOkMs: nowFn(), lastSlot: String(doc.slot), lastCode: "OK" });
        stdout.write(`${JSON.stringify({ ok: true, slot: String(doc.slot), lsts: doc.lsts.length, rejections: doc.rejections.length, bytes: w.bytes })}\n`);
      } catch (err) {
        const errCode = SNAPSHOT_REASON_CODE_RE.test(String(err?.code ?? "")) ? String(err.code) : "ERROR";
        Object.assign(status, { failures: status.failures + 1, consecutiveFailures: status.consecutiveFailures + 1, lastCode: errCode });
        stdout.write(`${JSON.stringify({ ok: false, code: errCode, detail: errText(err, 200) })}\n`);
        if (args.once) code = 1;
      }
      status.heartbeat_ms = nowFn();
      if (statusFile) {
        try {
          writeStatusAtomic(statusFile, status);
        } catch {
          /* the supervisor's deadman sees a missing heartbeat; the loop keeps writing snapshots */
        }
      }
      if (args.once) break;
      await sleep(Math.max(0, args.intervalMs - (nowFn() - started)), stop.signal);
    }
  } finally {
    for (const sig of ["SIGINT", "SIGTERM"]) signals?.removeListener?.(sig, onSignal);
  }
  return code;
}

const SNAPSHOT_REASON_CODE_RE = /^[A-Z][A-Z0-9_]{1,63}$/;

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  runSnapshotWriter().then(
    (code) => process.exit(code ?? 0),
    (err) => {
      process.stderr.write(`${errText(err, 200)}\n`);
      process.exit(2);
    },
  );
}
