/**
 * APEX MEV kit v3.0 — ultra-low-latency transport layer (ADDITIVE: the sealed v2.5 kit and mev_bot/launch_lock.json
 * are untouched and still verify (the lock seals v3 too since Wave 67); v3 imports the sealed modules read-only and never edits them).
 *
 * What this module fixes from the 2026-12-01 latency audit (each item is unit-tested in test/unit/v3_*.test.mjs):
 *   1. ethers v6 batch stall: every ethers.JsonRpcProvider v3 builds uses FAST_PROVIDER_OPTIONS
 *      ({ staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1 }); the v2.5 hyperevm_ws_keeper.mjs provider omitted
 *      batchMaxCount: 1, so its pre-send reads waited in ethers' batch window.
 *   2. RTT #1: parseNewHead() reads number / timestamp / baseFeePerGas / gasLimit straight out of the WS
 *      eth_subscribe("newHeads") payload; makeHeaderRpc() answers eth_getBlockByNumber("latest", false) from that header
 *      (zero round trips) while it is fresh, and falls back to the network otherwise.
 *   3. blocking HTTPS reads: createSnapshotRefresher() refreshes allMids (and anything else slow) on a background timer
 *      and swaps an immutable snapshot atomically; a reader never awaits the network and a stale snapshot reads as
 *      none (fail closed).
 *   5. nonce: createFastBroadcastProvider() keeps the operator nonce in memory. A pre-send asks the chain for ONE count
 *      (eth_getTransactionCount "pending") inside the same single micro-batched round trip as the head, balance and
 *      re-simulation; "latest" is served from the cache when the pending count equals it, and is re-read only on a
 *      mismatch (an unknown pending transaction then still trips the sealed breaker exactly as in v2.5).
 *   6. multi-RPC broadcast: broadcastRawTx() sends the signed transaction to EVERY verified endpoint at once and returns
 *      on the first that accepts it (Promise.any); an endpoint that answers another hash is never trusted. Every log and
 *      error line goes through redactUrl / sanitizeLogText, and armed endpoints must be https:// (or loopback http://),
 *      websockets wss:// (or loopback ws://), never with userinfo.
 *
 * Safety invariants kept from v2.5: "lookup first, never blindly resend" (a failed broadcast is looked up on every
 * endpoint; only an answer of "not known" from ALL of them is a plain failed send, anything else is ambiguous); a
 * receipt counts only when isValidMinedReceipt() accepts it for that exact hash; nothing here reads a key.
 */

import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { ethers } from "ethers";
import { CHAIN_ID, redactUrl, errText, sanitizeLogText, sleep } from "../hyperevm_common.mjs";
import { isValidMinedReceipt } from "../felix_cdp_keeper.mjs";

export const V3_KIT_VERSION = "3.0";
/** Every ethers JsonRpcProvider v3 creates: no network detection, no response cache, no batch window. */
export const FAST_PROVIDER_OPTIONS = Object.freeze({ staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1 });
export const DEFAULT_MAX_HEAD_SERVE_MS = 2_000;

const HEX_QTY = /^0x[0-9a-fA-F]{1,64}$/;
const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const lc = (a) => String(a ?? "").toLowerCase();

// ---------------------------------------------------------------------------------------------------------------
// Armed endpoint policy
// ---------------------------------------------------------------------------------------------------------------
/** Loopback hosts that may use plain http:// / ws:// (a local node or an SSH tunnel). */
export function isLoopbackHost(hostname) {
  const h = lc(hostname);
  return h === "localhost" || h === "[::1]" || h === "::1" || /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(h);
}

/**
 * Why `url` may not carry armed traffic, or null when it may: https:// (wss:// for websockets) anywhere, plain
 * http:// (ws://) only to a loopback host, never userinfo (user:pass@). The URL itself is never part of the answer.
 */
export function armedUrlProblem(url, { ws = false } = {}) {
  let u;
  try {
    u = new URL(String(url ?? "").trim());
  } catch {
    return "NOT_A_URL";
  }
  if (u.username || u.password) return "USERINFO_NOT_ALLOWED";
  const secure = ws ? "wss:" : "https:";
  const plain = ws ? "ws:" : "http:";
  if (u.protocol === secure) return u.hostname ? null : "NO_HOST";
  if (u.protocol === plain) return isLoopbackHost(u.hostname) ? null : "PLAINTEXT_NON_LOOPBACK";
  return "SCHEME_NOT_ALLOWED";
}

export function isArmedSafeUrl(url, opts = {}) {
  return armedUrlProblem(url, opts) === null;
}

/** Throws (with the URL redacted) unless every URL passes armedUrlProblem(); returns the trimmed list. */
export function assertArmedUrls(urls, { ws = false, what = "RPC" } = {}) {
  const list = (Array.isArray(urls) ? urls : [urls]).map((s) => String(s ?? "").trim()).filter(Boolean);
  if (!list.length) throw new Error(`armed ${what}: no endpoint configured`);
  for (const u of list) {
    const p = armedUrlProblem(u, { ws });
    if (p) {
      throw new Error(`armed ${what} endpoint ${redactUrl(u)} refused: ${p} (${ws ? "wss:// or loopback ws://" : "https:// or loopback http://"} only, no user:pass@)`);
    }
  }
  return list;
}

/** An ethers v6 JsonRpcProvider with FAST_PROVIDER_OPTIONS (armed: the URL must pass the armed policy first). */
export function makeFastProvider(url, { armed = false, ethersLib = ethers } = {}) {
  if (armed) assertArmedUrls([url]);
  return new ethersLib.JsonRpcProvider(url, CHAIN_ID, { ...FAST_PROVIDER_OPTIONS });
}

// ---------------------------------------------------------------------------------------------------------------
// JSON-RPC clients
// ---------------------------------------------------------------------------------------------------------------
function transportError(message, { network = false, rateLimited = false } = {}) {
  const e = new Error(sanitizeLogText(message).slice(0, 200));
  e.transport = true;
  e.network = network;
  if (rateLimited) e.rateLimited = true;
  return e;
}

/** An Error from a JSON-RPC error object: the message is sanitized, code and revert data are kept as they are. */
function rpcError(obj) {
  const e = new Error(sanitizeLogText(String(obj?.message ?? "rpc error")).slice(0, 200));
  e.code = obj?.code;
  e.data = obj?.data;
  return e;
}

/** The Error a failed batch item becomes (transport flags kept, so a failover layer can tell an outage from an answer). */
export function errorFromItem(r) {
  const err = r?.error || {};
  const e = new Error(sanitizeLogText(String(err.message ?? "rpc error")).slice(0, 200));
  if (err.code !== undefined) e.code = err.code;
  if (err.data !== undefined) e.data = err.data;
  if (err.transport) {
    e.transport = true;
    e.network = err.network !== false;
  }
  return e;
}

/**
 * A latency-first JSON-RPC client over one endpoint with an injectable fetch (tests count its POSTs). call() sends one
 * request; batch() sends ONE POST per `maxBatch` requests (chunks in parallel) and answers in rpc.batch's
 * { ok, result } / { ok: false, error } shape, aligned with the input; an item the endpoint left out is { ok: false }
 * (fail closed). An endpoint that answers a batch with a single object stops being batched (single calls from then
 * on). No backoff sleeps on the hot path: `retries` (default 0) re-sends only after a transport failure.
 */
export function makeFastRpc(url, { fetchImpl = globalThis.fetch, timeoutMs = 2_500, maxBatch = 40, retries = 0, userAgent = `APEX-MEV/${V3_KIT_VERSION}` } = {}) {
  const target = String(url ?? "").trim();
  if (!target) throw new Error("makeFastRpc needs a URL");
  if (typeof fetchImpl !== "function") throw new Error("makeFastRpc needs fetch");
  const redacted = redactUrl(target);
  const size = Math.max(1, Math.floor(Number(maxBatch) || 1));
  const stats = { posts: 0, requests: 0 };
  let id = 1;
  let batchOk = true;

  async function postOnce(body) {
    stats.posts += 1;
    let res;
    try {
      res = await fetchImpl(target, {
        method: "POST",
        headers: { "Content-Type": "application/json", "User-Agent": userAgent },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (err) {
      throw transportError(`RPC transport error: ${errText(err, 120)}`, { network: true });
    }
    let text;
    try {
      text = await res.text();
    } catch (err) {
      throw transportError(`RPC body read error: ${errText(err, 120)}`, { network: true });
    }
    if (res.status === 429 || text.includes('"code":-32005') || /rate limited/i.test(text)) {
      throw transportError(`RPC ${res.status}: rate limited`, { network: true, rateLimited: true });
    }
    try {
      return JSON.parse(text);
    } catch {
      throw transportError(`RPC ${res.status}: the answer is not JSON`, { network: !(res.status > 0 && res.status < 500) });
    }
  }

  async function post(body) {
    for (let attempt = 0; ; attempt++) {
      try {
        return await postOnce(body);
      } catch (err) {
        if (!err?.network || attempt >= retries) throw err;
        await sleep(25 * (attempt + 1));
      }
    }
  }

  async function callInner(method, params) {
    const out = await post({ jsonrpc: "2.0", id: id++, method, params: params ?? [] });
    if (!out || typeof out !== "object" || Array.isArray(out)) throw transportError("RPC answered a malformed body");
    if (out.error) throw rpcError(out.error);
    if (!("result" in out)) throw transportError("RPC answer has no result");
    return out.result;
  }

  async function call(method, params = []) {
    stats.requests += 1;
    return callInner(method, params);
  }

  async function single(req) {
    try {
      return { ok: true, result: await callInner(req[0], req[1]) };
    } catch (err) {
      return { ok: false, error: { message: err.message, code: err.code, data: err.data, transport: Boolean(err.transport), network: Boolean(err.network) } };
    }
  }

  /** One POST for these requests; null when the endpoint refused to batch (the caller sends them one by one). */
  async function chunk(reqs) {
    const body = reqs.map(([m, p]) => ({ jsonrpc: "2.0", id: id++, method: m, params: p ?? [] }));
    let out;
    try {
      out = await post(body);
    } catch (err) {
      return reqs.map(() => ({ ok: false, error: { message: err.message, transport: true, network: Boolean(err.network) } }));
    }
    if (!Array.isArray(out)) {
      batchOk = false;
      return null;
    }
    const byId = new Map(out.filter((r) => r && typeof r === "object").map((r) => [r.id, r]));
    return body.map((b) => {
      const r = byId.get(b.id);
      if (!r) return { ok: false, error: { message: "missing from the batch answer", missing: true } };
      if (r.error) return { ok: false, error: { message: sanitizeLogText(String(r.error.message ?? "rpc error")).slice(0, 200), code: r.error.code, data: r.error.data } };
      return "result" in r ? { ok: true, result: r.result } : { ok: false, error: { message: "malformed batch item" } };
    });
  }

  async function batch(reqs) {
    if (!reqs?.length) return [];
    stats.requests += reqs.length;
    if (reqs.length === 1 || !batchOk) {
      const out = [];
      for (const r of reqs) out.push(await single(r));
      return out;
    }
    const parts = [];
    for (let i = 0; i < reqs.length; i += size) parts.push(reqs.slice(i, i + size));
    const answers = await Promise.all(parts.map((p) => (p.length === 1 ? single(p[0]).then((x) => [x]) : chunk(p))));
    const out = [];
    for (let i = 0; i < parts.length; i++) {
      if (answers[i]) out.push(...answers[i]);
      else for (const r of parts[i]) out.push(await single(r));
    }
    return out;
  }

  return { call, batch, url: target, redacted, stats: () => ({ ...stats }) };
}

/**
 * Zero-stall micro-batching over any rpc with batch(): every call() issued in the same macrotask (including the
 * microtask hops of async helpers) leaves in ONE base.batch() (one POST per `maxBatch`) flushed by setImmediate, with
 * no timer window (ethers' default batch waits 10 ms). A failed item rejects its own call with the revert data, code
 * and transport flags kept, so the sealed decoders (revertDataOf, simulate) read it exactly as from a direct call.
 */
export function makeMicroBatchRpc(base, { maxBatch = 40, schedule = setImmediate } = {}) {
  if (!base || typeof base.batch !== "function") throw new Error("makeMicroBatchRpc needs an rpc with batch()");
  const size = Math.max(1, Math.floor(Number(maxBatch) || 1));
  let queue = [];
  let scheduled = false;
  const stats = { flushes: 0, requests: 0, posts: 0 };

  function settle(part, res) {
    part.forEach((x, j) => {
      const r = res?.[j];
      if (r?.ok) x.resolve(r.result);
      else x.reject(errorFromItem(r || { error: { message: "missing from the batch answer" } }));
    });
  }

  function flush() {
    scheduled = false;
    const q = queue;
    queue = [];
    if (!q.length) return;
    stats.flushes += 1;
    for (let i = 0; i < q.length; i += size) {
      const part = q.slice(i, i + size);
      stats.posts += 1;
      Promise.resolve()
        .then(() => base.batch(part.map((x) => x.req)))
        .then((res) => settle(part, res), (err) => part.forEach((x) => x.reject(err instanceof Error ? err : new Error(String(err)))));
    }
  }

  function enqueue(req) {
    return new Promise((resolve, reject) => {
      queue.push({ req, resolve, reject });
      stats.requests += 1;
      if (!scheduled) {
        scheduled = true;
        schedule(flush);
      }
    });
  }

  return {
    call: (method, params = []) => enqueue([method, params]),
    batch: (reqs) => Promise.all((reqs || []).map((r) => enqueue(r).then(
      (result) => ({ ok: true, result }),
      (err) => ({ ok: false, error: { message: err.message, code: err.code, data: err.data, transport: Boolean(err.transport), network: Boolean(err.network) } }),
    ))),
    get url() { return base.url; },
    get redacted() { return base.redacted; },
    stats: () => ({ ...stats }),
    flushNow: flush,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// newHeads: the header is the gas context (no eth_getBlockByNumber round trip)
// ---------------------------------------------------------------------------------------------------------------
/**
 * A block header as { number, timestamp, baseFeePerGas, gasLimit, hash } (numbers for the first two, BigInt or null for
 * the fees, a lowercase hash or null), or null. Strict: number and timestamp must be clean positive hex quantities, and
 * baseFeePerGas / gasLimit, when present, clean hex quantities (a malformed field rejects the whole header).
 */
export function headFromBlock(h) {
  if (!h || typeof h !== "object" || Array.isArray(h)) return null;
  const q = (v) => (typeof v === "string" && HEX_QTY.test(v) ? BigInt(v) : null);
  const number = q(h.number);
  const timestamp = q(h.timestamp);
  if (number == null || timestamp == null || number <= 0n || timestamp <= 0n) return null;
  if (number > BigInt(Number.MAX_SAFE_INTEGER) || timestamp > BigInt(Number.MAX_SAFE_INTEGER)) return null;
  let baseFeePerGas = null;
  if (h.baseFeePerGas != null) {
    baseFeePerGas = q(h.baseFeePerGas);
    if (baseFeePerGas == null) return null;
  }
  let gasLimit = null;
  if (h.gasLimit != null) {
    gasLimit = q(h.gasLimit);
    if (gasLimit == null) return null;
  }
  const hash = typeof h.hash === "string" && HASH_RE.test(h.hash) ? h.hash.toLowerCase() : null;
  return { number: Number(number), timestamp: Number(timestamp), baseFeePerGas, gasLimit, hash };
}

/**
 * The header inside one WS frame of an eth_subscribe("newHeads") stream (string, Buffer or parsed object), or null.
 * With `subscriptionId`, a notification for any other subscription is ignored.
 */
export function parseNewHead(message, { subscriptionId = null } = {}) {
  let j = message;
  if (typeof message === "string" || Buffer.isBuffer(message)) {
    try {
      j = JSON.parse(String(message));
    } catch {
      return null;
    }
  }
  if (!j || typeof j !== "object" || j.method !== "eth_subscription") return null;
  const p = j.params;
  if (!p || typeof p !== "object") return null;
  if (subscriptionId != null && p.subscription !== subscriptionId) return null;
  return headFromBlock(p.result);
}

/**
 * The newest header seen. Never moves backwards (an older number is ignored); the same number with another hash
 * replaces it (a reorg at the tip, counted). blockLike() is what eth_getBlockByNumber("latest", false) would answer
 * for the fields the sealed gas contexts read, ONLY while the header is fresh (received within maxServeMs) and carries
 * baseFeePerGas and gasLimit; otherwise null and the caller asks the network.
 */
export function createHeadTracker({ now = () => Date.now(), maxServeMs = DEFAULT_MAX_HEAD_SERVE_MS } = {}) {
  let head = null;
  let receivedAt = 0;
  const stats = { heads: 0, ignored: 0, reorgs: 0, served: 0, fallbacks: 0 };
  function update(h) {
    if (!h || !Number.isSafeInteger(h.number)) return false;
    if (head && h.number < head.number) {
      stats.ignored += 1;
      return false;
    }
    if (head && h.number === head.number) {
      if (h.hash && head.hash && h.hash === head.hash) {
        stats.ignored += 1;
        return false;
      }
      stats.reorgs += 1;
    }
    head = Object.freeze({ ...h });
    receivedAt = now();
    stats.heads += 1;
    return true;
  }
  const fresh = () => head != null && now() - receivedAt <= maxServeMs;
  function blockLike() {
    if (!fresh() || head.baseFeePerGas == null || head.gasLimit == null) return null;
    return {
      number: ethers.toQuantity(head.number),
      timestamp: ethers.toQuantity(head.timestamp),
      baseFeePerGas: ethers.toQuantity(head.baseFeePerGas),
      gasLimit: ethers.toQuantity(head.gasLimit),
      hash: head.hash,
      source: "newHeads",
    };
  }
  return {
    update, fresh, blockLike,
    latest: () => head,
    ageMs: () => (head ? now() - receivedAt : null),
    noteServed: () => { stats.served += 1; },
    noteFallback: () => { stats.fallbacks += 1; },
    stats: () => ({ ...stats }),
  };
}

/**
 * The rpc with eth_getBlockByNumber("latest", false) answered from the newHeads header while it is fresh (zero round
 * trips); every other request (and a stale or incomplete header) goes to `rpc` unchanged.
 */
export function makeHeaderRpc(rpc, tracker) {
  const latestHead = (m, p) => m === "eth_getBlockByNumber" && Array.isArray(p) && p[0] === "latest" && (p[1] === false || p[1] === undefined);
  return {
    async call(method, params = []) {
      if (latestHead(method, params)) {
        const b = tracker.blockLike();
        if (b) {
          tracker.noteServed();
          return b;
        }
        tracker.noteFallback();
      }
      return rpc.call(method, params);
    },
    batch: (reqs) => rpc.batch(reqs),
    get url() { return rpc.url; },
    get redacted() { return rpc.redacted; },
    get urls() { return rpc.urls; },
    activeIndex: () => (typeof rpc.activeIndex === "function" ? rpc.activeIndex() : 0),
    base: rpc,
  };
}

/** The rpc with every call() and batch() counted (one count = one request the client sends; telemetry only). */
export function makeCountingRpc(rpc) {
  let calls = 0;
  let batches = 0;
  return {
    call(method, params = []) {
      calls += 1;
      return rpc.call(method, params);
    },
    batch(reqs) {
      batches += 1;
      return rpc.batch(reqs);
    },
    get url() { return rpc.url; },
    get redacted() { return rpc.redacted; },
    get urls() { return rpc.urls; },
    activeIndex: () => (typeof rpc.activeIndex === "function" ? rpc.activeIndex() : 0),
    count: () => calls + batches,
    counts: () => ({ calls, batches }),
    base: rpc,
  };
}

/**
 * The WS newHeads stream: subscribes on open, delivers each header of ITS subscription (heads before the subscription
 * id is known, or for another id, are ignored) to onHead, and reconnects with exponential backoff after a close. The
 * URL only ever appears redacted in onStatus events. { ok: false } when no WebSocket implementation exists.
 */
export function subscribeNewHeads({ url, WebSocketImpl = globalThis.WebSocket, onHead, onStatus = () => {}, minBackoffMs = 500, maxBackoffMs = 15_000, silentTimeoutMs = 15_000, timers = { setTimeout, clearTimeout } }) {
  if (typeof WebSocketImpl !== "function") return { ok: false, reason: "NO_WEBSOCKET", close() {}, subscriptionId: () => null };
  const status = (ev) => {
    try {
      onStatus({ ...ev, url: redactUrl(url) });
    } catch {
      // telemetry only
    }
  };
  let ws = null;
  let closed = false;
  let backoff = minBackoffMs;
  let subId = null;
  let reqId = 1;
  let timer = null;
  let silent = null;
  function schedule() {
    if (closed) return;
    const d = backoff;
    backoff = Math.min(maxBackoffMs, backoff * 2);
    timer = timers.setTimeout(connect, d);
    timer?.unref?.();
    status({ event: "reconnect_scheduled", inMs: d });
  }
  // an open socket that delivers no head for silentTimeoutMs is dropped and replaced (never a silent fall-back to polling)
  function watchSilence(sock) {
    if (!(silentTimeoutMs > 0)) return;
    if (silent) timers.clearTimeout(silent);
    silent = timers.setTimeout(() => {
      silent = null;
      if (closed || ws !== sock) return;
      ws = null;                                        // its late close event no longer schedules a second reconnect
      status({ event: "silent_timeout", silentMs: silentTimeoutMs });
      try { sock.close(); } catch { /* replaced anyway */ }
      schedule();
    }, silentTimeoutMs);
    silent?.unref?.();
  }
  function connect() {
    if (closed) return;
    subId = null;
    const myReq = reqId++;
    let sock;
    try {
      sock = new WebSocketImpl(url);
    } catch {
      schedule();
      return;
    }
    ws = sock;
    watchSilence(sock);
    sock.addEventListener("open", () => {
      if (closed || ws !== sock) return;                // a replaced socket never resets backoff or subscribes
      backoff = minBackoffMs;
      try {
        sock.send(JSON.stringify({ jsonrpc: "2.0", id: myReq, method: "eth_subscribe", params: ["newHeads"] }));
      } catch {
        // the close handler reconnects
      }
      status({ event: "open" });
    });
    sock.addEventListener("message", (ev) => {
      if (closed || ws !== sock) return;                // nor sets the subscription id or delivers a head
      let j;
      try {
        const raw = typeof ev?.data === "string" ? ev.data : Buffer.from(ev?.data ?? "").toString("utf-8");
        j = JSON.parse(raw);
      } catch {
        return;
      }
      if (j && j.id === myReq) {
        if (typeof j.result === "string") {
          subId = j.result;
          status({ event: "subscribed" });
        } else {
          status({ event: "subscribe_error", code: j.error?.code ?? null });
          try {
            sock.close();
          } catch {
            // the close handler reconnects
          }
        }
        return;
      }
      if (subId == null) return;
      const head = parseNewHead(j, { subscriptionId: subId });
      if (head) {
        if (ws === sock) watchSilence(sock);
        try {
          onHead(head);
        } catch {
          // a failing consumer must not kill the stream
        }
      }
    });
    sock.addEventListener("close", () => {
      if (ws !== sock) return;                          // a socket already replaced by the silence watchdog
      ws = null;
      if (silent) timers.clearTimeout(silent);
      silent = null;
      status({ event: "close" });
      schedule();
    });
    sock.addEventListener("error", () => {});
  }
  connect();
  return {
    ok: true,
    close() {
      closed = true;
      if (timer) timers.clearTimeout(timer);
      if (silent) timers.clearTimeout(silent);
      try {
        ws?.close();
      } catch {
        // closing anyway
      }
    },
    subscriptionId: () => subId,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Background snapshots (atomic swap; readers never await)
// ---------------------------------------------------------------------------------------------------------------
/**
 * A value refreshed in the background. refresh() is single-flight (a refresh while one runs joins it); each success
 * swaps in a new frozen snapshot in one assignment. get() and value() are synchronous: value() is null when there is no
 * snapshot or it is older than maxAgeMs (fail closed: stale prices are no prices), and a failed refresh keeps the
 * previous snapshot only until it ages out.
 */
export function createSnapshotRefresher({ name = "snapshot", load, intervalMs = 3_000, maxAgeMs = 20_000, now = () => Date.now(), timers = { setInterval, clearInterval }, onError = () => {} }) {
  if (typeof load !== "function") throw new Error(`snapshot ${name} needs a load()`);
  let snap = null;
  let inflight = null;
  let timer = null;
  let lastError = null;
  const stats = { loads: 0, errors: 0 };
  function refresh() {
    if (inflight) return inflight;
    inflight = (async () => {
      try {
        const v = await load();
        snap = Object.freeze({ value: v && typeof v === "object" ? Object.freeze(v) : v, at: now() });
        stats.loads += 1;
        lastError = null;
      } catch (err) {
        stats.errors += 1;
        lastError = errText(err, 120);
        try {
          onError(err);
        } catch {
          // telemetry only
        }
      } finally {
        inflight = null;
      }
      return snap;
    })();
    return inflight;
  }
  function get() {
    if (!snap) return { value: null, at: 0, ageMs: null, fresh: false };
    const ageMs = now() - snap.at;
    return { value: snap.value, at: snap.at, ageMs, fresh: ageMs <= maxAgeMs };
  }
  return {
    name,
    refresh,
    get,
    value: () => {
      const g = get();
      return g.fresh ? g.value : null;
    },
    start() {
      if (timer) return;
      refresh();
      timer = timers.setInterval(() => {
        refresh();
      }, intervalMs);
      timer?.unref?.();
    },
    stop() {
      if (timer) timers.clearInterval(timer);
      timer = null;
    },
    stats: () => ({ ...stats, lastError, inflight: Boolean(inflight) }),
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Parallel multi-RPC broadcast and lookups
// ---------------------------------------------------------------------------------------------------------------
// An endpoint that already holds this exact transaction answers with one of these: it is accepted.
const ALREADY_KNOWN = /already known|known transaction|already imported|already exists|already in (?:the )?(?:mempool|pool)/i;

/** An allowlisted code for a broadcast rejection (untrusted RPC text is classified, never copied). */
export function broadcastErrorCode(err) {
  const msg = String(err?.message ?? "");
  if (err?.code === "HASH_MISMATCH") return "HASH_MISMATCH";
  if (err?.rateLimited) return "RPC_RATE_LIMITED";
  if (err?.transport) return "RPC_TRANSPORT_ERROR";
  if (/nonce too low|nonce is too low|old nonce/i.test(msg)) return "NONCE_TOO_LOW";
  if (/nonce too high|nonce gap/i.test(msg)) return "NONCE_TOO_HIGH";
  if (/insufficient funds/i.test(msg)) return "INSUFFICIENT_FUNDS";
  if (/underpriced|fee too low|replacement/i.test(msg)) return "UNDERPRICED";
  if (/gas limit|exceeds block gas|intrinsic gas/i.test(msg)) return "GAS_LIMIT";
  if (/chain ?id/i.test(msg)) return "WRONG_CHAIN";
  return "RPC_REJECTED";
}

/**
 * Send one signed raw transaction to EVERY client at once; resolves as soon as the first accepts it (Promise.any): its
 * answer is exactly this transaction's hash, or an "already known" error for it. An answer with any other hash is a
 * rejection (never trusted). { ok, hash, acceptedBy, firstMs, all } on success, { ok: false, hash, errors, all } when
 * every endpoint rejected; `all` settles with every endpoint's outcome (redacted endpoint, code, ms) for telemetry.
 */
export async function broadcastRawTx(clients, signedTx, { expectedHash = null } = {}) {
  const list = (clients || []).filter(Boolean);
  if (!list.length) throw new Error("broadcastRawTx needs at least one endpoint");
  const hash = lc(expectedHash || ethers.keccak256(signedTx));
  const attempts = list.map(async (c, i) => {
    const t0 = performance.now();
    const endpoint = c.redacted ?? redactUrl(c.url);
    try {
      const r = await c.call("eth_sendRawTransaction", [signedTx]);
      if (typeof r !== "string" || lc(r) !== hash) throw Object.assign(new Error("HASH_MISMATCH"), { code: "HASH_MISMATCH" });
      return { i, endpoint, ok: true, ms: +(performance.now() - t0).toFixed(3) };
    } catch (err) {
      if (!err?.transport && err?.code !== "HASH_MISMATCH" && ALREADY_KNOWN.test(String(err?.message ?? ""))) {
        return { i, endpoint, ok: true, alreadyKnown: true, ms: +(performance.now() - t0).toFixed(3) };
      }
      throw Object.assign(new Error(broadcastErrorCode(err)), { endpoint, code: broadcastErrorCode(err), ms: +(performance.now() - t0).toFixed(3) });
    }
  });
  const all = Promise.allSettled(attempts).then((rs) => rs.map((r, i) => (r.status === "fulfilled"
    ? r.value
    : { i, endpoint: r.reason?.endpoint ?? null, ok: false, code: r.reason?.code ?? "RPC_REJECTED", ms: r.reason?.ms ?? null })));
  try {
    const first = await Promise.any(attempts);
    return { ok: true, hash, acceptedBy: first.endpoint, firstMs: first.ms, alreadyKnown: Boolean(first.alreadyKnown), all };
  } catch {
    const results = await all;
    return { ok: false, hash, errors: results.map((r) => `${r.i}:${r.code}`), all };
  }
}

/**
 * eth_getTransactionByHash on every client. The transaction object when any endpoint shows it; null ONLY when every
 * endpoint answered "not known"; throws when none shows it and at least one did not answer (ambiguous: the sealed
 * send paths then halt instead of guessing).
 */
export async function lookupTxAny(clients, hash) {
  const h = lc(hash);
  const rs = await Promise.allSettled((clients || []).map((c) => c.call("eth_getTransactionByHash", [hash])));
  for (const r of rs) {
    if (r.status === "fulfilled" && r.value && typeof r.value === "object" && lc(r.value.hash) === h) return r.value;
  }
  if (rs.length && rs.every((r) => r.status === "fulfilled" && r.value == null)) return null;
  throw Object.assign(new Error(`TX_LOOKUP_AMBIGUOUS: ${rs.filter((r) => r.status === "rejected").length} of ${rs.length} endpoints did not answer`), { code: "TX_LOOKUP_AMBIGUOUS" });
}

/** The first VALID mined receipt (isValidMinedReceipt) of `hash` on any client, or null. */
export async function receiptAny(clients, hash) {
  const rs = await Promise.allSettled((clients || []).map((c) => c.call("eth_getTransactionReceipt", [hash])));
  for (const r of rs) if (r.status === "fulfilled" && isValidMinedReceipt(r.value, hash)) return r.value;
  return null;
}

/** A raw receipt as the ethers-like object the sealed maybeExecute reads (status number, BigInt gas, logs). */
export function toEthersReceipt(rc) {
  const gp = [rc?.effectiveGasPrice, rc?.gasPrice].find((v) => typeof v === "string" && HEX_QTY.test(v));
  return {
    hash: rc.transactionHash,
    blockNumber: Number(BigInt(rc.blockNumber)),
    status: Number(BigInt(rc.status)),
    gasUsed: BigInt(rc.gasUsed),
    ...(gp ? { gasPrice: BigInt(gp) } : {}),
    logs: (Array.isArray(rc.logs) ? rc.logs : []).map((l) => ({ address: l?.address, topics: Array.isArray(l?.topics) ? l.topics : [], data: typeof l?.data === "string" ? l.data : "0x" })),
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Nonce cache, pending-transaction journal, and the fast broadcast provider
// ---------------------------------------------------------------------------------------------------------------
/**
 * The operator's next nonce, in memory. It is set only from a network read of the "latest" count or, after a VALID
 * mined receipt of this process's own transaction, to that transaction's nonce + 1; anything unexpected invalidates it
 * (a broadcast rejection, a timeout, a pending count that differs) so the next pre-send re-reads the chain.
 */
export function createNonceCache() {
  const m = new Map();
  const stats = { sets: 0, invalidations: 0, lastInvalidation: null };
  return {
    get: (a) => (m.has(lc(a)) ? m.get(lc(a)) : null),
    set(a, n) {
      if (!Number.isSafeInteger(n) || n < 0) {
        m.delete(lc(a));
        return false;
      }
      m.set(lc(a), n);
      stats.sets += 1;
      return true;
    },
    invalidate(a, why = "INVALIDATED") {
      if (m.delete(lc(a))) {
        stats.invalidations += 1;
        stats.lastInvalidation = String(why).slice(0, 80);
      }
    },
    stats: () => ({ ...stats, cached: m.size }),
  };
}

export const V3_PENDING_SCHEMA = "APEX_MEV_V3_PENDING_TX_V1";

/**
 * The durable pending-transaction journal of the v3 arbitrage keeper (the Felix keeper keeps its own,
 * felix_pending_tx.json). One record at most: written atomically (temp + rename, read back) BEFORE a signed
 * transaction is handed to any endpoint, removed only once its outcome is charged to the breaker durably. In memory it
 * is authoritative for this process (single writer), so the hot path never reads the disk; loadSync() reads it once at
 * startup. blockReason() is non-null while a record (or a corrupt file) exists: every send is refused until the record
 * reconciles on chain.
 */
export function createTxJournal(file) {
  let record = null;
  let corrupt = null;
  let inFlight = null;
  function readFile() {
    let raw;
    try {
      raw = fs.readFileSync(file, "utf-8");
    } catch (err) {
      return err?.code === "ENOENT" ? { none: true } : { corrupt: `unreadable (${err?.code || "error"})` };
    }
    try {
      const r = JSON.parse(raw);
      const ok = r && r.schema === V3_PENDING_SCHEMA && HASH_RE.test(String(r.hash)) && Number.isSafeInteger(r.nonce) && r.nonce >= 0 && ethers.isAddress(String(r.from));
      return ok ? { record: r } : { corrupt: "an invalid record" };
    } catch {
      return { corrupt: "not valid JSON" };
    }
  }
  return {
    file,
    loadSync() {
      const r = readFile();
      record = r.record ?? null;
      corrupt = r.corrupt ?? null;
      return r;
    },
    readFile,
    record: () => record,
    corrupt: () => corrupt,
    inFlight: () => inFlight,
    blockReason() {
      if (corrupt) return `PENDING_TX_RECORD_CORRUPT: ${path.basename(file)} is ${corrupt}; check the wallet, then remove it`;
      if (record) return `${inFlight && inFlight.hash === lc(record.hash) ? "PENDING_TX_IN_FLIGHT" : "PENDING_TX_UNRECONCILED"}: ${lc(record.hash)} nonce ${record.nonce}`;
      return null;
    },
    /** Durable write; true only when the record reads back. The record then blocks every other send. */
    write(rec) {
      const full = { schema: V3_PENDING_SCHEMA, ...rec, hash: lc(rec.hash) };
      try {
        fs.mkdirSync(path.dirname(file), { recursive: true });
        const tmp = `${file}.tmp`;
        fs.writeFileSync(tmp, `${JSON.stringify(full)}\n`, "utf-8");
        fs.renameSync(tmp, file);
      } catch {
        return false;
      }
      const back = readFile();
      if (back.record?.hash !== full.hash) return false;
      record = back.record;
      corrupt = null;
      inFlight = { hash: full.hash, nonce: full.nonce, from: full.from };
      return true;
    },
    /** The send attempt is over (its outcome is recorded elsewhere); the record itself stays until settle(). */
    endFlight(hash) {
      if (inFlight && inFlight.hash === lc(hash)) inFlight = null;
    },
    /** Remove the record of `hash` (its outcome is durably charged). false if the file could not be removed. */
    settle(hash) {
      const h = lc(hash);
      if (inFlight && inFlight.hash === h) inFlight = null;
      if (!record || lc(record.hash) !== h) return true;
      try {
        fs.rmSync(file, { force: true });
      } catch {
        return false;
      }
      if (fs.existsSync(file)) return false;
      record = null;
      return true;
    },
  };
}

function hexToNumber(v, what) {
  if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return v;
  if (typeof v === "string" && HEX_QTY.test(v)) {
    const b = BigInt(v);
    if (b <= BigInt(Number.MAX_SAFE_INTEGER)) return Number(b);
  }
  throw Object.assign(new Error(`${what}: malformed quantity`), { code: "MALFORMED_QUANTITY" });
}

function ownError(message, code) {
  return Object.assign(new Error(message), { code, v3Own: true });
}

/**
 * The provider object the sealed send paths are given (keeper_engine maybeExecute reads getTransactionCount /
 * getBalance / send / broadcastTransaction / getTransaction / waitForTransaction; felix_cdp_keeper reads send()).
 *   - every read in one pre-send leaves in ONE micro-batched POST to the primary (the first verified endpoint): the
 *     head, the pending count, the balance and the re-simulation; "latest" is served from the nonce cache when the
 *     pending count equals it (one count instead of two), else re-read
 *   - eth_sendRawTransaction fans out to every endpoint (broadcastRawTx); with a journal, the durable record is
 *     written first and a send is refused while another record exists
 *   - eth_getTransactionByHash looks up every endpoint (lookupTxAny); a hash this provider refused to send is "not
 *     known" without asking
 *   - a valid mined receipt of the in-flight transaction advances the nonce cache to its nonce + 1; a timeout, a
 *     rejection or a malformed answer invalidates it
 */
export function createFastBroadcastProvider({
  endpoints, nonceCache = createNonceCache(), journal = null, now = () => Date.now(), sleepFn = sleep, receiptPollMs = 200,
  maxBatch = 16, chainId = CHAIN_ID,
}) {
  const clients = (endpoints || []).filter(Boolean);
  if (!clients.length) throw new Error("createFastBroadcastProvider needs at least one endpoint");
  const primary = clients[0];
  const mb = makeMicroBatchRpc(primary, { maxBatch });
  const pendingReads = new Map();
  const notSent = new Set();
  let inFlight = null;
  let lastBroadcast = null;
  const stats = { nonceHits: 0, nonceMisses: 0, nonceMismatches: 0, broadcasts: 0, refused: 0, rejected: 0 };

  function pendingCount(addr) {
    const a = lc(addr);
    let p = pendingReads.get(a);
    if (!p) {
      p = mb.call("eth_getTransactionCount", [addr, "pending"]).then((v) => hexToNumber(v, "pending nonce"));
      pendingReads.set(a, p);
      const clear = () => {
        if (pendingReads.get(a) === p) pendingReads.delete(a);
      };
      p.then(clear, clear);
    }
    return p;
  }

  async function txCount(addr, tag) {
    const t = tag ?? "latest";
    if (t === "pending") return pendingCount(addr);
    if (t !== "latest") return hexToNumber(await mb.call("eth_getTransactionCount", [addr, t]), "nonce");
    const cached = nonceCache.get(addr);
    if (cached != null) {
      const p = await pendingCount(addr);
      if (p === cached) {
        stats.nonceHits += 1;
        return cached;
      }
      stats.nonceMismatches += 1;
      nonceCache.invalidate(addr, "PENDING_COUNT_DIFFERS");
    }
    stats.nonceMisses += 1;
    const n = hexToNumber(await mb.call("eth_getTransactionCount", [addr, "latest"]), "latest nonce");
    nonceCache.set(addr, n);
    return n;
  }

  function observeReceipt(rc, hash) {
    if (!inFlight || inFlight.hash !== lc(hash) || !isValidMinedReceipt(rc, hash)) return false;
    nonceCache.set(inFlight.from, inFlight.nonce + 1);
    inFlight = null;
    return true;
  }

  async function broadcastSigned(signed) {
    let tx;
    try {
      tx = ethers.Transaction.from(signed);
    } catch {
      stats.refused += 1;
      throw ownError("BROADCAST_REFUSED: not a signed transaction", "NOT_SIGNED");
    }
    const hash = lc(tx.hash);
    if (!tx.from || tx.chainId !== BigInt(chainId)) {
      notSent.add(hash);
      stats.refused += 1;
      throw ownError(`BROADCAST_REFUSED: chain id ${tx.chainId} is not ${chainId}`, "WRONG_CHAIN");
    }
    if (journal) {
      const blocked = journal.blockReason();
      if (blocked) {
        notSent.add(hash);
        stats.refused += 1;
        throw ownError(`BROADCAST_REFUSED: ${blocked}`, "PENDING_TX");
      }
      const ok = journal.write({
        hash, nonce: tx.nonce, from: tx.from, gasLimit: String(tx.gasLimit), maxFeePerGas: String(tx.maxFeePerGas ?? tx.gasPrice ?? 0n),
        signedAtUtc: new Date(now()).toISOString(), endpoints: clients.length,
      });
      if (!ok) {
        notSent.add(hash);
        stats.refused += 1;
        throw ownError("BROADCAST_REFUSED: PENDING_RECORD_UNWRITABLE (nothing was sent)", "PENDING_RECORD_UNWRITABLE");
      }
    }
    inFlight = { hash, nonce: tx.nonce, from: tx.from };
    stats.broadcasts += 1;
    const r = await broadcastRawTx(clients, signed, { expectedHash: hash });
    lastBroadcast = { hash, ok: r.ok, acceptedBy: r.acceptedBy ?? null, firstMs: r.firstMs ?? null, errors: r.errors ?? null, results: null };
    const lb = lastBroadcast;
    r.all.then((results) => { lb.results = results; }, () => {});
    if (!r.ok) {
      stats.rejected += 1;
      nonceCache.invalidate(tx.from, "BROADCAST_REJECTED");
      throw ownError(`BROADCAST_REJECTED_ALL: ${r.errors.join(",")}`, "BROADCAST_REJECTED_ALL");
    }
    return { hash: tx.hash };
  }

  async function lookup(hash) {
    if (notSent.has(lc(hash))) return null;
    return lookupTxAny(clients, hash);
  }

  async function waitForTransaction(hash, _confirms = 1, timeoutMs = 30_000) {
    const deadline = now() + Math.max(0, Number(timeoutMs) || 0);
    for (;;) {
      let rc = null;
      try {
        rc = await receiptAny(clients, hash);
      } catch {
        rc = null;
      }
      if (rc) {
        observeReceipt(rc, hash);
        return toEthersReceipt(rc);
      }
      if (now() >= deadline) {
        if (inFlight && inFlight.hash === lc(hash)) nonceCache.invalidate(inFlight.from, "TX_TIMEOUT");
        return null;
      }
      await sleepFn(receiptPollMs);
    }
  }

  async function send(method, params = []) {
    switch (method) {
      case "eth_getTransactionCount":
        return ethers.toQuantity(await txCount(params[0], params[1]));
      case "eth_sendRawTransaction":
        return (await broadcastSigned(params[0])).hash;
      case "eth_getTransactionByHash":
        return lookup(params[0]);
      case "eth_getTransactionReceipt": {
        const rc = await mb.call(method, params);
        observeReceipt(rc, params[0]);
        return rc;
      }
      default:
        return mb.call(method, params);
    }
  }

  return {
    send,
    getTransactionCount: (addr, tag = "latest") => txCount(addr, tag),
    getBalance: async (addr, tag = "latest") => BigInt(await mb.call("eth_getBalance", [addr, tag])),
    broadcastTransaction: (signed) => broadcastSigned(signed),
    getTransaction: (hash) => lookup(hash),
    waitForTransaction,
    nonceCache,
    journal,
    clients,
    endpoints: clients.map((c) => c.redacted ?? redactUrl(c.url)),
    inFlight: () => inFlight,
    lastBroadcast: () => lastBroadcast,
    microBatch: mb,
    stats: () => ({ ...stats, microBatch: mb.stats(), nonce: nonceCache.stats() }),
  };
}
