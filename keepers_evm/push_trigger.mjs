/**
 * W68 push-trigger supervisor (Lane B, shared by the Stage 1 MEV bots).
 *
 * Detection, not compute, dominates time-to-cycle: a 3,000 ms poll waits ~1,500 ms on average before a scan even
 * starts. Every bot already has a push source (EVM `eth_subscribe("newHeads")`, Pyth Hermes, Sui checkpoints, the
 * Solana relay's loopback event bus). This module lets a runner use that push source as its DEFAULT trigger, with HTTP
 * polling kept as the fallback.
 *
 * W68 round 4 (simplification): a pushed head is a WAKE-UP ONLY in every bot. Every cycle reads its own head over HTTP
 * and applies the bot's existing freshness / anchor checks, so this module verifies nothing about a streamed head and
 * keeps no watermark that could refuse a later head. It decides two things only:
 *
 *   createPushHeadGate      one per stream (chain). Pure state machine, no I/O.
 *     offer(head)           sync, from the stream callback. Any parseable head (from a chain-verified socket: the
 *                           caller's job) requests a wake: a ONE-slot latest-wins pending wake (a burst never queues).
 *                           The only head it skips is an EXACT repeat (same number AND same hash/digest) of one of the
 *                           last few heads, i.e. multi-endpoint fan-in, to save a redundant wake; it never refuses a
 *                           different head. `{ trigger: false }` (a liveness-only event) refreshes health, no wake.
 *     take()                sync, consumes the pending wake (or null).
 *     healthy()             a head arrived within `staleAfterMs` (default 3 x block time, >= 1 s) whose timestamp is
 *                           sane (|now - ts| <= `maxHeadAgeMs`, the bot's own freshness bound), and the stream has not
 *                           lost every socket since (markDown). Health ONLY decides whether the fallback poll runs; it
 *                           never blocks a wake.
 *   createPushTriggerSet    the per-runner view: `pollNeeded()` / `onPollTick()` (the poll runs unless every scanned
 *                           chain has a healthy stream), `takeWakes()` (async, at cycle start: enforces the minimum
 *                           spacing between wake-driven cycles, `minWakeSpacingMs`, default 100 ms, so a spamming socket
 *                           cannot drive unbounded cycles, then consumes every gate's pending wake) and `health()` (the
 *                           `pushTrigger` block in keeper_status.json via the shared SoakMetrics snapshot).
 *
 * Runner contract (every runner): a wake triggers the existing single-flight coalesced loop (one cycle at a time, at
 * most one queued); a queued run that finds no pending wake and no poll due skips (one head = at most one cycle); the
 * fallback poll runs on its OWN deadline (setInterval, or an absolute deadline in while-loop runners) so a stream of
 * wakes can never postpone it.
 *
 * Also here: the newHeads socket's eth_chainId handshake helpers (WS_CHAIN_ID_*, wsChainIdVerdict). A socket subscribes
 * only after its chain id matches; a wrong chain is closed for good; no reply within WS_CHAIN_ID_TIMEOUT_MS closes the
 * socket and the normal backoff reconnects it. (The Solana relay's loopback event-bus reader lives in
 * loopback_bus_trigger.mjs: no socket module is loaded here.)
 *
 * Observation / trigger only: nothing here signs, sends, reads keys or arming flags, or changes a freshness rule.
 */
import { performance } from "node:perf_hooks";

export const PUSH_TRIGGER_SCHEMA = "apex.push_trigger.v2";
export const DEFAULT_STALE_MULTIPLE = 3;
export const MIN_STALE_AFTER_MS = 1_000;
/** Minimum spacing between two wake-driven cycle starts (per runner). */
export const DEFAULT_MIN_WAKE_SPACING_MS = 100;
/** Exact-repeat dedup window (heads remembered as number+hash keys). Only ever skips a byte-identical head. */
export const DEDUP_WINDOW = 16;

const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const DIGEST_RE = /^[A-Za-z0-9_-]{1,128}$/;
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
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : null;
}

/** 0x-hex 32-byte hashes are compared case-insensitively; other digests (e.g. Sui base58) exactly. */
function toHashKey(v) {
  if (typeof v !== "string") return null;
  if (HASH_RE.test(v)) return v.toLowerCase();
  return DIGEST_RE.test(v) ? v : null;
}

function safeNow(now) {
  try {
    const v = Number(now());
    return Number.isFinite(v) ? Math.floor(v) : 0;
  } catch {
    return 0;
  }
}

export function reasonOf(err, fallback = "ERROR") {
  const code = err && typeof err === "object" ? err.code ?? err.name : null;
  return typeof code === "string" && /^[A-Za-z0-9_.:-]{1,48}$/.test(code) ? code : fallback;
}

/**
 * One push stream's wake / health gate. `head` = { seq?, timestampMs?, hash?, ...extra }. `requireSeq` (default true)
 * refuses a head without a parseable sequence (EVM block number, Sui checkpoint); sequence-less streams (Pyth Hermes
 * frames, relay bus events) pass `requireSeq: false`. `maxHeadAgeMs` null = any event proves the stream live.
 */
export function createPushHeadGate({
  label = "stream",
  unit = "block",
  expectedIntervalMs = 1_000,
  staleMultiple = DEFAULT_STALE_MULTIPLE,
  staleAfterMs = null,
  maxHeadAgeMs = null,
  requireSeq = true,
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

  const recent = []; // exact-repeat keys (number:hash), FIFO, DEDUP_WINDOW long: never consulted for a different head
  let pending = null; // the one pending wake (latest wins)
  let lastHead = null; // observation only
  let lastHealthyMs = null;
  let down = false; // every socket of the stream closed: unhealthy at once, not after staleAfterMs
  let wasHealthy = false;
  const c = {
    headsOffered: 0, duplicates: 0, invalidHeads: 0, insaneTimestamps: 0, wakesRequested: 0, wakesCoalesced: 0, staleEpisodes: 0, disconnects: 0,
  };

  /** The head's own timestamp is plausible: within the bot's freshness bound of the PC clock, either way. */
  function sane(tsMs, t) {
    if (maxAge === null) return true;
    return tsMs !== null && Math.abs(t - tsMs) <= maxAge;
  }

  function offer(raw = {}, { trigger = true } = {}) {
    const t = safeNow(now);
    const head = raw && typeof raw === "object" ? raw : {};
    const hasSeq = head.seq !== undefined && head.seq !== null;
    const seq = hasSeq ? toSeq(head.seq) : null;
    if ((requireSeq || hasSeq) && seq === null) {
      c.invalidHeads += 1;
      return false;
    }
    c.headsOffered += 1;
    const hash = toHashKey(head.hash);
    if (seq !== null && hash !== null) {
      const key = `${seq}:${hash}`;
      if (recent.includes(key)) {
        c.duplicates += 1; // the same block / checkpoint from another endpoint: one wake is enough
        return false;
      }
      recent.push(key);
      if (recent.length > DEDUP_WINDOW) recent.shift();
    }
    const timestampMs = toMs(head.timestampMs);
    if (sane(timestampMs, t)) {
      lastHealthyMs = t;
      down = false;
    } else {
      c.insaneTimestamps += 1; // still a wake (the cycle re-reads its own head); just no proof of a healthy stream
    }
    lastHead = { seq, receivedAtMs: t };
    if (!trigger) return false;
    if (pending) c.wakesCoalesced += 1;
    pending = { ...head, seq, hash, timestampMs, receivedAtMs: t };
    c.wakesRequested += 1;
    return true;
  }

  function take() {
    const p = pending;
    pending = null;
    return p;
  }

  function healthy(t = safeNow(now)) {
    const ok = lastHealthyMs !== null && t - lastHealthyMs <= staleMs && !down;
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
      state: ok ? "live" : down ? "disconnected" : lastHealthyMs === null ? (c.headsOffered > 0 ? "no_sane_head" : "waiting") : "stale",
      staleAfterMs: staleMs,
      maxHeadAgeMs: maxAge,
      lastHealthyEventAgeMs: lastHealthyMs === null ? null : Math.max(0, t - lastHealthyMs),
      lastSeq: lastHead?.seq === null || lastHead?.seq === undefined ? null : lastHead.seq.toString(), // observation only
      wakePending: pending !== null,
      ...c,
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
     * starts on the next tick; the first sane head after the reconnect clears it.
     */
    markDown() {
      if (!down) c.disconnects += 1;
      down = true;
    },
    staleAfterMs: staleMs,
  });
}

function defaultSleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

/**
 * The runner-level view over its gates. `coversAllChains` is false when some scanned chain has no push stream
 * configured; then the poll timer keeps running cycles at `pollMs` whatever the streams' health.
 */
export function createPushTriggerSet({
  gates = [],
  coversAllChains = true,
  pollMs = null,
  minWakeSpacingMs = DEFAULT_MIN_WAKE_SPACING_MS,
  monoNow = () => performance.now(),
  sleep = defaultSleep,
  now = Date.now,
} = {}) {
  const list = gates.filter(Boolean);
  const spacing = Math.floor(Number(minWakeSpacingMs));
  if (!Number.isSafeInteger(spacing) || spacing < 0 || spacing > 60_000) throw new RangeError("minWakeSpacingMs must be in [0, 60000]");
  const ticks = { pollTicksRun: 0, pollTicksSkipped: 0, pushTriggers: 0, wakeCycles: 0, spacingWaits: 0 };
  let lastWakeCycleAt = null;

  function pollNeeded(t = safeNow(now)) {
    if (list.length === 0 || !coversAllChains) return true;
    let all = true;
    for (const g of list) if (!g.healthy(t)) all = false; // evaluate every gate so stale episodes are counted
    return !all;
  }
  /** Poll-deadline tick: returns true when the runner should run a polled cycle now. */
  function onPollTick(t = safeNow(now)) {
    const run = pollNeeded(t);
    if (run) ticks.pollTicksRun += 1;
    else ticks.pollTicksSkipped += 1;
    return run;
  }
  const hasPending = () => list.some((g) => g.hasPending());
  /**
   * Cycle start: waits out the minimum spacing since the previous WAKE-driven cycle (wakes landing meanwhile coalesce
   * into the same slot), then consumes every gate's pending wake. Returns { label: head } (empty = no wake pending).
   */
  async function takeWakes() {
    if (lastWakeCycleAt !== null && spacing > 0 && hasPending()) {
      const since = monoNow() - lastWakeCycleAt;
      if (since < spacing) {
        ticks.spacingWaits += 1;
        await sleep(Math.ceil(spacing - since));
      }
    }
    const out = {};
    for (const g of list) {
      const h = g.take();
      if (h) out[g.label] = h;
    }
    if (Object.keys(out).length > 0) {
      lastWakeCycleAt = monoNow();
      ticks.wakeCycles += 1;
    }
    return out;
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
      minWakeSpacingMs: spacing,
      ...ticks,
      streams,
    };
  }
  return Object.freeze({
    gates: list,
    pollNeeded,
    onPollTick,
    takeWakes,
    hasPending,
    notePush: () => {
      ticks.pushTriggers += 1;
    },
    health,
    active: list.length > 0,
  });
}

/**
 * The fallback poll's OWN deadline for while-loop runners (keeper / univ4 / sol use setInterval): wakes never move it,
 * so a stream of wakes cannot postpone the poll. `consumeIfDue(force)` returns true once per elapsed deadline (or when
 * `force`, e.g. an injected test sleep returned) and re-arms it `pollMs` from now.
 */
export function createPollDeadline({ pollMs, monoNow = () => performance.now() } = {}) {
  const ms = Number(pollMs);
  if (!Number.isFinite(ms) || ms <= 0) throw new RangeError("pollMs must be positive");
  let next = monoNow() + ms;
  return Object.freeze({
    remainingMs: () => Math.max(0, Math.ceil(next - monoNow())),
    consumeIfDue(force = false) {
      const t = monoNow();
      if (!force && t < next) return false;
      next = t + ms;
      return true;
    },
  });
}

/**
 * W68 round 6 (Gemini P1, finding 2): the bound on a shutdown drain. A runner stops in this order: (1) synchronously stop
 * new work (stopped flag, poll timer cleared, push stream closed), (2) await the ONE in-flight cycle (`stopped` makes any
 * queued run a no-op, so that is at most one cycle), (3) only then release the signer lock / close the live session. An
 * in-flight reduce-only / FLATTEN action therefore always finishes with the lock held. A hung RPC must not make the
 * process unkillable, so the drain gives up after this long; the runner then exits WITHOUT releasing the lock while JS
 * can still run (the process `exit` hook removes it once nothing can sign any more, and a dead holder's lock is reaped by
 * the existing stale-lock takeover). A second SIGINT / SIGTERM during the drain hits the default handler (the runner's
 * handlers are removed in step 1) and kills the process at once: the same crash path.
 */
export const SHUTDOWN_DRAIN_TIMEOUT_MS = 30_000;
/** Exit code when the drain timed out (the in-flight cycle never finished; the lock was NOT released by the runner). */
export const SHUTDOWN_DRAIN_TIMEOUT_EXIT_CODE = 4;

/**
 * Awaits `waitIdle()` (the coalesced loop's in-flight cycle) for at most `timeoutMs`. Resolves `{ drained: true }` once
 * it settled (a rejection counts: the cycle is over) or `{ drained: false }` on timeout. The timer is cleared either way.
 */
export async function drainInFlight(waitIdle, { timeoutMs = SHUTDOWN_DRAIN_TIMEOUT_MS } = {}) {
  let timer = null;
  const timedOut = new Promise((resolve) => {
    timer = setTimeout(() => resolve({ drained: false }), timeoutMs);
  });
  try {
    const idle = Promise.resolve()
      .then(() => (typeof waitIdle === "function" ? waitIdle() : waitIdle))
      .then(
        () => ({ drained: true }),
        () => ({ drained: true }),
      );
    return await Promise.race([idle, timedOut]);
  } finally {
    clearTimeout(timer);
  }
}

/** Adapts a bot's newHeads `onHead` payload ({ blockNumber | number, timestampS, hash }) to a gate head. */
export function evmHeadToGateHead(h = {}) {
  const ts = typeof h.timestampS === "bigint" ? h.timestampS * 1000n : typeof h.timestampS === "number" ? h.timestampS * 1000 : null;
  return { ...h, seq: h.blockNumber ?? h.number, timestampMs: ts, hash: typeof h.hash === "string" ? h.hash : null };
}

/**
 * Nominal block time and the head-age bound per EVM chain. `maxHeadAgeMs` (the health sanity bound) never exceeds the
 * 15 s head bound the bots already apply (univ4 discovery `maxHeadAgeMs`, oracle_rebase `maxRefAgeMs`); fast chains get
 * ~3 blocks. `staleAfterMs` defaults to 3 x the block time (>= 1 s).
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
 * One gate per EVM chain that has WS URLs (`chains: [{ label, chain?, wsUrls, rpcUrls, scanned? }]`). `coversAllChains`
 * is "every listed chain that the runner scans has a WS stream" (a scanned chain without wsUrls keeps the poll running).
 */
export function createEvmPushSet({ chains = [], pollMs = null, now = Date.now, minWakeSpacingMs = DEFAULT_MIN_WAKE_SPACING_MS, monoNow, sleep } = {}) {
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
    });
  }
  const set = createPushTriggerSet({
    gates: Object.values(gates),
    coversAllChains: covers,
    pollMs,
    now,
    minWakeSpacingMs,
    ...(monoNow ? { monoNow } : {}),
    ...(sleep ? { sleep } : {}),
  });
  return { set, gates };
}

/**
 * WS chain proof. Each newHeads socket first sends `eth_chainId` (this request id) and subscribes only when the reply
 * equals the stream's expected chain id; a wrong-chain socket is refused (closed, never reconnected), so a wrong WS URL
 * (another chain's heads) can never wake the bot. No reply within WS_CHAIN_ID_TIMEOUT_MS closes the socket (the normal
 * backoff reconnects it), so a silent socket can never hold the stream half-open.
 */
export const WS_CHAIN_ID_REQ_ID = 7001;
export const WS_CHAIN_ID_REQUEST = JSON.stringify({ jsonrpc: "2.0", id: WS_CHAIN_ID_REQ_ID, method: "eth_chainId", params: [] });
export const WS_CHAIN_ID_TIMEOUT_MS = 5_000;
/** eth_chainId result: 0x / 0X prefix, leading zeros allowed (e.g. "0x01", "0x03e7", "0X1"). */
const CHAIN_ID_RESULT_RE = /^0[xX][0-9a-fA-F]{1,64}$/;

/** Expected chain id as a BigInt, or null (no check). A malformed value throws: never a silent skip. */
export function parseExpectedChainId(v) {
  if (v === null || v === undefined) return null;
  const id = typeof v === "string" && CHAIN_ID_RESULT_RE.test(v) ? BigInt(`0x${v.slice(2)}`) : toSeq(v);
  if (id === null || id === 0n) throw new RangeError("expectedChainId must be a positive chain id");
  return id;
}

/** Parses an eth_chainId result: a positive BigInt, or null (malformed, or 0). */
export function parseChainIdResult(v) {
  if (typeof v !== "string" || !CHAIN_ID_RESULT_RE.test(v)) return null;
  const id = BigInt(`0x${v.slice(2)}`);
  return id === 0n ? null : id;
}

/** Verdict on a socket message while its chain is unproven: null (not the eth_chainId reply), "OK", "WRONG_CHAIN" or "CHAIN_ID_UNVERIFIED". */
export function wsChainIdVerdict(msg, expectedChainId) {
  if (!msg || typeof msg !== "object" || msg.id !== WS_CHAIN_ID_REQ_ID) return null;
  const got = parseChainIdResult(msg.result);
  if (got === null) return "CHAIN_ID_UNVERIFIED";
  return got === expectedChainId ? "OK" : "WRONG_CHAIN";
}
