// W68 deep pass (Lane B) — regression tests for the money-path seam and the scan / pre-sign latency fixes:
//   1. armed, a plan is forwarded only on a chain with no separate data fee; every rollup and unknown chain is scan-only;
//   2. a Morpho route must match the scan chain and the market's on-chain loan token and decimals, and cannot assert
//      that its profit token is native;
//   3. a pre-liquidation is priced with the PreLiquidation contract's OWN oracle, not the market's;
//   4. Multicall3 chunks, Borrow-log discovery and Euler checkLiquidation reads run in bounded parallel, Euler plans
//      are read best first, and the signer is called before the cycle's bookkeeping;
//   5. incremental Borrow-log discovery walks a provider's range cap, backfills what a halved scan skipped, follows
//      short reorgs, and equals a stateless scan whenever it reports itself complete (property test).
// Offline: mocked read-only RPC and the in-memory relay / sequencer harness. No network, no real key, no broadcast.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import * as SG from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { GWEI, RPC_URL, RPC_URL_B, SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, headHashOf, tempDir, word as w64, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import * as LP from "../../hidden_edges_live_plans.mjs";
import * as R from "../../hidden_edges_runner.mjs";
import * as S from "../../rpc_and_safety.mjs";
import * as W from "../../morpho_preliq_watcher.mjs";

const WAD = 10n ** 18n;
const E6 = 10n ** 6n;
const NOW = 1_795_737_600_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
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
function mockChain({ head = HEAD, events = [], preOracle = ORACLE, prePrice = PRICE, loanDecimals = 6n, delayMs = 0, failLogs = false, failEthCallNo = 0, logCap = null } = {}) {
  const sel = Object.fromEntries(Object.entries(W.ABI).map(([k, f]) => [f.selector, k]));
  const positions = new Map([[HOT, [10n * WAD, 24_900n * E6]], [WARM, [10n * WAD, 23_100n * E6]]]);
  const chain = {
    head, events, price: PRICE, prePrice, failLogs, logCap, methods: [], logWindows: [], oracleReads: [], inflight: 0, maxInflight: 0, ethCalls: 0,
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
          if (typeof chain.failLogs === "function" ? chain.failLogs() : chain.failLogs) throw new S.RpcTransportError("socket hang up", { network: true });
          const from = BigInt(f.fromBlock);
          const to = BigInt(f.toBlock);
          chain.logWindows.push([f.topics[1], from, to]);
          // a provider's eth_getLogs range cap, answered the way Alchemy / Infura do (-32005)
          if (chain.logCap !== null && to - from + 1n > chain.logCap) throw new S.RpcAnswerError(`block range exceeds max ${chain.logCap} blocks`, -32005);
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
// Shared fixtures of the live-seam tests
const EXECUTOR = addr(0xe5e5);
const SAMPLE_MARKET = `0x${"ab".repeat(32)}`;
const USDC = addr(0x10); // 6 decimals, $1
const DAI = addr(0xda1); // 18 decimals, $1
const WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"; // chain 1's wrapped native token
const EVC = addr(0xec0);
const VAULT = addr(0xee);
const COLL = addr(0xa1);
const ETH_USD = 3_000_000_000n;
const ROLLUPS = [8453, 130, 777_777]; // Base, Unichain, and a chain id nothing knows
const NO_FEE_MODEL = [81457, 59144, 777_777]; // Blast, Linea, an unknown id: the shared signer has no L1 fee model for them
const unwindTo = (token) => [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0x30), tokenOut: token, fee: 500, recipient: "$EXECUTOR" }];
const morphoRoute = (chainId, over = {}) => ({ chainId, loanToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000", unwind: unwindTo(USDC), ...over });
const eulerRoute = (chainId, over = {}) => ({
  chainId, minYieldBps: 9_950, collaterals: [COLL], profitToken: "0x0000000000000000000000000000000000000010", profitTokenDecimals: 6, profitTokenPriceUsd: "1",
  items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }], ...over,
});
const readyMorpho = (over = {}) => ({
  kind: "MORPHO_PRELIQ_ALERT", level: "READY", wouldExecute: true, opportunityId: "m1", marketId: SAMPLE_MARKET, borrower: addr(0x1), target: addr(0xcc),
  calldata: W.ABI.preLiquidate.data([addr(0x1), 777n, 0n, "0x"]), expectedNetUsdMicro: 50_000_000n, loanToken: USDC, loanDecimals: 6,
  pricedAtBlock: 20_000_000n, pricedAtBlockHash: headHashOf(20_000_000n), ...over,
});
const readyEuler = (liquidator, over = {}) => ({
  kind: "EULER_EVC_BATCH_PLAN", wouldExecute: true, opportunityId: "e1", vault: VAULT, violator: addr(0x77), liquidatorSubAccount: liquidator,
  expectedNetUsdMicro: 80_000_000n, steps: [{ op: "Vault.liquidate", collateral: COLL }], pricedAtBlockHash: headHashOf(20_000_000n), ...over,
});
const codes = (skipped) => skipped.map((s) => s.reason.split(":")[0]);
const bindMorpho = (route, { plan = {}, chainId = 1 } = {}) => LP.buildMorphoPreLiqPlans({
  morphoPlans: [readyMorpho(plan)], routes: new Map([[SAMPLE_MARKET, route]]), executorByChain: new Map([1, 999, 43114, ...ROLLUPS].map((c) => [c, EXECUTOR])),
  nativeUsdMicro: ETH_USD, chainId,
});
/** The executor as the signer's profit probe sees it: InsufficientProfit(actual, asked) until minProfit <= actual. */
const v3Probe = (probed) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  const minProfit = E.abiDecode(["address", "bytes", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[4];
  return minProfit > probed ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [probed, minProfit]) } : { result: "0x" };
};
const checkLiquidationOk = ({ to }) => (to === VAULT ? { result: `0x${w64(1_000n)}${w64(10_000n)}` } : null);
const firstOf = (...handlers) => (call) => {
  for (const h of handlers) {
    const out = h(call);
    if (out) return out;
  }
  return null;
};
const sentCount = (mock) => mock.state.relayLog.length + mock.state.sequencerLog.length;

/** The Euler routes' profit token (USDC) is a contract: balanceOf answers one word (W68 round 3: checked at session open). */
const profitTokenBalance = ({ to, data }) => (to === USDC && String(data).startsWith(SG.functionSelector("balanceOf(address)")) ? { result: `0x${w64(0n)}` } : null);

/** Open an armed session on one chain against the in-memory EVM, relay and sequencer, and hand it to `run`. */
async function withArmed({ chainId = 1, morpho = null, euler = null, env: extra = {}, onCall = () => null, wrapFetch = (f) => f, baseFeeWei = null }, run) {
  const dir = tempDir();
  const calls = []; // the `to` of every eth_call made after the session opened
  const mock = createMockEvm({
    chainId, executor: EXECUTOR, baseFeeWei: baseFeeWei ?? (chainId === 1 ? 5n * GWEI : 10_000_000n),
    onCall: (c) => {
      calls.push(c.to);
      return onCall(c) ?? profitTokenBalance(c);
    },
  });
  try {
    const keyFile = writeKeyFile(dir);
    const seq = { [`HIDDEN_EDGES_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}`, ...(chainId === 1 ? {} : { [`HIDDEN_EDGES_SUBMIT_MODE_${chainId}`]: "sequencer", [`HIDDEN_EDGES_SEQUENCER_URLS_${chainId}`]: SEQUENCER_URL }) };
    const baseFetch = async (url, init) => {
      const body = JSON.parse(init.body);
      if (body.method === "eth_getCode" && [USDC, COLL, VAULT].includes(String(body.params?.[0]).toLowerCase())) {
        return { status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x6080604052" }) };
      }
      return mock.fetchImpl(url, init);
    };
    const env = {
      ...armedEnv("HIDDEN_EDGES", { keyFile, chainId, executor: EXECUTOR, extra: seq }),
      HIDDEN_EDGES_NATIVE_USD: "3000", [`HIDDEN_EDGES_NATIVE_USD_${chainId}`]: "3000", MORPHO_CHAIN_ID: String(chainId), EULER_CHAIN_ID: String(chainId), EULER_ENABLED: euler ? "1" : "0",
      ...(LP.TWELVE_SECOND_CHAIN_IDS.includes(chainId) ? {} : { MORPHO_BLOCK_TIME_MS: "2000" }),
      ...(morpho ? { HIDDEN_EDGES_MORPHO_ROUTES_JSON: JSON.stringify({ [SAMPLE_MARKET]: morpho }) } : {}),
      ...(euler ? { HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: euler }), EULER_EVC: EVC, EULER_LIQUIDATOR_OWNER: mock.signer.address } : {}),
      ...extra,
    };
    if (chainId !== 1) delete env[`HIDDEN_EDGES_RELAYS_${chainId}`];
    const arming = SG.resolveLiveArming(env, LP.hiddenEdgesLiveSpec(env));
    assert.equal(arming.armed, true);
    const cfg = R.buildConfig({ ...env, HIDDEN_EDGES_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "state") });
    const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
    const live = await R.openHiddenEdgesLive({
      env, cfg, armedConfig: arming.config, breaker, deps: { live: { fetchImpl: wrapFetch(baseFetch), lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    calls.length = 0; // the session's own start-up reads (operator, paused, treasury) are not plan reads
    try {
      return await run({ live, cfg, breaker, mock, calls, liquidator: LP.evcSubAccount(mock.signer.address, 255) });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

// =================================================================================================================
describe("W68 P1: a Morpho route must match the scan chain and the market's on-chain loan token and decimals", () => {
  const route = (over = {}) => ({
    chainId: 1, loanToken: LOAN, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1000",
    unwind: [{ kind: "uniV3ExactInputSingle", router: addr(0x20), tokenIn: addr(0xe7), tokenOut: LOAN, fee: 500, recipient: "$EXECUTOR" }], ...over,
  });
  // the READY plan exactly as the scanner emits it, with optional fields dropped (strip) or replaced (over)
  const build = async (r, { chainId = 1, strip = [], over = {} } = {}) => {
    const out = await scan(cfgFor(), mockChain(), [target(HOT)]);
    assert.equal(out.plans[0].wouldExecute, true);
    const plans = out.plans.map((p) => ({ ...Object.fromEntries(Object.entries(p).filter(([k]) => !strip.includes(k))), ...over }));
    return LP.buildMorphoPreLiqPlans({ morphoPlans: plans, routes: new Map([[MKT, r]]), executorByChain: new Map([[1, EXECUTOR], [43114, EXECUTOR], [8453, EXECUTOR]]), nativeUsdMicro: ETH_USD, chainId });
  };
  const reasons = (res) => codes(res.skipped);

  it("the scan plan carries the loan token and decimals read on-chain, and a matching route binds", async () => {
    const out = await scan(cfgFor(), mockChain(), [target(HOT)]);
    assert.equal(out.plans[0].loanToken, LOAN);
    assert.equal(out.plans[0].loanDecimals, 6);
    const ok = await build(route());
    assert.equal(ok.plans.length, 1);
    assert.deepEqual(ok.skipped, []);
  });

  it("a route for another chain is refused (before: a chain-1 plan was sent on the route's chain)", async () => {
    assert.deepEqual(reasons(await build(route({ chainId: 43114 }))), ["ROUTE_CHAIN_MISMATCH"]);
    assert.deepEqual(reasons(await build(route(), { chainId: 43114 })), ["ROUTE_CHAIN_MISMATCH"]);
    assert.deepEqual(reasons(await build(route(), { chainId: null })), ["L2_L1_DATA_FEE_UNACCOUNTED"], "an unknown scan chain fails closed");
    assert.equal((await build(route({ chainId: 43114 }), { chainId: 43114 })).plans.length, 1);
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
    assert.deepEqual(reasons(await build(route({ profitTokenDecimals: 18 }))), ["LOAN_DECIMALS_MISMATCH"], "understated is refused too");
    assert.deepEqual(reasons(await build(route(), { strip: ["loanDecimals"] })), ["LOAN_DECIMALS_MISMATCH"]);
    const good = await build(route({ profitTokenDecimals: 18 }), { over: { loanDecimals: 18 } });
    assert.equal(good.plans[0].v3.profitToWei(10n ** 18n), 10n ** 18n / 3_000n, "1 token at $1 with ETH at $3000");
  });
});

// =================================================================================================================
describe("W68 review P1-1: a route cannot bypass the decimals and price checks", () => {
  const daiRoute = (over = {}) => morphoRoute(1, { loanToken: DAI, profitTokenDecimals: 18, unwind: unwindTo(DAI), ...over });
  const daiPlan = { loanToken: DAI, loanDecimals: 18 };
  const wethRoute = (over = {}) => ({ chainId: 1, loanToken: WETH, minProfit: "1000", unwind: unwindTo(WETH), ...over });

  it("profitTokenIsNative is honoured only when the on-chain loan token is the chain's wrapped native token", () => {
    // reviewer case: a WETH route copied onto a DAI market. 0.01 DAI ($0.01) was valued 1:1 as 0.01 ETH ($30).
    const lying = bindMorpho(daiRoute({ profitTokenIsNative: true }), { plan: daiPlan });
    assert.deepEqual(codes(lying.skipped), ["PROFIT_TOKEN_NOT_NATIVE"]);
    assert.equal(lying.plans.length, 0);
    const honest = bindMorpho(daiRoute(), { plan: daiPlan });
    assert.equal(honest.plans[0].v3.profitToWei(10n ** 16n), 10n ** 16n / 3_000n, "0.01 DAI is $0.01 of ETH, never 0.01 ETH");
    // the real wrapped native token converts 1:1 with or without the flag, and with no decimals or price in the route
    for (const r of [wethRoute({ profitTokenIsNative: true }), wethRoute(), wethRoute({ profitTokenIsNative: false })]) {
      const out = bindMorpho(r, { plan: { loanToken: WETH, loanDecimals: 18 } });
      assert.deepEqual(out.skipped, []);
      assert.equal(out.plans[0].v3.profitToWei(10n ** 16n), 10n ** 16n);
    }
    // WETH's address on another chain is just a token there
    assert.deepEqual(codes(bindMorpho({ ...wethRoute({ profitTokenIsNative: true }), chainId: 43114 }, { plan: { loanToken: WETH, loanDecimals: 18 }, chainId: 43114 }).skipped), ["PROFIT_TOKEN_NOT_NATIVE"]);
    for (const flag of ["true", 1, [true], {}]) assert.deepEqual(codes(bindMorpho(wethRoute({ profitTokenIsNative: flag }), { plan: { loanToken: WETH, loanDecimals: 18 } }).skipped), ["ROUTES_INVALID"], String(flag));
  });

  it("the scanner's loan token and decimals are mandatory, and the on-chain decimals are what is bound", () => {
    // reviewer case: a plan that lost loanDecimals with a route that omits profitTokenDecimals was admitted
    assert.deepEqual(codes(bindMorpho(wethRoute(), { plan: { loanToken: WETH, loanDecimals: undefined } }).skipped), ["LOAN_DECIMALS_MISMATCH"]);
    for (const d of [null, "6", 6n, [6], 6.5, 37, -1, NaN, true]) assert.deepEqual(codes(bindMorpho(morphoRoute(1), { plan: { loanDecimals: d } }).skipped), ["LOAN_DECIMALS_MISMATCH"], String(d));
    for (const t of [null, [USDC], "0x10", `${USDC}00`, 16]) assert.deepEqual(codes(bindMorpho(morphoRoute(1), { plan: { loanToken: t } }).skipped), ["LOAN_TOKEN_MISMATCH"], String(t));
    // a route that says nothing about decimals is valued with the token's own (before: unbound, PROFIT_WEI_UNKNOWN)
    const { profitTokenDecimals: _omitted, ...noDecimals } = morphoRoute(1);
    const out = bindMorpho(noDecimals);
    assert.deepEqual(out.skipped, []);
    assert.equal(out.plans[0].v3.profitToWei(1_000_000n), 10n ** 18n / 3_000n, "1 USDC at 6 on-chain decimals");
  });

  it("every numeric route field is a strict scalar: no array, string or boolean is coerced into a number", () => {
    // reviewer case: chainId [1] and profitTokenDecimals [6] were admitted through Number(...)
    for (const c of [[1], "1", 1n, true, 1.5, null, undefined]) assert.deepEqual(codes(bindMorpho(morphoRoute(c)).skipped), ["ROUTE_CHAIN_MISMATCH"], String(c));
    for (const d of [[6], "6", 6n, "", true]) assert.deepEqual(codes(bindMorpho(morphoRoute(1, { profitTokenDecimals: d })).skipped), ["LOAN_DECIMALS_MISMATCH"], String(d));
    for (const px of [["1"], 1, true, {}]) assert.deepEqual(codes(bindMorpho(morphoRoute(1, { profitTokenPriceUsd: px })).skipped), ["ROUTES_INVALID"], String(px));
    for (const m of [["1000"], 1000.5, "1e3", "-1", true, {}]) assert.deepEqual(codes(bindMorpho(morphoRoute(1, { minProfit: m })).skipped), ["ROUTES_INVALID"], String(m));
    assert.deepEqual(codes(bindMorpho(morphoRoute(1, { expectedProfitWei: [5] })).skipped), ["ROUTES_INVALID"]);
    assert.deepEqual(codes(bindMorpho(morphoRoute(1, { loanToken: [USDC] })).skipped), ["LOAN_TOKEN_MISMATCH"]);
    // the scan chain itself: only a safe integer is a chain id
    for (const c of ["1", 1n, [1], 1.5, true]) assert.deepEqual(codes(bindMorpho(morphoRoute(1), { chainId: c }).skipped), ["L2_L1_DATA_FEE_UNACCOUNTED"], String(c));
    assert.equal(bindMorpho(morphoRoute(1, { minProfit: 1000 })).plans.length, 1, "an integer minProfit is still accepted");
    assert.equal(bindMorpho(morphoRoute(1)).plans.length, 1);
  });

  it("armed, the reviewer's DAI route is never signed (before: broadcast at a 5 gwei priority bid for $0.01 of profit)", async () => {
    const probed = 10n ** 16n; // 0.01 DAI
    const plan = readyMorpho({ ...daiPlan, opportunityId: "dai-dust" });
    await withArmed({ morpho: daiRoute({ profitTokenIsNative: true }), onCall: v3Probe(probed), baseFeeWei: 10n * GWEI }, async ({ live, mock, calls }) => {
      const res = await live.execute({ morpho: { plans: [plan] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.broadcast, 0);
      assert.equal(res.planned, 0, "the plan never reached the signer");
      assert.deepEqual(codes(res.planSkips), ["PROFIT_TOKEN_NOT_NATIVE"]);
      assert.equal(sentCount(mock), 0);
      assert.equal(calls.length, 0);
    });
    // the same market with an honest route reaches the signer, which values 0.01 DAI at $0.01 and refuses it there
    await withArmed({ morpho: daiRoute(), onCall: v3Probe(probed), baseFeeWei: 10n * GWEI }, async ({ live, mock, calls }) => {
      const res = await live.execute({ morpho: { plans: [plan] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.planned, 1);
      assert.ok(calls.includes(EXECUTOR), "the signer probed it");
      assert.equal(res.broadcast, 0);
      assert.equal(sentCount(mock), 0);
    });
  });
});

// =================================================================================================================
describe("W68 review P1-2 / P1-4 / P1-5: armed, a plan is forwarded only where the shared signer has an L1 fee model", () => {
  it("the armable set is the signer's own l1FeeModelOf; only a safe integer passes; the bot-level fee mechanism is gone", () => {
    // Ethereum, HyperEVM, Avalanche, Sepolia, Arbitrum, OP, Base, Unichain, World Chain, Base Sepolia, OP Sepolia
    for (const cid of [1, 999, 43114, 11155111, 42161, 10, 8453, 130, 480, 84532, 11155420]) {
      assert.notEqual(SG.l1FeeModelOf(cid), null, String(cid));
      assert.equal(LP.armedChainRefusal(cid), null, String(cid));
    }
    // Blast, Linea, Scroll, zkSync, Holesky, Hoodi, an unknown chain: no signer fee model, refused before the signer
    for (const cid of [81457, 59144, 534352, 324, 17000, 560048, 777_777]) assert.match(LP.armedChainRefusal(cid), /^L2_L1_DATA_FEE_UNACCOUNTED: chain \d+ is scan-only/, String(cid));
    for (const cid of ["1", "8453", 1n, [1], 1.5, NaN, Infinity, true, null, undefined, 0, -1, new Number(1), { valueOf: () => 1 }]) {
      assert.match(LP.armedChainRefusal(cid), /^L2_L1_DATA_FEE_UNACCOUNTED: the chain id is not a validated integer/, String(cid));
    }
    for (const gone of ["applyL1DataFee", "loadL1DataFeeSources", "OP_STACK_GAS_PRICE_ORACLE", "OP_STACK_CHAIN_IDS", "KNOWN_L1_CHAIN_IDS", "L1_DATA_FEE_MARGIN_BPS", "ARMED_EXECUTION_CHAIN_IDS"]) assert.equal(gone in LP, false, gone);
  });

  it("no route or plan field can assert that a chain has no data fee: both builders refuse before any read", async () => {
    const claims = { profitTokenIsNative: true, l1DataFee: "included", l1DataFeeWei: 1, noL1DataFee: true, isL1: true };
    for (const cid of NO_FEE_MODEL) {
      const m = bindMorpho(morphoRoute(cid, claims), { plan: { ...claims, chainId: 1 }, chainId: cid });
      assert.deepEqual(codes(m.skipped), ["L2_L1_DATA_FEE_UNACCOUNTED"], String(cid));
      assert.equal(m.plans.length, 0);
      let reads = 0;
      const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
      const e = await LP.buildEulerEvcPlans({
        scanBlock: 20_000_000n, eulerPlans: [readyEuler(LP.evcSubAccount(signer.address, 255), { ...claims, chainId: 1 })], routes: new Map([[VAULT, eulerRoute(cid, claims)]]), evc: EVC, chainId: cid,
        signerAddress: signer.address, liquidatorSubAccountId: 255, nowMs: NOW, nativeUsdMicro: ETH_USD,
        ethCall: async () => {
          reads += 1;
          return `0x${w64(1_000n)}${w64(10_000n)}`;
        },
      });
      assert.deepEqual(codes(e.skipped), ["L2_L1_DATA_FEE_UNACCOUNTED"], String(cid));
      assert.equal(e.plans.length, 0);
      assert.equal(reads, 0, "no checkLiquidation read on a scan-only chain");
    }
  });

  for (const cid of NO_FEE_MODEL) {
    it(`armed on chain ${cid}: no plan reaches the signer whatever the route or the env says, and the reason is reported`, async () => {
      // reviewer case (Unichain): $50 profit, $300 L1 fee, HIDDEN_EDGES_L1_DATA_FEE_WEI_130=included -> broadcast
      const name = `HIDDEN_EDGES_L1_DATA_FEE_WEI_${cid}`;
      for (const extra of [{}, { [name]: "included" }, { [name]: "1" }, { [name]: "opstack" }]) {
        for (const claims of [{}, { profitTokenIsNative: true, l1DataFee: "included" }]) {
          await withArmed({ chainId: cid, morpho: morphoRoute(cid, claims), euler: eulerRoute(cid, claims), env: extra, onCall: firstOf(checkLiquidationOk, v3Probe(50_000_000n)) }, async ({ live, cfg, breaker, mock, calls, liquidator }) => {
            assert.deepEqual(live.scanOnlyChains, [{ chainId: cid, reason: "L2_L1_DATA_FEE_UNACCOUNTED" }]);
            const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { summary: { block: 20_000_000n }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
            assert.equal(res.broadcast, 0);
            assert.equal(res.planned, 0, "nothing was handed to the signer");
            assert.deepEqual(res.results, []);
            assert.deepEqual(res.planSkips.map((s) => [s.id, s.reason.split(":")[0]]), [["morpho_preliq:m1", "L2_L1_DATA_FEE_UNACCOUNTED"], ["euler_evc:e1", "L2_L1_DATA_FEE_UNACCOUNTED"]]);
            assert.deepEqual(res.scanOnlyChains, live.scanOnlyChains);
            assert.equal(calls.length, 0, "no probe, no checkLiquidation, no fee oracle read");
            assert.equal(sentCount(mock), 0);
            // the scan plane and its alerts are untouched, and the status document carries the reason
            const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: () => {}, live });
            assert.ok(doc.scanners.morpho.plans > 0 && doc.alerts > 0);
            assert.equal(doc.liveExecution.broadcast, 0);
            assert.deepEqual(doc.liveExecution.scanOnlyChains, live.scanOnlyChains);
            assert.ok(doc.liveExecution.planSkips.length > 0 && codes(doc.liveExecution.planSkips).every((c) => c === "L2_L1_DATA_FEE_UNACCOUNTED"));
            assert.equal(sentCount(mock), 0);
            assert.match(fs.readFileSync(path.join(cfg.stateDir, "events.jsonl"), "utf8"), new RegExp(`"type":"LIVE_CHAIN_SCAN_ONLY","chainId":${cid},"reason":"L2_L1_DATA_FEE_UNACCOUNTED"`));
          });
        }
      }
    });
  }

  it("disarmed, the scan and its dry-run output are the same on a rollup as on Ethereum", async () => {
    const dir = tempDir();
    try {
      const view = async (cid) => {
        const cfg = R.buildConfig({ MORPHO_CHAIN_ID: String(cid), EULER_CHAIN_ID: String(cid) }, { stateDir: path.join(dir, String(cid)) });
        const breaker = S.createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW });
        const doc = await R.runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), say: () => {} });
        assert.equal("liveExecution" in doc, false);
        return S.safeJson({ alerts: doc.alerts, scanners: doc.scanners });
      };
      const onEthereum = await view(1);
      assert.match(onEthereum, /"plans":[1-9]/);
      for (const cid of ROLLUPS) assert.equal(await view(cid), onEthereum, String(cid));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a healthy chain-1 Morpho pre-liquidation and a healthy chain-1 Euler plan each reach the signer and are signed", async () => {
    await withArmed({ morpho: morphoRoute(1), onCall: v3Probe(80_000_000n) }, async ({ live, mock, calls }) => {
      assert.deepEqual(live.scanOnlyChains, []);
      const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.results));
      assert.deepEqual(res.planSkips, []);
      assert.ok(calls.includes(EXECUTOR));
      const signed = SG.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(signed.from.toLowerCase(), mock.signer.address.toLowerCase());
      assert.equal(String(signed.tx.to).toLowerCase(), EXECUTOR);
    });
    await withArmed({ euler: eulerRoute(1), onCall: checkLiquidationOk }, async ({ live, mock, calls, liquidator }) => {
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [readyEuler(liquidator)] }, nowMs: NOW });
      assert.equal(res.broadcast, 1, JSON.stringify(res.results));
      assert.deepEqual(res.planSkips, []);
      assert.ok(calls.includes(VAULT), "checkLiquidation was read");
      const signed = SG.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(signed.from.toLowerCase(), mock.signer.address.toLowerCase());
      assert.equal(String(signed.tx.to).toLowerCase(), EVC);
    });
  });

  for (const cid of [999, 43114]) {
    it(`chain ${cid} has a signer fee model: a healthy Morpho plan is signed there too`, async () => {
      await withArmed({ chainId: cid, morpho: morphoRoute(cid), onCall: v3Probe(80_000_000n) }, async ({ live, mock }) => {
        assert.deepEqual(live.scanOnlyChains, []);
        const res = await live.execute({ morpho: { plans: [readyMorpho()] }, euler: { plans: [] }, nowMs: NOW });
        assert.equal(res.broadcast, 1, JSON.stringify(res.results) + JSON.stringify(res.planSkips));
        assert.equal(mock.state.sequencerLog.length, 1);
        assert.equal(String(mock.state.sequencerLog[0].tx.to).toLowerCase(), EXECUTOR);
      });
    });
  }
});

// =================================================================================================================
describe("W68 review P1-4 / P2-1: Euler plans are read best first, in bounded waves, up to the signer's cut", () => {
  const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
  const liquidator = LP.evcSubAccount(signer.address, 255);
  // the scanner's order: twenty $6 plans, then the $10,000 one
  const crowd = () => [
    ...Array.from({ length: 20 }, (_, i) => readyEuler(liquidator, { opportunityId: `small-${i}`, violator: addr(0x100 + i), expectedNetUsdMicro: 6_000_000n })),
    readyEuler(liquidator, { opportunityId: "whale", violator: addr(0x999), expectedNetUsdMicro: 10_000_000_000n }),
  ];
  /** An endpoint that answers HTTP 429 to every call that starts while more than `limit` are in flight. */
  const burstLimited = (limit, answer = () => `0x${w64(1_000n)}${w64(10_000n)}`) => {
    const st = { inflight: 0, max: 0, reads: [] };
    st.ethCall = async (_cid, { data }) => {
      st.inflight += 1;
      st.max = Math.max(st.max, st.inflight);
      const cur = st.inflight;
      const [, violator] = E.abiDecode(["address", "address", "address"], `0x${data.slice(10)}`);
      st.reads.push(violator);
      await sleep(4);
      st.inflight -= 1;
      if (cur > limit) throw new SG.LiveSignerError("RPC_TRANSPORT", "HTTP 429 rate limited");
      return answer(violator);
    };
    return st;
  };
  const build = (rpc, over = {}) => LP.buildEulerEvcPlans({
    scanBlock: 20_000_000n, eulerPlans: crowd(), routes: new Map([[VAULT, eulerRoute(1)]]), evc: EVC, chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255,
    ethCall: rpc.ethCall, nowMs: NOW, nativeUsdMicro: ETH_USD, ...over,
  });

  it("the best plan is read first and reads stop at the signer's cut (before: 21 at once, the $10,000 plan rate-limited)", async () => {
    const rpc = burstLimited(12);
    const { plans, skipped } = await build(rpc, { maxPlans: 4 });
    assert.equal(rpc.reads[0], addr(0x999), "the whale's checkLiquidation is the first read");
    assert.deepEqual(plans.map((p) => p.id), ["euler_evc:whale", "euler_evc:small-0", "euler_evc:small-1", "euler_evc:small-2"]);
    assert.equal(rpc.reads.length, 4, "plans the signer would defer are not read");
    assert.ok(rpc.max <= LP.EULER_READS_IN_FLIGHT);
    assert.equal(skipped.length, 17);
    assert.ok(codes(skipped).every((c) => c === "MAX_PLANS_PER_CYCLE"));
    assert.ok(plans[0].expectedProfitWei > plans[1].expectedProfitWei);
  });

  it("without a cut every plan is read, never more than 8 reads in flight, and none is rate-limited", async () => {
    const rpc = burstLimited(12);
    const { plans, skipped } = await build(rpc);
    assert.equal(plans.length, 21);
    assert.deepEqual(skipped, []);
    assert.equal(plans[0].id, "euler_evc:whale");
    assert.equal(rpc.max, LP.EULER_READS_IN_FLIGHT);
  });

  it("a plan that cannot be built does not use a slot of the cut: the next best is read in its place", async () => {
    const rpc = burstLimited(12, (violator) => (violator === addr(0x999) || violator === addr(0x101) ? `0x${w64(0n)}${w64(0n)}` : `0x${w64(1_000n)}${w64(10_000n)}`));
    const { plans, skipped } = await build(rpc, { maxPlans: 4 });
    assert.deepEqual(plans.map((p) => p.id), ["euler_evc:small-0", "euler_evc:small-2", "euler_evc:small-3", "euler_evc:small-4"]);
    assert.deepEqual(skipped.slice(0, 2).map((s) => [s.id, s.reason.split(":")[0]]), [["euler_evc:whale", "NOT_LIQUIDATABLE"], ["euler_evc:small-1", "NOT_LIQUIDATABLE"]]);
    assert.equal(rpc.reads.length, 6);
    // route fields are strict here too
    for (const bad of [{ minYieldBps: [9_950] }, { minYieldBps: "9950" }, { minYieldBps: 0 }, { chainId: [1] }, { chainId: "1" }]) {
      const out = await build(burstLimited(12), { routes: new Map([[VAULT, eulerRoute(1, bad)]]), eulerPlans: crowd().slice(0, 1) });
      assert.equal(out.plans.length, 0, JSON.stringify(bad));
    }
  });

  it("armed on chain 1 behind a 12-call burst limit: the $10,000 plan is the one that is signed", async () => {
    const st = { inflight: 0, max: 0 };
    const wrapFetch = (fetchImpl) => async (url, init) => {
      const body = JSON.parse(init.body);
      if (!(body.method === "eth_call" && String(body.params?.[0]?.to).toLowerCase() === VAULT)) return fetchImpl(url, init);
      st.inflight += 1;
      st.max = Math.max(st.max, st.inflight);
      const cur = st.inflight;
      await sleep(4);
      st.inflight -= 1;
      return cur > 12 ? { status: 429, ok: false, text: async () => "rate limited" } : fetchImpl(url, init);
    };
    await withArmed({ euler: eulerRoute(1), onCall: checkLiquidationOk, wrapFetch }, async ({ live, mock, liquidator: sub }) => {
      const plans = crowd().map((p) => ({ ...p, liquidatorSubAccount: sub }));
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans }, nowMs: NOW });
      assert.ok(st.max <= LP.EULER_READS_IN_FLIGHT, `${st.max} reads in flight`);
      assert.equal(res.results[0].id, "euler_evc:whale");
      assert.equal(res.results[0].outcome, "BROADCAST", JSON.stringify(res.results[0]));
      assert.equal(res.broadcast, 1);
      assert.equal(res.planSkips.filter((s) => s.reason.startsWith("MAX_PLANS_PER_CYCLE")).length, 17);
      assert.equal(mock.bundleTxs().length > 0, true);
    });
  });

  it("P2-1: legs are read at the scan block (W68 round 7: pinned, one block for every leg); a batch that no longer simulates is never signed", async () => {
    // Every checkLiquidation leg is pinned to the Euler scan head; the batch is then simulated whole at the signer's
    // head. Here the batch no longer simulates (EVK refuses a repay above the current maxRepay): nothing is signed.
    const stale = ({ to }) => (to === EVC ? { revert: "0x" } : null);
    await withArmed({ euler: eulerRoute(1, { collaterals: [COLL, addr(0xa2)] }), onCall: firstOf(checkLiquidationOk, stale) }, async ({ live, mock, calls, liquidator: sub }) => {
      const plan = readyEuler(sub, { steps: [COLL, addr(0xa2)].map((collateral) => ({ op: "Vault.liquidate", collateral })) });
      const res = await live.execute({ morpho: { plans: [] }, euler: { summary: { block: 20_000_000n, blockHash: headHashOf(20_000_000n) }, plans: [plan] }, nowMs: NOW });
      assert.equal(calls.filter((to) => to === VAULT).length, 4, "one checkLiquidation per leg on each of the two signer providers (W69 quorum)");
      assert.equal(res.planned, 1);
      assert.ok(calls.includes(EVC), "the signer simulated the whole batch");
      assert.equal(res.broadcast, 0);
      assert.equal(sentCount(mock), 0);
    });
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

  it("Euler checkLiquidation reads for every leg of every plan are in flight together; order and isolation are kept", async () => {
    const signer = SG.createSigner(`0x${"5a".repeat(32)}`);
    const liquidator = LP.evcSubAccount(signer.address, 255);
    const vault = addr(0xee);
    const cols = [addr(0xa1), addr(0xa2)];
    const route = { chainId: 1, minYieldBps: 9_950, collaterals: cols, profitToken: "0x0000000000000000000000000000000000000010", profitTokenDecimals: 6, profitTokenPriceUsd: "1", items: [{ kind: "verifyDebtMax", verifier: addr(0x5f), vault: "$LIABILITY_VAULT", account: "$LIQUIDATOR", amountMax: "0" }] };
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
    const { plans, skipped } = await LP.buildEulerEvcPlans({ scanBlock: 20_000_000n, eulerPlans, routes: new Map([[vault, route]]), evc: addr(0xec0), chainId: 1, signerAddress: signer.address, liquidatorSubAccountId: 255, ethCall, nowMs: NOW, nativeUsdMicro: 3_000_000_000n });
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

// =================================================================================================================
describe("W68 review P1-3: incremental Borrow-log discovery always progresses and equals a stateless scan", () => {
  const WINDOW = 7_200n;
  const statics = [target(HOT)];
  const cfg7200 = cfgFor({ MORPHO_DISCOVERY_BLOCKS: "" });
  const found = (out) => [...new Set(out.results.map((r) => r.borrower))].filter((b) => b !== HOT).sort();
  const errorsOf = (out) => out.summary.discoveryErrors;
  const complete = (out) => errorsOf(out).length === 0 && out.summary.discoveryBacklogBlocks === 0n;
  // cycle 8 is due for every tier (cadence 1,2,8), so the WARM / COLD cadence hides no discovered borrower here
  const inc = (cfg, chain, state) => scan(cfg, chain, statics, { cycle: 8, morphoState: state });
  /** The reference: one stateless scan of the same chain at the same head through a provider with no cap. */
  const stateless = (cfg, chain) => scan(cfg, mockChain({ head: chain.head, events: chain.events }), statics);
  const spans = (chain) => chain.logWindows.map(([, from, to]) => to - from + 1n);
  const known = (state, marketId = MKT) => [...new Set([...state.discovery.get(marketId).byBlock.values()].flatMap((set) => [...set]))].sort();

  it("asks only for new blocks plus a 64-block overlap after the first window, and matches a full rescan", async () => {
    const a = addr(0x3001); // seen at the very start of the window: ages out as the head moves
    const b = addr(0x3002);
    const c = addr(0x3003); // borrows later, in a block the first scan had not seen
    const events = [
      { marketId: MKT, borrower: a, block: HEAD - WINDOW + 1n }, { marketId: MKT, borrower: b, block: HEAD - 10n },
      { marketId: MKT2, borrower: b, block: HEAD - 3n }, { marketId: MKT, borrower: c, block: HEAD + 2n },
    ];
    assert.equal(cfg7200.discoveryBlocks, 7_200);
    const both = [target(HOT), target(HOT, MKT2)];
    const chain = mockChain({ events, delayMs: 2 });
    const state = W.createMorphoScanState();
    const discovered = (out) => new Set(out.results.map((r) => `${r.marketId}:${r.borrower}`));
    const blocksAsked = (ch) => ch.logWindows.reduce((n, [, from, to]) => n + (to - from + 1n), 0n);
    const run = () => scan(cfg7200, chain, both, { cycle: 8, morphoState: state });
    const full = (head) => scan(cfg7200, mockChain({ events, head }), both); // no runner state: the full-window rescan
    for (const [cycle, head] of [[1, HEAD], [2, HEAD + 1n], [3, HEAD + 2n], [4, HEAD + 3n]]) {
      chain.head = head;
      chain.logWindows.length = 0;
      chain.maxInflight = 0;
      const delta = await run();
      assert.deepEqual(discovered(delta), discovered(await full(head)), `cycle ${cycle}: same borrowers as a full rescan`);
      assert.ok(complete(delta));
      if (cycle === 1) {
        assert.equal(blocksAsked(chain), 2n * WINDOW, "the first cycle reads the whole window");
        assert.equal(chain.maxInflight, 2, "both markets' logs are read together (before: one after another)");
      } else {
        assert.equal(blocksAsked(chain), 2n * 65n, "then 1 new block + a 64-block overlap per market (before: 14,400 every cycle)");
      }
    }
    assert.deepEqual(known(state), [b, c], "a aged out of the window, c was picked up from the delta");

    // a failed delta read keeps the borrowers already discovered and is reported, never silently dropped
    chain.head = HEAD + 4n;
    chain.failLogs = true;
    const degraded = await run();
    assert.equal(errorsOf(degraded).length, 2);
    assert.ok(discovered(degraded).has(`${MKT}:${c}`));
    // a head a few blocks behind the last scan (a lagging endpoint) re-reads its own tail and answers for that head:
    // exactly what a stateless scan at that head sees (c borrowed in a block this endpoint has not reached)
    chain.failLogs = false;
    chain.head = HEAD + 1n;
    chain.logWindows.length = 0;
    const lagging = await run();
    assert.equal(blocksAsked(chain), 2n * 65n, "a 62-block tail, and the 3 oldest blocks of this head's window that the higher head had dropped");
    assert.deepEqual(discovered(lagging), discovered(await full(HEAD + 1n)));
    assert.ok(discovered(lagging).has(`${MKT}:${b}`) && !discovered(lagging).has(`${MKT}:${c}`));
    chain.head = HEAD + 4n; // ... and c is back as soon as the endpoint catches up
    assert.deepEqual(discovered(await run()), discovered(await full(HEAD + 4n)));
    assert.deepEqual(known(state), [b, c]);
    // a head far behind the last scan (deep reorg, wrong endpoint) falls back to the full bounded window
    chain.head = HEAD - 500n;
    chain.logWindows.length = 0;
    await run();
    assert.equal(blocksAsked(chain), 2n * WINDOW);
  });

  it("(a) a lag larger than the provider's eth_getLogs cap is walked in chunks (before: -32005 every cycle, cursor stuck)", async () => {
    // reviewer case: a 1,000-block provider, the loop 1,100 blocks behind, a new borrower 1,050 blocks after the last scan
    const fresh = addr(0x9999);
    const chain = mockChain({ events: [{ marketId: MKT, borrower: fresh, block: HEAD + 1_050n }], logCap: 1_000n });
    const state = W.createMorphoScanState();
    const c1 = await inc(cfg7200, chain, state);
    assert.deepEqual(spans(chain), [7_200n, 3_600n, 1_800n, 900n], "the first scan halves to a span the provider accepts");
    assert.deepEqual(errorsOf(c1), []);
    assert.equal(c1.summary.discoveryBacklogBlocks, 6_300n, "what the halved scan did not read is recorded, not forgotten");
    chain.head = HEAD + 1_100n;
    chain.logWindows.length = 0;
    const c2 = await inc(cfg7200, chain, state);
    assert.deepEqual(errorsOf(c2), []);
    assert.ok(spans(chain).every((n) => n <= 1_000n), "no request over the learned span");
    assert.ok(spans(chain).length <= W.MORPHO_DISCOVERY_MAX_REQUESTS);
    assert.deepEqual(found(c2), [fresh]);
    assert.deepEqual(found(c2), found(await stateless(cfg7200, chain)));
    assert.ok(complete(c2), "the delta and the backfill both finished");
    assert.equal(state.discovery.get(MKT).hi, HEAD + 1_100n, "the cursor is at the head");
    chain.head = HEAD + 2_000n;
    const c3 = await inc(cfg7200, chain, state);
    assert.ok(complete(c3));
    assert.deepEqual(found(c3), found(await stateless(cfg7200, chain)));
    // a lag with a span never asked before: the span that was refused is halved, never asked again
    chain.head = HEAD + 4_500n;
    chain.logWindows.length = 0;
    const c4 = await inc(cfg7200, chain, state);
    assert.ok(complete(c4), JSON.stringify(errorsOf(c4)));
    const refused = spans(chain).filter((n) => n > 1_000n);
    assert.equal(new Set(refused).size, refused.length);
    assert.deepEqual(found(c4), found(await stateless(cfg7200, chain)));
  });

  it("(b) the cursor records only what was scanned: the range a halved first scan skipped is backfilled", async () => {
    // reviewer case: cycle 1 halves 7,200 -> 900, so a borrower 1,500 blocks back is outside it
    const early = addr(0x7777);
    const events = [{ marketId: MKT, borrower: early, block: HEAD - 1_500n }];
    for (const capAfter of [null, 1_000n]) {
      const chain = mockChain({ events, logCap: 1_000n });
      const state = W.createMorphoScanState();
      const c1 = await inc(cfg7200, chain, state);
      assert.deepEqual(found(c1), []);
      assert.equal(state.discovery.get(MKT).lo, HEAD - 899n);
      assert.equal(complete(c1), false, "an unfinished window is never reported as complete");
      chain.logCap = capAfter; // the cap lifts, or stays
      chain.head = HEAD + 1n;
      const c2 = await inc(cfg7200, chain, state);
      assert.deepEqual(found(c2), [early], `cap ${capAfter}`);
      assert.ok(complete(c2));
      assert.equal(state.discovery.get(MKT).lo, HEAD + 1n - WINDOW + 1n, "the whole window is scanned");
      assert.deepEqual(found(c2), found(await stateless(cfg7200, chain)));
    }
  });

  it("(c) a short reorg is followed: a Borrow that moved a block is re-filed, one that was reorged out is removed", async () => {
    const cfg = cfgFor({ MORPHO_DISCOVERY_BLOCKS: "100" });
    const moved = addr(0x8888);
    const dropped = addr(0x8889);
    const chain = mockChain({ events: [{ marketId: MKT, borrower: moved, block: HEAD }, { marketId: MKT, borrower: dropped, block: HEAD }] });
    const state = W.createMorphoScanState();
    assert.deepEqual(found(await inc(cfg, chain, state)), [moved, dropped]);
    // a one-block reorg: `moved`'s Borrow lands in HEAD - 1, `dropped`'s transaction is gone
    chain.head = HEAD + 1n;
    chain.events = [{ marketId: MKT, borrower: moved, block: HEAD - 1n }];
    const c2 = await inc(cfg, chain, state);
    assert.deepEqual(found(c2), [moved], "the reorged-out borrower is gone");
    assert.deepEqual([...state.discovery.get(MKT).byBlock.keys()], [HEAD - 1n], "the stored block is the canonical one");
    assert.deepEqual(found(c2), found(await stateless(cfg, chain)));
    // 98 blocks later the window is [HEAD, HEAD + 99]: the canonical Borrow at HEAD - 1 has left it
    chain.head = HEAD + 99n;
    const c3 = await inc(cfg, chain, state);
    assert.deepEqual(found(c3), []);
    assert.deepEqual(found(c3), found(await stateless(cfg, chain)));
  });

  it("bounds: a request budget per cycle, progress every cycle, and logs without a block number are refused", async () => {
    // 7,000 blocks behind on a 100-block provider: 16 requests per cycle, each cycle further, then complete
    const chain = mockChain({ events: [{ marketId: MKT, borrower: addr(0x4444), block: HEAD + 6_990n }] });
    const state = W.createMorphoScanState();
    await inc(cfg7200, chain, state);
    chain.head = HEAD + 7_000n;
    chain.logCap = 100n;
    let last = state.discovery.get(MKT).hi;
    let cycles = 0;
    for (;;) {
      chain.logWindows.length = 0;
      const out = await inc(cfg7200, chain, state);
      cycles += 1;
      assert.ok(chain.logWindows.length <= W.MORPHO_DISCOVERY_MAX_REQUESTS, `${chain.logWindows.length} requests in one cycle`);
      if (complete(out)) {
        assert.deepEqual(found(out), found(await stateless(cfg7200, chain)));
        break;
      }
      assert.equal(errorsOf(out)[0].code, "DISCOVERY_BEHIND", "an unfinished cycle says so");
      assert.ok(state.discovery.get(MKT).hi > last, "every cycle moves the cursor");
      last = state.discovery.get(MKT).hi;
      assert.ok(cycles < 12);
    }
    assert.ok(cycles > 1);
    // the incremental scan files every log under its block: a log with none is a malformed answer, not a guess
    const blind = mockChain({ events: [{ marketId: MKT, borrower: addr(0x4445), block: HEAD }] });
    const call = blind.call;
    blind.call = async (method, params) => {
      const out = await call(method, params);
      return method === "eth_getLogs" ? out.map(({ blockNumber: _dropped, ...l }) => l) : out;
    };
    const refusedOut = await inc(cfg7200, blind, W.createMorphoScanState());
    assert.equal(errorsOf(refusedOut)[0].code, "RPC_MALFORMED");
    assert.deepEqual(found(refusedOut), []);
    assert.deepEqual(found(await scan(cfg7200, blind, statics)), [addr(0x4445)], "a stateless scan still takes it (one window, nothing to file)");
  });

  it("property: over random head moves, range caps, transient failures, lagging heads and short reorgs, every cycle that reports itself complete equals a stateless scan, and a quiet provider always gets there", async () => {
    const SPAN = 600n;
    const cfg = cfgFor({ MORPHO_DISCOVERY_BLOCKS: String(SPAN) });
    const pool = Array.from({ length: 14 }, (_, i) => addr(0x5000 + i));
    const mulberry32 = (seed) => () => {
      let t = (seed += 0x6d2b79f5);
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4_294_967_296;
    };
    let cycles = 0;
    let completeCycles = 0;
    let reorgs = 0;
    let failedCycles = 0;
    for (let seed = 1; seed <= 30; seed++) {
      const rnd = mulberry32(seed);
      const int = (lo, hi) => lo + Math.floor(rnd() * (hi - lo + 1));
      const between = (lo, hi) => lo + BigInt(int(0, Number(hi - lo)));
      const chain = mockChain();
      const state = W.createMorphoScanState();
      let events = [];
      const borrow = (lo, hi, n) => {
        for (let i = 0; i < n; i++) events.push({ marketId: MKT, borrower: pool[int(0, pool.length - 1)], block: between(lo, hi) });
      };
      borrow(HEAD - SPAN - 50n, HEAD, 30);
      let canon = HEAD; // the canonical head
      let top = HEAD; // the highest head a scan has read
      for (let c = 1; c <= 72; c++) {
        const quiet = c > 60; // the last 12 cycles: +1 block, an 80-block cap, no failure, no reorg, no lag
        const r = rnd();
        const step = quiet ? 1n : BigInt(r < 0.15 ? 0 : r < 0.75 ? int(1, 6) : r < 0.93 ? int(20, 180) : int(500, 1_400));
        if (step > 0n) borrow(canon + 1n, canon + step, Math.min(Number(step), int(0, 5)));
        canon += step;
        if (!quiet && rnd() < 0.3) {
          // a reorg up to 64 deep: it never replaces a block more than 64 below the highest head already scanned
          const from = canon - BigInt(int(1, 64)) + 1n > top - 63n ? canon - BigInt(int(1, 64)) + 1n : top - 63n;
          if (from <= canon) {
            reorgs += 1;
            events = events.flatMap((e) => {
              if (e.block < from) return [e];
              const fate = rnd();
              return fate < 0.34 ? [] : fate < 0.67 ? [{ ...e, block: between(from, canon) }] : [e];
            });
            borrow(from, canon, int(0, 2));
          }
        }
        const head = canon - (!quiet && rnd() < 0.12 ? BigInt(int(1, 12)) : 0n); // this endpoint may lag a few blocks
        const failRate = quiet ? 0 : [0, 0, 0, 0.25, 0.6][int(0, 4)];
        Object.assign(chain, { head, events, logCap: quiet ? 80n : [null, null, null, 1_000n, 250n, 97n, 40n][int(0, 6)], failLogs: () => rnd() < failRate });
        chain.logWindows.length = 0;
        const out = await inc(cfg, chain, state);
        if (head > top) top = head;
        cycles += 1;
        assert.ok(chain.logWindows.length <= W.MORPHO_DISCOVERY_MAX_REQUESTS, `seed ${seed} cycle ${c}: ${chain.logWindows.length} requests`);
        const start = head >= SPAN ? head - SPAN + 1n : 0n;
        const truth = [...new Set(events.filter((e) => e.block >= start && e.block <= head).map((e) => e.borrower))].sort();
        assert.deepEqual(found(await stateless(cfg, chain)), truth, "the stateless scan is the window's Borrow set");
        if (complete(out)) {
          completeCycles += 1;
          assert.deepEqual(found(out), truth, `seed ${seed} cycle ${c}: the incremental set is the stateless set`);
          const st = state.discovery.get(MKT);
          assert.ok(st.lo <= start && st.hi === head && st.fin <= head + 1n, "the scanned range is the window");
        } else {
          failedCycles += 1;
          assert.ok(errorsOf(out).length > 0 || out.summary.discoveryBacklogBlocks > 0n, "an incomplete cycle is reported");
        }
        if (c > 66) assert.ok(complete(out), `seed ${seed}: quiet cycle ${c} must be complete (${JSON.stringify(errorsOf(out))})`);
      }
    }
    assert.equal(cycles, 30 * 72);
    assert.ok(completeCycles > cycles / 2, `${completeCycles} of ${cycles} cycles complete`);
    assert.ok(failedCycles > 100 && reorgs > 200, "the run exercised failures and reorgs");
    if (process.env.W68_PROPERTY_STATS) console.log(`property: cycles=${cycles} complete=${completeCycles} incomplete=${failedCycles} reorgs=${reorgs}`);
  });
});
