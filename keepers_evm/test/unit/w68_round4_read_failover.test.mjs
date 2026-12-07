/**
 * W68 round 4 (lane-b, PR #755 cross-vendor review at 794124be) — shared EVM live signer, read RPC.
 *   P2-3  createLiveReadRpc threw RPC_ERROR on the first JSON-RPC error inside an HTTP 200 (-32005 rate limit, -32603
 *         internal error, -32002 resource unavailable / timeout, "request timed out") without trying the next URL, so
 *         one rate-limited endpoint failed a read that the next endpoint would have answered (at session open: the
 *         armed start). A provider error now fails over to the next URL, and a single URL is asked once more after a
 *         short pause. A contract revert (code 3, revert data, "execution reverted") is still thrown at once.
 * Every behavioural test fails on the parent commit and passes after the fix.
 * Offline only: an in-memory fetch, no network.
 */
import assert from "node:assert/strict";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";

const URL_A = "https://rpc-a.live.invalid/v2/KEY_A";
const URL_B = "https://rpc-b.live.invalid/v2/KEY_B";
const hostOf = (u) => new URL(u).host;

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

const PROVIDER_ERRORS = [
  ["-32005 rate limit", { code: -32005, message: "rate limit exceeded" }],
  ["-32603 internal error", { code: -32603, message: "internal error" }],
  ["-32002 resource unavailable", { code: -32002, message: "resource unavailable" }],
  ["a timeout in words", { code: -32000, message: "request timed out" }],
];

for (const [label, error] of PROVIDER_ERRORS) {
  test(`P2-3: ${label} in an HTTP 200 fails over to the next URL (before: RPC_ERROR, the next URL never asked)`, async () => {
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }], [hostOf(URL_B)]: [{ result: "0x2a" }] });
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
    assert.equal(await rpc.call("eth_call", [{ to: "0x0000000000000000000000000000000000000010", data: "0x70a08231" }, "latest"]), "0x2a");
    assert.deepEqual(asked, [hostOf(URL_A), hostOf(URL_B)]);
  });
}

test("P2-3: a single URL is asked once more after a short pause on a provider error (before: failed at once)", async () => {
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32005, message: "too many requests" } }, { result: "0x1" }] });
  const rpc = S.createLiveReadRpc([URL_A], { fetchImpl, retryDelayMs: 1 });
  assert.equal(await rpc.call("eth_chainId", []), "0x1");
  assert.deepEqual(asked, [hostOf(URL_A), hostOf(URL_A)]);
});

test("P2-3: a provider error on every endpoint is thrown as a provider RPC_ERROR (callers can tell it from a revert)", async () => {
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32005, message: "rate limited" } }], [hostOf(URL_B)]: [{ error: { code: -32603, message: "internal error" } }] });
  const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl, retryDelayMs: 1 });
  await assert.rejects(rpc.call("eth_call", [{ to: "0x0000000000000000000000000000000000000010", data: "0x" }, "latest"]), (err) => err.code === "RPC_ERROR" && err.provider === true);
  assert.equal(asked.length, 2, "each endpoint once (two URLs: no extra retry)");
});

test("P2-3: a contract revert is thrown at once with its data; the next URL is never asked", async () => {
  for (const error of [
    { code: 3, message: "execution reverted", data: "0x08c379a0" },
    { code: -32000, message: "execution reverted" },
    { code: -32603, message: "execution reverted: InsufficientProfit", data: "0xdeadbeef00" },
  ]) {
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }], [hostOf(URL_B)]: [{ result: "0x" }] });
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
    await assert.rejects(rpc.call("eth_call", [{ to: "0x0000000000000000000000000000000000000010", data: "0x" }, "latest"]), (err) => err.code === "RPC_ERROR" && err.provider !== true && err.data === error.data);
    assert.deepEqual(asked, [hostOf(URL_A)], JSON.stringify(error));
  }
});

test("P2-3: isProviderRpcError separates provider errors from reverts", () => {
  for (const [, e] of PROVIDER_ERRORS) assert.equal(S.isProviderRpcError(e), true, e.message);
  for (const e of [{ code: 3, message: "execution reverted" }, { code: -32000, message: "execution reverted" }, { code: -32005, message: "x", data: "0x08c379a000" }, { code: -32000, message: "nonce too low" }, null, "boom"]) {
    assert.equal(S.isProviderRpcError(e), false, JSON.stringify(e));
  }
});

test("P2-3: with three URLs the failover visits each once, in order from the last one that answered", async () => {
  const urlC = "https://rpc-c.live.invalid/x";
  const { fetchImpl, asked } = fakeFetch({
    [hostOf(URL_A)]: [{ error: { code: -32005, message: "rate limit" } }],
    [hostOf(URL_B)]: [{ error: { code: -32603, message: "internal error" } }],
    [hostOf(urlC)]: [{ result: "0x7" }],
  });
  const rpc = S.createLiveReadRpc([URL_A, URL_B, urlC], { fetchImpl });
  assert.equal(await rpc.call("eth_blockNumber", []), "0x7");
  assert.deepEqual(asked, [hostOf(URL_A), hostOf(URL_B), hostOf(urlC)]);
});
