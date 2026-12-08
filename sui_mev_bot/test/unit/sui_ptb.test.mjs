import { mkdtempSync, readFileSync, rmSync, writeFileSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import assert from 'node:assert/strict';
import { makeFailoverSuiRpc, makeSuiRpc, redactUrl, rpcUrlsFromEnv } from '../../sui_rpc.mjs';
import {
  buildDeepBookLstArbPtb, buildLendingLiquidationPtb, encodePtb, evaluatePtbProfitability,
  evaluateShioBid, validateHotPotatoBalance,
} from '../../ptb_builder.mjs';
import { createSuiBreaker, createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';

const SUI = '0x2::sui::SUI';
const LST = '0x9::lst::LST';
const TREASURY = `0x${'b'.repeat(64)}`;
const OPERATOR = `0x${'a'.repeat(64)}`;
const NOW = 1_795_737_600_000;
const GAS = { computationCost: '100', storageCost: '20', storageRebate: '40' };
const flash = {
  packageId: '0x5', pool: { objectId: '0x12', initialSharedVersion: '2', mutable: true },
  baseType: SUI, quoteType: '0x8::usdc::USDC', side: 'base', amount: '10000',
};
const stage = (name, inputType, outputType) => ({
  inputType, outputType,
  calls: [{ target: `0x14::protocol::${name}`, args: ['$coin'] }],
});
const plan = (overrides = {}) => ({
  flash, treasury: TREASURY, minProfitUnits: '200', protocol: 'spring_sui', dex: 'cetus',
  direction: 'discount', conversion: stage('unstake', LST, SUI), swap: stage('swap', SUI, LST),
  ...overrides,
});
const build = (overrides) => buildDeepBookLstArbPtb(plan(overrides));

function rpcFixture(respond) {
  const seen = [];
  const fetch = async (url, init) => {
    const request = JSON.parse(init.body);
    seen.push({ url, request, init });
    const result = await respond(url, request.method, request.params);
    return { ok: true, json: async () => ({ jsonrpc: '2.0', id: request.id, result }) };
  };
  return { fetch, seen };
}

test('redacts URLs and tolerates only configured HTTPS or HTTP RPC endpoints', () => {
  const secrets = 'https://u:pw@[::1]:443/v1/aSecret?token=qSecret#fSecret';
  const safe = redactUrl(`failed ${secrets} api_key=anotherSecret\nBearer tokenValue`);
  assert.match(safe, /https:\/\/\[::1\]/);
  for (const secret of ['pw', 'aSecret', 'qSecret', 'fSecret', 'anotherSecret', 'tokenValue', '\n']) {
    assert.ok(!safe.includes(secret));
  }
  assert.equal(redactUrl('wss:\\/\\/u:p@host.tld/path/hidden'), '[redacted URL]');
  assert.ok(!redactUrl('https%3A%2F%2Fexample.test%2Fsecret').includes('secret'));
  // Wave 58: default is Sui GraphQL mainnet; the retired public JSON-RPC host needs an explicit override.
  assert.deepEqual(rpcUrlsFromEnv({}), ['https://graphql.mainnet.sui.io/graphql']);
  assert.throws(() => rpcUrlsFromEnv({ APEX_SUI_RPC_URL: 'https://fullnode.mainnet.sui.io:443' }), /retired public JSON-RPC/);
  assert.deepEqual(
    rpcUrlsFromEnv({ APEX_SUI_RPC_URL: 'https://fullnode.mainnet.sui.io:443', APEX_SUI_ALLOW_LEGACY_JSONRPC: '1' }),
    ['https://fullnode.mainnet.sui.io:443'],
  );
  assert.deepEqual(rpcUrlsFromEnv({ APEX_SUI_RPC_URLS: ' https://a.test,\nhttps://b.test https://a.test ' }),
    ['https://a.test', 'https://b.test']);
  assert.throws(() => rpcUrlsFromEnv({ APEX_SUI_RPC_URL: 'ftp://rpc.test/secret' }), /RPC URL/);
});

test('verifies chain before use and drops incompatible and unreachable endpoints', async () => {
  const fixture = rpcFixture((url, method) => {
    if (url.includes('down')) throw new Error('transport secret');
    if (method === 'sui_getChainIdentifier') return url.includes('wrong') ? '4c78adac' : '35834a8a';
    if (url.includes('primary')) throw new Error('https://rpc.test/secret');
    return '42';
  });
  const rpc = makeFailoverSuiRpc(['https://wrong.test', 'https://down.test', 'https://primary.test',
    'https://secondary.test'], { fetch: fixture.fetch });
  assert.equal(await rpc.sui_getLatestCheckpointSequenceNumber(), '42');
  assert.equal(await rpc.sui_getReferenceGasPrice(), '42');
  assert.equal(await rpc.sui_getChainIdentifier(), '35834a8a');
  assert.deepEqual(fixture.seen.filter(({ request }) => request.method === 'suix_getReferenceGasPrice')
    .map(({ url }) => new URL(url).hostname), ['secondary.test']);
  assert.equal(fixture.seen.filter(({ url }) => /wrong|down/.test(url)).length, 2);
});

test('single endpoint rejects wrong chains and protocol errors without reflecting provider text', async () => {
  const testnet = rpcFixture((_url, method) => method === 'sui_getChainIdentifier' ? '4c78adac' : []);
  await assert.rejects(makeSuiRpc('https://test.test', { fetch: testnet.fetch }).sui_multiGetObjects([]),
    /chain/);
  const rpc = makeSuiRpc('https://test.test', { fetch: testnet.fetch, chainIdentifier: '4c78adac' });
  assert.deepEqual(await rpc.sui_multiGetObjects(['0x1'], { showType: true }), []);
  await rpc.suix_getDynamicFields('0x2', null, 10);
  await rpc.sui_devInspectTransactionBlock(OPERATOR, 'AA==', '750');
  assert.deepEqual(testnet.seen.at(-2).request.params, ['0x2', null, 10]);
  assert.deepEqual(testnet.seen.at(-1).request.params, [OPERATOR, 'AA==', '750']);
  const broken = makeSuiRpc('https://broken.test/token', { fetch: async (_url, init) => {
    const { id, method } = JSON.parse(init.body);
    return { ok: true, json: async () => method === 'sui_getChainIdentifier'
      ? { jsonrpc: '2.0', id, result: '35834a8a' }
      : { jsonrpc: '2.0', id, error: { message: 'echoed-secret' } } };
  } });
  await assert.rejects(broken.sui_getReferenceGasPrice(), (error) => !error.message.includes('secret'));
});

test('compiles both LST directions, base and quote flash loans, and sweeps after repayment', () => {
  const discount = build();
  assert.deepEqual(discount.commands.map(({ kind }) => kind), ['MoveCall', 'MoveCall', 'MoveCall',
    'SplitCoins', 'MoveCall', 'SplitCoins', 'MergeCoins', 'MoveCall', 'TransferObjects']);
  assert.deepEqual(discount.commands.slice(0, 3).map(({ target }) => target.split('::').at(-1)),
    ['borrow_flashloan_base', 'swap', 'unstake']);
  assert.match(discount.commands[4].target, /return_flashloan_base$/);
  assert.deepEqual(discount.commands[4].args[2], { result: 0, index: 1 });
  assert.equal(discount.inputs[discount.commands.at(-1).address.input].value, TREASURY);
  const premium = build({ protocol: 'haedal', direction: 'premium',
    flash: { ...flash, side: 'quote', quoteType: SUI, baseType: LST },
    conversion: stage('mint', SUI, LST), swap: stage('sell', LST, SUI) });
  assert.deepEqual(premium.commands.slice(0, 3).map(({ target }) => target.split('::').at(-1)),
    ['borrow_flashloan_quote', 'mint', 'sell']);
  assert.match(premium.commands[4].target, /return_flashloan_quote$/);
  assert.equal(validateHotPotatoBalance(premium), true);
  assert.equal(encodePtb(premium), encodePtb(structuredClone(premium)));
  assert.equal(Buffer.from(encodePtb(premium), 'base64')[0], 0);
  assert.throws(() => build({ minProfitUnits: 0n }), /minimum profit/);
  assert.throws(() => build({ flash: { ...flash, amount: 0n } }), /borrow amount/);
  assert.throws(() => build({ direction: 'premium' }), /route asset/);
});

test('rejects forged, missing, duplicate or mismatched flash-loan receipt references', () => {
  const ptb = build();
  const mutate = (edit) => {
    const copy = structuredClone(ptb);
    edit(copy.commands);
    return copy;
  };
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].target = '0x5::pool::insert'; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].target = '0x5::pool::return_flashloan_quote'; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].target = '0x6::pool::return_flashloan_base'; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].args[2].index = 0; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].args[0] = { input: 1 }; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].typeArgs.reverse(); })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[4].args[1] = { result: 0, index: 0 }; })), /repayment/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[1].args[0].index = 1; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds[1].args[0] = { result: 0 }; })), /receipt/);
  assert.throws(() => validateHotPotatoBalance(mutate((cmds) => { cmds.push(cmds[4]); })), /receipt/);
  assert.throws(() => validateHotPotatoBalance({ commands: Array(1025).fill(ptb.commands[0]) }), /1,024/);
  assert.throws(() => validateHotPotatoBalance({ inputs: [], commands: [] }), /1,024/);
});

test('builds liquidation and Bucket PSM routes with multi-hop unwind', () => {
  for (const protocol of ['current', 'suilend', 'navi', 'fluid_sui', 'bucket_v2']) {
    const ptb = buildLendingLiquidationPtb({ flash, treasury: TREASURY, minProfitUnits: 10n,
      protocol, liquidation: stage('liquidate', SUI, LST), unwind: [stage('sell', LST, SUI)] });
    assert.equal(validateHotPotatoBalance(ptb), true);
    assert.match(ptb.commands[1].target, /liquidate$/);
    assert.match(ptb.commands[2].target, /sell$/);
  }
  const bucket = buildLendingLiquidationPtb({ flash, treasury: TREASURY, minProfitUnits: 10n,
    protocol: 'bucket_v2', action: 'psm', liquidation: stage('swap_psm', SUI, LST),
    unwind: [stage('to_base', LST, flash.quoteType), stage('to_sui', flash.quoteType, SUI)] });
  assert.match(bucket.commands[1].target, /swap_psm$/);
  assert.match(bucket.commands[3].target, /to_sui$/);
});

test('encodes TransactionKind, pure u64, vector type tags and input references in Sui BCS order', () => {
  const command = { kind: 'MoveCall', target: '0x2::foo::bar', typeArgs: ['vector<u64>'], args: [{ input: 0 }] };
  const inputs = [{ kind: 'pure', type: 'u64', value: '9007199254740993' }];
  const bytes = Buffer.from(encodePtb({ inputs, commands: [command] }), 'base64');
  assert.equal(bytes.toString('hex'), [
    '00', '01', '00', '08', '0100000000002000',
    '01', '00', '00'.repeat(31) + '02', '03666f6f', '03626172', '01', '0602', '01', '010000',
  ].join(''));
  assert.equal(validateHotPotatoBalance({ inputs, commands: Array(1024).fill(command) }), true);
  assert.throws(() => encodePtb({ inputs, commands: new Array(2) }), /command/);
  assert.throws(() => encodePtb({ inputs, commands: [{ ...command, typeArgs: ['vector<u64>?'] }] }), /type/);
});

test('values exact MIST, storage refunds, bid headroom and stale inputs', () => {
  const quote = { grossEdgeMist: '900719925474099300', minNetProfitMist: '100', gasUsed: GAS,
    shioBidBps: '1250', nowMs: NOW, checkpointMs: NOW - 100, oracleMs: NOW - 250,
    maxAgeMs: 5000 };
  const result = evaluatePtbProfitability(quote);
  assert.equal(result.ok, true);
  assert.equal(result.gasMist, 80n);
  assert.equal(result.directNetMist, 900719925474099220n);
  assert.equal(result.shio.bidMist, 112589990684262412n);
  assert.equal(result.shioNetMist, 788129934789836808n);
  assert.equal(evaluateShioBid({ grossEdgeMist: 150n, gasMist: 30n, minNetProfitMist: 100n, bidBps: 10000n }).bidMist, 20n);
  assert.equal(evaluateShioBid({ grossEdgeMist: 20n, gasMist: -10n, minNetProfitMist: 1n, bidBps: 10000n }).bidMist, 20n);
  assert.equal(evaluatePtbProfitability({ ...quote, gasUsed: { ...GAS, storageRebate: '140' } }).gasMist, -20n);
  for (const patch of [{ grossEdgeMist: 1n }, { oracleMs: NOW - 5001 }, { nowMs: NaN },
    { checkpointMs: NOW + 1 }, { gasUsed: { computationCost: '0' } }, { grossEdgeMist: 0n },
    { gasUsed: { ...GAS, storageCost: -1n } }, { grossEdgeMist: Number(quote.grossEdgeMist) }]) {
    assert.equal(evaluatePtbProfitability({ ...quote, ...patch }).ok, false);
  }
});

function temp(t) {
  const root = mkdtempSync(join(process.env.TEMP ?? process.env.TMPDIR ?? '/tmp', 'sui-ptb-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

test('rolling revert gas persists, expires, and installs a latched HALT at its threshold', (t) => {
  const stateDir = temp(t);
  const opts = { stateDir, limitMist: 100n, windowMs: 1000 };
  let breaker = createSuiBreaker(opts);
  assert.equal(breaker.recordRevert(60n, NOW).blocked, false);
  breaker = createSuiBreaker(opts);
  assert.equal(breaker.status(NOW).spentMist, 60n);
  assert.equal(breaker.status(NOW + 1001).spentMist, 0n);
  assert.equal(breaker.recordRevert(60n, NOW + 1002).blocked, false);
  assert.equal(breaker.recordRevert(40n, NOW + 1010).blocked, true);
  assert.match(readFileSync(join(stateDir, 'HALT'), 'utf8'), /revert gas/);
  assert.equal(createSuiBreaker(opts).status(NOW + 2000).blocked, true);
});

test('corruption and failed HALT writes block progress across restart', (t) => {
  const stateDir = temp(t);
  const opts = { stateDir, limitMist: 100n, windowMs: 1000,
    writeHalt: () => { throw new Error('cannot write https://rpc.test/secret'); } };
  const breaker = createSuiBreaker(opts);
  assert.equal(breaker.recordRevert(100n, NOW).reason, 'HALT_WRITE_FAILED');
  assert.equal(breaker.status(NOW + 2000).blocked, true);
  assert.equal(createSuiBreaker(opts).status(NOW + 2000).blocked, true);
  writeFileSync(join(stateDir, 'breaker_state.json'), '{broken');
  assert.equal(createSuiBreaker(opts).status(NOW).blocked, true);
});

function keeperFixture(t, env = {}, overrides = {}) {
  const stateDir = temp(t);
  const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir, ...env });
  const profitBytes = Buffer.alloc(8);
  profitBytes.writeBigUInt64LE(500n);
  const result = { effects: { status: { status: 'success' }, gasUsed: GAS }, results: [] };
  result.results[7] = { returnValues: [[Array.from(profitBytes), 'u64']] };
  const calls = [];
  const rpc = {
    sui_getChainIdentifier: async () => '35834a8a',
    sui_getLatestCheckpointSequenceNumber: async () => '42',
    sui_getCheckpoint: async () => ({ sequenceNumber: '42', timestampMs: String(NOW - 10) }),
    sui_getReferenceGasPrice: async () => '750',
    suix_getBalance: async () => ({ totalBalance: '1000000000', coinType: SUI }),
    sui_devInspectTransactionBlock: async (...args) => { calls.push(args); return result; },
    // Wave 58: real on-chain gas coin refs (never invented ids) for a configured operator
    suix_getCoins: async () => ({
      data: [
        { coinObjectId: '0x' + 'c1'.repeat(32), version: '101', digest: 'CoinDigest101', balance: '2000000000' },
        { coinObjectId: '0x' + 'c2'.repeat(32), version: '202', digest: 'CoinDigest202', balance: '2000000000' },
      ],
      nextCursor: null,
      hasNextPage: false,
    }),
    ...overrides,
  };
  const candidates = async () => [{ kind: 'lst', plan: plan(), checkpoint: '42', oracleMs: NOW - 50,
    valuation: { numerator: '1', denominator: '1' } }];
  return { config, calls, result, stateDir, rpc, candidates, now: () => NOW };
}

test('dry run coalesces, simulates canonical PTB bytes, writes status and never calls external signer', async (t) => {
  const fixture = keeperFixture(t);
  let signed = 0;
  const keeper = createSuiKeeper({ ...fixture, verifyTreasury: async () => true,
    signer: async () => { signed += 1; } });
  const first = keeper.tick();
  assert.equal(first, keeper.tick());
  const status = await first;
  assert.equal(status.mode, 'DRY_RUN_SUI_PTB_KEEPER');
  assert.equal(status.reason, 'SCAN_COMPLETE');
  assert.equal(status.profitable, 1);
  assert.equal(status.simulated, 1);
  assert.equal(signed, 0);
  assert.deepEqual(fixture.calls[0], [OPERATOR, encodePtb(build()), '750']);
  assert.match(readFileSync(join(fixture.stateDir, 'keeper_status.json'), 'utf8'), /SCAN_COMPLETE/);
  assert.match(readFileSync(join(fixture.stateDir, 'sui_events.jsonl'), 'utf8'), /SCAN_COMPLETE/);
});

test('HALT, stale checkpoint, low balance and absent external owner gates prevent execution', async (t) => {
  const halted = keeperFixture(t);
  mkdirSync(join(halted.stateDir, 'HALT'));
  assert.equal((await createSuiKeeper(halted).tick()).reason, 'HALT');
  assert.equal(halted.calls.length, 0);
  const stale = keeperFixture(t, {}, { sui_getCheckpoint: async () => ({ sequenceNumber: '42', timestampMs: String(NOW - 6000) }) });
  assert.equal((await createSuiKeeper(stale).tick()).reason, 'STALE_CHECKPOINT');
  assert.equal(stale.calls.length, 0);
  const low = keeperFixture(t, {}, { suix_getBalance: async () => ({ totalBalance: '999999999', coinType: SUI }) });
  assert.equal((await createSuiKeeper(low).tick()).reason, 'LOW_OPERATOR_GAS');
  assert.equal(low.calls.length, 0);
  const armed = keeperFixture(t, { SUI_MEV_LIVE_ARMED: '1' });
  assert.equal((await createSuiKeeper(armed).tick()).reason, 'LIVE_GATES_REQUIRED');
  assert.equal(armed.calls.length, 0);
  assert.equal(loadSuiConfig({}).minOperatorSui, 1_000_000_000n);
  assert.throws(() => loadSuiConfig({ SUI_MEV_LIVE_ARMED: 'true' }), /arming/);
});

test('live handoff rechecks HALT after treasury verification', async (t) => {
  const fixture = keeperFixture(t, { SUI_MEV_LIVE_ARMED: '1', SUI_MEV_MAX_GAS_BUDGET_MIST: '150' });
  let signed = 0;
  const keeper = createSuiKeeper({ ...fixture, signer: () => { signed += 1; }, verifyTreasury: (request) => {
    assert.equal(request.treasury, TREASURY);
    assert.equal(request.gasBudgetMist, '150');
    assert.equal(request.bytes, encodePtb(build()));
    assert.ok(Object.isFrozen(request));
    writeFileSync(join(fixture.stateDir, 'HALT'), 'manual');
    return true;
  } });
  assert.equal((await keeper.tick()).reason, 'HALT');
  assert.equal(signed, 0);
});

test('confirmed revert is charged even if HALT is set during external handoff', async (t) => {
  const fixture = keeperFixture(t, { SUI_MEV_LIVE_ARMED: '1', SUI_MEV_MAX_GAS_BUDGET_MIST: '150' });
  const halt = join(fixture.stateDir, 'HALT');
  const keeper = createSuiKeeper({ ...fixture, verifyTreasury: () => true, signer: () => {
    writeFileSync(halt, 'manual');
    return { status: 'failure', gasUsed: GAS };
  } });
  const result = await keeper.tick();
  assert.equal(result.reason, 'SUBMISSION_REVERTED');
  assert.equal(result.submitted, 1);
  assert.equal((await keeper.tick()).reason, 'HALT');
  rmSync(halt);
  assert.equal(createSuiBreaker({ stateDir: fixture.stateDir }).status(NOW).spentMist, 80n);
});

test('inconclusive external handoff persists an interlock and cannot be retried on restart', async (t) => {
  const fixture = keeperFixture(t, { SUI_MEV_LIVE_ARMED: '1', SUI_MEV_MAX_GAS_BUDGET_MIST: '150' });
  let dispatched = 0;
  const options = { ...fixture, verifyTreasury: () => true, signer: () => {
    dispatched += 1;
    throw new Error('Untrusted error https://rpc.test/private-token');
  } };
  assert.equal((await createSuiKeeper(options).tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal((await createSuiKeeper(options).tick()).reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(dispatched, 1);
  assert.ok(!readFileSync(join(fixture.stateDir, 'sui_events.jsonl'), 'utf8').includes('private-token'));
});

test('expired quotes and dev-inspect failures cannot submit or charge the breaker', async (t) => {
  const fixture = keeperFixture(t);
  fixture.result.effects.status.status = 'failure';
  const keeper = createSuiKeeper(fixture);
  const report = await keeper.tick();
  assert.equal(report.reverted, 1);
  assert.equal(report.profitable, 0);
  assert.equal(createSuiBreaker({ stateDir: fixture.stateDir }).status(NOW).spentMist, 0n);
  const rows = await fixture.candidates();
  rows[0].checkpoint = '38';
  const stale = await createSuiKeeper({ ...fixture, candidates: () => rows }).tick();
  assert.equal(stale.rejected, 1);
  assert.equal(stale.simulated, 0);
});

test('rotates the events file and atomically replaces the last status', async (t) => {
  const fixture = keeperFixture(t);
  const logPath = join(fixture.stateDir, 'sui_events.jsonl');
  writeFileSync(logPath, 'x'.repeat(1_048_576));
  await createSuiKeeper(fixture).tick();
  assert.equal(readFileSync(logPath + '.1').length, 1_048_576);
  assert.equal(JSON.parse(readFileSync(logPath, 'utf8')).reason, 'SCAN_COMPLETE');
  await createSuiKeeper(fixture).tick();
  assert.equal(readFileSync(logPath, 'utf8').trimEnd().split('\n').length, 2);
});
