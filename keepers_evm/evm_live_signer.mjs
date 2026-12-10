/**
 * APEX Wave 58 PR-B8 (Lane B) — zero-dependency EVM live signer, private-builder broadcaster and OMS safety layer
 * shared by the five Stage 1 EVM bots (keepers_evm, evm_hidden_edges_bot, univ4_fluid_bot, oracle_rebase_bot,
 * stablecoin_depeg_bot). Pure Node 22 ESM; the only imports are node: built-ins (node:crypto supplies HMAC-SHA256
 * for RFC 6979). No node_modules, no ethers.
 *
 *   - Keccak-256 exactly as Ethereum uses it (original Keccak pad10*1 with the 0x01 domain byte — NOT NIST SHA3-256,
 *     which pads with 0x06): keccak256("") = c5d24601...5d85a470.
 *   - secp256k1 ECDSA over BigInt Jacobian coordinates: RFC 6979 deterministic nonces (HMAC-SHA256), mandatory low-s
 *     (s <= n/2, flipping yParity), yParity in {0, 1}, public-key recovery, and EIP-55 addresses from
 *     keccak256(uncompressed 64-byte key)[12:]. Every signature is checked to recover to the signer before it can
 *     leave the process. W68 fast path: fixed-base comb tables, GLV + Strauss recovery, one ecrecover-equivalent
 *     check per signature (see the secp256k1 section).
 *   - RLP and EIP-1559 type-2 transactions: the signing hash is keccak256(0x02 || rlp([chainId, nonce,
 *     maxPriorityFeePerGas, maxFeePerGas, gasLimit, to, value, data, accessList])) and the transaction hash
 *     keccak256(raw) is known BEFORE anything is sent.
 *   - EIP-191 personal_sign and the Flashbots `X-Flashbots-Signature: <address>:<sig of keccak256(body)>` header.
 *   - Submission: eth_sendBundle / eth_sendPrivateTransaction / eth_sendPrivateRawTransaction to configured private
 *     builders; eth_sendRawTransaction only to endpoints explicitly configured as a chain's sequencer, or to the
 *     public mempool only with an explicit per-chain opt-in. Endpoints must be https:// (plain http:// only to a
 *     loopback host) and may never carry user:pass@; every URL that reaches a log or a status file is redacted.
 *   - OMS safety (mirrors mev_bot/v3): the key is read from a file or the environment and lives only inside a closure
 *     (never logged, serialized, or shown by util.inspect); eth_call simulation, gas caps and profit checks run before
 *     signing; a durable pre-send journal (fsync + atomic rename + read-back) keyed by the deterministic transaction
 *     hash is written BEFORE the first byte is broadcast and is reconciled on start and every tick by lookup
 *     (receipt / transaction / nonce) — never by a blind resend; an exclusive OS signer lock per (chainId, address)
 *     (atomic hard link + `.reap` dead-holder cleanup, shared with mev_bot/v3); fail-closed GLOBAL_HALT, mev_bot HALT
 *     and bot HALT probes (any stat error other than ENOENT counts as halted); and live operator gas telemetry
 *     (`gas_balance_base_units` + `gasObservedAtMs`, present only while fresh) for deploy/fleet_supervisor.mjs.
 *
 * Nothing in this module arms anything: a session exists only after a bot's own `*_LIVE_ARMED=1` preflight passed.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { inspect } from "node:util";

import { PROFIT_SWEPT_SIGNATURE, REALIZED_PROFIT_SCHEMA, createRealizedProfitLedger, realizedProfitPath } from "./realized_profit.mjs";

export const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(MODULE_DIR, "..");
export const EVM_LIVE_SIGNER_SCHEMA = "APEX_EVM_LIVE_SIGNER_V1";
export const PENDING_TX_SCHEMA = "APEX_EVM_LIVE_PENDING_TX_V1";
export const DEFAULT_SIGNER_LOCK_DIR = path.join(REPO_ROOT, "state", "paper");
export const DEFAULT_TELEMETRY_MAX_AGE_MS = 30_000;
/** W68 round 7: default bound on the age of the head block executeOne signs against (STALE_HEAD beyond it). */
export const DEFAULT_MAX_HEAD_AGE_MS = 30_000;
/** W68 round 8 (P1-2): a signer head stamped more than this far ahead of the PC clock is refused (the scanners' bound). */
export const MAX_HEAD_AHEAD_MS = 30_000n;
/**
 * W69 #824 round 3 (quorum >= 2 only): when a signer provider's head is up to HEAD_CATCH_UP_MAX_BLOCKS below the plan's
 * floor (HEAD_BEHIND_PLAN), the endpoints with no usable head are read again, in parallel, every HEAD_CATCH_UP_POLL_MS,
 * for at most HEAD_CATCH_UP_MS per chain per executePlans cycle (deps.headCatchUpMs, 0 = off). Then the refusal stands.
 */
export const HEAD_CATCH_UP_MS = 300;
export const HEAD_CATCH_UP_POLL_MS = 25;
export const HEAD_CATCH_UP_MAX_BLOCKS = 2n;
/** W68 round 9 (P1-2b): a read endpoint's eth_chainId proof expires after this long (re-checked off the hot path). */
export const DEFAULT_CHAIN_VERIFY_TTL_MS = 30_000;
/** W68 round 9 (P1-1c): at most this many same-nonce transactions a nonce mark remembers (the newest are kept). */
export const NONCE_MARK_MAX_CANDIDATES = 8;
export const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
export const MAX_UINT256 = (1n << 256n) - 1n;
export const GWEI = 1_000_000_000n;
export const WEI_PER_ETH = 10n ** 18n;

const lc = (s) => String(s ?? "").toLowerCase();
const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const HEX_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const HEX_QTY_RE = /^0x[0-9a-fA-F]{1,64}$/;

/** A typed failure: `code` is a stable machine code; the message never carries key material or a raw URL. */
export class LiveSignerError extends Error {
  constructor(code, message = code) {
    super(`${code}: ${message}`.slice(0, 400));
    this.name = "LiveSignerError";
    this.code = code;
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Bytes / hex helpers
// ---------------------------------------------------------------------------------------------------------------
export function hexToBytes(hex) {
  if (typeof hex !== "string" || !HEX_RE.test(hex)) throw new LiveSignerError("BAD_HEX", "expected 0x-prefixed even-length hex");
  return Uint8Array.from(Buffer.from(hex.slice(2), "hex"));
}

export function bytesToHex(bytes) {
  return `0x${Buffer.from(bytes).toString("hex")}`;
}

export function concatBytes(...parts) {
  return Uint8Array.from(Buffer.concat(parts.map((p) => Buffer.from(p))));
}

export function utf8Bytes(s) {
  return Uint8Array.from(Buffer.from(String(s), "utf8"));
}

/** Big-endian bytes of a non-negative BigInt: minimal (0 -> empty) or left-padded to `len`. */
export function bigintToBytes(n, len = null) {
  if (typeof n !== "bigint" || n < 0n) throw new LiveSignerError("BAD_INTEGER", "expected a non-negative BigInt");
  let hex = n === 0n ? "" : n.toString(16);
  if (hex.length % 2) hex = `0${hex}`;
  if (len !== null) {
    if (hex.length > len * 2) throw new LiveSignerError("INTEGER_OVERFLOW", `value does not fit in ${len} bytes`);
    hex = hex.padStart(len * 2, "0");
  }
  return Uint8Array.from(Buffer.from(hex, "hex"));
}

export function bytesToBigInt(bytes) {
  return bytes.length === 0 ? 0n : BigInt(`0x${Buffer.from(bytes).toString("hex")}`);
}

export function toQuantity(n) {
  const v = typeof n === "bigint" ? n : BigInt(n);
  if (v < 0n) throw new LiveSignerError("BAD_INTEGER", "negative quantity");
  return `0x${v.toString(16)}`;
}

export function parseQuantity(v, what = "quantity") {
  if (typeof v === "string" && HEX_QTY_RE.test(v)) return BigInt(v);
  if (typeof v === "string" && v === "0x0") return 0n;
  throw new LiveSignerError("MALFORMED_QUANTITY", `${what} is not a hex quantity`);
}

/** A masked address for status files and logs (house style: never a full address in a viewer-visible document). */
export function maskAddress(a) {
  const s = lc(a);
  return ADDRESS_RE.test(s) ? `${s.slice(0, 6)}…${s.slice(-4)}` : "0x?";
}

// ---------------------------------------------------------------------------------------------------------------
// Keccak-256 (Ethereum): keccak-f[1600] on 25 64-bit lanes held as (lo, hi) uint32 pairs, rate 136, pad 0x01..0x80
// ---------------------------------------------------------------------------------------------------------------
const KECCAK_RC = [
  "0000000000000001", "0000000000008082", "800000000000808a", "8000000080008000", "000000000000808b", "0000000080000001",
  "8000000080008081", "8000000000008009", "000000000000008a", "0000000000000088", "0000000080008009", "000000008000000a",
  "000000008000808b", "800000000000008b", "8000000000008089", "8000000000008003", "8000000000008002", "8000000000000080",
  "000000000000800a", "800000008000000a", "8000000080008081", "8000000000008080", "0000000080000001", "8000000080008008",
];
const RC_HI = Uint32Array.from(KECCAK_RC, (h) => parseInt(h.slice(0, 8), 16));
const RC_LO = Uint32Array.from(KECCAK_RC, (h) => parseInt(h.slice(8), 16));
// rho rotation offsets, lane index x + 5y
const KECCAK_ROT = [0, 1, 62, 28, 27, 36, 44, 6, 55, 20, 3, 10, 43, 25, 39, 41, 45, 15, 21, 8, 18, 2, 61, 56, 14];
const KECCAK_RATE = 136;

function keccakF1600(sLo, sHi) {
  const cLo = new Uint32Array(5);
  const cHi = new Uint32Array(5);
  const bLo = new Uint32Array(25);
  const bHi = new Uint32Array(25);
  for (let round = 0; round < 24; round++) {
    // theta
    for (let x = 0; x < 5; x++) {
      cLo[x] = sLo[x] ^ sLo[x + 5] ^ sLo[x + 10] ^ sLo[x + 15] ^ sLo[x + 20];
      cHi[x] = sHi[x] ^ sHi[x + 5] ^ sHi[x + 10] ^ sHi[x + 15] ^ sHi[x + 20];
    }
    for (let x = 0; x < 5; x++) {
      const nLo = cLo[(x + 1) % 5];
      const nHi = cHi[(x + 1) % 5];
      const dLo = cLo[(x + 4) % 5] ^ ((nLo << 1) | (nHi >>> 31));
      const dHi = cHi[(x + 4) % 5] ^ ((nHi << 1) | (nLo >>> 31));
      for (let y = 0; y < 25; y += 5) {
        sLo[x + y] ^= dLo;
        sHi[x + y] ^= dHi;
      }
    }
    // rho + pi: B[y, 2x + 3y] = rot(A[x, y], r[x, y])
    for (let x = 0; x < 5; x++) {
      for (let y = 0; y < 5; y++) {
        const i = x + 5 * y;
        const n = KECCAK_ROT[i];
        const lo = sLo[i];
        const hi = sHi[i];
        let rLo;
        let rHi;
        if (n === 0) {
          rLo = lo;
          rHi = hi;
        } else if (n < 32) {
          rLo = (lo << n) | (hi >>> (32 - n));
          rHi = (hi << n) | (lo >>> (32 - n));
        } else if (n === 32) {
          rLo = hi;
          rHi = lo;
        } else {
          const m = n - 32;
          rLo = (hi << m) | (lo >>> (32 - m));
          rHi = (lo << m) | (hi >>> (32 - m));
        }
        const j = y + 5 * ((2 * x + 3 * y) % 5);
        bLo[j] = rLo;
        bHi[j] = rHi;
      }
    }
    // chi
    for (let y = 0; y < 25; y += 5) {
      for (let x = 0; x < 5; x++) {
        sLo[x + y] = bLo[x + y] ^ (~bLo[((x + 1) % 5) + y] & bLo[((x + 2) % 5) + y]);
        sHi[x + y] = bHi[x + y] ^ (~bHi[((x + 1) % 5) + y] & bHi[((x + 2) % 5) + y]);
      }
    }
    // iota
    sLo[0] ^= RC_LO[round];
    sHi[0] ^= RC_HI[round];
  }
}

function keccakAbsorbBlock(sLo, sHi, block, off) {
  for (let k = 0; k < KECCAK_RATE; k++) {
    const lane = k >> 3;
    const b = k & 7;
    if (b < 4) sLo[lane] ^= block[off + k] << (8 * b);
    else sHi[lane] ^= block[off + k] << (8 * (b - 4));
  }
}

/** keccak256(bytes) -> 32-byte Uint8Array (Ethereum Keccak, domain byte 0x01). */
export function keccak256(input) {
  const data = typeof input === "string" ? hexToBytes(input) : input;
  if (!(data instanceof Uint8Array)) throw new LiveSignerError("BAD_INPUT", "keccak256 takes a Uint8Array or 0x hex");
  const sLo = new Uint32Array(25);
  const sHi = new Uint32Array(25);
  const full = data.length - (data.length % KECCAK_RATE);
  for (let off = 0; off < full; off += KECCAK_RATE) {
    keccakAbsorbBlock(sLo, sHi, data, off);
    keccakF1600(sLo, sHi);
  }
  const last = new Uint8Array(KECCAK_RATE);
  last.set(data.subarray(full));
  last[data.length - full] ^= 0x01;
  last[KECCAK_RATE - 1] ^= 0x80;
  keccakAbsorbBlock(sLo, sHi, last, 0);
  keccakF1600(sLo, sHi);
  const out = new Uint8Array(32);
  for (let lane = 0; lane < 4; lane++) {
    for (let b = 0; b < 4; b++) {
      out[lane * 8 + b] = (sLo[lane] >>> (8 * b)) & 0xff;
      out[lane * 8 + 4 + b] = (sHi[lane] >>> (8 * b)) & 0xff;
    }
  }
  return out;
}

export function keccak256Hex(input) {
  return bytesToHex(keccak256(input));
}

/** The 4-byte selector of a canonical Solidity signature, e.g. "transfer(address,uint256)" -> 0xa9059cbb. */
export function functionSelector(signature) {
  return bytesToHex(keccak256(utf8Bytes(signature)).subarray(0, 4));
}

// ---------------------------------------------------------------------------------------------------------------
// Addresses (EIP-55)
// ---------------------------------------------------------------------------------------------------------------
export function toChecksumAddress(address) {
  if (typeof address !== "string" || !ADDRESS_RE.test(address)) throw new LiveSignerError("BAD_ADDRESS", "not a 20-byte 0x address");
  const lower = address.slice(2).toLowerCase();
  const h = keccak256(utf8Bytes(lower));
  let out = "0x";
  for (let i = 0; i < 40; i++) {
    const nibble = (h[i >> 1] >> (i % 2 === 0 ? 4 : 0)) & 0xf;
    out += nibble >= 8 ? lower[i].toUpperCase() : lower[i];
  }
  return out;
}

/** A 20-byte hex address that is all-lowercase, all-uppercase, or valid EIP-55 mixed case (a bad checksum is refused). */
export function isValidAddress(address, { allowZero = false } = {}) {
  if (typeof address !== "string" || !ADDRESS_RE.test(address)) return false;
  if (!allowZero && lc(address) === ZERO_ADDRESS) return false;
  const body = address.slice(2);
  if (body === body.toLowerCase() || body === body.toUpperCase()) return true;
  return toChecksumAddress(address) === address;
}

export function normalizeAddress(address, what = "address", { allowZero = false } = {}) {
  if (!isValidAddress(address, { allowZero })) throw new LiveSignerError("BAD_ADDRESS", `${what} must be a ${allowZero ? "" : "non-zero "}hex address with a valid checksum`);
  return lc(address);
}

// ---------------------------------------------------------------------------------------------------------------
// secp256k1
// ---------------------------------------------------------------------------------------------------------------
//
// Hot-path layout (W68 fast-recover): every point operation runs on Jacobian coordinates over a dedicated
// p = 2^256 - 2^32 - 977 reduction (two folds of 2^256 = 2^32 + 977, no BigInt division). Fixed-base products use
// signed 8-bit comb tables (33 windows x 128 affine points, mixed additions, no doublings): one table for G, built
// on first use, and one per signer public key (built when the signer is created). ecrecover's variable-base product
// u2 * R uses the GLV endomorphism (lambda * (x, y) = (beta * x, y)) to split u2 into two ~128-bit halves walked
// together with width-5 wNAF (Strauss), so it needs 128 doublings instead of 256.
// Secret scalars (the nonce k and the key d) only reach mulGSecret (one table addition per window, zero windows add
// to a throwaway accumulator) and blindedS (k^-1 is computed as b * (k * b)^-1 for a fresh random b, so the
// variable-time inversion never sees k). BigInt arithmetic is not constant-time in V8; this removes the
// key-dependent operation sequence, not every timing difference.
const SECP_P = 2n ** 256n - 2n ** 32n - 977n;
const SECP_N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
const SECP_GX = 0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n;
const SECP_GY = 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n;
const SECP_HALF_N = SECP_N >> 1n;
export const SECP256K1 = Object.freeze({ P: SECP_P, N: SECP_N, HALF_N: SECP_HALF_N, GX: SECP_GX, GY: SECP_GY });

const modP = (a) => {
  const r = a % SECP_P;
  return r < 0n ? r + SECP_P : r;
};
const modN = (a) => {
  const r = a % SECP_N;
  return r < 0n ? r + SECP_N : r;
};

function invMod(a, m) {
  let r0 = ((a % m) + m) % m;
  if (r0 === 0n) throw new LiveSignerError("NOT_INVERTIBLE", "zero has no modular inverse");
  let r1 = m;
  let s0 = 1n;
  let s1 = 0n;
  while (r1 !== 0n) {
    const q = r0 / r1;
    const r2 = r0 - q * r1;
    r0 = r1;
    r1 = r2;
    const s2 = s0 - q * s1;
    s0 = s1;
    s1 = s2;
  }
  if (r0 !== 1n) throw new LiveSignerError("NOT_INVERTIBLE", "value is not invertible");
  return ((s0 % m) + m) % m;
}

// Field arithmetic mod p. Every operand is already reduced to [0, p); products are < 2^512.
const P_MASK = (1n << 256n) - 1n;
const P_FOLD = 0x1000003d1n; // 2^256 mod p = 2^32 + 977
/** a mod p for 0 <= a < 2^512: after two folds a < 2^256 + 2^67 < 2p, so one conditional subtraction finishes. */
function fRed(a) {
  a = (a & P_MASK) + (a >> 256n) * P_FOLD;
  a = (a & P_MASK) + (a >> 256n) * P_FOLD;
  return a >= SECP_P ? a - SECP_P : a;
}
const fMul = (a, b) => fRed(a * b);
const fSqr = (a) => fRed(a * a);
const fAdd = (a, b) => {
  const s = a + b;
  return s >= SECP_P ? s - SECP_P : s;
};
const fSub = (a, b) => (a >= b ? a - b : a - b + SECP_P);
function fSqrN(a, n) {
  for (let i = 0; i < n; i++) a = fSqr(a);
  return a;
}
/** a^((p + 1) / 4): the square root of a when a is a quadratic residue (p = 3 mod 4); 253 squarings + 13 products. */
function fSqrtCandidate(a) {
  const x2 = fMul(fSqr(a), a);
  const x3 = fMul(fSqr(x2), a);
  const x6 = fMul(fSqrN(x3, 3), x3);
  const x9 = fMul(fSqrN(x6, 3), x3);
  const x11 = fMul(fSqrN(x9, 2), x2);
  const x22 = fMul(fSqrN(x11, 11), x11);
  const x44 = fMul(fSqrN(x22, 22), x22);
  const x88 = fMul(fSqrN(x44, 44), x44);
  const x176 = fMul(fSqrN(x88, 88), x88);
  const x220 = fMul(fSqrN(x176, 44), x44);
  const x223 = fMul(fSqrN(x220, 3), x3);
  let t = fMul(fSqrN(x223, 23), x22);
  t = fMul(fSqrN(t, 6), x2);
  return fSqrN(t, 2);
}
const curveRhs = (x) => fAdd(fMul(fSqr(x), x), 7n); // x^3 + 7 for a reduced x

const J_INF = Object.freeze({ x: 0n, y: 1n, z: 0n });

/** 2P (dbl-2009-l, a = 0). */
function jDouble(p) {
  if (p.z === 0n || p.y === 0n) return J_INF;
  const a = fSqr(p.x);
  const b = fSqr(p.y);
  const c = fSqr(b);
  const t = fAdd(p.x, b);
  let d = fSub(fSub(fSqr(t), a), c);
  d = fAdd(d, d);
  const e = fAdd(fAdd(a, a), a);
  const x3 = fSub(fSqr(e), fAdd(d, d));
  const y3 = fSub(fMul(e, fSub(d, x3)), fRed(c << 3n));
  const z3 = fMul(fAdd(p.y, p.y), p.z);
  return { x: x3, y: y3, z: z3 };
}

/** P + Q, both Jacobian (add-2007-bl; falls back to doubling when P == Q). */
function jAdd(p, q) {
  if (p.z === 0n) return q;
  if (q.z === 0n) return p;
  const z1z1 = fSqr(p.z);
  const z2z2 = fSqr(q.z);
  const u1 = fMul(p.x, z2z2);
  const u2 = fMul(q.x, z1z1);
  const s1 = fMul(fMul(p.y, q.z), z2z2);
  const s2 = fMul(fMul(q.y, p.z), z1z1);
  const h = fSub(u2, u1);
  let rr = fSub(s2, s1);
  rr = fAdd(rr, rr);
  if (h === 0n) return rr === 0n ? jDouble(p) : J_INF;
  const i = fSqr(fAdd(h, h));
  const j = fMul(h, i);
  const v = fMul(u1, i);
  const x3 = fSub(fSub(fSqr(rr), j), fAdd(v, v));
  const y3 = fSub(fMul(rr, fSub(v, x3)), fMul(fAdd(s1, s1), j));
  const zs = fAdd(p.z, q.z);
  const z3 = fMul(fSub(fSub(fSqr(zs), z1z1), z2z2), h);
  return { x: x3, y: y3, z: z3 };
}

/** P + (x2, y2) for a Jacobian P and a finite affine point (madd-2007-bl). */
function jAddAffine(p, x2, y2) {
  if (p.z === 0n) return { x: x2, y: y2, z: 1n };
  const z1z1 = fSqr(p.z);
  const u2 = fMul(x2, z1z1);
  const s2 = fMul(fMul(y2, p.z), z1z1);
  const h = fSub(u2, p.x);
  let rr = fSub(s2, p.y);
  rr = fAdd(rr, rr);
  if (h === 0n) return rr === 0n ? jDouble(p) : J_INF;
  const hh = fSqr(h);
  let i = fAdd(hh, hh);
  i = fAdd(i, i);
  const j = fMul(h, i);
  const v = fMul(p.x, i);
  const x3 = fSub(fSub(fSqr(rr), j), fAdd(v, v));
  const y3 = fSub(fMul(rr, fSub(v, x3)), fMul(fAdd(p.y, p.y), j));
  const z3 = fSub(fSub(fSqr(fAdd(p.z, h)), z1z1), hh);
  return { x: x3, y: y3, z: z3 };
}

function jToAffine(p) {
  if (p.z === 0n) return null;
  const zi = invMod(p.z, SECP_P);
  const zi2 = fSqr(zi);
  return { x: fMul(p.x, zi2), y: fMul(fMul(p.y, zi2), zi) };
}

/** Affine coordinates of many finite Jacobian points with a single inversion (Montgomery's trick). */
function toAffineBatch(points) {
  const n = points.length;
  const prefix = new Array(n);
  let acc = 1n;
  for (let i = 0; i < n; i++) {
    if (points[i].z === 0n) throw new LiveSignerError("CURVE_ERROR", "unexpected point at infinity in a table");
    prefix[i] = acc;
    acc = fMul(acc, points[i].z);
  }
  let inv = invMod(acc, SECP_P);
  const xs = new Array(n);
  const ys = new Array(n);
  for (let i = n - 1; i >= 0; i--) {
    const zi = fMul(inv, prefix[i]);
    inv = fMul(inv, points[i].z);
    const zi2 = fSqr(zi);
    xs[i] = fMul(points[i].x, zi2);
    ys[i] = fMul(fMul(points[i].y, zi2), zi);
  }
  return { xs, ys };
}

// Signed 8-bit comb: window j holds i * 2^(8j) * P for i = 1..128; a scalar's byte digits are recoded into
// [-127, 128] (a digit above 128 becomes digit - 256 with a carry), so 33 windows cover every k < 2^256.
const COMB_HALF = 128;
const COMB_WINDOWS = 33;

function buildCombTable(x, y) {
  const pts = [];
  let bx = x;
  let by = y;
  for (let w = 0; w < COMB_WINDOWS; w++) {
    let cur = { x: bx, y: by, z: 1n };
    pts.push(cur);
    for (let i = 2; i <= COMB_HALF; i++) {
      cur = jAddAffine(cur, bx, by);
      pts.push(cur);
    }
    const next = jToAffine(jDouble(cur));
    bx = next.x;
    by = next.y;
  }
  return Object.freeze(toAffineBatch(pts));
}

function combDigits(k) {
  const hex = k.toString(16).padStart(64, "0");
  const digits = new Int16Array(COMB_WINDOWS);
  let carry = 0;
  for (let w = 0; w < 32; w++) {
    let d = parseInt(hex.slice(62 - 2 * w, 64 - 2 * w), 16) + carry;
    carry = d > COMB_HALF ? 1 : 0;
    if (carry) d -= 256;
    digits[w] = d;
  }
  digits[32] = carry;
  return digits;
}

let COMB_SINK = J_INF; // keeps the secret-mode discard additions observable (not dead code to the JIT)

/** k * P from P's comb table. `secret`: every window performs exactly one table addition (zero digits feed a discard). */
function combMul(table, k, secret) {
  const digits = combDigits(k);
  const { xs, ys } = table;
  let acc = J_INF;
  let discard = J_INF;
  for (let w = 0; w < COMB_WINDOWS; w++) {
    const d = digits[w];
    const base = w * COMB_HALF;
    if (d === 0) {
      if (secret) discard = jAddAffine(discard, xs[base], ys[base]);
      continue;
    }
    const idx = base + (d < 0 ? -d : d) - 1;
    const y = ys[idx];
    const ny = SECP_P - y;
    acc = jAddAffine(acc, xs[idx], d < 0 ? ny : y);
  }
  if (secret) COMB_SINK = discard;
  return acc;
}

let G_TABLE = null;
const gTable = () => (G_TABLE ??= buildCombTable(SECP_GX, SECP_GY));

function checkScalar(k) {
  if (typeof k !== "bigint" || k <= 0n || k >= SECP_N) throw new LiveSignerError("BAD_SCALAR", "scalar out of range");
}

/** k * G for a secret 1 <= k < n (nonce or private key). */
function mulGSecret(k) {
  checkScalar(k);
  return combMul(gTable(), k, true);
}

/** k * G for a public 1 <= k < n (verification / recovery). */
function mulGPublic(k) {
  checkScalar(k);
  return combMul(gTable(), k, false);
}

// GLV endomorphism: lambda * (x, y) = (beta * x, y); lambda^3 = 1 mod n, beta^3 = 1 mod p.
const SECP_BETA = 0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501een;
const SECP_LAMBDA = 0x5363ad4cc05c30e0a5261c028812645a122e22ea20816678df02967c1b23bd72n;
const GLV_A1 = 0x3086d221a7d46bcde86c90e49284eb15n;
const GLV_B1 = -0xe4437ed6010e88286f547fa90abfe4c3n;
const GLV_A2 = 0x114ca50f7a8e2f3f657c1108d9d44cfd8n;
const GLV_B2 = GLV_A1;
const POW_2_128 = 1n << 128n;
const divNearest = (a, b) => (a + b / 2n) / b;

/** k = k1 + k2 * lambda (mod n) with |k1|, |k2| < 2^128; the decomposition is re-checked (fail closed). */
function glvSplit(k) {
  const c1 = divNearest(GLV_B2 * k, SECP_N);
  const c2 = divNearest(-GLV_B1 * k, SECP_N);
  let k1 = modN(k - c1 * GLV_A1 - c2 * GLV_A2);
  let k2 = modN(-c1 * GLV_B1 - c2 * GLV_B2);
  const k1neg = k1 > POW_2_128;
  const k2neg = k2 > POW_2_128;
  if (k1neg) k1 = SECP_N - k1;
  if (k2neg) k2 = SECP_N - k2;
  if (k1 >= POW_2_128 || k2 >= POW_2_128 || modN((k1neg ? -k1 : k1) + (k2neg ? -k2 : k2) * SECP_LAMBDA) !== k) {
    throw new LiveSignerError("CURVE_ERROR", "GLV scalar split failed");
  }
  return { k1, k1neg, k2, k2neg };
}

const WNAF_W = 5;

/** Width-5 non-adjacent form of 0 <= k < 2^129, least significant digit first; digits are 0 or odd in [-15, 15]. */
function wnafDigits(k) {
  const bits = k.toString(2);
  const len = bits.length;
  const bit = (i) => (i < len ? bits.charCodeAt(len - 1 - i) - 48 : 0);
  const full = 1 << WNAF_W;
  const out = new Int8Array(len + WNAF_W + 1);
  let i = 0;
  let carry = 0;
  while (i < len || carry) {
    const b = bit(i) + carry;
    if ((b & 1) === 0) {
      carry = b >> 1;
      i += 1;
      continue;
    }
    let v = carry;
    for (let t = 0; t < WNAF_W; t++) v += bit(i + t) << t;
    let d = v & (full - 1);
    if (d >= full >> 1) d -= full;
    out[i] = d;
    carry = (v - d) >> WNAF_W;
    i += WNAF_W;
  }
  return out;
}

/** k * (x, y) for a public affine point and public 1 <= k < n: GLV split + Strauss over two wNAF digit strings. */
function mulVarPublic(x, y, k) {
  checkScalar(k);
  const { k1, k1neg, k2, k2neg } = glvSplit(k);
  const odd = [{ x, y, z: 1n }];
  const twice = jDouble(odd[0]);
  for (let i = 1; i < 1 << (WNAF_W - 2); i++) odd.push(jAdd(odd[i - 1], twice));
  const { xs, ys } = toAffineBatch(odd);
  const bxs = xs.map((v) => fMul(v, SECP_BETA));
  const n1 = wnafDigits(k1);
  const n2 = wnafDigits(k2);
  let acc = J_INF;
  for (let i = Math.max(n1.length, n2.length) - 1; i >= 0; i--) {
    acc = jDouble(acc);
    const d1 = i < n1.length ? n1[i] : 0;
    if (d1) {
      const idx = ((d1 < 0 ? -d1 : d1) - 1) >> 1;
      acc = jAddAffine(acc, xs[idx], (d1 < 0) !== k1neg ? SECP_P - ys[idx] : ys[idx]);
    }
    const d2 = i < n2.length ? n2[i] : 0;
    if (d2) {
      const idx = ((d2 < 0 ? -d2 : d2) - 1) >> 1;
      acc = jAddAffine(acc, bxs[idx], (d2 < 0) !== k2neg ? SECP_P - ys[idx] : ys[idx]);
    }
  }
  return acc;
}

function onCurve(pt) {
  return pt && modP(pt.y * pt.y - (pt.x * pt.x * pt.x + 7n)) === 0n;
}

/** The uncompressed 64-byte public key (x || y) of a private scalar. */
export function publicKeyFromPrivate(d) {
  const pt = jToAffine(mulGSecret(d));
  if (!onCurve(pt)) throw new LiveSignerError("CURVE_ERROR", "derived point is not on secp256k1");
  return concatBytes(bigintToBytes(pt.x, 32), bigintToBytes(pt.y, 32));
}

/** 0x + last 20 bytes of keccak256(uncompressed 64-byte public key), EIP-55 checksummed. */
export function addressFromPublicKey(pub64) {
  if (!(pub64 instanceof Uint8Array) || pub64.length !== 64) throw new LiveSignerError("BAD_PUBKEY", "expected 64 bytes x || y");
  return toChecksumAddress(bytesToHex(keccak256(pub64).subarray(12)));
}

function hmacSha256(key, ...msgs) {
  const h = crypto.createHmac("sha256", Buffer.from(key));
  for (const m of msgs) h.update(Buffer.from(m));
  return new Uint8Array(h.digest());
}

/** RFC 6979 section 3.2 candidate nonces for secp256k1 + SHA-256 (qlen = hlen = 256, so bits2int is the identity). */
function* rfc6979Nonces(d, digest32) {
  const x = bigintToBytes(d, 32);
  const h1 = bigintToBytes(modN(bytesToBigInt(digest32)), 32);
  let v = new Uint8Array(32).fill(1);
  let k = new Uint8Array(32);
  k = hmacSha256(k, v, Uint8Array.of(0x00), x, h1);
  v = hmacSha256(k, v);
  k = hmacSha256(k, v, Uint8Array.of(0x01), x, h1);
  v = hmacSha256(k, v);
  for (;;) {
    v = hmacSha256(k, v);
    const cand = bytesToBigInt(v);
    if (cand >= 1n && cand < SECP_N) yield cand;
    k = hmacSha256(k, v, Uint8Array.of(0x00));
    v = hmacSha256(k, v);
  }
}

const BLIND_BYTES = new Uint8Array(32);
/** s = k^-1 * (z + r * d) mod n, inverting k * b for a fresh random b in [1, n - 1] (the value does not depend on b). */
function blindedS(k, z, r, d) {
  crypto.randomFillSync(BLIND_BYTES);
  const b = (bytesToBigInt(BLIND_BYTES) % (SECP_N - 1n)) + 1n;
  const kbInv = invMod(modN(k * b), SECP_N);
  return modN(kbInv * modN(modN(b * z) + modN(modN(b * r) * d)));
}

/**
 * Deterministic low-s ECDSA over a 32-byte digest. Returns [{ r, s, yParity }, ry] where ry is the y coordinate of
 * the point R the signature recovers through (x = r, parity = yParity), for the signer's own verification.
 */
function ecdsaSignDigestWithR(digest32, d) {
  if (!(digest32 instanceof Uint8Array) || digest32.length !== 32) throw new LiveSignerError("BAD_DIGEST", "digest must be 32 bytes");
  const z = modN(bytesToBigInt(digest32));
  for (const k of rfc6979Nonces(d, digest32)) {
    const R = jToAffine(mulGSecret(k));
    if (!R) continue;
    const r = modN(R.x);
    if (r === 0n) continue;
    let s = blindedS(k, z, r, d);
    if (s === 0n) continue;
    if (R.x >= SECP_N) continue; // an overflowed R.x has no Ethereum yParity encoding (probability ~2^-128)
    let yParity = Number(R.y & 1n);
    let ry = R.y;
    if (s > SECP_HALF_N) {
      s = SECP_N - s;
      yParity ^= 1;
      ry = SECP_P - ry;
    }
    return [{ r, s, yParity }, ry];
  }
  throw new LiveSignerError("SIGN_FAILED", "no valid nonce"); // unreachable
}

/**
 * True exactly when ecrecover(digest32, sig) is the public key whose comb table is `qTable` (the signer's own
 * pre-send check, without a variable-base multiplication). `ry` is a claimed y of the point R with x = r.
 *
 * Equivalence: for 1 <= r, s < n, ecrecover returns Q iff R_rec = s^-1 * (z * G + r * Q), where R_rec is the unique
 * curve point with x = r and y parity = yParity (Q = r^-1 * (s * R_rec - z * G) rearranged; n is prime). Checking
 * ry^2 = r^3 + 7 and parity(ry) = yParity pins (r, ry) to R_rec, and the Jacobian comparison checks R_rec equals
 * u1 * G + u2 * Q with u1 = z / s and u2 = r / s. A wrong ry can only cause a refusal, never an acceptance.
 */
function verifiesForKey(qTable, digest32, { r, s, yParity }, ry) {
  if (typeof r !== "bigint" || typeof s !== "bigint" || r <= 0n || r >= SECP_N || s <= 0n || s >= SECP_N) return false;
  if ((yParity !== 0 && yParity !== 1) || typeof ry !== "bigint" || ry <= 0n || ry >= SECP_P) return false;
  if (Number(ry & 1n) !== yParity || fSqr(ry) !== curveRhs(r)) return false;
  const z = modN(bytesToBigInt(digest32));
  const w = invMod(s, SECP_N);
  const u1 = modN(z * w);
  const u2 = modN(r * w);
  const sum = jAdd(u1 === 0n ? J_INF : mulGPublic(u1), combMul(qTable, u2, false));
  if (sum.z === 0n) return false;
  const zz = fSqr(sum.z);
  return sum.x === fMul(r, zz) && sum.y === fMul(ry, fMul(zz, sum.z));
}

// Comb tables of signer public keys (public data), keyed by x || y; bounded so a long-lived process cannot grow it.
const KEY_TABLES = new Map();
const KEY_TABLES_MAX = 16;
function keyTable(pub64) {
  const id = bytesToHex(pub64);
  let t = KEY_TABLES.get(id);
  if (!t) {
    t = buildCombTable(bytesToBigInt(pub64.subarray(0, 32)), bytesToBigInt(pub64.subarray(32)));
    if (KEY_TABLES.size >= KEY_TABLES_MAX) KEY_TABLES.delete(KEY_TABLES.keys().next().value);
    KEY_TABLES.set(id, t);
  }
  return t;
}

/** ecrecover: the affine public key that produced `sig` over `digest32` (throws on any malformed input). */
export function recoverPublicKey(digest32, { r, s, yParity }) {
  if (!(digest32 instanceof Uint8Array) || digest32.length !== 32) throw new LiveSignerError("BAD_DIGEST", "digest must be 32 bytes");
  if (typeof r !== "bigint" || typeof s !== "bigint" || r <= 0n || r >= SECP_N || s <= 0n || s >= SECP_N) {
    throw new LiveSignerError("BAD_SIGNATURE", "r or s out of range");
  }
  if (yParity !== 0 && yParity !== 1) throw new LiveSignerError("BAD_SIGNATURE", "yParity must be 0 or 1");
  const alpha = curveRhs(r);
  let y = fSqrtCandidate(alpha);
  if (fSqr(y) !== alpha) throw new LiveSignerError("BAD_SIGNATURE", "r is not an x coordinate on the curve");
  if (Number(y & 1n) !== yParity) y = SECP_P - y;
  const z = modN(bytesToBigInt(digest32));
  const rInv = invMod(r, SECP_N);
  const u1 = modN(-z * rInv);
  const u2 = modN(s * rInv);
  const a = u1 === 0n ? J_INF : mulGPublic(u1);
  const b = mulVarPublic(r, y, u2);
  const q = jToAffine(jAdd(a, b));
  if (!q || !onCurve(q)) throw new LiveSignerError("BAD_SIGNATURE", "recovered point is invalid");
  return q;
}

export function recoverAddress(digest32, sig) {
  const q = recoverPublicKey(digest32, sig);
  return addressFromPublicKey(concatBytes(bigintToBytes(q.x, 32), bigintToBytes(q.y, 32)));
}

function parsePrivateKey(raw) {
  const s = String(raw ?? "").trim();
  const m = /^(?:0x)?([0-9a-fA-F]{64})$/.exec(s);
  if (!m) throw new LiveSignerError("KEY_MALFORMED", "the private key must be 32 bytes of hex");
  const d = BigInt(`0x${m[1]}`);
  if (d <= 0n || d >= SECP_N) throw new LiveSignerError("KEY_OUT_OF_RANGE", "the private key is not a valid secp256k1 scalar");
  return d;
}

// ---------------------------------------------------------------------------------------------------------------
// RLP
// ---------------------------------------------------------------------------------------------------------------
function rlpLength(len, offset) {
  if (len <= 55) return Uint8Array.of(offset + len);
  const lb = bigintToBytes(BigInt(len));
  return concatBytes(Uint8Array.of(offset + 55 + lb.length), lb);
}

/** RLP of a Uint8Array (string) or a nested array of them. */
export function rlpEncode(item) {
  if (item instanceof Uint8Array) {
    if (item.length === 1 && item[0] < 0x80) return item;
    return concatBytes(rlpLength(item.length, 0x80), item);
  }
  if (Array.isArray(item)) {
    const payload = concatBytes(...item.map(rlpEncode));
    return concatBytes(rlpLength(payload.length, 0xc0), payload);
  }
  throw new LiveSignerError("RLP_BAD_ITEM", "RLP items are Uint8Array or arrays of them");
}

/** Strict RLP decoder (canonical lengths only); returns nested arrays of Uint8Array. */
export function rlpDecode(bytes) {
  const input = typeof bytes === "string" ? hexToBytes(bytes) : bytes;
  const readLen = (pos, n) => {
    if (n < 1 || n > 4 || pos + n > input.length) throw new LiveSignerError("RLP_MALFORMED", "bad length-of-length");
    if (input[pos] === 0) throw new LiveSignerError("RLP_MALFORMED", "leading zero in length");
    let len = 0;
    for (let i = 0; i < n; i++) len = len * 256 + input[pos + i];
    if (len <= 55) throw new LiveSignerError("RLP_MALFORMED", "non-canonical long length");
    return len;
  };
  const item = (pos) => {
    if (pos >= input.length) throw new LiveSignerError("RLP_MALFORMED", "truncated");
    const b = input[pos];
    if (b < 0x80) return [input.subarray(pos, pos + 1), pos + 1];
    if (b <= 0xb7) {
      const len = b - 0x80;
      const end = pos + 1 + len;
      if (end > input.length) throw new LiveSignerError("RLP_MALFORMED", "truncated string");
      if (len === 1 && input[pos + 1] < 0x80) throw new LiveSignerError("RLP_MALFORMED", "non-canonical single byte");
      return [input.subarray(pos + 1, end), end];
    }
    if (b <= 0xbf) {
      const n = b - 0xb7;
      const len = readLen(pos + 1, n);
      const start = pos + 1 + n;
      if (start + len > input.length) throw new LiveSignerError("RLP_MALFORMED", "truncated long string");
      return [input.subarray(start, start + len), start + len];
    }
    let start;
    let len;
    if (b <= 0xf7) {
      len = b - 0xc0;
      start = pos + 1;
    } else {
      const n = b - 0xf7;
      len = readLen(pos + 1, n);
      start = pos + 1 + n;
    }
    const end = start + len;
    if (end > input.length) throw new LiveSignerError("RLP_MALFORMED", "truncated list");
    const out = [];
    let p = start;
    while (p < end) {
      const [child, next] = item(p);
      out.push(child);
      p = next;
    }
    if (p !== end) throw new LiveSignerError("RLP_MALFORMED", "list overrun");
    return [out, end];
  };
  const [value, end] = item(0);
  if (end !== input.length) throw new LiveSignerError("RLP_MALFORMED", "trailing bytes");
  return value;
}

// ---------------------------------------------------------------------------------------------------------------
// EIP-1559 (type 2) transactions
// ---------------------------------------------------------------------------------------------------------------
const toBig = (v, what) => {
  if (typeof v === "bigint") return v;
  if (typeof v === "number" && Number.isSafeInteger(v)) return BigInt(v);
  if (typeof v === "string" && /^(?:0x[0-9a-fA-F]+|\d+)$/.test(v)) return BigInt(v);
  throw new LiveSignerError("BAD_TX_FIELD", `${what} must be an integer`);
};

/** Validated, normalized EIP-1559 fields (BigInt integers, lowercase `to`, 0x data, normalized access list). */
export function normalizeEip1559Tx(tx) {
  if (!tx || typeof tx !== "object") throw new LiveSignerError("BAD_TX", "transaction object required");
  const chainId = toBig(tx.chainId, "chainId");
  const nonce = toBig(tx.nonce, "nonce");
  const maxPriorityFeePerGas = toBig(tx.maxPriorityFeePerGas, "maxPriorityFeePerGas");
  const maxFeePerGas = toBig(tx.maxFeePerGas, "maxFeePerGas");
  const gasLimit = toBig(tx.gasLimit, "gasLimit");
  const value = toBig(tx.value ?? 0n, "value");
  if (chainId <= 0n) throw new LiveSignerError("BAD_TX_FIELD", "chainId must be positive");
  if (nonce < 0n || nonce >= 2n ** 64n - 1n) throw new LiveSignerError("BAD_TX_FIELD", "nonce out of range");
  if (maxPriorityFeePerGas < 0n || maxFeePerGas < 0n || maxFeePerGas > MAX_UINT256) throw new LiveSignerError("BAD_TX_FIELD", "fees out of range");
  if (maxPriorityFeePerGas > maxFeePerGas) throw new LiveSignerError("BAD_TX_FIELD", "maxPriorityFeePerGas exceeds maxFeePerGas");
  if (gasLimit < 21_000n || gasLimit > 100_000_000n) throw new LiveSignerError("BAD_TX_FIELD", "gasLimit out of range");
  if (value < 0n || value > MAX_UINT256) throw new LiveSignerError("BAD_TX_FIELD", "value out of range");
  const to = normalizeAddress(tx.to, "to");
  const data = tx.data ?? "0x";
  if (typeof data !== "string" || !HEX_RE.test(data)) throw new LiveSignerError("BAD_TX_FIELD", "data must be 0x hex");
  const accessList = (tx.accessList ?? []).map((e, i) => {
    const addr = normalizeAddress(e?.address, `accessList[${i}].address`, { allowZero: true });
    const keys = (e?.storageKeys ?? []).map((k) => {
      if (typeof k !== "string" || !HASH_RE.test(k)) throw new LiveSignerError("BAD_TX_FIELD", "storage keys must be 32-byte hex");
      return lc(k);
    });
    return { address: addr, storageKeys: keys };
  });
  return { type: 2, chainId, nonce, maxPriorityFeePerGas, maxFeePerGas, gasLimit, to, value, data: lc(data), accessList };
}

function eip1559FieldList(t) {
  return [
    bigintToBytes(t.chainId),
    bigintToBytes(t.nonce),
    bigintToBytes(t.maxPriorityFeePerGas),
    bigintToBytes(t.maxFeePerGas),
    bigintToBytes(t.gasLimit),
    hexToBytes(t.to),
    bigintToBytes(t.value),
    hexToBytes(t.data),
    t.accessList.map((e) => [hexToBytes(e.address), e.storageKeys.map((k) => hexToBytes(k))]),
  ];
}

/** keccak256(0x02 || rlp([chainId, nonce, maxPriorityFeePerGas, maxFeePerGas, gasLimit, to, value, data, accessList])). */
export function eip1559SigningHash(tx) {
  const t = normalizeEip1559Tx(tx);
  return keccak256(concatBytes(Uint8Array.of(0x02), rlpEncode(eip1559FieldList(t))));
}

/** Byte length of the unsigned type-2 payload (0x02 || rlp(fields)): the transaction size OP Stack fee oracles take. */
export function unsignedEip1559Length(tx) {
  return 1 + rlpEncode(eip1559FieldList(normalizeEip1559Tx(tx))).length;
}

export function serializeSignedEip1559(tx, sig) {
  const t = normalizeEip1559Tx(tx);
  const fields = [...eip1559FieldList(t), bigintToBytes(BigInt(sig.yParity)), bigintToBytes(sig.r), bigintToBytes(sig.s)];
  return concatBytes(Uint8Array.of(0x02), rlpEncode(fields));
}

/** Strict decode of a signed type-2 raw transaction into its raw fields + signature (no recovery, no normalization). */
function decodeSignedEip1559(bytes) {
  if (bytes.length < 2 || bytes[0] !== 0x02) throw new LiveSignerError("NOT_TYPE2", "not an EIP-1559 type-2 transaction");
  const f = rlpDecode(bytes.subarray(1));
  if (!Array.isArray(f) || f.length !== 12) throw new LiveSignerError("NOT_TYPE2", "type-2 payload must have 12 fields");
  const int = (b, what) => {
    if (!(b instanceof Uint8Array)) throw new LiveSignerError("NOT_TYPE2", `${what} is not a string item`);
    if (b.length > 1 && b[0] === 0) throw new LiveSignerError("NOT_TYPE2", `${what} has a leading zero`);
    return bytesToBigInt(b);
  };
  if (!(f[5] instanceof Uint8Array) || f[5].length !== 20) throw new LiveSignerError("NOT_TYPE2", "to must be 20 bytes");
  if (!Array.isArray(f[8])) throw new LiveSignerError("NOT_TYPE2", "accessList must be a list");
  const tx = {
    chainId: int(f[0], "chainId"),
    nonce: int(f[1], "nonce"),
    maxPriorityFeePerGas: int(f[2], "maxPriorityFeePerGas"),
    maxFeePerGas: int(f[3], "maxFeePerGas"),
    gasLimit: int(f[4], "gasLimit"),
    to: bytesToHex(f[5]),
    value: int(f[6], "value"),
    data: bytesToHex(f[7]),
    accessList: f[8].map((e) => ({ address: bytesToHex(e[0]), storageKeys: e[1].map((k) => bytesToHex(k)) })),
  };
  const yp = int(f[9], "yParity");
  if (yp !== 0n && yp !== 1n) throw new LiveSignerError("NOT_TYPE2", "yParity must be 0 or 1");
  const sig = { yParity: Number(yp), r: int(f[10], "r"), s: int(f[11], "s") };
  if (sig.s > SECP_HALF_N) throw new LiveSignerError("HIGH_S", "signature s is above n/2");
  return { tx, sig };
}

/** Parse a signed type-2 raw transaction back into its fields + signature + recovered sender (strict RLP). */
export function parseSignedEip1559(raw) {
  const bytes = typeof raw === "string" ? hexToBytes(raw) : raw;
  const { tx, sig } = decodeSignedEip1559(bytes);
  const from = recoverAddress(eip1559SigningHash(tx), sig);
  return { tx: normalizeEip1559Tx(tx), signature: sig, from, hash: keccak256Hex(bytes) };
}

// ---------------------------------------------------------------------------------------------------------------
// Signer (the private scalar lives only in this closure)
// ---------------------------------------------------------------------------------------------------------------
export function hashPersonalMessage(message) {
  const msg = typeof message === "string" ? utf8Bytes(message) : message;
  return keccak256(concatBytes(utf8Bytes(`\x19Ethereum Signed Message:\n${msg.length}`), msg));
}

const sameBytes = (a, b) => a.length === b.length && Buffer.from(a.buffer, a.byteOffset, a.length).equals(Buffer.from(b.buffer, b.byteOffset, b.length));
const TYPE2_PREFIX = Uint8Array.of(0x02);

export function signatureToHex({ r, s, yParity }) {
  return bytesToHex(concatBytes(bigintToBytes(r, 32), bigintToBytes(s, 32), Uint8Array.of(27 + yParity)));
}

/**
 * A signer over one private key. Only `address` is visible: JSON.stringify and util.inspect show the masked address,
 * Object.keys lists no key material, and no method returns or logs the scalar.
 */
export function createSigner(privateKey) {
  const d = parsePrivateKey(privateKey);
  const pub = publicKeyFromPrivate(d);
  const address = addressFromPublicKey(pub);
  const masked = maskAddress(address);
  const qTable = keyTable(pub);
  // Every signature must recover to this key before it leaves the process: verifiesForKey(...) is exactly
  // "ecrecover(digest, sig) == public key" (see its proof), computed from the key's comb table instead of a recovery.
  const signDigest = (digest) => {
    const [sig, ry] = ecdsaSignDigestWithR(digest, d);
    if (!verifiesForKey(qTable, digest, sig, ry)) throw new LiveSignerError("SELF_VERIFY_FAILED", "signature does not recover to the signer");
    return sig;
  };
  const signer = {
    address,
    signDigest,
    /** EIP-191 personal_sign: 65-byte r || s || v (v = 27 + yParity) hex. */
    signPersonalMessage(message) {
      return signatureToHex(signDigest(hashPersonalMessage(message)));
    },
    /** Sign a type-2 transaction: { rawTx, txHash, from, signature, tx } (hash known before any send). */
    signEip1559(tx) {
      const t = normalizeEip1559Tx(tx);
      const fields = eip1559FieldList(t);
      const unsigned = concatBytes(TYPE2_PREFIX, rlpEncode(fields));
      const sig = signDigest(keccak256(unsigned));
      const raw = concatBytes(TYPE2_PREFIX, rlpEncode([...fields, bigintToBytes(BigInt(sig.yParity)), bigintToBytes(sig.r), bigintToBytes(sig.s)]));
      // Round trip through the same strict decoder + normalizer parseSignedEip1559 uses. The sender is bound without a
      // second ecrecover: the decoded fields re-encode to the byte-identical signing payload (so the same digest) and
      // the decoded (r, s, yParity) equal the signature signDigest already proved recovers to `address`.
      const back = decodeSignedEip1559(raw);
      const bt = normalizeEip1559Tx(back.tx);
      if (!sameBytes(concatBytes(TYPE2_PREFIX, rlpEncode(eip1559FieldList(bt))), unsigned)
        || back.sig.r !== sig.r || back.sig.s !== sig.s || back.sig.yParity !== sig.yParity
        || bt.nonce !== t.nonce || bt.to !== t.to || bt.data !== t.data
        || bt.chainId !== t.chainId || bt.value !== t.value || bt.gasLimit !== t.gasLimit
        || bt.maxFeePerGas !== t.maxFeePerGas || bt.maxPriorityFeePerGas !== t.maxPriorityFeePerGas) {
        throw new LiveSignerError("SELF_VERIFY_FAILED", "the serialized transaction does not round-trip");
      }
      return { rawTx: bytesToHex(raw), txHash: keccak256Hex(raw), from: address, signature: sig, tx: t };
    },
    toJSON() {
      return { signer: masked };
    },
    [inspect.custom]() {
      return `EvmSigner(${masked})`;
    },
  };
  return Object.freeze(signer);
}

/** `X-Flashbots-Signature` value: `<address>:<EIP-191 signature of the 0x hex keccak256(body) string>`. */
export function flashbotsSignatureHeader(signer, body) {
  const digestHex = keccak256Hex(utf8Bytes(body));
  return `${signer.address}:${signer.signPersonalMessage(digestHex)}`;
}

/** The EIP-55 address that produced a 65-byte personal_sign signature (v 27/28 or 0/1) over `message`. */
export function recoverPersonalMessageSigner(message, sigHex) {
  const b = hexToBytes(sigHex);
  if (b.length !== 65) throw new LiveSignerError("BAD_SIGNATURE", "personal signatures are 65 bytes");
  const v = b[64] >= 27 ? b[64] - 27 : b[64];
  return recoverAddress(hashPersonalMessage(message), { r: bytesToBigInt(b.subarray(0, 32)), s: bytesToBigInt(b.subarray(32, 64)), yParity: v });
}

/** Verify an X-Flashbots-Signature header against the exact request body; returns the signer address or null. */
export function verifyFlashbotsSignatureHeader(header, body) {
  const m = /^(0x[0-9a-fA-F]{40}):(0x[0-9a-fA-F]{130})$/.exec(String(header ?? ""));
  if (!m) return null;
  try {
    const who = recoverPersonalMessageSigner(keccak256Hex(utf8Bytes(body)), m[2]);
    return lc(who) === lc(m[1]) ? who : null;
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Key loading (W62 B2/B4: bot-specific variables only); values never reach an error or a log
// ---------------------------------------------------------------------------------------------------------------
/**
 * Shared names that are never a source when armed (W62 B2): one compromised bot must not hold every other bot's funds key
 * (or relay reputation key). An armed bot whose own variable is missing reports SHARED_KEY_REFUSED when one of these is set.
 */
export const SHARED_OPERATOR_KEY_VARS = Object.freeze(["APEX_EVM_OPERATOR_PRIVATE_KEY_FILE", "APEX_EVM_OPERATOR_PRIVATE_KEY"]);
export const SHARED_RELAY_AUTH_KEY_VARS = Object.freeze(["APEX_EVM_RELAY_AUTH_KEY_FILE", "APEX_EVM_RELAY_AUTH_KEY"]);

/** The funds key of one bot: `<PREFIX>_PRIVATE_KEY_FILE` (preferred) or `<PREFIX>_PRIVATE_KEY`. Never the shared key. */
export function keySourceCandidates(prefix) {
  return [`${prefix}_PRIVATE_KEY_FILE`, `${prefix}_PRIVATE_KEY`];
}

/** The X-Flashbots-Signature reputation key of one bot (W62 B4: required in relays mode, never the funds key). */
export function relayAuthKeyCandidates(prefix) {
  return [`${prefix}_RELAY_AUTH_KEY_FILE`, `${prefix}_RELAY_AUTH_KEY`];
}

/** Key-file rule text shared by errors and help: POSIX owner + mode, and the Windows exception said out loud. */
export const KEY_FILE_RULE =
  "a regular file (not a symlink) of <= 4096 bytes; on POSIX owned by this process's user with mode 0600 (mode & 0o077 == 0); " +
  "on Windows the owner/mode rule is skipped (POSIX modes do not exist there): restrict the file's ACL to the service account";

/**
 * W62 B5: read a small private key file without following a symlink. lstat (a symlink is refused), regular file <= 4 KiB,
 * POSIX owner == this process and mode & 0o077 == 0, then open with O_NOFOLLOW and fstat the descriptor (same dev/ino, so a
 * swap between the checks is refused). Throws Error with a fixed `reason`; never the contents.
 */
export function readPrivateKeyFile(file, { fsImpl = fs, platform = process.platform, uid = typeof process.getuid === "function" ? process.getuid() : null } = {}) {
  const fail = (reason) => Object.assign(new Error(reason), { reason });
  let st;
  try {
    st = fsImpl.lstatSync(file);
  } catch {
    throw fail("KEY_FILE_UNREADABLE");
  }
  if (st.isSymbolicLink()) throw fail("KEY_FILE_SYMLINK");
  if (!st.isFile() || st.size > 4096) throw fail("KEY_FILE_NOT_SMALL_REGULAR");
  if (platform !== "win32") {
    if (uid === null || st.uid !== uid) throw fail("KEY_FILE_OWNER_MISMATCH");
    if ((st.mode & 0o077) !== 0) throw fail("KEY_FILE_PERMISSIONS_TOO_OPEN");
  }
  let fd;
  try {
    fd = fsImpl.openSync(file, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
  } catch {
    throw fail("KEY_FILE_UNREADABLE");
  }
  try {
    const ft = fsImpl.fstatSync(fd);
    // Windows lstat reports dev 0 while fstat reports the volume serial: compare the file index there, dev + ino on POSIX
    if (!ft.isFile() || ft.ino !== st.ino || (platform !== "win32" && ft.dev !== st.dev) || ft.size > 4096) throw fail("KEY_FILE_CHANGED");
    return fsImpl.readFileSync(fd, "utf8");
  } catch (err) {
    throw err?.reason ? err : fail("KEY_FILE_UNREADABLE");
  } finally {
    try {
      fsImpl.closeSync(fd);
    } catch {
      // best effort
    }
  }
}

/** The first configured variable name of `candidates` (no I/O, no value), or null. */
export function describeKeySource(env, candidates) {
  for (const name of candidates) {
    const v = env?.[name];
    if (typeof v === "string" && v.trim() !== "") return { name, kind: name.endsWith("_FILE") ? "file" : "env" };
  }
  return null;
}

/** Read the key named by `source` (file <= 4 KiB or env value) and return a signer. Errors name the variable only. */
export function loadSignerFromSource(env, source, { fsImpl = fs, platform, uid } = {}) {
  if (!source) throw new LiveSignerError("NO_KEY_CONFIGURED", "no operator key variable is set");
  let raw;
  if (source.kind === "file") {
    const file = String(env[source.name]).trim();
    try {
      raw = readPrivateKeyFile(file, { fsImpl, ...(platform ? { platform } : {}), ...(uid !== undefined ? { uid } : {}) });
    } catch (err) {
      const reason = err?.reason ?? "KEY_FILE_UNREADABLE";
      throw new LiveSignerError(reason, `${source.name} refused (${reason}): the key file must be ${KEY_FILE_RULE}`);
    }
  } else {
    raw = env[source.name];
  }
  try {
    return createSigner(raw);
  } catch (err) {
    throw new LiveSignerError(err?.code || "KEY_MALFORMED", `${source.name} does not hold a valid secp256k1 private key`);
  }
}

// ---------------------------------------------------------------------------------------------------------------
// Endpoint policy, redaction and JSON-RPC transport
// ---------------------------------------------------------------------------------------------------------------
export function isLoopbackHost(hostname) {
  const h = lc(hostname);
  return h === "localhost" || h === "[::1]" || h === "::1" || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(h);
}

/** Why `url` may not carry armed traffic (null when it may): https:// anywhere, http:// only to loopback, no userinfo. */
export function armedUrlProblem(url) {
  let u;
  try {
    u = new URL(String(url ?? "").trim());
  } catch {
    return "NOT_A_URL";
  }
  if (u.username || u.password) return "USERINFO_NOT_ALLOWED";
  if (u.protocol === "https:") return u.hostname ? null : "NO_HOST";
  if (u.protocol === "http:") return isLoopbackHost(u.hostname) ? null : "PLAINTEXT_NON_LOOPBACK";
  return "SCHEME_NOT_ALLOWED";
}

/** `scheme://host[:port]` plus `/…` when a path/query existed; never userinfo, path tokens, or query strings. */
export function redactUrl(url) {
  try {
    const u = new URL(String(url ?? "").trim());
    const rest = (u.pathname && u.pathname !== "/") || u.search || u.hash ? "/…" : "";
    return `${u.protocol}//${u.host}${rest}`;
  } catch {
    return "[invalid-url]";
  }
}

/** Strip anything URL-, token- or key-shaped from untrusted text (RPC error messages) before it is stored. */
export function sanitizeText(text, max = 160) {
  return String(text ?? "")
    .replace(/\b[a-z][a-z0-9+.-]*:\/\/[^\s"'<>]+/gi, (m) => redactUrl(m))
    .replace(/0x[0-9a-fA-F]{64,}/g, "0x[…]")
    .replace(/\b[A-Za-z0-9_-]{32,}\b/g, "[…]")
    .slice(0, max);
}

export const LIVE_READ_METHODS = Object.freeze(new Set([
  "eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_estimateGas", "eth_getTransactionCount",
  "eth_getBalance", "eth_getTransactionReceipt", "eth_getTransactionByHash", "eth_getCode", "eth_maxPriorityFeePerGas",
]));
export const SUBMIT_METHODS = Object.freeze(new Set([
  "eth_sendBundle", "eth_sendPrivateTransaction", "eth_sendPrivateRawTransaction", "eth_sendRawTransaction",
]));

function transportError(message) {
  return Object.assign(new LiveSignerError("RPC_TRANSPORT", sanitizeText(message)), { transport: true });
}

/** The revert payload of a JSON-RPC error, wherever the node put it. */
export function revertDataOf(err) {
  const cands = [err?.data, err?.data?.data, err?.data?.originalError?.data, err?.error?.data];
  for (const c of cands) if (typeof c === "string" && HEX_RE.test(c)) return lc(c);
  return null;
}

/**
 * POST one JSON body; returns the parsed JSON (throws a transport error on network / HTTP / parse failure).
 * `noRedirect: true` (OEV P4 round 2, Codex finding 6) sends with redirect "manual" and treats ANY 3xx (or an opaque
 * redirect) as a failed send, so a signed body and its auth header never follow a Location to another origin.
 */
export async function postJson(url, body, { fetchImpl = globalThis.fetch, timeoutMs = 4_000, headers = {}, noRedirect = false } = {}) {
  if (typeof fetchImpl !== "function") throw transportError("no fetch implementation");
  const text = typeof body === "string" ? body : JSON.stringify(body);
  let res;
  try {
    res = await fetchImpl(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...headers },
      body: text,
      signal: AbortSignal.timeout(timeoutMs),
      ...(noRedirect ? { redirect: "manual" } : {}),
    });
  } catch (err) {
    throw transportError(`request failed (${err?.name || "error"})`);
  }
  if (noRedirect && (res?.type === "opaqueredirect" || (res?.status >= 300 && res?.status < 400) || res?.redirected === true)) {
    throw Object.assign(transportError(`HTTP ${res?.status ?? "?"} redirect refused`), { redirect: true });
  }
  let out;
  try {
    out = await res.text();
  } catch {
    throw transportError("body read failed");
  }
  if (res.status === 429) throw Object.assign(transportError("HTTP 429 rate limited"), { rateLimited: true });
  let json;
  try {
    json = JSON.parse(out);
  } catch {
    throw transportError(`HTTP ${res.status}: answer is not JSON`);
  }
  if (!res.ok && !(json && typeof json === "object" && json.error)) throw transportError(`HTTP ${res.status}`);
  return json;
}

/**
 * A JSON-RPC client over one or more endpoints for the live READ plane (simulation, fees, nonces, receipts,
 * balances). Only LIVE_READ_METHODS pass; a send method throws before any I/O. A transport failure moves to the next
 * endpoint; a JSON-RPC error (e.g. a revert) is returned to the caller as a thrown error with `code` / `data` kept.
 */
/**
 * W68 round 4 (P2-3): a JSON-RPC error that belongs to the provider, not to the call: a rate limit (-32005), an
 * internal error (-32603), a resource that is unavailable or a request that timed out (-32002), or the same said in
 * words. Another endpoint (or the same one a moment later) can answer it. A contract revert (code 3, revert data, or
 * "execution reverted") is never one: every endpoint would give the same answer.
 * W68 round 6: read ONLY for unpinned, non-gating reads (session open, telemetry balances, receipts, nonces), where a
 * misread cannot lead to a broadcast. The simulation / profit-gate calls (eth_call, eth_estimateGas and, W68 round 7,
 * the OP Stack L1 / operator fee reads) are `pinned` and never consult it; executeOne's head read is transport-only and
 * never consults it either (createLiveReadRpc).
 */
const CALL_ERROR_WORDING_RE = /revert|invalid opcode|out of gas|gas required exceeds|insufficient funds|nonce/i;
export function isProviderRpcError(error) {
  if (!error || typeof error !== "object") return false;
  // W68 round 5 (P1): revert data anywhere a node puts it (even a bare "0x": a require with no reason string) is the call's own
  // answer. -32603 wrapping { code: 3, message: "execution reverted", data } (Infura / QuickNode / Bor / Anvil) is a
  // revert: failing it over to a lagging endpoint could simulate a doomed transaction as a success.
  if (revertDataOf(error) !== null) return false;
  for (const e of [error, error.data, error.data?.originalError, error.error]) {
    if (!e || typeof e !== "object") continue;
    if (Number(e.code) === 3 || CALL_ERROR_WORDING_RE.test(String(e.message ?? ""))) return false;
  }
  const code = Number(error.code);
  const msg = String(error.message ?? "");
  if (code === -32005 || code === -32603 || code === -32002) return true;
  return /rate.?limit|too many requests|limit exceeded|timeout|timed out|header not found|busy|overloaded|unavailable|internal error|upstream|capacity|try again|temporar/i.test(msg);
}

/**
 * W68 round 6: an answer that says the endpoint does not have the requested block (yet): a lagging endpoint asked for a
 * block it has not imported. Only a call pinned to one block (EIP-1898 { blockHash } or a block number) reads it; such
 * a call may then fail over, because every endpoint that answers at all answers for that same block (a node without
 * the state of that block, "missing trie node" / "state not available", is the same case). A revert-shaped
 * answer is never one. Misreading some other answer as this one is still safe: the next endpoint is asked for the
 * same pinned block, so it can only give the same answer or an error.
 */
const UNKNOWN_BLOCK_RE = /unknown block|header not found|block not found|missing block|could not be found|resource not found|block (?:is )?not (?:yet )?available|requested block|beyond (?:the )?(?:current )?head|state (?:is )?not available|missing trie node/i;
export function isUnknownBlockRpcError(error) {
  if (!error || typeof error !== "object") return false;
  if (revertDataOf(error) !== null) return false;
  for (const e of [error, error.data, error.data?.originalError, error.error]) {
    if (typeof e === "string" && CALL_ERROR_WORDING_RE.test(e)) return false;
    if (!e || typeof e !== "object") continue;
    if (Number(e.code) === 3 || CALL_ERROR_WORDING_RE.test(String(e.message ?? ""))) return false;
  }
  return Number(error.code) === -32001 || UNKNOWN_BLOCK_RE.test(String(error.message ?? ""));
}

/**
 * call(method, params, { pinned }):
 *   default   a transport failure or a provider error (isProviderRpcError) moves to the next endpoint; any other JSON-RPC
 *             error is the call's answer and is thrown. For reads whose misreading cannot lead to a broadcast (session
 *             open balanceOf, telemetry, receipts, nonces). Rollup fee reads are pinned since W68 round 7.
 *   pinned    W68 round 6, for the simulation / profit-gate calls of executeOne, whose params name the exact block the
 *             plan is signed against. Only a transport failure (network, HTTP, timeout, malformed answer) or an answer
 *             that the block is unknown (isUnknownBlockRpcError) moves to the next endpoint. ANY other JSON-RPC error, of
 *             whatever shape (-32603 with string / nested / JSON data, code 3, -32000, ...), is final for this call:
 *             thrown with `pinnedFinal`, never failed over, never retried. No error-shape classification sits between a
 *             revert and a broadcast.
 *   transportOnly  W68 round 7, for executeOne's head read: only a transport failure moves to the next endpoint; ANY
 *             JSON-RPC error is thrown as is and never moves `active`.
 *   start     the endpoint index to ask first (executeOne asks the endpoint whose head it accepted); default `active`.
 * W68 round 7: `active` (the endpoint asked first) returns to the primary (index 0) once primaryRetryMs has passed since
 * it moved off it, like the scan plane's makeFailoverRpc: one transient blip never pins every later read to a backup.
 * callWithIndex(...) is call(...) that also says which endpoint answered ({ result, idx }); callAt(idx, method, params)
 * asks exactly one endpoint once (no failover, `active` untouched).
 * W68 round 8 (P1-1): with `chainId`, an endpoint is asked anything only after its own eth_chainId answered that chain
 * id (verifyEndpoint(idx): lazily on first use, cached). An endpoint that fails in transport, or answers with a provider
 * / unknown-block error, loses its verification and is checked again before its next use: one that was silent at
 * session open, or comes back from an outage routed to another chain, can never serve a head, a simulation, a nonce or
 * a fallback read. A wrong chain id counts as that endpoint failing (WRONG_CHAIN, `wrongChain`); the next one is asked.
 * W68 round 9 (P1-2b): a verification also EXPIRES. A clean HTTP 200 never proves the endpoint is still on this chain
 * (a DNS / load-balancer / proxy reroute raises no error), so a verification older than verifyTtlMs (30 s) is taken
 * again, IN PARALLEL with the request it gates: the answer is used only if that eth_chainId still names this chain,
 * else it is discarded and the endpoint counts as failed. Between verifyTtlMs / 2 and verifyTtlMs the check is
 * refreshed in the background (not awaited), so an endpoint in steady use never waits on it.
 * Healthy path: no added sequential round trip; at most one background eth_chainId per endpoint per 15 s; an endpoint
 * idle for more than 30 s answers in max(its call, its eth_chainId) instead of its call alone.
 * W69 (#755 nit): a verification's age is the LARGER of the wall-clock (`now`) and the monotonic (`monoNow`) time since
 * it, and a wall clock that reads earlier than the verification expires it. A clock step (NTP) can only bring the
 * re-check forward, never keep a proof trusted for more than verifyTtlMs of real time.
 */
export function createLiveReadRpc(urls, { fetchImpl = globalThis.fetch, timeoutMs = 4_000, allow = LIVE_READ_METHODS, retryDelayMs = 150, primaryRetryMs = 30_000, now = () => Date.now(), monoNow = () => performance.now(), chainId = null, verifyTtlMs = DEFAULT_CHAIN_VERIFY_TTL_MS } = {}) {
  const list = (Array.isArray(urls) ? urls : [urls]).map((u) => String(u ?? "").trim()).filter(Boolean);
  if (!list.length) throw new LiveSignerError("NO_RPC", "no read RPC endpoint");
  for (const u of list) {
    const p = armedUrlProblem(u);
    if (p) throw new LiveSignerError("RPC_URL_REFUSED", `${redactUrl(u)}: ${p}`);
  }
  let id = 1;
  let active = 0;
  let movedAt = 0; // when `active` last moved off the primary
  const setActive = (idx) => {
    if (idx !== active) movedAt = now();
    active = idx;
  };
  const expectChain = chainId === null || chainId === undefined ? null : BigInt(chainId);
  // when each endpoint last answered eth_chainId == chainId, on both clocks { wall, mono } (null: never / failed since);
  // unused without chainId
  const verifiedAt = list.map(() => null);
  const ttl = Number.isSafeInteger(verifyTtlMs) && verifyTtlMs > 0 ? verifyTtlMs : DEFAULT_CHAIN_VERIFY_TTL_MS;
  const ageOf = (idx) => {
    const v = verifiedAt[idx];
    if (v === null) return Infinity;
    const wall = now() - v.wall;
    return wall < 0 ? Infinity : Math.max(wall, monoNow() - v.mono); // NaN (a broken clock) reads as expired below
  };
  const fresh = (idx) => expectChain === null || ageOf(idx) < ttl;
  const verifying = new Map();
  const unverify = (idx) => {
    if (expectChain !== null) verifiedAt[idx] = null;
  };
  // an error answer that says the endpoint (not the call) is unwell: it is checked again before its next use
  const noteErrorAnswer = (idx, rpcError) => {
    if (isProviderRpcError(rpcError) || isUnknownBlockRpcError(rpcError)) unverify(idx);
  };
  /** Resolves true once endpoint idx answered eth_chainId == chainId; throws (transport / WRONG_CHAIN) otherwise. */
  function verifyEndpoint(idx, { force = false } = {}) {
    if (!force && fresh(idx)) return Promise.resolve(true);
    if (!verifying.has(idx)) {
      verifying.set(idx, (async () => {
        try {
          const out = await postJson(list[idx], { jsonrpc: "2.0", id: id++, method: "eth_chainId", params: [] }, { fetchImpl, timeoutMs });
          if (!out || typeof out !== "object" || Array.isArray(out) || out.error || !("result" in out)) throw transportError("eth_chainId not answered");
          let got;
          try {
            got = parseQuantity(out.result, "eth_chainId");
          } catch {
            throw transportError("eth_chainId malformed");
          }
          if (got !== expectChain) {
            throw Object.assign(new LiveSignerError("WRONG_CHAIN", `read endpoint ${idx} answered chain id ${got}, not ${expectChain}`), { wrongChain: true });
          }
          verifiedAt[idx] = { wall: now(), mono: monoNow() };
          return true;
        } catch (err) {
          unverify(idx);
          throw err;
        } finally {
          verifying.delete(idx);
        }
      })());
    }
    return verifying.get(idx);
  }
  /**
   * W68 round 9: one request to endpoint idx, gated on its chain id. Fresh (< ttl / 2): the request alone. Ageing
   * (ttl / 2 .. ttl): the request alone, plus a background re-check. Never verified, or failed since (round 8): the
   * check first, then the request (that endpoint is never even asked until it proves its chain). Expired (verified
   * once, idle > ttl): the re-check runs in parallel with the request and the answer is discarded (the check's error
   * thrown) unless the check passes.
   */
  async function gatedPost(idx, body) {
    const age = expectChain === null ? 0 : ageOf(idx);
    if (age < ttl / 2) return postJson(list[idx], body, { fetchImpl, timeoutMs });
    if (age < ttl) {
      verifyEndpoint(idx, { force: true }).catch(() => {}); // a failure unverifies it before its next use
      return postJson(list[idx], body, { fetchImpl, timeoutMs });
    }
    if (verifiedAt[idx] === null) {
      await verifyEndpoint(idx);
      return postJson(list[idx], body, { fetchImpl, timeoutMs });
    }
    const [check, answer] = await Promise.allSettled([verifyEndpoint(idx), postJson(list[idx], body, { fetchImpl, timeoutMs })]);
    if (check.status === "rejected") throw check.reason;
    if (answer.status === "rejected") throw answer.reason;
    return answer.value;
  }
  async function callWithIndex(method, params = [], { pinned = false, transportOnly = false, start = null } = {}) {
    if (!allow.has(method)) throw new LiveSignerError("METHOD_NOT_ALLOWED", `${String(method).slice(0, 40)} is not a live read method`);
    // W68 round 7: back to the primary once primaryRetryMs has passed since `active` moved off it
    if (active !== 0 && now() - movedAt >= primaryRetryMs) active = 0;
    let lastErr = null;
    // a provider error fails over to the next endpoint; with a single endpoint it is asked once more after a short pause
    const attempts = list.length === 1 ? 2 : list.length;
    // every endpoint is tried once from the one that last answered (or the one the caller names), whatever `active` becomes
    const first = Number.isSafeInteger(start) && start >= 0 && start < list.length ? start : active;
    for (let attempt = 0; attempt < attempts; attempt++) {
      if (attempt >= list.length) {
        if (!lastErr?.provider) break;
        await new Promise((r) => setTimeout(r, retryDelayMs));
      }
      const idx = (first + attempt) % list.length;
      let out;
      try {
        // W68 round 8/9: never use an answer from an endpoint not (recently) proven to be on this chain
        out = await gatedPost(idx, { jsonrpc: "2.0", id: id++, method, params });
      } catch (err) {
        unverify(idx);
        lastErr = err;
        continue;
      }
      if (!out || typeof out !== "object" || Array.isArray(out)) {
        unverify(idx);
        lastErr = transportError("malformed JSON-RPC answer");
        continue;
      }
      if (out.error) {
        const e = new LiveSignerError("RPC_ERROR", sanitizeText(out.error.message ?? "rpc error"));
        e.rpcCode = out.error.code;
        e.data = out.error.data;
        noteErrorAnswer(idx, out.error);
        if (pinned) {
          if (isUnknownBlockRpcError(out.error)) {
            // a lagging endpoint: it does not have the pinned block yet, so another one is asked for that same block
            e.unknownBlock = true;
            e.provider = true; // a single URL is asked once more after a short pause
            lastErr = e;
            continue;
          }
          e.pinnedFinal = true; // the answer for this block, whatever its shape: final, no failover
          throw e;
        }
        if (transportOnly) throw e; // W68 round 7 (head read): an error answer is final and never moves `active`
        if (isProviderRpcError(out.error)) {
          // the provider's error, in an HTTP 200: try the next endpoint instead of failing the call
          e.provider = true;
          lastErr = e;
          continue;
        }
        setActive(idx); // the call's own answer (a revert): this endpoint is healthy
        throw e;
      }
      if (!("result" in out)) {
        unverify(idx);
        lastErr = transportError("JSON-RPC answer has no result");
        continue;
      }
      setActive(idx); // only an endpoint that gave a usable answer becomes the one asked first next time
      return { result: out.result, idx };
    }
    throw lastErr ?? transportError("no endpoint answered");
  }
  const call = async (method, params = [], opts = {}) => (await callWithIndex(method, params, opts)).result;
  /** One endpoint, one attempt: no failover, no retry, `active` untouched. Any error (transport or JSON-RPC) is thrown. */
  async function callAt(idx, method, params = []) {
    if (!allow.has(method)) throw new LiveSignerError("METHOD_NOT_ALLOWED", `${String(method).slice(0, 40)} is not a live read method`);
    if (!Number.isSafeInteger(idx) || idx < 0 || idx >= list.length) throw new LiveSignerError("NO_RPC", "no such read endpoint");
    let out;
    try {
      out = await gatedPost(idx, { jsonrpc: "2.0", id: id++, method, params });
    } catch (err) {
      unverify(idx);
      throw err;
    }
    if (!out || typeof out !== "object" || Array.isArray(out)) {
      unverify(idx);
      throw transportError("malformed JSON-RPC answer");
    }
    if (out.error) {
      const e = new LiveSignerError("RPC_ERROR", sanitizeText(out.error.message ?? "rpc error"));
      e.rpcCode = out.error.code;
      e.data = out.error.data;
      noteErrorAnswer(idx, out.error);
      throw e;
    }
    if (!("result" in out)) {
      unverify(idx);
      throw transportError("JSON-RPC answer has no result");
    }
    return out.result;
  }
  return {
    call, callWithIndex, callAt, verifyEndpoint, endpoints: list.map(redactUrl), size: list.length,
    isVerified: (idx) => expectChain === null || ageOf(idx) < ttl,
    get activeIndex() {
      return active;
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Private builder / sequencer submission
// ---------------------------------------------------------------------------------------------------------------
const ALREADY_KNOWN_RE = /already known|known transaction|already imported|already exists|already in (?:the )?(?:mempool|pool)/i;

/** An allowlisted code for a rejection (untrusted relay text is classified, never copied). */
export function submitErrorCode(err) {
  const msg = String(err?.message ?? "");
  if (err?.code === "HASH_MISMATCH") return "HASH_MISMATCH";
  if (err?.rateLimited) return "RATE_LIMITED";
  if (err?.redirect) return "REDIRECT_REFUSED";
  if (err?.transport) return "TRANSPORT_ERROR";
  if (/nonce too low|old nonce/i.test(msg)) return "NONCE_TOO_LOW";
  if (/nonce too high|nonce gap/i.test(msg)) return "NONCE_TOO_HIGH";
  if (/insufficient funds/i.test(msg)) return "INSUFFICIENT_FUNDS";
  if (/underpriced|fee too low|replacement/i.test(msg)) return "UNDERPRICED";
  if (/signature|unauthori[sz]ed|forbidden/i.test(msg)) return "AUTH_REJECTED";
  return "REJECTED";
}

function defaultRelayMethod(name) {
  const n = lc(name);
  if (n.includes("protect")) return "eth_sendPrivateTransaction";
  if (n.includes("beaver") && n.includes("raw")) return "eth_sendPrivateRawTransaction";
  return "eth_sendBundle";
}

/**
 * Relays from `name=url[|method],...` or a JSON array of { name, url, method }. Every URL must pass armedUrlProblem;
 * the method must be a submit method. Throws (URL redacted) on any bad entry.
 */
export function parseRelayList(raw) {
  const s = String(raw ?? "").trim();
  if (!s) return [];
  let rows;
  if (s.startsWith("[")) {
    try {
      rows = JSON.parse(s);
    } catch {
      throw new LiveSignerError("RELAYS_INVALID", "relay JSON is not valid JSON");
    }
    if (!Array.isArray(rows)) throw new LiveSignerError("RELAYS_INVALID", "relay JSON must be an array");
  } else {
    rows = s.split(",").map((part) => part.trim()).filter(Boolean).map((part) => {
      const eq = part.indexOf("=");
      if (eq <= 0) throw new LiveSignerError("RELAYS_INVALID", "relay entries are name=url[|method]");
      const name = part.slice(0, eq).trim();
      const [url, method] = part.slice(eq + 1).split("|").map((x) => x.trim());
      return { name, url, method };
    });
  }
  if (rows.length > 16) throw new LiveSignerError("RELAYS_INVALID", "at most 16 relays per chain");
  return rows.map((r, i) => {
    const name = String(r?.name ?? "").trim();
    if (!/^[A-Za-z0-9_.-]{1,32}$/.test(name)) throw new LiveSignerError("RELAYS_INVALID", `relay #${i} needs a short name`);
    const p = armedUrlProblem(r?.url);
    if (p) throw new LiveSignerError("RELAY_URL_REFUSED", `${name} ${redactUrl(r?.url)}: ${p}`);
    const method = r?.method ? String(r.method).trim() : defaultRelayMethod(name);
    if (!SUBMIT_METHODS.has(method)) throw new LiveSignerError("RELAYS_INVALID", `${name}: ${method.slice(0, 40)} is not a submit method`);
    return Object.freeze({ name, url: String(r.url).trim(), method, endpoint: redactUrl(r.url) });
  });
}

export function parseUrlList(raw) {
  return String(raw ?? "").split(",").map((x) => x.trim()).filter(Boolean);
}

/**
 * Default private-relay bundle window, in blocks (<PREFIX>_BUNDLE_BLOCKS, 1..25). One block: an unlanded bundle keeps
 * the chain's single in-flight slot until head > maxBlockNumber + 1 (free again 3 heads after the send, not 5), and
 * the base-fee / L1-fee bounds are carried over one block (x1.125, not x1.42), leaving more room for the bid.
 * Every window-derived value (targets, maxBlockNumber, journal record, fee bounds, expiry) reads this one number.
 */
export const DEFAULT_BUNDLE_BLOCKS = 1;

/**
 * OEV P4: why one eth_sendBundle element may not be sent, or null. eth_sendBundle carries signed raw transactions only;
 * a `{hash}` reference (or a bare 32-byte hash) to a transaction the bundle does not carry is valid only in MEV-Share
 * mev_sendBundle (submitBackrunBundle), never in eth_sendBundle.
 */
export function ethSendBundleTxProblem(tx) {
  if (tx && typeof tx === "object" && Object.hasOwn(tx, "hash")) return "BUNDLE_HASH_NEEDS_MEVSHARE";
  if (typeof tx !== "string" || !HEX_RE.test(tx) || tx.length <= 4) return "BUNDLE_TX_NOT_RAW";
  if (HASH_RE.test(tx)) return "BUNDLE_HASH_NEEDS_MEVSHARE";
  return null;
}

/**
 * The submission plane of one chain. mode "relays": the signed transaction goes ONLY to private builders
 * (eth_sendBundle per target block head+1..head+bundleBlocks, eth_sendPrivateTransaction with maxBlockNumber,
 * eth_sendPrivateRawTransaction, or a builder's private eth_sendRawTransaction), each request carrying
 * X-Flashbots-Signature. mode "sequencer": eth_sendRawTransaction to the explicitly configured sequencer endpoints.
 * mode "public": eth_sendRawTransaction to public RPCs, only with the chain's explicit opt-in (checked by the config).
 */
export function createSubmitter({
  chainId, mode, relays = [], sequencerUrls = [], publicUrls = [], authSigner = null, fetchImpl = globalThis.fetch,
  timeoutMs = 2_500, bundleBlocks = DEFAULT_BUNDLE_BLOCKS,
}) {
  if (!["relays", "sequencer", "public"].includes(mode)) throw new LiveSignerError("SUBMIT_MODE_INVALID", String(mode).slice(0, 20));
  const seq = (mode === "sequencer" ? sequencerUrls : mode === "public" ? publicUrls : []).map((u) => String(u).trim()).filter(Boolean);
  for (const u of seq) {
    const p = armedUrlProblem(u);
    if (p) throw new LiveSignerError("SUBMIT_URL_REFUSED", `${redactUrl(u)}: ${p}`);
  }
  if (mode === "relays" && !relays.length) throw new LiveSignerError("NO_PRIVATE_RELAY", `chain ${chainId} has no private relay`);
  if (mode !== "relays" && !seq.length) throw new LiveSignerError("NO_SUBMIT_ENDPOINT", `chain ${chainId} ${mode} mode has no endpoint`);
  if (mode === "relays" && !authSigner) throw new LiveSignerError("NO_RELAY_AUTH", "relays need an X-Flashbots-Signature signer");
  const blocks = Math.max(1, Math.min(25, Math.floor(Number(bundleBlocks) || DEFAULT_BUNDLE_BLOCKS)));
  let id = 1;

  async function rpcPost(url, method, params, { sign }) {
    const body = JSON.stringify({ jsonrpc: "2.0", id: id++, method, params });
    const headers = sign && authSigner ? { "X-Flashbots-Signature": flashbotsSignatureHeader(authSigner, body) } : {};
    const out = await postJson(url, body, { fetchImpl, timeoutMs, headers });
    if (!out || typeof out !== "object" || Array.isArray(out)) throw transportError("malformed JSON-RPC answer");
    if (out.error) throw new LiveSignerError("RELAY_ERROR", sanitizeText(out.error.message ?? "rpc error"));
    if (!("result" in out)) throw transportError("JSON-RPC answer has no result");
    return out.result;
  }

  async function sendRaw(url, method, rawTx, txHash, sign) {
    try {
      const r = await rpcPost(url, method, [rawTx], { sign });
      if (method === "eth_sendRawTransaction" && (typeof r !== "string" || lc(r) !== lc(txHash))) {
        throw Object.assign(new LiveSignerError("HASH_MISMATCH", "endpoint answered another hash"), { code: "HASH_MISMATCH" });
      }
      return { ok: true };
    } catch (err) {
      if (!err?.transport && err?.code !== "HASH_MISMATCH" && ALREADY_KNOWN_RE.test(String(err?.message ?? ""))) return { ok: true, alreadyKnown: true };
      return { ok: false, code: submitErrorCode(err) };
    }
  }

  /** Submit once to every configured target in parallel; resolves when all answered (never throws). */
  async function submit({ rawTx, txHash, headBlock }) {
    const head = typeof headBlock === "bigint" ? headBlock : BigInt(headBlock ?? 0);
    const targetBlocks = Array.from({ length: blocks }, (_, i) => head + 1n + BigInt(i));
    const maxBlockNumber = head + BigInt(blocks);
    const attempts = [];
    const bundleProblem = ethSendBundleTxProblem(rawTx);
    if (mode === "relays") {
      for (const r of relays) {
        if (r.method === "eth_sendBundle" && bundleProblem) {
          // OEV P4: refused before any I/O (only mev_sendBundle may reference a transaction it does not carry)
          attempts.push({ name: r.name, endpoint: r.endpoint, method: r.method, ok: false, code: bundleProblem });
        } else if (r.method === "eth_sendBundle") {
          for (const b of targetBlocks) {
            attempts.push((async () => {
              try {
                await rpcPost(r.url, "eth_sendBundle", [{ txs: [rawTx], blockNumber: toQuantity(b), revertingTxHashes: [] }], { sign: true });
                return { name: r.name, endpoint: r.endpoint, method: r.method, block: b.toString(), ok: true };
              } catch (err) {
                return { name: r.name, endpoint: r.endpoint, method: r.method, block: b.toString(), ok: false, code: submitErrorCode(err) };
              }
            })());
          }
        } else if (r.method === "eth_sendPrivateTransaction") {
          attempts.push((async () => {
            try {
              await rpcPost(r.url, r.method, [{ tx: rawTx, maxBlockNumber: toQuantity(maxBlockNumber), preferences: { fast: true } }], { sign: true });
              return { name: r.name, endpoint: r.endpoint, method: r.method, ok: true };
            } catch (err) {
              if (!err?.transport && ALREADY_KNOWN_RE.test(String(err?.message ?? ""))) return { name: r.name, endpoint: r.endpoint, method: r.method, ok: true, alreadyKnown: true };
              return { name: r.name, endpoint: r.endpoint, method: r.method, ok: false, code: submitErrorCode(err) };
            }
          })());
        } else {
          attempts.push(sendRaw(r.url, r.method, rawTx, txHash, true).then((x) => ({ name: r.name, endpoint: r.endpoint, method: r.method, ...x })));
        }
      }
    } else {
      for (const u of seq) {
        attempts.push(sendRaw(u, "eth_sendRawTransaction", rawTx, txHash, false).then((x) => ({ name: mode, endpoint: redactUrl(u), method: "eth_sendRawTransaction", ...x })));
      }
    }
    const results = await Promise.all(attempts);
    const accepted = results.filter((r) => r.ok);
    return {
      ok: accepted.length > 0,
      mode,
      txHash: lc(txHash),
      targetBlocks: mode === "relays" ? targetBlocks.map(String) : [],
      maxBlockNumber: mode === "relays" ? maxBlockNumber : null,
      accepted: accepted.length,
      results,
    };
  }

  return {
    mode,
    chainId,
    bundleBlocks: blocks,
    // true only when every target drops the transaction after its block window (bundles / private tx with
    // maxBlockNumber); a builder's private eth_sendRawTransaction pool has no such expiry
    expiring: mode === "relays" && relays.every((r) => r.method === "eth_sendBundle" || r.method === "eth_sendPrivateTransaction"),
    endpoints: mode === "relays" ? relays.map((r) => `${r.name}:${r.endpoint}`) : seq.map(redactUrl),
    submit,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// OEV P4: MEV-Share backrun bundles (mev_sendBundle v0.1), DISARMED unless <armedKey>=1 AND <PREFIX>_BACKRUN_BUNDLE_ARMED=1
// Sources: docs.flashbots.net/flashbots-auction/advanced/rpc-endpoint (mev_sendBundle, X-Flashbots-Signature),
// docs.flashbots.net/flashbots-mev-share/searchers/understanding-bundles ({hash} bodies may not use `privacy`),
// docs.flashbots.net/flashbots-mev-share/searchers/sending-bundles (one backrun tx per bundle since 2025-10-20).
// ---------------------------------------------------------------------------------------------------------------
/** Pinned submit endpoint (the Chainlink SVR searcher guide and the rpc-endpoint page; never configurable). */
export const MEVSHARE_RELAY_URL = "https://relay.flashbots.net";
export const MEVSHARE_CHAIN_ID = 1;
export const MEVSHARE_BUNDLE_VERSION = "v0.1";
/** block..maxBlock covers at most this many blocks (the Chainlink SVR sample targets the next 1-4 blocks). */
export const MEVSHARE_MAX_BLOCK_SPAN = 4n;
export const BACKRUN_BUNDLE_KIND = "MEVSHARE_BACKRUN";

/** Deterministic bundle id: keccak256(targetTxHash || ourTxHash || uint256(block)). */
export function backrunBundleId(targetTxHash, ourTxHash, block) {
  return keccak256Hex(concatBytes(hexToBytes(lc(targetTxHash)), hexToBytes(lc(ourTxHash)), bigintToBytes(BigInt(block), 32)));
}

/** The exact mev_sendBundle params: the target first, our ONE signed tx after it (backrun only); no privacy, no validity. */
export function mevShareBackrunParams({ targetTxHash, rawTx, block, maxBlock }) {
  return {
    version: MEVSHARE_BUNDLE_VERSION,
    inclusion: { block: toQuantity(block), maxBlock: toQuantity(maxBlock) },
    body: [{ hash: lc(targetTxHash) }, { tx: lc(rawTx), canRevert: false }],
  };
}

/** Owner-set per-transaction bid cap of a bundle-only tx (integer wei; unset = 0, and 0 refuses every bundle). */
export function bundleOnlyMaxBidWei(env, prefix, chainId) {
  const raw = String(env?.[`${prefix}_BUNDLE_ONLY_MAX_BID_WEI_${chainId}`] ?? "").trim();
  if (!raw) return 0n;
  if (!/^\d{1,30}$/.test(raw)) throw new LiveSignerError("CONFIG_INVALID", `${prefix}_BUNDLE_ONLY_MAX_BID_WEI_${chainId} must be an integer (wei)`);
  return BigInt(raw);
}

/**
 * submitBackrunBundle({ targetTxHash, rawTx, block, maxBlock, headBlock, coinbaseBidWei }): every check runs before
 * any I/O and refuses by throwing LiveSignerError (nothing journaled, nothing sent): both arming flags read at call
 * time, HALT probe, chain 1 only, a 32-byte target hash, a strict type-2 rawTx on chain 1 that is not the target and
 * is signed by one of `signerAddresses` (every funds/signing address this bot configures; the reputation key may be
 * none of them), block > headBlock and a <= 4-block window, an explicitly declared coinbaseBidWei (the plan's direct
 * fee-recipient payment) that bounds the tx's native value, bid = gasLimit x maxPriorityFee + coinbaseBidWei <=
 * <PREFIX>_BUNDLE_ONLY_MAX_BID_WEI_<chainId> (> 0), and the worst-case fee gasLimit x maxFeePerGas <= maxTxCostWei.
 * Then lookup first: the same bundle id after a restart is BACKRUN_ALREADY_SENT, any other unresolved record blocks;
 * an O_EXCL claim file per bundle id lets exactly one process past; the journal record is durable BEFORE the one
 * signed POST; flags and HALT are re-read after the journal write, immediately before the POST (a late refusal settles
 * the never-sent record, or marks it NOT_SENT when the journal cannot settle; a NOT_SENT record blocks nothing, and its
 * claim keeps that bundle id refused). The POST never follows a redirect (a 3xx is a failed send). A failed or
 * unanswered send counts as spent: the record and the claim stay until reconciled, never resent.
 */
export function createBackrunBundleSubmitter({
  env, prefix, armedKey, chainId, authSigner, signerAddresses, journal, maxTxCostWei, haltFiles, fetchImpl = globalThis.fetch,
  timeoutMs = 2_500, fsImpl = fs, now = () => Date.now(), claimDir = typeof journal?.file === "string" ? path.dirname(journal.file) : null,
}) {
  if (!authSigner || typeof authSigner.signPersonalMessage !== "function" || !isValidAddress(authSigner.address)) {
    throw new LiveSignerError("NO_RELAY_AUTH", "mev_sendBundle needs the dedicated X-Flashbots-Signature reputation key");
  }
  if (!journal || ["load", "record", "blockReason", "write", "update"].some((k) => typeof journal[k] !== "function")) {
    throw new LiveSignerError("CONFIG_INVALID", "a pending journal is required");
  }
  if (!Array.isArray(haltFiles)) throw new LiveSignerError("CONFIG_INVALID", "haltFiles must be a list");
  if (typeof maxTxCostWei !== "bigint" || maxTxCostWei <= 0n) throw new LiveSignerError("CONFIG_INVALID", "maxTxCostWei must be a positive BigInt");
  if (!/^[A-Z][A-Z0-9_]{0,31}$/.test(String(prefix)) || typeof armedKey !== "string" || !armedKey) throw new LiveSignerError("CONFIG_INVALID", "prefix and armedKey");
  // Round 2 (Codex finding 5): the reputation key is bound against EVERY configured funds/signing key, not only the tx's
  if (!Array.isArray(signerAddresses) || signerAddresses.length === 0 || !signerAddresses.every((a) => isValidAddress(a))) {
    throw new LiveSignerError("CONFIG_INVALID", "signerAddresses must list every funds/signing address of this bot");
  }
  const funds = new Set(signerAddresses.map(lc));
  if (funds.has(lc(authSigner.address))) throw new LiveSignerError("RELAY_AUTH_IS_FUNDS_KEY", "the reputation key must never be a funds/signing key");
  // Round 2 (Codex finding 4): one O_EXCL claim file per bundle id, next to the journal
  if (typeof claimDir !== "string" || !claimDir) throw new LiveSignerError("CONFIG_INVALID", "claimDir (or a journal with a file path) is required");
  const P = prefix;
  const refuse = (code, msg) => { throw new LiveSignerError(code, msg); };
  const gateProblem = () => {
    if (env?.[armedKey] !== "1" || env?.[`${P}_BACKRUN_BUNDLE_ARMED`] !== "1") {
      return ["BACKRUN_BUNDLE_DISARMED", `${armedKey} and ${P}_BACKRUN_BUNDLE_ARMED must both be 1`];
    }
    const halt = probeHalt(haltFiles, { fsImpl });
    return halt.halted ? ["HALTED", halt.reason] : null;
  };
  /** Atomically create the claim of `bundleId` (O_CREAT|O_EXCL, fsync'd); a second claimant gets EEXIST. */
  const claimBundle = (bundleId, rec) => {
    const file = path.join(claimDir, `.backrun_claim_${chainId}_${bundleId.slice(2)}.json`);
    let fd;
    try {
      fsImpl.mkdirSync(claimDir, { recursive: true });
      fd = fsImpl.openSync(file, "wx", 0o600);
    } catch (err) {
      if (err?.code === "EEXIST") refuse("BACKRUN_ALREADY_CLAIMED", `${bundleId} is claimed by another submission`);
      refuse("BACKRUN_CLAIM_FAILED", `claim not created (${err?.code || "error"}); nothing was sent`);
    }
    try {
      fsImpl.writeSync(fd, `${JSON.stringify(rec)}\n`);
      fsImpl.fsyncSync(fd);
    } catch {
      // the exclusive directory entry already exists: the claim holds even if its body is incomplete
    } finally {
      fsImpl.closeSync(fd);
    }
    return file;
  };
  let id = 1;

  async function submitBackrunBundle({ targetTxHash, rawTx, block, maxBlock, headBlock, coinbaseBidWei } = {}) {
    const gate = gateProblem();
    if (gate) refuse(...gate);
    if (chainId !== MEVSHARE_CHAIN_ID) refuse("MEVSHARE_CHAIN_UNSUPPORTED", `chain ${chainId}`);
    if (typeof targetTxHash !== "string" || !HASH_RE.test(targetTxHash) || /^0x0{64}$/.test(targetTxHash)) {
      refuse("BACKRUN_TARGET_HASH_INVALID", "the target must be a non-zero 32-byte transaction hash");
    }
    if (typeof rawTx !== "string" || !HEX_RE.test(rawTx)) refuse("BACKRUN_TX_INVALID", "rawTx must be signed 0x hex");
    let parsed;
    try {
      parsed = parseSignedEip1559(rawTx);
    } catch (err) {
      refuse("BACKRUN_TX_INVALID", err?.code ?? "unparseable");
    }
    const t = parsed.tx;
    const target = lc(targetTxHash);
    if (t.chainId !== BigInt(MEVSHARE_CHAIN_ID)) refuse("BACKRUN_TX_CHAIN_MISMATCH", `tx chain ${t.chainId}`);
    if (lc(parsed.hash) === target) refuse("BACKRUN_TARGET_IS_OURS", "the target must be another transaction");
    if (lc(parsed.from) === lc(authSigner.address)) refuse("RELAY_AUTH_IS_FUNDS_KEY", "the reputation key must never sign transactions");
    if (!funds.has(lc(parsed.from))) refuse("BACKRUN_TX_SIGNER_UNKNOWN", "the tx must be signed by a configured funds key");
    // Round 2 (Codex finding 2): the direct fee-recipient payment must be declared explicitly (no default) and bound
    // every native wei the tx can move (its value), so an undeclared transfer can never ride outside the bid cap
    if (coinbaseBidWei === undefined) refuse("BACKRUN_COINBASE_UNDECLARED", "coinbaseBidWei must be declared (0n when the plan pays none)");
    for (const [n, v] of [["block", block], ["maxBlock", maxBlock], ["headBlock", headBlock], ["coinbaseBidWei", coinbaseBidWei]]) {
      if (typeof v !== "bigint" || v < 0n) refuse("BACKRUN_INPUT_INVALID", `${n} must be a non-negative BigInt`);
    }
    if (t.value > coinbaseBidWei) refuse("BACKRUN_COINBASE_UNBOUNDED", `tx value ${t.value} > declared coinbaseBidWei ${coinbaseBidWei}`);
    if (block <= headBlock) refuse("BACKRUN_TARGET_BLOCK_STALE", `block ${block} <= head ${headBlock}`);
    if (maxBlock < block || maxBlock - block >= MEVSHARE_MAX_BLOCK_SPAN) refuse("BACKRUN_BLOCK_WINDOW_INVALID", `${block}..${maxBlock}`);
    const cap = bundleOnlyMaxBidWei(env, P, chainId);
    const bidWei = t.gasLimit * t.maxPriorityFeePerGas + coinbaseBidWei;
    if (cap === 0n) refuse("BUNDLE_BID_CAP_ZERO", `${P}_BUNDLE_ONLY_MAX_BID_WEI_${chainId} is 0 (owner-set; ships 0)`);
    if (bidWei > cap) refuse("BUNDLE_BID_ABOVE_CAP", `bid ${bidWei} > cap ${cap}`);
    // Round 2 (Codex finding 1): EIP-1559 charges up to gasLimit x maxFeePerGas whatever tip survives; bound the worst case
    const worstFeeWei = t.gasLimit * t.maxFeePerGas;
    if (worstFeeWei > maxTxCostWei) refuse("TX_COST_ABOVE_CAP", `worst-case fee ${worstFeeWei} > maxTxCostWei ${maxTxCostWei}`);
    const ourHash = lc(parsed.hash);
    const bundleId = backrunBundleId(target, ourHash, block);
    journal.load();
    if (journal.record()?.bundleId === bundleId) refuse("BACKRUN_ALREADY_SENT", bundleId);
    const blocked = journal.blockReason();
    if (blocked) refuse("BACKRUN_JOURNAL_BLOCKED", blocked);
    claimBundle(bundleId, { pid: process.pid, bundleId, txHash: ourHash, chainId, claimedAtMs: now() });
    const ok = journal.write({
      hash: ourHash, nonce: Number(t.nonce), from: parsed.from, chainId, kind: BACKRUN_BUNDLE_KIND, bundleId, targetTxHash: target,
      block: block.toString(), maxBlock: maxBlock.toString(), bidWei: bidWei.toString(), journaledAtMs: now(), status: "SENDING",
    });
    if (!ok) refuse("JOURNAL_WRITE_FAILED", "nothing was sent");
    const body = JSON.stringify({ jsonrpc: "2.0", id: id++, method: "mev_sendBundle", params: [mevShareBackrunParams({ targetTxHash: target, rawTx, block, maxBlock })] });
    const headers = { "X-Flashbots-Signature": flashbotsSignatureHeader(authSigner, body) };
    // Round 2 (Codex finding 3): flags and HALT again AFTER the journal write, with no await before the transport call
    const late = gateProblem();
    if (late) {
      const settled = typeof journal.settle === "function" && journal.settle(ourHash) === true;
      if (!settled) journal.update({ status: "NOT_SENT", code: late[0] });
      refuse(...late);
    }
    let outcome;
    try {
      const out = await postJson(MEVSHARE_RELAY_URL, body, { fetchImpl, timeoutMs, headers, noRedirect: true });
      if (out?.error) throw new LiveSignerError("RELAY_ERROR", sanitizeText(out.error.message ?? "rpc error"));
      const bh = out?.result?.bundleHash;
      outcome = typeof bh === "string" && HASH_RE.test(bh) ? { ok: true, bundleHash: lc(bh) } : { ok: false, code: "BUNDLE_HASH_MISSING" };
    } catch (err) {
      outcome = { ok: false, code: submitErrorCode(err) };
    }
    journal.update({ status: outcome.ok ? "SENT" : "SEND_FAILED", ...(outcome.ok ? { bundleHash: outcome.bundleHash } : { code: outcome.code }) });
    return Object.freeze({ ...outcome, bundleId, txHash: ourHash, targetTxHash: target, block, maxBlock, bidWei, endpoint: MEVSHARE_RELAY_URL });
  }

  return Object.freeze({ chainId, endpoint: MEVSHARE_RELAY_URL, capabilities: Object.freeze({ backrunBundle: true }), submitBackrunBundle });
}

// ---------------------------------------------------------------------------------------------------------------
// Durable pre-send journal (one unresolved record per (chain, signer); a record blocks every other send)
// ---------------------------------------------------------------------------------------------------------------
export function pendingJournalPath(stateDir, chainId, address) {
  return path.join(stateDir, `live_pending_tx_${chainId}_${lc(address)}.json`);
}

function fsyncWrite(fsImpl, file, text) {
  fsImpl.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  const fd = fsImpl.openSync(tmp, "w");
  try {
    fsImpl.writeSync(fd, text);
    fsImpl.fsyncSync(fd);
  } finally {
    fsImpl.closeSync(fd);
  }
  fsImpl.renameSync(tmp, file);
  try {
    const dfd = fsImpl.openSync(path.dirname(file), "r");
    try {
      fsImpl.fsyncSync(dfd);
    } finally {
      fsImpl.closeSync(dfd);
    }
  } catch {
    // directory fsync is unsupported on Windows; the file itself was fsync'd before the rename
  }
}

/**
 * Round 3 (Codex REQUEST_CHANGES at 49ed30e8): a backrun record whose status is NOT_SENT was refused by the late gate
 * BEFORE its POST (the only place that status is written), so it provably never left the process. The journal treats
 * it as no record: it blocks no other send of this signer and needs no reconcile; the file stays as evidence until the
 * next write replaces it, and the bundle id's O_EXCL claim keeps that id from ever being POSTed. Every other record
 * (SENDING = unknown, SENT, SEND_FAILED, any EOA record) still blocks until reconciled.
 */
const isProvablyUnsentRecord = (r) => r?.kind === BACKRUN_BUNDLE_KIND && r?.status === "NOT_SENT";

/**
 * The durable pending-transaction journal of one (chain, signer). write() persists (fsync + atomic rename + read-back)
 * BEFORE a signed transaction is handed to any endpoint; settle() removes it only once its outcome is known on chain
 * (or it provably never left the process). While a record or a corrupt file exists, blockReason() refuses every send;
 * a provably unsent backrun record (isProvablyUnsentRecord) counts as no record.
 */
export function createPendingJournal(file, { fsImpl = fs } = {}) {
  let record = null;
  let corrupt = null;
  const readFile = () => {
    let raw;
    try {
      raw = fsImpl.readFileSync(file, "utf8");
    } catch (err) {
      return err?.code === "ENOENT" ? { none: true } : { corrupt: `unreadable (${err?.code || "error"})` };
    }
    try {
      const r = JSON.parse(raw);
      const ok = r && r.schema === PENDING_TX_SCHEMA && HASH_RE.test(String(r.hash)) && Number.isSafeInteger(r.nonce) && r.nonce >= 0
        && ADDRESS_RE.test(String(r.from)) && Number.isSafeInteger(r.chainId) && r.chainId > 0;
      return ok ? { record: r } : { corrupt: "an invalid record" };
    } catch {
      return { corrupt: "not valid JSON" };
    }
  };
  return {
    file,
    load() {
      const r = readFile();
      record = r.record && !isProvablyUnsentRecord(r.record) ? r.record : null;
      corrupt = r.corrupt ?? null;
      return r;
    },
    record: () => record,
    corrupt: () => corrupt,
    blockReason() {
      if (corrupt) return `PENDING_TX_RECORD_CORRUPT: ${path.basename(file)} is ${corrupt}; check the wallet, then remove it`;
      if (record) return `PENDING_TX_UNRECONCILED: ${lc(record.hash)} nonce ${record.nonce}`;
      return null;
    },
    /** Durable write; true only when the record reads back with the same hash. */
    write(rec) {
      const full = { schema: PENDING_TX_SCHEMA, ...rec, hash: lc(rec.hash), from: lc(rec.from) };
      try {
        fsyncWrite(fsImpl, file, `${JSON.stringify(full)}\n`);
      } catch {
        return false;
      }
      const back = readFile();
      if (back.record?.hash !== full.hash) return false;
      record = isProvablyUnsentRecord(back.record) ? null : back.record;
      corrupt = null;
      return true;
    },
    update(patch) {
      if (!record) return false;
      return this.write({ ...record, ...patch, hash: record.hash, nonce: record.nonce, from: record.from, chainId: record.chainId });
    },
    /** Remove the record of `hash`; false if the file could not be removed. */
    settle(hash) {
      if (!record || lc(record.hash) !== lc(hash)) return true;
      try {
        fsImpl.rmSync(file, { force: true });
      } catch {
        return false;
      }
      if (fsImpl.existsSync(file)) return false;
      record = null;
      return true;
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Exclusive signer lock per (chainId, address) — the same file and holder format as mev_bot/v3, so the kits exclude
// each other too
// ---------------------------------------------------------------------------------------------------------------
export const signerLockPath = (chainId, address, dir = DEFAULT_SIGNER_LOCK_DIR) => path.join(dir, `.signer_lock_${chainId}_${lc(address)}.lock`);
const pidAlive = (pid) => {
  try {
    return process.kill(pid, 0);
  } catch (err) {
    return err?.code === "EPERM";
  }
};
const readLockPid = (fsImpl, file) => {
  try {
    const p = JSON.parse(fsImpl.readFileSync(file, "utf-8"))?.pid;
    return Number.isSafeInteger(p) && p > 0 ? p : null;
  } catch {
    return null;
  }
};

function reapStaleLock(fsImpl, file, holder, pid, isAlive) {
  const reap = `${file}.reap`;
  const take = () => {
    try {
      fsImpl.writeFileSync(reap, JSON.stringify({ pid }), { flag: "wx" });
      return true;
    } catch (e) {
      if (e?.code !== "EEXIST") throw e;
      return false;
    }
  };
  if (!take()) {
    const rp = readLockPid(fsImpl, reap);
    if (rp == null || (rp !== pid && isAlive(rp))) return false;
    fsImpl.rmSync(reap, { force: true });
    if (!take()) return false;
  }
  try {
    if (readLockPid(fsImpl, file) === holder) fsImpl.rmSync(file, { force: true });
    return true;
  } finally {
    fsImpl.rmSync(reap, { force: true });
  }
}

/**
 * Take the exclusive lock of (chainId, address) by hard-linking a temp file into place (atomic). A live or unreadable
 * holder refuses; a dead holder's lock is reaped under `<lock>.reap` only while it is still that holder's.
 */
export function acquireSignerLock({ chainId, address, dir = DEFAULT_SIGNER_LOCK_DIR, pid = process.pid, isAlive = pidAlive, now = () => Date.now(), fsImpl = fs }) {
  const file = signerLockPath(chainId, address, dir);
  let released = false;
  const release = () => {
    if (released) return true;
    released = true;
    if (readLockPid(fsImpl, file) === pid) fsImpl.rmSync(file, { force: true });
    return true;
  };
  // W68 round 6 (Gemini P1, finding 2): still held = not released by this handle AND the lock file still names this pid
  // (reaped, replaced or unreadable => not held: fail closed). executeOne re-checks it right before signing.
  const held = () => !released && readLockPid(fsImpl, file) === pid;
  const refuse = (reason) => ({ ok: false, file, reason, held: () => false });
  try {
    fsImpl.mkdirSync(dir, { recursive: true });
    for (let attempt = 0; attempt < 2; attempt++) {
      const tmp = `${file}.${pid}.tmp`;
      let code = null;
      try {
        fsImpl.writeFileSync(tmp, JSON.stringify({ pid, chainId, address: lc(address), acquiredAtUtc: new Date(now()).toISOString() }));
        fsImpl.linkSync(tmp, file);
      } catch (e) {
        code = e?.code || "ERROR";
      } finally {
        fsImpl.rmSync(tmp, { force: true });
      }
      const holder = code === "EEXIST" ? readLockPid(fsImpl, file) : null;
      if (!code || holder === pid) return { ok: true, file, release, held };
      if (code !== "EEXIST") return refuse(`SIGNER_LOCK_UNAVAILABLE (${code})`);
      if (holder == null) return refuse("SIGNER_LOCK_CORRUPT: delete it once no keeper signs with this key");
      if (isAlive(holder)) return refuse(`SIGNER_LOCK_HELD: pid ${holder} already signs for this key on chain ${chainId}`);
      if (!reapStaleLock(fsImpl, file, holder, pid, isAlive)) return refuse("SIGNER_LOCK_RACE: another keeper is reclaiming this lock");
    }
  } catch (err) {
    return refuse(`SIGNER_LOCK_UNAVAILABLE (${err?.code || "ERROR"})`);
  }
  return refuse("SIGNER_LOCK_RACE: another keeper is taking this lock");
}

// ---------------------------------------------------------------------------------------------------------------
// Fail-closed HALT probes
// ---------------------------------------------------------------------------------------------------------------
/** The HALT files a live bot obeys: fleet GLOBAL_HALT (repo default + supervisor state root), mev_bot HALT, bot HALT. */
export function defaultHaltFiles({ stateDir, repoRoot = REPO_ROOT } = {}) {
  const files = [
    path.join(repoRoot, "state", "paper", "GLOBAL_HALT"),
    path.join(repoRoot, "state", "paper", "mev_bot", "HALT"),
  ];
  if (stateDir) {
    files.push(path.join(path.dirname(path.resolve(stateDir)), "GLOBAL_HALT"));
    files.push(path.join(path.resolve(stateDir), "HALT"));
  }
  return [...new Set(files.map((f) => path.resolve(f)))];
}

/** statSync every file: present -> halted; ENOENT -> not this one; ANY other error -> halted (fail closed). */
export function probeHalt(files, { fsImpl = fs } = {}) {
  for (const f of files) {
    try {
      fsImpl.statSync(f);
      return { halted: true, reason: `HALT_FILE_PRESENT:${path.basename(path.dirname(f))}/${path.basename(f)}`, file: f };
    } catch (err) {
      if (err?.code === "ENOENT") continue;
      return { halted: true, reason: `HALT_PROBE_ERROR:${err?.code || "ERROR"}`, file: f };
    }
  }
  return { halted: false, reason: null, file: null };
}

// ---------------------------------------------------------------------------------------------------------------
// Operator gas telemetry for deploy/fleet_supervisor.mjs
// ---------------------------------------------------------------------------------------------------------------
/**
 * The operator's native balance, read off the hot path (single flight: a slow read never lands after a fresher one).
 * fields() carries `gas_balance_base_units` (exact wei string) and `gasObservedAtMs` ONLY while the reading is fresh
 * (<= maxAgeMs); unread or stale omits both so the supervisor reports MISSING_TELEMETRY_FAIL_CLOSED, never a false
 * breach.
 */
export function createGasTelemetry({ rpc, address, gasAsset = "ETH", floorWei = 0n, maxAgeMs = DEFAULT_TELEMETRY_MAX_AGE_MS, now = () => Date.now() }) {
  const s = { balance: null, at: null, error: null };
  let inflight = null;
  const read = async () => {
    const v = await Promise.resolve().then(() => rpc.call("eth_getBalance", [lc(address), "latest"])).catch((err) => ({ err }));
    if (typeof v === "string" && HEX_QTY_RE.test(v)) {
      s.balance = BigInt(v);
      s.at = now();
      s.error = null;
      return true;
    }
    s.error = v?.err ? String(v.err?.code || "READ_FAILED").slice(0, 40) : "BALANCE_MALFORMED";
    return false;
  };
  return {
    refresh() {
      if (!inflight) inflight = read().finally(() => {
        inflight = null;
      });
      return inflight;
    },
    fresh() {
      return s.balance !== null && s.at !== null && now() - s.at <= maxAgeMs && now() >= s.at;
    },
    balance: () => s.balance,
    fields() {
      const fresh = this.fresh();
      const out = {
        gasAsset,
        gasFloorWei: floorWei.toString(),
        gasFresh: fresh,
        gasFloorBreached: fresh ? s.balance < floorWei : null,
        gasError: s.error,
      };
      if (fresh) {
        out.gas_balance_base_units = s.balance.toString();
        out.gasObservedAtMs = s.at;
      }
      return out;
    },
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Live configuration (pure: no I/O) — one schema for all five bots, prefixed per bot
// ---------------------------------------------------------------------------------------------------------------
const SEQUENCER_DEFAULT_CHAINS = new Set([10, 130, 480, 999, 8453, 42161, 43114, 59144, 81457, 534352]);

function parseDecimalUnits(raw, decimals, what) {
  const s = String(raw ?? "").trim();
  const m = /^(\d{1,30})(?:\.(\d{1,36}))?$/.exec(s);
  if (!m) throw new LiveSignerError("CONFIG_INVALID", `${what} must be a non-negative decimal`);
  const frac = (m[2] ?? "").slice(0, decimals).padEnd(decimals, "0");
  if ((m[2] ?? "").length > decimals && /[1-9]/.test(m[2].slice(decimals))) throw new LiveSignerError("CONFIG_INVALID", `${what} has more than ${decimals} decimals`);
  return BigInt(m[1]) * 10n ** BigInt(decimals) + BigInt(frac || "0");
}

function intEnv(env, name, def, { min, max }) {
  const raw = env?.[name];
  if (raw === undefined || raw === "") return def;
  if (!/^\d{1,12}$/.test(String(raw).trim())) throw new LiveSignerError("CONFIG_INVALID", `${name} must be an integer`);
  const v = Number(String(raw).trim());
  if (v < min || v > max) throw new LiveSignerError("CONFIG_INVALID", `${name} must be in [${min}, ${max}]`);
  return v;
}

function weiFromGwei(env, name, defGwei) {
  const raw = env?.[name];
  return raw === undefined || raw === "" ? parseDecimalUnits(defGwei, 9, name) : parseDecimalUnits(raw, 9, name);
}

/**
 * Default per-chain caps (overridable per bot and per chain; the bot spec may supply its own defaults).
 * W67 KEEPERS-A: maxFeeGwei caps the BASE-FEE part of maxFeePerGas; the priority tip rides on top, bounded by the
 * profit share (PRIORITY_BID_BPS), maxPriorityGwei, the minimum net profit and the per-transaction cost cap
 * maxTxCostEth (gasLimit x maxFeePerGas plus, on a rollup, the fee charged outside gas: the absolute bound). These shared defaults keep the other bots'
 * signed bytes unchanged; keepers_evm raises its own ceiling to KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI.
 */
export function defaultChainCaps(chainId) {
  if (chainId === 1) return { maxFeeGwei: "60", maxPriorityGwei: "5", minPriorityGwei: "0.01", maxGasLimit: 2_500_000, maxTxCostEth: "0.05" };
  return { maxFeeGwei: "2", maxPriorityGwei: "0.5", minPriorityGwei: "0", maxGasLimit: 8_000_000, maxTxCostEth: "0.01" };
}

/**
 * W67 KEEPERS-A: keepers_evm's runaway priority ceiling when no explicit KEEPER_ETH_MAX_PRIORITY_GWEI /
 * KEEPER_BASE_MAX_PRIORITY_GWEI / KEEPER_MAX_PRIORITY_GWEI_<id> is set (the old 2 gwei lost every contested auction:
 * about $1.40 of tip against $250-$1,000 bounties). It is a ceiling, not the bid: the bid is the profit share, and the
 * per-transaction cost cap (0.05 ETH on Ethereum) stays the absolute bound.
 */
export const KEEPER_DYNAMIC_PRIORITY_CEILING_GWEI = Object.freeze({ 1: "500", 8453: "50" });

/**
 * Parse the live configuration of one bot without any I/O. `spec`:
 *   { botId, prefix, armedKey, defaultChainIds: number[], fallbackRpcUrls(chainId) -> string[],
 *     requiresV3(chainId) -> bool, capDefaults(chainId, env) -> partial caps, gasAsset(chainId) -> string }
 * Returns { armed, ok, problems, config }; `armed` is true only for exactly "1".
 */
export function loadEvmLiveConfig(env, spec) {
  const P = spec.prefix;
  const armed = env?.[spec.armedKey] === "1";
  const problems = [];
  const config = {
    botId: spec.botId,
    prefix: P,
    armedKey: spec.armedKey,
    keySource: describeKeySource(env, keySourceCandidates(P)),
    relayAuthKeySource: describeKeySource(env, relayAuthKeyCandidates(P)),
    chains: new Map(),
    primaryChainId: null,
    treasury: null,
  };
  if (!armed) return { armed, ok: false, problems: ["NOT_ARMED"], config };
  const guard = (fn) => {
    try {
      return fn();
    } catch (err) {
      problems.push(err?.message ? String(err.message).slice(0, 200) : "CONFIG_INVALID");
      return undefined;
    }
  };
  if (!config.keySource) {
    const shared = SHARED_OPERATOR_KEY_VARS.find((n) => String(env?.[n] ?? "").trim() !== "");
    problems.push(shared
      ? `SHARED_KEY_REFUSED: ${shared} is never used when armed; set this bot's own ${P}_PRIVATE_KEY_FILE`
      : `no operator key: set ${P}_PRIVATE_KEY_FILE (this bot's own key; the shared APEX_EVM_OPERATOR_PRIVATE_KEY[_FILE] is refused)`);
  }
  config.priorityBidBps = guard(() => intEnv(env, `${P}_PRIORITY_BID_BPS`, 5_000, { min: 0, max: 9_500 })) ?? 0;
  config.gasBufferBps = guard(() => intEnv(env, `${P}_GAS_BUFFER_BPS`, 12_000, { min: 10_000, max: 20_000 })) ?? 12_000;
  config.profitToleranceBps = guard(() => intEnv(env, `${P}_PROFIT_TOLERANCE_BPS`, 1_000, { min: 0, max: 5_000 })) ?? 1_000;
  config.bundleBlocks = guard(() => intEnv(env, `${P}_BUNDLE_BLOCKS`, DEFAULT_BUNDLE_BLOCKS, { min: 1, max: 25 })) ?? DEFAULT_BUNDLE_BLOCKS;
  config.maxPlansPerCycle = guard(() => intEnv(env, `${P}_MAX_PLANS_PER_CYCLE`, 4, { min: 1, max: 32 })) ?? 4;
  config.telemetryRefreshMs = guard(() => intEnv(env, `${P}_GAS_REFRESH_MS`, 10_000, { min: 1_000, max: 25_000 })) ?? 10_000;
  // W68 round 7: the oldest signer head (PC clock - head.timestamp) executeOne simulates against; capped at the scan
  // plane's own STALE_HEAD default (90 s), so the signer never acts on a head the scanners would refuse
  config.maxHeadAgeMs = guard(() => intEnv(env, `${P}_MAX_HEAD_AGE_MS`, DEFAULT_MAX_HEAD_AGE_MS, { min: 2_000, max: 90_000 })) ?? DEFAULT_MAX_HEAD_AGE_MS;
  config.dropAfterMs = guard(() => intEnv(env, `${P}_DROP_AFTER_MS`, 120_000, { min: 10_000, max: 3_600_000 })) ?? 120_000;
  config.gasFloorWei = guard(() => (env?.[`${P}_GAS_FLOOR_ETH`] ? parseDecimalUnits(env[`${P}_GAS_FLOOR_ETH`], 18, `${P}_GAS_FLOOR_ETH`) : 0n)) ?? 0n;
  const treasury = String(env?.APEX_TREASURY_ADDRESS ?? "").trim();
  if (treasury) {
    if (isValidAddress(treasury)) config.treasury = lc(treasury);
    else problems.push("APEX_TREASURY_ADDRESS is not a valid non-zero address");
  }
  const rawIds = String(env?.[`${P}_LIVE_CHAIN_IDS`] ?? "").trim();
  const ids = rawIds ? rawIds.split(",").map((x) => x.trim()).filter(Boolean) : (spec.defaultChainIds ?? []).map(String);
  if (!ids.length) problems.push(`${P}_LIVE_CHAIN_IDS lists no chain`);
  for (const sid of ids) {
    if (!/^\d{1,10}$/.test(sid) || Number(sid) <= 0) {
      problems.push(`${P}_LIVE_CHAIN_IDS has an invalid chain id`);
      continue;
    }
    const cid = Number(sid);
    if (config.chains.has(cid)) continue;
    const caps = { ...defaultChainCaps(cid), ...(spec.capDefaults ? spec.capDefaults(cid, env) ?? {} : {}) };
    const c = { chainId: cid, gasAsset: spec.gasAsset ? spec.gasAsset(cid) : "ETH" };
    const ownRpc = parseUrlList(env?.[`${P}_LIVE_RPC_URLS_${cid}`]);
    c.readRpcUrls = ownRpc.length ? ownRpc : (spec.fallbackRpcUrls ? spec.fallbackRpcUrls(cid) ?? [] : []);
    if (!c.readRpcUrls.length) problems.push(`chain ${cid}: no RPC (${P}_LIVE_RPC_URLS_${cid})`);
    for (const u of c.readRpcUrls) {
      const p = armedUrlProblem(u);
      if (p) problems.push(`chain ${cid}: RPC ${redactUrl(u)} refused (${p})`);
    }
    const mode = String(env?.[`${P}_SUBMIT_MODE_${cid}`] ?? "").trim() || (SEQUENCER_DEFAULT_CHAINS.has(cid) ? "sequencer" : "relays");
    c.submitMode = mode;
    if (!["relays", "sequencer", "public"].includes(mode)) problems.push(`chain ${cid}: ${P}_SUBMIT_MODE_${cid} must be relays, sequencer or public`);
    c.relays = guard(() => parseRelayList(env?.[`${P}_RELAYS_${cid}`] || env?.[`APEX_EVM_RELAYS_${cid}`] || "")) ?? [];
    c.sequencerUrls = parseUrlList(env?.[`${P}_SEQUENCER_URLS_${cid}`] || env?.[`APEX_EVM_SEQUENCER_URLS_${cid}`] || "");
    if (mode === "relays" && !c.relays.length) problems.push(`chain ${cid}: no private relay (${P}_RELAYS_${cid}); the public mempool is never used for relays mode`);
    if (mode === "sequencer") {
      if (!c.sequencerUrls.length) problems.push(`chain ${cid}: sequencer mode needs ${P}_SEQUENCER_URLS_${cid}`);
      for (const u of c.sequencerUrls) {
        const p = armedUrlProblem(u);
        if (p) problems.push(`chain ${cid}: sequencer ${redactUrl(u)} refused (${p})`);
      }
    }
    if (mode === "public" && env?.[`${P}_ALLOW_PUBLIC_MEMPOOL_${cid}`] !== "1") {
      problems.push(`chain ${cid}: public mempool submission needs the explicit opt-in ${P}_ALLOW_PUBLIC_MEMPOOL_${cid}=1`);
    }
    c.maxFeeWei = guard(() => weiFromGwei(env, `${P}_MAX_FEE_GWEI_${cid}`, caps.maxFeeGwei));
    c.maxPriorityFeeWei = guard(() => weiFromGwei(env, `${P}_MAX_PRIORITY_GWEI_${cid}`, caps.maxPriorityGwei));
    c.minPriorityFeeWei = guard(() => weiFromGwei(env, `${P}_MIN_PRIORITY_GWEI_${cid}`, caps.minPriorityGwei));
    c.maxGasLimit = BigInt(guard(() => intEnv(env, `${P}_MAX_GAS_LIMIT_${cid}`, caps.maxGasLimit, { min: 21_000, max: 60_000_000 })) ?? caps.maxGasLimit);
    c.maxTxCostWei = guard(() => parseDecimalUnits(env?.[`${P}_MAX_TX_COST_ETH_${cid}`] || caps.maxTxCostEth, 18, `${P}_MAX_TX_COST_ETH_${cid}`));
    c.minNetProfitWei = guard(() => {
      const raw = String(env?.[`${P}_MIN_NET_PROFIT_WEI_${cid}`] ?? "").trim();
      if (!raw) return 1n;
      if (!/^\d{1,30}$/.test(raw) || BigInt(raw) <= 0n) throw new LiveSignerError("CONFIG_INVALID", `${P}_MIN_NET_PROFIT_WEI_${cid} must be a positive integer`);
      return BigInt(raw);
    });
    // W67 KEEPERS-A: a spec that opts in (keepers_evm) reads <P>_MAX_FEE_GWEI as the cap on the BASE-FEE part only, so a
    // priority ceiling above it is valid (the tip is bounded by the profit share, min net profit and the per-transaction
    // cost cap). Every other bot keeps the inclusive cap maxFeePerGas <= maxFeeWei exactly as before.
    c.maxFeeCapsBaseOnly = spec.maxFeeCapsBaseOnly === true;
    if (!c.maxFeeCapsBaseOnly && c.maxFeeWei !== undefined && c.maxPriorityFeeWei !== undefined && c.maxPriorityFeeWei > c.maxFeeWei) {
      problems.push(`chain ${cid}: max priority fee exceeds max fee`);
    }
    if (!c.maxFeeCapsBaseOnly && c.maxFeeWei !== undefined && c.minPriorityFeeWei !== undefined && c.minPriorityFeeWei > c.maxFeeWei) {
      problems.push(`chain ${cid}: min priority fee exceeds max fee`);
    }
    if (c.minPriorityFeeWei !== undefined && c.maxPriorityFeeWei !== undefined && c.minPriorityFeeWei > c.maxPriorityFeeWei) {
      problems.push(`chain ${cid}: min priority fee exceeds max priority fee`);
    }
    c.requiresV3 = spec.requiresV3 ? Boolean(spec.requiresV3(cid)) : false;
    const execRaw = String(env?.[`${P}_EXECUTOR_V3_ADDRESS_${cid}`] || env?.[`APEX_EXECUTOR_V3_ADDRESS_${cid}`] || "").trim();
    c.executorV3 = null;
    if (execRaw) {
      if (isValidAddress(execRaw)) c.executorV3 = lc(execRaw);
      else problems.push(`chain ${cid}: APEX_EXECUTOR_V3_ADDRESS_${cid} is not a valid non-zero address`);
    } else if (c.requiresV3) {
      problems.push(`chain ${cid}: V3 paths need APEX_EXECUTOR_V3_ADDRESS_${cid}`);
    }
    config.chains.set(cid, c);
    if (config.primaryChainId === null) config.primaryChainId = cid;
  }
  // W62 B4: relays mode signs X-Flashbots-Signature with a dedicated reputation key, never with the funds key
  if (!config.relayAuthKeySource && [...config.chains.values()].some((c) => c.submitMode === "relays")) {
    const shared = SHARED_RELAY_AUTH_KEY_VARS.find((n) => String(env?.[n] ?? "").trim() !== "");
    problems.push(shared
      ? `SHARED_KEY_REFUSED: ${shared} is never used when armed; set this bot's own ${P}_RELAY_AUTH_KEY_FILE`
      : `NO_RELAY_AUTH_KEY: relays mode needs ${P}_RELAY_AUTH_KEY_FILE (a dedicated X-Flashbots-Signature key, never the funds key)`);
  }
  return { armed, ok: problems.length === 0, problems, config };
}

// ---------------------------------------------------------------------------------------------------------------
// Live session: preflight, simulate -> cap -> sign -> journal -> private submit, reconcile, telemetry
// ---------------------------------------------------------------------------------------------------------------
const SEL_OPERATOR = functionSelector("operator()");
const SEL_PAUSED = functionSelector("paused()");
const SEL_TREASURY = functionSelector("treasury()");
const SEL_OWNER = functionSelector("owner()");

function word(hex, i = 0) {
  const h = String(hex ?? "");
  if (!HEX_RE.test(h) || h.length < 2 + 64 * (i + 1)) throw new LiveSignerError("MALFORMED_RETURN", "short return data");
  return BigInt(`0x${h.slice(2 + 64 * i, 2 + 64 * (i + 1))}`);
}
const wordAddress = (hex) => {
  const v = word(hex);
  if (v >> 160n) throw new LiveSignerError("MALFORMED_RETURN", "not an address word");
  return `0x${v.toString(16).padStart(40, "0")}`;
};

/** A mined receipt that is really for `hash` (blockNumber present, status 0x0 / 0x1). */
export function isValidMinedReceipt(rc, hash) {
  return Boolean(rc && typeof rc === "object" && lc(rc.transactionHash) === lc(hash) && typeof rc.blockNumber === "string"
    && HEX_QTY_RE.test(rc.blockNumber) && (rc.status === "0x1" || rc.status === "0x0"));
}

/**
 * maxPriorityFeePerGas: a `bidBps` share of the worst-case net (expected profit - base cost) per gas, within [min, cap].
 * W67 KEEPERS-A dynamic profit-share bid (all optional, so older callers get the same answer):
 *   total = min(maxPriorityWei x gasLimit, maxTxCostWei - gasLimit x maxFeeBaseWei, floor(net x bidBps / 10_000),
 *               net - minNetProfitWei);  bid = max(minPriorityWei, total / gasLimit)
 * so net - gasLimit x bid >= minNetProfitWei > 0 and gasLimit x (maxFeeBaseWei + bid) <= maxTxCostWei whenever the
 * floor fits (when even minPriorityWei does not fit, the caller's cost / net gates refuse the plan).
 */
export function computePriorityBid({
  expectedProfitWei = null, gasLimit, baseFeeWei, minPriorityWei, maxPriorityWei, bidBps, hintWei = null,
  maxTxCostWei = null, maxFeeBaseWei = null, minNetProfitWei = null,
}) {
  let bid = minPriorityWei;
  if (typeof hintWei === "bigint" && hintWei > bid) bid = hintWei;
  if (typeof expectedProfitWei === "bigint" && expectedProfitWei > 0n && gasLimit > 0n && bidBps > 0) {
    const headroom = expectedProfitWei - gasLimit * baseFeeWei;
    if (headroom > 0n) {
      let total = (headroom * BigInt(bidBps)) / 10_000n;
      if (typeof minNetProfitWei === "bigint" && minNetProfitWei > 0n) {
        const keepFloor = headroom - minNetProfitWei;
        if (total > keepFloor) total = keepFloor > 0n ? keepFloor : 0n;
      }
      const share = total / gasLimit;
      if (share > bid) bid = share;
    }
  }
  if (bid > maxPriorityWei) bid = maxPriorityWei;
  // the profit budget binds a hint too: net - gasLimit x bid >= minNetProfitWei (never below the floor; when even the
  // floor breaks it, the caller's NET_BELOW_MIN gate refuses the plan)
  if (typeof minNetProfitWei === "bigint" && minNetProfitWei > 0n && typeof expectedProfitWei === "bigint" && typeof gasLimit === "bigint" && gasLimit > 0n) {
    const budget = expectedProfitWei - gasLimit * baseFeeWei - minNetProfitWei;
    const perGas = budget > 0n ? budget / gasLimit : 0n;
    if (bid > perGas) bid = perGas > minPriorityWei ? perGas : minPriorityWei;
  }
  if (typeof maxTxCostWei === "bigint" && maxTxCostWei > 0n && typeof gasLimit === "bigint" && gasLimit > 0n) {
    const basePart = typeof maxFeeBaseWei === "bigint" ? maxFeeBaseWei : baseFeeWei;
    const room = maxTxCostWei / gasLimit - basePart;
    if (bid > room) bid = room > minPriorityWei ? room : minPriorityWei;
  }
  return bid;
}

const decWei = (v) => (/^\d{1,78}$/.test(String(v ?? "")) ? BigInt(v) : 0n);

/**
 * Worst case a journalled transaction could have paid: gasLimit x maxFeePerGas plus the rollup fee it was signed
 * against (0 when the record lacks the gas fields; the rollup fee is absent on every L1 record).
 */
export function worstCaseGasWei(rec) {
  const ok = (v) => /^\d{1,78}$/.test(String(v ?? ""));
  return ok(rec?.gasLimit) && ok(rec?.maxFeePerGas) ? BigInt(rec.gasLimit) * BigInt(rec.maxFeePerGas) + decWei(rec.l1FeeWei) : 0n;
}

// ---------------------------------------------------------------------------------------------------------------
// Rollup fees outside gas (W68 P0). gasLimit x maxFeePerGas does not bound what a rollup debits: an OP Stack chain
// charges totalFee = gasUsed x gasPrice + l1Fee + operatorFee, and no EIP-1559 field caps the last two. The signer
// reads them itself for the transaction it is about to sign and carries them through every money check.
// Fail closed: a chain id missing from this table has no verified fee source, so nothing is signed on it. No env
// variable and no plan field can add a row or change one.
//   L1      settles its own blocks: no data fee to another chain, nothing extra to charge, no extra read.
//   IN_GAS  Arbitrum Nitro: the parent-chain data fee is bought as gas units that eth_estimateGas already includes
//           (fee = gas price x gas limit), so gasLimit x maxFeePerGas bounds the whole fee. No extra read.
//   OP      OP Stack / Base: GasPriceOracle predeploy, read once per plan beside eth_estimateGas (readOpStackFee).
// Sources for every row are cited in the PR that added it; add a chain only with its own published source.
// ---------------------------------------------------------------------------------------------------------------
const L1_FEE_MODELS = Object.freeze({
  1: "L1", 11155111: "L1", 999: "L1", 43114: "L1", 42161: "IN_GAS", 10: "OP", 8453: "OP", 130: "OP", 480: "OP", 84532: "OP", 11155420: "OP",
});
/** "L1" | "IN_GAS" | "OP" for a chain the signer has a verified fee source for, else null (the signer refuses). */
export const l1FeeModelOf = (chainId) => (Number.isSafeInteger(chainId) && Object.hasOwn(L1_FEE_MODELS, chainId) ? L1_FEE_MODELS[chainId] : null);
export const OP_GAS_PRICE_ORACLE = "0x420000000000000000000000000000000000000f";
const SEL_L1_FEE_UPPER_BOUND = functionSelector("getL1FeeUpperBound(uint256)");
const SEL_OPERATOR_FEE = functionSelector("getOperatorFee(uint256)");
const WORD_RE = /^0x[0-9a-fA-F]{64}$/;
/**
 * W69 round 2 (quorum >= 2 only): how far apart two providers' eth_estimateGas for the same call at the same block may
 * be (bps of the lower). Not exact on purpose: geth (since v1.13) stops its estimate's binary search once within 1.5% of
 * the lowest passing gas (estimateGasErrorRatio), other clients search to the unit, so two honest providers on
 * different clients can differ by up to 1.5%. 2% admits that; anything wider refuses (ESTIMATE_PROVIDER_DISAGREEMENT).
 * The signer signs the HIGHER estimate x gasBufferBps, so the most one provider can move the gas limit is 2%, inside the
 * per-transaction cost cap and the plan's own estimate ceiling, which still bind.
 */
const QUORUM_ESTIMATE_TOLERANCE_BPS = 200n;

/**
 * What a mined transaction cost: gasUsed x effectiveGasPrice (the signed maxFeePerGas when the receipt has no price)
 * plus landedRollupFeeWei. The ONE rule for a receipt settled from the pending journal (`rec` = the journal record) and
 * for one found late through the nonce mark (`rec` = the bounds that mark kept, {} when it kept none).
 */
export function landedCostWei(rec, rc) {
  const price = rc.effectiveGasPrice ? parseQuantity(rc.effectiveGasPrice, "effectiveGasPrice") : BigInt(rec.maxFeePerGas ?? 0);
  return parseQuantity(rc.gasUsed ?? "0x0", "gasUsed") * price + landedRollupFeeWei(rec, rc);
}

/**
 * The cost bounds a nonce mark keeps for the hash it names, so a transaction settled unmined (expired / dropped: its
 * journal record is gone) that lands later is still charged by landedCostWei. Written only for a record signed against
 * a rollup fee, so every other mark (all of L1 / Arbitrum without a plan-stated fee) is byte-identical to before.
 */
const markBoundsOf = (rec) => (decWei(rec?.l1FeeWei) > 0n
  ? { lastBounds: { maxFeePerGas: String(rec.maxFeePerGas), l1FeeWei: String(rec.l1FeeWei), operatorFeeWei: String(rec.operatorFeeWei ?? "0") } } : {});
const isDecString = (v) => typeof v === "string" && /^\d{1,78}$/.test(v);
/** Bounds read back from disk, or null when absent or any field is not a decimal string. */
const parseMarkBounds = (b) => (b && typeof b === "object" && isDecString(b.maxFeePerGas) && isDecString(b.l1FeeWei) && BigInt(b.l1FeeWei) > 0n && isDecString(b.operatorFeeWei) ? b : null);
/**
 * W68 round 9 (P1-1d): what a mark keeps to measure a late-landing SUCCESS the way settleMined would (realizedProfitOf):
 * the journalled realizedProbe and gated profit. Written only for a record that had a probe, so every other mark keeps
 * the bytes it had.
 */
const markProbeOf = (rec) => (rec?.realizedProbe
  ? { realizedProbe: rec.realizedProbe, expectedProfitWei: isDecString(String(rec.expectedProfitWei ?? "")) ? String(rec.expectedProfitWei) : null } : null);
const parseMarkProbe = (p) => {
  if (!p || typeof p !== "object") return null;
  try {
    const realizedProbe = normalizeRealizedProbe(p.realizedProbe);
    return realizedProbe ? { realizedProbe, expectedProfitWei: isDecString(p.expectedProfitWei) ? p.expectedProfitWei : null } : null;
  } catch {
    return null;
  }
};
/**
 * W68 round 9 (P1-1c/e): every transaction this signer signed at the mark's nonce `next` that is not proven dead, oldest
 * first: the mark's `prior` list, then its lastHash. [{ hash, charged, bounds, probe }]. A malformed entry is skipped.
 */
export function nonceMarkCandidates(m) {
  if (!m || m.corrupt) return [];
  const out = [];
  const add = (hash, charged, bounds, probe) => {
    const h = lc(hash);
    if (!HASH_RE.test(h) || out.some((c) => c.hash === h)) return;
    out.push({ hash: h, charged: charged === true, bounds: parseMarkBounds(bounds), probe: parseMarkProbe(probe) });
  };
  for (const p of Array.isArray(m.prior) ? m.prior : []) if (p && typeof p === "object") add(p.hash, p.charged, p.bounds, p.probe);
  if (m.lastHash) add(m.lastHash, m.lastHashCharged, m.lastBounds, m.lastProbe);
  return out;
}

/**
 * The size to hand getL1FeeUpperBound(uint256) so its answer bounds the L1 fee of EVERY signed transaction of at
 * most `unsignedLen` unsigned bytes. The chain charges on FastLZ(signed bytes); the signed form is at most 68 bytes
 * longer and FastLZ grows n bytes to at most n + ceil(n / 32) (one control byte per 32 literals). The oracle assumes
 * only n + n / 255 + 16 for n = size + 68, so the difference is added to the size: costs round up.
 */
export const opFeeSizeArg = (unsignedLen) => unsignedLen + (unsignedLen + 68n + 31n) / 32n;

/**
 * What a mined transaction paid on top of gas. 0 for a record signed without a rollup fee (every L1 record). Else the
 * receipt's own positive `l1Fee` plus the journalled operator-fee bound, or, when the receipt carries no usable
 * `l1Fee`, the whole fee the transaction was signed against (fail closed: never less than the worst case).
 */
export function landedRollupFeeWei(rec, rc) {
  const bound = decWei(rec?.l1FeeWei);
  if (bound === 0n) return 0n;
  const paid = typeof rc?.l1Fee === "string" && HEX_QTY_RE.test(rc.l1Fee) ? BigInt(rc.l1Fee) : 0n;
  return paid > 0n ? paid + decWei(rec.operatorFeeWei) : bound;
}

/**
 * W67 KEEPERS-A-2: validate a plan's optional realised-reward probe { to, data, scaleNum, scaleDen } into its journal
 * form (strings only). `data` is a uint256 view call (e.g. balanceOf(beneficiary), vat.dai(beneficiary)); the realised
 * reward in native wei is (value at the receipt block - value one block earlier) x scaleNum / scaleDen.
 * Optional `chargeUnknown: true` (W68): a reading that cannot be taken (every endpoint failed, a malformed / empty
 * return, a block-hash mismatch) is charged as a whole-gas SUCCESS_NET_LOSS instead of the default "unknown: no charge,
 * no streak reset". Absent / false keeps the default.
 */
export function normalizeRealizedProbe(p) {
  if (p === undefined || p === null) return null;
  if (typeof p !== "object" || Array.isArray(p)) throw new LiveSignerError("PLAN_INVALID", "realizedProbe must be an object");
  if (!isValidAddress(p.to)) throw new LiveSignerError("PLAN_INVALID", "realizedProbe.to is not a valid address");
  const data = lc(p.data);
  if (!/^0x[0-9a-f]{8}(?:[0-9a-f]{64}){0,4}$/.test(data)) throw new LiveSignerError("PLAN_INVALID", "realizedProbe.data must be a selector plus up to 4 words");
  const big = (v) => (typeof v === "bigint" ? v : typeof v === "string" && /^\d{1,78}$/.test(v) ? BigInt(v) : -1n);
  const num = big(p.scaleNum);
  const den = big(p.scaleDen);
  if (num <= 0n || den <= 0n) throw new LiveSignerError("PLAN_INVALID", "realizedProbe.scaleNum / scaleDen must be positive integers");
  if (p.chargeUnknown !== undefined && typeof p.chargeUnknown !== "boolean") throw new LiveSignerError("PLAN_INVALID", "realizedProbe.chargeUnknown must be true or false");
  return { to: lc(p.to), data, scaleNum: num.toString(), scaleDen: den.toString(), ...(p.chargeUnknown === true ? { chargeUnknown: true } : {}) };
}

// ---------------------------------------------------------------------------------------------------------------
// W65 call policy (SIGN-1 / R-214): a per-bot (chainId, to, selector) -> maxValueWei allowlist built at session open
// from the builders' own env. Empty -> every call is refused. value > 0 needs an explicit owner row; EVC batch items
// may never move or approve ERC-20; a Clipper.take `who` must be an owner-listed callee.
// ---------------------------------------------------------------------------------------------------------------
const sig4 = (s) => functionSelector(s);
export const POLICY_SELECTORS = Object.freeze({
  pegKeeperUpdate: sig4("update(address)"), dogBark: sig4("bark(bytes32,address,address)"), clipperRedo: sig4("redo(uint256,address)"),
  clipperTake: sig4("take(uint256,uint256,uint256,address,bytes)"), evcBatch: sig4("batch((address,address,uint256,bytes)[])"),
});
/** The only EVC self-calls the Euler builder emits; anything else on the EVC (call, controlCollateral, batch...) could wrap a transfer. */
const EVC_ENABLE_CONTROLLER = sig4("enableController(address,address)");
const EVC_SELF_SELECTORS = Object.freeze([EVC_ENABLE_CONTROLLER, sig4("enableCollateral(address,address)")]);
/**
 * W67 EVC item ALLOWLIST (closes the W65 review P2): the liquidation + unwind selectors the Euler builder emits. An item
 * that can send value out (withdraw / redeem / borrow / repayWithShares) must name a receiver that is ours: the liquidator
 * sub-account or an owner-listed swapper. Anything else needs an explicit owner ${P}_ALLOWED_CALLS_JSON row.
 */
export const EVC_ITEM_SELECTORS = Object.freeze([
  "liquidate(address,address,uint256,uint256)", "repayWithShares(uint256,address)", "disableController()", "verifyDebtMax(address,address,uint256,uint256)",
].map(sig4));
const [EVC_LIQUIDATE, EVC_REPAY_WITH_SHARES, , EVC_VERIFY_DEBT_MAX] = EVC_ITEM_SELECTORS;
/** liquidate / repayWithShares / disableController: their TARGET must be the selected route's liability vault. */
const EVC_LIABILITY_TARGET = Object.freeze(EVC_ITEM_SELECTORS.slice(0, 3));
/** selector -> ABI word index of the receiver argument. */
export const EVC_RECEIVER_ARG = Object.freeze(Object.fromEntries([
  ["withdraw(uint256,address,address)", 1], ["redeem(uint256,address,address)", 1], ["borrow(uint256,address)", 1], ["repayWithShares(uint256,address)", 1],
].map(([s, i]) => [sig4(s), i])));
/** withdraw / redeem / borrow: target must be the selected route's liability vault or a collateral, or an owner row. */
const EVC_UNWIND_PAYOUT = Object.freeze(Object.keys(EVC_RECEIVER_ARG).filter((s) => s !== EVC_REPAY_WITH_SHARES));
const V3_STEP = "(address,address,address,uint8,uint256,uint256,bytes)";
/** ApexAtomicFlashExecutorV3 entrypoints (pinned equal to executor_v3_encoder V3_SELECTORS by test). */
export const V3_ENTRY_SELECTORS = Object.freeze([
  "executeUniV4Unlock(address,bytes,address,uint256)", `executeFlashSteps(uint8,address,address,uint256,${V3_STEP}[],address,uint256)`,
  `executeMorphoPreLiq(address,bytes,${V3_STEP}[],address,uint256)`, `executeBatchSteps(${V3_STEP}[],address,uint256)`,
].map(sig4));
export const ERC20_MOVE_SELECTORS = Object.freeze(["transfer(address,uint256)", "approve(address,uint256)", "transferFrom(address,address,uint256)"].map(sig4));
const SEL_RE = /^0x(?:[0-9a-f]{8})?$/;

/**
 * W69 round 2 (PR #776 review P1-1/P1-2): the ONE validator for Curve PegKeeperV2 pool rows, shared by the pools file
 * (keeper_runner.resolveKeeperTargetFiles), the scan config (loadRunnerConfig) and the live call policy
 * (buildEvmCallPolicy), so the scanner and the signer can never disagree about a row. Every failure throws `code`
 * (CONFIG_INVALID for config, CALL_POLICY_INVALID for the policy); nothing is skipped. A row is a plain object with only
 * these keys:
 *   address              required; EIP-55 checksummed or one-case hex, non-zero, unique
 *   lpTokenAddress       required; same address rules, != address (every armed plan then carries a realised-reward probe)
 *   decimals             optional, exactly 18 (the Curve LP token's decimals; the scanner's default)
 *   rewardTokenPriceUsd  optional decimal in (0, 2] USD (default "1"): a huge price or tiny decimals would turn a 1-wei
 *                        reward into a large bid
 *   actionDelayS         optional positive integer <= 9,999,999 (the generator's --action-delay bound)
 *   id, label            optional, [A-Za-z0-9._:-]{1,96}
 * rewardTokenPriceUsdWad, estimateCallerProfitSelector, beneficiary (and any other key) are refused: no env row or test
 * uses them (only direct scanPegKeepersV2 callers do, which this does not touch). Returns the rows with lowercase
 * addresses (the form the scanner and the policy both use), other fields as given.
 */
export const PEGKEEPER_ROW_KEYS = Object.freeze(["id", "label", "address", "lpTokenAddress", "decimals", "rewardTokenPriceUsd", "actionDelayS"]);
export const PEGKEEPER_MAX_REWARD_PRICE_USD_WAD = 2n * 10n ** 18n;
export const PEGKEEPER_MAX_ROWS = 64;
const PK_ID_RE = /^[A-Za-z0-9._:-]{1,96}$/;
const PK_PRICE_RE = /^(?:0|[1-9]\d{0,2})(?:\.\d{1,18})?$/;
export function parsePegKeeperPools(raw, { code = "CONFIG_INVALID", source = "KEEPER_PEGKEEPER_POOLS_JSON" } = {}) {
  const bad = (why) => new LiveSignerError(code, `${source}: ${why}`);
  let rows = raw;
  if (!Array.isArray(raw)) {
    const s = String(raw ?? "").trim();
    if (!s) return [];
    try {
      rows = JSON.parse(s);
    } catch {
      throw bad("is not valid JSON");
    }
  }
  if (!Array.isArray(rows)) throw bad("must be a JSON array of PegKeeper rows");
  if (rows.length > PEGKEEPER_MAX_ROWS) throw bad(`has ${rows.length} rows (max ${PEGKEEPER_MAX_ROWS})`);
  const seen = new Set();
  const seenIds = new Set();
  return rows.map((r, i) => {
    const at = (why) => bad(`row ${i}: ${why}`);
    if (!r || typeof r !== "object" || Array.isArray(r) || Object.getPrototypeOf(r) !== Object.prototype) throw at("must be a plain object");
    const extra = Object.keys(r).filter((k) => !PEGKEEPER_ROW_KEYS.includes(k));
    if (extra.length) throw at(`unsupported key(s) ${extra.slice(0, 3).map((k) => JSON.stringify(String(k).slice(0, 40))).join(", ")} (allowed: ${PEGKEEPER_ROW_KEYS.join(", ")})`);
    for (const k of ["id", "label"]) if (r[k] !== undefined && (typeof r[k] !== "string" || !PK_ID_RE.test(r[k]))) throw at(`${k} must match ${PK_ID_RE}`);
    if (!isValidAddress(r.address)) throw at("address must be a non-zero hex address (EIP-55 checksummed or one case)");
    if (!isValidAddress(r.lpTokenAddress)) throw at("lpTokenAddress is required: a non-zero hex address (EIP-55 checksummed or one case)");
    const address = lc(r.address);
    const lpTokenAddress = lc(r.lpTokenAddress);
    if (lpTokenAddress === address) throw at("lpTokenAddress must differ from address (the reward is paid in the pool's LP token)");
    if (seen.has(address)) throw at("duplicate address");
    seen.add(address);
    // The scanner keys each row by this id (pegkeeper_v2.mjs: p.id || p.label || pegkeeper_<i>) and the armed plan id is
    // built from it; two rows with one id would let one row's scan result stand in for the other's (review r2 P2-1).
    const poolId = String(r.id || r.label || `pegkeeper_${i}`);
    if (seenIds.has(poolId)) throw at(`duplicate pool id ${JSON.stringify(poolId)}`);
    seenIds.add(poolId);
    if (r.decimals !== undefined && r.decimals !== 18) throw at("decimals must be 18 (the Curve LP token's decimals)");
    if (r.rewardTokenPriceUsd !== undefined) {
      const p = typeof r.rewardTokenPriceUsd === "number" && Number.isFinite(r.rewardTokenPriceUsd) ? String(r.rewardTokenPriceUsd) : r.rewardTokenPriceUsd;
      if (typeof p !== "string" || !PK_PRICE_RE.test(p)) throw at("rewardTokenPriceUsd must be a decimal string");
      const [whole, frac = ""] = p.split(".");
      const wad = BigInt(whole) * 10n ** 18n + BigInt((frac + "0".repeat(18)).slice(0, 18));
      if (wad <= 0n || wad > PEGKEEPER_MAX_REWARD_PRICE_USD_WAD) throw at("rewardTokenPriceUsd must be in (0, 2] USD");
    }
    if (r.actionDelayS !== undefined) {
      const d = r.actionDelayS;
      const ok = (typeof d === "number" && Number.isSafeInteger(d) && d > 0 && d <= 9_999_999) || (typeof d === "string" && /^[1-9]\d{0,6}$/.test(d));
      if (!ok) throw at("actionDelayS must be a positive integer (<= 9999999)");
    }
    return { ...r, address, lpTokenAddress };
  });
}

/**
 * W69 (Sky targets): the ONE validator for Sky clipper rows (KEEPER_SKY_CLIPPERS_JSON, or the committed
 * keepers_evm/targets/sky_clippers.json inlined into it by keeper_runner.resolveKeeperTargetFiles), shared by the scan
 * config (discovery's clipper set and ilks) and the live call policy (buildEvmCallPolicy: Clipper.redo on chain 1 only),
 * so scanner and signer always read the same rows. Every failure throws `code`; nothing is skipped. A row is a plain
 * object with exactly these keys:
 *   ilk          required, the ASCII ilk name (e.g. "ETH-A"; [A-Z0-9-], 1..31 characters, so it fits a bytes32), unique
 *   clipper      required; EIP-55 checksummed or one-case hex, non-zero, unique
 *   chainlogKey  required, the Sky ChainLog key that names this clipper: "MCD_CLIP_" + ilk with "-" -> "_", or
 *                "LOCKSTAKE_CLIP" (the Lockstake engine's clipper)
 * At most SKY_CLIPPER_MAX_ROWS (16 = sky_bark_redo SKY_DISCOVERY_MAX_CLIPPERS, so discovery lists every allowed
 * clipper). An armed start re-proves every row on chain before anything is signed (keeper_runner.verifySkyClippers).
 * Returns the rows with a lowercase clipper.
 */
export const SKY_CLIPPER_ROW_KEYS = Object.freeze(["ilk", "clipper", "chainlogKey"]);
export const SKY_CLIPPER_MAX_ROWS = 16;
const SKY_ILK_RE = /^[A-Z0-9][A-Z0-9-]{0,30}$/;
export const SKY_LOCKSTAKE_CLIP_KEY = "LOCKSTAKE_CLIP";
export const skyClipperChainlogKey = (ilk) => `MCD_CLIP_${String(ilk).replace(/-/g, "_")}`;
export function parseSkyClippers(raw, { code = "CONFIG_INVALID", source = "KEEPER_SKY_CLIPPERS_JSON" } = {}) {
  const bad = (why) => new LiveSignerError(code, `${source}: ${why}`);
  let rows = raw;
  if (!Array.isArray(raw)) {
    const str = String(raw ?? "").trim();
    if (!str) return [];
    try {
      rows = JSON.parse(str);
    } catch {
      throw bad("is not valid JSON");
    }
  }
  if (!Array.isArray(rows)) throw bad("must be a JSON array of clipper rows");
  if (rows.length > SKY_CLIPPER_MAX_ROWS) throw bad(`has ${rows.length} rows (max ${SKY_CLIPPER_MAX_ROWS}: the clippers discovery can list)`);
  const ilks = new Set();
  const clippers = new Set();
  return rows.map((r, i) => {
    const at = (why) => bad(`row ${i}: ${why}`);
    if (!r || typeof r !== "object" || Array.isArray(r) || Object.getPrototypeOf(r) !== Object.prototype) throw at("must be a plain object");
    const keys = Object.keys(r);
    const extra = keys.filter((k) => !SKY_CLIPPER_ROW_KEYS.includes(k));
    if (extra.length) throw at(`unsupported key(s) ${extra.slice(0, 3).map((k) => JSON.stringify(String(k).slice(0, 40))).join(", ")} (allowed: ${SKY_CLIPPER_ROW_KEYS.join(", ")})`);
    if (typeof r.ilk !== "string" || !SKY_ILK_RE.test(r.ilk)) throw at(`ilk must match ${SKY_ILK_RE}`);
    if (!isValidAddress(r.clipper)) throw at("clipper must be a non-zero hex address (EIP-55 checksummed or one case)");
    if (r.chainlogKey !== skyClipperChainlogKey(r.ilk) && r.chainlogKey !== SKY_LOCKSTAKE_CLIP_KEY) throw at(`chainlogKey must be ${skyClipperChainlogKey(r.ilk)} or ${SKY_LOCKSTAKE_CLIP_KEY}`);
    const clipper = lc(r.clipper);
    if (ilks.has(r.ilk)) throw at("duplicate ilk");
    if (clippers.has(clipper)) throw at("duplicate clipper");
    ilks.add(r.ilk);
    clippers.add(clipper);
    return { ilk: r.ilk, clipper, chainlogKey: r.chainlogKey };
  });
}

function jsonRows(raw) {
  try {
    const v = JSON.parse(String(raw ?? "").trim() || "[]");
    return Array.isArray(v) ? v : [];
  } catch {
    return [];
  }
}

/**
 * The owner's Euler route table (HIDDEN_EDGES_EULER_ROUTES_JSON, the same object / [{key}] shapes the builder's
 * executor_v3_encoder.parseRouteTable reads; parsed here because the encoder imports this module) -> a Map keyed
 * "chainId|liabilityVault" of { liabilityVault, collaterals, verifiers }. GPT review: one route never lends its
 * collaterals / verifiers to another vault or chain; a missing chainId is the builder's Euler chain. Fail closed
 * (CALL_POLICY_INVALID): case-equivalent duplicate keys, a non-array collaterals or a non-address collateral.
 */
/**
 * W67 (PR #674 review): a route / owner-row chainId must be a positive safe integer number or a plain decimal string.
 * Number(true) === 1 and Number([1]) === 1, so a boolean, an array or an object is refused (NaN) rather than coerced.
 */
function strictChainId(v) {
  if (typeof v === "number") return Number.isSafeInteger(v) && v > 0 ? v : Number.NaN;
  if (typeof v === "string" && /^[1-9]\d{0,9}$/.test(v.trim())) return Number(v.trim());
  return Number.NaN;
}

function eulerRoutes(raw, eulerChainId) {
  const routes = new Map();
  const s = String(raw ?? "").trim();
  if (!s) return routes;
  let parsed = null;
  try {
    parsed = JSON.parse(s);
  } catch {
    parsed = null;
  }
  const entries = Array.isArray(parsed) ? parsed.map((r) => [r?.key, r]) : parsed && typeof parsed === "object" ? Object.entries(parsed) : null;
  const bad = (why) => new LiveSignerError("CALL_POLICY_INVALID", `HIDDEN_EDGES_EULER_ROUTES_JSON: ${why}`);
  if (!entries) throw bad("must be a route object or array");
  const seen = new Set();
  for (const [key, route] of entries) {
    if (!route || typeof route !== "object" || Array.isArray(route)) throw bad("every route must be an object");
    const k = lc(String(key ?? ""));
    if (seen.has(k)) throw bad("duplicate (case-equivalent) route key");
    seen.add(k);
    if (!isValidAddress(key)) continue; // a non-address key never matches a vault: never admitted
    const chainId = route.chainId === undefined ? Number(eulerChainId) : strictChainId(route.chainId);
    if (!Number.isSafeInteger(chainId) || chainId <= 0) throw bad("chainId must be a positive integer");
    if (!Array.isArray(route.collaterals) || route.collaterals.some((c) => !isValidAddress(c))) throw bad("collaterals must be an array of addresses");
    const verifiers = (Array.isArray(route.items) ? route.items : []).filter((it) => it?.kind === "verifyDebtMax" && isValidAddress(it.verifier)).map((it) => lc(it.verifier));
    routes.set(`${chainId}|${k}`, { liabilityVault: k, collaterals: new Set(route.collaterals.map(lc)), verifiers: new Set(verifiers) });
  }
  return routes;
}

/** Build the session's call policy. Throws CALL_POLICY_INVALID on a malformed ${P}_ALLOWED_CALLS_JSON row. */
export function buildEvmCallPolicy({ config, env = {}, signerAddress = null }) {
  const rules = new Map();
  const ownerRows = new Set();
  const add = (chainId, to, selector, maxValueWei = 0n) => {
    if (isValidAddress(to)) rules.set(`${chainId}|${lc(to)}|${selector}`, maxValueWei);
  };
  const chainIds = [...(config.chains?.keys?.() ?? [])];
  for (const c of config.chains?.values?.() ?? []) if (c.executorV3) V3_ENTRY_SELECTORS.forEach((s) => add(c.chainId, c.executorV3, s));
  let skyPokeBark = null;
  if (config.prefix === "KEEPER") {
    // W69 round 2: PegKeeperV2.update() exists on Ethereum only (crvUSD's PegKeepers): chain 1 rules, never `everywhere`.
    // A malformed row throws CALL_POLICY_INVALID (the session never opens) instead of being skipped.
    if (env.KEEPER_ENABLE_PEGKEEPER !== "0") {
      const pegRows = parsePegKeeperPools(env.KEEPER_PEGKEEPER_POOLS_JSON, { code: "CALL_POLICY_INVALID" });
      if (chainIds.includes(1)) pegRows.forEach((p) => add(1, p.address, POLICY_SELECTORS.pegKeeperUpdate));
    }
    if (env.KEEPER_ENABLE_SKY !== "0") {
      const dogRaw = String(env.KEEPER_SKY_DOG_ADDRESS ?? "").trim();
      const spotterRaw = String(env.KEEPER_SKY_SPOTTER_ADDRESS ?? "").trim();
      const benRaw = String(env.KEEPER_BENEFICIARY_ADDRESS ?? "").trim();
      // W69 follow-up: Sky's Dog / Clipper exist on Ethereum mainnet only, so Dog.bark and the legacy
      // KEEPER_SKY_AUCTIONS_JSON Clipper.redo rows grant chain 1 rules only, never `everywhere`.
      if (chainIds.includes(1)) {
        add(1, dogRaw, POLICY_SELECTORS.dogBark);
        jsonRows(env.KEEPER_SKY_AUCTIONS_JSON).forEach((a) => add(1, a?.clipper, POLICY_SELECTORS.clipperRedo));
      }
      // W69: each Sky clipper row grants exactly Clipper.redo(uint256,address), value 0, on chain 1 (Sky exists there
      // only), never `everywhere`. A malformed row throws CALL_POLICY_INVALID (the session never opens). No row grants
      // Clipper.take (KEEPER_SKY_TAKES_JSON + KEEPER_SKY_TAKE_CALLEES, unchanged) or Dog.bark (KEEPER_SKY_DOG_ADDRESS).
      const clipRows = parseSkyClippers(env.KEEPER_SKY_CLIPPERS_JSON, { code: "CALL_POLICY_INVALID" });
      if (chainIds.includes(1)) clipRows.forEach((r) => add(1, r.clipper, POLICY_SELECTORS.clipperRedo));
      skyPokeBark = {
        spotter: isValidAddress(spotterRaw) ? lc(spotterRaw) : null,
        dog: isValidAddress(dogRaw) ? lc(dogRaw) : null,
        beneficiary: isValidAddress(benRaw) ? lc(benRaw) : isValidAddress(signerAddress) ? lc(signerAddress) : null,
        beneficiaryInvalid: Boolean(benRaw && lc(benRaw) !== ZERO_ADDRESS && !isValidAddress(benRaw)),
      };
    }
    // Clipper.take rows: chain 1 only (Sky exists there only).
    if (chainIds.includes(1)) jsonRows(env.KEEPER_SKY_TAKES_JSON).forEach((t) => add(1, t?.clipper, POLICY_SELECTORS.clipperTake));
  }
  if (config.prefix === "HIDDEN_EDGES") add(Number(env.EULER_CHAIN_ID || 1), String(env.EULER_EVC ?? "").trim(), POLICY_SELECTORS.evcBatch);
  const P = config.prefix;
  const explicit = String(env[`${P}_ALLOWED_CALLS_JSON`] ?? "").trim();
  if (explicit) {
    let rows;
    try {
      rows = JSON.parse(explicit);
    } catch {
      rows = null;
    }
    if (!Array.isArray(rows)) throw new LiveSignerError("CALL_POLICY_INVALID", `${P}_ALLOWED_CALLS_JSON must be a JSON array`);
    rows.forEach((r, i) => {
      const sel = lc(r?.selector);
      const max = /^\d{1,30}$/.test(String(r?.maxValueWei ?? "0")) ? BigInt(r?.maxValueWei ?? 0) : null;
      const cids = r?.chainId === undefined ? chainIds : [strictChainId(r.chainId)];
      if (!isValidAddress(r?.to) || !SEL_RE.test(sel) || max === null || cids.some((c) => !Number.isSafeInteger(c) || c <= 0)) {
        throw new LiveSignerError("CALL_POLICY_INVALID", `${P}_ALLOWED_CALLS_JSON[${i}] needs to, selector (0x + 8 hex, or 0x for no data), maxValueWei`);
      }
      cids.forEach((cid) => {
        add(cid, r.to, sel, max);
        ownerRows.add(`${cid}|${lc(r.to)}|${sel}`);
      });
    });
  }
  const takeCallees = new Set(String(env.KEEPER_SKY_TAKE_CALLEES ?? "").split(",").map((s) => lc(s.trim())).filter((a) => isValidAddress(a)));
  // EVC item receivers that are ours: the liquidator sub-account (owner XOR EULER_LIQUIDATOR_SUB_ID) + owner-listed swappers.
  const evcReceivers = new Set();
  let euler = null;
  if (config.prefix === "HIDDEN_EDGES") {
    const owner = String(env.EULER_LIQUIDATOR_OWNER ?? "").trim() || String(signerAddress ?? "");
    const subId = Number(String(env.EULER_LIQUIDATOR_SUB_ID ?? "").trim() || 255);
    if ((owner && !isValidAddress(owner)) || !Number.isSafeInteger(subId) || subId < 0 || subId > 255) {
      throw new LiveSignerError("CALL_POLICY_INVALID", "EULER_LIQUIDATOR_OWNER / EULER_LIQUIDATOR_SUB_ID do not name a liquidator sub-account");
    }
    const liquidator = owner ? `0x${(BigInt(owner) ^ BigInt(subId)).toString(16).padStart(40, "0")}` : null;
    if (liquidator) evcReceivers.add(liquidator);
    euler = { liquidator, routes: eulerRoutes(env.HIDDEN_EDGES_EULER_ROUTES_JSON, Number(env.EULER_CHAIN_ID || 1)) };
    for (const s of String(env.HIDDEN_EDGES_EULER_SWAPPERS ?? "").split(",").map((x) => x.trim()).filter(Boolean)) {
      if (!isValidAddress(s)) throw new LiveSignerError("CALL_POLICY_INVALID", "HIDDEN_EDGES_EULER_SWAPPERS has an invalid address");
      evcReceivers.add(lc(s));
    }
  }
  return { rules, ownerRows, takeCallees, evcReceivers, euler, skyPokeBark, size: rules.size };
}

const evcSel = (it) => (it.data.length >= 10 ? it.data.slice(0, 10) : "0x");
/** ABI word k of an item's arguments as an address, or "" when short or not a clean address word. */
const evcAddrArg = (it, k) => {
  const w = it.data.slice(10 + 64 * k, 10 + 64 * (k + 1));
  return w.length === 64 && w.startsWith("0".repeat(24)) ? `0x${w.slice(24)}` : "";
};

/**
 * null when an EVC batch is allowed, else "CODE: detail". Fail closed: no owner-listed route -> every batch is refused.
 * 1) every item: no ERC-20 move, no value; EVC self-calls only enableController/enableCollateral with
 *    onBehalfOfAccount == 0 (the EVC reverts otherwise) for the liquidator sub-account; every external item runs on
 *    behalf of the liquidator sub-account, never another account or the signer itself.
 * 2) the LAST item is verifyDebtMax(liabilityVault, liquidator, 0, deadline) on that route's verifier: it selects the
 *    ONE route ("chainId|liabilityVault") the whole batch is bound to, and proves the batch ends with zero debt.
 * 3) every item is bound to that route: controller / liquidate / repayWithShares / disableController = its liability
 *    vault; enableCollateral / the seized collateral in its collaterals; verifyDebtMax on its verifiers; withdraw /
 *    redeem / borrow on its vault or a collateral (or an owner row) paying the liquidator or an owner-listed swapper;
 *    repayWithShares repays only the liquidator's own debt.
 * An owner ${P}_ALLOWED_CALLS_JSON row admits its (chain, target, selector) item AS A WHOLE: a swapper multicall's
 * inner calls are never decoded, so list only swappers whose code you trust.
 */
function evcBatchProblem(policy, { chainId, evc, items }) {
  const eu = policy?.euler;
  if (!eu?.routes?.size) return "EVC_NO_OWNER_VAULTS: item 0: HIDDEN_EDGES_EULER_ROUTES_JSON names no liability vault, so no EVC item is allowed";
  const liq = eu.liquidator;
  const isEvc = (it) => lc(it.target) === lc(evc);
  for (const [i, it] of items.entries()) {
    const sel = evcSel(it);
    if (ERC20_MOVE_SELECTORS.includes(sel)) return `EVC_ITEM_TOKEN_MOVE: item ${i} is an ERC-20 transfer/approve/transferFrom`;
    if (it.value > 0n) return `EVC_ITEM_VALUE: item ${i} carries value`;
    if (isEvc(it)) {
      if (!EVC_SELF_SELECTORS.includes(sel)) return `EVC_ITEM_EVC_CALL: item ${i} calls the EVC beyond enableController/enableCollateral`;
      if (it.onBehalfOfAccount !== ZERO_ADDRESS) return `EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item ${i} is an EVC self-call whose onBehalfOfAccount is not address(0)`;
      if (!liq || evcAddrArg(it, 0) !== liq) return `EVC_ITEM_ACCOUNT_NOT_LIQUIDATOR: item ${i} enables a vault for an account that is not the liquidator sub-account`;
    } else if (!liq || it.onBehalfOfAccount !== liq) {
      return `EVC_ITEM_ON_BEHALF_NOT_LIQUIDATOR: item ${i} (${maskAddress(it.target)}, ${sel}) runs on behalf of an account that is not the liquidator sub-account`;
    }
  }
  const last = items.length - 1;
  const fin = items[last];
  if (isEvc(fin) || evcSel(fin) !== EVC_VERIFY_DEBT_MAX || fin.data.length !== 10 + 64 * 4) {
    return `EVC_FINAL_NOT_VERIFY_DEBT: item ${last}: the batch must END with verifyDebtMax(liability vault, liquidator, 0, deadline)`;
  }
  const route = eu.routes.get(`${chainId}|${evcAddrArg(fin, 0)}`);
  if (!route) return `EVC_ROUTE_NOT_LISTED: item ${last} verifies a liability vault the owner route table does not list on chain ${chainId}`;
  if (evcAddrArg(fin, 1) !== liq) return `EVC_FINAL_ACCOUNT_NOT_LIQUIDATOR: item ${last} verifies the debt of an account that is not the liquidator sub-account`;
  if (BigInt(`0x${fin.data.slice(10 + 128, 10 + 192)}`) !== 0n) return `EVC_FINAL_DEBT_NOT_ZERO: item ${last} verifyDebtMax maxDebt must be 0`;
  for (const [i, it] of items.entries()) {
    const sel = evcSel(it);
    const to = lc(it.target);
    if (isEvc(it)) {
      const controller = sel === EVC_ENABLE_CONTROLLER;
      if (controller ? evcAddrArg(it, 1) !== route.liabilityVault : !route.collaterals.has(evcAddrArg(it, 1))) {
        return `EVC_ITEM_VAULT_NOT_LISTED: item ${i} enables a ${controller ? "controller other than the selected route's liability vault" : "collateral vault the selected route does not list"}`;
      }
      continue;
    }
    const where = `item ${i} (${maskAddress(it.target)}, ${sel})`;
    if (EVC_LIABILITY_TARGET.includes(sel) && to !== route.liabilityVault) return `EVC_ITEM_TARGET_NOT_LISTED: ${where} targets a vault other than the selected route's liability vault`;
    if (sel === EVC_VERIFY_DEBT_MAX && !route.verifiers.has(to)) return `EVC_ITEM_TARGET_NOT_LISTED: ${where} targets a verifier the selected route does not list`;
    if (sel === EVC_LIQUIDATE && !route.collaterals.has(evcAddrArg(it, 1))) return `EVC_ITEM_VAULT_NOT_LISTED: item ${i} liquidates into a collateral vault the selected route does not list`;
    if (sel === EVC_REPAY_WITH_SHARES && evcAddrArg(it, 1) !== liq) return `EVC_ITEM_RECEIVER_NOT_OURS: ${where} repays debt of an account that is not the liquidator sub-account`;
    const ownerRow = policy?.ownerRows?.has(`${chainId}|${to}|${sel}`);
    if (EVC_UNWIND_PAYOUT.includes(sel)) {
      if (to !== route.liabilityVault && !route.collaterals.has(to) && !ownerRow) {
        return `EVC_ITEM_TARGET_NOT_LISTED: ${where} is neither the selected route's liability vault, one of its collaterals, nor an owner-listed call`;
      }
      if (!policy?.evcReceivers?.has(evcAddrArg(it, 1))) return `EVC_ITEM_RECEIVER_NOT_OURS: ${where} pays a receiver that is neither the liquidator sub-account nor an owner-listed swapper`;
      continue;
    }
    if (!EVC_ITEM_SELECTORS.includes(sel) && !ownerRow) return `EVC_ITEM_NOT_ALLOWLISTED: ${where} is not an allowlisted EVC item`;
  }
  return null;
}

/**
 * ABI-decode EVC.batch((address,address,uint256,bytes)[]) calldata into { target, onBehalfOfAccount, value, data } items,
 * or null when malformed (including an address word with dirty upper bytes, which the EVC's own decoder rejects).
 */
export function decodeEvcBatchItems(data) {
  try {
    const b = hexToBytes(`0x${String(data).slice(10)}`);
    const w = (off) => {
      if (!Number.isSafeInteger(off) || off < 0 || off + 32 > b.length) throw new Error("short");
      return bytesToBigInt(b.subarray(off, off + 32));
    };
    const num = (off) => {
      const v = w(off);
      if (v > BigInt(b.length)) throw new Error("offset");
      return Number(v);
    };
    const addr = (off) => {
      const v = w(off);
      if (v >> 160n) throw new Error("dirty address");
      return `0x${v.toString(16).padStart(40, "0")}`;
    };
    const arr = num(0);
    const n = num(arr);
    if (n < 1 || n > 64) return null;
    const items = [];
    for (let i = 0; i < n; i++) {
      const t = arr + 32 + num(arr + 32 + 32 * i);
      const dOff = t + num(t + 96);
      const len = num(dOff);
      if (dOff + 32 + len > b.length) return null;
      items.push({ target: addr(t), onBehalfOfAccount: addr(t + 32), value: w(t + 64), data: bytesToHex(b.subarray(dOff + 32, dOff + 32 + len)) });
    }
    return items;
  } catch {
    return null;
  }
}

const MULTICALL3_CANONICAL = "0xca11bde05977b3631167028862be2a173976ca11";
const MULTICALL3_AGGREGATE3_SELECTOR = sig4("aggregate3((address,bool,bytes)[])");
const SPOTTER_POKE_SELECTOR = sig4("poke(bytes32)");

/** Strictly ABI-decode Multicall3.aggregate3((address,bool,bytes)[]) calldata, or null on malformed / non-canonical ABI. */
export function decodeMulticall3Aggregate3(data) {
  try {
    const d = lc(data ?? "");
    if (!d.startsWith(MULTICALL3_AGGREGATE3_SELECTOR) || d.length < 10 + 128 || (d.length - 10) % 64 !== 0) return null;
    const b = hexToBytes(`0x${d.slice(10)}`);
    const w = (off) => {
      if (!Number.isSafeInteger(off) || off < 0 || off + 32 > b.length) throw new Error("short");
      return bytesToBigInt(b.subarray(off, off + 32));
    };
    if (w(0) !== 32n) return null;
    const nBig = w(32);
    if (nBig > 64n) return null;
    const n = Number(nBig);
    const headsBase = 64;
    if (headsBase + n * 32 > b.length) return null;
    let cursor = headsBase + n * 32;
    const calls = [];
    for (let i = 0; i < n; i++) {
      if (w(headsBase + i * 32) !== BigInt(cursor - headsBase)) return null;
      const t = cursor;
      if (t + 128 > b.length) return null;
      for (let k = 0; k < 12; k++) if (b[t + k] !== 0) return null;
      const target = bytesToHex(b.subarray(t + 12, t + 32));
      const allowWord = w(t + 32);
      if (allowWord !== 0n && allowWord !== 1n) return null;
      if (w(t + 64) !== 96n) return null;
      const lenBig = w(t + 96);
      if (lenBig > BigInt(b.length - (t + 128))) return null;
      const len = Number(lenBig);
      const paddedLen = Math.ceil(len / 32) * 32;
      if (t + 128 + paddedLen > b.length) return null;
      for (let k = len; k < paddedLen; k++) if (b[t + 128 + k] !== 0) return null;
      calls.push({ target, allowFailure: allowWord === 1n, callData: bytesToHex(b.subarray(t + 128, t + 128 + len)) });
      cursor = t + 128 + paddedLen;
    }
    if (cursor !== b.length) return null;
    return calls;
  } catch {
    return null;
  }
}

/**
 * Strict inner-call policy for Multicall3.aggregate3((address,bool,bytes)[]) (0x82ad56cb): even with an explicit
 * owner row, allow ONLY Ethereum mainnet (chain 1) atomic Sky [Spotter.poke(ilk), Dog.bark(ilk, urn, kpr)] with
 * allowFailure=false, exact calldata lengths, no nested Multicall3, and matching configured Spotter/Dog/beneficiary.
 */
function multicall3Aggregate3Problem(policy, { chainId, to, data, value = 0n }) {
  if (chainId !== 1 && chainId !== 1n) {
    return `MULTICALL3_CHAIN_NOT_ALLOWED: Multicall3 aggregate3 poke-bark is allowed only on chain 1 (got ${chainId})`;
  }
  if (value > 0n) return `MULTICALL3_VALUE_NOT_ALLOWED: Multicall3 aggregate3 poke-bark must carry 0 value (got ${value})`;
  const calls = decodeMulticall3Aggregate3(data);
  if (!calls) return "MULTICALL3_CALLDATA_MALFORMED: cannot strictly decode Multicall3.aggregate3 Call3[]";
  for (const [i, c] of calls.entries()) {
    if (lc(c.target) === lc(to) || lc(c.target) === MULTICALL3_CANONICAL || c.callData.slice(0, 10) === MULTICALL3_AGGREGATE3_SELECTOR) {
      return `MULTICALL3_NESTED_NOT_ALLOWED: item ${i} invokes Multicall3 recursively`;
    }
  }
  if (calls.length !== 2) {
    return `MULTICALL3_ITEM_NOT_ALLOWED: aggregate3 poke-bark requires exactly 2 calls [Spotter.poke, Dog.bark] (got ${calls.length})`;
  }
  const sky = policy?.skyPokeBark;
  if (!sky?.spotter) return "MULTICALL3_SPOTTER_NOT_CONFIGURED: KEEPER_SKY_SPOTTER_ADDRESS is not configured";
  if (!sky?.dog) return "MULTICALL3_DOG_NOT_CONFIGURED: KEEPER_SKY_DOG_ADDRESS is not configured";
  if (sky.beneficiaryInvalid) return "MULTICALL3_BENEFICIARY_NOT_ALLOWED: KEEPER_BENEFICIARY_ADDRESS is invalid";
  const [poke, bark] = calls;
  if (poke.allowFailure) return "MULTICALL3_ALLOW_FAILURE_NOT_ALLOWED: item 0 must set allowFailure=false";
  if (lc(poke.target) !== sky.spotter) {
    return `MULTICALL3_ITEM_NOT_ALLOWED: item 0 target ${maskAddress(poke.target)} is not configured KEEPER_SKY_SPOTTER_ADDRESS`;
  }
  if (poke.callData.length !== 2 + 36 * 2 || poke.callData.slice(0, 10) !== SPOTTER_POKE_SELECTOR) {
    return "MULTICALL3_ITEM_NOT_ALLOWED: item 0 must be Spotter.poke(bytes32) with exact 36-byte calldata";
  }
  if (bark.allowFailure) return "MULTICALL3_ALLOW_FAILURE_NOT_ALLOWED: item 1 must set allowFailure=false";
  if (lc(bark.target) !== sky.dog) {
    return `MULTICALL3_ITEM_NOT_ALLOWED: item 1 target ${maskAddress(bark.target)} is not configured KEEPER_SKY_DOG_ADDRESS`;
  }
  if (bark.callData.length !== 2 + 100 * 2 || bark.callData.slice(0, 10) !== POLICY_SELECTORS.dogBark) {
    return "MULTICALL3_ITEM_NOT_ALLOWED: item 1 must be Dog.bark(bytes32,address,address) with exact 100-byte calldata";
  }
  if (poke.callData.slice(10, 74) !== bark.callData.slice(10, 74)) {
    return "MULTICALL3_ITEM_NOT_ALLOWED: item 0 Spotter.poke ilk does not match item 1 Dog.bark ilk";
  }
  const urnWord = bark.callData.slice(74, 138);
  const kprWord = bark.callData.slice(138, 202);
  if (!urnWord.startsWith("0".repeat(24)) || !kprWord.startsWith("0".repeat(24))) {
    return "MULTICALL3_CALLDATA_MALFORMED: item 1 Dog.bark has dirty address padding";
  }
  const urn = `0x${urnWord.slice(24)}`;
  const kpr = `0x${kprWord.slice(24)}`;
  if (urn === ZERO_ADDRESS || kpr === ZERO_ADDRESS) {
    return "MULTICALL3_ITEM_NOT_ALLOWED: item 1 Dog.bark urn and kpr must be non-zero addresses";
  }
  if (sky.beneficiary && kpr !== sky.beneficiary) {
    return `MULTICALL3_BENEFICIARY_NOT_ALLOWED: item 1 Dog.bark kpr ${maskAddress(kpr)} is not the allowed Sky beneficiary`;
  }
  return null;
}

/** null when the call is allowed, else "CODE: detail". Pure; evaluated on the exact (to, data, value) about to be signed. */
export function callPolicyProblem(policy, { chainId, to, data, value = 0n }) {
  const d = lc(data ?? "0x");
  if (d !== "0x" && (d.length < 10 || d.length % 2 !== 0 || !/^0x[0-9a-f]*$/.test(d))) return `CALL_DATA_MALFORMED: calldata is neither empty nor a whole selector`;
  const selector = d === "0x" ? "0x" : d.slice(0, 10);
  const max = policy?.rules?.get(`${chainId}|${lc(to)}|${selector}`);
  if (max === undefined) return `CALL_NOT_ALLOWLISTED: (${maskAddress(to)}, ${selector}) is not in this bot's allowlist`;
  if (value > max) return `CALL_VALUE_NOT_ALLOWED: value ${value} > allowed ${max}`;
  if (selector === MULTICALL3_AGGREGATE3_SELECTOR) return multicall3Aggregate3Problem(policy, { chainId, to, data: d, value });
  if (selector === POLICY_SELECTORS.clipperTake) {
    const who = d.length >= 10 + 64 * 4 ? `0x${d.slice(10 + 64 * 3 + 24, 10 + 64 * 4)}` : "";
    if (!policy.takeCallees.has(who)) return "TAKE_CALLEE_NOT_ALLOWLISTED: Clipper.take who is not on KEEPER_SKY_TAKE_CALLEES";
  }
  if (selector === POLICY_SELECTORS.evcBatch) {
    const items = decodeEvcBatchItems(d);
    if (!items) return "EVC_BATCH_MALFORMED: cannot decode the batch items";
    const bad = evcBatchProblem(policy, { chainId, evc: to, items });
    if (bad) return bad;
  }
  return null;
}

/**
 * The durable nonce mark of one (chain, signer): { next, lastHash } = the latest nonce this journal accounts for, plus
 * `lastBounds` (markBoundsOf) when lastHash was signed against a rollup fee.
 */
export const nonceMarkPath = (stateDir, chainId, address) => path.join(stateDir, `live_nonce_mark_${chainId}_${lc(address)}.json`);
function createNonceMark(file, fsImpl) {
  function read() {
    let raw;
    try {
      raw = fsImpl.readFileSync(file, "utf8");
    } catch (err) {
      return err?.code === "ENOENT" ? null : { corrupt: true };
    }
    try {
      const m = JSON.parse(raw);
      return Number.isSafeInteger(m?.next) && m.next >= 0 ? m : { corrupt: true };
    } catch {
      return { corrupt: true };
    }
  }
  return {
    file,
    read,
    /**
     * W68 round 9 (P1-1c/e): writing a hash at the SAME `next` the mark already has appends it to the candidates
     * (the earlier ones move to `prior`, newest NONCE_MARK_MAX_CANDIDATES kept, an existing `charged` kept) instead of
     * replacing them: an earlier same-nonce transaction that still lands is our own, never foreign. A new `next`
     * (or no hash) clears them. A mark with one candidate is byte-identical to before.
     */
    write(next, lastHash = null, { lastHashCharged = false, rec = null, chargedHash = null } = {}) {
      try {
        const h = lastHash ? lc(lastHash) : null;
        let prior = [];
        let charged = lastHashCharged === true;
        let same = null;
        if (h) {
          const prev = read();
          if (prev && !prev.corrupt && prev.next === next) {
            const cands = nonceMarkCandidates(prev);
            same = cands.find((c) => c.hash === h) ?? null;
            prior = cands.filter((c) => c.hash !== h).slice(-(NONCE_MARK_MAX_CANDIDATES - 1));
            if (chargedHash) prior = prior.map((c) => (c.hash === chargedHash ? { ...c, charged: true } : c));
            if (same?.charged) charged = true;
          }
        }
        const bounds = rec ? (markBoundsOf(rec).lastBounds ?? null) : (same?.bounds ?? null);
        const probe = rec ? markProbeOf(rec) : (same?.probe ?? null);
        const doc = {
          schema: "APEX_EVM_LIVE_NONCE_MARK_V1", next, lastHash: h, ...(h && charged ? { lastHashCharged: true } : {}),
          ...(h && bounds ? { lastBounds: bounds } : {}), ...(h && probe ? { lastProbe: probe } : {}),
          ...(prior.length ? {
            prior: prior.map((c) => ({ hash: c.hash, ...(c.charged ? { charged: true } : {}), ...(c.bounds ? { bounds: c.bounds } : {}), ...(c.probe ? { probe: c.probe } : {}) })),
          } : {}),
        };
        fsyncWrite(fsImpl, file, `${JSON.stringify(doc)}\n`);
        return true;
      } catch {
        return false;
      }
    },
    /**
     * W69 (#755 nit): fsync `charged` onto the candidate `hash` signed at nonce `next`, every other field kept. true
     * when the flag is on disk, or the mark names no such candidate (nothing a restart could charge again); false when
     * the mark is unreadable or the write failed: the caller must not settle.
     */
    noteCharged(next, hash) {
      const prev = read();
      if (prev?.corrupt) return false;
      const h = lc(hash);
      const cands = prev && prev.next === next ? nonceMarkCandidates(prev) : [];
      const cand = cands.find((c) => c.hash === h);
      if (!cand || cand.charged) return true;
      const last = cands[cands.length - 1].hash;
      return this.write(next, last, { lastHashCharged: last === h, chargedHash: h });
    },
  };
}

/**
 * Open a live session for one bot (call only after loadEvmLiveConfig(...).ok). Order: key -> signer locks (every chain)
 * -> eth_chainId check -> V3 executor checks (code, operator == signer, not paused, treasury != signer) -> journals +
 * startup reconciliation -> first gas reading -> periodic telemetry. Any failure releases what was taken and throws.
 *
 * deps: { signer, relayAuthSigner, fetchImpl, now, say, onEvent, lockDir, haltFiles, fsImpl, breaker, readRpcFactory }
 *   breaker: { check() -> { ok, reason }, recordRevert({ chainId, gasCostWei, outcome, hash }),
 *              recordSuccess({ chainId, gasCostWei, expectedProfitWei, realizedProfitWei, hash }) }
 *     recordRevert outcomes (W67): REVERTED (gasUsed x effectiveGasPrice), SUCCESS_NET_LOSS (mined status 1 whose measured
 *     realised reward was below its gas: gas - reward; W68: a chargeUnknown probe that could not be read: the whole cost),
 *     UNKNOWN_OUTCOME (nonce consumed, no receipt on any endpoint: gasLimit x maxFeePerGas). A measured winner calls
 *     recordSuccess and is never charged. A mined success with NO probe is never charged: rec.expectedProfitWei is the
 *     clamped gate budget (min(plan profit, live minProfit), often already net of gas), not realised profit (W68 round 4).
 */
export async function openEvmLiveSession({ config, env = process.env, stateDir, deps = {} }) {
  const now = deps.now ?? (() => Date.now());
  const fsImpl = deps.fsImpl ?? fs;
  const onEvent = typeof deps.onEvent === "function" ? deps.onEvent : () => {};
  const emit = (type, fields = {}) => {
    try {
      onEvent({ ts: now(), type, botId: config.botId, ...fields });
    } catch {
      // an event sink failure never stops the session
    }
  };
  const haltFiles = deps.haltFiles ?? defaultHaltFiles({ stateDir, ...(deps.repoRoot ? { repoRoot: deps.repoRoot } : {}) });
  const lockDir = deps.lockDir ?? DEFAULT_SIGNER_LOCK_DIR;
  const breaker = deps.breaker ?? { check: () => ({ ok: true, reason: null }), recordRevert: () => {}, recordSuccess: () => {} };
  // W69 keepers trust: quorumProviders >= 2 makes the head, the pre-send probe, the simulation and the estimate agree on
  // that many DISTINCT providers (deps.providerKeyOf(url): one registrable domain is one witness). Default 1: unchanged.
  const quorumProviders = deps.quorumProviders ?? 1;
  if (!Number.isSafeInteger(quorumProviders) || quorumProviders < 1 || quorumProviders > 8) {
    throw new LiveSignerError("CONFIG_INVALID", "quorumProviders must be an integer in 1..8");
  }
  if (quorumProviders >= 2 && (typeof deps.providerKeyOf !== "function" || deps.readRpcFactory)) {
    throw new LiveSignerError("CONFIG_INVALID", "quorumProviders >= 2 needs deps.providerKeyOf and per-URL read clients");
  }
  const catchUpMs = deps.headCatchUpMs ?? HEAD_CATCH_UP_MS;
  if (!Number.isSafeInteger(catchUpMs) || catchUpMs < 0 || catchUpMs > 2_000) throw new LiveSignerError("CONFIG_INVALID", "headCatchUpMs must be an integer in 0..2000");
  const monoNow = deps.monoNow ?? (() => performance.now());
  const signer = deps.signer ?? loadSignerFromSource(env, config.keySource, { fsImpl });
  const relayAuthSigner = deps.relayAuthSigner ?? (config.relayAuthKeySource ? loadSignerFromSource(env, config.relayAuthKeySource, { fsImpl }) : null);
  // W62 B4: never sign relay auth with the funds key, and never open a relays-mode chain without a dedicated auth key
  if (relayAuthSigner && lc(relayAuthSigner.address) === lc(signer.address)) {
    throw new LiveSignerError("RELAY_AUTH_IS_FUNDS_KEY", `${config.prefix}_RELAY_AUTH_KEY must be a separate key, not the funds key`);
  }
  if (!relayAuthSigner && [...config.chains.values()].some((c) => c.submitMode === "relays")) {
    throw new LiveSignerError("NO_RELAY_AUTH_KEY", `relays mode needs ${config.prefix}_RELAY_AUTH_KEY_FILE (never the funds key)`);
  }
  const callPolicy = buildEvmCallPolicy({ config, env, signerAddress: signer.address });
  const locks = [];
  const chains = new Map();
  const releaseAll = () => {
    for (const l of locks.splice(0)) {
      try {
        l.release();
      } catch {
        // best effort on shutdown
      }
    }
  };
  const onExit = () => releaseAll();
  const locksHeld = () => locks.length > 0 && locks.every((l) => typeof l.held !== "function" || l.held());
  process.once("exit", onExit);
  let telemetryTimer = null;
  try {
    for (const c of config.chains.values()) {
      const lock = acquireSignerLock({ chainId: c.chainId, address: signer.address, dir: lockDir, now, fsImpl, isAlive: deps.isAlive });
      if (!lock.ok) throw new LiveSignerError("SIGNER_LOCK_REFUSED", lock.reason);
      locks.push(lock);
    }
    for (const c of config.chains.values()) {
      // W68 round 8 (P1-1): the read client checks each endpoint's eth_chainId before its first use and again after it
      // fails, so an endpoint silent here is only used later once it proves it is on this chain
      const rpc = deps.readRpcFactory ? deps.readRpcFactory(c) : createLiveReadRpc(c.readRpcUrls, { fetchImpl: deps.fetchImpl, now, chainId: c.chainId });
      // every endpoint that answers must be on this chain (a silent one is tolerated: it is verified on first use); none -> refuse
      // W68 round 9 (P1-2a): one view per read endpoint over the SAME chain-verified client (callAt: that endpoint, once,
      // gated on its eth_chainId like every other read), never a second client that skips the chain-id check
      const probes = deps.readRpcFactory ? [rpc] : c.readRpcUrls.map((_, i) => ({ call: (method, params = []) => rpc.callAt(i, method, params) }));
      if (typeof rpc.verifyEndpoint === "function" && !deps.readRpcFactory) {
        let ids = await Promise.allSettled(c.readRpcUrls.map((_, i) => rpc.verifyEndpoint(i)));
        if (ids.some((r) => r.status === "rejected" && r.reason?.wrongChain)) throw new LiveSignerError("WRONG_CHAIN", `an RPC for chain ${c.chainId} answered another chain id`);
        // none answered: once more after a short pause (the single-endpoint retry the per-URL probes used to give)
        if (!ids.some((r) => r.status === "fulfilled")) {
          await new Promise((r) => setTimeout(r, 150));
          ids = await Promise.allSettled(c.readRpcUrls.map((_, i) => rpc.verifyEndpoint(i)));
          if (ids.some((r) => r.status === "rejected" && r.reason?.wrongChain)) throw new LiveSignerError("WRONG_CHAIN", `an RPC for chain ${c.chainId} answered another chain id`);
        }
        if (!ids.some((r) => r.status === "fulfilled")) throw new LiveSignerError("RPC_UNAVAILABLE", `no RPC for chain ${c.chainId} answered eth_chainId`);
      } else {
        const ids = await Promise.allSettled(probes.map((p) => p.call("eth_chainId", [])));
        const answered = ids.filter((r) => r.status === "fulfilled");
        if (!answered.length) throw new LiveSignerError("RPC_UNAVAILABLE", `no RPC for chain ${c.chainId} answered eth_chainId`);
        for (const r of answered) {
          if (parseQuantity(r.value, "eth_chainId") !== BigInt(c.chainId)) throw new LiveSignerError("WRONG_CHAIN", `an RPC for chain ${c.chainId} answered another chain id`);
        }
      }
      if (c.executorV3) {
        const code = await rpc.call("eth_getCode", [c.executorV3, "latest"]);
        if (typeof code !== "string" || code.length <= 2) throw new LiveSignerError("EXECUTOR_NO_CODE", `chain ${c.chainId}: the V3 executor has no code`);
        const callView = (data) => rpc.call("eth_call", [{ to: c.executorV3, data }, "latest"]);
        const [op, paused, treasury, owner] = await Promise.all([callView(SEL_OPERATOR), callView(SEL_PAUSED), callView(SEL_TREASURY), callView(SEL_OWNER)]);
        if (lc(wordAddress(op)) !== lc(signer.address)) throw new LiveSignerError("EXECUTOR_OPERATOR_MISMATCH", `chain ${c.chainId}: executor operator() is not this key`);
        if (word(paused) !== 0n) throw new LiveSignerError("EXECUTOR_PAUSED", `chain ${c.chainId}: the V3 executor is paused`);
        const tre = lc(wordAddress(treasury));
        if (tre === lc(signer.address) || tre === ZERO_ADDRESS) throw new LiveSignerError("EXECUTOR_TREASURY_HOT", `chain ${c.chainId}: treasury must be a cold address`);
        if (config.treasury && tre !== config.treasury) throw new LiveSignerError("EXECUTOR_TREASURY_MISMATCH", `chain ${c.chainId}: treasury() != APEX_TREASURY_ADDRESS`);
        if (lc(wordAddress(owner)) === lc(signer.address)) throw new LiveSignerError("EXECUTOR_OWNER_IS_HOT", `chain ${c.chainId}: the hot key must not own the executor`);
      }
      const submitter = deps.submitterFactory
        ? deps.submitterFactory(c, relayAuthSigner)
        : createSubmitter({
          chainId: c.chainId, mode: c.submitMode, relays: c.relays, sequencerUrls: c.sequencerUrls, publicUrls: c.readRpcUrls,
          authSigner: relayAuthSigner, fetchImpl: deps.fetchImpl, bundleBlocks: config.bundleBlocks,
        });
      const journal = createPendingJournal(pendingJournalPath(stateDir, c.chainId, signer.address), { fsImpl });
      journal.load();
      const telemetry = createGasTelemetry({ rpc, address: signer.address, gasAsset: c.gasAsset, floorWei: config.gasFloorWei ?? 0n, now });
      const mark = createNonceMark(nonceMarkPath(stateDir, c.chainId, signer.address), fsImpl);
      // W67 KEEPERS-A-3: one client per read endpoint, so a receipt one lagging backend hides is still found
      const receiptRpcs = deps.receiptRpcsFactory ? deps.receiptRpcsFactory(c) : probes.length > 1 ? probes : [];
      const providers = quorumProviders >= 2 ? c.readRpcUrls.map((u) => deps.providerKeyOf(u) ?? null) : null;
      // headFloor { number, atMs }: the head the last SIGNED transaction on this chain was simulated at (W68 round 8: set
      // only once a transaction is journalled, never by a plan that was refused; it binds for maxHeadAgeMs, then lapses)
      chains.set(c.chainId, { cfg: c, rpc, providers, quorum: quorumProviders, receiptRpcs, submitter, journal, mark, telemetry, last: null, lastReconcile: null, headFloor: null });
    }
  } catch (err) {
    releaseAll();
    process.removeListener("exit", onExit);
    throw err instanceof LiveSignerError ? err : new LiveSignerError("LIVE_PREFLIGHT_FAILED", String(err?.code || err?.message || "error").slice(0, 120));
  }

  const stats = { cycles: 0, attempted: 0, broadcast: 0, skipped: 0, reconciled: 0, reverted: 0, succeeded: 0, dropped: 0, netLoss: 0, unknownOutcome: 0 };
  const recent = [];
  const record = (r) => {
    recent.push(r);
    if (recent.length > 25) recent.shift();
  };

  /**
   * After a settle: a mined record moves the mark past its nonce; any other outcome leaves it at the record's nonce and
   * remembers the hash (only that hash, found mined later, can explain a +1 nonce without a foreign transaction).
   */
  const markSettled = (ch, rec, mined, charged = false) => ch.mark.write(mined ? rec.nonce + 1 : rec.nonce, mined ? null : lc(rec.hash), { lastHashCharged: charged, rec });

  /**
   * W67 P2 #7: hashes already charged to the breaker. In memory for this session, plus a best-effort `breakerCharged`
   * flag on the journal record, so a transient SETTLE_FAILED retry (even after a restart) never charges twice.
   * W69 (#755 nit): the flag is also fsync'd onto the nonce mark's candidate, which outlives the journal record (a
   * restart after the record is removed finds the hash through the mark). true only when both are on disk: the caller
   * settles only then. Always called AFTER the breaker call, so a crash in between can repeat a charge, never lose one.
   */
  const chargedHashes = new Set();
  const alreadyCharged = (rec) => chargedHashes.has(lc(rec.hash)) || rec.breakerCharged === true;
  const noteCharged = (ch, rec) => {
    chargedHashes.add(lc(rec.hash));
    let journalled = false;
    try {
      journalled = ch.journal.update({ breakerCharged: true });
    } catch {
      // the in-memory set still holds for this session
    }
    return ch.mark.noteCharged(rec.nonce, rec.hash) && journalled;
  };
  /** SETTLE_FAILED (retried next pass); `flagged` false: `charged` is not on disk yet, so nothing was removed. */
  const settleFailed = (ch, rec, flagged = true) => (ch.lastReconcile = { state: "SETTLE_FAILED", hash: rec.hash, ...(flagged ? {} : { reason: "CHARGED_FLAG_UNWRITABLE" }) });

  /** null when the chain's latest nonce is the one this journal accounts for; else refuse (and record) FOREIGN_NONCE. */
  async function foreignNonceProblem(ch, latest) {
    const m = ch.mark.read();
    if (m?.corrupt) return `NONCE_MARK_CORRUPT: ${path.basename(ch.mark.file)}; check the wallet, then remove it`;
    if (!m) {
      // first send ever on this (chain, key): adopt the chain's nonce as the baseline (the journal is clear here)
      if (!ch.mark.write(Number(latest))) return "NONCE_MARK_UNWRITABLE (nothing was signed)";
      emit("LIVE_NONCE_BASELINE", { chainId: ch.cfg.chainId, nonce: Number(latest) });
      return null;
    }
    if (BigInt(m.next) === latest) return null;
    // W68 round 9 (P1-1c/e): EVERY transaction signed at m.next that the mark remembers, not only the newest
    const found = latest === BigInt(m.next) + 1n ? await minedCandidate(ch, nonceMarkCandidates(m)) : null;
    if (found) {
      // our own transaction did land after all (a lagging read node / a late landing): account for it, nothing foreign
      // happened
      if (!(await accountLateLanding(ch, Number(m.next), found))) return "NONCE_MARK_UNWRITABLE (nothing was signed)";
      // the healed mark names no hash: the found one was mined at m.next, so it can never explain the chain moving past
      // `latest` (a transaction at `latest` that this signer did not mark first is foreign: FOREIGN_NONCE)
      if (!ch.mark.write(Number(latest), null)) return "NONCE_MARK_UNWRITABLE (nothing was signed)";
      emit("LIVE_NONCE_MARK_HEALED", { chainId: ch.cfg.chainId, hash: found.cand.hash, nonce: Number(latest) });
      return null;
    }
    emit("LIVE_FOREIGN_NONCE", { chainId: ch.cfg.chainId, expected: m.next, latest: Number(latest) });
    return `FOREIGN_NONCE: chain nonce ${latest} != journal ${m.next}; a transaction this journal does not know used this key. Check the wallet, then remove ${path.basename(ch.mark.file)}`;
  }

  /**
   * W67 KEEPERS-A-3: the first valid receipt for `hash` from the failover client or ANY single read endpoint, with the
   * client that served it ({ rc, rpc }), else null.
   */
  async function receiptFromAnyEndpoint(ch, hash) {
    const clients = [ch.rpc, ...(ch.receiptRpcs ?? [])];
    const answers = await Promise.allSettled(clients.map((r) => r.call("eth_getTransactionReceipt", [hash])));
    for (let i = 0; i < answers.length; i++) {
      const a = answers[i];
      if (a.status === "fulfilled" && isValidMinedReceipt(a.value, hash)) return { rc: a.value, rpc: clients[i] };
    }
    return null;
  }

  /**
   * W68 round 9: the one of `cands` (nonce mark candidates, all signed at the same nonce, so at most one can be mined)
   * that has a valid receipt on any endpoint, as { cand, rc, rpc }, else null. All looked up in parallel.
   */
  async function minedCandidate(ch, cands) {
    if (!cands.length) return null;
    const got = await Promise.all(cands.map((c) => receiptFromAnyEndpoint(ch, c.hash)));
    const k = got.findIndex(Boolean);
    return k < 0 ? null : { cand: cands[k], rc: got[k].rc, rpc: got[k].rpc };
  }

  /**
   * W68 round 9 (P1-1c): whether ANY read endpoint still knows `hash` (eth_getTransactionByHash), asked of every endpoint
   * in parallel. "KNOWN": one returned it. "UNSEEN": at least one answered null, none returned it, none answered
   * anything else. "UNSURE": otherwise (none answered, or an answer that is neither). Only UNSEEN may settle a record
   * as dropped / expired: one endpoint that evicted the transaction never speaks for another that still has it.
   */
  async function txSeenAnywhere(ch, hash) {
    const clients = ch.receiptRpcs?.length ? ch.receiptRpcs : [ch.rpc];
    const answers = await Promise.allSettled(clients.map((r) => r.call("eth_getTransactionByHash", [hash])));
    let nulls = 0;
    for (const a of answers) {
      if (a.status !== "fulfilled") continue;
      if (a.value && typeof a.value === "object" && lc(a.value.hash) === lc(hash)) return "KNOWN";
      if (a.value === null) nulls += 1;
      else return "UNSURE";
    }
    return nulls > 0 ? "UNSEEN" : "UNSURE";
  }

  /**
   * W68 round 9 (P1-1a): the highest head number any read endpoint answers (each once, in parallel, chain-verified),
   * never below `seen` (the head the failover client already gave). One frozen or lagging endpoint never decides how
   * far the chain has come.
   */
  async function highestHead(ch, seen) {
    const rpc = ch.rpc;
    if (typeof rpc.callAt !== "function" || !(rpc.size > 1)) return seen;
    const got = await Promise.allSettled(Array.from({ length: rpc.size }, (_, i) => rpc.callAt(i, "eth_getBlockByNumber", ["latest", false])));
    let top = seen;
    for (const g of got) {
      if (g.status !== "fulfilled") continue;
      try {
        const n = parseQuantity(g.value?.number, "block number");
        if (n > top) top = n;
      } catch {
        // an endpoint without a usable head says nothing
      }
    }
    return top;
  }

  /**
   * Charge a mined status-1 transaction whose measured reward (realizedProfitOf) is below its landed cost, or whose
   * chargeUnknown probe cannot be read (W68), as SUCCESS_NET_LOSS. Returns { realized, netLossWei, unknown }; the caller
   * decides about recordSuccess. ONE rule for a journalled record (settleMined) and a late landing (accountLateLanding).
   */
  async function chargeNetLoss(ch, rec, rc, gasCostWei, servedBy) {
    const chainId = ch.cfg.chainId;
    const realized = await realizedProfitOf(ch, rec, rc, servedBy);
    let netLossWei = 0n;
    const unknown = realized.probed && realized.wei === null;
    if (unknown) {
      emit("LIVE_TX_REALIZED_UNKNOWN", { chainId, hash: rec.hash, nonce: rec.nonce, gasCostWei: gasCostWei.toString() });
      // W68: this probe fails toward the breaker: an unreadable reward is charged as if it delivered nothing
      if (rec.realizedProbe?.chargeUnknown === true && gasCostWei > 0n) netLossWei = gasCostWei;
    } else if (realized.probed && gasCostWei > realized.wei) {
      // KEEPERS-A-2: it succeeded but delivered less than its gas -> the net loss is charged like reverted gas
      netLossWei = gasCostWei - realized.wei;
    }
    if (netLossWei > 0n) {
      stats.netLoss = (stats.netLoss ?? 0) + 1;
      breaker.recordRevert({ chainId, gasCostWei: netLossWei, outcome: "SUCCESS_NET_LOSS", hash: rec.hash });
    }
    return { realized, netLossWei, unknown };
  }

  /**
   * A transaction found mined through the nonce mark (settled unmined earlier, or superseded by a later same-nonce
   * signature), charged exactly once unless already charged (the UNKNOWN_OUTCOME worst case, or this session).
   * W67 KEEPERS-A-3: a REVERT is charged by the rule settleMined uses (landedCostWei) on the bounds the mark kept.
   * W68 round 9 (P1-1d): a SUCCESS is measured like settleMined does (realizedProfitOf on the probe the mark kept) and a
   * net loss is charged; a measured or unprobed winner is not recorded (an unproven late win never resets the streak).
   * W69 (#755 nit): returns whether the caller may settle. Once the breaker call returned, `charged` is fsync'd onto the
   * mark's candidate BEFORE any settle, so a crash or a failed settle after it never charges again on restart. false:
   * the flag is not on disk; nothing is settled and the next pass retries the flag (never the charge, this session).
   */
  async function accountLateLanding(ch, nonce, { cand, rc, rpc }) {
    noteRealizedProfit(ch, cand.hash, rc, lateGasPaidWei(ch, cand, rc));
    const chainId = ch.cfg.chainId;
    if (cand.charged) return true;
    if (chargedHashes.has(cand.hash)) return ch.mark.noteCharged(nonce, cand.hash);
    const bounds = cand.bounds;
    let gasCostWei = landedCostWei(bounds ?? {}, rc);
    if (!bounds && l1FeeModelOf(chainId) === "OP") {
      // Fail safe: a mark written before the bounds existed (or whose bounds do not parse) cannot say what this rollup
      // transaction was signed against. Charge what the receipt shows, and never less than the session's whole
      // per-transaction cost cap (the most the signer's own gate lets one transaction cost).
      if (typeof rc.l1Fee === "string" && HEX_QTY_RE.test(rc.l1Fee)) gasCostWei += BigInt(rc.l1Fee);
      if (gasCostWei < ch.cfg.maxTxCostWei) gasCostWei = ch.cfg.maxTxCostWei;
    }
    chargedHashes.add(cand.hash); // before any await: a concurrent pass never charges it too
    try {
      if (rc.status === "0x0") {
        stats.reverted += 1;
        breaker.recordRevert({ chainId, gasCostWei, outcome: "REVERTED", hash: cand.hash });
        emit("LIVE_TX_REVERTED", { chainId, hash: cand.hash, nonce, gasCostWei: gasCostWei.toString(), late: true });
      } else if (cand.probe) {
        const rec = { hash: cand.hash, nonce, realizedProbe: cand.probe.realizedProbe, expectedProfitWei: cand.probe.expectedProfitWei };
        const { realized, netLossWei } = await chargeNetLoss(ch, rec, rc, gasCostWei, rpc);
        emit(netLossWei > 0n ? "LIVE_TX_NET_LOSS" : "LIVE_TX_MINED", {
          chainId, hash: cand.hash, nonce, gasCostWei: gasCostWei.toString(), late: true,
          realizedProfitWei: realized.wei === null ? null : realized.wei.toString(), ...(netLossWei > 0n ? { netLossWei: netLossWei.toString() } : {}),
        });
      } else {
        return true; // an unprobed success: nothing is charged, so there is nothing a restart could charge again
      }
    } catch (err) {
      chargedHashes.delete(cand.hash); // the charge did not complete: nothing is flagged, the next pass makes it
      throw err;
    }
    return ch.mark.noteCharged(nonce, cand.hash);
  }

  /**
   * W67 KEEPERS-A-2: the reward this mined transaction actually delivered, from the journalled realizedProbe (a uint256
   * view such as balanceOf(beneficiary) read at the receipt's block and the block before; native wei = delta x num /
   * den). { probed: false } without a probe; { probed: true, wei: null } when the probe could not be read.
   */
  async function realizedProfitOf(ch, rec, rc, servedBy = null) {
    const p = rec.realizedProbe;
    if (!p) return { probed: false, wei: null };
    let bn;
    try {
      bn = parseQuantity(rc.blockNumber, "block number");
    } catch {
      return { probed: true, wei: null };
    }
    if (bn <= 0n) return { probed: true, wei: null };
    const blockHash = typeof rc.blockHash === "string" && HASH_RE.test(lc(rc.blockHash)) ? lc(rc.blockHash) : null;
    // the endpoint that served the receipt first (a lagging primary may not have the block yet), then every other one
    const clients = [...new Set([servedBy, ...(ch.receiptRpcs ?? []), ch.rpc].filter(Boolean))];
    for (const rpc of clients) {
      try {
        let afterTag = toQuantity(bn);
        let beforeTag = toQuantity(bn - 1n);
        if (blockHash) {
          // pin the read to the receipt's block: this endpoint's block bn must BE that block (no reorg / other fork),
          // then read by EIP-1898 block hash at it and at its parent
          const blk = await rpc.call("eth_getBlockByNumber", [toQuantity(bn), false]);
          if (!blk || lc(blk.hash) !== blockHash || !HASH_RE.test(lc(blk.parentHash ?? ""))) continue;
          afterTag = { blockHash };
          beforeTag = { blockHash: lc(blk.parentHash) };
        }
        const at = (tag) => rpc.call("eth_call", [{ to: p.to, data: p.data }, tag]);
        const [after, before] = await Promise.all([at(afterTag), at(beforeTag)]);
        const delta = word(after) - word(before);
        return { probed: true, wei: delta > 0n ? (delta * BigInt(p.scaleNum)) / BigInt(p.scaleDen) : 0n };
      } catch {
        // try the next endpoint
      }
    }
    return { probed: true, wei: null };
  }

  // ---- W69: realized profit from the V3 executor's ProfitSwept logs (realized_profit.mjs) -------------------------
  const realizedLedgers = new Map();
  /** The durable realized-profit ledger of one chain (opened on first use); null when the chain has no V3 executor. */
  const realizedLedger = (ch) => {
    const { chainId, executorV3 } = ch.cfg;
    if (!executorV3) return null;
    if (!realizedLedgers.has(chainId)) {
      const topic0 = keccak256Hex(utf8Bytes(PROFIT_SWEPT_SIGNATURE));
      realizedLedgers.set(chainId, createRealizedProfitLedger(realizedProfitPath(stateDir, chainId, signer.address), { chainId, executor: executorV3, topic0, fsImpl }));
    }
    return realizedLedgers.get(chainId);
  };
  /**
   * Record what the receipt of a landed transaction proves the executor swept, BEFORE the caller settles its journal
   * record or heals its nonce mark. Once per hash. Throws REALIZED_PROFIT_UNWRITTEN when a new entry could not be made
   * durable: the caller's record / mark then stays as it is and the next pass offers the same receipt again.
   */
  function noteRealizedProfit(ch, hash, rc, gasPaidWei) {
    const out = realizedLedger(ch)?.record({ hash, receipt: rc, gasPaidWei });
    if (!out) return;
    if (!out.ok) throw new LiveSignerError("REALIZED_PROFIT_UNWRITTEN", out.reason);
    if (out.recorded) {
      const { hash: h, blockNumber, sweeps } = out.entry;
      emit("LIVE_REALIZED_PROFIT", { chainId: ch.cfg.chainId, hash: h, blockNumber, gasPaidWei: gasPaidWei.toString(), sweeps: sweeps.map((s) => ({ token: s.token, profit: s.profit })) });
    }
    else if (out.anomaly) emit("LIVE_REALIZED_PROFIT_UNREAD", { chainId: ch.cfg.chainId, hash: lc(hash), reason: out.reason });
  }
  /** What a late landing paid: landedCostWei, plus the receipt's own l1Fee when an OP mark kept no bounds to charge by. */
  const lateGasPaidWei = (ch, cand, rc) => landedCostWei(cand.bounds ?? {}, rc)
    + (!cand.bounds && l1FeeModelOf(ch.cfg.chainId) === "OP" && typeof rc.l1Fee === "string" && HEX_QTY_RE.test(rc.l1Fee) ? BigInt(rc.l1Fee) : 0n);
  /** The realized block of the status: one entry per chain that has a V3 executor. Sits beside the simulated totals. */
  const realizedProfitStatus = () => ({
    schema: REALIZED_PROFIT_SCHEMA,
    chains: Object.fromEntries([...chains.values()].filter((ch) => ch.cfg.executorV3)
      .map((ch) => [String(ch.cfg.chainId), realizedLedger(ch).status({ isNativeToken: deps.isNativeProfitToken })])),
  });

  /** Account one mined receipt for the journalled record exactly once, then settle it. */
  async function settleMined(ch, rec, rc, servedBy = null) {
    const chainId = ch.cfg.chainId;
    const gasCostWei = landedCostWei(rec, rc);
    const ok = rc.status === "0x1";
    const expectedProfitWei = /^\d{1,78}$/.test(String(rec.expectedProfitWei ?? "")) ? BigInt(rec.expectedProfitWei) : null;
    let realized = { probed: false, wei: null };
    let netLossWei = 0n;
    const charged = alreadyCharged(rec);
    if (charged) {
      // a SETTLE_FAILED retry: the breaker already saw this hash; only the flags and the settle are retried
    } else if (ok) {
      stats.succeeded += 1;
      const measured = await chargeNetLoss(ch, rec, rc, gasCostWei, servedBy);
      realized = measured.realized;
      netLossWei = measured.netLossWei;
      // an unmeasurable reward never resets the revert streak (an unproven win), and a winner is never charged
      if (!measured.unknown && netLossWei === 0n) {
        breaker.recordSuccess({ chainId, gasCostWei, expectedProfitWei, realizedProfitWei: realized.wei, hash: rec.hash });
      }
    } else {
      stats.reverted += 1;
      breaker.recordRevert({ chainId, gasCostWei, outcome: "REVERTED", hash: rec.hash });
    }
    // W69 (#755 nit): `charged` is on disk (journal record AND nonce mark) before the record is removed. It is written
    // BEFORE the realized-profit ledger, so a ledger write that fails (and blocks the settle) never makes the retry
    // charge the breaker again; the ledger record is idempotent per hash, so the retry only re-attempts it.
    const flagged = noteCharged(ch, rec);
    if (!flagged) return settleFailed(ch, rec, flagged);
    noteRealizedProfit(ch, rec.hash, rc, gasCostWei);
    if (!ch.journal.settle(rec.hash)) return settleFailed(ch, rec, flagged);
    markSettled(ch, rec, true);
    stats.reconciled += 1;
    const fields = { chainId, hash: rec.hash, nonce: rec.nonce, gasCostWei: gasCostWei.toString() };
    if (realized.probed) fields.realizedProfitWei = realized.wei === null ? null : realized.wei.toString();
    if (netLossWei > 0n) fields.netLossWei = netLossWei.toString();
    emit(ok ? (netLossWei > 0n ? "LIVE_TX_NET_LOSS" : "LIVE_TX_MINED") : "LIVE_TX_REVERTED", fields);
    return (ch.lastReconcile = {
      state: ok ? (netLossWei > 0n ? "MINED_SUCCESS_NET_LOSS" : "MINED_SUCCESS") : "MINED_REVERTED", hash: rec.hash, gasCostWei: gasCostWei.toString(),
      ...(realized.probed ? { realizedProfitWei: realized.wei === null ? null : realized.wei.toString() } : {}),
    });
  }

  async function reconcile(chainId) {
    const ch = chains.get(chainId);
    if (!ch) return { state: "UNKNOWN_CHAIN" };
    const rec = ch.journal.record();
    if (ch.journal.corrupt()) return (ch.lastReconcile = { state: "CORRUPT", reason: ch.journal.blockReason() });
    if (!rec) return (ch.lastReconcile = { state: "CLEAR" });
    try {
      const rc = await ch.rpc.call("eth_getTransactionReceipt", [rec.hash]);
      if (isValidMinedReceipt(rc, rec.hash)) return await settleMined(ch, rec, rc, ch.rpc);
      const [latestHex, head] = await Promise.all([
        ch.rpc.call("eth_getTransactionCount", [rec.from, "latest"]),
        ch.rpc.call("eth_getBlockByNumber", ["latest", false]),
      ]);
      const latest = parseQuantity(latestHex, "nonce");
      const headNum = parseQuantity(head?.number, "block number");
      if (latest > BigInt(rec.nonce)) {
        // the nonce is consumed but the failover read gave no receipt for our hash. W67 KEEPERS-A-3: receipts and nonces
        // can come from different (lagging / load-balanced) backends, so ask EVERY configured read endpoint first; a
        // receipt found anywhere is accounted exactly (a revert charges gasUsed x effectiveGasPrice to the breaker).
        // W68 round 9 (P1-1c/e): in parallel, every EARLIER transaction this signer signed at the same nonce (settled
        // unmined, then re-signed): if one of them is the one that mined, the nonce went to us, not to another sender
        const m = ch.mark.read();
        const earlier = m && !m.corrupt && m.next === rec.nonce ? nonceMarkCandidates(m).filter((c) => c.hash !== lc(rec.hash)) : [];
        const [again, own] = await Promise.all([receiptFromAnyEndpoint(ch, rec.hash), minedCandidate(ch, earlier)]);
        if (again) return await settleMined(ch, rec, again.rc, again.rpc);
        if (own) {
          // our own earlier transaction mined at this nonce: account it exactly (late landing), and settle this record
          // uncharged (it can never land now); the mark moves past the nonce
          const flagged = await accountLateLanding(ch, rec.nonce, own);
          if (!flagged || !ch.journal.settle(rec.hash)) return settleFailed(ch, rec, flagged);
          ch.mark.write(rec.nonce + 1, null); // if this write is lost, the next send heals from the candidates
          stats.reconciled += 1;
          emit("LIVE_TX_SUPERSEDED_BY_OWN", { chainId, hash: rec.hash, nonce: rec.nonce, minedHash: own.cand.hash });
          return (ch.lastReconcile = { state: "SUPERSEDED_BY_OWN", hash: rec.hash, minedHash: own.cand.hash });
        }
        // Still unseen: another transaction used the nonce, or every endpoint lags. Fail closed: unless the bytes never
        // left this process, charge the worst case (gasLimit x maxFeePerGas) to the breaker as an UNKNOWN_OUTCOME (it
        // counts toward the revert streak, so repeated consumed-by-other trips it), then settle (the nonce can never
        // carry our transaction now) and alert loudly.
        let chargedWei = 0n;
        let flagged = true;
        if (rec.state !== "SIGNED_NOT_SENT") {
          chargedWei = worstCaseGasWei(rec);
          if (!alreadyCharged(rec)) {
            stats.unknownOutcome = (stats.unknownOutcome ?? 0) + 1;
            breaker.recordRevert({ chainId, gasCostWei: chargedWei, outcome: "UNKNOWN_OUTCOME", hash: rec.hash });
          }
          flagged = noteCharged(ch, rec);
        }
        if (!flagged || !ch.journal.settle(rec.hash)) return settleFailed(ch, rec, flagged);
        // the mark stays at rec.nonce: the next send sees FOREIGN_NONCE until our hash is found (and, if found reverted,
        // is not charged again: lastHashCharged)
        markSettled(ch, rec, false, chargedWei > 0n);
        stats.reconciled += 1;
        emit("LIVE_NONCE_CONSUMED_BY_OTHER", { chainId, hash: rec.hash, nonce: rec.nonce, chargedWei: chargedWei.toString() });
        return (ch.lastReconcile = { state: "NONCE_CONSUMED_BY_OTHER", hash: rec.hash, chargedWei: chargedWei.toString() });
      }
      if (rec.state === "SIGNED_NOT_SENT") {
        // written, then refused before any endpoint got the bytes: the transaction cannot exist anywhere else
        if (!ch.journal.settle(rec.hash)) return (ch.lastReconcile = { state: "SETTLE_FAILED", hash: rec.hash });
        markSettled(ch, rec, false);
        stats.reconciled += 1;
        return (ch.lastReconcile = { state: "NEVER_SENT", hash: rec.hash });
      }
      if (rec.mode === "relays" && rec.expiring === true) {
        const maxBlock = BigInt(rec.maxBlockNumber ?? "0");
        if (headNum > maxBlock + 1n) {
          // W67 KEEPERS-A-3: a lagging primary can show a stale nonce AND no receipt; ask every endpoint before expiring
          const late = await receiptFromAnyEndpoint(ch, rec.hash);
          if (late) return await settleMined(ch, rec, late.rc, late.rpc);
          if (!ch.journal.settle(rec.hash)) return (ch.lastReconcile = { state: "SETTLE_FAILED", hash: rec.hash });
          markSettled(ch, rec, false);
          stats.reconciled += 1;
          stats.dropped += 1;
          emit("LIVE_TX_EXPIRED_UNMINED", { chainId, hash: rec.hash, nonce: rec.nonce, maxBlockNumber: maxBlock.toString() });
          return (ch.lastReconcile = { state: "EXPIRED_UNMINED", hash: rec.hash });
        }
        // W68 round 8 (P1-1) / round 9 (P1-1a): the head has not passed maxBlockNumber + 1. A private bundle never shows
        // in a read node's mempool, so "no endpoint knows it" says nothing while its target blocks are still ahead:
        // builders keep it until maxBlockNumber. Expiry is decided by BLOCKS, never by the wall clock alone (block times
        // run from 250 ms to 12 s+, and the PC clock may be off). Past dropAfterMs (a grace period only), every endpoint's
        // head is read once in parallel and the record expires only when
        //   (1) some verified endpoint's head is past maxBlockNumber + 1 (the failover client's head is frozen or lags), or
        //   (2) every endpoint's head is still BELOW the head it was signed at: that head was bogus (another chain's, far
        //       ahead), so its maxBlockNumber can never be reached in a useful time, and then only when no endpoint knows
        //       the transaction and no receipt exists anywhere.
        // A head in [signed head, maxBlockNumber + 1] is a live window: PENDING, whatever the clock says.
        if (now() - Number(rec.signedAtMs ?? now()) > config.dropAfterMs) {
          const top = await highestHead(ch, headNum);
          const signedHead = isDecString(String(rec.headBlock ?? "")) ? BigInt(rec.headBlock) : null;
          const passed = top > maxBlock + 1n;
          const belowSigned = !passed && signedHead !== null && top < signedHead;
          const [late, anywhere] = passed || belowSigned
            ? await Promise.all([receiptFromAnyEndpoint(ch, rec.hash), belowSigned ? txSeenAnywhere(ch, rec.hash) : null])
            : [null, null];
          if (late) return await settleMined(ch, rec, late.rc, late.rpc);
          const bogusAhead = belowSigned && anywhere === "UNSEEN";
          if (passed || bogusAhead) {
            if (!ch.journal.settle(rec.hash)) return (ch.lastReconcile = { state: "SETTLE_FAILED", hash: rec.hash });
            markSettled(ch, rec, false);
            stats.reconciled += 1;
            stats.dropped += 1;
            emit("LIVE_TX_EXPIRED_UNMINED", { chainId, hash: rec.hash, nonce: rec.nonce, maxBlockNumber: maxBlock.toString(), headBlock: top.toString(), ...(bogusAhead ? { stuckHead: true } : {}) });
            return (ch.lastReconcile = { state: "EXPIRED_UNMINED", hash: rec.hash, ...(bogusAhead ? { stuckHead: true } : {}) });
          }
        }
        return (ch.lastReconcile = { state: "PENDING", hash: rec.hash, untilBlock: maxBlock.toString() });
      }
      const known = await ch.rpc.call("eth_getTransactionByHash", [rec.hash]);
      if (known && typeof known === "object" && lc(known.hash) === lc(rec.hash)) return (ch.lastReconcile = { state: "PENDING_KNOWN", hash: rec.hash });
      if (known === null && now() - Number(rec.signedAtMs ?? now()) > config.dropAfterMs) {
        // W68 round 9 (P1-1c): the failover client's null is one endpoint's view; before dropping, ask every endpoint for
        // a receipt and for the transaction, in parallel (a receipt wins: a mined transaction is "known" too)
        const [late, anywhere] = await Promise.all([receiptFromAnyEndpoint(ch, rec.hash), txSeenAnywhere(ch, rec.hash)]);
        if (late) return await settleMined(ch, rec, late.rc, late.rpc);
        if (anywhere === "KNOWN") return (ch.lastReconcile = { state: "PENDING_KNOWN", hash: rec.hash });
        if (anywhere !== "UNSEEN") return (ch.lastReconcile = { state: "PENDING_UNSEEN", hash: rec.hash });
        if (!ch.journal.settle(rec.hash)) return (ch.lastReconcile = { state: "SETTLE_FAILED", hash: rec.hash });
        markSettled(ch, rec, false);
        stats.reconciled += 1;
        stats.dropped += 1;
        emit("LIVE_TX_DROPPED_UNKNOWN", { chainId, hash: rec.hash, nonce: rec.nonce });
        return (ch.lastReconcile = { state: "DROPPED_UNKNOWN", hash: rec.hash });
      }
      return (ch.lastReconcile = { state: "PENDING_UNSEEN", hash: rec.hash });
    } catch (err) {
      // ambiguous: keep the record (it blocks every send on this chain) and retry next tick
      return (ch.lastReconcile = { state: "AMBIGUOUS", hash: rec.hash, code: String(err?.code || "ERROR").slice(0, 40) });
    }
  }

  async function reconcileAll() {
    const out = {};
    for (const cid of chains.keys()) out[cid] = await reconcile(cid);
    return out;
  }

  const startup = await reconcileAll();
  emit("LIVE_SESSION_OPEN", { signer: maskAddress(signer.address), chains: [...chains.keys()], startup });
  await Promise.all([...chains.values()].map((ch) => ch.telemetry.refresh()));
  const tick = () => {
    for (const ch of chains.values()) void ch.telemetry.refresh();
  };
  telemetryTimer = setInterval(tick, config.telemetryRefreshMs ?? 10_000);
  telemetryTimer.unref?.();

  const halt = () => probeHalt(haltFiles, { fsImpl });

  /**
   * OP Stack: an upper bound, at the head block's L1 prices, on what the chain debits on top of gas for ANY type-2
   * transaction to (to, value, data) that this chain's caps allow: getL1FeeUpperBound(size bound) and
   * getOperatorFee(gas cap), both monotonic, so the bound holds whatever nonce, fees and gas limit are signed.
   * W68 round 7 (P1-2): this IS a profit / cost gate, so both reads are pinned to the simulation block (`blockTag`, the
   * head executeOne accepted) and sent `pinned`: a lagging endpoint can only say it lacks that block (failover to a
   * caught-up one), and any other error answer (a rate limit included) is final -> L1_FEE_UNAVAILABLE, nothing signed.
   * An older block's L1 price can never stand in for the head's.
   * Never throws: { l1Wei, operatorWei, sizeBound } or { problem } (missing, malformed or zero -> the caller refuses).
   * W69 round 2 (quorum, `idxs`): both views are asked of EVERY endpoint that confirmed the simulation, in one parallel
   * round; only a well-formed pair counts, every pair must be the same (exact: two views of one block's state), and
   * `quorum` distinct providers must have answered (L1_FEE_PROVIDER_DISAGREEMENT / L1_FEE_QUORUM_UNMET).
   */
  async function readOpStackFee(ch, { to, value, data, gasCap, blockTag, start = null, idxs = null }) {
    try {
      const c = ch.cfg;
      const sizeBound = BigInt(unsignedEip1559Length({
        chainId: c.chainId, nonce: 2n ** 64n - 2n, maxPriorityFeePerGas: c.maxPriorityFeeWei, maxFeePerGas: c.maxFeeWei + c.maxPriorityFeeWei,
        gasLimit: c.maxGasLimit, to, value, data,
      }));
      if (blockTag === undefined || blockTag === null || blockTag === "latest") return { problem: "L1_FEE_UNPINNED: no simulation block to read the fee at" };
      const call = (sel, arg) => ["eth_call", [{ to: OP_GAS_PRICE_ORACLE, data: `${sel}${arg.toString(16).padStart(64, "0")}` }, blockTag]];
      const reads = [call(SEL_L1_FEE_UPPER_BOUND, opFeeSizeArg(sizeBound)), call(SEL_OPERATOR_FEE, gasCap)];
      let l1Hex;
      let opHex;
      if (Array.isArray(idxs)) {
        const well = (h) => typeof h === "string" && WORD_RE.test(h);
        const got = (await Promise.all(idxs.map((idx) => Promise.all(reads.map(([m, p]) => ch.rpc.callAt(idx, m, p))).then((v) => ({ idx, v }), () => null))))
          .filter((x) => x && well(x.v[0]) && well(x.v[1]));
        const odd = got.find((x) => BigInt(x.v[0]) !== BigInt(got[0].v[0]) || BigInt(x.v[1]) !== BigInt(got[0].v[1]));
        if (odd) return { problem: `L1_FEE_PROVIDER_DISAGREEMENT: signer providers quote L1 fee ${BigInt(got[0].v[0])} and ${BigInt(odd.v[0])} (operator fee ${BigInt(got[0].v[1])} and ${BigInt(odd.v[1])})` };
        const n = new Set(got.map((x) => ch.providers?.[x.idx]).filter(Boolean)).size;
        if (n < ch.quorum) return { problem: `L1_FEE_QUORUM_UNMET: ${n} distinct signer provider(s) quoted the L1 fee, ${ch.quorum} required` };
        [l1Hex, opHex] = got[0].v;
      } else {
        [l1Hex, opHex] = await Promise.all(reads.map(([m, p]) => ch.rpc.call(m, p, { pinned: true, start })));
      }
      if (typeof l1Hex !== "string" || typeof opHex !== "string" || !WORD_RE.test(l1Hex) || !WORD_RE.test(opHex)) return { problem: "L1_FEE_MALFORMED" };
      if (BigInt(l1Hex) === 0n) return { problem: "L1_FEE_ZERO: the oracle priced a rollup transaction at 0" };
      return { l1Wei: BigInt(l1Hex), operatorWei: BigInt(opHex), sizeBound };
    } catch (err) {
      return { problem: `L1_FEE_READ_FAILED: ${String(err?.code || "ERROR").slice(0, 40)}` };
    }
  }

  const maxHeadAgeMsOf = () => (Number.isSafeInteger(config.maxHeadAgeMs) && config.maxHeadAgeMs > 0 ? config.maxHeadAgeMs : DEFAULT_MAX_HEAD_AGE_MS);
  /** The floor the last signed transaction set (W68 round 8): binding for maxHeadAgeMs after it was signed, then 0. */
  const liveHeadFloor = (ch) => (ch.headFloor && now() - ch.headFloor.atMs <= maxHeadAgeMsOf() ? ch.headFloor.number : 0n);

  /**
   * W69 keepers trust (quorum >= 2, BASE_FEE_SPOOF / REORG_BETWEEN_READS): the head is never one endpoint's word. Every
   * read endpoint is asked for its latest block in one parallel round; `quorum` DISTINCT providers (ch.providers,
   * deps.providerKeyOf) must report the same (number, hash, baseFeePerGas), compared as values (hash lower-cased, quantities
   * as integers: hex case and leading zeros never split honest providers). Providers a block or more apart are
   * confirmed at the LOWER common block: the ones ahead are asked for it (one more parallel round, only then). A
   * provider that names the chosen number with another hash or base fee refuses the plan; a failed or unusable answer,
   * or one from an endpoint whose eth_chainId (asked in the same round) is not this chain's, is no answer, never
   * agreement. Returns { head, number, hash, baseFee, idx, idxs (one endpoint per agreeing provider) }
   * or { problem }. An endpoint down earlier is asked again every call (nothing is cached across cycles).
   */
  async function readQuorumHead(ch, judge, cycle = null) {
    const { rpc, quorum: need } = ch;
    const providerOf = (idx) => ch.providers?.[idx] ?? null;
    const askAll = async (idxs, tag) => (await Promise.allSettled(idxs.map((idx) => rpc.callAt(idx, "eth_getBlockByNumber", [tag, false])))).map((r, k) => ({ r, idx: idxs[k] }));
    const valid = [];
    let firstProblem = null;
    let transportErr = null;
    const behindIdx = new Set(); // endpoints whose latest answer is a block or two behind the plan floor
    const take = (answers, wantNumber = null) => {
      for (const { r, idx } of answers) {
        behindIdx.delete(idx);
        if (r.status !== "fulfilled") {
          transportErr ??= r.reason;
          continue;
        }
        const w = judge(r.value, true);
        if (w.problem) {
          firstProblem ??= w;
          if (w.behindBy !== undefined && w.behindBy <= HEAD_CATCH_UP_MAX_BLOCKS) behindIdx.add(idx);
        } else if (providerOf(idx) && (wantNumber === null || w.number === wantNumber)) valid.push({ ...w, idx, provider: providerOf(idx) });
      }
    };
    const all = Array.from({ length: rpc.size }, (_, idx) => idx);
    const onChain = (r) => {
      try {
        return parseQuantity(r, "eth_chainId") === BigInt(ch.cfg.chainId);
      } catch {
        return false;
      }
    };
    const [heads, chainIds] = await Promise.all([askAll(all, "latest"), Promise.allSettled(all.map((idx) => rpc.callAt(idx, "eth_chainId", [])))]);
    const wrongChain = new Set(all.filter((idx) => chainIds[idx].status !== "fulfilled" || !onChain(chainIds[idx].value)));
    take(heads.filter((a) => !wrongChain.has(a.idx)));
    const tops = new Map();
    const quorumTop = () => {
      for (const e of valid) if (!(tops.get(e.provider) >= e.number)) tops.set(e.provider, e.number);
      return [...tops.values()].sort((x, y) => (x > y ? -1 : x < y ? 1 : 0))[need - 1];
    };
    let target = quorumTop();
    // r3 catch-up: a provider a block or two behind the plan's floor is read again (never on the in-sync path). Every
    // answer passes the same judge and the same `need` distinct providers; a silent or late endpoint stays no answer.
    const spent = cycle ?? new Map();
    let polls = 0;
    const t0 = monoNow();
    // the deadline is fixed once; an answer counts only if it was OBSERVED at or before it (Codex @ 1b93d723: a timer
    // or wake that fires late must never admit a reply that arrived after the cap)
    const deadline = t0 + catchUpMs - (spent.get(ch.cfg.chainId) ?? 0);
    const budgetLeft = () => deadline - monoNow();
    // #824 round-3 review: each re-read counts the moment it lands, so one silent endpoint never discards another's
    // answer. An endpoint is asked again only once its previous read landed, at most once per HEAD_CATCH_UP_POLL_MS.
    const inflight = new Set();
    const landed = [];
    let wake = null;
    const launch = (idx) => {
      inflight.add(idx);
      rpc.callAt(idx, "eth_getBlockByNumber", ["latest", false])
        .then((value) => ({ status: "fulfilled", value }), (reason) => ({ status: "rejected", reason }))
        .then((r) => { inflight.delete(idx); landed.push({ r, idx, at: monoNow() }); wake?.(); });
    };
    const takeLanded = () => take(landed.splice(0).filter((a) => a.at <= deadline));
    // a new poll starts only while a full HEAD_CATCH_UP_POLL_MS remains; answers already landed are always taken first,
    // and reads already in flight are collected right up to the deadline (Codex @ 216a7ee9: an answer due just before
    // the cap must not be abandoned)
    while (target === undefined && budgetLeft() > 0) {
      takeLanded();
      target = quorumTop();
      if (target !== undefined || (!behindIdx.size && !inflight.size)) break;
      if (budgetLeft() >= HEAD_CATCH_UP_POLL_MS && behindIdx.size) {
        await new Promise((r) => setTimeout(r, HEAD_CATCH_UP_POLL_MS)); // pace: give a lagging provider time to advance
        takeLanded();
        target = quorumTop();
        if (target !== undefined || budgetLeft() <= 0) break; // never launch a read after the deadline
        const have = new Set(valid.map((e) => e.idx));
        const again = all.filter((idx) => !wrongChain.has(idx) && !have.has(idx) && !inflight.has(idx));
        let launched = 0;
        for (const idx of again) {
          if (budgetLeft() <= 0) break; // checked per launch: a stall while sending one read never starts another late
          launch(idx);
          launched += 1;
        }
        if (launched) polls += 1;
      } else if (!inflight.size) break;
      // collect answers as they land for one poll window (the last window ends exactly at the cycle budget)
      const until = monoNow() + Math.max(0, Math.min(HEAD_CATCH_UP_POLL_MS, budgetLeft()));
      if (inflight.size) {
        do { // at least one await per pass: never a synchronous spin near the deadline
          await new Promise((r) => { const t = setTimeout(r, Math.max(0, until - monoNow())); wake = () => { clearTimeout(t); r(); }; });
          wake = null;
          takeLanded();
          target = quorumTop();
        } while (target === undefined && monoNow() < until && inflight.size);
      }
    }
    wake = null;
    if (polls) spent.set(ch.cfg.chainId, (spent.get(ch.cfg.chainId) ?? 0) + (monoNow() - t0));
    if (target === undefined) {
      if (firstProblem && polls) return { ...firstProblem, problem: `${firstProblem.problem} after ${polls} catch-up read(s)` };
      if (firstProblem) return firstProblem;
      if (!valid.length) throw transportErr ?? transportError("no endpoint answered");
      return { problem: `HEAD_QUORUM_UNMET: ${tops.size} distinct signer provider(s) gave a usable head, ${need} required` };
    }
    // the providers ahead of the common block are asked for it (their own copy of that block, not their head)
    const ahead = valid.filter((e) => e.number > target).map((e) => e.idx);
    if (ahead.length) take(await askAll(ahead, toQuantity(target)), target);
    const atTarget = valid.filter((e) => e.number === target);
    const ref = atTarget[0];
    const other = atTarget.find((e) => e.hash !== ref.hash || e.baseFee !== ref.baseFee);
    if (other) {
      const what = other.hash !== ref.hash ? ["HEAD_HASH_MISMATCH", "block hash"] : ["HEAD_BASE_FEE_MISMATCH", "baseFeePerGas"];
      return { problem: `${what[0]}: signer providers ${String(ref.provider).slice(0, 48)} and ${String(other.provider).slice(0, 48)} disagree on the ${what[1]} of block ${target}`, number: target };
    }
    const byProvider = new Map();
    for (const e of atTarget) if (!byProvider.has(e.provider)) byProvider.set(e.provider, e.idx);
    const idxs = [...byProvider.values()];
    if (idxs.length < need) return { problem: `HEAD_QUORUM_UNMET: block ${target} confirmed by ${idxs.length} distinct signer provider(s), ${need} required`, number: target };
    return { head: ref.head, number: target, hash: ref.hash, baseFee: ref.baseFee, idx: idxs[0], idxs };
  }

  /**
   * W68 round 7 (P1-1): the head block executeOne simulates and signs against. Read with transport-only failover (an
   * error answer never moves the shared `active`), then judged: it must carry a timestamp no older than maxHeadAgeMs
   * and (W68 round 8) no more than MAX_HEAD_AHEAD_MS ahead of the PC clock (HEAD_AHEAD_OF_CLOCK: a future stamp on old
   * state), a 32-byte block hash (every pinned call names that exact block), and a number at least `required` =
   * max(the plan's scan / build block, the head the last signed transaction used while that floor is live). A head
   * that fails is not refused yet: every other read endpoint is asked once, in parallel, and the highest head that
   * passes is used (its endpoint is asked first by every pinned call). Only when none passes is the plan refused
   * (STALE_HEAD). Every endpoint asked has proven its chain id (createLiveReadRpc `chainId`).
   * Healthy path: one eth_getBlockByNumber, exactly as before.
   * Returns { head, number, idx } or { problem }.
   */
  async function readSignerHead(ch, minBlockNumber, cycle = null) {
    const rpc = ch.rpc;
    const maxAgeMs = BigInt(maxHeadAgeMsOf());
    const floor = liveHeadFloor(ch);
    const required = typeof minBlockNumber === "bigint" && minBlockNumber > floor ? minBlockNumber : floor;
    const judge = (head, requireBaseFee = false) => {
      if (!head || typeof head !== "object") return { problem: "HEAD_MISSING: no latest block" };
      let number;
      let ts;
      try {
        number = parseQuantity(head.number, "block number");
      } catch {
        return { problem: "HEAD_MALFORMED: block number" };
      }
      if (head.timestamp === undefined || head.timestamp === null) return { problem: "HEAD_TIMESTAMP_MISSING", number };
      try {
        ts = parseQuantity(head.timestamp, "block timestamp");
      } catch {
        return { problem: "HEAD_TIMESTAMP_MALFORMED", number };
      }
      const ageMs = BigInt(Math.floor(now())) - ts * 1_000n;
      if (ageMs > maxAgeMs) return { problem: `HEAD_TOO_OLD: block ${number} is ${ageMs / 1_000n}s old (max ${maxAgeMs / 1_000n}s)`, number };
      if (ageMs < -MAX_HEAD_AHEAD_MS) return { problem: `HEAD_AHEAD_OF_CLOCK: block ${number} is stamped ${-ageMs / 1_000n}s ahead of the clock (max ${MAX_HEAD_AHEAD_MS / 1_000n}s)`, number };
      if (typeof head.hash !== "string" || !HASH_RE.test(head.hash)) return { problem: `HEAD_HASH_MISSING: block ${number} has no 32-byte hash`, number };
      if (number < required) {
        const why = typeof minBlockNumber === "bigint" && minBlockNumber === required ? "HEAD_BEHIND_PLAN" : "HEAD_REGRESSED";
        return { problem: `${why}: block ${number} < ${required}`, number, ...(why === "HEAD_BEHIND_PLAN" ? { behindBy: required - number } : {}) };
      }
      if (!requireBaseFee) return { head, number };
      if (head.baseFeePerGas === undefined || head.baseFeePerGas === null) {
        return { problem: `HEAD_BASE_FEE_MISSING: block ${number} has no baseFeePerGas`, number };
      }
      let baseFee;
      try {
        baseFee = parseQuantity(head.baseFeePerGas, "baseFeePerGas");
      } catch {
        return { problem: `HEAD_BASE_FEE_MALFORMED: block ${number} baseFeePerGas`, number };
      }
      return { head, number, hash: lc(head.hash), baseFee };
    };
    if ((ch.quorum ?? 1) >= 2 && typeof rpc.callAt === "function") return readQuorumHead(ch, judge, cycle);
    let first;
    if (typeof rpc.callWithIndex === "function") {
      first = await rpc.callWithIndex("eth_getBlockByNumber", ["latest", false], { transportOnly: true });
    } else {
      first = { result: await rpc.call("eth_getBlockByNumber", ["latest", false], { transportOnly: true }), idx: null };
    }
    const v = judge(first.result);
    if (!v.problem) return { ...v, idx: first.idx };
    // before refusing: every other endpoint, once, in parallel (no failover, `active` untouched)
    if (Number.isSafeInteger(first.idx) && typeof rpc.callAt === "function" && rpc.size > 1) {
      const others = [];
      for (let k = 1; k < rpc.size; k++) others.push((first.idx + k) % rpc.size);
      const got = await Promise.allSettled(others.map((idx) => rpc.callAt(idx, "eth_getBlockByNumber", ["latest", false])));
      let best = null;
      got.forEach((g, k) => {
        if (g.status !== "fulfilled") return;
        const w = judge(g.value);
        if (!w.problem && (best === null || w.number > best.number)) best = { ...w, idx: others[k] };
      });
      if (best) return best;
    }
    return v;
  }

  /** One plan through every gate. Never throws; returns { id, chainId, outcome, reason, ... }. */
  async function executeOne(plan, cycle = null) {
    const base = { id: String(plan?.id ?? "?").slice(0, 120), chainId: plan?.chainId ?? null, kind: plan?.kind ?? null, source: plan?.source ?? null };
    const skip = (outcome, reason, extra = {}) => {
      stats.skipped += 1;
      return { ...base, outcome, reason: String(reason).slice(0, 200), ...extra };
    };
    const ch = chains.get(plan?.chainId);
    if (!ch) return skip("SKIPPED", "CHAIN_NOT_ARMED");
    const c = ch.cfg;
    const h0 = halt();
    if (h0.halted) return skip("HALTED", h0.reason);
    const b0 = breaker.check();
    if (!b0?.ok) return skip("BREAKER", b0?.reason ?? "BREAKER_TRIPPED");
    if (ch.journal.blockReason()) {
      await reconcile(plan.chainId);
      const blocked = ch.journal.blockReason();
      if (blocked) return skip("BLOCKED_PENDING", blocked);
      // reconcile may have charged a revert/loss into the breaker: re-check before going on
      const bR = breaker.check();
      if (!bR?.ok) return skip("BREAKER", bR?.reason ?? "BREAKER_TRIPPED");
    }
    if (!plan || !isValidAddress(plan.to)) return skip("PLAN_INVALID", "plan.to is not a valid address");
    if (plan.kind === "V3" && (!c.executorV3 || lc(plan.to) !== c.executorV3)) return skip("PLAN_INVALID", "V3 plans must target the configured executor");
    if (plan.kind === "V3" && (typeof plan.v3?.encode !== "function" || typeof plan.v3?.floor !== "bigint" || plan.v3.floor <= 0n)) {
      return skip("PLAN_INVALID", "V3 plans need encode(minProfit) and a positive minProfit floor");
    }
    if (plan.kind === "V3" && typeof plan.v3?.profitToWei !== "function") {
      return skip("PLAN_INVALID", "PROFIT_WEI_UNKNOWN: V3 plans need profitToWei(rawProfit)");
    }
    let realizedProbe;
    try {
      realizedProbe = normalizeRealizedProbe(plan.realizedProbe);
    } catch (err) {
      return skip("PLAN_INVALID", `REALIZED_PROBE_INVALID: ${sanitizeText(err?.message ?? "", 120)}`);
    }
    // rollup fee model: from the signer's own table for the session's chain id, never from the plan or the env
    const feeModel = l1FeeModelOf(c.chainId);
    if (!feeModel) return skip("L1_FEE_UNAVAILABLE", `NO_L1_FEE_SOURCE: chain ${c.chainId} has no verified L1 data fee source (nothing was signed)`);
    const planL1FeeWei = plan.l1DataFeeWei ?? 0n;
    if (typeof planL1FeeWei !== "bigint" || planL1FeeWei < 0n) return skip("PLAN_INVALID", "L1_FEE_INVALID: plan.l1DataFeeWei must be a non-negative BigInt");
    // W68 round 7: the block the plan was scanned / built at (optional); the signer never simulates below it
    const minBlockNumber = plan.minBlockNumber ?? null;
    if (minBlockNumber !== null && (typeof minBlockNumber !== "bigint" || minBlockNumber <= 0n)) {
      return skip("PLAN_INVALID", "MIN_BLOCK_INVALID: plan.minBlockNumber must be a positive BigInt");
    }
    const from = lc(signer.address);
    const value = typeof plan.value === "bigint" ? plan.value : 0n;
    let data = plan.data;
    let probe = null;
    let effectiveProfitWei = typeof plan.expectedProfitWei === "bigint" ? plan.expectedProfitWei : null;
    try {
      // W68 round 7 (P1-1): a fresh head, never below one this chain already accepted or the plan's own scan block
      const got = await readSignerHead(ch, minBlockNumber, cycle instanceof Map ? cycle : null);
      if (got.problem) return skip("STALE_HEAD", `${got.problem} (nothing was signed)`);
      const { head, idx: headIdx } = got;
      const quorumIdxs = (ch.quorum ?? 1) >= 2 && Array.isArray(got.idxs) ? got.idxs : null;
      if ((ch.quorum ?? 1) >= 2 && (!quorumIdxs || quorumIdxs.length < ch.quorum)) {
        return skip("STALE_HEAD", `HEAD_QUORUM_UNMET: fewer than ${ch.quorum} distinct signer providers confirmed head (nothing was signed)`);
      }
      const baseFee = typeof got.baseFee === "bigint" ? got.baseFee : parseQuantity(head?.baseFeePerGas ?? "0x0", "baseFeePerGas");
      const headNum = got.number;
      // W68 round 8 (P1-1): no ratchet here; the floor moves only once a transaction is journalled (below)
      if (baseFee > c.maxFeeWei) return skip("GAS_CAP", `BASE_FEE_ABOVE_CAP: ${baseFee} > ${c.maxFeeWei}`);
      // ---- simulation (eth_call) -----------------------------------------------------------------------------
      // W68 round 6: every simulation / profit-gate call is pinned to the head block read above (EIP-1898 blockHash;
      // W68 round 8: readSignerHead refuses a head without one, so this never degrades to a block number) and sent
      // `pinned`: a lagging endpoint can only answer for this block or say it does not have it, so a failover can never
      // simulate older state, and any other error answer is final (SIMULATION_FAILED, nothing signed). Same calls,
      // same count: no added round trip.
      const headHash = typeof head?.hash === "string" && HASH_RE.test(head.hash) ? lc(head.hash) : null;
      if (!headHash) return skip("STALE_HEAD", "HEAD_HASH_MISSING (nothing was signed)");
      const simTag = { blockHash: headHash };
      const estTag = toQuantity(headNum);
      const lagged = (err) => err?.transport === true || err?.unknownBlock === true;
      // quorum calls (callAt: one endpoint, no failover): a transport failure or "unknown block" is NO answer, never agreement
      const noAnswer = (err) => lagged(err) || isUnknownBlockRpcError(err);
      if (plan.kind === "V3") {
        const probeData = plan.v3.encode(MAX_UINT256);
        let actual = null;
        if (quorumIdxs) {
          const probeCalls = await Promise.allSettled(
            quorumIdxs.map((idx) => ch.rpc.callAt(idx, "eth_call", [{ from, to: plan.to, data: probeData, value: toQuantity(value) }, simTag])),
          );
          if (probeCalls.some((r) => r.status === "fulfilled")) return skip("SIMULATION_FAILED", "PROBE_DID_NOT_REVERT");
          const evmOutcomes = [];
          probeCalls.forEach((r, k) => {
            const err = r.reason;
            if (noAnswer(err)) return;
            const rd = revertDataOf(err);
            const dec = rd && typeof plan.v3.decodeRevert === "function" ? plan.v3.decodeRevert(rd) : null;
            const ok = Boolean(dec && dec.name === "InsufficientProfit");
            evmOutcomes.push({
              provider: ch.providers?.[quorumIdxs[k]] ?? null,
              ok,
              actual: ok ? BigInt(dec.args[0]) : null,
              reason: dec ? `${dec.name}${dec.args?.length ? `(${dec.args.map(String).join(",")})` : ""}` : "PROBE_REVERT_UNDECODED",
            });
          });
          const okProbes = evmOutcomes.filter((o) => o.ok);
          if (okProbes.length > 0 && (okProbes.length !== evmOutcomes.length || okProbes.some((o) => o.actual !== okProbes[0].actual))) {
            return skip("SIMULATION_FAILED", "PROBE_PROVIDER_DISAGREEMENT: signer providers disagreed on V3 probed profit");
          }
          if (!okProbes.length && evmOutcomes.length) return skip("SIMULATION_FAILED", evmOutcomes[0].reason);
          const probeProviders = new Set(okProbes.map((o) => o.provider).filter(Boolean));
          if (probeProviders.size < ch.quorum) {
            return skip("SIMULATION_FAILED", `PROBE_QUORUM_UNMET: ${probeProviders.size} distinct signer provider(s) confirmed V3 probe, ${ch.quorum} required`);
          }
          actual = okProbes[0].actual;
        } else {
          try {
            await ch.rpc.call("eth_call", [{ from, to: plan.to, data: probeData, value: toQuantity(value) }, simTag], { pinned: true, start: headIdx });
            return skip("SIMULATION_FAILED", "PROBE_DID_NOT_REVERT");
          } catch (err) {
            const rd = revertDataOf(err);
            const dec = rd && typeof plan.v3.decodeRevert === "function" ? plan.v3.decodeRevert(rd) : null;
            if (!dec || dec.name !== "InsufficientProfit") {
              return skip("SIMULATION_FAILED", dec ? `${dec.name}${dec.args?.length ? `(${dec.args.map(String).join(",")})` : ""}` : `PROBE_REVERT_UNDECODED${lagged(err) ? "_TRANSPORT" : ""}`);
            }
            actual = BigInt(dec.args[0]);
          }
        }
        if (actual < plan.v3.floor) return skip("UNPROFITABLE", `PROBED_PROFIT_BELOW_FLOOR: ${actual} < ${plan.v3.floor}`);
        const tol = BigInt(config.profitToleranceBps ?? 1_000);
        let minProfit = actual - (actual * tol) / 10_000n;
        if (minProfit < plan.v3.floor) minProfit = plan.v3.floor;
        if (minProfit <= 0n) return skip("UNPROFITABLE", "ZERO_MIN_PROFIT");
        const liveMinProfitWei = plan.v3.profitToWei(minProfit);
        if (typeof liveMinProfitWei !== "bigint") {
          return skip("PLAN_INVALID", "PROFIT_WEI_UNKNOWN: cannot convert probed V3 minProfit to native wei");
        }
        if (liveMinProfitWei <= 0n) {
          return skip("UNPROFITABLE", "NET_BELOW_MIN: probed V3 minProfit rounds to 0 wei");
        }
        // Live probed on-chain guaranteed profit floor; capped by any tighter scanner/route upper bound if present.
        effectiveProfitWei = effectiveProfitWei !== null && effectiveProfitWei < liveMinProfitWei
          ? effectiveProfitWei
          : liveMinProfitWei;
        data = plan.v3.encode(minProfit);
        probe = {
          actualProfit: actual.toString(),
          minProfit: minProfit.toString(),
          minProfitWei: liveMinProfitWei.toString(),
          effectiveProfitWei: effectiveProfitWei.toString(),
          profitToken: plan.v3.profitToken ?? null,
        };
      }
      let ret;
      let simIdxs = quorumIdxs;
      if (quorumIdxs) {
        const simCalls = await Promise.allSettled(
          quorumIdxs.map((idx) => ch.rpc.callAt(idx, "eth_call", [{ from, to: plan.to, data, value: toQuantity(value) }, simTag])),
        );
        const evmSims = [];
        simCalls.forEach((r, k) => {
          const idx = quorumIdxs[k];
          const provider = ch.providers?.[idx] ?? null;
          // W69 round 2: only well-formed return data attests (hex bytes; "0x" is a void call's success). A null, absent
          // or non-hex result is no answer, never agreement
          if (r.status === "fulfilled") {
            if (typeof r.value === "string" && HEX_RE.test(r.value)) evmSims.push({ idx, provider, ok: true, raw: r.value, norm: lc(r.value) });
          } else if (!noAnswer(r.reason)) evmSims.push({ idx, provider, ok: false, err: r.reason });
        });
        const okSims = evmSims.filter((s) => s.ok);
        if (okSims.length > 0 && (okSims.length !== evmSims.length || okSims.some((s) => s.norm !== okSims[0].norm))) {
          return skip("SIMULATION_FAILED", "SIMULATION_PROVIDER_DISAGREEMENT: signer providers disagreed on eth_call simulation");
        }
        if (!okSims.length && evmSims.length) {
          const rd = revertDataOf(evmSims[0].err);
          const dec = rd && typeof plan.v3?.decodeRevert === "function" ? plan.v3.decodeRevert(rd) : null;
          return skip("SIMULATION_FAILED", dec ? dec.name : "REVERTED");
        }
        const simProviders = new Set(okSims.map((s) => s.provider).filter(Boolean));
        if (simProviders.size < ch.quorum) {
          return skip("SIMULATION_FAILED", `SIMULATION_QUORUM_UNMET: ${simProviders.size} distinct signer provider(s) confirmed eth_call, ${ch.quorum} required`);
        }
        ret = okSims[0].raw;
        simIdxs = okSims.map((s) => s.idx);
      } else {
        try {
          ret = await ch.rpc.call("eth_call", [{ from, to: plan.to, data, value: toQuantity(value) }, simTag], { pinned: true, start: headIdx });
        } catch (err) {
          const rd = revertDataOf(err);
          const dec = rd && typeof plan.v3?.decodeRevert === "function" ? plan.v3.decodeRevert(rd) : null;
          return skip("SIMULATION_FAILED", dec ? dec.name : `REVERTED${lagged(err) ? "_TRANSPORT" : ""}`);
        }
      }
      if (typeof plan.checkReturn === "function") {
        const why = plan.checkReturn(ret);
        if (why) return skip("SIMULATION_FAILED", `RETURN_CHECK: ${why}`);
      }
      if (typeof plan.profitWeiFromReturn === "function") {
        const liveRetWei = plan.profitWeiFromReturn(ret);
        if (typeof liveRetWei !== "bigint") {
          return skip("PLAN_INVALID", "PROFIT_WEI_UNKNOWN: cannot convert live eth_call return to native wei");
        }
        if (liveRetWei <= 0n) {
          return skip("UNPROFITABLE", "LIVE_RETURN_PROFIT_ZERO");
        }
        effectiveProfitWei = effectiveProfitWei !== null && effectiveProfitWei < liveRetWei
          ? effectiveProfitWei
          : liveRetWei;
      }
      const planCap = typeof plan.gasLimitCap === "bigint" && plan.gasLimitCap > 0n ? plan.gasLimitCap : c.maxGasLimit;
      // the rollup fee read is in flight while eth_estimateGas runs: no sequential round trip, and none at all off OP
      // W68 round 7 (P1-2): pinned to the simulation block like every other gate. Arbitrum (IN_GAS) has no separate fee
      // read: the parent-chain data fee is inside this eth_estimateGas, which is pinned to the head block number.
      const feeRead = feeModel === "OP" ? readOpStackFee(ch, { to: plan.to, value, data, gasCap: planCap < c.maxGasLimit ? planCap : c.maxGasLimit, blockTag: simTag, start: headIdx, ...(simIdxs ? { idxs: simIdxs } : {}) }) : null;
      // W68 round 8 (R7-4): eth_estimateGas names its block by number (the form every client takes), and a number does
      // not tell two forks apart. It is asked of the head endpoint first; an answer from any other endpoint (a pinned
      // failover) is used only if that endpoint's block at this number carries the accepted head hash, else the plan
      // is refused (ESTIMATE_BLOCK_MISMATCH, nothing signed). Healthy path: no added round trip.
      const estParams = [{ from, to: plan.to, data, value: toQuantity(value) }, estTag];
      let est;
      if (simIdxs) {
        const estCalls = await Promise.allSettled(simIdxs.map((idx) => ch.rpc.callAt(idx, "eth_estimateGas", estParams)));
        const evmEsts = [];
        estCalls.forEach((r, k) => {
          const provider = ch.providers?.[simIdxs[k]] ?? null;
          if (r.status === "fulfilled") {
            try {
              const g = parseQuantity(r.value, "gas estimate");
              if (g > 0n) evmEsts.push({ provider, ok: true, est: g });
            } catch {
              // malformed answer counts as no confirmation
            }
          } else if (!noAnswer(r.reason)) {
            evmEsts.push({ provider, ok: false, err: r.reason });
          }
        });
        const okEsts = evmEsts.filter((e) => e.ok);
        if (okEsts.length > 0 && okEsts.length !== evmEsts.length) {
          return skip("SIMULATION_FAILED", "SIMULATION_PROVIDER_DISAGREEMENT: signer providers disagreed on eth_estimateGas");
        }
        // W69 round 2: the estimates must agree within QUORUM_ESTIMATE_TOLERANCE_BPS of the lowest (see there); the
        // signer then takes the highest, so a gas limit is never below what any agreeing provider asked for
        const lowEst = okEsts.reduce((m, e) => (m === null || e.est < m ? e.est : m), null);
        const highEst = okEsts.reduce((m, e) => (e.est > m ? e.est : m), 0n);
        if (lowEst !== null && (highEst - lowEst) * 10_000n > lowEst * QUORUM_ESTIMATE_TOLERANCE_BPS) {
          return skip("SIMULATION_FAILED", `ESTIMATE_PROVIDER_DISAGREEMENT: signer providers estimated ${lowEst} and ${highEst} gas, more than ${QUORUM_ESTIMATE_TOLERANCE_BPS} bps apart`);
        }
        if (!okEsts.length && evmEsts.length) throw evmEsts[0].err;
        const estProviders = new Set(okEsts.map((e) => e.provider).filter(Boolean));
        if (estProviders.size < ch.quorum) {
          return skip("SIMULATION_FAILED", `SIMULATION_QUORUM_UNMET: ${estProviders.size} distinct signer provider(s) confirmed eth_estimateGas, ${ch.quorum} required`);
        }
        est = highEst;
      } else {
        let estHex;
        if (typeof ch.rpc.callWithIndex === "function" && typeof ch.rpc.callAt === "function" && Number.isSafeInteger(headIdx)) {
          const gotEst = await ch.rpc.callWithIndex("eth_estimateGas", estParams, { pinned: true, start: headIdx });
          if (gotEst.idx !== headIdx) {
            let blk = null;
            try {
              blk = await ch.rpc.callAt(gotEst.idx, "eth_getBlockByNumber", [estTag, false]);
            } catch {
              blk = null;
            }
            if (!blk || typeof blk.hash !== "string" || lc(blk.hash) !== headHash) {
              return skip("SIMULATION_FAILED", `ESTIMATE_BLOCK_MISMATCH: the endpoint that estimated block ${headNum} is not on the accepted head block (nothing was signed)`);
            }
          }
          estHex = gotEst.result;
        } else {
          estHex = await ch.rpc.call("eth_estimateGas", estParams, { pinned: true, start: headIdx });
        }
        est = parseQuantity(estHex, "gas estimate");
      }
      // W69 round 2: a plan qualified on a scan's eth_estimateGas carries that scan's ceiling (maxEstimateGas); the
      // signer's own estimate must clear it too, so one scan provider's low estimate never bypasses it
      if (plan.maxEstimateGas !== undefined) {
        if (typeof plan.maxEstimateGas !== "bigint" || plan.maxEstimateGas <= 0n) return skip("PLAN_INVALID", "MAX_ESTIMATE_GAS_INVALID: plan.maxEstimateGas must be a positive BigInt");
        if (est > plan.maxEstimateGas) return skip("GAS_CAP", `TX_GAS_ABOVE_CAP: signer estimate ${est} > the scan's ceiling ${plan.maxEstimateGas}`);
      }
      const gasLimit = (est * BigInt(config.gasBufferBps ?? 12_000) + 9_999n) / 10_000n;
      if (gasLimit > c.maxGasLimit || gasLimit > planCap) return skip("GAS_CAP", `GAS_LIMIT_ABOVE_CAP: ${gasLimit}`);
      // ---- fees & profit -------------------------------------------------------------------------------------
      // The base fee can rise at most 12.5% per block (EIP-1559): over the submission window (bundle target blocks, or
      // the next block for a sequencer) it is bounded by windowBaseFee. Profit is judged against that bound plus the
      // bid; maxFeePerGas keeps 2x base-fee inclusion headroom; the per-transaction cost cap uses the worst case.
      // one window for every bound below AND the journal's maxBlockNumber (the expiry reconcile reads that record)
      const windowBlocks = c.submitMode === "relays" ? BigInt(ch.submitter.bundleBlocks ?? config.bundleBlocks ?? DEFAULT_BUNDLE_BLOCKS) : 1n;
      let windowBaseFee = baseFee;
      for (let i = 0n; i < windowBlocks; i++) windowBaseFee = (windowBaseFee * 1_125n + 999n) / 1_000n;
      if (c.maxFeeCapsBaseOnly ? windowBaseFee > c.maxFeeWei : windowBaseFee + c.minPriorityFeeWei > c.maxFeeWei) {
        return skip("GAS_CAP", `WINDOW_BASE_FEE_ABOVE_CAP: ${windowBaseFee} > ${c.maxFeeWei}`);
      }
      if (typeof effectiveProfitWei !== "bigint") {
        return skip("PLAN_INVALID", plan.kind === "V3" ? "PROFIT_WEI_UNKNOWN: V3 profit in native wei is required" : "EOA plans need expectedProfitWei (simulation-verified profit)");
      }
      if (effectiveProfitWei <= 0n) {
        return skip("UNPROFITABLE", `NET_BELOW_MIN: ${effectiveProfitWei}`);
      }
      // ---- rollup fee outside gas ----------------------------------------------------------------------------
      // The chain prices the L1 part at inclusion, from L1 fees no field of this transaction caps. The L1 origin moves
      // at most one L1 block per L2 block and each L1 block raises the base fee and the blob base fee by at most 12.5%,
      // so the reading is carried over the same window as the base fee, rounded up. A plan may raise the fee the
      // signer charges, never lower it. 0 on L1 / IN_GAS chains unless the plan states one.
      const fee = feeRead ? await feeRead : null;
      if (fee?.problem) return skip("L1_FEE_UNAVAILABLE", `${fee.problem} (nothing was signed)`);
      let l1Wei = fee ? fee.l1Wei : 0n;
      for (let i = 0n; fee && i < windowBlocks; i++) l1Wei = (l1Wei * 1_125n + 999n) / 1_000n;
      const operatorFeeWei = fee ? fee.operatorWei : 0n;
      const rollupFeeWei = planL1FeeWei > l1Wei + operatorFeeWei ? planL1FeeWei : l1Wei + operatorFeeWei;
      if (rollupFeeWei > 0n && rollupFeeWei >= c.maxTxCostWei) return skip("GAS_CAP", `TX_COST_ABOVE_CAP: rollup fee ${rollupFeeWei}`);
      // the bid is sized from what is left after the rollup fee, inside what is left of the cost cap
      const profitAfterFeeWei = effectiveProfitWei - rollupFeeWei;
      const baseHeadroom = baseFee * 2n > windowBaseFee ? baseFee * 2n : windowBaseFee;
      let priority;
      let maxFee;
      if (c.maxFeeCapsBaseOnly) {
        // W67 KEEPERS-A (opt-in): maxFeeWei caps the base-fee part (2x base-fee inclusion headroom, at least the window
        // bound); the profit-share tip rides on top, bounded by the priority ceiling, the per-transaction cost cap and
        // the minimum net profit (computePriorityBid), so the 0.05 ETH worst case stays the absolute bound.
        const maxFeeBase = baseHeadroom > c.maxFeeWei ? c.maxFeeWei : baseHeadroom;
        priority = computePriorityBid({
          expectedProfitWei: profitAfterFeeWei, gasLimit, baseFeeWei: windowBaseFee, minPriorityWei: c.minPriorityFeeWei,
          maxPriorityWei: c.maxPriorityFeeWei, bidBps: config.priorityBidBps ?? 0, hintWei: plan.priorityFeeHintWei ?? null,
          maxTxCostWei: c.maxTxCostWei - rollupFeeWei, maxFeeBaseWei: maxFeeBase, minNetProfitWei: c.minNetProfitWei,
        });
        maxFee = maxFeeBase + priority;
      } else {
        // inclusive cap (every other bot): maxFeePerGas <= maxFeeWei, a cap-pinned bid shrinks to the headroom. The bid
        // keeps the minimum net profit too (W68 round 3): a plan whose pre-tip net clears the floor never bids itself
        // under it (NET_BELOW_MIN) by a flat profit share.
        priority = computePriorityBid({
          expectedProfitWei: profitAfterFeeWei, gasLimit, baseFeeWei: windowBaseFee, minPriorityWei: c.minPriorityFeeWei,
          maxPriorityWei: c.maxPriorityFeeWei, bidBps: config.priorityBidBps ?? 0, hintWei: plan.priorityFeeHintWei ?? null,
          minNetProfitWei: c.minNetProfitWei,
        });
        if (windowBaseFee + priority > c.maxFeeWei) priority = c.maxFeeWei - windowBaseFee;
        maxFee = baseHeadroom + priority;
        if (maxFee > c.maxFeeWei) maxFee = c.maxFeeWei;
      }
      const worstCost = gasLimit * maxFee + rollupFeeWei;
      if (worstCost > c.maxTxCostWei) return skip("GAS_CAP", `TX_COST_ABOVE_CAP: ${worstCost}`);
      const expectedCost = gasLimit * (windowBaseFee + priority) + rollupFeeWei;
      if (effectiveProfitWei - expectedCost < c.minNetProfitWei) return skip("UNPROFITABLE", `NET_BELOW_MIN: ${effectiveProfitWei - expectedCost}`);
      // ---- call policy (W65): the exact (to, data, value) about to be signed ----------------------------------
      const refused = callPolicyProblem(callPolicy, { chainId: c.chainId, to: plan.to, data, value });
      if (refused) {
        emit("LIVE_CALL_REFUSED", { chainId: c.chainId, opportunityId: base.id, reason: refused.slice(0, 120) });
        return skip("POLICY_REFUSED", refused);
      }
      // ---- nonce ---------------------------------------------------------------------------------------------
      // W68 round 8 (P2-3): the committed nonce is read pinned to the simulation block, starting at the head endpoint:
      // a failover can only answer for that same block, and any other error answer (a -32005 included) is final, so a
      // stale backup's nonce is never signed. "pending" cannot be pinned; it starts at the head endpoint too, and any
      // disagreement with the pinned count still refuses (NONCE_RPC_DISAGREE / UNKNOWN_PENDING_TX).
      let latestHex;
      let pendingHex;
      if (simIdxs) {
        // W69 round 2 (quorum): both counts from EVERY endpoint that confirmed the simulation, in one parallel round.
        // Only a well-formed pair counts; the committed count (pinned to the simulation block) must be the same on all
        // of them (exact: one integer of one block's state), and `quorum` distinct providers must have answered
        const pairs = await Promise.all(simIdxs.map((idx) => Promise.all([
          ch.rpc.callAt(idx, "eth_getTransactionCount", [from, simTag]),
          ch.rpc.callAt(idx, "eth_getTransactionCount", [from, "pending"]),
        // (W69 round 3, Codex @ d9a38e82: a malformed quantity from ONE provider is that provider's non-answer; the
        // parse runs inside its own try so it never rejects the whole round and discards two valid, matching pairs)
        ]).then(([l, p]) => {
          try { return { idx, latest: parseQuantity(l, "nonce"), pending: parseQuantity(p, "pending nonce") }; } catch { return null; }
        }, () => null)));
        const okPairs = pairs.filter(Boolean);
        const odd = okPairs.find((x) => x.latest !== okPairs[0].latest);
        if (odd) return skip("NONCE_UNAVAILABLE", `NONCE_PROVIDER_DISAGREEMENT: signer providers report nonce ${okPairs[0].latest} and ${odd.latest} at block ${headNum} (nothing was signed)`);
        const nonceProviders = new Set(okPairs.map((x) => ch.providers?.[x.idx]).filter(Boolean));
        if (nonceProviders.size < ch.quorum) return skip("NONCE_UNAVAILABLE", `NONCE_QUORUM_UNMET: ${nonceProviders.size} distinct signer provider(s) gave a nonce, ${ch.quorum} required (nothing was signed)`);
        // any provider's pending count above (below) the committed one refuses as on one endpoint, below
        const ahead = okPairs.find((x) => x.pending !== x.latest);
        latestHex = toQuantity(okPairs[0].latest);
        pendingHex = toQuantity(ahead ? ahead.pending : okPairs[0].pending);
      } else {
        try {
          [latestHex, pendingHex] = await Promise.all([
            ch.rpc.call("eth_getTransactionCount", [from, simTag], { pinned: true, start: headIdx }),
            ch.rpc.call("eth_getTransactionCount", [from, "pending"], { start: headIdx }),
          ]);
        } catch (err) {
          return skip("NONCE_UNAVAILABLE", `${err?.code || "ERROR"}${err?.rpcCode !== undefined ? ` ${err.rpcCode}` : ""} (nothing was signed)`);
        }
      }
      const nonce = parseQuantity(latestHex, "nonce");
      const pending = parseQuantity(pendingHex, "pending nonce");
      if (pending > nonce) return skip("BLOCKED_PENDING", `UNKNOWN_PENDING_TX: pending ${pending} > latest ${nonce}`);
      if (pending < nonce) return skip("BLOCKED_PENDING", `NONCE_RPC_DISAGREE: pending ${pending} < latest ${nonce}`);
      const foreign = await foreignNonceProblem(ch, nonce);
      if (foreign) return skip("BLOCKED_FOREIGN_NONCE", foreign);
      // ---- sign (HALT and breaker re-checked immediately before) -----------------------------------------------
      const h1 = halt();
      if (h1.halted) return skip("HALTED", h1.reason);
      // the nonce heal above (and any reconcile in this pass) can charge a late revert that trips the breaker
      // without writing a HALT file; a tripped breaker must stop this pass before anything is signed
      const b1 = breaker.check();
      if (!b1?.ok) return skip("BREAKER", b1?.reason ?? "BREAKER_TRIPPED");
      // W68 round 6 (Gemini P1, finding 2): the session may have been closed (signer lock released) while this pass awaited
      // its RPC reads; a replacement may already sign with this key at the same nonce. Synchronous from here through the
      // sign, the nonce mark and the journal write to the submit call: not held => nothing is signed or written.
      if (closed || !locksHeld()) return skip("SIGNER_LOCK_NOT_HELD", "the session closed or lost its signer lock (nothing was signed)");
      const txFields = { chainId: c.chainId, nonce, maxPriorityFeePerGas: priority, maxFeePerGas: maxFee, gasLimit, to: plan.to, value, data };
      if (fee && BigInt(unsignedEip1559Length(txFields)) > fee.sizeBound) return skip("L1_FEE_UNAVAILABLE", "L1_FEE_SIZE_BOUND_EXCEEDED (nothing was signed)");
      const signed = signer.signEip1559(txFields);
      const journalRec = {
        chainId: c.chainId, hash: signed.txHash, nonce: Number(nonce), from, to: lc(plan.to), kind: plan.kind, source: plan.source ?? null,
        opportunityId: base.id, mode: c.submitMode, gasLimit: gasLimit.toString(), maxFeePerGas: maxFee.toString(),
        maxPriorityFeePerGas: priority.toString(), headBlock: headNum.toString(),
        maxBlockNumber: c.submitMode === "relays" ? (headNum + windowBlocks).toString() : null,
        expiring: ch.submitter.expiring === true, signedAtMs: now(), state: "SIGNED",
        // W67 KEEPERS-A-2: the gated profit and (when the plan names one) how to measure the reward actually realised
        expectedProfitWei: effectiveProfitWei.toString(), realizedProbe: realizedProbe ?? null,
        // the rollup fee this transaction was signed against (absent on L1): worst-case exposure and settlement use it
        ...(rollupFeeWei > 0n ? { l1FeeWei: rollupFeeWei.toString(), operatorFeeWei: operatorFeeWei.toString() } : {}),
      };
      // the nonce mark names this signed hash BEFORE the journal and the send: a later settle whose mark write is lost (full
      // disk, crash) then heals on the next pass (our hash found mined) instead of blocking the chain as FOREIGN_NONCE forever
      if (!ch.mark.write(Number(nonce), lc(signed.txHash), { rec: journalRec })) return skip("NONCE_MARK_UNWRITABLE", "nothing was sent");
      if (!ch.journal.write(journalRec)) return skip("JOURNAL_FAILED", "PENDING_RECORD_UNWRITABLE (nothing was sent)");
      // W68 round 8 (P1-1): the head floor moves only here, once a transaction is journalled, and lapses after
      // maxHeadAgeMs (a refused or reverting plan never moves it; plan.minBlockNumber stays an unconditional floor)
      ch.headFloor = { number: headNum, atMs: now() };
      // ---- broadcast (HALT re-checked once more; a refusal here provably never left the process) ----------------
      const h2 = halt();
      if (h2.halted) {
        ch.journal.update({ state: "SIGNED_NOT_SENT" });
        ch.journal.settle(signed.txHash);
        return skip("HALTED", h2.reason, { txHash: signed.txHash, nonce: Number(nonce) });
      }
      stats.attempted += 1;
      const sub = await ch.submitter.submit({ rawTx: signed.rawTx, txHash: signed.txHash, headBlock: headNum });
      ch.journal.update({ state: sub.ok ? "BROADCAST" : "BROADCAST_UNCONFIRMED", accepted: sub.accepted, maxBlockNumber: sub.maxBlockNumber?.toString() ?? journalRec.maxBlockNumber });
      if (sub.ok) stats.broadcast += 1;
      const result = {
        ...base, outcome: sub.ok ? "BROADCAST" : "SUBMIT_REJECTED", reason: sub.ok ? null : "NO_ENDPOINT_ACCEPTED", txHash: signed.txHash,
        nonce: Number(nonce), gasLimit: gasLimit.toString(), maxFeePerGas: maxFee.toString(), maxPriorityFeePerGas: priority.toString(),
        mode: sub.mode, accepted: sub.accepted, targets: sub.results.length, targetBlocks: sub.targetBlocks,
        rejections: sub.results.filter((r) => !r.ok).map((r) => `${r.name}:${r.code}`).slice(0, 16),
        ...(rollupFeeWei > 0n ? { l1FeeWei: rollupFeeWei.toString() } : {}),
        ...(probe ? { probe } : {}),
      };
      emit(sub.ok ? "LIVE_TX_BROADCAST" : "LIVE_TX_SUBMIT_REJECTED", {
        chainId: c.chainId, hash: signed.txHash, nonce: Number(nonce), opportunityId: base.id, mode: sub.mode, accepted: sub.accepted,
      });
      return result;
    } catch (err) {
      return skip("ERROR", `${err?.code || "ERROR"}: ${sanitizeText(err?.message ?? "", 120)}`);
    }
  }

  /** Run plans best-first; at most one broadcast per chain per call (one unresolved journal record per chain). */
  async function executePlans(plans) {
    stats.cycles += 1;
    const list = (Array.isArray(plans) ? plans : []).filter(Boolean);
    // an optional plan.rankProfitWei (W68 round 4: hidden_edges Morpho's net-after-gas) orders the plans; the gate and
    // the bid still use expectedProfitWei (before gas: executeOne deducts the landed gas itself)
    const score = (p) => (typeof p.rankProfitWei === "bigint" ? p.rankProfitWei : typeof p.expectedProfitWei === "bigint" ? p.expectedProfitWei : 0n);
    list.sort((a, b) => (score(b) > score(a) ? 1 : score(b) < score(a) ? -1 : 0));
    const results = [];
    const sentOn = new Set();
    for (const cid of chains.keys()) await reconcile(cid);
    const catchUpSpent = new Map(); // r3: one head catch-up budget per chain per cycle
    for (const plan of list.slice(0, config.maxPlansPerCycle ?? 4)) {
      if (sentOn.has(plan.chainId)) {
        results.push({ id: String(plan.id ?? "?"), chainId: plan.chainId, kind: plan.kind, source: plan.source ?? null, outcome: "DEFERRED", reason: "ONE_IN_FLIGHT_PER_CHAIN" });
        continue;
      }
      const r = await executeOne(plan, catchUpSpent);
      results.push(r);
      record(r);
      if (r.outcome === "BROADCAST" || r.outcome === "SUBMIT_REJECTED") sentOn.add(plan.chainId);
    }
    for (const r of list.slice(config.maxPlansPerCycle ?? 4)) {
      results.push({ id: String(r.id ?? "?"), chainId: r.chainId, kind: r.kind, source: r.source ?? null, outcome: "DEFERRED", reason: "MAX_PLANS_PER_CYCLE" });
    }
    return {
      planned: list.length,
      broadcast: results.filter((r) => r.outcome === "BROADCAST").length,
      skipped: results.filter((r) => r.outcome !== "BROADCAST").length,
      results,
    };
  }

  function statusFields() {
    const primary = chains.get(config.primaryChainId) ?? [...chains.values()][0];
    const gas = primary ? primary.telemetry.fields() : {};
    const h = halt();
    return {
      liveSigner: {
        schema: EVM_LIVE_SIGNER_SCHEMA,
        armed: true,
        signer: maskAddress(signer.address),
        primaryChainId: config.primaryChainId,
        halted: h.halted,
        haltReason: h.reason,
        chains: Object.fromEntries([...chains.entries()].map(([cid, ch]) => [String(cid), {
          submitMode: ch.cfg.submitMode,
          endpoints: ch.submitter.endpoints,
          executorV3: ch.cfg.executorV3 ? maskAddress(ch.cfg.executorV3) : null,
          pending: ch.journal.record() ? {
            hash: ch.journal.record().hash, nonce: ch.journal.record().nonce, state: ch.journal.record().state ?? null,
            signedAtMs: Number.isSafeInteger(ch.journal.record().signedAtMs) ? ch.journal.record().signedAtMs : null,
          } : null,
          blocked: ch.journal.blockReason(),
          lastReconcile: ch.lastReconcile,
          gas: ch.telemetry.fields(),
        }])),
        stats: { ...stats },
        recent: recent.slice(-10),
      },
      ...gas,
      realizedProfit: realizedProfitStatus(),
    };
  }

  let closed = false;
  function close() {
    if (closed) return;
    closed = true;
    if (telemetryTimer) clearInterval(telemetryTimer);
    telemetryTimer = null;
    releaseAll();
    process.removeListener("exit", onExit);
    emit("LIVE_SESSION_CLOSED", {});
  }

  return {
    signerAddress: signer.address,
    chains: [...chains.keys()],
    executePlans,
    executeOne: (plan) => executeOne(plan),
    reconcile,
    reconcileAll,
    statusFields,
    halt,
    refreshTelemetry: () => Promise.all([...chains.values()].map((ch) => ch.telemetry.refresh())),
    journal: (cid) => chains.get(cid)?.journal ?? null,
    /**
     * A read-only eth_call on one armed chain (from = the signer), for plan builders that need fresh on-chain facts.
     * W68 round 7: { blockTag, pinned: true } reads at that one block (a positive BigInt or a hex quantity) as a pinned
     * call: only a transport failure or "unknown block" moves to another endpoint, any other error answer is final and
     * never moves the endpoint later reads (and executeOne's head read) start from. Default: "latest", unpinned.
     */
    ethCall: async (chainId, call, { blockTag = "latest", pinned = false } = {}) => {
      const ch = chains.get(chainId);
      if (!ch) throw new LiveSignerError("CHAIN_NOT_ARMED", `chain ${chainId} is not armed`);
      let tag = "latest";
      if (pinned) {
        if (typeof blockTag === "bigint" && blockTag > 0n) tag = toQuantity(blockTag);
        else if (typeof blockTag === "string" && /^0x[0-9a-f]{1,16}$/i.test(blockTag) && BigInt(blockTag) > 0n) tag = lc(blockTag);
        else throw new LiveSignerError("PLAN_INVALID", "a pinned ethCall needs a block number");
      } else if (blockTag !== "latest") {
        throw new LiveSignerError("PLAN_INVALID", "a block tag other than latest needs pinned: true");
      }
      return ch.rpc.call("eth_call", [{ from: lc(signer.address), to: normalizeAddress(call?.to, "call.to"), data: call?.data ?? "0x" }, tag], { pinned });
    },
    close,
    get closed() {
      return closed;
    },
  };
}

/** The environment the read-only scan plane sees: the bot's armed key forced to "0" (only the signer plane is armed). */
export function scanPlaneEnv(env, armedKey) {
  return { ...env, [armedKey]: "0" };
}

/**
 * Runner glue for an armed start. { armed: false } unless the bot's armed key is exactly "1" (the bot's own disarmed
 * guard then handles "0", unset and malformed values exactly as before). Armed, it refuses (LIVE_ARMED_REFUSED, mapped
 * to exit 2 by every runner) on offline/sample runs and on any shape-preflight problem, all before any I/O.
 */
export function resolveLiveArming(env, spec, { sampleMode = false } = {}) {
  if (env?.[spec.armedKey] !== "1") return { armed: false, config: null };
  if (sampleMode) throw new LiveSignerError("LIVE_ARMED_REFUSED", `${spec.armedKey}=1 never runs on offline sample fixtures`);
  const parsed = loadEvmLiveConfig(env, spec);
  if (!parsed.ok) throw new LiveSignerError("LIVE_ARMED_REFUSED", `armed preflight failed: ${parsed.problems.slice(0, 6).join("; ")}`);
  return { armed: true, config: parsed.config };
}

/** USD micro-units per 1 native unit from `<P>_NATIVE_USD` (decimal) for breaker accounting and bid sizing; null if unset. */
export function nativeUsdMicroFromEnv(env, prefix, fallback = null) {
  const raw = String(env?.[`${prefix}_NATIVE_USD`] ?? "").trim();
  if (!raw) return fallback;
  return parseDecimalUnits(raw, 6, `${prefix}_NATIVE_USD`);
}

/** Per-chain native USD micro-units: `<P>_NATIVE_USD_<chainId>` if set, else `<P>_NATIVE_USD`, else `fallback`. */
export function nativeUsdMicroForChain(env, prefix, chainId, fallback = null) {
  const cid = Number(chainId);
  if (Number.isSafeInteger(cid) && cid > 0) {
    const per = String(env?.[`${prefix}_NATIVE_USD_${cid}`] ?? "").trim();
    if (per) return parseDecimalUnits(per, 6, `${prefix}_NATIVE_USD_${cid}`);
  }
  return nativeUsdMicroFromEnv(env, prefix, fallback);
}

/** Native wei -> USD in 10^decimals units at nativeUsdMicro (rounded UP: breaker accounting never under-counts). */
export function weiToUsdUnits(wei, nativeUsdMicro, decimals) {
  if (typeof wei !== "bigint" || wei <= 0n || typeof nativeUsdMicro !== "bigint" || nativeUsdMicro <= 0n) return 0n;
  const num = wei * nativeUsdMicro * 10n ** BigInt(decimals);
  const den = WEI_PER_ETH * 1_000_000n;
  return (num + den - 1n) / den;
}
