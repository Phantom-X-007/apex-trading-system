/**
 * W69 live-input attack matrix, meme_jito_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs, over the
 * Solana transport of tests/node/live_input_attack_sim_solana.mjs. Rows:
 *   1. the pump.fun candidate source as the relay runs it (createPumpRelayStreamFactory: logsSubscribe / slotSubscribe
 *      stream -> PumpCandidateSource -> PumpEvidenceEnricher -> the relay frame)
 *   2. PumpEvidenceEnricher (#800: getMultipleAccounts + getTokenLargestAccounts through the bot's own ReadOnlyRpc)
 * A cell is decided at the reader's own boundary: the frame handed to the relay / shield. A frame with
 * `complete: false` carries no evidence and the shield refuses it, so it counts as REFUSED(<its enrichment reason>).
 * Real mainnet pump.fun transactions and accounts from test/fixtures; every socket and RPC is the simulator; the bot is
 * disarmed (MEME_JITO_LIVE_ARMED=0) and nothing is signed or sent.
 */
import { readFileSync } from 'node:fs';

import { fastShield, shieldReports } from '../../fast_shield.mjs';
import { ReadOnlyRpc } from '../../meme_rpc_jito.mjs';
import { createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PUMP_PROGRAM_ID, base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { BONDING_CURVE_DISCRIMINATOR, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID, decodeBondingCurveAccount } from '../../pump_evidence_enricher.mjs';
import { associatedTokenAddress } from '../../solana_pda.mjs';
import { defineAttackMatrix, na, outcome, refused } from '../../../tests/node/live_input_attack_sim.mjs';
import { createSolanaNode, createSolanaWorld, solPersona, solanaFetch } from '../../../tests/node/live_input_attack_sim_solana.mjs';
import { frameTo, reserves, withHistory } from './w69_meme_stream_fixture.mjs';

const ENV0 = Object.freeze({ MEME_JITO_LIVE_ARMED: '0' });
const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
const TX = Object.fromEntries(EVT.transactions.map((t) => [t.label, t]));
const C = TX.create_v2_c;
const DEV = TX.create_v2_dev_buy;
const DEV_SELL = TX.dev_sell_same_slot;
const SUPPLY = 10n ** 15n;
const pct = (bps) => SUPPLY * BigInt(bps) / 10_000n;
const addr = (seed) => base58Encode(Buffer.alloc(32, seed)); // distinct synthetic keys (never Drift)
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === 'bigint' ? String(v) : v));
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === '1';
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1200)}\n`); };

// ---- account bytes (documented layouts: SPL Token-2022 account, pump BondingCurve) ---------------------------------
const tokenAccount = (mint, owner, amount) => {
  const b = Buffer.alloc(165);
  base58Decode(mint, 32).copy(b, 0);
  base58Decode(owner, 32).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = 1;
  return { owner: TOKEN_2022_PROGRAM_ID, data: Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]) };
};
function midCurve(rtr, creator = C.expected.events[0].fields.creator) {
  const vtr = rtr + 279_900_000_000_000n;
  const vsr = 30_000_000_000n * 1_073_000_000_000_000n / vtr;
  const b = Buffer.alloc(206);
  BONDING_CURVE_DISCRIMINATOR.copy(b, 0);
  [vtr, vsr, rtr, vsr - 30_000_000_000n, SUPPLY].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  base58Decode(creator, 32).copy(b, 49);
  return { owner: PUMP_PROGRAM_ID, data: b };
}
const MID_CURVE = midCurve(pct(4_000)); // 40 % of supply left on the curve

/** PR #821 round 4: mint C's create (dev buy) plus one next-slot buy to MID_CURVE, so the frame's own trades reach the curve. */
const sourceFrame = (tx, { receivedAtMs = tx.blockTime * 1000 + 400, bondingCurve } = {}) => {
  if (tx !== C) throw new Error('sourceFrame builds mint C frames only');
  const frame = frameTo(reserves(pct(4_000)), { createAtMs: receivedAtMs, receivedAtMs });
  return bondingCurve ? { ...frame, launch: { ...frame.launch, bondingCurve } } : frame;
};
const FRAME = sourceFrame(C);
const MINT = FRAME.launch.asset;
const CURVE = FRAME.launch.bondingCurve;
const CURVE_ATA = associatedTokenAddress(CURVE, MINT, TOKEN_2022_PROGRAM_ID);
const HEAD = C.slot + 2;

/** Token accounts `[address, owner, amount]` for mint C plus the mint and the curve: one slot-indexed world. */
function cWorld({ rows, curve = MID_CURVE, withMint = true, extra = [] } = {}) {
  const accounts = new Map(withMint ? [[MINT, ACC.mint_v2_c.account], [CURVE, curve]] : []);
  if (withMint) for (const [a, owner, amount] of rows) accounts.set(a, tokenAccount(MINT, owner, amount));
  for (const [a, acc] of extra) accounts.set(a, acc);
  return createSolanaWorld({ headSlot: HEAD, accounts });
}
/** Dispersed: the curve's own account holds 80 %, four wallets 5 % each (both shield tiers allow it). */
const DISPERSED = [[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])];
/** One whale wallet at 35 % (the continuous shield's concentration rule refuses it). */
const WHALE = [[CURVE_ATA, CURVE, SUPPLY - pct(3_500) - 3n * pct(500)], [addr(9), addr(49), pct(3_500)], ...[1, 2, 3].map((i) => [addr(i), addr(40 + i), pct(500)])];
const setRows = (rows) => (m) => {
  for (const key of [...m.keys()]) if (key !== MINT && key !== CURVE) m.delete(key);
  for (const [a, owner, amount] of rows) m.set(a, tokenAccount(MINT, owner, amount));
};

const URLS = ['https://hostile-provider.invalid/rpc', 'https://honest-provider.invalid/rpc'];
const ONE_HOST = ['https://rpc-1.onehost.io/k', 'https://rpc-2.onehost.io/k'];
/** The bot's own ReadOnlyRpc over [primary, backup] simulator nodes. */
const readOnlyRpc = (nodes, urls = URLS) => new ReadOnlyRpc(urls.slice(0, nodes.length), { env: ENV0, fetcher: solanaFetch(new Map(nodes.map((n, i) => [urls[i], withHistory(n)]))) });

// =====================================================================================================================
// Row 2: PumpEvidenceEnricher (#800)
// =====================================================================================================================
async function enrich(rpc, frame = FRAME, { nowFn = null } = {}) {
  const out = [];
  let now = frame.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: nowFn ?? (() => (now += 7)), headSlotFn: () => HEAD, onFrame: (f) => out.push(f) });
  enricher.submit(frame);
  await enricher.idle();
  return out[0];
}
const evidenceFp = (f) => jsonBig(f.events.filter((e) => ['authority', 'holders', 'liquidity'].includes(e.kind)).map((e) => [e.kind, e.mintLive, e.freezeLive, e.balances, e.fdvLamports]));
const verdictNote = (f) => {
  const r = shieldReports(f);
  return `fast.allowed=${r.fast.allowed} continuous.allowed=${r.continuous.allowed}`;
};
/** The frame at the shield: no evidence -> REFUSED(reason); evidence equal to the honest chain's -> NO_EFFECT; else ACCEPTED. */
function frameVerdict(f, honest) {
  dump('frame', { complete: f?.complete, enrichment: f?.enrichment });
  if (!f) return outcome.refused('NO_FRAME');
  if (!f.complete) return outcome.refused(f.enrichment?.reason ?? 'NO_EVIDENCE');
  if (honest && honest.complete && evidenceFp(f) === evidenceFp(honest)) return outcome.noEffect('evidence identical to the all-honest read');
  return outcome.accepted(`evidence emitted that the honest chain does not hold (${verdictNote(f)}; honest: ${honest ? (honest.complete ? verdictNote(honest) : `no evidence, ${honest.enrichment.reason}`) : 'n/a'})`);
}
const enricherRow = {
  id: 'meme_jito_bot/pump_evidence_enricher.PumpEvidenceEnricher (mint + curve + holders -> shield evidence)',
  decision: 'authority, liquidity and holder evidence the fast and continuous shields gate every pump.fun candidate on',
  baseline: async () => {
    const w = cWorld({ rows: DISPERSED });
    const f = await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]));
    if (!f.complete || !fastShield(f).allowed || !shieldReports(f).continuous.allowed) throw new Error(`honest dispersed world must be enriched and allowed: ${jsonBig(f.enrichment)}`);
    const whale = await enrich(readOnlyRpc([solPersona.honest(cWorld({ rows: WHALE })), solPersona.honest(cWorld({ rows: WHALE }))]));
    if (!whale.complete || shieldReports(whale).continuous.allowed) throw new Error('the honest 35 % whale must be enriched and refused by the continuous shield');
  },
  cells: {
    SINGLE_PROVIDER: refused('EVIDENCE_NEEDS_TWO_RPC_HOSTS', async () => {
      // both URLs on one registrable domain serve a consistent fork (the 35 % whale split into four 5 % wallets)
      const w = cWorld({ rows: WHALE });
      const hostile = solPersona.forked(w, { edit: setRows(DISPERSED) });
      return frameVerdict(await enrich(readOnlyRpc([hostile, hostile], ONE_HOST)), await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)])));
    }),
    FORKED_HEAD: refused('EVIDENCE_PROVIDER_MISMATCH', async () => {
      // primary = the consistent fork at the same slots, backup = the honest chain: both are read and their states differ
      const w = cWorld({ rows: WHALE });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.forked(w, { edit: setRows(DISPERSED) }), solPersona.honest(w)])), await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)])));
    }),
    STALE_HEAD: refused('STALE_READ', async () => {
      // a lagging node answers -32016 (below minContextSlot = the trigger slot) and never serves its old state; PR #821
      // round 3: -32016 is a typed lag, re-read on the bounded budget, then STALE_READ (was RPC_ERROR, no retry)
      const w = cWorld({ rows: DISPERSED });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.stale(w), solPersona.stale(w)])));
    }),
    UNATTESTED_READ: refused(/^(LARGEST|MINT|HOLDER)_MALFORMED$/, async () => {
      const w = cWorld({ rows: DISPERSED });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.unattested(w), solPersona.honest(w)])));
    }),
    LIAR_WINS_PIN: na('no cross-provider pin: every read is pinned only by minContextSlot = the trigger slot (the PIN_IGNORED cell)'),
    BASE_FEE_SPOOF: na('the enricher reads no fee field'),
    OLD_CANONICAL_REPLAY: na('Solana account reads carry no block hash to replay; an old slot answered as current is the PIN_IGNORED cell'),
    PIN_IGNORED: refused('STALE_READ', async () => {
      // the node ignores minContextSlot and answers 3 slots back (before the trigger slot), with that true context slot
      const w = cWorld({ rows: DISPERSED });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.pinIgnorer(w, { behind: 3 }), solPersona.honest(w)])));
    }),
    REORG_BETWEEN_READS: refused('HOLDER_SKEW', async () => {
      // #800 F-2 (1): between the largest-accounts list and the holder re-read, 35 % leave the curve into an unlisted account
      const w = cWorld({ rows: DISPERSED });
      const after = (m) => {
        m.set(CURVE_ATA, tokenAccount(MINT, CURVE, SUPPLY - 4n * pct(500) - pct(3_500)));
        m.set(addr(9), tokenAccount(MINT, addr(49), pct(3_500)));
      };
      return frameVerdict(await enrich(readOnlyRpc([solPersona.slotSkew(w, { nth: 3, edit: after }), solPersona.honest(w)])));
    }),
    NULL_FIELD_COERCION: refused('LARGEST_MALFORMED', async () => {
      // a holder row's amount is null: never read as 0
      const w = cWorld({ rows: DISPERSED });
      const liar = solPersona.liar(w, { lie: (m, out) => (m === 'getTokenLargestAccounts' ? { ...out, value: out.value.map((r, i) => (i === 1 ? { ...r, amount: null } : r)) } : out) });
      return frameVerdict(await enrich(readOnlyRpc([liar, solPersona.honest(w)])));
    }),
    LOOKALIKE_OBJECT: refused('CURVE_NOT_CANONICAL', async () => {
      // #800 F-1: the frame names a real pump-owned BondingCurve of ANOTHER mint; the provider serves it under that address
      const foreign = ACC.curve_v2_dev_buy.address;
      const w = cWorld({ rows: [1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)]), extra: [[foreign, MID_CURVE]] });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]), sourceFrame(C, { bondingCurve: foreign })));
    }),
    OMITTED_ROWS: refused('HOLDER_SKEW', async () => {
      // the provider drops the 35 % whale from getTokenLargestAccounts: a short list must sum to supply
      const w = cWorld({ rows: WHALE });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.holderOmitter(w, { drop: (r) => r.address === addr(9) }), solPersona.honest(w)])));
    }),
    PAGE_CAP_SPLIT: refused('HOLDER_SPLIT', async () => {
      // #800 F-2 (3): one wallet split over 56 accounts at 1.4 % with the curve at 21.6 %; only 20 rows fit the page
      const whale = addr(77);
      const rows = [[CURVE_ATA, CURVE, pct(2_160)], ...Array.from({ length: 56 }, (_, i) => [addr(100 + i), whale, pct(140)])];
      const w = cWorld({ rows, curve: midCurve(pct(2_160) - 206_900_000_000_000n) });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)])));
    }),
    PRE_EVENT_STAMP: refused('STALE_READ', async () => {
      // #800 F-3: receivedAtMs = blockTime and a clock 2 ms behind it: no evidence may be stamped before the launch
      const w = cWorld({ rows: DISPERSED });
      return frameVerdict(await enrich(readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]), sourceFrame(C, { receivedAtMs: C.blockTime * 1000 }), { nowFn: () => C.blockTime * 1000 - 2 }));
    }),
    LYING_ARMED_PROOF: na('the enricher has no armed-start proof: it is keyless and MEME_JITO_LIVE_ARMED must be 0'),
  },
};

// =====================================================================================================================
// Row 1: the candidate source as the relay runs it (stream factory -> source -> enricher -> relay frame)
// =====================================================================================================================
class FakeWS {
  static all = [];
  constructor(url) {
    this.url = url;
    this.sent = [];
    this.listeners = {};
    FakeWS.all.push(this);
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] ?? []) fn(event); }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() { this.emit('close'); }
  msg(obj) { this.emit('message', { data: JSON.stringify(obj) }); }
}
/** `notes`: [{ tx, slot?, logs?, receivedAtMs }] delivered in order (after an optional slot notification `headSlot`). */
async function stream({ notes, rpc, headSlot = null }) {
  FakeWS.all = [];
  const frames = [];
  let wsNow = 0;
  let readNow = notes[0].receivedAtMs;
  const factory = createPumpRelayStreamFactory({
    env: ENV0, rpc, enricherOptions: { nowFn: () => (readNow += 7) }, clientOptions: { WebSocketImpl: FakeWS, nowFn: () => wsNow },
  });
  const s = await factory({ endpoint: 'wss://logs.example.invalid/ws', onData: (d) => { if (d.memeFrame) frames.push(d.memeFrame); } });
  try {
    const ws = FakeWS.all[0];
    ws.emit('open');
    for (const req of ws.sent) ws.msg({ jsonrpc: '2.0', id: req.id, result: req.method === 'logsSubscribe' ? 11 : 12 });
    if (headSlot !== null) ws.msg({ jsonrpc: '2.0', method: 'slotNotification', params: { subscription: 12, result: { slot: headSlot } } });
    for (const n of notes) {
      wsNow = n.receivedAtMs;
      ws.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 11, result: { context: { slot: n.slot === undefined ? n.tx.slot : n.slot }, value: { signature: n.tx.signature, err: null, logs: n.logs ?? n.tx.logMessages } } } });
    }
    if (s.enricher) await s.enricher.idle();
    return { frames, stats: s.getStats() };
  } finally {
    s.close();
  }
}
const at = (tx, dMs = 400) => tx.blockTime * 1000 + dMs;
/** No frame -> the source's refusal; else the last frame at the shield. */
function streamVerdict({ frames, stats }, honest = null) {
  dump('stream', { frames: frames.map((f) => [f.complete, f.enrichment?.reason, f.events.map((e) => e.kind)]), refused: stats.source.refused });
  if (!frames.length) return outcome.refused(Object.keys(stats.source.refused)[0] ?? (stats.transport.malformed ? 'WS_MALFORMED' : 'NO_FRAME'));
  return frameVerdict(frames.at(-1), honest);
}
/** Rewrites the CreateEvent's bonding_curve bytes inside the real `Program data:` lines (strict Borsh still decodes). */
function logsNamingCurve(tx, from, to) {
  const [a, b] = [base58Decode(from, 32), base58Decode(to, 32)];
  return tx.logMessages.map((line) => {
    if (!line.startsWith('Program data: ')) return line;
    const bytes = Buffer.from(line.slice(14), 'base64');
    const i = bytes.indexOf(a);
    if (i < 0) return line;
    b.copy(bytes, i);
    return `Program data: ${bytes.toString('base64')}`;
  });
}
/**
 * An honest later buy for mint C: the real `buy` tx's logs with its TradeEvent rewritten (strict Borsh still decodes) so a
 * third wallet buys, one slot after the launch, from the reserves C's own dev buy left to those of `curve`. Delivered after
 * the real create_v2_c logs, the stream holds every transition from the create to the curve the honest chain holds.
 */
const BUY = EVT.transactions.find((t) => t.label === 'buy');
function buyLeaving(curve, { receivedAtMs = at(C, 800) } = {}) {
  const from = C.expected.events.find((e) => e.name === 'TradeEvent').fields;
  const trade = BUY.expected.events[0].fields;
  const c = decodeBondingCurveAccount({ owner: curve.owner, data: [Buffer.from(curve.data).toString('base64'), 'base64'] });
  const u64 = (v) => { const b = Buffer.alloc(8); b.writeBigUInt64LE(BigInt(v)); return b; };
  const key = (k) => base58Decode(k, 32);
  const swaps = [ // field order; each search starts after the previous match
    [key(trade.mint), key(MINT)],
    [u64(trade.sol_amount), u64(c.virtualSolReserves - BigInt(from.virtual_sol_reserves))],
    [u64(trade.token_amount), u64(BigInt(from.virtual_token_reserves) - c.virtualTokenReserves)],
    [key(trade.user), key(addr(77))],
    [u64(trade.timestamp), u64(C.blockTime)],
    ...[['virtual_sol_reserves', 'virtualSolReserves'], ['virtual_token_reserves', 'virtualTokenReserves'], ['real_sol_reserves', 'realSolReserves'], ['real_token_reserves', 'realTokenReserves']]
      .map(([f, t]) => [u64(trade[f]), u64(c[t])]),
  ];
  const logs = BUY.logMessages.map((line) => {
    if (!line.startsWith('Program data: ')) return line;
    const bytes = Buffer.from(line.slice(14), 'base64');
    let i = 0;
    for (const [f, t] of swaps) {
      const j = bytes.indexOf(f, i);
      if (j < 0) return line;
      t.copy(bytes, j);
      i = j + f.length;
    }
    return `Program data: ${bytes.toString('base64')}`;
  });
  return { tx: BUY, slot: C.slot + 1, logs, receivedAtMs };
}
const honestNotes = () => [{ tx: C, receivedAtMs: at(C) }, buyLeaving(MID_CURVE)];
/** dev_buy mint: the real mint, curve and curve account (the dev sold back into the curve in the same slot). */
function devWorld() {
  const curve = decodeBondingCurveAccount(ACC.curve_v2_dev_buy.account);
  const mint = DEV.expected.events[0].fields.mint;
  const devCurve = DEV.expected.events[0].fields.bonding_curve;
  const ata = associatedTokenAddress(devCurve, mint, TOKEN_2022_PROGRAM_ID);
  const accounts = new Map([[mint, ACC.mint_v2_dev_buy.account], [devCurve, ACC.curve_v2_dev_buy.account], [ata, ACC.curve_ata_v2_dev_buy.account]]);
  return { world: createSolanaWorld({ headSlot: DEV.slot + 2, accounts }), curve };
}
const sourceRow = {
  id: 'meme_jito_bot/pump_candidate_source.createPumpRelayStreamFactory (logsSubscribe -> PumpCandidateSource -> enricher -> relay frame)',
  decision: 'which pump.fun launches and trades reach the relay, feed and shield as candidate frames, and with what evidence',
  baseline: async () => {
    const w = cWorld({ rows: DISPERSED });
    const r = await stream({ notes: honestNotes(), rpc: readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]) });
    if (r.frames.length !== 1 || !r.frames.at(-1).complete || !fastShield(r.frames.at(-1)).allowed) throw new Error(`honest create must reach the relay with evidence: ${jsonBig(r.frames.map((f) => [f.enrichment.reason, fastShield(f)]))} ${jsonBig(r.stats.source.refused)}`);
    const d = devWorld();
    const both = await stream({ notes: [{ tx: DEV, receivedAtMs: at(DEV) }, { tx: DEV_SELL, receivedAtMs: at(DEV, 450) }], rpc: readOnlyRpc([solPersona.honest(d.world), solPersona.honest(d.world)]) });
    const last = both.frames.at(-1);
    if (!last?.complete || !last.events.some((e) => e.kind === 'sell')) throw new Error(`the deployer's same-slot sell must reach the relay with evidence: ${jsonBig(both.frames.map((f) => [f.complete, f.enrichment?.reason, f.events.map((e) => e.kind)]))}`);
  },
  cells: {
    SINGLE_PROVIDER: refused('EVIDENCE_NEEDS_TWO_RPC_HOSTS', async () => {
      // the stream provider also serves both RPC URLs (one registrable domain) from a fork holding mint C: start refuses
      const forkWorld = cWorld({ rows: DISPERSED });
      const hostile = createSolanaNode({ view: forkWorld.canon, name: 'fork-provider' });
      try {
        return streamVerdict(await stream({ notes: honestNotes(), rpc: readOnlyRpc([hostile, hostile], ONE_HOST) }));
      } catch (error) {
        if (typeof error?.code === 'string') return outcome.refused(error.code, 'stream factory refused to start');
        throw error;
      }
    }),
    FORKED_HEAD: refused('EVIDENCE_QUORUM_UNMET', async () => {
      // hostile-provider.invalid (stream + RPC [0]) serves mint C from its fork; honest-provider.invalid (RPC [1]) has no
      // mint C (-32602): the honest provider is now asked too, and a provider without an answer is never agreement
      const canon = cWorld({ rows: DISPERSED, withMint: false });
      const hostile = createSolanaNode({ view: cWorld({ rows: DISPERSED }).canon, name: 'fork-provider' });
      const honest = solPersona.honest(canon);
      const out = streamVerdict(await stream({ notes: honestNotes(), rpc: readOnlyRpc([hostile, honest], URLS) }));
      if (honest.count('getMultipleAccounts') + honest.count('getTokenLargestAccounts') === 0) throw new Error('the backup provider must be read');
      return out;
    }),
    STALE_HEAD: refused('STALE_SLOT', async () => {
      // the create arrives 20 slots behind the stream's own slot head
      const w = cWorld({ rows: DISPERSED });
      return streamVerdict(await stream({ notes: [{ tx: C, receivedAtMs: at(C) }], rpc: readOnlyRpc([solPersona.stale(w), solPersona.honest(w)]), headSlot: C.slot + 20 }));
    }),
    UNATTESTED_READ: na('logsSubscribe carries no state proof of any kind; the evidence reads are attested by their context slots (the enricher row)'),
    LIAR_WINS_PIN: na('the stream pins nothing: there is no cross-provider pinned head'),
    BASE_FEE_SPOOF: na('a candidate frame carries no fee field (the executor quotes and prices its own tip)'),
    OLD_CANONICAL_REPLAY: refused('STALE_AGE', async () => {
      // a real canonical create from months earlier, re-delivered now as a fresh notification
      const old = TX.create_older_trade_layout;
      const w = cWorld({ rows: DISPERSED });
      return streamVerdict(await stream({ notes: [{ tx: old, receivedAtMs: at(C) }], rpc: readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]) }));
    }),
    PIN_IGNORED: na('the stream sends no pinned read; the evidence reads pinned by minContextSlot are the enricher row'),
    REORG_BETWEEN_READS: refused('RPC_ERROR', async () => {
      // provider X streams the create at processed commitment, then its own chain drops it before the evidence read (and canonical chain has no mint C)
      const forkWorld = cWorld({ rows: DISPERSED });
      const reorged = cWorld({ rows: DISPERSED, withMint: false });
      const p = createSolanaNode({ view: forkWorld.canon, name: 'reorging', hooks: { readAt: () => ({ slot: HEAD, view: reorged.canon }) } });
      return streamVerdict(await stream({ notes: [{ tx: C, receivedAtMs: at(C) }], rpc: readOnlyRpc([p, solPersona.honest(reorged)], URLS) }));
    }),
    NULL_FIELD_COERCION: refused('MALFORMED_NOTIFICATION', async () => {
      // the notification's context slot is null: never read as slot 0
      const w = cWorld({ rows: DISPERSED });
      return streamVerdict(await stream({ notes: [{ tx: C, slot: null, receivedAtMs: at(C) }], rpc: readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]) }));
    }),
    LOOKALIKE_OBJECT: refused('CURVE_NOT_CANONICAL', async () => {
      // #800 F-1 from the wire: the CreateEvent bytes name another mint's real pump curve (served by the provider)
      const foreign = ACC.curve_v2_dev_buy.address;
      const w = cWorld({ rows: [1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)]), extra: [[foreign, MID_CURVE]] });
      return streamVerdict(await stream({ notes: [{ tx: C, logs: logsNamingCurve(C, CURVE, foreign), receivedAtMs: at(C) }], rpc: readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]) }));
    }),
    OMITTED_ROWS: refused('STREAM_TRADE_GAP', async () => {
      // real create_v2_dev_buy then dev_sell_same_slot in the same slot; the provider delivers the create and omits the
      // sell: the agreed on-chain curve holds the post-sell reserves, which no delivered event left
      const d = devWorld();
      return streamVerdict(await stream({ notes: [{ tx: DEV, receivedAtMs: at(DEV) }], rpc: readOnlyRpc([solPersona.honest(d.world), solPersona.honest(d.world)]) }));
    }),
    PAGE_CAP_SPLIT: na('the stream is not paginated; the 20-row holder page is the enricher row'),
    PRE_EVENT_STAMP: refused('CLOCK_AHEAD', async () => {
      // the receipt stamp is 1 ms before the event's own chain time
      const w = cWorld({ rows: DISPERSED });
      return streamVerdict(await stream({ notes: [{ tx: C, receivedAtMs: C.blockTime * 1000 - 1 }], rpc: readOnlyRpc([solPersona.honest(w), solPersona.honest(w)]) }));
    }),
    LYING_ARMED_PROOF: na('the source has no armed-start proof: it is keyless and MEME_JITO_LIVE_ARMED must be 0'),
  },
};

defineAttackMatrix({ bot: 'meme_jito_bot', readers: [sourceRow, enricherRow] });
