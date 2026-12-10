// OEV P6 round 10: every JSON-RPC 2.0 envelope combination for keepers_evm/atlas_svr_client.mjs, shared by the R8 model
// test (generator + reference model) and the R10 envelope test. Not a test file (no .test.mjs suffix).
// envSpec is written from the JSON-RPC 2.0 specification (jsonrpc.org/specification, sections 4, 4.1, 5) plus the client's
// documented precedence among refusal names, NOT from the client's code.
import { REFUSAL } from "../../atlas_svr_client.mjs";

// R10: the envelope dimensions (ABSENT: the member is not present at all; `id: null` IS present).
export const ABSENT = Symbol("absent");
export const ENV_DIMS = Object.freeze({
  jsonrpc: ["2.0", "1.0", 2, ABSENT],
  id: [ABSENT, 1, 7, null, "1"],
  method: [ABSENT, "solver_subscription", "solver_subscribe", 5],
  params: [ABSENT, "valid", "array", "extra"],
  result: [ABSENT, "sub", "auction"],
  error: [ABSENT, "object"],
  extra: [false, true],
  batch: [false, true],
});
/** One envelope combination around a real notification object `n` (parsed) -> JSON text. */
export function envText(n, e, sub) {
  const o = {};
  if (e.jsonrpc !== ABSENT) o.jsonrpc = e.jsonrpc;
  if (e.id !== ABSENT) o.id = e.id;
  if (e.method !== ABSENT) o.method = e.method;
  if (e.params === "valid") o.params = n.params;
  else if (e.params === "array") o.params = [n.params];
  else if (e.params === "extra") o.params = { ...n.params, extra: 1 };
  if (e.result === "sub") o.result = sub;
  else if (e.result === "auction") o.result = n.params.result;
  if (e.error === "object") o.error = { code: -32000, message: "x" };
  if (e.extra) o.extra = 1;
  return JSON.stringify(e.batch ? [o] : o);
}
/** JSON-RPC 2.0, written from the spec (sections 4, 4.1, 5) and the client's documented precedence, not from the client:
 * -> {cls: "notification" | "ack" | "refused", code}. A "notification" is the plain auction notification. */
export function envSpec(e, sub) {
  const has = (k) => e[k] !== ABSENT;
  if (e.batch || e.jsonrpc !== "2.0" || e.extra) return { cls: "refused", code: REFUSAL.MALFORMED_ENVELOPE };
  if (has("method")) {
    if (has("result") || has("error")) return { cls: "refused", code: REFUSAL.MIXED_ENVELOPE };
    if (has("id")) return { cls: "refused", code: REFUSAL.SERVER_REQUEST }; // a request: notifications carry no id
    if (typeof e.method !== "string" || e.method !== "solver_subscription") return { cls: "refused", code: REFUSAL.UNKNOWN_METHOD };
    if (e.params !== "valid") return { cls: "refused", code: REFUSAL.MALFORMED_ENVELOPE };
    return { cls: "notification" };
  }
  if (has("id")) {
    if (has("params")) return { cls: "refused", code: REFUSAL.MIXED_ENVELOPE };
    if (has("result") === has("error")) return { cls: "refused", code: REFUSAL.MALFORMED_ENVELOPE };
    if (e.id !== 1) return { cls: "refused", code: REFUSAL.UNKNOWN_RESPONSE };
    if (has("error")) return { cls: "refused", code: REFUSAL.RPC_ERROR };
    return e.result === "sub" ? { cls: "ack", sub } : { cls: "refused", code: REFUSAL.MALFORMED_ENVELOPE };
  }
  return { cls: "refused", code: REFUSAL.UNKNOWN_TYPE };
}
/** Every combination of ENV_DIMS (the full cartesian product), in a fixed order. */
export function* allEnvs() {
  const keys = Object.keys(ENV_DIMS);
  const rec = function* (i, acc) {
    if (i === keys.length) { yield { ...acc }; return; }
    for (const v of ENV_DIMS[keys[i]]) yield* rec(i + 1, { ...acc, [keys[i]]: v });
  };
  yield* rec(0, {});
}
