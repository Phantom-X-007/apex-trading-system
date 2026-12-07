/**
 * W68 round 6 (lane-b, PR #755 cross-vendor review at 292ea491) — shared EVM live signer, simulation pinning.
 *   P1  Rounds 4 and 5 decided failover of the simulation eth_call by reading the error's shape (provider vs revert).
 *       Each round found new shapes: a -32603 whose `data` is a STRING ("execution reverted: ...", Parity / Nethermind
 *       "Reverted 0x08c379a0...", or JSON-stringified '{"code":3,...}') still read as a provider error, failed over to a
 *       1-block-lagging rpc2, simulated stale state as OK and was BROADCAST. That assumption is dropped:
 *         - every simulation / profit-gate call of executeOne (V3 InsufficientProfit probe, the exact final eth_call,
 *           eth_estimateGas) is pinned to the head block it is signed against (EIP-1898 { blockHash }, estimateGas by
 *           number) and sent `pinned`;
 *         - a pinned call fails over ONLY on a transport failure or an "unknown block" answer; ANY other JSON-RPC
 *           error answer, whatever its shape, is final (no failover, no retry, nothing signed).
 *       A lagging endpoint asked for the pinned block can only say it does not have it, so even a failover can never
 *       simulate older state. isProviderRpcError is left to non-gating reads.
 * Offline: in-memory fetch and the live harness mock chain. No network, no real key, no real send.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { RPC_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";
import { pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const URL_A = "https://rpc-a.live.invalid/v2/KEY_A";
const URL_B = "https://rpc-b.live.invalid/v2/KEY_B";
const hostOf = (u) => new URL(u).host;
const HASH_N = `0x${"ab".repeat(32)}`;
const PINNED_CALL = ["eth_call", [{ to: A(0x10), data: "0x70a08231" }, { blockHash: HASH_N }]];
const ERROR_STRING = E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n]);

/** answers[host] = a queue of JSON-RPC bodies (without id) or { http } for a transport failure; the last one repeats. */
function fakeFetch(answers) {
  const asked = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const host = hostOf(url);
    asked.push(host);
    const q = answers[host];
    const a = q.length > 1 ? q.shift() : q[0];
    if (a.http) return { ok: false, status: a.http, text: async () => "upstream down" };
    const text = JSON.stringify({ jsonrpc: "2.0", id: body.id, ...a });
    return { ok: true, status: 200, text: async () => text };
  };
  return { fetchImpl, asked };
}

// Every shape the reviewers produced across rounds 4-6. In pinned mode NONE of them may fail over, whatever it says.
const FINAL_SHAPES = [
  ["-32603 string data 'execution reverted: E_LiquidationCoolOff'", { code: -32603, message: "Internal JSON-RPC error.", data: "execution reverted: E_LiquidationCoolOff" }],
  ["-32603 Parity / Nethermind 'Reverted 0x08c379a0...'", { code: -32603, message: "Internal error", data: `Reverted ${ERROR_STRING}` }],
  ["-32603 JSON-stringified '{\"code\":3,...}'", { code: -32603, message: "Internal JSON-RPC error.", data: JSON.stringify({ code: 3, message: "execution reverted", data: "0x" }) }],
  ["-32603 wrapping { code: 3, revert data }", { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: ERROR_STRING } }],
  ["-32603 bare data 0x", { code: -32603, message: "Internal error", data: "0x" }],
  ["-32603 plain internal error", { code: -32603, message: "internal error" }],
  ["-32005 rate limit", { code: -32005, message: "rate limit exceeded" }],
  ["code 3 execution reverted", { code: 3, message: "execution reverted", data: ERROR_STRING }],
];
const UNKNOWN_BLOCK_SHAPES = [
  ["geth unknown block (blockHash)", { code: -32000, message: "unknown block" }],
  ["geth header not found (number)", { code: -32000, message: "header not found" }],
  ["EIP-1898 -32001 resource not found", { code: -32001, message: "Resource not found" }],
  ["besu / reth block not found", { code: -32000, message: "Block not found" }],
  ["erigon state not available", { code: -32000, message: "state not available" }],
  ["geth missing trie node", { code: -32000, message: "missing trie node 1a2b (path ) state 0x1a2b is not available" }],
];

for (const [label, error] of FINAL_SHAPES) {
  test(`pinned: ${label} is final: thrown with pinnedFinal, rpc-b never asked (round 5: the string shapes failed over)`, async () => {
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }], [hostOf(URL_B)]: [{ result: "0x" }] });
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl });
    await assert.rejects(rpc.call(...PINNED_CALL, { pinned: true }), (err) => err.code === "RPC_ERROR" && err.pinnedFinal === true && err.unknownBlock !== true);
    assert.deepEqual(asked, [hostOf(URL_A)]);
  });
}

test("pinned: a single URL answering a final error is asked once (no retry pause)", async () => {
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32603, message: "internal error" } }] });
  const rpc = S.createLiveReadRpc([URL_A], { fetchImpl, retryDelayMs: 60_000 }); // a retry would time the test out
  await assert.rejects(rpc.call(...PINNED_CALL, { pinned: true }), (err) => err.pinnedFinal === true);
  assert.equal(asked.length, 1);
});

for (const [label, error] of UNKNOWN_BLOCK_SHAPES) {
  test(`pinned: ${label} from a lagging endpoint fails over to the caught-up one for the SAME block`, async () => {
    const seen = [];
    const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error }], [hostOf(URL_B)]: [{ result: "0x2a" }] });
    const spy = async (url, init) => {
      seen.push(JSON.parse(init.body).params[1]);
      return fetchImpl(url, init);
    };
    const rpc = S.createLiveReadRpc([URL_A, URL_B], { fetchImpl: spy });
    assert.equal(await rpc.call(...PINNED_CALL, { pinned: true }), "0x2a");
    assert.deepEqual(asked, [hostOf(URL_A), hostOf(URL_B)]);
    assert.deepEqual(seen, [{ blockHash: HASH_N }, { blockHash: HASH_N }], "the secondary is asked for the same pinned block");
  });
}

test("pinned: unknown block on every endpoint is thrown as unknownBlock (a lag, not a revert); one URL is retried once after a pause", async () => {
  const two = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32000, message: "unknown block" } }], [hostOf(URL_B)]: [{ error: { code: -32000, message: "header not found" } }] });
  await assert.rejects(S.createLiveReadRpc([URL_A, URL_B], { fetchImpl: two.fetchImpl }).call(...PINNED_CALL, { pinned: true }), (err) => err.unknownBlock === true && err.pinnedFinal !== true);
  const one = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32000, message: "unknown block" } }, { result: "0x7" }] });
  assert.equal(await S.createLiveReadRpc([URL_A], { fetchImpl: one.fetchImpl, retryDelayMs: 1 }).call(...PINNED_CALL, { pinned: true }), "0x7");
  assert.deepEqual(one.asked, [hostOf(URL_A), hostOf(URL_A)]);
});

test("pinned: a transport failure (HTTP 503, network error) still fails over", async () => {
  const http = fakeFetch({ [hostOf(URL_A)]: [{ http: 503 }], [hostOf(URL_B)]: [{ result: "0x1" }] });
  assert.equal(await S.createLiveReadRpc([URL_A, URL_B], { fetchImpl: http.fetchImpl }).call(...PINNED_CALL, { pinned: true }), "0x1");
  assert.deepEqual(http.asked, [hostOf(URL_A), hostOf(URL_B)]);
  let n = 0;
  const flaky = async (url, init) => {
    if (n++ === 0) throw new TypeError("fetch failed");
    const body = JSON.parse(init.body);
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x2" }) };
  };
  assert.equal(await S.createLiveReadRpc([URL_A, URL_B], { fetchImpl: flaky }).call(...PINNED_CALL, { pinned: true }), "0x2");
});

test("unpinned (non-gating reads) keep round 4/5 provider failover: a plain -32603 asks the next URL", async () => {
  const { fetchImpl, asked } = fakeFetch({ [hostOf(URL_A)]: [{ error: { code: -32603, message: "internal error" } }], [hostOf(URL_B)]: [{ result: "0x2a" }] });
  assert.equal(await S.createLiveReadRpc([URL_A, URL_B], { fetchImpl }).call("eth_call", [{ to: A(0x10), data: "0x" }, "latest"]), "0x2a");
  assert.deepEqual(asked, [hostOf(URL_A), hostOf(URL_B)]);
});

test("isUnknownBlockRpcError: only block-unknown answers; never a revert-shaped one", () => {
  for (const [, e] of UNKNOWN_BLOCK_SHAPES) assert.equal(S.isUnknownBlockRpcError(e), true, JSON.stringify(e));
  for (const [, e] of FINAL_SHAPES) assert.equal(S.isUnknownBlockRpcError(e), false, JSON.stringify(e));
  for (const e of [{ code: -32000, message: "execution reverted: block not found" }, { code: -32000, message: "header not found", data: "0x" }, { code: -32001, message: "x", data: "execution reverted" }, null, "unknown block"]) {
    assert.equal(S.isUnknownBlockRpcError(e), false, JSON.stringify(e));
  }
});

// ---------------------------------------------------------------------------------------------------------------
// executeOne end to end: a V3 plan over two endpoints whose heads are modelled
// ---------------------------------------------------------------------------------------------------------------
const PRIMARY = "rpc.live.invalid";
const SECONDARY = "lag.live.invalid";
const hashOf = (n) => `0x${n.toString(16).padStart(64, "0")}`;

/**
 * The mock chain behind two read endpoints. ep[host] = { head, state = head, down(body) }: `head` is what its
 * eth_getBlockByNumber("latest") reports, `state` the newest block whose state it can serve (a load-balanced backend
 * may lag its own head read). A call pinned above `state` gets geth's "unknown block" (hash) / "header not found"
 * (number). `answer(host, body, n)` may replace the mock's answer for a call at block n. Every pinned call is logged.
 */
function modelledChain(mock, ep, { answer = () => null } = {}) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const e = ep[host];
    if (!e) return mock.fetchImpl(url, init);
    const body = JSON.parse(init.body);
    const reply = (payload) => ({ ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) });
    if (e.down?.(body)) return { ok: false, status: 503, text: async () => "upstream down" };
    const p = body.params ?? [];
    if (body.method === "eth_getBlockByNumber" && p[0] === "latest") {
      return reply({ result: { number: S.toQuantity(e.head), hash: hashOf(e.head), baseFeePerGas: S.toQuantity(mock.state.baseFeeWei), timestamp: S.toQuantity(BigInt(Math.floor(Date.now() / 1_000))) } }); // W68 round 8: fresh on the session (wall) clock
    }
    // W68 round 8: a block read by number (the estimate failover check) answers that block's own hash
    if (body.method === "eth_getBlockByNumber" && /^0x[0-9a-f]+$/.test(String(p[0]))) {
      const n = BigInt(p[0]);
      return reply({ result: n > (e.state ?? e.head) ? null : { number: S.toQuantity(n), hash: hashOf(n), baseFeePerGas: S.toQuantity(mock.state.baseFeeWei) } });
    }
    if ((body.method === "eth_call" || body.method === "eth_estimateGas") && p[1] !== "latest" && p[1] !== undefined) {
      const tag = p[1];
      const n = typeof tag === "object" ? BigInt(tag.blockHash) : BigInt(tag);
      log.push({ host, method: body.method, tag });
      if (n > (e.state ?? e.head)) return reply({ error: { code: -32000, message: typeof tag === "object" ? "unknown block" : "header not found" } });
      const a = answer(host, body, n);
      if (a) return reply(a);
    }
    return mock.fetchImpl(RPC_URL, init);
  };
  return { fetchImpl, log };
}

async function withV3Session(mock, fetchImpl, fn) {
  const dir = tempDir();
  try {
    const executor = mock.state.executor;
    const env = armedEnv("KEEPER", {
      keyFile: writeKeyFile(dir), executor,
      extra: { KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},https://${SECONDARY}/x`, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(A(0x9001))]) },
    });
    const arming = S.resolveLiveArming(env, { ...keeperLiveSpec({}), requiresV3: () => true });
    const session = await S.openEvmLiveSession({ config: arming.config, env, stateDir: path.join(dir, "state"), deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } });
    try {
      const { binding } = E.bindV3Route({ chainId: 1, path: "BATCH_STEPS", profitToken: A(0x52), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000000", steps: [
        { kind: "psmSellGem", psm: A(0x51), gem: A(0x52), outToken: A(0x53), usr: "$EXECUTOR", amountIn: "2000000" },
      ] }, { executor, nativeUsdMicro: 3_000_000_000n });
      return await fn(session, { id: "v3", chainId: 1, kind: "V3", to: executor, data: binding.data, v3: binding, expectedProfitWei: null });
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const v3Mock = () => {
  const executor = A(0xe6e6);
  const ACTUAL = 50_000_000n;
  const minProfitOf = (data) => E.abiDecode([`${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[2];
  return createMockEvm({
    executor,
    onCall: ({ to, data }) => {
      if (to !== executor) return null;
      const mp = minProfitOf(data);
      return mp > ACTUAL ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [ACTUAL, mp]) } : { result: "0x" };
    },
  });
};

test("executeOne pins the V3 probe, the final eth_call and eth_estimateGas to the head block it read: same calls, same count", async () => {
  const mock = v3Mock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N } });
  await withV3Session(mock, chain.fetchImpl, async (session, plan) => {
    const r = await session.executeOne(plan);
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const gating = chain.log.filter((l) => l.host === PRIMARY);
    assert.deepEqual(gating.map((l) => l.method), ["eth_call", "eth_call", "eth_estimateGas"], "probe, final call, estimate: one each, nothing added");
    assert.deepEqual(gating.map((l) => l.tag), [{ blockHash: hashOf(N) }, { blockHash: hashOf(N) }, S.toQuantity(N)]);
    assert.equal(chain.log.filter((l) => l.host === SECONDARY).length, 0);
  });
});

test("executeOne: a string-data -32603 to the V3 probe on rpc1 is final; the lagging rpc2 is never asked; nothing signed", async () => {
  const mock = v3Mock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N }, [SECONDARY]: { head: N - 1n } }, {
    answer: (host, body) => (host === PRIMARY && body.method === "eth_call" ? { error: { code: -32603, message: "Internal error", data: `Reverted ${ERROR_STRING}` } } : null),
  });
  await withV3Session(mock, chain.fetchImpl, async (session, plan) => {
    const r = await session.executeOne(plan);
    assert.equal(r.outcome, "SIMULATION_FAILED");
    assert.equal(r.reason, "PROBE_REVERT_UNDECODED");
    assert.equal(chain.log.filter((l) => l.host === SECONDARY).length, 0);
    assert.equal(mock.state.relayLog.length, 0);
  });
});

test("executeOne: rpc1's backend lags its own head (unknown block for the pinned hash): the caught-up rpc2 answers for that block and the plan is sent", async () => {
  const mock = v3Mock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, { [PRIMARY]: { head: N, state: N - 1n }, [SECONDARY]: { head: N } });
  await withV3Session(mock, chain.fetchImpl, async (session, plan) => {
    const r = await session.executeOne(plan);
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const served = chain.log.filter((l) => l.host === SECONDARY);
    assert.deepEqual(served.map((l) => l.method), ["eth_call", "eth_call", "eth_estimateGas"]);
    assert.ok(served.every((l) => JSON.stringify(l.tag) === JSON.stringify({ blockHash: hashOf(N) }) || l.tag === S.toQuantity(N)), "rpc2 answered for block N, never older");
  });
});

test("executeOne: rpc1 transport-down for simulation + rpc2 one block behind: rpc2 can only say unknown block -> SIMULATION_FAILED _TRANSPORT, nothing signed (round 5: rpc2 simulated 'latest' = stale state)", async () => {
  const mock = v3Mock();
  const N = mock.state.headNumber;
  const chain = modelledChain(mock, {
    [PRIMARY]: { head: N, down: (b) => b.method === "eth_call" && b.params?.[1] !== "latest" },
    [SECONDARY]: { head: N - 1n },
  });
  await withV3Session(mock, chain.fetchImpl, async (session, plan) => {
    const r = await session.executeOne(plan);
    assert.equal(r.outcome, "SIMULATION_FAILED");
    assert.equal(r.reason, "PROBE_REVERT_UNDECODED_TRANSPORT");
    assert.deepEqual(chain.log.filter((l) => l.host === SECONDARY).map((l) => l.tag), [{ blockHash: hashOf(N) }]);
    assert.equal(mock.state.relayLog.length, 0);
  });
});
