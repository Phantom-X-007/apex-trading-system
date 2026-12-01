// APEX Wave 18-C: read-only multi-RPC head-latency race benchmarker (Node >= 20, ZERO dependencies).
//
// Pure Lane A / advisory only. This module can ONLY call six read-only JSON-RPC methods; any other method throws
// BEFORE a single byte leaves the process (RpcMethodForbiddenError). It holds no key, signs nothing, sends nothing, and
// refuses to run at all unless PGA_LIVE_ARMED is unset or exactly "0". Every string that can reach a log, an error, a
// metric or the advisory passes through redactUrl() (private RPC URLs carry their API key in the path/query/userinfo).
//
// What it measures per endpoint (ranked, best first):
//   * EWMA round-trip time of eth_getBlockByNumber("latest") in integer microseconds (alpha in bps, integer math),
//   * head-first-seen win rate: of the block numbers reported by >= 2 endpoints, how often this endpoint reported first,
//   * lag in blocks behind the best head of the round, and how many rounds it was stale (lag >= staleLagBlocks),
//   * consecutive failures (an endpoint over maxConsecutiveFailures is quarantined to the bottom of the ranking).
// eth_feeHistory is raced in the same round; the raw answer is kept per endpoint for the calibrator to parse.

import fs from "node:fs";

export const PGA_LIVE_CAPABLE = false;

/** The complete JSON-RPC surface. There is no way to extend it at runtime. */
export const READ_ONLY_METHODS = Object.freeze([
  "eth_chainId",
  "eth_blockNumber",
  "eth_getBlockByNumber",
  "eth_gasPrice",
  "eth_maxPriorityFeePerGas",
  "eth_feeHistory",
]);
const ALLOWED = new Set(READ_ONLY_METHODS);

export class RpcMethodForbiddenError extends Error {
  constructor(message) {
    super(message);
    this.name = "RpcMethodForbiddenError";
  }
}
export class RpcError extends Error {
  constructor(message, kind = "rpc") {
    super(message);
    this.name = "RpcError";
    this.kind = kind;
  }
}
export class ArmedRefusedError extends Error {
  constructor(message) {
    super(message);
    this.name = "ArmedRefusedError";
  }
}
export class HaltError extends Error {
  constructor(message, file) {
    super(message);
    this.name = "HaltError";
    this.file = file;
  }
}

export const WS_READ_ONLY_SUBSCRIPTIONS = Object.freeze(["newHeads"]);
const WS_LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** Strictly validates a read-only WS endpoint URL: wss:// always, ws:// only for loopback; zero credentials. */
export function validateWsRpcUrl(url) {
  if (typeof url !== "string") throw new RpcError("WS RPC url must be a string", "config");
  const raw = url.trim();
  if (!raw) throw new RpcError("WS RPC url must not be empty", "config");
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    throw new RpcError(`invalid WS RPC url: ${redactUrl(raw).slice(0, 64)}`, "config");
  }
  if (parsed.username || parsed.password) {
    throw new RpcError(`WS RPC url must not contain embedded credentials: ${redactUrl(raw).slice(0, 64)}`, "config");
  }
  const isLoopback = WS_LOOPBACK_HOSTS.has(parsed.hostname);
  if (parsed.protocol !== "wss:" && !(parsed.protocol === "ws:" && isLoopback)) {
    throw new RpcError(`WS RPC url must use wss:// (or loopback ws://): ${redactUrl(raw).slice(0, 64)}`, "config");
  }
  const hasSecretPart = Boolean(parsed.search || parsed.hash || parsed.pathname !== "/");
  const redacted = `${parsed.protocol}//${parsed.host}${hasSecretPart ? "/***" : ""}`;
  return { url: raw, redacted, isLoopback };
}

// --------------------------------------------------------------------------- redaction

const URL_TOKEN = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const SAFE_HOST = /^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$/;

function redactUrlToken(token) {
  const trailing = token.match(/[)\]}>,.!]+$/)?.[0] ?? "";
  const tok = trailing ? token.slice(0, -trailing.length) : token;
  if (trailing && /[/?#;]/.test(tok.slice(tok.indexOf("://") + 3))) return redactCore(token);
  return redactCore(tok) + trailing;
}

function redactCore(tok) {
  const i = tok.indexOf("://");
  const scheme = tok.slice(0, i).toLowerCase();
  const rest = tok.slice(i + 3);
  const end = rest.search(/[/?#;]/);
  let authority = end < 0 ? rest : rest.slice(0, end);
  const tail = end < 0 ? "" : rest.slice(end);
  let stripped = Boolean(tail && tail !== "/");
  const at = authority.lastIndexOf("@");
  let ambiguous = false;
  if (at >= 0) {
    authority = authority.slice(at + 1);
    stripped = true;
    ambiguous = tail.split(/[?#]/)[0].includes("@");
  }
  const host = !ambiguous && SAFE_HOST.test(authority) ? authority : "***";
  if (host === "***") stripped = true;
  return stripped ? `${scheme}://${host}/***` : `${scheme}://${host}`;
}

/** Text with every embedded URL reduced to scheme://host (userinfo, path, query, fragment -> /***). Never throws. */
export function redactUrl(text) {
  try {
    if (text == null) return "";
    let s;
    if (typeof text === "string") s = text;
    else if (typeof text === "object" && (typeof text.shortMessage === "string" || typeof text.message === "string")) s = text.shortMessage || text.message;
    else s = String(text);
    return s.replace(URL_TOKEN, redactUrlToken);
  } catch {
    return "[unprintable]";
  }
}

// Second layer: also mask the literal URL pieces that carry a key, in case an error prints them without a scheme.
function scrubFor(rawUrl) {
  const secrets = [];
  try {
    const u = new URL(rawUrl);
    for (const piece of [u.password, u.username, u.search.replace(/^\?/, ""), ...u.pathname.split("/")]) {
      if (piece && piece.length >= 6) secrets.push(piece, decodeURIComponent(piece));
    }
    secrets.push(rawUrl);
  } catch {
    /* unparsable URLs are rejected before this is used */
  }
  const uniq = [...new Set(secrets)].filter((s) => s.length >= 6).sort((a, b) => b.length - a.length);
  return (text) => {
    let out = redactUrl(text);
    for (const s of uniq) out = out.split(s).join("***");
    return out;
  };
}

// --------------------------------------------------------------------------- guards: disarmed + HALT

/** PGA_LIVE_ARMED must be unset or exactly "0". Anything else (1, true, "", yes ...) is refused. There is no live path. */
export function assertDisarmed(env = process.env) {
  const v = env.PGA_LIVE_ARMED;
  if (v === undefined || v === "0") return true;
  throw new ArmedRefusedError(`PGA_LIVE_ARMED must be 0 or unset (got ${JSON.stringify(redactUrl(String(v)).slice(0, 16))}); this module is advisory-only and has no signing path`);
}

export function assertReadOnlyMethod(method) {
  if (typeof method !== "string" || !ALLOWED.has(method)) {
    throw new RpcMethodForbiddenError(`RPC method not allowed (read-only allowlist): ${redactUrl(String(method)).slice(0, 48)}`);
  }
  return method;
}

/** First HALT file that exists (or cannot be inspected: fail closed), else null. */
export function haltFilePresent(paths, fsImpl = fs) {
  for (const p of paths) {
    try {
      fsImpl.statSync(p);
      return p;
    } catch (err) {
      if (err && (err.code === "ENOENT" || err.code === "ENOTDIR")) continue;
      return p;
    }
  }
  return null;
}

export function assertNotHalted(paths, fsImpl = fs) {
  const hit = haltFilePresent(paths, fsImpl);
  if (hit !== null) throw new HaltError("HALT file present: no RPC calls, no advice", hit);
}

// --------------------------------------------------------------------------- clocks

export const systemClock = Object.freeze({
  nowUs: () => Number(process.hrtime.bigint() / 1000n),
  startTimer: () => process.hrtime.bigint(),
  elapsedUs: (t) => Number((process.hrtime.bigint() - t) / 1000n),
});

// --------------------------------------------------------------------------- RPC client

const MAX_RESPONSE_CHARS = 4 * 1024 * 1024;

export function createRpcClient({ url, id, fetchImpl = globalThis.fetch, timeoutMs = 4_000, clock = systemClock, env = process.env }) {
  assertDisarmed(env);
  if (typeof url !== "string") throw new RpcError("RPC url must be a string", "config");
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    throw new RpcError(`invalid RPC url: ${redactUrl(url).slice(0, 64)}`, "config");
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") throw new RpcError(`RPC url must be http(s): ${redactUrl(url).slice(0, 64)}`, "config");
  if (typeof fetchImpl !== "function") throw new RpcError("fetch is not available", "config");
  const scrub = scrubFor(url);
  const hasSecretPart = Boolean(parsed.username || parsed.password || parsed.search || parsed.hash || parsed.pathname !== "/");
  const redacted = `${parsed.protocol}//${parsed.host}${hasSecretPart ? "/***" : ""}`;
  let seq = 0;

  async function call(method, params = []) {
    assertReadOnlyMethod(method); // BEFORE any network I/O
    if (!Array.isArray(params)) throw new RpcError("params must be an array", "config");
    const reqId = ++seq;
    const body = JSON.stringify({ jsonrpc: "2.0", id: reqId, method, params });
    const ac = new AbortController();
    const timer = setTimeout(() => ac.abort(), timeoutMs);
    const t0 = clock.startTimer(method);
    let text;
    try {
      const res = await fetchImpl(url, { method: "POST", headers: { "content-type": "application/json" }, body, signal: ac.signal });
      if (!res || res.ok !== true) {
        const status = res && res.status;
        let snippet = "";
        try {
          snippet = typeof res?.text === "function" ? String(await res.text()).slice(0, 120) : "";
        } catch {
          /* ignore */
        }
        throw new RpcError(`HTTP ${status}: ${snippet}`, "http");
      }
      text = await res.text();
    } catch (err) {
      if (err instanceof RpcError) throw new RpcError(scrub(err.message), err.kind);
      const aborted = err && (err.name === "AbortError" || ac.signal.aborted);
      throw new RpcError(scrub(aborted ? `timeout after ${timeoutMs}ms` : `transport: ${err && (err.shortMessage || err.message) || "error"}`), aborted ? "timeout" : "network");
    } finally {
      clearTimeout(timer);
    }
    const rttUs = clock.elapsedUs(t0);
    if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new RpcError("response missing or too large", "protocol");
    let msg;
    try {
      msg = JSON.parse(text);
    } catch {
      throw new RpcError("response is not JSON", "protocol");
    }
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0" || msg.id !== reqId) throw new RpcError("malformed JSON-RPC envelope", "protocol");
    if (msg.error !== undefined) throw new RpcError(scrub(`rpc error ${String(msg.error && msg.error.code)}: ${String(msg.error && msg.error.message).slice(0, 120)}`), "rpc");
    if (!("result" in msg)) throw new RpcError("JSON-RPC response has neither result nor error", "protocol");
    return { result: msg.result, rttUs };
  }
  return Object.freeze({ id, redacted, call });
}

// --------------------------------------------------------------------------- race statistics

const LAG_PENALTY_US = 500_000; // per block behind
const FAIL_PENALTY_US = 1_000_000; // per consecutive failure
const WIN_BONUS_US = 50_000; // at a 100% head-first-seen rate
const QUARANTINE_PENALTY_US = 1_000_000_000_000;
const NO_DATA_SCORE = Number.MAX_SAFE_INTEGER;

export class RaceMonitor {
  constructor({ endpoints, ewmaAlphaBp = 2_000, staleLagBlocks = 2, maxConsecutiveFailures = 3, maxTrackedBlocks = 256 }) {
    if (!Array.isArray(endpoints) || endpoints.length < 1) throw new RpcError("RaceMonitor needs at least one endpoint", "config");
    if (!Number.isSafeInteger(ewmaAlphaBp) || ewmaAlphaBp < 1 || ewmaAlphaBp > 10_000) throw new RpcError("ewmaAlphaBp must be 1..10000", "config");
    this.alpha = ewmaAlphaBp;
    this.staleLagBlocks = staleLagBlocks;
    this.maxFail = maxConsecutiveFailures;
    this.maxTracked = maxTrackedBlocks;
    this.order = endpoints.map((e) => e.id);
    this.eps = new Map(
      endpoints.map((e) => [e.id, { id: e.id, redacted: redactUrl(e.redacted ?? ""), samples: 0, failures: 0, consecutiveFailures: 0, ewmaRttUs: null, lastBlock: null, lagBlocks: 0, staleCount: 0 }]),
    );
    this.blocks = new Map(); // block number (string) -> Map(endpointId -> arrivalUs)
    this.rounds = 0;
    this.wsOrder = [];
    this.wsEps = new Map(); // wsEndpointId -> { id, redacted, samples, lastBlock, lastTimestampS, lastBaseFeePerGas }
    this.wsBlocks = new Map(); // block number (string) -> Map(wsEndpointId -> arrivalUs)
  }

  /** Record a WS `newHeads` push arrival for head-first-seen racing alongside HTTP polling. */
  recordWsHead({ id, redacted = "", blockNumber, timestampS = null, baseFeePerGas = null, arrivalUs }) {
    if (typeof id !== "string" || !id) throw new RpcError("WS head id must be a non-empty string", "config");
    if (typeof blockNumber !== "bigint" || blockNumber < 0n) throw new RpcError("WS head blockNumber must be a non-negative BigInt", "protocol");
    if (typeof arrivalUs !== "number" || !Number.isFinite(arrivalUs)) throw new RpcError("WS head arrivalUs must be finite", "protocol");
    let ep = this.wsEps.get(id);
    if (!ep) {
      ep = { id, redacted: redactUrl(redacted), samples: 0, lastBlock: null, lastTimestampS: null, lastBaseFeePerGas: null };
      this.wsEps.set(id, ep);
      this.wsOrder.push(id);
    }
    ep.samples++;
    if (ep.lastBlock === null || blockNumber >= ep.lastBlock) {
      ep.lastBlock = blockNumber;
      if (typeof timestampS === "bigint") ep.lastTimestampS = timestampS;
      if (typeof baseFeePerGas === "bigint") ep.lastBaseFeePerGas = baseFeePerGas;
    }
    const key = blockNumber.toString();
    if (!this.wsBlocks.has(key)) this.wsBlocks.set(key, new Map());
    const seen = this.wsBlocks.get(key);
    if (!seen.has(id)) seen.set(id, arrivalUs);
    while (this.wsBlocks.size > this.maxTracked) this.wsBlocks.delete(this.wsBlocks.keys().next().value);
  }

  /** Snapshot of WS `newHeads` racing stats per endpoint (independent of HTTP snapshot ordering). */
  wsSnapshot() {
    let contested = 0;
    const wins = new Map(this.wsOrder.map((id) => [id, 0]));
    for (const seen of this.wsBlocks.values()) {
      if (seen.size < 2) continue;
      contested++;
      let winner = null;
      let at = Infinity;
      for (const id of this.wsOrder) {
        const t = seen.get(id);
        if (t !== undefined && t < at) {
          at = t;
          winner = id;
        }
      }
      if (winner !== null) wins.set(winner, wins.get(winner) + 1);
    }
    const rows = this.wsOrder.map((id, idx) => {
      const ep = this.wsEps.get(id);
      const wsHeadWins = wins.get(id) ?? 0;
      const wsHeadWinRateBps = contested ? Math.floor((wsHeadWins * 10_000) / contested) : 0;
      return {
        id,
        idx,
        redacted: ep.redacted,
        wsSamples: ep.samples,
        wsLastBlock: ep.lastBlock === null ? null : ep.lastBlock.toString(),
        wsContestedBlocks: contested,
        wsHeadWins,
        wsHeadWinRateBps,
      };
    });
    rows.sort((a, b) => {
      if (a.wsHeadWinRateBps !== b.wsHeadWinRateBps) return b.wsHeadWinRateBps - a.wsHeadWinRateBps;
      if (a.wsSamples !== b.wsSamples) return b.wsSamples - a.wsSamples;
      return a.idx - b.idx;
    });
    return rows.map(({ idx: _idx, ...r }, i) => ({ rank: i + 1, ...r }));
  }

  /** One polling round. results: [{id, ok, blockNumber?: bigint, rttUs?: number, arrivalUs?: number, error?: string}] */
  recordRound(results) {
    this.rounds++;
    let maxHead = null;
    for (const r of results) {
      const ep = this.eps.get(r.id);
      if (!ep) continue;
      if (r.ok === true) {
        ep.samples++;
        ep.consecutiveFailures = 0;
        ep.ewmaRttUs = ep.ewmaRttUs === null ? r.rttUs : Math.floor((this.alpha * r.rttUs + (10_000 - this.alpha) * ep.ewmaRttUs) / 10_000);
        ep.lastBlock = r.blockNumber;
        if (maxHead === null || r.blockNumber > maxHead) maxHead = r.blockNumber;
        const key = r.blockNumber.toString();
        if (!this.blocks.has(key)) this.blocks.set(key, new Map());
        const seen = this.blocks.get(key);
        if (!seen.has(r.id)) seen.set(r.id, r.arrivalUs);
      } else {
        ep.failures++;
        ep.consecutiveFailures++;
      }
    }
    for (const r of results) {
      const ep = this.eps.get(r.id);
      if (!ep || r.ok !== true || maxHead === null) continue;
      const lag = Number(maxHead - r.blockNumber);
      ep.lagBlocks = lag;
      if (lag >= this.staleLagBlocks) ep.staleCount++;
    }
    // A failed poll says nothing about lag: lagBlocks keeps its last measured value.
    while (this.blocks.size > this.maxTracked) this.blocks.delete(this.blocks.keys().next().value);
  }

  snapshot() {
    let contested = 0;
    const wins = new Map(this.order.map((id) => [id, 0]));
    for (const seen of this.blocks.values()) {
      if (seen.size < 2) continue;
      contested++;
      let winner = null;
      let at = Infinity;
      for (const id of this.order) {
        const t = seen.get(id);
        if (t !== undefined && t < at) {
          at = t;
          winner = id;
        }
      }
      wins.set(winner, wins.get(winner) + 1);
    }
    const rows = this.order.map((id, idx) => {
      const ep = this.eps.get(id);
      const headWins = wins.get(id);
      const headWinRateBps = contested ? Math.floor((headWins * 10_000) / contested) : 0;
      const healthy = ep.consecutiveFailures < this.maxFail;
      let score = NO_DATA_SCORE;
      if (ep.ewmaRttUs !== null) {
        score = ep.ewmaRttUs + ep.lagBlocks * LAG_PENALTY_US + ep.consecutiveFailures * FAIL_PENALTY_US - Math.floor((headWinRateBps * WIN_BONUS_US) / 10_000);
        if (!healthy) score += QUARANTINE_PENALTY_US;
      }
      return {
        id,
        idx,
        redacted: ep.redacted,
        samples: ep.samples,
        failures: ep.failures,
        consecutiveFailures: ep.consecutiveFailures,
        ewmaRttUs: ep.ewmaRttUs,
        lastBlock: ep.lastBlock === null ? null : ep.lastBlock.toString(),
        lagBlocks: ep.lagBlocks,
        staleCount: ep.staleCount,
        contestedBlocks: contested,
        headWins,
        headWinRateBps,
        healthy,
        score,
      };
    });
    rows.sort((a, b) => (a.score === b.score ? a.idx - b.idx : a.score < b.score ? -1 : 1));
    return rows.map((r, i) => ({ rank: i + 1, ...r }));
  }
}

// --------------------------------------------------------------------------- polling

function parseBlock(raw) {
  if (!raw || typeof raw !== "object") throw new RpcError("eth_getBlockByNumber returned no block", "protocol");
  const q = (v, name) => {
    if (typeof v !== "string" || !/^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/.test(v)) throw new RpcError(`block.${name} is not a hex QUANTITY`, "protocol");
    return BigInt(v);
  };
  return { number: q(raw.number, "number"), timestampS: q(raw.timestamp, "timestamp"), baseFeePerGas: raw.baseFeePerGas === undefined ? null : q(raw.baseFeePerGas, "baseFeePerGas") };
}

/**
 * One race round across all clients: eth_getBlockByNumber("latest") + eth_feeHistory in parallel on every endpoint.
 * The HALT files are checked first. Returns { blocks: Map(id -> block), feeHistories: Map(id -> raw), errors: Map(id -> redacted text) }.
 */
export async function pollRound({ clients, monitor, percentiles, feeHistoryBlocks = 20, haltFiles = [], clock = systemClock, fsImpl = fs }) {
  assertNotHalted(haltFiles, fsImpl);
  const roundStartUs = clock.nowUs();
  const hexN = `0x${feeHistoryBlocks.toString(16)}`;
  const settled = await Promise.all(
    clients.map(async (cl) => {
      const [blk, fh] = await Promise.allSettled([cl.call("eth_getBlockByNumber", ["latest", false]), cl.call("eth_feeHistory", [hexN, "latest", percentiles])]);
      return { cl, blk, fh };
    }),
  );
  const blocks = new Map();
  const feeHistories = new Map();
  const errors = new Map();
  const results = settled.map(({ cl, blk, fh }) => {
    if (fh.status === "fulfilled") feeHistories.set(cl.id, fh.value.result);
    if (blk.status !== "fulfilled") {
      const msg = redactUrl(blk.reason && blk.reason.message).slice(0, 160);
      errors.set(cl.id, msg);
      return { id: cl.id, ok: false, error: msg };
    }
    try {
      const b = parseBlock(blk.value.result);
      blocks.set(cl.id, b);
      return { id: cl.id, ok: true, blockNumber: b.number, rttUs: blk.value.rttUs, arrivalUs: roundStartUs + blk.value.rttUs };
    } catch (err) {
      const msg = redactUrl(err && err.message).slice(0, 160);
      errors.set(cl.id, msg);
      return { id: cl.id, ok: false, error: msg };
    }
  });
  monitor.recordRound(results);
  return { blocks, feeHistories, errors };
}

/** Drops endpoints that do not answer the expected chain id (a wrong-chain URL must never feed the calibrator). */
export async function verifyChainIds(clients, expectedChainId) {
  const good = [];
  const rejected = [];
  await Promise.all(
    clients.map(async (cl) => {
      try {
        const { result } = await cl.call("eth_chainId", []);
        if (typeof result === "string" && /^0x[0-9a-fA-F]+$/.test(result) && BigInt(result) === BigInt(expectedChainId)) good.push(cl);
        else rejected.push({ id: cl.id, redacted: cl.redacted, reason: "WRONG_CHAIN_ID" });
      } catch (err) {
        rejected.push({ id: cl.id, redacted: cl.redacted, reason: redactUrl(err && err.message).slice(0, 120) });
      }
    }),
  );
  good.sort((a, b) => clients.indexOf(a) - clients.indexOf(b));
  return { good, rejected };
}

// --------------------------------------------------------------------------- WS newHeads racing (Node 22 built-in WebSocket)

const HEX_QTY_RE = /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,31})$/;

/** Parses an eth_subscribe("newHeads") JSON-RPC notification frame fail-closed. */
export function parseWsNewHeadMessage(rawData) {
  let msg;
  try {
    const text = typeof rawData === "string" ? rawData : Buffer.isBuffer(rawData) ? rawData.toString("utf8") : String(rawData ?? "");
    if (!text || text.length > 262_144) return { ok: false, reason: "FRAME_SIZE_INVALID" };
    msg = JSON.parse(text);
  } catch {
    return { ok: false, reason: "INVALID_JSON" };
  }
  if (!msg || typeof msg !== "object" || msg.method !== "eth_subscription") {
    return { ok: false, reason: "NOT_SUBSCRIPTION_NOTIFICATION" };
  }
  const head = msg.params?.result;
  if (!head || typeof head !== "object") return { ok: false, reason: "MISSING_HEAD_RESULT" };
  if (typeof head.number !== "string" || !HEX_QTY_RE.test(head.number)) {
    return { ok: false, reason: "INVALID_BLOCK_NUMBER" };
  }
  const blockNumber = BigInt(head.number);
  let timestampS = null;
  if (head.timestamp !== undefined && head.timestamp !== null) {
    if (typeof head.timestamp !== "string" || !HEX_QTY_RE.test(head.timestamp)) {
      return { ok: false, reason: "INVALID_BLOCK_TIMESTAMP" };
    }
    timestampS = BigInt(head.timestamp);
  }
  let baseFeePerGas = null;
  if (head.baseFeePerGas !== undefined && head.baseFeePerGas !== null) {
    if (typeof head.baseFeePerGas !== "string" || !HEX_QTY_RE.test(head.baseFeePerGas)) {
      return { ok: false, reason: "INVALID_BASE_FEE" };
    }
    baseFeePerGas = BigInt(head.baseFeePerGas);
  }
  return { ok: true, blockNumber, timestampS, baseFeePerGas, subscription: typeof msg.params?.subscription === "string" ? msg.params.subscription : null };
}

/**
 * Multi-endpoint read-only WS `eth_subscribe("newHeads")` head-race monitor using Node 22 built-in `WebSocket`
 * (injectable via `WebSocketImpl` for deterministic offline testing).
 *
 * Strictly disarmed (`PGA_LIVE_ARMED=0`), checks HALT files fail-closed, redacts all URLs/errors, and
 * emits ONLY read-only `eth_subscribe` `["newHeads"]` frames.
 */
export function createWsNewHeadsRacer({
  endpoints,
  monitor = null,
  clock = systemClock,
  WebSocketImpl = globalThis.WebSocket,
  haltFiles = [],
  fsImpl = fs,
  env = process.env,
  onHead = null,
  onError = null,
  reconnectDelayMs = 2_000,
  maxReconnectDelayMs = 30_000,
} = {}) {
  assertDisarmed(env);
  if (!Array.isArray(endpoints) || endpoints.length < 1) {
    throw new RpcError("WS racer needs at least one endpoint", "config");
  }
  if (typeof WebSocketImpl !== "function") {
    throw new RpcError("WebSocket implementation is unavailable", "config");
  }

  const normalized = endpoints.map((ep, idx) => {
    const rawUrl = typeof ep === "string" ? ep : ep?.url;
    const v = validateWsRpcUrl(rawUrl);
    const id = typeof ep === "object" && ep?.id ? String(ep.id) : `ws-${idx}`;
    return { id, url: v.url, redacted: v.redacted, scrub: scrubFor(v.url) };
  });

  const sockets = new Map(); // id -> ws instance
  const timers = new Map(); // id -> reconnect timer
  const attempts = new Map(); // id -> consecutive reconnect attempts
  let closed = false;
  let highestBlock = null;
  let totalHeadsReceived = 0;
  let newHeadEvents = 0;
  let errorCount = 0;

  function scheduleReconnect(ep) {
    if (closed) return;
    if (haltFilePresent(haltFiles, fsImpl) !== null) return;
    const n = (attempts.get(ep.id) ?? 0) + 1;
    attempts.set(ep.id, n);
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(n - 1, 6));
    const existing = timers.get(ep.id);
    if (existing) clearTimeout(existing);
    const t = setTimeout(() => {
      timers.delete(ep.id);
      connectOne(ep);
    }, delay);
    if (typeof t.unref === "function") t.unref();
    timers.set(ep.id, t);
  }

  function connectOne(ep) {
    if (closed) return;
    if (haltFilePresent(haltFiles, fsImpl) !== null) return;
    let ws;
    try {
      ws = new WebSocketImpl(ep.url);
    } catch (err) {
      errorCount++;
      if (typeof onError === "function") onError({ id: ep.id, redacted: ep.redacted, error: ep.scrub(err && err.message) });
      scheduleReconnect(ep);
      return;
    }
    sockets.set(ep.id, ws);

    const handleOpen = () => {
      if (closed || haltFilePresent(haltFiles, fsImpl) !== null) {
        try { ws.close(); } catch { /* ignore */ }
        return;
      }
      attempts.set(ep.id, 0);
      try {
        ws.send(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_subscribe", params: [...WS_READ_ONLY_SUBSCRIPTIONS] }));
      } catch (err) {
        errorCount++;
        if (typeof onError === "function") onError({ id: ep.id, redacted: ep.redacted, error: ep.scrub(err && err.message) });
      }
    };

    const handleMessage = (ev) => {
      if (closed) return;
      if (haltFilePresent(haltFiles, fsImpl) !== null) {
        close();
        return;
      }
      const data = ev && typeof ev === "object" && "data" in ev ? ev.data : ev;
      const parsed = parseWsNewHeadMessage(data);
      if (!parsed.ok) return;
      const arrivalUs = clock.nowUs();
      totalHeadsReceived++;
      const isNewHead = highestBlock === null || parsed.blockNumber > highestBlock;
      if (isNewHead) {
        highestBlock = parsed.blockNumber;
        newHeadEvents++;
      }
      if (monitor && typeof monitor.recordWsHead === "function") {
        monitor.recordWsHead({
          id: ep.id,
          redacted: ep.redacted,
          blockNumber: parsed.blockNumber,
          timestampS: parsed.timestampS,
          baseFeePerGas: parsed.baseFeePerGas,
          arrivalUs,
        });
      }
      if (typeof onHead === "function") {
        onHead({
          id: ep.id,
          redacted: ep.redacted,
          blockNumber: parsed.blockNumber,
          timestampS: parsed.timestampS,
          baseFeePerGas: parsed.baseFeePerGas,
          arrivalUs,
          isNewHead,
        });
      }
    };

    const handleError = (ev) => {
      errorCount++;
      const msg = ev?.error?.message || ev?.message || "ws error";
      if (typeof onError === "function") onError({ id: ep.id, redacted: ep.redacted, error: ep.scrub(msg) });
    };

    const handleClose = () => {
      if (sockets.get(ep.id) === ws) sockets.delete(ep.id);
      if (!closed) scheduleReconnect(ep);
    };

    if (typeof ws.addEventListener === "function") {
      ws.addEventListener("open", handleOpen);
      ws.addEventListener("message", handleMessage);
      ws.addEventListener("error", handleError);
      ws.addEventListener("close", handleClose);
    } else {
      ws.onopen = handleOpen;
      ws.onmessage = handleMessage;
      ws.onerror = handleError;
      ws.onclose = handleClose;
    }
  }

  function close() {
    if (closed) return;
    closed = true;
    for (const t of timers.values()) clearTimeout(t);
    timers.clear();
    for (const ws of sockets.values()) {
      try { ws.close(); } catch { /* ignore */ }
    }
    sockets.clear();
  }

  for (const ep of normalized) connectOne(ep);

  return Object.freeze({
    close,
    stats: () => ({
      active: !closed,
      endpoints: normalized.map((e) => ({ id: e.id, redacted: e.redacted })),
      highestBlock: highestBlock === null ? null : highestBlock.toString(),
      totalHeadsReceived,
      newHeadEvents,
      errors: errorCount,
      wsRanking: monitor && typeof monitor.wsSnapshot === "function" ? monitor.wsSnapshot() : [],
    }),
  });
}
