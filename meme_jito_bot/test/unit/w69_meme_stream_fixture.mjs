/**
 * Test helper (not a test file): the PR #821 stream fixtures shared by the round-2 and round-3 suites. Mint C's real
 * mainnet create, trades rewritten from the real buy / sell logs (strict Borsh still decodes), a slot-indexed Solana world,
 * the bot's own ReadOnlyRpc over the shared simulator, and the production relay stream factory over a fake WebSocket.
 * Disarmed; nothing is signed or sent.
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { ReadOnlyRpc } from '../../meme_rpc_jito.mjs';
import { PumpCandidateSource, createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PUMP_PROGRAM_ID, base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { BONDING_CURVE_DISCRIMINATOR, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID } from '../../pump_evidence_enricher.mjs';
import { associatedTokenAddress } from '../../solana_pda.mjs';
import { SolRpcError, createSolanaWorld, solPersona, solanaFetch } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import { rowLedger } from './w69_two_provider_mirror.mjs';

export const ENV0 = Object.freeze({ MEME_JITO_LIVE_ARMED: '0' });
export const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
export const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
export const tx = (label) => EVT.transactions.find((t) => t.label === label);
export const [C, BUY, SELL] = [tx('create_v2_c'), tx('buy'), tx('sell')];
export const SUPPLY = 10n ** 15n;
export const pct = (bps) => SUPPLY * BigInt(bps) / 10_000n;
export const addr = (seed) => base58Encode(Buffer.alloc(32, seed));
export const at = (dMs = 400) => C.blockTime * 1000 + dMs;
export const FRAME = new PumpCandidateSource({ env: ENV0 }).ingestLogs({ signature: C.signature, slot: C.slot, err: null, logs: C.logMessages, receivedAtMs: at() }).frames[0];
export const MINT = FRAME.launch.asset;
export const CURVE = FRAME.launch.bondingCurve;
export const CURVE_ATA = associatedTokenAddress(CURVE, MINT, TOKEN_2022_PROGRAM_ID);
export const HEAD = C.slot + 2;
export const ROWS = [[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])];

/** Curve reserves on the pump curve (virtual = real + 30 SOL / 279.9 M tokens) with `rtr` tokens left to sell. */
export const reserves = (rtr) => {
  const vtr = rtr + 279_900_000_000_000n;
  const vsr = 30_000_000_000n * 1_073_000_000_000_000n / vtr;
  return { virtualTokenReserves: vtr, virtualSolReserves: vsr, realTokenReserves: rtr, realSolReserves: vsr - 30_000_000_000n };
};
export const curveAccount = (r) => {
  const b = Buffer.alloc(206);
  BONDING_CURVE_DISCRIMINATOR.copy(b, 0);
  [r.virtualTokenReserves, r.virtualSolReserves, r.realTokenReserves, r.realSolReserves, SUPPLY].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  base58Decode(C.expected.events[0].fields.creator, 32).copy(b, 49);
  return { owner: PUMP_PROGRAM_ID, data: b };
};
export const tokenAccount = (owner, amount) => {
  const b = Buffer.alloc(165);
  base58Decode(MINT, 32).copy(b, 0);
  base58Decode(owner, 32).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = 1;
  return { owner: TOKEN_2022_PROGRAM_ID, data: Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]) };
};
/** What create_v2_c's own dev buy left on the curve. */
export const DEV = (() => {
  const f = C.expected.events.find((e) => e.name === 'TradeEvent').fields;
  return { virtualSolReserves: BigInt(f.virtual_sol_reserves), virtualTokenReserves: BigInt(f.virtual_token_reserves), realSolReserves: BigInt(f.real_sol_reserves), realTokenReserves: BigInt(f.real_token_reserves) };
})();
export const [S1, S2, S1X, S3] = [reserves(pct(7_000)), reserves(pct(6_000)), reserves(pct(7_500)), reserves(pct(6_500))];

let sigSeed = 1;
/**
 * A trade note for mint C taking the curve from `from` to `to` (a buy when SOL goes in): the real buy / sell logs with
 * mint, amounts, user, timestamp and the four post-trade reserves rewritten, under a fresh signature.
 */
export function trade(from, to, { slot = C.slot, user = addr(70 + sigSeed), receivedAtMs = at(500 + sigSeed), mint = MINT } = {}) {
  const isBuy = to.virtualSolReserves > from.virtualSolReserves;
  const src = isBuy ? BUY : SELL;
  const f = src.expected.events[0].fields;
  const u64 = (v) => { const b = Buffer.alloc(8); b.writeBigUInt64LE(BigInt(v)); return b; };
  const key = (k) => base58Decode(k, 32);
  const abs = (v) => (v < 0n ? -v : v);
  const swaps = [
    [key(f.mint), key(mint)],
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
  const signature = base58Encode(Buffer.alloc(64, sigSeed++));
  FULL_SIG.set(signature.slice(0, 20), signature);
  return { signature, slot, logs, receivedAtMs };
}
export const CREATE = { signature: C.signature, slot: C.slot, logs: C.logMessages, receivedAtMs: at() };
/**
 * The source's own frame for mint C after its create (dev buy included) and ONE more buy taking the curve to `state`:
 * the frame a standalone enricher test needs so its world's curve is the state the frame's own trades reach (PR #821
 * round 4: no frame completes otherwise).
 */
export function frameTo(state, { slot = C.slot + 1, createAtMs = at(), receivedAtMs = Math.max(createAtMs, at(600)) } = {}) {
  const src = new PumpCandidateSource({ env: ENV0 });
  src.ingestLogs({ ...CREATE, receivedAtMs: createAtMs, err: null });
  return src.ingestLogs({ ...trade(DEV, state, { slot, receivedAtMs }), err: null }).frames[0];
}

/**
 * Chain rows (round 8; round 11: each is one transaction holding `curve` writable, or read-only when `readOnly`, served
 * as blocks by the sim's getBlocks / getBlock via rowLedger). FULL_SIG: every signature a fixture made, by its 20-char
 * prefix (the frame's refs carry the prefix). `chainOf(frame)`: the rows of a frame that IS the chain's whole history
 * (newest first). `onChain(notes)`: the rows for notes that landed on chain (the ones naming mint C).
 */
export const FULL_SIG = new Map([[C.signature.slice(0, 20), C.signature]]);
const row = (signature, slot, curve = CURVE) => ({ signature, slot, err: null, memo: null, blockTime: C.blockTime, confirmationStatus: 'confirmed', curve });
export function chainOf(frame) {
  const txs = new Map();
  for (const e of [frame.launch, ...frame.events.filter((x) => x.kind === 'buy' || x.kind === 'sell')]) {
    const p = e.ref.split(':')[2];
    if (!txs.has(p)) txs.set(p, row(FULL_SIG.get(p) ?? p.padEnd(64, '1'), e.at.slot, frame.launch.bondingCurve));
  }
  return [...txs.values()].reverse().sort((a, b) => b.slot - a.slot);
}
const MINT_BYTES = base58Decode(MINT, 32);
const namesMint = (n) => (n.logs ?? []).some((l) => l.startsWith('Program data: ') && Buffer.from(l.slice(14), 'base64').includes(MINT_BYTES));
export function onChain(notes, ledger = []) {
  for (const n of notes) if (n?.signature && n.err == null && namesMint(n) && !ledger.some((r) => r.signature === n.signature)) ledger.unshift(row(n.signature, n.slot));
  const created = (r) => (r.signature === C.signature ? 1 : 0); // on chain a create precedes every trade of its slot
  ledger.sort((a, b) => b.slot - a.slot || created(a) - created(b));
  return ledger;
}
/**
 * The frame a direct enricher test is proving, when its world names no `history`: the last frame submitted to any
 * enricher in this test file is the chain's whole history (a test-only wrapper; the enricher itself is unchanged).
 */
export const HONEST = { frame: null };
/**
 * Two providers' honest histories (frameAlignment's `histories`) of chain `rows` (newest first): every slot of
 * [from, through] produced, each with its successful curve-writing rows' signatures, oldest first.
 */
export const historiesOf = (rows, from, through = Math.max(from, ...rows.map((r) => r.slot))) => {
  const blocks = [];
  for (let slot = from; slot <= through; slot++) blocks.push([slot, rows.filter((r) => r.slot === slot && !r.err && !r.readOnly).reverse().map((r) => r.signature)]);
  const h = { through, curveSlot: through, blocks };
  return [h, h];
};
/** The honest histories of a frame that IS the chain's whole history. */
export const honestHistories = (frame, through) => historiesOf(chainOf(frame), frame.launch.at.slot, through);
const submit = PumpEvidenceEnricher.prototype.submit;
PumpEvidenceEnricher.prototype.submit = function honestSubmit(frame) {
  HONEST.frame = frame;
  return submit.call(this, frame);
};

export const world = (curve, headSlot = HEAD) => createSolanaWorld({
  headSlot,
  accounts: new Map([[MINT, ACC.mint_v2_c.account], [CURVE, curve], ...ROWS.map(([a, owner, amount]) => [a, tokenAccount(owner, amount)])]),
});
/**
 * Round 11: unless the test set one, a world's blocks (`world.ledger`, served by the sim's getBlocks / getBlock) hold its
 * `history` chain rows (without one, HONEST.frame's own rows) and skip the slots in `world.skippedSlots`.
 */
const withLedger = (w) => {
  w.skippedSlots ??= new Set();
  w.ledger ??= rowLedger(() => w.history ?? (HONEST.frame ? chainOf(HONEST.frame) : []), w.skippedSlots);
};
/**
 * A node that also answers getSignaturesForAddress (the address index, which the enricher no longer reads since round 11;
 * kept so the round-11 repros also run against d81fafc9) from its world's `index` ?? `history` rows (or (node tip) =>
 * rows; mint C's curve only; without one, HONEST.frame's own rows), confirmed at the node's own tip, unless a node hook
 * answers the method itself: -32016 below minContextSlot, rows past the tip not yet listed. `world.index`, when set, is
 * what the address index lists instead of the chain (two honest providers omitting the same transactions).
 */
export const withHistory = (node) => {
  withLedger(node.view.world);
  let seen = 0; // the highest context slot this node has answered at: its history reaches at least that far
  return {
  ...node,
  rpc: async (method, params = []) => {
    if (method !== 'getSignaturesForAddress') {
      const out = await node.rpc(method, params);
      if (Number.isSafeInteger(out?.context?.slot)) seen = Math.max(seen, out.context.slot);
      return out;
    }
    try {
      return await node.rpc(method, params); // a node hook that answers the method itself wins
    } catch (error) {
      if (error?.code !== -32601) throw error;
    }
    const tip = Math.max(seen, await node.rpc('getSlot', []));
    const [address, opts = {}] = params;
    if (opts.minContextSlot > tip) throw new SolRpcError(-32016, 'Minimum context slot has not been reached');
    const h = node.view.world.index ?? node.view.world.history;
    let rows = h !== undefined ? (address === CURVE ? (typeof h === 'function' ? h(tip) : h) : [])
      : HONEST.frame?.launch.bondingCurve === address ? chainOf(HONEST.frame) : [];
    rows = rows.filter((r) => r.slot <= tip);
    if (opts.before) rows = rows.slice(rows.findIndex((r) => r.signature === opts.before) + 1);
    return rows.slice(0, opts.limit ?? 1_000);
  },
  };
};
export const URLS = ['https://rpc.provider-a.invalid/k', 'https://rpc.provider-b.invalid/k'];
export const rpcOver = (nodes) => {
  const fetcher = solanaFetch(new Map(nodes.map((n, i) => [URLS[i], withHistory(n)])));
  return Object.assign(new ReadOnlyRpc(URLS.slice(0, nodes.length), { env: ENV0, fetcher }), { fetcher });
};

export class FakeWS {
  static all = [];
  constructor(url) { Object.assign(this, { url, sent: [], listeners: {} }); FakeWS.all.push(this); }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] ?? []) fn(event); }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() { this.emit('close'); }
  msg(obj) { this.emit('message', { data: JSON.stringify(obj) }); }
}
/** Resolves once `rpc` has answered at least `n` requests in total (both providers), then `afterMs` later. */
export const whenReads = (rpc, n, afterMs = 0) => new Promise((resolve) => {
  const poll = () => ([...rpc.fetcher.requests.values()].reduce((a, b) => a + b, 0) >= n ? setTimeout(resolve, afterMs) : setTimeout(poll, 1));
  poll();
});
/**
 * The production relay stream factory over FakeWS. `notes` are delivered in order; a note with `when(ctx)` is delivered
 * by the test (ctx.deliver) instead, e.g. after the evidence reads finished (ctx.slot(s) delivers a slot notification;
 * ctx.send(note) delivers any other note, for a burst).
 * `curve`: reserves, or slot -> reserves for a curve that moves with the slot read.
 */
export async function stream({ notes, curve, nodes = null, enricherOptions = {}, sourceOptions = {}, headSlot = HEAD, chain = [] }) {
  FakeWS.all = [];
  const frames = [];
  const deliveredSigs = []; // every logs notification delivered, in order
  const deliveredAt = []; // per published frame: how many notifications had been delivered when it was published
  let readNow = at(300);
  const w = world(curveAccount(typeof curve === 'function' ? curve(headSlot) : curve), headSlot);
  if (typeof curve === 'function') w.canon.accounts.set(CURVE, (slot) => curveAccount(curve(slot)));
  w.history = onChain([...notes, ...chain]); // every listed note (and `chain`: never delivered) is on chain from the start
  const rpc = rpcOver(nodes ? nodes(w) : [solPersona.honest(w), solPersona.honest(w)]);
  const factory = createPumpRelayStreamFactory({
    env: ENV0, rpc, enricherOptions: { nowFn: () => (readNow += 7), ...enricherOptions }, sourceOptions,
    clientOptions: { WebSocketImpl: FakeWS, nowFn: () => at(2_000) },
  });
  const s = await factory({ endpoint: 'wss://logs.example.invalid/ws', onData: (d) => { if (d.memeFrame) { frames.push(d.memeFrame); deliveredAt.push(deliveredSigs.length); } } });
  const ws = FakeWS.all[0];
  const slotNote = (slot) => ws.msg({ jsonrpc: '2.0', method: 'slotNotification', params: { subscription: 12, result: { slot, parent: slot - 1, root: slot - 32 } } });
  const deliver = (n) => onChain([n], w.history) && deliveredSigs.push(n.signature) && ws.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 11, result: { context: { slot: n.slot }, value: { signature: n.signature, err: null, logs: n.logs } } } });
  try {
    ws.emit('open');
    for (const req of ws.sent) ws.msg({ jsonrpc: '2.0', id: req.id, result: req.method === 'logsSubscribe' ? 11 : 12 });
    const later = [];
    for (const n of notes) {
      if (n.when) later.push(n.when({ deliver: () => deliver(n), send: deliver, rpc, slot: slotNote, world: w }));
      else deliver(n);
    }
    await Promise.all(later);
    await s.enricher.idle();
    return { frames, stats: s.getStats(), rpc, source: s.source, deliveredSigs, deliveredAt };
  } finally {
    s.close();
  }
}
/**
 * A `when` for `note`: delivered synchronously inside the NEXT RPC request any provider makes (e.g. while a frame's reads
 * are in flight, before it is published); `then()` runs right after the delivery (e.g. move the providers).
 */
export const midRead = (note, then = () => {}) => ({
  ...note,
  when: (c) => new Promise((resolve) => {
    const call = c.rpc.callProvider.bind(c.rpc);
    c.rpc.callProvider = (...args) => {
      c.rpc.callProvider = call;
      c.deliver();
      then();
      resolve();
      return call(...args);
    };
  }),
});
export const verdicts = (r) => r.frames.map((f) => (f.complete ? 'complete' : f.enrichment.reason));
