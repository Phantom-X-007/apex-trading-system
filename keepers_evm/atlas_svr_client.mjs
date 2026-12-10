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
//
// TRUST BOUNDARY (R7). Untrusted: the remote WebSocket peer (every frame, every field, any order, replays), environment /
// config values, and the file system (state dir, JSONL, status file). Each is validated and refused with a named code or a
// named startup error. Trusted but fallible: the locally injected adapters (now, monotonicNow, headBlock, onAuction,
// onRefusal, fetchImpl, json(), the WebSocket constructor) are in-process code we supply. Their ordinary failures (throw,
// reject now or later, never settle, a bad value) can neither corrupt output nor hide a stall. Objects crafted to defeat
// promise handling itself (a then() that re-enters its callbacks, a native promise whose species lookup throws, a rejection
// the adapter creates and drops) are out of scope EXCEPT as contained by three structural rules:
//   B. Fail toward stall: every bad monotonic reading (throw, NaN, non-number, async, backwards) counts as one full
//      `checkIntervalMs` of elapsed time, never zero; CLOCK_FAULT_AFTER consecutive bad readings force a reconnect (counted
//      CLOCK_FAULT); and every checkStale() call counts as at least one check interval of silence, so no sequence of clock
//      readings can delay stall detection beyond staleAfterMs + one check interval (checked every checkIntervalMs).
//   C. Process containment: every value handed to any settle callback, on any invocation, gets a rejection handler; and the
//      standalone shadow process (runStandaloneShadow, the file run as main, never on import) counts any unhandled rejection
//      or uncaught exception in its status file, logs one bounded line and keeps running (it holds no funds, sends nothing).
//   D. One row per (chain, auction_id) per de-dup window (R7b). Every auction must carry the signed oracle report
//      (hints.rawReport); its observation timestamp is read from the report BYTES only (word 0), never from any other field.
//      Rule 1: a report older than maxReportAgeMs (default 10 min), or more than maxReportSkewMs (default 2 min) in the
//      future, relative to the wall clock's high-water mark, is AUCTION_STALE / AUCTION_FUTURE (counted, never written, not
//      liveness); an unreadable wall clock is AUCTION_CLOCK_UNAVAILABLE. Rule 2: an accepted id is bound to a digest of the
//      whole parsed auction and held while its report is within dedupWindowMs (default 2 x maxReportAgeMs + skew) of that
//      high-water mark; a replay inside the window is DUPLICATE_AUCTION (identical) or AUCTION_REPLAY_CHANGED (anything
//      differs). An id evicted after the window can only come back with the SAME report (refused by rule 1, because
//      dedupWindowMs >= maxReportAgeMs and the high-water mark never decreases) or with a NEW report (new content, a new row).
//      `seenCap` per chain is a last-resort memory cap: at it, the oldest-by-report id is evicted early (`dedupEvictedEarly`).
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
  "STREAM_STALE", "DUPLICATE_AUCTION", "NOT_CHECKSUMMED",
  // R5 input sweep: bad head telemetry / clock readings, a failed or uncorrelated result query, a caught internal error.
  "BAD_HEAD", "BAD_CLOCK", "QUERY_FAILED", "RESULT_MISMATCH", "INTERNAL_ERROR",
  // R7: repeated bad monotonic readings (rule B); a replayed auction id whose content changed (rule D).
  "CLOCK_FAULT", "AUCTION_REPLAY_CHANGED",
  // R7b (rule D): the report is outside [high-water - maxReportAgeMs, high-water + maxReportSkewMs], no usable wall clock,
  // or no observation timestamp in the report bytes.
  "AUCTION_STALE", "AUCTION_FUTURE", "AUCTION_CLOCK_UNAVAILABLE", "REPORT_TIMESTAMP_MISSING",
].map((k) => [k, k])));
/** Rule B: this many consecutive bad monotonic readings force a reconnect (CLOCK_FAULT). */
export const CLOCK_FAULT_AFTER = 3;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const QTY_RE = /^0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/; // JSON-RPC quantity (geth hexutil.Big): no leading zeros, <= 256 bits
const BYTES_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const ADDR_RE = /^0x[0-9a-fA-F]{40}$/;
const B32_RE = /^0x[0-9a-fA-F]{64}$/;
const UOP_REQUIRED = Object.freeze(["chainId", "userOpHash", "to", "gas", "maxFeePerGas", "deadline", "dapp", "control"]);
const UOP_OPTIONAL = Object.freeze(["hints", "value", "data", "from"]); // SDK: omitempty
const MAX_HEAD = 2n ** 64n;
const MAX_TIMER_MS = 2_147_483_647; // Node clamps a larger setTimeout / setInterval delay to 1 ms (a hot loop)
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const errName = (e) => { try { return e instanceof Error ? e.name : typeof e; } catch { return "unknown"; } };
/** Any value -> a bounded string, never a throw (a JSON `{"toString":1}` or a symbol breaks String() / templates). */
function safeDetail(d) {
  try { return (typeof d === "string" ? d : isObj(d) || Array.isArray(d) ? JSON.stringify(d) : String(d)).slice(0, 160); } catch { return "<unprintable>"; }
}
const refuse = (code, detail = "") => Object.freeze({ ok: false, code, detail: safeDetail(detail) });
const NATIVE_THEN = Promise.prototype.then;
const MAX_THEN_DEPTH = 8;
const noop = () => {};
/** R6: the ONE way this module touches a value returned by an adapter (head provider, clocks, onAuction / onRefusal, fetchImpl,
 * json()). Returns true if `v` is a native promise or a thenable, and settles it so that nothing it carries or produces is
 * ever left as an unhandled rejection: onOk(value) or onErr(error) is called at most once, possibly later or never (a
 * never-settling value). R5's helper attached a handler through `v.then` and ignored what that call returned; an async
 * `then` (or any `then` returning a promise) that rejects then ended the process (Codex R5 P2).
 *  - A native promise (any subclass, any own or overridden `then`) is settled with the intrinsic Promise.prototype.then; its
 *    own `then` is never called. (Known limit, as for a promise the adapter creates and drops itself: a native promise whose
 *    `constructor` / species lookup throws cannot be given a handler by any JS code.)
 *  - A foreign thenable's `then` getter is read once; a throw from it or from `then` is onErr. Its RETURN value is settled
 *    the same way (a rejection there is onErr), and a fulfilled value that is itself a thenable is settled recursively, up
 *    to MAX_THEN_DEPTH (deeper is onErr). onOk never receives a thenable.
 *  - R7 rule C: EVERY value handed to the foreign `then`'s callbacks, on EVERY invocation (a hostile then() may call them
 *    again later, e.g. resolve(12n) then resolve(Promise.reject(..)): Codex R6 P2), gets a rejection handler if it is a
 *    native promise (contain(); O(1), never calls foreign code). Only the first invocation is acted on. */
const contain = (x) => { try { NATIVE_THEN.call(x, noop, noop); } catch { /* not a native promise: it cannot reject unhandled */ } };
function settle(v, onOk, onErr, depth = 0) {
  if (v === null || (typeof v !== "object" && typeof v !== "function")) return false;
  try { NATIVE_THEN.call(v, onOk, onErr); return true; } catch { /* not a native promise */ }
  let then;
  try { then = v.then; } catch (e) { contain(e); onErr(e); return true; }
  if (typeof then !== "function") return false;
  if (depth >= MAX_THEN_DEPTH) { onErr(new RangeError("thenable chain too deep")); return true; }
  let done = false;
  const ok = (x) => { if (done) { contain(x); return; } done = true; if (!settle(x, onOk, onErr, depth + 1)) onOk(x); };
  const err = (e) => { contain(e); if (done) return; done = true; onErr(e); };
  try {
    const r = then.call(v, ok, err);
    if (r !== v) settle(r, noop, err, depth + 1);
  } catch (e) { err(e); }
  return true;
}
/** A possibly-async adapter result -> a native promise of a box {value} (a box, so the value's own `then` is never read
 * again by promise adoption). Rejects on the adapter's error; never leaves a rejection unhandled. */
const adopt = (v) => new Promise((resolve, reject) => {
  const box = (value) => resolve({ __proto__: null, value });
  try { if (!settle(v, box, reject)) box(v); } catch (e) { reject(e); }
});
const jsonl = (o) => `${JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : v))}\n`;
const optsOf = (o) => (o === null || o === undefined ? {} : isObj(o) ? o : null);

/** A head reading -> {ok, head: bigint | null} or BAD_HEAD. null / undefined: no head known. Otherwise a non-negative safe
 * integer or a bigint below 2^64, returned synchronously. NaN, Infinity, negative, fractional, strings, objects and
 * promises (a rejection is swallowed here, never left unhandled) are BAD_HEAD and are never converted. */
function toHead(v) {
  if (v === null || v === undefined) return { ok: true, head: null };
  if (typeof v === "bigint") return v >= 0n && v < MAX_HEAD ? { ok: true, head: v } : refuse(REFUSAL.BAD_HEAD, v);
  if (typeof v === "number") return Number.isSafeInteger(v) && v >= 0 ? { ok: true, head: BigInt(v) } : refuse(REFUSAL.BAD_HEAD, v);
  if (settle(v, noop, noop)) return refuse(REFUSAL.BAD_HEAD, "async head (must be synchronous)");
  return refuse(REFUSAL.BAD_HEAD, typeof v);
}
/** headBlock is a value or a function of the chain id; a throwing provider is BAD_HEAD like a bad reading. */
function resolveHead(headBlock, chainId) {
  if (typeof headBlock !== "function") return toHead(headBlock);
  let v;
  try { v = headBlock(chainId); } catch (e) { return refuse(REFUSAL.BAD_HEAD, `headBlock threw ${errName(e)}`); }
  return toHead(v);
}

/** Pure, chain-independent: every field, hint and deadline check an SVR auction must pass on ANY Atlas chain. The ONE
 * validator for both pinned and foreign chains (so they cannot drift): parseAuctionResult only adds the per-chain pins on
 * top, and a frame is refused CHAIN_NOT_PINNED (which counts as stream liveness) only after this returned ok. The head
 * provider is consulted last, only for a structurally valid frame; a bad reading is BAD_HEAD (never liveness). */
function validateAuctionResult(result, headBlock) {
  if (!isObj(result)) return refuse(REFUSAL.MALFORMED_ENVELOPE, "result");
  for (const k of Object.keys(result)) if (k !== "auction_id" && k !== "partial_user_operation") return refuse(REFUSAL.UNKNOWN_FIELD, k);
  if (typeof result.auction_id !== "string" || !UUID_RE.test(result.auction_id)) return refuse(REFUSAL.BAD_AUCTION_ID);
  const u = result.partial_user_operation;
  if (!isObj(u)) return refuse(REFUSAL.MISSING_FIELD, "partial_user_operation");
  for (const k of Object.keys(u)) if (!UOP_REQUIRED.includes(k) && !UOP_OPTIONAL.includes(k)) return refuse(REFUSAL.UNKNOWN_FIELD, k);
  for (const k of UOP_REQUIRED) if (!Object.hasOwn(u, k)) return refuse(REFUSAL.MISSING_FIELD, k);
  const qty = {};
  for (const k of ["chainId", "gas", "maxFeePerGas", "deadline", ...(Object.hasOwn(u, "value") ? ["value"] : [])]) {
    if (typeof u[k] !== "string" || !QTY_RE.test(u[k])) return refuse(REFUSAL.BAD_FIELD, k);
    qty[k] = BigInt(u[k]);
  }
  for (const k of ["to", "dapp", "control", ...(Object.hasOwn(u, "from") ? ["from"] : [])]) {
    if (typeof u[k] !== "string" || !ADDR_RE.test(u[k])) return refuse(REFUSAL.BAD_FIELD, k);
  }
  if (typeof u.userOpHash !== "string" || !B32_RE.test(u.userOpHash)) return refuse(REFUSAL.BAD_FIELD, "userOpHash");
  if (Object.hasOwn(u, "data") && (typeof u.data !== "string" || !BYTES_RE.test(u.data))) return refuse(REFUSAL.BAD_FIELD, "data");
  if (qty.maxFeePerGas === 0n || qty.gas === 0n) return refuse(REFUSAL.BAD_FIELD, "zero gas or maxFeePerGas");
  const h = u.hints; // an open map in the SDK: unknown hint keys are tolerated, the two SVR keys are required
  if (!isObj(h)) return refuse(REFUSAL.HINTS_MISSING);
  if (typeof h.aggregator !== "string" || !ADDR_RE.test(h.aggregator)) return refuse(REFUSAL.BAD_HINT, "aggregator");
  if (typeof h.medianPrice !== "string" || !QTY_RE.test(h.medianPrice) || BigInt(h.medianPrice) === 0n) return refuse(REFUSAL.BAD_HINT, "medianPrice");
  for (const k of ["rawReport", "forwardData"]) if (Object.hasOwn(h, k) && (typeof h[k] !== "string" || !BYTES_RE.test(h[k]))) return refuse(REFUSAL.BAD_HINT, k);
  const hd = resolveHead(headBlock, Number(qty.chainId));
  if (!hd.ok) return hd;
  if (hd.head !== null && qty.deadline <= hd.head) return refuse(REFUSAL.STALE_DEADLINE, `${qty.deadline} <= head ${hd.head}`);
  return { ok: true, u, qty, h };
}

/** Pure: a `result` object of a solver_subscription notification -> typed auction, or a named refusal. */
export function parseAuctionResult(result, opts) {
  const o = optsOf(opts);
  if (o === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, "options");
  const v = validateAuctionResult(result, o.headBlock ?? null);
  if (!v.ok) return v;
  const { u, qty, h } = v;
  const pin = Object.hasOwn(ATLAS_PINS, String(qty.chainId)) ? ATLAS_PINS[String(qty.chainId)] : null;
  if (!pin) return refuse(REFUSAL.CHAIN_NOT_PINNED, String(qty.chainId));
  if (u.to.toLowerCase() !== pin.atlas) return refuse(REFUSAL.ATLAS_MISMATCH, u.to);
  if (u.control.toLowerCase() !== pin.dAppControl) return refuse(REFUSAL.CONTROL_MISMATCH, u.control);
  if (u.dapp.toLowerCase() !== pin.dAppControl) return refuse(REFUSAL.DAPP_MISMATCH, u.dapp);
  // Report struct word 0 = uint32 observationsTimestamp (docs "transmitSecondary"); anything wider is not a timestamp.
  const w0 = typeof h.rawReport === "string" && h.rawReport.length >= 66 ? BigInt(h.rawReport.slice(0, 66)) : null;
  return Object.freeze({
    ok: true, kind: "auction", auctionId: result.auction_id.toLowerCase(), chainId: pin.chainId, userOpHash: u.userOpHash.toLowerCase(),
    atlas: pin.atlas, control: pin.dAppControl, gas: qty.gas, maxFeePerGas: qty.maxFeePerGas, deadline: qty.deadline,
    from: Object.hasOwn(u, "from") ? u.from.toLowerCase() : null, aggregator: h.aggregator.toLowerCase(), medianPrice: BigInt(h.medianPrice),
    reportTimestamp: w0 !== null && w0 < 2n ** 32n ? Number(w0) : null,
    rawReportSha256: typeof h.rawReport === "string" ? crypto.createHash("sha256").update(h.rawReport.toLowerCase()).digest("hex") : null,
    rawReportBytes: typeof h.rawReport === "string" ? (h.rawReport.length - 2) / 2 : 0,
    forwardDataBytes: typeof h.forwardData === "string" ? (h.forwardData.length - 2) / 2 : 0,
  });
}

/** Pure: one WebSocket frame -> {kind: subscribed | rpc_error | auction} or a named refusal. Never throws. */
export function parseAtlasFrame(raw, opts) {
  const o = optsOf(opts);
  if (o === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, "options");
  const { subscriptionId = null, headBlock = null, maxFrameBytes = 262_144 } = o;
  if (!Number.isSafeInteger(maxFrameBytes) || maxFrameBytes < 1) return refuse(REFUSAL.BAD_FIELD, "maxFrameBytes");
  if (subscriptionId !== null && typeof subscriptionId !== "string") return refuse(REFUSAL.BAD_FIELD, "subscriptionId");
  const text = typeof raw === "string" ? raw : Buffer.isBuffer(raw) || raw instanceof ArrayBuffer ? Buffer.from(raw).toString("utf8") : null;
  if (text === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, typeof raw);
  if (Buffer.byteLength(text, "utf8") > maxFrameBytes) return refuse(REFUSAL.FRAME_TOO_LARGE, Buffer.byteLength(text, "utf8"));
  let m;
  try { m = JSON.parse(text); } catch { return refuse(REFUSAL.MALFORMED_JSON); }
  if (!isObj(m) || m.jsonrpc !== "2.0") return refuse(REFUSAL.MALFORMED_ENVELOPE, "jsonrpc");
  if (Object.hasOwn(m, "method")) {
    if (m.method !== "solver_subscription") return refuse(REFUSAL.UNKNOWN_METHOD, m.method);
    if (!isObj(m.params) || typeof m.params.subscription !== "string") return refuse(REFUSAL.MALFORMED_ENVELOPE, "params");
    if (subscriptionId === null) return refuse(REFUSAL.NOT_SUBSCRIBED);
    if (m.params.subscription !== subscriptionId) return refuse(REFUSAL.SUBSCRIPTION_MISMATCH, m.params.subscription);
    return parseAuctionResult(m.params.result, { headBlock });
  }
  if (Object.hasOwn(m, "id")) {
    if (isObj(m.error)) return refuse(REFUSAL.RPC_ERROR, `${safeDetail(m.error.code)}: ${safeDetail(m.error.message)}`);
    if (m.id === 1 && typeof m.result === "string" && UUID_RE.test(m.result)) return Object.freeze({ ok: true, kind: "subscribed", subscriptionId: m.result });
    return refuse(REFUSAL.UNKNOWN_RESPONSE, `id ${safeDetail(m.id)}`);
  }
  return refuse(REFUSAL.UNKNOWN_TYPE);
}

/** Pure: the read-only solver_getSolverOperationResult request body (docs: EIP-55 addresses). P6 never has a signature of its own. */
export function buildResultQuery(params) {
  if (!isObj(params)) return refuse(REFUSAL.MALFORMED_ENVELOPE, "params");
  const { auctionId, userOperationHash, solverOperationFrom, signature } = params;
  if (typeof auctionId !== "string" || !UUID_RE.test(auctionId)) return refuse(REFUSAL.BAD_AUCTION_ID);
  if (typeof userOperationHash !== "string" || !B32_RE.test(userOperationHash)) return refuse(REFUSAL.BAD_FIELD, "userOperationHash");
  if (typeof solverOperationFrom !== "string" || !ADDR_RE.test(solverOperationFrom)) return refuse(REFUSAL.BAD_FIELD, "solverOperationFrom");
  // Shape check only (mixed case): the keccak EIP-55 verification arrives with P7; a one-case address never matches the cache.
  const hex = solverOperationFrom.slice(2);
  if (/[a-f]/.test(hex) === false || /[A-F]/.test(hex) === false) return refuse(REFUSAL.NOT_CHECKSUMMED);
  if (typeof signature !== "string" || !/^0x[0-9a-fA-F]{130}$/.test(signature)) return refuse(REFUSAL.BAD_FIELD, "signature");
  return Object.freeze({ ok: true, auctionId, solverOperationFrom, body: JSON.stringify({ jsonrpc: "2.0", id: auctionId, method: "solver_getSolverOperationResult",
    params: [{ auctionId, userOperationHash, solverOperationFrom, signature }] }) });
}

/** Pure: the result-query response -> {auctionId, solverOperationFrom, outcome, included} or a named refusal. */
export function parseResultResponse(json) {
  if (!isObj(json) || json.jsonrpc !== "2.0") return refuse(REFUSAL.MALFORMED_ENVELOPE);
  if (isObj(json.error)) return refuse(REFUSAL.RPC_ERROR, `${safeDetail(json.error.code)}: ${safeDetail(json.error.message)}`);
  const r = json.result;
  if (!isObj(r)) return refuse(REFUSAL.MISSING_FIELD, "result");
  for (const k of ["auctionId", "solverOperationFrom", "result"]) if (typeof r[k] !== "string" || r[k].length === 0 || r[k].length > 200) return refuse(REFUSAL.MISSING_FIELD, k);
  return Object.freeze({ ok: true, auctionId: r.auctionId, solverOperationFrom: r.solverOperationFrom, outcome: r.result, included: r.result === "included" });
}

/** Read-only HTTP POST of a validated result query to the pinned FastLane query API. Always resolves (never rejects) to a
 * parsed result or a named refusal: a bad option, a throwing / rejecting / never-settling fetch, a body that is not JSON,
 * or a response for another auction or solver (RESULT_MISMATCH) never reads as `included`. */
export async function queryAtlasResult(params, opts) {
  let timer = null;
  try {
    const o = optsOf(opts);
    if (o === null) return refuse(REFUSAL.BAD_FIELD, "options");
    const { fetchImpl = globalThis.fetch, timeoutMs = 3_000 } = o;
    if (typeof fetchImpl !== "function") return refuse(REFUSAL.BAD_FIELD, "fetchImpl");
    if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > MAX_TIMER_MS) return refuse(REFUSAL.BAD_FIELD, "timeoutMs");
    const q = buildResultQuery(params);
    if (!q.ok) return q;
    const work = (async () => {
      let res; let json;
      // adopt(), never a bare await: awaiting a foreign thenable calls its `then` and drops what that returns (R6).
      try { res = (await adopt(fetchImpl(ATLAS_RESULT_QUERY_URL, { method: "POST", headers: { "content-type": "application/json" }, body: q.body, signal: AbortSignal.timeout(timeoutMs) }))).value; } catch (e) { return refuse(REFUSAL.QUERY_FAILED, errName(e)); }
      try { json = (await adopt(res.json())).value; } catch (e) { return refuse(REFUSAL.MALFORMED_JSON, errName(e)); }
      const r = parseResultResponse(json);
      if (!r.ok) return r;
      if (r.auctionId.toLowerCase() !== q.auctionId.toLowerCase() || r.solverOperationFrom.toLowerCase() !== q.solverOperationFrom.toLowerCase()) {
        return refuse(REFUSAL.RESULT_MISMATCH, `${r.auctionId} / ${r.solverOperationFrom}`);
      }
      return r;
    })();
    const expire = new Promise((resolve) => { timer = setTimeout(() => resolve(refuse(REFUSAL.QUERY_FAILED, "timeout")), timeoutMs); });
    return await Promise.race([work, expire]);
  } catch (e) {
    return refuse(REFUSAL.INTERNAL_ERROR, errName(e));
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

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
const validMs = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0;

/** A clock reading: finite, non-negative ms, read synchronously; null otherwise (a throw, or an async value, which is settled). */
function readClock(fn) {
  let v;
  try { v = fn(); } catch { return null; }
  if (settle(v, noop, noop)) return null;
  return validMs(v) ? v : null;
}
const defaultMonotonicNow = () => performance.now();

const CLIENT_OPTS = Object.freeze(["url", "WebSocketImpl", "onAuction", "onRefusal", "headBlock", "now", "monotonicNow", "reconnectDelayMs", "maxReconnectDelayMs",
  "staleAfterMs", "maxFrameBytes", "seenCap", "latencyCap", "closeGraceMs", "checkIntervalMs", "maxReportAgeMs", "maxReportSkewMs", "dedupWindowMs"]);
const DAY_MS = 86_400_000;
const CLIENT_INT_MAX = Object.freeze({ reconnectDelayMs: MAX_TIMER_MS, maxReconnectDelayMs: MAX_TIMER_MS, closeGraceMs: MAX_TIMER_MS,
  staleAfterMs: Number.MAX_SAFE_INTEGER, maxFrameBytes: 16 * 1024 * 1024, seenCap: 1_000_000, latencyCap: 1_000_000, checkIntervalMs: MAX_TIMER_MS,
  maxReportAgeMs: DAY_MS, maxReportSkewMs: DAY_MS, dedupWindowMs: 7 * DAY_MS });

function checkOptions(options, allowed, where) {
  if (options === undefined) return {};
  if (!isObj(options)) throw new TypeError(`${where}: options must be an object`);
  for (const k of Object.keys(options)) if (!allowed.includes(k)) throw new TypeError(`${where}: unknown option ${safeDetail(k)}`);
  return options;
}

/** Static config of the client, checked before any socket or file exists: an invalid value throws a TypeError / RangeError
 * naming it (refuse to start), never a socket storm, a hot timer or a crash at the first frame. */
function clientConfig(options, where = "createAtlasSvrClient") {
  const { url = ATLAS_SVR_WS_URL, WebSocketImpl = globalThis.WebSocket, onAuction = () => {}, onRefusal = () => {}, headBlock = null, now = Date.now,
    monotonicNow = defaultMonotonicNow, reconnectDelayMs = 1_000, maxReconnectDelayMs = 30_000, staleAfterMs = 120_000, maxFrameBytes = 262_144, seenCap = 65_536, latencyCap = 2_048,
    closeGraceMs = 5_000, checkIntervalMs = 5_000, maxReportAgeMs = 600_000, maxReportSkewMs = 120_000, dedupWindowMs: dedupWindowOpt } =
    checkOptions(options, CLIENT_OPTS, where);
  const dedupWindowMs = dedupWindowOpt === undefined && Number.isSafeInteger(maxReportAgeMs) && Number.isSafeInteger(maxReportSkewMs)
    ? 2 * maxReportAgeMs + maxReportSkewMs : dedupWindowOpt;
  if (typeof url !== "string" || !/^wss?:\/\/\S+$/i.test(url)) throw new TypeError(`${where}: url must be a ws:// or wss:// URL`);
  if (typeof WebSocketImpl !== "function") throw new TypeError("WebSocketImpl required");
  for (const [k, f] of Object.entries({ onAuction, onRefusal, now, monotonicNow })) if (typeof f !== "function") throw new TypeError(`${where}: ${k} must be a function`);
  if (typeof headBlock !== "function" && !toHead(headBlock).ok) throw new RangeError(`${where}: headBlock must be null, an integer in [0, 2^64) or a function`);
  const ints = { reconnectDelayMs, maxReconnectDelayMs, staleAfterMs, maxFrameBytes, seenCap, latencyCap, closeGraceMs, checkIntervalMs,
    maxReportAgeMs, maxReportSkewMs, dedupWindowMs };
  for (const [k, v] of Object.entries(ints)) {
    if (!Number.isSafeInteger(v) || v < 1 || v > CLIENT_INT_MAX[k]) throw new RangeError(`${k} must be a positive integer <= ${CLIENT_INT_MAX[k]}`);
  }
  if (maxReconnectDelayMs < reconnectDelayMs) throw new RangeError("maxReconnectDelayMs must be >= reconnectDelayMs");
  // Rule D safety: an id leaves the window only once its report is older than maxReportAgeMs, so a same-report replay is stale.
  if (dedupWindowMs < maxReportAgeMs) throw new RangeError("dedupWindowMs must be >= maxReportAgeMs");
  const t0 = readClock(now);
  if (t0 === null) throw new RangeError(`${where}: now() must synchronously return finite, non-negative ms`);
  const m0 = readClock(monotonicNow);
  if (m0 === null) throw new RangeError(`${where}: monotonicNow() must synchronously return finite, non-negative ms`);
  return { url, WebSocketImpl, onAuction, onRefusal, headBlock, now, monotonicNow, t0, m0, ...ints };
}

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
 * every field, the SVR hints, a valid head reading and the deadline; only the pin comparisons differ. The shared stream is
 * mostly other chains). Every other refused frame (garbage, oversize, unknown, RPC error, wrong subscription, bad field,
 * address mismatch, BAD_HEAD, BAD_CLOCK, repeated ack, duplicate or changed replay, and every rule D window refusal:
 * AUCTION_STALE / AUCTION_FUTURE / AUCTION_CLOCK_UNAVAILABLE / REPORT_TIMESTAMP_MISSING) leaves the stall timer and all
 * other state untouched. A stale-but-valid frame is NOT liveness: a peer replaying old auctions must not mask a stall.
 *
 * External inputs never end the process (R5 sweep): every socket event handler and timer callback is guarded; callbacks
 * (onAuction, onRefusal) that throw or return a rejecting promise are counted in `callbackErrors`; a head provider or clock
 * that throws or returns a non-integer / non-finite / async value is a named refusal (BAD_HEAD, BAD_CLOCK); every value an
 * adapter returns goes through settle() (R6: including what a thenable's own `then` returns, and rejections that arrive
 * later or after close()); stall detection fails toward stall (rule B, see Time below); a socket whose constructor, handler
 * setup or subscribe send throws counts in `errors` and is retired (backoff reconnect). Anything else caught by a guard
 * counts `internalErrors` (expected 0).
 *
 * Dedup (rule D, R7b bounded report-timestamp window). IDENTITY RULE: at most one accepted row per (chain, auction_id) per
 * de-dup window, across reconnects, for ANY order or replay of frames. Time reference H = the wall clock's high-water mark
 * (the largest readable now() so far; it never decreases, so a backward wall step, BAD_CLOCK, cannot reopen a window). The
 * report time R = the uint32 observation timestamp in word 0 of hints.rawReport (the report bytes the DON signs and the chain
 * verifies on transmit; this client does not verify signatures, so R is only as honest as the peer, but no other field is
 * ever read for it: a forged or added timestamp field outside the report changes nothing). For a valid pinned auction:
 *   - no rawReport timestamp: REPORT_TIMESTAMP_MISSING (it could not be windowed); unreadable now(): AUCTION_CLOCK_UNAVAILABLE;
 *   - rule 1: H - R > maxReportAgeMs: AUCTION_STALE; R - H > maxReportSkewMs: AUCTION_FUTURE (counted, never written);
 *   - rule 2: ids whose R < H - dedupWindowMs are evicted first (`dedupEvicted`); then an id still held is DUPLICATE_AUCTION
 *     if the whole parsed auction is identical and AUCTION_REPLAY_CHANGED if anything differs (deadline, hash, report,
 *     chain, ...). Neither reaches onAuction. Otherwise the id is accepted and held with its R.
 * Why eviction is safe: an evicted id has R < H_evict - dedupWindowMs <= H_now - maxReportAgeMs, so a replay with the same
 * report is AUCTION_STALE; only a NEW report can bring the id back, and that is new content (a new row, by the rule above).
 * Memory: at the measured ~8,200 auctions/day/chain the default 22-minute window holds ~125 ids per chain. `seenCap` ids
 * per chain (~250 bytes each) is a last-resort cap: if a chain reaches it INSIDE the window, the oldest-by-R id is evicted
 * early and counted `dedupEvictedEarly` (a replay of that id while its report is still fresh could then be written again;
 * a nonzero count voids the identity guarantee for that run and is visible in the status file). New auctions are never
 * refused for memory. (R7 refused new ids DEDUP_FULL at the cap until restart: ~8 days of live traffic. R2-R6 evicted the
 * lowest DEADLINE, which a replay could raise: Codex R6 P2. R is signed report content, and the window only moves forward.) */
export function createAtlasSvrClient(options) {
  const { url, WebSocketImpl, onAuction, onRefusal, headBlock, now, monotonicNow, t0, m0, reconnectDelayMs, maxReconnectDelayMs, staleAfterMs,
    maxFrameBytes, seenCap, latencyCap, closeGraceMs, checkIntervalMs, maxReportAgeMs, maxReportSkewMs, dedupWindowMs } = clientConfig(options);
  let ws = null; let subscriptionId = null; let closed = false; let retries = 0; let timer = null;
  let lastFrameMs = null; let stale = false;
  // Time (R6, R7 rule B: fail toward stall). Elapsed time for the stall timer comes ONLY from monotonicNow (default
  // performance.now) and never decreases. A good reading adds its forward step. A BAD reading (unreadable: throw, NaN,
  // non-number, async; or backwards) is BAD_CLOCK and adds one full checkIntervalMs, never zero: a backward reading
  // re-baselines there; an unreadable one leaves the baseline, and the next good reading's step is reduced by what the bad
  // readings already added (`monoOwed`), so a transient fault on a good clock is not double counted (a fault followed by a
  // backward step forfeits that credit: fail toward stall). CLOCK_FAULT_AFTER consecutive bad readings: CLOCK_FAULT and the
  // socket is retired (reconnect). Independently, every checkStale() counts as at least one check interval of silence
  // (`checksSinceAlive`), so even a valid-looking frozen or crawling clock cannot delay detection past staleAfterMs + one
  // check interval when checkStale runs every checkIntervalMs (the shadow status timer). The wall clock `now` only stamps
  // frames (recvMs, report lag); a backward wall step is BAD_CLOCK and changes no timer.
  let monoLast = m0; let monoOwed = 0; let clockBad = 0; let elapsed = 0; let aliveAt = 0; let checksSinceAlive = 0; let wallLast = t0;
  let wallHigh = t0; // rule D time reference: the largest readable wall reading, never decreases
  // Rule D: auctionId -> {identity, chainId, tsMs}; per chain, a min-heap of held ids by (report ms, arrival seq).
  const seen = new Map(); const heaps = new Map(); let seq = 0; const parseUs = []; const lagMs = [];
  const st = { frames: 0, auctions: 0, duplicates: 0, connects: 0, closes: 0, errors: 0, hardClosed: 0, unreleased: 0, internalErrors: 0,
    dedupEvicted: 0, dedupEvictedEarly: 0, callbackErrors: { onAuction: 0, onRefusal: 0 }, refusals: {} };
  const conns = new WeakMap(); // socket -> {transport, closeSeen, grace}
  const retiring = new Set(); // retired sockets inside their close grace window
  const OK = Object.freeze({ ok: true });
  /** Wraps a socket handler / timer callback / public method: nothing thrown inside can reach the event loop. */
  const guard = (fn, fallback) => (...a) => { try { return fn(...a); } catch { st.internalErrors++; return fallback; } };
  /** Wall clock reading (ms) or null. Unreadable, or below the previous reading: BAD_CLOCK (the latter still returns it). */
  function wallNow(where) {
    const w = readClock(now);
    if (w === null) { countRefusal(refuse(REFUSAL.BAD_CLOCK, `${where}: now() unreadable`)); return null; }
    if (w < wallLast) countRefusal(refuse(REFUSAL.BAD_CLOCK, `${where}: wall clock stepped back ${wallLast - w} ms`));
    wallLast = w;
    if (w > wallHigh) wallHigh = w;
    return w;
  }
  /** Monotonic elapsed ms since the client started (never decreases), or null if monotonicNow() is unreadable. A bad
   * reading is BAD_CLOCK and adds one checkIntervalMs (rule B); CLOCK_FAULT_AFTER in a row retire the socket. */
  function elapsedNow(where) {
    const m = readClock(monotonicNow);
    if (m !== null && m >= monoLast) {
      const step = m - monoLast; const credit = Math.min(step, monoOwed);
      elapsed += step - credit; monoOwed = 0; monoLast = m; clockBad = 0;
      return elapsed;
    }
    elapsed += checkIntervalMs; // fail toward stall: a bad reading is a full check interval, never zero
    if (m === null) { monoOwed += checkIntervalMs; countRefusal(refuse(REFUSAL.BAD_CLOCK, `${where}: monotonicNow() unreadable (counted as ${checkIntervalMs} ms)`)); }
    else { monoOwed = 0; countRefusal(refuse(REFUSAL.BAD_CLOCK, `${where}: monotonic clock stepped back ${monoLast - m} ms (counted as ${checkIntervalMs} ms)`)); monoLast = m; }
    if (++clockBad >= CLOCK_FAULT_AFTER) {
      clockBad = 0;
      countRefusal(refuse(REFUSAL.CLOCK_FAULT, `${where}: ${CLOCK_FAULT_AFTER} consecutive bad monotonic readings`));
      retire(ws); // a no-op between sockets; otherwise an immediate reconnect with a fresh window
    }
    return m === null ? null : elapsed;
  }
  /** A user callback: a throw, or a returned promise / thenable that rejects (now or later, through `then`'s own return
   * value too), is counted once, never propagated or left unhandled. */
  function callUser(name, fn, arg) {
    let counted = false;
    const fail = () => { if (!counted) { counted = true; st.callbackErrors[name]++; } };
    try { settle(fn(arg), noop, fail); } catch { fail(); }
  }
  const markAlive = (e) => { aliveAt = e; checksSinceAlive = 0; stale = false; };
  const countRefusal = (r) => { st.refusals[r.code] = (st.refusals[r.code] ?? 0) + 1; callUser("onRefusal", onRefusal, r); };
  const ring = (arr, v, cap) => { arr.push(v); if (arr.length > cap) arr.shift(); };
  function schedule() {
    if (closed || timer) return;
    const delay = Math.min(maxReconnectDelayMs, reconnectDelayMs * 2 ** Math.min(retries++, 10));
    timer = setTimeout(guard(() => { timer = null; connect(); }), delay);
    timer.unref?.();
  }
  /** The only way a socket stops being current. Idempotent; a no-op for a socket that is not current. */
  function retire(sock, { reconnect = true } = {}) {
    if (sock === null || sock !== ws) return;
    ws = null; subscriptionId = null;
    try { sock.close(); } catch { /* already closing, or a hostile socket: the grace timer still hard-closes it */ }
    const c = conns.get(sock);
    if (c && !c.closeSeen && !c.grace) {
      retiring.add(sock);
      c.grace = setTimeout(guard(() => hardClose(sock, c)), closeGraceMs);
      c.grace.unref?.();
    }
    if (reconnect) schedule();
  }
  /** close() got no close event within closeGraceMs: release the transport without the peer. */
  function hardClose(sock, c) {
    retiring.delete(sock); c.grace = null;
    if (c.closeSeen) return;
    try { if (typeof sock.terminate === "function") { sock.terminate(); st.hardClosed++; return; } } catch { /* try the transport */ }
    try { if (c.transport && typeof c.transport.destroy === "function") { c.transport.destroy(); st.hardClosed++; return; } } catch { /* count it */ }
    try { sock.onopen = null; sock.onmessage = null; sock.onerror = null; sock.onclose = null; } catch { /* inert anyway: sock !== ws */ }
    st.unreleased++;
  }
  function connect() {
    if (closed || ws !== null) return;
    subscriptionId = null; stale = false;
    elapsedNow("connect"); // a fresh stall window per connection (a bad reading has already added its check interval)
    aliveAt = elapsed; checksSinceAlive = 0;
    let sock;
    const c = { transport: null, closeSeen: false, grace: null, subscribeSent: false };
    try {
      const init = WebSocketImpl === NATIVE_WS ? nativeTransportInit((x) => { c.transport = x; }) : null;
      sock = init ? new WebSocketImpl(url, init) : new WebSocketImpl(url);
    } catch { st.errors++; schedule(); return; }
    ws = sock; st.connects++; conns.set(sock, c);
    try {
      sock.onopen = guard(() => {
        if (sock !== ws || closed || c.subscribeSent) return; // a repeated open event never subscribes twice
        c.subscribeSent = true;
        try { sock.send(SUBSCRIBE_FRAME); } catch { st.errors++; retire(sock); }
      });
      sock.onerror = guard(() => { st.errors++; });
      sock.onclose = guard(() => {
        st.closes++; c.closeSeen = true; c.transport = null;
        if (c.grace) { clearTimeout(c.grace); c.grace = null; retiring.delete(sock); }
        if (sock !== ws) return;
        ws = null; subscriptionId = null; schedule();
      });
      sock.onmessage = guard((ev) => handleFrame(sock, ev));
    } catch { st.errors++; retire(sock); }
  }
  /** Rule D: an auction_id -> "<chainId>:<digest of the whole parsed auction>" (includes the report digest and R). */
  const identityOf = (a) => `${a.chainId}:${crypto.createHash("sha256").update(jsonl(a)).digest("hex").slice(0, 32)}`;
  const before = (x, y) => x.tsMs < y.tsMs || (x.tsMs === y.tsMs && x.seq < y.seq);
  function heapPush(h, e) {
    h.push(e);
    for (let i = h.length - 1; i > 0;) { const p = (i - 1) >> 1; if (!before(h[i], h[p])) break; [h[i], h[p]] = [h[p], h[i]]; i = p; }
  }
  function heapPop(h) {
    const top = h[0]; const last = h.pop();
    if (h.length > 0) {
      h[0] = last;
      for (let i = 0; ;) {
        const l = 2 * i + 1; const r = l + 1; let m = i;
        if (l < h.length && before(h[l], h[m])) m = l;
        if (r < h.length && before(h[r], h[m])) m = r;
        if (m === i) break;
        [h[i], h[m]] = [h[m], h[i]]; i = m;
      }
    }
    seen.delete(top.id);
    return top;
  }
  /** Rule 2: drop every held id of `chainId` (all chains if null) whose report is older than the window behind wallHigh. */
  function evictExpired(chainId = null) {
    const floor = wallHigh - dedupWindowMs;
    for (const [c, h] of heaps) {
      if (chainId !== null && c !== chainId) continue;
      while (h.length > 0 && h[0].tsMs < floor) { heapPop(h); st.dedupEvicted++; }
    }
  }
  /** Rule D, for a valid pinned auction: null if accepted (and now held), else the refusal. Never touches liveness. */
  function admit(r, recvMs) {
    if (r.reportTimestamp === null) return refuse(REFUSAL.REPORT_TIMESTAMP_MISSING, r.auctionId);
    if (recvMs === null) return refuse(REFUSAL.AUCTION_CLOCK_UNAVAILABLE, r.auctionId);
    const tsMs = r.reportTimestamp * 1_000;
    if (wallHigh - tsMs > maxReportAgeMs) return refuse(REFUSAL.AUCTION_STALE, `${r.auctionId} report ${wallHigh - tsMs} ms old`);
    if (tsMs - wallHigh > maxReportSkewMs) return refuse(REFUSAL.AUCTION_FUTURE, `${r.auctionId} report ${tsMs - wallHigh} ms ahead`);
    evictExpired(r.chainId);
    const id = identityOf(r);
    const held = seen.get(r.auctionId);
    if (held !== undefined) {
      if (held.identity === id) { st.duplicates++; return refuse(REFUSAL.DUPLICATE_AUCTION, r.auctionId); }
      return refuse(REFUSAL.AUCTION_REPLAY_CHANGED, `${r.auctionId} chain ${r.chainId} deadline ${r.deadline}`);
    }
    let h = heaps.get(r.chainId);
    if (h === undefined) { h = []; heaps.set(r.chainId, h); }
    const e = { id: r.auctionId, tsMs, seq: seq++ };
    seen.set(r.auctionId, { identity: id, chainId: r.chainId, tsMs });
    heapPush(h, e);
    while (h.length > seenCap) { heapPop(h); st.dedupEvictedEarly++; } // last resort: oldest report first
    return null;
  }
  function handleFrame(sock, ev) {
    if (closed) return;
    if (sock !== ws) { countRefusal(refuse(REFUSAL.STALE_SOCKET)); return; }
    st.frames++;
    let raw;
    try { raw = ev !== null && typeof ev === "object" && "data" in ev ? ev.data : ev; } catch { countRefusal(refuse(REFUSAL.MALFORMED_ENVELOPE, "event")); return; }
    const recvMs = wallNow("frame"); // null: unreadable (BAD_CLOCK counted); the frame then changes no state at all
    const recvElapsed = elapsedNow("frame");
    if (recvElapsed === null) return; // BAD_CLOCK counted: the frame cannot prove liveness
    if (recvMs !== null) lastFrameMs = recvMs;
    const t0 = process.hrtime.bigint();
    const r = parseAtlasFrame(raw, { subscriptionId, headBlock, maxFrameBytes });
    ring(parseUs, Number(process.hrtime.bigint() - t0) / 1_000, latencyCap);
    if (closed || sock !== ws) return; // the head provider closed the client or replaced the socket mid-frame
    if (recvMs === null && !(r.ok && r.kind === "auction")) return; // unstamped: as before R7b, nothing is acted on
    if (!r.ok) { if (r.code === REFUSAL.CHAIN_NOT_PINNED) markAlive(recvElapsed); countRefusal(r); return; }
    if (r.kind === "subscribed") { if (subscriptionId === null) { subscriptionId = r.subscriptionId; retries = 0; markAlive(recvElapsed); } return; }
    const no = admit(r, recvMs); // rule D: window, then de-dup (an unreadable clock is AUCTION_CLOCK_UNAVAILABLE, never accepted)
    if (no !== null) { countRefusal(no); return; }
    markAlive(recvElapsed);
    st.auctions++;
    if (r.reportTimestamp !== null) ring(lagMs, recvMs - r.reportTimestamp * 1_000, latencyCap);
    callUser("onAuction", onAuction, Object.freeze({ ...r, recvMs }));
  }
  /** No live-subscription frame for staleAfterMs (silence, garbage or no ack): STREAM_STALE once per stall, and the socket
   * is retired and replaced at once (not on its close event). Each new connection gets a fresh window. Silence is the larger
   * of monotonic elapsed time and checks x checkIntervalMs (see Time above, rule B): a bad or rolled-back wall clock is
   * BAD_CLOCK but cannot mask or delay a stall, and a bad monotonic reading counts as a full check interval. Call it every
   * checkIntervalMs (the shadow does, from its status timer); calling it more often makes detection earlier, never later. */
  const checkStale = guard(() => {
    if (closed) return OK;
    const before = st.refusals[REFUSAL.BAD_CLOCK] ?? 0;
    wallNow("checkStale"); // only to report a bad / stepped-back wall clock; it feeds no timer
    elapsedNow("checkStale"); // a bad reading has already added its check interval (and may have retired the socket)
    evictExpired(); // rule 2 also runs on a quiet stream (memory falls back to the window without new frames)
    checksSinceAlive++; // rule B backstop: each check is at least one check interval of silence, whatever the clock says
    const silentMs = Math.max(elapsed - aliveAt, checksSinceAlive * checkIntervalMs);
    if (silentMs > staleAfterMs) {
      if (!stale) { stale = true; countRefusal(refuse(REFUSAL.STREAM_STALE, `${silentMs} ms`)); retire(ws); }
      return refuse(REFUSAL.STREAM_STALE);
    }
    return (st.refusals[REFUSAL.BAD_CLOCK] ?? 0) > before ? refuse(REFUSAL.BAD_CLOCK) : OK;
  }, refuse(REFUSAL.INTERNAL_ERROR));
  connect();
  return Object.freeze({
    checkStale,
    close: guard(() => { closed = true; if (timer) clearTimeout(timer); timer = null; retire(ws, { reconnect: false }); }),
    stats: () => ({ ...st, callbackErrors: { ...st.callbackErrors }, refusals: { ...st.refusals }, subscribed: subscriptionId !== null, stale, lastFrameMs,
      elapsedMs: elapsed, sinceAliveMs: elapsed - aliveAt, seen: seen.size, retiring: retiring.size, wallHighMs: wallHigh,
      dedupHeld: Object.fromEntries([...heaps].map(([c, h]) => [c, h.length])), dedupWindowMs, maxReportAgeMs, maxReportSkewMs, seenCap,
      checksSinceAlive, clockBad,
      parseUsP50: pct(parseUs, 50), parseUsP99: pct(parseUs, 99), reportLagMsP50: pct(lagMs, 50), reportLagMsP99: pct(lagMs, 99) }),
  });
}

const DEFAULT_STATE_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "state", "paper", "keepers_evm");
// checkIntervalMs is the status timer (statusEveryMs): the shadow's checkStale cadence IS its check interval (rule B).
const SHADOW_OPTS = Object.freeze(["env", "stateDir", "maxJsonlBytes", "statusEveryMs", ...CLIENT_OPTS.filter((k) => !["onAuction", "onRefusal", "checkIntervalMs"].includes(k))]);
const SHADOW_INT_MAX = Object.freeze({ maxJsonlBytes: 2 ** 30, statusEveryMs: MAX_TIMER_MS });

/** KEEPER_ATLAS_SHADOW=1: subscribe and log (bounded JSONL with one rotation + atomic status file). "0" or unset: inactive.
 * Any other flag, a bad option, or a state dir / status file that cannot be written throws before any socket opens. At run
 * time no file error escapes: it counts `writeErrors` (+ `lastWriteError`), and a row larger than the cap, or one whose
 * rotation failed, is dropped (`droppedRecords`), so the active JSONL never exceeds `maxJsonlBytes`. */
export function startAtlasShadow(options) {
  const { env = process.env, stateDir = null, maxJsonlBytes = 8 * 1024 * 1024, statusEveryMs = 5_000, ...clientOpts } =
    checkOptions(options, SHADOW_OPTS, "startAtlasShadow");
  if (!isObj(env)) throw new TypeError("startAtlasShadow: env must be an object");
  const flag = env.KEEPER_ATLAS_SHADOW ?? "0";
  if (flag !== "0" && flag !== "1") throw new RangeError(`KEEPER_ATLAS_SHADOW must be 0 or 1 (got ${typeof flag === "string" ? safeDetail(JSON.stringify(flag)) : typeof flag})`);
  if (flag !== "1") return Object.freeze({ active: false, close: () => {}, stats: () => null });
  for (const [k, v] of Object.entries({ maxJsonlBytes, statusEveryMs })) {
    if (!Number.isSafeInteger(v) || v < 1 || v > SHADOW_INT_MAX[k]) throw new RangeError(`${k} must be a positive integer <= ${SHADOW_INT_MAX[k]}`); // NaN: no rotation / 1 ms loop
  }
  for (const [k, v] of [["stateDir", stateDir], ["KEEPER_STATE_DIR", env.KEEPER_STATE_DIR]]) {
    if (v !== null && v !== undefined && typeof v !== "string") throw new TypeError(`${k} must be a path string`);
  }
  clientConfig({ ...clientOpts, checkIntervalMs: statusEveryMs }, "startAtlasShadow"); // every client option checked before the first file or socket
  const dir = path.resolve(stateDir || env.KEEPER_STATE_DIR || DEFAULT_STATE_DIR);
  const logPath = path.join(dir, "atlas_svr_shadow.jsonl");
  const statusPath = path.join(dir, "atlas_svr_shadow_status.json");
  const writeAtomic = (o) => { fs.writeFileSync(`${statusPath}.tmp`, jsonl(o)); fs.renameSync(`${statusPath}.tmp`, statusPath); };
  try {
    fs.mkdirSync(dir, { recursive: true });
    writeAtomic({ mode: "SHADOW_READ_ONLY", bidCapable: false, updatedMs: Date.now(), starting: true });
  } catch (e) {
    throw new Error(`atlas shadow: state dir ${dir} is not writable (${safeDetail(e?.code ?? errName(e))})`);
  }
  let writeErrors = 0; let droppedRecords = 0; let lastWriteError = null;
  const ioFail = (e) => { writeErrors++; lastWriteError = safeDetail(e?.code ?? errName(e)); };
  const append = (o) => {
    try {
      const line = jsonl(o);
      const n = Buffer.byteLength(line);
      if (n > maxJsonlBytes) { droppedRecords++; return; } // one row above the cap: never written (R1 #4)
      let size = 0;
      try {
        const s = fs.statSync(logPath);
        if (!s.isFile()) throw Object.assign(new Error("log path is not a file"), { code: "ENOTFILE" });
        size = s.size;
      } catch (e) { if (e?.code !== "ENOENT") throw e; }
      if (size + n > maxJsonlBytes) fs.renameSync(logPath, `${logPath}.1`); // if this throws, the row is dropped below
      fs.appendFileSync(logPath, line);
    } catch (e) { droppedRecords++; ioFail(e); }
  };
  const processFaults = { unhandledRejection: 0, uncaughtException: 0 }; // counted only by runStandaloneShadow (rule C)
  const client = createAtlasSvrClient({ ...clientOpts, checkIntervalMs: statusEveryMs, onAuction: (a) => append({ ev: "auction", ...a }),
    onRefusal: (r) => { if (r.code !== REFUSAL.CHAIN_NOT_PINNED) append({ ev: "refusal", t: Date.now(), code: r.code, detail: r.detail }); } });
  const writeStatus = () => {
    try { client.checkStale(); } catch { /* guarded inside the client */ }
    try { writeAtomic({ mode: "SHADOW_READ_ONLY", bidCapable: false, updatedMs: Date.now(), writeErrors, droppedRecords, lastWriteError, processFaults: { ...processFaults }, ...client.stats() }); } catch (e) { ioFail(e); }
  };
  const iv = setInterval(writeStatus, statusEveryMs);
  iv.unref?.();
  let stopped = false;
  return Object.freeze({ active: true, logPath, statusPath, stats: client.stats,
    /** Rule C: the standalone process reports a contained process-level fault; it lands in the next status write. */
    noteProcessFault(kind) { if (Object.hasOwn(processFaults, kind)) processFaults[kind]++; },
    close() { if (stopped) return; stopped = true; clearInterval(iv); client.close(); writeStatus(); } });
}

const PROCESS_FAULT_LOG_LINES = 20; // at most this many stderr lines per process; the status file keeps counting

/** Rule C, process main ONLY (the `node atlas_svr_client.mjs` entry below; importing this module installs nothing, so library
 * consumers keep their own process policy). Starts the shadow (a bad config throws: the caller exits 2) and, when active,
 * installs process-level 'unhandledRejection' and 'uncaughtException' handlers that count the event in the status file
 * (`processFaults`), log one bounded line (at most PROCESS_FAULT_LOG_LINES in all) and keep the read-only logger running:
 * it holds no funds and can send nothing but SUBSCRIBE_FRAME, so staying up is the safe behaviour. Under
 * --unhandled-rejections=strict a rejection arrives first as an uncaughtException with origin 'unhandledRejection' and is
 * then re-emitted as 'unhandledRejection'; it is counted once. Returns {shadow, stop}; stop() removes every handler. */
export function runStandaloneShadow(options) {
  const shadow = startAtlasShadow(options);
  if (!shadow.active) return { shadow, stop: () => {} };
  let lines = 0; let strictEcho = null; let hasEcho = false;
  const report = (kind, e) => {
    try {
      shadow.noteProcessFault(kind);
      if (lines < PROCESS_FAULT_LOG_LINES) {
        lines++;
        let msg = "";
        try { msg = e instanceof Error ? e.message : ""; } catch { msg = "<unreadable>"; }
        console.error(`atlas svr shadow: contained ${kind} (${errName(e)}): ${safeDetail(msg)}`);
      }
    } catch { /* never throw from a process handler */ }
  };
  const onRejection = (reason) => {
    if (hasEcho && reason === strictEcho) { hasEcho = false; strictEcho = null; return; } // already counted (strict mode)
    report("unhandledRejection", reason);
  };
  const onException = (err, origin) => {
    if (origin === "unhandledRejection") { hasEcho = true; strictEcho = err; report("unhandledRejection", err); return; }
    report("uncaughtException", err);
  };
  process.on("unhandledRejection", onRejection);
  process.on("uncaughtException", onException);
  const keep = setInterval(() => {}, 60_000);
  let stopped = false;
  const stop = () => {
    if (stopped) return; stopped = true;
    clearInterval(keep);
    for (const sig of ["SIGINT", "SIGTERM"]) process.off(sig, onSignal);
    shadow.close();
    process.off("unhandledRejection", onRejection);
    process.off("uncaughtException", onException);
  };
  function onSignal() { stop(); process.exit(0); }
  for (const sig of ["SIGINT", "SIGTERM"]) process.on(sig, onSignal);
  return { shadow, stop };
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  let run = null;
  try { run = runStandaloneShadow(); } catch (e) {
    console.error(`atlas svr shadow: refusing to start: ${safeDetail(e instanceof Error ? e.message : e)}`);
    process.exit(2);
  }
  if (!run.shadow.active) console.log("KEEPER_ATLAS_SHADOW is not 1: nothing to do (shadow ships off).");
  else console.log(`atlas svr shadow: logging to ${run.shadow.logPath}`);
}
