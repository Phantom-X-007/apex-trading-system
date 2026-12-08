/**
 * W69 attack-matrix fix (Lane B): the pump evidence provider quorum and the stream start rule, against the bot's real
 * ReadOnlyRpc over the shared Solana simulator. Each test pins one way a quorum can be wrong (a sibling fix failed on
 * each): comparing a field with itself, refusing honest providers one slot apart, caching a provider that was down,
 * treating equivalent encodings as different, counting a missing answer as agreement. Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { ReadOnlyRpc } from '../../meme_rpc_jito.mjs';
import { createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PUMP_PROGRAM_ID, base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { BONDING_CURVE_DISCRIMINATOR, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID } from '../../pump_evidence_enricher.mjs';
import { associatedTokenAddress } from '../../solana_pda.mjs';
import { SolTransportDown, createSolanaNode, createSolanaWorld, solPersona, solanaFetch } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import { frameTo, reserves, withHistory } from './w69_meme_stream_fixture.mjs';

const ENV0 = Object.freeze({ MEME_JITO_LIVE_ARMED: '0' });
const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
const C = EVT.transactions.find((t) => t.label === 'create_v2_c');
const SUPPLY = 10n ** 15n;
const pct = (bps) => SUPPLY * BigInt(bps) / 10_000n;
const addr = (seed) => base58Encode(Buffer.alloc(32, seed));

const tokenAccount = (mint, owner, amount) => {
  const b = Buffer.alloc(165);
  base58Decode(mint, 32).copy(b, 0);
  base58Decode(owner, 32).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = 1;
  return { owner: TOKEN_2022_PROGRAM_ID, data: Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]) };
};
function midCurve(rtr) {
  const vtr = rtr + 279_900_000_000_000n;
  const vsr = 30_000_000_000n * 1_073_000_000_000_000n / vtr;
  const b = Buffer.alloc(206);
  BONDING_CURVE_DISCRIMINATOR.copy(b, 0);
  [vtr, vsr, rtr, vsr - 30_000_000_000n, SUPPLY].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  base58Decode(C.expected.events[0].fields.creator, 32).copy(b, 49);
  return { owner: PUMP_PROGRAM_ID, data: b };
}
// round 4: a frame completes only when the curve read is the state its own trades reach -> create, dev buy, one buy to 40 %
const FRAME = frameTo(reserves(pct(4_000)));
const MINT = FRAME.launch.asset;
const CURVE = FRAME.launch.bondingCurve;
const CURVE_ATA = associatedTokenAddress(CURVE, MINT, TOKEN_2022_PROGRAM_ID);
const HEAD = C.slot + 2;
const ROWS = [[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])];

function world({ rows = ROWS, curve = midCurve(pct(4_000)), mint = ACC.mint_v2_c.account } = {}) {
  const accounts = new Map([[MINT, mint], [CURVE, curve]]);
  for (const [a, owner, amount] of rows) accounts.set(a, tokenAccount(MINT, owner, amount));
  return createSolanaWorld({ headSlot: HEAD, accounts });
}
const setRows = (rows) => (m) => {
  for (const key of [...m.keys()]) if (key !== MINT && key !== CURVE) m.delete(key);
  for (const [a, owner, amount] of rows) m.set(a, tokenAccount(MINT, owner, amount));
};
const URLS = ['https://rpc.provider-a.invalid/k', 'https://rpc.provider-b.invalid/k', 'https://rpc.provider-c.invalid/k'];
const rpcOver = (nodes, urls = URLS) => {
  const fetcher = solanaFetch(new Map(nodes.map((n, i) => [urls[i], withHistory(n)])));
  return Object.assign(new ReadOnlyRpc(urls.slice(0, nodes.length), { env: ENV0, fetcher }), { fetcher });
};
async function enrich(rpc, { frames = [FRAME] } = {}) {
  const out = [];
  let now = FRAME.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: () => (now += 7), headSlotFn: () => HEAD + 1, onFrame: (f) => out.push(f) });
  for (const frame of frames) {
    enricher.submit(frame);
    await enricher.idle();
  }
  return out;
}
const one = async (rpc, frame = FRAME) => (await enrich(rpc, { frames: [frame] }))[0];
const holders = (f) => f.events.find((e) => e.kind === 'holders').balances;

test('baseline: two honest providers on distinct domains -> evidence (complete: true)', async () => {
  const w = world();
  const f = await one(rpcOver([solPersona.honest(w), solPersona.honest(w)]));
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(holders(f).length, 5);
});

test('provider A vs provider B, never a field with itself: B alone (or A alone) differing in any read refuses', async () => {
  const mintBytes = Buffer.from(ACC.mint_v2_c.account.data[0], 'base64');
  mintBytes.writeUInt32LE(1, 46); // freeze authority: None -> Some(addr(60))
  base58Decode(addr(60), 32).copy(mintBytes, 50);
  const edits = {
    mint: (m) => m.set(MINT, { owner: ACC.mint_v2_c.account.owner, data: mintBytes }),
    curve: (m) => m.set(CURVE, midCurve(pct(3_900))),
    curveAtaAndHolder: setRows([[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500) - pct(100)], [addr(1), addr(41), pct(600)], ...[2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])]),
    holderOwner: setRows([...ROWS.slice(0, 4), [addr(4), addr(99), pct(500)]]),
  };
  for (const [name, edit] of Object.entries(edits)) {
    const w = world();
    const lone = solPersona.forked(w, { edit, label: name });
    const alone = await one(rpcOver([lone, solPersona.forked(w, { edit, label: `${name}-2` })]), name === 'curve' ? frameTo(reserves(pct(3_900))) : FRAME);
    assert.equal(alone.complete, true, `${name}: the edited state is valid evidence on its own (${alone.enrichment.reason})`);
    for (const nodes of [[solPersona.honest(w), lone], [lone, solPersona.honest(w)]]) {
      const f = await one(rpcOver(nodes));
      assert.equal(f.complete, false, `${name}: providers disagree`);
      assert.equal(f.enrichment.reason, 'EVIDENCE_PROVIDER_MISMATCH', name);
    }
  }
});

test('honest providers one slot apart are not refused (same state; or a change re-read at the leader slot)', async () => {
  const w = world();
  const ahead = createSolanaNode({ view: w.canon, name: 'ahead', hooks: { head: (v) => v.head + 1 } });
  // round 11: the history reaches the higher read slot, so the node one slot behind confirms it (one slot later, as live)
  let later = false;
  const behind = createSolanaNode({ view: w.canon, name: 'behind', hooks: { head: (v) => v.head + (later ? 1 : 0), request: (m) => { later ||= m === 'getBlocks'; } } });
  const f = await one(rpcOver([behind, ahead]));
  assert.equal(f.complete, true, f.enrichment.reason);

  // the curve changes at HEAD + 1; A answers at HEAD first, then catches up; B is already at HEAD + 1
  const before = midCurve(pct(4_000));
  const after = midCurve(pct(3_950));
  const moving = world({ curve: before });
  moving.canon.accounts.set(CURVE, (slot) => (slot > HEAD ? after : before));
  let aReads = 0;
  const lagging = createSolanaNode({ view: moving.canon, name: 'lagging', hooks: { head: (v) => (aReads++ < 3 ? v.head : v.head + 1) } });
  const leader = createSolanaNode({ view: moving.canon, name: 'leader', hooks: { head: (v) => v.head + 1 } });
  const g = await one(rpcOver([lagging, leader]), frameTo(reserves(pct(3_950))));
  assert.equal(g.complete, true, g.enrichment.reason);
  const retried = lagging.log.filter((r) => r.method === 'getMultipleAccounts').map((r) => r.params[1].minContextSlot);
  assert.deepEqual(retried.slice(2), [HEAD + 1, HEAD + 1], 'the lagging provider is re-read once, pinned at the leader slot');
  assert.equal(leader.count('getMultipleAccounts'), 2, 'the leader is not re-read');
  assert.equal(g.enrichment.curve.realTokenReserves, pct(3_950).toString(), 'evidence is the state both agree on');
});

test('a provider that was down at start is asked again on every frame (never cached out)', async () => {
  const w = world();
  let down = true;
  const flaky = createSolanaNode({ view: w.canon, name: 'flaky', hooks: { request: () => { if (down) throw new SolTransportDown(); } } });
  const rpc = rpcOver([solPersona.honest(w), flaky]);
  const out = [];
  let now = FRAME.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: () => (now += 7), headSlotFn: () => HEAD + 1, onFrame: (f) => out.push(f) });
  enricher.submit(FRAME);
  await enricher.idle();
  assert.equal(out[0].complete, false);
  assert.equal(out[0].enrichment.reason, 'EVIDENCE_QUORUM_UNMET');
  down = false;
  const asked = rpc.fetcher.requests.get(URLS[1]);
  enricher.submit({ ...FRAME, decision: { ...FRAME.decision, ms: FRAME.decision.ms + 1 } });
  await enricher.idle();
  assert.equal(out[1].complete, true, out[1].enrichment.reason);
  assert.ok(rpc.fetcher.requests.get(URLS[1]) > asked, 'the recovered provider was read again');
});

test('equivalent encodings agree: row order of equal amounts, ui fields, leading zeros, rentEpoch / lamports / space', async () => {
  const w = world();
  const reencode = createSolanaNode({
    view: w.canon, name: 'reencode',
    hooks: {
      result: (method, out) => {
        if (method === 'getTokenLargestAccounts') {
          const rows = out.value.map((r) => ({ decimals: r.decimals, amount: r.amount.padStart(20, '0'), address: r.address, uiAmount: Number(r.amount) / 1e6, uiAmountString: 'x' }));
          return { ...out, value: [rows[0], ...rows.slice(1).reverse()] }; // the four 5 % rows tie
        }
        if (method === 'getMultipleAccounts') {
          return { ...out, value: out.value.map((a) => (a ? { owner: a.owner, data: a.data, executable: false, lamports: 7, rentEpoch: 361 } : a)) };
        }
        return undefined;
      },
    },
  });
  const f = await one(rpcOver([solPersona.honest(w), reencode]));
  assert.equal(f.complete, true, f.enrichment.reason);
});

test('a missing answer is never agreement: down, RPC error, null account, 2-of-3 with one silent', async () => {
  const w = world();
  const cases = [
    ['down', solPersona.down(w), 'EVIDENCE_QUORUM_UNMET'],
    // PR #821 round 3: -32016 is a typed lag, re-read on the bounded budget; still below its floor after it -> STALE_READ
    ['behind minContextSlot', createSolanaNode({ view: w.canon, name: 'behind', hooks: { head: () => C.slot - 1 } }), 'STALE_READ'],
    ['null mint', solPersona.liar(w, { lie: (m, out) => (m === 'getMultipleAccounts' && out.value.length === 3 ? { ...out, value: [null, out.value[1], out.value[2]] } : undefined) }), 'MINT_MISSING'],
    ['empty holder list', solPersona.liar(w, { lie: (m, out) => (m === 'getTokenLargestAccounts' ? { ...out, value: [] } : undefined) }), 'LARGEST_MALFORMED'],
  ];
  for (const [name, silent, reason] of cases) {
    for (const nodes of [[solPersona.honest(w), silent], [silent, solPersona.honest(w)]]) {
      const f = await one(rpcOver(nodes));
      assert.equal(f.complete, false, name);
      assert.equal(f.enrichment.reason, reason, name);
    }
  }
  const three = await one(rpcOver([solPersona.honest(w), solPersona.honest(w), solPersona.down(w)]));
  assert.equal(three.enrichment.reason, 'EVIDENCE_QUORUM_UNMET', 'two agreeing never outvote a silent third');
  const all = await one(rpcOver([solPersona.down(w), solPersona.down(w)]));
  assert.equal(all.enrichment.reason, 'RPC_ERROR');
});

test('start: >= 2 distinct RPC hosts (registrable domains) or the stream factory refuses EVIDENCE_NEEDS_TWO_RPC_HOSTS', () => {
  const start = (urls) => createPumpRelayStreamFactory({ env: { ...ENV0, MEME_JITO_RPC_URLS: urls } });
  for (const urls of ['https://rpc.onehost.io/k', 'https://a.onehost.io/k,https://b.onehost.io/k', 'https://onehost.io/k,https://RPC.ONEHOST.io./x']) {
    assert.throws(() => start(urls), (e) => e.code === 'EVIDENCE_NEEDS_TWO_RPC_HOSTS', urls);
  }
  assert.equal(typeof start('https://rpc.onehost.io/k,https://rpc.twohost.io/k'), 'function');
  assert.throws(() => createPumpRelayStreamFactory({ env: ENV0, rpc: { call: async () => null } }), (e) => e.code === 'EVIDENCE_NEEDS_TWO_RPC_HOSTS', 'a transport that cannot name its providers');
  assert.equal(typeof createPumpRelayStreamFactory({ env: ENV0, rpc: null }), 'function', 'rpc: null keeps evidence off (frames stay incomplete)');
  assert.equal(new ReadOnlyRpc(['https://a.onehost.io', 'https://b.onehost.io', 'https://twohost.io'], { env: ENV0 }).providerCount, 2);
});

test('the enricher itself refuses a one-provider transport per frame (no single-witness path)', async () => {
  const w = world();
  const hostile = solPersona.forked(w, { edit: setRows(ROWS) });
  const f = await one(rpcOver([hostile, hostile], ['https://a.onehost.io/k', 'https://b.onehost.io/k']));
  assert.equal(f.enrichment.reason, 'EVIDENCE_NEEDS_TWO_RPC_HOSTS');
  const g = await one({ call: async () => { throw new Error('never asked'); } });
  assert.equal(g.enrichment.reason, 'EVIDENCE_NEEDS_TWO_RPC_HOSTS');
});

test('providers are read in parallel: every provider\'s first round is in flight before any answer returns', async () => {
  const w = world();
  const nodes = [solPersona.honest(w), solPersona.honest(w), solPersona.honest(w)];
  const inner = solanaFetch(new Map(nodes.map((n, i) => [URLS[i], withHistory(n)])));
  const inFlight = { accounts: 0, blocks: 0 };
  const peak = { accounts: 0, blocks: 0 };
  const fetcher = async (url, init) => {
    const k = JSON.parse(init.body).method === 'getBlock' ? 'blocks' : 'accounts';
    peak[k] = Math.max(peak[k], ++inFlight[k]);
    await new Promise((r) => setTimeout(r, 5));
    try { return await inner(url, init); } finally { inFlight[k]--; }
  };
  const f = await one(new ReadOnlyRpc(URLS, { env: ENV0, fetcher }));
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(peak.accounts, 6, '3 providers x (accounts + largest) in flight at once');
  assert.equal(peak.blocks, 9, 'round 11: 3 providers x 3 blocks (create slot .. read slot) in flight at once');
});
