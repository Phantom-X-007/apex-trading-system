import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { decodeTransactionData, decodeTransactionKind, toBase58, u64 } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, suiTransactionDigest } from '../../sui_ed25519_signer.mjs';
import { createLiveSuiSigner, createSuiGasTelemetry, enforceLiveArmingPreflight } from '../../ptb_signer_seam.mjs';
import { createSuiBreaker, createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import { makeSuiRpc } from '../../sui_rpc.mjs';

const INITIAL_MS = 1_800_000_000_000;
const SUI = '0x2::sui::SUI';
const LST = '0x123::lst::LST';
const USDC = '0x124::usdc::USDC';
const KEY = createSuiEd25519Keypair(Buffer.alloc(32, 42));
const TREASURY = '0x' + 'ab'.repeat(32);
const BUDGET = 500_000n;
const gasUsed = { computationCost: '100000', storageCost: '20000', storageRebate: '10000' };

function fixture(t, { coinCount = 1, config: overrides = {}, minProfitUnits = '600000' } = {}) {
  const stateDir = mkdtempSync(join(tmpdir(), 'w67-sui-'));
  t.after(() => rmSync(stateDir, { recursive: true, force: true }));
  const env = {
    SUI_MEV_LIVE_ARMED: '1',
    SUI_MEV_OPERATOR: KEY.address,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_MAX_GAS_BUDGET_MIST: BUDGET.toString(),
    ...overrides,
  };
  const config = loadSuiConfig(env);
  const chain = { epoch: '9', time: INITIAL_MS, profit: 6_000_000n, candidate: true, exactComputation: undefined };
  const now = () => chain.time;
  const coins = Array.from({ length: coinCount }, (_, i) => ({
    coinObjectId: '0x' + (0xc0 + i).toString(16).repeat(32),
    digest: toBase58(Buffer.alloc(32, i + 1)),
    version: '700',
    balance: '3000000000',
  }));
  const submitted = [];
  const simulated = [];
  const rpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    getLatestCheckpointHeader: async () => ({ sequenceNumber: '12', timestampMs: now(), epoch: chain.epoch, referenceGasPrice: '100' }),
    suix_getBalance: async () => ({ coinType: SUI, totalBalance: '6000000000' }),
    sui_getReferenceGasPrice: async () => '100',
    suix_getCoins: async () => ({ data: coins, hasNextPage: false }),
    simulateTransaction: async (_sender, bytes) => simulation(decodeTransactionKind(Buffer.from(bytes, 'base64'))),
    simulateTransactionData: async (bytes) => {
      simulated.push(bytes);
      const tx = decodeTransactionData(bytes);
      const computation = chain.exactComputation ?? (BigInt(tx.gasData.price) * 1_000n).toString();
      return { ...simulation(tx.kind), executed: effects(bytes, computation), balanceChanges: balanceChanges(computation) };
    },
    executeTransaction: async (bytes) => {
      submitted.push(bytes);
      if (chain.timeout) throw new Error('execute timed out');
      return effects(bytes);
    },
    getTransactionEffects: async () => {
      if (chain.lookupDown) throw new Error('indexer unavailable');
      return chain.lookupResult ?? null;
    },
  };
  const shared = (objectId) => ({ kind: 'shared', objectId, initialSharedVersion: '1', mutable: true });
  const plan = {
    treasury: TREASURY, minProfitUnits, protocol: 'haedal', dex: 'cetus', direction: 'discount',
    flash: { packageId: '0xa1', pool: shared('0xb1'), baseType: SUI, quoteType: USDC, side: 'base', amount: '1000000000' },
    swap: { inputType: SUI, outputType: LST, calls: [{ target: '0xa2::pool::swap', args: ['$coin', shared('0xb2')] }] },
    conversion: { inputType: LST, outputType: SUI, calls: [{ target: '0xa3::stake::redeem', args: ['$coin', shared('0xb3')] }] },
  };
  function simulation(kind) {
    const results = kind.commands.map((command) => ({
      returnValues: command.target?.endsWith('::coin::value') ? [[Array.from(u64(chain.profit)), 'u64']] : [],
    }));
    return { effects: { status: { status: 'success' }, gasUsed }, results };
  }
  // What a real dry run reports: the operator pays net gas, the treasury receives the profit.
  function balanceChanges(computationCost = gasUsed.computationCost) {
    const netGas = BigInt(computationCost) + BigInt(gasUsed.storageCost) - BigInt(gasUsed.storageRebate);
    return [
      { owner: { AddressOwner: KEY.address }, coinType: SUI, amount: (-netGas).toString() },
      { owner: { AddressOwner: TREASURY }, coinType: SUI, amount: chain.profit.toString() },
    ];
  }
  function effects(bytes, computationCost = gasUsed.computationCost) {
    return { digest: suiTransactionDigest(Buffer.from(bytes, 'base64')), status: 'success',
      gasUsed: { ...gasUsed, computationCost }, effects: null };
  }
  async function tick(transport = rpc) {
    const gasTelemetry = createSuiGasTelemetry({ now });
    const signer = createLiveSuiSigner({
      config, rpc: transport, keypair: KEY, gasTelemetry, env, now,
      allowedPackages: ['0xa1', '0xa2', '0xa3'], signerLockDir: join(stateDir, 'signer'),
      haltFiles: [join(stateDir, 'HALT')],
    });
    try {
      return await createSuiKeeper({
        config, rpc: transport, signer, gasTelemetry, now, haltFiles: [join(stateDir, 'HALT')],
        candidates: async () => chain.candidate ? [{ kind: 'lst', plan, checkpoint: '12', oracleMs: now() }] : [],
      }).tick();
    } finally {
      signer.close();
    }
  }
  return { stateDir, chain, coins, submitted, simulated, rpc, tick, now, effects, balanceChanges };
}

test('Shio configuration is refused before arming or using a transport', () => {
  for (const armed of ['0', '1']) {
    assert.throws(() => enforceLiveArmingPreflight({
      SUI_MEV_LIVE_ARMED: armed, SUI_MEV_OPERATOR: KEY.address, SUI_MEV_TREASURY: TREASURY,
      APEX_SUI_PRIVATE_KEY_FILE: 'fixture', SUI_MEV_CANDIDATES_FILE: 'fixture', SUI_MEV_ALLOWED_PACKAGES: '0xa1',
      APEX_SUI_SHIO_ENDPOINT: 'https://retired.example',
    }), /SHIO_ENDPOINT_REMOVED/);
  }
});

test('signed gas price respects the profit share, budget, reference floor and multiplier cap', async (t) => {
  for (const [bps, multiple, expected] of [['100', '20', '158'], ['2000', '20', '480'], ['2000', '3', '300'], ['0', '20', '100']]) {
    const fx = fixture(t, { config: { SUI_MEV_GAS_BID_BPS: bps, SUI_MEV_GAS_PRICE_MAX_MULTIPLE: multiple } });
    const report = await fx.tick();
    assert.equal(report.reason, 'SUBMISSION_CONFIRMED');
    assert.deepEqual(fx.submitted, fx.simulated);
    const tx = decodeTransactionData(fx.submitted[0]);
    assert.equal(tx.gasData.price, expected);
    assert.equal(tx.gasData.budget, BUDGET.toString());
  }
});

test('the on-chain gross floor and exact simulation both guard the bid', async (t) => {
  const fx = fixture(t, { config: { SUI_MEV_GAS_PRICE_MAX_MULTIPLE: '3' } });
  fx.chain.exactComputation = '490000';
  assert.equal((await fx.tick()).reason, 'LIVE_SIMULATION_GAS_ABOVE_BUDGET');
  assert.equal(decodeTransactionData(fx.simulated[0]).gasData.price, '300');
  assert.equal(fx.submitted.length, 0);

  const lowFloor = fixture(t, { minProfitUnits: BUDGET.toString() });
  assert.equal((await lowFloor.tick()).reason, 'LIVE_PROFIT_FLOOR_REQUIRED');
  assert.equal(lowFloor.simulated.length, 0);
  assert.equal(lowFloor.submitted.length, 0);
});

test('JSON-RPC dry run without command results cannot sign a profit-checked PTB', async (t) => {
  const fx = fixture(t);
  const legacy = makeSuiRpc('https://private.example', { fetch: async (_url, init) => {
    const { id, method, params } = JSON.parse(init.body);
    let result;
    if (method === 'sui_getChainIdentifier') result = '35834a8a';
    else {
      assert.equal(method, 'sui_dryRunTransactionBlock');
      result = { digest: fx.effects(params[0]).digest, effects: { status: { status: 'success' }, gasUsed }, balanceChanges: fx.balanceChanges() };
    }
    return { ok: true, json: async () => ({ jsonrpc: '2.0', id, result }) };
  } });
  const report = await fx.tick({ ...fx.rpc, simulateTransactionData: legacy.simulateTransactionData });
  assert.equal(report.reason, 'SIMULATION_RESULTS_MISSING');
  assert.equal(fx.submitted.length, 0);
  assert.equal(existsSync(join(fx.stateDir, 'submission_pending')), false);
});

test('three unresolved submissions latch HALT across restarts and thrown lookups stay pending during grace', async (t) => {
  const fx = fixture(t, { coinCount: 4 });
  fx.chain.timeout = true;
  fx.chain.lookupDown = true;
  const journal = join(fx.stateDir, 'submission_pending');
  assert.equal((await fx.tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal((await fx.tick()).pendingReconciliation.reason, 'RECONCILIATION_LOOKUP_FAILED');
  assert.equal(existsSync(journal), true);
  for (let i = 0; i < 3; i += 1) {
    fx.chain.time += 130_000;
    const report = await fx.tick();
    assert.equal(report.pendingReconciliation.reason, 'RECONCILED_EXPIRED_QUARANTINED');
  }
  assert.equal(fx.submitted.length, 3);
  assert.equal(existsSync(journal), false);
  assert.match(readFileSync(join(fx.stateDir, 'HALT'), 'utf8'), /three consecutive unresolved/);
});

test('a quarantined gas coin stays unavailable across restarts through its last valid epoch', async (t) => {
  const fx = fixture(t);
  fx.chain.timeout = true;
  assert.equal((await fx.tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  fx.chain.time += 130_000;
  assert.equal((await fx.tick()).reason, 'GAS_POOL_REJECTED');
  assert.equal((await fx.tick()).reason, 'GAS_POOL_REJECTED');
  assert.equal(fx.submitted.length, 1);
  fx.chain.epoch = '10';
  fx.chain.timeout = false;
  assert.equal((await fx.tick()).reason, 'SUBMISSION_CONFIRMED');
  assert.equal(fx.submitted.length, 2);
  assert.deepEqual(decodeTransactionData(fx.submitted[1]).expiration, { epoch: '10' });
});

test('a quarantined coin version advance charges the journaled budget once when lookup still fails', async (t) => {
  const fx = fixture(t);
  fx.chain.timeout = true;
  await fx.tick();
  fx.chain.time += 130_000;
  fx.chain.candidate = false;
  await fx.tick();
  const spent = () => createSuiBreaker({ stateDir: fx.stateDir }).status(fx.now()).spentMist;
  assert.equal(spent(), 0n);
  fx.coins[0].version = '701';
  fx.chain.lookupDown = true;
  await fx.tick();
  assert.equal(spent(), BUDGET);
  await fx.tick();
  assert.equal(spent(), BUDGET);
  fx.chain.candidate = true;
  assert.equal((await fx.tick()).reason, 'GAS_POOL_REJECTED');
});

test('a confirmed submission resets the streak and a confirmed late success preserves the spend limit', async (t) => {
  const fx = fixture(t, { coinCount: 4 });
  fx.chain.timeout = true;
  await fx.tick();
  const firstBytes = fx.submitted[0];
  const firstCoin = fx.coins.find(({ coinObjectId }) => coinObjectId === decodeTransactionData(firstBytes).gasData.payment[0].objectId);
  fx.chain.time += 130_000;
  fx.chain.timeout = false;
  assert.equal((await fx.tick()).reason, 'SUBMISSION_CONFIRMED');
  firstCoin.version = '701';
  fx.chain.lookupResult = fx.effects(firstBytes);
  fx.chain.candidate = false;
  await fx.tick();
  const state = JSON.parse(readFileSync(join(fx.stateDir, 'breaker_state.json'), 'utf8'));
  const quarantines = JSON.parse(readFileSync(join(fx.stateDir, 'coin_quarantines.json'), 'utf8'));
  assert.equal(state.unresolved, 0);
  assert.equal(state.reverts.length, 0);
  assert.equal(state.quarantined, undefined, 'quarantines live in their own durable coin_quarantines.json ledger');
  assert.equal(quarantines.quarantined.length, 1, 'digest confirmation during resync still preserves the epoch lock');
});
