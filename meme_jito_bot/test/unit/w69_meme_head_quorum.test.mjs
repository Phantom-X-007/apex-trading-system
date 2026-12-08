// W69 (lane-b) cross-bot fix on PR #818: the shared blockhash cache now serves only a head that >= 2 distinct RPC
// providers confirm (sol_rpc_safety.fetchQuorumSolHead). The meme executor feeds that cache from MEME_JITO_RPC_URLS
// grouped by registrable domain, so an entry signs only on a two-provider head, and:
//   - fewer than two providers configured is a named start refusal (MEME_JITO_NEEDS_TWO_RPC_HOSTS), never a silent
//     single-provider fallback;
//   - a restart holding positions still comes up reduce-only when only one provider answers (or is configured), and its
//     exits go out: HALT / FLATTEN paths are never blocked by the quorum. On 5335e29e the shared client's two-provider
//     genesis read refused that restart (GENESIS_UNREADABLE (GENESIS_QUORUM_UNMET)), wedging the exits.
// Fake network only (w69_live_world.mjs); throwaway keypair from a fixed seed; nothing armed outside the fake world.
import assert from 'node:assert/strict';
import test from 'node:test';

import * as F from '../../../sol_jito_bot/test/helpers/fake_solana_network.mjs';
import { entryRecord, liveEnv, runtime, temp, world } from './w69_live_world.mjs';

const T0 = 1_900_000_000_000;
const down = () => new Response('down', { status: 503 });
const json = (id, result) => new Response(JSON.stringify({ jsonrpc: '2.0', id, result }), { status: 200 });
const sides = (w) => w.net.calls.sentBundles.length;
const refusedWith = (...codes) => (err) => err.code === 'ARMED_PREFLIGHT_REFUSED' && codes.every((c) => err.problems.some((p) => p.includes(c)));

/** The world's fetch with the second provider replaced by `second(req)` when it returns a Response. */
function withSecond(w, second) {
  return {
    ...w,
    fetch: async (url, init) => {
      if (String(url) === F.FAKE_FALLBACK_RPC_URL && typeof init?.body === 'string') {
        const r = await second(JSON.parse(init.body));
        if (r) return r;
      }
      return w.fetch(url, init);
    },
  };
}

async function openedPosition(t, w, dir, clock) {
  const mint = w.addMint('w69-head-quorum');
  const live = await runtime(t, w, { dir, clock });
  await live.onRecords([entryRecord(mint, clock)]);
  w.landAll();
  clock.now += 1_000;
  await live.tick({ force: true });
  assert.deepEqual(live.ledger.list().map((p) => p.status), ['OPEN']);
  live.release();
  return mint;
}

test('honest: two providers serving the same chain confirm the head; the entry buys and both were asked', async (t) => {
  const w = world();
  const clock = { now: T0 };
  const mint = w.addMint('w69-head-quorum-honest');
  const live = await runtime(t, w, { dir: temp(t), clock });
  await live.onRecords([entryRecord(mint, clock)]);
  assert.equal(sides(w), 1, 'the BUY went out');
  for (const log of [w.net.calls.rpc, w.net.calls.fallbackRpc]) assert.ok(log.some((c) => c.method === 'getLatestBlockhash'), 'each provider was read');
});

test('one provider configured, flat ledger: the start refuses MEME_JITO_NEEDS_TWO_RPC_HOSTS (never a single-provider fallback)', async (t) => {
  const w = world();
  await assert.rejects(
    runtime(t, w, { dir: temp(t), clock: { now: T0 }, env: liveEnv({ MEME_JITO_RPC_URLS: F.FAKE_RPC_URL }) }),
    refusedWith('MEME_JITO_NEEDS_TWO_RPC_HOSTS', 'HEAD_QUORUM_UNMET'),
  );
});

test('two URLs of ONE registrable domain serving the same lie count as one provider: refused', async (t) => {
  const w = world();
  const A = 'https://a.rpc-one.com/';
  const B = 'https://b.rpc-one.com/';
  const oneHost = { ...w, fetch: (url, init) => w.fetch([A, B].includes(String(url)) ? F.FAKE_RPC_URL : url, init) };
  await assert.rejects(
    runtime(t, oneHost, { dir: temp(t), clock: { now: T0 }, env: liveEnv({ MEME_JITO_RPC_URLS: `${A},${B}` }) }),
    refusedWith('MEME_JITO_NEEDS_TWO_RPC_HOSTS', 'HEAD_QUORUM_UNMET'),
  );
});

test('two providers disagreeing on the blockhash at one slot: the entry start refuses HEAD_PROVIDER_DISAGREEMENT', async (t) => {
  const w = world();
  const forked = withSecond(w, (req) => (req.method === 'getLatestBlockhash'
    ? json(req.id, { context: { slot: Number(w.net.state.slot) }, value: { blockhash: F.pubkeyFor('w69-fork'), lastValidBlockHeight: Number(w.net.state.lastValidBlockHeight) } })
    : null));
  await assert.rejects(runtime(t, forked, { dir: temp(t), clock: { now: T0 } }), refusedWith('HEAD_PROVIDER_DISAGREEMENT'));
});

test('restart holding a position with the second provider down: comes up reduce-only and the flatten sells (old: GENESIS_QUORUM_UNMET)', async (t) => {
  const w = world();
  const dir = temp(t);
  const clock = { now: T0 };
  await openedPosition(t, w, dir, clock);
  const oneUp = withSecond(w, () => down());
  clock.now += 1_000;
  const live = await runtime(t, oneUp, { dir, clock });
  assert.ok(live.reduceOnlyStart, 'reduce-only, not refused');
  assert.equal(live.reduceOnly(), 'restart:BLOCKHASH_NOT_FRESH');
  await live.flatten('runner_stopped');
  assert.equal(sides(w), 2, 'the SELL went out on the one provider that answers');
});

test('restart holding a position with ONE provider configured: reduce-only (MEME_JITO_NEEDS_TWO_RPC_HOSTS) and the flatten sells', async (t) => {
  const w = world();
  const dir = temp(t);
  const clock = { now: T0 };
  await openedPosition(t, w, dir, clock);
  clock.now += 1_000;
  const live = await runtime(t, w, { dir, clock, env: liveEnv({ MEME_JITO_RPC_URLS: F.FAKE_RPC_URL }) });
  assert.ok(live.reduceOnlyStart);
  assert.match(String(live.reduceOnly()), /^restart:BLOCKHASH_NOT_FRESH\+MEME_JITO_NEEDS_TWO/);
  await live.flatten('runner_stopped');
  assert.equal(sides(w), 2);
});
