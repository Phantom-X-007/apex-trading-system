// W69 (lane-b) deep pass on meme_jito_bot: every test here failed on feat/agent-desk@96513dae and pins one fix.
// Fake network only; throwaway keypair from a fixed seed; nothing is armed outside the fake world.
import assert from 'node:assert/strict';
import { appendFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, relative, resolve, sep } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import * as Shield from '../../fast_shield.mjs';
import { main, runOnce, sampleFrames } from '../../meme_jito_runner.mjs';
import { memeMintBuyPolicy } from '../../meme_live_executor.mjs';
import { normalizeEventFrame, stamp } from '../../meme_rpc_jito.mjs';
import * as S from '../../../sol_jito_bot/sol_live_tx_signer.mjs';
import { STAKE, entryRecord, launchFrame, liveEnv, mintData, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const refusals = (live) => JSON.stringify(live.statusFields().live.lastRefusals);
const tipOf = (w, i) => S.verifySignedV0Transaction(w.net.calls.sentBundles[i].txs[0]).message.compiledInstructions.at(-1).data.readBigUInt64LE(4);
/** Polls until `ready()` is true (bounded): no fixed sleep that a loaded CI runner could outlast. */
const until = async (ready, ms = 5_000) => {
  for (const end = Date.now() + ms; !ready() && Date.now() < end;) await new Promise((resolve) => setTimeout(resolve, 5));
};
const raced = async (promise, ms = 5_000) => {
  let timer;
  const out = await Promise.race([promise.then(() => 'done'), new Promise((resolve) => { timer = setTimeout(() => resolve('blocked'), ms); })]);
  clearTimeout(timer);
  return out;
};

// ---------------------------------------------------------------------------------------------------------------
// P0: a decision failure must not strand live inventory (reductions are never blocked)
// ---------------------------------------------------------------------------------------------------------------

test('P0: a frame the book cannot decide stops the armed runner (exit 1) but first flattens the live positions it can no longer manage', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 + 20 };
  const mint = w.addMint('w69-held-mint');
  const feed = join(dir, 'feed.jsonl');
  const logs = [];
  const run = () => main(['--once', '--state-dir', dir], {
    env: liveEnv({ MEME_JITO_LIVE_ARMED: '1' }), log: (line) => logs.push(line),
    deps: { fetchImpl: w.fetch, signerLockDir: join(dir, 'locks'), haltPaths: [join(dir, 'GLOBAL_HALT')], swapProvider: w.provider,
      nowFn: () => clock.now, flattenAttempts: 2, flattenWaitMs: 1 },
  });
  const positions = () => Object.values(JSON.parse(readFileSync(join(dir, 'live_positions.json'), 'utf8')).positions);

  writeFileSync(feed, JSON.stringify(launchFrame(0, T0, { mint })) + '\n');
  assert.equal(await run(), 0, logs.join('\n'));
  assert.equal(w.net.calls.sentBundles.length, 1, 'the M1 launch bought');
  w.landAll();

  // Another market's frame the shield refuses to evaluate (holder balances above the declared supply, as a token whose
  // mint authority minted more would produce): the book stops fail closed and can never advance past it.
  clock.now += 1_500;
  appendFileSync(feed, JSON.stringify(launchFrame(1, T0 + 1_000, { mint: w.addMint('w69-poison-mint'),
    events: [{ kind: 'holders', ref: 'holders-poison', balances: [['whale', '2000000000000000']] }] })) + '\n');
  assert.equal(await run(), 1, 'still a hard stop: nothing is decided past the bad frame');
  assert.match(logs.join('\n'), /Holder balances exceed supply/);
  assert.equal(w.net.calls.sentBundles.length, 2, 'the stranded position was sold before the process exits');
  const sell = S.verifySignedV0Transaction(w.net.calls.sentBundles[1].txs[0]).message;
  const swap = sell.compiledInstructions.find((ix) => sell.staticAccountKeys[ix.programIdIndex] === S.PUMP_FUN_PROGRAM_ID);
  assert.ok(swap.data.subarray(0, 8).equals(S.anchorDiscriminator('sell')));
  assert.equal(swap.data.readBigUInt64LE(8), STAKE * 1_000n, 'the full live balance');
  assert.deepEqual(positions().map((p) => [p.status, p.exitRequested?.reason]), [['PENDING_EXIT', 'runner_stopped']]);

  // The supervisor restarts into the same bad frame: the exit is reconciled, never resent, and no new entry is possible.
  w.landAll();
  assert.equal(await run(), 1);
  assert.equal(w.net.calls.sentBundles.length, 2, 'lookup first: the landed exit is not sent again');
  assert.deepEqual(positions().map((p) => p.status), ['CLOSED']);
});

test('P0: flatten is reduce-only - it runs under GLOBAL_HALT and never opens anything', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(w.addMint('w69-flat-a'), clock)]);
  w.landAll();
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((p) => p.status), ['OPEN']);
  writeFileSync(join(dir, 'GLOBAL_HALT'), '');
  assert.equal(await live.flatten('runner_stopped'), 1, 'one position still open (its exit is in flight)');
  assert.equal(w.net.calls.sentBundles.length, 2);
  assert.equal(live.ledger.list()[0].status, 'PENDING_EXIT');
  w.landAll();
  assert.equal(await live.flatten('runner_stopped'), 0, 'flat');
  assert.equal(w.net.calls.sentBundles.length, 2, 'a second flatten sends nothing more');
});

// ---------------------------------------------------------------------------------------------------------------
// P1: the buy's minimum out is bounded by OUR slippage setting, never by whatever the swap API answers
// ---------------------------------------------------------------------------------------------------------------

test('P1: a swap API answering a minimum out looser than MEME_JITO_ENTRY_SLIPPAGE_BPS is refused before signing', async (t) => {
  const dir = temp(t);
  const w = world({ minOut: () => 1n, fill: (out) => out / 2n }); // "at least 1 unit", delivering half the quoted amount
  const clock = { now: T0 };
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(w.addMint('w69-loose-min-out'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 0, 'half the quoted units for the full stake never leaves');
  assert.equal(w.net.calls.rpc.filter((c) => c.method === 'simulateTransaction').length, 0, 'refused before signing');
  assert.match(refusals(live), /QUOTE_MIN_OUT_BELOW_SLIPPAGE_BOUND/);
  assert.equal(live.ledger.list().length, 0);

  // Control: the same world with an honest threshold (floor of out x (1 - slippage)) still buys.
  w.tune.minOut = null;
  w.tune.fill = null;
  await live.onRecords([entryRecord(w.addMint('w69-honest-min-out'), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 1);
});

// ---------------------------------------------------------------------------------------------------------------
// P1: R-147 is checked again at the last step before signing, not only before the network round trips
// ---------------------------------------------------------------------------------------------------------------

test('P1: a decision that goes stale while the quote is in flight is refused before signing (M2: 1 s window)', async (t) => {
  const dir = temp(t);
  const clock = { now: T0 };
  const w = world({ onQuote: () => { clock.now += 5_000; } }); // the swap API takes 5 s to answer
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(w.addMint('w69-slow-quote'), clock, { strategy: 'M2', ageMs: 10 })]);
  assert.equal(w.provider.quotes, 1, 'fresh on arrival, so it was quoted');
  assert.equal(w.net.calls.sentBundles.length, 0, 'a 5 s old M2 snipe is never sent');
  assert.match(refusals(live), /LIVE_DECISION_STALE/);
  w.tune.onQuote = null;
  await live.onRecords([entryRecord(w.addMint('w69-fast-quote'), clock, { strategy: 'M2', ageMs: 10 })]);
  assert.equal(w.net.calls.sentBundles.length, 1, 'control: a prompt quote still buys');
});

// ---------------------------------------------------------------------------------------------------------------
// P2: money-safety hardening
// ---------------------------------------------------------------------------------------------------------------

test('P2: the buy reads mint_authority from chain too - a mint that can still be inflated is refused even when the feed says revoked', async (t) => {
  for (const tokenProgram of [S.SPL_TOKEN_PROGRAM_ID, S.SPL_TOKEN_2022_PROGRAM_ID]) {
    assert.deepEqual(memeMintBuyPolicy(mintData({ mintAuthority: true }), { tokenProgram }), { ok: false, reason: 'MINT_AUTHORITY_SET' });
    assert.equal(memeMintBuyPolicy(mintData(), { tokenProgram }).ok, true);
  }
  const garbage = mintData();
  garbage.writeUInt32LE(7, 0);
  assert.equal(memeMintBuyPolicy(garbage, { tokenProgram: S.SPL_TOKEN_PROGRAM_ID }).reason, 'MINT_AUTHORITY_INVALID');
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(w.addMint('w69-mintable', { mintAuthority: true }), clock)]);
  assert.equal(w.net.calls.sentBundles.length, 0);
  assert.equal(w.provider.quotes, 0, 'refused before any quote');
  assert.equal(live.statusFields().live.stats.skipped.MINT_AUTHORITY_SET, 1);
});

test('P2: the live loss reserve counts everything the buy may spend (stake + tip + fee + rent allowance), not only its stake', async (t) => {
  const clock = { now: T0 };
  const attempt = async (cap) => {
    const w = world();
    const live = await runtime(t, w, { dir: temp(t), clock, limits: { dailyLossCap: cap, rollingLossCap: cap } });
    await live.onRecords([entryRecord(w.addMint('w69-cap-edge'), clock)]);
    return { sent: w.net.calls.sentBundles.length, skipped: live.statusFields().live.stats.skipped };
  };
  // A cap of exactly one stake: the guard lets this buy spend 200,000,000 + 115,000 tip + 25,000 fee + 3,000,000 rent.
  const edge = await attempt(STAKE);
  assert.equal(edge.sent, 0, 'worst-case spend above the cap is refused');
  assert.equal(edge.skipped.LIVE_DAILY_RESERVE_CAP, 1);
  assert.equal((await attempt(STAKE + 3_139_999n)).sent, 0, 'one lamport short');
  assert.equal((await attempt(STAKE + 3_140_000n)).sent, 1, 'exactly covered: the buy goes');
});

test('P2: a feed-supplied maxAgeMs can tighten the H1/H2 freshness window but never widen it past the shield default (1 h)', async (t) => {
  const decide = async (h1) => {
    const dir = temp(t);
    writeFileSync(join(dir, 'feed.jsonl'), JSON.stringify(launchFrame(0, T0, { mint: 'mint-age', h1 })) + '\n');
    await runOnce({ stateDir: dir, env: { MEME_JITO_LIVE_ARMED: '0' } });
    return JSON.parse(readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim()).actions.map((a) => [a.kind, a.reason ?? null]);
  };
  const twoHoursOld = T0 + 10 - 7_200_000;
  assert.deepEqual(await decide({}), [['entry_intent', null]], 'control: a fresh observation enters');
  assert.deepEqual(await decide({ observedMs: twoHoursOld }), [['entry_blocked', 'h1_h2_veto_long']], 'control: stale by default');
  for (const widened of [{ maxAgeMs: 86_400_000 }, { max_age_ms: 86_400_000 }]) {
    assert.deepEqual(await decide({ observedMs: twoHoursOld, ...widened }), [['entry_blocked', 'h1_h2_veto_long']], JSON.stringify(widened));
  }
  assert.deepEqual(await decide({ observedMs: T0 + 10 - 5_000, maxAgeMs: 1_000 }), [['entry_blocked', 'h1_h2_veto_long']], 'tightening still applies');
  assert.deepEqual(await decide({ maxAgeMs: 'soon' }), [['entry_blocked', 'h1_h2_veto_long']], 'a malformed window still fails closed');
});

test('P2: a screener snapshot that is present but empty (null / false / 0 / "") fails closed instead of skipping the bitmask', async (t) => {
  const SNAPSHOT = { top10Bps: 100, devHoldBps: 0, bundlerBps: 0, liquidityUsdCents: 10_000_000, taxBps: 0, honeypot: false, wash: false };
  const decide = async (extra) => {
    const dir = temp(t);
    writeFileSync(join(dir, 'feed.jsonl'), JSON.stringify({ ...launchFrame(0, T0, { mint: 'mint-snap' }), ...extra }) + '\n');
    await runOnce({ stateDir: dir, env: { MEME_JITO_LIVE_ARMED: '0' } });
    const row = JSON.parse(readFileSync(join(dir, 'tape.jsonl'), 'utf8').trim());
    return [row.actions[0].kind, row.shield.bitmask?.flags ?? null];
  };
  assert.deepEqual(await decide({}), ['entry_intent', null], 'no snapshot key: the bitmask is not part of this frame (documented)');
  assert.deepEqual(await decide({ shieldSnapshot: SNAPSHOT }), ['entry_intent', []], 'a clean snapshot passes');
  assert.deepEqual(await decide({ shieldSnapshot: { ...SNAPSHOT, honeypot: true } }), ['entry_blocked', ['HONEYPOT']]);
  for (const empty of [null, false, 0, '']) {
    assert.deepEqual(await decide({ shieldSnapshot: empty }), ['entry_blocked', ['INVALID_INPUT']], JSON.stringify(empty));
  }
});

// ---------------------------------------------------------------------------------------------------------------
// Latency: no optional network round trip on the buy path; one shield pass per frame
// ---------------------------------------------------------------------------------------------------------------

test('latency: with a tip floor known, a buy never waits on the tip-floor fetch (it uses the known floor and refreshes behind)', async (t) => {
  const dir = temp(t);
  const w = world();
  const clock = { now: T0 };
  const live = await runtime(t, w, { dir, clock });
  await live.tick({ force: true }); // starts the first floor fetch
  await until(() => live.statusFields().live.tipFloorLamports !== null);
  assert.equal(live.statusFields().live.tipFloorLamports, '100000');
  w.tune.tip.mode = 'hang'; // the endpoint stops answering
  t.after(() => w.releaseTip());
  clock.now += 11_000; // past TIP_FLOOR_REFRESH_MS: the next use is due for a refresh
  const calls = w.tune.tip.calls;
  assert.equal(await raced(live.onRecords([entryRecord(w.addMint('w69-no-wait'), clock)])), 'done', 'the buy did not wait for the hung fetch');
  assert.equal(w.net.calls.sentBundles.length, 1);
  assert.equal(tipOf(w, 0), 115_000n, 'tipped the known floor x 1.15');
  assert.equal(w.tune.tip.calls, calls + 1, 'and a refresh was started behind it');
});

test('latency: start() primes the tip floor so the first buy after boot does not pay the fetch either', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const live = await runtime(t, w, { dir: temp(t), clock });
  assert.equal(w.tune.tip.calls, 0);
  live.start();
  await until(() => live.statusFields().live.tipFloorLamports !== null);
  assert.equal(w.tune.tip.calls, 1);
  assert.equal(live.statusFields().live.tipFloorLamports, '100000');
});

test('latency: shieldReports() is one pass that equals fastShield() + exitTriggers() exactly', () => {
  const normalize = (frame) => {
    const wrap = (value) => normalizeEventFrame({ provider: 'relay', event: value });
    return { ...frame, launch: wrap(frame.launch), decision: stamp(frame.decision), events: frame.events.map(wrap) };
  };
  const at = (slot, ms, index = 0) => ({ slot, ms: T0 + ms, index });
  const busy = launchFrame(3, T0, { mint: 'mint-busy', decisionOffsetMs: 130_000, slotOffset: 300, events: [
    { kind: 'funding', ref: 'fund-1', sender: 'vault', recipient: 'dev-3', at: at(900, -5_000) },
    { kind: 'funding', ref: 'fund-2', sender: 'dev-3', recipient: 'alt', at: at(900, -4_000) },
    { kind: 'buy', ref: 'buy-1', buyer: 'alt', quantity: '200000000000000', bundle: 'b1', at: at(1300, 0, 3) },
    { kind: 'buy', ref: 'buy-2', buyer: 'sniper', quantity: '150000000000000', sniper: true, at: at(1301, 400) },
    { kind: 'transfer', ref: 'move-1', sender: 'dev-3', recipient: 'cold', quantity: '300000000000000', at: at(1310, 5_000) },
    { kind: 'sell', ref: 'sell-1', seller: 'dev-3', quantity: '1000', at: at(1320, 9_000) },
    { kind: 'holders', ref: 'holders-1', balances: [['alt', '200000000000000'], ['cold', '300000000000000'], ['sniper', '150000000000000']], at: at(1330, 10_000) },
    { kind: 'liquidity', ref: 'liq-1', fdvLamports: '9000', realLamports: '100', at: at(1330, 10_001) },
    { kind: 'authority', ref: 'auth-failed', rpcError: 'timeout', at: at(1331, 10_002) },
  ] });
  for (const frame of [...sampleFrames(), launchFrame(1, T0, { mint: 'mint-clean' }), { ...busy, factorySeeds: ['vault'] }, { ...busy, complete: false }]) {
    const view = normalize(frame);
    const both = Shield.shieldReports(view);
    assert.deepEqual(both.fast, Shield.fastShield(view));
    assert.deepEqual(both.continuous, Shield.exitTriggers(view));
    assert.notEqual(both.fast.evidence, both.continuous.evidence, 'the two reports never share mutable state');
  }
  const risky = Shield.shieldReports(normalize({ ...busy, factorySeeds: ['vault'] }));
  assert.ok(risky.continuous.risks.includes('dump_clock') && !risky.fast.risks.includes('dump_clock'), 'continuous-only flags stay out of the fast report');
});

test('deployability: the README names every file outside the folder that the runner imports (the folder alone does not run)', () => {
  const root = fileURLToPath(new URL('../../../', import.meta.url));
  const seen = new Set();
  const walk = (file) => {
    if (seen.has(file)) return;
    seen.add(file);
    for (const [, spec] of readFileSync(file, 'utf8').matchAll(/(?:from|import)\s*\(?\s*["'](\.{1,2}\/[^"']+)["']/g)) {
      const next = resolve(dirname(file), spec);
      if (existsSync(next)) walk(next); // an optional addon (rust/apex-napi) may be absent
    }
  };
  walk(join(root, 'meme_jito_bot', 'meme_jito_runner.mjs'));
  const outside = [...seen].map((file) => relative(root, file).split(sep).join('/')).filter((file) => !file.startsWith('meme_jito_bot/') && !file.startsWith('rust/'));
  assert.ok(outside.length >= 5, 'the scan found the sibling imports');
  const readme = readFileSync(new URL('../../README_MEME_JITO.md', import.meta.url), 'utf8');
  for (const file of outside) {
    const [folder, name] = file.split('/');
    assert.ok(readme.includes('`' + folder + '/`') && readme.includes('`' + name + '`'), file + ' is not in the README deploy list');
  }
});

test('deployability: env.example documents every MEME_JITO_* variable the code reads', () => {
  const read = new Set(['MEME_JITO_LIVE_ARMED', 'MEME_JITO_PRIVATE_KEY', 'MEME_JITO_PRIVATE_KEY_FILE']); // read through named constants
  for (const file of ['meme_jito_runner.mjs', 'meme_live_executor.mjs', 'meme_rpc_jito.mjs']) {
    for (const [, name] of readFileSync(new URL('../../' + file, import.meta.url), 'utf8').matchAll(/\benv\??\.(MEME_JITO_[A-Z0-9_]+)\b/g)) read.add(name);
  }
  assert.ok(read.size >= 24, 'the scan still finds the variables');
  const documented = readFileSync(new URL('../../env.example', import.meta.url), 'utf8');
  const missing = [...read].filter((name) => !documented.includes(name)).sort();
  assert.deepEqual(missing, []);
  assert.match(documented, /^MEME_JITO_LIVE_ARMED=0$/m);
});
