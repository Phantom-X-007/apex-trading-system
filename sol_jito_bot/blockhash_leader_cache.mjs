/**
 * APEX — Background Blockhash / Priority-Fee / Leader-Schedule Cache (Pure Lane A, `sol_jito_bot/`).
 *
 * Moves every chain-head RTT off the decision path: a background loop refreshes `getLatestBlockhash(processed)` (default
 * every 400 ms by default), recent prioritization fees (2 s) and the upcoming leader schedule (30 s), and the hot path reads
 * them synchronously with zero RTTs. Reads fail closed: a blockhash older than `maxBlockhashAgeMs`, never fetched, or a
 * slot without a known leader is refused with a reason, never guessed.
 *
 * Read-only by construction:
 *   - blockhash + fees go through `sol_rpc_safety.mjs::createSolanaReadOnlyRpcClient` (its pinned 9-method allowlist, which
 *     this module does not touch);
 *   - the leader schedule uses `createLeaderScheduleReader`, a separate 2-method read-only allowlist (`getEpochInfo`,
 *     `getLeaderSchedule`: pure reads of cluster schedule data), with the same disarmed check before every request,
 *     https-only endpoints (plain http only on loopback), no URL credentials, timeouts, failover and URL / token redaction.
 * Strictly disarmed (`SOL_JITO_LIVE_ARMED=0`), never signs or sends. Timers are `unref`ed and injectable for tests.
 */

import {
  LIVE_BROADCAST_CAPABLE,
  enforceDisarmedMode,
  errText,
  isBlockedProtocol,
  redactUrl,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

export const BLOCKHASH_LEADER_CACHE_SCHEMA = "apex.sol_jito.blockhash_leader_cache.v1";
export const LEADER_READ_ONLY_RPC_METHODS = Object.freeze(new Set(["getEpochInfo", "getLeaderSchedule"]));
export const DEFAULT_BLOCKHASH_REFRESH_MS = 400;
export const DEFAULT_FEE_REFRESH_MS = 2_000;
export const DEFAULT_LEADER_REFRESH_MS = 30_000;
export const DEFAULT_MAX_BLOCKHASH_AGE_MS = 5_000;
/** A blockhash is valid for 150 blocks after its own: `getLatestBlockhash` returns `lastValidBlockHeight = height + 150`. */
export const BLOCKHASH_VALIDITY_BLOCKS = 150n;
export const DEFAULT_LEADER_WINDOW_SLOTS = 2_048;
export const DEFAULT_CONTROLLER_LOOKAHEAD_SLOTS = 64;

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** Calls `fn` and always returns a promise: a synchronous throw becomes a rejection instead of escaping mid-setup. */
function started(fn) {
  try {
    return Promise.resolve(fn());
  } catch (err) {
    return Promise.reject(err);
  }
}

export class LeaderRpcError extends Error {
  constructor(message) {
    super(redactUrl(String(message)).slice(0, 240));
    this.name = "LeaderRpcError";
  }
}

function parseLeaderEndpoints(rpcUrls) {
  const list = Array.isArray(rpcUrls) ? rpcUrls : typeof rpcUrls === "string" ? rpcUrls.split(/[,\s]+/) : [];
  const out = [];
  for (const raw of list) {
    const s = String(raw ?? "").trim();
    if (!s) continue;
    let url;
    try {
      url = new URL(s);
    } catch {
      throw new RangeError(`Invalid Solana RPC URL: ${redactUrl(s)}`);
    }
    if (url.username || url.password) throw new RangeError(`Credentials in Solana RPC URL refused: ${redactUrl(s)}`);
    if (url.protocol === "https:" || (url.protocol === "http:" && LOOPBACK_HOSTS.has(url.hostname))) out.push(s);
    else throw new RangeError(`Solana RPC URL must be https (http only on loopback): ${redactUrl(s)}`);
  }
  return out;
}

/**
 * Read-only leader-schedule reader (`getEpochInfo`, `getLeaderSchedule` only). Every request re-checks the disarmed
 * posture and the 2-method allowlist BEFORE `fetch`; errors never carry an endpoint URL or token.
 */
export function createLeaderScheduleReader({ rpcUrls, timeoutMs = 4_000, fetchImpl = globalThis.fetch, env = process.env } = {}) {
  enforceDisarmedMode(env);
  const endpoints = parseLeaderEndpoints(rpcUrls);
  if (!endpoints.length) throw new RangeError("At least one Solana RPC URL is required for the leader reader");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const redactedUrls = endpoints.map((u) => redactUrl(u));
  let reqId = 0;
  let active = 0;

  async function call(method, params = []) {
    enforceDisarmedMode(env);
    if (!LEADER_READ_ONLY_RPC_METHODS.has(method)) throw new LeaderRpcError(`Method ${String(method)} is not on the leader read-only allowlist`);
    const errors = [];
    for (let offset = 0; offset < endpoints.length; offset++) {
      const idx = (active + offset) % endpoints.length;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const res = await fetchImpl(endpoints[idx], {
          method: "POST",
          headers: { "content-type": "application/json", accept: "application/json" },
          body: JSON.stringify({ jsonrpc: "2.0", id: ++reqId, method, params }),
          signal: controller.signal,
        });
        if (!res.ok) throw new Error(`HTTP ${res.status} from ${redactedUrls[idx]}`);
        const json = await res.json();
        if (!json || typeof json !== "object") throw new Error(`Malformed JSON-RPC response from ${redactedUrls[idx]}`);
        if (json.error) throw new Error(`RPC error ${json.error.code ?? "UNKNOWN"} from ${redactedUrls[idx]}`);
        active = idx;
        return json.result;
      } catch (err) {
        errors.push(`${redactedUrls[idx]}: ${errText(err, 120)}`);
      } finally {
        clearTimeout(timer);
      }
    }
    throw new LeaderRpcError(`All ${endpoints.length} leader RPC endpoint(s) failed for ${method}: ${errors.join(" | ")}`);
  }

  return {
    redactedUrls,
    call,
    async getEpochInfo(commitment = "confirmed") {
      const r = await call("getEpochInfo", [{ commitment }]);
      return {
        epoch: toStrictBigInt(r?.epoch, "epoch", { min: 0n }),
        absoluteSlot: toStrictBigInt(r?.absoluteSlot, "absoluteSlot", { min: 0n }),
        slotIndex: toStrictBigInt(r?.slotIndex, "slotIndex", { min: 0n }),
        slotsInEpoch: toStrictBigInt(r?.slotsInEpoch, "slotsInEpoch", { min: 1n }),
      };
    },
    /** `{ identity: [slotIndex, ...] }` relative to the first slot of the epoch containing `slot`. */
    async getLeaderSchedule(slot, commitment = "confirmed") {
      const s = toStrictBigInt(slot, "slot", { min: 0n, max: BigInt(Number.MAX_SAFE_INTEGER) });
      const r = await call("getLeaderSchedule", [Number(s), { commitment }]);
      if (r === null) return null;
      if (!r || typeof r !== "object" || Array.isArray(r)) throw new LeaderRpcError("Malformed getLeaderSchedule response");
      return r;
    },
  };
}

const namedRefusal = (err) => typeof err?.code === "string" && /^[A-Z][A-Z0-9_]{2,63}$/.test(err.code);

/**
 * Background chain-head cache. `rpc` is a read-only client (needs `getLatestBlockhash(commitment)`, optionally
 * `getRecentPrioritizationFees()`); `leaderReader` is optional (`getEpochInfo`, `getLeaderSchedule`). When a
 * `LeaderScheduleTipController` is supplied, every leader refresh feeds it the next `controllerLookaheadSlots` leaders.
 */
export function createBlockhashLeaderCache({
  rpc,
  leaderReader = null,
  controller = null,
  jitoValidatorIdentities = [],
  commitment = "processed",
  blockhashRefreshMs = DEFAULT_BLOCKHASH_REFRESH_MS,
  feeRefreshMs = DEFAULT_FEE_REFRESH_MS,
  leaderRefreshMs = DEFAULT_LEADER_REFRESH_MS,
  maxBlockhashAgeMs = DEFAULT_MAX_BLOCKHASH_AGE_MS,
  leaderWindowSlots = DEFAULT_LEADER_WINDOW_SLOTS,
  controllerLookaheadSlots = DEFAULT_CONTROLLER_LOOKAHEAD_SLOTS,
  nowFn = () => Date.now(),
  env = process.env,
  onError = null,
  timers = { setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval },
} = {}) {
  enforceDisarmedMode(env);
  if (!rpc || typeof rpc.getLatestBlockhash !== "function") {
    throw new TypeError("createBlockhashLeaderCache requires a read-only rpc client with getLatestBlockhash");
  }
  const intMs = (v, name, min, max) => {
    if (!Number.isSafeInteger(v) || v < min || v > max) throw new RangeError(`${name} must be an integer in [${min}, ${max}]`);
    return v;
  };
  intMs(blockhashRefreshMs, "blockhashRefreshMs", 50, 60_000);
  intMs(feeRefreshMs, "feeRefreshMs", 100, 600_000);
  intMs(leaderRefreshMs, "leaderRefreshMs", 1_000, 3_600_000);
  intMs(maxBlockhashAgeMs, "maxBlockhashAgeMs", 100, 90_000);
  intMs(leaderWindowSlots, "leaderWindowSlots", 16, 432_000);
  intMs(controllerLookaheadSlots, "controllerLookaheadSlots", 1, 4_096);
  const jitoSet = new Set([...jitoValidatorIdentities].map((s) => String(s).trim()).filter(Boolean));

  const state = {
    blockhash: null, // { blockhash, lastValidBlockHeight, contextSlot, fetchedAtMs }
    blockhashRefusalReason: null,
    currentBlockHeight: null,
    fees: null, // { samples, p50, p75, fetchedAtMs }
    feeRefusalReason: null,
    leaders: new Map(), // slot (BigInt) -> leader identity
    leaderEpoch: null,
    leaderWindow: null, // { fromSlot, toSlot, fetchedAtMs }
    lastKnownSlot: null,
  };
  const stats = {
    blockhashRefreshes: 0,
    blockhashRegressionsIgnored: 0,
    feeRefreshes: 0,
    leaderRefreshes: 0,
    leaderScheduleFetches: 0,
    controllerSlotsFed: 0,
    driftLeadersDropped: 0,
    errors: 0,
    hotPathReads: 0,
    hotPathRefusals: 0,
    lastError: null,
  };
  const inflight = { blockhash: null, fees: null, leaders: null };
  let heightInline = false; // true once getLatestBlockhash itself carried `blockHeight`
  const handles = [];
  let running = false;

  const recordError = (kind, err) => {
    stats.errors += 1;
    stats.lastError = `${kind}: ${errText(err, 160)}`;
    if (typeof onError === "function") {
      try {
        onError({ kind, error: stats.lastError });
      } catch {
        /* observer failure never breaks the cache */
      }
    }
  };

  const coalesce = (key, fn) => {
    if (inflight[key]) return inflight[key];
    inflight[key] = (async () => {
      try {
        return await fn();
      } catch (err) {
        recordError(key, err);
        return { ok: false, error: errText(err, 160) };
      } finally {
        inflight[key] = null;
      }
    })();
    return inflight[key];
  };

  async function refreshBlockhash() {
    return coalesce("blockhash", async () => {
      enforceDisarmedMode(env);
      // W69: a client that can ask >= 2 distinct providers serves only a head they confirm (sol_rpc_safety.fetchQuorumSolHead).
      // A named refusal is kept as the hot-path reason; a lie (anything but "too few providers answered") also drops the
      // previous head, so a refused provider set never keeps serving it until maxAge.
      if (typeof rpc.fetchQuorumBlockhash === "function") {
        let q;
        try {
          q = await rpc.fetchQuorumBlockhash(commitment);
        } catch (err) {
          if (namedRefusal(err)) {
            state.blockhashRefusalReason = err.code;
            if (err.code !== "HEAD_QUORUM_UNMET") state.blockhash = null;
          }
          throw err;
        }
        const prev = state.blockhash;
        if (prev && prev.contextSlot !== null && q.contextSlot < prev.contextSlot) {
          stats.blockhashRegressionsIgnored += 1;
          return { ok: true, ignored: true };
        }
        state.blockhashRefusalReason = null;
        if (state.currentBlockHeight === null || q.blockHeight > state.currentBlockHeight) state.currentBlockHeight = q.blockHeight;
        state.blockhash = Object.freeze({ blockhash: q.blockhash, lastValidBlockHeight: q.lastValidBlockHeight, contextSlot: q.contextSlot, fetchedAtMs: nowFn() });
        if (state.lastKnownSlot === null || q.contextSlot > state.lastKnownSlot) state.lastKnownSlot = q.contextSlot;
        stats.blockhashRefreshes += 1;
        return { ok: true };
      }
      // One round trip, not two: the block height is requested alongside the blockhash unless this client proved it returns
      // the height inline. Both reads are started through `started()` and awaited with `allSettled`, so a client that
      // throws synchronously, or one read failing while the other is still in flight, never leaves an unobserved promise.
      const canReadHeight = typeof rpc.getBlockHeight === "function";
      const latestRead = started(() => rpc.getLatestBlockhash(commitment));
      const heightRead = !heightInline && canReadHeight ? started(() => rpc.getBlockHeight(commitment)) : null;
      const [latestRes, heightRes] = await Promise.allSettled([latestRead, heightRead]);
      if (latestRes.status === "rejected") throw latestRes.reason;
      if (heightRes.status === "rejected") throw heightRes.reason;

      // Validate everything before any state changes: a malformed or failed refresh leaves the previous verified pair, the
      // block height and the inline-height memo exactly as they were.
      const latest = latestRes.value;
      if (!latest || typeof latest.blockhash !== "string" || !latest.blockhash) throw new Error("Malformed latest blockhash");
      const lastValidBlockHeight = toStrictBigInt(latest.lastValidBlockHeight, "lastValidBlockHeight", { min: 0n });
      const contextSlot = latest.contextSlot == null ? null : toStrictBigInt(latest.contextSlot, "contextSlot", { min: 0n });
      const inlineNow = latest.blockHeight !== undefined && latest.blockHeight !== null;
      let rawHeight = inlineNow ? latest.blockHeight : heightRes.value;
      // The inline height just disappeared and no parallel read was started: read it now (the pre-W68 sequential path).
      if (!inlineNow && heightRead === null && canReadHeight) rawHeight = await rpc.getBlockHeight(commitment);
      let height = rawHeight === null || rawHeight === undefined ? null : toStrictBigInt(rawHeight, "currentBlockHeight", { min: 0n });
      // The two reads are separate calls, and a load-balanced endpoint may answer them from different slots. A height read
      // from an older slot than the blockhash would overstate the blocks left, so it is floored at the height the blockhash
      // response itself implies (`lastValidBlockHeight` is its own block height + 150). A height from a newer slot only
      // understates the blocks left. Either way the margin errs short, never long.
      if (height !== null) {
        const impliedHeight = lastValidBlockHeight > BLOCKHASH_VALIDITY_BLOCKS ? lastValidBlockHeight - BLOCKHASH_VALIDITY_BLOCKS : 0n;
        if (impliedHeight > height) height = impliedHeight;
      }
      const prev = state.blockhash;
      if (prev && contextSlot !== null && prev.contextSlot !== null && contextSlot < prev.contextSlot) {
        // A lagging endpoint never rolls the cache back, and nothing that came with its answer is kept: the height read in
        // the same refresh is dropped with it. The cached pair stays bounded by `maxBlockhashAgeMs` until a current answer.
        stats.blockhashRegressionsIgnored += 1;
        return { ok: true, ignored: true };
      }

      // Commit: synchronous from here, so readers see the old state or the new one, never a mix.
      heightInline = inlineNow;
      if (height !== null && (state.currentBlockHeight === null || height > state.currentBlockHeight)) state.currentBlockHeight = height;
      state.blockhash = Object.freeze({ blockhash: latest.blockhash, lastValidBlockHeight, contextSlot, fetchedAtMs: nowFn() });
      if (contextSlot !== null && (state.lastKnownSlot === null || contextSlot > state.lastKnownSlot)) state.lastKnownSlot = contextSlot;
      stats.blockhashRefreshes += 1;
      return { ok: true };
    });
  }

  async function refreshFees() {
    return coalesce("fees", async () => {
      enforceDisarmedMode(env);
      if (typeof rpc.fetchQuorumPrioritizationFees === "function") {
        let q;
        try {
          q = await rpc.fetchQuorumPrioritizationFees();
        } catch (err) {
          if (namedRefusal(err)) {
            state.feeRefusalReason = err.code;
            state.fees = null;
          }
          throw err;
        }
        state.feeRefusalReason = null;
        state.fees = Object.freeze({ samples: q.recentFeeSamples, p50: q.p50MicroLamportsPerCu, p75: q.p75MicroLamportsPerCu, fetchedAtMs: nowFn() });
        stats.feeRefreshes += 1;
        return { ok: true };
      }
      if (typeof rpc.getRecentPrioritizationFees !== "function") return { ok: false, skipped: true };
      const rows = await rpc.getRecentPrioritizationFees([]);
      const sorted = (Array.isArray(rows) ? rows : [])
        .map((r) => toStrictBigInt(r?.prioritizationFee, "prioritizationFee", { min: 0n }))
        .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
      const pick = (num, den) => (sorted.length ? sorted[Math.floor(((sorted.length - 1) * num) / den)] : 0n);
      state.feeRefusalReason = null;
      state.fees = Object.freeze({ samples: sorted.length, p50: pick(1, 2), p75: pick(3, 4), fetchedAtMs: nowFn() });
      stats.feeRefreshes += 1;
      return { ok: true };
    });
  }

  function feedController(fromSlot) {
    if (!controller || typeof controller.updateLeaderSchedule !== "function") return 0;
    const entries = [];
    for (let s = fromSlot; s < fromSlot + BigInt(controllerLookaheadSlots); s++) {
      const leader = state.leaders.get(s);
      if (leader) entries.push({ slot: s, leaderPubkey: leader, jitoBamEnabled: jitoSet.has(leader) });
    }
    if (!entries.length) return 0;
    controller.updateLeaderSchedule(entries);
    stats.controllerSlotsFed += entries.length;
    return entries.length;
  }

  async function refreshLeaderSchedule() {
    return coalesce("leaders", async () => {
      enforceDisarmedMode(env);
      if (!leaderReader) return { ok: false, skipped: true };
      const info = await leaderReader.getEpochInfo(commitment === "processed" ? "confirmed" : commitment);
      const current = info.absoluteSlot;
      if (state.lastKnownSlot === null || current > state.lastKnownSlot) state.lastKnownSlot = current;
      const windowLow = state.leaderWindow ? state.leaderWindow.toSlot - current : -1n;
      const needFetch =
        state.leaderEpoch !== info.epoch || !state.leaderWindow || windowLow < BigInt(Math.max(controllerLookaheadSlots * 2, 64));
      if (needFetch) {
        const schedule = await leaderReader.getLeaderSchedule(current, "confirmed");
        if (!schedule) throw new Error("Leader schedule unavailable for the current epoch");
        const epochStart = current - info.slotIndex;
        const toSlot = current + BigInt(leaderWindowSlots);
        const next = new Map();
        for (const [identity, indexes] of Object.entries(schedule)) {
          if (!Array.isArray(indexes)) throw new Error("Malformed leader schedule entry");
          if (isBlockedProtocol(identity)) {
            stats.driftLeadersDropped += 1;
            continue;
          }
          for (const raw of indexes) {
            const slot = epochStart + toStrictBigInt(raw, "leader slot index", { min: 0n });
            if (slot >= current && slot < toSlot) next.set(slot, identity);
          }
        }
        state.leaders = next;
        state.leaderEpoch = info.epoch;
        state.leaderWindow = Object.freeze({ fromSlot: current, toSlot, fetchedAtMs: nowFn() });
        stats.leaderScheduleFetches += 1;
      }
      for (const slot of state.leaders.keys()) if (slot < current) state.leaders.delete(slot);
      const fed = feedController(current);
      stats.leaderRefreshes += 1;
      return { ok: true, fetched: needFetch, fed };
    });
  }

  const refreshAll = () => Promise.all([refreshBlockhash(), refreshFees(), refreshLeaderSchedule()]);

  return {
    refreshBlockhash,
    refreshFees,
    refreshLeaderSchedule,
    refreshAll,
    get running() {
      return running;
    },
    /** Starts the background loops (first refresh immediately). Idempotent. */
    start() {
      enforceDisarmedMode(env);
      if (running) return this;
      running = true;
      const every = (ms, fn) => {
        const h = timers.setInterval(() => {
          void fn();
        }, ms);
        h?.unref?.();
        handles.push(h);
      };
      every(blockhashRefreshMs, refreshBlockhash);
      every(feeRefreshMs, refreshFees);
      if (leaderReader) every(leaderRefreshMs, refreshLeaderSchedule);
      void refreshAll();
      return this;
    },
    stop() {
      running = false;
      while (handles.length) timers.clearInterval(handles.pop());
      return this.snapshot();
    },
    /** Zero-RTT synchronous blockhash read; fails closed when missing or older than `maxAgeMs`. */
    getBlockhash({ nowMs = nowFn(), maxAgeMs = maxBlockhashAgeMs } = {}) {
      stats.hotPathReads += 1;
      const bh = state.blockhash;
      if (!bh) {
        stats.hotPathRefusals += 1;
        return { ok: false, reason: state.blockhashRefusalReason ?? "BLOCKHASH_UNAVAILABLE" };
      }
      const ageMs = nowMs - bh.fetchedAtMs;
      if (!Number.isFinite(ageMs) || ageMs < 0 || ageMs > maxAgeMs) {
        stats.hotPathRefusals += 1;
        return { ok: false, reason: ageMs < 0 ? "BLOCKHASH_CLOCK_SKEW" : "BLOCKHASH_STALE", ageMs };
      }
      if (state.currentBlockHeight === null || state.currentBlockHeight > bh.lastValidBlockHeight) {
        stats.hotPathRefusals += 1;
        return { ok: false, reason: state.currentBlockHeight === null ? "BLOCK_HEIGHT_UNAVAILABLE" : "BLOCKHASH_EXPIRED", ageMs };
      }
      return { ok: true, reason: "OK", ageMs, ...bh, currentBlockHeight: state.currentBlockHeight };
    },
    /** Zero-RTT synchronous leader lookup for `slot` (fails closed when unknown). */
    getLeader(slot) {
      stats.hotPathReads += 1;
      let s;
      try {
        s = toStrictBigInt(slot, "slot", { min: 0n });
      } catch {
        stats.hotPathRefusals += 1;
        return { ok: false, reason: "INVALID_SLOT" };
      }
      const leader = state.leaders.get(s);
      if (!leader) {
        stats.hotPathRefusals += 1;
        return { ok: false, reason: "LEADER_UNKNOWN", slot: s };
      }
      return { ok: true, reason: "OK", slot: s, leaderPubkey: leader, jitoBamEnabled: jitoSet.has(leader) };
    },
    /** Next `count` known leaders from `fromSlot` (inclusive). */
    getUpcomingLeaders(fromSlot, count = 16) {
      const start = toStrictBigInt(fromSlot, "fromSlot", { min: 0n });
      const out = [];
      for (let s = start; out.length < count && s < start + BigInt(Math.max(count * 8, 64)); s++) {
        const leader = state.leaders.get(s);
        if (leader) out.push({ slot: s, leaderPubkey: leader, jitoBamEnabled: jitoSet.has(leader) });
      }
      return out;
    },
    /** Zero-RTT synchronous fee-status lookup. */
    getFees() {
      if (state.feeRefusalReason) return { ok: false, reason: state.feeRefusalReason };
      if (!state.fees) return { ok: false, reason: "FEES_UNAVAILABLE" };
      return { ok: true, reason: "OK", ...state.fees };
    },
    /**
     * Why the priced head is (not) served: the blockhash refusal, the fee refusal, or FEE_QUORUM_NOT_READY while no fee
     * read has succeeded yet (W69 #818 round 3: a confirmed blockhash alone is never a priced head).
     */
    chainHeadStatus({ nowMs = nowFn() } = {}) {
      const bh = this.getBlockhash({ nowMs });
      if (!bh.ok) return { ok: false, reason: bh.reason };
      if (state.feeRefusalReason !== null) return { ok: false, reason: state.feeRefusalReason };
      if (!state.fees) return { ok: false, reason: "FEE_QUORUM_NOT_READY" };
      return { ok: true, reason: "OK", bh, fees: state.fees };
    },
    /** Chain head in `runScanOnce`'s `rpcHead` shape, from cache (null unless chainHeadStatus is ok). */
    getChainHead({ nowMs = nowFn() } = {}) {
      const st = this.chainHeadStatus({ nowMs });
      if (!st.ok) return null;
      const { bh, fees } = st;
      return {
        slot: bh.contextSlot ?? state.lastKnownSlot ?? 0n,
        blockhash: bh.blockhash,
        blockHeight: bh.currentBlockHeight,
        lastValidBlockHeight: bh.lastValidBlockHeight,
        recentFeeSamples: fees.samples,
        p50MicroLamportsPerCu: fees.p50,
        p75MicroLamportsPerCu: fees.p75,
        cached: true,
        blockhashAgeMs: bh.ageMs,
      };
    },
    snapshot({ nowMs = nowFn() } = {}) {
      const bh = state.blockhash;
      return {
        schema: BLOCKHASH_LEADER_CACHE_SCHEMA,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        running,
        commitment,
        refreshMs: { blockhash: blockhashRefreshMs, fees: feeRefreshMs, leaders: leaderRefreshMs },
        maxBlockhashAgeMs,
        blockhash: bh
          ? { contextSlot: bh.contextSlot?.toString() ?? null, ageMs: nowMs - bh.fetchedAtMs, fresh: nowMs >= bh.fetchedAtMs && nowMs - bh.fetchedAtMs <= maxBlockhashAgeMs && state.currentBlockHeight !== null && state.currentBlockHeight <= bh.lastValidBlockHeight }
          : null,
        fees: state.fees ? { samples: state.fees.samples, p50: state.fees.p50.toString(), p75: state.fees.p75.toString() } : null,
        leaders: {
          known: state.leaders.size,
          epoch: state.leaderEpoch?.toString() ?? null,
          windowFrom: state.leaderWindow?.fromSlot.toString() ?? null,
          windowTo: state.leaderWindow?.toSlot.toString() ?? null,
          jitoValidators: jitoSet.size,
        },
        stats: { ...stats },
      };
    },
  };
}
