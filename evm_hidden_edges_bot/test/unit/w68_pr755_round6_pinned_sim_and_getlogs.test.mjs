// W68 review round 6 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #755 at
// 292ea491 (the hidden-edges bot end to end, over the shared keepers_evm signer). Two-failed-fixes rule: rounds 4 and
// 5 both assumed any RPC error answer can be classified provider-vs-revert by its shape; this round drops that.
//   P1  a -32603 whose `data` is a STRING ("execution reverted: E_LiquidationCoolOff", Parity / Nethermind
//       "Reverted 0x08c379a0...", JSON-stringified '{"code":3,...}') was still read as a provider error: the signer
//       failed over to a 1-block-lagging rpc2 whose stale state simulated the EVC.batch as OK -> BROADCAST,
//       relayBundlesSent 4. Now the simulation is pinned to the head block (EIP-1898 blockHash) and ANY JSON-RPC
//       error answer to it is final: SIMULATION_FAILED, rpc2 never asked. A transport failure still fails over, and a
//       lagging rpc2 asked for the pinned block can only answer "unknown block".
//   P2  the scan plane's makeFailoverRpc failed eth_getLogs -32005 "block range limit exceeded" over onto a lagging
//       secondary whose -32000 "beyond current head block" / "header not found" replaced the range-limit answer, so
//       Morpho discovery never halved its chunk (20 cycles, borrower never found, chunk stays 800). eth_getLogs now
//       never fails over on an answer: the first endpoint's error is passed through unchanged.
// Offline: keepers_evm's in-memory EVM / relay harness and mocked read RPC. No network, no real key, no real send.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as LH from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import * as S from "../../rpc_and_safety.mjs";

const NOW = 1_795_737_600_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvmNow = (o = {}) => LH.createMockEvm({ now: () => NOW, ...o });
const GWEI = 1_000_000_000n;
const WAD = 10n ** 18n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const EXECUTOR = addr(0xe5e5);
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const ROUTE = {
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
};
const RPC1 = "rpc1.live.invalid";
const RPC2 = "rpc2.live.invalid";
const RPC3 = "rpc3.live.invalid";
const TWO_URLS = { HIDDEN_EDGES_LIVE_RPC_URLS_1: `https://${RPC1},https://${RPC2},https://${RPC3}` };
const hashOf = (n) => `0x${n.toString(16).padStart(64, "0")}`;
const toOf = (body) => String(body.params?.[0]?.to ?? "").toLowerCase();

/**
 * Two read endpoints over the harness mock chain, with modelled heads: ep[host] = { head, down(body) }. A call pinned
 * above an endpoint's head gets geth's "unknown block" (hash) / "header not found" (number). evcAt(host, n) answers the
 * EVC.batch simulation at block n (null: the mock's OK). Every pinned EVC call is logged.
 */
function modelledChain(mock, ep, evcAt = () => null) {
  const log = [];
  const fetchImpl = async (url, init) => {
    const host = new URL(url).host;
    const body = JSON.parse(init.body);
    const reply = (payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) });
    if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC) return reply({ result: "0x6080604052" });
    const e = ep[host] ?? (host === RPC3 ? { head: mock.state.headNumber, down: ep[RPC1]?.down } : null);
    if (!e) return mock.fetchImpl(url, init);
    if (e.down?.(body)) return { status: 503, ok: false, text: async () => "upstream down" };
    const p = body.params ?? [];
    if (body.method === "eth_getBlockByNumber" && p[0] === "latest") {
      return reply({ result: { number: SG.toQuantity(e.head), hash: hashOf(e.head), baseFeePerGas: SG.toQuantity(mock.state.baseFeeWei), timestamp: SG.toQuantity(BigInt(NOW / 1000)) } }); // W68 round 8: fresh on the session clock
    }
    // W68 round 8: a block read by number (the estimate failover check) answers that block's own hash
    if (body.method === "eth_getBlockByNumber" && /^0x[0-9a-f]+$/.test(String(p[0]))) {
      const n = BigInt(p[0]);
      return reply({ result: n > e.head ? null : { number: SG.toQuantity(n), hash: hashOf(n), baseFeePerGas: SG.toQuantity(mock.state.baseFeeWei) } });
    }
    if ((body.method === "eth_call" || body.method === "eth_estimateGas") && p[1] !== undefined && p[1] !== "latest") {
      const n = typeof p[1] === "object" ? BigInt(p[1].blockHash) : BigInt(p[1]);
      if (toOf(body) === EVC) log.push({ host, method: body.method, tag: p[1] });
      if (n > e.head) return reply({ error: { code: -32000, message: typeof p[1] === "object" ? "unknown block" : "header not found" } });
      if (body.method === "eth_call" && toOf(body) === EVC) {
        const a = evcAt(host, n);
        if (a) return reply(a);
      }
    }
    // a non-pinned EVC simulation (round 5 sent "latest"): answered by the state of the endpoint's own head
    if (body.method === "eth_call" && toOf(body) === EVC && p[1] === "latest") {
      log.push({ host, method: body.method, tag: "latest" });
      const a = evcAt(host, e.head);
      if (a) return reply(a);
    }
    return mock.fetchImpl(LH.RPC_URL, init);
  };
  return { fetchImpl, log };
}

/** Open an armed hidden-edges Euler session over `fetchFor(mock)`; run `fn(live, mock)`; always close and clean up. */
async function withEulerSession(fetchFor, fn) {
  const dir = LH.tempDir();
  const mock = createMockEvmNow({
    chainId: 1, executor: EXECUTOR, baseFeeWei: GWEI, estimateGas: 250_000n,
    onCall: ({ to }) => {
      if (to === USDC) return { result: `0x${LH.word(0n)}` };
      if (to === VAULT) return { result: `0x${LH.word(1_000_000_000n)}${LH.word(1_100_000_000n)}` };
      if (to === EVC) return { result: "0x" };
      return null;
    },
  });
  try {
    const keyFile = LH.writeKeyFile(dir);
    const env = {
      ...LH.armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: TWO_URLS }),
      HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1",
      EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address, FIREPIT_ENABLED: "0",
      HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: ROUTE }),
    };
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    // (signerQuorum 1: these cases pin the W68 single-endpoint signer; the W69 #827 quorum signer is w69_hidden_edges_quorum)
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker,
      deps: { live: { fetchImpl: fetchFor(mock), lockDir: path.join(dir, "locks"), haltFiles: [] }, signerQuorum: 1 },
      now: () => NOW,
    });
    try {
      return await fn(live, mock);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const eulerPlan = (signer, id = "already-liquidated") => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: id,
  vault: VAULT, violator: addr(0x777), liquidatorSubAccount: LP.evcSubAccount(signer, 255),
  steps: [{ op: "Vault.liquidate", vault: VAULT, violator: addr(0x777), collateral: COLL }],
  expectedNetUsdMicro: 50_000_000n,
});
const run = (live, mock, id) => live.execute({ morpho: { plans: [] }, euler: { summary: { block: mock.state.headNumber, blockHash: hashOf(mock.state.headNumber) }, plans: [eulerPlan(mock.signer.address, id)] }, nowMs: NOW });

// the shapes of rounds 5 and 6: at block N the violator was already liquidated (cool-off); at N - 1 it was not
const SHAPES = [
  ["string data 'execution reverted: E_LiquidationCoolOff'", { code: -32603, message: "Internal JSON-RPC error.", data: "execution reverted: E_LiquidationCoolOff" }],
  ["Parity / Nethermind string data 'Reverted 0x08c379a0...'", { code: -32603, message: "Internal error", data: `Reverted ${E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n])}` }],
  ["JSON-stringified data '{\"code\":3,...}'", { code: -32603, message: "Internal JSON-RPC error.", data: JSON.stringify({ code: 3, message: "execution reverted", data: "0x" }) }],
  ["nested { code: 3, revert data } (round 5)", { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n]) } }],
  ["bare data 0x (round 5)", { code: -32603, message: "Internal error", data: "0x" }],
];

describe("P1: the signer's simulation is pinned to the head block; no error answer fails over", () => {
  for (const [label, revertError] of SHAPES) {
    it(`${label} on rpc1 + rpc2 one block behind: SIMULATION_FAILED, rpc2 never asked, 0 bundles (round 5: BROADCAST, relayBundlesSent 4 for the string shapes)`, async () => {
      let chain;
      const fetchFor = (mock) => {
        const N = mock.state.headNumber;
        chain = modelledChain(mock, { [RPC1]: { head: N }, [RPC2]: { head: N - 1n } }, (_host, n) => (n >= N ? { error: revertError } : null));
        return chain.fetchImpl;
      };
      await withEulerSession(fetchFor, async (live, mock) => {
        const res = await run(live, mock);
        assert.equal(res.results[0].outcome, "SIMULATION_FAILED");
        assert.equal(res.results[0].reason, "REVERTED");
        assert.deepEqual(chain.log.map((l) => [l.host, l.method]), [[RPC1, "eth_call"]], "one simulation, on rpc1 only");
        assert.deepEqual(chain.log[0].tag, { blockHash: hashOf(mock.state.headNumber) });
        assert.equal(mock.state.relayLog.length, 0);
        // the revert counts toward the cool-down (it is the plan's own answer), so it cannot starve the plans below it
        assert.equal(live.eulerCooldown.size, 1);
      });
    });
  }

  it("rpc1 transport-down for the simulation + rpc2 one block behind: rpc2 asked for block N answers unknown block -> REVERTED_TRANSPORT, 0 bundles, no cool-down strike (round 5: rpc2 simulated its own stale 'latest')", async () => {
    let chain;
    const fetchFor = (mock) => {
      const N = mock.state.headNumber;
      chain = modelledChain(mock, {
        [RPC1]: { head: N, down: (b) => b.method === "eth_call" && toOf(b) === EVC },
        [RPC2]: { head: N - 1n },
      }, (_host, n) => (n >= N ? { error: SHAPES[0][1] } : null));
      return chain.fetchImpl;
    };
    await withEulerSession(fetchFor, async (live, mock) => {
      const res = await run(live, mock);
      assert.equal(res.results[0].outcome, "SIMULATION_FAILED");
      assert.equal(res.results[0].reason, "REVERTED_TRANSPORT");
      assert.deepEqual(chain.log.map((l) => [l.host, l.tag]), [[RPC2, { blockHash: hashOf(mock.state.headNumber) }]]);
      assert.equal(mock.state.relayLog.length, 0);
      assert.equal(live.eulerCooldown.size, 0);
    });
  });

  it("rpc1 transport-down for the simulation + rpc2 caught up: rpc2 simulates block N and the plan is sent (transport still fails over)", async () => {
    let chain;
    const fetchFor = (mock) => {
      const N = mock.state.headNumber;
      chain = modelledChain(mock, { [RPC1]: { head: N, down: (b) => toOf(b) === EVC && b.method !== "eth_getBlockByNumber" }, [RPC2]: { head: N } });
      return chain.fetchImpl;
    };
    await withEulerSession(fetchFor, async (live, mock) => {
      const res = await run(live, mock);
      assert.equal(res.results[0].outcome, "BROADCAST", JSON.stringify(res.results[0]));
      const N = mock.state.headNumber;
      assert.deepEqual(chain.log.map((l) => [l.host, l.method, l.tag]), [
        [RPC2, "eth_call", { blockHash: hashOf(N) }],
        [RPC2, "eth_estimateGas", SG.toQuantity(N)],
      ]);
      assert.ok(mock.state.relayLog.length > 0);
    });
  });

  it("no lag, no error: one simulation + one estimate, both pinned (no added round trip)", async () => {
    let chain;
    const fetchFor = (mock) => {
      chain = modelledChain(mock, { [RPC1]: { head: mock.state.headNumber }, [RPC2]: { head: mock.state.headNumber } });
      return chain.fetchImpl;
    };
    await withEulerSession(fetchFor, async (live, mock) => {
      const res = await run(live, mock);
      assert.equal(res.results[0].outcome, "BROADCAST", JSON.stringify(res.results[0]));
      assert.deepEqual(chain.log.map((l) => [l.host, l.method]), [[RPC1, "eth_call"], [RPC1, "eth_estimateGas"]]);
    });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// P2: Morpho discovery over a primary with a 10-block eth_getLogs cap and a secondary one block behind
// ---------------------------------------------------------------------------------------------------------------
describe("P2: eth_getLogs answers are never failed over; Morpho discovery halves its chunk and finds the borrower", () => {
  const MKT = `0x${"a1".repeat(32)}`;
  const MORPHO = addr(0xb10);
  const E6 = 10n ** 6n;
  const q = (n) => `0x${BigInt(n).toString(16)}`;
  const topicOf = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));

  function node(name, headOf, { logCap, lagError }, asked) {
    return {
      redacted: name,
      async call(method, params = []) {
        const head = headOf();
        if (method === "eth_chainId") return q(42161n);
        if (method === "eth_getBlockByNumber") return { number: q(head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
        if (method === "eth_gasPrice") return q(100_000_000n);
        if (method === "eth_getLogs") {
          asked.push(name);
          const f = params[0];
          const from = BigInt(f.fromBlock);
          const to = BigInt(f.toBlock);
          if (to > head) throw lagError();
          if (to - from + 1n > logCap) throw new S.RpcAnswerError("block range limit exceeded", -32005);
          const events = [{ borrower: addr(0xbeef), block: 50_000_005n }];
          return events.filter((e) => e.block >= from && e.block <= to)
            .map((e) => ({ address: MORPHO, topics: [f.topics[0], f.topics[1], topicOf(e.borrower), topicOf(addr(9))], blockNumber: q(e.block), data: "0x" }));
        }
        if (method === "eth_call") {
          const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
          return S.abiEncode(S.FN_AGGREGATE3.outTypes, [calls.map(([, , cd]) => {
            const fn = sel[cd.slice(0, 10)];
            const out = (v) => [true, S.abiEncode(W.ABI[fn].outTypes, v)];
            switch (fn) {
              case "market": return out([10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(NOW / 1000), 0n]);
              case "idToMarketParams": return out([addr(0x05dc), addr(0xe7), addr(0x0c1), addr(0x1e1), 860n * 10n ** 15n]);
              case "preLiquidationParams": return out([800n * 10n ** 15n, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, addr(0x0c1)]);
              case "position": return out([0n, 24_900n * E6 * E6, 10n * WAD]);
              case "isAuthorized": return out([true]);
              case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
              case "oraclePrice": return out([3_000n * 10n ** 24n]);
              case "decimals": return out([6n]);
              default: return [false, "0x"];
            }
          })]);
        }
        throw new Error(`unexpected ${method}`);
      },
    };
  }

  for (const [label, lagError, logCap, headStep] of [
    ["secondary says 'beyond current head block', 10-block cap, +12 blocks / cycle (Arbitrum)", () => new S.RpcAnswerError("block range extends beyond current head block", -32000), 10n, 12n],
    ["secondary says 'header not found', 10-block cap, +12 blocks / cycle (Arbitrum)", () => new S.RpcAnswerError("header not found", -32000), 10n, 12n],
    ["secondary says 'beyond current head block', 100-block cap, +150 blocks (Base cold start)", () => new S.RpcAnswerError("block range extends beyond current head block", -32000), 100n, 150n],
  ]) {
    it(`${label}: the chunk halves and the borrower is found (round 5: 20 cycles, never found, chunk stays 800)`, async () => {
      let primaryHead = 50_000_000n;
      const asked = [];
      const nodes = [node("primary", () => primaryHead, { logCap, lagError }, asked), node("secondary", () => primaryHead - 1n, { logCap, lagError }, asked)];
      let k = 0;
      const rpc = S.makeFailoverRpc(["https://a.oneprovider.io", "https://b.oneprovider.io"], { expectChainId: 42161, clientFactory: () => nodes[k++] });
      const cfg = W.morphoConfigFromEnv({
        MORPHO_RPC_URLS: "https://a.oneprovider.io,https://b.oneprovider.io", MORPHO_CHAIN_ID: "42161", MORPHO_BLUE: MORPHO,
        MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000", MORPHO_BLOCK_TIME_MS: "250", MORPHO_DISCOVERY_BLOCKS: "800",
      });
      const state = W.createMorphoScanState();
      let foundAt = null;
      for (let c = 1; c <= 20 && foundAt === null; c++) {
        primaryHead += headStep;
        const out = await W.scanMorpho({
          cfg, rpc, nowMs: NOW, cycle: c, morphoState: state,
          readFile: () => ({ targets: [{ marketId: MKT, borrower: addr(0x1001), preLiquidation: addr(0xa15), loanPriceUsd: "1" }] }),
        });
        if (out.results.some((r) => r.borrower === addr(0xbeef))) foundAt = c;
      }
      const st = state.discovery.get(MKT);
      assert.ok(foundAt !== null, `borrower never found; chunk ${st?.chunk}`);
      assert.ok(st.chunk < 800n, `chunk ${st.chunk} shrank from 800`);
      assert.ok(st.acceptedChunk !== null && st.acceptedChunk <= logCap, `accepted span ${st.acceptedChunk} within the ${logCap}-block cap`);
      assert.ok(!asked.includes("secondary"), "eth_getLogs never failed over to the lagging secondary on an answer");
    });
  }

  it("makeFailoverRpc: a transport failure on eth_getLogs still moves to the secondary", async () => {
    const asked = [];
    const mk = (name, fn) => ({ redacted: name, call: async (m, p) => (m === "eth_chainId" ? "0x1" : (asked.push(name), fn(m, p))) });
    const nodes = [mk("primary", () => { throw new S.RpcTransportError("down", { network: true }); }), mk("secondary", () => [])];
    let k = 0;
    const rpc = S.makeFailoverRpc(["https://p.live.invalid", "https://s.live.invalid"], { clientFactory: () => nodes[k++] });
    assert.deepEqual(await rpc.call("eth_getLogs", [{}]), []);
    assert.deepEqual(asked, ["primary", "secondary"]);
  });

  it("isPinnedRead: hex block numbers and EIP-1898 objects are pinned; 'latest', a missing tag and eth_getLogs are not", () => {
    assert.equal(S.isPinnedRead("eth_call", [{}, "0x10"]), true);
    assert.equal(S.isPinnedRead("eth_call", [{}, { blockHash: hashOf(5n) }]), true);
    assert.equal(S.isPinnedRead("eth_getBlockByNumber", ["0x10", false]), true);
    assert.equal(S.isPinnedRead("eth_getStorageAt", [addr(1), "0x0", "0x10"]), true);
    for (const [m, p] of [["eth_call", [{}, "latest"]], ["eth_call", [{}]], ["eth_getBlockByNumber", ["latest", false]], ["eth_getLogs", [{ fromBlock: "0x1", toBlock: "0x2" }]], ["eth_blockNumber", []], ["eth_getBalance", [addr(1), "pending"]]]) {
      assert.equal(S.isPinnedRead(m, p), false, `${m} ${JSON.stringify(p)}`);
    }
  });
});
