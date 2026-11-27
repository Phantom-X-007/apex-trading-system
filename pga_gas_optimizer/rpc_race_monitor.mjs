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
