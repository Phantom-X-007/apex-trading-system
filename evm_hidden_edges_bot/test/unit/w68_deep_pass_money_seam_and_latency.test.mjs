// W68 deep pass (Lane B) — regression tests for the money-path seam and the scan / pre-sign latency fixes:
//   1. rollup L1 data fee is read, deducted from the profit the signer judges, and refused when unaccounted;
//   2. a Morpho route must match the scan chain and the market's on-chain loan token and decimals;
//   3. a pre-liquidation is priced with the PreLiquidation contract's OWN oracle, not the market's;
//   4. Multicall3 chunks, Borrow-log discovery and Euler checkLiquidation reads run in bounded parallel, discovery
//      requests only new blocks, and the signer is called before the cycle's bookkeeping.
// Offline: mocked read-only RPC and the in-memory relay / sequencer harness. No network, no real key, no broadcast.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";

const WAD = 10n ** 18n;
const E6 = 10n ** 6n;
const NOW = 1_795_737_600_000;
const HEAD = 21_000_000n;
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const topicOf = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const MORPHO = addr(0xb10);
const MKT = `0x${"a1".repeat(32)}`;
const MKT2 = `0x${"b2".repeat(32)}`;
const PRELIQ = addr(0xa15);
const ORACLE = addr(0x0c1);
const PRE_ORACLE = addr(0x0c2);
const LOAN = addr(0x05dc);
const PRICE = 3_000n * 10n ** 24n; // WETH (18) -> USDC (6)
const HOT = addr(0x1001); // LTV 0.83 at 3000
const WARM = addr(0x1002); // LTV 0.77 at 3000, 0.8105 at 2850

/** Read-only in-memory Morpho chain (Multicall3 aggregate3 + Borrow eth_getLogs) that records what was asked. */
function mockChain({ head = HEAD, events = [], preOracle = ORACLE, prePrice = PRICE, loanDecimals = 6n, delayMs = 0, failLogs = false, failEthCallNo = 0 } = {}) {
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  const positions = new Map([[HOT, [10n * WAD, 24_900n * E6]], [WARM, [10n * WAD, 23_100n * E6]]]);
  const chain = {
    head, events, price: PRICE, prePrice, failLogs, methods: [], logWindows: [], oracleReads: [], inflight: 0, maxInflight: 0, ethCalls: 0,
    async call(method, params = []) {
      chain.methods.push(method);
      S.assertReadOnlyMethod(method);
      chain.inflight += 1;
      chain.maxInflight = Math.max(chain.maxInflight, chain.inflight);
      try {
        if (delayMs) await sleep(delayMs);
        if (method === "eth_chainId") return q(1n);
        if (method === "eth_getBlockByNumber") return { number: q(chain.head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
        if (method === "eth_gasPrice") return q(1_000_000_000n);
        if (method === "eth_getLogs") {
          const f = params[0];
          if (chain.failLogs) throw new S.RpcTransportError("socket hang up", { network: true });
          const from = BigInt(f.fromBlock);
          const to = BigInt(f.toBlock);
          chain.logWindows.push([f.topics[1], from, to]);
          return chain.events.filter((e) => e.marketId === f.topics[1] && e.block >= from && e.block <= to)
            .map((e) => ({ address: MORPHO, topics: [f.topics[0], e.marketId, topicOf(e.borrower), topicOf(addr(9))], blockNumber: q(e.block), data: "0x" }));
        }
        if (method === "eth_call") {
          chain.ethCalls += 1;
          if (chain.ethCalls === failEthCallNo) throw new S.RpcTransportError("socket hang up", { network: true });
          const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
          const rows = calls.map(([target, , cd]) => {
            const name = sel[cd.slice(0, 10)];
            const args = name ? S.abiDecode(W.ABI[name].inTypes, `0x${cd.slice(10)}`) : [];
            const out = (v) => [true, S.abiEncode(W.ABI[name].outTypes, v)];
            switch (name) {
              case "market": return out([10_000_000n * E6, 0n, 9_000_000n * E6, 9_000_000n * E6 * E6, BigInt(NOW / 1000), 0n]);
              case "idToMarketParams": return out([LOAN, addr(0xe7), ORACLE, addr(0x1e1), 860n * 10n ** 15n]);
              case "preLiquidationParams": return out([800n * 10n ** 15n, 500n * 10n ** 15n, WAD, 1_010n * 10n ** 15n, 1_050n * 10n ** 15n, preOracle]);
              case "position": {
                const [c, d] = positions.get(args[1]) ?? [10n * WAD, 15_000n * E6];
                return out([0n, d * E6, c]);
              }
              case "isAuthorized": return out([true]);
              case "rateAtTarget": return out([(40n * 10n ** 15n) / W.SECONDS_PER_YEAR]);
              case "oraclePrice":
                chain.oracleReads.push(target);
                return target === ORACLE ? out([chain.price]) : target === PRE_ORACLE ? out([chain.prePrice]) : [false, "0x"];
              case "decimals": return out([loanDecimals]);
              default: return [false, "0x"];
            }
          });
          return S.abiEncode(S.FN_AGGREGATE3.outTypes, [rows]);
        }
        throw new Error(`unexpected ${method}`);
      } finally {
        chain.inflight -= 1;
      }
    },
  };
  return chain;
}
const cfgFor = (extra = {}) => W.morphoConfigFromEnv({
  MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000", MORPHO_DISCOVERY_BLOCKS: "0", ...extra,
});
const target = (borrower, marketId = MKT) => ({ marketId, borrower, preLiquidation: PRELIQ, loanPriceUsd: "1" });
const scan = (cfg, chain, targets, opts = {}) => W.scanMorpho({ cfg, rpc: chain, nowMs: NOW, readFile: () => ({ targets }), ...opts });

// =================================================================================================================
describe("W68 P1: a pre-liquidation is priced with the PreLiquidation contract's own oracle", () => {
  it("reads preLiquidationParams' oracle (not the market's) and finds the position the contract will pre-liquidate", async () => {
    // market oracle 3000; the PreLiquidation oracle reads 5% lower. At 3000 WARM sits at LTV 0.77 (safe); the contract
    // itself prices it at 2850 -> LTV 0.8105 > preLltv 0.80, pre-liquidatable now.
    const chain = mockChain({ preOracle: PRE_ORACLE, prePrice: (PRICE * 95n) / 100n });
    const out = await scan(cfgFor(), chain, [target(WARM)]);
    assert.deepEqual([...new Set(chain.oracleReads)], [PRE_ORACLE], "only the pre-liquidation oracle is read");
    const r = out.results[0];
    assert.equal(r.zone, W.ZONE_PRELIQ);
    assert.equal(r.executable, true, r.skipReason);
    assert.equal(r.ltvNowWad, (23_100n * E6 * WAD) / ((10n * WAD * ((PRICE * 95n) / 100n)) / 10n ** 36n) + 1n, "wDivUp at the contract's price");
    // the calldata's seizedAssets is sized at the contract's price too
    const [, seized] = S.abiDecode(["address", "uint256", "uint256", "bytes"], `0x${out.plans[0].calldata.slice(10)}`);
    assert.equal(seized, (r.economics.seizedLoanAssets * 10n ** 36n) / ((PRICE * 95n) / 100n));
  });

  it("an unreadable pre-liquidation oracle fails the borrower closed (READ_FAILED), never the market price instead", async () => {
    const out = await scan(cfgFor(), mockChain({ preOracle: addr(0xdead) }), [target(HOT)]);
    assert.equal(out.results.length, 0);
    assert.equal(out.summary.skipped, 1);
  });

  it("tier deferral watches the pricing oracle: a drop on the pre-liquidation oracle cancels WARM / COLD deferral", async () => {
    const chain = mockChain({ preOracle: PRE_ORACLE, events: [{ marketId: MKT, borrower: addr(0x2001), block: HEAD - 5n }] });
    const cfg = cfgFor({ MORPHO_DISCOVERY_BLOCKS: "100" });
    const state = W.createMorphoScanState();
    await scan(cfg, chain, [target(HOT)], { cycle: 1, morphoState: state });
    assert.equal(state.marketOracles.get(MKT), PRE_ORACLE);
    assert.equal(state.lastOraclePrice.get(MKT), PRICE);
    const calm = await scan(cfg, chain, [target(HOT)], { cycle: 3, morphoState: state });
    assert.equal(calm.summary.tierDeferred, 1, "the discovered COLD borrower waits for its cadence");
    chain.prePrice = PRICE - 1n; // the market oracle did not move
    const drop = await scan(cfg, chain, [target(HOT)], { cycle: 5, morphoState: state });
    assert.equal(drop.summary.tierDeferred, 0);
    assert.equal(drop.summary.oracleInvalidated, 1);
  });
});

// =================================================================================================================
describe("W68 P1: a Morpho route must match the scan chain and the market's on-chain loan token and decimals", () => {
  const EXECUTOR = addr(0xe5e5);
  const route = (over = {}) => ({
    chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
    unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0xe7), tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }], ...over,
  });
  // the READY plan exactly as the scanner emits it, with optional fields dropped (strip) or replaced (over)
  const build = async (r, { chainId = 1, strip = [], over = {} } = {}) => {
    const out = await scan(cfgFor(), mockChain(), [target(HOT)]);
    assert.equal(out.plans[0].wouldExecute, true);
    const plans = out.plans.map((p) => ({ ...Object.fromEntries(Object.entries(p).filter(([k]) => !strip.includes(k))), ...over }));
    return LP.buildMorphoPreLiqPlans({ morphoPlans: plans, routes: new Map([[MKT, r]]), executorByChain: new Map([[1, EXECUTOR], [8453, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n, chainId });
  };
  const reasons = (res) => res.skipped.map((s) => s.reason.split(":")[0]);

  it("the scan plan carries the loan token and decimals read on-chain, and a matching route binds", async () => {
    const out = await scan(cfgFor(), mockChain(), [target(HOT)]);
    assert.equal(out.plans[0].loanToken, LOAN);
    assert.equal(out.plans[0].loanDecimals, 6);
    const ok = await build(route());
    assert.equal(ok.plans.length, 1);
    assert.deepEqual(ok.skipped, []);
  });

  it("a route for another chain is refused (before: a chain-1 plan was sent on the route's chain)", async () => {
    assert.deepEqual(reasons(await build(route({ chainId: 8453 }))), ["ROUTE_CHAIN_MISMATCH"]);
    assert.deepEqual(reasons(await build(route(), { chainId: null })), ["ROUTE_CHAIN_MISMATCH"], "an unknown scan chain fails closed");
    assert.equal((await build(route({ chainId: 8453 }), { chainId: 8453 })).plans.length, 1);
  });

  it("a route naming another loan token, or a plan that lost its loan token, is refused", async () => {
    assert.deepEqual(reasons(await build(route({ loanToken: addr(0xbad) }))), ["LOAN_TOKEN_MISMATCH"]);
    assert.deepEqual(reasons(await build(route(), { strip: ["loanToken"] })), ["LOAN_TOKEN_MISMATCH"]);
    assert.equal((await build(route({ loanToken: LOAN.replace("5dc", "5DC") }))).plans.length, 1, "address case never matters");
  });

  it("route decimals that differ from the token's on-chain decimals are refused (a 10^12x profit misvaluation)", async () => {
    // an 18-decimal loan token with a route that says 6: 0.0001 token (1e14 raw) would be valued at $100,000,000
    const bad = await build(route({ profitTokenDecimals: 6 }), { over: { loanDecimals: 18 } });
    assert.deepEqual(reasons(bad), ["LOAN_DECIMALS_MISMATCH"]);
    assert.equal(bad.plans.length, 0);
    assert.deepEqual(reasons(await build(route({ profitTokenDecimals: "18" }))), ["LOAN_DECIMALS_MISMATCH"], "understated is refused too");
    assert.deepEqual(reasons(await build(route(), { strip: ["loanDecimals"] })), ["LOAN_DECIMALS_MISMATCH"]);
    const good = await build(route({ profitTokenDecimals: "18" }), { over: { loanDecimals: 18 } });
    assert.equal(good.plans[0].v3.profitToWei(10n ** 18n), 10n ** 18n / 3_000n, "1 token at $1 with ETH at $3000");
  });
});

// =================================================================================================================
describe("W68 P0: rollup L1 data fee is accounted before a plan reaches the signer", () => {
  const GPO = LP.OP_STACK_GAS_PRICE_ORACLE;
  const plan = (over = {}) => ({ id: "p1", chainId: 8453, kind: "EOA", to: addr(0xec0), data: "0x12345678", value: 0n, expectedProfitWei: 10n ** 16n, ...over });
  const feeCall = (fee, log = []) => async (cid, call) => {
    log.push({ cid, to: call.to, data: call.data });
    return `0x${w64(fee)}`;
  };

  it("config: known L1s need nothing, OP-Stack chains read live by default, any other chain refuses the start", () => {
    const src = LP.loadL1DataFeeSources({}, [1, 999, 10, 8453]);
    assert.deepEqual([1, 999, 10, 8453].map((c) => src.get(c).mode), ["none", "none", "opstack", "opstack"]);
    assert.throws(() => LP.loadL1DataFeeSources({}, [42161]), /L1_DATA_FEE_UNACCOUNTED.*HIDDEN_EDGES_L1_DATA_FEE_WEI_42161/);
    assert.equal(LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_42161: "included" }, [42161]).get(42161).mode, "included");
    assert.deepEqual(LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_324: "5000" }, [324]).get(324), { mode: "static", wei: 5_000n });
    assert.equal(LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_130: "opstack" }, [130]).get(130).mode, "opstack");
    // a fee is never zeroed: "0", a negative, junk, or "included" on an OP-Stack chain are all refused
    for (const bad of ["0", "-1", "1e9", "none", " 0 "]) assert.throws(() => LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_42161: bad }, [42161]), /L1_DATA_FEE_CONFIG_INVALID/, bad);
    assert.throws(() => LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_8453: "included" }, [8453]), /L1_DATA_FEE_CONFIG_INVALID/);
    assert.deepEqual(LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_8453: "7" }, [8453]).get(8453), { mode: "opstack", wei: 7n }, "a bound on an OP-Stack chain is only a floor");
  });

  it("reduction: the fee (x1.25) leaves expectedProfitWei and the V3 probed-profit conversion; L1 chains are untouched", async () => {
    const sources = LP.loadL1DataFeeSources({}, [1, 8453]);
    const log = [];
    const v3 = { encode: () => "0x", floor: 1n, profitToWei: (raw) => raw * 10n };
    const l1 = plan({ id: "eth", chainId: 1 });
    const { plans, skipped } = await LP.applyL1DataFee([plan({ v3 }), l1], { sources, ethCall: feeCall(4n * 10n ** 14n, log) });
    assert.deepEqual(skipped, []);
    assert.equal(plans[0].l1DataFeeWei, 5n * 10n ** 14n);
    assert.equal(plans[0].expectedProfitWei, 10n ** 16n - 5n * 10n ** 14n);
    assert.equal(plans[0].v3.profitToWei(10n ** 15n), 10n ** 16n - 5n * 10n ** 14n);
    assert.equal(plans[0].v3.profitToWei(1n), 0n, "a probe worth less than the fee is worth 0 (the signer refuses it)");
    assert.equal(plans[0].v3.floor, 1n);
    assert.equal(plans[1], l1, "chain 1 passes through unchanged");
    assert.equal(log.length, 1);
    assert.equal(log[0].to, GPO);
    assert.equal(log[0].data.slice(0, 10), E.encodeFunctionCall("getL1Fee(bytes)", ["0x"]).slice(0, 10));
    assert.ok(log[0].data.includes("12345678"), "the fee is asked for the plan's own calldata");
  });

  it("rejection: unaccounted chain, zero / unreadable fee, fee above the cost cap, fee that eats the profit", async () => {
    const sources = LP.loadL1DataFeeSources({ HIDDEN_EDGES_L1_DATA_FEE_WEI_324: "20000000000000000" }, [8453, 324]);
    const run = async (p, ethCall, extra = {}) => (await LP.applyL1DataFee([p], { sources, ethCall, ...extra }));
    const why = (res) => res.skipped.map((s) => s.reason.split(":")[0]);
    assert.deepEqual(why(await run(plan({ chainId: 42161 }), feeCall(1n))), ["L2_L1_DATA_FEE_UNACCOUNTED"]);
    assert.deepEqual(why(await run(plan(), feeCall(0n))), ["L1_DATA_FEE_UNREADABLE"], "a zero fee is never believed");
    assert.deepEqual(why(await run(plan(), async () => { throw new Error("rpc down"); })), ["L1_DATA_FEE_UNREADABLE"]);
    assert.deepEqual(why(await run(plan(), async () => "0x")), ["L1_DATA_FEE_UNREADABLE"]);
    assert.deepEqual(why(await run(plan(), feeCall(10n ** 15n), { maxTxCostWei: () => 10n ** 15n })), ["L1_DATA_FEE_ABOVE_TX_COST_CAP"]);
    assert.deepEqual(why(await run(plan(), feeCall(8n * 10n ** 15n))), ["L1_DATA_FEE_UNPROFITABLE"]);
    assert.deepEqual(why(await run(plan({ chainId: 324 }), feeCall(1n))), ["L1_DATA_FEE_UNPROFITABLE"], "a static bound is used as is");
    for (const res of [await run(plan(), feeCall(0n)), await run(plan({ chainId: 42161 }), feeCall(1n))]) assert.equal(res.plans.length, 0);
  });

  // ---- armed end to end on Base: sample scanner -> live session -> sequencer --------------------------------------
  const EXECUTOR = addr(0xe5e5);
  const SAMPLE_MARKET = `0x${"ab".repeat(32)}`;
  const baseRoute = {
    chainId: 8453, loanToken: addr(0x10), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
    unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: addr(0x10), fee: 500, recipient: "$EXECUTOR" }],
  };
  async function armedBaseCycle({ l1FeeWei, probed = 50_000_000n }) {
    const dir = tempDir();
    let gpoReads = 0;
    const onCall = ({ to, data }) => {
      if (to === GPO) {
        gpoReads += 1;
        return { result: `0x${w64(l1FeeWei)}` };
      }
      if (to !== EXECUTOR) return null;
      const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
      return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
    };
    const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, onCall, baseFeeWei: 10_000_000n });
    try {
      const keyFile = writeKeyFile(dir);
      const env = {
        ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 8453, executor: EXECUTOR, extra: { HIDDEN_EDGES_SUBMIT_MODE_8453: "sequencer", HIDDEN_EDGES_SEQUENCER_URLS_8453: SEQUENCER_URL } }),
        HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [SAMPLE_MARKET]: baseRoute }), HIDDEN_EDGES_NATIVE_USD: "3000", MORPHO_CHAIN_ID: "8453", EULER_ENABLED: "0",
      };
      delete env.HIDDEN_EDGES_RELAYS_8453;
      const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
      assert.equal(arming.armed, true);
      const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
      const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const live = await R.openHiddenEdgesLive({ env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW });
      const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: () => {}, live });
      live.close();
      return { doc, mock, gpoReads };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("armed on Base: the fee is read once per plan and the signed plan's gated profit is net of it", async () => {
    const fee = 4n * 10n ** 14n; // 0.0004 ETH, x1.25 = 0.0005 ETH ($1.50)
    const { doc, mock, gpoReads } = await armedBaseCycle({ l1FeeWei: fee });
    assert.equal(gpoReads, 1);
    assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution));
    assert.equal(mock.state.sequencerLog.length, 1);
    const probe = doc.liveExecution.results[0].probe;
    // probed 50 USDC, minProfit 45 USDC = 0.015 ETH at $3000, less the padded L1 data fee
    assert.equal(probe.minProfit, "45000000");
    assert.equal(BigInt(probe.minProfitWei), 15n * 10n ** 15n - 5n * 10n ** 14n);
  });

  it("armed on Base: a fee larger than the probed profit is never signed (before: broadcast with the fee ignored)", async () => {
    // probed $50 on-chain profit, L1 data fee 0.02 ETH ($60, $75 padded): a guaranteed loss the old path sent
    const { doc, mock, gpoReads } = await armedBaseCycle({ l1FeeWei: 2n * 10n ** 16n });
    assert.equal(gpoReads, 1);
    assert.equal(doc.liveExecution.broadcast, 0);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.match(JSON.stringify(doc.liveExecution), /L1_DATA_FEE_(UNPROFITABLE|ABOVE_TX_COST_CAP)|NET_BELOW_MIN/);
  });

  it("armed on a rollup with no declared L1 data fee source: the start is refused (exit 2) before the key is read", async () => {
    const dir = tempDir();
    try {
      let fetched = 0;
      const keyFile = path.join(dir, "missing.key"); // never read: the refusal comes first
      const env = {
        ...armedEnv("HIDDEN_EDGES", { keyFile, chainId: 42161, extra: { HIDDEN_EDGES_SUBMIT_MODE_42161: "sequencer", HIDDEN_EDGES_SEQUENCER_URLS_42161: SEQUENCER_URL } }),
        HIDDEN_EDGES_STATE_DIR: path.join(dir, "state"), MORPHO_CHAIN_ID: "42161", EULER_CHAIN_ID: "42161",
      };
      delete env.HIDDEN_EDGES_RELAYS_42161;
      let text = "";
      const code = await R.main(["--once"], { env, stdout: { write: (s) => { text += s; } }, loadDotenv: false, fetchImpl: async () => { fetched += 1; throw new Error("no I/O expected"); } });
      assert.equal(code, 2, text);
      assert.match(text, /LIVE_ARMED_REFUSED: live preflight failed \(L1_DATA_FEE_UNACCOUNTED.*HIDDEN_EDGES_L1_DATA_FEE_WEI_42161/);
      assert.equal(fetched, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// =================================================================================================================
describe("W68 latency: bounded-parallel reads, delta discovery, sign before bookkeeping", () => {
  it("multicall3 runs its chunks at most 8 at a time, keeps input order, and one failed chunk fails the whole read", async () => {
    const targets = Array.from({ length: 1_300 }, (_, i) => target(addr(0x10000 + i)));
    const chain = mockChain({ delayMs: 2 });
    const out = await scan(cfgFor(), chain, targets);
    assert.equal(out.summary.evaluated, 1_300);
    assert.deepEqual(out.results.map((r) => r.borrower), targets.map((t) => t.borrower), "results stay in target order");
    assert.ok(chain.methods.filter((m) => m === "eth_call").length >= 19, "2,603 calls in chunks of 150");
    assert.equal(chain.maxInflight, 8, "8 chunks in flight (before: 1, one round trip after another)");
    const broken = mockChain({ delayMs: 2, failEthCallNo: 3 });
    const failed = await scan(cfgFor(), broken, targets);
    assert.equal(failed.status, "ERROR");
    assert.equal(failed.plans.length, 0, "a partial read never yields a plan");
    assert.ok(broken.ethCalls <= 3 + 8, `no new chunk starts after a failure (${broken.ethCalls} calls)`);
    await assert.rejects(S.mapLimit([1], 0, async () => 1), /INVALID_INPUT/);
  });

  it("Borrow discovery asks only for new blocks after the first window, and returns the same borrowers as a full rescan", async () => {
    const WINDOW = 7_200n;
    const a = addr(0x3001); // seen at the very start of the window: ages out as the head moves
    const b = addr(0x3002);
    const c = addr(0x3003); // borrows later, in a block the first scan had not seen
    const events = [
      { marketId: MKT, borrower: a, block: HEAD - WINDOW + 1n }, { marketId: MKT, borrower: b, block: HEAD - 10n },
      { marketId: MKT2, borrower: b, block: HEAD - 3n }, { marketId: MKT, borrower: c, block: HEAD + 2n },
    ];
    const cfg = cfgFor({ MORPHO_DISCOVERY_BLOCKS: "" });
    assert.equal(cfg.discoveryBlocks, 7_200);
    const statics = [target(HOT), target(HOT, MKT2)];
    const chain = mockChain({ events, delayMs: 2 });
    const state = W.createMorphoScanState();
    const discovered = (out) => new Set(out.results.map((r) => `${r.marketId}:${r.borrower}`));
    const blocksAsked = (ch) => ch.logWindows.reduce((n, [, from, to]) => n + (to - from + 1n), 0n);
    for (const [cycle, head] of [[1, HEAD], [2, HEAD + 1n], [3, HEAD + 2n], [4, HEAD + 3n]]) {
      chain.head = head;
      chain.logWindows.length = 0;
      chain.maxInflight = 0;
      // cycle 8 is due for every tier (cadence 1,2,8), so the WARM / COLD cadence hides no discovered borrower here
      const delta = await scan(cfg, chain, statics, { cycle: 8, morphoState: state });
      const fullChain = mockChain({ events, head });
      const full = await scan(cfg, fullChain, statics); // no runner state: the old full-window rescan
      assert.deepEqual(discovered(delta), discovered(full), `cycle ${cycle}: same borrowers as a full rescan`);
      assert.equal(blocksAsked(fullChain), 2n * WINDOW);
      if (cycle === 1) {
        assert.equal(blocksAsked(chain), 2n * WINDOW, "the first cycle reads the whole window");
        assert.equal(chain.maxInflight, 2, "both markets' logs are read together (before: one after another)");
      } else {
        assert.equal(blocksAsked(chain), 2n * 65n, "then 1 new block + a 64-block overlap per market (before: 14,400 every cycle)");
      }
    }
    const last = [...state.discovery.get(MKT).at.keys()].sort();
    assert.deepEqual(last, [b, c], "a aged out of the window, c was picked up from the delta");

    // a failed delta read keeps the borrowers already discovered and is reported, never silently dropped
    chain.head = HEAD + 4n;
    chain.failLogs = true;
    const degraded = await scan(cfg, chain, statics, { cycle: 8, morphoState: state });
    assert.equal(degraded.summary.discoveryErrors.length, 2);
    assert.ok(discovered(degraded).has(`${MKT}:${c}`));
    // a head a few blocks behind the last scan (lagging endpoint) re-reads its own tail and loses no borrower
    chain.failLogs = false;
    chain.head = HEAD + 1n;
    chain.logWindows.length = 0;
    const lagging = await scan(cfg, chain, statics, { cycle: 8, morphoState: state });
    assert.equal(blocksAsked(chain), 2n * 64n);
    assert.ok(discovered(lagging).has(`${MKT}:${c}`) && discovered(lagging).has(`${MKT}:${b}`));
    assert.equal(state.discovery.get(MKT).to, HEAD + 3n, "the scanned-to mark never moves backwards");
    // a head far behind the last scan (deep reorg, wrong endpoint) falls back to the full bounded window
    chain.head = HEAD - 500n;
    chain.logWindows.length = 0;
    await scan(cfg, chain, statics, { cycle: 8, morphoState: state });
    assert.equal(blocksAsked(chain), 2n * WINDOW);
  });

  it("Euler checkLiquidation reads for every leg of every plan are in flight together; order and isolation are kept", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const liquidator = LP.evcSubAccount(signer.address, 255);
    const vault = addr(0xee);
    const cols = [addr(0xa1), addr(0xa2)];
    const route = { chainId: 1, minYieldBps: 9_950, collaterals: cols, items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }] };
    const eulerPlans = [1, 2, 3].map((i) => ({
      kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: `e${i}`, vault, violator: addr(0x70 + i), liquidatorSubAccount: liquidator,
      expectedNetUsdMicro: 60_000_000n, steps: cols.map((collateral) => ({ op: "Vault.liquidate", collateral })),
    }));
    let inflight = 0;
    let maxInflight = 0;
    const ethCall = async (_cid, { data }) => {
      inflight += 1;
      maxInflight = Math.max(maxInflight, inflight);
      await sleep(5);
      inflight -= 1;
      const [, violator] = E.abiDecode(["address", "address", "address"], `0x${data.slice(10)}`);
      return violator === addr(0x72) ? `0x${w64(0n)}${w64(0n)}` : `0x${w64(1_000n)}${w64(10_000n)}`; // plan e2: nothing to liquidate
    };
    const { plans, skipped } = await LP.buildEulerEvcPlans({ eulerPlans, routes: new Map([[vault, route]]), evc: addr(0xec0), chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255, ethCall, nowMs: NOW, nativeUsdMicro: 3_000_000_000n });
    assert.equal(maxInflight, 6, "3 plans x 2 collaterals in one round trip (before: 6 sequential round trips)");
    assert.deepEqual(plans.map((p) => p.id), ["euler_evc:e1", "euler_evc:e3"]);
    assert.deepEqual(skipped.map((s) => [s.id, s.reason.split(":")[0]]), [["euler_evc:e2", "NOT_LIQUIDATABLE"]]);
  });

  it("armed: the signer gets the plans before any alert is written to events.jsonl", async () => {
    const dir = tempDir();
    try {
      const cfg = R.buildConfig({}, { stateDir: path.join(dir, "s") });
      const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
      const eventsFile = path.join(cfg.stateDir, "events.jsonl");
      let alertsAtExecute = null;
      let morphoPlans = 0;
      const live = {
        execute: async ({ morpho }) => {
          alertsAtExecute = fs.existsSync(eventsFile) ? fs.readFileSync(eventsFile, "utf8").split("\n").filter((l) => l.includes('"ALERT"')).length : 0;
          morphoPlans = morpho.plans.length;
          return { planned: 0, broadcast: 0, results: [] };
        },
        statusFields: () => ({}),
      };
      const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: () => {}, live });
      assert.ok(morphoPlans > 0);
      assert.equal(alertsAtExecute, 0, "no alert bookkeeping ran ahead of the signer");
      assert.ok(doc.alerts > 0, "the alerts are still written, after it");
      assert.ok(fs.readFileSync(eventsFile, "utf8").includes('"ALERT"'));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
