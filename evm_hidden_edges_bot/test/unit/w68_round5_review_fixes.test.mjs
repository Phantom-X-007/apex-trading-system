// W68 review round 5 (Lane B) — regression tests for the cross-vendor reviewer's REQUEST_CHANGES on PR #755:
//   P1-1  the un-suffixed HIDDEN_EDGES_NATIVE_USD priced every chain when ONE chain was armed, whatever the scan chains
//         were (Base priced at HYPE's $25), and the resolver returned it for chains outside the armed set even when
//         HIDDEN_EDGES_NATIVE_USD_<id> was set. A chain's price is now its own suffixed value; the un-suffixed one only
//         prices a session whose armed AND scanned chains are one chain.
//   P1-2  (a) an Euler EVC.batch (no on-chain profit floor, static scanner estimate) could land under its L1 data fee on
//         a rollup and be recorded MINED_SUCCESS; Euler is now armed only where l1FeeModelOf is "L1", and every Euler
//         plan carries a realizedProbe so a net-loss landing is charged as SUCCESS_NET_LOSS. (b) the signer's
//         minNetProfitWei stayed at 1 wei; it is lifted per chain to the engines' USD floor at that chain's price.
//   P1-3  at 250 ms the 3,072-block reorg overlap did not fit the 16-request budget behind a 100-block provider cap:
//         every cycle was DISCOVERY_BEHIND and the tip was never scanned. The budget now scales with the overlap at the
//         provider's span (bounded) and the re-read never starves the new blocks at the tip.
// Offline: the in-memory EVM / relay / sequencer of keepers_evm's live harness and mocked read-only RPC. No network,
// no real key, no real send. No wall-clock assertion.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as IDX from "../../morpho_borrower_indexer.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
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
const BASE = 8453;
const ARBITRUM = 42161;
const HYPEREVM = 999;
const ETH_USD = 3_000_000_000n;
const FIVE_USD_AT_3000 = (5_000_000n * 10n ** 18n) / ETH_USD;

const unwindTo = (token) => [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: token, fee: 500, recipient: "$EXECUTOR" }];
const morphoRoute = (chainId, over = {}) => ({ chainId, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", unwind: unwindTo(USDC), ...over });
const eulerRoute = (chainId, over = {}) => ({
  chainId, minYieldBps: 9_950, collaterals: [COLL], profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }], ...over,
});
const readyMorpho = (over = {}) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "m1", marketId: MARKET, borrower: addr(0x1), target: addr(0xcc),
  calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]), expectedNetUsdMicro: 50_000_000n, loanToken: USDC, loanDecimals: 6,
  pricedAtBlock: 20_000_000n, pricedAtBlockHash: headHashOf(20_000_000n), ...over,
});
const readyEuler = (liquidator, over = {}) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: VAULT, violator: addr(0x77), liquidatorSubAccount: liquidator,
  expectedNetUsdMicro: 80_000_000n, steps: [{ op: "Vault.liquidate", collateral: COLL }], pricedAtBlockHash: headHashOf(20_000_000n), ...over,
});
const codes = (skipped) => skipped.map((s) => s.reason.split(":")[0]);
const v3Probe = (probed) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
};
/** The reviewer's dust case: the live checkLiquidation yields $0.009 whatever the scanner's static $80 said. */
const dustCheckLiquidation = ({ to }) => (to === VAULT ? { result: `0x${w64(1_000n)}${w64(10_000n)}` } : null);

/**
 * Open an armed session on one chain against the in-memory EVM (sequencer submit off chain 1) and hand it to `run`.
 * Only the env the test passes decides prices, engines and floors. Rejects when the armed start is refused.
 */
async function withArmed({ chainId, env: extra = {}, mock: mockOpts = {} }, run = async () => {}) {
  const dir = tempDir();
  const reads = [];
  const userCall = mockOpts.onCall ?? (() => null);
  const mock = createMockEvm({ chainId, executor: EXECUTOR, baseFeeWei: 10_000_000n, ...mockOpts, onCall: (c) => (reads.push(c.to), userCall(c)) });
  try {
    const keyFile = writeKeyFile(dir);
    const seq = { [`HIDDEN_EDGES_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}`, ...(chainId === 1 ? {} : { [`HIDDEN_EDGES_SUBMIT_MODE_${chainId}`]: "sequencer", [`HIDDEN_EDGES_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL }) };
    const env = { ...armedEnv("HIDDEN_EDGES", { keyFile, chainId, executor: EXECUTOR, extra: seq }), ...extra };
    if (chainId !== 1) delete env[`HIDDEN_EDGES_RELAYS_${chainId}`];
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true, JSON.stringify(arming.problems));
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const fetchWithCode = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_getCode" && String(body.params?.[0]).toLowerCase() === USDC) {
        return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
      }
      return mock.fetchImpl(url, init);
    };
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: fetchWithCode, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    reads.length = 0;
    try {
      return await run({ live, mock, arming, breaker, reads, liquidator: LP.evcSubAccount(mock.signer.address, 255) });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
const sent = (mock) => mock.state.relayLog.length + mock.state.sequencerLog.length;

// =================================================================================================================
describe("W68 round 5 P1-1: a chain is priced with its own native USD, never another chain's", () => {
  it("1A: Base armed, Euler scanning HyperEVM, the global price is HYPE's $25: the armed start is refused (before: Base priced at $25, a $2 plan broadcast)", async () => {
    const env = {
      HIDDEN_EDGES_NATIVE_USD: "25", MORPHO_ENABLED: "1", MORPHO_CHAIN_ID: String(BASE), MORPHO_BLOCK_TIME_MS: "2000",
      EULER_ENABLED: "1", EULER_CHAIN_ID: String(HYPEREVM), FIREPIT_ENABLED: "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(BASE) }),
    };
    await assert.rejects(
      withArmed({ chainId: BASE, env, mock: { onCall: v3Probe(2_000_000n) } }, () => assert.fail("must not open")),
      (err) => err.code === "CONFIG_INVALID" && /chain 8453: the USD profit floor cannot be converted/.test(err.message) && /HIDDEN_EDGES_NATIVE_USD_8453/.test(err.message),
    );
    // the default Firepit chain (1) counts as a scan chain too: Base armed with Firepit on 1 is two chains
    await assert.rejects(
      withArmed({ chainId: BASE, env: { ...env, EULER_ENABLED: "0", FIREPIT_ENABLED: "1" } }, () => assert.fail("must not open")),
      (err) => err.code === "CONFIG_INVALID",
    );
  });

  it("the same session with HIDDEN_EDGES_NATIVE_USD_8453=3000 prices Base at $3,000 (never $25) and opens", async () => {
    const env = {
      HIDDEN_EDGES_NATIVE_USD: "25", HIDDEN_EDGES_NATIVE_USD_8453: "3000", MORPHO_CHAIN_ID: String(BASE), MORPHO_BLOCK_TIME_MS: "2000",
      EULER_ENABLED: "1", EULER_CHAIN_ID: String(HYPEREVM), FIREPIT_ENABLED: "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(BASE) }),
    };
    await withArmed({ chainId: BASE, env }, async ({ arming }) => {
      assert.equal(arming.config.chains.get(BASE).minNetProfitWei, FIVE_USD_AT_3000, "the $5 floor at $3,000, not at $25");
    });
  });

  it("one chain end to end (armed Base, Morpho on Base, Euler and Firepit off): the un-suffixed price still prices it", async () => {
    const env = {
      HIDDEN_EDGES_NATIVE_USD: "3000", MORPHO_CHAIN_ID: String(BASE), MORPHO_BLOCK_TIME_MS: "2000", EULER_ENABLED: "0", FIREPIT_ENABLED: "0",
      HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(BASE) }),
    };
    await withArmed({ chainId: BASE, env }, async ({ arming }) => {
      assert.equal(arming.config.chains.get(BASE).minNetProfitWei, FIVE_USD_AT_3000);
    });
  });

  it("1B: the resolver returns a chain's own suffixed price, the global one only for the single chain, and null otherwise", () => {
    const env = { HIDDEN_EDGES_NATIVE_USD: "25", HIDDEN_EDGES_NATIVE_USD_999: "25", HIDDEN_EDGES_NATIVE_USD_8453: "3000" };
    const r1 = LP.nativeUsdResolver(env, [HYPEREVM]);
    assert.equal(r1(HYPEREVM), 25_000_000n);
    assert.equal(r1(BASE), ETH_USD, "before: 25000000 (HYPE's price) although HIDDEN_EDGES_NATIVE_USD_8453 is set");
    assert.equal(r1(43114), null, "before: 25000000 for a chain outside the set");
    const onlyGlobal = LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "25" }, [HYPEREVM]);
    assert.equal(onlyGlobal(HYPEREVM), 25_000_000n, "the single chain takes the global price");
    assert.equal(onlyGlobal(BASE), null, "never for any other chain");
    const two = LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD: "25" }, [BASE, HYPEREVM, BASE]);
    assert.equal(two(BASE), null, "two chains: the global price prices neither");
    assert.equal(two(HYPEREVM), null);
    for (const bad of ["8453", 8453n, 1.5, 0, -1, null]) assert.equal(r1(bad), null);
    assert.equal(LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD_10: "nope" }, [HYPEREVM])(10), null, "a malformed price of an unlisted chain is no price");
    assert.throws(() => LP.nativeUsdResolver({ HIDDEN_EDGES_NATIVE_USD_999: "nope" }, [HYPEREVM]), "a malformed price of a listed chain refuses the start");
  });

  it("a scan-only armed chain (Blast 81457) needs no price: it never reaches the signer", async () => {
    const env = { MORPHO_CHAIN_ID: "81457", MORPHO_BLOCK_TIME_MS: "2000", EULER_ENABLED: "0", FIREPIT_ENABLED: "0" };
    await withArmed({ chainId: 81457, env }, async ({ live }) => {
      assert.deepEqual(live.scanOnlyChains, [{ chainId: 81457, reason: LP.SCAN_ONLY_REASON }]);
    });
  });
});

// =================================================================================================================
describe("W68 round 5 P1-2a: Euler EOA batches only where there is no L1 data fee, and every landing is probed", () => {
  it("eulerChainRefusal admits exactly the chains whose l1FeeModelOf is \"L1\"; Morpho keeps every signer-priced chain", () => {
    const extras = [10, 130, 480, 8453, 42161, 84532, 11155111, 11155420, 81457, 59144, Number.MAX_SAFE_INTEGER];
    const ids = [...Array.from({ length: 200_001 }, (_, i) => i), ...extras];
    const eulerOk = [];
    for (const cid of ids) {
      const ok = LP.eulerChainRefusal(cid) === null;
      assert.equal(ok, cid >= 1 && SG.l1FeeModelOf(cid) === "L1", String(cid));
      if (ok) eulerOk.push(cid);
      if (ok) assert.equal(LP.armedChainRefusal(cid), null, "an Euler chain is always an armed execution chain");
    }
    assert.deepEqual([...new Set(eulerOk)].sort((a, b) => a - b), [1, 999, 43114, 11155111]);
    for (const cid of [10, 130, 480, 8453, 42161, 84532, 11155420]) {
      assert.match(LP.eulerChainRefusal(cid), new RegExp(`^${LP.EULER_ROLLUP_REASON}`), String(cid));
      assert.equal(LP.armedChainRefusal(cid), null, `Morpho V3 stays armable on ${cid}`);
    }
    for (const bad of ["1", 1n, 1.5, null, [1]]) assert.notEqual(LP.eulerChainRefusal(bad), null);
  });

  for (const [label, chainId, l1] of [["Base (8453, OP)", BASE, 5_000_000_000_000_000n], ["Arbitrum (42161, IN_GAS)", ARBITRUM, 1n]]) {
    it(`2A: ${label}: a $0.009-yield Euler batch is refused before any read, nothing is sent (before: broadcast into a $15 L1 fee, MINED_SUCCESS)`, async () => {
      const env = {
        [`HIDDEN_EDGES_NATIVE_USD_${chainId}`]: "3000", MORPHO_ENABLED: "0", MORPHO_CHAIN_ID: String(chainId), MORPHO_BLOCK_TIME_MS: "2000",
        EULER_ENABLED: "1", EULER_CHAIN_ID: String(chainId), EULER_EVC: EVC, FIREPIT_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: eulerRoute(chainId) }),
      };
      // EULER_LIQUIDATOR_OWNER must be the session's signer (the harness's operator key)
      await withArmed({ chainId, env: { ...env, EULER_LIQUIDATOR_OWNER: createMockEvm({ chainId }).signer.address }, mock: { onCall: dustCheckLiquidation, l1FeeUpperBoundWei: l1 } }, async ({ live, mock, reads, liquidator, breaker }) => {
        const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
        assert.equal(res.planned, 0);
        assert.equal(res.broadcast, 0);
        assert.deepEqual(codes(res.planSkips), [LP.EULER_ROLLUP_REASON]);
        assert.equal(reads.length, 0, "no checkLiquidation read");
        assert.equal(sent(mock), 0);
        assert.equal(breaker.status().tripped, false);
      });
    });
  }

  it("every Euler plan carries a realizedProbe on its route's profit token; a route without one is refused NO_REALIZED_PROBE", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const liquidator = LP.evcSubAccount(signer.address, 255);
    const build = (route, chainId = 1) => LP.buildEulerEvcPlans({
      scanBlock: 20_000_000n, eulerPlans: [readyEuler(liquidator)], routes: new Map([[VAULT, route]]), evc: EVC, chainId, signerAddress: signer.address, liquidatorSubAccountId: 255,
      nowMs: NOW, nativeUsdMicro: ETH_USD, ethCall: async () => `0x${w64(1_000n)}${w64(10_000n)}`,
    });
    const ok = await build(eulerRoute(1));
    assert.deepEqual(ok.skipped, []);
    const probe = ok.plans[0].realizedProbe;
    assert.equal(probe.to, USDC);
    // W68 round 3 (P1-1): a plain ERC-20 surplus is read at the owner EOA (a sub-account 255 address has no key)
    assert.equal(probe.data, `${SG.functionSelector("balanceOf(address)")}${signer.address.slice(2).toLowerCase().padStart(64, "0")}`, "balanceOf(owner)");
    assert.equal(probe.scaleNum, 1_000_000n * 10n ** 18n);
    assert.equal(probe.scaleDen, 10n ** 6n * ETH_USD);
    assert.deepEqual(SG.normalizeRealizedProbe(probe), { to: USDC, data: probe.data, scaleNum: probe.scaleNum.toString(), scaleDen: probe.scaleDen.toString(), chargeUnknown: true }, "the signer accepts it");
    // 1 USDC of surplus = 1/3000 ETH
    assert.equal((1_000_000n * probe.scaleNum) / probe.scaleDen, 10n ** 18n / 3_000n);
    const weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";
    const native = await build(eulerRoute(1, { profitToken: weth, profitTokenDecimals: undefined, profitTokenPriceUsd: undefined }));
    assert.deepEqual([native.plans[0].realizedProbe.scaleNum, native.plans[0].realizedProbe.scaleDen], [1n, 1n], "the chain's wrapped native counts 1:1");
    const { profitToken: _omit, ...noToken } = eulerRoute(1);
    assert.deepEqual(codes((await build(noToken)).skipped), ["NO_REALIZED_PROBE"]);
    assert.deepEqual(codes((await build(eulerRoute(1, { profitTokenDecimals: "6" }))).skipped), ["ROUTES_INVALID"]);
    assert.deepEqual(codes((await build(eulerRoute(1, { profitTokenPriceUsd: 1 }))).skipped), ["ROUTES_INVALID"]);
    assert.deepEqual(codes((await build(eulerRoute(1, { profitTokenPriceUsd: "0" }))).skipped), ["ROUTES_INVALID"]);
    assert.deepEqual(codes((await build(eulerRoute(1, { profitToken: "0x0000000000000000000000000000000000000000" }))).skipped), ["ROUTES_INVALID"]);
  });

  it("chain 1: an Euler batch that lands but delivers less than its gas is charged to the breaker as SUCCESS_NET_LOSS (before: recordSuccess)", async () => {
    const owner = createMockEvm({ chainId: 1 }).signer.address;
    const env = {
      HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_ENABLED: "0", EULER_ENABLED: "1", EULER_CHAIN_ID: "1", EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: owner,
      FIREPIT_ENABLED: "0", HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: eulerRoute(1) }),
    };
    // the profit token's balanceOf reads the same at the mined block and the block before: the batch delivered nothing
    const onCall = (c) => dustCheckLiquidation(c) ?? (c.to === USDC ? { result: `0x${w64(5n)}` } : null);
    await withArmed({ chainId: 1, env, mock: { onCall, baseFeeWei: 1_000_000_000n } }, async ({ live, mock, breaker }) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [readyEuler(LP.evcSubAccount(owner, 255))] }, nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.results));
      mock.mine(res.results[0].txHash, 1, 300_000n, 2_000_000_000n);
      await live.session.reconcile(1);
      const b = breaker.status();
      assert.equal(b.consecutiveReverts, 1, "the net-loss landing counts as a revert");
      assert.ok(b.rollingRevertGasUsdMicro > 0n, "its gas is charged in USD at chain 1's price");
    });
  });
});

// =================================================================================================================
describe("W68 round 5 P1-2b: the signer's minimum net profit is the engines' USD floor at each chain's own price", () => {
  it("2B: Base Morpho whose probed profit barely covers gas + L1 fee is refused NET_BELOW_MIN (before: minNetProfitWei = 1 wei, broadcast)", async () => {
    const env = {
      HIDDEN_EDGES_NATIVE_USD_8453: "3000", MORPHO_MIN_NET_PROFIT_USD: "5", MORPHO_CHAIN_ID: String(BASE), MORPHO_BLOCK_TIME_MS: "2000",
      EULER_ENABLED: "0", FIREPIT_ENABLED: "0", HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [MARKET]: morphoRoute(BASE) }),
    };
    const mock = { baseFeeWei: 500_000_000n, gasEstimate: 250_000n, l1FeeUpperBoundWei: 1_650_000_000_000_000n, onCall: v3Probe(6_800_000n) };
    await withArmed({ chainId: BASE, env, mock }, async ({ live, mock: m, arming }) => {
      assert.equal(arming.config.chains.get(BASE).minNetProfitWei, FIVE_USD_AT_3000);
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.broadcast, 0);
      assert.equal(res.results[0].outcome, "UNPROFITABLE", JSON.stringify(res.results[0]));
      assert.match(res.results[0].reason, /^NET_BELOW_MIN/);
      assert.equal(sent(m), 0);
    });
  });

  it("two engines on one chain take the higher floor; a higher HIDDEN_EDGES_MIN_NET_PROFIT_WEI_<id> still wins; a zero floor refuses the start", async () => {
    const base = { HIDDEN_EDGES_NATIVE_USD_1: "3000", MORPHO_CHAIN_ID: "1", EULER_CHAIN_ID: "1", EULER_ENABLED: "1", FIREPIT_ENABLED: "0" };
    await withArmed({ chainId: 1, env: { ...base, MORPHO_MIN_NET_PROFIT_USD: "5", EULER_MIN_NET_PROFIT_USD: "7" } }, async ({ arming }) => {
      assert.equal(arming.config.chains.get(1).minNetProfitWei, (7_000_000n * 10n ** 18n) / ETH_USD);
    });
    await withArmed({ chainId: 1, env: { ...base, HIDDEN_EDGES_MIN_NET_PROFIT_WEI_1: String(10n ** 18n) } }, async ({ arming }) => {
      assert.equal(arming.config.chains.get(1).minNetProfitWei, 10n ** 18n, "never lowered");
    });
    await assert.rejects(withArmed({ chainId: 1, env: { ...base, MORPHO_MIN_NET_PROFIT_USD: "0" } }), (err) => err.code === "CONFIG_INVALID" && /greater than 0/.test(err.message));
  });
});

// =================================================================================================================
describe("W68 round 5 P1-3: fast-chain discovery covers the overlap and always scans the tip", () => {
  const HEAD = 250_000_000n;
  const MKT = `0x${"a1".repeat(32)}`;
  const MORPHO = addr(0xb10);
  const STATIC = addr(0x1001);
  const TIP = addr(0xbeef);
  const WAD = 10n ** 18n;
  const E6 = 10n ** 6n;
  const q = (n) => `0x${BigInt(n).toString(16)}`;
  const topicOf = (a) => `0x${"0".repeat(24)}${a.slice(2)}`;
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  /** A 250 ms chain behind an eth_getLogs span cap; records each cycle's windows. */
  function chainMock(blockTimeMs) {
    const chain = {
      head: HEAD, cap: null, events: [], windows: [],
      cfg: W.morphoConfigFromEnv({
        MORPHO_RPC_URLS: "https://x.test", MORPHO_CHAIN_ID: "42161", MORPHO_BLUE: MORPHO, MORPHO_TARGETS_FILE: "t.json", MORPHO_NATIVE_PRICE_USD: "3000",
        MORPHO_BLOCK_TIME_MS: String(blockTimeMs),
      }),
      async call(method, params = []) {
        S.assertReadOnlyMethod(method);
        if (method === "eth_chainId") return q(42161n);
        if (method === "eth_getBlockByNumber") return { number: q(chain.head), timestamp: q(BigInt(NOW / 1000)), baseFeePerGas: "0x1" };
        if (method === "eth_gasPrice") return q(100_000_000n);
        if (method === "eth_getLogs") {
          const f = params[0];
          const from = BigInt(f.fromBlock);
          const to = BigInt(f.toBlock);
          chain.windows.push([from, to]);
          if (chain.cap !== null && to - from + 1n > chain.cap) throw new S.RpcAnswerError("block range limit exceeded", -32005);
          return chain.events.filter((e) => e.block >= from && e.block <= to)
            .map((e) => ({ address: MORPHO, topics: [f.topics[0], MKT, topicOf(e.borrower), topicOf(addr(9))], blockNumber: q(e.block), data: "0x" }));
        }
        if (method === "eth_call") {
          const [calls] = S.abiDecode(S.FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
          const rows = calls.map(([, , cd]) => {
            const name = sel[cd.slice(0, 10)];
            const out = (v) => [true, S.abiEncode(W.ABI[name].outTypes, v)];
            switch (name) {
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
          });
          return S.abiEncode(S.FN_AGGREGATE3.outTypes, [rows]);
        }
        throw new Error(`unexpected ${method}`);
      },
    };
    return chain;
  }
  const scan = (chain, morphoState) => W.scanMorpho({
    cfg: chain.cfg, rpc: chain, nowMs: NOW, readFile: () => ({ targets: [{ marketId: MKT, borrower: STATIC, preLiquidation: addr(0xa15), loanPriceUsd: "1" }] }), cycle: 8, morphoState,
  });
  const complete = (out) => out.summary.discoveryErrors.length === 0 && out.summary.discoveryBacklogBlocks === 0n;
  const hasTip = (out) => out.results.some((r) => r.borrower === TIP);
  const BOUND = 128; // W.MORPHO_DISCOVERY_MAX_REQUESTS_BOUND, asserted below

  it("the request budget covers the overlap at the provider's span, bounded; 12 s and 2 s keep exactly 16 at any span of 8 / 48 blocks or more", () => {
    for (const chunk of [8n, 64n, 1_000n, 7_200n, 10_000n]) assert.equal(W.morphoDiscoveryRequestBudget(64n, chunk), W.MORPHO_DISCOVERY_MAX_REQUESTS, `12 s, span ${chunk}`);
    for (const chunk of [48n, 78n, 384n, 10_000n]) assert.equal(W.morphoDiscoveryRequestBudget(384n, chunk), W.MORPHO_DISCOVERY_MAX_REQUESTS, `2 s, span ${chunk}`);
    assert.equal(W.morphoDiscoveryRequestBudget(3_072n, 78n), 48, "250 ms behind a 100-block cap: ceil(3072 / 78) + 8");
    assert.equal(W.morphoDiscoveryRequestBudget(3_072n, 1n), W.MORPHO_DISCOVERY_MAX_REQUESTS_BOUND, "bounded");
    assert.equal(W.MORPHO_DISCOVERY_MAX_REQUESTS_BOUND, 128);
    assert.throws(() => W.morphoDiscoveryRequestBudget(0n, 1n), /INVALID_INPUT/);
  });

  for (const [label, cleanFirst, step, cap, firstCompleteBy, minComplete] of [
    ["cold start, 100-block cap, +12 blocks a cycle", false, 12n, 100n, 30, 15],
    ["cold start, 250-block cap, +12 blocks a cycle", false, 12n, 250n, 30, 15],
    ["steady state after a clean first cycle, 100-block cap, +1 block a cycle", true, 1n, 100n, 3, 40],
  ]) {
    it(`250 ms, ${label}: the tip borrower is found the cycle it borrows and discovery completes (before: never complete, tip unseen)`, async () => {
      const chain = chainMock(250);
      const state = W.createMorphoScanState();
      chain.cap = cleanFirst ? null : cap;
      let completes = 0;
      let firstComplete = null;
      for (let c = 1; c <= 50; c++) {
        if (c > 1) {
          chain.cap = cap;
          chain.head += step;
        }
        if (c === 10) chain.events.push({ borrower: TIP, block: chain.head });
        chain.windows.length = 0;
        const out = await scan(chain, state);
        const st = state.discovery.get(MKT);
        assert.ok(chain.windows.length <= BOUND, `cycle ${c}: ${chain.windows.length} requests`);
        assert.ok(chain.windows.every(([, to]) => to <= chain.head), "never a window above the head");
        if (c > 1) assert.equal(st.hi, chain.head, `cycle ${c}: the tip is scanned every cycle`);
        if (c >= 10) assert.ok(hasTip(out), `cycle ${c}: the tip borrower is known`);
        if (c > 1 && complete(out)) {
          completes += 1;
          firstComplete ??= c;
          assert.equal(st.lo, chain.head - BigInt(chain.cfg.discoveryBlocks) + 1n, "the whole window is scanned");
        }
      }
      assert.ok(firstComplete !== null && firstComplete <= firstCompleteBy, `first complete cycle ${firstComplete}`);
      assert.ok(completes >= minComplete, `${completes} complete cycles of 49`);
    });
  }

  it("a provider cap too small for the bounded budget fails closed (DISCOVERY_BEHIND, never complete) yet the tip is still scanned every cycle", async () => {
    const chain = chainMock(250);
    const state = W.createMorphoScanState();
    chain.cap = 10n;
    for (let c = 1; c <= 30; c++) {
      if (c > 1) chain.head += 12n;
      if (c === 10) chain.events.push({ borrower: TIP, block: chain.head });
      chain.windows.length = 0;
      const out = await scan(chain, state);
      assert.ok(chain.windows.length <= BOUND);
      assert.equal(complete(out), false, `cycle ${c}`);
      if (c > 1) assert.equal(state.discovery.get(MKT).hi, chain.head, `cycle ${c}: the tip is scanned`);
      if (c >= 10) assert.ok(hasTip(out), `cycle ${c}`);
    }
  });

  it("12 s: a steady chain behind a 100-block cap is unchanged — at most 16 requests a cycle, complete every cycle", async () => {
    const chain = chainMock(12_000);
    const state = W.createMorphoScanState();
    await scan(chain, state);
    chain.cap = 100n;
    let completes = 0;
    for (let c = 1; c <= 30; c++) {
      chain.head += 1n;
      chain.windows.length = 0;
      const out = await scan(chain, state);
      assert.ok(chain.windows.length <= W.MORPHO_DISCOVERY_MAX_REQUESTS);
      if (complete(out)) completes += 1;
    }
    assert.ok(completes >= 25, `${completes} of 30`);
  });
});

// =================================================================================================================
describe("W68 round 5 follow-ups", () => {
  it("gasAsset names each chain's native gas token", () => {
    const spec = LP.hiddenEdgesLiveSpec({});
    assert.equal(spec.gasAsset(999), "HYPE");
    assert.equal(spec.gasAsset(43114), "AVAX");
    for (const cid of [1, 10, 8453, 42161]) assert.equal(spec.gasAsset(cid), "ETH");
  });

  it("the borrower indexer's reorg re-read keeps its 144 s as time (bounded by one chunk)", () => {
    assert.equal(IDX.reorgLookbackBlocksFor(12_000n), 12n, "unchanged at 12 s");
    assert.equal(IDX.reorgLookbackBlocksFor(2_000n), 72n);
    assert.equal(IDX.reorgLookbackBlocksFor(250n), IDX.MIN_CHUNK_BLOCKS, "576 blocks capped at the 500-block minimum chunk");
    assert.equal(IDX.reorgLookbackBlocksFor(3_600_000n), 12n, "never fewer than 12");
    assert.throws(() => IDX.reorgLookbackBlocksFor(0n), /INVALID_INPUT/);
  });

  it("env.example leaves MORPHO_BLOCK_TIME_MS blank (an armed fast-chain start then requires it)", () => {
    const text = fs.readFileSync(path.join(HERE, "..", "..", "env.example"), "utf8");
    assert.match(text, /^MORPHO_BLOCK_TIME_MS=\r?$/m);
  });
});
