// Wave 58 PR-B7 (lane-b) — Sui live Ed25519 PTB signer, exact BCS TransactionData, exclusive signer
// lock, durable pre-send journal and the registry-driven live candidate producer.
// Fully offline: every RPC interaction is a local mock and nothing is ever broadcast.
import assert from 'node:assert/strict';
import { createHash, createPublicKey, randomBytes, verify as cryptoVerify } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { inspect } from 'node:util';

import {
  bech32Decode, bech32Encode, blake2b, blake2b256, createSuiEd25519Keypair, encodeSuiPrivateKey, loadSuiKeypairFromEnv, parseSuiPrivateKey,
  parseSuiSignature, suiAddressFromEd25519PublicKey, suiTransactionDigest, transactionIntentDigest, verifySuiTransactionSignature,
} from '../../sui_ed25519_signer.mjs';
import {
  bool, bytes, decodeTransactionData, decodeTransactionKind, encodeTransactionData, encodeTransactionKind, encodeTypeTag,
  fromBase58, objectDigest, option, string, suiAddress, toBase58, u128, u16, u256, u32, u64, u8, uleb128, vector,
} from '../../sui_bcs_ptb.mjs';
import {
  LIVE_BROADCAST_CAPABLE, MAX_BALANCE_CACHE_TTL_MS, acquireSuiSignerLock, buildFrozenPtbExecutionRequest,
  checkHaltFiles, createLiveSuiSigner, createPtbSubmissionSeam, createSuiGasTelemetry, durableAtomicWrite,
  enforceLiveArmingPreflight, suiSignerLockPath, verifySignablePtb,
} from '../../ptb_signer_seam.mjs';
import {
  MAINNET_GENESIS_DIGEST_BASE58, MAINNET_GENESIS_DIGEST_HEX, createSuiStreamingTransport, makeSuiGraphqlClient, makeSuiRpc,
  normalizeCoinsPage, normalizeGraphqlChainIdentifier,
} from '../../sui_rpc.mjs';
import {
  createSuiLiveCandidateProducer, evaluateGates, loadSuiRouteRegistry, validateSuiRouteRegistry,
} from '../../sui_live_candidate_producer.mjs';
import { buildDeepBookLstArbPtb, buildLendingLiquidationPtb, encodePtb, suiGasMist, validateHotPotatoBalance } from '../../ptb_builder.mjs';
import { SuiGasCoinPoolN16 } from '../../gas_coin_pool_n16.mjs';
import { createSuiBreaker, createSuiKeeper, loadSuiConfig, runCli } from '../../sui_keeper.mjs';
import { FLEET, evaluateGasFloor } from '../../../deploy/fleet_supervisor.mjs';

const NOW = 1_796_266_000_000;
const SUI = '0x2::sui::SUI';
const SUI_FULL = `0x${'0'.repeat(63)}2::sui::SUI`;
const hexAddr = (byte) => `0x${byte.repeat(32)}`;
const TREASURY = hexAddr('b7');
const DEEPBOOK_PKG = hexAddr('d1');
const DEEPBOOK_TYPE_PKG = hexAddr('d0');
const CETUS_PKG = hexAddr('ce');
const HAEDAL_PKG = hexAddr('ae');
const SUILEND_PKG = hexAddr('5e');
const POOL = hexAddr('a1');
const CETUS_POOL = hexAddr('cf');
const HAEDAL_STAKING = hexAddr('af');
const LENDING_MARKET = hexAddr('1e');
const OBLIGATION = hexAddr('0b');
const CLOCK = `0x${'0'.repeat(63)}6`;
const USDC = `${hexAddr('c0')}::usdc::USDC`;
const HASUI = `${hexAddr('e1')}::hasui::HASUI`;
const COIN_A = hexAddr('c3');
const COIN_B = hexAddr('c4');
const OPERATOR_SEED_BYTE = 0x42;
const operatorKeypair = () => createSuiEd25519Keypair(Buffer.alloc(32, OPERATOR_SEED_BYTE));
const OPERATOR = operatorKeypair().address;
const OPERATOR_SUIPRIVKEY = encodeSuiPrivateKey(Buffer.alloc(32, OPERATOR_SEED_BYTE));
// W69 round 2: armed needs the operator's package pin (the registry never widens it), and the armed CLI proves each pinned
// package's lineage on chain against these test originals (DeepBook types live at its v1 package, calls at v2).
const PINNED_PACKAGES = [DEEPBOOK_PKG, CETUS_PKG, HAEDAL_PKG, SUILEND_PKG].join(',');
const TEST_LINEAGE_ORIGINALS = Object.freeze({ deepbook: DEEPBOOK_TYPE_PKG, cetus: CETUS_PKG, haedal: HAEDAL_PKG, suilend: SUILEND_PKG });
const TEST_LINEAGES = Object.freeze({ [DEEPBOOK_PKG]: [[DEEPBOOK_TYPE_PKG, 1], [DEEPBOOK_PKG, 2]] });
const le64 = (n) => {
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(BigInt(n));
  return b.toString('hex');
};
const asciiHex = (text) => Buffer.from(text, 'ascii').toString('hex');
const digestOf = (byte) => toBase58(Buffer.alloc(32, byte));

function temp(t, prefix = 'sui-b7-') {
  const root = mkdtempSync(join(process.env.TEMP ?? process.env.TMPDIR ?? '/tmp', prefix));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function isqrt(n) {
  if (n < 2n) return n;
  let x = n;
  let y = (x + 1n) >> 1n;
  while (y < x) {
    x = y;
    y = (x + n / x) >> 1n;
  }
  return x;
}

// =================================================================================================================
// 1. Exact Sui crypto: BLAKE2b-256, address derivation, suiprivkey Bech32, Ed25519, pre-send digest
// =================================================================================================================

test('BLAKE2b matches RFC 7693 Appendix A and Python hashlib BLAKE2b-256 vectors; 256 is not truncated 512', () => {
  const hex = (b) => Buffer.from(b).toString('hex');
  // RFC 7693 Appendix A: BLAKE2b-512("abc")
  assert.equal(hex(blake2b(Buffer.from('abc'), 64)),
    'ba80a53f981c4d0d6a2797b69f12f6e94c212f14685ac4b74b12bb6fdbffa2d17d87c5392aab792dc252d5de4533cc9518d38aa8dbf1925ab92386edd4009923');
  // Reference values from Python hashlib.blake2b(data, digest_size=32)
  assert.equal(hex(blake2b256(Buffer.from('abc'))), 'bddd813c634239723171ef3fee98579b94964e3bb1cb3e427262c8c068d52319');
  assert.equal(hex(blake2b256(Buffer.alloc(0))), '0e5751c026e543b2e8ab2eb06099daa1d1e5df47778f7787faab45cdf12fe3a8');
  assert.equal(hex(blake2b256(Buffer.from('The quick brown fox jumps over the lazy dog'))),
    '01718cec35cd3d796dd00020e0bfecb473ad23457d063b75eff29c0ffa2e58a9');
  assert.equal(hex(blake2b256(Buffer.alloc(128))), '378d0caaaa3855f1b38693c1d6ef004fd118691c95c959d4efa950d6d6fcf7c1');
  assert.equal(hex(blake2b256(Buffer.alloc(129, 0xff))), 'd7ca13c2ce6f600d5b096987af1599263f90d78e14357473a8674679076d9c51');
  // Full-length parity with OpenSSL's BLAKE2b-512 across block boundaries.
  for (const n of [0, 1, 63, 64, 127, 128, 129, 255, 256, 257, 1000, 4096]) {
    const data = randomBytes(n);
    assert.equal(hex(blake2b(data, 64)), createHash('blake2b512').update(data).digest('hex'), `len ${n}`);
  }
  // Digest length is in the parameter block: BLAKE2b-256 != first 32 bytes of BLAKE2b-512.
  assert.notEqual(hex(blake2b256(Buffer.from('abc'))), hex(blake2b(Buffer.from('abc'), 64).subarray(0, 32)));
  assert.throws(() => blake2b(Buffer.alloc(1), 65), /digest length/);
});

test('Sui address derivation, RFC 8032 keys and Sui keytool suiprivkey1 vectors (Bech32, Ed25519 flag)', () => {
  // RFC 8032 section 7.1 TEST 1 / TEST 2 (public test vectors) -> Sui address blake2b256(0x00 || pubkey)
  const rfc1 = createSuiEd25519Keypair(Buffer.from('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60', 'hex'));
  assert.equal(Buffer.from(rfc1.publicKeyBase64, 'base64').toString('hex'), 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a');
  assert.equal(rfc1.address, '0x304af458e90e97c841685b8cbbc59b909f3e2cf150df590ada4c81452c29737d');
  const pub2 = Buffer.from('3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c', 'hex');
  assert.equal(suiAddressFromEd25519PublicKey(pub2), '0x9139e6b295e978c97bb2f6247ce95b0a684ea423f57a52fd719a46fd3f5b1865');

  // Sui CLI keytool vectors (crates/sui/src/unit_tests/keytool_tests.rs): Bech32 private key -> address.
  for (const [key, address] of [
    ['suiprivkey1qrwsjvr6gwaxmsvxk4cfun99ra8uwxg3c9pl0nhle7xxpe4s80y05ctazer', '0xa2d14fad60c56049ecf75246a481934691214ce413e6a8ae2fe6834c173a6133'],
    ['suiprivkey1qqqscjyyr64jea849dfv9cukurqj2swx0m3rr4hr7sw955jy07tzgcde5ut', '0xe69e896ca10f5a77732769803cc2b5707f0ab9d4407afb5e4b4464b89769af14'],
  ]) {
    const parsed = parseSuiPrivateKey(key);
    assert.equal(parsed.scheme, 'ED25519');
    assert.equal(encodeSuiPrivateKey(Buffer.from(parsed.seed)), key, 'bech32 round trip');
    assert.equal(createSuiEd25519Keypair(parsed.seed).address, address);
    assert.equal(parsed.seed.every((b) => b === 0), true, 'seed buffer is zero-filled once the key object exists');
    const decoded = bech32Decode(key);
    assert.equal(decoded.hrp, 'suiprivkey');
    assert.equal(decoded.payload.length, 33);
    assert.equal(decoded.payload[0], 0x00);
  }
  const good = 'suiprivkey1qrwsjvr6gwaxmsvxk4cfun99ra8uwxg3c9pl0nhle7xxpe4s80y05ctazer';
  assert.throws(() => parseSuiPrivateKey(`${good.slice(0, -1)}q`), /INVALID_SUI_KEY/, 'bad checksum');
  assert.throws(() => parseSuiPrivateKey(`S${good.slice(1)}`), /INVALID_SUI_KEY/, 'mixed case');
  const flagged = (flag, length = 32) => Buffer.concat([Buffer.from(flag === null ? [] : [flag]), Buffer.alloc(length, 9)]);
  assert.throws(() => parseSuiPrivateKey(bech32Encode('suiprivkez', flagged(0))), /INVALID_SUI_KEY/, 'wrong HRP');
  assert.throws(() => parseSuiPrivateKey(bech32Encode('suiprivkey', flagged(1))), /SUI_KEY_SCHEME_UNSUPPORTED/, 'Secp256k1 flag');
  assert.throws(() => parseSuiPrivateKey(bech32Encode('suiprivkey', flagged(null))), /INVALID_SUI_KEY/, '32-byte payload');
});

test('hex and 32/33-byte base64 key formats agree; malformed keys fail without echoing the material', () => {
  const seed = Buffer.alloc(32, 0x5a);
  const expected = createSuiEd25519Keypair(Buffer.from(seed)).address;
  const forms = [
    seed.toString('hex'),
    `0x${seed.toString('hex')}`,
    seed.toString('base64'),
    Buffer.concat([Buffer.from([0x00]), seed]).toString('base64'),
    encodeSuiPrivateKey(Buffer.from(seed)),
  ];
  for (const form of forms) {
    assert.equal(createSuiEd25519Keypair(parseSuiPrivateKey(`  ${form}\n`).seed).address, expected, form.slice(0, 6));
  }
  const secret = Buffer.concat([Buffer.from([0x01]), seed]).toString('base64');
  for (const bad of [secret, Buffer.alloc(31, 1).toString('base64'), Buffer.alloc(34, 1).toString('base64'), 'not a key', `${seed.toString('hex')}00`, '']) {
    assert.throws(() => parseSuiPrivateKey(bad), (err) => {
      assert.ok(!bad || !err.message.includes(bad), 'error must not echo key material');
      return /INVALID_SUI_KEY|SUI_KEY_SCHEME_UNSUPPORTED/.test(err.message);
    });
  }
});

test('loadSuiKeypairFromEnv: inline or file source, never both, never echoed or serialized', (t) => {
  const dir = temp(t);
  const keyFile = join(dir, 'operator.key');
  writeFileSync(keyFile, `${OPERATOR_SUIPRIVKEY}\n`, { mode: 0o600 });
  assert.equal(loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY: OPERATOR_SUIPRIVKEY }).address, OPERATOR);
  const fromFile = loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY_FILE: keyFile });
  assert.equal(fromFile.address, OPERATOR);
  assert.throws(() => loadSuiKeypairFromEnv({}), /SUI_KEY_MISSING/);
  assert.throws(() => loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY: OPERATOR_SUIPRIVKEY, APEX_SUI_PRIVATE_KEY_FILE: keyFile }), /AMBIGUOUS/);
  assert.throws(() => loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY_FILE: dir }), /SUI_KEY_FILE_INVALID/);
  assert.throws(() => loadSuiKeypairFromEnv({ APEX_SUI_PRIVATE_KEY_FILE: join(dir, 'missing.key') }), /SUI_KEY_FILE_UNREADABLE/);
  const seedHex = Buffer.alloc(32, OPERATOR_SEED_BYTE).toString('hex');
  for (const rendered of [JSON.stringify(fromFile), inspect(fromFile, { depth: 5, showHidden: true }), String(Object.keys(fromFile))]) {
    assert.ok(!rendered.includes(OPERATOR_SUIPRIVKEY) && !rendered.includes(seedHex), 'keypair never renders secret material');
  }
});

test('Ed25519 sign/verify round trip and a mainnet-verified TransactionData signature + pre-send digest vector', () => {
  const kp = operatorKeypair();
  const tx = Buffer.from('00deadbeef', 'hex');
  const signed = kp.signTransactionData(tx);
  const parsed = parseSuiSignature(signed.signature);
  assert.equal(Buffer.from(signed.signature, 'base64').length, 97);
  assert.equal(parsed.publicKey.toString('base64'), kp.publicKeyBase64);
  const spki = Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), parsed.publicKey]);
  const pubKey = createPublicKey({ key: spki, format: 'der', type: 'spki' });
  assert.equal(cryptoVerify(null, transactionIntentDigest(tx), pubKey, parsed.signature), true, 'node:crypto verifies the intent digest');
  assert.equal(verifySuiTransactionSignature(tx, signed.signature, { expectedAddress: kp.address }), true);
  assert.equal(verifySuiTransactionSignature(tx, signed.signature, { expectedAddress: TREASURY }), false);
  const tampered = Buffer.from(signed.signature, 'base64');
  tampered[10] ^= 1;
  assert.equal(verifySuiTransactionSignature(tx, tampered.toString('base64')), false);
  assert.equal(signed.txDigest, toBase58(blake2b256(Buffer.concat([Buffer.from('TransactionData::'), tx]))));

  // Fixed vector: RFC 8032 TEST 1 key signs this exact TransactionData. Its signature was accepted by Sui mainnet GraphQL
  // `verifySignature(intentScope: TRANSACTION_DATA)` on 2026-12-03, and the digest / intent digest were recomputed
  // independently with Python hashlib.blake2b. (Mainnet `simulateTransaction` also returned effects.digest equal to the
  // local pre-send digest for a funded sender's TransactionData built by this serializer.)
  const rfc = createSuiEd25519Keypair(Buffer.from('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60', 'hex'));
  const vectorTx = encodeTransactionData({
    ptb: {
      inputs: [
        { kind: 'pure', type: 'u64', value: '1000' },
        { kind: 'shared', objectId: '0x6', initialSharedVersion: '1', mutable: false },
        { kind: 'pure', type: 'address', value: rfc.address },
      ],
      commands: [
        { kind: 'MoveCall', target: '0x2::clock::timestamp_ms', typeArgs: [], args: [{ input: 1 }] },
        { kind: 'MakeMoveVec', type: 'u64', elements: [{ input: 0 }, { result: 0 }] },
        { kind: 'MoveCall', target: '0x1::vector::length', typeArgs: ['u64'], args: [{ result: 1 }] },
      ],
    },
    sender: rfc.address,
    gasData: { payment: [{ objectId: hexAddr('c1'), version: '7', digest: digestOf(7) }], owner: rfc.address, price: '1000', budget: '50000000' },
    expiration: { epoch: '1330' },
  });
  assert.equal(vectorTx.toString('hex'), '0000030008e803000000000000010100000000000000000000000000000000000000000000000000000000000000060100000000000000000020304af458e90e97c841685b8cbbc59b909f3e2cf150df590ada4c81452c29737d0300000000000000000000000000000000000000000000000000000000000000000205636c6f636b0c74696d657374616d705f6d7300010101000501020201000002000000000000000000000000000000000000000000000000000000000000000000000106766563746f72066c656e677468010201020100304af458e90e97c841685b8cbbc59b909f3e2cf150df590ada4c81452c29737d01c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c10700000000000000200707070707070707070707070707070707070707070707070707070707070707304af458e90e97c841685b8cbbc59b909f3e2cf150df590ada4c81452c29737de80300000000000080f0fa0200000000013205000000000000');
  const vectorSig = rfc.signTransactionData(vectorTx);
  assert.equal(vectorSig.signature, 'AKUEDpMm+i0OdWupmYDqaQA55LJzAWEY7aXSq8JBsLZHt0qQq/3mBzelwhknLpcLz75ulXle/nNGvw0gbAxmuQXXWpgBgrEKt9VL/tPJZAc6DuFy89qmIyWvAhpo9wdRGg==');
  assert.equal(vectorSig.txDigest, '53rD1wezQsZw3WYFe14q2jC6xPDvsBZ4BqG8cTrf9UGB');
  assert.equal(suiTransactionDigest(vectorTx), '53rD1wezQsZw3WYFe14q2jC6xPDvsBZ4BqG8cTrf9UGB');
  assert.equal(vectorSig.intentDigestHex, '9519009be593596a75fcae571acbaf8d0e614cacbe28a64525266794d5843d49');
  assert.equal(digestOf(7), 'US517G5965aydkZ46HS38QLi7UQiSojurfbQfKCELFx', 'base58 matches Python reference');
  assert.deepEqual([...fromBase58('US517G5965aydkZ46HS38QLi7UQiSojurfbQfKCELFx')], Array(32).fill(7));
});

// =================================================================================================================
// 2. BCS TransactionData / PTB serializer
// =================================================================================================================

test('BCS primitives: ULEB128, little-endian integers, bool, bytes, vector, option, string, address, object digest', () => {
  const h = (b) => b.toString('hex');
  assert.deepEqual([0, 127, 128, 300, 16384, 4294967295].map((n) => h(uleb128(n))), ['00', '7f', '8001', 'ac02', '808001', 'ffffffff0f']);
  assert.throws(() => uleb128(4294967296), /out of range/);
  assert.equal(h(u8(255)), 'ff');
  assert.equal(h(u16(0x1234)), '3412');
  assert.equal(h(u32(1)), '01000000');
  assert.equal(h(u64('18446744073709551615')), 'ff'.repeat(8));
  assert.throws(() => u64(1n << 64n), /out of range/);
  assert.throws(() => u64(-1), /unsigned/);
  assert.throws(() => u64(1.5), /unsigned/);
  assert.equal(h(u128(1n)), `01${'00'.repeat(15)}`);
  assert.equal(h(u256(1n << 255n)), `${'00'.repeat(31)}80`);
  assert.equal(h(bool(true)), '01');
  assert.throws(() => bool(1), /boolean/);
  assert.equal(h(bytes(Buffer.from([1, 2, 3]))), '03010203');
  assert.equal(h(vector([1, 2], u8)), '020102');
  assert.equal(h(option(null, u8)), '00');
  assert.equal(h(option(5, u8)), '0105');
  assert.equal(h(string('Sui ✓')), `07${Buffer.from('Sui ✓').toString('hex')}`);
  assert.equal(h(suiAddress('0x2')), `${'00'.repeat(31)}02`);
  assert.throws(() => suiAddress(`0x${'1'.repeat(65)}`), /INVALID_ADDRESS/);
  assert.equal(h(objectDigest(digestOf(5))), `20${'05'.repeat(32)}`);
  assert.throws(() => objectDigest(toBase58(Buffer.alloc(31, 5))), /32 bytes/);
});

test('TypeTag encoding: primitives (U16=8, U32=9, U256=10), vectors, 0x2::sui::SUI and generic pool structs', () => {
  const h = (type) => encodeTypeTag(type).toString('hex');
  assert.deepEqual(['bool', 'u8', 'u64', 'u128', 'address', 'signer', 'u16', 'u32', 'u256'].map(h), ['00', '01', '02', '03', '04', '05', '08', '09', '0a']);
  assert.equal(h('vector<vector<u8>>'), '060601');
  const suiTag = `07${'00'.repeat(31)}02${'03'}${asciiHex('sui')}03${asciiHex('SUI')}00`;
  assert.equal(h(SUI), suiTag);
  const usdcTag = `07${'c0'.repeat(32)}04${asciiHex('usdc')}04${asciiHex('USDC')}00`;
  assert.equal(h(USDC), usdcTag);
  assert.equal(h(`${DEEPBOOK_TYPE_PKG}::pool::Pool<0x2::sui::SUI, ${USDC}>`),
    `07${'d0'.repeat(32)}04${asciiHex('pool')}04${asciiHex('Pool')}02${suiTag}${usdcTag}`);
  for (const bad of ['0x2::sui', 'vector<>', '0x2::sui::SUI>', 'u65', '0x2::sui::SUI<', `vector<${'vector<'.repeat(17)}u8${'>'.repeat(17)}>`]) {
    assert.throws(() => encodeTypeTag(bad), /Move type|TYPE/, bad);
  }
});

test('TransactionData::V1 bytes match a hand-assembled layout (Pure/Shared/Owned/Receiving, MoveCall generics, Split/Merge, MakeMoveVec, GasData, Epoch)', () => {
  const sender = hexAddr('a0');
  const ptb = {
    inputs: [
      { kind: 'pure', type: 'u64', value: '1000' },
      { kind: 'pure', type: 'address', value: TREASURY },
      { kind: 'pure', type: 'bool', value: true },
      { kind: 'shared', objectId: POOL, initialSharedVersion: '777', mutable: true },
      { kind: 'shared', objectId: '0x6', initialSharedVersion: 1n, mutable: false },
      { kind: 'owned', objectId: hexAddr('0d'), version: 42, digest: digestOf(5) },
      { kind: 'receiving', objectId: hexAddr('0e'), version: '7', digest: digestOf(6) },
    ],
    commands: [
      { kind: 'SplitCoins', coin: { gasCoin: true }, amounts: [{ input: 0 }] },
      { kind: 'MoveCall', target: `${DEEPBOOK_PKG}::pool::swap_exact_base_for_quote`, typeArgs: [SUI, USDC], args: [{ input: 3 }, { result: 0, index: 0 }, { input: 4 }] },
      { kind: 'MergeCoins', destination: { result: 1, index: 0 }, sources: [{ result: 0 }] },
      { kind: 'MakeMoveVec', type: 'u64', elements: [{ input: 0 }] },
      { kind: 'MakeMoveVec', type: null, elements: [{ input: 5 }] },
      { kind: 'TransferObjects', objects: [{ result: 1, index: 1 }], address: { input: 1 } },
    ],
  };
  const suiTag = `07${'00'.repeat(31)}0203${asciiHex('sui')}03${asciiHex('SUI')}00`;
  const usdcTag = `07${'c0'.repeat(32)}04${asciiHex('usdc')}04${asciiHex('USDC')}00`;
  const expectedKind = [
    '00', '07',
    `0008${le64(1000)}`,
    `0020${'b7'.repeat(32)}`,
    '000101',
    `0101${'a1'.repeat(32)}${le64(777)}01`,
    `0101${'00'.repeat(31)}06${le64(1)}00`,
    `0100${'0d'.repeat(32)}${le64(42)}20${'05'.repeat(32)}`,
    `0102${'0e'.repeat(32)}${le64(7)}20${'06'.repeat(32)}`,
    '06',
    '020001010000',
    `00${'d1'.repeat(32)}04${asciiHex('pool')}19${asciiHex('swap_exact_base_for_quote')}02${suiTag}${usdcTag}03010300030000000001` + '0400',
    '03030100000001020000',
    '05010201010000',
    '050001010500',
    '01010301000100010100',
  ].join('');
  const kind = encodeTransactionKind(ptb);
  assert.equal(kind.toString('hex'), expectedKind);
  const tx = encodeTransactionData({
    ptb,
    sender,
    gasData: { payment: [{ objectId: COIN_A, version: '700', digest: digestOf(3) }], owner: sender, price: '750', budget: 5_000_000n },
    expiration: { epoch: '1330' },
  });
  const expectedTx = ['00', expectedKind, 'a0'.repeat(32), '01', 'c3'.repeat(32), le64(700), '20', '03'.repeat(32), 'a0'.repeat(32),
    le64(750), le64(5_000_000), '01', le64(1330)].join('');
  assert.equal(tx.toString('hex'), expectedTx);
  // Strict decode and byte-exact re-encode.
  const decoded = decodeTransactionData(tx);
  assert.equal(decoded.sender, sender);
  assert.deepEqual(decoded.gasData, { payment: [{ objectId: COIN_A, version: '700', digest: digestOf(3) }], owner: sender, price: '750', budget: '5000000' });
  assert.deepEqual(decoded.expiration, { epoch: '1330' });
  assert.deepEqual(decoded.kind.commands[4], { kind: 'MakeMoveVec', type: null, elements: [{ input: 5 }] });
  assert.equal(encodeTransactionData({ kindBytes: decoded.kindBytesBase64, sender: decoded.sender, gasData: decoded.gasData, expiration: decoded.expiration }).equals(tx), true);
  // None expiration and empty gas payment (GraphQL gas-selected simulation shape).
  const scan = encodeTransactionData({ ptb, sender, gasData: { payment: [], price: '750', budget: '50000000' } });
  assert.equal(scan.subarray(scan.length - 1).toString('hex'), '00');
  assert.deepEqual(decodeTransactionData(scan).gasData.payment, []);
});

test('BCS TransactionKind is byte-identical to ptb_builder.encodePtb for flash-loan LST and liquidation PTBs', () => {
  const stage = (pkg, name, inputType, outputType) => ({ inputType, outputType, calls: [{ target: `${pkg}::m::${name}`, args: ['$coin'] }] });
  const flash = { packageId: DEEPBOOK_PKG, pool: { objectId: POOL, initialSharedVersion: '777', mutable: true }, baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' };
  const lst = buildDeepBookLstArbPtb({ flash, treasury: TREASURY, minProfitUnits: '6000000', protocol: 'aftermath', dex: 'bluefin', direction: 'discount',
    swap: stage(CETUS_PKG, 'swap', SUI, HASUI), conversion: stage(HAEDAL_PKG, 'redeem', HASUI, SUI) });
  const liq = buildLendingLiquidationPtb({ flash, treasury: TREASURY, minProfitUnits: '6000000', protocol: 'scallop',
    liquidation: stage(SUILEND_PKG, 'liquidate', SUI, HASUI), unwind: [stage(CETUS_PKG, 'sell', HASUI, SUI)] });
  for (const ptb of [lst, liq]) {
    assert.equal(validateHotPotatoBalance(ptb), true);
    assert.equal(encodeTransactionKind(ptb).toString('base64'), encodePtb(ptb));
    const tx = encodeTransactionData({ kindBytes: encodePtb(ptb), sender: OPERATOR, gasData: { payment: [], price: '750', budget: '5000000' } });
    assert.equal(tx.subarray(1, 1 + Buffer.from(encodePtb(ptb), 'base64').length).toString('base64'), encodePtb(ptb));
  }
});

test('strict decoder rejects non-canonical ULEB128, trailing bytes, Publish, bad bools, unknown versions and forward results', () => {
  const tx = encodeTransactionData({
    ptb: { inputs: [{ kind: 'pure', type: 'u64', value: '1' }], commands: [{ kind: 'SplitCoins', coin: { gasCoin: true }, amounts: [{ input: 0 }] }] },
    sender: OPERATOR,
    gasData: { payment: [], price: '1', budget: '1' },
  });
  assert.throws(() => decodeTransactionData(Buffer.concat([tx, Buffer.from([0])])), /TRAILING/);
  assert.throws(() => decodeTransactionData(Buffer.concat([Buffer.from([1]), tx.subarray(1)])), /UNKNOWN_VARIANT/);
  assert.throws(() => decodeTransactionKind(Buffer.from('0080000100', 'hex')), /NON_CANONICAL/);
  assert.throws(() => decodeTransactionKind(Buffer.from('00000104000000', 'hex')), /UNSUPPORTED_COMMAND/);
  assert.throws(() => decodeTransactionKind(Buffer.from(`000101${'01'}${'aa'.repeat(32)}${le64(1)}02000102000000`, 'hex')), /INVALID_BOOL/);
  assert.throws(() => decodeTransactionKind(Buffer.from('000001020200000000', 'hex')), /earlier command/);
  assert.throws(() => encodeTransactionKind({ inputs: [], commands: [{ kind: 'Publish' }] }), /UNSUPPORTED_COMMAND/);
  assert.throws(() => encodeTransactionKind({ inputs: [], commands: [{ kind: 'SplitCoins', coin: { result: 0 }, amounts: [{ input: 0 }] }] }), /earlier command/);
});

// =================================================================================================================
// 3. Live signer: disarmed default, arming preflight and fail-closed gates
// =================================================================================================================

function armedEnv(overrides = {}) {
  return {
    SUI_MEV_LIVE_ARMED: '1',
    APEX_SUI_PRIVATE_KEY: OPERATOR_SUIPRIVKEY,
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    APEX_SUI_RPC_URLS: 'https://sui-gql-a.test/graphql,https://sui-gql-b.test/graphql',
    SUI_MEV_REGISTRY_FILE: '/registry/routes.json',
    SUI_MEV_ALLOWED_PACKAGES: PINNED_PACKAGES,
    ...overrides,
  };
}

test('disarmed by default: static posture false, preflight dry-runs "0"/unset and refuses every partial arming', () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.equal(enforceLiveArmingPreflight({}).armed, false);
  assert.equal(enforceLiveArmingPreflight({ SUI_MEV_LIVE_ARMED: '0', APEX_SUI_PRIVATE_KEY: OPERATOR_SUIPRIVKEY }).armed, false);
  assert.equal(enforceLiveArmingPreflight(armedEnv()).armed, true);
  const refused = (env, pattern) => assert.throws(() => enforceLiveArmingPreflight(env), (err) => {
    assert.ok(!err.message.includes(OPERATOR_SUIPRIVKEY) && !err.message.includes('s3cret'), 'no secret echo');
    return pattern.test(err.message);
  });
  for (const value of ['true', '', ' 1', '01', 'armed']) refused({ ...armedEnv(), SUI_MEV_LIVE_ARMED: value }, /exactly "0".*or "1"/);
  refused(armedEnv({ APEX_SUI_PRIVATE_KEY: '' }), /SUI_KEY_MISSING/);
  refused(armedEnv({ APEX_SUI_PRIVATE_KEY_FILE: '/keys/op.key' }), /SUI_KEY_SOURCE_AMBIGUOUS/);
  refused(armedEnv({ SUI_MEV_OPERATOR: '' }), /OPERATOR_AND_TREASURY_REQUIRED/);
  refused(armedEnv({ SUI_MEV_TREASURY: OPERATOR }), /TREASURY_MUST_BE_DISTINCT/);
  refused(armedEnv({ APEX_SUI_RPC_URLS: '', APEX_SUI_RPC_URL: 'http://rpc.example.com/graphql' }), /RPC_URL_HTTP_NOT_LOOPBACK/);
  refused(armedEnv({ APEX_SUI_RPC_URLS: '', APEX_SUI_RPC_URL: 'http://127.0.0.1:9000/graphql' }), /RPC_URL_HTTP_NOT_LOOPBACK/);
  refused(armedEnv({ APEX_SUI_RPC_URLS: '', APEX_SUI_RPC_URL: 'https://user:s3cret@rpc.example.com/graphql' }), /RPC_URL_CREDENTIALS_IN_URL/);
  refused(armedEnv({ APEX_SUI_RPC_URLS: '', APEX_SUI_RPC_URL: 'https://private-fullnode.example.com' }), /GRAPHQL_EXECUTION_ENDPOINT_REQUIRED/);
  refused(armedEnv({ APEX_SUI_RPC_URLS: '', APEX_SUI_RPC_URL: 'https://sui-gql.test/graphql' }), /ARMED_NEEDS_TWO_GRAPHQL_HOSTS/);
  assert.equal(enforceLiveArmingPreflight(armedEnv({ APEX_SUI_RPC_URLS: 'https://private-a.test,https://private-b.test', APEX_SUI_ALLOW_LEGACY_JSONRPC: '1' })).armed, true);
  refused(armedEnv({ SUI_MEV_REGISTRY_FILE: '' }), /CANDIDATE_SOURCE_REQUIRED/);
  refused(armedEnv({ SUI_MEV_REGISTRY_FILE: '', SUI_MEV_CANDIDATES_FILE: '/feed.json', SUI_MEV_ALLOWED_PACKAGES: '' }), /PACKAGE_ALLOWLIST_REQUIRED/);
  // W69 round 2: a registry no longer stands in for the pin.
  refused(armedEnv({ SUI_MEV_ALLOWED_PACKAGES: '' }), /PACKAGE_ALLOWLIST_REQUIRED/);
  refused(armedEnv({ SUI_MEV_ALLOWED_PACKAGES: '0x2' }), /INVALID_PACKAGE_ALLOWLIST/);
});

const GAS = { computationCost: '1000', storageCost: '2000', storageRebate: '500', nonRefundableStorageFee: '0' };

function lstPlan({ treasury = TREASURY, swapPkg = CETUS_PKG, minProfitUnits = '6000000' } = {}) {
  return {
    flash: { packageId: DEEPBOOK_PKG, pool: { objectId: POOL, initialSharedVersion: '777', mutable: true }, baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
    treasury,
    minProfitUnits,
    protocol: 'haedal',
    dex: 'cetus',
    direction: 'discount',
    swap: { inputType: SUI, outputType: HASUI, calls: [{ target: `${swapPkg}::router::swap`, args: ['$coin', { kind: 'shared', objectId: CETUS_POOL, initialSharedVersion: '888', mutable: true }] }] },
    conversion: { inputType: HASUI, outputType: SUI, calls: [{ target: `${HAEDAL_PKG}::staking::instant_unstake`, args: [{ kind: 'shared', objectId: HAEDAL_STAKING, initialSharedVersion: '999', mutable: true }, '$coin'] }] },
  };
}

function frozenRequest({ ptb = buildDeepBookLstArbPtb(lstPlan()), kindBytes = null, digest = digestOf(3), treasury = TREASURY } = {}) {
  return buildFrozenPtbExecutionRequest({
    chainIdentifier: '35834a8a',
    sender: OPERATOR,
    treasury,
    bytes: kindBytes ?? encodePtb(ptb),
    gasPrice: '750',
    gasBudgetMist: 5_000_000n,
    expiresAtMs: NOW + 5_000,
    checkpointSeq: 900n,
    gasCoinLease: { ptbId: 'p1', leasedGasCoinId: COIN_A, leasedGasCoinVersion: 700n, leasedGasCoinDigest: digest, leasedGasCoinBalanceMist: 3_000_000_000n },
    epoch: '700',
    profitResult: ptb.profitResult ?? null,
    minProfitUnits: ptb.minProfitUnits ?? null,
  });
}

function simulationFor(b64, { profit = 20_000_000n, status = 'success', gasUsed = GAS, digest = null } = {}) {
  const tx = Buffer.from(b64, 'base64');
  const decoded = decodeTransactionData(tx);
  const results = decoded.kind.commands.map((command) => ({
    returnValues: command.kind === 'MoveCall' && command.target.endsWith('::coin::value') ? [[[...u64(profit)], 'u64']] : [],
  }));
  // What a real dry run reports: the operator pays net gas, the treasury receives the profit.
  const netGas = BigInt(gasUsed.computationCost) + BigInt(gasUsed.storageCost) - BigInt(gasUsed.storageRebate);
  return {
    effects: { status: { status }, gasUsed },
    results,
    executed: { digest: digest ?? suiTransactionDigest(tx), status, gasUsed, effects: { gasObject: null, mutated: [] }, checkpoint: null, error: null },
    balanceChanges: status === 'success' ? [
      { owner: decoded.sender, coinType: SUI, amount: (-netGas).toString() },
      { owner: TREASURY, coinType: SUI, amount: profit.toString() },
    ] : null,
  };
}

function effectsFor(b64, { status = 'success' } = {}) {
  const tx = Buffer.from(b64, 'base64');
  const coin = decodeTransactionData(tx).gasData.payment[0];
  return {
    digest: suiTransactionDigest(tx),
    status,
    error: null,
    gasUsed: GAS,
    checkpoint: '901',
    effects: { gasObject: coin ? { reference: { objectId: coin.objectId, version: String(Number(coin.version) + 5), digest: digestOf(9) } } : null, mutated: [] },
  };
}

function signerFixture(t, {
  simulate = null, execute = null, lookup = null, gasBalance = 6_000_000_000n, gasAt = NOW, probes = undefined, allowedPackages = [DEEPBOOK_PKG, CETUS_PKG, HAEDAL_PKG],
} = {}) {
  const dir = temp(t);
  const keypair = operatorKeypair();
  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: keypair.address, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: join(dir, 'state'), SUI_MEV_MAX_GAS_BUDGET_MIST: '5000000',
  });
  const gasTelemetry = createSuiGasTelemetry({ now: () => NOW });
  if (gasBalance !== null) gasTelemetry.record(gasBalance, gasAt);
  const calls = { simulate: [], execute: [], lookup: [] };
  const rpc = {
    simulateTransactionData: async (b64) => {
      calls.simulate.push(b64);
      return simulate ? simulate(b64) : simulationFor(b64);
    },
    executeTransaction: async (b64, sigs, opts) => {
      calls.execute.push({ b64, sigs, opts });
      return execute ? execute(b64, sigs) : effectsFor(b64);
    },
    getTransactionEffects: async (digest) => {
      calls.lookup.push(digest);
      return lookup ? lookup(digest) : null;
    },
  };
  const haltFiles = [join(dir, 'GLOBAL_HALT'), join(dir, 'state', 'HALT')];
  const signer = createLiveSuiSigner({
    config, rpc, keypair, gasTelemetry, haltFiles, signerLockDir: join(dir, 'locks'), allowedPackages, env: {}, now: () => NOW,
    ...(probes ? { probes } : {}),
  });
  t.after(() => signer.close());
  return { signer, keypair, config, rpc, calls, dir, gasTelemetry, haltFiles };
}

test('armed live signer: exact TransactionData, digest-parity dry run, sign + verify, single GraphQL execute', async (t) => {
  const fx = signerFixture(t);
  assert.equal(fx.signer.broadcastCapable, true);
  const request = frozenRequest();
  assert.equal(await fx.signer.verifyTreasury(request), true);
  const prepared = await fx.signer.prepare(request);
  assert.equal(prepared.ok, true, prepared.reason);
  const decoded = decodeTransactionData(prepared.txBytesB64);
  assert.equal(decoded.sender, OPERATOR);
  assert.deepEqual(decoded.gasData, { payment: [{ objectId: COIN_A, version: '700', digest: digestOf(3) }], owner: OPERATOR, price: '750', budget: '5000000' });
  assert.deepEqual(decoded.expiration, { epoch: '700' });
  assert.equal(decoded.kindBytesBase64, request.bytes);
  assert.equal(prepared.txDigest, suiTransactionDigest(Buffer.from(prepared.txBytesB64, 'base64')));
  assert.equal(prepared.simulatedProfitUnits, '20000000');
  assert.equal(fx.calls.simulate.length, 1);
  assert.equal(fx.calls.execute.length, 0, 'prepare never broadcasts');
  const outcome = await fx.signer.signAndExecute(request, prepared);
  assert.equal(outcome.status, 'success');
  assert.equal(outcome.digest, prepared.txDigest);
  assert.equal(fx.calls.execute.length, 1);
  const [{ b64, sigs, opts }] = fx.calls.execute;
  assert.equal(b64, prepared.txBytesB64);
  assert.equal(verifySuiTransactionSignature(b64, sigs[0], { expectedAddress: OPERATOR }), true);
  assert.deepEqual(opts, { allowLegacyJsonRpc: false });
  assert.equal(fx.signer.broadcastsAttempted, 1);
  assert.equal(JSON.stringify(fx.signer.describe()).includes(OPERATOR_SUIPRIVKEY), false);
});

test('armed live signer fails closed on GLOBAL_HALT / HALT / probe errors, stale or low gas, and a lost signer lock', async (t) => {
  const request = frozenRequest();
  const halted = signerFixture(t);
  writeFileSync(halted.haltFiles[0], 'fleet halt');
  assert.deepEqual(await halted.signer.prepare(request), { ok: false, reason: 'GLOBAL_HALT' });
  rmSync(halted.haltFiles[0]);
  mkdirSync(join(halted.dir, 'state'), { recursive: true });
  writeFileSync(halted.haltFiles[1], 'local halt');
  assert.deepEqual(await halted.signer.prepare(request), { ok: false, reason: 'HALT' });
  assert.equal(halted.signer.haltStatus().halted, true);
  assert.equal(halted.calls.simulate.length, 0);

  const eacces = () => {
    const err = new Error('denied');
    err.code = 'EACCES';
    throw err;
  };
  const probeError = signerFixture(t, { probes: { stat: eacces, lstat: eacces } });
  assert.equal((await probeError.signer.prepare(request)).reason, 'GLOBAL_HALT', 'any probe error other than ENOENT halts');
  assert.equal(checkHaltFiles([join(probeError.dir, 'none')]).halted, false);

  assert.equal((await signerFixture(t, { gasAt: NOW - 30_001 }).signer.prepare(request)).reason, 'GAS_TELEMETRY_STALE');
  assert.equal((await signerFixture(t, { gasBalance: null }).signer.prepare(request)).reason, 'GAS_TELEMETRY_STALE');
  assert.equal((await signerFixture(t, { gasBalance: 999_999_999n }).signer.prepare(request)).reason, 'LOW_OPERATOR_GAS');

  const lost = signerFixture(t);
  rmSync(suiSignerLockPath(OPERATOR, join(lost.dir, 'locks')));
  assert.equal((await lost.signer.prepare(request)).reason, 'SIGNER_LOCK_NOT_HELD');
  assert.equal(lost.signer.broadcastCapable, false);
});

test('armed live signer refuses failed, mismatched, over-budget or under-floor dry runs and incomplete gas refs', async (t) => {
  const request = frozenRequest();
  const cases = [
    [{ simulate: (b64) => simulationFor(b64, { status: 'failure' }) }, 'LIVE_SIMULATION_FAILED'],
    [{ simulate: (b64) => simulationFor(b64, { digest: digestOf(1) }) }, 'SIMULATION_DIGEST_MISMATCH'],
    [{ simulate: () => { throw new Error('https://rpc.test/secret'); } }, 'LIVE_SIMULATION_UNAVAILABLE'],
    [{ simulate: (b64) => simulationFor(b64, { gasUsed: { ...GAS, computationCost: '4999000' } }) }, 'LIVE_SIMULATION_GAS_ABOVE_BUDGET'],
    [{ simulate: (b64) => simulationFor(b64, { profit: 5_999_999n }) }, 'LIVE_SIMULATION_PROFIT_BELOW_FLOOR'],
  ];
  for (const [options, reason] of cases) {
    const fx = signerFixture(t, options);
    assert.deepEqual(await fx.signer.prepare(request), { ok: false, reason }, reason);
    assert.equal(fx.calls.execute.length, 0);
  }
  const noDigest = signerFixture(t);
  assert.equal((await noDigest.signer.prepare(frozenRequest({ digest: null }))).reason, 'GAS_COIN_REF_INCOMPLETE');
});

test('PTB safety policy: treasury-only transfers, no gas-coin arguments, allowlisted packages, no framework transfer calls', async (t) => {
  const fx = signerFixture(t);
  const allowed = new Set([DEEPBOOK_PKG, CETUS_PKG, HAEDAL_PKG]);
  assert.equal(verifySignablePtb(encodePtb(buildDeepBookLstArbPtb(lstPlan())), { treasury: TREASURY, allowedPackages: allowed }).ok, true);
  const elsewhere = frozenRequest({ ptb: buildDeepBookLstArbPtb(lstPlan({ treasury: hexAddr('66') })) });
  assert.equal(await fx.signer.verifyTreasury(elsewhere), false);
  assert.equal((await fx.signer.prepare(elsewhere)).reason, 'PTB_SAFETY_REJECTED');
  const foreignPkg = frozenRequest({ ptb: buildDeepBookLstArbPtb(lstPlan({ swapPkg: hexAddr('99') })) });
  assert.equal(await fx.signer.verifyTreasury(foreignPkg), false);
  assert.equal(await fx.signer.verifyTreasury(frozenRequest({ treasury: hexAddr('66') })), false);
  const gasDrain = encodeTransactionKind({
    inputs: [{ kind: 'pure', type: 'u64', value: '1' }, { kind: 'pure', type: 'address', value: TREASURY }],
    commands: [{ kind: 'SplitCoins', coin: { gasCoin: true }, amounts: [{ input: 0 }] }, { kind: 'TransferObjects', objects: [{ result: 0, index: 0 }], address: { input: 1 } }],
  });
  assert.deepEqual(verifySignablePtb(gasDrain, { treasury: TREASURY, allowedPackages: allowed }).problems, ['GAS_COIN_ARGUMENT@0']);
  const frameworkTransfer = encodeTransactionKind({
    inputs: [{ kind: 'owned', objectId: hexAddr('0d'), version: '3', digest: digestOf(4) }, { kind: 'pure', type: 'address', value: hexAddr('66') }],
    commands: [{ kind: 'MoveCall', target: '0x2::transfer::public_transfer', typeArgs: [`0x2::coin::Coin<${SUI}>`], args: [{ input: 0 }, { input: 1 }] }],
  });
  assert.deepEqual(verifySignablePtb(frameworkTransfer, { treasury: TREASURY, allowedPackages: allowed }).problems, ['MOVE_CALL_NOT_ALLOWED@0']);
  assert.equal(verifySignablePtb(Buffer.from('ff', 'hex'), { treasury: TREASURY, allowedPackages: allowed }).ok, false);
  assert.ok(verifySignablePtb(encodePtb(buildDeepBookLstArbPtb(lstPlan())), { treasury: TREASURY, allowedPackages: new Set() }).problems.includes('PACKAGE_ALLOWLIST_REQUIRED'));
});

test('signAndExecute: never without prepare, re-checks HALT before signing, ambiguous on errors or digest mismatch', async (t) => {
  const request = frozenRequest();
  const fx = signerFixture(t);
  assert.equal((await fx.signer.signAndExecute(request, null)).reason, 'PREPARE_REQUIRED');
  const prepared = await fx.signer.prepare(request);
  writeFileSync(fx.haltFiles[0], 'halt between prepare and sign');
  const halted = await fx.signer.signAndExecute(request, prepared);
  assert.deepEqual([halted.status, halted.reason], ['rejected', 'GLOBAL_HALT']);
  assert.equal(fx.calls.execute.length, 0);
  assert.equal(fx.signer.broadcastsAttempted, 0);

  const failing = signerFixture(t, { execute: () => { throw new Error('socket hang up https://rpc.test/key'); } });
  const p2 = await failing.signer.prepare(request);
  const ambiguous = await failing.signer.signAndExecute(request, p2);
  assert.deepEqual([ambiguous.status, ambiguous.digest], ['unknown', p2.txDigest]);
  assert.equal(failing.signer.broadcastsAttempted, 1);

  const wrong = signerFixture(t, { execute: (b64) => ({ ...effectsFor(b64), digest: digestOf(8) }) });
  const p3 = await wrong.signer.prepare(request);
  assert.equal((await wrong.signer.signAndExecute(request, p3)).status, 'unknown');

  const lookup = signerFixture(t, { lookup: () => null });
  assert.deepEqual(await lookup.signer.reconcilePending('f', { txDigest: p3.txDigest }), { status: 'not_found', digest: p3.txDigest });
  assert.equal((await lookup.signer.reconcilePending('f', {})).status, 'unknown');
});

test('live signer construction fails closed: disarmed config, key/operator mismatch, shared treasury, empty or framework allowlist, held lock', (t) => {
  const dir = temp(t);
  const keypair = operatorKeypair();
  const base = {
    config: loadSuiConfig({ SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: join(dir, 'state') }),
    rpc: { simulateTransactionData: async () => null, executeTransaction: async () => null, getTransactionEffects: async () => null },
    keypair,
    gasTelemetry: createSuiGasTelemetry({ now: () => NOW }),
    signerLockDir: join(dir, 'locks'),
    allowedPackages: [CETUS_PKG],
    haltFiles: [],
  };
  const refuses = (overrides, pattern) => assert.throws(() => createLiveSuiSigner({ ...base, ...overrides }), pattern);
  refuses({ config: loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY }) }, /SUI_MEV_LIVE_ARMED=1/);
  refuses({ keypair: createSuiEd25519Keypair(Buffer.alloc(32, 1)) }, /operator/i);
  refuses({ keypair: null }, /keypair/);
  refuses({ config: { ...base.config, treasury: OPERATOR } }, /treasury/);
  refuses({ allowedPackages: [] }, /allowlist/);
  refuses({ allowedPackages: ['0x2'] }, /framework/);
  refuses({ rpc: { simulateTransactionData: async () => null } }, /RPC transport/);
  const held = acquireSuiSignerLock({ address: OPERATOR, dir: join(dir, 'locks') });
  assert.equal(held.ok, true);
  refuses({}, /SIGNER_LOCK_HELD/);
  held.release();
  const ok = createLiveSuiSigner(base);
  assert.equal(existsSync(suiSignerLockPath(OPERATOR, join(dir, 'locks'))), true);
  ok.close();
  assert.equal(existsSync(suiSignerLockPath(OPERATOR, join(dir, 'locks'))), false, 'close releases the signer lock');
});

// =================================================================================================================
// 4. Exclusive OS signer lock
// =================================================================================================================

test('signer lock: atomic hard link, one signer per key, live holders refused, dead holders reaped via .reap', (t) => {
  const dir = temp(t);
  const file = suiSignerLockPath(OPERATOR, dir);
  assert.equal(file, join(dir, `.signer_lock_sui_${OPERATOR}.lock`));
  const first = acquireSuiSignerLock({ address: OPERATOR, dir, now: () => NOW });
  assert.equal(first.ok, true);
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).pid, process.pid);
  assert.match(acquireSuiSignerLock({ address: OPERATOR, dir }).reason, /SIGNER_LOCK_HELD/);
  assert.equal(first.release(), true);
  assert.equal(first.release(), false, 'idempotent release');
  assert.equal(existsSync(file), false);

  const alive = new Set([4242, 4244]);
  const isAlive = (pid) => alive.has(pid);
  writeFileSync(file, JSON.stringify({ pid: 4242 }));
  assert.match(acquireSuiSignerLock({ address: OPERATOR, dir, pid: 7001, isAlive }).reason, /SIGNER_LOCK_HELD: pid 4242/);
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).pid, 4242, 'a live holder is never touched');

  writeFileSync(file, JSON.stringify({ pid: 4243 }));
  writeFileSync(`${file}.reap`, JSON.stringify({ pid: 4244 }));
  assert.match(acquireSuiSignerLock({ address: OPERATOR, dir, pid: 7002, isAlive }).reason, /SIGNER_LOCK_RACE/);
  writeFileSync(`${file}.reap`, JSON.stringify({ pid: 4245 }));
  const reaped = acquireSuiSignerLock({ address: OPERATOR, dir, pid: 7003, isAlive });
  assert.equal(reaped.ok, true, 'dead holder and dead reaper are reaped');
  assert.equal(existsSync(`${file}.reap`), false);
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).pid, 7003);
  writeFileSync(file, JSON.stringify({ pid: 4242 }));
  assert.equal(reaped.release(), false, 'never removes a lock another process now holds');
  assert.equal(existsSync(file), true);

  writeFileSync(file, 'garbage');
  assert.match(acquireSuiSignerLock({ address: OPERATOR, dir, pid: 7004, isAlive }).reason, /SIGNER_LOCK_CORRUPT/);
  writeFileSync(file, JSON.stringify({ pid: 7005 }));
  const ownStale = acquireSuiSignerLock({ address: OPERATOR, dir, pid: 7005, isAlive: () => true });
  assert.equal(ownStale.ok, true, 'a stale lock carrying this PID (previous process) is reclaimed');
  ownStale.release();

  // A real exited process: its PID is dead for the default liveness probe.
  const child = spawnSync(process.execPath, ['-e', ''], { windowsHide: true });
  writeFileSync(file, JSON.stringify({ pid: child.pid }));
  const real = acquireSuiSignerLock({ address: OPERATOR, dir });
  assert.equal(real.ok, true, real.reason);
  real.release();
  assert.deepEqual(readdirSync(dir).filter((name) => name.endsWith('.tmp')), [], 'no temp files left behind');
});

// =================================================================================================================
// 5. Gas telemetry (fleet supervisor contract)
// =================================================================================================================

test('gas telemetry: exact MIST string + gasObservedAtMs only while fresh, so an armed supervisor never sees a false breach', () => {
  let clock = NOW;
  const telemetry = createSuiGasTelemetry({ now: () => clock });
  const spec = FLEET.find((bot) => bot.id === 'sui_mev_bot');
  assert.equal(spec.gasAsset, 'SUI');
  const unread = telemetry.fields();
  assert.equal(Object.hasOwn(unread, 'gas_balance_base_units') || Object.hasOwn(unread, 'gasObservedAtMs'), false);
  assert.equal(evaluateGasFloor(spec, unread, { liveArmed: true, now: clock }).status, 'MISSING_TELEMETRY_FAIL_CLOSED');
  telemetry.record(6_123_456_789n, clock);
  const fresh = telemetry.fields();
  assert.equal(fresh.gas_balance_base_units, '6123456789');
  assert.equal(fresh.gasObservedAtMs, NOW);
  assert.equal(evaluateGasFloor(spec, fresh, { liveArmed: true, now: clock }).status, 'OK');
  telemetry.record(1_500_000_000n, clock);
  assert.equal(evaluateGasFloor(spec, telemetry.fields(), { liveArmed: true, now: clock }).status, 'GAS_FLOOR_BREACHED');
  clock = NOW + 30_001;
  const stale = telemetry.fields();
  assert.equal(Object.hasOwn(stale, 'gas_balance_base_units'), false);
  assert.equal(evaluateGasFloor(spec, stale, { liveArmed: true, now: clock }).status, 'MISSING_TELEMETRY_FAIL_CLOSED');
  telemetry.fail('https://rpc.test/token=abc');
  assert.ok(!JSON.stringify(telemetry.fields()).includes('token=abc'));
});

// =================================================================================================================
// 6. RPC transport: live GraphQL execute / lookup / exact simulation, scan wrapping, coins, JSON-RPC gating
// =================================================================================================================

function gqlReply(data) {
  return { ok: true, json: async () => ({ data }) };
}

test('GraphQL client: executeTransaction mutation, effects lookup, exact (no gas selection) and wrapped scan simulation', async () => {
  const seen = [];
  const tx = encodeTransactionData({
    kindBytes: encodePtb(buildDeepBookLstArbPtb(lstPlan())),
    sender: OPERATOR,
    gasData: { payment: [{ objectId: COIN_A, version: '700', digest: digestOf(3) }], price: '750', budget: '5000000' },
  });
  const digest = suiTransactionDigest(tx);
  const rawEffects = {
    digest,
    status: 'SUCCESS',
    executionError: null,
    checkpoint: { sequenceNumber: 901 },
    gasEffects: { gasObject: { address: COIN_A, version: 705, digest: digestOf(9) }, gasSummary: { computationCost: 1000, storageCost: 2000, storageRebate: 500, nonRefundableStorageFee: 0 } },
    objectChanges: { pageInfo: { hasNextPage: false }, nodes: [{ address: CETUS_POOL, idCreated: false, idDeleted: false, outputState: { version: 50, digest: digestOf(10) } }, { address: hexAddr('dd'), idDeleted: true, outputState: null }] },
  };
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    seen.push(body);
    const op = /^(?:query|mutation)\s+(\w+)/.exec(body.query)[1];
    if (op === 'ApexChainId') return gqlReply({ chainIdentifier: '35834a8a' });
    if (op === 'ApexExecuteTransaction') return gqlReply({ executeTransaction: { effects: rawEffects } });
    if (op === 'ApexTransactionEffects') return gqlReply({ transactionEffects: body.variables.digest === digest ? rawEffects : null });
    if (op === 'ApexSimulateExactTransaction') {
      return gqlReply({ simulateTransaction: { effects: { ...rawEffects, balanceChanges: { pageInfo: { hasNextPage: false }, nodes: [
        { owner: { address: OPERATOR }, coinType: { repr: SUI_FULL }, amount: '-2500' },
        { owner: { address: TREASURY }, coinType: { repr: SUI_FULL }, amount: '20000000' },
      ] } }, outputs: [] } });
    }
    if (op === 'ApexSimulateTransaction') return gqlReply({ simulateTransaction: { effects: { status: 'SUCCESS', gasEffects: { gasSummary: rawEffects.gasEffects.gasSummary } }, outputs: [] } });
    return { ok: false, json: async () => ({}) };
  };
  const client = makeSuiGraphqlClient('https://sui-gql.test/graphql', { fetch, simulationGasBudgetMist: 5_000_000n });
  const sig = operatorKeypair().signTransactionData(tx).signature;
  const executed = await client.executeTransaction(tx.toString('base64'), [sig]);
  assert.equal(executed.status, 'success');
  assert.equal(executed.digest, digest);
  assert.deepEqual(executed.gasUsed, { computationCost: '1000', storageCost: '2000', storageRebate: '500', nonRefundableStorageFee: '0' });
  assert.deepEqual(executed.effects.gasObject, { reference: { objectId: COIN_A, version: '705', digest: digestOf(9) } });
  assert.deepEqual(executed.effects.mutated, [{ reference: { objectId: CETUS_POOL, version: '50', digest: digestOf(10) } }]);
  const mutation = seen.find((b) => b.query.startsWith('mutation'));
  assert.ok(mutation.query.includes('executeTransaction(transactionDataBcs: $transactionDataBcs, signatures: $signatures)'));
  assert.ok(!mutation.query.includes('executeTransactionBlock'), 'retired beta mutation is not used');
  assert.deepEqual(mutation.variables, { transactionDataBcs: tx.toString('base64'), signatures: [sig] });
  assert.equal((await client.getTransactionEffects(digest)).digest, digest);
  assert.equal(await client.getTransactionEffects(digestOf(2)), null);
  await assert.rejects(client.getTransactionEffects('not-a-digest'), /digest/);
  const exact = await client.simulateTransactionData(tx.toString('base64'));
  assert.equal(exact.executed.digest, digest);
  assert.deepEqual(exact.balanceChanges, [
    { owner: OPERATOR, coinType: SUI_FULL, amount: '-2500' }, { owner: TREASURY, coinType: SUI_FULL, amount: '20000000' },
  ]);
  assert.ok(!mutation.query.includes('balanceChanges'), 'only the exact dry run pays for balance changes');
  assert.ok(seen.find((b) => b.query.includes('ApexSimulateExactTransaction')).query.includes('checksEnabled: true, doGasSelection: false'));
  // Dev-inspect semantics: TransactionKind bytes are wrapped into gas-selected TransactionData (bare kind bytes are rejected by mainnet).
  const kindB64 = encodePtb(buildDeepBookLstArbPtb(lstPlan()));
  await client.sui_devInspectTransactionBlock(OPERATOR, kindB64, '750');
  const scan = seen.findLast((b) => b.query.includes('ApexSimulateTransaction('));
  assert.ok(scan.query.includes('doGasSelection: true'));
  const wrapped = decodeTransactionData(scan.variables.transaction.bcs.value);
  assert.deepEqual([wrapped.sender, wrapped.kindBytesBase64, wrapped.expiration], [OPERATOR, kindB64, null]);
  assert.deepEqual(wrapped.gasData, { payment: [], owner: OPERATOR, price: '750', budget: '5000000' });
});

test('GraphQL coins come from Address.objects(filter: Coin<T>) with BCS balances; foreign types or ids fail closed', async () => {
  const coinBcs = (id, balance) => Buffer.concat([suiAddress(id), u64(balance)]).toString('base64');
  const coinType = { repr: `0x${'0'.repeat(63)}2::coin::Coin<${SUI_FULL}>` };
  let query = null;
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    if (body.query.includes('chainIdentifier')) return gqlReply({ chainIdentifier: '35834a8a' });
    query = body;
    return gqlReply({
      address: { objects: { pageInfo: { hasNextPage: false, endCursor: null }, nodes: [{ address: COIN_A, version: 700, digest: digestOf(3), contents: { type: coinType, bcs: coinBcs(COIN_A, 3_000_000_000n) } }] } },
    });
  };
  const page = await makeSuiGraphqlClient('https://sui-gql.test/graphql', { fetch }).suix_getCoins(OPERATOR, SUI, null, 16);
  assert.deepEqual(page.data, [{ coinObjectId: COIN_A, version: '700', digest: digestOf(3), balance: '3000000000' }]);
  assert.ok(query.query.includes('objects(first: $first, after: $after, filter: { type: $coinStructType })'));
  assert.ok(!/\bcoins\(/.test(query.query), 'the live schema has no Address.coins field');
  assert.equal(query.variables.coinStructType, `0x2::coin::Coin<${SUI}>`);
  assert.throws(() => normalizeCoinsPage({ nodes: [{ address: COIN_A, version: 1, digest: digestOf(3), contents: { type: { repr: `0x2::coin::Coin<${USDC}>` }, bcs: coinBcs(COIN_A, 1n) } }] }), /coin type/);
  assert.throws(() => normalizeCoinsPage({ nodes: [{ address: COIN_A, version: 1, digest: digestOf(3), contents: { type: coinType, bcs: coinBcs(COIN_B, 1n) } }] }), /coin contents/);
});

test('JSON-RPC execution only with APEX_SUI_ALLOW_LEGACY_JSONRPC=1; transport never fails over a submission', async () => {
  const calls = [];
  const tx = Buffer.from('00aa', 'hex').toString('base64');
  const sig = Buffer.alloc(97, 0).toString('base64');
  const digest = digestOf(4);
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ host: new URL(url).host, ...body });
    const result = body.method === 'sui_getChainIdentifier' ? '35834a8a'
      : body.method === 'sui_executeTransactionBlock'
        ? { digest, effects: { status: { status: 'success' }, gasUsed: GAS, gasObject: { reference: { objectId: COIN_A, version: 9, digest: digestOf(5) } }, mutated: [] } }
        : null;
    if (body.method === 'sui_getTransactionBlock') {
      return { ok: true, json: async () => ({ jsonrpc: '2.0', id: body.id, error: { code: -32602, message: 'Could not find the referenced transaction' } }) };
    }
    return { ok: true, json: async () => ({ jsonrpc: '2.0', id: body.id, result }) };
  };
  const transport = createSuiStreamingTransport({ urls: ['https://fullnode-a.test', 'https://fullnode-b.test'], fetch, now: () => NOW });
  await assert.rejects(transport.executeTransaction(tx, [sig]), /GraphQL required/);
  const executed = await transport.executeTransaction(tx, [sig], { allowLegacyJsonRpc: true });
  assert.equal(executed.digest, digest);
  const sends = calls.filter((c) => c.method === 'sui_executeTransactionBlock');
  assert.equal(sends.length, 1, 'exactly one submission');
  assert.deepEqual(sends[0].params, [tx, [sig], { showEffects: true }, 'WaitForEffectsCert']);
  assert.equal(await makeSuiRpc('https://fullnode-a.test', { fetch }).getTransactionEffects(digest), null);
});

// =================================================================================================================
// 7. Registry-driven live candidate producer
// =================================================================================================================

const SQRT_PRICE_102 = isqrt((102n << 128n) / 100n); // Cetus Q64.64 sqrt price for 1.02 SUI per haSUI

function registryDoc({ sqrtGateMarginBps = '20', lendingEnabled = true } = {}) {
  return {
    schema: 'apex.sui_mev_bot.route_registry.v1',
    routes: [
      {
        id: 'haedal-hasui-cetus-discount',
        kind: 'lst',
        protocol: 'haedal',
        dex: 'cetus',
        direction: 'discount',
        flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: ['1000000000', '5000000000'] },
        stages: {
          swap: { inputType: SUI, outputType: HASUI, calls: [{ target: `${CETUS_PKG}::router::swap_b2a`, typeArgs: [HASUI, SUI], args: [{ object: CETUS_POOL }, '$coin', { object: '0x6', mutable: false }] }] },
          conversion: { inputType: HASUI, outputType: SUI, calls: [{ target: `${HAEDAL_PKG}::staking::request_unstake_instant`, args: [{ object: HAEDAL_STAKING }, '$coin', { pure: 'u64', value: '0' }] }] },
        },
        minProfitUnits: '6000000',
        objectTypes: { [HAEDAL_STAKING]: `${HAEDAL_PKG}::staking::Staking` },
        gates: [{
          left: { num: { object: CETUS_POOL, path: 'current_sqrt_price', square: true }, den: { value: (1n << 128n).toString() } },
          op: 'lt',
          right: { num: { object: HAEDAL_STAKING, path: 'total_staked' }, den: { object: HAEDAL_STAKING, path: 'hasui_supply' } },
          marginBps: sqrtGateMarginBps,
        }],
      },
      {
        id: 'suilend-obligation-0b',
        kind: 'lending',
        enabled: lendingEnabled,
        protocol: 'suilend',
        flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: ['2000000000'] },
        stages: {
          liquidation: { inputType: SUI, outputType: HASUI, calls: [{ target: `${SUILEND_PKG}::lending_market::liquidate`, typeArgs: [SUI, HASUI], args: [{ object: LENDING_MARKET }, { pure: 'address', value: OBLIGATION }, '$coin', { object: '0x6', mutable: false }] }] },
          unwind: [{ inputType: HASUI, outputType: SUI, calls: [{ target: `${CETUS_PKG}::router::swap_a2b`, typeArgs: [HASUI, SUI], args: [{ object: CETUS_POOL }, '$coin', { object: '0x6', mutable: false }] }] }],
        },
        minProfitUnits: '6000000',
        gates: [{ left: { object: OBLIGATION, path: 'weighted_borrowed_value_usd.value' }, op: 'gt', right: { object: OBLIGATION, path: 'unhealthy_borrow_value_usd.value' } }],
      },
    ],
  };
}

function chainObjects({ sqrtPrice = SQRT_PRICE_102, poolType = `${DEEPBOOK_TYPE_PKG}::pool::Pool<${SUI_FULL}, ${USDC}>` } = {}) {
  const shared = (address, isv, type, json = {}) => ({ address, version: 5_000, digest: digestOf(11), owner: { __typename: 'Shared', initialSharedVersion: isv }, asMoveObject: { contents: { type: { repr: type }, json } } });
  return {
    [POOL]: shared(POOL, 777, poolType),
    [CETUS_POOL]: shared(CETUS_POOL, 888, `${CETUS_PKG}::pool::Pool<${HASUI}, ${SUI_FULL}>`, { current_sqrt_price: sqrtPrice.toString() }),
    [HAEDAL_STAKING]: shared(HAEDAL_STAKING, 999, `${HAEDAL_PKG}::staking::Staking`, { total_staked: '1050000000', hasui_supply: '1000000000' }),
    [CLOCK]: shared(CLOCK, 1, `0x${'0'.repeat(63)}2::clock::Clock`, { timestamp_ms: String(NOW) }),
    [LENDING_MARKET]: shared(LENDING_MARKET, 1_234, `${SUILEND_PKG}::lending_market::LendingMarket<${hexAddr('77')}::main::MAIN>`),
    [OBLIGATION]: shared(OBLIGATION, 4_321, `${SUILEND_PKG}::obligation::Obligation<${hexAddr('77')}::main::MAIN>`, {
      weighted_borrowed_value_usd: { value: '1000000000000000000000' },
      unhealthy_borrow_value_usd: { value: '900000000000000000000' },
    }),
  };
}

test('registry validation is strict and never echoes values', () => {
  assert.equal(validateSuiRouteRegistry(registryDoc()).routes.length, 2);
  const doc = registryDoc();
  assert.deepEqual([...validateSuiRouteRegistry(doc).packages].sort(), [CETUS_PKG, DEEPBOOK_PKG, HAEDAL_PKG, SUILEND_PKG].sort());
  const broken = (mutate, pattern) => {
    const copy = structuredClone(registryDoc());
    mutate(copy);
    assert.throws(() => validateSuiRouteRegistry(copy), (err) => pattern.test(err.message) && !err.message.includes('s3cret'));
  };
  broken((d) => { d.schema = 'v0'; }, /schema/);
  broken((d) => { d.routes[1].id = d.routes[0].id; }, /duplicated/);
  broken((d) => { d.routes[0].protocol = 'unknown_lst'; }, /supported LST/);
  broken((d) => { d.routes[1].protocol = 's3cret_lender'; }, /supported lender/);
  broken((d) => { d.routes[0].stages.swap.calls[0].target = '0x2::transfer::public_transfer'; }, /framework function/);
  broken((d) => { d.routes[0].stages.swap.calls[0].args = [{ object: CETUS_POOL }]; }, /never uses its input/);
  broken((d) => { d.routes[0].flash.poolId = 's3cret'; }, /0x Sui address/);
  broken((d) => { d.routes[0].flash.side = 'quote'; }, /valuation is required/);
  broken((d) => { d.routes[0].gates[0].op = 'eq'; }, /op must be/);
  assert.throws(() => loadSuiRouteRegistry({ json: '{not json' }), /INVALID_REGISTRY_JSON/);
});

test('producer reads live pool / LST / lending state, resolves shared versions from chain, gates exactly, compiles atomic PTBs', async () => {
  const objects = chainObjects();
  const requested = [];
  const rpc = {
    multiGetObjects: async (ids) => {
      requested.push([...ids]);
      return ids.map((id) => {
        const raw = objects[id];
        if (!raw) return null;
        return {
          objectId: raw.address, version: String(raw.version), digest: raw.digest,
          owner: { kind: 'Shared', initialSharedVersion: String(raw.owner.initialSharedVersion) },
          type: raw.asMoveObject.contents.type.repr, json: raw.asMoveObject.contents.json,
        };
      });
    },
  };
  const registry = validateSuiRouteRegistry(registryDoc());
  const producer = createSuiLiveCandidateProducer({ registry, operator: OPERATOR });
  const entries = await producer.produce({ rpc, checkpoint: 900n, checkpointMs: NOW - 10 });
  assert.equal(entries.length, 3, '2 LST borrow sizes + 1 liquidation');
  const lst = entries[0];
  assert.deepEqual([lst.kind, lst.routeId, lst.checkpoint, lst.oracleMs], ['lst', 'haedal-hasui-cetus-discount', '900', NOW - 10]);
  assert.deepEqual(lst.plan.flash.pool, { objectId: POOL, initialSharedVersion: '777', mutable: true }, 'initialSharedVersion read from chain');
  assert.deepEqual(lst.plan.swap.calls[0].args[0], { kind: 'shared', objectId: CETUS_POOL, initialSharedVersion: '888', mutable: true });
  assert.deepEqual(lst.plan.swap.calls[0].args[2], { kind: 'shared', objectId: CLOCK, initialSharedVersion: '1', mutable: false });
  assert.ok(lst.sharedObjects.some(([id, version, mutable]) => id === POOL && version === '777' && mutable === true));
  const allowed = new Set(registry.packages);
  for (const entry of entries) {
    const ptb = (entry.kind === 'lst' ? buildDeepBookLstArbPtb : buildLendingLiquidationPtb)({ ...entry.plan, treasury: TREASURY });
    assert.equal(validateHotPotatoBalance(ptb), true, 'atomic flash borrow / repay');
    assert.equal(verifySignablePtb(encodePtb(ptb), { treasury: TREASURY, allowedPackages: allowed }).ok, true, 'live signer policy accepts producer PTBs');
  }
  const second = await producer.produce({ rpc, checkpoint: 901n, checkpointMs: NOW });
  assert.equal(second.length, 3);
  assert.deepEqual(requested[1].sort(), [CETUS_POOL, HAEDAL_STAKING, OBLIGATION].sort(), 'shared refs cached; only gate objects refetched');

  // DEX price 1.045 vs redemption 1.05 (needs < 1.0395 with a 100 bp margin) -> skipped; obligation healthy -> skipped.
  const tight = chainObjects({ sqrtPrice: isqrt((1045n << 128n) / 1000n) });
  tight[OBLIGATION].asMoveObject.contents.json.weighted_borrowed_value_usd.value = '800000000000000000000';
  Object.assign(objects, tight);
  const strict = createSuiLiveCandidateProducer({ registry: validateSuiRouteRegistry(registryDoc({ sqrtGateMarginBps: '100' })), operator: OPERATOR });
  assert.deepEqual(await strict.produce({ rpc, checkpoint: 902n, checkpointMs: NOW }), []);
  assert.deepEqual(strict.describe().skipped.map((s) => s.reason), ['GATE_NOT_MET', 'GATE_NOT_MET']);

  // Wrong flash pool type, missing objects and foreign-owned objects fail closed per route.
  Object.assign(objects, chainObjects({ poolType: `${DEEPBOOK_TYPE_PKG}::pool::Pool<${USDC}, ${SUI_FULL}>` }));
  const mismatch = createSuiLiveCandidateProducer({ registry, operator: OPERATOR });
  assert.deepEqual(await mismatch.produce({ rpc, checkpoint: 903n, checkpointMs: NOW }), []);
  assert.ok(mismatch.describe().skipped.every((s) => s.reason === 'FLASH_POOL_TYPE_MISMATCH'));
  Object.assign(objects, chainObjects());
  delete objects[HAEDAL_STAKING];
  const missing = createSuiLiveCandidateProducer({ registry, operator: OPERATOR });
  const onlyLending = await missing.produce({ rpc, checkpoint: 904n, checkpointMs: NOW });
  assert.deepEqual(onlyLending.map((e) => e.kind), ['lending']);
  assert.equal(missing.describe().skipped[0].reason, 'OBJECT_NOT_FOUND');

  const owned = createSuiLiveCandidateProducer({ registry, operator: OPERATOR });
  const foreign = {
    multiGetObjects: async (ids) => (await rpc.multiGetObjects(ids)).map((row) => (row?.objectId === LENDING_MARKET ? { ...row, owner: { kind: 'AddressOwner', address: hexAddr('66') } } : row)),
  };
  Object.assign(objects, chainObjects());
  const ownedEntries = await owned.produce({ rpc: foreign, checkpoint: 905n, checkpointMs: NOW });
  assert.deepEqual(ownedEntries.map((e) => e.kind), ['lst', 'lst']);
  assert.equal(owned.describe().skipped[0].reason, 'OBJECT_OWNER_UNUSABLE');
  assert.deepEqual(evaluateGates([{ left: { num: { value: '0' }, den: { value: '0' } }, op: 'gt', right: { num: { value: '1' }, den: { value: '1' } }, marginBps: '0' }], new Map()).reason, 'GATE_ZERO_DENOMINATOR');
});

// =================================================================================================================
// 8. End to end: producer -> simulation -> durable pre-send journal -> sign -> GraphQL -> settle, via the CLI
// =================================================================================================================

function makeChainMock({
  objects = chainObjects(), stateDir = null, executeFails = false, lookupLanded = true, balance = '6000000000', simBalanceChanges = null,
} = {}) {
  const calls = [];
  // What a faithful node reports for the dry run: the operator pays gas, the treasury receives the profit coin.
  const honestBalanceChanges = (b64) => {
    const tx = decodeTransactionData(b64);
    const value = tx.kind.commands.find((command) => command.kind === 'MoveCall' && command.target.endsWith('::coin::value'));
    return { pageInfo: { hasNextPage: false }, nodes: [
      { owner: { address: tx.sender }, coinType: { repr: SUI_FULL }, amount: '-2500' },
      ...(value ? [{ owner: { address: TREASURY }, coinType: { repr: value.typeArgs[0] }, amount: '20000000' }] : []),
    ] };
  };
  const landed = new Map();
  let lastExecuted = null;
  const pendingAtExecute = [];
  const checkpoint = () => ({ sequenceNumber: 900, timestamp: new Date(NOW - 10).toISOString(), digest: 'D', epoch: { epochId: 700, referenceGasPrice: '750' } });
  const coinBcs = (id) => Buffer.concat([suiAddress(id), u64(3_000_000_000n)]).toString('base64');
  const outputsFor = (b64) => decodeTransactionData(b64).kind.commands.map((command) => ({
    returnValues: command.kind === 'MoveCall' && command.target.endsWith('::coin::value')
      ? [{ argument: { __typename: 'TxResult' }, value: { type: { repr: 'u64' }, bcs: u64(20_000_000n).toString('base64') } }]
      : [],
  }));
  const rawEffects = (b64) => {
    const coin = decodeTransactionData(b64).gasData.payment[0];
    return {
      digest: suiTransactionDigest(Buffer.from(b64, 'base64')),
      status: 'SUCCESS',
      executionError: null,
      checkpoint: { sequenceNumber: 901 },
      gasEffects: {
        gasObject: coin ? { address: coin.objectId, version: Number(coin.version) + 5, digest: digestOf(9) } : null,
        gasSummary: { computationCost: 1000, storageCost: 2000, storageRebate: 500, nonRefundableStorageFee: 0 },
      },
      objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
    };
  };
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    const op = /^(?:query|mutation)\s+(\w+)/.exec(body.query)?.[1];
    calls.push({ kind: 'gql', op, variables: body.variables });
    switch (op) {
      case 'ApexChainId': return gqlReply({ chainIdentifier: '35834a8a' });
      case 'ApexTickSnapshot': return gqlReply({ checkpoint: checkpoint(), address: { balance: { totalBalance: balance, coinType: { repr: SUI_FULL } } } });
      case 'ApexBalance': return gqlReply({ address: { balance: { totalBalance: balance, coinType: { repr: SUI_FULL } } } });
      case 'ApexCheckpointHeader': return gqlReply({ checkpoint: checkpoint() });
      case 'ApexRefGasPrice': return gqlReply({ epoch: { epochId: 700, referenceGasPrice: '750' } });
      case 'ApexMultiGetObjects': return gqlReply({ multiGetObjects: body.variables.keys.map((k) => objects[k.address] ?? null) });
      case 'ApexPackageVersions': {
        const lineage = TEST_LINEAGES[body.variables.address] ?? [[body.variables.address, 1]];
        return gqlReply({ packageVersions: { nodes: lineage.map(([address, version]) => ({ address, version })), pageInfo: { hasNextPage: false, endCursor: null } } });
      }
      case 'ApexCoins': return gqlReply({ address: { objects: { pageInfo: { hasNextPage: false, endCursor: null }, nodes: [COIN_A, COIN_B].map((id, i) => ({
        address: id, version: 700 + i, digest: digestOf(3 + i), contents: { type: { repr: `0x${'0'.repeat(63)}2::coin::Coin<${SUI_FULL}>` }, bcs: coinBcs(id) },
      })) } } });
      case 'ApexSimulateTransaction': {
        const b64 = body.variables.transaction.bcs.value;
        return gqlReply({ simulateTransaction: { effects: { status: 'SUCCESS', executionError: null, gasEffects: { gasSummary: { computationCost: 1000, storageCost: 2000, storageRebate: 500 } } }, outputs: outputsFor(b64) } });
      }
      case 'ApexSimulateExactTransaction': {
        const b64 = body.variables.transaction.bcs.value;
        const effects = rawEffects(b64);
        // Like the real service, the reply carries balanceChanges only when the query selects them.
        if (/balanceChanges/.test(body.query)) {
          const rows = simBalanceChanges ? simBalanceChanges(b64, honestBalanceChanges(b64)) : honestBalanceChanges(b64);
          if (rows !== undefined) effects.balanceChanges = rows;
        }
        return gqlReply({ simulateTransaction: { effects, outputs: outputsFor(b64) } });
      }
      case 'ApexExecuteTransaction': {
        const { transactionDataBcs: b64, signatures } = body.variables;
        lastExecuted = b64;
        if (stateDir) {
          const pendingPath = join(stateDir, 'submission_pending');
          pendingAtExecute.push(existsSync(pendingPath) ? JSON.parse(readFileSync(pendingPath, 'utf8')) : null);
        }
        if (!verifySuiTransactionSignature(b64, signatures[0], { expectedAddress: OPERATOR })) return gqlReply(null);
        if (executeFails) return { ok: false, status: 503, json: async () => ({ errors: [{ message: 'upstream https://secret.test/key' }] }) };
        const effects = rawEffects(b64);
        landed.set(effects.digest, effects);
        return gqlReply({ executeTransaction: { effects } });
      }
      case 'ApexTransactionEffects': {
        const digest = body.variables.digest;
        if (lookupLanded && lastExecuted && suiTransactionDigest(Buffer.from(lastExecuted, 'base64')) === digest) {
          return gqlReply({ transactionEffects: landed.get(digest) ?? rawEffects(lastExecuted) });
        }
        return gqlReply({ transactionEffects: landed.get(digest) ?? null });
      }
      default:
        return { ok: false, status: 400, json: async () => ({ errors: [{ message: 'unknown operation' }] }) };
    }
  };
  return { fetch, calls, landed, pendingAtExecute, get lastExecuted() { return lastExecuted; }, ops: (name) => calls.filter((c) => c.op === name) };
}

// The armed CLI refuses any referenced object without a declared on-chain type (W69 round 2): the CLI registry declares all.
function armedRegistryDoc() {
  const doc = registryDoc();
  doc.routes[0].objectTypes = { ...doc.routes[0].objectTypes, [CETUS_POOL]: `${CETUS_PKG}::pool::Pool<${HASUI}, ${SUI_FULL}>`, [CLOCK]: '0x2::clock::Clock' };
  doc.routes[1].objectTypes = {
    [CETUS_POOL]: `${CETUS_PKG}::pool::Pool<${HASUI}, ${SUI_FULL}>`, [CLOCK]: '0x2::clock::Clock',
    [LENDING_MARKET]: `${SUILEND_PKG}::lending_market::LendingMarket<${hexAddr('77')}::main::MAIN>`,
    [OBLIGATION]: `${SUILEND_PKG}::obligation::Obligation<${hexAddr('77')}::main::MAIN>`,
  };
  return doc;
}

const CLI_GQL_URLS = ['https://sui-gql-a.test/graphql', 'https://sui-gql-b.test/graphql'];

function cliFixture(t, { registry = armedRegistryDoc() } = {}) {
  const dir = temp(t, 'sui-b7-cli-');
  const stateDir = join(dir, 'state', 'paper', 'sui_mev_bot');
  const registryFile = join(dir, 'routes.json');
  writeFileSync(registryFile, JSON.stringify(registry));
  const env = {
    SUI_MEV_LIVE_ARMED: '1',
    APEX_SUI_PRIVATE_KEY: OPERATOR_SUIPRIVKEY,
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    APEX_SUI_RPC_URLS: CLI_GQL_URLS.join(','),
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_SIGNER_LOCK_DIR: join(dir, 'locks'),
    SUI_MEV_REGISTRY_FILE: registryFile,
    SUI_MEV_ALLOWED_PACKAGES: PINNED_PACKAGES,
    SUI_MEV_MAX_GAS_BUDGET_MIST: '5000000',
  };
  return { dir, stateDir, env, haltFiles: [join(dir, 'state', 'paper', 'GLOBAL_HALT'), join(stateDir, 'HALT')] };
}

async function runArmedOnce(fx, mock, extraDeps = {}) {
  const out = [];
  const err = [];
  const code = await runCli(['--once'], {
    env: fx.env,
    rpc: createSuiStreamingTransport({ urls: CLI_GQL_URLS, fetch: mock.fetch, now: () => NOW, simulationGasBudgetMist: 5_000_000n }),
    fetch: mock.fetch,
    now: () => NOW,
    haltFiles: fx.haltFiles,
    stdout: (line) => out.push(line),
    stderr: (line) => err.push(line),
    registryLineageOriginals: TEST_LINEAGE_ORIGINALS,
    ...extraDeps,
  });
  return { code, report: out.length ? JSON.parse(out.join('').trim()) : null, stderr: err.join('') };
}

test('E2E armed: producer builds the PTB from mocked GraphQL state, journals the pre-send digest, signs, direct GraphQL, settles', async (t) => {
  const fx = cliFixture(t);
  const mock = makeChainMock({ stateDir: fx.stateDir, lookupLanded: false });
  const { code, report, stderr } = await runArmedOnce(fx, mock);
  assert.equal(stderr, '');
  assert.equal(code, 0);
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(report.mode, 'LIVE_SIGNER_SUI_PTB_KEEPER');
  assert.equal(report.laneBPromotionRequired, false);
  assert.equal(report.submitted, 1);
  assert.equal(report.candidates, 3);
  assert.equal(report.simulated, 3);
  // One page for the armed-start on-chain registry proof, one for the tick, across each of the 2 quorum providers.
  assert.equal(mock.ops('ApexMultiGetObjects').length, 4);
  assert.equal(mock.ops('ApexPackageVersions').length, 8, 'one lineage read per pinned package per quorum provider, once at startup');
  assert.equal(mock.ops('ApexSimulateExactTransaction').length, 1, 'exact dry run of the bytes that get signed');

  assert.equal(mock.ops('ApexTransactionEffects').length, 0);
  const executes = mock.ops('ApexExecuteTransaction');
  assert.equal(executes.length, 1);
  const { transactionDataBcs, signatures } = executes[0].variables;
  assert.equal(verifySuiTransactionSignature(transactionDataBcs, signatures[0], { expectedAddress: OPERATOR }), true);
  const txDigest = suiTransactionDigest(Buffer.from(transactionDataBcs, 'base64'));
  assert.equal(mock.pendingAtExecute[0].txDigest, txDigest, 'durable pre-send journal existed BEFORE the broadcast');
  assert.equal(mock.pendingAtExecute[0].phase, 'PRESEND_SIGNING');
  assert.equal(report.lastSubmission.txDigest, txDigest);
  assert.equal(report.lastSubmission.via, 'graphql_execute');
  const tx = decodeTransactionData(transactionDataBcs);
  assert.equal(tx.sender, OPERATOR);
  assert.deepEqual(tx.expiration, { epoch: '700' });
  assert.ok(tx.kind.commands.some((c) => c.kind === 'MoveCall' && c.target === `${DEEPBOOK_PKG}::pool::borrow_flashloan_base`));
  assert.ok(tx.kind.inputs.some((i) => i.kind === 'shared' && i.objectId === POOL && i.initialSharedVersion === '777'));

  assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false, 'journal cleared after confirmed settlement');
  assert.equal(existsSync(suiSignerLockPath(OPERATOR, fx.env.SUI_MEV_SIGNER_LOCK_DIR)), false, 'signer lock released after --once');
  const statusText = readFileSync(join(fx.stateDir, 'keeper_status.json'), 'utf8');
  const status = JSON.parse(statusText);
  assert.equal(status.gas_balance_base_units, '6000000000');
  assert.equal(status.gasObservedAtMs, NOW);
  assert.equal(status.nativeBalanceBase, '6000000000');
  assert.equal(evaluateGasFloor(FLEET.find((b) => b.id === 'sui_mev_bot'), status, { liveArmed: true, now: NOW }).status, 'OK');
  for (const text of [statusText, readFileSync(join(fx.stateDir, 'sui_events.jsonl'), 'utf8')]) {
    assert.ok(!text.includes(OPERATOR_SUIPRIVKEY) && !text.includes(Buffer.alloc(32, OPERATOR_SEED_BYTE).toString('hex')), 'no key material on disk');
  }
});

test('E2E: ambiguous broadcast keeps the journal; restart reconciles by the journaled digest with zero re-sends', async (t) => {
  const fx = cliFixture(t);
  const mock = makeChainMock({ stateDir: fx.stateDir, executeFails: true, lookupLanded: false });
  const first = await runArmedOnce(fx, mock);
  assert.equal(first.report.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(first.code, 1);
  const pending = JSON.parse(readFileSync(join(fx.stateDir, 'submission_pending'), 'utf8'));
  const sentDigest = suiTransactionDigest(Buffer.from(mock.lastExecuted, 'base64'));
  assert.equal(pending.txDigest, sentDigest);
  assert.equal(existsSync(suiSignerLockPath(OPERATOR, fx.env.SUI_MEV_SIGNER_LOCK_DIR)), false, 'lock released even after an ambiguous outcome');

  // Restart: the tx did land. Reconciliation looks the journaled digest up first and never re-sends.
  const restart = makeChainMock({ stateDir: fx.stateDir });
  const firstTx = mock.lastExecuted;
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.query?.includes('ApexTransactionEffects')) {
      restart.calls.push({ kind: 'gql', op: 'ApexTransactionEffects', variables: body.variables });
      const coin = decodeTransactionData(firstTx).gasData.payment[0];
      return gqlReply({ transactionEffects: body.variables.digest === sentDigest ? {
        digest: sentDigest, status: 'SUCCESS', executionError: null, checkpoint: { sequenceNumber: 901 },
        gasEffects: { gasObject: { address: coin.objectId, version: 8_000, digest: digestOf(13) }, gasSummary: { computationCost: 1000, storageCost: 2000, storageRebate: 500, nonRefundableStorageFee: 0 } },
        objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
      } : null });
    }
    return restart.fetch(url, init);
  };
  const second = await runArmedOnce(fx, restart, {
    rpc: createSuiStreamingTransport({ urls: CLI_GQL_URLS, fetch, now: () => NOW, simulationGasBudgetMist: 5_000_000n }),
    fetch,
    candidates: async () => [],
  });
  assert.equal(second.code, 0);
  assert.equal(second.report.pendingReconciliation.reason, 'RECONCILED_CONFIRMED');
  assert.equal(second.report.pendingReconciliation.txDigest, sentDigest);
  assert.equal(restart.ops('ApexTransactionEffects')[0].variables.digest, sentDigest);
  assert.equal(restart.ops('ApexExecuteTransaction').length, 0, 'zero re-sends');
  assert.equal(mock.ops('ApexExecuteTransaction').length, 1);
  assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false);
  // The breaker never charged a confirmed success.
  assert.equal(createSuiBreaker({ stateDir: fx.stateDir }).status(NOW).spentMist, 0n);
});

test('E2E disarmed: full producer scan + simulation + paper telemetry with zero key loads, signing or broadcast', async (t) => {
  const fx = cliFixture(t);
  const mock = makeChainMock({ stateDir: fx.stateDir });
  const out = [];
  const code = await runCli(['--once'], {
    env: { ...fx.env, SUI_MEV_LIVE_ARMED: '0' },
    rpc: createSuiStreamingTransport({ urls: CLI_GQL_URLS, fetch: mock.fetch, now: () => NOW, simulationGasBudgetMist: 5_000_000n }),
    now: () => NOW,
    stdout: (line) => out.push(line),
    stderr: () => {},
  });
  const report = JSON.parse(out.join('').trim());
  assert.equal(code, 0);
  assert.equal(report.reason, 'SCAN_COMPLETE');
  assert.equal(report.mode, 'DRY_RUN_SUI_PTB_KEEPER');
  assert.equal(report.liveBroadcastCapable, false);
  assert.equal(report.laneBPromotionRequired, true);
  assert.equal(report.candidates, 3);
  assert.equal(report.simulated, 3);
  // All three routes take the DeepBook pool mutably: the paper lease admits one and refuses the contending two.
  assert.equal(report.profitable, 1);
  assert.equal(report.rejected, 2);
  assert.ok(report.gasPoolRejected.includes('SUI_SHARED_OBJECT_MUTABLE_CONTENTION'));
  assert.equal(report.gasPoolStatus.activeLeases, 0);
  assert.equal(report.gas_balance_base_units, '6000000000');
  assert.equal(mock.ops('ApexSimulateTransaction').length, 3);
  assert.equal(mock.ops('ApexSimulateExactTransaction').length, 0);
  assert.equal(mock.ops('ApexExecuteTransaction').length, 0);
  assert.equal(existsSync(join(fx.dir, 'locks')), false, 'disarmed never takes the signer lock');
  assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false);
});

test('CLI armed startup fails closed (exit 2) and always releases or never takes the signer lock', async (t) => {
  const fx = cliFixture(t);
  const mock = makeChainMock({ stateDir: fx.stateDir });
  const lockFile = suiSignerLockPath(OPERATOR, fx.env.SUI_MEV_SIGNER_LOCK_DIR);

  const missingKey = await runArmedOnce({ ...fx, env: { ...fx.env, APEX_SUI_PRIVATE_KEY: '' } }, mock);
  assert.equal(missingKey.code, 2);
  assert.match(missingKey.stderr, /SUI_KEY_MISSING/);
  assert.equal(existsSync(fx.stateDir), false, 'refused before any disk I/O');

  const otherKey = encodeSuiPrivateKey(Buffer.alloc(32, 0x24));
  const mismatch = await runArmedOnce({ ...fx, env: { ...fx.env, APEX_SUI_PRIVATE_KEY: otherKey } }, mock);
  assert.equal(mismatch.code, 2);
  assert.match(mismatch.stderr, /SUI_MEV_OPERATOR is not the signing key address/);
  assert.ok(!mismatch.stderr.includes(otherKey));
  assert.equal(existsSync(lockFile), false);

  const holder = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore', windowsHide: true });
  t.after(() => holder.kill());
  mkdirSync(fx.env.SUI_MEV_SIGNER_LOCK_DIR, { recursive: true });
  writeFileSync(lockFile, JSON.stringify({ pid: holder.pid }));
  const held = await runArmedOnce(fx, mock);
  assert.equal(held.code, 2);
  assert.match(held.stderr, /SIGNER_LOCK_HELD/);
  assert.equal(JSON.parse(readFileSync(lockFile, 'utf8')).pid, holder.pid, 'a live holder is never removed');
  rmSync(lockFile);

  writeFileSync(fx.env.SUI_MEV_REGISTRY_FILE, '{"schema":"wrong"}');
  const badRegistry = await runArmedOnce(fx, mock);
  assert.equal(badRegistry.code, 2);
  assert.equal(existsSync(lockFile), false, 'startup failure after taking the lock releases it');
  assert.equal(mock.ops('ApexExecuteTransaction').length, 0);
});

test('seam: a live signer rejection after journaling clears the journal and releases the gas coin unsettled', async (t) => {
  const dir = temp(t);
  const pendingPath = join(dir, 'submission_pending');
  const pool = new SuiGasCoinPoolN16({ coins: [{ coinId: COIN_A, version: 700n, digest: digestOf(3), balanceMist: 3_000_000_000n }], env: { SUI_MEV_LIVE_ARMED: '0' } });
  let journal = null;
  const signer = {
    liveSigner: true,
    verifyTreasury: async () => true,
    prepare: async (request) => ({ ok: true, fingerprint: request.fingerprint, txDigest: digestOf(21), txBytesB64: 'AA==' }),
    signAndExecute: async () => {
      journal = JSON.parse(readFileSync(pendingPath, 'utf8'));
      return { status: 'rejected', reason: 'GLOBAL_HALT', digest: digestOf(21) };
    },
  };
  const ptb = buildDeepBookLstArbPtb(lstPlan());
  const seam = createPtbSubmissionSeam({
    config: { chainIdentifier: '35834a8a', operator: OPERATOR, treasury: TREASURY, maxGasBudgetMist: 5_000_000n, minNetProfitMist: 1n, maxAgeMs: 5_000 },
    gasPool: pool,
    breaker: createSuiBreaker({ stateDir: dir }),
    pendingPath,
    signer,
    now: () => NOW,
    gate: () => null,
    snapshotFresh: () => true,
    getFreshHead: async (h) => h,
    writeExclusive: (path, body) => durableAtomicWrite(path, body, { exclusive: true }),
    unlink: (path) => rmSync(path, { force: true }),
    valueInMist: (units) => units,
  });
  const report = { rejected: 0, submitted: 0 };
  const reason = await seam.submit({
    row: { seq: 900n, oracleMs: NOW - 10, ptb, valuation: null, ownedObjects: [], sharedObjects: [] },
    bytes: encodePtb(ptb), gasPrice: '750', head: { seq: 900n, timestamp: NOW - 10, epoch: '700' }, headFetchedAtMs: NOW, report, ptbId: 'seam-1',
  });
  assert.equal(reason, 'GLOBAL_HALT');
  assert.equal(journal.txDigest, digestOf(21));
  assert.equal(journal.schema, 'apex.sui_mev_bot.presend_journal.v1');
  assert.equal(existsSync(pendingPath), false);
  assert.equal(pool.activeLeaseCount(), 0);
  assert.equal(pool.availableCoinCount(), 1, 'nothing was signed: the coin is immediately reusable');
  assert.deepEqual(report.lastSubmission, { status: 'not_sent', reason: 'GLOBAL_HALT', txDigest: digestOf(21) });
});

// =================================================================================================================
// 9. Wave 58 PR-B7 Review Regressions (Mainnet Base58 chainIdentifier, reconciliation gas refresh, 1-coin sim,
//    gross gas budget, .reap inode verification, zero-treasury & external-signer GLOBAL_HALT)
// =================================================================================================================

test('GraphQL chainIdentifier accepts live Sui Mainnet Base58 genesis digest and rejects spoofed prefix-matching digests', async () => {
  assert.equal(MAINNET_GENESIS_DIGEST_BASE58, '4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S');
  assert.equal(fromBase58(MAINNET_GENESIS_DIGEST_BASE58).toString('hex'), MAINNET_GENESIS_DIGEST_HEX);
  assert.equal(normalizeGraphqlChainIdentifier(MAINNET_GENESIS_DIGEST_BASE58, '35834a8a'), '35834a8a');
  assert.equal(normalizeGraphqlChainIdentifier('35834a8a', '35834a8a'), '35834a8a');

  // Spoofed 32-byte Base58 digest sharing the exact 4-byte mainnet prefix `35834a8a` MUST fail closed!
  const spoofedMainnet = toBase58(Buffer.concat([Buffer.from('35834a8a', 'hex'), Buffer.alloc(28, 0xaa)]));
  assert.throws(() => normalizeGraphqlChainIdentifier(spoofedMainnet, '35834a8a'), /Unexpected Sui chain/);
  assert.throws(() => normalizeGraphqlChainIdentifier(toBase58(Buffer.alloc(31, 0x35)), '35834a8a'), /Unexpected Sui chain/);
  assert.throws(() => normalizeGraphqlChainIdentifier('deadbeef', '35834a8a'), /Unexpected Sui chain/);

  // Non-mainnet custom chainId (e.g. testnet) accepts a 32-byte Base58 digest whose first 4 bytes match.
  const customB58 = toBase58(Buffer.concat([Buffer.from('4c78adac', 'hex'), Buffer.alloc(28, 0x55)]));
  assert.equal(normalizeGraphqlChainIdentifier(customB58, '4c78adac'), '4c78adac');

  // Live GraphQL client returning Base58 genesis digest verifies cleanly and exposes `'35834a8a'` to sui_keeper.
  const mainnetClient = makeSuiGraphqlClient('https://sui-gql.test/graphql', {
    fetch: async () => gqlReply({ chainIdentifier: MAINNET_GENESIS_DIGEST_BASE58 }),
  });
  assert.equal(await mainnetClient.verify(), '35834a8a');
  assert.equal(await mainnetClient.sui_getChainIdentifier(), '35834a8a');

  const spoofedClient = makeSuiGraphqlClient('https://sui-gql.test/graphql', {
    fetch: async () => gqlReply({ chainIdentifier: spoofedMainnet }),
  });
  await assert.rejects(spoofedClient.verify(), /Unexpected Sui chain/);
});

test('reconciliation ticks refresh operator SUI balance to prevent armed fleet_supervisor false-halt; balance cache TTL <= 25s', async (t) => {
  assert.equal(MAX_BALANCE_CACHE_TTL_MS, 25_000);
  assert.equal(loadSuiConfig({ SUI_MEV_BALANCE_CACHE_TTL_MS: '25000' }).balanceCacheTtlMs, 25_000);
  assert.throws(() => loadSuiConfig({ SUI_MEV_BALANCE_CACHE_TTL_MS: '25001' }), /balance cache TTL/);
  assert.throws(() => loadSuiConfig({ SUI_MEV_BALANCE_CACHE_TTL_MS: '60000' }), /balance cache TTL/);

  const dir = temp(t, 'sui-b7-reconcile-gas-');
  const stateDir = join(dir, 'state', 'paper', 'sui_mev_bot');
  const lockDir = join(dir, 'locks');
  let clock = NOW;
  let balanceMist = 6_000_000_000n;
  let balanceReads = 0;

  const mock = makeChainMock({ stateDir, executeFails: true, lookupLanded: false });
  const baseFetch = mock.fetch;
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (body.query?.includes('ApexBalance')) {
      balanceReads += 1;
      return gqlReply({ address: { balance: { totalBalance: balanceMist.toString(), coinType: { repr: SUI_FULL } } } });
    }
    return baseFetch(url, init);
  };

  const config = loadSuiConfig({
    SUI_MEV_LIVE_ARMED: '1',
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_SIGNER_LOCK_DIR: lockDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: '5000000',
  });
  const rpc = createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch, now: () => clock, simulationGasBudgetMist: 5_000_000n });
  const gasTelemetry = createSuiGasTelemetry({ now: () => clock, floorMist: config.minOperatorSui });
  const haltFiles = [join(dir, 'state', 'paper', 'GLOBAL_HALT'), join(stateDir, 'HALT')];
  const signer = createLiveSuiSigner({
    config, rpc, keypair: operatorKeypair(), gasTelemetry, haltFiles, signerLockDir: lockDir,
    allowedPackages: [DEEPBOOK_PKG, CETUS_PKG, HAEDAL_PKG], env: {}, now: () => clock, sleep: async () => {},
  });
  t.after(() => signer.close());

  const keeper = createSuiKeeper({
    config, rpc, signer, gasTelemetry, haltFiles, now: () => clock,
    candidates: async () => [{ kind: 'lst', plan: lstPlan(), checkpoint: '900', oracleMs: clock - 10 }],
  });

  // Tick 1: broadcast fails ambiguously -> submission_pending stays on disk.
  const first = await keeper.tick();
  assert.equal(first.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(existsSync(join(stateDir, 'submission_pending')), true);

  // Advance well past GAS_TELEMETRY_MAX_AGE_MS (30s) while still inside the 120s reconciliation grace window.
  const spec = FLEET.find((b) => b.id === 'sui_mev_bot');
  for (const [advanceMs, nextBal] of [[45_000, 5_900_000_000n], [90_000, 5_850_000_000n]]) {
    clock = NOW + advanceMs;
    balanceMist = nextBal;
    const rep = await keeper.tick();
    assert.equal(rep.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
    const diskStatus = JSON.parse(readFileSync(join(stateDir, 'keeper_status.json'), 'utf8'));
    assert.equal(diskStatus.gas_balance_base_units, nextBal.toString());
    assert.equal(diskStatus.gasObservedAtMs, clock);
    assert.equal(evaluateGasFloor(spec, diskStatus, { liveArmed: true, now: clock }).status, 'OK');
  }
  assert.equal(balanceReads, 2, 'reconciliation ticks refreshed operator balance via ApexBalance');
  assert.equal(mock.ops('ApexExecuteTransaction').length, 1, 'zero re-sends during reconciliation');
});

test('Wave-2 sim passes 1 real gas coin, empty-payment clamps phantom coin-smash storageRebate, and gross gas > budget is rejected', async (t) => {
  // (a) Wave-2 simulation passes 1 real gas coin ref in gasData.payment when pool is loaded.
  const fx = cliFixture(t);
  const mock = makeChainMock({ stateDir: fx.stateDir });
  const res = await runArmedOnce(fx, mock);
  assert.equal(res.code, 0);
  const scanSims = mock.ops('ApexSimulateTransaction');
  assert.equal(scanSims.length, 3);
  for (const simCall of scanSims) {
    const decoded = decodeTransactionData(simCall.variables.transaction.bcs.value);
    assert.equal(decoded.gasData.payment.length, 1, 'Wave-2 sim passes 1 real gas coin so doGasSelection smashes 0 coins');
    assert.equal(decoded.gasData.payment[0].objectId, COIN_A);
    assert.equal(decoded.gasData.payment[0].version, '700');
    assert.equal(decoded.gasData.payment[0].digest, digestOf(3));
  }

  // (b) Empty-payment simulateKind clamps phantom coin-smash storageRebate (never negative gasMist) and supports
  //     disarmed unfunded fallback (checksEnabled: false, doGasSelection: false) ONLY when allowUnfundedFallback=true.
  const kindB64 = encodePtb(buildDeepBookLstArbPtb(lstPlan()));
  const smashGas = { computationCost: '1000000', storageCost: '2000000', storageRebate: '32000000' };
  const smashClient = makeSuiGraphqlClient('https://sui-gql.test/graphql', {
    fetch: async (_url, init) => {
      const body = JSON.parse(init.body);
      if (body.query.includes('chainIdentifier')) return gqlReply({ chainIdentifier: '35834a8a' });
      return gqlReply({ simulateTransaction: { effects: { status: 'SUCCESS', executionError: null, gasEffects: { gasSummary: smashGas } }, outputs: [] } });
    },
  });
  const emptySim = await smashClient.simulateKind(OPERATOR, kindB64, '750');
  assert.equal(emptySim.effects.gasUsed.storageRebate, '2000000', 'phantom coin-smash rebate clamped to storageCost');
  assert.equal(suiGasMist(emptySim.effects.gasUsed), 1_000_000n, 'empty-payment gasMist is never negative');
  const paidSim = await smashClient.simulateKind(OPERATOR, kindB64, '750', {
    gasPayment: [{ objectId: COIN_A, version: '700', digest: digestOf(3) }],
  });
  assert.equal(paidSim.effects.gasUsed.storageRebate, '32000000', '1-coin simulation preserves real storage rebates');

  const unfundedOps = [];
  const unfundedClient = makeSuiGraphqlClient('https://sui-gql.test/graphql', {
    fetch: async (_url, init) => {
      const body = JSON.parse(init.body);
      const op = /query\s+(\w+)/.exec(body.query)?.[1];
      unfundedOps.push(op);
      if (op === 'ApexChainId') return gqlReply({ chainIdentifier: '35834a8a' });
      if (op === 'ApexSimulateTransaction') return { ok: true, json: async () => ({ errors: [{ message: 'BAD_USER_INPUT: no gas coins' }] }) };
      if (op === 'ApexSimulateUnfundedScan') {
        assert.ok(body.query.includes('checksEnabled: false, doGasSelection: false'));
        return gqlReply({ simulateTransaction: { effects: { status: 'SUCCESS', executionError: null, gasEffects: { gasSummary: smashGas } }, outputs: [] } });
      }
      return { ok: false, json: async () => ({}) };
    },
  });
  await assert.rejects(unfundedClient.simulateKind(OPERATOR, kindB64, '750', { allowUnfundedFallback: false }), /simulateTransaction failed/);
  const paperFallback = await unfundedClient.simulateKind(OPERATOR, kindB64, '750', { allowUnfundedFallback: true });
  assert.equal(paperFallback.effects.status.status, 'success');
  assert.equal(suiGasMist(paperFallback.effects.gasUsed), 1_000_000n);
  assert.ok(unfundedOps.includes('ApexSimulateUnfundedScan'));

  // (c) Armed keeper rejects gross charged gas (computationCost + storageCost > maxGasBudgetMist) even when a large
  //     storageRebate makes net gasMist small!
  const grossDir = temp(t, 'sui-b7-gross-gas-');
  const grossState = join(grossDir, 'state', 'paper', 'sui_mev_bot');
  let signedCount = 0;
  const grossProfit = Buffer.alloc(8);
  grossProfit.writeBigUInt64LE(20_000_000n);
  const grossResults = [];
  grossResults[buildDeepBookLstArbPtb(lstPlan()).profitResult] = { returnValues: [[Array.from(grossProfit), 'u64']] };
  const grossKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: grossState,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '5000000',
    }),
    rpc: {
      sui_getChainIdentifier: async () => '35834a8a',
      sui_getLatestCheckpointSequenceNumber: async () => '900',
      sui_getCheckpoint: async () => ({ sequenceNumber: '900', timestampMs: String(NOW - 10) }),
      sui_getReferenceGasPrice: async () => '750',
      suix_getBalance: async () => ({ totalBalance: '6000000000', coinType: SUI }),
      suix_getCoins: async () => ({ data: [{ coinObjectId: COIN_A, version: '700', digest: digestOf(3), balance: '3000000000' }], nextCursor: null, hasNextPage: false }),
      // Gross = 4,000,000 + 2,000,000 = 6,000,000 > 5,000,000 budget, while net = 100,000 << 5,000,000!
      sui_devInspectTransactionBlock: async () => ({
        effects: { status: { status: 'success' }, gasUsed: { computationCost: '4000000', storageCost: '2000000', storageRebate: '5900000' } },
        results: grossResults,
      }),
    },
    candidates: async () => [{ kind: 'lst', plan: lstPlan(), checkpoint: '900', oracleMs: NOW - 10 }],
    verifyTreasury: async () => true,
    signer: async () => { signedCount += 1; return { status: 'success' }; },
    now: () => NOW,
  });
  const grossReport = await grossKeeper.tick();
  assert.equal(grossReport.reason, 'SIMULATED_GAS_ABOVE_BUDGET');
  assert.equal(signedCount, 0);
});

test('signer lock inode verification prevents unlinking a newly-linked lock even with the same PID', (t) => {
  const dir = temp(t, 'sui-b7-ino-');
  const file = suiSignerLockPath(OPERATOR, dir);
  const first = acquireSuiSignerLock({ address: OPERATOR, dir, pid: 8001, isAlive: () => false, now: () => NOW });
  assert.equal(first.ok, true);
  assert.equal(first.held(), true);
  // Replace lock file with a brand-new inode carrying the exact same PID (simulating a concurrent contender).
  rmSync(file, { force: true });
  writeFileSync(file, JSON.stringify({ pid: 8001, replaced: true }));
  assert.equal(first.held(), false, 'held() detects inode replacement even when PID matches');
  assert.equal(first.release(), false, 'release() refuses to unlink a replaced inode');
  assert.equal(existsSync(file), true, 'replacement lock stays intact');
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).replaced, true);
  assert.deepEqual(readdirSync(dir).filter((name) => name.includes('.tmp') || name.endsWith('.reap')), []);
});

test('W65: a replacement that reuses the same inode (as ext4 does) with the same PID is still not ours', (t) => {
  // Overwriting in place keeps the inode on every OS, which reproduces ext4's immediate inode reuse deterministically.
  const dir = temp(t, 'sui-w65-ino-reuse-');
  const file = suiSignerLockPath(OPERATOR, dir);
  const first = acquireSuiSignerLock({ address: OPERATOR, dir, pid: 8002, isAlive: () => false, now: () => NOW });
  assert.equal(first.ok, true);
  assert.equal(first.held(), true);
  writeFileSync(file, JSON.stringify({ pid: 8002, replaced: true })); // same inode, same pid, not our token
  assert.equal(first.held(), false, 'held() detects a same-inode replacement');
  assert.equal(first.release(), false, 'release() refuses to unlink it');
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).replaced, true);
});

test('zero-address treasury is rejected in live signer + verifySignablePtb; external armed signer enforces GLOBAL_HALT', async (t) => {
  const dir = temp(t, 'sui-b7-zero-halt-');
  const keypair = operatorKeypair();
  const base = {
    config: {
      ...loadSuiConfig({ SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: join(dir, 'state') }),
      treasury: '0x0',
    },
    rpc: { simulateTransactionData: async () => null, executeTransaction: async () => null, getTransactionEffects: async () => null },
    keypair,
    gasTelemetry: createSuiGasTelemetry({ now: () => NOW }),
    signerLockDir: join(dir, 'locks'),
    allowedPackages: [CETUS_PKG],
    haltFiles: [],
  };
  assert.throws(() => createLiveSuiSigner(base), /non-zero treasury/);
  assert.throws(() => createLiveSuiSigner({ ...base, config: { ...base.config, treasury: `0x${'00'.repeat(32)}` } }), /non-zero treasury/);
  assert.deepEqual(
    verifySignablePtb(encodePtb(buildDeepBookLstArbPtb(lstPlan())), { treasury: '0x0', allowedPackages: new Set([DEEPBOOK_PKG, CETUS_PKG, HAEDAL_PKG]) }).problems,
    ['ZERO_TREASURY_ADDRESS'],
  );

  // External callback signer (!liveSignerWired) armed in createSuiKeeper must still enforce GLOBAL_HALT.
  const paperDir = join(dir, 'state', 'paper');
  const stateDir = join(paperDir, 'sui_mev_bot');
  mkdirSync(stateDir, { recursive: true });
  writeFileSync(join(paperDir, 'GLOBAL_HALT'), 'fleet global halt');
  let extSigned = 0;
  const extKeeper = createSuiKeeper({
    config: loadSuiConfig({ SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir }),
    rpc: {
      sui_getChainIdentifier: async () => '35834a8a',
      sui_getLatestCheckpointSequenceNumber: async () => '900',
      sui_getCheckpoint: async () => ({ sequenceNumber: '900', timestampMs: String(NOW - 10) }),
      sui_getReferenceGasPrice: async () => '750',
      suix_getBalance: async () => ({ totalBalance: '6000000000', coinType: SUI }),
    },
    candidates: async () => [{ kind: 'lst', plan: lstPlan(), checkpoint: '900', oracleMs: NOW - 10 }],
    verifyTreasury: async () => true,
    signer: async () => { extSigned += 1; return { status: 'success' }; },
    now: () => NOW,
  });
  const halted = await extKeeper.tick();
  assert.equal(halted.reason, 'GLOBAL_HALT');
  assert.equal(extSigned, 0);
});

// =================================================================================================================
// 10. W68 safety + latency pass: dry-run balance changes reach the signer; producer pages are fetched concurrently
// =================================================================================================================

test('E2E armed: a dry run that cannot prove its balance changes is never signed (missing, truncated or malformed rows)', async (t) => {
  const cases = [
    ['missing', () => undefined],
    ['null', () => null],
    ['truncated', (_b64, honest) => ({ ...honest, pageInfo: { hasNextPage: true } })],
    ['malformed amount', (_b64, honest) => ({ ...honest, nodes: [{ ...honest.nodes[0], amount: '1e9' }] })],
    ['ownerless row', (_b64, honest) => ({ ...honest, nodes: [{ ...honest.nodes[0], owner: null }] })],
    ['bad coin type', (_b64, honest) => ({ ...honest, nodes: [{ ...honest.nodes[0], coinType: { repr: 'SUI' } }] })],
  ];
  for (const [label, simBalanceChanges] of cases) {
    const fx = cliFixture(t);
    const mock = makeChainMock({ stateDir: fx.stateDir, simBalanceChanges });
    const { report } = await runArmedOnce(fx, mock);
    assert.equal(report.reason, 'LIVE_SIMULATION_UNAVAILABLE', label);
    assert.equal(report.submitted, 0, label);
    assert.equal(mock.ops('ApexSimulateExactTransaction').length, CLI_GQL_URLS.length, label);
    assert.equal(mock.ops('ApexExecuteTransaction').length, 0, `${label}: nothing is signed or broadcast`);
    assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false, `${label}: no pre-send journal is left behind`);
  }
});

test('E2E armed: a dry run showing operator principal loss is refused through the real GraphQL client: 0 execute calls', async (t) => {
  const fx = cliFixture(t);
  // The dry run shows the operator losing 3 SUI of principal on top of gas (budget: 0.005 SUI).
  const drain = (_b64, honest) => ({ ...honest, nodes: [{ ...honest.nodes[0], amount: '-3000000000' }, ...honest.nodes.slice(1)] });
  const mock = makeChainMock({ stateDir: fx.stateDir, simBalanceChanges: drain });
  const transport = createSuiStreamingTransport({ urls: CLI_GQL_URLS, fetch: mock.fetch, now: () => NOW, simulationGasBudgetMist: 5_000_000n });
  const handedToSigner = [];
  const rpc = {
    ...transport,
    simulateTransactionData: async (b64) => {
      const sim = await transport.simulateTransactionData(b64);
      handedToSigner.push(sim.balanceChanges);
      return sim;
    },
  };
  const { report } = await runArmedOnce(fx, mock, { rpc });
  assert.equal(handedToSigner.length, 1);
  assert.deepEqual(handedToSigner[0], [
    { owner: OPERATOR, coinType: SUI_FULL, amount: '-3000000000' }, { owner: TREASURY, coinType: SUI_FULL, amount: '20000000' },
  ]);
  assert.equal(report.reason, 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS');
  assert.equal(report.submitted, 0);
  assert.equal(mock.ops('ApexExecuteTransaction').length, 0, 'a principal-losing transaction is never signed or broadcast');
  assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false);

  // The treasury receiving less than the on-chain floor in the profit asset is refused the same way.
  const fx2 = cliFixture(t);
  const short = (_b64, honest) => ({ ...honest, nodes: [honest.nodes[0], { ...honest.nodes[1], amount: '5999999' }] });
  const mock2 = makeChainMock({ stateDir: fx2.stateDir, simBalanceChanges: short });
  const low = await runArmedOnce(fx2, mock2);
  assert.equal(low.report.reason, 'LIVE_SIMULATION_TREASURY_DELTA_BELOW_FLOOR');
  assert.equal(mock2.ops('ApexExecuteTransaction').length, 0);
});

test('producer fetches its object pages concurrently and yields the same candidates as the two-route registry', async () => {
  const objects = chainObjects();
  const doc = registryDoc();
  // 4 extra routes x 8 gates x 4 distinct objects = 128 more ids: 3 pages of 50.
  let serial = 0x5000;
  const gateObject = () => ({ object: `0x${(serial += 1).toString(16).padStart(64, '0')}`, path: 'value' });
  for (let r = 0; r < 4; r += 1) {
    doc.routes.push({
      ...structuredClone(doc.routes[1]),
      id: `wide-gates-${r}`,
      gates: Array.from({ length: 8 }, () => ({ left: { num: gateObject(), den: gateObject() }, op: 'gt', right: { num: gateObject(), den: gateObject() } })),
    });
  }
  let inFlight = 0;
  let maxInFlight = 0;
  const pageSizes = [];
  const rpc = {
    multiGetObjects: async (ids) => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      pageSizes.push(ids.length);
      await new Promise((done) => setImmediate(done));
      inFlight -= 1;
      return ids.map((id) => {
        const raw = objects[id];
        if (!raw) return null;
        return {
          objectId: raw.address, version: String(raw.version), digest: raw.digest,
          owner: { kind: 'Shared', initialSharedVersion: String(raw.owner.initialSharedVersion) },
          type: raw.asMoveObject.contents.type.repr, json: raw.asMoveObject.contents.json,
        };
      });
    },
  };
  const producer = createSuiLiveCandidateProducer({ registry: validateSuiRouteRegistry(doc), operator: OPERATOR });
  const entries = await producer.produce({ rpc, checkpoint: 900n, checkpointMs: NOW - 10 });
  assert.deepEqual(pageSizes, [50, 50, 34]);
  assert.equal(maxInFlight, 3, 'all 3 pages are in flight together (one round trip, not three)');
  const baseline = await createSuiLiveCandidateProducer({ registry: validateSuiRouteRegistry(registryDoc()), operator: OPERATOR })
    .produce({ rpc, checkpoint: 900n, checkpointMs: NOW - 10 });
  assert.deepEqual(entries, baseline, 'same 3 candidates, same order');
  assert.deepEqual(producer.describe().skipped.map((s) => s.reason), Array(4).fill('GATE_FIELD_UNREADABLE'));
  // A failing page still fails the whole tick closed.
  let page = 0;
  const failing = { multiGetObjects: async (ids) => { if ((page += 1) === 2) throw new Error('page down'); return rpc.multiGetObjects(ids); } };
  await assert.rejects(producer.produce({ rpc: failing, checkpoint: 901n, checkpointMs: NOW - 10 }), /page down/);
});
