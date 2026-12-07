/**
 * W68 round 5 (lane-b, PR #755 cross-vendor review at be594ca0) — shared EVM live signer, read RPC.
 *   P1  isProviderRpcError read a -32603 whose revert sits one level down ({ code: -32603, data: { code: 3, message:
 *       "execution reverted", data: "0x08c379a0..." } }: Infura / QuickNode / Bor / Anvil) or a bare { code: -32603,
 *       data: "0x" } as a provider error, so createLiveReadRpc failed over to the next endpoint: a lagging one simulated
 *       the doomed call as a success and the signer broadcast it. Revert data anywhere (even "0x"), code 3 or revert
 *       wording at any nesting level now makes it the call's own answer: thrown at once, never failed over, never
 *       retried on a single URL.
 *   Follow-up  `active` moved to an endpoint before its answer was checked, so an endpoint that only gave provider
 *       errors became the first one asked next time. Only an endpoint that answered (a result or a revert) is kept.
 * Every behavioural test fails on the parent commit and passes after the fix. Offline: an in-memory fetch, no network.
 */
import assert from "node:assert/strict";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";

const URL_A = "https://rpc-a.live.invalid/v2/KEY_A";
const URL_B = "https://rpc-b.live.invalid/v2/KEY_B";
const URL_C = "https://rpc-c.live.invalid/x";
const hostOf = (u) => new URL(u).host;
const CALL = ["eth_call", [{ to: "0x0000000000000000000000000000000000000010", data: "0x70a08231" }, "latest"]];
const ERROR_STRING = "0x08c379a00000000000000000000000000000000000000000000000000000000000000020";

/** answers[host] = a queue of JSON-RPC bodies (without id); the last one repeats. Records every host asked. */
function fakeFetch(answers) {
  const asked = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = hostOf(url);
    asked.push(host);
    const q = answers[host];
    const a = q.length > 1 ? q.shift() : q[0];
    const text = JSON.stringify({ jsonrpc: "2.0", id: body.id, ...a });
    return { ok: true, status: 200, text: async () => text, json: async () => JSON.parse(text) };
  };
  return { fetchImpl, asked };
}

const NESTED_REVERTS = [
  ["-32603 wrapping { code: 3, revert data }", { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: ERROR_STRING } }],
  ["-32603 with a bare 0x (a require with no reason)", { code: -32603, message: "Internal error", data: "0x" }],
  ["-32603 wrapping { code: 3 } with no data", { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted" } }],
  ["-32603 with data.originalError reverting", { code: -32603, message: "Internal JSON-RPC error.", data: { originalError: { code: 3, message: "execution reverted", data: "0x" } } }],
  ["-32603 with error.error saying invalid opcode", { code: -32603, message: "Internal JSON-RPC error.", error: { message: "invalid opcode: INVALID" } }],
  ["-32603 wrapping out of gas", { code: -32603, message: "Internal JSON-RPC error.", data: { message: "out of gas" } }],
];

test("P1: isProviderRpcError reads a nested or empty revert as the call's answer (before: true, a provider error)", () => {
  for (const [label, e] of NESTED_REVERTS) assert.equal(S.isProviderRpcError(e), false, label);
  // still provider errors: nothing in them says revert
  for (const e of [
    { code: -32603, message: "internal error" },
    { code: -32603, message: "Internal JSON-RPC error.", data: { code: -32603, message: "upstream timeout" } },
    { code: -32005, message: "rate limit exceeded" },
    { code: -32002, message: "resource unavailable" },
  ]) assert.equal(S.isProviderRpcError(e), true, JSON.stringify(e));
});

for (const [label, error] of NESTED_REVERTS.slice(0, 2)) {
  test(`P1: ${label} on rpc1 is thrown with its data; the lagging rpc2 is never asked (before: rpc2's stale OK was used)`, async () => {
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }], [hostOf(URL_B)]: [{ result: "0x" }] });
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
    await assert.rejects(rpc.call(...CALL), (err) => err.code === "RPC_ERROR" && err.provider !== true && S.revertDataOf(err) !== null);
    assert.deepEqual(asked, [hostOf(URL_A)]);
  });
}

test("P1: a single URL answering a nested InsufficientProfit revert is asked once, with no retry pause (before: 2 calls + 150 ms)", async () => {
  const error = { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: "0x1234567800" } };
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }] });
  const rpc = S.createLiveReadRpc([URL_A], { fetchImpl, retryDelayMs: 60_000 }); // a retry would time the test out
  await assert.rejects(rpc.call(...CALL), (err) => S.revertDataOf(err) === "0x1234567800");
  assert.equal(asked.length, 1);
});

test("follow-up: an endpoint that only gave provider errors never becomes the first one asked (before: it did)", async () => {
  const { fetchImpl, asked } = fakeFetch({
    [hostOf(URL_A)]: [{ error: { code: -32005, message: "rate limit" } }, { error: { code: -32005, message: "rate limit" } }, { result: "0xa" }],
    [hostOf(URL_B)]: [{ result: "0x1" }, { error: { code: -32603, message: "internal error" } }, { result: "0xb" }],
    [hostOf(URL_C)]: [{ error: { code: -32002, message: "resource unavailable" } }, { result: "0xc" }],
  });
  const rpc = S.createLiveReadRpc([URL_A, URL_B, URL_C], { fetchImpl });
  assert.equal(await rpc.call("eth_blockNumber", []), "0x1"); // A fails, B answers: B is first next time
  await assert.rejects(rpc.call("eth_blockNumber", []), (err) => err.provider === true); // B, C, A all fail
  asked.length = 0;
  assert.equal(await rpc.call("eth_blockNumber", []), "0xb");
  assert.deepEqual(asked, [hostOf(URL_B)], "B (the last endpoint that answered) is still asked first, not A");
});
