// OEV P6 round 9: malformed shapes for keepers_evm/atlas_svr_client.mjs, shared by the R8 model test (generator + reference
// model) and the R9 tests. Not a test file (no .test.mjs suffix).
//
// The encoder here is written from the Solidity ABI spec and OCR2Aggregator (libocr @ 7112dc75), NOT from the client's
// decoder: canonicalForward() re-encodes every captured forwardData byte for byte (asserted in the R9 test), so a shape
// that changes one thing changes only that thing. Each shape names the ONE refusal a fully-decoding validator must give;
// the reference model uses that code, so "valid" in the model means "fully decoded".
import { REFUSAL } from "../../atlas_svr_client.mjs";

const W = 64; // hex chars per word
const word = (v) => BigInt.asUintN(256, BigInt(v)).toString(16).padStart(W, "0");
const pad32 = (hex) => hex + "0".repeat((W - (hex.length % W)) % W);
const at = (hex, i) => hex.slice(i * W, (i + 1) * W);
const int = (r, lo, hi) => lo + Math.floor(r() * (hi - lo + 1));
const randHex = (r, bytes) => Array.from({ length: bytes }, () => int(r, 0, 255).toString(16).padStart(2, "0")).join("");
/** Deterministic PRNG (mulberry32), so a shape is a pure function of its seed (replays rebuild identical bytes). */
export function rng(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6d2b79f5) >>> 0; let t = a; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32; };
}

/** A canonical forwardData (0x-hex) -> {agg, ctx[3], report, rs[], ss[], vs} (hex, no 0x), read at the canonical offsets. */
export function splitForward(fdHex) {
  const fd = fdHex.slice(2).toLowerCase();
  if (fd.slice(0, 8) !== "6fadcf72") throw new Error("not forward()");
  const agg = at(fd.slice(8), 0).slice(24);
  const innerLen = Number(BigInt(`0x${at(fd.slice(8), 2)}`));
  const inner = fd.slice(8 + 3 * W, 8 + 3 * W + 2 * innerLen);
  if (inner.slice(0, 8) !== "ba0cb29e") throw new Error("not transmitSecondary()");
  const a = inner.slice(8);
  const ctx = [at(a, 0), at(a, 1), at(a, 2)];
  const off = (i) => 2 * Number(BigInt(`0x${at(a, i)}`));
  const vs = at(a, 6);
  const dynAt = (o, elem) => { const n = Number(BigInt(`0x${a.slice(o, o + W)}`)); return a.slice(o + W, o + W + 2 * elem * n); };
  const report = dynAt(off(3), 1);
  const words = (hex) => Array.from({ length: hex.length / W }, (_, i) => at(hex, i));
  return { agg, ctx, report, rs: words(dynAt(off(4), 32)), ss: words(dynAt(off(5), 32)), vs };
}
/** {agg, ctx, report, rs, ss, vs} -> forwardData 0x-hex: forward(agg, transmitSecondary(ctx, report, rs, ss, vs)), canonical
 * unless an option says otherwise (gap: zero words between the head and the report, inner/fwd selector, tails, dirty addr). */
export function encodeForward(p, { innerSel = "ba0cb29e", fwdSel = "6fadcf72", gap = 0, innerTail = "", fwdTail = "", dirty = false } = {}) {
  const repLen = p.report.length / 2;
  const repOff = 7 * 32 + gap * 32;
  const rsOff = repOff + 32 + Math.ceil(repLen / 32) * 32;
  const ssOff = rsOff + 32 + 32 * p.rs.length;
  const inner = innerSel + p.ctx.join("") + word(repOff) + word(rsOff) + word(ssOff) + p.vs + "0".repeat(gap * W)
    + word(repLen) + pad32(p.report) + word(p.rs.length) + p.rs.join("") + word(p.ss.length) + p.ss.join("") + innerTail;
  const toWord = (dirty ? "01" : "00") + "0".repeat(22) + p.agg;
  return `0x${fwdSel}${toWord}${word(64)}${word(inner.length / 2)}${pad32(inner)}${fwdTail}`;
}

/** Report shapes: (report hex, r) -> new report hex. Every one must be REPORT_ABI_INVALID / _UNSORTED from the decoder. */
const nObs = (rep) => Number(BigInt(`0x${at(rep, 4)}`));
const setWord = (rep, i, hex) => rep.slice(0, i * W) + hex + rep.slice((i + 1) * W);
const REPORT_SHAPES = [
  ["timestamp word only (Codex R8 #1)", (rep) => at(rep, 0)],
  ["empty report", () => ""],
  ["truncated at a random length", (rep, r) => rep.slice(0, 2 * int(r, 0, rep.length / 2 - 1))],
  ["truncated by one byte", (rep) => rep.slice(0, -2)],
  ["one observation short", (rep) => rep.slice(0, -W)],
  ["header only (no observation words)", (rep) => rep.slice(0, 5 * W)],
  ["trailing zero word", (rep) => rep + word(0)],
  ["trailing random bytes", (rep, r) => rep + randHex(r, int(r, 1, 96))],
  ["garbage of the same length", (rep, r) => randHex(r, rep.length / 2)],
  ["garbage of a random length", (rep, r) => randHex(r, int(r, 1, 1_500))],
  ["zero observations", (rep) => setWord(rep.slice(0, 5 * W), 4, word(0))],
  ["32 observations (> maxNumOracles 31)", (rep) => setWord(rep.slice(0, 5 * W), 4, word(32)) + at(rep, 5).repeat(32)],
  ["length word one too large", (rep) => setWord(rep, 4, word(nObs(rep) + 1))],
  ["observations offset 0x60", (rep) => setWord(rep, 2, word(0x60))],
  ["observations offset 0xa0", (rep) => setWord(rep, 2, word(0xa0))],
  ["timestamp >= 2^32", (rep) => setWord(rep, 0, word(2n ** 32n + BigInt(`0x${at(rep, 0)}`)))],
  ["observation outside int192", (rep) => setWord(rep, 5, `01${at(rep, 5).slice(2)}`)],
  ["juelsPerFeeCoin outside int192", (rep) => setWord(rep, 3, `01${at(rep, 3).slice(2)}`)],
  ["observer index 31", (rep) => rep.slice(0, W) + "1f" + rep.slice(W + 2)],
].map(([name, fn]) => ({ name, code: REFUSAL.REPORT_ABI_INVALID, report: fn }));
REPORT_SHAPES.push({ name: "unsorted observations", code: REFUSAL.REPORT_OBSERVATIONS_UNSORTED,
  report: (rep) => setWord(rep, 5, word(BigInt(`0x${at(rep, 5 + nObs(rep) - 1)}`) + 1n)) });

/** forwardData / hint shapes on a VALID report: (hints, parts, r) -> mutate hints. */
const FWD_SHAPES = [
  ["forwardData absent", REFUSAL.BAD_HINT, (h) => { delete h.forwardData; }],
  ["forwardData not hex", REFUSAL.BAD_HINT, (h) => { h.forwardData = "0xzz"; }],
  ["forwardData empty", REFUSAL.NOT_SVR_FORWARD, (h) => { h.forwardData = "0x"; }],
  ["forwardData 3 bytes", REFUSAL.NOT_SVR_FORWARD, (h) => { h.forwardData = "0x6fadcf"; }],
  ["forwardData wrong selector", REFUSAL.NOT_SVR_FORWARD, (h, p) => { h.forwardData = encodeForward(p, { fwdSel: "a9059cbb" }); }],
  ["forwardData truncated at a random length", REFUSAL.FORWARD_ABI_INVALID, (h, _p, r) => { h.forwardData = h.forwardData.slice(0, 2 + 2 * int(r, 4, (h.forwardData.length - 2) / 2 - 1)); }],
  ["forwardData trailing bytes", REFUSAL.FORWARD_ABI_INVALID, (h, p, r) => { h.forwardData = encodeForward(p, { fwdTail: randHex(r, int(r, 1, 64)) }); }],
  ["forwardData nonzero padding", REFUSAL.FORWARD_ABI_INVALID, (h) => { h.forwardData = `${h.forwardData.slice(0, -2)}01`; }],
  ["forward data offset 0x60", REFUSAL.FORWARD_ABI_INVALID, (h) => { h.forwardData = `${h.forwardData.slice(0, 2 + 8 + W)}${word(0x60)}${h.forwardData.slice(2 + 8 + 2 * W)}`; }],
  ["forward dirty address", REFUSAL.FORWARD_ABI_INVALID, (h, p) => { h.forwardData = encodeForward(p, { dirty: true }); }],
  ["inner call not transmitSecondary", REFUSAL.NOT_TRANSMIT_SECONDARY, (h, p) => { h.forwardData = encodeForward(p, { innerSel: "b1dc65a4" }); }],
  ["zero signatures", REFUSAL.TRANSMIT_ABI_INVALID, (h, p) => { h.forwardData = encodeForward({ ...p, rs: [], ss: [] }); }],
  ["32 signatures", REFUSAL.TRANSMIT_ABI_INVALID, (h, p) => { h.forwardData = encodeForward({ ...p, rs: Array(32).fill(p.rs[0]), ss: Array(32).fill(p.ss[0]) }); }],
  ["rs / ss length mismatch", REFUSAL.TRANSMIT_ABI_INVALID, (h, p) => { h.forwardData = encodeForward({ ...p, ss: [...p.ss, p.ss[0]] }); }],
  ["transmit trailing word", REFUSAL.TRANSMIT_ABI_INVALID, (h, p) => { h.forwardData = encodeForward(p, { innerTail: word(0) }); }],
  ["transmit non-canonical report offset", REFUSAL.TRANSMIT_ABI_INVALID, (h, p) => { h.forwardData = encodeForward(p, { gap: 1 }); }],
  ["forward target is another aggregator", REFUSAL.BAD_HINT, (h, p) => { h.forwardData = encodeForward({ ...p, agg: "11".repeat(20) }); }],
  ["forwardData carries another report", REFUSAL.BAD_HINT, (h, p) => { h.forwardData = encodeForward({ ...p, report: setWord(p.report, 3, word(1)) }); }],
  ["medianPrice is not the report median", REFUSAL.BAD_HINT, (h) => { h.medianPrice = `0x${(BigInt(h.medianPrice) + 1n).toString(16)}`; }],
  ["rawReport not hex", REFUSAL.BAD_HINT, (h) => { h.rawReport = "0xabc"; }],
].map(([name, code, fn]) => ({ name, code, hints: fn }));

/** Every shape: {name, code, apply(hints, seed)}. Report shapes run twice: with forwardData left as captured (the report then
 * also disagrees with it) and with forwardData re-encoded around the bad report (only the report decoder can refuse it). */
export const SHAPES = Object.freeze([
  ...REPORT_SHAPES.flatMap((s) => [false, true].map((consistent) => ({ name: `${s.name}${consistent ? " (forwardData re-encoded)" : ""}`, code: s.code,
    apply(h, seed) {
      const r = rng(seed); const p = splitForward(h.forwardData);
      const rep = s.report(h.rawReport.slice(2).toLowerCase(), r);
      h.rawReport = `0x${rep}`;
      if (consistent) h.forwardData = encodeForward({ ...p, report: rep });
    } }))),
  ...FWD_SHAPES.map((s) => ({ name: s.name, code: s.code, apply(h, seed) { s.hints(h, splitForward(h.forwardData), rng(seed)); } })),
]);

/** JSON-RPC responses (and near-responses) that are NOT our subscription ack, each with its one refusal. `sub` is a UUID. */
export const RESPONSES = Object.freeze([
  ["UUID result AND string error (Codex R8 #2)", (sub) => ({ jsonrpc: "2.0", id: 1, result: sub, error: "boom" }), REFUSAL.MALFORMED_ENVELOPE],
  ["UUID result AND error object", (sub) => ({ jsonrpc: "2.0", id: 1, result: sub, error: { code: -32000, message: "x" } }), REFUSAL.MALFORMED_ENVELOPE],
  ["neither result nor error", () => ({ jsonrpc: "2.0", id: 1 }), REFUSAL.MALFORMED_ENVELOPE],
  ["extra member", (sub) => ({ jsonrpc: "2.0", id: 1, result: sub, extra: 1 }), REFUSAL.MALFORMED_ENVELOPE],
  ["params member", (sub) => ({ jsonrpc: "2.0", id: 1, result: sub, params: [] }), REFUSAL.MIXED_ENVELOPE], // R10
  ["id 2", (sub) => ({ jsonrpc: "2.0", id: 2, result: sub }), REFUSAL.UNKNOWN_RESPONSE],
  ["id \"1\" (string)", (sub) => ({ jsonrpc: "2.0", id: "1", result: sub }), REFUSAL.UNKNOWN_RESPONSE],
  ["id null", (sub) => ({ jsonrpc: "2.0", id: null, result: sub }), REFUSAL.UNKNOWN_RESPONSE],
  ["id 1.5", (sub) => ({ jsonrpc: "2.0", id: 1.5, result: sub }), REFUSAL.UNKNOWN_RESPONSE],
  ["id [1]", (sub) => ({ jsonrpc: "2.0", id: [1], result: sub }), REFUSAL.UNKNOWN_RESPONSE],
  ["result number", () => ({ jsonrpc: "2.0", id: 1, result: 5 }), REFUSAL.MALFORMED_ENVELOPE],
  ["result null", () => ({ jsonrpc: "2.0", id: 1, result: null }), REFUSAL.MALFORMED_ENVELOPE],
  ["result not a UUID", () => ({ jsonrpc: "2.0", id: 1, result: "0xdeadbeef" }), REFUSAL.MALFORMED_ENVELOPE],
  ["result object", (sub) => ({ jsonrpc: "2.0", id: 1, result: { subscription: sub } }), REFUSAL.MALFORMED_ENVELOPE],
  ["result UUID with a suffix", (sub) => ({ jsonrpc: "2.0", id: 1, result: `${sub}0` }), REFUSAL.MALFORMED_ENVELOPE],
  ["error string only", () => ({ jsonrpc: "2.0", id: 1, error: "boom" }), REFUSAL.MALFORMED_ENVELOPE],
  ["error with a float code", () => ({ jsonrpc: "2.0", id: 1, error: { code: 1.5, message: "x" } }), REFUSAL.MALFORMED_ENVELOPE],
  ["error with an extra member", () => ({ jsonrpc: "2.0", id: 1, error: { code: -1, message: "x", extra: 1 } }), REFUSAL.MALFORMED_ENVELOPE],
  ["error without message", () => ({ jsonrpc: "2.0", id: 1, error: { code: -1 } }), REFUSAL.MALFORMED_ENVELOPE],
  ["well-formed error", () => ({ jsonrpc: "2.0", id: 1, error: { code: -32601, message: "method not found", data: { a: 1 } } }), REFUSAL.RPC_ERROR],
  ["error for another id", () => ({ jsonrpc: "2.0", id: 9, error: { code: -1, message: "x" } }), REFUSAL.UNKNOWN_RESPONSE],
  ["jsonrpc 1.0", (sub) => ({ jsonrpc: "1.0", id: 1, result: sub }), REFUSAL.MALFORMED_ENVELOPE],
  ["no jsonrpc member", (sub) => ({ id: 1, result: sub }), REFUSAL.MALFORMED_ENVELOPE],
  ["request echo (method + id)", (sub) => ({ jsonrpc: "2.0", id: 1, method: "solver_subscribe", result: sub }), REFUSAL.MIXED_ENVELOPE], // R10
].map(([name, frame, code]) => Object.freeze({ name, code, text: (sub) => JSON.stringify(frame(sub)) })));
