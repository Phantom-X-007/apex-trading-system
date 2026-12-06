// Wave 68 (lane-b) PR #745 review fixes. Fully offline: the keeper, pool, scheduler and seam are the real ones; only the
// RPC object and the signer are local stubs. Nothing here signs with a real key or reaches a network.
//
//   P1a  A candidate's `ownedObjects` / `sharedObjects` reach the pool unchanged (absent = empty list). A malformed list
//        is never cleaned into "locks nothing": the candidate is refused with the pool's reason, before any lease or
//        signature, in the dry-run and the armed paths, for both optimizer settings.
//   P1b  With the optimizer on, the shared-object merge rewrites nothing: version '0' / 0n / '1e3', a `mutable` that is
//        not a boolean, and items the pool would refuse (7, null, short tuples, wrong keys) make the candidate malformed.
//   P2   Every candidate's object lists are checked by the pool's rule before scheduling. A malformed candidate is a
//        rejected candidate with a reason; it never fails the tick and never takes a wave slot or a pool lock from a
//        healthy one.
//   F    Review follow-ups: a pool holding a real coin is always strict; coin reads from chain use strict ids; a
//        GraphQL effects lookup must answer about the digest it was asked for.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { SuiGasCoinPoolN16, checkCandidateObjectSets } from '../../gas_coin_pool_n16.mjs';
import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import { createPtbSubmissionSeam, durableAtomicWrite } from '../../ptb_signer_seam.mjs';
import { toBase58 } from '../../sui_bcs_ptb.mjs';
import { scheduleParallelGasCoinLanes } from '../../sui_flashloan_optimizer.mjs';
import { makeSuiGraphqlClient } from '../../sui_rpc.mjs';
import { createSuiBreaker, createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';

const NOW = 1_800_000_000_000;
const CHAIN = '35834a8a';
const ENV = { SUI_MEV_LIVE_ARMED: '0' };
const SUI = '0x2::sui::SUI';
const LST = '0x9::lst::LST';
const addr = (byte) => `0x${byte.repeat(32)}`;
const OPERATOR = addr('1a');
const TREASURY = addr('2b');
const POOL_A = addr('f1');
const POOL_B = addr('f2');
const POOL_C = addr('f3');
const EXTRA_SHARED = addr('e9');
const OWNED_VAULT = addr('0b');
const digestOf = (byte) => toBase58(Buffer.alloc(32, byte));
const gasCoins = (count) => Array.from({ length: count }, (_, i) => ({
  coinId: addr((0xc0 + i).toString(16)), version: 700n + BigInt(i), digest: digestOf(i + 1), balanceMist: 2_000_000_000n,
}));
const MALFORMED = 'SUI_CANDIDATE_OBJECTS_MALFORMED';
const SPELLING = 'SUI_OBJECT_ID_SPELLING_REFUSED';
const show = (v) => JSON.stringify(v, (_k, x) => (typeof x === 'bigint' ? `${x}n` : x === undefined ? '<undefined>' : x));

function tempDir(t) {
  const dir = mkdtempSync(join(tmpdir(), 'w68-sui-745-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// ----- fixture: profitable LST routes, each on its own flash pool, each with distinct PTB bytes --------------------

const stage = (name, inputType, outputType) => ({ inputType, outputType, calls: [{ target: `0x14::protocol::${name}`, args: ['$coin'] }] });
let amountSeq = 10_000;
/** `extra` replaces the candidate's own fields as written: `{ sharedObjects: undefined }` means the key is absent. */
function candidate(id, pool, extra = {}) {
  amountSeq += 1;
  const c = {
    kind: 'lst',
    id,
    checkpoint: '42',
    oracleMs: NOW,
    valuation: { numerator: '1', denominator: '1' },
    plan: {
      flash: { packageId: '0x5', pool: { objectId: pool, initialSharedVersion: '2', mutable: true }, baseType: SUI, quoteType: '0x8::usdc::USDC', side: 'base', amount: String(amountSeq) },
      minProfitUnits: '55000000',
      protocol: 'spring_sui',
      dex: 'cetus',
      direction: 'discount',
      conversion: stage('unstake', LST, SUI),
      swap: stage('swap', SUI, LST),
    },
    sharedObjects: [[pool, 2n, true]],
  };
  for (const [k, v] of Object.entries(extra)) {
    if (v === undefined) delete c[k];
    else c[k] = v;
  }
  return c;
}
/** Kind bytes the keeper compiles for a candidate: identifies which candidate a signature request belongs to. */
const bytesOf = (c) => encodePtb(buildDeepBookLstArbPtb({ ...c.plan, treasury: TREASURY }));

function keeperRpc() {
  const profit = Buffer.alloc(8);
  profit.writeBigUInt64LE(60_000_000n);
  const rpc = {
    simulations: 0,
    transportKind: 'graphql',
    sui_getChainIdentifier: async () => CHAIN,
    fetchTickSnapshot: async ({ owner }) => ({
      checkpoint: { sequenceNumber: '42', timestampMs: String(NOW), epoch: '9', referenceGasPrice: '100' },
      balance: owner ? { totalBalance: '32000000000', coinType: SUI } : null,
      checkpointRtts: 1, balanceRtts: 0, bundledRtts: 1, source: 'graphql_poll',
    }),
    sui_getReferenceGasPrice: async () => '100',
    suix_getBalance: async () => ({ totalBalance: '32000000000', coinType: SUI }),
    simulateTransaction: async () => {
      rpc.simulations += 1;
      return {
        effects: { status: { status: 'success' }, gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' } },
        results: Array.from({ length: 12 }, () => ({ returnValues: [[Array.from(profit), 'u64']] })),
      };
    },
  };
  return rpc;
}

/** An armed or dry-run keeper over a 4-coin pool with a counting test signer (one call = one broadcast). */
function harness(t, { candidates, optimizer, armed, pool = new SuiGasCoinPoolN16({ coins: gasCoins(4), env: ENV }), file = null }) {
  const stateDir = tempDir(t);
  const idByBytes = new Map(candidates.map((c) => [bytesOf(c), c.id]));
  const signedIds = [];
  let inFlight = 0;
  let peakInFlight = 0;
  let candidatesFile = null;
  if (file) {
    candidatesFile = join(stateDir, 'candidates.json');
    writeFileSync(candidatesFile, JSON.stringify(candidates, (_k, v) => (typeof v === 'bigint' ? Number(v) : v)));
  }
  const rpc = keeperRpc();
  const keeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '50000000', SUI_MEV_MIN_NET_PROFIT_MIST: '1',
      SUI_MEV_LIVE_ARMED: armed ? '1' : '0', SUI_MEV_OPTIMIZER_ENABLED: optimizer ? '1' : '0', SUI_MEV_MAX_PARALLEL_LANES: '16',
      ...(candidatesFile ? { SUI_MEV_CANDIDATES_FILE: candidatesFile } : {}),
    }),
    rpc,
    ...(candidatesFile ? {} : { candidates: async () => candidates }),
    gasPool: pool,
    haltFiles: [join(stateDir, 'HALT')],
    verifyTreasury: async () => true,
    signer: async (request) => {
      inFlight += 1;
      peakInFlight = Math.max(peakInFlight, inFlight);
      signedIds.push(idByBytes.get(request.bytes) ?? '<unknown>');
      await new Promise((done) => setImmediate(done));
      inFlight -= 1;
      return { status: 'success', digest: digestOf(0x40 + signedIds.length), gasUsed: { computationCost: '100000', storageCost: '20000', storageRebate: '10000' } };
    },
    now: () => NOW,
  });
  return { keeper, pool, rpc, signedIds, peak: () => peakInFlight };
}

// Every shape the reviewer named, plus their neighbours. `reason` is the pool's own verdict on the same lists.
const OWNED_CASES = [
  [{ [OWNED_VAULT]: 5 }, MALFORMED], ['not-a-list', MALFORMED], [null, MALFORMED], [7, MALFORMED],
  [[7], MALFORMED], [[{}], MALFORMED], [[null], MALFORMED], [[['', 5]], MALFORMED], [[[OWNED_VAULT]], MALFORMED],
  [[[OWNED_VAULT, '0']], MALFORMED], [[[OWNED_VAULT, 0n]], MALFORMED], [[[OWNED_VAULT, '1e3']], MALFORMED],
  [[[OWNED_VAULT, 1n], [OWNED_VAULT, 2n]], MALFORMED], [[['0xvault', 5]], SPELLING],
].map(([ownedObjects, reason]) => ({ objects: { ownedObjects }, reason }));
const SHARED_CASES = (pool) => [
  [{}, MALFORMED], ['not-a-list', MALFORMED], [null, MALFORMED],
  [[[pool, '0', true]], MALFORMED], [[[pool, 0n, true]], MALFORMED], [[[pool, '1e3', true]], MALFORMED],
  [[[pool, 2n, 0]], MALFORMED], [[[pool, 2n, 1]], MALFORMED], [[[pool, 2n, 'yes']], MALFORMED],
  [[[pool, 2n]], MALFORMED], [[[pool]], MALFORMED], [[7], MALFORMED], [[null], MALFORMED], [[pool], MALFORMED],
  [[{ id: pool, version: 2n, mutable: true }], MALFORMED], [[{ objectId: pool, mutable: 0 }], MALFORMED],
  [[{ objectId: pool, version: '0' }], MALFORMED], [[[pool, 2n, true], [EXTRA_SHARED, '0', 0]], MALFORMED],
  [[['0xpool', 2n, true]], SPELLING],
].map(([sharedObjects, reason]) => ({ objects: { sharedObjects }, reason }));

test('the pool rule: checkCandidateObjects is exactly reservePtb\'s object verdict, with no lease and no state change', () => {
  const pool = new SuiGasCoinPoolN16({ coins: gasCoins(2), env: ENV });
  for (const { objects, reason } of [...OWNED_CASES, ...SHARED_CASES(POOL_B)]) {
    assert.deepEqual(pool.checkCandidateObjects(objects), { ok: false, reason, detail: pool.checkCandidateObjects(objects).detail }, show(objects));
    assert.deepEqual(checkCandidateObjectSets(objects), pool.checkCandidateObjects(objects), `${show(objects)}: a real-coin pool is strict`);
    const lease = pool.reservePtb({ ptbId: 'bad', requiredGasBudgetMist: 1_000_000n, env: ENV, ...objects });
    assert.deepEqual([lease.reserved, lease.reasons], [false, [reason]], show(objects));
  }
  for (const ok of [{}, { ownedObjects: undefined, sharedObjects: undefined }, { ownedObjects: [], sharedObjects: [] },
    { ownedObjects: [[OWNED_VAULT, 5n]], sharedObjects: [[POOL_A, 2n, true], { objectId: POOL_B, mutable: false }] }]) {
    assert.deepEqual(pool.checkCandidateObjects(ok), { ok: true, reason: null, detail: null }, show(ok));
  }
  assert.deepEqual([pool.activeLeaseCount(), pool.poolStatus().availableGasCoins], [0, 2]);
  // Labels are an offline-fixture spelling only.
  assert.equal(checkCandidateObjectSets({ ownedObjects: [['vault_label', 1n]] }, { strict: false }).ok, true);
  assert.equal(new SuiGasCoinPoolN16({ offlineFixture: true, env: ENV }).checkCandidateObjects({ ownedObjects: [['vault_label', 1n]] }).ok, true);
  assert.equal(checkCandidateObjectSets({ ownedObjects: [['vault_label', 1n]] }).reason, SPELLING);
});

// =================================================================================================================
// P1  Malformed object lists end to end: armed with the test signer, both optimizer settings
// =================================================================================================================

for (const optimizer of [false, true]) {
  test(`P1 armed (optimizer=${optimizer ? 1 : 0}): a malformed candidate is never signed or broadcast; healthy siblings submit exactly once each`, async (t) => {
    const cases = [...OWNED_CASES, ...SHARED_CASES(POOL_A)];
    for (const { objects, reason } of cases) {
      // The poisoned candidate is first and as profitable as the others, so on the single-winner path (optimizer=0)
      // it was the one picked and signed at 5b7799d5; on the wave path every lane was signed.
      const poisoned = candidate('poisoned', POOL_A, objects);
      const healthy = optimizer
        ? [candidate('healthy_b', POOL_B), candidate('healthy_c', POOL_C)]
        : [candidate('healthy_b', POOL_B)];
      const h = harness(t, { candidates: [poisoned, ...healthy], optimizer, armed: true });
      const report = await h.keeper.tick();
      const label = show(objects);
      assert.equal(h.signedIds.includes('poisoned'), false, `${label}: zero signatures and zero broadcasts for the malformed candidate`);
      assert.deepEqual([...h.signedIds].sort(), healthy.map((c) => c.id).sort(), `${label}: each healthy candidate submits exactly once`);
      assert.equal(report.reason, 'SUBMISSION_CONFIRMED', label);
      assert.equal(report.submitted, healthy.length, label);
      assert.deepEqual(report.candidateObjectRejections.map((r) => [r.id, r.reason]), [['poisoned', reason]], label);
      assert.equal(h.rpc.simulations, optimizer ? 2 : 1, `${label}: refused before simulation`);
      if (optimizer) {
        assert.equal(report.waveDispatches.some((d) => d.id === 'poisoned'), false, `${label}: no wave lane`);
        assert.ok(report.optimizerSummary.rejections.some((r) => r.id === 'poisoned' && r.reason === reason), label);
      }
      assert.equal(h.pool.activeLeaseCount(), 0, label);
    }
  });

  test(`P1 dry run (optimizer=${optimizer ? 1 : 0}): a malformed candidate is one skipped candidate with the pool's reason`, async (t) => {
    for (const { objects, reason } of [...OWNED_CASES, ...SHARED_CASES(POOL_A)]) {
      const h = harness(t, {
        candidates: [candidate('healthy_a', POOL_B), candidate('poisoned', POOL_A, objects), candidate('healthy_c', POOL_C)],
        optimizer, armed: false,
      });
      const report = await h.keeper.tick();
      const label = show(objects);
      assert.deepEqual([report.reason, report.profitable, report.rejected, report.submitted], ['SCAN_COMPLETE', 2, 1, 0], label);
      assert.deepEqual(report.gasPoolRejected, [reason], label);
      assert.equal(report.gasPoolLeases.length, 2, label);
      assert.deepEqual([h.signedIds.length, h.pool.activeLeaseCount()], [0, 0], label);
    }
  });
}

test('P1 armed, optimizer=1: an absent object list is an empty list, not a refusal', async (t) => {
  const h = harness(t, {
    candidates: [candidate('no_lists', POOL_A, { sharedObjects: undefined }), candidate('healthy_b', POOL_B)],
    optimizer: true, armed: true,
  });
  const report = await h.keeper.tick();
  assert.deepEqual([report.reason, report.submitted, report.candidateObjectRejections], ['SUBMISSION_CONFIRMED', 2, undefined]);
  assert.deepEqual([...h.signedIds].sort(), ['healthy_b', 'no_lists']);
});

test('P1b optimizer=1: a non-boolean mutable never turns two writers of one shared object into concurrent readers', async (t) => {
  // 5b7799d5: [EXTRA, '0', 0] was merged as [EXTRA, 1n, false] on both lanes, so both were signed at the same time.
  const poisoned = await (async () => {
    const h = harness(t, {
      candidates: [
        candidate('lane_1', POOL_A, { sharedObjects: [[POOL_A, '0', 'yes'], [EXTRA_SHARED, '0', 0]] }),
        candidate('lane_2', POOL_B, { sharedObjects: [[POOL_B, 0n, true], [EXTRA_SHARED, '0', 0]] }),
        candidate('healthy_c', POOL_C),
      ],
      optimizer: true, armed: true,
    });
    const report = await h.keeper.tick();
    return { report, signed: h.signedIds };
  })();
  assert.deepEqual(poisoned.signed, ['healthy_c']);
  assert.deepEqual(poisoned.report.candidateObjectRejections.map((r) => [r.id, r.reason]), [['lane_1', MALFORMED], ['lane_2', MALFORMED]]);

  // Control: the same two lanes written correctly (both mutable) contend on EXTRA, so wave 0 holds one of them.
  const h = harness(t, {
    candidates: [
      candidate('lane_1', POOL_A, { sharedObjects: [[POOL_A, 2n, true], [EXTRA_SHARED, 3n, true]] }),
      candidate('lane_2', POOL_B, { sharedObjects: [[POOL_B, 2n, true], [EXTRA_SHARED, 3n, true]] }),
    ],
    optimizer: true, armed: true,
  });
  const report = await h.keeper.tick();
  assert.equal(h.signedIds.length, 1);
  assert.equal(h.peak(), 1);
  assert.deepEqual(report.optimizerSummary.deferred.map((d) => d.reason), ['SHARED_OBJECT_MUTABLE_CONTENTION']);
});

test('P1a seam: the armed seam passes the row\'s lists to the pool unchanged and signs nothing for a malformed row', async (t) => {
  const dir = tempDir(t);
  const c = candidate('seam', POOL_A);
  const ptb = buildDeepBookLstArbPtb({ ...c.plan, treasury: TREASURY });
  const calls = [];
  const signer = {
    liveSigner: true,
    verifyTreasury: async () => true,
    prepare: async (request) => { calls.push('prepare'); return { ok: true, fingerprint: request.fingerprint, txDigest: digestOf(21), txBytesB64: 'AA==' }; },
    signAndExecute: async () => { calls.push('sign'); return { status: 'rejected', reason: 'GLOBAL_HALT', digest: digestOf(21) }; },
  };
  for (const row of [{ ownedObjects: { [OWNED_VAULT]: 5 } }, { ownedObjects: 'not-a-list' }, { sharedObjects: {} }, { sharedObjects: [[POOL_A, 2n, 0]] }]) {
    const pool = new SuiGasCoinPoolN16({ coins: gasCoins(1), env: ENV });
    const seam = createPtbSubmissionSeam({
      config: { chainIdentifier: CHAIN, operator: OPERATOR, treasury: TREASURY, maxGasBudgetMist: 5_000_000n, minNetProfitMist: 1n, maxAgeMs: 5_000 },
      gasPool: pool,
      breaker: createSuiBreaker({ stateDir: dir }),
      pendingPath: join(dir, 'submission_pending'),
      signer,
      now: () => NOW,
      gate: () => null,
      snapshotFresh: () => true,
      getFreshHead: async (head) => head,
      writeExclusive: (path, body) => durableAtomicWrite(path, body, { exclusive: true }),
      unlink: (path) => rmSync(path, { force: true }),
      valueInMist: (units) => units,
    });
    const report = { rejected: 0, submitted: 0 };
    const reason = await seam.submit({
      row: { seq: 42n, oracleMs: NOW - 10, ptb, valuation: null, ...row },
      bytes: encodePtb(ptb), gasPrice: '750', head: { seq: 42n, timestamp: NOW - 10, epoch: '9' }, headFetchedAtMs: NOW, report, ptbId: 'seam-1',
    });
    assert.deepEqual([reason, report.gasPoolRejected, report.rejected], ['GAS_POOL_REJECTED', [MALFORMED], 1], show(row));
    assert.deepEqual([calls.length, pool.activeLeaseCount()], [0, 0], `${show(row)}: no prepare, no signature, no lease`);
  }
});

// =================================================================================================================
// P2  Pre-schedule validation (optimizer=1): one bad candidate never fails the tick or starves a healthy one
// =================================================================================================================

for (const armed of [false, true]) {
  test(`P2 optimizer=1 ${armed ? 'armed' : 'dry run'}: an object list the scheduler cannot read is one rejected candidate, not SCAN_FAILED_CLOSED`, async (t) => {
    for (const ownedObjects of [[7], [{}], [null], [['', 5]]]) {
      const h = harness(t, {
        candidates: [candidate('healthy_a', POOL_A), candidate('poisoned', POOL_B, { ownedObjects }), candidate('healthy_c', POOL_C)],
        optimizer: true, armed,
      });
      const report = await h.keeper.tick();
      const label = show(ownedObjects);
      assert.equal(report.reason, armed ? 'SUBMISSION_CONFIRMED' : 'SCAN_COMPLETE', label);
      assert.deepEqual([report.profitable, report.rejected], [2, 1], label);
      assert.deepEqual(report.optimizerSummary.rejections.map((r) => [r.id, r.reason]), [['poisoned', MALFORMED]], label);
      assert.deepEqual([...h.signedIds].sort(), armed ? ['healthy_a', 'healthy_c'] : [], label);
      assert.equal(h.pool.activeLeaseCount(), 0, label);
    }
  });
}

test('P2 optimizer=1 armed: a malformed higher-ranked candidate on the same pool no longer starves the healthy one (candidates file)', async (t) => {
  for (const [objects, reason] of [
    [{ ownedObjects: [['0xvault', 5]] }, SPELLING],
    [{ ownedObjects: [[OWNED_VAULT, '0']] }, MALFORMED],
    [{ sharedObjects: [[POOL_A, 2, true], [EXTRA_SHARED, '0', true]] }, MALFORMED],
  ]) {
    const h = harness(t, {
      candidates: [
        // Equal profit: the scheduler ranks the earlier index first, so poisoned_high took wave 0 at 5b7799d5.
        candidate('poisoned_high', POOL_A, objects),
        candidate('healthy_same_pool', POOL_A),
      ],
      optimizer: true, armed: true, file: true,
    });
    const report = await h.keeper.tick();
    const label = show(objects);
    // 5b7799d5: wave 0 held only poisoned_high (refused at its lease); healthy_same_pool was deferred; submitted 0.
    assert.deepEqual([report.reason, report.submitted, report.optimizerSummary.deferredCount], ['SUBMISSION_CONFIRMED', 1, 0], label);
    assert.deepEqual(h.signedIds, ['healthy_same_pool'], label);
    assert.deepEqual(report.waveDispatches.map((d) => d.id), ['healthy_same_pool'], label);
    assert.deepEqual(report.candidateObjectRejections.map((r) => [r.id, r.reason]), [['poisoned_high', reason]], label);
  }
});

test('P2 scheduler: one opportunity whose object lists cannot be read is rejected with a reason; the rest are scheduled', () => {
  const pool = new SuiGasCoinPoolN16({ coins: gasCoins(4), env: ENV });
  const opp = (id, extra) => ({ id, netProfitMist: 10_000_000n, requiredGasBudgetMist: 1_000_000n, sharedObjects: [[addr(id.slice(-2)), 2n, true]], ...extra });
  for (const ownedObjects of [[7], [{}], [null], [['', 5]]]) {
    const schedule = scheduleParallelGasCoinLanes({
      opportunities: [opp('opp_a1', {}), opp('opp_b2', { ownedObjects }), opp('opp_c3', {})],
      gasPool: pool,
    });
    assert.deepEqual(schedule.scheduled.map((s) => s.id).sort(), ['opp_a1', 'opp_c3'], show(ownedObjects));
    assert.deepEqual(schedule.rejected.map((r) => [r.id, r.reason]), [['opp_b2', 'INVALID_OPPORTUNITY_OBJECTS']], show(ownedObjects));
  }
});

// =================================================================================================================
// Follow-ups from the review
// =================================================================================================================

test('F a pool that holds a real coin is strict even when built with offlineFixture: true and no sender', () => {
  // 5b7799d5: strictIds false here, so a real gas coin was leased against the label 'vault_label'.
  const pool = new SuiGasCoinPoolN16({ coins: gasCoins(2), offlineFixture: true, env: ENV });
  const lease = pool.reservePtb({ ptbId: 'label', requiredGasBudgetMist: 1_000_000n, ownedObjects: [['vault_label', 1n]], env: ENV });
  assert.deepEqual([lease.reserved, lease.reasons], [false, [SPELLING]]);
  assert.deepEqual(pool.checkCandidateObjects({ ownedObjects: [['vault_label', 1n]] }).reason, SPELLING);
  assert.throws(() => new SuiGasCoinPoolN16({ coins: [...gasCoins(1), { ...gasCoins(2)[1], coinId: 'fixture_coin' }], offlineFixture: true, env: ENV }),
    (err) => err?.code === 'INVALID_OBJECT_ID', 'a label coin cannot sit beside a real one');
  // A pool of labelled coins only is still an offline fixture.
  const fixture = new SuiGasCoinPoolN16({ coins: [{ ...gasCoins(1)[0], coinId: 'fixture_coin' }], offlineFixture: true, env: ENV });
  assert.equal(fixture.checkCandidateObjects({ ownedObjects: [['vault_label', 1n]] }).ok, true);
});

test('F loadCoinsByIds / parseCoinObjectRow read chain rows with strict ids only', async () => {
  const coin = gasCoins(1)[0];
  const row = (owner) => ({ objectId: coin.coinId, version: '5', digest: digestOf(3), owner: { AddressOwner: owner }, type: `0x2::coin::Coin<${SUI}>`, json: { balance: '10' } });
  const isRefusal = (err) => err?.name === 'SuiGasPoolError' && err.code === 'INVALID_OBJECT_ID';
  // A requested id or a configured owner that is a label is refused (5b7799d5 compared labels verbatim and loaded the coin).
  await assert.rejects(SuiGasCoinPoolN16.loadCoinsByIds({ multiGetObjects: async () => [] }, ['vault_label']), isRefusal);
  await assert.rejects(SuiGasCoinPoolN16.loadCoinsByIds({ multiGetObjects: async () => [row('operator_label')] }, [coin.coinId], { owner: 'operator_label' }), isRefusal);
  // A row owned by a non-id is not the operator's coin; a well-formed row still loads.
  assert.deepEqual(await SuiGasCoinPoolN16.loadCoinsByIds({ multiGetObjects: async () => [row('operator_label')] }, [coin.coinId], { owner: OPERATOR }), []);
  const loaded = await SuiGasCoinPoolN16.loadCoinsByIds({ multiGetObjects: async () => [row(OPERATOR)] }, [coin.coinId], { owner: OPERATOR });
  assert.deepEqual(loaded.map((c) => [c.coinId, c.version]), [[coin.coinId, 5n]]);
  // The suix_getCoins fallback listing is strict too.
  await assert.rejects(SuiGasCoinPoolN16.loadCoinsByIds({
    suix_getCoins: async () => ({ data: [{ coinObjectId: 'coin_label', version: '5', digest: digestOf(3), balance: '10' }], hasNextPage: false }),
  }, [coin.coinId], { owner: OPERATOR }), isRefusal);
});

test('F GraphQL getTransactionEffects refuses a reply about another digest', async () => {
  const asked = digestOf(7);
  const other = digestOf(8);
  const effectsFor = (digest) => ({
    digest, status: 'SUCCESS', executionError: null, checkpoint: null,
    gasEffects: { gasObject: null, gasSummary: { computationCost: '1000', storageCost: '2000', storageRebate: '500', nonRefundableStorageFee: '0' } },
    objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
  });
  const client = (answerDigest) => makeSuiGraphqlClient('https://sui-gql.test/graphql', {
    fetch: async (_url, init) => {
      const body = JSON.parse(init.body);
      const op = /^(?:query|mutation)\s+(\w+)/.exec(body.query)[1];
      if (op === 'ApexChainId') return { ok: true, json: async () => ({ data: { chainIdentifier: CHAIN } }) };
      if (op === 'ApexTransactionEffects') return { ok: true, json: async () => ({ data: { transactionEffects: answerDigest ? effectsFor(answerDigest) : null } }) };
      return { ok: false, json: async () => ({}) };
    },
  });
  await assert.rejects(client(other).getTransactionEffects(asked), /another transaction digest/);
  assert.equal((await client(asked).getTransactionEffects(asked)).digest, asked);
  assert.equal(await client(null).getTransactionEffects(asked), null);
});
