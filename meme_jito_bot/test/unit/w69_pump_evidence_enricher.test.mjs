// W69 (lane-b): pump.fun evidence enricher. Decoders are tested on REAL mainnet account bytes fetched read-only
// (test/fixtures/w69_pump_mainnet_accounts.json) and on accounts built from the documented layouts (SPL Token /
// Token-2022 Mint + Account, pump IDL BondingCurve). Mocked RPC transport only; nothing is armed, signed or sent.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { MemeFeedEmitter, SolanaLaserstreamRelay, createYellowstoneStreamTransport } from '../../../deploy/solana_laserstream_relay.mjs';
import { DRIFT_PROGRAM_ID } from '../../../sol_jito_bot/sol_rpc_safety.mjs';
import { fastShield, shieldReports } from '../../fast_shield.mjs';
import { createMemeBusSession } from '../../meme_jito_runner.mjs';
import { ReadOnlyRpc, availableBy, stampOrder } from '../../meme_rpc_jito.mjs';
import { PumpCandidateSource, createPumpRelayStreamFactory } from '../../pump_candidate_source.mjs';
import { PUMP_PROGRAM_ID, base58Decode } from '../../pump_event_decoder.mjs';
import { mirroredProviders } from './w69_two_provider_mirror.mjs';
import { HONEST, chainOf } from './w69_meme_stream_fixture.mjs';
import {
  BONDING_CURVE_DISCRIMINATOR, LIVE_BROADCAST_CAPABLE, PumpEvidenceEnricher, TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID,
  decodeBondingCurveAccount, decodeMintAccount, decodeTokenAccount, pumpEvidenceFromReads,
} from '../../pump_evidence_enricher.mjs';

const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const EVT = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const ACC = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_accounts.json', import.meta.url), 'utf8')).accounts;
const TX = Object.fromEntries(EVT.transactions.map((t) => [t.label, t]));
const CREATE = TX.create_v2_dev_buy;
const SYSTEM = '11111111111111111111111111111111';
const OTHER_MINT = TX.create_v2_c.expected.events[0].fields.mint;
const WALLETS = ['13ec7XdrjF3h3YcqBTFDSReRcUFwbCnJaAQspM4j6DDJ', '4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf', '8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt'];
const temp = (prefix) => mkdtempSync(join(tmpdir(), prefix));
const key = (b58) => base58Decode(b58);

// ---- documented layouts -------------------------------------------------------------------------------------------
function mintBytes({ mintAuthority = null, freezeAuthority = null, supply = 10n ** 15n, decimals = 6, extensions = null, tag = null }) {
  const base = Buffer.alloc(82);
  if (mintAuthority) { base.writeUInt32LE(1, 0); key(mintAuthority).copy(base, 4); }
  if (tag !== null) base.writeUInt32LE(tag, 0);
  base.writeBigUInt64LE(supply, 36);
  base[44] = decimals;
  base[45] = 1;
  if (freezeAuthority) { base.writeUInt32LE(1, 46); key(freezeAuthority).copy(base, 50); }
  if (!extensions) return base;
  const tlv = extensions.map(([type, length, declared = length]) => {
    const entry = Buffer.alloc(4 + length);
    entry.writeUInt16LE(type, 0);
    entry.writeUInt16LE(declared, 2);
    return entry;
  });
  return Buffer.concat([base, Buffer.alloc(83), Buffer.from([1]), ...tlv]); // pad to 165, AccountType::Mint, TLV
}
function curveBytes({ vtr = 900_000_000_000_000n, vsr = 33_000_000_000n, rtr = 600_000_000_000_000n, rsr = 3_000_000_000n,
  supply = 10n ** 15n, complete = 0, creator = WALLETS[0], quote = null, length = 206, disc = BONDING_CURVE_DISCRIMINATOR, taxExempt = null } = {}) {
  const b = Buffer.alloc(length < 81 ? 81 : length);
  disc.copy(b, 0);
  [vtr, vsr, rtr, rsr, supply].forEach((v, i) => b.writeBigUInt64LE(v, 8 + i * 8));
  b[48] = complete;
  key(creator).copy(b, 49);
  if (quote && length >= 115) key(quote).copy(b, 83);
  if (taxExempt && length >= 206) key(taxExempt).copy(b, 174);
  return b.subarray(0, length);
}
function tokenAccountBytes({ mint, owner, amount, state = 1, t22 = true, length = null }) {
  const b = Buffer.alloc(165);
  key(mint).copy(b, 0);
  key(owner).copy(b, 32);
  b.writeBigUInt64LE(amount, 64);
  b[108] = state;
  const out = t22 ? Buffer.concat([b, Buffer.from([2, 7, 0, 0, 0])]) : b; // AccountType::Account + ImmutableOwner
  return length === null ? out : out.subarray(0, length);
}
const acct = (owner, bytes) => ({ owner, data: [bytes.toString('base64'), 'base64'], lamports: 1_461_600, executable: false, space: bytes.length });
const real = (label) => ACC[label].account;

// ---- a real frame from the real create tx -------------------------------------------------------------------------
function realFrame() {
  const src = new PumpCandidateSource({ env: ENV0 });
  const n = { signature: CREATE.signature, slot: CREATE.slot, err: null, logs: CREATE.logMessages, receivedAtMs: CREATE.blockTime * 1000 + 400 };
  return src.ingestLogs(n).frames[0];
}
const FRAME = realFrame();
const L = FRAME.launch;
const T0 = CREATE.blockTime * 1000 + 450;
/** The curve exactly as FRAME's own trades (the create's dev buy) leave it: round 4, no other curve can complete FRAME. */
const DEV_CURVE = { vtr: 1_072_934_174_081_887n, vsr: 30_001_840_540n, rtr: 793_034_174_081_887n, rsr: 1_840_540n };

/**
 * A healthy world for FRAME; `over` replaces pieces. Holders: curve ATA, deployer, three wallets; they sum to supply as
 * on chain (a short largest-accounts list is every account), and the curve ATA (read with the mint + curve) holds more
 * than the curve's realTokenReserves (793 M, the dev buy's post-trade reserves).
 */
const tokenAcct = (owner, amount, mint = L.asset) => acct(TOKEN_2022_PROGRAM_ID, tokenAccountBytes({ mint, owner, amount }));
function world(over = {}) {
  const holders = over.holderAccounts ?? [
    [L.bondingCurve, 956_000_000_000_000n], [L.deployer, 20_000_000_000_000n], [WALLETS[0], 9_000_000_000_000n],
    [WALLETS[1], 8_000_000_000_000n], [WALLETS[2], 7_000_000_000_000n],
  ].map(([owner, amount]) => acct(TOKEN_2022_PROGRAM_ID, tokenAccountBytes({ mint: L.asset, owner, amount })));
  return {
    mint: over.mint === undefined ? real('mint_v2_dev_buy') : over.mint,
    curve: over.curve === undefined ? acct(PUMP_PROGRAM_ID, curveBytes(DEV_CURVE)) : over.curve,
    ata: over.ata === undefined ? tokenAcct(L.bondingCurve, 956_000_000_000_000n) : over.ata,
    holders,
    listed: over.listed ?? holders.map(listedAmount),
    slots: { accounts: CREATE.slot + 1, largest: CREATE.slot + 1, holders: CREATE.slot + 2, ...over.slots },
    fail: over.fail ?? null,
  };
}
/** What getTokenLargestAccounts reports for an account: its amount (u64 at 64), or '0' for a missing / short one. */
function listedAmount(raw) {
  const b = raw?.data ? Buffer.from(raw.data[0], 'base64') : Buffer.alloc(0);
  return b.length >= 72 ? b.readBigUInt64LE(64).toString() : '0';
}
function mockRpc(w, calls = []) {
  return mirroredProviders({
    async call(method, params) {
      calls.push([method, params]);
      await new Promise((r) => setImmediate(r));
      if (w.fail === method) throw new Error('Read-only RPC failed on 1 endpoints');
      if (method === 'getTokenLargestAccounts') {
        return { context: { slot: w.slots.largest }, value: w.holders.map((_, i) => ({ address: WALLETS[i % 3].slice(0, 40) + i, amount: w.listed[i], decimals: 6 })) };
      }
      if (method !== 'getMultipleAccounts') throw new Error('unexpected ' + method);
      if (params[0][0] === L.asset) return { context: { slot: w.slots.accounts }, value: [w.mint, w.curve, w.ata] };
      return { context: { slot: w.slots.holders }, value: w.holders };
    },
  }, { history: () => w.history ?? chainOf(HONEST.frame ?? FRAME) }); // round 8: the frame under test is the whole chain
}
function readsFor(w, { startMs = T0, readMs = T0 + 120, headSlot = CREATE.slot + 2 } = {}) {
  return {
    startMs, headSlot,
    accounts: { context: { slot: w.slots.accounts }, value: [w.mint, w.curve, w.ata], readMs },
    largest: { context: { slot: w.slots.largest }, value: w.holders.map((_, i) => ({ address: 'x' + i, amount: w.listed[i] })), readMs },
    holders: { context: { slot: w.slots.holders }, value: w.holders, readMs },
  };
}
const refusal = (w, opts) => {
  try { pumpEvidenceFromReads(FRAME, readsFor(w, opts)); } catch (error) { return error.code; }
  return null;
};
async function enrichOnce(w, extra = {}) {
  const out = [];
  let now = T0;
  const enricher = new PumpEvidenceEnricher({ rpc: mockRpc(w), env: ENV0, nowFn: () => (now += 10), onFrame: (f) => out.push(f), ...extra });
  enricher.submit(FRAME);
  await enricher.idle();
  return { frame: out[0], enricher };
}

// ---------------------------------------------------------------------------------------------------------------------
// 1. Decoders on real mainnet bytes and on documented layouts
// ---------------------------------------------------------------------------------------------------------------------
test('real mainnet bytes: Token-2022 pump mint, live bonding curve, completed curve, curve token account', () => {
  assert.deepEqual([...BONDING_CURVE_DISCRIMINATOR], [23, 183, 248, 55, 96, 216, 172, 96], 'IDL BondingCurve discriminator');
  const mint = decodeMintAccount(real('mint_v2_dev_buy'));
  assert.deepEqual(mint, {
    program: TOKEN_2022_PROGRAM_ID, mintAuthority: null, supply: 10n ** 15n, decimals: 6, freezeAuthority: null, extensions: [18, 19],
    metadataPointerKeys: [L.asset], // MetadataPointer: no authority, metadata stored in the mint itself
  });
  assert.equal(decodeMintAccount(real('mint_v2_c')).supply, BigInt(TX.create_v2_c.expected.events[0].fields.token_total_supply));
  const curve = decodeBondingCurveAccount(real('curve_v2_dev_buy'));
  assert.equal(curve.complete, false);
  assert.equal(curve.tokenTotalSupply, 10n ** 15n);
  assert.equal(curve.virtualTokenReserves, 1_073_000_000_000_000n);
  assert.equal(curve.realSolReserves, 1n);
  assert.equal(curve.quoteMint, SYSTEM);
  assert.equal(curve.creator, CREATE.expected.events[0].fields.creator);
  assert.equal(curve.taxExemptCreator, CREATE.expected.events[0].fields.creator, 'bytes 174..206 of the 206-byte curve');
  assert.equal(decodeBondingCurveAccount(real('curve_completed')).complete, true);
  const ata = decodeTokenAccount(real('curve_ata_v2_dev_buy'), TOKEN_2022_PROGRAM_ID);
  assert.deepEqual(ata, { mint: L.asset, owner: L.bondingCurve, amount: 10n ** 15n, frozen: false });
  assert.equal(ACC.dev_ata_v2_dev_buy_closed.account, null, 'the dev account was closed on chain after selling out');
});

test('documented layouts decode: SPL mint with live authorities, legacy short curve, SPL token account', () => {
  const spl = decodeMintAccount(acct(TOKEN_PROGRAM_ID, mintBytes({ mintAuthority: WALLETS[0], freezeAuthority: WALLETS[1], supply: 5n })));
  assert.deepEqual(spl, { program: TOKEN_PROGRAM_ID, mintAuthority: WALLETS[0], supply: 5n, decimals: 6, freezeAuthority: WALLETS[1], extensions: [], metadataPointerKeys: [] });
  const short = decodeBondingCurveAccount(acct(PUMP_PROGRAM_ID, curveBytes({ length: 81 })));
  assert.equal(short.quoteMint, SYSTEM, 'a pre-quote_mint curve is SOL-quoted');
  assert.equal(decodeTokenAccount(acct(TOKEN_PROGRAM_ID, tokenAccountBytes({ mint: L.asset, owner: WALLETS[2], amount: 7n, state: 2, t22: false })), TOKEN_PROGRAM_ID).frozen, true);
});

// ---------------------------------------------------------------------------------------------------------------------
// 2. Evidence + fail closed
// ---------------------------------------------------------------------------------------------------------------------
test('clean world: authority, curve liquidity and holders evidence, each stamped with source slot and read time', () => {
  const w = world();
  const { events, summary, maxSlot } = pumpEvidenceFromReads(FRAME, readsFor(w));
  const [auth, liq, holders] = events;
  assert.deepEqual([auth.mintLive, auth.freezeLive, auth.lpLocked], [false, false, true]);
  assert.deepEqual(auth.source, { mint: { slot: CREATE.slot + 1, readMs: T0 + 120 }, curve: { slot: CREATE.slot + 1, readMs: T0 + 120 } });
  assert.deepEqual(holders.source.owners, { slot: CREATE.slot + 2, readMs: T0 + 120 });
  assert.equal(holders.at.slot, CREATE.slot + 2);
  assert.deepEqual(holders.excluded, [L.bondingCurve]);
  assert.equal(holders.balances.length, 5);
  assert.equal(typeof holders.balances[0][1], 'string');
  assert.equal(liq.fdvLamports, (DEV_CURVE.vsr * 10n ** 15n / DEV_CURVE.vtr).toString());
  assert.equal(summary.extensions.join(), '18,19');
  assert.equal(maxSlot, CREATE.slot + 2);
});

test('one owner with two token accounts is summed, never a duplicate holder row', () => {
  const two = [[L.bondingCurve, 10n ** 15n - 10n], [WALLETS[0], 5n], [WALLETS[0], 5n]].map(([owner, amount]) => tokenAcct(owner, amount));
  const { events } = pumpEvidenceFromReads(FRAME, readsFor(world({ holderAccounts: two })));
  assert.deepEqual(events[2].balances, [[L.bondingCurve, (10n ** 15n - 10n).toString()], [WALLETS[0], '10']]);
});

test('fail closed: missing / wrong owner / wrong size / malformed / stale / ambiguous reads give NO evidence', () => {
  const t22 = (extensions, o = {}) => acct(TOKEN_2022_PROGRAM_ID, mintBytes({ extensions, ...o }));
  const cases = {
    MINT_MISSING: world({ mint: null }),
    CURVE_MISSING: world({ curve: null }),
    MINT_WRONG_OWNER: world({ mint: acct(SYSTEM, mintBytes({})) }),
    CURVE_WRONG_OWNER: world({ curve: acct(TOKEN_PROGRAM_ID, curveBytes()) }),
    MINT_WRONG_SIZE: world({ mint: acct(TOKEN_2022_PROGRAM_ID, mintBytes({}).subarray(0, 81)) }),
    CURVE_WRONG_SIZE: world({ curve: acct(PUMP_PROGRAM_ID, curveBytes().subarray(0, 80)) }),
    CURVE_MALFORMED: world({ curve: acct(PUMP_PROGRAM_ID, curveBytes({ disc: Buffer.alloc(8, 7) })) }),
    HOLDER_WRONG_SIZE: world({ holderAccounts: [acct(TOKEN_2022_PROGRAM_ID, tokenAccountBytes({ mint: L.asset, owner: WALLETS[0], amount: 1n, t22: false, length: 164 }))] }),
    HOLDER_WRONG_MINT: world({ holderAccounts: [acct(TOKEN_2022_PROGRAM_ID, tokenAccountBytes({ mint: OTHER_MINT, owner: WALLETS[0], amount: 1n }))] }),
    HOLDER_MISSING: world({ holderAccounts: [null] }),
    CURVE_COMPLETE: world({ curve: real('curve_completed') }),
    NON_SOL_QUOTE: world({ curve: acct(PUMP_PROGRAM_ID, curveBytes({ quote: OTHER_MINT })) }),
    SUPPLY_MISMATCH: world({ mint: t22([[18, 64]], { supply: 10n ** 15n + 1n }) }),
    BLOCKED_PROTOCOL_DRIFT: world({ holderAccounts: [acct(TOKEN_2022_PROGRAM_ID, tokenAccountBytes({ mint: L.asset, owner: DRIFT_PROGRAM_ID, amount: 1n }))] }),
    // Round 2 (Gemini F-1 / F-2): curve token account binding, holder re-read consistency
    CURVE_ATA_MISSING: world({ ata: null }),
    CURVE_ATA_WRONG_OWNER: world({ ata: acct(TOKEN_PROGRAM_ID, tokenAccountBytes({ mint: L.asset, owner: L.bondingCurve, amount: 10n ** 15n, t22: false })) }),
    CURVE_ATA_MISMATCH: world({ ata: tokenAcct(L.bondingCurve, 10n ** 15n, OTHER_MINT) }),
    CURVE_RESERVES_UNBACKED: world({ ata: tokenAcct(L.bondingCurve, 600_000_000_000_000n - 1n) }),
    HOLDER_SKEW: world({ listed: ['956000000000001', '20000000000000', '9000000000000', '8000000000000', '7000000000000'] }),
    LARGEST_MALFORMED: world({ listed: ['956000000000000', '20000000000000', '9e12', '8000000000000', '7000000000000'] }),
  };
  for (const [code, w] of Object.entries(cases)) assert.equal(refusal(w), code, code);
  // Token-2022: only MetadataPointer / TokenMetadata pass; transfer fee, permanent delegate, transfer hook ... refuse
  for (const [type, len] of [[1, 108], [3, 32], [4, 65], [6, 1], [9, 0], [10, 52], [12, 32], [14, 64], [25, 56], [26, 33]]) {
    assert.equal(refusal(world({ mint: t22([[18, 64], [type, len]]) })), `TOKEN2022_EXTENSION_${type}`, `extension ${type}`);
  }
  assert.equal(refusal(world({ mint: t22([[18, 64, 900]]) })), 'MINT_MALFORMED', 'TLV length past the account');
  assert.equal(refusal(world({ mint: t22([[18, 64], [18, 64]]) })), 'MINT_MALFORMED', 'duplicate extension');
  assert.equal(refusal(world({ mint: acct(TOKEN_PROGRAM_ID, mintBytes({ tag: 2 })) })), 'MINT_MALFORMED', 'COption tag 2');
  assert.equal(refusal(world({ curve: acct(PUMP_PROGRAM_ID, curveBytes({ complete: 2 })) })), 'CURVE_MALFORMED', 'bool byte 2');
  // stale: older than the triggering tx, more than maxSlotLag (4) behind head, or a slow read
  assert.equal(refusal(world({ slots: { accounts: CREATE.slot - 1 } })), 'STALE_READ');
  assert.equal(refusal(world(), { headSlot: CREATE.slot + 6 }), 'STALE_READ');
  assert.equal(refusal(world(), { readMs: T0 + 2_001 }), 'STALE_READ');
  assert.equal(refusal(world(), { headSlot: CREATE.slot + 5 }), null, 'exactly maxSlotLag behind is still fresh');
  // Round 2: a short list that misses supply; the Drift blocklist also covers the tax-exempt creator and MetadataPointer keys
  const short = [[L.bondingCurve, 956_000_000_000_000n], [L.deployer, 20_000_000_000_000n]].map(([o, a]) => tokenAcct(o, a));
  assert.equal(refusal(world({ holderAccounts: short })), 'HOLDER_SKEW', 'short list below supply');
  assert.equal(refusal(world({ curve: acct(PUMP_PROGRAM_ID, curveBytes({ taxExempt: DRIFT_PROGRAM_ID })) })), 'BLOCKED_PROTOCOL_DRIFT', 'tax-exempt creator');
  const pointer = mintBytes({ extensions: [[18, 64]] });
  key(DRIFT_PROGRAM_ID).copy(pointer, 166 + 4 + 32); // MetadataPointer.metadata_address
  assert.equal(refusal(world({ mint: acct(TOKEN_2022_PROGRAM_ID, pointer) })), 'BLOCKED_PROTOCOL_DRIFT', 'metadata pointer');
  let wrongCurve = null;
  try { pumpEvidenceFromReads({ ...FRAME, launch: { ...L, bondingCurve: ACC.curve_v2_c.address } }, readsFor(world())); } catch (error) { wrongCurve = error.code; }
  assert.equal(wrongCurve, 'CURVE_NOT_CANONICAL', 'a curve that is not PDA(["bonding-curve", mint])');
});

test('live authorities are evidence the shield refuses (freeze / mint authority set)', () => {
  for (const [field, o] of [['freezeLive', { freezeAuthority: WALLETS[1] }], ['mintLive', { mintAuthority: WALLETS[0] }]]) {
    const { events } = pumpEvidenceFromReads(FRAME, readsFor(world({ mint: acct(TOKEN_2022_PROGRAM_ID, mintBytes({ extensions: [[18, 64]], ...o })) })));
    assert.equal(events[0][field], true);
    const report = fastShield({ ...FRAME, complete: true, events: [...FRAME.events, ...events], decision: { slot: CREATE.slot + 2, ms: T0 + 200, index: 0 } });
    assert.ok(report.risks.includes('authorities'), field);
    assert.equal(report.allowed, false);
  }
});

test('enricher: RPC error on either round-trip -> frame emitted WITHOUT evidence (complete false, reason)', async () => {
  for (const method of ['getMultipleAccounts', 'getTokenLargestAccounts']) {
    const { frame, enricher } = await enrichOnce(world({ fail: method }));
    assert.equal(frame.complete, false);
    assert.deepEqual(frame.enrichment.ok, false);
    assert.equal(frame.enrichment.reason, 'RPC_ERROR');
    assert.equal(frame.events.some((e) => e.kind === 'authority' || e.kind === 'holders'), false);
    assert.equal(fastShield(frame).ready, false, 'the shield refuses an unenriched frame');
    assert.deepEqual(enricher.getStats().refused, { RPC_ERROR: 1 });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// 3. Runner integration: enriched evidence reaches the shield; any bad field still refuses
// ---------------------------------------------------------------------------------------------------------------------
test('runner shield receives the enriched evidence and still refuses when any field is bad', async () => {
  const dir = temp('w69-enrich-runner-');
  try {
    const records = [];
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, onRecord: (r) => records.push(r) });
    const worlds = [
      world(),
      world({ mint: acct(TOKEN_2022_PROGRAM_ID, mintBytes({ freezeAuthority: WALLETS[1], extensions: [[18, 64]] })) }),
      world({ mint: acct(TOKEN_2022_PROGRAM_ID, mintBytes({ extensions: [[18, 64], [1, 108]] })) }),
      world({ curve: real('curve_completed') }),
      world({ holderAccounts: [[L.bondingCurve, 600_000_000_000_000n], [WALLETS[0], 400_000_000_000_000n]].map(([owner, amount]) => tokenAcct(owner, amount)) }),
    ];
    // One enricher per stream (as in production): its clock carries the decision slot / ms across refused frames too.
    let now = T0;
    let seq = 0;
    let current = null;
    const rpc = mirroredProviders({ call: (method, params) => mockRpc(current).call(method, params) });
    const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, nowFn: () => (now += 10), onFrame: (f) => session.push(++seq, f) });
    for (const w of worlds) {
      current = w;
      enricher.submit(FRAME);
      await enricher.idle();
    }
    assert.equal(enricher.getStats().emitErrors, 0, 'the runner accepted every frame (watermarks never regressed)');
    session.close();
    assert.equal(records.length, 5);
    const [clean, frozen, fee, complete, whale] = records;
    for (const r of records) {
      assert.equal(r.anomaly, undefined, 'never quarantined');
      assert.equal(r.actions.some((a) => a.kind === 'entry_intent'), false, 'the enricher never opens a gate on its own');
    }
    assert.equal(clean.shield.flags.includes('authorities'), false);
    assert.equal(clean.shield.flags.includes('authority_check_failed'), false);
    assert.equal(typeof clean.shield.metrics.top10Bps, 'bigint', 'holders evidence reached the continuous shield');
    assert.ok(!clean.h1h2.reasons.some((r) => /AUTHORITY/.test(r)), 'the H1/H2 gate sees a valid authority read');
    assert.equal(clean.h1h2.decision, 'UNVERIFIED', 'no wash / bundler evidence from account reads: H1/H2 stays unverified');
    assert.ok(frozen.shield.flags.includes('authorities'), 'freeze authority set -> shield refuses');
    for (const r of [fee, complete]) assert.deepEqual(r.shield.flags.filter((f) => f.startsWith('author')), [], 'no evidence at all');
    assert.ok(whale.shield.flags.includes('concentration'), 'a 40 % holder trips the concentration risk');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('ordering: per-mint latest-wins while in flight, monotonic decisions accepted by the relay emitter', async () => {
  const emitter = new MemeFeedEmitter({ defaultProvider: 'relay' });
  const out = [];
  let now = T0;
  const enricher = new PumpEvidenceEnricher({ rpc: mockRpc(world()), env: ENV0, nowFn: () => (now += 3), onFrame: (f) => out.push(f), maxInFlight: 1 });
  const variants = [0, 1, 2].map((i) => ({ ...FRAME, decision: { ...FRAME.decision, index: FRAME.decision.index + i } }));
  for (const f of variants) enricher.submit(f);
  await enricher.idle();
  assert.equal(out.length, 2, 'the middle frame was superseded by the newest');
  assert.equal(enricher.getStats().superseded, 1);
  assert.ok(stampOrder(out[0].decision, out[1].decision) < 0 && availableBy(out[0].decision, out[1].decision));
  for (const f of out) assert.equal(emitter.emit(f).ok, true, 'relay watermark + causality accept every enriched frame');
  assert.equal(shieldReports(out[1]).continuous.ready, true);
});

test('relay wiring: the pump streamFactory routes frames through the enricher before the relay fans them out', async () => {
  class FakeWS {
    static all = [];
    constructor() { this.sent = []; this.listeners = {}; FakeWS.all.push(this); }
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
    emit(type, event = {}) { for (const fn of this.listeners[type] ?? []) fn(event); }
    send(data) { this.sent.push(JSON.parse(data)); }
    close() { this.emit('close'); }
    msg(obj) { this.emit('message', { data: JSON.stringify(obj) }); }
  }
  const dir = temp('w69-enrich-relay-');
  const calls = [];
  // the curve as the streamed dev buy left it (TradeEvent post-trade reserves): the stream missed no trade
  const curve = acct(PUMP_PROGRAM_ID, curveBytes(DEV_CURVE));
  const transport = createYellowstoneStreamTransport({
    endpoint: 'wss://rpc.example/ws', provider: 'helius-laserstream',
    streamFactory: createPumpRelayStreamFactory({ env: ENV0, rpc: mockRpc(world({ curve }), calls), clientOptions: { WebSocketImpl: FakeWS, nowFn: () => T0 } }),
  });
  const relay = new SolanaLaserstreamRelay({ root: dir, stateRoot: dir, transport, env: ENV0, haltPollMs: 60_000 });
  const delivered = [];
  relay.subscribeMemeJito((frame) => delivered.push(frame));
  try {
    assert.equal((await relay.start()).ok, true);
    const ws = FakeWS.all[0];
    ws.emit('open');
    for (const req of ws.sent) ws.msg({ jsonrpc: '2.0', id: req.id, result: req.method === 'logsSubscribe' ? 11 : 12 });
    ws.msg({ jsonrpc: '2.0', method: 'slotNotification', params: { subscription: 12, result: { slot: CREATE.slot } } });
    ws.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 11, result: { context: { slot: CREATE.slot }, value: { signature: CREATE.signature, err: null, logs: CREATE.logMessages } } } });
    for (let i = 0; i < 200 && !delivered.length; i++) await new Promise((r) => setTimeout(r, 5));
    assert.equal(delivered.length, 1);
    assert.equal(delivered[0].complete, true);
    assert.deepEqual(delivered[0].events.map((e) => e.kind), ['buy', 'liquidity', 'authority', 'liquidity', 'holders']);
    assert.deepEqual([...new Set(calls.map(([m]) => m))].sort(), ['getMultipleAccounts', 'getTokenLargestAccounts']);
    assert.equal(calls[0][1][1].encoding, 'base64');
    assert.equal(calls[0][1][1].minContextSlot, CREATE.slot);
  } finally {
    await relay.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// 4. Disarmed-safe + transport
// ---------------------------------------------------------------------------------------------------------------------
test('disarmed-safe: armed env refused, only allowlisted read methods, no sign / send code', async () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.throws(() => new PumpEvidenceEnricher({ rpc: mockRpc(world()), env: { MEME_JITO_LIVE_ARMED: '1' } }), /MEME_JITO_LIVE_ARMED must be 0/);
  const text = readFileSync(new URL('../../pump_evidence_enricher.mjs', import.meta.url), 'utf8');
  assert.equal(/sendTransaction|sendBundle|signTransaction|PRIVATE_KEY|Keypair/.test(text), false);
  const bodies = [];
  const fetcher = async (_url, init) => {
    const body = JSON.parse(init.body);
    bodies.push(body);
    const w = world();
    const result = await mockRpc(w).call(body.method, body.params);
    return { ok: true, text: async () => JSON.stringify({ jsonrpc: '2.0', id: body.id, result }) };
  };
  const rpc = new ReadOnlyRpc(['https://rpc.example', 'https://rpc.example.net'], { env: ENV0, fetcher });
  await assert.rejects(rpc.call('sendTransaction', ['x']), /read-only allowlist/);
  await assert.rejects(rpc.callProvider(1, 'sendTransaction', ['x']), /read-only allowlist/);
  const { frame } = await enrichOnce(world(), { rpc });
  assert.equal(frame.complete, true, 'the real ReadOnlyRpc wire path yields evidence');
  assert.deepEqual(bodies.map((b) => b.method).sort(), [
    'getBlock', 'getBlock', 'getBlock', 'getBlock', 'getBlocks', 'getBlocks',
    'getMultipleAccounts', 'getMultipleAccounts', 'getMultipleAccounts', 'getMultipleAccounts', 'getTokenLargestAccounts', 'getTokenLargestAccounts',
  ]);
  for (const b of bodies.filter((x) => x.method === 'getBlocks')) { // round 11: [create slot, curve read slot], confirmed
    assert.deepEqual(b.params, [CREATE.slot, CREATE.slot + 1, { commitment: 'confirmed' }]);
  }
  for (const b of bodies.filter((x) => x.method === 'getBlock')) {
    assert.deepEqual(b.params[1], { commitment: 'confirmed', encoding: 'json', transactionDetails: 'accounts', rewards: false, maxSupportedTransactionVersion: 0 });
  }
  await assert.rejects(rpc.callProvider(0, 'getSignaturesForAddress', ['x']), /read-only allowlist/, 'round 11: the address index is never read');
});

// ---------------------------------------------------------------------------------------------------------------------
// 5. Latency (reported in the PR; generous bounds so a busy CI host does not flake)
// ---------------------------------------------------------------------------------------------------------------------
test('latency: pure decode p50 / p99 (us) and a full enrichment batch against a mocked transport (ms)', async (t) => {
  const reads = readsFor(world());
  for (let i = 0; i < 500; i++) pumpEvidenceFromReads(FRAME, reads);
  const decode = [];
  for (let i = 0; i < 3_000; i++) {
    const t0 = process.hrtime.bigint();
    pumpEvidenceFromReads(FRAME, reads);
    decode.push(Number(process.hrtime.bigint() - t0) / 1_000);
  }
  const batch = [];
  const rpc = mockRpc(world());
  for (let i = 0; i < 400; i++) {
    const enricher = new PumpEvidenceEnricher({ rpc, env: ENV0, onFrame() {}, nowFn: () => T0 + 100 });
    const t0 = process.hrtime.bigint();
    enricher.submit(FRAME);
    await enricher.idle();
    batch.push(Number(process.hrtime.bigint() - t0) / 1e6);
  }
  const pct = (xs, q) => [...xs].sort((a, b) => a - b)[Math.min(xs.length - 1, Math.floor(q * xs.length))];
  const line = `decode p50 ${pct(decode, 0.5).toFixed(1)} us p99 ${pct(decode, 0.99).toFixed(1)} us; ` +
    `mocked batch p50 ${pct(batch, 0.5).toFixed(2)} ms p99 ${pct(batch, 0.99).toFixed(2)} ms`;
  t.diagnostic(line);
  console.log('[w69 enricher latency] ' + line);
  assert.ok(pct(decode, 0.5) < 2_000);
});
