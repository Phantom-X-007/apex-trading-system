// W68 rollup unlock (Lane B): armed execution on every chain the shared signer has an L1 fee model for.
//
// PR #738 limited armed execution to [1, 999, 43114, 11155111] because the shared signer could not charge a rollup's
// L1 data fee. keepers_evm/evm_live_signer.mjs (PR #742) now does (l1FeeModelOf: OP Stack via GasPriceOracle, Arbitrum
// inside gas, L1 none). This bot now derives its armable set from that function and never charges the fee itself.
// Everything runs offline: the signer in-process against the in-memory EVM / sequencer of keepers_evm's live harness.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";
import { signerQuorumEnforced } from "./armed_morpho_fixture.mjs";

const NOW = 1_795_737_600_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const addr = (i) => `0x${BigInt(i).toString(16).padStart(40, "0")}`;
const EXECUTOR = addr(0xe5e5);
const MARKET = `0x${"ab".repeat(32)}`;
const USDC = addr(0x10);
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const ETH_USD = 3_000_000_000n;
const OP_WETH = "0x4200000000000000000000000000000000000006"; // WRAPPED_NATIVE_BY_CHAIN[8453] / [10]
const ETH_WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"; // WRAPPED_NATIVE_BY_CHAIN[1]
const BASE = 8453;
const ARBITRUM = 42161;

const unwindTo = (token) => [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: token, fee: 500, recipient: "$EXECUTOR" }];
const morphoRoute = (chainId, over = {}) => ({ chainId, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", unwind: unwindTo(USDC), ...over });
const eulerRoute = (chainId) => ({
  chainId, minYieldBps: 9_950, collaterals: [COLL], profitToken: "0x0000000000000000000000000000000000000010", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }],
});
const readyMorpho = (over = {}) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "m1", marketId: MARKET, borrower: addr(0x1), target: addr(0xcc),
  calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]), expectedNetUsdMicro: 50_000_000n, loanToken: USDC, loanDecimals: 6,
  pricedAtBlock: 20_000_000n, pricedAtBlockHash: headHashOf(20_000_000n), ...over,
});
const readyEuler = (liquidator) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: VAULT, violator: addr(0x77), liquidatorSubAccount: liquidator,
  expectedNetUsdMicro: 80_000_000n, steps: [{ op: "Vault.liquidate", collateral: COLL }], pricedAtBlockHash: headHashOf(20_000_000n),
});
const codes = (skipped) => skipped.map((s) => s.reason.split(":")[0]);
/** The executor as the signer's profit probe sees it: InsufficientProfit(actual, asked) until minProfit <= actual. */
const v3Probe = (probed) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
};
const checkLiquidationOk = ({ to }) => (to === VAULT ? { result: `0x${w64(1_000n)}${w64(10_000n)}` } : null);
/**
 * How many signer endpoints read the OP Stack fee. Before keepers_evm #827 the signer reads it once (failover); with
 * #827's quorum enforced, every provider that confirmed the simulation is asked (both RPC_URL and RPC_URL_B here) and
 * the answers must match exactly. Branching on the signer keeps these tests true before and after #827 lands.
 */
const FEE_READERS = (await signerQuorumEnforced()) ? 2 : 1;
const feeReadCounts = (mock) => mock.state.l1FeeLog.reduce((m, e) => ({ ...m, [e.fn]: (m[e.fn] ?? 0) + 1 }), {});

/** An armed session on one rollup (sequencer submit) against the in-memory EVM; `run` gets the live session and the mock. */
async function withArmed({ chainId, morpho = null, euler = null, env: extra = {}, onCall = () => null, l1FeeUpperBoundWei = 1n }, run) {
  const dir = tempDir();
  const calls = [];
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: 10_000_000n, l1FeeUpperBoundWei, onCall: (c) => (calls.push(c.to), onCall(c)) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId, executor: EXECUTOR, extra: { [`HIDDEN_EDGES_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}`, [`HIDDEN_EDGES_SUBMIT_MODE_${chainId}`]: "sequencer", [`HIDDEN_EDGES_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL } }),
      HIDDEN_EDGES_NATIVE_USD: "3000", [`HIDDEN_EDGES_NATIVE_USD_${chainId}`]: "3000", MORPHO_CHAIN_ID: String(chainId), EULER_CHAIN_ID: String(chainId), EULER_ENABLED: euler ? "1" : "0", MORPHO_BLOCK_TIME_MS: "2000",
      ...(morpho ? { HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morpho }) } : {}),
      ...(euler ? { HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: euler }), EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address } : {}),
      ...extra,
    };
    delete env[`HIDDEN_EDGES_RELAYS_${chainId}`];
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true, JSON.stringify(arming.problems));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    calls.length = 0;
    mock.state.l1FeeLog.length = 0;
    try {
      return await run({ live, mock, calls, liquidator: LP.evcSubAccount(mock.signer.address, 255) });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =================================================================================================================
describe("W68 rollup unlock: the armable set is the shared signer's own l1FeeModelOf", () => {
  it("every armable id is one l1FeeModelOf supports, and every id it supports is armable (no copied table)", () => {
    const ids = [...Array.from({ length: 70_000 }, (_, i) => i), 81457, 84532, 534352, 560048, 11155111, 11155420, 777_777];
    let armable = 0;
    for (const cid of ids) {
      const model = SG.l1FeeModelOf(cid);
      assert.equal(LP.isArmedExecutionChain(cid), model !== null && cid > 0, String(cid));
      assert.equal(LP.armedChainRefusal(cid) === null, model !== null && cid > 0, String(cid));
      if (model !== null) armable += 1;
    }
    assert.ok(armable >= 11, "Ethereum, HyperEVM, Avalanche, Sepolia, Arbitrum, OP, Base, Unichain, World Chain and both OP testnets");
    for (const cid of [BASE, 10, ARBITRUM, 130, 480]) assert.equal(LP.armedChainRefusal(cid), null, String(cid));
  });

  it("chain ids stay strict: only a plain safe integer can pass", () => {
    for (const cid of ["8453", 8453n, [8453], 8453.5, NaN, Infinity, true, null, undefined, 0, -1, new Number(8453), { valueOf: () => 8453 }]) {
      assert.equal(LP.isArmedExecutionChain(cid), false, String(cid));
      assert.match(LP.armedChainRefusal(cid), /^L2_L1_DATA_FEE_UNACCOUNTED: the chain id is not a validated integer/, String(cid));
    }
  });

  it("the bot carries no L1 data fee logic of its own (the signer charges it once)", () => {
    for (const f of ["hidden_edges_live_plans.mjs", "hidden_edges_runner.mjs", "morpho_preliq_watcher.mjs", "euler_evc_scanner.mjs"]) {
      const src = fs.readFileSync(new URL(`../../${f}`, import.meta.url), "utf8");
      assert.doesNotMatch(src, /getL1FeeUpperBound|getOperatorFee|GasPriceOracle|0x420000000000000000000000000000000000000f/i, f);
    }
  });
});

// =================================================================================================================
describe("W68 rollup unlock: healthy rollup plans reach the signer once and broadcast; the signer charges the L1 fee", () => {
  it("Base (8453) Morpho: one plan to the signer, one OP fee read, one sequencer send, the fee carried in the result", async () => {
    const l1 = 20_000_000_000n; // 2e10 wei upper bound
    await withArmed({ chainId: BASE, morpho: morphoRoute(BASE), onCall: v3Probe(80_000_000n), l1FeeUpperBoundWei: l1 }, async ({ live, mock, calls }) => {
      assert.deepEqual(live.scanOnlyChains, []);
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.planned, 1, "the plan reached the signer once");
      assert.equal(res.results.length, 1);
      assert.equal(res.broadcast, 1, JSON.stringify(res.results));
      assert.deepEqual(res.planSkips, []);
      assert.ok(calls.includes(EXECUTOR), "the signer probed the executor");
      // one read of each oracle view per fee reader (both views, in parallel, of every confirming provider under #827)
      assert.deepEqual(feeReadCounts(mock), { l1FeeUpperBound: FEE_READERS, operatorFee: FEE_READERS }, "the fee was read once per fee reader");
      assert.equal(res.results[0].l1FeeWei, ((l1 * 1_125n + 999n) / 1_000n).toString(), "the signer charged the fee over its one-block window");
      assert.equal(mock.state.sequencerLog.length, 1);
      assert.equal(String(mock.state.sequencerLog[0].tx.to).toLowerCase(), EXECUTOR);
      assert.equal(mock.state.sequencerLog[0].tx.chainId, BigInt(BASE));
    });
  });

  it("Base (8453) Morpho: the same plan is refused by the signer when the L1 fee eats the profit (nothing sent)", async () => {
    // $20 of probed profit = 6.67e15 wei at $3000; a 6e15 wei L1 fee bound leaves less than the minimum net profit
    await withArmed({ chainId: BASE, morpho: morphoRoute(BASE), onCall: v3Probe(20_000_000n), l1FeeUpperBoundWei: 6_000_000_000_000_000n }, async ({ live, mock }) => {
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.planned, 1, "the bot forwarded it: the signer, not the bot, decides on the fee");
      assert.equal(res.broadcast, 0);
      assert.equal(res.results[0].outcome, "UNPROFITABLE", JSON.stringify(res.results));
      assert.match(res.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(feeReadCounts(mock).l1FeeUpperBound, FEE_READERS);
      assert.equal(mock.state.sequencerLog.length, 0);
    });
    // the control: the same probe with a small fee broadcasts
    await withArmed({ chainId: BASE, morpho: morphoRoute(BASE), onCall: v3Probe(20_000_000n), l1FeeUpperBoundWei: 1_000_000_000n }, async ({ live, mock }) => {
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.results));
      assert.equal(mock.state.sequencerLog.length, 1);
    });
  });

  it("Arbitrum (42161) Euler: refused before any read (W68 round 5: an EVC.batch has no on-chain profit floor; Euler is L1-fee-free chains only)", async () => {
    await withArmed({ chainId: ARBITRUM, euler: eulerRoute(ARBITRUM), onCall: checkLiquidationOk }, async ({ live, mock, calls, liquidator }) => {
      assert.deepEqual(live.scanOnlyChains, []);
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
      assert.equal(res.planned, 0);
      assert.deepEqual(codes(res.planSkips), [LP.EULER_ROLLUP_REASON]);
      assert.equal(calls.length, 0, "no checkLiquidation read");
      assert.equal(mock.state.sequencerLog.length, 0);
    });
  });

  it("a chain the signer has no fee model for (Blast 81457) is refused before the signer, with the existing reason", async () => {
    await withArmed({ chainId: 81457, morpho: morphoRoute(81457), euler: eulerRoute(81457), onCall: v3Probe(80_000_000n) }, async ({ live, mock, calls, liquidator }) => {
      assert.deepEqual(live.scanOnlyChains, [{ chainId: 81457, reason: "L2_L1_DATA_FEE_UNACCOUNTED" }]);
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { summary: { block: 20_000_000n }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
      assert.equal(res.planned, 0);
      assert.deepEqual(codes(res.planSkips), ["L2_L1_DATA_FEE_UNACCOUNTED", "L2_L1_DATA_FEE_UNACCOUNTED"]);
      assert.equal(calls.length, 0);
      assert.equal(mock.state.sequencerLog.length, 0);
    });
  });
});

// =================================================================================================================
describe("W68 rollup unlock: chain-specific pricing and block-time assumptions", () => {
  const bind = (chainId, route, plan) => LP.buildMorphoPreLiqPlans({
    morphoPlans: [readyMorpho(plan)], routes: new Map([[MARKET, route]]), executorByChain: new Map([[chainId, EXECUTOR]]), nativeUsdMicro: ETH_USD, chainId,
  });
  const wethRoute = (chainId, token, over = {}) => ({ chainId, loanToken: token, minProfit: "1000", unwind: unwindTo(token), ...over });

  it("a wrapped-native token that is not this chain's is refused; the chain's own counts 1:1", () => {
    // Ethereum's WETH on Base, Base's WETH on Arbitrum: profitTokenIsNative is refused, never valued 1:1 as native
    assert.deepEqual(codes(bind(BASE, wethRoute(BASE, ETH_WETH, { profitTokenIsNative: true }), { loanToken: ETH_WETH, loanDecimals: 18 }).skipped), ["PROFIT_TOKEN_NOT_NATIVE"]);
    assert.deepEqual(codes(bind(ARBITRUM, wethRoute(ARBITRUM, OP_WETH, { profitTokenIsNative: true }), { loanToken: OP_WETH, loanDecimals: 18 }).skipped), ["PROFIT_TOKEN_NOT_NATIVE"]);
    // a testnet the wrapped-native table does not list: the flag is refused there too
    assert.deepEqual(codes(bind(84532, wethRoute(84532, OP_WETH, { profitTokenIsNative: true }), { loanToken: OP_WETH, loanDecimals: 18 }).skipped), ["PROFIT_TOKEN_NOT_NATIVE"]);
    for (const cid of [BASE, 10]) {
      const ok = bind(cid, wethRoute(cid, OP_WETH, { profitTokenIsNative: true }), { loanToken: OP_WETH, loanDecimals: 18 });
      assert.deepEqual(ok.skipped, [], String(cid));
      assert.equal(ok.plans[0].v3.profitToWei(10n ** 16n), 10n ** 16n, String(cid));
    }
  });

  it("one global HIDDEN_EDGES_NATIVE_USD prices a single armed chain only; several chains need per-chain prices", () => {
    const one = LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "3000" }, [BASE]);
    assert.equal(one(BASE), ETH_USD);
    const many = LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "3000", HIDDEN_EDGES_NATIVE_USD_42161: "3001" }, [BASE, ARBITRUM, 999]);
    assert.equal(many(BASE), null, "no per-chain price on Base: no price, never the global one");
    assert.equal(many(999), null, "HYPE is never priced as the global (ETH) value");
    assert.equal(many(ARBITRUM), 3_001_000_000n);
  });

  it("several armed chains without per-chain prices: an Euler plan is refused NO_NATIVE_PRICE before any read", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    let reads = 0;
    const e = await LP.buildEulerEvcPlans({
      scanBlock: 20_000_000n, eulerPlans: [readyEuler(LP.evcSubAccount(signer.address, 255))], routes: new Map([[VAULT, eulerRoute(999)]]), evc: EVC, chainId: 999,
      signerAddress: signer.address, liquidatorSubAccountId: 255, nowMs: NOW, nativeUsdMicro: LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "3000" }, [BASE, 999]),
      ethCall: async () => (reads += 1, `0x${w64(1_000n)}${w64(10_000n)}`),
    });
    assert.deepEqual(codes(e.skipped), ["NO_NATIVE_PRICE"]);
    assert.equal(reads, 0);
  });

  it("armed Morpho on a non-12 s chain refuses to start without MORPHO_BLOCK_TIME_MS", async () => {
    await assert.rejects(
      withArmed({ chainId: BASE, morpho: morphoRoute(BASE), env: { MORPHO_BLOCK_TIME_MS: "" } }, async () => assert.fail("must not open")),
      (err) => err.code === "CONFIG_INVALID" && /MORPHO_BLOCK_TIME_MS must be set for Morpho chain 8453/.test(err.message),
    );
    assert.deepEqual(LP.TWELVE_SECOND_CHAIN_IDS, [1, 11155111]);
  });

  it("the discovery overlap and alert horizon keep their Ethereum TIME on fast chains", () => {
    assert.equal(W.morphoDiscoveryOverlapBlocks(12_000n), 64n, "unchanged on Ethereum");
    assert.equal(W.morphoDiscoveryOverlapBlocks(2_000n), 384n, "12.8 min at Base / OP's 2 s");
    assert.equal(W.morphoDiscoveryOverlapBlocks(250n), 3_072n, "12.8 min at 250 ms");
    assert.equal(W.morphoDiscoveryOverlapBlocks(100n), 7_680n);
    assert.equal(W.morphoDiscoveryOverlapBlocks(3_600_000n), 64n, "never fewer than 64 blocks");
    const env = { MORPHO_ENABLED: "1" };
    assert.equal(W.morphoConfigFromEnv(env).optimizer.alertHorizonBlocks, 7_200, "one day at 12 s, as before");
    assert.equal(W.morphoConfigFromEnv({ ...env, MORPHO_BLOCK_TIME_MS: "2000" }).optimizer.alertHorizonBlocks, 43_200, "one day at 2 s");
    assert.equal(W.morphoConfigFromEnv({ ...env, MORPHO_BLOCK_TIME_MS: "2000", MORPHO_ALERT_HORIZON_BLOCKS: "100" }).optimizer.alertHorizonBlocks, 100);
    assert.equal(W.morphoConfigFromEnv({ ...env, MORPHO_BLOCK_TIME_MS: "2000" }).discoveryBlocks, W.MORPHO_DISCOVERY_MAX_BLOCKS, "capped: about 5.6 h at 2 s");
  });
});

// =================================================================================================================
describe("W68 rollup unlock: the incremental discovery re-reads the time-scaled reorg overlap", () => {
  const MARKET_D = `0x${"cd".repeat(32)}`;
  const TARGETS = W.parseTargets({ targets: [{ marketId: MARKET_D, borrower: addr(0x16), preLiquidation: addr(0x15), loanPriceUsd: "1" }] });
  const ENV = { MORPHO_RPC_URLS: "https://x.test", MORPHO_BLUE: addr(0xb10), MORPHO_TARGETS_FILE: "t", MORPHO_NATIVE_PRICE_USD: "3000" };
  /** eth_getLogs windows of two cycles (head, then head + 10) sharing one scan state; stops each cycle after discovery. */
  async function tailWindows(blockTimeMs, head = 21_000_000n) {
    const state = W.createMorphoScanState();
    const windows = [];
    for (const h of [head, head + 10n]) {
      windows.length = 0;
      const rpc = {
        async call(method, params = []) {
          if (method === "eth_getBlockByNumber") return { number: S.toQuantity(h), timestamp: S.toQuantity(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
          if (method === "eth_gasPrice") return S.toQuantity(1_000_000_000n);
          if (method === "eth_getLogs") return (windows.push([BigInt(params[0].fromBlock), BigInt(params[0].toBlock)]), []);
          throw new Error("STOP_AFTER_DISCOVERY");
        },
      };
      const cfg = W.morphoConfigFromEnv({ ...ENV, MORPHO_BLOCK_TIME_MS: String(blockTimeMs) });
      await assert.rejects(() => W.collectMorpho({ cfg, rpc, nowMs: NOW, targets: TARGETS, morphoState: state }), /STOP_AFTER_DISCOVERY/);
    }
    return windows;
  }

  it("12 s: the second cycle re-reads 64 blocks below the old head (unchanged); 2 s: 384 blocks (the same 12.8 min)", async () => {
    const head = 21_000_000n;
    assert.deepEqual(await tailWindows(12_000), [[head + 1n - 64n, head + 10n]]);
    assert.deepEqual(await tailWindows(2_000), [[head + 1n - 384n, head + 10n]]);
  });
});
