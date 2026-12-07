/**
 * W69 — Solana program-derived addresses, pure (node:crypto sha256 + BigInt Ed25519 point decompression). No keys, no
 * signing, no network. Matches solana-program `Pubkey::find_program_address`: for bump 255 down to 1, hash
 * sha256(seed_0 || .. || seed_n || [bump] || program_id || "ProgramDerivedAddress") and return the first hash that is NOT
 * a valid compressed Ed25519 point (curve25519-dalek `CompressedEdwardsY::decompress`: high bit = x sign, y read mod p,
 * valid iff (y^2 - 1) / (d y^2 + 1) is a square in GF(p)).
 */
import { createHash } from 'node:crypto';
import { base58Decode, base58Encode } from './pump_event_decoder.mjs';

const P = 2n ** 255n - 19n;
const MASK = 2n ** 255n - 1n;
/** x mod p for 0 <= x < 2^510 via 2^255 = 19 (mod p); ~1.5x faster than BigInt `%` here. */
const reduce = (x) => {
  x = (x & MASK) + 19n * (x >> 255n);
  x = (x & MASK) + 19n * (x >> 255n);
  return x >= P ? x - P : x;
};
const modpow = (base, exp) => {
  let result = 1n;
  let b = base % P;
  for (let e = exp; e > 0n; e >>= 1n) {
    if (e & 1n) result = reduce(result * b);
    b = reduce(b * b);
  }
  return result;
};
const D = (P - 121_665n) * modpow(121_666n, P - 2n) % P; // d = -121665 / 121666
const PDA_MARKER = Buffer.from('ProgramDerivedAddress');
const sq = (x, n) => {
  for (let i = 0; i < n; i++) x = reduce(x * x);
  return x;
};
/**
 * Euler's criterion z^((p-1)/2) with the ref10 addition chain: (p-1)/2 = 2^254 - 10 = (2^250 - 1) * 2^4 + 6, so 254
 * squarings + 13 multiplications instead of ~250 multiplications for the plain binary ladder (that exponent is mostly ones).
 */
export function legendre(z) {
  z %= P;
  const z2 = reduce(z * z);
  const z9 = reduce(sq(z2, 2) * z);
  const z11 = reduce(z9 * z2);
  const z5 = reduce(reduce(z11 * z11) * z9); // 2^5 - 1
  const z10 = reduce(sq(z5, 5) * z5);
  const z20 = reduce(sq(z10, 10) * z10);
  const z40 = reduce(sq(z20, 20) * z20);
  const z50 = reduce(sq(z40, 10) * z10);
  const z100 = reduce(sq(z50, 50) * z50);
  const z200 = reduce(sq(z100, 100) * z100);
  const z250 = reduce(sq(z200, 50) * z50); // 2^250 - 1
  return reduce(sq(z250, 4) * reduce(reduce(z2 * z2) * z2)); // * z^6
}
/** Reference ladder, exported for the test that pins `legendre` against it. */
export const legendreLadder = (z) => modpow(z, (P - 1n) / 2n);

/** True when the 32 bytes decompress to an Ed25519 point (such an address could have a private key, so it is no PDA). */
export function isOnCurve(bytes) {
  if (bytes.length !== 32) throw new RangeError('a public key is 32 bytes');
  let y = 0n;
  for (let i = 31; i >= 0; i--) y = (y << 8n) | BigInt(i === 31 ? bytes[i] & 0x7f : bytes[i]);
  y %= P;
  const y2 = (y * y) % P;
  const u = (y2 + P - 1n) % P;
  const v = (D * y2 + 1n) % P; // never 0: -1/d is not a square
  const chi = legendre((u * v) % P); // Euler: chi(u / v) = chi(u * v) for v != 0
  return chi === 0n || chi === 1n;
}

const cache = new Map();
const CACHE_MAX = 8_192;

/** `findProgramAddress(seeds, programId)` -> { address (base58), bump }. Seeds are Buffers / Uint8Arrays (<= 32 bytes each). */
export function findProgramAddress(seeds, programId) {
  const program = base58Decode(programId, 32);
  if (program.length !== 32 || seeds.length > 15 || seeds.some((s) => s.length > 32)) throw new RangeError('invalid PDA seeds');
  const key = programId + ':' + seeds.map((s) => Buffer.from(s).toString('hex')).join(':');
  const hit = cache.get(key);
  if (hit) return hit;
  for (let bump = 255; bump >= 1; bump--) {
    const h = createHash('sha256');
    for (const seed of seeds) h.update(seed);
    const hash = h.update(Buffer.from([bump])).update(program).update(PDA_MARKER).digest();
    if (isOnCurve(hash)) continue;
    const found = Object.freeze({ address: base58Encode(hash), bump });
    if (cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value);
    cache.set(key, found);
    return found;
  }
  throw new RangeError('no viable PDA bump');
}

export const ASSOCIATED_TOKEN_PROGRAM_ID = 'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL';

/** The associated token account of `owner` for `mint` under `tokenProgram` (SPL Token or Token-2022). */
export const associatedTokenAddress = (owner, mint, tokenProgram) =>
  findProgramAddress([base58Decode(owner, 32), base58Decode(tokenProgram, 32), base58Decode(mint, 32)], ASSOCIATED_TOKEN_PROGRAM_ID).address;
