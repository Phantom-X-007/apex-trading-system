// Wave 68 (lane-b) follow-up to PR #739: the four P2 findings of the cross-vendor review of dd3b9e4c. Fully offline.
//
//   F1  A candidate that makes `reservePtb` throw no longer strands the leases of earlier candidates: every dry-run
//       lease is released in a `finally`, the bad candidate is skipped with a reason code, the others are evaluated.
//   F2  A pool loaded from chain accepts only strict object ids (coins, owned and shared objects); the JSON-RPC coin
//       listing is validated like the GraphQL one; a `0x` string that is not `0x` + 1..64 hex is never a label.
//   F3  An exact dry run prefers the GraphQL endpoint that last answered, never JSON-RPC, and re-probes a demoted one.
//   F4  One JSON-RPC reply (and the caller's hint) must name one digest.
//
// The keeper, pool, clients and transport are the real ones; only `fetch` / the RPC object are local stubs.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { SuiGasCoinPoolN16 } from '../../gas_coin_pool_n16.mjs';
import { toBase58 } from '../../sui_bcs_ptb.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import { createSuiStreamingTransport, makeSuiRpc, normalizeJsonRpcEffects } from '../../sui_rpc.mjs';

const NOW = 1_800_000_000_000;
const CHAIN = '35834a8a';
const ENV = { SUI_MEV_LIVE_ARMED: '0' };
const SUI = '0x2::sui::SUI';
const LST = '0x9::lst::LST';
const addr = (byte) => `0x${byte.repeat(32)}`;
const OPERATOR = addr('1a');
const TREASURY = addr('2b');
const FLASH_POOL = addr('f1');
const OTHER_POOL = addr('f2');
const THIRD_POOL = addr('f3');
const digestOf = (byte) => toBase58(Buffer.alloc(32, byte));
const gasCoins = (count) => Array.from({ length: count }, (_, i) => ({
  coinId: addr((0xc0 + i).toString(16)), version: 700n + BigInt(i), digest: digestOf(i + 1), balanceMist: 2_000_000_000n,
}));
const refusal = (code) => (err) => err?.name === 'SuiGasPoolError' && err.code === code;

function tempDir(t) {
  const dir = mkdtempSync(join(tmpdir(), 'w68-sui-followup-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// ----- keeper fixture: three profitable LST routes, each on its own flash pool ------------------------------------

const stage = (name, inputType, outputType) => ({ inputType, outputType, calls: [{ target: `0x14::protocol::${name}`, args: ['$coin'] }] });
const candidate = (id, pool, extra = {}) => ({
  kind: 'lst',
  id,
  checkpoint: '42',
  oracleMs: NOW,
  valuation: { numerator: '1', denominator: '1' },
  plan: {
    flash: { packageId: '0x5', pool: { objectId: pool, initialSharedVersion: '2', mutable: true }, baseType: SUI, quoteType: '0x8::usdc::USDC', side: 'base', amount: '10000' },
    minProfitUnits: '55000000',
    protocol: 'spring_sui',
    dex: 'cetus',
    direction: 'discount',
    conversion: stage('unstake', LST, SUI),
    swap: stage('swap', SUI, LST),
  },
  sharedObjects: [[pool, 2n, true]],
  ...extra,
});

function keeperRpc() {
  const profit = Buffer.alloc(8);
  profit.writeBigUInt64LE(60_000_000n);
  return {
    transportKind: 'graphql',
    sui_getChainIdentifier: async () => CHAIN,
    fetchTickSnapshot: async ({ owner }) => ({
      checkpoint: { sequenceNumber: '42', timestampMs: String(NOW), epoch: '9', referenceGasPrice: '100' },
      balance: owner ? { totalBalance: '32000000000', coinType: SUI } : null,
      checkpointRtts: 1, balanceRtts: 0, bundledRtts: 1, source: 'graphql_poll',
    }),
    sui_getReferenceGasPrice: async () => '100',
    suix_getBalance: async () => ({ totalBalance: '32000000000', coinType: SUI }),
    simulateTransaction: async () => ({
      effects: { status: { status: 'success' }, gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' } },
      results: Array.from({ length: 12 }, () => ({ returnValues: [[Array.from(profit), 'u64']] })),
    }),
  };
}

function keeper(t, { candidates, gasPool, env = {}, ...rest }) {
  const stateDir = tempDir(t);
  return createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000', SUI_MEV_MIN_NET_PROFIT_MIST: '1', ...env,
    }),
    rpc: keeperRpc(),
    candidates: async () => candidates,
    gasPool,
    haltFiles: [join(stateDir, 'HALT')],
    now: () => NOW,
    ...rest,
  });
}

const poolIsFree = (pool, coins) => {
  const status = pool.poolStatus();
  assert.deepEqual([pool.activeLeaseCount(), status.availableGasCoins], [0, coins], 'no gas coin is still leased');
  for (const id of [FLASH_POOL, OTHER_POOL, THIRD_POOL]) {
    const probe = pool.reservePtb({ ptbId: `probe-${id}`, requiredGasBudgetMist: 1_000_000n, sharedObjects: [[id, 2n, true]], env: ENV });
    assert.equal(probe.reserved, true, `no lock is left on ${id}: ${probe.reasons}`);
    pool.releasePtb({ ptbId: `probe-${id}`, gasSpentMist: 0n, settled: false, env: ENV });
  }
};

// =================================================================================================================
// F1  Dry-run leases are released on every exit path
// =================================================================================================================

for (const optimizer of ['0', '1']) {
  test(`F1 dry run (optimizer=${optimizer}): a poisoned candidate between two healthy ones strands no lease and no lock`, async (t) => {
    const pool = new SuiGasCoinPoolN16({ coins: gasCoins(3), env: ENV });
    // Reviewer case: candidate 1 carries a malformed owned-object version '0'.
    const candidates = [
      candidate('healthy_0', FLASH_POOL),
      candidate('poisoned_1', OTHER_POOL, { ownedObjects: [[addr('0b'), '0']] }),
      candidate('healthy_2', THIRD_POOL),
    ];
    const k = keeper(t, { candidates, gasPool: pool, env: { SUI_MEV_OPTIMIZER_ENABLED: optimizer } });

    for (const scan of [1, 2]) {
      // dd3b9e4c: scan 1 ended SCAN_FAILED_CLOSED holding candidate 0's coin and its flash-pool lock (leases 0 -> 1,
      // coins 3 -> 2), and scan 2 was refused SUI_SHARED_OBJECT_MUTABLE_CONTENTION on the same pool.
      const report = await k.tick();
      assert.equal(report.reason, 'SCAN_COMPLETE', `scan ${scan}`);
      assert.equal(report.profitable, 2, 'both healthy candidates are evaluated');
      assert.equal(report.gasPoolLeases.length, 2);
      assert.deepEqual(report.gasPoolRejected, ['SUI_CANDIDATE_OBJECTS_MALFORMED'], 'the poisoned one is skipped with a reason code');
      assert.equal(report.rejected, 1);
      assert.equal(report.submitted, 0);
      poolIsFree(pool, 3);
    }
  });

  test(`F1 dry run (optimizer=${optimizer}): a reservation that throws is one skipped candidate; a scan that throws mid-loop releases in finally`, async (t) => {
    const pool = new SuiGasCoinPoolN16({ coins: gasCoins(3), env: ENV });
    const real = { reservePtb: pool.reservePtb.bind(pool), poolStatus: pool.poolStatus.bind(pool) };
    const candidates = [candidate('a', FLASH_POOL), candidate('b', OTHER_POOL), candidate('c', THIRD_POOL)];
    const k = keeper(t, { candidates, gasPool: pool, env: { SUI_MEV_OPTIMIZER_ENABLED: optimizer } });

    // Any throw out of the reservation of the second candidate (not only a malformed object list).
    let calls = 0;
    pool.reservePtb = (opts) => {
      calls += 1;
      if (calls === 2) throw new Error('unexpected pool fault');
      return real.reservePtb(opts);
    };
    const skipped = await k.tick();
    assert.deepEqual([skipped.reason, skipped.profitable, skipped.rejected], ['SCAN_COMPLETE', 2, 1]);
    assert.deepEqual(skipped.gasPoolRejected, ['GAS_POOL_RESERVE_FAILED']);
    pool.reservePtb = real.reservePtb;
    poolIsFree(pool, 3);

    // The scan itself dies while candidate 0's lease is held: it fails closed, and the lease is still released.
    let leasesHeldAtFault = -1;
    pool.reservePtb = (opts) => (opts.ptbId.startsWith('probe') || pool.activeLeaseCount() === 0
      ? real.reservePtb(opts)
      : { reserved: false, reasons: ['SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED'] });
    pool.poolStatus = () => {
      leasesHeldAtFault = pool.activeLeaseCount();
      pool.poolStatus = real.poolStatus;
      throw new Error('status fault');
    };
    const failed = await k.tick();
    assert.equal(failed.reason, 'SCAN_FAILED_CLOSED');
    assert.equal(leasesHeldAtFault, 1, 'the fault hit while a dry-run lease was held');
    pool.reservePtb = real.reservePtb;
    poolIsFree(pool, 3);
    assert.deepEqual([(await k.tick()).reason, pool.activeLeaseCount()], ['SCAN_COMPLETE', 0], 'the next scan on the same pools works');
  });
}

test('F1 the pool rejects malformed candidate objects without throwing and without touching its state', () => {
  const pool = new SuiGasCoinPoolN16({ coins: gasCoins(2), env: ENV });
  const held = pool.reservePtb({ ptbId: 'held', requiredGasBudgetMist: 1_000_000n, sharedObjects: [[FLASH_POOL, 2n, true]], env: ENV });
  assert.equal(held.reserved, true);
  for (const objects of [
    { ownedObjects: [[addr('0b'), '0']] }, { ownedObjects: [[addr('0b'), 0n]] }, { ownedObjects: [[addr('0b'), '1e3']] },
    { ownedObjects: [[addr('0b'), 1n], [addr('0b'), 2n]] }, { ownedObjects: 'not-a-list' }, { ownedObjects: [7] },
    { sharedObjects: [[OTHER_POOL, 0n, true]] }, { sharedObjects: [[OTHER_POOL, 1n, 'yes']] }, { sharedObjects: {} },
  ]) {
    const rejected = pool.reservePtb({ ptbId: 'bad', requiredGasBudgetMist: 1_000_000n, env: ENV, ...objects });
    assert.deepEqual([rejected.reserved, rejected.failClosed, rejected.reasons, rejected.leasedGasCoinId],
      [false, true, ['SUI_CANDIDATE_OBJECTS_MALFORMED'], null], JSON.stringify(objects, (_k, v) => (typeof v === 'bigint' ? `${v}n` : v)));
  }
  assert.deepEqual([pool.activeLeaseCount(), pool.poolStatus().availableGasCoins], [1, 1]);
  // The caller's own arguments are still a programming error, not a candidate verdict.
  assert.throws(() => pool.reservePtb({ ptbId: 'bad', requiredGasBudgetMist: 0n, env: ENV }), refusal('INVALID_MIST'));
});

test('F1 armed wave: a poisoned lane is refused by its own lease, its two siblings submit exactly once each', async (t) => {
  const pool = new SuiGasCoinPoolN16({ coins: gasCoins(4), env: ENV });
  const candidates = [
    candidate('lane_a', FLASH_POOL),
    candidate('lane_poisoned', OTHER_POOL, { ownedObjects: [[addr('0b'), '0']] }),
    candidate('lane_c', THIRD_POOL),
  ];
  const signed = [];
  const k = keeper(t, {
    candidates,
    gasPool: pool,
    env: { SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPTIMIZER_ENABLED: '1', SUI_MEV_MAX_PARALLEL_LANES: '16' },
    verifyTreasury: async () => true,
    signer: async (request) => {
      signed.push(request.gasPayment.coinId);
      await new Promise((done) => setTimeout(done, 5));
      return { status: 'success', digest: digestOf(0x30 + signed.length), gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' } };
    },
  });
  const report = await k.tick();
  // dd3b9e4c: the poisoned lane threw out of the wave, the tick ended SCAN_FAILED_CLOSED with its siblings still in flight.
  assert.equal(report.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(report.submitted, 2);
  assert.equal(new Set(signed).size, 2, 'two lanes, two distinct gas coins, one submission each');
  // #745 review P2: the poisoned candidate is now refused by the pool's rule before scheduling (no lane, no lease).
  assert.equal(report.waveDispatches.find((d) => d.id === 'lane_poisoned'), undefined, 'the poisoned candidate gets no lane');
  assert.deepEqual(report.candidateObjectRejections.map((r) => [r.id, r.reason]), [['lane_poisoned', 'SUI_CANDIDATE_OBJECTS_MALFORMED']]);
  assert.deepEqual(report.gasPoolRejected, ['SUI_CANDIDATE_OBJECTS_MALFORMED']);
  assert.equal(pool.activeLeaseCount(), 0);
});

// =================================================================================================================
// F2  Strict object ids from chain, labels only in an explicit offline fixture
// =================================================================================================================

const RPC_URL = 'https://sui-fullnode.test';
const GQL_A = 'https://sui-gql-a.test/graphql';
const GQL_B = 'https://sui-gql-b.test/graphql';
const coinRow = (coinObjectId, extra = {}) => ({ coinType: SUI, coinObjectId, version: '5', digest: digestOf(3), balance: '2000000000', ...extra });
const reply = (body) => ({ ok: true, json: async () => body });

/** A JSON-RPC fullnode: answers the chain id itself, everything else through `handlers[method]`. */
function jsonRpcFetch(handlers) {
  return async (_url, init) => {
    const body = JSON.parse(init.body);
    if (body.method === 'sui_getChainIdentifier') return reply({ jsonrpc: '2.0', id: body.id, result: CHAIN });
    if (!handlers[body.method]) return { ok: false, json: async () => ({}) };
    return reply({ jsonrpc: '2.0', id: body.id, result: handlers[body.method](body.params) });
  };
}

test('F2 the JSON-RPC coin listing is validated like the GraphQL one: no chain pool is built from a malformed row', async () => {
  const listing = (rows) => ({ data: rows, hasNextPage: false, nextCursor: null });
  const client = (rows) => makeSuiRpc(RPC_URL, { fetch: jsonRpcFetch({ suix_getCoins: () => listing(rows) }) });
  const handRolled = (rows) => ({ suix_getCoins: async () => listing(rows) });
  const good = coinRow(addr('c1'));

  // Reviewer cases first: dd3b9e4c loaded both into a live `source: "CHAIN"` pool, inflating its balance.
  const badIds = [`0x${'a'.repeat(65)}`, 'not_a_sui_id', '0x', '0xzzzz', `0X${'a'.repeat(64)}`, 'a'.repeat(64), 'sui_gas_coin_00'];
  for (const id of badIds) {
    await assert.rejects(client([good, coinRow(id)]).suix_getCoins(OPERATOR, SUI, null, 50), /Invalid Sui coin id/, id);
    await assert.rejects(SuiGasCoinPoolN16.fromChain(client([good, coinRow(id)]), { owner: OPERATOR, env: ENV }), /Invalid Sui coin id/, id);
    // A transport that is not this folder's client: the pool's own rule for rows read from chain is as strict.
    await assert.rejects(SuiGasCoinPoolN16.fromChain(handRolled([good, coinRow(id)]), { owner: OPERATOR, env: ENV }), refusal('INVALID_OBJECT_ID'), id);
    await assert.rejects(SuiGasCoinPoolN16.fromChain(handRolled([good, coinRow(id)]), { owner: OPERATOR, env: ENV, offlineFixture: true }),
      refusal('INVALID_OBJECT_ID'), `${id}: a chain pool cannot be opted out of the rule`);
  }
  for (const [row, why] of [
    [coinRow(addr('c2'), { version: '0' }), /coin version/], [coinRow(addr('c2'), { digest: '' }), /coin digest/],
    [coinRow(addr('c2'), { balance: '1e9' }), /coin balance/], [coinRow(addr('c2'), { coinType: '0x9::lst::LST' }), /coin type/],
    [null, /Invalid Sui coin/],
  ]) {
    await assert.rejects(client([good, row]).suix_getCoins(OPERATOR, SUI, null, 50), why);
  }
  await assert.rejects(makeSuiRpc(RPC_URL, { fetch: jsonRpcFetch({ suix_getCoins: () => ({ rows: [] }) }) }).suix_getCoins(OPERATOR), /coins payload/);

  // A healthy listing still loads, canonical, through the client and through the streaming transport.
  const rows = [coinRow('0xC1C1'), coinRow(addr('c2'), { coinType: `0x${'0'.repeat(63)}2::sui::SUI` })];
  const transport = createSuiStreamingTransport({ urls: [RPC_URL], fetch: jsonRpcFetch({ suix_getCoins: () => listing(rows) }), now: () => NOW });
  for (const rpc of [client(rows), transport]) {
    const pool = await SuiGasCoinPoolN16.fromChain(rpc, { owner: OPERATOR, env: ENV });
    assert.deepEqual([pool.poolStatus().source, pool.poolStatus().poolSizeN], ['CHAIN', 2]);
    assert.deepEqual([1, 2].map((n) => pool.reservePtb({ ptbId: `p${n}`, requiredGasBudgetMist: 1_000_000n, env: ENV }).leasedGasCoinId).sort(),
      [`0x${'0'.repeat(60)}c1c1`, addr('c2')]);
  }
});

test('F2 a 0x string that is not 0x + 1..64 hex is refused at every door of every pool, never kept as a label', () => {
  const notIds = [`0x${'a'.repeat(65)}`, '0x', '0xzzzz', '0xvault', '0X', '0Xzz', ` 0x${'b'.repeat(65)} `];
  const invalid = refusal('INVALID_OBJECT_ID');
  const real = new SuiGasCoinPoolN16({ coins: gasCoins(3), env: ENV });
  const fixture = new SuiGasCoinPoolN16({ offlineFixture: true, env: ENV });
  for (const pool of [real, fixture]) {
    assert.equal(pool.reservePtb({ ptbId: 'held', requiredGasBudgetMist: 1_000_000n, ownedObjects: [[addr('0d'), 5n]], env: ENV }).reserved, true);
    for (const id of notIds) {
      // dd3b9e4c reserved 0x + 65 hex, bare 0x and 0xzzzz as verbatim "fixture labels".
      for (const objects of [{ ownedObjects: [[id, 5n]] }, { ownedObjects: [{ objectId: id, version: 5n }] }, { sharedObjects: [[id, 1n, true]] },
        { sharedObjects: [{ objectId: id, mutable: false }] }]) {
        const rejected = pool.reservePtb({ ptbId: `refused-${id}`, requiredGasBudgetMist: 1_000_000n, env: ENV, ...objects });
        assert.deepEqual([rejected.reserved, rejected.reasons, rejected.leasedGasCoinId], [false, ['SUI_OBJECT_ID_SPELLING_REFUSED'], null], id);
      }
      assert.throws(() => pool.resyncOwnedObject(id, 9n), invalid, id);
      assert.throws(() => pool.refillCoin({ coinId: id, addedMist: 1n, env: ENV }), invalid, id);
      assert.throws(() => pool.resyncCoins([{ coinId: id, version: 12n, digest: 'D', balanceMist: 1n }]), invalid, id);
      assert.throws(() => pool.releasePtb({ ptbId: 'held', settled: true, bumpedOwnedVersions: { [id]: 9n }, env: ENV }), invalid, id);
      for (const offlineFixture of [false, true]) {
        assert.throws(() => new SuiGasCoinPoolN16({ coins: [{ ...gasCoins(1)[0], coinId: id }], offlineFixture, env: ENV }), invalid, id);
      }
    }
    assert.equal(pool.activeLeaseCount(), 1, 'no refused id took a lease or released one');
  }
});

test('F2 fixture labels exist only in an explicit offline-fixture pool; a pool of real coins refuses them', async () => {
  const labels = [{ ownedObjects: [['sui_owned_vault_0', 10n]] }, { sharedObjects: [['sui_shared_pool_0', 100n, true]] },
    { ownedObjects: [[addr('0d'), 1n]], sharedObjects: [{ objectId: 'pool_label', mutable: false }] }];
  const chain = await SuiGasCoinPoolN16.fromChain({ suix_getCoins: async () => ({ data: [coinRow(addr('c1')), coinRow(addr('c2'))], hasNextPage: false }) },
    { owner: OPERATOR, env: ENV });
  const configured = new SuiGasCoinPoolN16({ coins: gasCoins(2), env: ENV });
  for (const pool of [chain, configured]) {
    for (const objects of labels) {
      // dd3b9e4c leased a real gas coin against these.
      const rejected = pool.reservePtb({ ptbId: 'labelled', requiredGasBudgetMist: 1_000_000n, env: ENV, ...objects });
      assert.deepEqual([rejected.reserved, rejected.reasons], [false, ['SUI_OBJECT_ID_SPELLING_REFUSED']]);
    }
    assert.throws(() => pool.resyncOwnedObject('sui_owned_vault_0', 2n), refusal('INVALID_OBJECT_ID'));
    assert.equal(pool.activeLeaseCount(), 0);
    // Real ids are untouched: both coins lease, with owned and shared objects.
    const healthy = [1, 2].map((n) => pool.reservePtb({
      ptbId: `ok${n}`, requiredGasBudgetMist: 1_000_000n, ownedObjects: [[addr(`0${n}`), 3n]], sharedObjects: [[addr(`f${n}`), 1n, true]], env: ENV,
    }));
    assert.deepEqual(healthy.map((lease) => lease.reserved), [true, true]);
  }
  assert.throws(() => new SuiGasCoinPoolN16({ coins: [{ ...gasCoins(1)[0], coinId: 'sui_gas_coin_00' }], env: ENV }), refusal('INVALID_OBJECT_ID'));
  assert.throws(() => new SuiGasCoinPoolN16({ coins: [{ ...gasCoins(1)[0], coinId: 'sui_gas_coin_00' }], offlineFixture: true, sender: OPERATOR, env: ENV }),
    refusal('INVALID_OBJECT_ID'), 'a pool with a sender is never a fixture');

  const fixture = new SuiGasCoinPoolN16({ offlineFixture: true, env: ENV });
  for (const [n, objects] of labels.entries()) {
    assert.equal(fixture.reservePtb({ ptbId: `f${n}`, requiredGasBudgetMist: 1_000_000n, env: ENV, ...objects }).reserved, true);
  }
  assert.equal(new SuiGasCoinPoolN16({ coins: [{ ...gasCoins(1)[0], coinId: 'fixture_coin' }], offlineFixture: true, env: ENV }).poolStatus().poolSizeN, 1);
});

test('F2 SUI_MEV_CANDIDATES_FILE: a candidate naming a non-id object is skipped by the chain pool, its neighbours are evaluated', async (t) => {
  const stateDir = tempDir(t);
  const file = join(stateDir, 'candidates.json');
  const fed = (id, pool, extra = {}) => ({ ...candidate(id, pool), sharedObjects: [[pool, 2, true]], ...extra });
  writeFileSync(file, JSON.stringify([
    fed('healthy_0', FLASH_POOL),
    fed('labelled_shared', OTHER_POOL, { sharedObjects: [['sui_shared_pool_0', 2, true]] }),
    fed('not_hex_owned', OTHER_POOL, { ownedObjects: [['0xvault', 5]] }),
    fed('healthy_3', THIRD_POOL),
  ]));
  const pool = await SuiGasCoinPoolN16.fromChain({ suix_getCoins: async () => ({ data: gasCoins(4).map((c) => coinRow(c.coinId)), hasNextPage: false }) },
    { owner: OPERATOR, env: ENV });
  const k = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir, SUI_MEV_CANDIDATES_FILE: file,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000', SUI_MEV_MIN_NET_PROFIT_MIST: '1',
    }),
    rpc: keeperRpc(),
    gasPool: pool,
    haltFiles: [join(stateDir, 'HALT')],
    now: () => NOW,
  });
  const report = await k.tick();
  // dd3b9e4c: profitable 4, a real gas coin leased against 'sui_shared_pool_0' and against '0xvault'.
  assert.deepEqual([report.reason, report.profitable, report.rejected], ['SCAN_COMPLETE', 2, 2]);
  assert.deepEqual(report.gasPoolRejected, ['SUI_OBJECT_ID_SPELLING_REFUSED']);
  assert.equal(report.gasPoolLeases.length, 2);
  assert.equal(pool.activeLeaseCount(), 0);
});

// =================================================================================================================
// F3  Exact dry runs follow the GraphQL endpoint that answers
// =================================================================================================================

const TX_B64 = Buffer.from('w68-followup-exact-transaction-data').toString('base64');
const TX_DIGEST = digestOf(7);
const OTHER_DIGEST = digestOf(8);
const GAS_USED = { computationCost: '1000', storageCost: '2000', storageRebate: '500', nonRefundableStorageFee: '0' };
const gqlDryRun = () => ({
  simulateTransaction: {
    effects: {
      digest: TX_DIGEST, status: 'SUCCESS', executionError: null, checkpoint: null,
      gasEffects: { gasObject: null, gasSummary: GAS_USED },
      objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
      balanceChanges: { pageInfo: { hasNextPage: false }, nodes: [{ owner: { address: TREASURY }, coinType: { repr: SUI }, amount: '20000000' }] },
    },
    outputs: [{ returnValues: [{ value: { type: { repr: 'u64' }, bcs: Buffer.alloc(8, 1).toString('base64') } }] }],
  },
});
const rpcDryRun = (extra = {}) => ({
  effects: { transactionDigest: TX_DIGEST, status: { status: 'success' }, gasUsed: GAS_USED, mutated: [] },
  balanceChanges: [{ owner: { AddressOwner: TREASURY }, coinType: SUI, amount: '20000000' }],
  ...extra,
});

test('F3 an exact dry run prefers the GraphQL endpoint that answers, never JSON-RPC, and re-probes a demoted endpoint', async () => {
  let clock = NOW;
  const state = { A: 'hang', B: 'ok' };
  const asked = [];
  const hung = [];
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (!url.includes('/graphql')) {
      if (body.method === 'sui_getChainIdentifier') return reply({ jsonrpc: '2.0', id: body.id, result: CHAIN });
      asked.push('rpc');
      return reply({ jsonrpc: '2.0', id: body.id, result: rpcDryRun() });
    }
    if (body.query.includes('chainIdentifier')) return reply({ data: { chainIdentifier: CHAIN } });
    const name = url === GQL_A ? 'A' : 'B';
    asked.push(name);
    if (state[name] === 'down') return { ok: false, json: async () => ({}) };
    if (state[name] === 'ok') return reply({ data: gqlDryRun() });
    // Hangs until the client's own timeout aborts the request (that timer is unref'd, so a ref'd one keeps the loop alive).
    return new Promise((_resolve, reject) => {
      const keepAlive = setInterval(() => {}, 1_000);
      hung.push(new Promise((settled) => init.signal.addEventListener('abort', () => {
        clearInterval(keepAlive);
        reject(init.signal.reason);
        settled();
      }, { once: true })));
    });
  };
  const transport = createSuiStreamingTransport({ graphqlUrls: [GQL_A, GQL_B], urls: [RPC_URL], fetch, timeoutMs: 25, now: () => clock });
  const dryRun = async () => {
    const before = asked.length;
    const sim = await transport.simulateTransactionData(TX_B64);
    return { via: sim.results.length ? 'graphql' : 'json-rpc', asked: asked.slice(before) };
  };
  const settle = async () => { await Promise.all(hung.splice(0)); await new Promise((done) => setImmediate(done)); };

  // Reviewer setup: endpoint 1 hangs, endpoint 2 is healthy. dd3b9e4c asked A, B / A, B / A, B (3 failovers, each
  // dry run waiting out A's full timeout); now only the first one pays for A.
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['A', 'B'] });
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B'] });
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B'] });
  assert.equal(transport.getTelemetry().failovers, 1);

  // Inside the re-probe interval A is left alone. Once it has passed, B still answers first and A is probed with
  // the same read in the background: the caller never waits for it.
  clock += 29_999;
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B'] });
  clock += 1;
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B', 'A'] });
  await settle();
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B'] }, 'still hanging: demoted for another interval');

  // A recovers: its next probe answers and it is asked first again, in the configured order.
  state.A = 'ok';
  clock += 30_000;
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B', 'A'] });
  await settle();
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['A'] });

  // Both GraphQL endpoints fail: JSON-RPC answers this dry run, and is never preferred for the next one.
  state.A = 'down';
  state.B = 'down';
  assert.deepEqual(await dryRun(), { via: 'json-rpc', asked: ['A', 'B', 'rpc'] });
  state.B = 'ok';
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['A', 'B'] });
  assert.deepEqual(await dryRun(), { via: 'graphql', asked: ['B'] });
  assert.equal(transport.getTelemetry().preferredTransport, 'graphql');
});

// =================================================================================================================
// F4  One reply names one digest
// =================================================================================================================

test('F4 a JSON-RPC reply whose digests disagree (with each other or with the caller\'s hint) is refused', async () => {
  const effects = (transactionDigest) => ({ ...(transactionDigest === undefined ? {} : { transactionDigest }), status: { status: 'success' }, gasUsed: GAS_USED, mutated: [] });
  // dd3b9e4c took `raw.digest` and ignored the disagreeing `effects.transactionDigest` in the same payload.
  for (const [raw, hint] of [
    [{ digest: TX_DIGEST, effects: effects(OTHER_DIGEST) }, null],
    [{ digest: OTHER_DIGEST, effects: effects(TX_DIGEST) }, null],
    [{ digest: TX_DIGEST, effects: effects(TX_DIGEST) }, OTHER_DIGEST],
    [{ effects: effects(OTHER_DIGEST) }, TX_DIGEST],
    [{ digest: OTHER_DIGEST, effects: effects() }, TX_DIGEST],
    [{ digest: 'not a digest', effects: effects(TX_DIGEST) }, null],
    [{ digest: TX_DIGEST, effects: effects(7) }, null],
    [{ effects: effects() }, null],
  ]) {
    assert.throws(() => normalizeJsonRpcEffects(raw, hint), /transaction digest/, JSON.stringify([raw.digest, raw.effects.transactionDigest, hint]));
  }
  for (const [raw, hint] of [
    [{ digest: TX_DIGEST, effects: effects(TX_DIGEST) }, TX_DIGEST], [{ digest: TX_DIGEST, effects: effects(TX_DIGEST) }, null],
    [{ digest: TX_DIGEST, effects: effects() }, null], [{ effects: effects(TX_DIGEST) }, null], [{ effects: effects() }, TX_DIGEST],
    [effects(TX_DIGEST), null],
  ]) {
    assert.equal(normalizeJsonRpcEffects(raw, hint).digest, TX_DIGEST);
  }

  // Through the real client: a contradictory dry run, lookup or execution reply never reaches the caller.
  const client = (handlers) => makeSuiRpc(RPC_URL, { fetch: jsonRpcFetch(handlers) });
  const contradictory = { digest: OTHER_DIGEST, effects: effects(TX_DIGEST) };
  await assert.rejects(client({ sui_dryRunTransactionBlock: () => rpcDryRun({ digest: OTHER_DIGEST }) }).simulateTransactionData(TX_B64), /transaction digest/);
  await assert.rejects(client({ sui_getTransactionBlock: () => contradictory }).getTransactionEffects(TX_DIGEST), /transaction digest/);
  await assert.rejects(client({ sui_getTransactionBlock: () => ({ digest: OTHER_DIGEST, effects: effects(OTHER_DIGEST) }) }).getTransactionEffects(TX_DIGEST),
    /transaction digest/, 'a reply about another transaction is not the answer to this lookup');
  await assert.rejects(client({ sui_executeTransactionBlock: () => contradictory }).executeTransaction(TX_B64, [Buffer.alloc(97, 1).toString('base64')]), /transaction digest/);
  assert.equal((await client({ sui_dryRunTransactionBlock: () => rpcDryRun({ digest: TX_DIGEST }) }).simulateTransactionData(TX_B64)).executed.digest, TX_DIGEST);
  assert.equal((await client({ sui_getTransactionBlock: () => ({ digest: TX_DIGEST, effects: effects(TX_DIGEST) }) }).getTransactionEffects(TX_DIGEST)).digest, TX_DIGEST);
});
