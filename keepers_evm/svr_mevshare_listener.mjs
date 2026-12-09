/**
 * OEV P1 (Lane B, read-only): Chainlink SVR oracle-update hints on the public Flashbots MEV-Share stream (spec L1).
 * An SVR update is `forward(address to, bytes callData)` (0x6fadcf72, sent via a node operator's forwarder) whose inner call
 * is `transmitSecondary(bytes32[3],bytes,bytes32[],bytes32[],bytes32)` (0xba0cb29e) on an SVR DualAggregator; the new answer
 * is the median of the report's int192[] observations. Unrelated `forward` calls share the selector, so the inner `to`
 * must be a pinned aggregator (targets/svr_feeds_ethereum.json, verified on chain). decodeSvrHint is pure: a trigger or a
 * named refusal. The listener is GET-only on one pinned URL (no account, key or body) and never signs or sends; shadow
 * mode (KEEPER_SVR_SHADOW=1, default off) only writes a size-bounded JSONL and a status file. Bidding is P2-P5.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { performance } from "node:perf_hooks";
import { writeJsonAtomic } from "./soak_metrics.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
export const LIVE_BROADCAST_CAPABLE = false;
export const MEVSHARE_STREAM_URL = "https://mev-share.flashbots.net";
export const SVR_FORWARD_SELECTOR = "0x6fadcf72";
export const SVR_TRANSMIT_SECONDARY_SELECTOR = "0xba0cb29e";
export const SVR_FEED_TABLE_FILE = path.join(HERE, "targets", "svr_feeds_ethereum.json");
export const SVR_STATUS_SCHEMA = "apex.svr_shadow_status.v1";
export const DEFAULT_BLOCK_SPAN = 3; // bundle window stateBlock+1 .. +1+span (Chainlink's sample: the next 1-4 blocks)
const MAX_CALLDATA_BYTES = 32_768;
const MAX_OBSERVATIONS = 256;
const DEFAULT_STATE_DIR = path.join(HERE, "..", "state", "paper", "keepers_evm");
const BLOCK_HEX = /^0x[0-9a-fA-F]{1,12}$/;

export const SVR_REFUSALS = Object.freeze(Object.fromEntries([
  "HINT_NOT_OBJECT", "HINT_HASH_INVALID", "HINT_NO_TXS", "HINT_CHAIN_MISMATCH", "HINT_SELECTOR_MISMATCH",
  "HINT_CALLDATA_MISSING", "NOT_SVR_FORWARD", "FORWARD_ABI_INVALID", "AGGREGATOR_NOT_PINNED", "NOT_TRANSMIT_SECONDARY",
  "TRANSMIT_ABI_INVALID", "REPORT_ABI_INVALID", "REPORT_OBSERVATIONS_UNSORTED", "HINT_MULTIPLE_SVR_UPDATES",
  "HINT_STATE_BLOCK_MISSING", "STALE_TARGET_BLOCK_PASSED", "HINT_JSON_INVALID", "HINT_OVERSIZE", "STREAM_STALE",
].map((k) => [k, k])));
const R = SVR_REFUSALS;
const refuse = (refusal, detail = null) => ({ ok: false, refusal, detail });
class AbiError extends Error {}

/** Load + validate the pinned table (throws FEED_TABLE_INVALID). Map: lowercase aggregator -> frozen row. */
export function loadSvrFeedTable(file = SVR_FEED_TABLE_FILE) {
  const doc = JSON.parse(fs.readFileSync(file, "utf8"));
  const bad = (why) => { throw new Error(`FEED_TABLE_INVALID: ${why}`); };
  if (doc?.schema !== "apex.svr_feed_table.v1" || doc.chainId !== 1 || !doc.feeds?.length) bad("header");
  if (doc.selectors?.["forward(address,bytes)"] !== SVR_FORWARD_SELECTOR || doc.selectors?.[
    "transmitSecondary(bytes32[3],bytes,bytes32[],bytes32[],bytes32)"] !== SVR_TRANSMIT_SECONDARY_SELECTOR) bad("selectors");
  if (!doc.provenance?.verifiedAtBlock || !(doc.provenance.verifiedOnProviders?.length >= 2)) bad("provenance");
  const map = new Map();
  for (const f of doc.feeds) {
    if (!/^0x[0-9a-f]{40}$/.test(f?.aggregator ?? "") || map.has(f.aggregator)) bad(`aggregator ${f?.aggregator}`);
    if (!Number.isInteger(f.decimals) || f.decimals < 0 || f.decimals > 36 || typeof f.path !== "string") bad(`row ${f.aggregator}`);
    map.set(f.aggregator, Object.freeze({ ...f }));
  }
  return map;
}

// strict, bounds-checked ABI reads over a Buffer; any violation throws AbiError
const u256 = (b, o) => {
  if (o + 32 > b.length) throw new AbiError("word out of bounds");
  return BigInt(`0x${b.toString("hex", o, o + 32)}`);
};
const num = (b, o, max = b.length) => {
  const v = u256(b, o);
  if (v > BigInt(max)) throw new AbiError("length/offset out of range");
  return Number(v);
};
const dyn = (b, base, head, elem = 1, maxLen = b.length) => { // bytes (elem 1) or a 32-byte-element array (elem 32)
  const at = base + num(b, base + head);
  const len = num(b, at, maxLen);
  if (at + 32 + elem * len > b.length) throw new AbiError("dynamic value out of bounds");
  return { at: at + 32, len, bytes: b.subarray(at + 32, at + 32 + elem * len) };
};

function decodeTx(tx, table) {
  const cd = typeof tx.callData === "string" && /^0x(?:[0-9a-fA-F]{2})*$/.test(tx.callData) ? Buffer.from(tx.callData.slice(2), "hex") : null;
  if (!cd || cd.length < 4) return refuse(R.HINT_CALLDATA_MISSING);
  if (cd.length > MAX_CALLDATA_BYTES) return refuse(R.HINT_OVERSIZE, "callData");
  let stage = R.FORWARD_ABI_INVALID;
  try {
    const toWord = u256(cd, 4);
    if (toWord >> 160n) throw new AbiError("dirty address");
    const to = `0x${toWord.toString(16).padStart(40, "0")}`;
    const inner = dyn(cd, 4, 32).bytes;
    const row = table.get(to);
    if (!row) return refuse(R.AGGREGATOR_NOT_PINNED, to);
    const innerSel = inner.length >= 4 ? `0x${inner.toString("hex", 0, 4)}` : null;
    if (innerSel !== SVR_TRANSMIT_SECONDARY_SELECTOR) return refuse(R.NOT_TRANSMIT_SECONDARY, innerSel);
    stage = R.TRANSMIT_ABI_INVALID; // (bytes32[3] ctx, bytes report, bytes32[] rs, bytes32[] ss, bytes32 rawVs)
    if (dyn(inner, 4, 128, 32, 64).len !== dyn(inner, 4, 160, 32, 64).len) throw new AbiError("rs/ss length mismatch");
    const rep = dyn(inner, 4, 96).bytes;
    stage = R.REPORT_ABI_INVALID; // (uint32 observationsTimestamp, bytes32 observers, int192[] observations, int192 juels)
    const ts = u256(rep, 0);
    if (ts >> 32n) throw new AbiError("observationsTimestamp > uint32");
    u256(rep, 96);
    const { at, len } = dyn(rep, 0, 64, 32, MAX_OBSERVATIONS);
    if (!len) throw new AbiError("no observations");
    const obs = [];
    for (let i = 0; i < len; i++) {
      const v = BigInt.asIntN(256, u256(rep, at + 32 * i));
      if (BigInt.asIntN(192, v) !== v) throw new AbiError("observation outside int192");
      if (i && obs[i - 1] > v) return refuse(R.REPORT_OBSERVATIONS_UNSORTED); // the aggregator reverts on unsorted input
      obs.push(v);
    }
    return { ok: true, row, observationsTimestamp: Number(ts), obs };
  } catch (e) {
    if (e instanceof AbiError) return refuse(stage, e.message);
    throw e;
  }
}

/**
 * Pure. `event`: one parsed MEV-Share hint; `table`: loadSvrFeedTable(). opts.headBlock (highest stateBlock seen) refuses
 * a hint whose bundle window has passed. Returns {ok:true, trigger} or {ok:false, refusal, detail}.
 */
export function decodeSvrHint(event, table, { headBlock = null, blockSpan = DEFAULT_BLOCK_SPAN } = {}) {
  if (!event || typeof event !== "object" || Array.isArray(event)) return refuse(R.HINT_NOT_OBJECT);
  if (typeof event.hash !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(event.hash)) return refuse(R.HINT_HASH_INVALID);
  const txs = event.txs;
  if (!Array.isArray(txs) || !txs.length) return refuse(R.HINT_NO_TXS);
  const hits = [];
  let first = null;
  txs.forEach((tx, i) => {
    if (!tx || typeof tx !== "object") return;
    const sel = typeof tx.functionSelector === "string" ? tx.functionSelector.toLowerCase() : null;
    const cdSel = typeof tx.callData === "string" && tx.callData.length >= 10 ? tx.callData.slice(0, 10).toLowerCase() : null;
    if (sel !== SVR_FORWARD_SELECTOR && !(sel === null && cdSel === SVR_FORWARD_SELECTOR)) return;
    const r = tx.chainId !== undefined && !/^0x0*1$/.test(String(tx.chainId)) ? refuse(R.HINT_CHAIN_MISMATCH, String(tx.chainId))
      : cdSel !== null && cdSel !== SVR_FORWARD_SELECTOR ? refuse(R.HINT_SELECTOR_MISMATCH, cdSel) : decodeTx(tx, table);
    if (r.ok) hits.push({ i, tx, ...r });
    else first ??= r;
  });
  if (hits.length > 1) return refuse(R.HINT_MULTIPLE_SVR_UPDATES, String(hits.length));
  if (!hits.length) return first ?? refuse(R.NOT_SVR_FORWARD);
  if (!BLOCK_HEX.test(event.stateBlock ?? "")) return refuse(R.HINT_STATE_BLOCK_MISSING);
  const stateBlock = Number.parseInt(event.stateBlock, 16);
  const blockTarget = { block: stateBlock + 1, maxBlock: stateBlock + 1 + blockSpan };
  if (Number.isSafeInteger(headBlock) && headBlock >= blockTarget.maxBlock) return refuse(R.STALE_TARGET_BLOCK_PASSED, `head ${headBlock}`);
  const [{ i, tx, row, observationsTimestamp, obs }] = hits;
  const lower = (v) => (typeof v === "string" ? v.toLowerCase() : null);
  return { ok: true, trigger: {
    kind: "svr_oracle_update", chainId: 1, hintHash: event.hash.toLowerCase(), txHash: lower(tx.hash), txIndex: i,
    txCount: txs.length, feed: row.path, name: row.name, pair: row.base && row.quote ? `${row.base}/${row.quote}` : null,
    variant: row.variant, aggregator: row.aggregator, decimals: row.decimals, answer: obs[obs.length >> 1].toString(),
    observationsTimestamp, observationCount: obs.length, forwarder: lower(tx.to), stateBlock, blockTarget,
    hintFieldsPresent: { event: Object.keys(event).sort(), tx: Object.keys(tx).sort() },
  } };
}

/** Incremental SSE parser (`data:` lines, `:` comments). An event over maxEventBytes is dropped whole, never buffered. */
export function createSseParser({ onData, maxEventBytes = 1_048_576 }) {
  let buf = "", data = [], size = 0, oversize = false;
  const stats = { events: 0, comments: 0, oversize: 0 };
  const line = (l) => {
    if (l === "") {
      if (oversize) stats.oversize++;
      else if (data.length) { stats.events++; onData(data.join("\n")); }
      data = []; size = 0; oversize = false;
    } else if (l[0] === ":") stats.comments++;
    else if (!oversize && (l === "data" || l.startsWith("data:"))) {
      const v = l.slice(l[5] === " " ? 6 : 5);
      size += v.length + 1;
      if (size > maxEventBytes) { oversize = true; data = []; } else data.push(v);
    }
  };
  return {
    stats,
    reset() { buf = ""; data = []; size = 0; oversize = false; },
    push(chunk) {
      buf += chunk;
      for (;;) {
        const n = buf.indexOf("\n"), r = buf.indexOf("\r");
        const at = n < 0 ? r : r < 0 ? n : Math.min(n, r);
        if (at < 0 || (buf[at] === "\r" && at === buf.length - 1)) break; // a trailing \r may be half of \r\n
        line(buf.slice(0, at));
        buf = buf.slice(at + (buf[at] === "\r" && buf[at + 1] === "\n" ? 2 : 1));
      }
      if (buf.length > maxEventBytes) { buf = ""; data = []; oversize = true; }
    },
  };
}

const pct = (arr, p) => {
  const s = [...arr].sort((a, b) => a - b);
  return s.length ? +s[Math.min(s.length - 1, Math.max(0, Math.ceil((p / 100) * s.length) - 1))].toFixed(3) : null;
};

/** Reconnecting SSE client. The bounded dedup set outlives reconnects, so a repeated hint never triggers twice. */
export function createSvrListener({
  feedTable, onTrigger, onRefusal = () => {}, fetchImpl = globalThis.fetch, nowMs = Date.now, staleMs = 45_000,
  backoffBaseMs = 500, backoffMaxMs = 30_000, dedupMax = 4096, latencyWindow = 2048, maxEventBytes = 1_048_576,
  random = Math.random, sleep = (ms) => new Promise((r) => setTimeout(r, ms)),
}) {
  const seen = new Set();
  const lat = { all: [], svr: [] };
  const c = { hints: 0, svrCandidates: 0, triggers: 0, duplicates: 0, reconnects: 0, staleAborts: 0, refusals: {} };
  // since = last byte received, or the start of the current connect attempt (so a hung connect is aborted too)
  let headBlock = null, since = 0, inFlight = false, connected = false, stopped = false, ctrl = null, timer = null, lastError = null;
  const keep = (a, v) => { a.push(v); if (a.length > latencyWindow) a.shift(); };
  const reject = (r) => { c.refusals[r.refusal] = (c.refusals[r.refusal] ?? 0) + 1; onRefusal(r); };

  function handleData(text, arrivalMs = nowMs()) {
    const t0 = performance.now();
    c.hints++;
    let ev;
    try { ev = JSON.parse(text); } catch { return reject(refuse(R.HINT_JSON_INVALID)); }
    if (BLOCK_HEX.test(ev?.stateBlock ?? "")) headBlock = Math.max(headBlock ?? 0, Number.parseInt(ev.stateBlock, 16));
    const res = decodeSvrHint(ev, feedTable, { headBlock });
    const ms = performance.now() - t0;
    keep(lat.all, ms);
    if (!res.ok && (res.refusal === R.NOT_SVR_FORWARD || res.refusal === R.HINT_NO_TXS)) return undefined;
    c.svrCandidates++;
    keep(lat.svr, ms);
    if (!res.ok) return reject({ ...res, hintHash: ev?.hash ?? null });
    if (seen.has(res.trigger.hintHash)) { c.duplicates++; return undefined; }
    seen.add(res.trigger.hintHash);
    if (seen.size > dedupMax) seen.delete(seen.values().next().value);
    c.triggers++;
    return onTrigger({ ...res.trigger, receivedAtMs: arrivalMs, decodeMs: +ms.toFixed(3) });
  }

  const parser = createSseParser({ onData: (d) => handleData(d), maxEventBytes });
  const health = () => (connected && nowMs() - since <= staleMs ? { ok: true } : { ok: false, refusal: R.STREAM_STALE });

  async function loop() {
    for (let attempt = 0; !stopped;) {
      ctrl = new AbortController();
      parser.reset();
      inFlight = true; since = nowMs();
      try {
        const res = await fetchImpl(MEVSHARE_STREAM_URL, { method: "GET", headers: { accept: "text/event-stream" }, signal: ctrl.signal });
        if (!res.ok || !res.body) throw new Error(`HTTP_${res.status}`);
        connected = true; since = nowMs();
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        for (let r = await reader.read(); !r.done; r = await reader.read()) {
          since = nowMs(); attempt = 0;
          parser.push(dec.decode(r.value, { stream: true }));
        }
        lastError = "STREAM_ENDED";
      } catch (e) {
        lastError = stopped ? "STOPPED" : ctrl.signal.aborted ? R.STREAM_STALE : String(e?.message ?? e).slice(0, 120);
      }
      connected = false; inFlight = false;
      if (stopped) break;
      c.reconnects++;
      await sleep(Math.round(Math.min(backoffMaxMs, backoffBaseMs * 2 ** Math.min(attempt++, 16)) * (0.5 + random() / 2)));
    }
  }

  return {
    handleData, health,
    start() {
      timer = setInterval(() => { if (inFlight && nowMs() - since > staleMs) { c.staleAborts++; ctrl?.abort(); } }, Math.max(20, staleMs / 3));
      timer.unref?.();
      return loop();
    },
    stop() { stopped = true; clearInterval(timer); ctrl?.abort(); },
    stats: () => ({
      connected, health: health(), headBlock, lastError, dedupSize: seen.size, ...c, refusals: { ...c.refusals },
      sse: { ...parser.stats }, latencyMs: Object.fromEntries(Object.entries({ decodeAll: lat.all, decodeSvr: lat.svr })
        .map(([k, a]) => [k, { n: a.length, p50: pct(a, 50), p99: pct(a, 99) }])),
    }),
  };
}

/** Append-only JSONL capped at maxBytes; at the cap it rotates to `.1` (one generation kept). */
export function createBoundedJsonl(file, { maxBytes = 4 * 1024 * 1024 } = {}) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  let size = fs.existsSync(file) ? fs.statSync(file).size : 0;
  return (row) => {
    const line = `${JSON.stringify(row)}\n`;
    const n = Buffer.byteLength(line);
    if (size + n > maxBytes) { fs.renameSync(file, `${file}.1`); size = 0; }
    fs.appendFileSync(file, line, { mode: 0o600 });
    size += n;
  };
}

/** Shadow mode: off unless KEEPER_SVR_SHADOW is exactly "1". Logs triggers and status; never signs or sends. */
export function runSvrShadow({ env = process.env, stateDir = null, statusEveryMs = 15_000, ...listenerOpts } = {}) {
  const flag = env.KEEPER_SVR_SHADOW;
  if (flag !== "1") return { started: false, reason: [undefined, "", "0"].includes(flag) ? "SVR_SHADOW_OFF" : "SVR_SHADOW_FLAG_INVALID" };
  const dir = path.join(path.resolve(stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR), "svr_shadow");
  const append = createBoundedJsonl(path.join(dir, "triggers.jsonl"));
  const listener = createSvrListener({ feedTable: loadSvrFeedTable(), onTrigger: append, ...listenerOpts });
  const status = () => {
    try {
      writeJsonAtomic(path.join(dir, "status.json"), { schema: SVR_STATUS_SCHEMA, asOfMs: Date.now(), mode: "shadow",
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, ...listener.stats() });
    } catch { /* the next tick retries */ }
  };
  const t = setInterval(status, statusEveryMs);
  return { started: true, dir, listener, done: listener.start(), stop() { clearInterval(t); listener.stop(); status(); } };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const run = runSvrShadow();
  if (!run.started) console.log(JSON.stringify({ svr_shadow: run.reason }));
  else for (const s of ["SIGINT", "SIGTERM"]) process.on(s, () => { run.stop(); process.exit(0); });
}
