// W69 round 2 (lane-b): reproductions of the cross-vendor (Gemini) findings F-1 / F-2 / F-3 on PR #800. Each test drives
// the public PumpEvidenceEnricher through an address-keyed mock chain (getMultipleAccounts answers whatever addresses are
// asked for), so the same test runs against the pre-fix enricher (5d400ff3, where each one fails) and the fixed one.
// Real mainnet mint / curve bytes from test/fixtures/w69_pump_mainnet_accounts.json; mocked transport only; nothing armed.
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { fastShield, shieldReports } from '../../fast_shield.mjs';
import { createMemeBusSession } from '../../meme_jito_runner.mjs';
import { PUMP_PROGRAM_ID, base58Decode, base58Encode } from '../../pump_event_decoder.mjs';
import { BONDING_CURVE_DISCRIMINATOR, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID, pumpAddresses } from '../../pump_evidence_enricher.mjs';
import { associatedTokenAddress, findProgramAddress, isOnCurve, legendre, legendreLadder } from '../../solana_pda.mjs';
import { mirroredProviders } from './w69_two_provider_mirror.mjs';
import { HONEST, chainOf, frameTo, reserves } from './w69_meme_stream_fixture.mjs';

const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
const TX = Object.fromEntries(EVT.transactions.map((t) => [t.label, t]));
const C = TX.create_v2_c;
const SUPPLY = 10n ** 15n;
const pct = (bps) => SUPPLY * BigInt(bps) / 10_000n;

const addr = (seed) => base58Encode(Buffer.alloc(32, seed)); // distinct synthetic keys (never Drift)
const tokenAccount = (mint, owner, amount) => {
  const b = Buffer.alloc(165);
  base58Decode(mint, 32).copy(b, 0);
  base58Decode(owner, 32).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = 1;
  const bytes = Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]);
  return { owner: TOKEN_2022_PROGRAM_ID, data: [bytes.toString('base64'), 'base64'], lamports: 2_074_080, executable: false, space: bytes.length };
};
function curveAccount({ vtr, vsr, rtr, rsr, creator }) {
  const b = Buffer.alloc(206);
  BONDING_CURVE_DISCRIMINATOR.copy(b, 0);
  [vtr, vsr, rtr, rsr, SUPPLY].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  base58Decode(creator, 32).copy(b, 49);
  return { owner: PUMP_PROGRAM_ID, data: [b.toString('base64'), 'base64'], lamports: 1_710_986, executable: false, space: 206 };
}

/** A curve with `rtr` tokens left (pump constants: virtual = real + 279.9 M tokens, k = 30 SOL x 1.073 B tokens). */
function midCurve(rtr, creator = C.expected.events[0].fields.creator) {
  const vtr = rtr + 279_900_000_000_000n;
  const vsr = 30_000_000_000n * 1_073_000_000_000_000n / vtr;
  return curveAccount({ vtr, vsr, rtr, rsr: vsr - 30_000_000_000n, creator });
}
const MID_CURVE = midCurve(pct(4_000)); // 40 % of supply left on the curve: FDV ~70 SOL, ~17 SOL real

/** Round 4: mint C's create (dev buy) plus one next-slot buy to MID_CURVE, so the frame's own trades reach the healthy curve. */
function frameFor(tx, { receivedAtMs = tx.blockTime * 1000 + 400, bondingCurve } = {}) {
  assert.equal(tx, C);
  const frame = frameTo(reserves(pct(4_000)), { createAtMs: receivedAtMs, receivedAtMs });
  return bondingCurve ? { ...frame, launch: { ...frame.launch, bondingCurve } } : frame;
}
const FRAME = frameFor(C);
const MINT = FRAME.launch.asset;
const CURVE = FRAME.launch.bondingCurve; // canonical (pinned below)
const CURVE_ATA = associatedTokenAddress(CURVE, MINT, TOKEN_2022_PROGRAM_ID);

/**
 * A mock chain: `accounts` (address -> account) for the first round-trip, `accounts2` (optional) for the holder re-read,
 * `largest` rows for getTokenLargestAccounts, per-request context slots. Records every call.
 */
function chain({ accounts, accounts2 = accounts, largest, slots = {}, calls = [] }) {
  const s = { mint: C.slot + 1, largest: C.slot + 1, holders: C.slot + 2, ...slots };
  let multi = 0;
  return Object.assign(mirroredProviders({
    async call(method, params) {
      calls.push([method, params]);
      await new Promise((r) => setImmediate(r));
      if (method === 'getTokenLargestAccounts') return { context: { slot: s.largest }, value: largest.map(([address, amount]) => ({ address, amount: amount.toString(), decimals: 6 })) };
      const state = multi++ === 0 ? accounts : accounts2;
      return { context: { slot: multi === 1 ? s.mint : s.holders }, value: params[0].map((a) => state.get(a) ?? null) };
    },
  }, { history: () => chainOf(HONEST.frame) }), { calls }); // round 8: the frame under test is the whole chain
}
/** Token accounts `[address, owner, amount]` -> account map entries + the largest list (sorted as the RPC sorts). */
function holdersOf(rows) {
  const map = new Map(rows.map(([address, owner, amount]) => [address, tokenAccount(MINT, owner, amount)]));
  const largest = rows.map(([address, , amount]) => [address, amount]).sort((a, b) => (b[1] > a[1] ? 1 : b[1] < a[1] ? -1 : 0)).slice(0, 20);
  return { map, largest };
}
function healthy({ curve = MID_CURVE, rows } = {}) {
  const holderRows = rows ?? [[CURVE_ATA, CURVE, SUPPLY - 4n * pct(500)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])];
  const { map, largest } = holdersOf(holderRows);
  map.set(MINT, ACC.mint_v2_c.account);
  map.set(CURVE, curve);
  return { accounts: map, largest };
}
async function enrich(rpc, frame = FRAME, extra = {}) {
  const out = [];
  let now = frame.decision.ms;
  const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: () => (now += 7), onFrame: (f) => out.push(f), ...extra });
  enricher.submit(frame);
  await enricher.idle();
  return out[0];
}
const refusedSafely = (f, reason) => {
  if (f.complete) { // the pre-fix enricher lands here: print how far the bypass got (the shield verdicts)
    const r = shieldReports(f);
    const auth = f.events.find((e) => e.kind === 'authority');
    console.log(`[w69 r2 bypass] complete=true lpLocked=${auth?.lpLocked} fast.allowed=${r.fast.allowed} continuous.allowed=${r.continuous.allowed} top10Bps=${r.continuous.metrics.top10Bps}`);
  }
  assert.equal(f.complete, false, 'no evidence');
  assert.equal(f.enrichment.reason, reason);
  assert.equal(f.events.some((e) => ['authority', 'holders'].includes(e.kind)), false);
  const { fast, continuous } = shieldReports(f);
  assert.equal(fast.allowed, false);
  assert.equal(continuous.allowed, false);
};

test('PDA helper: pinned to the 3 mainnet (mint, bonding curve) pairs and the curve token account', () => {
  for (const [mint, curve] of [['mint_v2_dev_buy', 'curve_v2_dev_buy'], ['mint_completed', 'curve_completed'], ['mint_v2_c', 'curve_v2_c']]) {
    const pda = findProgramAddress([Buffer.from('bonding-curve'), base58Decode(ACC[mint].address, 32)], PUMP_PROGRAM_ID);
    assert.equal(pda.address, ACC[curve].address, mint);
  }
  assert.equal(associatedTokenAddress(ACC.curve_v2_dev_buy.address, ACC.mint_v2_dev_buy.address, TOKEN_2022_PROGRAM_ID), ACC.curve_ata_v2_dev_buy.address);
  // Ed25519: the base point (y = 4/5) and a real signer are on the curve; the PDAs are not.
  assert.equal(isOnCurve(Buffer.from('5866666666666666666666666666666666666666666666666666666666666666', 'hex')), true);
  assert.equal(isOnCurve(base58Decode(C.expected.events[0].fields.user, 32)), true);
  assert.equal(isOnCurve(base58Decode(ACC.curve_v2_c.address, 32)), false);
  assert.equal(CURVE, ACC.curve_v2_c.address);
  // the addition-chain Euler criterion equals the plain ladder (random field elements + edges)
  for (let i = 0; i < 200; i++) {
    const z = BigInt('0x' + randomBytes(40).toString('hex'));
    assert.equal(legendre(z), legendreLadder(z));
  }
  for (const z of [0n, 1n, 2n, 2n ** 255n - 20n]) assert.equal(legendre(z), legendreLadder(z));
});

test('latency: cold canonical-curve + curve-ATA derivation for a never-seen mint (us, once per mint, then cached)', (t) => {
  const xs = [];
  for (let i = 0; i < 400; i++) {
    const asset = base58Encode(randomBytes(32));
    const t0 = process.hrtime.bigint();
    assert.throws(() => pumpAddresses({ asset, bondingCurve: 'not-the-pda', tokenProgram: TOKEN_2022_PROGRAM_ID }), { code: 'CURVE_NOT_CANONICAL' });
    xs.push(Number(process.hrtime.bigint() - t0) / 1_000);
  }
  xs.sort((a, b) => a - b);
  const line = `cold derivation p50 ${xs[200].toFixed(0)} us p99 ${xs[396].toFixed(0)} us`;
  t.diagnostic(line);
  console.log('[w69 r2 pda latency] ' + line);
  assert.ok(xs[200] < 20_000);
});

test('baseline: a healthy canonical world is still enriched and allowed', async () => {
  const f = await enrich(chain(healthy()));
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(fastShield(f).allowed, true);
  assert.equal(shieldReports(f).continuous.allowed, true);
});

// ---- F-1 [HIGH] a pump-owned BondingCurve for the WRONG mint -------------------------------------------------------
test('F-1 repro: mint_v2_c + foreign curve_v2_dev_buy + 4 holders at 5 % -> no evidence, both tiers refuse', async () => {
  const foreign = ACC.curve_v2_dev_buy.address;
  const frame = frameFor(C, { bondingCurve: foreign });
  // A funded foreign curve (pre-fix: complete, lpLocked, both tiers allowed), then Gemini's exact bytes (real
  // curve_v2_dev_buy: ~0 real SOL, so the shield's FDV / real-liquidity rule also refuses it, but evidence was emitted).
  for (const curveBytes of [MID_CURVE, ACC.curve_v2_dev_buy.account]) {
    const { map, largest } = holdersOf([1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)]));
    map.set(MINT, ACC.mint_v2_c.account);
    map.set(foreign, curveBytes);
    refusedSafely(await enrich(chain({ accounts: map, largest }), frame), 'CURVE_NOT_CANONICAL');
  }
});

test('F-1: canonical curve whose own token account holds less than realTokenReserves -> no evidence', async () => {
  const w = healthy({ rows: [[CURVE_ATA, CURVE, pct(1_000)], ...[1, 2, 3, 4].map((i) => [addr(i), addr(40 + i), pct(500)])] });
  refusedSafely(await enrich(chain(w)), 'CURVE_RESERVES_UNBACKED'); // the curve claims 40 % real reserves, holds 10 %
});

// ---- F-2 [HIGH] holder concentration bypasses -----------------------------------------------------------------------
test('F-2 (1) repro: a whale buys into a NEW account between the list and the re-read -> no evidence', async () => {
  const w = healthy(); // list: curve ATA 80 %, four wallets at 5 %
  const after = new Map(w.accounts);
  after.set(CURVE_ATA, tokenAccount(MINT, CURVE, pct(8_000) - pct(3_500))); // 35 % left the curve into an unlisted account
  after.set(addr(9), tokenAccount(MINT, addr(49), pct(3_500)));
  refusedSafely(await enrich(chain({ ...w, accounts2: after })), 'HOLDER_SKEW');
});

test('F-2 (1): a short list (< 20 accounts) that does not sum to supply -> no evidence', async () => {
  const w = healthy({ rows: [[CURVE_ATA, CURVE, pct(8_000)], ...[1, 2].map((i) => [addr(i), addr(40 + i), pct(500)])] });
  refusedSafely(await enrich(chain(w)), 'HOLDER_SKEW');
});

test('F-2 (2) repro: holder re-read far ahead of the other reads / of the head -> no evidence', async () => {
  refusedSafely(await enrich(chain({ ...healthy(), slots: { holders: C.slot + 40 } })), 'STALE_READ');
  refusedSafely(await enrich(chain({ ...healthy(), slots: { largest: C.slot + 3, holders: C.slot + 2 } })), 'STALE_READ');
});

test('F-2 (2): the holder re-read asks for minContextSlot = max(trigger slot, list slot)', async () => {
  const rpc = chain({ ...healthy(), slots: { mint: C.slot + 1, largest: C.slot + 3, holders: C.slot + 3 } });
  const f = await enrich(rpc);
  assert.equal(f.complete, true, f.enrichment.reason);
  const holderCall = rpc.calls.filter(([m]) => m === 'getMultipleAccounts')[1];
  assert.equal(holderCall[1][1].minContextSlot, C.slot + 3);
});

test('F-2 (3) repro: one wallet split over 56 accounts at 1.4 % with the curve at 21.6 % -> no evidence', async () => {
  const whale = addr(77);
  const rows = [[CURVE_ATA, CURVE, pct(2_160)], ...Array.from({ length: 56 }, (_, i) => [addr(100 + i), whale, pct(140)])];
  // near graduation: curve ATA = realTokenReserves + the 206.9 M migration reserve
  const f = await enrich(chain(healthy({ curve: midCurve(pct(2_160) - 206_900_000_000_000n), rows })));
  refusedSafely(f, 'HOLDER_SPLIT');
});

test('F-2 (3): a full top-20 of distinct owners with a dispersed tail is still enriched', async () => {
  const rows = [[CURVE_ATA, CURVE, SUPPLY - 30n * pct(50)], ...Array.from({ length: 30 }, (_, i) => [addr(100 + i), addr(150 + i), pct(50)])];
  const f = await enrich(chain(healthy({ rows })));
  assert.equal(f.complete, true, f.enrichment.reason);
  assert.equal(f.events.find((e) => e.kind === 'holders').balances.length, 20);
});

// ---- F-3 [MEDIUM] evidence stamped before the launch ----------------------------------------------------------------
async function runnerRecord(frame, nowFn, w = healthy()) {
  const dir = mkdtempSync(join(tmpdir(), 'w69-r2-runner-'));
  try {
    const records = [];
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, onRecord: (r) => records.push(r) });
    const out = [];
    const enricher = new PumpEvidenceEnricher({ rpc: chain(w), env: ENV0, nowFn, onFrame: (f) => { out.push(f); session.push(1, f); } });
    enricher.submit(frame);
    await enricher.idle();
    session.close();
    return { record: records[0], frame: out[0], emitErrors: enricher.getStats().emitErrors };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test('F-3 repro: receivedAtMs = blockTime and a 2 ms backward clock -> STALE_READ, never a runner anomaly', async () => {
  const frame = frameFor(C, { receivedAtMs: C.blockTime * 1000 });
  const { record, frame: out } = await runnerRecord(frame, () => C.blockTime * 1000 - 2);
  assert.equal(record.anomaly, undefined, 'the runner never latches an anomaly on a healthy market');
  assert.equal(out.complete, false);
  assert.equal(out.enrichment.reason, 'STALE_READ');
});

test('F-3: launch at event index >= 1 and a read in the same millisecond -> evidence sorts after the launch', async () => {
  const base = frameFor(C, { receivedAtMs: C.blockTime * 1000 });
  const bump = (at) => ({ ...at, index: at.index + 1 });
  const frame = {
    ...base, launch: { ...base.launch, at: bump(base.launch.at), seen: bump(base.launch.seen) }, decision: bump(base.decision),
    events: base.events.map((e) => ({ ...e, at: bump(e.at), seen: bump(e.seen) })),
  };
  const { record, frame: out, emitErrors } = await runnerRecord(frame, () => C.blockTime * 1000);
  assert.equal(emitErrors, 0);
  assert.equal(record.anomaly, undefined);
  assert.equal(out.complete, true, out.enrichment.reason);
  assert.doesNotThrow(() => fastShield(out));
});

test('F-3: a clock that steps back between reads -> the decision still covers every evidence stamp', async () => {
  const frame = frameFor(C);
  const t = frame.decision.ms;
  const seq = [t, t + 50, t + 10, t + 5, t + 1]; // start, mint/curve read, largest read, holder read, emit
  const { record, frame: out } = await runnerRecord(frame, () => seq.shift() ?? t + 1);
  assert.equal(record.anomaly, undefined);
  assert.equal(out.complete, true, out.enrichment.reason);
  for (const e of out.events) assert.ok(e.at.ms <= out.decision.ms, e.kind);
  assert.doesNotThrow(() => shieldReports(out));
});
