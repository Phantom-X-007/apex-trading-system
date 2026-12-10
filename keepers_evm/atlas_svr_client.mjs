// OEV P6 (lane-b): read-only Chainlink SVR Atlas auction client for Base (8453) and Arbitrum (42161). SHADOW ONLY.
//
// The only frame this module can ever write to the socket is SUBSCRIBE_FRAME (solver_subscribe "userOperations"). It has
// no signing, no solver-operation builder and no submit method: bids are spec PRs P7/P9, not this file. Behind
// KEEPER_ATLAS_SHADOW=1 (default 0) it logs parsed auctions to a bounded JSONL file plus a status file; nothing else reads it.
//
// Wire format: docs.chain.link/data-feeds/svr-feeds/searcher-onboarding-atlas (fetched 2026-12-09), the SDK type
// UserOperationPartialRaw (github.com/FastLane-Labs/atlas-sdk-go @ 25e48369, types/user_operation.go) and a live read-only
// capture of 2026-12-09 (keepers_evm/test/fixtures/atlas_svr_capture_2026-12-09.jsonl). Live frames carry `hints`
// {aggregator, medianPrice, rawReport, forwardData} plus a zero `from`, and every Atlas chain (BNB, Monad, ...) on one stream.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const ATLAS_SVR_WS_URL = "wss://svr-bid-endpoint.chain.link/ws/solver";
export const ATLAS_RESULT_QUERY_URL = "https://solver-query-api-fra.fastlane-labs.xyz/";
export const SUBSCRIBE_FRAME = Object.freeze(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "solver_subscribe", params: ["userOperations"] }));

// Pinned per chain. Provenance: (1) the Chainlink docs "Contract References" table (Atlas v1.6.4 + DappControl);
// (2) FastLane-Labs/atlas-config @ 8f3c6871 configs/chain-configs-multi-version.json, entry "1.6.4" (atlas,
// atlasVerification); (3) read-only eth_call on two providers per chain (Base: mainnet.base.org + base-rpc.publicnode.com
// at ~67,979,914; Arbitrum: arb1.arbitrum.io + arbitrum-one-rpc.publicnode.com at ~531,606,374), all four identical:
// Atlas.VERIFICATION() == atlasVerification, AtlasVerification.ATLAS() == atlas, AtlasVerification.eip712Domain() ==
// ("AtlasVerification", "1.6.4", chainId, itself), DAppControl.ATLAS() == atlas, DAppControl.getSolverGasLimit() ==
// 6,000,000, Atlas.ESCROW_DURATION() == 64 (Base) / 128 (Arbitrum) blocks.
export const ATLAS_PINS = Object.freeze({
  8453: Object.freeze({ chainId: 8453, atlas: "0x583dcfef0d240dc80753f0f0b26513fee27d9b77", atlasVerification: "0x6e1886aeca75160baa5610b7c1d3a895198c61cf",
    dAppControl: "0xa5e1a36938769cbd5a26f5e19d8fcb379f597c83", eip712Version: "1.6.4", escrowBlocks: 64, solverGasLimit: 6_000_000n }),
  42161: Object.freeze({ chainId: 42161, atlas: "0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1", atlasVerification: "0xac116abb948e26b023c9c4815ab001845fbf54ff",
    dAppControl: "0xe15bba987c002ecc3586e81244517877d294d291", eip712Version: "1.6.4", escrowBlocks: 128, solverGasLimit: 6_000_000n }),
});

export const REFUSAL = Object.freeze(Object.fromEntries([
  "FRAME_TOO_LARGE", "MALFORMED_JSON", "MALFORMED_ENVELOPE", "UNKNOWN_METHOD", "UNKNOWN_RESPONSE", "UNKNOWN_TYPE", "RPC_ERROR",
  "NOT_SUBSCRIBED", "SUBSCRIPTION_MISMATCH", "UNKNOWN_FIELD", "MISSING_FIELD", "BAD_FIELD", "BAD_AUCTION_ID", "CHAIN_NOT_PINNED",
  "ATLAS_MISMATCH", "CONTROL_MISMATCH", "DAPP_MISMATCH", "HINTS_MISSING", "BAD_HINT", "STALE_DEADLINE", "STALE_SOCKET",
  "STREAM_STALE", "DUPLICATE_AUCTION", "BELOW_DEDUP_FLOOR", "NOT_CHECKSUMMED",
].map((k) => [k, k])));

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const QTY_RE = /^0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/; // JSON-RPC quantity (geth hexutil.Big): no leading zeros, <= 256 bits
const BYTES_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const ADDR_RE = /^0x[0-9a-fA-F]{40}$/;
const B32_RE = /^0x[0-9a-fA-F]{64}$/;
const UOP_REQUIRED = Object.freeze(["chainId", "userOpHash", "to", "gas", "maxFeePerGas", "deadline", "dapp", "control"]);
const UOP_OPTIONAL = Object.freeze(["hints", "value", "data", "from"]); // SDK: omitempty
const refuse = (code, detail = "") => Object.freeze({ ok: false, code, detail: String(detail).slice(0, 160) });
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

/** Pure, chain-independent: every field, hint and deadline check an SVR auction must pass on ANY Atlas chain. The ONE
 * validator for both pinned and foreign chains (so they cannot drift): parseAuctionResult only adds the per-chain pins on
 * top, and a frame is refused CHAIN_NOT_PINNED (which counts as stream liveness) only after this returned ok. */
function validateAuctionResult(result, headBlock) {
  if (!isObj(result)) return refuse(REFUSAL.MALFORMED_ENVELOPE, "result");
  for (const k of Object.keys(result)) if (k !== "auction_id" && k !== "partial_user_operation") return refuse(REFUSAL.UNKNOWN_FIELD, k);
  if (typeof result.auction_id !== "string" || !UUID_RE.test(result.auction_id)) return refuse(REFUSAL.BAD_AUCTION_ID);
  const u = result.partial_user_operation;
  if (!isObj(u)) return refuse(REFUSAL.MISSING_FIELD, "partial_user_operation");
  for (const k of Object.keys(u)) if (!UOP_REQUIRED.includes(k) && !UOP_OPTIONAL.includes(k)) return refuse(REFUSAL.UNKNOWN_FIELD, k);
  for (const k of UOP_REQUIRED) if (!(k in u)) return refuse(REFUSAL.MISSING_FIELD, k);
  const qty = {};
  for (const k of ["chainId", "gas", "maxFeePerGas", "deadline", ...("value" in u ? ["value"] : [])]) {
    if (typeof u[k] !== "string" || !QTY_RE.test(u[k])) return refuse(REFUSAL.BAD_FIELD, k);
    qty[k] = BigInt(u[k]);
  }
  for (const k of ["to", "dapp", "control", ...("from" in u ? ["from"] : [])]) {
    if (typeof u[k] !== "string" || !ADDR_RE.test(u[k])) return refuse(REFUSAL.BAD_FIELD, k);
  }
  if (typeof u.userOpHash !== "string" || !B32_RE.test(u.userOpHash)) return refuse(REFUSAL.BAD_FIELD, "userOpHash");
  if ("data" in u && (typeof u.data !== "string" || !BYTES_RE.test(u.data))) return refuse(REFUSAL.BAD_FIELD, "data");
  if (qty.maxFeePerGas === 0n || qty.gas === 0n) return refuse(REFUSAL.BAD_FIELD, "zero gas or maxFeePerGas");
  const h = u.hints; // an open map in the SDK: unknown hint keys are tolerated, the two SVR keys are required
  if (!isObj(h)) return refuse(REFUSAL.HINTS_MISSING);
  if (typeof h.aggregator !== "string" || !ADDR_RE.test(h.aggregator)) return refuse(REFUSAL.BAD_HINT, "aggregator");
  if (typeof h.medianPrice !== "string" || !QTY_RE.test(h.medianPrice) || BigInt(h.medianPrice) === 0n) return refuse(REFUSAL.BAD_HINT, "medianPrice");
  for (const k of ["rawReport", "forwardData"]) if (k in h && (typeof h[k] !== "string" || !BYTES_RE.test(h[k]))) return refuse(REFUSAL.BAD_HINT, k);
  const head = headBlock == null ? null : BigInt(headBlock);
  if (head !== null && qty.deadline <= head) return refuse(REFUSAL.STALE_DEADLINE, `${qty.deadline} <= head ${head}`);
  return { ok: true, u, qty, h };
}

/** Pure: a `result` object of a solver_subscription notification -> typed auction, or a named refusal. */
export function parseAuctionResult(result, { headBlock = null } = {}) {
  const v = validateAuctionResult(result, headBlock);
  if (!v.ok) return v;
  const { u, qty, h } = v;
  const pin = ATLAS_PINS[String(qty.chainId)];
  if (!pin) return refuse(REFUSAL.CHAIN_NOT_PINNED, String(qty.chainId));
  if (u.to.toLowerCase() !== pin.atlas) return refuse(REFUSAL.ATLAS_MISMATCH, u.to);
  if (u.control.toLowerCase() !== pin.dAppControl) return refuse(REFUSAL.CONTROL_MISMATCH, u.control);
  if (u.dapp.toLowerCase() !== pin.dAppControl) return refuse(REFUSAL.DAPP_MISMATCH, u.dapp);
  // Report struct word 0 = uint32 observationsTimestamp (docs "transmitSecondary"); anything wider is not a timestamp.
  const w0 = typeof h.rawReport === "string" && h.rawReport.length >= 66 ? BigInt(h.rawReport.slice(0, 66)) : null;
  return Object.freeze({
    ok: true, kind: "auction", auctionId: result.auction_id.toLowerCase(), chainId: pin.chainId, userOpHash: u.userOpHash.toLowerCase(),
    atlas: pin.atlas, control: pin.dAppControl, gas: qty.gas, maxFeePerGas: qty.maxFeePerGas, deadline: qty.deadline,
    from: "from" in u ? u.from.toLowerCase() : null, aggregator: h.aggregator.toLowerCase(), medianPrice: BigInt(h.medianPrice),
    reportTimestamp: w0 !== null && w0 < 2n ** 32n ? Number(w0) : null,
    rawReportSha256: typeof h.rawReport === "string" ? crypto.createHash("sha256").update(h.rawReport.toLowerCase()).digest("hex") : null,
    rawReportBytes: typeof h.rawReport === "string" ? (h.rawReport.length - 2) / 2 : 0,
    forwardDataBytes: typeof h.forwardData === "string" ? (h.forwardData.length - 2) / 2 : 0,
  });
}

/** Pure: one WebSocket frame -> {kind: subscribed | rpc_error | auction} or a named refusal. */
export function parseAtlasFrame(raw, { subscriptionId = null, headBlock = null, maxFrameBytes = 262_144 } = {}) {
  const text = typeof raw === "string" ? raw : Buffer.isBuffer(raw) || raw instanceof ArrayBuffer ? Buffer.from(raw).toString("utf8") : null;
  if (text === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, typeof raw);
  if (Buffer.byteLength(text, "utf8") > maxFrameBytes) return refuse(REFUSAL.FRAME_TOO_LARGE, Buffer.byteLength(text, "utf8"));
  let m;
  try { m = JSON.parse(text); } catch { return refuse(REFUSAL.MALFORMED_JSON); }
  if (!isObj(m) || m.jsonrpc !== "2.0") return refuse(REFUSAL.MALFORMED_ENVELOPE, "jsonrpc");
  if ("method" in m) {
    if (m.method !== "solver_subscription") return refuse(REFUSAL.UNKNOWN_METHOD, m.method);
    if (!isObj(m.params) || typeof m.params.subscription !== "string") return refuse(REFUSAL.MALFORMED_ENVELOPE, "params");
    if (subscriptionId === null) return refuse(REFUSAL.NOT_SUBSCRIBED);
    if (m.params.subscription !== subscriptionId) return refuse(REFUSAL.SUBSCRIPTION_MISMATCH, m.params.subscription);
    const ctx = { headBlock: typeof headBlock === "function" ? null : headBlock };
    if (typeof headBlock === "function" && isObj(m.params.result) && isObj(m.params.result.partial_user_operation)) {
      const c = m.params.result.partial_user_operation.chainId;
      if (typeof c === "string" && QTY_RE.test(c)) ctx.headBlock = headBlock(Number(BigInt(c)));
    }
    return parseAuctionResult(m.params.result, ctx);
  }
  if ("id" in m) {
    if (isObj(m.error)) return refuse(REFUSAL.RPC_ERROR, `${m.error.code}: ${m.error.message}`);
    if (m.id === 1 && typeof m.result === "string" && UUID_RE.test(m.result)) return Object.freeze({ ok: true, kind: "subscribed", subscriptionId: m.result });
    return refuse(REFUSAL.UNKNOWN_RESPONSE, `id ${m.id}`);
  }
  return refuse(REFUSAL.UNKNOWN_TYPE);
}

/** Pure: the read-only solver_getSolverOperationResult request body (docs: EIP-55 addresses). P6 never has a signature of its own. */
export function buildResultQuery({ auctionId, userOperationHash, solverOperationFrom, signature }) {
  if (typeof auctionId !== "string" || !UUID_RE.test(auctionId)) return refuse(REFUSAL.BAD_AUCTION_ID);
  if (typeof userOperationHash !== "string" || !B32_RE.test(userOperationHash)) return refuse(REFUSAL.BAD_FIELD, "userOperationHash");
  if (typeof solverOperationFrom !== "string" || !ADDR_RE.test(solverOperationFrom)) return refuse(REFUSAL.BAD_FIELD, "solverOperationFrom");
  // Shape check only (mixed case): the keccak EIP-55 verification arrives with P7; a one-case address never matches the cache.
  const hex = solverOperationFrom.slice(2);
  if (/[a-f]/.test(hex) === false || /[A-F]/.test(hex) === false) return refuse(REFUSAL.NOT_CHECKSUMMED);
  if (typeof signature !== "string" || !/^0x[0-9a-fA-F]{130}$/.test(signature)) return refuse(REFUSAL.BAD_FIELD, "signature");
  return Object.freeze({ ok: true, body: JSON.stringify({ jsonrpc: "2.0", id: auctionId, method: "solver_getSolverOperationResult",
    params: [{ auctionId, userOperationHash, solverOperationFrom, signature }] }) });
}

/** Pure: the result-query response -> {auctionId, solverOperationFrom, outcome, included} or a named refusal. */
export function parseResultResponse(json) {
  if (!isObj(json) || json.jsonrpc !== "2.0") return refuse(REFUSAL.MALFORMED_ENVELOPE);
  if (isObj(json.error)) return refuse(REFUSAL.RPC_ERROR, `${json.error.code}: ${json.error.message}`);
  const r = json.result;
  if (!isObj(r)) return refuse(REFUSAL.MISSING_FIELD, "result");
  for (const k of ["auctionId", "solverOperationFrom", "result"]) if (typeof r[k] !== "string" || r[k].length === 0 || r[k].length > 200) return refuse(REFUSAL.MISSING_FIELD, k);
  return Object.freeze({ ok: true, auctionId: r.auctionId, solverOperationFrom: r.solverOperationFrom, outcome: r.result, included: r.result === "included" });
}

/** Read-only HTTP POST of a validated result query to the pinned FastLane query API. */
export async function queryAtlasResult(params, { fetchImpl = globalThis.fetch, timeoutMs = 3_000 } = {}) {
  const q = buildResultQuery(params);
  if (!q.ok) return q;
  const res = await fetchImpl(ATLAS_RESULT_QUERY_URL, { method: "POST", headers: { "content-type": "application/json" }, body: q.body, signal: AbortSignal.timeout(timeoutMs) });
  return parseResultResponse(await res.json());
}

const MAX_TIMER_MS = 2_147_483_647; // Node clamps a larger setTimeout delay to 1 ms
const NATIVE_WS = typeof globalThis.WebSocket === "function" ? globalThis.WebSocket : null; // (accessing it loads undici)
const UNDICI_GLOBAL_DISPATCHER = Symbol.for("undici.globalDispatcher.1");

/** Native (undici) WebSocket has no terminate(), and its close() waits for the peer's close reply with no deadline (tested:
 * a peer that withholds it keeps the socket CLOSING and its TCP connection open indefinitely). The hard-close path is the
 * documented WebSocketInit `dispatcher`: it delegates every request to the current global dispatcher and hands the upgraded
 * TCP socket to `onSocket` (handler `onUpgrade` in undici 6, `onRequestUpgrade` in undici 7). null if undici is absent. */
function nativeTransportInit(onSocket) {
  if (typeof globalThis[UNDICI_GLOBAL_DISPATCHER]?.dispatch !== "function") return null;
  const hook = { onUpgrade: 2, onRequestUpgrade: 3 }; // index of the socket argument
  return { dispatcher: { dispatch(opts, handler) {
    const h = new Proxy(handler, { get(target, k) {
      const v = Reflect.get(target, k, target);
      if (typeof v !== "function") return v;
      if (!(k in hook)) return v.bind(target);
      return (...args) => { onSocket(args[hook[k]]); return v.apply(target, args); };
    } });
    return globalThis[UNDICI_GLOBAL_DISPATCHER].dispatch(opts, h);
  } } };
}

const pct = (arr, p) => { if (arr.length === 0) return null; const s = [...arr].sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))]; };

/** WS client: reconnect with capped backoff, data-silence staleness, bounded dedup + latency rings. Sends SUBSCRIBE_FRAME only.
 *
 * Socket ownership: exactly one socket is current (`ws`). A socket stops being current in one place (`retire`), which
 * clears the subscription and schedules the single reconnect; it never waits for that socket's close event (a half-open
 * peer may never send one). A retired socket's late open, frames, error or close can then neither deliver an auction,
 * resubscribe, clear a stall nor schedule a second reconnect. Retiring calls close(); if no close event follows within
 * `closeGraceMs` the socket is hard-closed (terminate(), or the captured native TCP socket's destroy()); a socket with
 * neither path loses every listener and is counted `unreleased`. So at most one socket is open beyond those in grace.
 *
 * Liveness (the stall timer): only a frame proving the subscription delivers is live — the ack that opens it, an auction
 * that is accepted (new, pinned, above the dedup floor), or a fully validated auction for another Atlas chain on the same
 * subscription (CHAIN_NOT_PINNED is returned only after validateAuctionResult, the same validator a pinned auction passes:
 * every field, the SVR hints and the deadline; only the pin comparisons differ. The shared stream is mostly other chains). Every other refused frame (garbage, oversize, unknown, RPC error, wrong subscription, bad field, address
 * mismatch, repeated ack, duplicate or below-floor replay) leaves the stall timer and all other state untouched.
 *
 * Dedup (at most once per auction_id per client, across reconnects, bounded memory): ids are kept per pinned chain up to
 * `seenCap` each; beyond that the LOWEST deadline is evicted and becomes that chain's floor. An auction at or below its
 * chain's floor can no longer be proven unseen, so it is refused BELOW_DEDUP_FLOOR (a live auction's deadline is near
 * head, far above the floor of the seenCap-th older deadline). */
export function createAtlasSvrClient({ url = ATLAS_SVR_WS_URL, WebSocketImpl = globalThis.WebSocket, onAuction = () => {}, onRefusal = () => {},
  headBlock = null, now = Date.now, reconnectDelayMs = 1_000, maxReconnectDelayMs = 30_000, staleAfterMs = 120_000,
  maxFrameBytes = 262_144, seenCap = 4_096, latencyCap = 2_048, closeGraceMs = 5_000 } = {}) {
  if (typeof WebSocketImpl !== "function") throw new TypeError("WebSocketImpl required");
  for (const [k, v] of Object.entries({ reconnectDelayMs, maxReconnectDelayMs, staleAfterMs, maxFrameBytes, seenCap, latencyCap, closeGraceMs })) {
    if (!Number.isSafeInteger(v) || v < 1) throw new RangeError(`${k} must be a positive integer`);
  }
  if (closeGraceMs > MAX_TIMER_MS) throw new RangeError(`closeGraceMs must be <= ${MAX_TIMER_MS}`);
  if (maxReconnectDelayMs < reconnectDelayMs) throw new RangeError("maxReconnectDelayMs must be >= reconnectDelayMs");
  let ws = null; let subscriptionId = null; let closed = false; let retries = 0; let timer = null;
  let lastFrameMs = null; let aliveMs = now(); let stale = false; // aliveMs: last frame proving a live subscription
  const seen = new Map(); const seenPerChain = new Map(); const dedupFloor = new Map(); const parseUs = []; const lagMs = [];
  const st = { frames: 0, auctions: 0, duplicates: 0, connects: 0, closes: 0, errors: 0, hardClosed: 0, unreleased: 0, refusals: {} };
  const conns = new WeakMap(); // socket -> {transport, closeSeen, grace}
  const retiring = new Set(); // retired sockets inside their close grace window
  const markAlive = (ms) => { aliveMs = ms; stale = false; };
  const countRefusal = (r) => { st.refusals[r.code] = (st.refusals[r.code] ?? 0) + 1; onRefusal(r); };
  const ring = (arr, v, cap) => { arr.push(v); if (arr.length > cap) arr.shift(); };
  function schedule() {
    if (closed || timer) return;
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(retries++, 10));
    timer = setTimeout(() => { timer = null; connect(); }, delay);
    timer.unref?.();
  }
  /** The only way a socket stops being current. Idempotent; a no-op for a socket that is not current. */
  function retire(sock, { reconnect = true } = {}) {
    if (sock === null || sock !== ws) return;
    ws = null; subscriptionId = null;
    try { sock.close(); } catch { /* already closing */ }
    const c = conns.get(sock);
    if (c && !c.closeSeen && !c.grace) {
      retiring.add(sock);
      c.grace = setTimeout(() => hardClose(sock, c), closeGraceMs);
      c.grace.unref?.();
    }
    if (reconnect) schedule();
  }
  /** close() got no close event within closeGraceMs: release the transport without the peer. */
  function hardClose(sock, c) {
    retiring.delete(sock); c.grace = null;
    if (c.closeSeen) return;
    try {
      if (typeof sock.terminate === "function") { sock.terminate(); st.hardClosed++; return; }
      if (c.transport && typeof c.transport.destroy === "function") { c.transport.destroy(); st.hardClosed++; return; }
    } catch { /* fall through: count it */ }
    sock.onopen = null; sock.onmessage = null; sock.onerror = null; sock.onclose = null;
    st.unreleased++;
  }
  function connect() {
    if (closed || ws !== null) return;
    subscriptionId = null; aliveMs = now(); stale = false;
    let sock;
    const c = { transport: null, closeSeen: false, grace: null };
    const init = WebSocketImpl === NATIVE_WS ? nativeTransportInit((t) => { c.transport = t; }) : null;
    try { sock = init ? new WebSocketImpl(url, init) : new WebSocketImpl(url); } catch { st.errors++; schedule(); return; }
    ws = sock; st.connects++; conns.set(sock, c);
    sock.onopen = () => { if (sock === ws && !closed) sock.send(SUBSCRIBE_FRAME); };
    sock.onerror = () => { st.errors++; };
    sock.onclose = () => {
      st.closes++; c.closeSeen = true; c.transport = null;
      if (c.grace) { clearTimeout(c.grace); c.grace = null; retiring.delete(sock); }
      if (sock !== ws) return;
      ws = null; subscriptionId = null; schedule();
    };
    sock.onmessage = (ev) => handleFrame(sock, ev && typeof ev === "object" && "data" in ev ? ev.data : ev);
  }
  function remember(a) {
    seen.set(a.auctionId, { chainId: a.chainId, deadline: a.deadline });
    const n = (seenPerChain.get(a.chainId) ?? 0) + 1;
    if (n <= seenCap) { seenPerChain.set(a.chainId, n); return; }
    let lowId = null; let low = null;
    for (const [id, e] of seen) if (e.chainId === a.chainId && (low === null || e.deadline < low)) { lowId = id; low = e.deadline; }
    seen.delete(lowId); seenPerChain.set(a.chainId, n - 1);
    if (!dedupFloor.has(a.chainId) || low > dedupFloor.get(a.chainId)) dedupFloor.set(a.chainId, low);
  }
  function handleFrame(sock, raw) {
    if (closed) return;
    if (sock !== ws) { countRefusal(refuse(REFUSAL.STALE_SOCKET)); return; }
    const recvMs = now(); lastFrameMs = recvMs; st.frames++;
    const t0 = process.hrtime.bigint();
    const r = parseAtlasFrame(raw, { subscriptionId, headBlock, maxFrameBytes });
    ring(parseUs, Number(process.hrtime.bigint() - t0) / 1_000, latencyCap);
    if (!r.ok) { if (r.code === REFUSAL.CHAIN_NOT_PINNED) markAlive(recvMs); countRefusal(r); return; }
    if (r.kind === "subscribed") { if (subscriptionId === null) { subscriptionId = r.subscriptionId; retries = 0; markAlive(recvMs); } return; }
    if (seen.has(r.auctionId)) { st.duplicates++; countRefusal(refuse(REFUSAL.DUPLICATE_AUCTION, r.auctionId)); return; }
    const floor = dedupFloor.get(r.chainId);
    if (floor !== undefined && r.deadline <= floor) {
      st.duplicates++; countRefusal(refuse(REFUSAL.BELOW_DEDUP_FLOOR, `${r.auctionId} deadline ${r.deadline} <= ${floor}`)); return;
    }
    remember(r);
    markAlive(recvMs);
    st.auctions++;
    if (r.reportTimestamp !== null) ring(lagMs, recvMs - r.reportTimestamp * 1_000, latencyCap);
    onAuction(Object.freeze({ ...r, recvMs }));
  }
  /** No live-subscription frame for staleAfterMs (silence, garbage or no ack): STREAM_STALE once per stall, and the socket
   * is retired and replaced at once (not on its close event). Each new connection gets a fresh window. */
  function checkStale() {
    if (closed || now() - aliveMs <= staleAfterMs) return Object.freeze({ ok: true });
    if (!stale) { stale = true; countRefusal(refuse(REFUSAL.STREAM_STALE, `${now() - aliveMs} ms`)); retire(ws); }
    return refuse(REFUSAL.STREAM_STALE);
  }
  connect();
  return Object.freeze({
    checkStale,
    close() { closed = true; if (timer) clearTimeout(timer); timer = null; retire(ws, { reconnect: false }); },
    stats: () => ({ ...st, refusals: { ...st.refusals }, subscribed: subscriptionId !== null, stale, lastFrameMs, seen: seen.size, retiring: retiring.size,
      dedupFloor: Object.fromEntries([...dedupFloor].map(([c, d]) => [c, d.toString()])),
      parseUsP50: pct(parseUs, 50), parseUsP99: pct(parseUs, 99), reportLagMsP50: pct(lagMs, 50), reportLagMsP99: pct(lagMs, 99) }),
  });
}

const DEFAULT_STATE_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "state", "paper", "keepers_evm");
const jsonl = (o) => `${JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : v))}\n`;

/** KEEPER_ATLAS_SHADOW=1: subscribe and log (bounded JSONL with one rotation + atomic status file). Any other value: inactive. */
export function startAtlasShadow({ env = process.env, stateDir = null, maxJsonlBytes = 8 * 1024 * 1024, statusEveryMs = 5_000, ...clientOpts } = {}) {
  const flag = env.KEEPER_ATLAS_SHADOW ?? "0";
  if (flag !== "0" && flag !== "1" && flag !== "") throw new RangeError("KEEPER_ATLAS_SHADOW must be 0 or 1");
  if (flag !== "1") return Object.freeze({ active: false, close: () => {}, stats: () => null });
  for (const [k, v] of Object.entries({ maxJsonlBytes, statusEveryMs })) {
    if (!Number.isSafeInteger(v) || v < 1) throw new RangeError(`${k} must be a positive integer`); // NaN: no rotation / 1 ms loop
  }
  const dir = path.resolve(stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR);
  fs.mkdirSync(dir, { recursive: true });
  const logPath = path.join(dir, "atlas_svr_shadow.jsonl");
  const statusPath = path.join(dir, "atlas_svr_shadow_status.json");
  let writeErrors = 0; // a full disk never throws out of a socket handler; the status file shows it
  const append = (o) => {
    try {
      const line = jsonl(o);
      let size = 0;
      try { size = fs.statSync(logPath).size; } catch { /* new file */ }
      if (size > 0 && size + Buffer.byteLength(line) > maxJsonlBytes) fs.renameSync(logPath, `${logPath}.1`);
      fs.appendFileSync(logPath, line);
    } catch { writeErrors++; }
  };
  const client = createAtlasSvrClient({ ...clientOpts, onAuction: (a) => append({ ev: "auction", ...a }),
    onRefusal: (r) => { if (r.code !== REFUSAL.CHAIN_NOT_PINNED) append({ ev: "refusal", t: Date.now(), code: r.code, detail: r.detail }); } });
  const writeStatus = () => {
    client.checkStale();
    try {
      fs.writeFileSync(`${statusPath}.tmp`, jsonl({ mode: "SHADOW_READ_ONLY", bidCapable: false, updatedMs: Date.now(), writeErrors, ...client.stats() }));
      fs.renameSync(`${statusPath}.tmp`, statusPath);
    } catch { writeErrors++; }
  };
  const iv = setInterval(writeStatus, statusEveryMs);
  iv.unref?.();
  return Object.freeze({ active: true, logPath, statusPath, stats: client.stats, close() { clearInterval(iv); client.close(); writeStatus(); } });
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const s = startAtlasShadow();
  if (!s.active) console.log("KEEPER_ATLAS_SHADOW is not 1: nothing to do (shadow ships off).");
  else {
    console.log(`atlas svr shadow: logging to ${s.logPath}`);
    const keep = setInterval(() => {}, 60_000);
    for (const sig of ["SIGINT", "SIGTERM"]) process.on(sig, () => { clearInterval(keep); s.close(); process.exit(0); });
  }
}
