/**
 * W69 PR #821 round 2 (OpenAI review findings 1-4), Lane B: the stream reserve chain, honest out-of-order delivery,
 * per-read slot floors with a bounded lag retry, and multi-label public suffixes in the provider key. Every scenario
 * drives the production wiring (createPumpRelayStreamFactory -> PumpCandidateSource -> PumpEvidenceEnricher) or the bot's
 * real ReadOnlyRpc over the shared Solana simulator. Trades are the real mainnet `buy` / `sell` logs with their
 * TradeEvent rewritten (strict Borsh still decodes). Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { ReadOnlyRpc, rpcProviderKey } from '../../meme_rpc_jito.mjs';
import { PumpCandidateSource, createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PUMP_PROGRAM_ID, base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { BONDING_CURVE_DISCRIMINATOR, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID, curveStateKey } from '../../pump_evidence_enricher.mjs';
import { associatedTokenAddress } from '../../solana_pda.mjs';
import { createSolanaNode, createSolanaWorld, solPersona, solanaFetch } from '../../../tests/node/live_input_attack_sim_solana.mjs';

const ENV0 = Object.freeze({ MEME_JITO_LIVE_ARMED: '0' });
const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
const tx = (label) => EVT.transactions.find((t) => t.label === label);
const [C, BUY, SELL] = [tx('create_v2_c'), tx('buy'), tx('sell')];
const SUPPLY = 10n ** 15n;
const pct = (bps) => SUPPLY * BigInt(bps) / 10_000n;
const addr = (seed) => base58Encode(Buffer.alloc(32, seed));
const at = (dMs = 400) => C.blockTime * 1000 + dMs;
const FRAME = new PumpCandidateSource({ env: ENV0 }).ingestLogs({ signature: C.signature, slot: C.slot, err: null, logs: C.logMessages, receivedAtMs: at() }).frames[0];
const MINT = FRAME.launch.asset;
const CURVE = FRAME.launch.bondingCurve;
const CURVE_ATA = associatedTokenAddress(CURVE, MINT, TOKEN_2022_PROGRAM_ID);
const HEAD = C.slot + 2;
const ROWS = [[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])];

/** Curve reserves on the pump curve (virtual = real + 30 SOL / 279.9 M tokens) with `rtr` tokens left to sell. */
const reserves = (rtr) => {
  const vtr = rtr + 279_900_000_000_000n;
  const vsr = 30_000_000_000n * 1_073_000_000_000_000n / vtr;
  return { virtualTokenReserves: vtr, virtualSolReserves: vsr, realTokenReserves: rtr, realSolReserves: vsr - 30_000_000_000n };
};
const curveAccount = (r) => {
  const b = Buffer.alloc(206);
  BONDING_CURVE_DISCRIMINATOR.copy(b, 0);
  [r.virtualTokenReserves, r.virtualSolReserves, r.realTokenReserves, r.realSolReserves, SUPPLY].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  base58Decode(C.expected.events[0].fields.creator, 32).copy(b, 49);
  return { owner: PUMP_PROGRAM_ID, data: b };
};
const tokenAccount = (owner, amount) => {
  const b = Buffer.alloc(165);
  base58Decode(MINT, 32).copy(b, 0);
  base58Decode(owner, 32).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = 1;
  return { owner: TOKEN_2022_PROGRAM_ID, data: Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]) };
};
/** What create_v2_c's own dev buy left on the curve. */
const DEV = (() => {
  const f = C.expected.events.find((e) => e.name === 'TradeEvent').fields;
  return { virtualSolReserves: BigInt(f.virtual_sol_reserves), virtualTokenReserves: BigInt(f.virtual_token_reserves), realSolReserves: BigInt(f.real_sol_reserves), realTokenReserves: BigInt(f.real_token_reserves) };
})();
const [S1, S2, S1X, S3] = [reserves(pct(7_000)), reserves(pct(6_000)), reserves(pct(7_500)), reserves(pct(6_500))];

let sigSeed = 1;
/**
 * A trade note for mint C taking the curve from `from` to `to` (a buy when SOL goes in): the real buy / sell logs with
 * mint, amounts, user, timestamp and the four post-trade reserves rewritten, under a fresh signature.
 */
function trade(from, to, { slot = C.slot, user = addr(70 + sigSeed), receivedAtMs = at(500 + sigSeed) } = {}) {
  const isBuy = to.virtualSolReserves > from.virtualSolReserves;
  const src = isBuy ? BUY : SELL;
  const f = src.expected.events[0].fields;
  const u64 = (v) => { const b = Buffer.alloc(8); b.writeBigUInt64LE(BigInt(v)); return b; };
  const key = (k) => base58Decode(k, 32);
  const abs = (v) => (v < 0n ? -v : v);
  const swaps = [
    [key(f.mint), key(MINT)],
    [u64(f.sol_amount), u64(abs(to.virtualSolReserves - from.virtualSolReserves))],
    [u64(f.token_amount), u64(abs(from.virtualTokenReserves - to.virtualTokenReserves))],
    [key(f.user), key(user)],
    [u64(f.timestamp), u64(C.blockTime)],
    [u64(f.virtual_sol_reserves), u64(to.virtualSolReserves)], [u64(f.virtual_token_reserves), u64(to.virtualTokenReserves)],
    [u64(f.real_sol_reserves), u64(to.realSolReserves)], [u64(f.real_token_reserves), u64(to.realTokenReserves)],
  ];
  let rewritten = 0;
  const logs = src.logMessages.map((line) => {
    if (!line.startsWith('Program data: ')) return line;
    const bytes = Buffer.from(line.slice(14), 'base64');
    let i = 0;
    for (const [a, b] of swaps) {
      const j = bytes.indexOf(a, i);
      if (j < 0) return line;
      b.copy(bytes, j);
      i = j + a.length;
    }
    rewritten++;
    return `Program data: ${bytes.toString('base64')}`;
  });
  assert.equal(rewritten, 1, 'exactly one TradeEvent rewritten');
  return { signature: base58Encode(Buffer.alloc(64, sigSeed++)), slot, logs, receivedAtMs };
}
const CREATE = { signature: C.signature, slot: C.slot, logs: C.logMessages, receivedAtMs: at() };

const world = (curve) => createSolanaWorld({
  headSlot: HEAD,
  accounts: new Map([[MINT, ACC.mint_v2_c.account], [CURVE, curve], ...ROWS.map(([a, owner, amount]) => [a, tokenAccount(owner, amount)])]),
});
const URLS = ['https://rpc.provider-a.invalid/k', 'https://rpc.provider-b.invalid/k'];
const rpcOver = (nodes) => {
  const fetcher = solanaFetch(new Map(nodes.map((n, i) => [URLS[i], n])));
  return Object.assign(new ReadOnlyRpc(URLS.slice(0, nodes.length), { env: ENV0, fetcher }), { fetcher });
};

class FakeWS {
  static all = [];
  constructor(url) { Object.assign(this, { url, sent: [], listeners: {} }); FakeWS.all.push(this); }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] ?? []) fn(event); }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() { this.emit('close'); }
  msg(obj) { this.emit('message', { data: JSON.stringify(obj) }); }
}
/**
 * The production relay stream factory over FakeWS. `notes` are delivered in order; a note with `when(ctx)` is delivered
 * by the test (ctx.deliver) instead, e.g. after the evidence reads finished.
 */
async function stream({ notes, curve, nodes = null, enricherOptions = {} }) {
  FakeWS.all = [];
  const frames = [];
  let readNow = at(300);
  const w = world(curveAccount(curve));
  const rpc = rpcOver(nodes ? nodes(w) : [solPersona.honest(w), solPersona.honest(w)]);
  const factory = createPumpRelayStreamFactory({
    env: ENV0, rpc, enricherOptions: { nowFn: () => (readNow += 7), ...enricherOptions },
    clientOptions: { WebSocketImpl: FakeWS, nowFn: () => at(2_000) },
  });
  const s = await factory({ endpoint: 'wss://logs.example.invalid/ws', onData: (d) => { if (d.memeFrame) frames.push(d.memeFrame); } });
  const ws = FakeWS.all[0];
  const deliver = (n) => ws.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 11, result: { context: { slot: n.slot }, value: { signature: n.signature, err: null, logs: n.logs } } } });
  try {
    ws.emit('open');
    for (const req of ws.sent) ws.msg({ jsonrpc: '2.0', id: req.id, result: req.method === 'logsSubscribe' ? 11 : 12 });
    const later = [];
    for (const n of notes) {
      if (n.when) later.push(n.when({ deliver: () => deliver(n), rpc }));
      else deliver(n);
    }
    await Promise.all(later);
    await s.enricher.idle();
    return { frames, stats: s.getStats(), rpc };
  } finally {
    s.close();
  }
}
const verdicts = (r) => r.frames.map((f) => (f.complete ? 'complete' : f.enrichment.reason));

// ---------------------------------------------------------------------------------------------------------------------
// Finding 1 (P1): every reserve transition from the create to the agreed state, chained in on-chain order
// ---------------------------------------------------------------------------------------------------------------------
test('F1 reviewer replay: launch + two same-slot buys, chain holds the second; dropping the FIRST buy is STREAM_TRADE_GAP', async () => {
  const b1 = trade(DEV, S1);
  const b2 = trade(S1, S2);
  const opts = { curve: S2, enricherOptions: { streamWaitMs: 30 } };
  const dropped = await stream({ notes: [CREATE, b2], ...opts });
  assert.equal(dropped.frames.at(-1).complete, false, 'the second buy alone must not complete the frame');
  assert.deepEqual(verdicts(dropped), ['STREAM_TRADE_GAP', 'STREAM_TRADE_GAP']);
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b1], ...opts })), ['STREAM_TRADE_GAP', 'STREAM_TRADE_GAP'], 'dropping the second buy');
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b1, b2], ...opts })).at(-1), 'complete', 'every transition delivered');
  assert.deepEqual(verdicts(await stream({ notes: [CREATE, b2, b1], ...opts })).at(-1), 'complete', 'control: two same-slot buys in reverse order');
});

test('F1: a buy and a sell omitted between delivered trades (they move the curve, then a later buy) is STREAM_TRADE_GAP', async () => {
  // dev buy -> b1 (buy) -> s1 (sell) -> b3 (buy); the stream delivers the create and b3 only
  const b3 = trade(S1X, S3, { slot: C.slot + 1 });
  const r = await stream({ notes: [CREATE, b3], curve: S3, enricherOptions: { streamWaitMs: 30 } });
  assert.deepEqual(verdicts(r), ['STREAM_TRADE_GAP', 'STREAM_TRADE_GAP']);
  const full = await stream({ notes: [CREATE, trade(DEV, S1), trade(S1, S1X), b3], curve: S3 });
  assert.equal(verdicts(full).at(-1), 'complete', 'with the buy and sell delivered the chain reaches the state');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 2 (P2): honest out-of-order delivery is not refused
// ---------------------------------------------------------------------------------------------------------------------
test('F2: a same-slot buy delivered BEFORE its create is buffered and replayed: the create frame completes', async () => {
  const b1 = trade(DEV, S1, { user: addr(66) });
  const r = await stream({ notes: [b1, CREATE], curve: S1 });
  assert.deepEqual(verdicts(r), ['complete']);
  assert.deepEqual(r.frames[0].events.filter((e) => e.kind === 'buy').map((e) => e.buyer), [C.expected.events[1].fields.user, addr(66)], 'the create frame carries the buffered buy');
  assert.equal(r.stats.source.orphansReplayed, 1);
});

test('F2: a trade delivered AFTER the evidence reads finished is waited for (bounded), not refused', async () => {
  const b1 = trade(DEV, S1);
  const b2 = trade(S1, S2);
  let readsAtDelivery = 0;
  const late = {
    ...b2,
    when: ({ deliver, rpc }) => new Promise((resolve) => {
      const poll = () => { // deliver once the first frame's two providers have answered every read (3 each)
        const n = [...rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0);
        if (n < 6) return void setTimeout(poll, 1);
        readsAtDelivery = n;
        setTimeout(() => { deliver(); resolve(); }, 20);
      };
      poll();
    }),
  };
  const r = await stream({ notes: [CREATE, b1, late], curve: S2 });
  assert.ok(readsAtDelivery >= 6, 'the late trade arrived after the reads');
  assert.deepEqual(verdicts(r), r.frames.map(() => 'complete'), 'no frame refused');
  assert.ok(r.frames.length >= 2);
});

test('F2: a chain with a step older than maxSlotLag that never linked answers at once (no wait on a dead chain)', async () => {
  const source = new PumpCandidateSource({ env: ENV0 });
  source.ingestLogs({ ...CREATE, err: null });
  source.ingestLogs({ ...trade(S1, S2), err: null }); // its predecessor (DEV -> S1) never arrives
  source.onSlot(C.slot + 20);
  const t0 = Date.now();
  assert.equal(await source.whenChained(MINT, curveStateKey(S2), 5_000), false);
  assert.ok(Date.now() - t0 < 1_000);
  assert.equal(await source.whenChained(MINT, curveStateKey(DEV), 5_000), true, 'the delivered prefix is linked');
  assert.equal(await source.whenChained(addr(9), curveStateKey(DEV), 5_000), false, 'untracked mint');
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 3 (P2): every read carries its own context slot >= the floor; the retry decision uses per-read slots
// ---------------------------------------------------------------------------------------------------------------------
/** The curve is S1 up to HEAD and S2 from HEAD + 1 (a trade lands in HEAD + 1). */
const movingWorld = () => {
  const w = world(curveAccount(S1));
  w.canon.accounts.set(CURVE, (slot) => curveAccount(slot > HEAD ? S2 : S1));
  return w;
};
async function enrichOnce(nodes, limits = {}) {
  const out = [];
  let now = FRAME.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc: rpcOver(nodes), env: ENV0, nowFn: () => (now += 7), headSlotFn: () => HEAD + 1, onFrame: (f) => out.push(f), ...limits });
  enricher.submit(FRAME);
  await enricher.idle();
  return out[0];
}
const isAccounts = (method, params) => method === 'getMultipleAccounts' && params[0].length === 3;

test('F3 case one: curve read one slot behind but holders at the leader slot -> that provider is re-read (no false mismatch)', async () => {
  const w = movingWorld();
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { readAt: ({ method, params }) => (isAccounts(method, params) && !(params[1].minContextSlot > HEAD) ? HEAD : HEAD + 1) },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const f = await enrichOnce([x, y]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(f.enrichment.curve.realTokenReserves, S2.realTokenReserves.toString());
  assert.equal(x.log.filter((r) => isAccounts(r.method, r.params)).at(-1).params[1].minContextSlot, HEAD + 1, 'x re-read at the leader slot');
  assert.equal(y.count('getMultipleAccounts'), 2, 'the leader is not re-read');
});

test('F3 case two: a re-read pinned at slot N never accepts a holder list below N (getTokenLargestAccounts has no pin)', async () => {
  const w = movingWorld();
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: { readAt: ({ method, params }) => (method === 'getTokenLargestAccounts' || !(params[1]?.minContextSlot > HEAD) ? HEAD : HEAD + 1) },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const f = await enrichOnce([x, y], { lagRetryMs: 5 });
  assert.equal(f.complete, false);
  assert.equal(f.enrichment.reason, 'STALE_READ');
  assert.equal(x.count('getTokenLargestAccounts'), 3, 'one first read + two bounded lag re-reads, then refused');
});

test('F3 bounded extra retry: a provider still behind at the first re-read (-32016) that catches up just after it is read once more', async () => {
  const w = movingWorld();
  let caughtUp = false;
  const x = createSolanaNode({
    view: w.canon, name: 'x',
    hooks: {
      head: () => (caughtUp ? HEAD + 1 : HEAD),
      request: (method, params) => {
        if (params[1]?.minContextSlot > HEAD && !caughtUp) setTimeout(() => { caughtUp = true; }, 20);
        return undefined;
      },
    },
  });
  const y = createSolanaNode({ view: w.canon, name: 'y', hooks: { head: () => HEAD + 1 } });
  const t0 = Date.now();
  const f = await enrichOnce([x, y]);
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.ok(Date.now() - t0 >= 100, 'the extra re-read waited lagRetryMs');
  assert.deepEqual(x.log.filter((r) => isAccounts(r.method, r.params)).map((r) => r.params[1].minContextSlot), [C.slot, HEAD + 1, HEAD + 1]);
});

// ---------------------------------------------------------------------------------------------------------------------
// Finding 4 (P2): multi-label public suffixes never collapse distinct providers
// ---------------------------------------------------------------------------------------------------------------------
test('F4: rpc.provider-a.co.tz and rpc.provider-b.co.tz are two providers; one provider\'s subdomains stay one', () => {
  const start = (urls) => createPumpRelayStreamFactory({ env: { ...ENV0, MEME_JITO_RPC_URLS: urls } });
  assert.equal(typeof start('https://rpc.provider-a.co.tz/k,https://rpc.provider-b.co.tz/k'), 'function');
  assert.equal(new ReadOnlyRpc(['https://rpc.provider-a.co.tz/k', 'https://rpc.provider-b.co.tz/k'], { env: ENV0 }).providerCount, 2);
  for (const [a, b] of [['rpc.provider-a.com.gh', 'rpc.provider-b.com.gh'], ['x.p-a.or.tz', 'x.p-b.or.tz'], ['a.p1.co.uk', 'a.p2.co.uk']]) {
    assert.notEqual(rpcProviderKey(`https://${a}/`), rpcProviderKey(`https://${b}/`), `${a} vs ${b}`);
  }
  for (const [a, b] of [['a.provider-a.co.tz', 'b.provider-a.co.tz'], ['rpc.onehost.io', 'RPC.ONEHOST.io.'], ['a.g.alchemy.com', 'b.g.alchemy.com'], ['eu.helius-rpc.com', 'mainnet.helius-rpc.com']]) {
    assert.equal(rpcProviderKey(`https://${a}/`), rpcProviderKey(`https://${b}/`), `${a} vs ${b}`);
  }
  assert.throws(() => start('https://a.provider-a.co.tz/k,https://b.provider-a.co.tz/k'), (e) => e.code === 'EVIDENCE_NEEDS_TWO_RPC_HOSTS');
  assert.equal(rpcProviderKey('https://rpc.provider-a.invalid/k'), 'rpc.provider-a.invalid', 'reserved names keep the full host');
  assert.equal(rpcProviderKey('https://10.0.0.1:8899/'), '10.0.0.1');
  assert.equal(rpcProviderKey('not a url'), null);
});

// ---------------------------------------------------------------------------------------------------------------------
// Latency: honest in-step providers stay one parallel round (no retry, no stream wait)
// ---------------------------------------------------------------------------------------------------------------------
test('hot path: in-order honest stream -> one parallel round per provider, no wait; frame time reported', async () => {
  const b1 = trade(DEV, S1);
  const t0 = process.hrtime.bigint();
  const r = await stream({ notes: [CREATE, b1], curve: S1 });
  const ms = Number(process.hrtime.bigint() - t0) / 1e6;
  assert.deepEqual(verdicts(r), ['complete', 'complete']);
  assert.ok(ms < 300, `no stream wait / lag backoff on the honest path (${ms.toFixed(1)} ms)`);
  const reads = [...r.rpc.fetcher.requests.values()];
  assert.deepEqual(reads, [6, 6], 'two frames x (accounts + largest + holders), each provider once per frame');
});
