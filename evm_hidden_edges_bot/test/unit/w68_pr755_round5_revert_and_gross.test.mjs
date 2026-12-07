// W68 review round 5 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #755 at
// be594ca0 (the hidden-edges bot end to end, over the shared keepers_evm signer):
//   P1  a contract revert wrapped in -32603 ({ data: { code: 3, data: "0x08c379a0..." } }, or a bare data "0x") was
//       taken for a provider error: the signer's read RPC failed over to a lagging rpc2 whose stale state simulated
//       the EVC.batch as OK, and the doomed transaction was signed and BROADCAST. The same misread made the session
//       open report a reverting Euler profitToken as RPC_UNAVAILABLE instead of CONFIG_INVALID. The inverse: when
//       every endpoint answered a provider error, executeOne tagged REVERTED (not REVERTED_TRANSPORT) and a healthy
//       plan was put in SIM_REVERT_COOLDOWN.
//   P2  Euler EOA plans handed the signer the scanner's after-gas net as expectedProfitWei, so gas was charged twice
//       and a liquidation clearing the floor after real gas was refused NET_BELOW_MIN. The scanner now emits the
//       before-gas figure (net of the DEX unwind and the flash fee), the plan gates on it and ranks on the net.
//   Follow-up  the scan plane's makeFailoverRpc rethrew an HTTP-200 provider error (-32005) from the primary without
//       asking the secondary EULER_RPC_URLS / MORPHO_RPC_URLS.
// Offline: keepers_evm's in-memory EVM / relay harness and mocked read RPC. No network, no real key, no real send.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as LH from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as HE from "../../euler_evc_scanner.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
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
const TWO_URLS = { HIDDEN_EDGES_LIVE_RPC_URLS_1: "https://rpc1.live.invalid,https://rpc2.live.invalid" };
const rpcError = (body, error) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error }) });
const toOf = (body) => String(body.params?.[0]?.to ?? "").toLowerCase();

/** Open an armed hidden-edges Euler session over `fetchFor(mock)`; run `fn(live, mock)`; always close and clean up. */
async function withEulerSession({ mockOpts = {}, extraEnv = {}, envOverrides = {}, fetchFor = (mock) => mock.fetchImpl }, fn) {
  const dir = LH.tempDir();
  const mock = createMockEvmNow({
    chainId: 1, executor: EXECUTOR, baseFeeWei: GWEI, estimateGas: 250_000n,
    onCall: ({ to }) => {
      if (to === USDC) return { result: `0x${LH.word(0n)}` };
      if (to === VAULT) return { result: `0x${LH.word(1_000_000_000n)}${LH.word(1_100_000_000n)}` };
      if (to === EVC) return { result: "0x" }; // the state a lagging endpoint still sees: the batch simulates OK
      return null;
    },
    ...mockOpts,
  });
  try {
    const keyFile = LH.writeKeyFile(dir);
    const env = {
      ...LH.armedEnv("HIDDEN_EDGES", { keyFile, chainId: 1, executor: EXECUTOR, extra: { HIDDEN_EDGES_LIVE_RPC_URLS_1: `${LH.RPC_URL},${LH.RPC_URL_B}`, ...extraEnv } }),
      HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1",
      EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address, FIREPIT_ENABLED: "0",
      HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: ROUTE }),
      ...envOverrides,
    };
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const innerFetch = fetchFor(mock);
    const fetchWithCode = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC) {
        return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
      }
      return innerFetch(url, init);
    };
    // (signerQuorum 1: these cases pin the W68 single-endpoint signer; the W69 #827 quorum signer is w69_hidden_edges_quorum)
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker,
      deps: { live: { fetchImpl: fetchWithCode, lockDir: path.join(dir, "locks"), haltFiles: [] }, signerQuorum: 1 },
      now: () => NOW,
    });
    try {
      return await fn(live, mock, cfg);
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
  expectedNetUsdMicro: 50_000_000n, pricedAtBlockHash: LH.headHashOf(20_000_000n),
});

describe("P1: a -32603-wrapped revert on rpc1 never fails over to a lagging rpc2", () => {
  for (const [label, revertError] of [
    ["nested { code: 3, revert data }", { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n]) } }],
    ["bare data 0x", { code: -32603, message: "Internal error", data: "0x" }],
  ]) {
    it(`${label}: SIMULATION_FAILED, nothing signed or sent (before: BROADCAST, relayBundlesSent 4)`, async () => {
      const fetchFor = (mock) => async (url, init) => {
        const body = JSON.parse(init.body);
        if (url.includes("rpc1.") && body.method === "eth_call" && toOf(body) === EVC) return rpcError(body, revertError);
        return mock.fetchImpl(LH.RPC_URL, init);
      };
      await withEulerSession({ extraEnv: TWO_URLS, fetchFor }, async (live, mock) => {
        const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: LH.headHashOf(20_000_000n) }, plans: [eulerPlan(mock.signer.address)] }, nowMs: NOW });
        assert.equal(res.results[0].outcome, "SIMULATION_FAILED");
        assert.equal(res.results[0].reason, "REVERTED");
        assert.equal(mock.state.relayLog.length, 0);
      });
    });
  }

  it("a reverting Euler profitToken at session open is CONFIG_INVALID, not RPC_UNAVAILABLE (before: RPC_UNAVAILABLE)", async () => {
    const fetchFor = (mock) => async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_call" && toOf(body) === USDC) {
        return rpcError(body, { code: -32603, message: "Internal JSON-RPC error.", data: { code: 3, message: "execution reverted", data: "0x" } });
      }
      return mock.fetchImpl(LH.RPC_URL, init);
    };
    await assert.rejects(
      withEulerSession({ extraEnv: TWO_URLS, fetchFor }, async () => assert.fail("the armed start must be refused")),
      (err) => err.code === "CONFIG_INVALID" && /profitToken check failed/.test(err.message),
    );
  });

  // W68 round 6: this test encoded round 5's shape-based failover of the simulation (a -32005 on every endpoint was
  // REVERTED_TRANSPORT). The simulation is now pinned to the head block and ANY JSON-RPC error answer is final from the
  // first endpoint (REVERTED, a cool-down strike, rpc2 never asked); only a transport failure is REVERTED_TRANSPORT.
  it("round 6: a -32005 answer to the pinned simulation is final (REVERTED, rpc2 never asked); a transport outage on every endpoint is REVERTED_TRANSPORT with no cool-down strike", async () => {
    const asked = [];
    const rateLimited = (mock) => async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_call" && toOf(body) === EVC) {
        asked.push(new URL(url).host);
        return rpcError(body, { code: -32005, message: "rate limit exceeded" });
      }
      return mock.fetchImpl(LH.RPC_URL, init);
    };
    await withEulerSession({ extraEnv: TWO_URLS, fetchFor: rateLimited }, async (live, mock) => {
      const r1 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: LH.headHashOf(20_000_000n) }, plans: [eulerPlan(mock.signer.address, "rate-limited")] }, nowMs: NOW });
      assert.equal(r1.results[0].outcome, "SIMULATION_FAILED");
      assert.equal(r1.results[0].reason, "REVERTED");
      assert.deepEqual(asked, ["rpc1.live.invalid"]);
      assert.equal(mock.state.relayLog.length, 0);
    });
    const down = (mock) => async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_call" && toOf(body) === EVC) return { status: 503, ok: false, text: async () => "upstream down" };
      return mock.fetchImpl(LH.RPC_URL, init);
    };
    await withEulerSession({ extraEnv: TWO_URLS, fetchFor: down }, async (live, mock) => {
      const plan = eulerPlan(mock.signer.address, "healthy-plan");
      const r1 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: LH.headHashOf(20_000_000n) }, plans: [plan] }, nowMs: NOW });
      assert.equal(r1.results[0].outcome, "SIMULATION_FAILED");
      assert.equal(r1.results[0].reason, "REVERTED_TRANSPORT");
      assert.equal(live.eulerCooldown.size, 0);
      const r2 = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: LH.headHashOf(20_000_000n) }, plans: [plan] }, nowMs: NOW });
      assert.ok(!r2.planSkips.some((s) => /SIM_REVERT_COOLDOWN/.test(s.reason)), JSON.stringify(r2.planSkips));
      assert.equal(mock.state.relayLog.length, 0);
    });
  });
});

describe("P2: Euler EOA plans gate on the profit before gas; the after-gas net only ranks", () => {
  /** $1,000 liability, HF 0.9775: $1,023.02 seized, $1.53 DEX cost, $9 scanner gas. */
  const evaluate = (signerAddress) => {
    const headS = BigInt(Math.floor(NOW / 1000));
    return HE.evaluateEulerBatchLiquidation({
      opportunityId: "euler:eth:near-floor", chain: "ethereum", vault: VAULT, owner: addr(0x777), subAccountId: 0,
      liquidatorOwner: signerAddress, liquidatorSubAccountId: 255, liabilityUsdMicro: 1_000_000_000n,
      collaterals: [{ vault: COLL, rawValueUsdMicro: 1_150_000_000n, liquidationLtvWad: 850n * 10n ** 15n, dexSwapFeeBps: 5n, dexSlippageBps: 10n, unwindGasUsdMicro: 3_000_000n }],
      maxDiscountWad: 150n * 10n ** 15n, closeFactorWad: WAD, coolOffS: 60n, lastStatusCheckS: headS - 600n, evalClockS: headS,
      batchBaseGasUsdMicro: 6_000_000n, evcBatchFlashFeeBps: 0n, timestampMs: NOW,
    }, { minNetProfitUsdMicro: 5_000_000n }, NOW);
  };

  it("the scanner emits net + gas (after the DEX unwind and the flash fee) as expectedGrossUsdMicro", () => {
    const r = evaluate(addr(0xabc));
    assert.equal(r.executable, true);
    assert.equal(r.profitBeforeGasUsdMicro, r.rawNetProfitUsdMicro + r.gasCostUsdMicro);
    assert.equal(r.profitBeforeGasUsdMicro, r.grossProfitUsdMicro - r.dexSwapCostUsdMicro - r.evcBatchFlashFeeUsdMicro);
    const plan = HE.simulateEulerBatch(r, { minNetProfitUsdMicro: 5_000_000n });
    assert.equal(plan.expectedGrossUsdMicro, r.profitBeforeGasUsdMicro);
    assert.equal(plan.expectedNetUsdMicro, r.rawNetProfitUsdMicro);
  });

  it("buildEulerEvcPlans: expectedProfitWei from the before-gas figure, rankProfitWei from the net; no gross keeps the net", async () => {
    const signer = addr(0x5151);
    const base = { ...eulerPlan(signer), liquidatorSubAccount: LP.evcSubAccount(signer, 255), expectedNetUsdMicro: 10_000_000n };
    const args = {
      routes: new Map([[VAULT, ROUTE]]), evc: EVC, chainId: 1, signerAddress: signer, liquidatorSubAccountId: 255, nowMs: NOW,
      nativeUsdMicro: 3_000_000_000n, ethCall: async (_c, { to }) => (to === VAULT ? `0x${LH.word(1_000n)}${LH.word(1_100n)}` : `0x${LH.word(0n)}`),
    };
    const withGross = await LP.buildEulerEvcPlans({ scanBlock: 20_000_000n, ...args, eulerPlans: [{ ...base, expectedGrossUsdMicro: 21_000_000n }] });
    assert.equal(withGross.plans[0].expectedProfitWei, E.usdMicroToWei(21_000_000n, 3_000_000_000n));
    assert.equal(withGross.plans[0].rankProfitWei, E.usdMicroToWei(10_000_000n, 3_000_000_000n));
    const netOnly = await LP.buildEulerEvcPlans({ scanBlock: 20_000_000n, ...args, eulerPlans: [base] });
    assert.equal(netOnly.plans[0].expectedProfitWei, E.usdMicroToWei(10_000_000n, 3_000_000_000n));
    // a before-gas figure under the net (malformed) never raises the gate above the net
    const low = await LP.buildEulerEvcPlans({ scanBlock: 20_000_000n, ...args, eulerPlans: [{ ...base, expectedGrossUsdMicro: 1_000_000n }] });
    assert.equal(low.plans[0].expectedProfitWei, E.usdMicroToWei(10_000_000n, 3_000_000_000n));
  });

  it("a scanner plan that clears the $5 floor after the signer's real gas is signed (before: NET_BELOW_MIN)", async () => {
    await withEulerSession({
      mockOpts: {
        baseFeeWei: 10n * GWEI, estimateGas: 240_000n,
        onCall: ({ to }) => {
          if (to === USDC) return { result: `0x${LH.word(0n)}` };
          if (to === VAULT) return { result: `0x${LH.word(1_000_000_000n)}${LH.word(1_020_300_000n)}` };
          if (to === EVC) return { result: "0x" };
          return null;
        },
      },
      extraEnv: { HIDDEN_EDGES_PRIORITY_BID_BPS: "5000" },
      envOverrides: { EULER_MIN_NET_PROFIT_USD: "5" },
    }, async (live, mock, cfg) => {
      const r = evaluate(mock.signer.address);
      assert.equal(r.grossProfitUsdMicro - r.dexSwapCostUsdMicro - r.evcBatchFlashFeeUsdMicro, 21_483_376n); // $21.48 before gas
      const plan = HE.simulateEulerBatch(r, cfg.euler.optimizer);
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: LH.headHashOf(20_000_000n) }, plans: [plan] }, nowMs: NOW });
      assert.equal(res.results[0].outcome, "BROADCAST", JSON.stringify(res.results[0], (_k, v) => (typeof v === "bigint" ? v.toString() : v)));
      assert.ok(mock.state.relayLog.length > 0);
    });
  });
});

describe("follow-up: the scan plane's makeFailoverRpc asks the secondary on an HTTP-200 provider error", () => {
  const client = (answers, asked, name) => () => ({
    redacted: name,
    async call(method) {
      asked.push(name);
      if (method === "eth_chainId") return "0x1";
      const a = answers.length > 1 ? answers.shift() : answers[0];
      if (a instanceof Error) throw a;
      return a;
    },
  });
  const make = (a, b, asked) => {
    const factories = [client(a, asked, "primary"), client(b, asked, "secondary")];
    let k = 0;
    return S.makeFailoverRpc(["https://p.live.invalid", "https://s.live.invalid"], { clientFactory: () => factories[k++]() });
  };

  // W68 round 6: provider-error failover now applies only to a read pinned to one block; this test asked it of the
  // unpinned eth_blockNumber. An unpinned read passes the primary's answer through.
  it("round 6: -32005 on the primary for a read pinned to a block number: the secondary answers; unpinned, the -32005 is thrown as is", async () => {
    const asked = [];
    const rpc = make([new S.RpcAnswerError("rate limit exceeded", -32005)], ["0x2a"], asked);
    assert.equal(await rpc.call("eth_call", [{ to: USDC, data: "0x" }, "0x1312d00"]), "0x2a");
    assert.deepEqual(asked, ["primary", "secondary"]);
    const asked2 = [];
    const limited = new S.RpcAnswerError("rate limit exceeded", -32005);
    const rpc2 = make([limited], ["0x2a"], asked2);
    await assert.rejects(rpc2.call("eth_blockNumber", []), (e) => e === limited);
    assert.deepEqual(asked2, ["primary"]);
  });

  it("a revert (nested or bare 0x) is still the call's answer: thrown at once, the secondary never asked", async () => {
    for (const err of [
      new S.RpcAnswerError("execution reverted", 3, "0x08c379a0"),
      new S.RpcAnswerError("Internal JSON-RPC error.", -32603, { code: 3, message: "execution reverted", data: "0x" }),
      new S.RpcAnswerError("Internal error", -32603, "0x"),
    ]) {
      const asked = [];
      const rpc = make([err], ["0x2a"], asked);
      await assert.rejects(rpc.call("eth_call", [{ to: USDC, data: "0x" }, "latest"]), (e) => e === err);
      assert.deepEqual(asked, ["primary"]);
    }
  });

  // W68 round 6: round 5 failed eth_getLogs over and threw the LAST endpoint's answer, so a lagging secondary's
  // "beyond head" replaced the primary's range limit. The FIRST endpoint's answer is now passed through unchanged.
  it("round 6: eth_getLogs never fails over on an answer: the primary's own error is thrown as is, the secondary never asked", async () => {
    for (const first of [new S.RpcAnswerError("block range limit exceeded", -32005), new S.RpcAnswerError("rate limit", -32005), new S.RpcAnswerError("query returned more than 10000 results", -32005)]) {
      const asked = [];
      const rpc = make([first], [new S.RpcAnswerError("block range extends beyond current head block", -32000)], asked);
      await assert.rejects(rpc.call("eth_getLogs", [{}]), (e) => e === first);
      assert.deepEqual(asked, ["primary"]);
    }
  });

  it("isProviderAnswerError matches the live signer's isProviderRpcError on every shape", () => {
    for (const e of [
      { code: -32005, message: "rate limit exceeded" }, { code: -32603, message: "internal error" }, { code: -32002, message: "x" },
      { code: -32000, message: "header not found" }, { code: 3, message: "execution reverted" }, { code: -32603, message: "x", data: "0x" },
      { code: -32603, message: "x", data: { code: 3, message: "execution reverted", data: "0x01" } }, { code: -32000, message: "nonce too low" },
      { code: -32603, message: "x", error: { message: "invalid opcode" } }, null,
    ]) assert.equal(S.isProviderAnswerError(e), SG.isProviderRpcError(e), JSON.stringify(e));
  });
});
