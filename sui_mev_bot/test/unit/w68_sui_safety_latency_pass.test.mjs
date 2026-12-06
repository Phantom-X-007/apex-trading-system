// Wave 68 (lane-b) safety + latency pass on the Sui PTB keeper. Fully offline: every RPC is a local mock.
//
//   1. The exact pre-sign dry run now returns `balanceChanges` (and fails closed without a complete list), so the
//      signer's treasury / operator cross-check has data on the real GraphQL transport.
//   2. BLAKE2b runs on uint32 pairs instead of BigInt: same digests, several times faster on the signing path.
//   3. `isqrt` seeds Newton from a float estimate: same exact floor, fewer BigInt divisions in the optimizer.
//   4. A configured gRPC endpoint without a stream client is reported as what it is: GraphQL polling.
import assert from 'node:assert/strict';
import { createHash, randomBytes } from 'node:crypto';
import test from 'node:test';

import { encodeTransactionData, toBase58 } from '../../sui_bcs_ptb.mjs';
import { blake2b, blake2b256, suiTransactionDigest } from '../../sui_ed25519_signer.mjs';
import { isqrt } from '../../sui_flashloan_optimizer.mjs';
import {
  MAX_BALANCE_CHANGES, createSuiStreamingTransport, makeSuiGraphqlClient, normalizeGraphqlBalanceChanges,
} from '../../sui_rpc.mjs';

const NOW = 1_796_266_000_000;
const addr = (byte) => `0x${byte.repeat(32)}`;
const OPERATOR = addr('0a');
const TREASURY = addr('b7');
const SUI_FULL = `0x${'0'.repeat(63)}2::sui::SUI`;
const gqlReply = (data) => ({ ok: true, json: async () => ({ data }) });

// -----------------------------------------------------------------------------------------------------------------
// 1. Dry-run balance changes
// -----------------------------------------------------------------------------------------------------------------

// Shape returned by graphql.mainnet.sui.io for `simulateTransaction { effects { balanceChanges { ... } } }`
// (read-only schema probe, 2026-12-06): owner is an Address, coinType a MoveType, amount a BigInt string.
const liveShape = (rows) => ({
  pageInfo: { hasNextPage: false },
  nodes: rows.map(([owner, coinType, amount]) => ({ owner: { address: owner }, coinType: { repr: coinType }, amount })),
});

test('normalizeGraphqlBalanceChanges: canonical owner / coin type / signed amount rows, frozen', () => {
  const rows = normalizeGraphqlBalanceChanges(liveShape([
    ['0x5', SUI_FULL, '-2977000'], [TREASURY.toUpperCase().replace('0X', '0x'), '0x2::sui::SUI', '1000'], [OPERATOR, `${addr('c0')}::usdc::USDC`, 0],
  ]));
  assert.deepEqual(rows, [
    { owner: `0x${'0'.repeat(63)}5`, coinType: SUI_FULL, amount: '-2977000' },
    { owner: TREASURY, coinType: '0x2::sui::SUI', amount: '1000' },
    { owner: OPERATOR, coinType: `${addr('c0')}::usdc::USDC`, amount: '0' },
  ]);
  assert.ok(Object.isFrozen(rows) && Object.isFrozen(rows[0]));
  assert.deepEqual(normalizeGraphqlBalanceChanges(liveShape([])), []);
});

test('normalizeGraphqlBalanceChanges fails closed on a missing, truncated, oversized or malformed list', () => {
  const ok = [OPERATOR, SUI_FULL, '-1'];
  const refuse = (raw, pattern = /balance change/) => assert.throws(() => normalizeGraphqlBalanceChanges(raw), pattern);
  for (const raw of [undefined, null, [], 'x', {}, { nodes: [] }, { pageInfo: { hasNextPage: false } }]) refuse(raw, /missing or truncated/);
  refuse({ ...liveShape([ok]), pageInfo: { hasNextPage: true } }, /missing or truncated/);
  refuse({ ...liveShape([ok]), pageInfo: {} }, /missing or truncated/);
  refuse(liveShape(Array(MAX_BALANCE_CHANGES + 1).fill(ok)), /missing or truncated/);
  for (const amount of ['1.5', '1e9', '', ' 5', '+5', '--5', '0x10', 2 ** 60, 1.5, null, undefined, 10n, '9'.repeat(41)]) {
    refuse(liveShape([[OPERATOR, SUI_FULL, amount]]));
  }
  for (const coinType of ['SUI', '', '0x2::sui', 'u64<', null, 7, { repr: SUI_FULL }]) refuse(liveShape([[OPERATOR, coinType, '1']]));
  for (const owner of ['', 'operator', '0x', `0x${'a'.repeat(65)}`, null, 5]) refuse(liveShape([[owner, SUI_FULL, '1']]));
  refuse({ pageInfo: { hasNextPage: false }, nodes: [null] });
  refuse({ pageInfo: { hasNextPage: false }, nodes: [{ owner: null, coinType: { repr: SUI_FULL }, amount: '1' }] });
});

function exactSimulationFixture({ status = 'SUCCESS', balanceChanges } = {}) {
  const tx = encodeTransactionData({
    ptb: {
      inputs: [{ kind: 'pure', type: 'u64', value: '1000' }, { kind: 'pure', type: 'address', value: TREASURY }],
      commands: [
        { kind: 'MoveCall', target: `${addr('c1')}::arb::run`, typeArgs: [], args: [{ input: 0 }] },
        { kind: 'TransferObjects', objects: [{ result: 0 }], address: { input: 1 } },
      ],
    },
    sender: OPERATOR,
    gasData: { payment: [{ objectId: addr('c3'), version: '700', digest: toBase58(Buffer.alloc(32, 3)) }], price: '750', budget: '5000000' },
    expiration: { epoch: '700' },
  });
  const seen = [];
  const effects = {
    digest: suiTransactionDigest(tx),
    status,
    executionError: status === 'SUCCESS' ? null : { message: 'MoveAbort in arb::run' },
    checkpoint: null,
    gasEffects: { gasObject: null, gasSummary: { computationCost: 1000, storageCost: 2000, storageRebate: 500, nonRefundableStorageFee: 0 } },
    objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
    ...(balanceChanges === undefined ? {} : { balanceChanges }),
  };
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    seen.push(body);
    const op = /^(?:query|mutation)\s+(\w+)/.exec(body.query)[1];
    if (op === 'ApexChainId') return gqlReply({ chainIdentifier: '35834a8a' });
    if (op === 'ApexSimulateExactTransaction') return gqlReply({ simulateTransaction: { effects, outputs: [] } });
    if (op === 'ApexTransactionEffects') return gqlReply({ transactionEffects: effects });
    return { ok: false, json: async () => ({}) };
  };
  return { tx, seen, client: makeSuiGraphqlClient('https://sui-gql.test/graphql', { fetch }) };
}

test('GraphQL exact dry run selects balanceChanges, hands them to the signer and refuses a reply without them', async () => {
  const honest = liveShape([[OPERATOR, SUI_FULL, '-2500'], [TREASURY, SUI_FULL, '20000000']]);
  const fx = exactSimulationFixture({ balanceChanges: honest });
  const sim = await fx.client.simulateTransactionData(fx.tx.toString('base64'));
  assert.equal(sim.executed.status, 'success');
  assert.deepEqual(sim.balanceChanges, [
    { owner: OPERATOR, coinType: SUI_FULL, amount: '-2500' }, { owner: TREASURY, coinType: SUI_FULL, amount: '20000000' },
  ]);
  const query = fx.seen.find((body) => body.query.includes('ApexSimulateExactTransaction')).query;
  assert.match(query, /balanceChanges\(first: 50\)\s*\{\s*pageInfo\s*\{\s*hasNextPage\s*\}\s*nodes\s*\{\s*owner\s*\{\s*address\s*\}\s*coinType\s*\{\s*repr\s*\}\s*amount\s*\}\s*\}/);
  // Lookups share the effects selection but never pay for balance changes.
  await fx.client.getTransactionEffects(sim.executed.digest);
  assert.ok(!fx.seen.find((body) => body.query.includes('ApexTransactionEffects')).query.includes('balanceChanges'));

  for (const balanceChanges of [undefined, null, { ...honest, pageInfo: { hasNextPage: true } }, liveShape([[OPERATOR, SUI_FULL, '1e3']])]) {
    const bad = exactSimulationFixture({ balanceChanges });
    await assert.rejects(bad.client.simulateTransactionData(bad.tx.toString('base64')), /simulateExact failed|balance change/);
  }

  // A failed dry run is refused by the signer on its status; it needs no balance changes to say so.
  const failed = exactSimulationFixture({ status: 'FAILURE' });
  const failedSim = await failed.client.simulateTransactionData(failed.tx.toString('base64'));
  assert.equal(failedSim.executed.status, 'failure');
  assert.equal(failedSim.balanceChanges, null);
});

// -----------------------------------------------------------------------------------------------------------------
// 2. BLAKE2b
// -----------------------------------------------------------------------------------------------------------------

/** The previous BigInt implementation, kept here as the differential reference and the speed baseline. */
function referenceBlake2b(input, outLen = 64) {
  const IV = [
    0x6a09e667f3bcc908n, 0xbb67ae8584caa73bn, 0x3c6ef372fe94f82bn, 0xa54ff53a5f1d36f1n,
    0x510e527fade682d1n, 0x9b05688c2b3e6c1fn, 0x1f83d9abfb41bd6bn, 0x5be0cd19137e2179n,
  ];
  const SIGMA = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15], [14, 10, 4, 8, 9, 15, 13, 6, 1, 12, 0, 2, 11, 7, 5, 3],
    [11, 8, 12, 0, 5, 2, 15, 13, 10, 14, 3, 6, 7, 1, 9, 4], [7, 9, 3, 1, 13, 12, 11, 14, 2, 6, 5, 10, 4, 0, 15, 8],
    [9, 0, 5, 7, 2, 4, 10, 15, 14, 1, 11, 12, 6, 8, 3, 13], [2, 12, 6, 10, 0, 11, 8, 3, 4, 13, 7, 5, 15, 14, 1, 9],
    [12, 5, 1, 15, 14, 13, 4, 10, 0, 7, 6, 3, 9, 2, 8, 11], [13, 11, 7, 14, 12, 1, 3, 9, 5, 0, 15, 4, 8, 6, 2, 10],
    [6, 15, 14, 9, 11, 3, 0, 8, 12, 2, 13, 7, 1, 4, 10, 5], [10, 2, 8, 4, 7, 6, 1, 5, 15, 11, 9, 14, 3, 12, 13, 0],
  ];
  const rotr = (x, n) => (x >> n) | (x << (64n - n));
  const h = BigUint64Array.from(IV);
  h[0] ^= 0x01010000n ^ BigInt(outLen);
  const compress = (block, t, last) => {
    const v = new BigUint64Array(16);
    const m = new BigUint64Array(16);
    const view = new DataView(block.buffer, block.byteOffset, 128);
    for (let i = 0; i < 16; i += 1) m[i] = view.getBigUint64(i * 8, true);
    for (let i = 0; i < 8; i += 1) { v[i] = h[i]; v[i + 8] = IV[i]; }
    v[12] ^= t;
    if (last) v[14] = ~v[14];
    const mix = (a, b, c, d, x, y) => {
      v[a] = v[a] + v[b] + x; v[d] = rotr(v[d] ^ v[a], 32n);
      v[c] = v[c] + v[d]; v[b] = rotr(v[b] ^ v[c], 24n);
      v[a] = v[a] + v[b] + y; v[d] = rotr(v[d] ^ v[a], 16n);
      v[c] = v[c] + v[d]; v[b] = rotr(v[b] ^ v[c], 63n);
    };
    for (let round = 0; round < 12; round += 1) {
      const s = SIGMA[round % 10];
      mix(0, 4, 8, 12, m[s[0]], m[s[1]]); mix(1, 5, 9, 13, m[s[2]], m[s[3]]);
      mix(2, 6, 10, 14, m[s[4]], m[s[5]]); mix(3, 7, 11, 15, m[s[6]], m[s[7]]);
      mix(0, 5, 10, 15, m[s[8]], m[s[9]]); mix(1, 6, 11, 12, m[s[10]], m[s[11]]);
      mix(2, 7, 8, 13, m[s[12]], m[s[13]]); mix(3, 4, 9, 14, m[s[14]], m[s[15]]);
    }
    for (let i = 0; i < 8; i += 1) h[i] ^= v[i] ^ v[i + 8];
  };
  const block = new Uint8Array(128);
  let offset = 0;
  while (input.length - offset > 128) {
    block.set(input.subarray(offset, offset + 128));
    offset += 128;
    compress(block, BigInt(offset), false);
  }
  block.fill(0);
  block.set(input.subarray(offset));
  compress(block, BigInt(input.length), true);
  const out = Buffer.alloc(64);
  for (let i = 0; i < 8; i += 1) out.writeBigUInt64LE(h[i], i * 8);
  return out.subarray(0, outLen);
}

test('BLAKE2b (uint32 pairs) matches RFC 7693, Python hashlib vectors and the BigInt reference on every block boundary', () => {
  // RFC 7693 Appendix A and `hashlib.blake2b(..., digest_size=N)`.
  assert.equal(blake2b(Buffer.from('abc')).toString('hex'),
    'ba80a53f981c4d0d6a2797b69f12f6e94c212f14685ac4b74b12bb6fdbffa2d17d87c5392aab792dc252d5de4533cc9518d38aa8dbf1925ab92386edd4009923');
  assert.equal(blake2b256(Buffer.alloc(0)).toString('hex'), '0e5751c026e543b2e8ab2eb06099daa1d1e5df47778f7787faab45cdf12fe3a8');
  assert.equal(blake2b256(Buffer.from('abc')).toString('hex'), 'bddd813c634239723171ef3fee98579b94964e3bb1cb3e427262c8c068d52319');
  assert.equal(blake2b256(Buffer.concat([Buffer.from(Array.from({ length: 256 }, (_, i) => i)), Buffer.alloc(44)])).toString('hex'),
    'adf78a76439412a1dedf8ca18cf00d4c6506b6e89b674e73ef7237336fcadc36');
  assert.equal(blake2b(Buffer.alloc(129, 0x5a), 20).toString('hex'), '3f2a74cd7078ac6e36200c7f6fa839eab4b8c562');
  // Deterministic pseudo-random inputs: every length 0..520 (4 block boundaries) and all-ones blocks (carry chains).
  let seed = createHash('sha256').update('apex-sui-blake2b').digest();
  for (let length = 0; length <= 520; length += 1) {
    seed = createHash('sha256').update(seed).digest();
    const data = Buffer.alloc(length);
    for (let i = 0; i < length; i += 1) data[i] = seed[i % 32] ^ (i * 131);
    for (const outLen of [1, 32, 64]) assert.ok(blake2b(data, outLen).equals(referenceBlake2b(data, outLen)), `length ${length}, digest ${outLen}`);
  }
  for (const length of [128, 255, 256, 257, 4096, 131_072]) {
    const ones = Buffer.alloc(length, 0xff);
    assert.ok(blake2b256(ones).equals(referenceBlake2b(ones, 32)), `0xff x ${length}`);
  }
  // A Uint8Array view with a byte offset hashes its own bytes, and the input is never modified.
  const backing = randomBytes(600);
  const view = new Uint8Array(backing.buffer, backing.byteOffset + 7, 300);
  const before = Buffer.from(backing);
  assert.ok(blake2b256(view).equals(referenceBlake2b(Buffer.from(view), 32)));
  assert.ok(backing.equals(before));
  assert.throws(() => blake2b(Buffer.alloc(1), 65), /digest length/);
});

/** Best-of-N wall time of `fn` (ms): the minimum is the least noisy estimate on a busy machine. */
function bestOf(fn, rounds = 9) {
  let best = Infinity;
  for (let i = 0; i < rounds; i += 1) {
    const start = process.hrtime.bigint();
    fn();
    best = Math.min(best, Number(process.hrtime.bigint() - start) / 1e6);
  }
  return best;
}

test('BLAKE2b latency ratchet: at least 4x faster than the BigInt implementation on a 2 KiB TransactionData', (t) => {
  const tx = randomBytes(2048);
  const run = (hash) => () => { for (let i = 0; i < 40; i += 1) hash(tx, 32); };
  run(blake2b)();
  run(referenceBlake2b)(); // warm both before timing
  const fast = bestOf(run(blake2b));
  const slow = bestOf(run(referenceBlake2b));
  t.diagnostic(`2 KiB digest: BigInt ${(slow / 40 * 1000).toFixed(1)} us, uint32 ${(fast / 40 * 1000).toFixed(1)} us (${(slow / fast).toFixed(1)}x)`);
  assert.ok(slow / fast >= 4, `expected >= 4x, measured ${(slow / fast).toFixed(2)}x`);
});

// -----------------------------------------------------------------------------------------------------------------
// 3. isqrt
// -----------------------------------------------------------------------------------------------------------------

test('isqrt returns the exact floor root across the float-seeded and the wide (>= 2^1000) paths', () => {
  const exact = (n) => {
    const r = isqrt(n);
    assert.ok(r * r <= n && (r + 1n) * (r + 1n) > n, `isqrt(${n})`);
  };
  for (let n = 0n; n < 3000n; n += 1n) exact(n);
  let seed = createHash('sha256').update('apex-sui-isqrt').digest();
  for (let bits = 2; bits <= 1100; bits += 7) {
    seed = createHash('sha256').update(seed).digest();
    const wide = BigInt(`0x${Buffer.concat(Array.from({ length: 5 }, (_, i) => createHash('sha256').update(seed).update(String(i)).digest())).toString('hex')}`);
    const n = (wide & ((1n << BigInt(bits)) - 1n)) | (1n << BigInt(bits - 1));
    const r = isqrt(n);
    for (const probe of [n, r * r, r * r - 1n, r * r + 1n, (r + 1n) * (r + 1n) - 1n, (1n << BigInt(bits)) - 1n, 1n << BigInt(bits)]) exact(probe);
  }
  // Roots at the edges of float precision, where a rounded-down seed would return a wrong answer.
  for (const root of [(1n << 26n) + 1n, (1n << 53n) - 1n, (1n << 53n) + 1n, (1n << 64n) - 1n, (1n << 100n) + 1n, (1n << 499n) + 12345n]) {
    assert.equal(isqrt(root * root), root);
    assert.equal(isqrt(root * root - 1n), root - 1n);
    assert.equal(isqrt(root * root + 2n * root), root);
  }
  assert.throws(() => isqrt(-1n), /isqrt/);
  assert.throws(() => isqrt(4), /isqrt/);
});

// -----------------------------------------------------------------------------------------------------------------
// 4. gRPC endpoint without a stream client
// -----------------------------------------------------------------------------------------------------------------

function pollingFixture() {
  const urls = [];
  const fetch = async (url, init) => {
    urls.push(String(url));
    const op = /^(?:query|mutation)\s+(\w+)/.exec(JSON.parse(init.body).query)[1];
    if (op === 'ApexChainId') return gqlReply({ chainIdentifier: '35834a8a' });
    if (op === 'ApexCheckpointHeader') {
      return gqlReply({ checkpoint: { sequenceNumber: 900, timestamp: new Date(NOW - 10).toISOString(), digest: 'D', epoch: { epochId: 700, referenceGasPrice: '750' } } });
    }
    return { ok: false, json: async () => ({}) };
  };
  return { urls, fetch };
}

test('a gRPC endpoint with no stream client is reported as GraphQL polling, never as a gRPC stream', async () => {
  const fx = pollingFixture();
  const transport = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'], grpcEndpoint: 'grpcs://private-sui-grpc.test:443', fetch: fx.fetch, now: () => NOW,
  });
  assert.equal(transport.transportKind, 'graphql');
  const pushed = [];
  transport.onCheckpoint((header) => pushed.push(header));
  await transport.startStream();
  for (let i = 0; i < 50 && pushed.length === 0; i += 1) await new Promise((done) => setImmediate(done));
  await transport.stopStream();
  assert.equal(pushed.length, 1);
  assert.equal(pushed[0].source, 'graphql_poll');
  assert.ok(fx.urls.length >= 2 && fx.urls.every((url) => url === 'https://sui-gql.test/graphql'), 'the gRPC host is never contacted');
  const telemetry = transport.getTelemetry();
  assert.equal(telemetry.transportMode, 'graphql_primary');
  assert.equal(telemetry.grpcStreamClient, 'NOT_BUNDLED_POLLING_ONLY');
  assert.equal(telemetry.grpcEndpoint, 'grpcs://private-sui-grpc.test:443');

  // With an injected stream client the gRPC labels are true and kept.
  let emit = null;
  const streaming = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'], grpcEndpoint: 'grpcs://private-sui-grpc.test:443', fetch: pollingFixture().fetch, now: () => NOW,
    streamFactory: ({ onCheckpoint }) => { emit = onCheckpoint; return { close() {} }; },
  });
  assert.equal(streaming.transportKind, 'grpc_stream');
  await streaming.startStream();
  await new Promise((done) => setImmediate(done));
  assert.equal(emit({ sequenceNumber: '901', timestampMs: String(NOW - 5) }).source, 'grpc_stream');
  assert.equal(streaming.getTelemetry().transportMode, 'grpc_stream+graphql_hybrid');
  assert.equal(streaming.getTelemetry().grpcStreamClient, 'INJECTED');
  await streaming.stopStream();
  // No gRPC endpoint at all: nothing to report.
  assert.equal(createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: pollingFixture().fetch }).getTelemetry().grpcStreamClient, null);
});

// -----------------------------------------------------------------------------------------------------------------
// 5. Gas-coin pool: object ids are compared in canonical form
// -----------------------------------------------------------------------------------------------------------------

test('gas pool: a case or short-form alias of an owned / shared object or pool gas coin never takes a second lease', async () => {
  const { SuiGasCoinPoolN16 } = await import('../../gas_coin_pool_n16.mjs');
  const env = { SUI_MEV_LIVE_ARMED: '0' };
  const upper = (id) => `0x${id.slice(2).toUpperCase()}`;
  const coins = ['c1', 'c2', 'c3', 'c4'].map((b) => ({ coinId: addr(b), version: 10n, digest: 'D', balanceMist: 2_000_000_000n }));
  const pool = new SuiGasCoinPoolN16({ coins, env });
  const reserve = (ptbId, extra) => pool.reservePtb({ ptbId, requiredGasBudgetMist: 50_000_000n, env, ...extra });
  const OWNED = `0x${'0'.repeat(60)}abcd`;

  assert.equal(reserve('a', { ownedObjects: [[OWNED, 7n]] }).reserved, true);
  for (const alias of [upper(OWNED), '0xabcd', '0xABCD', ` ${OWNED} `]) {
    const again = reserve(`alias-${alias.trim().length}-${alias.trim().slice(-4)}`, { ownedObjects: [{ objectId: alias, version: 7n }] });
    assert.equal(again.reserved, false, `owned alias ${alias}`);
    assert.deepEqual(again.reasons, ['SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT']);
  }
  // A pool gas coin can never be handed in as a PTB input under another spelling.
  const coinAlias = reserve('coin-alias', { ownedObjects: [[upper(addr('c3')), 10n]] });
  assert.deepEqual([coinAlias.reserved, coinAlias.reasons], [false, ['SUI_GAS_COIN_MANUAL_OWNED_CONFLICT']]);
  // Shared mutable contention sees through aliases too.
  const SHARED = `0x${'0'.repeat(62)}6f`;
  assert.equal(reserve('s1', { sharedObjects: [[SHARED, 5n, true]] }).reserved, true);
  const contended = reserve('s2', { sharedObjects: [['0x6F', 5n, true]] });
  assert.deepEqual([contended.reserved, contended.reasons], [false, ['SUI_SHARED_OBJECT_MUTABLE_CONTENTION']]);
  assert.equal(pool.activeLeaseCount(), 2, 'only the 2 legitimate leases exist');

  // Settlement reads the new owned version from effects whatever spelling they use, and the old version is then stale.
  const released = pool.releasePtb({
    ptbId: 'a', gasSpentMist: 1_000n, settled: true, env,
    effects: { mutated: [{ reference: { objectId: '0xABCD', version: '9', digest: 'D9' } }] },
  });
  assert.equal(released.released, true);
  assert.equal(pool.poolStatus().quarantinedOwnedObjects, 0, 'the owned object was found in the effects');
  assert.deepEqual(reserve('stale', { ownedObjects: [[upper(OWNED), 7n]] }).reasons, ['SUI_OWNED_OBJECT_STALE_VERSION']);
  // A non-hex fixture label is refused by a pool of real coins (PR #739 follow-up) and still works in an offline fixture.
  assert.deepEqual(reserve('fixture', { ownedObjects: [['sui_owned_vault_1', 3n]] }).reasons, ['SUI_OBJECT_ID_SPELLING_REFUSED']);
  const fixture = new SuiGasCoinPoolN16({ offlineFixture: true, env });
  assert.equal(fixture.reservePtb({ ptbId: 'fixture', requiredGasBudgetMist: 50_000_000n, ownedObjects: [['sui_owned_vault_1', 3n]], env }).reserved, true);
});
