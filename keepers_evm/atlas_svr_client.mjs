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
//      R8: rows and liveness are decided by ONE function, classifyFrame (invariants I1 / I2 stated above it). A held
//      (chain, auction_id) is never evicted inside the window; at `seenCap` per chain a new id is AUCTION_RATE_EXCEEDED.
//      R9: "passes the validator" means FULLY DECODED: hints.rawReport and hints.forwardData decode exactly (the Ethereum
//      SVR listener's decoder, shared via svr_report_abi.mjs, strict mode) and agree with each other and the other hints
//      (decodeSvrHints); an ack is only a well-formed JSON-RPC 2.0 response to OUR subscribe id (responseOf).
//      R10: every frame's JSON-RPC envelope is classified ONCE, before any other parsing (classifyEnvelope): a plain
//      notification (no id / result / error) or a plain response (no method / params); a server request, a mixed envelope,
//      a batch or an unknown top-level member is a named refusal (never a row, never liveness, never held for de-dup).
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { AbiError, MAX_NUM_ORACLES, SVR_FORWARD_SELECTOR, SVR_TRANSMIT_SECONDARY_SELECTOR, decodeForwardCall, decodeMedianReport,
  decodeTransmitSecondary, selectorOf } from "./svr_report_abi.mjs";

export const ATLAS_SVR_WS_URL = "wss://svr-bid-endpoint.chain.link/ws/solver";
export const ATLAS_RESULT_QUERY_URL = "https://solver-query-api-fra.fastlane-labs.xyz/";
/** The JSON-RPC id of our one request (the subscribe) on every connection: the only id an ack may carry (R9). */
export const SUBSCRIBE_ID = 1;
export const SUBSCRIBE_FRAME = Object.freeze(JSON.stringify({ jsonrpc: "2.0", id: SUBSCRIBE_ID, method: "solver_subscribe", params: ["userOperations"] }));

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
  // R8 (I1): a chain already holds seenCap ids inside the de-dup window; a new id is declined until the window frees space.
  "AUCTION_RATE_EXCEEDED",
  // R9 (strict structure): hints.rawReport / hints.forwardData that do not decode EXACTLY (shared decoder, svr_report_abi.mjs).
  "REPORT_ABI_INVALID", "REPORT_OBSERVATIONS_UNSORTED", "NOT_SVR_FORWARD", "FORWARD_ABI_INVALID", "NOT_TRANSMIT_SECONDARY",
  "TRANSMIT_ABI_INVALID",
  // R10 (classifyEnvelope, JSON-RPC 2.0 sections 4 / 4.1 / 5): a server REQUEST (method AND id) and a MIXED envelope (method
  // with result / error, or a response carrying params). Neither is a notification nor a response: never a row, never liveness.
  "SERVER_REQUEST", "MIXED_ENVELOPE",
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

/** Pure, chain-independent: every field, hint (fully decoded, R9) and deadline check an SVR auction must pass on ANY Atlas chain. The ONE
 * validator for both pinned and foreign chains (so they cannot drift): parseAuctionResult only adds the per-chain pins on
 * top, and a frame is refused CHAIN_NOT_PINNED (liveness only if classifyFrame also finds its report fresh, I2) only after
 * this returned ok. The head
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
  const rpt = decodeSvrHints(h);
  if (!rpt.ok) return rpt;
  const hd = resolveHead(headBlock, Number(qty.chainId));
  if (!hd.ok) return hd;
  if (hd.head !== null && qty.deadline <= hd.head) return refuse(REFUSAL.STALE_DEADLINE, `${qty.deadline} <= head ${hd.head}`);
  return { ok: true, u, qty, h, rpt };
}

/** R9: "valid" means FULLY DECODED, never "present". hints.rawReport must be exactly one OCR2 median report and
 * hints.forwardData exactly one forward(aggregator, transmitSecondary(ctx, report, rs, ss, rawVs)) call, both decoded by the
 * Ethereum SVR listener's decoder (svr_report_abi.mjs, strict mode: the aggregator's own length / offset / range rules), and
 * the three must agree: forward target == hints.aggregator, the transmitted report == hints.rawReport byte for byte, and
 * hints.medianPrice == observations[n / 2]. The captures (480-byte reports with 10 observations, 672 with 16) all pass;
 * a lone timestamp word, a truncated, padded, oversized or garbage report, or a forwardData that does not carry the same
 * report is a named refusal: never a row, never liveness. Pure; never throws. -> {ok, ts, rawReportBytes,
 * forwardDataBytes} or a refusal. */
function decodeSvrHints(h) {
  if (!Object.hasOwn(h, "rawReport")) return refuse(REFUSAL.REPORT_TIMESTAMP_MISSING, "no hints.rawReport");
  for (const k of ["rawReport", "forwardData"]) if (typeof h[k] !== "string" || !BYTES_RE.test(h[k])) return refuse(REFUSAL.BAD_HINT, k);
  const rep = Buffer.from(h.rawReport.slice(2), "hex"); const fd = Buffer.from(h.forwardData.slice(2), "hex");
  let stage = REFUSAL.REPORT_ABI_INVALID;
  try {
    const d = decodeMedianReport(rep, { maxObservations: MAX_NUM_ORACLES, strict: true });
    if (d.unsorted) return refuse(REFUSAL.REPORT_OBSERVATIONS_UNSORTED, `observation ${d.at}`);
    const sel = selectorOf(fd);
    if (sel !== SVR_FORWARD_SELECTOR) return refuse(REFUSAL.NOT_SVR_FORWARD, `forwardData selector ${sel}`);
    stage = REFUSAL.FORWARD_ABI_INVALID;
    const f = decodeForwardCall(fd, { strict: true });
    const innerSel = selectorOf(f.inner);
    if (innerSel !== SVR_TRANSMIT_SECONDARY_SELECTOR) return refuse(REFUSAL.NOT_TRANSMIT_SECONDARY, `forwardData inner selector ${innerSel}`);
    stage = REFUSAL.TRANSMIT_ABI_INVALID;
    const t = decodeTransmitSecondary(f.inner, { strict: true });
    if (f.to !== h.aggregator.toLowerCase()) return refuse(REFUSAL.BAD_HINT, `forwardData target ${f.to} is not hints.aggregator`);
    if (!t.report.equals(rep)) return refuse(REFUSAL.BAD_HINT, "forwardData carries a different report than hints.rawReport");
    const median = d.observations[d.observations.length >> 1];
    if (median !== BigInt(h.medianPrice)) return refuse(REFUSAL.BAD_HINT, `medianPrice is not the report median ${median}`);
    return { ok: true, ts: d.observationsTimestamp, rawReportBytes: rep.length, forwardDataBytes: fd.length };
  } catch (e) {
    return refuse(stage, e instanceof AbiError ? e.message : errName(e));
  }
}

/** A validated `result` -> {r, other}: r is the typed auction or the named refusal (what parseAuctionResult returns); for a
 * fully validated frame of an Atlas chain we do not pin, `other` carries {chainId, auctionId, reportTimestamp} so the
 * classifier can judge its freshness and replay exactly as for a pinned one (I2). */
function auctionOf(result, headBlock) {
  const v = validateAuctionResult(result, headBlock);
  if (!v.ok) return { r: v, other: null };
  const { u, qty, h, rpt } = v;
  const reportTimestamp = rpt.ts; // word 0 of the fully decoded report (R9), never any other field
  const pin = Object.hasOwn(ATLAS_PINS, String(qty.chainId)) ? ATLAS_PINS[String(qty.chainId)] : null;
  if (!pin) return { r: refuse(REFUSAL.CHAIN_NOT_PINNED, String(qty.chainId)), other: { chainId: String(qty.chainId), auctionId: result.auction_id.toLowerCase(), reportTimestamp } };
  if (u.to.toLowerCase() !== pin.atlas) return { r: refuse(REFUSAL.ATLAS_MISMATCH, u.to), other: null };
  if (u.control.toLowerCase() !== pin.dAppControl) return { r: refuse(REFUSAL.CONTROL_MISMATCH, u.control), other: null };
  if (u.dapp.toLowerCase() !== pin.dAppControl) return { r: refuse(REFUSAL.DAPP_MISMATCH, u.dapp), other: null };
  return { other: null, r: Object.freeze({
    ok: true, kind: "auction", auctionId: result.auction_id.toLowerCase(), chainId: pin.chainId, userOpHash: u.userOpHash.toLowerCase(),
    atlas: pin.atlas, control: pin.dAppControl, gas: qty.gas, maxFeePerGas: qty.maxFeePerGas, deadline: qty.deadline,
    from: Object.hasOwn(u, "from") ? u.from.toLowerCase() : null, aggregator: h.aggregator.toLowerCase(), medianPrice: BigInt(h.medianPrice),
    reportTimestamp,
    rawReportSha256: crypto.createHash("sha256").update(h.rawReport.toLowerCase()).digest("hex"),
    rawReportBytes: rpt.rawReportBytes, forwardDataBytes: rpt.forwardDataBytes,
  }) };
}

/** Pure: a `result` object of a solver_subscription notification -> typed auction, or a named refusal. */
export function parseAuctionResult(result, opts) {
  const o = optsOf(opts);
  if (o === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, "options");
  return auctionOf(result, o.headBlock ?? null).r;
}

/** Pure: one WebSocket frame -> {kind: subscribed | rpc_error | auction} or a named refusal. Never throws. */
export function parseAtlasFrame(raw, opts) { return frameOf(raw, opts).r; }
/** parseAtlasFrame plus, for a validated other-chain auction, its {chainId, auctionId, reportTimestamp} (see auctionOf). */
function frameOf(raw, opts) {
  const r = frameCore(raw, opts);
  return r.ok === undefined ? r : { r, other: null };
}
function frameCore(raw, opts) {
  const o = optsOf(opts);
  if (o === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, "options");
  const { subscriptionId = null, headBlock = null, maxFrameBytes = 262_144 } = o;
  if (!Number.isSafeInteger(maxFrameBytes) || maxFrameBytes < 1) return refuse(REFUSAL.BAD_FIELD, "maxFrameBytes");
  if (subscriptionId !== null && typeof subscriptionId !== "string") return refuse(REFUSAL.BAD_FIELD, "subscriptionId");
  let text = null;
  try { // a detached ArrayBuffer (or a Buffer over one) throws inside Buffer.from: a named refusal, never a throw (R10)
    text = typeof raw === "string" ? raw : Buffer.isBuffer(raw) || raw instanceof ArrayBuffer ? Buffer.from(raw).toString("utf8") : null;
  } catch (e) { return refuse(REFUSAL.MALFORMED_ENVELOPE, `frame bytes unreadable (${errName(e)})`); }
  if (text === null) return refuse(REFUSAL.MALFORMED_ENVELOPE, typeof raw);
  if (Buffer.byteLength(text, "utf8") > maxFrameBytes) return refuse(REFUSAL.FRAME_TOO_LARGE, Buffer.byteLength(text, "utf8"));
  let m;
  try { m = JSON.parse(text); } catch { return refuse(REFUSAL.MALFORMED_JSON); }
  const env = classifyEnvelope(m); // R10: the envelope is classified ONCE, before any other parsing
  if (env.kind === "invalid") return env.refusal;
  if (env.kind === "response") return responseOf(m);
  // A notification: only the documented auction method reaches the auction validator.
  if (m.method !== AUCTION_METHOD) return refuse(REFUSAL.UNKNOWN_METHOD, m.method);
  const p = m.params;
  if (!isObj(p) || typeof p.subscription !== "string" || !Object.hasOwn(p, "result")) return refuse(REFUSAL.MALFORMED_ENVELOPE, "params");
  for (const k of Object.keys(p)) if (k !== "subscription" && k !== "result") return refuse(REFUSAL.MALFORMED_ENVELOPE, `params member ${k}`);
  if (subscriptionId === null) return refuse(REFUSAL.NOT_SUBSCRIBED);
  if (p.subscription !== subscriptionId) return refuse(REFUSAL.SUBSCRIPTION_MISMATCH, p.subscription);
  return auctionOf(p.result, headBlock); // {r, other}
}

/** The one documented server-to-client method (docs.chain.link searcher-onboarding-atlas; every live capture). */
export const AUCTION_METHOD = "solver_subscription";
const ENVELOPE_KEYS = Object.freeze(["jsonrpc", "id", "method", "params", "result", "error"]);
const ENV_INVALID = (code, detail) => Object.freeze({ kind: "invalid", refusal: refuse(code, detail) });
const ENV_RESPONSE = Object.freeze({ kind: "response" });
const ENV_NOTIFICATION = Object.freeze({ kind: "notification" });
/** R10, pure: a parsed JSON value -> exactly one of {kind: "response"}, {kind: "notification"} or {kind: "invalid",
 * refusal}, per JSON-RPC 2.0 (jsonrpc.org/specification, sections 4, 4.1, 5, 6). Runs before ANY other parsing.
 *  - notification: jsonrpc === "2.0", a string `method`, and NO `id`, `result` or `error` member (section 4.1: a
 *    notification is a request object without "id"; an `id: null` member is still an id). `params` MAY be omitted by the
 *    spec (section 4), so it is not an envelope rule; the one routed method (AUCTION_METHOD) requires params
 *    {subscription, result} with no other member, else MALFORMED_ENVELOPE, and any other method is UNKNOWN_METHOD.
 *  - response: jsonrpc === "2.0", an `id` member, exactly one of `result` / `error`, and NO `method` / `params`.
 *  - invalid (everything else, by name): a batch (array) or any non-object (MALFORMED_ENVELOPE); jsonrpc missing or not
 *    "2.0" (MALFORMED_ENVELOPE); any top-level member outside the six above (MALFORMED_ENVELOPE: unknown members are
 *    REFUSED, not tolerated, because every live frame captured on 2026-12-09 carries only {jsonrpc, method, params} or
 *    {jsonrpc, result, id}); `method` together with `result` / `error` (MIXED_ENVELOPE); `method` together with `id`, a
 *    server REQUEST, which this read-only client never answers (SERVER_REQUEST); a non-string method (UNKNOWN_METHOD); a
 *    response with params (MIXED_ENVELOPE) or with both / neither of
 *    result and error (MALFORMED_ENVELOPE); no `method` and no `id` (UNKNOWN_TYPE).
 * classifyFrame turns an invalid envelope into a counted refusal that is never a row, never liveness and never touches the
 * de-dup memory, so a later valid notification for the same auction is still its first sighting. Never throws. */
export function classifyEnvelope(m) {
  if (Array.isArray(m)) return ENV_INVALID(REFUSAL.MALFORMED_ENVELOPE, "batch (array) envelope: not supported");
  if (!isObj(m)) return ENV_INVALID(REFUSAL.MALFORMED_ENVELOPE, `envelope is ${m === null ? "null" : typeof m}`);
  if (m.jsonrpc !== "2.0") return ENV_INVALID(REFUSAL.MALFORMED_ENVELOPE, "jsonrpc");
  for (const k of Object.keys(m)) if (!ENVELOPE_KEYS.includes(k)) return ENV_INVALID(REFUSAL.MALFORMED_ENVELOPE, `envelope member ${k}`);
  const has = (k) => Object.hasOwn(m, k);
  if (has("method")) {
    if (has("result") || has("error")) return ENV_INVALID(REFUSAL.MIXED_ENVELOPE, "method with result / error");
    if (has("id")) return ENV_INVALID(REFUSAL.SERVER_REQUEST, `method with id ${safeDetail(m.id)}`);
    if (typeof m.method !== "string") return ENV_INVALID(REFUSAL.UNKNOWN_METHOD, m.method);
    return ENV_NOTIFICATION; // params MAY be omitted (section 4); the auction route requires them (frameCore)
  }
  if (has("id")) {
    if (has("params")) return ENV_INVALID(REFUSAL.MIXED_ENVELOPE, "response with params");
    if (has("result") === has("error")) return ENV_INVALID(REFUSAL.MALFORMED_ENVELOPE, `response with ${has("result") ? "both" : "neither"} result and error`);
    return ENV_RESPONSE;
  }
  return ENV_INVALID(REFUSAL.UNKNOWN_TYPE);
}

const ERROR_KEYS = Object.freeze(["code", "message", "data"]);
/** R9: a JSON-RPC 2.0 response (spec section 5, already classified by classifyEnvelope) -> the subscription ack,
 * RPC_ERROR, or a refusal. An ack is ONLY id === SUBSCRIBE_ID (our one request on this connection) and a UUID string
 * result (solver_subscribe). An error that is not {code: integer, message: string, data?}, a result of another type and
 * any other id are refused MALFORMED_ENVELOPE / UNKNOWN_RESPONSE: never an ack, so they cannot take the connection's one
 * ack (a later valid ack still counts). */
function responseOf(m) {
  const hasResult = Object.hasOwn(m, "result");
  if (m.id !== SUBSCRIBE_ID) return refuse(REFUSAL.UNKNOWN_RESPONSE, `id ${safeDetail(m.id)}`);
  if (!hasResult) {
    const e = m.error;
    if (!isObj(e) || Object.keys(e).some((k) => !ERROR_KEYS.includes(k)) || !Number.isSafeInteger(e.code) || typeof e.message !== "string") {
      return refuse(REFUSAL.MALFORMED_ENVELOPE, "response error object");
    }
    return refuse(REFUSAL.RPC_ERROR, `${e.code}: ${safeDetail(e.message)}`);
  }
  if (typeof m.result !== "string" || !UUID_RE.test(m.result)) return refuse(REFUSAL.MALFORMED_ENVELOPE, "subscribe result is not a subscription id");
  return Object.freeze({ ok: true, kind: "subscribed", subscriptionId: m.result });
}

/**
 * Pure: the read-only solver_getSolverOperationResult request body (docs: EIP-55 addresses). P6 never has a signature of its own.
 * With `toChecksumAddress` (the keccak EIP-55 encoder; P7's buildAtlasResultQuery passes it, and queryAtlasResult forwards the
 * option) the address must be exactly its EIP-55 form. This module has no keccak, so without one only the mixed-case shape is
 * checked. Either way a one-case or mis-checksummed address is refused NOT_CHECKSUMMED.
 */
export function buildResultQuery(params, { toChecksumAddress = null } = {}) {
  if (!isObj(params)) return refuse(REFUSAL.MALFORMED_ENVELOPE, "params");
  const { auctionId, userOperationHash, solverOperationFrom, signature } = params;
  if (typeof auctionId !== "string" || !UUID_RE.test(auctionId)) return refuse(REFUSAL.BAD_AUCTION_ID);
  if (typeof userOperationHash !== "string" || !B32_RE.test(userOperationHash)) return refuse(REFUSAL.BAD_FIELD, "userOperationHash");
  if (typeof solverOperationFrom !== "string" || !ADDR_RE.test(solverOperationFrom)) return refuse(REFUSAL.BAD_FIELD, "solverOperationFrom");
  const hex = solverOperationFrom.slice(2);
  if (/[a-f]/.test(hex) === false || /[A-F]/.test(hex) === false) return refuse(REFUSAL.NOT_CHECKSUMMED);
  if (toChecksumAddress !== null) {
    let want = null;
    try { want = typeof toChecksumAddress === "function" ? toChecksumAddress(solverOperationFrom) : null; } catch { want = null; }
    if (want !== solverOperationFrom) return refuse(REFUSAL.NOT_CHECKSUMMED, "EIP-55");
  }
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

// ---- I1 / I2: the ONE decision function for rows and liveness (R8) ---------------------------------------------------
// I1 (rows): for ANY sequence of frames, the log holds at most one row per (chain, auction_id) per de-dup window. A held
//   key is never evicted while its report time R is inside the window (R >= H - dedupWindowMs, H = the wall clock's
//   high-water mark). When a chain already holds seenCap keys inside the window a NEW auction for that chain is declined
//   AUCTION_RATE_EXCEEDED (counted, in status as refusals + rateDeclined + dedupHeld). Held keys expire as H advances, so the
//   chain self-heals within dedupWindowMs + maxReportSkewMs of wall time, with no restart.
// I2 (liveness): a frame is liveness only if it passes the ONE shared validator, which FULLY DECODES its report and
//   forwardData (R9, decodeSvrHints: presence is never enough), AND its signed report timestamp (word 0 of the decoded
//   hints.rawReport) is inside [H - maxReportAgeMs, H + maxReportSkewMs] AND it is the first sighting of its
//   (chain, auction_id) in the window with room to hold it: an accepted pinned auction, or the same for an Atlas chain we do
//   not pin (held in one bounded OTHER pool, never written). The subscription ack (a well-formed response to our subscribe
//   id, responseOf) is liveness once per connection; a malformed or foreign response never takes that allowance. Every
//   other frame (stale, future, undecodable or inconsistent report / forwardData, malformed, duplicate, changed replay,
//   rate-declined, unknown or repeated response, wrong subscription) is not. With the timer rule in createAtlasSvrClient (checkStale), a socket that receives no live frame
//   for staleAfterMs is retired within staleAfterMs + one check interval, whatever else the peer sends.
const OTHER_POOL = "other"; // every chain we do not pin shares one bounded pool (the peer chooses chain ids)
const NOT_LIVE = Object.freeze({ liveness: false });
const identityOf = (a) => crypto.createHash("sha256").update(jsonl(a)).digest("hex").slice(0, 32); // digest of the whole parsed auction
const heapBefore = (x, y) => x.tsMs < y.tsMs || (x.tsMs === y.tsMs && x.seq < y.seq);
function heapPush(h, e) {
  h.push(e);
  for (let i = h.length - 1; i > 0;) { const p = (i - 1) >> 1; if (!heapBefore(h[i], h[p])) break; [h[i], h[p]] = [h[p], h[i]]; i = p; }
}
function heapPop(h) {
  const top = h[0]; const last = h.pop();
  if (h.length > 0) {
    h[0] = last;
    for (let i = 0; ;) {
      const l = 2 * i + 1; const r = l + 1; let m = i;
      if (l < h.length && heapBefore(h[l], h[m])) m = l;
      if (r < h.length && heapBefore(h[r], h[m])) m = r;
      if (m === i) break;
      [h[i], h[m]] = [h[m], h[i]]; i = m;
    }
  }
  return top;
}
const CLASSIFIER_OPTS = Object.freeze(["wallHigh", "maxReportAgeMs", "maxReportSkewMs", "dedupWindowMs", "seenCap", "headBlock", "maxFrameBytes"]);
/** The classifier's whole state. Config is checked by createAtlasSvrClient (clientConfig); this factory only rejects values
 * that would break I1 (non-integers, a window shorter than the freshness bound). `subscriptionId` is per connection: the
 * caller sets it to null whenever a socket stops being current. */
export function createFrameClassifier(cfg) {
  const { wallHigh, maxReportAgeMs = 600_000, maxReportSkewMs = 120_000, seenCap = 65_536, headBlock = null, maxFrameBytes = 262_144,
    dedupWindowMs = 2 * maxReportAgeMs + maxReportSkewMs } = checkOptions(cfg, CLASSIFIER_OPTS, "createFrameClassifier");
  if (!validMs(wallHigh)) throw new RangeError("createFrameClassifier: wallHigh must be finite, non-negative ms");
  for (const [k, v] of Object.entries({ maxReportAgeMs, maxReportSkewMs, seenCap, maxFrameBytes, dedupWindowMs })) {
    if (!Number.isSafeInteger(v) || v < 1) throw new RangeError(`createFrameClassifier: ${k} must be a positive integer`);
  }
  if (dedupWindowMs < maxReportAgeMs) throw new RangeError("dedupWindowMs must be >= maxReportAgeMs");
  return { wallHigh, maxReportAgeMs, maxReportSkewMs, dedupWindowMs, seenCap, headBlock, maxFrameBytes, subscriptionId: null, seq: 0,
    pools: new Map(), counts: { duplicates: 0, dedupEvicted: 0, rateDeclined: 0 } };
}
/** Drop the held keys of `pool` whose report left the window (R < H - dedupWindowMs). The ONLY place a key is ever released. */
function expirePool(state, pool) {
  const floor = state.wallHigh - state.dedupWindowMs;
  while (pool.heap.length > 0 && pool.heap[0].tsMs < floor) { pool.held.delete(heapPop(pool.heap).key); state.counts.dedupEvicted++; }
}
/** Expire every pool (the client calls it from checkStale, so memory follows the window on a quiet stream). */
export function expireFrameClassifier(state) { for (const pool of state.pools.values()) expirePool(state, pool); }

/** I1 + I2: one frame (raw text / Buffer / ArrayBuffer from the untrusted peer) and the wall reading for it (ms, or null if
 * unreadable) -> {liveness, row?, refusal?, subscribed?}. Deterministic: its only effects are on `state` (wall high-water
 * mark, subscription, held keys, counters) and the call to state.headBlock that validation makes. `row` is the typed
 * auction to write (only ever for a key not held in the window); `refusal` is a named reason (for an unpinned chain it is
 * CHAIN_NOT_PINNED, with the window verdict in the detail). An unreadable wall clock never yields a row or liveness. */
export function classifyFrame(state, frame, nowWall) {
  const wall = validMs(nowWall) ? nowWall : null;
  if (wall !== null && wall > state.wallHigh) state.wallHigh = wall;
  const { r, other } = frameOf(frame, { subscriptionId: state.subscriptionId, headBlock: state.headBlock, maxFrameBytes: state.maxFrameBytes });
  if (r.ok && r.kind === "subscribed") {
    if (wall === null) return NOT_LIVE; // unstamped: not acted on (the allowance stays for a later ack)
    if (state.subscriptionId !== null) return Object.freeze({ liveness: false, refusal: refuse(REFUSAL.UNKNOWN_RESPONSE, "repeated subscription ack") }); // once per connection
    state.subscriptionId = r.subscriptionId;
    return Object.freeze({ liveness: true, subscribed: true });
  }
  if (!r.ok && other === null) return wall === null ? NOT_LIVE : Object.freeze({ liveness: false, refusal: r }); // unstamped: not acted on
  const pinned = r.ok; const a = pinned ? r : other;
  const no = (code, detail) => Object.freeze({ liveness: false,
    refusal: pinned ? refuse(code, detail) : refuse(REFUSAL.CHAIN_NOT_PINNED, `${other.chainId} not live: ${code}`) });
  if (wall === null) return no(REFUSAL.AUCTION_CLOCK_UNAVAILABLE, a.auctionId);
  const tsMs = a.reportTimestamp * 1_000; const H = state.wallHigh;
  if (H - tsMs > state.maxReportAgeMs) return no(REFUSAL.AUCTION_STALE, `${a.auctionId} report ${H - tsMs} ms old`);
  if (tsMs - H > state.maxReportSkewMs) return no(REFUSAL.AUCTION_FUTURE, `${a.auctionId} report ${tsMs - H} ms ahead`);
  const poolKey = pinned ? a.chainId : OTHER_POOL;
  let pool = state.pools.get(poolKey);
  if (pool === undefined) { pool = { heap: [], held: new Map() }; state.pools.set(poolKey, pool); }
  expirePool(state, pool);
  const key = `${a.chainId}:${a.auctionId}`; // I1 is per (chain, auction_id)
  const identity = pinned ? identityOf(r) : null;
  const held = pool.held.get(key);
  if (held !== undefined) {
    if (held.identity === identity) { if (pinned) state.counts.duplicates++; return no(REFUSAL.DUPLICATE_AUCTION, a.auctionId); }
    return no(REFUSAL.AUCTION_REPLAY_CHANGED, `${a.auctionId} chain ${a.chainId}${pinned ? ` deadline ${r.deadline}` : ""}`);
  }
  if (pool.held.size >= state.seenCap) { // I1: never evict inside the window; decline until the window frees space
    state.counts.rateDeclined++;
    return no(REFUSAL.AUCTION_RATE_EXCEEDED, `${a.auctionId}: chain ${poolKey} holds ${state.seenCap} ids inside the window`);
  }
  pool.held.set(key, { identity, tsMs });
  heapPush(pool.heap, { key, tsMs, seq: state.seq++ });
  return Object.freeze(pinned ? { liveness: true, row: r } : { liveness: true, refusal: r });
}

/** Read-only HTTP POST of a validated result query to the pinned FastLane query API. Always resolves (never rejects) to a
 * parsed result or a named refusal: a bad option, a throwing / rejecting / never-settling fetch, a body that is not JSON,
 * or a response for another auction or solver (RESULT_MISMATCH) never reads as `included`. */
export async function queryAtlasResult(params, opts) {
  let timer = null;
  try {
    const o = optsOf(opts);
    if (o === null) return refuse(REFUSAL.BAD_FIELD, "options");
    const { fetchImpl = globalThis.fetch, timeoutMs = 3_000, toChecksumAddress = null } = o;
    if (typeof fetchImpl !== "function") return refuse(REFUSAL.BAD_FIELD, "fetchImpl");
    if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > MAX_TIMER_MS) return refuse(REFUSAL.BAD_FIELD, "timeoutMs");
    const q = buildResultQuery(params, { toChecksumAddress });
    if (!q.ok) return q;
    const work = (async () => {
      let res; let json;
      // adopt(), never a bare await: awaiting a foreign thenable calls its `then` and drops what that returns (R6).
      try { res = (await adopt(fetchImpl(ATLAS_RESULT_QUERY_URL, { method: "POST", headers: { "content-type": "application/json" }, body: q.body, signal: AbortSignal.timeout(timeoutMs) }))).value; } catch (e) { return refuse(REFUSAL.QUERY_FAILED, errName(e)); }
      try { json = (await adopt(res.json())).value; } catch (e) { return refuse(REFUSAL.MALFORMED_JSON, errName(e)); }
      const r = parseResultResponse(json);
      if (!r.ok) return r;
      // R10: the JSON-RPC envelope id must be OUR request id (buildResultQuery uses the auction id), not just the payload.
      if (json.id !== q.auctionId) return refuse(REFUSAL.RESULT_MISMATCH, `response id ${safeDetail(json.id)}`);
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
 * Liveness (the stall timer, I2): the timer moves ONLY when classifyFrame returns liveness: the first ack of a connection,
 * or a frame that passes the one shared validator with a FRESH signed report timestamp and is the first sighting of its
 * (chain, auction_id) in the window (an accepted pinned auction, or the same for an unpinned Atlas chain, held in one
 * bounded pool and never written; the shared stream is mostly other chains). Every other frame (garbage, oversize,
 * unknown, malformed or foreign response, RPC error, wrong subscription, bad field, address mismatch, BAD_HEAD, BAD_CLOCK,
 * repeated ack, stale / future / missing / undecodable report, duplicate or changed replay, rate-declined) leaves the timer untouched, so a socket with no live frame
 * for staleAfterMs is retired within staleAfterMs + one check interval whatever else the peer sends.
 *
 * External inputs never end the process (R5 sweep): every socket event handler and timer callback is guarded; callbacks
 * (onAuction, onRefusal) that throw or return a rejecting promise are counted in `callbackErrors`; a head provider or clock
 * that throws or returns a non-integer / non-finite / async value is a named refusal (BAD_HEAD, BAD_CLOCK); every value an
 * adapter returns goes through settle() (R6: including what a thenable's own `then` returns, and rejections that arrive
 * later or after close()); stall detection fails toward stall (rule B, see Time below); a socket whose constructor, handler
 * setup or subscribe send throws counts in `errors` and is retired (backoff reconnect). Anything else caught by a guard
 * counts `internalErrors` (expected 0).
 *
 * Dedup (rule D, I1): at most one row per (chain, auction_id) per de-dup window, across reconnects, for ANY order or replay
 * of frames. Time reference H = the wall clock's high-water mark (the largest readable now() so far; it never decreases, so
 * a backward wall step, BAD_CLOCK, cannot reopen a window). The report time R = the uint32 observation timestamp in word 0
 * of hints.rawReport (the report bytes the DON signs and the chain verifies on transmit; this client does not verify
 * signatures, so R is only as honest as the peer, but no other field is ever read for it). For a valid pinned auction:
 *   - no rawReport: REPORT_TIMESTAMP_MISSING; a report / forwardData that does not decode exactly (R9): REPORT_ABI_INVALID
 *     and the other decoder codes; unreadable now(): AUCTION_CLOCK_UNAVAILABLE;
 *   - rule 1: H - R > maxReportAgeMs: AUCTION_STALE; R - H > maxReportSkewMs: AUCTION_FUTURE (counted, never written);
 *   - rule 2: keys whose R < H - dedupWindowMs are released (`dedupEvicted`; the only release); a key still held is
 *     DUPLICATE_AUCTION if the whole parsed auction is identical, AUCTION_REPLAY_CHANGED if anything differs;
 *   - cap: a chain already holding seenCap keys declines a new one AUCTION_RATE_EXCEEDED (`rateDeclined`, status), so
 *     memory is bounded without ever releasing a key inside the window. Keys age out as H advances: a declining chain
 *     recovers within dedupWindowMs + maxReportSkewMs of wall time, with no restart.
 * Why release is safe: a released key has R < H_release - dedupWindowMs <= H_now - maxReportAgeMs, so a replay with the same
 * report is AUCTION_STALE; only a NEW report can bring it back, and that is new content (a new row).
 * Memory: at the measured ~8,200 auctions/day/chain the default 22-minute window holds ~125 ids per chain; seenCap (65,536,
 * ~250 bytes each) is ~500x that. (R7b evicted the oldest key early at the cap, which let a replay inside the window write a
 * second row: Codex R7 #1. R7 refused DEDUP_FULL until restart. R2-R6 evicted the lowest DEADLINE, which a replay could
 * raise.) */
export function createAtlasSvrClient(options) {
  const { url, WebSocketImpl, onAuction, onRefusal, headBlock, now, monotonicNow, t0, m0, reconnectDelayMs, maxReconnectDelayMs, staleAfterMs,
    maxFrameBytes, seenCap, latencyCap, closeGraceMs, checkIntervalMs, maxReportAgeMs, maxReportSkewMs, dedupWindowMs } = clientConfig(options);
  let ws = null; let closed = false; let retries = 0; let timer = null;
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
  // I1 / I2: the classifier state (wall high-water mark, the connection's subscription id, held keys). The head provider is
  // wrapped so that a provider which closes the client or replaces the socket mid-frame abandons the frame (BAD_HEAD, not
  // counted) before it can hold a key whose row would never be written.
  const ABANDONED = new Error("frame abandoned: the socket changed inside headBlock");
  const headProbe = typeof headBlock !== "function" ? headBlock : (chainId) => {
    const s = ws; const v = headBlock(chainId);
    if (closed || ws !== s) { settle(v, noop, noop); throw ABANDONED; }
    return v;
  };
  const dq = createFrameClassifier({ wallHigh: t0, maxReportAgeMs, maxReportSkewMs, dedupWindowMs, seenCap, headBlock: headProbe, maxFrameBytes });
  const parseUs = []; const lagMs = [];
  const st = { frames: 0, auctions: 0, connects: 0, closes: 0, errors: 0, hardClosed: 0, unreleased: 0, internalErrors: 0,
    callbackErrors: { onAuction: 0, onRefusal: 0 }, refusals: {} };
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
    if (w > dq.wallHigh) dq.wallHigh = w;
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
    ws = null; dq.subscriptionId = null;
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
    dq.subscriptionId = null; stale = false;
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
        ws = null; dq.subscriptionId = null; schedule();
      });
      sock.onmessage = guard((ev) => handleFrame(sock, ev));
    } catch { st.errors++; retire(sock); }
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
    const d = classifyFrame(dq, raw, recvMs); // I1 + I2: the one decision for row, liveness and refusal
    ring(parseUs, Number(process.hrtime.bigint() - t0) / 1_000, latencyCap);
    if (closed || sock !== ws) return; // the head provider closed the client or replaced the socket mid-frame (abandoned)
    if (d.subscribed) retries = 0;
    if (d.liveness) markAlive(recvElapsed); // the timer rule: ONLY classifyFrame's liveness moves the stall timer
    if (d.refusal) countRefusal(d.refusal);
    if (!d.row) return;
    st.auctions++;
    ring(lagMs, recvMs - d.row.reportTimestamp * 1_000, latencyCap);
    callUser("onAuction", onAuction, Object.freeze({ ...d.row, recvMs }));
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
    expireFrameClassifier(dq); // rule 2 also runs on a quiet stream (memory falls back to the window without new frames)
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
    stats: () => {
      const pinnedPools = [...dq.pools].filter(([k]) => k !== OTHER_POOL);
      return { ...st, ...dq.counts, callbackErrors: { ...st.callbackErrors }, refusals: { ...st.refusals }, subscribed: dq.subscriptionId !== null, stale, lastFrameMs,
      elapsedMs: elapsed, sinceAliveMs: elapsed - aliveAt, seen: pinnedPools.reduce((n, [, p]) => n + p.held.size, 0), retiring: retiring.size, wallHighMs: dq.wallHigh,
      dedupHeld: Object.fromEntries(pinnedPools.map(([c, p]) => [c, p.held.size])), otherHeld: dq.pools.get(OTHER_POOL)?.held.size ?? 0, dedupWindowMs, maxReportAgeMs, maxReportSkewMs, seenCap,
      checksSinceAlive, clockBad,
      parseUsP50: pct(parseUs, 50), parseUsP99: pct(parseUs, 99), reportLagMsP50: pct(lagMs, 50), reportLagMsP99: pct(lagMs, 99) };
    },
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
  let client;
  try {
    client = createAtlasSvrClient({ ...clientOpts, checkIntervalMs: statusEveryMs, onAuction: (a) => append({ ev: "auction", ...a }),
      onRefusal: (r) => { if (r.code !== REFUSAL.CHAIN_NOT_PINNED) append({ ev: "refusal", t: Date.now(), code: r.code, detail: r.detail }); } });
  } catch (e) { // R10: the client re-reads the clocks; a failure there must not leave `starting: true` with zero sockets
    try { writeAtomic({ mode: "SHADOW_READ_ONLY", bidCapable: false, updatedMs: Date.now(), starting: false, startError: safeDetail(e instanceof Error ? e.message : e) }); } catch { /* the throw below still refuses the start */ }
    throw e;
  }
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

const WRAPPED = Symbol("strict-mode wrapper");
const isStrictWrapper = (e) => { try { return e instanceof Error && e.code === "ERR_UNHANDLED_REJECTION"; } catch { return false; } };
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
    if (hasEcho && (reason === strictEcho || strictEcho === WRAPPED)) { hasEcho = false; strictEcho = null; return; } // already counted (strict mode)
    report("unhandledRejection", reason);
  };
  const onException = (err, origin) => {
    // Strict mode wraps a non-Error reason in an ERR_UNHANDLED_REJECTION error, then re-emits the ORIGINAL reason (R10:
    // a primitive was counted twice): the echo is then matched as "the next rejection", not by identity.
    if (origin === "unhandledRejection") { hasEcho = true; strictEcho = isStrictWrapper(err) ? WRAPPED : err; report("unhandledRejection", err); return; }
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
