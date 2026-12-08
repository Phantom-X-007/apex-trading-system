/**
 * W69 — production candidate source for meme_jito_bot: live pump.fun launches, bonding-curve trades (and the post-complete
 * buy of the completing trade), curve completions and PumpSwap migrations, decoded from mainnet program events into the runner's exact decoded-frame schema.
 * Lane B (`meme_jito_bot/`). Keyless and read-only: the only network calls are `logsSubscribe` / `slotSubscribe`
 * (JSON-RPC PubSub). Nothing here reads a key, signs or sends a transaction; MEME_JITO_LIVE_ARMED must be "0".
 *
 * Wiring (no relay edits): `createPumpRelayStreamFactory()` is a `streamFactory` for the relay's existing
 * `createYellowstoneStreamTransport({ streamFactory })`; each frame goes out as `onData({ memeFrame })`, so the relay's own
 * MemeFeedEmitter validates it (Drift, causality, exact integers, watermarks) and fans it to feed.jsonl and the bus. A
 * caller can also take frames straight from `PumpCandidateSource#onFrame` (e.g. into `createMemeBusSession().push`).
 * The relay's built-in WS `onLogs` path is not used: it cuts every log line at 512 chars and a real pump TradeEvent
 * `Program data:` line is 546 chars, so every trade would be refused as partial.
 *
 * State transitions, per logs notification (each refusal increments `refused[reason]`; nothing partial is emitted):
 *   RECEIVED -> shape (signature, slot, logs) -> tx succeeded (err == null) -> signature not seen (bounded FIFO dedup)
 *   -> pump events extracted (invoke-stack attributed, strict Borsh; LOG_TRUNCATED / MALFORMED_* / PARTIAL_* refuse)
 *   -> EVERY event of the tx passes: no Drift pubkey (Hard Line 5), SOL quote mint, chain time <= receipt, not stale
 *      (receipt age <= staleAfterMs and head slot - slot <= maxSlotLag), consistent with its tracked market
 *   -> applied to the bounded market table (CreateEvent opens a market; Trade / Complete / Migration update a tracked one;
 *      events for a market created before this process started are counted `untrackedEvents` and dropped)
 *   -> one frame per touched market, stamped by a monotonic decision clock, self-checked with the bot's own
 *      `normalizeEventFrame` -> EMITTED.
 *
 * Invariants:
 *   - decision.ms never decreases across all frames; the per-market decision stamp strictly increases (a regression would
 *     stop the runner); decision.slot >= every event slot in the frame.
 *   - Clock domains are separate fields: `at` = chain (slot, on-chain unix timestamp x 1000, event index), `seen` =
 *     receipt (PC ms). at.ms <= seen.ms <= decision.ms or the tx is refused (CLOCK_AHEAD).
 *   - Refs never carry a full signature (the feed redactors mangle base58 runs of 64+ chars): `pf:<slot>:<sig[0..20]>:<i>`.
 *   - Amounts are exact decimal strings; no executable quote is emitted (the live executor quotes and sets min-out itself).
 *   - The source invents no evidence: `complete: false`, `metadataBps: '0'`, no authority / social / H1-H2 fields. With
 *     MEME_JITO_RPC_URLS set, the relay stream factory passes every frame through pump_evidence_enricher.mjs (real mint /
 *     curve / holder reads) before the relay, feed and runner shield; a frame it cannot prove stays without evidence.
 *   - Memory is bounded: dedup FIFO (`dedupCapacity`), market LRU (`maxMarkets`), per-market trade cap
 *     (`maxEventsPerMarket`; never a ring: past it the frames say historyOverflow), pre-create buffer and mint
 *     tombstones, latency ring (4096 samples), message / line caps in the transport and decoder.
 *   - Round 7: a mint's completeness record (`delivered`, `gap`) outlives every bounded structure. A market evicted from
 *     the LRU becomes a tombstone with its full count, like a trade lost before its create (see #tombstone), so a
 *     replayed create (dedup aged out) re-opens it gap-marked and no complete frame for that mint can ever follow; a
 *     tombstone itself evicted past its cap raises lostFloor (fail closed). An in-flight frame of an evicted market
 *     has no tracked count (`tradesDelivered` undefined) and the enricher refuses it STREAM_HISTORY_DROPPED.
 *
 * Failure modes: disconnect -> reconnect with capped exponential backoff + jitter, `gaps` counted, nothing back-filled;
 * idle socket (no message for `idleTimeoutMs`) -> forced reconnect; malformed / partial / truncated -> tx refused;
 * replay (same signature) -> DUPLICATE; second CreateEvent for a tracked mint -> DUPLICATE_LAUNCH; stale -> STALE_AGE /
 * STALE_SLOT; failed tx -> FAILED_TX; non-SOL quote -> NON_SOL_QUOTE; Drift anywhere -> BLOCKED_PROTOCOL_DRIFT.
 * A dropped logs notification has no sequence number to show it, so each market keeps a reserve CHAIN: the create's reserves,
 * then every delivered TradeEvent as an exact transition pre -> post (pre = post minus the trade's own sol / token amounts),
 * linked in on-chain order (slot, then pre == previous post: logsSubscribe carries no in-block tx index, so the reserves
 * themselves order a slot's trades). The enricher refuses evidence whose agreed reserves the chain does not reach
 * (STREAM_TRADE_GAP): an omitted trade anywhere before that state leaves every later transition unlinked. Honest
 * out-of-order delivery is not a gap: a trade delivered before its create is buffered (bounded) and replayed when the
 * create arrives, and `whenChained` waits (bounded) for a trade delivered after the evidence reads. Each frame names the
 * tip its own trade list reaches (`candidateSource.curveTip` {state, seq, slot}; null while a delivered trade is unlinked),
 * the create's reserves (`curveRoot`), each carried trade's post-trade reserves (`curvePosts` [[ref, state]]) and
 * `historyOverflow` (more trades than `maxEventsPerMarket`: the list is never truncated, so such a frame can never
 * complete). `frameNow(mint)` rebuilds a frame at the newest tip and `tradesDelivered(mint)` counts every trade received;
 * the enricher's one publish gate (frameAlignment + freshness) proves the evidence and the trade list describe one point.
 * Processed commitment (the default, for M1's launch-slot window) can show a create from a fork that is later dropped;
 * such a mint cannot be quoted, so the executor's own Jupiter quote refuses it. Use `confirmed` to trade latency for that.
 */
import { ReadOnlyRpc, assertDisarmed, normalizeEventFrame, redactUrl, scrubSecrets } from './meme_rpc_jito.mjs';
import { EvidenceRefusal, PumpEvidenceEnricher, curveStateKey } from './pump_evidence_enricher.mjs';
import { DRIFT_PROGRAM_ID, isBlockedProtocol } from '../sol_jito_bot/sol_rpc_safety.mjs';
import {
  DEFAULT_PUBKEY, PUMP_IDL_TAG, PUMP_PROGRAM_ID, PumpDecodeError, WSOL_MINT, extractPumpEventsFromInnerInstructions,
  extractPumpEventsFromLogs,
} from './pump_event_decoder.mjs';

export const PUMP_CANDIDATE_SCHEMA = 'apex.meme_jito.pump_candidate.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const PUMP_SOURCE_DEFAULTS = Object.freeze({
  staleAfterMs: 4_000,
  maxSlotLag: 8,
  maxMarkets: 2_048,
  maxEventsPerMarket: 64,
  dedupCapacity: 65_536,
});
const PROVIDERS = new Set(['yellowstone', 'helius-laserstream', 'relay']);
const SIGNATURE_RE = /^[1-9A-HJ-NP-Za-km-z]{64,88}$/;
const LATENCY_SAMPLES = 4_096;
const [ORPHAN_MINTS, ORPHAN_TXS] = [1_024, 8]; // trades seen before their create: bounded FIFO by mint, txs per mint
const LOST_MINTS = 8_192; // tombstones of untracked mints (lost trade or evicted market), pruned once no create could replay them
/** Trades among decoded events (a zero-quantity trade moves nothing and is never carried). */
const tradeCount = (events) => events.reduce((k, { name, fields: f }) =>
  k + ((name === 'TradeEvent' && f.token_amount !== 0n) || (name === 'PostCompleteBuyEvent' && f.base_out !== 0n) ? 1 : 0), 0);

const isSafeUint = (v) => Number.isSafeInteger(v) && v >= 0;

function boundedInt(value, name, min, max) {
  if (!Number.isSafeInteger(value) || value < min || value > max) throw new RangeError(`${name} must be an integer ${min}-${max}`);
  return value;
}

/** Strict env parsing for the source (documented in meme_jito_bot/env.example). Unset -> default; anything bad throws. */
export function pumpSourceConfigFromEnv(env = process.env) {
  assertDisarmed(env);
  const int = (name, fallback, min, max) => {
    const raw = env[name];
    if (raw === undefined || raw === '') return fallback;
    if (!/^\d{1,9}$/.test(raw)) throw new RangeError(`${name} must be an integer ${min}-${max}`);
    return boundedInt(Number(raw), name, min, max);
  };
  const commitment = env.MEME_JITO_PUMP_COMMITMENT || 'processed';
  if (!['processed', 'confirmed'].includes(commitment)) throw new RangeError('MEME_JITO_PUMP_COMMITMENT must be processed or confirmed');
  return {
    endpoint: env.MEME_JITO_PUMP_WS_URL || null,
    commitment,
    staleAfterMs: int('MEME_JITO_PUMP_STALE_MS', PUMP_SOURCE_DEFAULTS.staleAfterMs, 500, 60_000),
    maxSlotLag: int('MEME_JITO_PUMP_MAX_SLOT_LAG', PUMP_SOURCE_DEFAULTS.maxSlotLag, 1, 150),
  };
}

/** Bounded insertion-ordered set: the oldest key is evicted past `capacity`. */
class BoundedSet {
  constructor(capacity) {
    this.capacity = capacity;
    this.set = new Set();
    this.evicted = 0;
  }
  has(key) { return this.set.has(key); }
  add(key) {
    this.set.add(key);
    if (this.set.size > this.capacity) {
      this.set.delete(this.set.values().next().value);
      this.evicted++;
    }
  }
  get size() { return this.set.size; }
}

class Refusal extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

const pubkeyFields = (fields) => {
  const keys = [];
  for (const [name, value] of Object.entries(fields)) {
    if (typeof value === 'string' && /^(mint|user|creator|bonding_curve|pool|fee_recipient|token_program|quote_mint)$/.test(name)) keys.push(value);
  }
  for (const holder of fields.shareholders ?? []) keys.push(holder.address);
  return keys;
};

export class PumpCandidateSource {
  constructor({
    provider = 'relay',
    staleAfterMs = PUMP_SOURCE_DEFAULTS.staleAfterMs,
    maxSlotLag = PUMP_SOURCE_DEFAULTS.maxSlotLag,
    maxMarkets = PUMP_SOURCE_DEFAULTS.maxMarkets,
    maxEventsPerMarket = PUMP_SOURCE_DEFAULTS.maxEventsPerMarket,
    dedupCapacity = PUMP_SOURCE_DEFAULTS.dedupCapacity,
    nowFn = () => Date.now(),
    onFrame = null,
    env = process.env,
    programId = PUMP_PROGRAM_ID,
  } = {}) {
    assertDisarmed(env);
    if (!PROVIDERS.has(provider)) throw new RangeError('provider must be yellowstone, helius-laserstream or relay');
    this.provider = provider;
    this.staleAfterMs = boundedInt(staleAfterMs, 'staleAfterMs', 1, 600_000);
    this.maxSlotLag = boundedInt(maxSlotLag, 'maxSlotLag', 0, 10_000);
    this.maxMarkets = boundedInt(maxMarkets, 'maxMarkets', 1, 1_000_000);
    this.maxEventsPerMarket = boundedInt(maxEventsPerMarket, 'maxEventsPerMarket', 1, 4_096);
    this.programId = programId;
    this.nowFn = nowFn;
    this.onFrame = typeof onFrame === 'function' ? onFrame : null;
    this.seen = new BoundedSet(boundedInt(dedupCapacity, 'dedupCapacity', 16, 10_000_000));
    this.orphans = new Map(); // mint -> [{ note, receivedAtMs, events }] delivered before the mint's create
    this.lostBefore = new Map(); // mint -> { trades, slot }: untracked mints the source delivered for (see #tombstone)
    this.lostFloor = -1; // a tombstone evicted while live: every create at or before this slot opens with a gap
    this.chainWaiters = new Set();
    this.markets = new Map(); // mint -> market (insertion order = LRU order)
    this.headSlot = 0;
    this.clock = { slot: 0, ms: 0, index: -1 };
    this.latencyUs = new Float64Array(LATENCY_SAMPLES);
    this.latencyCount = 0;
    this.stats = {
      notifications: 0, txAccepted: 0, txWithoutPumpEvents: 0, framesEmitted: 0, onFrameErrors: 0, untrackedEvents: 0,
      zeroQuantityTrades: 0, marketsEvicted: 0, orphansReplayed: 0, lostTrades: 0, eventsDecoded: {}, refused: {},
    };
  }

  /** Chain head from slot notifications (one clock domain: slots). */
  onSlot(slot) {
    if (!isSafeUint(slot) || slot <= this.headSlot) return;
    this.headSlot = slot;
    if (this.chainWaiters.size) this.#wake(); // a slot can make a waiting chain unclosable: answer it now
  }

  /** One logsSubscribe notification `{ signature, slot, err, logs, receivedAtMs }`. Returns `{ ok, reason?, frames }`. */
  ingestLogs(note) {
    return this.#ingest(note, () => extractPumpEventsFromLogs(note.logs, { programId: this.programId }).events);
  }

  /** One transaction-shaped update (getTransaction json / gRPC): events from the emit_cpi inner instructions. */
  ingestTransaction(tx, { receivedAtMs } = {}) {
    const note = { signature: tx?.transaction?.signatures?.[0], slot: tx?.slot, err: tx?.meta?.err ?? null, receivedAtMs };
    return this.#ingest(note, () => extractPumpEventsFromInnerInstructions(tx, { programId: this.programId }).events);
  }

  #refuse(code) {
    this.stats.refused[code] = (this.stats.refused[code] ?? 0) + 1;
    return { ok: false, reason: code, frames: [] };
  }

  #ingest(note, extract) {
    this.stats.notifications++;
    if (!note || typeof note !== 'object' || typeof note.signature !== 'string' || !SIGNATURE_RE.test(note.signature) ||
        !isSafeUint(note.slot)) return this.#refuse('MALFORMED_NOTIFICATION');
    const receivedAtMs = note.receivedAtMs ?? this.nowFn();
    if (!isSafeUint(receivedAtMs)) return this.#refuse('MALFORMED_NOTIFICATION');
    if (note.err !== null && note.err !== undefined) return this.#refuse('FAILED_TX');
    if (this.seen.has(note.signature)) return this.#refuse('DUPLICATE');
    this.seen.add(note.signature);
    this.onSlot(note.slot);
    if (this.headSlot - note.slot > this.maxSlotLag) return this.#refuse('STALE_SLOT');
    const started = process.hrtime.bigint();
    let events;
    try {
      events = extract();
    } catch (error) {
      return this.#refuse(error instanceof PumpDecodeError ? error.code : 'MALFORMED_EVENT');
    }
    const elapsedUs = Number(process.hrtime.bigint() - started) / 1_000;
    if (!events.length) {
      this.stats.txWithoutPumpEvents++;
      return { ok: true, frames: [] };
    }
    for (let i = 0; i < events.length; i++) this.#recordLatency(elapsedUs / events.length);
    let plan;
    try {
      plan = this.#plan(events, note, receivedAtMs);
    } catch (error) {
      const byMint = new Map(); // a received trade refused here is lost to its mint's history, never silently
      for (const e of events) {
        if (e.name !== 'CreateEvent' && typeof e.fields?.mint === 'string') byMint.set(e.fields.mint, (byMint.get(e.fields.mint) ?? 0) + tradeCount([e]));
      }
      for (const [mint, trades] of byMint) this.#lost(mint, trades, note.slot);
      return this.#refuse(error instanceof Refusal ? error.code : 'INTERNAL_ERROR'); // never thrown into the socket listener
    }
    this.stats.txAccepted++;
    for (const event of events) this.stats.eventsDecoded[event.name] = (this.stats.eventsDecoded[event.name] ?? 0) + 1;
    return this.#commit(plan, note, receivedAtMs);
  }

  #recordLatency(us) {
    this.latencyUs[this.latencyCount % LATENCY_SAMPLES] = us;
    this.latencyCount++;
  }

  /** Validates every event of the tx and builds the changes WITHOUT touching state (all-or-nothing per transaction). */
  #plan(events, note, receivedAtMs) {
    const created = new Map();
    const changes = this.#planEvents(events, note, receivedAtMs, created);
    for (const mint of created.keys()) { // trades delivered before this create (later on chain): replayed after it
      for (const orphan of this.orphans.get(mint) ?? []) {
        let replay = null; // null: lost (before this create on-chain, or refused), and the history says so
        if (orphan.note.slot >= note.slot) {
          try {
            replay = this.#planEvents(orphan.events, orphan.note, orphan.receivedAtMs, created).map((c) => ({ ...c, replayed: true }));
          } catch (error) {
            this.stats.refused[error.code ?? 'INTERNAL_ERROR'] = (this.stats.refused[error.code ?? 'INTERNAL_ERROR'] ?? 0) + 1; // that tx alone
          }
        }
        changes.push(...(replay ?? [{ mint, lost: tradeCount(orphan.events) }]));
      }
    }
    return changes;
  }

  #planEvents(events, note, receivedAtMs, created) {
    const sig20 = note.signature.slice(0, 20);
    const changes = [];
    for (const event of events) {
      const { name, fields } = event;
      for (const key of pubkeyFields(fields)) {
        if (key === DRIFT_PROGRAM_ID || isBlockedProtocol(key)) throw new Refusal('BLOCKED_PROTOCOL_DRIFT');
      }
      if (fields.quote_mint !== undefined && fields.quote_mint !== DEFAULT_PUBKEY && fields.quote_mint !== WSOL_MINT) {
        throw new Refusal('NON_SOL_QUOTE');
      }
      const seconds = fields.timestamp;
      if (typeof seconds !== 'bigint' || seconds <= 0n || seconds > 9_000_000_000_000n / 1000n) throw new Refusal('MALFORMED_EVENT');
      const atMs = Number(seconds) * 1000;
      if (atMs > receivedAtMs) throw new Refusal('CLOCK_AHEAD');
      if (receivedAtMs - atMs > this.staleAfterMs) throw new Refusal('STALE_AGE');
      const ref = `pf:${note.slot}:${sig20}:${event.index}`;
      const at = { slot: note.slot, ms: atMs, index: event.index };
      const seen = { slot: note.slot, ms: receivedAtMs, index: event.index };
      const mint = fields.mint;
      if (name === 'CreateEvent') {
        if (this.markets.has(mint) || created.has(mint)) throw new Refusal('DUPLICATE_LAUNCH');
        if (fields.token_total_supply < 1n || fields.virtual_token_reserves < 1n) throw new Refusal('MALFORMED_EVENT');
        const launch = {
          kind: 'launch', ref, at, seen, chain: 'solana', venue: 'pump.fun', asset: mint, deployer: fields.user,
          creator: fields.creator, supply: fields.token_total_supply.toString(), metadataBps: '0',
          bondingCurve: fields.bonding_curve, ...(fields.token_program ? { tokenProgram: fields.token_program } : {}),
        };
        const liquidity = this.#liquidity(`${ref}:liq`, at, seen, fields.virtual_sol_reserves, fields.virtual_token_reserves,
          0n, fields.token_total_supply);
        created.set(mint, { launch, supply: fields.token_total_supply });
        const curveStep = {
          slot: note.slot, root: curveStateKey({
            virtualSolReserves: fields.virtual_sol_reserves, virtualTokenReserves: fields.virtual_token_reserves,
            realSolReserves: 0n, realTokenReserves: fields.real_token_reserves,
          }),
        };
        changes.push({ mint, create: launch, liquidity, curveStep, trigger: 'create' });
        continue;
      }
      const market = this.markets.get(mint) ?? created.get(mint);
      if (!market) {
        changes.push({ mint, untracked: true, orphan: event });
        continue;
      }
      if (atMs < market.launch.at.ms || note.slot < market.launch.at.slot) throw new Refusal('INCONSISTENT_EVENT');
      if (name === 'TradeEvent') {
        if (fields.token_amount === 0n) {
          changes.push({ mint, zeroTrade: true });
          continue;
        }
        if (fields.token_amount > market.supply || fields.virtual_token_reserves < 1n) throw new Refusal('INCONSISTENT_EVENT');
        const trade = fields.is_buy
          ? { kind: 'buy', ref, at, seen, buyer: fields.user, quantity: fields.token_amount.toString(), lamports: fields.sol_amount.toString() }
          : { kind: 'sell', ref, at, seen, seller: fields.user, quantity: fields.token_amount.toString(), lamports: fields.sol_amount.toString() };
        const liquidity = this.#liquidity(`${ref}:liq`, at, seen, fields.virtual_sol_reserves, fields.virtual_token_reserves,
          fields.real_sol_reserves, market.supply);
        // exact pump curve arithmetic: a buy adds sol_amount and removes token_amount from both virtual and real reserves
        const [sol, tok] = fields.is_buy ? [fields.sol_amount, -fields.token_amount] : [-fields.sol_amount, fields.token_amount];
        const curveStep = {
          slot: note.slot,
          pre: curveStateKey({
            virtualSolReserves: fields.virtual_sol_reserves - sol, virtualTokenReserves: fields.virtual_token_reserves - tok,
            realSolReserves: fields.real_sol_reserves - sol, realTokenReserves: fields.real_token_reserves - tok,
          }),
          post: curveStateKey({
            virtualSolReserves: fields.virtual_sol_reserves, virtualTokenReserves: fields.virtual_token_reserves,
            realSolReserves: fields.real_sol_reserves, realTokenReserves: fields.real_token_reserves,
          }),
        };
        changes.push({ mint, trade, liquidity, curveStep, trigger: fields.is_buy ? 'buy' : 'sell' });
      } else if (name === 'PostCompleteBuyEvent') {
        if (fields.base_out === 0n) {
          changes.push({ mint, zeroTrade: true });
          continue;
        }
        if (fields.base_out > market.supply) throw new Refusal('INCONSISTENT_EVENT');
        const trade = { kind: 'buy', ref, at, seen, buyer: fields.user, quantity: fields.base_out.toString(), lamports: fields.quote_in.toString() };
        changes.push({ mint, trade, trigger: 'post_complete_buy' });
      } else if (name === 'CompleteEvent') {
        changes.push({ mint, complete: { ref, at, seen }, trigger: 'curve_complete' });
      } else {
        changes.push({
          mint, trigger: 'migration',
          migration: { kind: 'migration', ref, at, seen, pool: 'pumpswap', poolAddress: fields.pool },
        });
      }
    }
    return changes;
  }

  #liquidity(ref, at, seen, virtualSol, virtualToken, realSol, supply) {
    return { kind: 'liquidity', ref, at, seen, fdvLamports: (virtualSol * supply / virtualToken).toString(), realLamports: realSol.toString() };
  }

  #touch(mint, market) {
    this.markets.delete(mint);
    this.markets.set(mint, market);
    while (this.markets.size > this.maxMarkets) {
      const [old, gone] = this.markets.entries().next().value;
      this.markets.delete(old);
      this.stats.marketsEvicted++;
      this.#tombstone(old, gone.delivered, gone.lastSlot); // its count outlives the market (round 7)
    }
  }

  #nextDecision(receivedAtMs, minIndex) {
    const prev = this.clock;
    const ms = Math.max(receivedAtMs, prev.ms);
    const index = ms === prev.ms ? Math.max(prev.index + 1, minIndex) : minIndex;
    const slot = Math.max(prev.slot, this.headSlot);
    this.clock = { slot, ms, index };
    return { slot, ms, index };
  }

  #commit(changes, note, receivedAtMs) {
    const touched = new Map();
    const orphaned = new Map();
    for (const change of changes) {
      if (change.untracked) {
        this.stats.untrackedEvents++;
        if (change.orphan) orphaned.set(change.mint, [...(orphaned.get(change.mint) ?? []), change.orphan]);
        continue;
      }
      if (change.lost !== undefined) {
        this.#lost(change.mint, change.lost, note.slot);
        continue;
      }
      if (change.replayed && change.trade) this.stats.orphansReplayed++;
      if (change.zeroTrade) {
        this.stats.zeroQuantityTrades++;
        continue;
      }
      let market = this.markets.get(change.mint);
      if (change.create) {
        const lost = this.lostBefore.get(change.mint);
        market = {
          launch: change.create, supply: BigInt(change.create.supply), trades: [], liquidity: null, migration: null, completeRef: null,
          chain: { root: null, tip: null, tipSlot: 0, seq: 0, linked: new Map(), pending: [], broken: false }, overflow: false,
          posts: [], delivered: lost?.trades ?? 0, gap: Boolean(lost) || change.create.at.slot <= this.lostFloor, lastSlot: 0,
        };
        this.orphans.delete(change.mint);
        this.lostBefore.delete(change.mint);
      } else if (!market) {
        this.stats.untrackedEvents++; // evicted by a create earlier in this same tx (only with a tiny maxMarkets)
        this.#lost(change.mint, change.trade ? 1 : 0, note.slot); // onto its tombstone, never silently
        continue;
      }
      if (change.trade) { // never truncated: past the cap the market's frames carry historyOverflow and cannot complete
        market.delivered++; // every trade this market has received, for the enricher's freshness gate
        if (market.trades.length < this.maxEventsPerMarket) {
          market.trades.push(change.trade);
          market.posts.push([change.trade.ref, change.curveStep?.post ?? null]); // the reserves the trade's own event left
        } else market.overflow = true;
      }
      if (change.liquidity) market.liquidity = change.liquidity;
      if (change.curveStep) this.#chain(market.chain, change.curveStep);
      if (change.complete) market.completeRef = change.complete.ref;
      if (change.migration) market.migration = change.migration;
      market.lastSlot = Math.max(market.lastSlot, note.slot, change.trade?.at.slot ?? 0);
      this.#touch(change.mint, market);
      const entry = touched.get(change.mint) ?? { market, triggers: [], maxIndex: 0, newEvents: [] };
      entry.triggers.push(change.trigger);
      for (const item of [change.create, change.trade, change.liquidity, change.migration]) {
        if (item) {
          entry.newEvents.push(item);
          entry.maxIndex = Math.max(entry.maxIndex, item.at.index);
        }
      }
      touched.set(change.mint, entry);
    }
    for (const [mint, events] of orphaned) {
      const list = this.orphans.get(mint) ?? [];
      if (this.markets.has(mint) || list.length >= ORPHAN_TXS) { // before its create in this tx, or over the per-mint cap
        this.#lost(mint, tradeCount(events), note.slot);
        continue;
      }
      list.push({ note: { signature: note.signature, slot: note.slot }, receivedAtMs, events });
      this.orphans.delete(mint);
      this.orphans.set(mint, list);
      if (this.orphans.size > ORPHAN_MINTS) {
        const [old, txs] = this.orphans.entries().next().value;
        this.orphans.delete(old);
        this.#lost(old, txs.reduce((k, o) => k + tradeCount(o.events), 0), Math.max(...txs.map((o) => o.note.slot)));
      }
    }
    if (this.chainWaiters.size) this.#wake();
    const frames = [];
    for (const [, { market, triggers, maxIndex, newEvents }] of touched) {
      const frame = this.#frame(market, triggers, note, receivedAtMs, maxIndex);
      try {
        // Self-check with the bot's own normalizer: a frame the runner would quarantine (and latch the market for) is
        // refused here instead. Only the observations new in this tx are checked; older ones passed when they arrived.
        for (const item of newEvents) normalizeEventFrame({ provider: this.provider, event: item });
        normalizeEventFrame({ provider: this.provider, event: frame.launch });
      } catch {
        this.#refuse('FRAME_SELF_CHECK');
        continue;
      }
      frames.push(frame);
      this.stats.framesEmitted++;
      if (this.onFrame) {
        try {
          this.onFrame(frame);
        } catch {
          this.stats.onFrameErrors++;
        }
      }
    }
    return { ok: true, frames };
  }

  #frame(market, triggers, note, receivedAtMs, maxIndex) {
    const decision = this.#nextDecision(receivedAtMs, maxIndex);
    const events = market.liquidity ? [...market.trades, market.liquidity] : [...market.trades];
    return {
      provider: this.provider,
      launch: market.launch,
      decision,
      events,
      complete: false,
      ...(market.migration ? { migration: market.migration } : {}),
      candidateSource: {
        schema: PUMP_CANDIDATE_SCHEMA, programId: this.programId, idl: PUMP_IDL_TAG, triggers, slot: note.slot,
        slotLag: this.headSlot - note.slot, launchAgeMs: receivedAtMs - market.launch.at.ms,
        curveComplete: market.completeRef !== null || market.migration !== null,
        curveTip: this.#closed(market.chain) ? { state: market.chain.tip, seq: market.chain.seq, slot: market.chain.tipSlot } : null,
        curveRoot: market.chain.root, curvePosts: [...market.posts], historyOverflow: market.overflow, historyGap: market.gap,
      },
    };
  }

  /** Links a create (root) or trade transition into the market's reserve chain (bounded; an unlinkable step stays pending). */
  #chain(chain, step) {
    const cap = Math.max(16, this.maxEventsPerMarket);
    if (step.root) {
      Object.assign(chain, { root: step.root, tip: step.root, tipSlot: step.slot, seq: 1 });
      chain.linked.set(step.root, 1);
    } else if (chain.pending.push(step) > cap) {
      chain.pending.shift();
      chain.broken = true; // that step can never link: no later trade list of this market is a linked prefix
    }
    for (;;) {
      let next = -1;
      chain.pending.forEach((p, i) => {
        if (chain.tip !== null && p.pre === chain.tip && p.slot >= chain.tipSlot && (next < 0 || p.slot < chain.pending[next].slot)) next = i;
      });
      if (next < 0) return;
      const [p] = chain.pending.splice(next, 1);
      Object.assign(chain, { tip: p.post, tipSlot: p.slot, seq: chain.seq + 1 });
      chain.linked.delete(p.post);
      chain.linked.set(p.post, chain.seq); // linked state -> its position on the chain
      if (chain.linked.size > cap) chain.linked.delete(chain.linked.keys().next().value);
    }
  }

  /**
   * Resolves true once `state` (curveStateKey) is on the mint's reserve chain: every transition from the create to it was
   * delivered. Waits up to `waitMs` for a late notification; false at once for an untracked mint or a chain with a step
   * older than maxSlotLag that never linked (its missing predecessor would now be refused STALE_SLOT, so it can never close).
   */
  whenChained(mint, state, waitMs = 0) {
    const chain = this.markets.get(mint)?.chain;
    if (!chain) return Promise.resolve(false);
    if (chain.linked.has(state)) return Promise.resolve(true);
    if (!(waitMs > 0) || this.#unclosable(chain)) return Promise.resolve(false);
    return new Promise((resolve) => {
      const waiter = {
        mint, state,
        done: (ok) => { clearTimeout(waiter.timer); this.chainWaiters.delete(waiter); resolve(ok); },
      };
      waiter.timer = setTimeout(() => waiter.done(false), waitMs);
      this.chainWaiters.add(waiter);
    });
  }

  /** True when `state` is linked strictly before chain position `seq` (a frame's tip): a read that lags that frame. */
  isBehind(mint, state, seq) {
    const at = this.markets.get(mint)?.chain.linked.get(state);
    return at !== undefined && at < seq;
  }

  /** A frame rebuilt now at the market's NEWEST tip (every delivered trade linked), or null while a trade is unlinked. */
  frameNow(mint) {
    const market = this.markets.get(mint);
    if (!market || !this.#closed(market.chain)) return null;
    return this.#frame(market, ['evidence_tip'], { slot: market.chain.tipSlot }, this.clock.ms, 0);
  }

  /** How many trades the source has received for `mint` (undefined once untracked): a frame carrying fewer is not current. */
  tradesDelivered(mint) {
    return this.markets.get(mint)?.delivered;
  }

  /**
   * Round 6: a delivered trade (or any event) for `mint` that the source cannot carry: over a bounded buffer, evicted,
   * before its create, or refused. It counts as delivered, and the mint's history is incomplete for good (historyGap:
   * frameAlignment refuses STREAM_HISTORY_DROPPED). Untracked: onto the mint's tombstone.
   */
  #lost(mint, trades, slot) {
    this.stats.lostTrades += trades;
    const market = this.markets.get(mint);
    if (market) {
      market.delivered += trades;
      market.gap = true;
      return;
    }
    this.#tombstone(mint, trades, slot);
  }

  /**
   * Round 7: the completeness record of a mint the source no longer tracks (a trade lost before its create, or its
   * evicted market with every trade it counted). A create for it opens gap-marked with that count. Kept while a create
   * could still arrive (a create is at or before the mint's slot here, so past slot + maxSlotLag it is STALE_SLOT);
   * evicting a live one past LOST_MINTS raises lostFloor, so every create at or before its slot opens with a gap.
   */
  #tombstone(mint, trades, slot) {
    const prev = this.lostBefore.get(mint);
    this.lostBefore.delete(mint);
    this.lostBefore.set(mint, { trades: (prev?.trades ?? 0) + trades, slot: Math.max(prev?.slot ?? 0, slot) });
    for (const [old, t] of this.lostBefore) {
      const live = t.slot + this.maxSlotLag >= this.headSlot;
      if (live && this.lostBefore.size <= LOST_MINTS) break;
      this.lostBefore.delete(old);
      if (live) this.lostFloor = Math.max(this.lostFloor, t.slot);
    }
  }

  #closed = (chain) => chain.tip !== null && !chain.pending.length && !chain.broken;
  #unclosable = (chain) => chain.broken || chain.pending.some((p) => p.slot + this.maxSlotLag < this.headSlot);

  #wake() {
    for (const waiter of this.chainWaiters) {
      const chain = this.markets.get(waiter.mint)?.chain;
      if (chain?.linked.has(waiter.state)) waiter.done(true);
      else if (!chain || this.#unclosable(chain)) waiter.done(false);
    }
  }

  /** Per-event decode time over the last 4096 decoded events, in microseconds. */
  latency() {
    const n = Math.min(this.latencyCount, LATENCY_SAMPLES);
    if (!n) return { samples: 0, p50Us: null, p99Us: null, maxUs: null };
    const sorted = Array.from(this.latencyUs.subarray(0, n)).sort((a, b) => a - b);
    const pick = (q) => sorted[Math.min(n - 1, Math.floor(q * n))];
    return { samples: n, p50Us: pick(0.5), p99Us: pick(0.99), maxUs: sorted[n - 1] };
  }

  getStats() {
    return {
      ...this.stats, eventsDecoded: { ...this.stats.eventsDecoded }, refused: { ...this.stats.refused },
      headSlot: this.headSlot, marketsTracked: this.markets.size, dedupSize: this.seen.size, dedupEvicted: this.seen.evicted,
      lostTombstones: this.lostBefore.size, lostFloor: this.lostFloor,
      latency: this.latency(), liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    };
  }
}

// ---------------------------------------------------------------------------------------------------------------------
// Keyless read-only PubSub transport: logsSubscribe(mentions: [pump]) + slotSubscribe, reconnect with backoff.
// ---------------------------------------------------------------------------------------------------------------------
export const PUMP_WS_METHODS = Object.freeze(new Set(['logsSubscribe', 'slotSubscribe']));

export function validatePumpWsEndpoint(endpoint) {
  let url;
  try {
    url = new URL(String(endpoint));
  } catch {
    throw new TypeError('pump WS endpoint must be a wss:// URL');
  }
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if (!(url.protocol === 'wss:' || (url.protocol === 'ws:' && loopback)) || url.username || url.password || url.hash) {
    throw new TypeError('pump WS endpoint must be wss:// (or loopback ws://) without credentials in the authority: ' + redactUrl(url.href));
  }
  return url;
}

export function createPumpLogsWsClient({
  endpoint,
  xToken = null,
  commitment = 'processed',
  programId = PUMP_PROGRAM_ID,
  WebSocketImpl = globalThis.WebSocket,
  reconnectBaseMs = 250,
  reconnectMaxMs = 10_000,
  idleTimeoutMs = 30_000,
  maxMessageBytes = 1_048_576,
  nowFn = () => Date.now(),
  random = Math.random,
  onLogs,
  onSlot = () => {},
  onStatus = () => {},
  env = process.env,
} = {}) {
  assertDisarmed(env);
  const url = validatePumpWsEndpoint(endpoint);
  if (!['processed', 'confirmed'].includes(commitment)) throw new RangeError('commitment must be processed or confirmed');
  if (typeof WebSocketImpl !== 'function') throw new TypeError('a WebSocket implementation is required (Node 22 global WebSocket)');
  if (typeof onLogs !== 'function') throw new TypeError('onLogs handler required');
  const safeEndpoint = redactUrl(url.href);
  const stats = {
    connects: 0, reconnects: 0, gaps: 0, messages: 0, malformed: 0, oversized: 0, subscribeErrors: 0, idleResets: 0, handlerErrors: 0,
  };
  const deliver = (fn, ...args) => {
    try { fn(...args); } catch { stats.handlerErrors++; } // a consumer fault never escapes into the socket listener
  };
  let socket = null;
  let stopped = true;
  let attempt = 0;
  let retryTimer = null;
  let idleTimer = null;
  let reqId = 0;
  let lastMessageMs = 0;
  let openedAtMs = 0;
  let everConnected = false;
  const pending = new Map();
  const subscriptions = new Map();

  const send = (ws, method, params) => {
    if (!PUMP_WS_METHODS.has(method)) throw new Error('pump WS method outside the read-only allowlist');
    const id = ++reqId;
    pending.set(id, method);
    ws.send(JSON.stringify({ jsonrpc: '2.0', id, method, params }));
  };

  const status = (event, detail = {}) => {
    try { onStatus({ event, endpoint: safeEndpoint, ...detail }); } catch { /* status observers never break the stream */ }
  };

  const handle = (raw) => {
    let text;
    if (typeof raw === 'string') text = raw;
    else if (raw instanceof ArrayBuffer) text = Buffer.from(raw).toString('utf8');
    else if (ArrayBuffer.isView(raw)) text = Buffer.from(raw.buffer, raw.byteOffset, raw.byteLength).toString('utf8');
    else { stats.malformed++; return; }
    if (text.length > maxMessageBytes) { stats.oversized++; return; }
    let msg;
    try { msg = JSON.parse(text); } catch { stats.malformed++; return; }
    stats.messages++;
    lastMessageMs = nowFn();
    if (msg && msg.id !== undefined && pending.has(msg.id)) {
      const method = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error || !Number.isSafeInteger(msg.result)) {
        stats.subscribeErrors++;
        status('subscribe_refused', { method, error: scrubSecrets(String(msg.error?.message ?? 'no subscription id')).slice(0, 120) });
        // Review F-1: a half-subscribed socket (slots flowing, logs refused) would look live forever while deaf to
        // pump.fun. Drop it and resubscribe both through the capped backoff (attempt only resets on live notifications).
        const ws = socket;
        try { ws?.close(); } catch { /* closing */ }
        if (ws) onClosed(ws);
      } else subscriptions.set(msg.result, method);
      return;
    }
    const params = msg?.params;
    const kind = params ? subscriptions.get(params.subscription) : null;
    if (!kind) { stats.malformed++; return; }
    if (msg.method === 'slotNotification' && kind === 'slotSubscribe') {
      const slot = params.result?.slot;
      if (Number.isSafeInteger(slot) && slot >= 0) {
        attempt = 0; // a live stream: the next disconnect starts from the base backoff again
        deliver(onSlot, slot, lastMessageMs);
      } else stats.malformed++;
      return;
    }
    if (msg.method === 'logsNotification' && kind === 'logsSubscribe') {
      const value = params.result?.value;
      const slot = params.result?.context?.slot;
      if (!value || typeof value !== 'object' || !Array.isArray(value.logs)) { stats.malformed++; return; }
      attempt = 0;
      deliver(onLogs, { signature: value.signature, slot, err: value.err ?? null, logs: value.logs, receivedAtMs: lastMessageMs });
      return;
    }
    stats.malformed++;
  };

  const clearTimers = () => {
    if (retryTimer) clearTimeout(retryTimer);
    if (idleTimer) clearInterval(idleTimer);
    retryTimer = null;
    idleTimer = null;
  };

  const scheduleReconnect = () => {
    if (stopped || retryTimer) return;
    const backoff = Math.min(reconnectMaxMs, reconnectBaseMs * 2 ** Math.min(attempt, 16));
    const delay = Math.max(1, Math.round(backoff * (0.5 + random() / 2)));
    attempt++;
    stats.reconnects++;
    status('reconnect_scheduled', { delayMs: delay, attempt });
    retryTimer = setTimeout(() => {
      retryTimer = null;
      open();
    }, delay);
    retryTimer.unref?.();
  };

  const onClosed = (ws) => {
    if (socket !== ws) return;
    socket = null;
    pending.clear();
    subscriptions.clear();
    if (idleTimer) clearInterval(idleTimer);
    idleTimer = null;
    if (everConnected) stats.gaps++; // logsSubscribe never replays: events while disconnected are lost, not back-filled
    status('disconnected');
    scheduleReconnect();
  };

  function open() {
    if (stopped) return;
    let ws;
    try {
      ws = xToken ? new WebSocketImpl(url.href, { headers: { 'x-token': xToken } }) : new WebSocketImpl(url.href);
    } catch (error) {
      status('connect_failed', { error: scrubSecrets(String(error?.message ?? error)).slice(0, 120) });
      scheduleReconnect();
      return;
    }
    socket = ws;
    ws.binaryType = 'arraybuffer';
    ws.addEventListener('open', () => {
      if (socket !== ws) return;
      stats.connects++;
      everConnected = true;
      lastMessageMs = nowFn();
      openedAtMs = lastMessageMs;
      try {
        send(ws, 'logsSubscribe', [{ mentions: [programId] }, { commitment }]);
        send(ws, 'slotSubscribe', []);
      } catch {
        try { ws.close(); } catch { /* closing */ }
        return;
      }
      status('connected');
      idleTimer = setInterval(() => {
        const now = nowFn();
        // idle, or a subscribe request never acknowledged (review F-1: the sibling stream's traffic must not hide it)
        if (socket === ws && (now - lastMessageMs > idleTimeoutMs || (pending.size > 0 && now - openedAtMs > idleTimeoutMs))) {
          stats.idleResets++;
          try { ws.close(); } catch { /* closing */ }
          onClosed(ws);
        }
      }, Math.max(250, Math.min(idleTimeoutMs, 5_000)));
      idleTimer.unref?.();
    });
    ws.addEventListener('message', (event) => {
      if (socket === ws) handle(event.data);
    });
    ws.addEventListener('error', () => status('socket_error'));
    ws.addEventListener('close', () => onClosed(ws));
  }

  return {
    safeEndpoint,
    start() {
      if (!stopped) return;
      stopped = false;
      open();
    },
    stop() {
      stopped = true;
      clearTimers();
      const ws = socket;
      socket = null;
      try { ws?.close(); } catch { /* best effort */ }
    },
    getStats() {
      return { ...stats, connected: socket !== null && subscriptions.size === 2 && pending.size === 0, safeEndpoint };
    },
  };
}

/**
 * A `streamFactory` for the relay's `createYellowstoneStreamTransport({ streamFactory })`. The relay calls it with
 * `{ endpoint, xToken, provider, onData, onError }`; frames go out as `onData({ memeFrame })` and chain slots as
 * `onData({ slot })`, so the relay validates, journals and fans out every frame with no relay change.
 * Evidence: `rpc` (a read-only transport with `providerCount` / `callProvider`) defaults to a `ReadOnlyRpc` over
 * MEME_JITO_RPC_URLS; when set, every frame goes through `PumpEvidenceEnricher` first (same commitment as the logs
 * stream), and start refuses EVIDENCE_NEEDS_TWO_RPC_HOSTS unless it spans >= 2 distinct providers (registrable domains).
 * `rpc: null` or no URLs -> frames go out unenriched and the shield refuses them as before.
 */
export function createPumpRelayStreamFactory({ sourceOptions = {}, clientOptions = {}, rpc, enricherOptions = {}, env = process.env } = {}) {
  assertDisarmed(env);
  const urls = env.MEME_JITO_RPC_URLS?.split(',').map((value) => value.trim()).filter(Boolean) ?? [];
  const transport = rpc !== undefined ? rpc : urls.length ? new ReadOnlyRpc(urls, { env }) : null;
  if (transport && !(transport.providerCount >= 2)) throw new EvidenceRefusal('EVIDENCE_NEEDS_TWO_RPC_HOSTS');
  return async ({ endpoint, xToken = null, provider = 'relay', onData, onError } = {}) => {
    if (typeof onData !== 'function') throw new TypeError('streamFactory needs onData');
    const emit = (frame) => onData({ memeFrame: frame });
    let source = null;
    const enricher = transport ? new PumpEvidenceEnricher({
      commitment: clientOptions.commitment ?? (env.MEME_JITO_PUMP_COMMITMENT || 'processed'), ...enricherOptions,
      rpc: transport, env, onFrame: emit, headSlotFn: () => source?.headSlot ?? 0,
      streamChain: {
        whenChained: (mint, state, ms) => (source ? source.whenChained(mint, state, ms) : Promise.resolve(false)),
        isBehind: (mint, state, seq) => Boolean(source?.isBehind(mint, state, seq)),
        frameNow: (mint) => source?.frameNow(mint) ?? null,
        tradesDelivered: (mint) => source?.tradesDelivered(mint),
      },
    }) : null;
    source = new PumpCandidateSource({
      ...sourceOptions, env, provider: PROVIDERS.has(provider) ? provider : 'relay',
      onFrame: enricher ? (frame) => enricher.submit(frame) : emit,
    });
    const client = createPumpLogsWsClient({
      ...clientOptions, env, endpoint, xToken,
      onLogs: (note) => source.ingestLogs(note),
      onSlot: (slot, receivedAtMs) => {
        source.onSlot(slot);
        onData({ slot, receivedAtMs });
      },
      onStatus: (status) => {
        if (status.event === 'subscribe_refused' || status.event === 'connect_failed') onError?.(new Error(`pump source ${status.event}`));
      },
    });
    client.start();
    return {
      source,
      client,
      enricher,
      close() {
        client.stop();
      },
      getStats() {
        return { source: source.getStats(), transport: client.getStats(), enricher: enricher ? enricher.getStats() : 'off' };
      },
    };
  };
}
