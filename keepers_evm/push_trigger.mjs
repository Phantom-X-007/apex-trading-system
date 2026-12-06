/**
 * W68 push-trigger supervisor (Lane B, shared by the Stage 1 MEV bots).
 *
 * Detection, not compute, dominates time-to-cycle: a 3,000 ms poll waits ~1,500 ms on average before a scan even
 * starts. Every bot already has a push source (EVM `eth_subscribe("newHeads")`, Pyth Hermes, Sui checkpoints, the
 * Solana relay's loopback event bus). This module is the safety layer that lets a runner use that push source as its
 * DEFAULT trigger, with HTTP polling kept only as the fallback:
 *
 *   createPushHeadGate      one gate per stream (chain). Pure state machine, no I/O of its own.
 *     offer(head)           sync, called from the stream callback. Drops duplicates / regressions (multi-endpoint fan-in),
 *                           drops heads older than the bot's freshness bound (`maxHeadAgeMs`), dated in the future, or
 *                           (with a freshness bound set) carrying no timestamp at all, BEFORE the head touches the
 *                           sequence watermark (a rejected head never poisons it), then stores the head in a ONE-slot
 *                           latest-wins buffer (a burst never queues stale heads). A sequence jump in the STREAM (missed
 *                           block / checkpoint / bus seq) is recorded as a gap and arms a catch-up; a same-height head with
 *                           a different 32-byte hash (reorg / second provider on the canonical fork) is admitted and also
 *                           arms a catch-up, so a canonical head can clear a catch-up that a fork head left pending.
 *     take()                async, called at cycle start. Returns the latest pending head, or null. A head that owes a
 *                           catch-up (its own gap / same-height hash / reset, or a parent that was never verified) first
 *                           runs the gate's `catchUp` (a pinned read AT that head, e.g. eth_getBlockByNumber + hash match);
 *                           a failed catch-up admits nothing, marks the head failed (later lower heads are judged against
 *                           the last ADMITTED head again) and keeps the gate unhealthy (poll fallback on) until a later
 *                           head is admitted; a refused competing hash at an already-admitted height leaves the stream
 *                           healthy. A head landing during a catch-up read gets its own round (bounded, MAX_TAKE_ROUNDS);
 *                           a head verified on the way is returned if the newer one is refused. Streams without a pinned
 *                           read admit the head and let the cycle's own full re-read be the catch-up.
 *   Watermarks: only an ADMITTED head commits the gate's watermark (`lastAdmittedSeq`); see the state notes below.
 *     healthy()             a fresh head arrived within `staleAfterMs` (default 3 x the nominal block time, >= 1 s) and
 *                           no catch-up is outstanding. Unhealthy => the runner's poll timer runs cycles again.
 *   createPushTriggerSet    the per-runner view: `pollNeeded()` (true unless every scanned chain has a healthy push
 *                           stream) and `health()` (the `pushTrigger` block embedded in keeper_status.json via the
 *                           shared SoakMetrics snapshot).
 *   pinnedEvmBlockRead      the EVM catch-up read: eth_getBlockByNumber(<head>, false) on the bot's own read-only
 *                           HTTP RPC list, hash-matched against the pushed head's REQUIRED 32-byte hash (a reorg /
 *                           divergent provider fails) and age-checked on the RPC block's own timestamp.
 *   (the Solana relay's loopback event-bus reader lives in loopback_bus_trigger.mjs: no socket module is loaded here)
 *
 * Observation / trigger only: nothing here signs, sends, reads keys or arming flags, or changes a freshness rule. Every
 * candidate a triggered cycle produces still passes the bot's own freshness gates; the head gate only refuses to START a
 * cycle from a head those rules would already reject.
 */
export const PUSH_TRIGGER_SCHEMA = "apex.push_trigger.v1";
export const DEFAULT_STALE_MULTIPLE = 3;
export const MIN_STALE_AFTER_MS = 1_000;
/** Block / checkpoint timestamps have 1 s resolution and PC clocks drift: a head up to this far ahead is accepted. */
export const MAX_HEAD_AHEAD_MS = 3_000;
/** take() verifies at most this many successive pending heads (newer heads landing during catch-up reads) per call. */
export const MAX_TAKE_ROUNDS = 4;

const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
export const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

function toSeq(v) {
  try {
    if (typeof v === "bigint") return v >= 0n ? v : null;
    if (typeof v === "number") return Number.isSafeInteger(v) && v >= 0 ? BigInt(v) : null;
    if (typeof v === "string" && /^(0|[1-9]\d{0,30})$/.test(v)) return BigInt(v);
    if (typeof v === "string" && HEX_QTY_RE.test(v)) return BigInt(v);
  } catch {
    // fall through
  }
  return null;
}

function toMs(v) {
  if (v === null || v === undefined) return null;
  const n = typeof v === "bigint" ? Number(v) : Number(v);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : null;
}

function safeNow(now) {
  try {
    const v = Number(now());
    return Number.isFinite(v) ? Math.floor(v) : 0;
  } catch {
    return 0;
  }
}

export function reasonOf(err, fallback = "CATCH_UP_ERROR") {
  const code = err && typeof err === "object" ? err.code ?? err.name : null;
  return typeof code === "string" && /^[A-Za-z0-9_.:-]{1,48}$/.test(code) ? code : fallback;
}

/**
 * One push stream's admission gate. `head` = { seq, timestampMs?, hash?, ...extra }; `seq` is the block number,
 * checkpoint sequence or bus sequence. A gate with `gapDetection: false` (sequence-less streams such as Pyth Hermes
 * price frames) only tracks liveness and latest-wins.
 */
export function createPushHeadGate({
  label = "stream",
  unit = "block",
  expectedIntervalMs = 1_000,
  staleMultiple = DEFAULT_STALE_MULTIPLE,
  staleAfterMs = null,
  maxHeadAgeMs = null,
  gapDetection = true,
  catchUp = null,
  // Round 3: with a pinned read, also verify the stream's FIRST head (no admitted head to be contiguous with yet).
  verifyFirstHead = false,
  now = Date.now,
} = {}) {
  const nominal = Number(expectedIntervalMs);
  if (!Number.isFinite(nominal) || nominal <= 0 || nominal > 600_000) throw new RangeError("expectedIntervalMs must be in (0, 600000]");
  const staleMs = staleAfterMs !== null && staleAfterMs !== undefined
    ? Math.floor(Number(staleAfterMs))
    : Math.max(MIN_STALE_AFTER_MS, Math.ceil(nominal * Number(staleMultiple)));
  if (!Number.isSafeInteger(staleMs) || staleMs <= 0) throw new RangeError("staleAfterMs must be a positive integer");
  const maxAge = maxHeadAgeMs === null || maxHeadAgeMs === undefined ? null : Math.floor(Number(maxHeadAgeMs));
  if (maxAge !== null && (!Number.isSafeInteger(maxAge) || maxAge <= 0)) throw new RangeError("maxHeadAgeMs must be a positive integer");
  if (catchUp !== null && typeof catchUp !== "function") throw new TypeError("catchUp must be a function");

  let autoSeq = 0n;
  // Watermarks (round 3): `adm` is the last ADMITTED head (verified by a catch-up, or contiguous with an admitted one):
  // the only committed watermark. `tip` is the last head accepted into the slot (the stream's position, used for
  // duplicate / regression / gap checks). A head whose catch-up fails is marked `failed`: from then on a lower head is
  // judged against `adm` again, so a bogus high head (wrong-chain socket, fabricated head with a current timestamp) can
  // never mask later honest heads. Each head carries its own catch-up requirement (`need`, or an unverified parent), so
  // a head that arrives while another head's catch-up is in flight is verified on its own, never by the earlier result.
  let tip = null;
  let adm = null;
  let gen = 0; // bumped by resetSequence(): a catch-up result from an older stream session is discarded
  let resetArmed = false;
  let lastRefused = null; // { seq, hash } of the last head whose catch-up failed: its repeats are refused without a read
  let pending = null; // { head, node }
  let lastFreshEventMs = null;
  let catchUpPending = false;
  let down = false; // every socket of the stream closed: unhealthy at once, not after staleAfterMs
  let lastGap = null;
  let lastCatchUpReason = null;
  let wasHealthy = false;
  const c = {
    headsOffered: 0, duplicates: 0, invalidHeads: 0, staleHeadsRejected: 0, futureHeadsRejected: 0, missingTimestampRejected: 0,
    sameHeightReorgs: 0, coalescedDropped: 0, gapsTotal: 0, missedTotal: 0n, catchUpsOk: 0, catchUpFailures: 0, admitted: 0, staleEpisodes: 0, disconnects: 0,
    benignForkRefusals: 0, supersededByReset: 0,
  };

  function ageRejects(h, t) {
    // With a freshness bound, a head that cannot prove its age is refused (never fail-open).
    if (h.timestampMs === null) return maxAge !== null ? "no_timestamp" : null;
    if (h.timestampMs - t > MAX_HEAD_AHEAD_MS) return "future";
    if (maxAge !== null && t - h.timestampMs > maxAge) return "stale";
    return null;
  }

  /** A head needs a catch-up when it carries its own reason (gap / same-height hash / reset) or its parent is unverified. */
  const requires = (node) => node.need !== null || (node.parent !== null && !node.parent.trusted);

  /**
   * `opts.trigger: false` = a liveness-only event (e.g. a relay heartbeat on the same sequenced bus): it refreshes the
   * stream's health and sequence but starts no cycle, UNLESS it needs a catch-up, which forces one catch-up cycle.
   */
  function offer(raw = {}, { trigger = true } = {}) {
    const t = safeNow(now);
    let seq;
    if (gapDetection) {
      seq = toSeq(raw.seq);
      if (seq === null) {
        c.invalidHeads += 1;
        return false;
      }
    } else {
      autoSeq += 1n;
      seq = raw.seq !== undefined && toSeq(raw.seq) !== null ? toSeq(raw.seq) : autoSeq;
    }
    c.headsOffered += 1;
    const hash = typeof raw.hash === "string" && HASH_RE.test(raw.hash) ? raw.hash.toLowerCase() : null;
    // Reference head: the tip, unless the tip failed its catch-up and this head is not above it (then the admitted head).
    if (lastRefused !== null && seq === lastRefused.seq && hash === lastRefused.hash) {
      c.duplicates += 1; // the refused head again (second endpoint): refused again without another read
      return false;
    }
    const ref = tip !== null && (!tip.failed || seq > tip.seq) ? tip : adm;
    // Same height, different 32-byte hash: a reorg, or a second provider on the canonical fork after a fork head.
    const reorg = gapDetection && ref !== null && seq === ref.seq && hash !== null && ref.hash !== null && hash !== ref.hash;
    if (ref !== null && (seq < ref.seq || (seq === ref.seq && !reorg))) {
      c.duplicates += 1;
      return false;
    }
    const head = { ...raw, seq, timestampMs: toMs(raw.timestampMs), hash, receivedAtMs: t };
    // Age first: a rejected (future / stale / undated) head never moves the watermark nor arms a catch-up, so a bad
    // provider's far-future head cannot make every later honest head look like a duplicate.
    const rej = ageRejects(head, t);
    if (rej === "future") {
      c.futureHeadsRejected += 1;
      return false;
    }
    if (rej === "stale") {
      c.staleHeadsRejected += 1;
      return false;
    }
    if (rej === "no_timestamp") {
      c.missingTimestampRejected += 1;
      return false;
    }
    let need = resetArmed ? "reset" : verifyFirstHead && catchUp && ref === null ? "first" : null;
    // Gap = the STREAM skipped sequence numbers (missed block / checkpoint / bus seq), not heads this gate coalesced.
    if (gapDetection && ref !== null && seq > ref.seq + 1n) {
      const missed = seq - ref.seq - 1n;
      c.gapsTotal += 1;
      c.missedTotal += missed;
      lastGap = { fromSeq: (ref.seq + 1n).toString(), toSeq: (seq - 1n).toString(), missed: missed.toString(), atMs: t };
      need ??= "gap";
    }
    if (reorg) {
      c.sameHeightReorgs += 1;
      need ??= "reorg"; // the pinned read (when the stream has one) verifies the replacement head's hash
    }
    const parent = need === null ? ref : null;
    const node = { seq, hash, need, parent, trusted: need === null && (parent === null || parent.trusted), failed: false };
    resetArmed = false;
    tip = node;
    lastFreshEventMs = t;
    down = false;
    if (!trigger && !requires(node)) return false;
    if (pending) c.coalescedDropped += 1;
    pending = { head, node };
    return true;
  }

  function admit(node) {
    node.trusted = true;
    node.parent = null; // keep no chain of ancestors alive
    adm = node;
    catchUpPending = false;
  }

  async function take() {
    // Bounded: each round verifies (or refuses) the pending head; a newer head landing during a catch-up read gets its
    // own round, and a head verified on the way is kept as the fallback answer (never dropped for a later refusal).
    let best = null;
    for (let round = 0; round < MAX_TAKE_ROUNDS; round += 1) {
      const p = pending;
      if (!p) break;
      pending = null;
      const { head: h, node } = p;
      if (ageRejects(h, safeNow(now)) === "stale") {
        c.staleHeadsRejected += 1;
        continue;
      }
      if (requires(node) && catchUp) {
        const g0 = gen;
        let res;
        try {
          res = await catchUp({ label, head: h, gap: lastGap, maxHeadAgeMs: maxAge });
        } catch (err) {
          res = { ok: false, reason: reasonOf(err) };
        }
        if (g0 !== gen) {
          c.supersededByReset += 1; // resetSequence() ran meanwhile: this head belongs to the old stream session
          best = null;
          continue;
        }
        const ok = res === true || (res && typeof res === "object" && res.ok === true);
        if (!ok) {
          c.catchUpFailures += 1;
          node.failed = true;
          lastCatchUpReason = res && typeof res === "object" && typeof res.reason === "string" ? res.reason.slice(0, 48) : "CATCH_UP_FAILED";
          // A competing hash at an already-admitted height that the pinned read refuses leaves the admitted head in
          // place: the stream stays healthy. Any other refused head keeps the gate unhealthy (poll fallback).
          lastRefused = { seq: node.seq, hash: node.hash };
          if (node.need === "reorg" && adm !== null && node.seq === adm.seq) {
            c.benignForkRefusals += 1;
            if (tip === node) tip = adm; // the admitted head stays the stream position: its successor needs no read
          } else {
            catchUpPending = true;
          }
          continue;
        }
        c.catchUpsOk += 1;
        lastCatchUpReason = null;
        if (adm !== null && node.seq < adm.seq) continue; // overtaken (never expected: take() is single-flight)
        admit(node);
        if (pending) {
          best = h;
          c.coalescedDropped += 1;
          continue;
        }
        if (ageRejects(h, safeNow(now)) === "stale") {
          c.staleHeadsRejected += 1;
          best = null;
          continue;
        }
      } else {
        // No catch-up owed, or no pinned read for this stream: the admitted cycle itself is the full re-read (e.g.
        // Sui getFreshHead, Solana single-slot snapshot), so the gap is recorded and the head admitted.
        if (adm !== null && node.seq < adm.seq) continue;
        admit(node);
      }
      c.admitted += 1;
      return h;
    }
    if (best && ageRejects(best, safeNow(now)) !== "stale") {
      c.admitted += 1;
      return best;
    }
    return null;
  }

  function healthy(t = safeNow(now)) {
    const ok = lastFreshEventMs !== null && t - lastFreshEventMs <= staleMs && !catchUpPending && !down;
    if (wasHealthy && !ok) c.staleEpisodes += 1;
    wasHealthy = ok;
    return ok;
  }

  function health(t = safeNow(now)) {
    const ok = healthy(t);
    const streamSeq = tip !== null && !tip.failed ? tip.seq : adm?.seq ?? null;
    return {
      label,
      unit,
      healthy: ok,
      state: ok ? "live" : lastFreshEventMs === null ? "waiting" : down ? "disconnected" : catchUpPending ? "catch_up_pending" : "stale",
      staleAfterMs: staleMs,
      maxHeadAgeMs: maxAge,
      lastEventAgeMs: lastFreshEventMs === null ? null : Math.max(0, t - lastFreshEventMs),
      lastSeq: streamSeq === null ? null : streamSeq.toString(),
      lastAdmittedSeq: adm === null ? null : adm.seq.toString(),
      catchUpPending,
      catchUpRequired: resetArmed || (pending !== null && requires(pending.node)),
      lastCatchUpReason,
      lastGap,
      ...c,
      missedTotal: c.missedTotal.toString(),
    };
  }

  return Object.freeze({
    label,
    offer,
    take,
    healthy,
    health,
    hasPending: () => pending !== null,
    /**
     * The stream lost every socket (the trigger reconnects with backoff on its own): unhealthy now, so the poll fallback
     * starts on the next tick; the first fresh head after the reconnect clears it. Events missed meanwhile surface as a
     * sequence gap on that head and are caught up before admission.
     */
    markDown() {
      if (!down) c.disconnects += 1;
      down = true;
    },
    /**
     * A new stream session whose sequence restarts (e.g. the relay bus reconnected / restarted): forget the old
     * sequence and the old session's pending head, and arm a catch-up so the first event after the reconnect forces one
     * full re-read cycle. A catch-up still in flight for an old-session head is discarded when it resolves.
     */
    resetSequence() {
      gen += 1;
      tip = null;
      adm = null;
      lastRefused = null;
      pending = null;
      resetArmed = true;
    },
    staleAfterMs: staleMs,
  });
}

/**
 * The runner-level view over its gates. `coversAllChains` is false when some scanned chain has no push stream
 * configured; then the poll timer keeps running cycles at `pollMs` whatever the streams' health.
 */
export function createPushTriggerSet({ gates = [], coversAllChains = true, pollMs = null, now = Date.now } = {}) {
  const list = gates.filter(Boolean);
  const ticks = { pollTicksRun: 0, pollTicksSkipped: 0, pushTriggers: 0 };
  function pollNeeded(t = safeNow(now)) {
    if (list.length === 0 || !coversAllChains) return true;
    let all = true;
    for (const g of list) if (!g.healthy(t)) all = false; // evaluate every gate so stale episodes are counted
    return !all;
  }
  /** Poll-timer tick: returns true when the runner should run a polled cycle now. */
  function onPollTick(t = safeNow(now)) {
    const run = pollNeeded(t);
    if (run) ticks.pollTicksRun += 1;
    else ticks.pollTicksSkipped += 1;
    return run;
  }
  function health(t = safeNow(now)) {
    const streams = list.map((g) => g.health(t));
    const allHealthy = streams.length > 0 && streams.every((s) => s.healthy);
    const mode = streams.length === 0 ? "poll_only" : !allHealthy ? "poll_fallback" : coversAllChains ? "push" : "push+poll";
    return {
      schema: PUSH_TRIGGER_SCHEMA,
      mode,
      healthy: streams.length === 0 ? null : allHealthy,
      coversAllChains: streams.length > 0 && coversAllChains,
      pollMs,
      ...ticks,
      streams,
    };
  }
  return Object.freeze({
    gates: list,
    pollNeeded,
    onPollTick,
    notePush: () => {
      ticks.pushTriggers += 1;
    },
    health,
    active: list.length > 0,
  });
}

/** `https:` or loopback `http:` without credentials; anything else is refused (never logged). */
export function catchUpRpcUrlAllowed(url) {
  try {
    const u = new URL(String(url).trim());
    if (u.username || u.password) return false;
    if (u.protocol === "https:") return true;
    return u.protocol === "http:" && LOOPBACK_HOSTS.has(u.hostname);
  } catch {
    return false;
  }
}

/**
 * Pinned catch-up read for an EVM head: eth_getBlockByNumber(<seq>, false) on each read-only HTTP RPC in turn until one
 * returns that exact block. `expectedHash` (32 bytes) is REQUIRED and must match (a missing hash, or a reorged /
 * divergent provider, fails closed). The matched block's own timestamp must be present, not more than MAX_HEAD_AHEAD_MS
 * ahead of `now()` and, with `maxAgeMs`, not older than that. A provider one block behind the WS stream gets `attempts`
 * tries `retryDelayMs` apart. Never throws, never returns a URL.
 */
export async function pinnedEvmBlockRead({
  urls = [],
  blockNumber,
  expectedHash = null,
  maxAgeMs = null,
  now = Date.now,
  fetchImpl = globalThis.fetch,
  timeoutMs = 1_500,
  attempts = 2,
  retryDelayMs = 150,
} = {}) {
  const seq = toSeq(blockNumber);
  if (seq === null) return { ok: false, reason: "BAD_BLOCK_NUMBER" };
  const list = (Array.isArray(urls) ? urls : []).filter(catchUpRpcUrlAllowed);
  if (list.length === 0 || typeof fetchImpl !== "function") return { ok: false, reason: "NO_CATCH_UP_RPC" };
  const want = typeof expectedHash === "string" && HASH_RE.test(expectedHash) ? expectedHash.toLowerCase() : null;
  if (want === null) return { ok: false, reason: "NO_EXPECTED_HASH" };
  const maxAge = maxAgeMs === null || maxAgeMs === undefined ? null : Math.floor(Number(maxAgeMs));
  if (maxAge !== null && (!Number.isSafeInteger(maxAge) || maxAge <= 0)) return { ok: false, reason: "BAD_MAX_AGE" };
  const tag = `0x${seq.toString(16)}`;
  let reason = "RPC_ERROR";
  for (let attempt = 0; attempt < Math.max(1, attempts); attempt += 1) {
    if (attempt > 0) await new Promise((r) => setTimeout(r, retryDelayMs));
    for (const url of list) {
      const ac = new AbortController();
      const timer = setTimeout(() => ac.abort(), timeoutMs);
      try {
        const res = await fetchImpl(url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_getBlockByNumber", params: [tag, false] }),
          signal: ac.signal,
        });
        const body = await res.json();
        const b = body?.result;
        if (b === null || b === undefined) {
          reason = body?.error ? "RPC_ERROR" : "BLOCK_NOT_FOUND";
          continue;
        }
        if (typeof b.number !== "string" || !HEX_QTY_RE.test(b.number) || BigInt(b.number) !== seq) {
          reason = "BAD_RESPONSE";
          continue;
        }
        const hash = typeof b.hash === "string" && HASH_RE.test(b.hash) ? b.hash.toLowerCase() : null;
        if (hash !== want) {
          reason = "HASH_MISMATCH";
          continue;
        }
        // Hash matched: this IS the pushed block, so its timestamp is the same on every provider. Judge it once.
        const timestampS = typeof b.timestamp === "string" && HEX_QTY_RE.test(b.timestamp) ? BigInt(b.timestamp) : null;
        if (timestampS === null || timestampS === 0n) return { ok: false, reason: "NO_TIMESTAMP" };
        const tsMs = Number(timestampS) * 1000;
        const t = safeNow(now);
        if (tsMs - t > MAX_HEAD_AHEAD_MS) return { ok: false, reason: "FUTURE_BLOCK" };
        if (maxAge !== null && t - tsMs > maxAge) return { ok: false, reason: "STALE_BLOCK" };
        return { ok: true, reason: "OK", blockNumber: seq, hash, timestampS };
      } catch {
        reason = "RPC_ERROR";
      } finally {
        clearTimeout(timer);
      }
    }
  }
  return { ok: false, reason };
}

/**
 * `catchUp` for an EVM newHeads gate, bound to the bot's read-only HTTP RPC list for that chain. The age bound is
 * `maxAgeMs` when given, else the calling gate's own `maxHeadAgeMs`.
 */
export function createEvmCatchUp({ urls = [], fetchImpl = globalThis.fetch, timeoutMs = 1_500, attempts = 2, retryDelayMs = 150, maxAgeMs = null, now = Date.now } = {}) {
  return ({ head, maxHeadAgeMs = null }) =>
    pinnedEvmBlockRead({ urls, blockNumber: head.seq, expectedHash: head.hash, maxAgeMs: maxAgeMs ?? maxHeadAgeMs ?? null, now, fetchImpl, timeoutMs, attempts, retryDelayMs });
}

/** Adapts a bot's newHeads `onHead` payload ({ blockNumber, timestampS, hash }) to a gate head. */
export function evmHeadToGateHead(h = {}) {
  const ts = typeof h.timestampS === "bigint" ? h.timestampS * 1000n : typeof h.timestampS === "number" ? h.timestampS * 1000 : null;
  return { ...h, seq: h.blockNumber, timestampMs: ts, hash: typeof h.hash === "string" ? h.hash : null };
}

/**
 * Nominal block time and the head-age bound per EVM chain. `maxHeadAgeMs` never exceeds the 15 s head bound the bots
 * already apply (univ4 discovery `maxHeadAgeMs`, oracle_rebase `maxRefAgeMs`); fast chains get ~3 blocks.
 * `staleAfterMs` defaults to 3 x the block time (>= 1 s).
 */
export const EVM_CHAIN_PUSH_PROFILES = Object.freeze({
  // Ethereum: 25 s stale window (two 12 s slots + margin) instead of 3 x 12 s, so a silently stalled stream is replaced by
  // the poll within ~2 blocks; a socket close is immediate either way (markDown).
  ethereum: Object.freeze({ expectedIntervalMs: 12_000, maxHeadAgeMs: 15_000, staleAfterMs: 25_000 }),
  base: Object.freeze({ expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000 }),
  arbitrum: Object.freeze({ expectedIntervalMs: 250, maxHeadAgeMs: 3_000 }),
  hyperevm: Object.freeze({ expectedIntervalMs: 1_000, maxHeadAgeMs: 5_000 }),
  avalanche: Object.freeze({ expectedIntervalMs: 2_000, maxHeadAgeMs: 6_000 }),
  xlayer: Object.freeze({ expectedIntervalMs: 1_000, maxHeadAgeMs: 5_000 }),
  plasma: Object.freeze({ expectedIntervalMs: 1_000, maxHeadAgeMs: 5_000 }),
});
const CHAIN_ID_NAMES = Object.freeze({ 1: "ethereum", 8453: "base", 42161: "arbitrum", 999: "hyperevm", 43114: "avalanche", 196: "xlayer", 9745: "plasma" });

/** Profile by chain name or numeric chain id; unknown chains get a conservative 2 s / 15 s profile. */
export function evmChainPushProfile(chain) {
  const key = typeof chain === "number" || typeof chain === "bigint" || /^\d+$/.test(String(chain)) ? CHAIN_ID_NAMES[Number(chain)] : String(chain ?? "").toLowerCase();
  return EVM_CHAIN_PUSH_PROFILES[key] ?? { expectedIntervalMs: 2_000, maxHeadAgeMs: 15_000 };
}

/**
 * One gate per EVM chain that has WS URLs (`chains: [{ label, chain?, wsUrls, rpcUrls }]`), each with a pinned
 * eth_getBlockByNumber catch-up on that chain's own read-only HTTP RPC list. `coversAllChains` defaults to "every listed
 * chain that the runner scans has a WS stream" (a chain listed with rpcUrls but no wsUrls keeps the poll running).
 */
export function createEvmPushSet({ chains = [], pollMs = null, now = Date.now, fetchImpl = globalThis.fetch, catchUpFactory = null } = {}) {
  const gates = {};
  let covers = true;
  for (const ch of chains) {
    if (!ch) continue;
    const ws = Array.isArray(ch.wsUrls) ? ch.wsUrls.filter(Boolean) : [];
    const scanned = ch.scanned ?? ((Array.isArray(ch.rpcUrls) && ch.rpcUrls.length > 0) || ws.length > 0);
    if (ws.length === 0) {
      if (scanned) covers = false;
      continue;
    }
    const prof = evmChainPushProfile(ch.chain ?? ch.label);
    gates[ch.label] = createPushHeadGate({
      label: ch.label,
      unit: "block",
      expectedIntervalMs: prof.expectedIntervalMs,
      staleAfterMs: prof.staleAfterMs ?? null,
      maxHeadAgeMs: ch.maxHeadAgeMs ?? prof.maxHeadAgeMs,
      now,
      catchUp: catchUpFactory ? catchUpFactory(ch) : createEvmCatchUp({ urls: ch.rpcUrls ?? [], fetchImpl, now }),
    });
  }
  const set = createPushTriggerSet({ gates: Object.values(gates), coversAllChains: covers, pollMs, now });
  return { set, gates };
}

/** Consumes every gate's pending head (catch-up included) in parallel; returns { label: admittedHead } (admitted only). */
export async function takeAdmittedHeads(gates = {}) {
  const entries = Object.entries(gates);
  const heads = await Promise.all(entries.map(([, g]) => g.take()));
  const out = {};
  entries.forEach(([label], i) => {
    if (heads[i]) out[label] = heads[i];
  });
  return out;
}

/**
 * WS chain proof (round 3). Each newHeads socket first sends `eth_chainId` (this request id) and subscribes only when the
 * reply equals the stream's expected chain id; a wrong-chain socket is refused (closed, never reconnected), so a wrong
 * WS URL (another chain's heads, all with current timestamps) can never reach the gate.
 */
export const WS_CHAIN_ID_REQ_ID = 7001;
export const WS_CHAIN_ID_REQUEST = JSON.stringify({ jsonrpc: "2.0", id: WS_CHAIN_ID_REQ_ID, method: "eth_chainId", params: [] });

/** Expected chain id as a BigInt, or null (no check). A malformed value throws: never a silent skip. */
export function parseExpectedChainId(v) {
  if (v === null || v === undefined) return null;
  const id = toSeq(v);
  if (id === null || id === 0n) throw new RangeError("expectedChainId must be a positive chain id");
  return id;
}

/** Verdict on a socket message while its chain is unproven: null (not the eth_chainId reply), "OK", "WRONG_CHAIN" or "CHAIN_ID_UNVERIFIED". */
export function wsChainIdVerdict(msg, expectedChainId) {
  if (!msg || typeof msg !== "object" || msg.id !== WS_CHAIN_ID_REQ_ID) return null;
  const got = typeof msg.result === "string" && HEX_QTY_RE.test(msg.result) ? BigInt(msg.result) : null;
  if (got === null) return "CHAIN_ID_UNVERIFIED";
  return got === expectedChainId ? "OK" : "WRONG_CHAIN";
}

/** Parses a push-trigger env list (comma / whitespace separated). */
export function parsePushList(v) {
  return String(v ?? "").split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);
}
