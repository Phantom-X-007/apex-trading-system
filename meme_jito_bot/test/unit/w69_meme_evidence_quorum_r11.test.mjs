/**
 * W69 PR #821 round 11 (OpenAI re-review of d81fafc9: P1 shared omission, P2 read-only reference), Lane B. Rounds 8-10
 * proved a frame complete from getSignaturesForAddress, which reads Agave's Blockstore address index: written by
 * TransactionStatusService on its own thread, never gated on confirmed completeness, so two HONEST providers can omit
 * the same confirmed transactions; and it lists every account reference, read-only ones included. Now each provider's
 * getBlocks fixes the produced slots of [create slot, highest curve read] and getBlock (gated on TSS: -32014 until the
 * slot's statuses are written) gives, per slot, the successful transactions holding the curve WRITABLE. The two Codex
 * fixtures fail on d81fafc9 and pass here. Disarmed: nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { PumpCandidateSource } from '../../pump_candidate_source.mjs';
import { base58Encode } from '../../pump_event_decoder.mjs';
import * as enricherModule from '../../pump_evidence_enricher.mjs';
import { createSolanaNode, solPersona } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import { C, CREATE, CURVE, DEV, ENV0, FULL_SIG, curveAccount, onChain, pct, reserves, rpcOver, trade, world } from './w69_meme_stream_fixture.mjs';
import { rowLedger } from './w69_two_provider_mirror.mjs';

const L = C.slot;
const S = reserves(pct(7_000));
let counter = 0;
const key = (size) => { const b = Buffer.alloc(size, 33); b.writeUInt32BE(++counter); b.writeUInt32BE(Math.imul(counter, 2_654_435_761) >>> 0, 4); return base58Encode(b); };
const fresh = (note) => {
  const signature = key(64);
  FULL_SIG.set(signature.slice(0, 20), signature);
  return { ...note, signature };
};
const FAST = { confirmWaitMs: 60, confirmPollMs: 5 };

async function enrich(nodes, frame, limits = {}, head = L + 2, enricher = null) {
  const rpc = rpcOver(nodes);
  const out = [];
  let now = frame.decision.ms;
  const e = enricher ?? new enricherModule.PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: () => (now += 7), headSlotFn: () => head, onFrame: (f) => out.push(f), ...limits });
  e.submit(frame);
  await e.idle();
  return { frame: out[0], rpc, enricher: e, out };
}
const verdict = (f) => (f.complete ? 'complete' : f.enrichment.reason);
const devFrame = () => new PumpCandidateSource({ env: ENV0 }).ingestLogs({ ...CREATE, err: null }).frames[0];
const honest2 = (w) => [solPersona.honest(w), solPersona.honest(w)];
/** A world at mint C's create state (head L + 2) whose chain (blocks) holds `rows`. */
const chainWorld = (rows, head = L + 2) => Object.assign(world(curveAccount(DEV), head), { history: rows });

// ---------------------------------------------------------------------------------------------------------------------
// The two Codex fixtures (both fail on d81fafc9)
// ---------------------------------------------------------------------------------------------------------------------
test('P1 shared omission: both providers\' address index omits two offsetting trades, their blocks carry them -> CHAIN_HISTORY_MISMATCH', async () => {
  const w = chainWorld(onChain([CREATE, fresh(trade(DEV, S)), fresh(trade(S, DEV))]));
  w.index = onChain([CREATE]); // TSS behind on both providers: the index lists the create alone
  const { frame } = await enrich(honest2(w), devFrame());
  assert.equal(frame.complete, false, 'a frame missing two confirmed trades published complete');
  assert.equal(frame.enrichment.reason, 'CHAIN_HISTORY_MISMATCH');
  const control = chainWorld(onChain([CREATE]));
  assert.equal(verdict((await enrich(honest2(control), devFrame())).frame), 'complete', 'control: the create alone on chain');
});

test('P2 read-only reference: a successful transaction reading the curve (not writing it) does not refuse the frame', async () => {
  const [create] = onChain([CREATE]);
  const w = chainWorld([{ ...create, signature: key(64), slot: L + 1, readOnly: true }, create]);
  assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'complete');
  w.history = [{ ...create, signature: key(64), slot: L + 1 }, create]; // the same transaction holding it writable
  assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'CHAIN_HISTORY_MISMATCH', 'a writable non-trade transaction refuses');
  w.history = [{ ...create, signature: key(64), slot: L + 1, err: { InstructionError: [0, { Custom: 6001 }] } }, create];
  assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'complete', 'a failed transaction changes no state');
});

// ---------------------------------------------------------------------------------------------------------------------
// TSS readiness, confirmation, skipped slots, span bound
// ---------------------------------------------------------------------------------------------------------------------
test('TSS not ready on one provider (-32014), then ready -> complete; never ready, or never confirmed -> CHAIN_HISTORY_UNCONFIRMED', async () => {
  const w = chainWorld(onChain([CREATE]));
  const behindFor = (polls) => {
    const asked = new Map();
    return createSolanaNode({ view: w.canon, name: 'tss-behind', hooks: { blockReady: (slot) => { asked.set(slot, (asked.get(slot) ?? 0) + 1); return asked.get(slot) > polls; } } });
  };
  const late = behindFor(2);
  assert.equal(verdict((await enrich([late, solPersona.honest(w)], devFrame(), FAST)).frame), 'complete');
  assert.equal(late.count('getBlock'), 3 * 3, 'each of the 3 slots asked until written (2 x -32014, then the block)');
  assert.equal(verdict((await enrich([behindFor(1e9), solPersona.honest(w)], devFrame(), FAST)).frame), 'CHAIN_HISTORY_UNCONFIRMED');
  let lag = 2; // the confirmed fork one, then zero slots behind the curve read: getBlocks stops short of it, then reaches it
  const confirming = createSolanaNode({ view: w.canon, hooks: { get confirmedLag() { return lag > 0 ? lag-- : 0; } } });
  assert.equal(verdict((await enrich([confirming, solPersona.honest(w)], devFrame(), FAST)).frame), 'complete');
  const never = createSolanaNode({ view: w.canon, hooks: { confirmedLag: 1 } });
  assert.equal(verdict((await enrich([never, solPersona.honest(w)], devFrame(), FAST)).frame), 'CHAIN_HISTORY_UNCONFIRMED');
});

test('skipped slots: only when EVERY provider lists the slot as not produced; one provider alone never decides', async () => {
  const rows = onChain([CREATE]);
  const w = chainWorld(rows);
  const skipsAlone = createSolanaNode({ view: w.canon, hooks: { ledger: rowLedger(() => rows, new Set([L + 1])) } });
  assert.equal(verdict((await enrich([skipsAlone, solPersona.honest(w)], devFrame())).frame), 'CHAIN_HISTORY_MISMATCH');
  assert.equal(verdict((await enrich([solPersona.honest(w), skipsAlone], devFrame())).frame), 'CHAIN_HISTORY_MISMATCH');
  w.skippedSlots.add(L + 1);
  assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'complete', 'control: both list it as skipped');
  w.skippedSlots.clear();
  for (const code of [-32007, -32009]) { // listed as produced by getBlocks, then called skipped by getBlock: self-contradiction
    const liar = createSolanaNode({ view: w.canon, hooks: { request: (m, p) => (m === 'getBlock' && p[0] === L + 1 ? { error: { code, message: 'skipped' } } : undefined) } });
    assert.equal(verdict((await enrich([liar, solPersona.honest(w)], devFrame())).frame), 'CHAIN_HISTORY_MALFORMED', String(code));
  }
  const hidesTrade = onChain([CREATE, fresh(trade(DEV, S, { slot: L + 1 })), fresh(trade(S, DEV, { slot: L + 1 }))]);
  const truth = chainWorld(hidesTrade);
  const skipsTheTradeSlot = createSolanaNode({ view: truth.canon, hooks: { ledger: rowLedger(() => hidesTrade, new Set([L + 1])) } });
  assert.equal(verdict((await enrich([skipsTheTradeSlot, solPersona.honest(truth)], devFrame())).frame), 'CHAIN_HISTORY_MISMATCH', 'a slot "skipped" to hide a net-zero pair');
});

test('span bound: more than maxHistorySlots produced slots -> CHAIN_HISTORY_TOO_LONG (64 by default); skipped slots do not count', async () => {
  const rows = onChain([CREATE]);
  const got = {};
  for (const head of [L + 63, L + 64]) {
    const w = chainWorld(rows, head);
    got[head - L + 1] = verdict((await enrich(honest2(w), devFrame(), {}, head)).frame);
  }
  assert.deepEqual(got, { 64: 'complete', 65: 'CHAIN_HISTORY_TOO_LONG' });
  const w = chainWorld(rows);
  assert.equal(verdict((await enrich(honest2(w), devFrame(), { maxHistorySlots: 2 })).frame), 'CHAIN_HISTORY_TOO_LONG');
  w.skippedSlots.add(L + 1);
  assert.equal(verdict((await enrich(honest2(w), devFrame(), { maxHistorySlots: 2 })).frame), 'complete', '2 produced of 3 slots');
  const far = honest2(chainWorld(rows, L + 4));
  assert.equal(verdict((await enrich(far, devFrame(), { maxHistorySlots: 2 }, L + 4)).frame), 'CHAIN_HISTORY_TOO_LONG');
  assert.equal(far[0].count('getBlock'), 0, 'too many produced slots refuses after getBlocks, before any block read');
  // Round 12 (OpenAI re-review of dcf950e3): the bound is on PRODUCED slots only; a wide range of mostly skipped slots
  // with exactly N produced completes (a numeric-distance preflight refused it).
  const wide = chainWorld(rows, L + 128);
  wide.skippedSlots = new Set(); // the fixture ledger reads this set
  const wideNodes = honest2(wide);
  for (let s = L + 1; s <= L + 65; s++) wide.skippedSlots.add(s); // 129 slots, 65 skipped -> 64 produced
  assert.equal(verdict((await enrich(wideNodes, devFrame(), {}, L + 128)).frame), 'complete', '64 produced of 129 slots');
  wide.skippedSlots.delete(L + 1); // 65 produced
  assert.equal(verdict((await enrich(wideNodes, devFrame(), {}, L + 128)).frame), 'CHAIN_HISTORY_TOO_LONG');
});

// ---------------------------------------------------------------------------------------------------------------------
// Rounds 9-10 shape checks, at block level: malformed answers, full-signature identity, repeated transactions
// ---------------------------------------------------------------------------------------------------------------------
test('malformed block answers on one provider -> CHAIN_HISTORY_MALFORMED, never dropped as failed or empty', async () => {
  const w = chainWorld(onChain([CREATE]));
  const tx0 = (b) => b.transactions[0];
  const blockEdits = {
    'null block': () => null,
    'transactions not an array': (b) => ({ ...b, transactions: {} }),
    'no signatures': (b) => (delete tx0(b).transaction.signatures, b),
    'bad signature': (b) => ((tx0(b).transaction.signatures = ['x']), b),
    'no account keys': (b) => (delete tx0(b).transaction.accountKeys, b),
    'writable not a boolean': (b) => ((tx0(b).transaction.accountKeys[1].writable = 'true'), b),
    'pubkey missing': (b) => (delete tx0(b).transaction.accountKeys[1].pubkey, b),
    'meta null': (b) => ((tx0(b).meta = null), b),
    'err missing': (b) => (delete tx0(b).meta.err, b),
    'transaction twice': (b) => ({ ...b, transactions: [tx0(b), tx0(b)] }),
  };
  // Round 12 (OpenAI re-review of dcf950e3): an object or name that is not a known TransactionError variant is malformed
  const notVariants = [{}, { IndisputablyNotAnAgaveError: true }, 'NotAVariant', { InstructionError: null }, { InstructionError: [0, 'x'], AccountInUse: 1 }];
  for (const err of [false, 0, '', [], true, ...notVariants]) blockEdits[`err ${JSON.stringify(err)}`] = (b) => ((tx0(b).meta.err = err), b);
  const got = {};
  for (const [name, edit] of Object.entries(blockEdits)) {
    const node = createSolanaNode({ view: w.canon, hooks: { result: (m, out, p) => (m === 'getBlock' && p[0] === L ? edit(structuredClone(out)) : undefined) } });
    got[name] = verdict((await enrich([solPersona.honest(w), node], devFrame())).frame);
  }
  const listEdits = { 'not an array': () => ({}), 'not integers': (s) => s.map(String), unsorted: (s) => [...s].reverse(), repeated: (s) => [s[0], ...s], 'below the range': (s) => [L - 1, ...s], 'past the range': (s) => [...s, L + 9] };
  for (const [name, edit] of Object.entries(listEdits)) {
    const node = createSolanaNode({ view: w.canon, hooks: { result: (m, out) => (m === 'getBlocks' ? edit(out) : undefined) } });
    got[`getBlocks ${name}`] = verdict((await enrich([node, solPersona.honest(w)], devFrame())).frame);
  }
  assert.deepEqual(Object.entries(got).filter(([, v]) => v !== 'CHAIN_HISTORY_MALFORMED'), [], JSON.stringify(got));
  for (const err of ['AccountInUse', { InstructionError: [0, { Custom: 6001 }] }]) { // real failed-tx shapes: ignored
    w.history = [{ ...onChain([CREATE])[0], signature: key(64), err }, ...onChain([CREATE])];
    assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'complete', JSON.stringify(err));
  }
});

test('a provider substituting a different full signature with the same 20-char prefix, or a silent getBlock -> refused', async () => {
  const [create] = onChain([CREATE]);
  const w = chainWorld([create]);
  const substitute = create.signature.slice(0, -1) + (create.signature.endsWith('1') ? '2' : '1');
  const node = createSolanaNode({ view: w.canon, hooks: { ledger: rowLedger(() => [{ ...create, signature: substitute }]) } });
  assert.equal(verdict((await enrich([solPersona.honest(w), node], devFrame())).frame), 'CHAIN_HISTORY_MISMATCH');
  const silent = createSolanaNode({ view: w.canon, hooks: { request: (m) => (m === 'getBlock' ? { error: { code: -32000, message: 'unavailable' } } : undefined) } });
  assert.equal(verdict((await enrich([silent, solPersona.honest(w)], devFrame())).frame), 'CHAIN_HISTORY_MISSING');
  const extra = createSolanaNode({ view: w.canon, hooks: { ledger: rowLedger(() => onChain([fresh(trade(DEV, S)), fresh(trade(S, DEV))], [create])) } });
  assert.equal(verdict((await enrich([extra, solPersona.honest(w)], devFrame())).frame), 'CHAIN_HISTORY_MISMATCH', 'one provider\'s blocks hold a net-zero pair');
  assert.equal(verdict((await enrich(honest2(w), devFrame())).frame), 'complete', 'control');
});

// ---------------------------------------------------------------------------------------------------------------------
// Cache: per provider, per slot, bounded; a miss refetches
// ---------------------------------------------------------------------------------------------------------------------
test('cache: re-enriching a mint refetches no block; a new slot is the only read; per provider; misses and failures refetch', async () => {
  const w = chainWorld(onChain([CREATE]));
  const nodes = honest2(w);
  const first = await enrich(nodes, devFrame());
  assert.equal(verdict(first.frame), 'complete');
  assert.deepEqual(nodes.map((n) => n.count('getBlock')), [3, 3], 'each provider reads its own 3 blocks');
  first.enricher.submit(devFrame());
  await first.enricher.idle();
  assert.equal(verdict(first.out[1]), 'complete');
  assert.deepEqual(nodes.map((n) => n.count('getBlock')), [3, 3], 'the same mint again: every block cached');
  w.advance(1);
  first.enricher.headSlotFn = () => L + 3;
  first.enricher.submit(devFrame());
  await first.enricher.idle();
  assert.equal(verdict(first.out[2]), 'complete');
  assert.deepEqual(nodes.map((n) => n.count('getBlock')), [4, 4], 'one new slot, one read per provider');

  const cache = new enricherModule.BlockWritesCache(2);
  let fetches = 0;
  const block = { transactions: [{ transaction: { signatures: [CREATE.signature], accountKeys: [{ pubkey: CURVE, writable: true }] }, meta: { err: null } }] };
  const fetch = () => { fetches++; return Promise.resolve(block); };
  assert.deepEqual(await cache.writes(0, L, CURVE, fetch), [CREATE.signature]);
  assert.deepEqual(await cache.writes(0, L, CURVE, fetch), [CREATE.signature]);
  assert.equal(fetches, 1, 'a hit');
  await cache.writes(1, L, CURVE, fetch);
  assert.equal(fetches, 2, 'another provider never reuses provider 0\'s block');
  assert.deepEqual(await cache.writes(0, L, key(32), fetch), [], 'a curve not indexed when the block was read is a miss');
  assert.equal(fetches, 3);
  await cache.writes(0, L + 1, CURVE, fetch);
  await cache.writes(0, L + 2, CURVE, fetch);
  assert.equal(cache.blocks.size, 2, 'bounded');
  await assert.rejects(cache.writes(0, L + 3, CURVE, () => Promise.reject(new Error('down'))));
  await cache.writes(0, L + 3, CURVE, fetch);
  assert.equal(fetches, 6, 'a failure is never cached');
});

// ---------------------------------------------------------------------------------------------------------------------
// Latency and refusal rate (sim): honest frames per enrichment, p50 / p99
// ---------------------------------------------------------------------------------------------------------------------
test('latency: honest frames (create + up to 3 trades, 3-6 slots) p50 / p99 per frame, refusal rate', async (t) => {
  const ms = [];
  const refused = {};
  for (let i = 0; i < 120; i++) {
    const slot = L + (i % 4);
    const src = new PumpCandidateSource({ env: ENV0 });
    let frame = src.ingestLogs({ ...CREATE, err: null }).frames[0];
    let state = DEV;
    const notes = [CREATE];
    for (let k = 0; k < i % 4; k++) {
      const next = reserves(state.realTokenReserves - 10n ** 12n);
      const n = fresh(trade(state, next, { slot: L + k + 1 }));
      frame = src.ingestLogs({ ...n, err: null }).frames[0];
      notes.push(n);
      state = next;
    }
    const w = Object.assign(world(curveAccount(state), slot + 2), { history: onChain(notes) });
    const t0 = process.hrtime.bigint();
    const { frame: out } = await enrich(honest2(w), frame, {}, slot + 2);
    ms.push(Number(process.hrtime.bigint() - t0) / 1e6);
    if (!out.complete) refused[out.enrichment.reason] = (refused[out.enrichment.reason] ?? 0) + 1;
  }
  ms.sort((a, b) => a - b);
  const p = (q) => ms[Math.min(ms.length - 1, Math.floor(ms.length * q))].toFixed(2);
  t.diagnostic(`round 11 sim: ${ms.length} honest frames, p50 ${p(0.5)} ms, p99 ${p(0.99)} ms per frame, refused ${JSON.stringify(refused)}`);
  assert.deepEqual(refused, {}, 'no honest frame refused');
});

test('round 12: real TransactionError shapes (unit name, one-key data variant) are failed transactions, not malformed', async () => {
  const w = chainWorld(onChain([CREATE]));
  for (const err of ['AccountInUse', 'BlockhashNotFound', { InstructionError: [0, { Custom: 6001 }] }, { DuplicateInstruction: 1 }, { InsufficientFundsForRent: { account_index: 2 } }]) {
    const node = createSolanaNode({ view: w.canon, hooks: { result: (m, out, p) => {
      if (m !== 'getBlock' || p[0] !== L) return undefined;
      const b = structuredClone(out);
      const extra = structuredClone(b.transactions[0]);
      extra.transaction.signatures = [key(64)];
      extra.meta.err = err; // a failed transaction writing the curve: ignored
      b.transactions.push(extra);
      return b;
    } } });
    assert.equal(verdict((await enrich([node, solPersona.honest(w)], devFrame())).frame), 'complete', JSON.stringify(err));
  }
});
