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
 *     take()                async, called at cycle start. Returns the latest pending head, or null. With a catch-up armed
 *                           it first runs the gate's `catchUp` (a pinned read AT that head, e.g. eth_getBlockByNumber +
 *                           hash match); a failed catch-up admits nothing and keeps the gate unhealthy (poll fallback on)
 *                           until a later head's catch-up succeeds. Streams without a pinned read admit the head and let
 *                           the cycle's own full re-read be the catch-up.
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

  let lastSeq = null;
  let lastHash = null;
  let lastAdmittedSeq = null;
  let autoSeq = 0n;
  let pending = null;
  let lastFreshEventMs = null;
  let catchUpPending = false;
  let needCatchUp = false;
  let down = false; // every socket of the stream closed: unhealthy at once, not after staleAfterMs
  let lastGap = null;
  let lastCatchUpReason = null;
  let wasHealthy = false;
  const c = {
    headsOffered: 0, duplicates: 0, invalidHeads: 0, staleHeadsRejected: 0, futureHeadsRejected: 0, missingTimestampRejected: 0,
    sameHeightReorgs: 0, coalescedDropped: 0, gapsTotal: 0, missedTotal: 0n, catchUpsOk: 0, catchUpFailures: 0, admitted: 0, staleEpisodes: 0, disconnects: 0,
  };

  function ageRejects(h, t) {
    // With a freshness bound, a head that cannot prove its age is refused (never fail-open).
    if (h.timestampMs === null) return maxAge !== null ? "no_timestamp" : null;
    if (h.timestampMs - t > MAX_HEAD_AHEAD_MS) return "future";
    if (maxAge !== null && t - h.timestampMs > maxAge) return "stale";
    return null;
  }

  /**
   * `opts.trigger: false` = a liveness-only event (e.g. a relay heartbeat on the same sequenced bus): it refreshes the
   * stream's health and sequence but starts no cycle, UNLESS it reveals a gap, which forces one catch-up cycle.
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
    // Same height, different 32-byte hash: a reorg, or a second provider on the canonical fork after a fork head.
    const sameHeightReorg = gapDetection && lastSeq !== null && seq === lastSeq && hash !== null && lastHash !== null && hash !== lastHash;
    if (lastSeq !== null && (seq < lastSeq || (seq === lastSeq && !sameHeightReorg))) {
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
    // Gap = the STREAM skipped sequence numbers (missed block / checkpoint / bus seq), not heads this gate coalesced.
    if (gapDetection && lastSeq !== null && seq > lastSeq + 1n) {
      const missed = seq - lastSeq - 1n;
      c.gapsTotal += 1;
      c.missedTotal += missed;
      lastGap = { fromSeq: (lastSeq + 1n).toString(), toSeq: (seq - 1n).toString(), missed: missed.toString(), atMs: t };
      needCatchUp = true;
    }
    if (sameHeightReorg) {
      c.sameHeightReorgs += 1;
      needCatchUp = true; // the pinned read (when the stream has one) verifies the replacement head's hash
    }
    lastSeq = seq;
    lastHash = hash;
    lastFreshEventMs = t;
    down = false;
    if (!trigger && !needCatchUp) return false;
    if (pending) c.coalescedDropped += 1;
    pending = head;
    return true;
  }

  async function take() {
    // At most two rounds: a newer head that lands while a catch-up read is in flight replaces the verified one.
    for (let round = 0; round < 2; round += 1) {
      const h = pending;
      pending = null;
      if (!h) return null;
      if (ageRejects(h, safeNow(now)) === "stale") {
        c.staleHeadsRejected += 1;
        return null;
      }
      if (needCatchUp && catchUp) {
        let res;
        try {
          res = await catchUp({ label, head: h, gap: lastGap, maxHeadAgeMs: maxAge });
        } catch (err) {
          res = { ok: false, reason: reasonOf(err) };
        }
        const ok = res === true || (res && typeof res === "object" && res.ok === true);
        if (!ok) {
          c.catchUpFailures += 1;
          catchUpPending = true;
          lastCatchUpReason = res && typeof res === "object" && typeof res.reason === "string" ? res.reason.slice(0, 48) : "CATCH_UP_FAILED";
          return null;
        }
        c.catchUpsOk += 1;
        needCatchUp = false;
        catchUpPending = false;
        lastCatchUpReason = null;
        if (pending && pending.seq > h.seq) {
          lastAdmittedSeq = h.seq;
          c.coalescedDropped += 1;
          continue;
        }
        if (ageRejects(h, safeNow(now)) === "stale") {
          c.staleHeadsRejected += 1;
          lastAdmittedSeq = h.seq;
          return null;
        }
      } else if (needCatchUp) {
        // No pinned read for this stream: the admitted cycle itself is the full re-read (e.g. Sui getFreshHead, Solana
        // single-slot snapshot), so the gap is recorded and the head admitted.
        needCatchUp = false;
      }
      lastAdmittedSeq = h.seq;
      c.admitted += 1;
      return h;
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
    return {
      label,
      unit,
      healthy: ok,
      state: ok ? "live" : lastFreshEventMs === null ? "waiting" : down ? "disconnected" : catchUpPending ? "catch_up_pending" : "stale",
      staleAfterMs: staleMs,
      maxHeadAgeMs: maxAge,
      lastEventAgeMs: lastFreshEventMs === null ? null : Math.max(0, t - lastFreshEventMs),
      lastSeq: lastSeq === null ? null : lastSeq.toString(),
      lastAdmittedSeq: lastAdmittedSeq === null ? null : lastAdmittedSeq.toString(),
      catchUpPending,
      catchUpRequired: needCatchUp,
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
     * sequence and arm a catch-up so the first event after the reconnect forces one full re-read cycle.
     */
    resetSequence() {
      lastSeq = null;
      lastHash = null;
      lastAdmittedSeq = null;
      needCatchUp = true;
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

/** Parses a push-trigger env list (comma / whitespace separated). */
export function parsePushList(v) {
  return String(v ?? "").split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);
}
