// Wave 58 PR-A1 — Sui live GraphQL schema, real gas-coin refs, effects-only versions, pending reconciliation.
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

import {
  DEFAULT_GRAPHQL_URL,
  DEFAULT_RPC_URL,
  graphqlSimulationTransactionArg,
  makeSuiGraphqlClient,
  normalizeCoinsPage,
  normalizeGraphqlSimulation,
} from '../../sui_rpc.mjs';
import {
  SuiGasCoinPoolN16,
  extractMutatedVersionsFromEffects,
} from '../../gas_coin_pool_n16.mjs';
import { createSuiBreaker, createSuiKeeper, loadSuiConfig, runCli } from '../../sui_keeper.mjs';
import { createPtbSubmissionSeam } from '../../ptb_signer_seam.mjs';

const NOW = 1_795_996_800_000;
const OPERATOR = '0x' + '11'.repeat(32);
const DISARMED = { SUI_MEV_LIVE_ARMED: '0' };
const COIN_A = '0x' + 'a1'.repeat(32);
const COIN_B = '0x' + 'b2'.repeat(32);

function temp(t) {
  const root = mkdtempSync(join(process.env.TEMP ?? process.env.TMPDIR ?? '/tmp', 'sui-w58-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function coinsRpc() {
  return {
    suix_getCoins: async () => ({
      data: [
        { coinObjectId: COIN_A, version: '700', digest: 'DigA700', balance: '3000000000' },
        { coinObjectId: COIN_B, version: '900', digest: 'DigB900', balance: '3000000000' },
      ],
      nextCursor: null,
      hasNextPage: false,
    }),
  };
}

test('default transport is Sui GraphQL mainnet (not the dead public JSON-RPC)', () => {
  assert.equal(DEFAULT_RPC_URL, DEFAULT_GRAPHQL_URL);
  assert.match(DEFAULT_RPC_URL, /graphql\.mainnet\.sui\.io\/graphql$/);
});

test('GraphQL client sends the live schema for balance, checkpoint, simulateTransaction and coins', async () => {
  const seen = [];
  const fetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    seen.push(body);
    const q = body.query;
    let data;
    if (q.includes('chainIdentifier')) data = { chainIdentifier: '35834a8a' };
    else if (q.includes('ApexCheckpointBySeq')) {
      data = { checkpoint: { sequenceNumber: 7, timestamp: '2026-12-01T12:00:00.000Z', digest: 'D', epoch: { epochId: 9, referenceGasPrice: '750' } } };
    } else if (q.includes('ApexBalance')) {
      data = { address: { balance: { totalBalance: '42', coinType: { repr: '0x2::sui::SUI' } } } };
    } else if (q.includes('ApexSimulateTransaction')) {
      data = {
        simulateTransaction: {
          effects: { status: 'FAILURE', executionError: { message: 'MoveAbort(7)' }, gasEffects: null },
          outputs: [],
        },
      };
    } else if (q.includes('ApexCoins')) {
      data = {
        address: {
          coins: {
            pageInfo: { hasNextPage: false, endCursor: null },
            nodes: [{ address: COIN_A, version: '700', digest: 'DigA700', coinBalance: '3000000000' }],
          },
        },
      };
    }
    return { ok: true, json: async () => ({ data }) };
  };
  const client = makeSuiGraphqlClient('https://sui-gql.test/graphql', { fetch });

  const cp = await client.sui_getCheckpoint('7');
  assert.equal(cp.sequenceNumber, '7');
  const bal = await client.suix_getBalance(OPERATOR);
  assert.equal(bal.totalBalance, '42');
  const sim = await client.simulateTransaction(OPERATOR, Buffer.from('ptb-bytes').toString('base64'), '750');
  assert.equal(sim.effects.status.status, 'failure');
  assert.equal(sim.error, 'MoveAbort(7)');
  const coins = await client.suix_getCoins(OPERATOR, '0x2::sui::SUI', null, 16);
  assert.deepEqual(coins.data[0], { coinObjectId: COIN_A, version: '700', digest: 'DigA700', balance: '3000000000' });

  const queries = seen.map((b) => b.query).join('\n');
  assert.ok(queries.includes('checkpoint(sequenceNumber: $seq)'));
  assert.ok(!queries.includes('checkpoint(id:'));
  assert.ok(queries.includes('balance(coinType: $coinType)'));
  assert.ok(!queries.includes('balance(type:'));
  assert.ok(queries.includes('simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: true)'));
  assert.ok(queries.includes('executionError'));
  assert.ok(/returnValues \{\s+argument \{\s+__typename\s+\}\s+value \{\s+type \{\s+repr\s+\}\s+bcs/.test(queries));
  const simBody = seen.find((b) => b.query.includes('ApexSimulateTransaction'));
  assert.deepEqual(simBody.variables, { transaction: graphqlSimulationTransactionArg(Buffer.from('ptb-bytes').toString('base64')) });
});

test('simulation normalizer reads CommandOutput value { type { repr } bcs } and effects.executionError', () => {
  const ok = normalizeGraphqlSimulation({
    effects: { status: 'SUCCESS', executionError: null, gasEffects: { gasSummary: { computationCost: '1', storageCost: '2', storageRebate: '3' } } },
    outputs: [{ returnValues: [{ argument: { __typename: 'Result' }, value: { type: { repr: 'u64' }, bcs: Buffer.from([5, 0, 0, 0, 0, 0, 0, 0]).toString('base64') } }] }],
  });
  assert.equal(ok.effects.status.status, 'success');
  assert.deepEqual(ok.results[0].returnValues[0], [[5, 0, 0, 0, 0, 0, 0, 0], 'u64']);
  assert.throws(() => normalizeCoinsPage({ nodes: [{ address: COIN_A, version: '0', digest: 'x', coinBalance: '1' }] }), /coin version/);
});

test('gas pool never invents coin ids for a configured sender and loads real refs from chain', async () => {
  assert.throws(() => new SuiGasCoinPoolN16({ env: DISARMED }), /LIVE_GAS_COINS_REQUIRED/);
  assert.throws(() => new SuiGasCoinPoolN16({ sender: OPERATOR, offlineFixture: true, env: DISARMED }), /LIVE_GAS_COINS_REQUIRED/);
  const pool = await SuiGasCoinPoolN16.fromChain(coinsRpc(), { owner: OPERATOR, env: DISARMED });
  const st = pool.poolStatus();
  assert.equal(st.source, 'CHAIN');
  assert.equal(st.syntheticFixture, false);
  assert.equal(st.poolSizeN, 2);
  const lease = pool.reservePtb({ ptbId: 'p1', requiredGasBudgetMist: 50_000_000n, env: DISARMED });
  assert.equal(lease.reserved, true);
  assert.ok([COIN_A, COIN_B].includes(lease.leasedGasCoinId));
  assert.ok(!/sui_gas_coin_/.test(lease.leasedGasCoinId));
});

test('settled release takes the gas coin version strictly from effects; missing effects quarantine the coin', async () => {
  const pool = await SuiGasCoinPoolN16.fromChain(coinsRpc(), { owner: OPERATOR, env: DISARMED });
  const l1 = pool.reservePtb({ ptbId: 'e1', requiredGasBudgetMist: 50_000_000n, ownedObjects: [['0xvault', 5n]], env: DISARMED });
  const coinId = l1.leasedGasCoinId;
  const rel = pool.releasePtb({
    ptbId: 'e1',
    gasSpentMist: 1_000n,
    settled: true,
    effects: {
      gasObject: { reference: { objectId: coinId, version: '1234', digest: 'DigNew' } },
      mutated: [{ reference: { objectId: '0xvault', version: '1234', digest: 'V' } }],
    },
    env: DISARMED,
  });
  assert.equal(rel.newCoinVersion, 1234n, 'version from effects, not old + 1');
  assert.equal(rel.newCoinDigest, 'DigNew');
  assert.equal(rel.coinNeedsResync, false);
  assert.equal(extractMutatedVersionsFromEffects({ objectChanges: { nodes: [{ address: '0xAB', outputState: { version: 9, digest: 'z' } }] } }).get('0xab').version, 9n);

  const l2 = pool.reservePtb({ ptbId: 'e2', requiredGasBudgetMist: 50_000_000n, ownedObjects: [['0xvault', 1234n]], env: DISARMED });
  const rel2 = pool.releasePtb({ ptbId: 'e2', gasSpentMist: 0n, settled: true, env: DISARMED });
  assert.equal(rel2.coinNeedsResync, true, 'no effects -> quarantined until resync');
  assert.equal(pool.availableCoinCount(), 1);
  const probe = pool.reservePtb({ ptbId: 'e3', requiredGasBudgetMist: 50_000_000n, ownedObjects: [['0xvault', 1235n]], env: DISARMED });
  assert.equal(probe.reserved, false);
  assert.ok(probe.reasons.includes('SUI_OWNED_OBJECT_QUARANTINED_NEEDS_RESYNC'));
  assert.deepEqual(pool.resyncCoins([{ coinId: l2.leasedGasCoinId, version: '5000', digest: 'R', balance: '3000000000' }]).needsResync, 0);
});

function seamFixture(t, { lookup = null, nowMs = NOW } = {}) {
  const stateDir = temp(t);
  const pendingPath = join(stateDir, 'submission_pending');
  const breaker = createSuiBreaker({ stateDir });
  const pool = new SuiGasCoinPoolN16({
    coins: [{ coinId: COIN_A, version: 700n, digest: 'DigA700', balanceMist: 3_000_000_000n }],
    env: DISARMED,
  });
  const signer = { verifyTreasury: async () => true, signAndExecute: async () => ({ status: 'timeout' }) };
  if (lookup) signer.reconcilePending = lookup;
  const seam = createPtbSubmissionSeam({
    config: { maxAgeMs: 5_000 },
    gasPool: () => pool,
    breaker,
    pendingPath,
    signer,
    now: () => nowMs,
    gate: () => null,
    snapshotFresh: () => true,
    getFreshHead: async (h) => h,
    writeExclusive: (p, body) => writeFileSync(p, body, { flag: 'wx' }),
    unlink: (p) => rmSync(p, { force: true }),
    valueInMist: () => 0n,
  });
  return { stateDir, pendingPath, pool, seam, breaker };
}

test('reconcilePending clears an ambiguous submission from the signer lookup and settles from effects', async (t) => {
  const fx = seamFixture(t, {
    lookup: async () => ({
      status: 'success',
      gasUsed: { computationCost: '100', storageCost: '0', storageRebate: '0' },
      effects: { gasObject: { reference: { objectId: COIN_A, version: '777', digest: 'Dig777' } } },
    }),
  });
  fx.pool.reservePtb({ ptbId: 'amb1', requiredGasBudgetMist: 50_000_000n, env: DISARMED });
  writeFileSync(fx.pendingPath, JSON.stringify({ fingerprint: 'f'.repeat(64), ptbId: 'amb1', gasCoinId: COIN_A, timestampMs: NOW, expiresAtMs: NOW + 5_000 }));
  const res = await fx.seam.reconcilePending();
  assert.equal(res.reason, 'RECONCILED_CONFIRMED');
  assert.equal(existsSync(fx.pendingPath), false);
  assert.equal(fx.pool.activeLeaseCount(), 0);
  assert.equal(fx.pool.availableCoinCount(), 1);
});

test('reconcilePending keeps the lock while unknown, then quarantines and clears after expiry (no deadlock)', async (t) => {
  const early = seamFixture(t, { nowMs: NOW + 1_000 });
  early.pool.reservePtb({ ptbId: 'amb2', requiredGasBudgetMist: 50_000_000n, env: DISARMED });
  writeFileSync(early.pendingPath, JSON.stringify({ fingerprint: 'e'.repeat(64), ptbId: 'amb2', timestampMs: NOW, expiresAtMs: NOW + 5_000 }));
  assert.equal((await early.seam.reconcilePending()).action, 'KEEP');
  assert.equal(existsSync(early.pendingPath), true);

  const late = seamFixture(t, { nowMs: NOW + 5_000 + 120_001 });
  late.pool.reservePtb({ ptbId: 'amb3', requiredGasBudgetMist: 50_000_000n, ownedObjects: [['0xowned', 3n]], env: DISARMED });
  writeFileSync(late.pendingPath, JSON.stringify({ fingerprint: 'd'.repeat(64), ptbId: 'amb3', timestampMs: NOW, expiresAtMs: NOW + 5_000 }));
  const res = await late.seam.reconcilePending();
  assert.equal(res.reason, 'RECONCILED_EXPIRED_QUARANTINED');
  assert.equal(existsSync(late.pendingPath), false);
  assert.equal(late.pool.availableCoinCount(), 0, 'coin quarantined until re-read from chain');
  assert.equal((await late.seam.reconcilePending()).action, 'NONE');

  const corrupt = seamFixture(t);
  writeFileSync(corrupt.pendingPath, '{not json');
  assert.equal((await corrupt.seam.reconcilePending()).reason, 'PENDING_CORRUPT_MANUAL_REVIEW');
});

test('keeper reconciles on every tick, emits nativeBalanceBase, and fails closed live without real coins', async (t) => {
  const stateDir = temp(t);
  writeFileSync(join(stateDir, 'submission_pending'), JSON.stringify({ fingerprint: 'c'.repeat(64), ptbId: 'gone', timestampMs: NOW - 600_000, expiresAtMs: NOW - 590_000 }));
  const rpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    sui_getLatestCheckpointSequenceNumber: async () => '42',
    sui_getCheckpoint: async () => ({ sequenceNumber: '42', timestampMs: String(NOW - 10) }),
    sui_getReferenceGasPrice: async () => '750',
    suix_getBalance: async () => ({ totalBalance: '4200000000', coinType: '0x2::sui::SUI' }),
  };
  const keeper = createSuiKeeper({
    config: loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: '0x' + '22'.repeat(32), SUI_MEV_STATE_DIR: stateDir }),
    rpc,
    candidates: async () => [],
    now: () => NOW,
  });
  const rep = await keeper.tick();
  assert.equal(rep.pendingReconciliation.reason, 'RECONCILED_EXPIRED_QUARANTINED');
  assert.equal(existsSync(join(stateDir, 'submission_pending')), false, 'no permanent submission_pending deadlock');
  assert.equal(rep.reason, 'NO_CANDIDATES');
  assert.equal(keeper.gasPool, null, 'configured operator never gets synthetic coins');
});

test('sui_keeper CLI accepts --state-dir (fleet_supervisor contract)', async (t) => {
  const stateDir = join(temp(t), 'fleet_state');
  const out = [];
  const code = await runCli(['--once', '--state-dir', stateDir], {
    env: { SUI_MEV_LIVE_ARMED: '0', APEX_SUI_RPC_URL: 'https://sui-gql.test/graphql' },
    stdout: (line) => out.push(line),
    stderr: () => {},
    rpc: {
      sui_getChainIdentifier: async () => '35834a8a',
      sui_getLatestCheckpointSequenceNumber: async () => '42',
      sui_getCheckpoint: async () => ({ sequenceNumber: '42', timestampMs: String(Date.now() - 10) }),
      sui_getReferenceGasPrice: async () => '750',
    },
  });
  assert.equal(code, 0);
  assert.ok(existsSync(join(stateDir, 'keeper_status.json')));
  assert.match(readFileSync(join(stateDir, 'keeper_status.json'), 'utf8'), /NO_CANDIDATES/);
});
