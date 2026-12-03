import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import net from 'node:net';
import test from 'node:test';
import { existsSync, mkdtempSync, readFileSync, writeFileSync, appendFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import {
  assertDisarmed, redactUrl, scrubSecrets, ReadOnlyRpc, normalizeEventFrame,
  calibrateTip, fetchTipFloor, initialBreaker, recordCashflow, recordOutcome, breakerReason,
  atomicJson, canonicalHash, readState, haltPresent, parseFeedJson,
} from '../../meme_rpc_jito.mjs';
import { fastShield, exitTriggers, washVolumeRadar, bundlerOverhang } from '../../fast_shield.mjs';
import { planStrategies, exitLadder, rankWallets } from '../../snipe_and_copy.mjs';
import { acquireRunnerLock, main, runOnce, sampleFrames } from '../../meme_jito_runner.mjs';

const EPOCH = 1_800_000_000_000;
const SOL = 1_000_000_000n;
const stamp = (slot = 100, ms = 0, index = 0) => ({ slot, ms: EPOCH + ms, index });
const event = (kind, ref, data = {}, at = stamp()) => ({ kind, ref, at, ...data });
const auth = event('authority', 'auth', { mintLive: false, freezeLive: false, lpLocked: true });
const holders = (balances, at = stamp(), excluded = []) => event('holders', 'holders', { balances, excluded }, at);
const buy = (ref, buyer, quantity, at = stamp(), extra = {}) => event('buy', ref, { buyer, quantity, ...extra }, at);
const link = (sender, recipient) => event('funding', sender + '-' + recipient, { sender, recipient }, stamp(90, -1000));
const view = (events = [], decision = stamp(100, 10), overrides = {}) => ({
  launch: event('launch', 'launch', {
    chain: 'solana', venue: 'pump.fun', asset: 'mint', deployer: 'dev', supply: 100n,
    earlierSuccess: true, socialsPresent: true, metadataBps: 9000n, ...overrides,
  }),
  decision, events: [auth, ...events], complete: true,
});
const json = (value) => JSON.stringify(value, (_, item) => typeof item === 'bigint' ? String(item) : item);
const options = (extra = {}) => ({ stakeLamports: 250_000_000n, ...extra });
function temp(t) {
  const path = mkdtempSync(join(process.env.TEMP || '/tmp', 'meme-jito-'));
  t.after(() => rmSync(path, { recursive: true, force: true }));
  return path;
}

test('KIMCHI trips the dev buy before the hand-off and liquidity alarms become available', () => {
  const selfBuy = buy('self', 'dev', 79n, stamp(100, 0, 1));
  const early = fastShield(view([selfBuy]));
  assert.equal(early.allowed, false);
  assert.deepEqual(early.evidence.deployer_self_buy, ['self']);
  assert.equal(early.metrics.devBuyBps, 7900n);
  const advanced = exitTriggers(view([
    selfBuy,
    event('transfer', 'handoff', { sender: 'dev', recipient: 'kimchi', quantity: 75n }, stamp(242, 57000)),
    event('liquidity', 'pool', { fdvLamports: 21_500_000n * SOL, realLamports: 1_300_000n * SOL }, stamp(242, 57000, 1)),
  ], stamp(242, 57000, 2)));
  assert.ok(advanced.flags.includes('supply_handoff'));
  assert.ok(advanced.flags.includes('fdv_to_real_liq'));
  assert.equal(advanced.flags.includes('dump_clock'), false);
  assert.equal(advanced.exitRequired, true);
});

test('V2 43-wallet factory is found via three hops and 30-day funding-parent history', () => {
  const graph = [link('vault', 'relay'), link('relay', 'dev'), ...Array.from({ length: 40 }, (_, i) => link('vault', 'issuer-' + i))];
  const history = Array.from({ length: 20 }, (_, i) => event('history', 'prior-' + i, { deployer: 'vault' }, stamp(2, -86_400_000 + i)));
  const frame = { ...view([...graph, ...history]), factorySeeds: ['vault'] };
  const shield = fastShield(frame);
  assert.equal(shield.metrics.deployerHistory, 20);
  assert.equal(shield.factoryWallets.size, 43);
  assert.deepEqual(shield.flags, ['deployer_history', 'network_membership']);
  assert.equal(shield.allowed, false);
  const tooFar = { ...view([link('dev', 'one'), link('one', 'two'), link('two', 'three'), link('three', 'four')]), factorySeeds: ['four'] };
  assert.equal(fastShield(tooFar).allowed, true);
});

test('LIBRA fixture shows bundle, sniper and linked-holder risk before the dump', () => {
  const report = exitTriggers(view([
    buy('bundle', 'insider', 16n, stamp(100, 250), { bundle: 'launch' }),
    buy('sniper', 'router', 12n, stamp(101, 450), { sniper: true }),
    link('source', 'insider'), link('source', 'insider2'),
    holders([['insider', 16n], ['insider2', 16n]], stamp(101, 450, 1)),
  ], stamp(101, 500)));
  for (const flag of ['same_block_bundle', 'sniper_share', 'cluster_share', 'concentration']) {
    assert.ok(report.flags.includes(flag), flag);
  }
  assert.ok(!report.flags.includes('dump_clock'));
  assert.equal(report.allowed, false);
});

test('Shield thresholds are exact and slow holder checks stay out of the fast gate', () => {
  const frame = view([
    buy('dev-buy', 'dev', 8n), buy('desk', 'us', 90n, stamp(), { ownFill: true, bundle: 'launch' }),
    holders([['pool', 69n], ['whale', 31n]], stamp(), ['pool']),
    event('liquidity', 'liquidity', { fdvLamports: 15n, realLamports: 1n }),
  ]);
  assert.equal(fastShield(frame).allowed, true);
  assert.deepEqual(exitTriggers(frame).flags, ['concentration']);
  assert.equal(fastShield(view([buy('dev-buy', 'dev', 9n)])).allowed, false);
  assert.equal(fastShield({ ...view(), events: [] }).allowed, false);
  assert.throws(() => fastShield(view([event('authority', 'broken', { mintLive: 'false', freezeLive: false, lpLocked: true })])), /authority/i);
  assert.deepEqual(exitTriggers(view([
    event('sell', 'dump', { seller: 'dev', quantity: 1n }, stamp(200, 60_000)),
  ], stamp(200, 60_000))).flags, ['dump_clock']);
});

test('causal prefix ignores order, rejects a future slot, timestamp, index and late receipt', () => {
  const dev = buy('small', 'dev', 2n);
  const past = view([dev]);
  assert.equal(fastShield(past).snapshotSha256, fastShield({ ...past, events: [...past.events].reverse() }).snapshotSha256);
  for (const at of [stamp(101), stamp(100, 11), stamp(100, 10, 1)]) {
    assert.throws(() => fastShield(view([buy('future', 'dev', 1n, at)])), /future/i);
  }
  assert.throws(() => fastShield(view([buy('late', 'dev', 1n, stamp(), { seen: stamp(100, 11) })])), /future/i);
  assert.throws(() => fastShield(view([dev, dev])), /duplicate/i);
});

test('M1 uses fixed SOL sizing and doubles only with valid M3 confluence', () => {
  const entry = planStrategies(view(), options()).signals[0];
  assert.equal(entry.strategy, 'M1');
  assert.equal(entry.budgetLamports, 250_000_000n);
  assert.equal(entry.lastEntrySlot, 101);
  const smart = buy('smart', 'smart', 1n, stamp(101, 450));
  const frame = { ...view([smart], stamp(101, 490)), followDelayMs: 40, followTrades: [
    event('follow', 'f', { wallet: 'smart', delayMs: 40, holdMs: 1000, netPnlLamports: 5n }, stamp(90, -1000)),
  ] };
  assert.deepEqual(planStrategies(frame, options()).signals.map((s) => [s.strategy, s.budgetLamports]), [
    ['M1', 500_000_000n], ['M3', 250_000_000n],
  ]);
  assert.equal(planStrategies(view([], stamp(102, 850)), options()).signals.length, 0);
  assert.throws(() => planStrategies(view(), options({ stakeLamports: 199_999_999n })), /stake/i);
});

test('M1 ladder takes half once at 2x and exits on 35% trail, dev/top-five sell or time stop', () => {
  const signal = planStrategies(view(), options()).signals[0];
  const position = { signal, entered: stamp(100, 11), entryPrice: 100n, peak: 100n, halfTaken: false };
  const after = view([], stamp(101, 450));
  assert.deepEqual(exitLadder(after, position, 199n), { action: 'hold', reason: 'hold', peak: 199n });
  assert.equal(exitLadder(after, position, 200n).action, 'half');
  assert.equal(exitLadder(after, { ...position, peak: 200n, halfTaken: true }, 200n).action, 'hold');
  assert.equal(exitLadder(after, { ...position, peak: 200n }, 130n).reason, 'trailing_stop');
  const seller = (id) => event('sell', 'sell', { seller: id, quantity: 1n }, stamp(101, 430));
  assert.equal(exitLadder(view([seller('dev')], after.decision), position, 200n).reason, 'dev_or_top5_sell');
  assert.equal(exitLadder(view([holders([['top', 10n]]), seller('top')], after.decision), position, 200n).action, 'full');
  assert.equal(exitLadder(view([seller('other'), holders([['other', 10n]], stamp(101, 449))], after.decision), position, 100n).action, 'hold');
  const late = view([], stamp(1700, 600_011));
  assert.equal(exitLadder(late, position, 100n).reason, 'time_stop');
  assert.equal(exitLadder(late, { ...position, graduated: true }, 100n).action, 'hold');
});

test('M2 disables at equal medians and exports inverse identities to M1, M3 and M4', () => {
  const factory = {
    ...view([link('vault', 'dev'), buy('bundle', 'bundler', 11n, stamp(), { bundle: 'launch' })]),
    factorySeeds: ['vault'],
    factoryLatency: event('factory_latency', 'latency', { exitsMs: [2000, 4000], dumpsMs: [3000] }, stamp(90, -5)),
  };
  const slow = planStrategies(factory, options());
  assert.equal(slow.factory.speedQualified, false);
  assert.deepEqual([...slow.factory.blacklist].sort(), ['bundler', 'dev', 'vault']);
  assert.equal(slow.signals.length, 0);
  const fast = planStrategies({
    ...factory, factoryLatency: { ...factory.factoryLatency, exitsMs: [2900, 3000] },
  }, options());
  assert.equal(fast.factory.speedQualified, true);
  assert.equal(fast.signals[0].strategy, 'M2');
  assert.equal(fast.signals[0].lastEntrySlot, 100);
  const recovered = planStrategies({
    ...factory, factoryLatency: { ...factory.factoryLatency, exitsMs: [2900] },
  }, options({ factoryBlacklist: slow.factory.blacklist }));
  assert.equal(recovered.signals[0].strategy, 'M2');
  const migration = event('migration', 'm', { pool: 'raydium' }, stamp(101, 460));
  const follow = event('follow', 'f', { wallet: 'smart', delayMs: 1, holdMs: 1000, netPnlLamports: 5n }, stamp(90, -10));
  const other = { ...view([holders([]), buy('smart', 'smart', 1n, stamp(101, 450))], stamp(101, 470)),
    migration, followDelayMs: 1, followTrades: [follow] };
  assert.deepEqual(planStrategies(other, options()).signals.map((x) => x.strategy), ['M1', 'M3', 'M4']);
  assert.equal(planStrategies(other, options({ factoryBlacklist: slow.factory.blacklist })).signals.length, 0);
});

test('M3/M9 use actual-delay net edge and exclude factory and bundler wallets', () => {
  const at = stamp(101, 490);
  const trades = [
    ['smart', 40, 5n], ['fast-only', 0, 100n], ['insider', 40, 9n], ['bundler', 40, 8n], ['loser', 40, -1n],
  ].map(([wallet, delayMs, netPnlLamports], i) => event('follow', 'f' + i, { wallet, delayMs, netPnlLamports, holdMs: 2000 }, stamp(90, -1000)));
  assert.deepEqual(rankWallets(at, trades, { followDelayMs: 40, excluded: new Set(['insider', 'bundler']) }).map((x) => x.wallet), ['smart']);
  const frame = { ...view([buy('smart-buy', 'smart', 1n, stamp(101, 450))], at),
    followDelayMs: 40, followTrades: trades, kolRoster: event('kol_roster', 'kols', { wallets: ['smart'] }, stamp(90, -1000)) };
  assert.ok(planStrategies(frame, options()).signals.some((x) => x.strategy === 'M9' && x.wallet === 'smart'));
  assert.ok(!planStrategies(frame, options({ factoryBlacklist: new Set(['smart']) })).signals.some((x) => x.wallet));
  assert.ok(!planStrategies({ ...frame, bundlerWallets: ['smart'] }, options()).signals.some((x) => x.wallet));
  assert.ok(!planStrategies({ ...frame, decision: stamp(101, 489) }, options()).signals.some((x) => x.wallet));
});

test('M4 gates migration on concentration and M7 normalizes all supported pads', () => {
  const migration = event('migration', 'migration', { pool: 'pumpswap' }, stamp(101, 410));
  assert.ok(planStrategies({ ...view([holders([])], stamp(101, 430)), migration }, options()).signals.some((x) => x.strategy === 'M4'));
  assert.ok(!planStrategies({ ...view([holders([['holder', 30n]])], stamp(101, 430)), migration }, options()).signals.some((x) => x.strategy === 'M4'));
  for (const [chain, venue] of [['solana', 'bonk.fun'], ['base', 'zora.co'], ['base', 'clanker'], ['bsc', 'four.meme']]) {
    const signal = planStrategies(view([], stamp(100, 10), { chain, venue }), options()).signals[0];
    assert.equal(signal.strategy, 'M7');
    assert.equal(signal.market.chain, chain);
    assert.notEqual(signal.market.venue, 'pump.fun');
  }
});

test('M8 consumes fresh official announcements and H14 only prices an observed post-swap gap', () => {
  for (const exchange of ['binance', 'upbit', 'coinbase', 'bybit', 'okx']) {
    const listing = event('listing', 'listing', { exchange, official: true, asset: 'mint', openingMs: EPOCH + 6000 });
    assert.ok(planStrategies({ ...view(), listing }, options()).signals.some((x) => x.strategy === 'M8'));
    assert.ok(!planStrategies({ ...view(), listing: { ...listing, official: false } }, options()).signals.some((x) => x.strategy === 'M8'));
    assert.equal(planStrategies({ ...view([], stamp(110, 5500)), listing }, options()).signals.length, 0);
  }
  const backrun = event('post_swap', 'swap', { asset: 'mint', executed: true, dexBuyLamports: 100n, cexSellLamports: 130n,
    dexFeeLamports: 3n, cexFeeLamports: 4n, priorityFeeLamports: 2n, tipLamports: 1n, baseUnits: 1n }, stamp(101, 400));
  const frame = { ...view([], stamp(101, 410)), backrun };
  assert.equal(planStrategies(frame, options()).backrun.netLamports, 20n);
  const { dexBuyLamports, cexSellLamports, ...reverse } = backrun;
  assert.equal(planStrategies({ ...frame, backrun: {
    ...reverse, dexSellLamports: 130n, cexBuyLamports: 100n,
  } }, options()).backrun.direction, 'buy_cex_sell_dex');
  assert.equal(planStrategies({ ...frame, backrun: { ...backrun, executed: false } }, options()).backrun, null);
  assert.equal(planStrategies({ ...frame, backrun: { ...backrun, cexSellLamports: 110n } }, options()).backrun, null);
  assert.throws(() => planStrategies({ ...frame, backrun: { ...backrun, at: stamp(102, 400) } }, options()), /future/i);
});

test('H1 volume forensics and H2 holder overhang report causal risk and cover', () => {
  const previous = event('wash_window', 'before', { startMs: EPOCH + 1, holderCount: 2, trades: [], transfers: [] }, stamp(100, 100));
  const current = event('wash_window', 'current', {
    startMs: previous.at.ms, holderCount: 2,
    trades: [0, 1, 2].map((i) => event('wash_trade', 'w' + i, { buyer: i % 2 ? 'b' : 'a', seller: i % 2 ? 'a' : 'b', notionalLamports: 10n * SOL }, stamp(100, 120 + i))),
    transfers: [
      event('transfer', 'a-b', { sender: 'a', recipient: 'b', quantity: 1n }, stamp(100, 130)),
      event('transfer', 'b-a', { sender: 'b', recipient: 'a', quantity: 1n }, stamp(100, 131)),
    ],
  }, stamp(100, 200));
  const decision = stamp(100, 220);
  const wash = washVolumeRadar(decision, previous, current, {
    funding: [link('root', 'a'), link('root', 'b')], perpListed: true,
    status: event('wash_status', 'ceased', { ceased: true }, decision),
  });
  assert.equal(wash.flags.length, 5);
  assert.equal(wash.volumePerTraderLamports, 15n * SOL);
  assert.equal(wash.blacklist, true);
  assert.equal(wash.shortSignal, true);
  assert.throws(() => washVolumeRadar(stamp(100, 199), previous, current), /future/i);
  const bundled = buy('bundle', 'b', 20n, stamp(), { bundle: 'launch' });
  const projection = event('bundler_projection', 'projection', { estimatedExitMs: EPOCH + 5000 });
  const high = bundlerOverhang(view([bundled, holders([['b', 20n]])]), projection, { perpListed: true });
  assert.equal(high.remainingBps, 2000n);
  assert.equal(high.shortSignal, true);
  assert.equal(high.coverSignal, false);
  assert.equal(bundlerOverhang(view([bundled, holders([['b', 10n]])]), projection).coverSignal, true);
});

test('disarmed guard and JSON-RPC allowlist block outbound mutation before fetch', async () => {
  let requests = 0;
  const rpc = new ReadOnlyRpc(['https://first.example/rpc', 'https://second.example/rpc'], {
    env: { MEME_JITO_LIVE_ARMED: '0' },
    fetcher: async (url, init) => {
      requests++;
      assert.equal(init.redirect, 'error');
      if (requests === 1) throw Error('private https://name:password@first.example/token');
      const body = JSON.parse(init.body);
      assert.equal(body.method, 'getSlot');
      return new Response('{"jsonrpc":"2.0","id":' + body.id + ',"result":100}');
    },
  });
  for (const method of ['sendTransaction', 'sendBundle', 'getBalance', ['getSlot']]) {
    await assert.rejects(() => rpc.call(method), /allowlist/i);
  }
  assert.equal(requests, 0);
  assert.equal(await rpc.call('getSlot'), 100);
  assert.equal(requests, 2);
  for (const value of ['1', 'true', '', ' 0', 0]) {
    assert.throws(() => assertDisarmed({ MEME_JITO_LIVE_ARMED: value }), /must be 0/i);
  }
  assert.doesNotThrow(() => assertDisarmed({}));
  // Wave 58 PR-B9: "1" now arms the live path, which refuses the offline sample (exit 2, before any I/O); every
  // ambiguous value still exits 2 at the arm check itself.
  let logs = [];
  assert.equal(await main(['--sample'], { env: { MEME_JITO_LIVE_ARMED: '1' }, log: (s) => logs.push(s) }), 2);
  assert.match(logs[0], /MEME_JITO_LIVE_ARMED=1 refuses the offline --sample/);
  for (const value of ['true', '', ' 0', 'yes']) {
    logs = [];
    assert.equal(await main(['--once'], { env: { MEME_JITO_LIVE_ARMED: value }, log: (s) => logs.push(s) }), 2);
    assert.match(logs[0], /MEME_JITO_LIVE_ARMED must be "0" .* or "1"/);
  }
});

test('Jito calibrates exact decimal tip data and charges zero tip on revert', async () => {
  const floor = await fetchTipFloor({ env: {}, fetcher: async () => new Response('[{"landed_tips_50th_percentile":1.23456789e-5}]') });
  assert.equal(floor, 12_346n);
  const tip = calibrateTip(floor, { cuLimit: 1_400_000n, microLamportsPerCu: 11n });
  assert.equal(tip.tipLamports, 14_198n);
  assert.equal(tip.priorityFeeLamports, 16n);
  assert.equal(tip.revertTipBurnLamports, 0n);
  assert.equal(calibrateTip(30_000n, { maxTipLamports: 20_000n }).tipLamports, 20_000n);
  assert.throws(() => calibrateTip(1000n, { cuLimit: 1_400_001n }), /compute/i);
});

test('feed frames preserve original slot, receipt and cross-chain launchpad identity', () => {
  const launch = view().launch;
  const decoded = { ...launch, at: { ms: launch.at.ms }, ref: undefined };
  for (const provider of ['yellowstone', 'helius-laserstream']) {
    const normalized = normalizeEventFrame({ provider, receivedAtMs: EPOCH + 10,
      update: { transaction: { slot: '100', transaction: { signature: 'sig', index: '2' } } }, event: decoded });
    assert.equal(normalized.at.slot, 100);
    assert.equal(normalized.at.index, 2);
    assert.equal(normalized.seen.ms, EPOCH + 10);
    assert.equal(normalized.ref, 'sig:2');
  }
  const base = normalizeEventFrame({ provider: 'relay', event: { ...launch, chain: 'base', venue: 'zora.co' } });
  assert.equal(base.chain, 'base');
  assert.equal(base.venue, 'zora');
  assert.throws(() => normalizeEventFrame({ provider: 'yellowstone', update: { transaction: { slot: 101 } },
    event: launch }), /slot/i);
});

test('redaction strips credential-bearing URL segments and secret-labelled values', () => {
  assert.equal(redactUrl('https://username:pw@rpc.example/private-path?k=secret#token'), 'https://rpc.example/[redacted]');
  assert.equal(redactUrl('bad endpoint'), '[redacted URL]');
  const input = 'url=https://rpc.example/abc?token=private; x-token: xyz Authorization: Bearer abcd mnemonic="alpha beta gamma"';
  const output = scrubSecrets(input);
  for (const secret of ['abc?', 'private', 'xyz', 'abcd', 'alpha beta gamma']) assert.ok(!output.includes(secret));
  assert.ok(output.includes('rpc.example'));
});

test('decoded JSON refuses raw amounts that cannot retain exact precision', () => {
  assert.throws(() => parseFeedJson('{"quantity":9007199254740993}'), /decimal strings/);
  assert.throws(() => parseFeedJson('{"quantity":9007199254740991.1}'), /non-integer/i);
  assert.throws(() => parseFeedJson('{"quantity":1e9}'), /non-integer/i);
  assert.deepEqual(parseFeedJson('{"quantity":"9007199254740993","index":9}'), { quantity: '9007199254740993', index: 9 });
});

test('rolling and daily loss limits and five-loss latch persist without blocking reductions', (t) => {
  const dir = temp(t);
  const file = join(dir, 'book.json');
  let breaker = initialBreaker();
  for (let i = 0; i < 4; i++) breaker = recordOutcome(breaker, -1n);
  assert.equal(breakerReason(breaker, EPOCH, { dailyLossCap: SOL, rollingLossCap: SOL }), null);
  breaker = recordOutcome(breaker, -1n);
  atomicJson(file, breaker);
  const restored = readState(file);
  assert.equal(breakerReason(restored, EPOCH, { dailyLossCap: SOL, rollingLossCap: SOL }), 'consecutive_losses');
  assert.equal(breakerReason(recordOutcome(restored, 10n), EPOCH, { dailyLossCap: SOL, rollingLossCap: SOL }), 'consecutive_losses');
  const daily = recordCashflow(initialBreaker(), EPOCH, -SOL);
  assert.equal(breakerReason(daily, EPOCH, { dailyLossCap: SOL, rollingLossCap: 2n * SOL }), 'daily_loss_cap');
  const afterMidnight = EPOCH - (EPOCH % 86_400_000) + 86_400_000;
  assert.equal(breakerReason(daily, afterMidnight, { dailyLossCap: SOL, rollingLossCap: SOL }), 'rolling_loss_cap');
  assert.equal(breakerReason(daily, EPOCH + 86_400_000, { dailyLossCap: SOL, rollingLossCap: SOL }), null);
  assert.throws(() => breakerReason({ losses: 0 }, EPOCH, { dailyLossCap: SOL, rollingLossCap: SOL }), /breaker/i);
  assert.equal(haltPresent(dir), false);
  writeFileSync(join(dir, 'HALT'), '');
  assert.equal(haltPresent(dir), true);
});

test('runner journals later quote fills, survives duplicate polls and respects HALT on entries', async (t) => {
  const dir = temp(t);
  const feed = join(dir, 'feed.jsonl');
  const [decision, fill, profit, close] = sampleFrames();
  writeFileSync(feed, json(decision) + '\n' + json(fill).slice(0, 10));
  const args = { stateDir: dir, feedPath: feed, env: {} };
  assert.equal((await runOnce(args)).pendingCount, 1);
  assert.equal((await runOnce(args)).openCount, 0);
  appendFileSync(feed, json(fill).slice(10) + '\n');
  assert.equal((await runOnce(args)).openCount, 1);
  writeFileSync(join(dir, 'HALT'), '');
  appendFileSync(feed, [profit, close].map(json).join('\n') + '\n');
  const status = await runOnce(args);
  assert.equal(status.blocked, 'halt');
  assert.equal(status.openCount, 0);
  const tape = readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(tape.length, 4);
  assert.ok(tape[1].actions.some((x) => x.kind === 'entry_fill'));
  assert.ok(tape[2].actions.some((x) => x.reason === 'take_profit'));
  assert.ok(tape[3].actions.some((x) => x.kind === 'exit_fill'));
  assert.equal((await runOnce(args)).sequence, 4);
  writeFileSync(join(dir, 'checkpoint.json'), '{broken');
  await assert.rejects(() => runOnce(args), /state/i);
});

test('runner reserves the daily cap across markets and expires quiet intents on later ticks', async (t) => {
  const dir = temp(t);
  const feed = join(dir, 'feed.jsonl');
  const [decision] = sampleFrames();
  const next = (asset, slot, ms) => ({ ...decision, launch: { ...decision.launch, asset, at: stamp(slot, ms) },
    events: [{ ...auth, at: stamp(slot, ms) }], decision: stamp(slot, ms + 1), h1H2: {
      h1: { ...decision.h1H2.h1, observedMs: stamp(slot, ms + 1).ms },
      h2: { ...decision.h1H2.h2, observedMs: stamp(slot, ms + 1).ms },
    } });
  writeFileSync(feed, [next('first', 100, 0), next('second', 100, 1)].map(json).join('\n') + '\n');
  const env = { MEME_JITO_DAILY_LOSS_LAMPORTS: '300000000', MEME_JITO_ROLLING_LOSS_LAMPORTS: '300000000' };
  const args = { stateDir: dir, feedPath: feed, env };
  assert.equal((await runOnce(args)).pendingCount, 1);
  appendFileSync(feed, json(next('third', 120, 6000)) + '\n');
  assert.equal((await runOnce(args)).pendingCount, 1);
  const tape = readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(tape[1].actions[0].reason, 'daily_reserve_cap');
  assert.ok(tape[2].actions.some((action) => action.kind === 'entry_miss' && action.reason === 'expired'));
  assert.ok(tape[2].actions.some((action) => action.kind === 'entry_intent'));
});

test('runner recovers a partial tape append once and fails closed on a replaced feed', async (t) => {
  const dir = temp(t);
  const feed = join(dir, 'feed.jsonl');
  const checkpoint = join(dir, 'checkpoint.json');
  const tape = join(dir, 'tape.jsonl');
  const events = join(dir, 'events.jsonl');
  const [frame] = sampleFrames();
  writeFileSync(feed, json(frame) + '\n');
  await runOnce({ stateDir: dir, feedPath: feed, env: {} });
  const tapeText = readFileSync(tape, 'utf8');
  const eventText = readFileSync(events, 'utf8');
  const { book } = readState(checkpoint);
  book.outbox = { tapeText, eventText, rotateAt: null };
  book.tapeBytes = 0;
  book.eventBytes = 0;
  writeFileSync(tape, tapeText.slice(0, 30));
  atomicJson(checkpoint, { book, sha256: canonicalHash(book) });
  assert.equal((await runOnce({ stateDir: dir, feedPath: feed, env: {} })).sequence, 1);
  assert.equal(readFileSync(tape, 'utf8'), tapeText);
  assert.equal(readFileSync(events, 'utf8'), eventText);
  assert.equal(readState(checkpoint).book.outbox, null);
  writeFileSync(feed, json({ ...frame, complete: false }) + '\n');
  await assert.rejects(() => runOnce({ stateDir: dir, feedPath: feed, env: {} }), /replaced|changed/i);
});

test('runner.lock stores pid+startedAt, refuses live PID, and reclaims stale dead-PID lock', async (t) => {
  const dir = temp(t);
  const lockPath = join(dir, 'runner.lock');

  // 1) Active lock held by current live PID is refused
  writeFileSync(lockPath, JSON.stringify({ pid: process.pid, startedAt: new Date().toISOString() }) + '\n');
  assert.throws(() => acquireRunnerLock(lockPath), /Cannot acquire runner state lock/);
  await assert.rejects(() => runOnce({ stateDir: dir, env: {} }), /Cannot acquire runner state lock/);

  // 2) Stale lock from an exited dead PID is reclaimed and runOnce writes fresh lock then unlinks it
  const exited = spawnSync(process.execPath, ['-e', '']);
  assert.ok(Number.isInteger(exited.pid) && exited.pid > 0);
  writeFileSync(lockPath, JSON.stringify({ pid: exited.pid, startedAt: '2026-12-01T00:00:00.000Z' }) + '\n');

  const res = await runOnce({ stateDir: dir, env: {} });
  assert.equal(res.mode, 'shadow');
  assert.equal(existsSync(lockPath), false, 'runner.lock unlinked after runOnce');

  // 3) Direct acquireRunnerLock writes valid { pid, startedAt } JSON
  const fd = acquireRunnerLock(lockPath);
  try {
    const meta = JSON.parse(readFileSync(lockPath, 'utf8'));
    assert.equal(meta.pid, process.pid);
    assert.match(meta.startedAt, /^\d{4}-\d{2}-\d{2}T/);
  } finally {
    const { closeSync, unlinkSync } = await import('node:fs');
    closeSync(fd);
    unlinkSync(lockPath);
  }
});

test('main() handles SIGTERM and SIGINT cleanly in poll mode and unlinks runner.lock', async (t) => {
  for (const sig of ['SIGTERM', 'SIGINT']) {
    const dir = temp(t);
    const signals = new EventEmitter();
    const logs = [];
    const runPromise = main(['--state-dir', dir, '--poll-ms', '5000'], {
      env: {},
      log: (m) => logs.push(m),
      signals,
    });
    // Wait briefly until first poll finishes and loop enters sleep
    await new Promise((r) => setTimeout(r, 80));
    signals.emit(sig);
    const code = await runPromise;
    assert.equal(code, 0, `${sig} should exit cleanly with code 0`);
    assert.equal(existsSync(join(dir, 'runner.lock')), false, `runner.lock unlinked after ${sig}`);
    assert.equal(signals.listenerCount('SIGTERM'), 0);
    assert.equal(signals.listenerCount('SIGINT'), 0);
  }
});

test('main() handles SIGTERM cleanly in bus mode, closing session and unlinking runner.lock', async (t) => {
  const dir = temp(t);
  const server = net.createServer((socket) => {
    socket.on('error', () => {});
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  t.after(() => new Promise((resolve) => server.close(() => resolve())));

  const signals = new EventEmitter();
  const logs = [];
  const runPromise = main(['--state-dir', dir, '--bus-port', String(port)], {
    env: {},
    log: (m) => logs.push(m),
    signals,
  });

  // Wait until bus session has created runner.lock
  const lockPath = join(dir, 'runner.lock');
  for (let i = 0; i < 40 && !existsSync(lockPath); i++) {
    await new Promise((r) => setTimeout(r, 25));
  }
  assert.equal(existsSync(lockPath), true, 'bus session acquired runner.lock');
  const meta = JSON.parse(readFileSync(lockPath, 'utf8'));
  assert.equal(meta.pid, process.pid);

  signals.emit('SIGTERM');
  const code = await runPromise;
  assert.equal(code, 0);
  assert.equal(existsSync(lockPath), false, 'runner.lock unlinked on bus SIGTERM');
  assert.equal(signals.listenerCount('SIGTERM'), 0);
  assert.equal(signals.listenerCount('SIGINT'), 0);
});
test('missing measured H1/H2 stays unverified and never opens a shadow entry', async (t) => {
  const dir = temp(t);
  const [frame] = sampleFrames();
  const { h1H2, ...unverified } = frame;
  assert.ok(h1H2);
  const feedPath = join(dir, 'feed.jsonl');
  writeFileSync(feedPath, json(unverified) + '\n');
  assert.equal((await runOnce({ stateDir: dir, feedPath, env: {} })).pendingCount, 0);
  const record = JSON.parse(readFileSync(join(dir, 'tape.jsonl'), 'utf8'));
  assert.equal(record.h1h2.decision, 'UNVERIFIED');
  assert.ok(record.candidates.length > 0);
});

test('direct meme ingestion blocks Drift program metadata before strategy evaluation', () => {
  const [frame] = sampleFrames();
  assert.throws(() => normalizeEventFrame({
    provider: 'yellowstone', event: frame.launch, update: { transaction: { programs: ['DriftV2'] } },
  }), /drift/i);
});
