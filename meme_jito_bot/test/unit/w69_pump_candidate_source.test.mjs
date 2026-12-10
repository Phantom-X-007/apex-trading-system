// W69 (lane-b): pump.fun candidate source. Decoding is tested offline against real mainnet transactions fetched read-only
// (test/fixtures/w69_pump_mainnet_events.json: raw `Program data:` log lines, raw emit_cpi inner instruction data, the
// expected decode). Fake WebSocket only; nothing is armed, signed or sent.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  DRIFT_PROGRAM_ID, MemeFeedEmitter, SolanaLaserstreamRelay, createYellowstoneStreamTransport,
} from '../../../deploy/solana_laserstream_relay.mjs';
import { createMemeBusSession, runOnce } from '../../meme_jito_runner.mjs';
import { jsonExact, normalizeEventFrame, parseFeedJson, stamp, availableBy, stampOrder } from '../../meme_rpc_jito.mjs';
import {
  EMIT_CPI_TAG, PUMP_EVENT_AUTHORITY, PUMP_EVENT_DISCRIMINATORS, PUMP_IDL_SOURCE, PUMP_PROGRAM_ID, base58Decode,
  base58Encode, decodePumpEvent, eventToJson, extractPumpEventsFromInnerInstructions, extractPumpEventsFromLogs,
} from '../../pump_event_decoder.mjs';
import {
  LIVE_BROADCAST_CAPABLE, PUMP_CANDIDATE_SCHEMA, PumpCandidateSource, createPumpLogsWsClient, createPumpRelayStreamFactory,
  pumpSourceConfigFromEnv, validatePumpWsEndpoint,
} from '../../pump_candidate_source.mjs';

const ENV0 = { MEME_JITO_LIVE_ARMED: '0' };
const FIX = JSON.parse(readFileSync(new URL('../fixtures/w69_pump_mainnet_events.json', import.meta.url), 'utf8'));
const TX = Object.fromEntries(FIX.transactions.map((t) => [t.label, t]));
const txShape = (t) => ({
  slot: t.slot,
  transaction: { signatures: [t.signature], message: { accountKeys: t.accountKeys } },
  meta: { err: t.err, logMessages: t.logMessages, innerInstructions: t.innerInstructions, loadedAddresses: { writable: [], readonly: [] } },
});
const note = (t, delayMs = 400, extra = {}) => ({
  signature: t.signature, slot: t.slot, err: t.err, logs: t.logMessages, receivedAtMs: t.blockTime * 1000 + delayMs, ...extra,
});
const source = (opts = {}) => new PumpCandidateSource({ env: ENV0, ...opts });
const temp = (prefix) => mkdtempSync(join(tmpdir(), prefix));
const dataLines = (t) => t.logMessages.filter((l) => l.startsWith('Program data: '));
const pumpDataLine = (t, discHex) => dataLines(t).find((l) => Buffer.from(l.slice(14), 'base64').subarray(0, 8).toString('hex') === discHex);
const TRADE = PUMP_EVENT_DISCRIMINATORS.TradeEvent;
const withLine = (t, from, to) => t.logMessages.map((l) => (l === from ? to : l));
const balance = (list, owner, mint) => BigInt(list.find((b) => b.owner === owner && b.mint === mint)?.amount ?? '0');

// ---------------------------------------------------------------------------------------------------------------------
// 1. Decoder vs real mainnet transactions
// ---------------------------------------------------------------------------------------------------------------------
test('fixture provenance: real pump.fun program, IDL pinned, discriminators = sha256("event:<Name>")[0..8]', () => {
  assert.equal(FIX.programId, PUMP_PROGRAM_ID);
  assert.equal(PUMP_PROGRAM_ID, '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P');
  assert.deepEqual(FIX.idl, PUMP_IDL_SOURCE);
  assert.equal(PUMP_IDL_SOURCE.commit, 'e244b35ba70864c029411e81ed1bbd4dee4d2926');
  for (const [name, hex] of Object.entries(PUMP_EVENT_DISCRIMINATORS)) {
    assert.equal(createHash('sha256').update('event:' + name).digest('hex').slice(0, 16), hex, name);
  }
  const tag = createHash('sha256').update('anchor:event').digest().subarray(0, 8);
  assert.equal(Buffer.from(tag).readBigUInt64BE(0), EMIT_CPI_TAG.readBigUInt64LE(0), 'EVENT_IX_TAG is the LE u64 of sha256("anchor:event")');
  assert.equal(FIX.transactions.length, 14);
});

test('decodes every real fixture transaction: log path == expected == emit_cpi path', () => {
  const names = new Set();
  for (const t of FIX.transactions) {
    if (t.err) continue;
    const logs = extractPumpEventsFromLogs(t.logMessages).events.map(eventToJson);
    const cpi = extractPumpEventsFromInnerInstructions(txShape(t)).events.map(eventToJson);
    assert.deepEqual(logs, t.expected.events, `${t.label}: log decode`);
    assert.deepEqual(cpi, t.expected.cpiEvents, `${t.label}: cpi decode`);
    assert.deepEqual(cpi, logs, `${t.label}: both encodings of the same events agree`);
    for (const e of logs) {
      names.add(e.name);
      assert.equal(e.trailingBytes, 0, `${t.label}: IDL covers every byte`);
    }
  }
  assert.deepEqual([...names].sort(), ['CompleteEvent', 'CompletePumpAmmMigrationEvent', 'CreateEvent', 'PostCompleteBuyEvent', 'TradeEvent']);
  assert.deepEqual(TX.no_pump_event_same_mint.expected.events, []);
  assert.deepEqual(TX.migrate_without_event.expected.events, []);
});

test('decoded fields agree with independent transaction facts (blockTime, token balance deltas, signers, pump constants)', () => {
  let tradesChecked = 0;
  for (const t of FIX.transactions) {
    if (t.err) continue;
    const signers = new Set(t.accountKeys.slice(0, t.numRequiredSignatures));
    const deltas = new Map(); // `${user}|${mint}` -> token units the decoded events say the user received
    const credit = (user, mint, units) => deltas.set(`${user}|${mint}`, (deltas.get(`${user}|${mint}`) ?? 0n) + units);
    for (const { name, fields: f } of t.expected.events) {
      // The event clock is the Clock sysvar at execution; RPC blockTime is the block's stake-weighted time. They agree to
      // within one second on mainnet (the curve-completing buy here is 1 s behind its blockTime).
      assert.ok(Math.abs(Number(f.timestamp) - t.blockTime) <= 1, `${t.label} ${name}: event clock ~ block time`);
      assert.ok(t.accountKeys.includes(f.mint), `${t.label}: mint is an account of the tx`);
      assert.ok(t.accountKeys.includes(f.bonding_curve ?? t.accountKeys[0]));
      if (name === 'CreateEvent') {
        assert.equal(f.token_total_supply, '1000000000000000');
        assert.equal(f.virtual_token_reserves, '1073000000000000');
        assert.equal(f.virtual_sol_reserves, '30000000000');
        assert.equal(f.real_token_reserves, '793100000000000');
        assert.ok(signers.has(f.user), `${t.label}: creator tx is signed by user`);
      }
      if (name === 'TradeEvent') credit(f.user, f.mint, f.is_buy ? BigInt(f.token_amount) : -BigInt(f.token_amount));
      if (name === 'PostCompleteBuyEvent') credit(f.user, f.mint, BigInt(f.base_out));
      if (name === 'CompletePumpAmmMigrationEvent') assert.ok(t.accountKeys.includes(f.pool), 'migration pool is an account');
    }
    for (const [key, units] of deltas) {
      const [user, mint] = key.split('|');
      const delta = balance(t.postTokenBalances, user, mint) - balance(t.preTokenBalances, user, mint);
      assert.equal(delta, units, `${t.label}: on-chain token delta of the trader = decoded trade units`);
      tradesChecked++;
    }
  }
  assert.ok(tradesChecked >= 9, `checked ${tradesChecked} trades`);
});

test('older program version: a trade without the later-appended block0_fee decodes on a field boundary', () => {
  const old = TX.create_older_trade_layout.expected.events.find((e) => e.name === 'TradeEvent');
  const cur = TX.buy.expected.events[0];
  assert.equal(Object.keys(old.fields).length, 36);
  assert.equal(Object.keys(cur.fields).length, 37);
  assert.equal('block0_fee' in old.fields, false);
  assert.equal(TX.create_older_trade_layout.slot < TX.buy.slot, true);
});

test('third-party program data is never attributed to pump (wrapper logs and spoofed discriminators)', () => {
  const t = TX.buy_via_wrapper_program;
  assert.equal(dataLines(t).length, 2, 'the wrapper writes its own Program data line');
  assert.equal(extractPumpEventsFromLogs(t.logMessages).events.length, 1);
  const real = pumpDataLine(t, TRADE);
  const wrapper = 'MAyhSmzXzV1pTf7LsNkrNwkWKTo4ougAJ1PPg47MD4e';
  const spoof = [`Program ${wrapper} invoke [1]`, real, `Program ${wrapper} success`];
  assert.deepEqual(extractPumpEventsFromLogs(spoof).events, []);
  // emit_cpi: a pump inner instruction whose first account is not the event authority is not an event.
  const shaped = txShape(t);
  const forged = structuredClone(shaped);
  for (const g of forged.meta.innerInstructions) for (const ix of g.instructions) ix.accounts = [ix.accounts[1] ?? 0, ...ix.accounts.slice(1)];
  assert.equal(shaped.transaction.message.accountKeys.includes(PUMP_EVENT_AUTHORITY), true);
  assert.deepEqual(extractPumpEventsFromInnerInstructions(forged).events, []);
});

// ---------------------------------------------------------------------------------------------------------------------
// 2. Malformed and partial input
// ---------------------------------------------------------------------------------------------------------------------
test('malformed and partial events are refused, never half-decoded', () => {
  const bytes = Buffer.from(pumpDataLine(TX.buy, TRADE).slice(14), 'base64');
  const coreEnd = 8 + 32 + 8 + 8 + 1 + 32 + 8 + 8 * 4; // through real_token_reserves
  let boundaries = 0;
  for (let cut = 0; cut < bytes.length; cut++) {
    let out;
    try {
      out = decodePumpEvent(bytes.subarray(0, cut));
    } catch (error) {
      assert.match(error.code, /^PARTIAL_EVENT$/, `cut ${cut}`);
      continue;
    }
    assert.ok(cut >= coreEnd, `cut ${cut} inside the core decoded`);
    assert.equal(out.trailingBytes, 0);
    boundaries++;
  }
  assert.ok(boundaries >= 20 && boundaries < 40, `only whole optional fields are accepted (${boundaries})`);

  const bad = (buf) => { try { decodePumpEvent(buf); return null; } catch (e) { return e.code; } };
  const boolAt = 8 + 32 + 8 + 8;
  const notBool = Buffer.from(bytes); notBool[boolAt] = 2;
  assert.equal(bad(notBool), 'MALFORMED_EVENT');
  const create = Buffer.from(pumpDataLine(TX.create_v2_b, PUMP_EVENT_DISCRIMINATORS.CreateEvent).slice(14), 'base64');
  const longName = Buffer.from(create); longName.writeUInt32LE(10_000, 8);
  assert.equal(bad(longName), 'MALFORMED_EVENT');
  const badUtf8 = Buffer.from(create); badUtf8[12] = 0xff;
  assert.equal(bad(badUtf8), 'MALFORMED_EVENT');
  assert.equal(bad(Buffer.alloc(7)), 'PARTIAL_EVENT');
  assert.equal(decodePumpEvent(Buffer.alloc(16)), null, 'unknown discriminator is not consumed');

  const t = TX.buy;
  const line = pumpDataLine(t, TRADE);
  const refuse = (logs) => { try { extractPumpEventsFromLogs(logs); return null; } catch (e) { return e.code; } };
  assert.equal(refuse(withLine(t, line, line.slice(0, 512))), 'MALFORMED_BASE64', 'the relay onLogs 512-char cut is refused');
  assert.ok(line.length > 512, `a real TradeEvent line is ${line.length} chars`);
  assert.equal(refuse(withLine(t, line, line.slice(0, -8))), 'PARTIAL_EVENT');
  assert.equal(refuse(withLine(t, line, line.replace('A', '*'))), 'MALFORMED_BASE64');
  assert.equal(refuse(withLine(t, line, line + ' AAAA')), 'MALFORMED_EVENT');
  assert.equal(refuse([...t.logMessages.slice(0, 5), 'Log truncated']), 'LOG_TRUNCATED');
  assert.equal(refuse(t.logMessages.slice(0, -1)), 'PARTIAL_LOGS');
  assert.equal(refuse(t.logMessages.map((l) => l.replace(`${PUMP_PROGRAM_ID} invoke [2]`, `${PUMP_PROGRAM_ID} invoke [3]`))), 'MALFORMED_LOGS');
  assert.equal(refuse('not logs'), 'MALFORMED_LOGS');
  assert.throws(() => base58Decode('0OIl'), /MALFORMED_BASE58/);
  assert.equal(base58Encode(base58Decode(PUMP_PROGRAM_ID)), PUMP_PROGRAM_ID);

  const src = source();
  assert.equal(src.ingestLogs(note(t, 400, { logs: withLine(t, line, line.slice(0, 512)) })).reason, 'MALFORMED_BASE64');
  assert.equal(src.ingestLogs({ signature: 'x', slot: 1, logs: [] }).reason, 'MALFORMED_NOTIFICATION');
  assert.equal(src.ingestLogs(null).reason, 'MALFORMED_NOTIFICATION');
  assert.equal(src.ingestLogs(note(TX.failed_tx)).reason, 'FAILED_TX');
  assert.equal(src.getStats().framesEmitted, 0);
  // A consumer that throws never breaks the source; the frame still counts as emitted.
  const throwing = source({ onFrame: () => { throw new Error('consumer down'); } });
  assert.equal(throwing.ingestLogs(note(TX.create_v2_c)).frames.length, 1);
  assert.equal(throwing.getStats().onFrameErrors, 1);
});

// ---------------------------------------------------------------------------------------------------------------------
// 3. Source state machine: frames, dedup, staleness, bounds
// ---------------------------------------------------------------------------------------------------------------------
test('lifecycle on a real mint: create + dev buy, then a same-slot dev sell; invariants on every frame', () => {
  const frames = [];
  const src = source({ onFrame: (f) => frames.push(f) });
  const create = TX.create_v2_dev_buy;
  const r1 = src.ingestLogs(note(create, 350));
  assert.equal(r1.ok, true);
  assert.equal(r1.frames.length, 1);
  const [f1] = r1.frames;
  const created = create.expected.events[0].fields;
  assert.equal(f1.launch.kind, 'launch');
  assert.equal(f1.launch.asset, created.mint);
  assert.equal(f1.launch.deployer, created.user);
  assert.equal(f1.launch.creator, created.creator);
  assert.equal(f1.launch.supply, '1000000000000000');
  assert.equal(f1.launch.metadataBps, '0');
  assert.equal(f1.complete, false);
  assert.equal(f1.quote, undefined, 'no executable quote is invented');
  assert.deepEqual(f1.events.map((e) => e.kind), ['buy', 'liquidity']);
  assert.equal(f1.events[0].buyer, created.user);
  assert.equal(f1.candidateSource.schema, PUMP_CANDIDATE_SCHEMA);
  assert.deepEqual(f1.candidateSource.triggers, ['create', 'buy']);

  const r2 = src.ingestLogs(note(TX.dev_sell_same_slot, 900));
  assert.equal(r2.frames.length, 1);
  const f2 = r2.frames[0];
  assert.deepEqual(f2.events.map((e) => e.kind), ['buy', 'sell', 'liquidity']);
  assert.equal(f2.events[1].seller, f1.launch.deployer, 'the developer sells in the launch slot');

  const r3 = src.ingestLogs(note(TX.no_pump_event_same_mint, 1200));
  assert.deepEqual(r3, { ok: true, frames: [] });
  assert.deepEqual(frames, [f1, f2]);

  for (const f of [f1, f2]) {
    const d = stamp(f.decision);
    for (const item of [f.launch, ...f.events]) {
      assert.ok(availableBy(stamp(item.at), stamp(item.seen)), 'at <= seen');
      assert.ok(availableBy(stamp(item.seen), d), 'seen <= decision');
      assert.ok(!/[1-9A-HJ-NP-Za-km-z]{64,}/.test(item.ref), 'refs carry no full signature');
    }
  }
  assert.ok(stampOrder(stamp(f1.decision), stamp(f2.decision)) < 0, 'per-market decision strictly increases');
  const stats = src.getStats();
  assert.equal(stats.framesEmitted, 2);
  assert.equal(stats.txWithoutPumpEvents, 1);
  assert.deepEqual(stats.eventsDecoded, { CreateEvent: 1, TradeEvent: 2 });
  assert.equal(stats.liveBroadcastCapable, false);
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
});

test('curve completion and PumpSwap migration on a tracked market (real create, complete and migrate txs)', () => {
  const src = source();
  src.ingestLogs(note(TX.create_older_trade_layout, 300));
  const complete = src.ingestLogs(note(TX.curve_complete_buy, 300)).frames[0];
  assert.deepEqual(complete.candidateSource.triggers, ['buy', 'curve_complete', 'post_complete_buy']);
  const buys = complete.events.filter((e) => e.kind === 'buy');
  assert.equal(buys.length, 3, 'dev buy at create, the completing buy and its post-complete buy');
  assert.equal(complete.candidateSource.curveComplete, true);
  const migrated = src.ingestLogs(note(TX.pumpswap_migration, 300)).frames[0];
  const mig = TX.pumpswap_migration.expected.events[0].fields;
  assert.equal(migrated.migration.pool, 'pumpswap');
  assert.equal(migrated.migration.poolAddress, mig.pool);
  assert.equal(migrated.launch.asset, mig.mint);
  assert.deepEqual(migrated.candidateSource.triggers, ['migration']);
  // A market created before this process started is never framed (no launch facts to stand on).
  const fresh = source();
  assert.deepEqual(fresh.ingestLogs(note(TX.buy, 300)).frames, []);
  assert.deepEqual(fresh.ingestLogs(note(TX.pumpswap_migration, 300)).frames, []);
  assert.equal(fresh.ingestLogs(note(TX.sell, 300)).reason, 'STALE_SLOT', 'an older slot after the head moved on is stale');
  assert.equal(fresh.getStats().untrackedEvents, 2);
});

test('dedup: a replayed signature is refused; the dedup window and market table stay bounded', () => {
  const src = source();
  assert.equal(src.ingestLogs(note(TX.create_v2_b)).ok, true);
  const again = src.ingestLogs(note(TX.create_v2_b, 500));
  assert.deepEqual(again, { ok: false, reason: 'DUPLICATE', frames: [] });
  assert.equal(src.ingestTransaction(txShape(TX.create_v2_b), { receivedAtMs: TX.create_v2_b.blockTime * 1000 + 400 }).reason, 'DUPLICATE');
  // Same mint created again under another signature (a replay with a re-signed wrapper): refused.
  const sig2 = TX.create_v2_b.signature.slice(0, -4) + '1111';
  assert.equal(src.ingestLogs(note(TX.create_v2_b, 400, { signature: sig2 })).reason, 'DUPLICATE_LAUNCH');

  const small = source({ dedupCapacity: 16, maxMarkets: 2, maxEventsPerMarket: 1 });
  for (let i = 0; i < 20; i++) small.ingestLogs({ signature: `${'2'.repeat(80)}${String(i).padStart(4, 'A')}`.replace(/0/g, 'z'), slot: 1, logs: [], receivedAtMs: 1 });
  assert.equal(small.getStats().dedupSize, 16);
  assert.equal(small.getStats().dedupEvicted, 4);
  for (const label of ['create_v2_dev_buy', 'create_v2_b', 'create_v2_c']) small.ingestLogs(note(TX[label]));
  assert.equal(small.getStats().marketsTracked, 2);
  assert.equal(small.getStats().marketsEvicted, 1);
  const kept = small.ingestLogs(note(TX.dev_sell_same_slot, 900)).frames; // its market (the first create) was evicted
  assert.deepEqual(kept, []);
  const ring = source({ maxEventsPerMarket: 1 });
  ring.ingestLogs(note(TX.create_v2_dev_buy));
  const f = ring.ingestLogs(note(TX.dev_sell_same_slot, 900)).frames[0];
  // PR #821 round 4: never a ring (a dropped trade could hide a shield input): the cap is kept and the frame says overflow
  assert.deepEqual(f.events.map((e) => e.kind), ['buy', 'liquidity'], 'per-market trade list is bounded, oldest kept');
  assert.equal(f.candidateSource.historyOverflow, true);
});

test('staleness: receipt age past the limit, slot lag behind the head, and a chain clock ahead of receipt are refused', () => {
  const t = TX.create_v2_c;
  assert.equal(source({ staleAfterMs: 2_000 }).ingestLogs(note(t, 2_001)).reason, 'STALE_AGE');
  assert.equal(source({ staleAfterMs: 2_000 }).ingestLogs(note(t, 2_000)).ok, true);
  const lagging = source({ maxSlotLag: 8 });
  lagging.onSlot(t.slot + 9);
  assert.equal(lagging.ingestLogs(note(t)).reason, 'STALE_SLOT');
  const atLimit = source({ maxSlotLag: 8 });
  atLimit.onSlot(t.slot + 8);
  assert.equal(atLimit.ingestLogs(note(t)).ok, true);
  assert.equal(source().ingestLogs(note(t, -1)).reason, 'CLOCK_AHEAD');
  const frame = source().ingestLogs(note(t, 600)).frames[0];
  assert.equal(frame.candidateSource.launchAgeMs, 600);
  assert.equal(frame.candidateSource.slotLag, 0);
});

test('env config: strict parsing, documented defaults, and the arming flag refused', () => {
  assert.deepEqual(pumpSourceConfigFromEnv(ENV0), { endpoint: null, commitment: 'processed', staleAfterMs: 4000, maxSlotLag: 8 });
  assert.deepEqual(pumpSourceConfigFromEnv({ ...ENV0, MEME_JITO_PUMP_WS_URL: 'wss://x.example/ws', MEME_JITO_PUMP_COMMITMENT: 'confirmed', MEME_JITO_PUMP_STALE_MS: '2500', MEME_JITO_PUMP_MAX_SLOT_LAG: '4' }),
    { endpoint: 'wss://x.example/ws', commitment: 'confirmed', staleAfterMs: 2500, maxSlotLag: 4 });
  for (const bad of [{ MEME_JITO_PUMP_STALE_MS: '1e3' }, { MEME_JITO_PUMP_STALE_MS: '100' }, { MEME_JITO_PUMP_MAX_SLOT_LAG: '-1' }, { MEME_JITO_PUMP_COMMITMENT: 'finalized' }]) {
    assert.throws(() => pumpSourceConfigFromEnv({ ...ENV0, ...bad }), RangeError);
  }
  assert.throws(() => pumpSourceConfigFromEnv({ MEME_JITO_LIVE_ARMED: '1' }), /MEME_JITO_LIVE_ARMED must be 0/);
  assert.throws(() => new PumpCandidateSource({ env: { MEME_JITO_LIVE_ARMED: '1' } }), /MEME_JITO_LIVE_ARMED must be 0/);
  const envText = readFileSync(new URL('../../env.example', import.meta.url), 'utf8');
  for (const name of ['MEME_JITO_PUMP_WS_URL', 'MEME_JITO_PUMP_COMMITMENT', 'MEME_JITO_PUMP_STALE_MS', 'MEME_JITO_PUMP_MAX_SLOT_LAG']) assert.match(envText, new RegExp(name));
});

// ---------------------------------------------------------------------------------------------------------------------
// 4. Frames against the bot's validators and decision path (disarmed)
// ---------------------------------------------------------------------------------------------------------------------
function realFrames() {
  const src = source();
  const frames = [];
  // Chain order (a live stream delivers in slot order; replaying an old slot after a newer one is refused as stale).
  for (const label of ['create_older_trade_layout', 'curve_complete_buy', 'pumpswap_migration', 'create_v2_dev_buy', 'dev_sell_same_slot', 'create_v2_c', 'create_v2_b']) {
    frames.push(...src.ingestLogs(note(TX[label], 400)).frames);
  }
  return frames;
}

test('every decoded frame passes the bot normalizer, the relay MemeFeedEmitter validator and the exact feed parser', () => {
  const frames = realFrames();
  assert.equal(frames.length, 7);
  const emitter = new MemeFeedEmitter({ defaultProvider: 'relay' });
  for (const frame of frames) {
    normalizeEventFrame({ provider: frame.provider, event: frame.launch });
    for (const e of frame.events) normalizeEventFrame({ provider: frame.provider, event: e });
    const line = jsonExact(frame);
    assert.deepEqual(parseFeedJson(line), JSON.parse(line));
    const res = emitter.emit(frame);
    assert.equal(res.ok, true, `${res.reason}: ${res.detail}`);
  }
  assert.equal(emitter.getStats().rejectedCount, 0);
});

test('a disarmed bus session decides decoded frames and SKIPs them for the shield reasons the real data carries', () => {
  const dir = temp('w69-pump-bus-');
  try {
    const records = [];
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, onRecord: (r) => records.push(r) });
    const frames = realFrames();
    frames.forEach((frame, i) => assert.equal(session.push(i + 1, frame).accepted, true));
    assert.equal(records.length, frames.length, 'every frame reached the decision path');
    for (const r of records) {
      assert.equal(r.anomaly, undefined, 'no decoded frame is quarantined');
      assert.equal(r.actions.some((a) => a.kind === 'entry_intent'), false);
      assert.deepEqual(r.candidates, [], 'no strategy signal on unenriched evidence');
      assert.equal(r.h1h2.decision, 'UNVERIFIED');
    }
    // The shield's FDV / real-liquidity verdict follows the decoded curve reserves: every fresh launch is flagged, the
    // completed curve (real SOL near the virtual price) is not.
    frames.forEach((frame, i) => {
      const liq = frame.events.find((e) => e.kind === 'liquidity');
      const flagged = BigInt(liq.realLamports) === 0n || BigInt(liq.fdvLamports) > BigInt(liq.realLamports) * 15n;
      assert.equal(records[i].shield.flags.includes('fdv_to_real_liq'), flagged, `frame ${i}`);
    });
    assert.ok(records.filter((r) => r.shield.flags.includes('fdv_to_real_liq')).length >= 4);
    assert.equal(records[0].market.venue, 'pump.fun');
    const st = session.status();
    assert.equal(st.liveArmed, false);
    assert.equal(st.mode, 'bus_shadow');
    session.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('enriched decoded launch reaches the gates in order: shield risk first, then H1/H2 unverified (still no entry)', () => {
  const dir = temp('w69-pump-gate-');
  try {
    const records = [];
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, onRecord: (r) => records.push(r) });
    const [frame] = source().ingestLogs(note(TX.create_v2_c, 400)).frames;
    // What a downstream enricher would add (authority read, metadata score, history): supplied here, never by the source.
    const authority = { kind: 'authority', ref: 'test-auth', at: frame.launch.at, seen: frame.launch.seen, mintLive: false, freezeLive: false, lpLocked: true };
    const enriched = { ...frame, complete: true, events: [...frame.events, authority],
      launch: { ...frame.launch, earlierSuccess: true, socialsPresent: true, metadataBps: '9000' } };
    session.push(1, enriched);
    assert.deepEqual(records[0].candidates, [], 'fdv_to_real_liq on the real curve keeps M1 from firing');
    assert.deepEqual(records[0].shield.flags, ['fdv_to_real_liq']);
    // Without the curve reserves observation, M1 fires and is blocked by the H1/H2 gate (no wash / bundler evidence).
    const noLiq = { ...enriched, decision: { ...enriched.decision, index: enriched.decision.index + 1 },
      events: enriched.events.filter((e) => e.kind !== 'liquidity') };
    session.push(2, noLiq);
    assert.deepEqual(records[1].candidates.map((c) => c.strategy), ['M1']);
    assert.deepEqual(records[1].actions.map((a) => [a.kind, a.reason]), [['entry_blocked', 'h1_h2_unverified']]);
    session.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('relay feed path: decoded frames through MemeFeedEmitter to feed.jsonl, consumed by a disarmed runOnce', async () => {
  const dir = temp('w69-pump-feed-');
  try {
    const feedPath = join(dir, 'feed.jsonl');
    const emitter = new MemeFeedEmitter({ feedPath, durability: 'sync-fsync', defaultProvider: 'relay' });
    for (const frame of realFrames()) assert.equal(emitter.emit(frame).ok, true);
    const status = await runOnce({ stateDir: join(dir, 'state'), feedPath, env: ENV0 });
    assert.equal(status.mode, 'shadow');
    assert.equal(status.liveArmed, false);
    assert.equal(status.sequence, 7);
    assert.equal(status.anomalousMarkets, 0);
    const tape = readFileSync(join(dir, 'state', 'tape.jsonl'), 'utf8').trim().split('\n').map((l) => JSON.parse(l));
    assert.equal(tape.some((r) => r.actions.some((a) => a.kind === 'entry_intent')), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// 5. Hard Line 5: Drift stays blocked
// ---------------------------------------------------------------------------------------------------------------------
test('Hard Line 5: Drift in the program stack, in a decoded pubkey or in a forged frame is refused', () => {
  const t = TX.buy;
  const withDrift = [`Program ${DRIFT_PROGRAM_ID} invoke [1]`, `Program ${DRIFT_PROGRAM_ID} success`, ...t.logMessages];
  assert.equal(source().ingestLogs(note(t, 400, { logs: withDrift })).reason, 'BLOCKED_PROTOCOL_DRIFT');

  // A real create whose dev-buy user is rewritten to the Drift program id: decoded, then refused before any frame.
  const c = TX.create_v2_b;
  const line = pumpDataLine(c, TRADE);
  const bytes = Buffer.from(line.slice(14), 'base64');
  base58Decode(DRIFT_PROGRAM_ID).copy(bytes, 8 + 32 + 8 + 8 + 1);
  const forgedLine = 'Program data: ' + bytes.toString('base64');
  assert.equal(extractPumpEventsFromLogs(withLine(c, line, forgedLine)).events[1].fields.user, DRIFT_PROGRAM_ID);
  const src = source();
  assert.equal(src.ingestLogs(note(c, 400, { logs: withLine(c, line, forgedLine) })).reason, 'BLOCKED_PROTOCOL_DRIFT');
  assert.equal(src.getStats().marketsTracked, 0, 'nothing of the refused tx was applied');

  // A frame naming Drift that bypasses the source: the relay emitter refuses it and the bot never decides an entry.
  const [good] = source().ingestLogs(note(c, 400)).frames;
  const forged = { ...good, launch: { ...good.launch, deployer: DRIFT_PROGRAM_ID } };
  assert.equal(new MemeFeedEmitter().emit(forged).reason, 'BLOCKED_PROTOCOL_DRIFT');
  const dir = temp('w69-pump-drift-');
  try {
    const records = [];
    const session = createMemeBusSession({ stateDir: dir, env: ENV0, flushIntervalMs: 60_000, onRecord: (r) => records.push(r) });
    session.push(1, forged);
    assert.match(records[0].anomaly, /drift|blocked/i);
    assert.deepEqual(records[0].actions, []);
    session.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// 6. Transport: keyless read-only PubSub, reconnect with backoff, relay streamFactory wiring
// ---------------------------------------------------------------------------------------------------------------------
class FakeWS {
  static all = [];
  constructor(url, opts) {
    this.url = url;
    this.opts = opts;
    this.sent = [];
    this.listeners = {};
    this.closed = false;
    FakeWS.all.push(this);
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] ?? []) fn(event); }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.emit('close');
  }
  msg(obj) { this.emit('message', { data: JSON.stringify(obj) }); }
  confirm() {
    this.emit('open');
    for (const req of this.sent) this.msg({ jsonrpc: '2.0', id: req.id, result: req.method === 'logsSubscribe' ? 11 : 12 });
  }
  logs(t) {
    this.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 11, result: { context: { slot: t.slot }, value: { signature: t.signature, err: t.err, logs: t.logMessages } } } });
  }
  slot(slot) { this.msg({ jsonrpc: '2.0', method: 'slotNotification', params: { subscription: 12, result: { slot, parent: slot - 1, root: slot - 32 } } }); }
}

test('WS client: only logsSubscribe/slotSubscribe, endpoint rules, malformed messages counted, reconnect with capped backoff', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  FakeWS.all = [];
  const notes = [];
  const slots = [];
  const tx = TX.create_v2_c;
  const client = createPumpLogsWsClient({
    endpoint: 'wss://rpc.example/ws?api-key=SECRETSECRETSECRET', env: ENV0, WebSocketImpl: FakeWS, random: () => 1,
    reconnectBaseMs: 100, reconnectMaxMs: 800, idleTimeoutMs: 10_000, nowFn: () => tx.blockTime * 1000 + 300,
    onLogs: (n) => notes.push(n), onSlot: (s) => slots.push(s),
  });
  assert.equal(client.safeEndpoint.includes('SECRET'), false);
  client.start();
  const ws = FakeWS.all[0];
  ws.confirm();
  assert.deepEqual(ws.sent.map((r) => r.method), ['logsSubscribe', 'slotSubscribe']);
  assert.deepEqual(ws.sent[0].params, [{ mentions: [PUMP_PROGRAM_ID] }, { commitment: 'processed' }]);
  ws.slot(tx.slot);
  ws.logs(tx);
  ws.emit('message', { data: '{not json' });
  ws.msg({ jsonrpc: '2.0', method: 'logsNotification', params: { subscription: 99, result: {} } });
  assert.deepEqual(slots, [tx.slot]);
  assert.equal(notes.length, 1);
  assert.equal(notes[0].signature, tx.signature);
  assert.equal(notes[0].receivedAtMs, tx.blockTime * 1000 + 300);
  assert.equal(client.getStats().malformed, 2);
  assert.equal(client.getStats().handlerErrors, 0);
  assert.equal(client.getStats().connected, true);

  // Disconnects back off 100, 200, 400, 800, 800 ms (capped); a live notification resets the backoff.
  const delays = [];
  for (let i = 0; i < 5; i++) {
    const before = FakeWS.all.length;
    FakeWS.all.at(-1).close();
    let waited = 0;
    while (FakeWS.all.length === before && waited < 5_000) { t.mock.timers.tick(50); waited += 50; }
    delays.push(waited);
  }
  assert.deepEqual(delays, [100, 200, 400, 800, 800]);
  FakeWS.all.at(-1).confirm();
  FakeWS.all.at(-1).slot(tx.slot + 1);
  const before = FakeWS.all.length;
  FakeWS.all.at(-1).close();
  t.mock.timers.tick(100);
  assert.equal(FakeWS.all.length, before + 1, 'backoff reset after a live message');
  assert.equal(client.getStats().gaps, 6);
  client.stop();
  FakeWS.all.at(-1).close();
  t.mock.timers.tick(10_000);
  assert.equal(FakeWS.all.length, before + 1, 'no reconnect after stop');

  for (const bad of ['https://rpc.example', 'ws://rpc.example/ws', 'wss://user:pw@rpc.example/ws', 'not a url']) {
    assert.throws(() => validatePumpWsEndpoint(bad), TypeError);
  }
  assert.equal(validatePumpWsEndpoint('ws://127.0.0.1:8900').protocol, 'ws:');
  assert.throws(() => createPumpLogsWsClient({ endpoint: 'wss://x.example', env: { MEME_JITO_LIVE_ARMED: '1' }, WebSocketImpl: FakeWS, onLogs() {} }), /must be 0/);
});

test('WS client: an idle socket (no message within idleTimeoutMs) is reset and reconnected', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  FakeWS.all = [];
  let now = 1_000_000;
  const client = createPumpLogsWsClient({
    endpoint: 'wss://rpc.example/ws', env: ENV0, WebSocketImpl: FakeWS, random: () => 1, reconnectBaseMs: 100,
    idleTimeoutMs: 2_000, nowFn: () => now, onLogs() {},
  });
  client.start();
  FakeWS.all[0].confirm();
  now += 2_500;
  t.mock.timers.tick(2_000);
  assert.equal(client.getStats().idleResets, 1);
  t.mock.timers.tick(100);
  assert.equal(FakeWS.all.length, 2);
  client.stop();
});

test('WS client (review F-1): a refused or never-acknowledged logsSubscribe is not hidden by slot traffic', (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  // (a) logsSubscribe refused (-32005) while slotSubscribe succeeds and slots keep flowing every 400 ms
  FakeWS.all = [];
  let now = 1_000_000;
  const client = createPumpLogsWsClient({
    endpoint: 'wss://rpc.example/ws', env: ENV0, WebSocketImpl: FakeWS, random: () => 1, reconnectBaseMs: 100,
    idleTimeoutMs: 5_000, nowFn: () => now, onLogs() {},
  });
  client.start();
  const ws = FakeWS.all[0];
  ws.emit('open');
  const [logsReq, slotReq] = ws.sent;
  ws.msg({ jsonrpc: '2.0', id: logsReq.id, error: { code: -32005, message: 'Node is behind' } });
  ws.msg({ jsonrpc: '2.0', id: slotReq.id, result: 12 });
  assert.equal(ws.closed, true, 'a half-subscribed socket is dropped at once');
  assert.equal(client.getStats().subscribeErrors, 1);
  assert.equal(client.getStats().connected, false);
  t.mock.timers.tick(100);
  assert.equal(FakeWS.all.length, 2, 'both subscriptions are retried on a fresh socket');
  client.stop();

  // (b) logsSubscribe never acknowledged while slot notifications keep the socket "busy"
  FakeWS.all = [];
  now = 2_000_000;
  const silent = createPumpLogsWsClient({
    endpoint: 'wss://rpc.example/ws', env: ENV0, WebSocketImpl: FakeWS, random: () => 1, reconnectBaseMs: 100,
    idleTimeoutMs: 5_000, nowFn: () => now, onLogs() {},
  });
  silent.start();
  const ws2 = FakeWS.all[0];
  ws2.emit('open');
  ws2.msg({ jsonrpc: '2.0', id: ws2.sent[1].id, result: 12 }); // only slotSubscribe answers
  assert.equal(silent.getStats().connected, false, 'not connected until BOTH subscriptions are live');
  for (let i = 0; i < 20; i++) { now += 400; ws2.slot(500 + i); t.mock.timers.tick(400); }
  assert.equal(ws2.closed, true, 'an unacknowledged subscribe past idleTimeoutMs resets the socket');
  assert.equal(silent.getStats().idleResets, 1);
  silent.stop();
});

test('relay wiring: the pump streamFactory feeds the unmodified relay, which validates and fans frames to meme subscribers', async () => {
  FakeWS.all = [];
  const dir = temp('w69-pump-relay-');
  const create = TX.create_v2_dev_buy;
  const transport = createYellowstoneStreamTransport({
    endpoint: 'wss://rpc.example/ws', provider: 'helius-laserstream',
    streamFactory: createPumpRelayStreamFactory({ env: ENV0, clientOptions: { WebSocketImpl: FakeWS, nowFn: () => create.blockTime * 1000 + 400 } }),
  });
  const relay = new SolanaLaserstreamRelay({ root: dir, stateRoot: dir, transport, env: ENV0, haltPollMs: 60_000 });
  const delivered = [];
  relay.subscribeMemeJito((frame) => delivered.push(frame));
  try {
    const started = await relay.start();
    assert.equal(started.ok, true);
    const ws = FakeWS.all[0];
    ws.confirm();
    ws.slot(create.slot);
    ws.logs(create);
    ws.logs(TX.dev_sell_same_slot);
    ws.logs(TX.failed_tx);
    assert.equal(delivered.length, 2);
    assert.equal(delivered[0].provider, 'helius-laserstream');
    assert.equal(delivered[0].launch.asset, create.expected.events[0].fields.mint);
    assert.deepEqual(delivered[1].events.map((e) => e.kind), ['buy', 'sell', 'liquidity']);
    const status = relay.getStatus();
    assert.equal(status.fanOut.memeFramesEmitted, 2);
  } finally {
    await relay.stop();
    rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// 7. Hot-path latency (reported; generous bound so a busy CI host does not flake)
// ---------------------------------------------------------------------------------------------------------------------
test('per-event decode latency on real fixture events (p50 / p99 microseconds)', (t) => {
  const lines = FIX.transactions.filter((x) => !x.err).flatMap((x) => x.logMessages.filter((l) => l.startsWith('Program data: ')))
    .map((l) => Buffer.from(l.slice(14), 'base64')).filter((b) => decodePumpEvent(b));
  const logs = FIX.transactions.filter((x) => !x.err && x.expected.events.length);
  for (let i = 0; i < 300; i++) for (const b of lines) decodePumpEvent(b); // warm up
  const decode = [];
  for (let round = 0; round < 400; round++) {
    for (const b of lines) {
      const t0 = process.hrtime.bigint();
      decodePumpEvent(b);
      decode.push(Number(process.hrtime.bigint() - t0) / 1_000);
    }
  }
  const full = [];
  for (let round = 0; round < 400; round++) {
    for (const x of logs) {
      const t0 = process.hrtime.bigint();
      const n = extractPumpEventsFromLogs(x.logMessages).events.length;
      full.push(Number(process.hrtime.bigint() - t0) / 1_000 / n);
    }
  }
  const pct = (arr, q) => [...arr].sort((a, b) => a - b)[Math.min(arr.length - 1, Math.floor(q * arr.length))];
  const report = {
    events: lines.length,
    decodeP50Us: +pct(decode, 0.5).toFixed(2), decodeP99Us: +pct(decode, 0.99).toFixed(2),
    logsToEventsP50Us: +pct(full, 0.5).toFixed(2), logsToEventsP99Us: +pct(full, 0.99).toFixed(2),
  };
  t.diagnostic(JSON.stringify(report));
  assert.ok(report.decodeP99Us < 1_000, JSON.stringify(report));
  assert.ok(report.logsToEventsP99Us < 2_000, JSON.stringify(report));
});
