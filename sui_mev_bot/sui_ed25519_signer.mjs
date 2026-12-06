/**
 * APEX Sui Ed25519 keypair, exact Sui crypto & pre-send digest (Lane B, zero dependencies, Node 22 built-ins only).
 *
 *   - RFC 7693 BLAKE2b in pure JS (64-bit words as uint32 pairs). Sui hashes with BLAKE2b-256, which is NOT a truncated
 *     BLAKE2b-512: the digest length is mixed into the parameter block (byte 0 = 0x20 instead of 0x40), so
 *     `crypto.createHash('blake2b512')` cannot be used.
 *   - Sui address = 0x || hex(blake2b256(0x00 || ed25519_pubkey)).
 *   - Signing: digest = blake2b256(intent [0, 0, 0] || TransactionData BCS); signature = Ed25519(digest) via
 *     `node:crypto` (PKCS#8 key); serialized Sui signature = base64(0x00 || sig64 || pubkey32) (97 bytes).
 *   - Pre-send transaction digest = base58(blake2b256("TransactionData::" || TransactionData BCS)), so a submission
 *     is journaled under the exact digest the chain will report before anything is broadcast.
 *
 * Key material (`APEX_SUI_PRIVATE_KEY` or `APEX_SUI_PRIVATE_KEY_FILE`) accepts the Sui Bech32 `suiprivkey1...`
 * form (33-byte payload = 0x00 scheme flag + 32-byte seed), a 32-byte hex seed (`0x` optional) or a 32 / 33-byte
 * base64 seed. The secret only ever lives inside a non-enumerable `KeyObject` closure: errors, `toJSON()` and
 * `util.inspect` never contain it, and every intermediate seed / DER buffer is zero-filled after use.
 */

import { Buffer } from 'node:buffer';
import { createPrivateKey, createPublicKey, sign as cryptoSign, verify as cryptoVerify } from 'node:crypto';
import { closeSync, constants as fsConstants, fstatSync, lstatSync, openSync, readFileSync } from 'node:fs';
import { inspect } from 'node:util';

import { fromBase64Strict, normalizeSuiAddress, toBase58, toBytes } from './sui_bcs_ptb.mjs';

export const SUI_SIGNER_SCHEMA = 'apex.sui_mev_bot.ed25519_signer.v1';
export const SUI_PRIVATE_KEY_PREFIX = 'suiprivkey';
export const ED25519_FLAG = 0x00;
export const SUI_SIGNATURE_BYTES = 97;
export const TRANSACTION_DATA_INTENT = Object.freeze([0, 0, 0]); // IntentScope::TransactionData, V0, AppId::Sui
export const MAX_SIGNABLE_TX_BYTES = 128 * 1024;
const MAX_KEY_FILE_BYTES = 4096;

const PKCS8_ED25519_PREFIX = Buffer.from('302e020100300506032b657004220420', 'hex');
const SPKI_ED25519_PREFIX = Buffer.from('302a300506032b6570032100', 'hex');
const TX_DIGEST_PREFIX = Buffer.from('TransactionData::', 'utf8');

export class SuiSignerError extends Error {
  constructor(code, message = code) {
    super(`[${code}] ${message}`);
    this.name = 'SuiSignerError';
    this.code = code;
  }
}

// -----------------------------------------------------------------------------------------------------------------
// RFC 7693 BLAKE2b (unkeyed, digest length 1..64)
// -----------------------------------------------------------------------------------------------------------------

// 64-bit words are (low, high) uint32 pairs: 32-bit integer math, zero BigInt and zero allocation per block.
const BLAKE2B_IV32 = Uint32Array.from([
  0xf3bcc908, 0x6a09e667, 0x84caa73b, 0xbb67ae85, 0xfe94f82b, 0x3c6ef372, 0x5f1d36f1, 0xa54ff53a,
  0xade682d1, 0x510e527f, 0x2b3e6c1f, 0x9b05688c, 0xfb41bd6b, 0x1f83d9ab, 0x137e2179, 0x5be0cd19,
]);

// Message word offsets (2 * sigma) for the 12 rounds; rounds 10 and 11 reuse permutations 0 and 1.
const SIGMA2 = [
  [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
  [14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3],
  [11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4],
  [7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8],
  [9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13],
  [2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9],
  [12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11],
  [13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10],
  [6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5],
  [10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0],
].map((row) => Uint8Array.from(row, (word) => word * 2));

const V = new Uint32Array(32); // working vector (reused: hashing is synchronous and never re-entrant)
const M = new Uint32Array(32); // message block

/** V[a] = V[a] + V[b] + (x0, x1) mod 2^64. Typed-array stores wrap mod 2^32; sums stay far below 2^53. */
function add64(a, b, x0, x1) {
  const low = V[a] + V[b] + x0;
  V[a + 1] = V[a + 1] + V[b + 1] + x1 + Math.floor(low / 0x100000000);
  V[a] = low;
}

function mix(a, b, c, d, ix, iy) {
  add64(a, b, M[ix], M[ix + 1]);
  let x0 = V[d] ^ V[a];
  let x1 = V[d + 1] ^ V[a + 1];
  V[d] = x1; // rotr 32
  V[d + 1] = x0;
  add64(c, d, 0, 0);
  x0 = V[b] ^ V[c];
  x1 = V[b + 1] ^ V[c + 1];
  V[b] = (x0 >>> 24) ^ (x1 << 8); // rotr 24
  V[b + 1] = (x1 >>> 24) ^ (x0 << 8);
  add64(a, b, M[iy], M[iy + 1]);
  x0 = V[d] ^ V[a];
  x1 = V[d + 1] ^ V[a + 1];
  V[d] = (x0 >>> 16) ^ (x1 << 16); // rotr 16
  V[d + 1] = (x1 >>> 16) ^ (x0 << 16);
  add64(c, d, 0, 0);
  x0 = V[b] ^ V[c];
  x1 = V[b + 1] ^ V[c + 1];
  V[b] = (x1 >>> 31) ^ (x0 << 1); // rotr 63
  V[b + 1] = (x0 >>> 31) ^ (x1 << 1);
}

/** Compress the 128-byte block at `data[offset]`; `t` = bytes hashed so far (a safe integer: counter high word is 0). */
function compress(h, data, offset, t, last) {
  for (let i = 0; i < 16; i += 1) {
    V[i] = h[i];
    V[i + 16] = BLAKE2B_IV32[i];
  }
  V[24] ^= t >>> 0;
  V[25] ^= Math.floor(t / 0x100000000);
  if (last) {
    V[28] = ~V[28];
    V[29] = ~V[29];
  }
  for (let i = 0; i < 32; i += 1) M[i] = data.readUInt32LE(offset + i * 4);
  for (let round = 0; round < 12; round += 1) {
    const s = SIGMA2[round % 10];
    mix(0, 8, 16, 24, s[0], s[1]);
    mix(2, 10, 18, 26, s[2], s[3]);
    mix(4, 12, 20, 28, s[4], s[5]);
    mix(6, 14, 22, 30, s[6], s[7]);
    mix(0, 10, 20, 30, s[8], s[9]);
    mix(2, 12, 22, 24, s[10], s[11]);
    mix(4, 14, 16, 26, s[12], s[13]);
    mix(6, 8, 18, 28, s[14], s[15]);
  }
  for (let i = 0; i < 16; i += 1) h[i] ^= V[i] ^ V[i + 16];
}

/** Unkeyed RFC 7693 BLAKE2b with digest length `outLen` (1..64 bytes). */
export function blake2b(input, outLen = 64) {
  if (!Number.isInteger(outLen) || outLen < 1 || outLen > 64) throw new SuiSignerError('INVALID_DIGEST_LENGTH', 'BLAKE2b digest length must be 1..64');
  const data = toBytes(input, 'BLAKE2b input');
  const h = Uint32Array.from(BLAKE2B_IV32);
  // Parameter block word 0: digest length | key length (0) << 8 | fanout (1) << 16 | depth (1) << 24.
  h[0] ^= 0x01010000 ^ outLen;
  let offset = 0;
  while (data.length - offset > 128) {
    compress(h, data, offset, offset + 128, false);
    offset += 128;
  }
  const block = Buffer.alloc(128);
  data.copy(block, 0, offset);
  compress(h, block, 0, data.length, true);
  const out = Buffer.alloc(64);
  for (let i = 0; i < 16; i += 1) out.writeUInt32LE(h[i], i * 4);
  return out.subarray(0, outLen);
}

export function blake2b256(input) {
  return Buffer.from(blake2b(input, 32));
}

// -----------------------------------------------------------------------------------------------------------------
// BIP-173 Bech32 (the `suiprivkey` encoding uses Bech32, not Bech32m)
// -----------------------------------------------------------------------------------------------------------------

const BECH32_CHARSET = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l';
const BECH32_GENERATOR = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3];
const BECH32_MAX_LENGTH = 90;

function bech32Polymod(values) {
  let chk = 1;
  for (const value of values) {
    const top = chk >>> 25;
    chk = ((chk & 0x1ffffff) << 5) ^ value;
    for (let i = 0; i < 5; i += 1) if ((top >>> i) & 1) chk ^= BECH32_GENERATOR[i];
  }
  return chk >>> 0;
}

function bech32HrpExpand(hrp) {
  return [...[...hrp].map((c) => c.charCodeAt(0) >> 5), 0, ...[...hrp].map((c) => c.charCodeAt(0) & 31)];
}

function convertBits(data, fromBits, toBits, pad) {
  let acc = 0;
  let bits = 0;
  const out = [];
  const maxValue = (1 << toBits) - 1;
  for (const value of data) {
    if (value < 0 || value >> fromBits) throw new SuiSignerError('INVALID_BECH32', 'invalid bech32 data');
    acc = (acc << fromBits) | value;
    bits += fromBits;
    while (bits >= toBits) {
      bits -= toBits;
      out.push((acc >> bits) & maxValue);
    }
    acc &= (1 << bits) - 1;
  }
  if (pad) {
    if (bits > 0) out.push((acc << (toBits - bits)) & maxValue);
  } else if (bits >= fromBits || ((acc << (toBits - bits)) & maxValue)) {
    throw new SuiSignerError('INVALID_BECH32', 'invalid bech32 padding');
  }
  return out;
}

export function bech32Encode(hrp, payload) {
  const words = convertBits([...toBytes(payload, 'bech32 payload')], 8, 5, true);
  const values = [...bech32HrpExpand(hrp), ...words];
  const polymod = bech32Polymod([...values, 0, 0, 0, 0, 0, 0]) ^ 1;
  const checksum = Array.from({ length: 6 }, (_, i) => (polymod >>> (5 * (5 - i))) & 31);
  return `${hrp}1${[...words, ...checksum].map((w) => BECH32_CHARSET[w]).join('')}`;
}

export function bech32Decode(text) {
  const bad = (msg) => new SuiSignerError('INVALID_BECH32', msg);
  if (typeof text !== 'string' || text.length < 8 || text.length > BECH32_MAX_LENGTH) throw bad('invalid bech32 length');
  if (text !== text.toLowerCase() && text !== text.toUpperCase()) throw bad('mixed-case bech32');
  const lower = text.toLowerCase();
  const sep = lower.lastIndexOf('1');
  if (sep < 1 || sep + 7 > lower.length) throw bad('invalid bech32 separator');
  const hrp = lower.slice(0, sep);
  if ([...hrp].some((c) => c.charCodeAt(0) < 33 || c.charCodeAt(0) > 126)) throw bad('invalid bech32 prefix');
  const values = [];
  for (const char of lower.slice(sep + 1)) {
    const value = BECH32_CHARSET.indexOf(char);
    if (value < 0) throw bad('invalid bech32 character');
    values.push(value);
  }
  if (bech32Polymod([...bech32HrpExpand(hrp), ...values]) !== 1) throw bad('invalid bech32 checksum');
  return { hrp, payload: Buffer.from(convertBits(values.slice(0, -6), 5, 8, false)) };
}

// -----------------------------------------------------------------------------------------------------------------
// Sui key material parsing
// -----------------------------------------------------------------------------------------------------------------

/** Sui Bech32 private key string for a 32-byte Ed25519 seed (used by tests / key tooling only). */
export function encodeSuiPrivateKey(seed) {
  const bytes = toBytes(seed, 'seed');
  if (bytes.length !== 32) throw new SuiSignerError('INVALID_SUI_KEY', 'Ed25519 seed must be 32 bytes');
  const payload = Buffer.concat([Buffer.from([ED25519_FLAG]), bytes]);
  try {
    return bech32Encode(SUI_PRIVATE_KEY_PREFIX, payload);
  } finally {
    payload.fill(0);
  }
}

/**
 * Parse Sui private-key material into a 32-byte Ed25519 seed (caller must `fill(0)` it). Errors carry a code only,
 * never the material.
 */
export function parseSuiPrivateKey(material) {
  if (typeof material !== 'string') throw new SuiSignerError('INVALID_SUI_KEY', 'Sui private key must be a string');
  const text = material.trim();
  if (!text || text.length > 512) throw new SuiSignerError('INVALID_SUI_KEY', 'Sui private key is empty or too long');
  if (text.toLowerCase().startsWith(`${SUI_PRIVATE_KEY_PREFIX}1`)) {
    let decoded;
    try {
      decoded = bech32Decode(text);
    } catch {
      throw new SuiSignerError('INVALID_SUI_KEY', 'invalid suiprivkey bech32 encoding');
    }
    try {
      if (decoded.hrp !== SUI_PRIVATE_KEY_PREFIX || decoded.payload.length !== 33) {
        throw new SuiSignerError('INVALID_SUI_KEY', 'suiprivkey payload must be 33 bytes');
      }
      if (decoded.payload[0] !== ED25519_FLAG) {
        throw new SuiSignerError('SUI_KEY_SCHEME_UNSUPPORTED', 'only Ed25519 (flag 0x00) Sui keys are supported');
      }
      return { scheme: 'ED25519', seed: Buffer.from(decoded.payload.subarray(1)) };
    } finally {
      decoded.payload.fill(0);
    }
  }
  if (/^(?:0x)?[0-9a-fA-F]{64}$/.test(text)) {
    return { scheme: 'ED25519', seed: Buffer.from(text.replace(/^0x/, ''), 'hex') };
  }
  let raw;
  try {
    raw = fromBase64Strict(text, 'Sui private key');
  } catch {
    throw new SuiSignerError('INVALID_SUI_KEY', 'Sui private key must be suiprivkey1..., 32-byte hex, or 32/33-byte base64');
  }
  try {
    if (raw.length === 32) return { scheme: 'ED25519', seed: Buffer.from(raw) };
    if (raw.length === 33) {
      if (raw[0] !== ED25519_FLAG) throw new SuiSignerError('SUI_KEY_SCHEME_UNSUPPORTED', 'only Ed25519 (flag 0x00) Sui keys are supported');
      return { scheme: 'ED25519', seed: Buffer.from(raw.subarray(1)) };
    }
    throw new SuiSignerError('INVALID_SUI_KEY', 'base64 Sui private key must decode to 32 or 33 bytes');
  } finally {
    raw.fill(0);
  }
}

// -----------------------------------------------------------------------------------------------------------------
// Sui address, digests & signatures
// -----------------------------------------------------------------------------------------------------------------

export function suiAddressFromEd25519PublicKey(publicKey) {
  const pub = toBytes(publicKey, 'public key');
  if (pub.length !== 32) throw new SuiSignerError('INVALID_PUBLIC_KEY', 'Ed25519 public key must be 32 bytes');
  return `0x${blake2b256(Buffer.concat([Buffer.from([ED25519_FLAG]), pub])).toString('hex')}`;
}

function signableBytes(txBytes) {
  const data = typeof txBytes === 'string' ? fromBase64Strict(txBytes, 'transaction bytes') : toBytes(txBytes, 'transaction bytes');
  if (data.length === 0 || data.length > MAX_SIGNABLE_TX_BYTES) throw new SuiSignerError('INVALID_TX_BYTES', 'transaction bytes must be 1..128 KiB');
  return data;
}

/** blake2b256(intent || TransactionData BCS): the 32-byte message Sui signs with Ed25519. */
export function transactionIntentDigest(txBytes) {
  return blake2b256(Buffer.concat([Buffer.from(TRANSACTION_DATA_INTENT), signableBytes(txBytes)]));
}

/** Deterministic pre-send Sui transaction digest (base58), identical to the digest the chain reports. */
export function suiTransactionDigest(txBytes) {
  return toBase58(blake2b256(Buffer.concat([TX_DIGEST_PREFIX, signableBytes(txBytes)])));
}

/** Parse a serialized 97-byte Ed25519 Sui signature (`flag || sig || pubkey`). */
export function parseSuiSignature(signature) {
  const raw = typeof signature === 'string' ? fromBase64Strict(signature, 'signature') : toBytes(signature, 'signature');
  if (raw.length !== SUI_SIGNATURE_BYTES || raw[0] !== ED25519_FLAG) {
    throw new SuiSignerError('INVALID_SIGNATURE', 'expected a 97-byte Ed25519 Sui signature');
  }
  return { scheme: 'ED25519', signature: Buffer.from(raw.subarray(1, 65)), publicKey: Buffer.from(raw.subarray(65)) };
}

function publicKeyObject(pub32) {
  return createPublicKey({ key: Buffer.concat([SPKI_ED25519_PREFIX, pub32]), format: 'der', type: 'spki' });
}

/** Verify a serialized Sui Ed25519 signature over TransactionData (and optionally the signer address). */
export function verifySuiTransactionSignature(txBytes, signature, { expectedAddress = null } = {}) {
  try {
    const parsed = parseSuiSignature(signature);
    if (expectedAddress && suiAddressFromEd25519PublicKey(parsed.publicKey) !== normalizeSuiAddress(expectedAddress)) return false;
    return cryptoVerify(null, transactionIntentDigest(txBytes), publicKeyObject(parsed.publicKey), parsed.signature);
  } catch {
    return false;
  }
}

/**
 * Build an opaque Ed25519 keypair from a 32-byte seed. The seed buffer passed in is zero-filled. The returned frozen
 * object exposes only the public key, the Sui address and `signTransactionData`.
 */
export function createSuiEd25519Keypair(seed) {
  const seedBytes = toBytes(seed, 'seed');
  if (seedBytes.length !== 32) {
    seedBytes.fill(0);
    throw new SuiSignerError('INVALID_SUI_KEY', 'Ed25519 seed must be 32 bytes');
  }
  const der = Buffer.concat([PKCS8_ED25519_PREFIX, seedBytes]);
  let privateKey;
  try {
    privateKey = createPrivateKey({ key: der, format: 'der', type: 'pkcs8' });
  } catch {
    throw new SuiSignerError('INVALID_SUI_KEY', 'Ed25519 private key could not be constructed');
  } finally {
    der.fill(0);
    seedBytes.fill(0);
  }
  const spki = createPublicKey(privateKey).export({ format: 'der', type: 'spki' });
  if (spki.length !== 44 || !spki.subarray(0, 12).equals(SPKI_ED25519_PREFIX)) {
    throw new SuiSignerError('INVALID_PUBLIC_KEY', 'unexpected Ed25519 public key encoding');
  }
  const publicKey = Buffer.from(spki.subarray(12));
  const address = suiAddressFromEd25519PublicKey(publicKey);
  const publicKeyBase64 = publicKey.toString('base64');
  let signatures = 0;

  function signTransactionData(txBytes) {
    const data = signableBytes(txBytes);
    const intentDigest = transactionIntentDigest(data);
    const sig = cryptoSign(null, intentDigest, privateKey);
    if (sig.length !== 64) throw new SuiSignerError('SIGNING_FAILED', 'Ed25519 signature must be 64 bytes');
    signatures += 1;
    const serialized = Buffer.concat([Buffer.from([ED25519_FLAG]), sig, publicKey]);
    return Object.freeze({
      scheme: 'ED25519',
      address,
      txDigest: suiTransactionDigest(data),
      intentDigestHex: intentDigest.toString('hex'),
      signature: serialized.toString('base64'),
    });
  }

  const describe = () => Object.freeze({ schema: SUI_SIGNER_SCHEMA, scheme: 'ED25519', address, publicKeyBase64, signatures });
  return Object.freeze({
    scheme: 'ED25519',
    address,
    publicKeyBase64,
    publicKey: () => Buffer.from(publicKey),
    signTransactionData,
    describe,
    toJSON: describe,
    [inspect.custom]: () => `SuiEd25519Keypair(${address})`,
  });
}

/** Key-file rule text shared by errors and help: POSIX owner + mode, and the Windows exception said out loud. */
export const SUI_KEY_FILE_RULE =
  'a non-symlink regular file <= 4096 bytes; POSIX: owned by this user, mode 0600 (mode & 0o077 == 0); ' +
  "on Windows the owner/mode rule is skipped (restrict the file's ACL instead)";

/**
 * Load the operator keypair from `APEX_SUI_PRIVATE_KEY` or `APEX_SUI_PRIVATE_KEY_FILE` (exactly one). W62 B5: the file is
 * lstat'd (a symlink is refused), must be a small regular file, on POSIX owned by this process with mode & 0o077 == 0
 * (skipped on Windows, and the error says so), then opened with O_NOFOLLOW and fstat'd (same file index, so a swap between
 * the checks is refused). Never logs or echoes the secret.
 */
export function loadSuiKeypairFromEnv(env = process.env, {
  readFile = readFileSync, lstat = lstatSync, open = openSync, fstat = fstatSync, close = closeSync,
  platform = process.platform, uid = typeof process.getuid === 'function' ? process.getuid() : null,
} = {}) {
  const inline = typeof env?.APEX_SUI_PRIVATE_KEY === 'string' ? env.APEX_SUI_PRIVATE_KEY.trim() : '';
  const file = typeof env?.APEX_SUI_PRIVATE_KEY_FILE === 'string' ? env.APEX_SUI_PRIVATE_KEY_FILE.trim() : '';
  if (inline && file) throw new SuiSignerError('SUI_KEY_SOURCE_AMBIGUOUS', 'set only one of APEX_SUI_PRIVATE_KEY or APEX_SUI_PRIVATE_KEY_FILE');
  if (!inline && !file) throw new SuiSignerError('SUI_KEY_MISSING', 'APEX_SUI_PRIVATE_KEY or APEX_SUI_PRIVATE_KEY_FILE is required to sign');
  let material = inline;
  if (file) {
    let info;
    try {
      info = lstat(file);
    } catch {
      throw new SuiSignerError('SUI_KEY_FILE_UNREADABLE', 'APEX_SUI_PRIVATE_KEY_FILE cannot be read');
    }
    if (info.isSymbolicLink()) throw new SuiSignerError('SUI_KEY_FILE_SYMLINK', `APEX_SUI_PRIVATE_KEY_FILE must be ${SUI_KEY_FILE_RULE}`);
    if (!info.isFile() || info.size === 0 || info.size > MAX_KEY_FILE_BYTES) {
      throw new SuiSignerError('SUI_KEY_FILE_INVALID', `APEX_SUI_PRIVATE_KEY_FILE must be ${SUI_KEY_FILE_RULE}`);
    }
    if (platform !== 'win32') {
      if (uid === null || info.uid !== uid) throw new SuiSignerError('SUI_KEY_FILE_OWNER_MISMATCH', `APEX_SUI_PRIVATE_KEY_FILE must be ${SUI_KEY_FILE_RULE}`);
      if ((info.mode & 0o077) !== 0) throw new SuiSignerError('SUI_KEY_FILE_PERMISSIONS_TOO_OPEN', `APEX_SUI_PRIVATE_KEY_FILE must be ${SUI_KEY_FILE_RULE}`);
    }
    let fd;
    try {
      fd = open(file, fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW ?? 0));
    } catch {
      throw new SuiSignerError('SUI_KEY_FILE_UNREADABLE', 'APEX_SUI_PRIVATE_KEY_FILE cannot be read');
    }
    let raw;
    try {
      let ft;
      try {
        ft = fstat(fd);
      } catch {
        throw new SuiSignerError('SUI_KEY_FILE_UNREADABLE', 'APEX_SUI_PRIVATE_KEY_FILE cannot be read');
      }
      // Windows lstat reports dev 0 while fstat reports the volume serial: compare the file index there, dev + ino on POSIX
      if (!ft.isFile() || ft.ino !== info.ino || (platform !== 'win32' && ft.dev !== info.dev) || ft.size > MAX_KEY_FILE_BYTES) {
        throw new SuiSignerError('SUI_KEY_FILE_CHANGED', 'APEX_SUI_PRIVATE_KEY_FILE changed while it was being read');
      }
      try {
        raw = readFile(fd);
        material = Buffer.isBuffer(raw) ? raw.toString('utf8') : String(raw);
      } catch {
        throw new SuiSignerError('SUI_KEY_FILE_UNREADABLE', 'APEX_SUI_PRIVATE_KEY_FILE cannot be read');
      }
    } finally {
      if (Buffer.isBuffer(raw)) raw.fill(0);
      try {
        close(fd);
      } catch {
        // best effort
      }
    }
  }
  const { seed } = parseSuiPrivateKey(material);
  return createSuiEd25519Keypair(seed);
}
