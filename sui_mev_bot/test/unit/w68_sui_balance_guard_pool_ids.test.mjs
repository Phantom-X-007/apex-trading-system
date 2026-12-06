// Wave 68 (lane-b) fix round on PR #739 after the cross-vendor review of 22c0e6d0. Fully offline.
//
//   P1-1  The signer's balance-change guard can no longer be skipped: a dry run without a complete balance-change
//         list is refused before signing, the JSON-RPC client returns the list (or throws), and a GraphQL -> JSON-RPC
//         failover carries the same evidence.
//   P1-2  The gas-coin pool keys, compares, leases, refills and releases every object id in one canonical form, and
//         refuses one coin listed twice under two spellings.
//   P2    The spellings `normalizeSuiAddress` refuses (`0X` prefix, bare 64 hex) are refused by the pool too.
//
// The signer tests drive the real `makeSuiGraphqlClient` / `makeSuiRpc` / `createSuiStreamingTransport` code; only
// the HTTP layer (`fetch`) is a local stub, so the clients' own parsing and failover are what is under test.
import assert from 'node:assert/strict';
import test from 'node:test';

import { SuiGasCoinPoolN16 } from '../../gas_coin_pool_n16.mjs';
import { buildFrozenPtbExecutionRequest, createLiveSuiSigner, createSuiGasTelemetry } from '../../ptb_signer_seam.mjs';
import { encodeTransactionData, encodeTransactionKind, toBase58 } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, suiTransactionDigest, verifySuiTransactionSignature } from '../../sui_ed25519_signer.mjs';
import {
  MAX_BALANCE_CHANGES, createSuiStreamingTransport, makeSuiGraphqlClient, makeSuiRpc, normalizeCoinsPage,
  normalizeJsonRpcBalanceChanges,
} from '../../sui_rpc.mjs';

const NOW = 1_796_266_000_000;
const CHAIN = '35834a8a';
const GQL_URL = 'https://sui-gql.test/graphql';
const RPC_URL = 'https://sui-fullnode.test';
const addr = (byte) => `0x${byte.repeat(32)}`;
const KEY = createSuiEd25519Keypair(Buffer.alloc(32, 0x11)); // fixed test seed, never a funded key
const OPERATOR = KEY.address;
const TREASURY = addr('b7');
const PKG = addr('c1');
const SUI_FULL = `0x${'0'.repeat(63)}2::sui::SUI`;
const USDC = `${addr('d1')}::usdc::USDC`;
const GAS_COIN = addr('c3');
const GAS_DIGEST = toBase58(Buffer.alloc(32, 3));
const GAS_BUDGET = 5_000_000n;
const GAS_USED = { computationCost: '1000', storageCost: '2000', storageRebate: '500', nonRefundableStorageFee: '0' };
const NET_GAS = 2_500n;
const PROFIT = 20_000_000n;
const FLOOR = 10_000_000n;
const u64Le = (value) => {
  const out = Buffer.alloc(8);
  out.writeBigUInt64LE(BigInt(value));
  return out;
};

// One arbitrage-shaped PTB: run the route, read the profit coin's value (command 1), send the coin to the treasury.
const KIND_B64 = encodeTransactionKind({
  inputs: [{ kind: 'pure', type: 'u64', value: '1000' }, { kind: 'pure', type: 'address', value: TREASURY }],
  commands: [
    { kind: 'MoveCall', target: `${PKG}::arb::run`, typeArgs: [], args: [{ input: 0 }] },
    { kind: 'MoveCall', target: '0x2::coin::value', typeArgs: [SUI_FULL], args: [{ result: 0 }] },
    { kind: 'TransferObjects', objects: [{ result: 0 }], address: { input: 1 } },
  ],
}).toString('base64');
const TX_BYTES = encodeTransactionData({
  kindBytes: KIND_B64,
  sender: OPERATOR,
  gasData: { payment: [{ objectId: GAS_COIN, version: '700', digest: GAS_DIGEST }], owner: OPERATOR, price: '750', budget: GAS_BUDGET.toString() },
  expiration: { epoch: '700' },
});
const TX_B64 = TX_BYTES.toString('base64');
const TX_DIGEST = suiTransactionDigest(TX_BYTES);

/** The keeper's request shape. `profitChecked: false` is a caller that asks for no profit read (never the keeper). */
function request({ profitChecked = true } = {}) {
  return buildFrozenPtbExecutionRequest({
    chainIdentifier: CHAIN,
    sender: OPERATOR,
    treasury: TREASURY,
    bytes: KIND_B64,
    gasPrice: '750',
    gasBudgetMist: GAS_BUDGET,
    expiresAtMs: NOW + 5_000,
    checkpointSeq: 900n,
    gasCoinLease: {
      ptbId: 'ptb-1', leasedGasCoinId: GAS_COIN, leasedGasCoinVersion: 700n, leasedGasCoinDigest: GAS_DIGEST, leasedGasCoinBalanceMist: 2_000_000_000n,
    },
    epoch: 700n,
    ...(profitChecked ? { profitResult: 1, minProfitUnits: FLOOR, assetType: SUI_FULL } : {}),
  });
}

function liveSigner(rpc, { allowLegacyJsonRpc = false } = {}) {
  const gasTelemetry = createSuiGasTelemetry({ now: () => NOW });
  gasTelemetry.record(6_000_000_000n, NOW);
  return createLiveSuiSigner({
    config: { liveArmed: true, operator: OPERATOR, treasury: TREASURY, minOperatorSui: 1_000_000_000n, maxGasBudgetMist: GAS_BUDGET, stateDir: 'unused-offline-state' },
    rpc,
    keypair: KEY,
    gasTelemetry,
    env: {},
    haltFiles: [],
    lock: { ok: true, file: 'offline-test.lock', held: () => true, release: () => true },
    allowedPackages: [PKG],
    allowLegacyJsonRpc,
    now: () => NOW,
  });
}

// ----- HTTP stub: answers as the two services do, records every operation --------------------------------------------

const HTTP_ERROR = Symbol('http error');
const NO_FIELD = Symbol('reply without the balanceChanges field');
const honestRows = [[OPERATOR, SUI_FULL, (-NET_GAS).toString()], [TREASURY, SUI_FULL, PROFIT.toString()]];
const gqlRows = (rows, hasNextPage = false) => ({
  pageInfo: { hasNextPage },
  nodes: rows.map(([owner, coinType, amount]) => ({ owner: { address: owner }, coinType: { repr: coinType }, amount })),
});
const rpcRows = (rows) => rows.map(([owner, coinType, amount]) => ({ owner: { AddressOwner: owner }, coinType, amount }));
const gqlEffects = (extra = {}) => ({
  digest: TX_DIGEST,
  status: 'SUCCESS',
  executionError: null,
  checkpoint: null,
  gasEffects: { gasObject: null, gasSummary: GAS_USED },
  objectChanges: { pageInfo: { hasNextPage: false }, nodes: [] },
  ...extra,
});
/** GraphQL `simulateTransaction` reply; `balanceChanges` is the raw connection (`NO_FIELD` omits the key). */
const gqlDryRun = (balanceChanges = gqlRows(honestRows)) => ({
  simulateTransaction: {
    effects: gqlEffects(balanceChanges === NO_FIELD ? {} : { balanceChanges }),
    outputs: [
      { returnValues: [] },
      { returnValues: [{ value: { type: { repr: 'u64' }, bcs: u64Le(PROFIT).toString('base64') } }] },
      { returnValues: [] },
    ],
  },
});
/** JSON-RPC `sui_dryRunTransactionBlock` reply; `balanceChanges` is the raw field (`NO_FIELD` omits the key). */
const rpcDryRun = (balanceChanges = rpcRows(honestRows), status = 'success') => ({
  effects: { transactionDigest: TX_DIGEST, status: { status }, gasUsed: GAS_USED, mutated: [] },
  ...(balanceChanges === NO_FIELD ? {} : { balanceChanges }),
});

function network({ graphql = () => HTTP_ERROR, jsonRpc = () => HTTP_ERROR } = {}) {
  const log = [];
  const sent = [];
  const reply = (body) => ({ ok: true, json: async () => body });
  const fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    if (url.includes('/graphql')) {
      const op = /^(?:query|mutation)\s+(\w+)/.exec(body.query)[1];
      log.push(`gql:${op}`);
      if (op === 'ApexChainId') return reply({ data: { chainIdentifier: CHAIN } });
      if (op === 'ApexExecuteTransaction') sent.push({ via: 'graphql', tx: body.variables.transactionDataBcs, signatures: body.variables.signatures });
      const data = graphql(op, body);
      return data === HTTP_ERROR ? { ok: false, json: async () => ({}) } : reply({ data });
    }
    log.push(`rpc:${body.method}`);
    if (body.method === 'sui_getChainIdentifier') return reply({ jsonrpc: '2.0', id: body.id, result: CHAIN });
    if (body.method === 'sui_executeTransactionBlock') sent.push({ via: 'json-rpc', tx: body.params[0], signatures: body.params[1] });
    const result = jsonRpc(body.method, body.params);
    return result === HTTP_ERROR ? { ok: false, json: async () => ({}) } : reply({ jsonrpc: '2.0', id: body.id, result });
  };
  const count = (entry) => log.filter((row) => row === entry).length;
  return { fetch, log, sent, count };
}

const hybrid = (net) => createSuiStreamingTransport({ graphqlUrls: [GQL_URL], urls: [RPC_URL], fetch: net.fetch, now: () => NOW });

// =================================================================================================================
// P1-1  The balance-change guard is never skipped
// =================================================================================================================

test('P1-1 GraphQL truncation fails over to JSON-RPC with the balance changes, and the hidden operator loss is refused', async () => {
  // Reviewer case: the GraphQL list is truncated (hiding a 3 SUI operator loss); JSON-RPC answers the failover.
  const loss = [[OPERATOR, SUI_FULL, '-3000000000']];
  const net = network({
    graphql: (op) => (op === 'ApexSimulateExactTransaction' ? gqlDryRun(gqlRows(loss, true)) : HTTP_ERROR),
    jsonRpc: (method) => (method === 'sui_dryRunTransactionBlock' ? rpcDryRun(rpcRows(loss)) : HTTP_ERROR),
  });
  const transport = hybrid(net);
  const sim = await transport.simulateTransactionData(TX_B64);
  assert.deepEqual(sim.balanceChanges, [{ owner: OPERATOR, coinType: SUI_FULL, amount: '-3000000000' }], 'the failover keeps the evidence');
  assert.equal(sim.executed.digest, TX_DIGEST);

  const signer = liveSigner(transport);
  assert.deepEqual(await signer.prepare(request({ profitChecked: false })), { ok: false, reason: 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS' });
  assert.deepEqual(await signer.prepare(request()), { ok: false, reason: 'SIMULATION_RESULTS_MISSING' });
  assert.equal(net.sent.length, 0, 'nothing was signed or sent');
});

test('P1-1 the JSON-RPC client returns the dry run\'s complete balance changes or refuses to serve it', async () => {
  const served = async (balanceChanges, status) => {
    const net = network({ jsonRpc: () => rpcDryRun(balanceChanges, status) });
    const client = makeSuiRpc(RPC_URL, { fetch: net.fetch });
    return { client, net };
  };
  const honest = await served(rpcRows(honestRows));
  const sim = await honest.client.simulateTransactionData(TX_B64);
  assert.deepEqual(sim.balanceChanges, [
    { owner: OPERATOR, coinType: SUI_FULL, amount: '-2500' }, { owner: TREASURY, coinType: SUI_FULL, amount: PROFIT.toString() },
  ]);
  assert.ok(Object.isFrozen(sim.balanceChanges));
  assert.deepEqual(sim.results, [], 'a JSON-RPC dry run has no command return values');

  const row = { owner: { AddressOwner: OPERATOR }, coinType: SUI_FULL, amount: '-1' };
  const bad = [
    NO_FIELD, null, 'rows', {}, // the field is missing or not a list
    Array(MAX_BALANCE_CHANGES + 1).fill(row),
    [{ ...row, owner: { Shared: { initial_shared_version: 1 } } }], [{ ...row, owner: 'Immutable' }], [{ ...row, owner: OPERATOR }],
    [{ ...row, amount: '1e3' }], [{ ...row, amount: 1.5 }], [{ ...row, coinType: 'SUI' }], [null],
  ];
  for (const balanceChanges of bad) {
    const { client, net } = await served(balanceChanges);
    await assert.rejects(client.simulateTransactionData(TX_B64), /sui_dryRunTransactionBlock failed|balance change/);
    // 22c0e6d0 returned this dry run without the field and the signer then skipped its guard.
    assert.deepEqual(await liveSigner(client).prepare(request({ profitChecked: false })), { ok: false, reason: 'LIVE_SIMULATION_UNAVAILABLE' });
    assert.equal(net.sent.length, 0);
  }

  // Object-owned and consensus-owned coins are rows too; a failed dry run needs no rows to be refused on its status.
  assert.deepEqual(normalizeJsonRpcBalanceChanges([
    { owner: { ObjectOwner: '0x5' }, coinType: USDC, amount: 7 },
    { owner: { ConsensusAddressOwner: { owner: TREASURY, start_version: '3' } }, coinType: SUI_FULL, amount: '1' },
  ]), [{ owner: `0x${'0'.repeat(63)}5`, coinType: USDC, amount: '7' }, { owner: TREASURY, coinType: SUI_FULL, amount: '1' }]);
  const failed = await served(NO_FIELD, 'failure');
  assert.equal((await failed.client.simulateTransactionData(TX_B64)).balanceChanges, null);
  assert.deepEqual(await liveSigner(failed.client).prepare(request({ profitChecked: false })), { ok: false, reason: 'LIVE_SIMULATION_FAILED' });
});

test('P1-1 the live signer refuses a dry run whose balance changes are empty, missing, null or not a list', async () => {
  // Empty list from the real clients: with no profit floor 22c0e6d0 signed it.
  for (const client of [
    makeSuiGraphqlClient(GQL_URL, { fetch: network({ graphql: () => gqlDryRun(gqlRows([])) }).fetch }),
    makeSuiRpc(RPC_URL, { fetch: network({ jsonRpc: () => rpcDryRun([]) }).fetch }),
  ]) {
    assert.deepEqual((await client.simulateTransactionData(TX_B64)).balanceChanges, []);
    assert.deepEqual(await liveSigner(client).prepare(request({ profitChecked: false })), { ok: false, reason: 'LIVE_SIMULATION_BALANCE_CHANGES_EMPTY' });
  }
  const emptyGql = makeSuiGraphqlClient(GQL_URL, { fetch: network({ graphql: () => gqlDryRun(gqlRows([])) }).fetch });
  assert.deepEqual(await liveSigner(emptyGql).prepare(request()), { ok: false, reason: 'LIVE_SIMULATION_TREASURY_DELTA_BELOW_FLOOR' });

  // A transport that is not one of this folder's clients (they throw instead): the real GraphQL client's reply with
  // the field removed or replaced. Everything else about the dry run is healthy and profitable.
  const client = makeSuiGraphqlClient(GQL_URL, { fetch: network({ graphql: () => gqlDryRun() }).fetch });
  const ABSENT = Symbol('absent');
  const tampered = (value) => ({
    ...client,
    simulateTransactionData: async (b64) => {
      const { balanceChanges: _dropped, ...rest } = await client.simulateTransactionData(b64);
      return value === ABSENT ? rest : { ...rest, balanceChanges: value };
    },
  });
  for (const [value, reason] of [
    [ABSENT, 'LIVE_SIMULATION_BALANCE_CHANGES_MISSING'], [undefined, 'LIVE_SIMULATION_BALANCE_CHANGES_MISSING'],
    [null, 'LIVE_SIMULATION_BALANCE_CHANGES_MISSING'],
    ['rows', 'LIVE_SIMULATION_BALANCE_CHANGES_INVALID'], [{ nodes: [] }, 'LIVE_SIMULATION_BALANCE_CHANGES_INVALID'],
    [0, 'LIVE_SIMULATION_BALANCE_CHANGES_INVALID'],
    [[], 'LIVE_SIMULATION_BALANCE_CHANGES_EMPTY'],
  ]) {
    const signer = liveSigner(tampered(value));
    for (const profitChecked of [true, false]) {
      const expected = profitChecked && Array.isArray(value) ? 'LIVE_SIMULATION_TREASURY_DELTA_BELOW_FLOOR' : reason;
      assert.deepEqual(await signer.prepare(request({ profitChecked })), { ok: false, reason: expected }, `${String(value)} / ${profitChecked}`);
    }
  }
});

test('P1-1 a healthy profitable route still prepares, signs and submits on the GraphQL path', async () => {
  const net = network({
    graphql: (op) => (op === 'ApexSimulateExactTransaction' ? gqlDryRun()
      : op === 'ApexExecuteTransaction' ? { executeTransaction: { effects: gqlEffects({ checkpoint: { sequenceNumber: 901 } }) } } : HTTP_ERROR),
    jsonRpc: () => rpcDryRun(),
  });
  const signer = liveSigner(hybrid(net));
  const req = request();
  const prepared = await signer.prepare(req);
  assert.equal(prepared.ok, true, prepared.reason);
  assert.equal(prepared.txDigest, TX_DIGEST);
  assert.equal(prepared.txBytesB64, TX_B64);
  assert.equal(prepared.simulatedProfitUnits, PROFIT.toString());
  assert.equal(net.count('gql:ApexSimulateExactTransaction'), 1, 'one dry run round trip');
  assert.equal(net.count('rpc:sui_dryRunTransactionBlock'), 0, 'GraphQL answered: JSON-RPC is not asked');
  const outcome = await signer.signAndExecute(req, prepared);
  assert.deepEqual([outcome.status, outcome.digest, outcome.checkpoint], ['success', TX_DIGEST, '901']);
  assert.equal(net.sent.length, 1, 'exactly one submission');
  assert.deepEqual([net.sent[0].via, net.sent[0].tx], ['graphql', TX_B64]);
  assert.equal(verifySuiTransactionSignature(TX_B64, net.sent[0].signatures[0], { expectedAddress: OPERATOR }), true);

  // The guard that ran is the real one: the same route with the treasury short of the floor, or the operator
  // losing another coin, is refused on the same path.
  for (const [rows, reason] of [
    [[[OPERATOR, SUI_FULL, '-2500'], [TREASURY, SUI_FULL, (FLOOR - 1n).toString()]], 'LIVE_SIMULATION_TREASURY_DELTA_BELOW_FLOOR'],
    [[...honestRows, [OPERATOR, USDC, '-1']], 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS'],
    [[[OPERATOR, SUI_FULL, (-(GAS_BUDGET + 1n)).toString()], honestRows[1]], 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS'],
  ]) {
    const bad = network({ graphql: () => gqlDryRun(gqlRows(rows)) });
    assert.deepEqual(await liveSigner(hybrid(bad)).prepare(request()), { ok: false, reason });
    assert.equal(bad.sent.length, 0);
  }
});

test('P1-1 JSON-RPC path: the guard runs on its balance changes; a profit-checked route is still not signable there', async () => {
  const world = (rows = honestRows) => network({
    jsonRpc: (method) => (method === 'sui_dryRunTransactionBlock' ? rpcDryRun(rpcRows(rows))
      : method === 'sui_executeTransactionBlock' ? { digest: TX_DIGEST, effects: { status: { status: 'success' }, gasUsed: GAS_USED, mutated: [] } } : HTTP_ERROR),
  });
  const jsonRpcOnly = (net) => createSuiStreamingTransport({ urls: [RPC_URL], fetch: net.fetch, now: () => NOW });

  // A request without a profit read (not the keeper's) prepares, signs and submits once over JSON-RPC.
  const net = world();
  const signer = liveSigner(jsonRpcOnly(net), { allowLegacyJsonRpc: true });
  const req = request({ profitChecked: false });
  const prepared = await signer.prepare(req);
  assert.equal(prepared.ok, true, prepared.reason);
  assert.equal(prepared.txDigest, TX_DIGEST);
  const outcome = await signer.signAndExecute(req, prepared);
  assert.deepEqual([outcome.status, outcome.digest], ['success', TX_DIGEST]);
  assert.equal(net.sent.length, 1, 'exactly one submission');
  assert.deepEqual([net.sent[0].via, net.sent[0].tx], ['json-rpc', TX_B64]);
  assert.equal(verifySuiTransactionSignature(TX_B64, net.sent[0].signatures[0], { expectedAddress: OPERATOR }), true);

  // The keeper's profit-checked request needs the command results a JSON-RPC dry run cannot give (unchanged).
  const profitChecked = world();
  assert.deepEqual(await liveSigner(jsonRpcOnly(profitChecked), { allowLegacyJsonRpc: true }).prepare(request()),
    { ok: false, reason: 'SIMULATION_RESULTS_MISSING' });
  assert.equal(profitChecked.sent.length, 0);

  // The guard is live on this path: one MIST over the gas budget, or another coin leaving the operator, is refused.
  for (const rows of [[[OPERATOR, SUI_FULL, (-(GAS_BUDGET + 1n)).toString()]], [...honestRows, [OPERATOR, USDC, '-1']]]) {
    const bad = world(rows);
    assert.deepEqual(await liveSigner(jsonRpcOnly(bad), { allowLegacyJsonRpc: true }).prepare(req),
      { ok: false, reason: 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS' });
    assert.equal(bad.sent.length, 0);
  }
});

test('P1-1 one GraphQL miss does not pin later exact dry runs to the transport without command results', async () => {
  let graphqlDown = true;
  const net = network({
    graphql: (op) => (op === 'ApexSimulateExactTransaction' && !graphqlDown ? gqlDryRun() : HTTP_ERROR),
    jsonRpc: () => rpcDryRun(),
  });
  const transport = hybrid(net);
  const signer = liveSigner(transport);
  // GraphQL is down: JSON-RPC answers with balance changes but no command results, so the keeper's route waits.
  assert.deepEqual(await signer.prepare(request()), { ok: false, reason: 'SIMULATION_RESULTS_MISSING' });
  assert.equal(net.count('rpc:sui_dryRunTransactionBlock'), 1);
  assert.equal(transport.getTelemetry().failovers, 1);
  // GraphQL is back: it is asked first again (22c0e6d0 kept asking JSON-RPC and refused every route).
  graphqlDown = false;
  const prepared = await signer.prepare(request());
  assert.equal(prepared.ok, true, prepared.reason);
  assert.equal(prepared.simulatedProfitUnits, PROFIT.toString());
  assert.equal(net.count('rpc:sui_dryRunTransactionBlock'), 1, 'JSON-RPC was not asked again');
});

// =================================================================================================================
// P1-2 / P2  One canonical id rule in the gas-coin pool
// =================================================================================================================

const ENV = { SUI_MEV_LIVE_ARMED: '0' };
const BUDGET = 50_000_000n;
const full = (tail) => `0x${tail.toLowerCase().padStart(64, '0')}`;
const coin = (coinId, version = 10n) => ({ coinId, version, digest: 'D1', balanceMist: 2_000_000_000n });
const lease = (pool, ptbId, extra = {}) => pool.reservePtb({ ptbId, requiredGasBudgetMist: BUDGET, env: ENV, ...extra });
const refusal = (code) => (err) => err?.name === 'SuiGasPoolError' && err.code === code;

test('P1-2 constructor: two spellings of one gas coin are refused, one spelling is stored canonically', () => {
  const lower = full('abcd');
  const upper = `0x${'0'.repeat(60)}ABCD`;
  const aliases = [lower, upper, '0xabcd', '0xABCD', ` ${lower} `, '0x0abcd'];
  for (const a of aliases) {
    for (const b of aliases) {
      assert.throws(() => new SuiGasCoinPoolN16({ coins: [coin(a), coin(b)], env: ENV }), refusal('DUPLICATE_COIN_ID'), `${a} + ${b}`);
    }
  }
  // 22c0e6d0 accepted these three as three coins and leased all of them at once.
  assert.throws(() => new SuiGasCoinPoolN16({ coins: [coin(lower), coin(upper), coin('0xabcd')], env: ENV }), refusal('DUPLICATE_COIN_ID'));

  for (const spelling of aliases) {
    const pool = new SuiGasCoinPoolN16({ coins: [coin(spelling)], env: ENV });
    assert.equal(pool.poolStatus().poolSizeN, 1);
    const first = lease(pool, 'p1');
    assert.equal(first.reserved, true);
    assert.equal(first.leasedGasCoinId, lower, 'the lease names the canonical id');
    assert.deepEqual(lease(pool, 'p2').reasons, ['SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED'], 'one coin, one lease');
  }

  // A gas coin can never also be locked as an owned object, whatever the spelling.
  const pool = new SuiGasCoinPoolN16({ coins: [coin(upper), coin(addr('c2'))], env: ENV });
  for (const spelling of [lower, upper, '0xabcd']) {
    assert.deepEqual(lease(pool, `m-${spelling}`, { ownedObjects: [[spelling, 10n]] }).reasons, ['SUI_GAS_COIN_MANUAL_OWNED_CONFLICT']);
  }
  assert.equal(pool.resyncCoins([{ coinId: '0xabcd', version: 12n, digest: 'D12', balanceMist: 2_500_000_000n }]).resynced, 1);

  // Distinct coins are untouched: three coins, three concurrent leases, three canonical ids.
  const three = new SuiGasCoinPoolN16({ coins: [coin('0xa1'), coin('0xA2'), coin(full('a3'))], env: ENV });
  const leased = ['p1', 'p2', 'p3'].map((id) => lease(three, id));
  assert.deepEqual(leased.map((row) => row.reserved), [true, true, true]);
  assert.deepEqual(leased.map((row) => row.leasedGasCoinId).sort(), [full('a1'), full('a2'), full('a3')]);
});

test('P1-2 fromChain: a listing that names one coin twice is refused through both real clients', async () => {
  const lower = full('c1c1');
  const other = full('c2c2');
  const owner = addr('0a');
  const coinNode = (address, canonical) => ({
    address,
    version: '5',
    digest: GAS_DIGEST,
    contents: { type: { repr: '0x2::coin::Coin<0x2::sui::SUI>' }, bcs: Buffer.concat([Buffer.from(canonical.slice(2), 'hex'), u64Le(2_000_000_000n)]).toString('base64') },
  });
  const coinRow = (coinObjectId) => ({ coinObjectId, version: '5', digest: GAS_DIGEST, balance: '2000000000' });
  const viaGraphql = (nodes) => makeSuiGraphqlClient(GQL_URL, {
    fetch: network({ graphql: () => ({ address: { objects: { pageInfo: { hasNextPage: false, endCursor: null }, nodes } } }) }).fetch,
  });
  const viaJsonRpc = (data) => makeSuiRpc(RPC_URL, { fetch: network({ jsonRpc: () => ({ data, hasNextPage: false, nextCursor: null }) }).fetch });

  // 22c0e6d0 built a two-coin pool from each of these listings of ONE coin.
  for (const alias of ['0xc1c1', `0x${'0'.repeat(60)}C1C1`, lower]) {
    await assert.rejects(SuiGasCoinPoolN16.fromChain(viaGraphql([coinNode(lower, lower), coinNode(alias, lower)]), { owner, env: ENV }), refusal('DUPLICATE_COIN_ID'), alias);
    await assert.rejects(SuiGasCoinPoolN16.fromChain(viaJsonRpc([coinRow(lower), coinRow(alias)]), { owner, env: ENV }), refusal('DUPLICATE_COIN_ID'), alias);
  }
  // Split across two pages of a hand-rolled listing, and below the balance floor: still one coin listed twice.
  const pages = [{ data: [coinRow(lower)], hasNextPage: true, nextCursor: '1' }, { data: [{ ...coinRow('0xC1C1'), balance: '1' }], hasNextPage: false }];
  await assert.rejects(SuiGasCoinPoolN16.fromChain({ suix_getCoins: async (_o, _t, cursor) => pages[cursor ? 1 : 0] }, { owner, env: ENV }), refusal('DUPLICATE_COIN_ID'));

  // A healthy listing loads, in canonical form, whatever spelling the node used.
  assert.deepEqual(normalizeCoinsPage({ data: [coinRow('0xC1C1')] }).data[0].coinObjectId, lower);
  for (const client of [viaGraphql([coinNode('0xc1c1', lower), coinNode(other, other)]), viaJsonRpc([coinRow('0xC1C1'), coinRow(other)])]) {
    const pool = await SuiGasCoinPoolN16.fromChain(client, { owner, env: ENV });
    assert.equal(pool.poolStatus().poolSizeN, 2);
    assert.deepEqual([lease(pool, 'p1').leasedGasCoinId, lease(pool, 'p2').leasedGasCoinId].sort(), [lower, other]);
  }
});

test('P1-2 refillCoin and releasePtb find a coin or owned object under any accepted spelling', () => {
  const cafe = full('cafe');
  const refillPool = new SuiGasCoinPoolN16({ coins: [coin(cafe)], env: ENV });
  // 22c0e6d0: [UNKNOWN_GAS_COIN] unknown gas coinId 0xCAFE
  const refilled = refillPool.refillCoin({ coinId: '0xCAFE', addedMist: 100n, env: ENV });
  assert.deepEqual([refilled.coinId, refilled.balanceMist], [cafe, 2_000_000_100n]);
  assert.throws(() => refillPool.refillCoin({ coinId: '0xbeef', addedMist: 1n, env: ENV }), refusal('UNKNOWN_GAS_COIN'));

  const beef = full('beef');
  const gasEffects = { gasObject: { reference: { objectId: addr('c1'), version: '11', digest: 'D2' } } };
  const pool = new SuiGasCoinPoolN16({ coins: [coin(addr('c1')), coin(addr('c2'))], env: ENV });
  assert.equal(lease(pool, 'p-bump', { ownedObjects: [[beef, 5n]] }).reserved, true);
  // Two spellings of one object in the caller's map: refused before the lease is touched.
  assert.throws(() => pool.releasePtb({ ptbId: 'p-bump', settled: true, bumpedOwnedVersions: { '0xbeef': 7n, '0xBEEF': 8n }, effects: gasEffects, env: ENV }), refusal('DUPLICATE_OBJECT_ID'));
  assert.equal(pool.activeLeaseCount(), 1);
  // 22c0e6d0 missed this key and quarantined the object for nothing.
  const released = pool.releasePtb({ ptbId: 'p-bump', gasSpentMist: 1000n, settled: true, bumpedOwnedVersions: { '0xBEEF': 7n }, effects: gasEffects, env: ENV });
  assert.equal(released.released, true);
  assert.equal(pool.poolStatus().quarantinedOwnedObjects, 0);
  assert.deepEqual(lease(pool, 'p-stale', { ownedObjects: [['0xBEEF', 5n]] }).reasons, ['SUI_OWNED_OBJECT_STALE_VERSION']);
  assert.equal(lease(pool, 'p-next', { ownedObjects: [['0xbeef', 7n]] }).reserved, true, 'the bumped version is usable at once');
  assert.deepEqual(lease(pool, 'p-twice', { ownedObjects: [[beef, 7n]] }).reasons, ['SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT']);
});

test('P2 the 0X prefix and the bare 64-hex spelling are refused at every door of the pool', async () => {
  const dead = full('dead');
  const refused = [`0X${'0'.repeat(60)}dead`, `${'0'.repeat(60)}dead`, '0Xdead', `${'0'.repeat(60)}DEAD`];
  const pool = new SuiGasCoinPoolN16({ coins: [coin(addr('c1')), coin(addr('c2')), coin(addr('c3'))], env: ENV });
  assert.equal(lease(pool, 'o1', { ownedObjects: [[dead, 5n]], sharedObjects: [[full('feed'), 1n, true]] }).reserved, true);
  for (const id of refused) {
    const invalid = refusal('INVALID_OBJECT_ID');
    assert.throws(() => new SuiGasCoinPoolN16({ coins: [coin(id)], env: ENV }), invalid, id);
    // 22c0e6d0 leased a second and a third gas coin against the same owned object here. A reservation is rejected,
    // not thrown, so one bad candidate cannot abort a keeper tick that already holds other leases.
    for (const objects of [{ ownedObjects: [[id, 5n]] }, { ownedObjects: [{ objectId: id, version: 5n }] }, { sharedObjects: [[id, 1n, true]] },
      { ownedObjects: [[full('f00d'), 1n]], sharedObjects: [{ objectId: id, mutable: false }] }]) {
      const rejected = lease(pool, `refused-${id}`, objects);
      assert.deepEqual([rejected.reserved, rejected.failClosed, rejected.reasons], [false, true, ['SUI_OBJECT_ID_SPELLING_REFUSED']], id);
      assert.equal(rejected.leasedGasCoinId, null);
    }
    assert.throws(() => pool.refillCoin({ coinId: id, addedMist: 1n, env: ENV }), invalid, id);
    assert.throws(() => pool.resyncCoins([{ coinId: id, version: 12n, digest: 'D', balanceMist: 1n }]), invalid, id);
    assert.throws(() => pool.resyncOwnedObject(id, 9n), invalid, id);
    assert.throws(() => pool.releasePtb({ ptbId: 'o1', settled: true, bumpedOwnedVersions: { [id]: 9n }, env: ENV }), invalid, id);
    await assert.rejects(SuiGasCoinPoolN16.loadCoinsByIds({ multiGetObjects: async () => [] }, [id]), invalid, id);
    await assert.rejects(SuiGasCoinPoolN16.fromChain({
      suix_getCoins: async () => ({ data: [{ coinObjectId: id, version: '5', digest: 'D1', balance: '2000000000' }], hasNextPage: false }),
    }, { owner: addr('0a'), env: ENV }), invalid, id);
  }
  assert.equal(pool.activeLeaseCount(), 1, 'no refused spelling took a lease or released one');
  assert.equal(pool.poolStatus().availableGasCoins, 2);

  // Offline-fixture labels are not object ids and still work as before.
  const fixture = new SuiGasCoinPoolN16({ offlineFixture: true, env: ENV });
  const labelled = lease(fixture, 'f1', { ownedObjects: [['sui_owned_vault_0', 10n]], sharedObjects: [['sui_shared_pool_0', 100n, true]] });
  assert.deepEqual([labelled.reserved, labelled.leasedGasCoinId], [true, 'sui_gas_coin_00']);
});
