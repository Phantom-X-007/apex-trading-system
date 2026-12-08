// W68 review round 7 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #755 at
// 200be3a3 (repros 5A-5D, the hidden-edges bot end to end over the shared keepers_evm signer).
//   P1-1  5A: an unpinned Euler checkLiquidation (session.ethCall at "latest") got a string-data -32603 from healthy
//         rpc1, failed over and moved the signer's shared read endpoint to a 1-block-lagging rpc2; executeOne then read
//         rpc2's head, pinned its simulation to that stale block and sent 4 bundles. 5B/5C: one 503 on rpc1 during the
//         telemetry refresh left the signer on a 2 h stale rpc2 for good and a Morpho plan went to the Base sequencer
//         on 2-hour-old state. Now: checkLiquidation is pinned to the Euler scan block (its error answers are final and
//         never move the endpoint), every plan carries minBlockNumber (its scan block), and the signer refuses a head
//         that is too old, below one it already accepted or below the plan's scan block, after asking every other
//         endpoint for a head that passes; the read client also returns to the primary after 30 s.
//   P1-2  5D: the OP Stack fee oracle was read at "latest", unpinned: a -32005 on rpc1 failed over to a 20-block-lagging
//         rpc2 that priced the L1 fee at $0.03 instead of $15, and a -$12 trade was sent. It is now pinned to the
//         simulation block: L1_FEE_UNAVAILABLE, nothing signed.
// Offline: keepers_evm's in-memory EVM / relay / sequencer harness and mocked read RPC. No network, no real key, no
// real send.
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
const NOW_S = BigInt(NOW / 1000);
const GWEI = 1_000_000_000n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const hashOf = (tag, n) => `0x${tag.padStart(2, "0").repeat(16)}${BigInt(n).toString(16).padStart(32, "0")}`;
const EXECUTOR = addr(0xe5e5);
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const MARKET = `0x${"ab".repeat(32)}`;
const BASE_ID = 8453;
const CHECK_LIQ_SEL = SG.functionSelector("checkLiquidation(address,address,address)");
const EULER_ROUTE = {
  chainId: 1, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
};
const MORPHO_ROUTE = {
  chainId: 8453, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
  unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: USDC, fee: 500, recipient: "$EXECUTOR" }],
};
const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });
const head = (id, n, hash, tsS, baseFee = GWEI, reqTag = "latest") => (
  typeof reqTag === "string" && /^0x[0-9a-f]+$/i.test(reqTag) && BigInt(reqTag) > n
    ? reply(id, { result: null })
    : reply(id, { result: { number: SG.toQuantity(n), hash, baseFeePerGas: SG.toQuantity(baseFee), timestamp: SG.toQuantity(tsS) } })
);
/** A geth-like lagging endpoint: a call pinned above its head answers "unknown block" / "header not found". */
const beyond = (body, n, hashAtHead) => {
  if (body.method !== "eth_call" && body.method !== "eth_estimateGas") return null;
  const tag = body.params?.[1];
  if (typeof tag === "object" && tag?.blockHash && tag.blockHash.toLowerCase() !== hashAtHead) return reply(body.id, { error: { code: -32000, message: "unknown block" } });
  if (typeof tag === "string" && tag !== "latest" && tag !== "pending" && BigInt(tag) > n) return reply(body.id, { error: { code: -32000, message: "header not found" } });
  return null;
};
const v3Probe = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const mp = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return mp > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, mp]) } : { result: "0x" };
};
const morphoPlan = (id, over = {}) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: id, marketId: MARKET,
  borrower: addr(0x1), target: addr(0xcc), calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]),
  expectedNetUsdMicro: 2_500_000n, expectedGrossUsdMicro: 3_000_000n, loanToken: USDC, loanDecimals: 6, ...over,
});
const eulerPlan = (signer, id) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: id, vault: VAULT, violator: addr(0x777),
  liquidatorSubAccount: LP.evcSubAccount(signer, 255), steps: [{ op: "Vault.liquidate", vault: VAULT, violator: addr(0x777), collateral: COLL }],
  expectedNetUsdMicro: 50_000_000n,
});

/** An armed hidden-edges session over rpc1,rpc2 (Euler on chain 1 with relays, or Morpho on Base with the sequencer). */
async function withLive({ chainId, mock, fetchImpl, now = () => NOW, extra = {} }, fn) {
  const dir = LH.tempDir();
  try {
    const keyFile = LH.writeKeyFile(dir);
    const base = chainId === 1
      ? {
        HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1", EULER_EVC: EVC,
        EULER_LIQUIDATOR_OWNER: mock.signer.address, FIREPIT_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: EULER_ROUTE }),
      }
      : {
        HIDDEN_EDGES_NATIVE_USD_8453: "3000", MORPHO_MIN_NET_PROFIT_USD: "1", MORPHO_CHAIN_ID: "8453", MORPHO_BLOCK_TIME_MS: "2000",
        EULER_ENABLED: "0", FIREPIT_ENABLED: "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: MORPHO_ROUTE }),
      };
    const seq = chainId === 1 ? {} : { [`HIDDEN_EDGES_SUBMIT_MODE_${chainId}`]: "sequencer", [`HIDDEN_EDGES_SEQUENCER_URLS_${chainId}`]: LH.SEQUENCER_URL };
    const env = {
      ...LH.armedEnv("HIDDEN_EDGES", { keyFile, chainId, executor: EXECUTOR, extra: { [`HIDDEN_EDGES_LIVE_RPC_URLS_${chainId}`]: "https://rpc1.live.invalid,https://rpc2.live.invalid,https://rpc3.live.invalid", ...seq, ...extra } }),
      ...base,
    };
    if (chainId !== 1) delete env[`HIDDEN_EDGES_RELAYS_${chainId}`];
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now });
    const wrappedFetch = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC) {
        return reply(body.id, { result: "0x6080604052" });
      }
      if (new URL(url).host === "rpc3.live.invalid") {
        if (body.method === "eth_getBlockByNumber" && /^0x[0-9a-f]+$/i.test(String(body.params?.[0]))) {
          const latest = await fetchImpl("https://rpc1.live.invalid", { ...init, body: JSON.stringify({ ...body, params: ["latest", false] }) });
          const j = JSON.parse(await latest.text());
          if (j?.result && BigInt(j.result.number) === BigInt(body.params[0])) return reply(body.id, { result: j.result });
        }
        return fetchImpl("https://rpc1.live.invalid", init);
      }
      return fetchImpl(url, init);
    };
    // (signerQuorum 1: these cases pin the W68 single-endpoint signer; the W69 #827 quorum signer is w69_hidden_edges_quorum)
    const live = await R.openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: wrappedFetch, lockDir: path.join(dir, "locks"), haltFiles: [] }, signerQuorum: 1 }, now });
    try {
      return await fn(live);
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// ---------------------------------------------------------------------------------------------------------------
describe("5A: an Euler checkLiquidation error never moves the signer onto a lagging endpoint", () => {
  const SHAPES = [
    ["string-data -32603 'execution reverted: E_LiquidationCoolOff'", { code: -32603, message: "Internal JSON-RPC error.", data: "execution reverted: E_LiquidationCoolOff" }],
    ["Parity / Nethermind string data 'Reverted 0x08c379a0...'", { code: -32603, message: "Internal error", data: `Reverted ${E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n])}` }],
    ["-32005 rate limit", { code: -32005, message: "rate limit exceeded" }],
  ];
  for (const [label, checkLiqError] of SHAPES) {
    it(`${label} on checkLiquidation at rpc1 (rpc2 one block behind): the plan is dropped at build, rpc2 never asked, 0 bundles (before: BROADCAST, 4 bundles)`, async () => {
      const N = 20_000_000n;
      const N_LAG = N - 1n;
      const hashN = hashOf("aa", N);
      const hashLag = hashOf("aa", N_LAG);
      const mock = LH.createMockEvm({
        chainId: 1, executor: EXECUTOR, baseFeeWei: GWEI, headNumber: N,
        onCall: ({ to }) => (to === USDC ? { result: `0x${LH.word(0n)}` } : to === VAULT ? { result: `0x${LH.word(1_000_000_000n)}${LH.word(1_100_000_000n)}` } : to === EVC ? { result: "0x" } : null),
      });
      const rpc2Asked = [];
      const fetchImpl = async (url, init) => {
        const body = JSON.parse(init.body);
        const host = new URL(url).host;
        const to = String(body.params?.[0]?.to ?? "").toLowerCase();
        if (host === "rpc1.live.invalid") {
          if (body.method === "eth_getBlockByNumber") return head(body.id, N, hashN, NOW_S);
          if (body.method === "eth_call" && to === VAULT && String(body.params[0].data).startsWith(CHECK_LIQ_SEL)) return reply(body.id, { error: checkLiqError });
          if (body.method === "eth_call" && to === EVC) return reply(body.id, { error: { code: 3, message: "execution reverted: E_LiquidationCoolOff", data: "0x" } });
          return mock.fetchImpl(LH.RPC_URL, init);
        }
        if (host === "rpc2.live.invalid") {
          rpc2Asked.push(`${body.method}:${to}`);
          if (body.method === "eth_getBlockByNumber") return head(body.id, N_LAG, hashLag, NOW_S - 12n);
          return beyond(body, N_LAG, hashLag) ?? mock.fetchImpl(LH.RPC_URL, init);
        }
        return mock.fetchImpl(url, init);
      };
      await withLive({ chainId: 1, mock, fetchImpl }, async (live) => {
        rpc2Asked.length = 0; // startup profitToken proof is before execute()
        const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: N, blockHash: hashN }, plans: [eulerPlan(mock.signer.address, "already-liquidated-at-N")] }, nowMs: NOW });
        assert.equal(res.results.length, 0, JSON.stringify(res));
        assert.equal(res.planSkips.length, 1);
        // W69: checkLiquidation is asked at N's hash of every signer provider and used only when >= 2 agree: rpc1 (and
        // rpc3, its mirror) answer the error, the lagging rpc2 does not have block N: no provider confirms the leg
        assert.match(res.planSkips[0].reason, /^SCAN_STATE_UNCONFIRMED/);
        assert.equal(mock.state.relayLog.length, 0, "no bundle");
        assert.deepEqual(rpc2Asked.filter((m) => m === `eth_call:${EVC}` || m.startsWith("eth_estimateGas")), [], "the lagging rpc2 simulated nothing");
      });
    });
  }

  it("checkLiquidation is read at the scan block (pinned) and the plan carries minBlockNumber = scan block; no scan block -> NO_SCAN_BLOCK, nothing read", async () => {
    const reads = [];
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const args = {
      eulerPlans: [eulerPlan(signer.address, "e1")], routes: new Map([[VAULT, EULER_ROUTE]]), evc: EVC, chainId: 1, signerAddress: signer.address,
      liquidatorSubAccountId: 255, nowMs: NOW, nativeUsdMicro: 3_000_000_000n,
      ethCall: async (_cid, call, opts) => {
        reads.push(opts);
        return `0x${LH.word(1_000_000_000n)}${LH.word(1_100_000_000n)}`;
      },
    };
    const built = await LP.buildEulerEvcPlans({ ...args, scanBlock: 20_000_000n });
    assert.equal(built.plans.length, 1, JSON.stringify(built.skipped));
    assert.equal(built.plans[0].minBlockNumber, 20_000_000n);
    assert.deepEqual(reads, [{ blockTag: 20_000_000n, pinned: true }]);
    reads.length = 0;
    for (const scanBlock of [null, undefined, 0n, 20_000_000]) {
      const none = await LP.buildEulerEvcPlans({ ...args, scanBlock });
      assert.equal(none.plans.length, 0);
      assert.match(none.skipped[0].reason, /^NO_SCAN_BLOCK/);
    }
    assert.equal(reads.length, 0, "nothing read without a scan block");
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("5A via Morpho: the signer's endpoint was moved to a 1-block-lagging rpc2; the plan's scan block keeps the simulation on rpc1", () => {
  it("rpc1 blips once during telemetry; rpc2 (N - 1, fresh timestamp) is active; plan forecast at N: rpc1's head is used and its probe decides (before: BROADCAST on rpc2's N - 1)", async () => {
    const BASE = 8453;
    const N = 20_000_100n;
    const hashN = hashOf("33", N);
    const hashLag = hashOf("33", N - 1n);
    const mock = LH.createMockEvm({ chainId: BASE, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 500_000n, headNumber: N, onCall: v3Probe(30_000_000n) });
    let blip = false;
    const sim = { rpc1: 0, rpc2: 0 };
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const host = new URL(url).host;
      // the signer's simulation (from = the signer), not the session-open executor views
      const toExec = body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === EXECUTOR && Boolean(body.params?.[0]?.from);
      if (host === "rpc1.live.invalid") {
        if (blip) return { status: 503, ok: false, text: async () => "blip" };
        if (body.method === "eth_getBlockByNumber") return head(body.id, N, hashN, NOW_S, 10_000_000n);
        if (toExec) {
          sim.rpc1 += 1;
          return reply(body.id, { error: { code: 3, message: "execution reverted", data: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1n]) } });
        }
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      if (host === "rpc2.live.invalid") {
        if (body.method === "eth_getBlockByNumber") return head(body.id, N - 1n, hashLag, NOW_S - 2n, 10_000_000n, body.params?.[0]);
        if (toExec) sim.rpc2 += 1;
        return beyond(body, N - 1n, hashLag) ?? mock.fetchImpl(LH.RPC_URL, init);
      }
      return mock.fetchImpl(url, init);
    };
    await withLive({ chainId: BASE, mock, fetchImpl }, async (live) => {
      blip = true;
      await live.session.refreshTelemetry();
      blip = false;
      const res = await live.execute({ morpho: { plans: [morphoPlan("forecast-at-N", { forecast: { headBlock: N }, pricedAtBlockHash: hashN })] }, euler: { plans: [] }, nowMs: NOW });
      // rpc1's probe at N answers InsufficientProfit(0, ...): the profit is gone at N
      assert.equal(`${res.results[0].outcome}:${res.results[0].reason}`, "UNPROFITABLE:PROBED_PROFIT_BELOW_FLOOR: 0 < 1000", JSON.stringify(res.results[0]));
      assert.equal(sim.rpc2, 0, "rpc2 (one block behind the scan) simulated nothing");
      assert.equal(sim.rpc1, 1);
      assert.equal(mock.state.sequencerLog.length, 0);
    });
  });

  it("buildMorphoPreLiqPlans carries the forecast head block as minBlockNumber (absent forecast: no floor)", () => {
    const executorByChain = new Map([[BASE_ID, EXECUTOR]]);
    const routes = new Map([[MARKET, MORPHO_ROUTE]]);
    const withF = LP.buildMorphoPreLiqPlans({ morphoPlans: [morphoPlan("a", { forecast: { headBlock: 123n } })], routes, executorByChain, nativeUsdMicro: 3_000_000_000n, chainId: BASE_ID });
    assert.equal(withF.plans[0].minBlockNumber, 123n, JSON.stringify(withF.skipped));
    const without = LP.buildMorphoPreLiqPlans({ morphoPlans: [morphoPlan("b")], routes, executorByChain, nativeUsdMicro: 3_000_000_000n, chainId: BASE_ID });
    assert.equal("minBlockNumber" in without.plans[0], false);
  });
});

// ---------------------------------------------------------------------------------------------------------------
describe("5B/5C: one transient 503 on rpc1 + a 2 h stale rpc2 never sends to the Base sequencer", () => {
  const N_LIVE = 20_003_600n;
  const N_STALE = 20_000_000n;
  for (const [label, rpc1Ts] of [
    ["rpc1's head is current at the moment the plan runs", (clockMs) => BigInt(Math.floor(clockMs / 1000))],
    ["the reviewer's literal repro (rpc1's timestamp frozen at the blip)", () => NOW_S],
  ]) {
    it(`${label}: nothing sent (before: BROADCAST on 2-hour-old state)`, async () => {
      const hashLive = hashOf("11", N_LIVE);
      const hashStale = hashOf("22", N_STALE);
      const mock = LH.createMockEvm({ chainId: BASE_ID, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 500_000n, headNumber: N_LIVE, l1FeeUpperBoundWei: 10_000_000_000_000n, onCall: v3Probe(3_000_000n) });
      let blip = false;
      let clockMs = NOW;
      const fetchImpl = async (url, init) => {
        const body = JSON.parse(init.body);
        const host = new URL(url).host;
        if (host === "rpc1.live.invalid") {
          if (blip) return { status: 503, ok: false, text: async () => "momentary blip" };
          if (body.method === "eth_getBlockByNumber") return head(body.id, N_LIVE, hashLive, rpc1Ts(clockMs), 500_000_000n);
          if (body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === EXECUTOR && body.params?.[0]?.from) {
            return reply(body.id, { error: { code: 3, message: "execution reverted", data: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [0n, 1000n]) } });
          }
          return mock.fetchImpl(LH.RPC_URL, init);
        }
        if (host === "rpc2.live.invalid") {
          if (body.method === "eth_getBlockByNumber") return head(body.id, N_STALE, hashStale, BigInt(Math.floor(clockMs / 1000)) - 7_800n, 10_000_000n, body.params?.[0]);
          return beyond(body, N_STALE, hashStale) ?? mock.fetchImpl(LH.RPC_URL, init);
        }
        return mock.fetchImpl(url, init);
      };
      await withLive({ chainId: BASE_ID, mock, fetchImpl, now: () => clockMs }, async (live) => {
        blip = true;
        await live.session.refreshTelemetry();
        blip = false;
        clockMs += 600_000;
        const plan = morphoPlan("stale-2h-plan", { forecast: { headBlock: N_LIVE }, pricedAtBlockHash: hashLive });
        const res = await live.execute({ morpho: { plans: [plan] }, euler: { plans: [] }, nowMs: clockMs });
        // rpc1 current: its head is used (rpc2's is 2 h old) and its probe says the profit is gone; rpc1 frozen: no head passes
        const want = rpc1Ts(clockMs) === NOW_S ? /^STALE_HEAD:HEAD_TOO_OLD/ : /^UNPROFITABLE:PROBED_PROFIT_BELOW_FLOOR: 0 < /;
        assert.match(`${res.results[0].outcome}:${res.results[0].reason}`, want, JSON.stringify(res.results[0]));
        assert.equal(mock.state.sequencerLog.length, 0, "nothing sent to the Base sequencer");
        assert.equal(live.session.journal(BASE_ID).record(), null);
        // the same plan at the live head without forecast.headBlock: the head age alone refuses rpc2's head
        const res2 = await live.execute({ morpho: { plans: [morphoPlan("no-forecast", { pricedAtBlock: N_LIVE, pricedAtBlockHash: hashLive })] }, euler: { plans: [] }, nowMs: clockMs });
        assert.match(`${res2.results[0].outcome}:${res2.results[0].reason}`, want, JSON.stringify(res2.results[0]));
        assert.equal(mock.state.sequencerLog.length, 0);
      });
    });
  }
});

// ---------------------------------------------------------------------------------------------------------------
describe("5D: the OP Stack L1 fee read is pinned to the simulation block", () => {
  it("rpc1 rate-limits the fee oracle, rpc2 lags 20 blocks at a $0.03 fee: L1_FEE_UNAVAILABLE, nothing signed (before: BROADCAST, -$12 net MINED_SUCCESS)", async () => {
    const N = 20_000_100n;
    const hashN = hashOf("33", N);
    const L1_FEE_STALE_WEI = 10_000_000_000_000n;
    const mock = LH.createMockEvm({ chainId: BASE_ID, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 500_000n, headNumber: N, l1FeeUpperBoundWei: 5_000_000_000_000_000n, onCall: v3Probe(3_000_000n) });
    const oracleOn = { rpc1: 0, rpc2: 0 };
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const host = new URL(url).host;
      const toOracle = body.method === "eth_call" && String(body.params?.[0]?.to ?? "").toLowerCase() === LH.OP_GAS_PRICE_ORACLE;
      if (host === "rpc1.live.invalid") {
        if (body.method === "eth_getBlockByNumber") return head(body.id, N, hashN, NOW_S, 10_000_000n);
        if (toOracle) {
          oracleOn.rpc1 += 1;
          assert.deepEqual(body.params[1], { blockHash: hashN }, "the fee is read at the simulation block");
          return reply(body.id, { error: { code: -32005, message: "rate limit exceeded" } });
        }
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      if (host === "rpc2.live.invalid") {
        const lag = hashOf("33", N - 20n);
        if (body.method === "eth_getBlockByNumber") return head(body.id, N - 20n, lag, NOW_S - 40n, 10_000_000n, body.params?.[0]);
        if (toOracle) oracleOn.rpc2 += 1;
        const b = beyond(body, N - 20n, lag);
        if (b) return b;
        if (toOracle) {
          const isOp = String(body.params[0].data).startsWith(SG.functionSelector("getOperatorFee(uint256)"));
          return reply(body.id, { result: `0x${LH.word(isOp ? 0n : L1_FEE_STALE_WEI)}` });
        }
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      return mock.fetchImpl(url, init);
    };
    await withLive({ chainId: BASE_ID, mock, fetchImpl, extra: { [`HIDDEN_EDGES_MAX_TX_COST_ETH_${BASE_ID}`]: "0.02" } }, async (live) => {
      const res = await live.execute({ morpho: { plans: [morphoPlan("l1-spike-victim", { forecast: { headBlock: N }, pricedAtBlockHash: hashN })] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.results[0].outcome, "L1_FEE_UNAVAILABLE", JSON.stringify(res.results[0]));
      assert.equal(mock.state.sequencerLog.length, 0);
      assert.equal(oracleOn.rpc2, 0, "the lagging endpoint was never asked for the fee");
      assert.ok(oracleOn.rpc1 >= 1);
    });
  });

  it("healthy control: the same Base plan with a fee rpc1 answers is sent once, fee read at the head block", async () => {
    const N = 20_000_100n;
    const hashN = hashOf("33", N);
    const mock = LH.createMockEvm({ chainId: BASE_ID, executor: EXECUTOR, baseFeeWei: 10_000_000n, estimateGas: 500_000n, headNumber: N, l1FeeUpperBoundWei: 10_000_000_000n, onCall: v3Probe(12_000_000n) });
    const tags = [];
    const fetchImpl = async (url, init) => {
      const body = JSON.parse(init.body);
      const host = new URL(url).host;
      if (host === "rpc1.live.invalid" || host === "rpc2.live.invalid") {
        if (body.method === "eth_getBlockByNumber") return head(body.id, N, hashN, NOW_S, 10_000_000n);
        if (host === "rpc1.live.invalid" && body.method === "eth_call" && String(body.params?.[0]?.to ?? "").toLowerCase() === LH.OP_GAS_PRICE_ORACLE) tags.push(body.params[1]);
        return mock.fetchImpl(LH.RPC_URL, init);
      }
      return mock.fetchImpl(url, init);
    };
    await withLive({ chainId: BASE_ID, mock, fetchImpl }, async (live) => {
      const res = await live.execute({ morpho: { plans: [morphoPlan("healthy", { expectedNetUsdMicro: 7_500_000n, expectedGrossUsdMicro: 12_000_000n, forecast: { headBlock: N }, pricedAtBlockHash: hashN })] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.results[0].outcome, "BROADCAST", JSON.stringify(res.results[0]));
      assert.equal(mock.state.sequencerLog.length, 1);
      assert.deepEqual(tags, [{ blockHash: hashN }, { blockHash: hashN }]);
    });
  });
});
