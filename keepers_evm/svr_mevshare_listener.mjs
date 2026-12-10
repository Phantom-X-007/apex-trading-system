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
const HASH_HEX = /^0x[0-9a-fA-F]{64}$/;
const ADDR_HEX = /^0x[0-9a-fA-F]{40}$/;
const TX_FIELDS = [["to", ADDR_HEX], ["hash", HASH_HEX], ["functionSelector", /^0x[0-9a-fA-F]{8}$/],
  ["callData", /^0x(?:[0-9a-fA-F]{2})*$/], ["chainId", /^0x[0-9a-fA-F]{1,64}$/]];

export const SVR_REFUSALS = Object.freeze(Object.fromEntries([
  "HINT_NOT_OBJECT", "HINT_HASH_INVALID", "HINT_NO_TXS", "HINT_CHAIN_MISMATCH", "HINT_SELECTOR_MISMATCH",
  "HINT_CALLDATA_MISSING", "NOT_SVR_FORWARD", "FORWARD_ABI_INVALID", "AGGREGATOR_NOT_PINNED", "NOT_TRANSMIT_SECONDARY",
  "TRANSMIT_ABI_INVALID", "REPORT_ABI_INVALID", "REPORT_OBSERVATIONS_UNSORTED", "HINT_MULTIPLE_SVR_UPDATES",
  "HINT_STATE_BLOCK_MISSING", "STALE_TARGET_BLOCK_PASSED", "HINT_JSON_INVALID", "HINT_OVERSIZE", "STREAM_STALE",
  "HINT_FIELD_INVALID", "HINT_DECODE_ERROR",
].map((k) => [k, k])));
const R = SVR_REFUSALS;
const refuse = (refusal, detail = null) => ({ ok: false, refusal, detail });
class AbiError extends Error {}
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
// an optional hint field is absent (undefined/null) or a string matching `re`; any other JSON type is malformed. Never coerces.
const fieldOk = (v, re) => v === undefined || v === null || (typeof v === "string" && re.test(v));
const kind = (v) => (v === null ? "null" : Array.isArray(v) ? "array" : typeof v);
const int192 = (b, o, what) => { // a two's-complement int192 word must be the sign extension of its low 192 bits
  const v = BigInt.asIntN(256, u256(b, o));
  if (BigInt.asIntN(192, v) !== v) throw new AbiError(`${what} outside int192`);
  return v;
};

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
    int192(rep, 96, "juelsPerFeeCoin");
    const { at, len } = dyn(rep, 0, 64, 32, MAX_OBSERVATIONS);
    if (!len) throw new AbiError("no observations");
    const obs = [];
    for (let i = 0; i < len; i++) {
      const v = int192(rep, at + 32 * i, "observation");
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
export function decodeSvrHint(event, table, opts = {}) {
  try {
    return decodeHint(event, table, opts);
  } catch (e) { // unreachable by construction (every field is type-checked); a frame can never throw out of the decoder
    return refuse(R.HINT_DECODE_ERROR, e instanceof Error ? e.name : kind(e));
  }
}

/**
 * Whole-frame validation, run before any classification: null when every field the decoder reads (hash, stateBlock, txs
 * and each tx's to/hash/functionSelector/callData/chainId) is absent or well-formed and every tx claims chain 1, else the
 * refusal. So NOT_SVR_FORWARD / HINT_NO_TXS can only describe a well-formed frame; a malformed one is a counted refusal.
 */
function frameRefusal(event) {
  if (!isObj(event)) return refuse(R.HINT_NOT_OBJECT);
  if (typeof event.hash !== "string" || !HASH_HEX.test(event.hash)) return refuse(R.HINT_HASH_INVALID);
  if (!fieldOk(event.stateBlock, BLOCK_HEX)) return refuse(R.HINT_FIELD_INVALID, `stateBlock:${kind(event.stateBlock)}`);
  const txs = event.txs;
  if (txs !== undefined && txs !== null && !Array.isArray(txs)) return refuse(R.HINT_FIELD_INVALID, `txs:${kind(txs)}`);
  for (const [i, tx] of (txs ?? []).entries()) {
    if (!isObj(tx)) return refuse(R.HINT_FIELD_INVALID, `txs[${i}]:${kind(tx)}`);
    for (const [k, re] of TX_FIELDS) if (!fieldOk(tx[k], re)) return refuse(R.HINT_FIELD_INVALID, `txs[${i}].${k}:${kind(tx[k])}`);
    if (typeof tx.chainId === "string" && !/^0x0*1$/.test(tx.chainId)) return refuse(R.HINT_CHAIN_MISMATCH, tx.chainId.slice(0, 20));
  }
  return null;
}

/** True only for a frame that passes whole-frame validation and carries a stateBlock: only such a frame may move the cutoff. */
export const hintWellFormed = (event) => frameRefusal(event) === null && typeof event.stateBlock === "string";

function decodeHint(event, table, { headBlock = null, blockSpan = DEFAULT_BLOCK_SPAN } = {}) {
  const bad = frameRefusal(event);
  if (bad) return bad;
  const txs = event.txs;
  if (!txs?.length) return refuse(R.HINT_NO_TXS);
  const hits = [];
  let first = null;
  txs.forEach((tx, i) => { // every tx is an object whose read fields are absent or well-formed strings (frameRefusal)
    const sel = typeof tx.functionSelector === "string" ? tx.functionSelector.toLowerCase() : null;
    const cdSel = typeof tx.callData === "string" && tx.callData.length >= 10 ? tx.callData.slice(0, 10).toLowerCase() : null;
    if (sel !== SVR_FORWARD_SELECTOR && !(sel === null && cdSel === SVR_FORWARD_SELECTOR)) return;
    const r = cdSel !== null && cdSel !== SVR_FORWARD_SELECTOR ? refuse(R.HINT_SELECTOR_MISMATCH, cdSel) : decodeTx(tx, table);
    if (r.ok) hits.push({ i, tx, ...r });
    else first ??= r;
  });
  if (hits.length > 1) return refuse(R.HINT_MULTIPLE_SVR_UPDATES, String(hits.length));
  if (!hits.length) return first ?? refuse(R.NOT_SVR_FORWARD);
  if (typeof event.stateBlock !== "string" || !BLOCK_HEX.test(event.stateBlock)) return refuse(R.HINT_STATE_BLOCK_MISSING);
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

/**
 * Incremental SSE parser (`data:` lines, `:` comments) over raw bytes: the caps count UTF-8 bytes, not UTF-16 units. CR/LF
 * bytes never occur inside a UTF-8 multi-byte sequence, so lines split on bytes and only complete lines are decoded. Chunks
 * are Uint8Array (as fetch delivers) or strings; a string chunk ending in a high surrogate holds that unit back until the
 * next chunk, so strings are encoded exactly as the whole text would be, whatever the split. An event over maxEventBytes (the sum of its data payloads + 1 per line) is
 * dropped WHOLE: nothing of it is emitted, however the bytes are chunked. A line longer than lineMax = maxEventBytes + 5
 * (the longest `data: ` line that can fit) drops its event whatever its field, so at most lineMax bytes are ever buffered.
 * The parser tracks line position explicitly: when an over-long line is abandoned mid-way, the bytes up to its terminator
 * are skipped as part of that line, so its terminator is never mistaken for the blank line that ends the event.
 */
export function createSseParser({ onData, maxEventBytes = 1_048_576 }) {
  const CR = 0x0d, LF = 0x0a, lineMax = maxEventBytes + 5;
  const dec = new TextDecoder();
  // pending: the bytes of an unterminated line (copies); skipping: inside an abandoned over-long line, until its terminator;
  // afterCR: the previous chunk ended with a CR terminator, so a leading LF is the second half of that CRLF
  // hiSur: a high surrogate that ended the previous string chunk; its low half (if any) opens the next chunk
  let pending = [], pendingLen = 0, skipping = false, afterCR = false, data = [], size = 0, oversize = false, hiSur = "";
  const stats = { events: 0, comments: 0, oversize: 0 };
  const drop = () => { oversize = true; data = []; size = 0; };
  const line = (l) => {
    if (!l.length) {
      if (oversize) stats.oversize++;
      else if (data.length) { stats.events++; onData(data.join("\n")); }
      data = []; size = 0; oversize = false;
    } else if (l[0] === 0x3a) stats.comments++;
    else if (!oversize && l.toString("latin1", 0, 4) === "data" && (l.length === 4 || l[4] === 0x3a)) {
      const v = l.subarray(l[5] === 0x20 ? 6 : 5);
      size += v.length + 1;
      if (size > maxEventBytes) drop(); else data.push(dec.decode(v));
    }
  };
  const endLine = (seg) => { // a terminator was seen: `seg` is the rest of the current line
    if (skipping) { skipping = false; return; } // the end of an abandoned line; its event is already dropped
    const l = pendingLen ? Buffer.concat([...pending, seg]) : seg;
    pending = []; pendingLen = 0;
    if (l.length > lineMax) drop(); else line(l);
  };
  const hold = (seg) => { // an unterminated tail: buffered up to lineMax; past that the line is abandoned and its event dropped
    if (skipping || !seg.length) return;
    if (pendingLen + seg.length > lineMax) { pending = []; pendingLen = 0; skipping = true; drop(); return; }
    pending.push(Buffer.from(seg)); // copy, so a consumed chunk is not retained
    pendingLen += seg.length;
  };
  return {
    stats,
    bufferedBytes: () => pendingLen,
    reset() { pending = []; pendingLen = 0; skipping = false; afterCR = false; data = []; size = 0; oversize = false; hiSur = ""; },
    push(chunk) {
      let b;
      if (typeof chunk === "string") {
        let s = hiSur + chunk;
        const last = s.charCodeAt(s.length - 1);
        hiSur = last >= 0xd800 && last <= 0xdbff ? s[s.length - 1] : "";
        if (hiSur) s = s.slice(0, -1);
        b = Buffer.from(s, "utf8");
      } else {
        const raw = Buffer.from(chunk.buffer, chunk.byteOffset, chunk.byteLength);
        // a lone high surrogate before a byte chunk encodes as it would have alone (U+FFFD), as Buffer.from always did
        b = hiSur ? Buffer.concat([Buffer.from(hiSur, "utf8"), raw]) : raw;
        hiSur = "";
      }
      if (!b.length) return;
      let start = 0;
      if (afterCR) { afterCR = false; if (b[0] === LF) start = 1; }
      for (let i = start; i < b.length; i++) {
        const c = b[i];
        if (c !== LF && c !== CR) continue;
        endLine(b.subarray(start, i));
        if (c === CR) { if (i + 1 === b.length) afterCR = true; else if (b[i + 1] === LF) i++; }
        start = i + 1;
      }
      hold(b.subarray(start));
    },
  };
}

/** Run a cleanup step; a throw/rejection (already closed or errored) is ignored and a hung one is abandoned after 1 s. */
const settle = async (fn) => {
  let t = null;
  try {
    await Promise.race([Promise.resolve().then(fn), new Promise((r) => { t = setTimeout(r, 1000); t.unref?.(); })]);
  } catch { /* the request is already aborted; nothing else to release */ } finally { clearTimeout(t); }
};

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
  const c = { hints: 0, svrCandidates: 0, triggers: 0, duplicates: 0, reconnects: 0, staleAborts: 0, sinkErrors: 0, refusals: {} };
  // since = last byte received, or the start of the current connect attempt (so a hung connect is aborted too)
  let headBlock = null, since = 0, inFlight = false, connected = false, stopped = false, ctrl = null, timer = null, lastError = null;
  const keep = (a, v) => { a.push(v); if (a.length > latencyWindow) a.shift(); };
  const sink = (fn, v) => { // a failing trigger/refusal sink is counted; it never tears down the stream
    try { return fn(v); } catch { c.sinkErrors++; return undefined; }
  };
  const reject = (r) => { c.refusals[r.refusal] = (c.refusals[r.refusal] ?? 0) + 1; return sink(onRefusal, r); };

  /**
   * Never throws. Gating state (the stale-block cutoff and the de-dup set) moves only on an accepted frame: a trigger, or a
   * non-SVR hint that also passes whole-frame validation (checked here again, not inferred from the refusal code). A frame
   * rejected at any stage (SSE framing, JSON, field validation, decode) changes neither.
   */
  function handleData(text, arrivalMs = nowMs()) {
    const t0 = performance.now();
    c.hints++;
    let ev;
    try { ev = JSON.parse(text); } catch { return reject(refuse(R.HINT_JSON_INVALID)); }
    const res = decodeSvrHint(ev, feedTable, { headBlock });
    const ms = performance.now() - t0;
    keep(lat.all, ms);
    const nonSvr = !res.ok && (res.refusal === R.NOT_SVR_FORWARD || res.refusal === R.HINT_NO_TXS);
    if ((res.ok || nonSvr) && hintWellFormed(ev)) headBlock = Math.max(headBlock ?? 0, Number.parseInt(ev.stateBlock, 16));
    if (nonSvr) return undefined;
    c.svrCandidates++;
    keep(lat.svr, ms);
    if (!res.ok) return reject({ ...res, hintHash: isObj(ev) && typeof ev.hash === "string" && HASH_HEX.test(ev.hash) ? ev.hash : null });
    if (seen.has(res.trigger.hintHash)) { c.duplicates++; return undefined; }
    seen.add(res.trigger.hintHash);
    if (seen.size > dedupMax) seen.delete(seen.values().next().value);
    c.triggers++;
    return sink(onTrigger, { ...res.trigger, receivedAtMs: arrivalMs, decodeMs: +ms.toFixed(3) });
  }

  const parser = createSseParser({ onData: (d) => handleData(d), maxEventBytes });
  const health = () => (connected && nowMs() - since <= staleMs ? { ok: true } : { ok: false, refusal: R.STREAM_STALE });

  async function loop() {
    for (let attempt = 0; !stopped;) {
      ctrl = new AbortController();
      parser.reset();
      inFlight = true; since = nowMs();
      let res = null, reader = null;
      try {
        // redirect "error": the GET never leaves the pinned origin (a 3xx is a failed attempt, never followed)
        res = await fetchImpl(MEVSHARE_STREAM_URL, {
          method: "GET", headers: { accept: "text/event-stream" }, redirect: "error", signal: ctrl.signal,
        });
        if (res.redirected || res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400)) throw new Error("REDIRECT_REFUSED");
        if (!res.ok || !res.body) throw new Error(`HTTP_${res.status}`);
        connected = true; since = nowMs();
        reader = res.body.getReader();
        for (let r = await reader.read(); !r.done; r = await reader.read()) {
          since = nowMs(); attempt = 0;
          parser.push(r.value);
        }
        lastError = "STREAM_ENDED";
      } catch (e) {
        lastError = stopped ? "STOPPED" : ctrl.signal.aborted ? R.STREAM_STALE : String(e?.message ?? e).slice(0, 120);
      } finally { // every exit (end, error, stale, stop) aborts the request and releases the body before any reconnect
        ctrl.abort();
        await settle(() => (reader ? reader.cancel() : res?.body?.cancel?.()));
        await settle(() => reader?.releaseLock?.());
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
    if (n > maxBytes) return false; // a row larger than the cap is never written
    if (size && size + n > maxBytes) {
      try { fs.renameSync(file, `${file}.1`); } catch (e) { if (e?.code !== "ENOENT") throw e; }
      size = 0;
    }
    fs.appendFileSync(file, line, { mode: 0o600 });
    size += n;
    return true;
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
