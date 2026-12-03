// Kit PR-M2: WOOFi PMM through the sealed STEP_ROUTER_CALL (in-process EVM, the real executor bytecode), the WOOFi
// fail-closed gates, EIP-1167 clone pools and 6-word slot0 decoding, the 7 new pools (31), multi-hub 3-hop cycles, the
// analytical + golden-section continuous sizer, the HyperLend full backfill through the index RPC with 3-hop
// liquidation exits, and the startup budget-calibration warning. No contract change; nothing leaves the process.
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { hre, executorArtifact, deploy, MAX } from "../helpers.mjs";
import { compileSources } from "../../compile_contract.mjs";
import {
  loadConfig, createKeeper, findCycles, findRoute, sizeArbBySimulation, analyticSeedUsd, poolDepthUsd, findWoofiArbs, woofiArbCall,
  budgetCalibrationWarning, virtualExecutorOverrides, usdToRaw, STEP_ROUTER, STEP_V3, CYCLE_HUBS, ARB_BRACKET, HYPERLEND_START_BLOCK,
} from "../../keeper_engine.mjs";
import {
  TOKENS, POOLS, FACTORIES, WOOFI, WOOFI_PAIRS, IFACE, EIP1167_RUNTIME, HYPERLEND, SUPPORTED_CALLBACKS,
  inspectPool, decodePoolHead, decodeSqrtPrice, decodeLiquidity, verifyWoofi, rpcFromEip1193,
} from "../../hyperevm_common.mjs";
import { preflight } from "../../deploy_executor.mjs";

const KIT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const E18 = 10n ** 18n;
const E6 = 10n ** 6n;
const gwei = (n) => ethers.parseUnits(String(n), "gwei");
const lc = (a) => String(a).toLowerCase();
const rand = () => ethers.Wallet.createRandom().address;
const tmp = (tag) => fs.mkdtempSync(path.join(os.tmpdir(), `apex-m2-${tag}-`));
const W = TOKENS.WHYPE.address;
const C = TOKENS.USDC.address;
const T = TOKENS.USDT0.address;
const B = TOKENS.UBTC.address;
const K = TOKENS.kHYPE.address;
const KN = TOKENS.KNTQ.address;
const art = executorArtifact();
const XI = new ethers.Interface(art.abi);
const MAX_U = ethers.MaxUint256;
const VIRTUAL_EXECUTOR = "0x00000000000000000000000000000000a9e7c0de";
const PROVIDER = new ethers.Interface(["function getPool() view returns (address)"]);
const AAVE_DATA = new ethers.Interface([
  "function getUserReserveData(address asset,address user) view returns (uint256 currentATokenBalance,uint256 currentStableDebt,uint256 currentVariableDebt,uint256 principalStableDebt,uint256 scaledVariableDebt,uint256 stableBorrowRate,uint256 liquidityRate,uint40 stableRateLastUpdated,bool usageAsCollateralEnabled)",
]);
const AAVE_ORACLE = new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]);
const BORROW_TOPIC = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0";
const sq = (price, d0, d1) => BigInt(Math.round(Math.sqrt(price / 10 ** (d0 - d1)) * 2 ** 48)) * 2n ** 48n;
const slot0Of = (s, tick = 0) => IFACE.pool.encodeFunctionResult("slot0", [s, tick, 0, 0, 0, 0, true]);
const insufficient = (profit) => Object.assign(new Error("execution reverted"), { data: XI.encodeErrorResult("InsufficientProfit", [profit, MAX_U]) });
const SEL = {
  slot0: IFACE.pool.getFunction("slot0").selector,
  liquidity: IFACE.pool.getFunction("liquidity").selector,
  wooPool: IFACE.wooRouter.getFunction("wooPool").selector,
  querySwap: IFACE.wooRouter.getFunction("querySwap").selector,
  paused: IFACE.wooPool.getFunction("paused").selector,
  poolSize: IFACE.wooPool.getFunction("poolSize").selector,
};

const js = (v) => JSON.stringify(v, (k, x) => (typeof x === "bigint" ? x.toString() : x));

// The v2 mocks and the WOOFi mocks compile in ONE solc call, at module load: with the executor's compile above that is
// two solc compiles per process, as in every other suite (a third solc-js compile in one process was seen to crash
// the wasm runtime intermittently on this machine)
const MOCK_SRC = (f) => fs.readFileSync(path.join(KIT, "test", "contracts", f), "utf-8");
const MOCKS = compileSources({ "ApexTestMocks.sol": MOCK_SRC("ApexTestMocks.sol"), "ApexWooMocks.sol": MOCK_SRC("ApexWooMocks.sol") }).contracts;
const wooMocks = () => MOCKS["ApexWooMocks.sol"];
const deployMock = (signer, name, args = []) => deploy(signer, MOCKS["ApexTestMocks.sol"][name], args);

/** A fake chain: eth_getCode from `codes`, executor simulations through `sims` (InsufficientProfit, or a thrown Error),
 * executor views through `execView`, eth_getLogs through `logs`, every other eth_call through `views(to, data)`. */
function fakeChain({ exec = null, sims = () => 0n, execView = () => undefined, views = () => null, codes = {}, logs = null, stats = {} } = {}) {
  const CODES = Object.fromEntries(Object.entries(codes).map(([a, c]) => [lc(a), c]));
  const call = async (method, params) => {
    stats[method] = (stats[method] || 0) + 1;
    if (method === "eth_getCode") return CODES[lc(params[0])] ?? "0x";
    if (method === "eth_estimateGas") return ethers.toQuantity(400_000n);
    if (method === "eth_getBlockByNumber") {
      return { number: "0x64", timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000)), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: "0x2dc6c0" };
    }
    if (method === "eth_getLogs") {
      if (!logs) throw new Error("eth_getLogs is not served here");
      return logs(params[0]);
    }
    if (method === "eth_call" && exec && lc(params[0].to) === lc(exec)) {
      const tx = XI.parseTransaction({ data: params[0].data });
      const v = execView(tx.name, tx.args);
      if (v !== undefined) return XI.encodeFunctionResult(tx.name, [v]);
      stats.sims = (stats.sims || 0) + 1;
      const p = sims(tx.name, tx.args);
      if (p instanceof Error) throw p;
      throw insufficient(p);
    }
    if (method === "eth_call") {
      const v = views(lc(params[0].to), params[0].data);
      if (v == null) throw Object.assign(new Error("execution reverted"), { code: 3, data: "0x" });
      return v;
    }
    throw new Error(`unexpected ${method}`);
  };
  return {
    call,
    stats,
    async batch(reqs) {
      return Promise.all(reqs.map(async ([m, p]) => {
        try {
          return { ok: true, result: await call(m, p) };
        } catch (err) {
          return { ok: false, error: { message: err.message } };
        }
      }));
    },
  };
}

/** eth_call answers of the WOOFi router / pool and of DEX pools (slot0 + liquidity). `hits` counts selectors. */
function wooViews({ pools = {}, wooPool = WOOFI.pool, paused = false, poolSize = {}, quote = () => null, hits = {} } = {}) {
  const P = Object.fromEntries(Object.entries(pools).map(([a, v]) => [lc(a), v]));
  const S = Object.fromEntries(Object.entries(poolSize).map(([a, v]) => [lc(a), v]));
  return (to, data) => {
    const sel = data.slice(0, 10);
    hits[sel] = (hits[sel] || 0) + 1;
    if (to === lc(WOOFI.router)) {
      if (sel === SEL.wooPool) return wooPool == null ? null : IFACE.wooRouter.encodeFunctionResult("wooPool", [wooPool]);
      if (sel === SEL.querySwap) {
        const [f, t, a] = IFACE.wooRouter.decodeFunctionData("querySwap", data);
        const out = quote(lc(f), lc(t), a);
        return out == null ? null : IFACE.wooRouter.encodeFunctionResult("querySwap", [out]);
      }
      return null;
    }
    if (to === lc(WOOFI.pool)) {
      if (sel === SEL.paused) {
        const p = typeof paused === "function" ? paused() : paused;
        return p == null ? null : IFACE.wooPool.encodeFunctionResult("paused", [p]);
      }
      if (sel === SEL.poolSize) {
        const [t] = IFACE.wooPool.decodeFunctionData("poolSize", data);
        const v = S[lc(t)];
        return v == null ? null : IFACE.wooPool.encodeFunctionResult("poolSize", [v]);
      }
      return null;
    }
    const p = P[to];
    if (p) {
      if (sel === SEL.slot0) return p.slot0;
      if (sel === SEL.liquidity) return p.liquidity == null ? null : IFACE.pool.encodeFunctionResult("liquidity", [p.liquidity]);
    }
    return null;
  };
}

function mkKeeper({ rpc, env = {}, indexRpc = null, now = () => Date.now(), cachePath = null, mids = { HYPE: 60, BTC: 60_000 }, log = () => {} }) {
  const dir = tmp("k");
  const config = loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "10", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10000", APEX_MORPHO_SCAN: "0", ...env });
  const k = createKeeper({
    rpc, indexRpc, config, artifact: art, mids: async () => mids, stateDir: dir, borrowerCachePath: cachePath || path.join(dir, "b.json"), now, poolsList: [], log,
  });
  return { k, dir, config };
}
const gctx = (n = 100) => ({ blockNumber: n, baseFeeWei: gwei(0.1), blockGasLimit: 3_000_000n, fees: { ok: true, baseAllowanceWei: gwei(0.2), maxFeePerGas: gwei(0.21), maxPriorityFeePerGas: gwei(0.01) } });
const meta = (label, t0, t1, d0, d1, fee, extra = {}) => ({ label, address: lc(rand()), token0: lc(t0), token1: lc(t1), decimals0: d0, decimals1: d1, feePpm: fee, isAlgebra: false, ...extra });

// =================================================================================================================
// 1. WOOFi through the sealed executor, end to end
// =================================================================================================================
describe("WOOFi PMM through the sealed STEP_ROUTER_CALL (in-process EVM, the actual sealed executor bytecode)", () => {
  let H, provider, owner, operator, treasury, lp;
  before(async () => {
    H = hre();
    provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
    [owner, operator, treasury, lp] = await Promise.all([0, 1, 2, 3].map((i) => provider.getSigner(i)));
  });

  test("Morpho flash USDC -> WOOFi (router step) -> V3 pool -> repay: atomic; virtual simulation == treasury delta to the wei; router allowance 0 after", async () => {
    const lock = JSON.parse(fs.readFileSync(path.join(KIT, "launch_lock.json"), "utf-8"));
    assert.equal(art.bytecodeSha256, lock.expectedBytecodeSha256, "the executor under test is the sealed bytecode");
    assert.equal(lock.expectedBytecodeSha256, "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642");

    const Wt = await deployMock(lp, "MockERC20", ["Wrapped HYPE", "WHYPE", 18]);
    const Ut = await deployMock(lp, "MockERC20", ["USD Coin", "USDC", 6]);
    const wm = wooMocks();
    const wooPP = await deploy(lp, wm.MockWooPPV2);
    const router = await deploy(lp, wm.MockWooRouterV2, [wooPP.target]);
    const RATE = 10n ** 31n / 594n;                                   // WOOFi sells WHYPE at $59.40 (raw W per raw U, x1e18)
    await (await wooPP.setRate(Ut.target, Wt.target, RATE)).wait();
    await (await wooPP.setFee(250)).wait();
    await (await Wt.mint(wooPP.target, 1_000n * E18)).wait();
    await (await wooPP.sync(Wt.target)).wait();
    await (await wooPP.sync(Ut.target)).wait();
    const pool = await deployMock(lp, "MockV3Pool", [Wt.target, Ut.target, 60_000_000n, 500, 0]);   // 1 WHYPE = 60 USDC, 5 bp
    const morpho = await deployMock(lp, "MockMorpho");
    await (await Ut.mint(morpho.target, 1_000_000n * E6)).wait();
    await (await Ut.mint(pool.target, 1_000_000n * E6)).wait();
    await (await Wt.mint(pool.target, 10_000n * E18)).wait();

    const wl = [morpho.target, router.target, pool.target];
    const exitPool = { address: pool.target, token0: lc(Wt.target), token1: lc(Ut.target), isAlgebra: false };
    const amountIn = 1_000n * E6;
    const v = virtualExecutorOverrides(art, wl);
    const { k } = mkKeeper({ rpc: rpcFromEip1193(H.network.provider) });
    k.state.exec = { ...v, virtual: true };
    const build = (executor) => woofiArbCall({ from: Ut.target, to: Wt.target, exitPool, amountIn, executor, morpho: morpho.target, router: router.target });
    const vCall = build(v.address);
    const [step0, step1] = vCall.args[3].steps;
    assert.equal(step0.kind, STEP_ROUTER, "step 0 is the sealed STEP_ROUTER_CALL (3)");
    assert.equal(step1.kind, STEP_V3);
    const swapArgs = IFACE.wooRouter.decodeFunctionData("swap", step0.callData);
    assert.equal(swapArgs[2], amountIn, "the router is told to swap exactly the flash-borrowed amount");
    assert.equal(swapArgs[3], 0n);
    assert.equal(lc(swapArgs[4]), lc(v.address), "WOOFi pays the executor that runs the plan");

    const sim = await k.simulate(vCall.fn, [vCall.args[0], vCall.args[1], vCall.args[2], { ...vCall.args[3], minProfit: MAX }]);
    assert.equal(sim.ok, true, js(sim));
    const wOut = ((amountIn * RATE) / E18) * (1_000_000n - 250n) / 1_000_000n;
    const uOut = ((wOut * (1_000_000n - 500n)) / 1_000_000n) * 60_000_000n / E18;
    assert.equal(sim.profit, uOut - amountIn, "the virtual executor prices exactly the mocks' arithmetic");
    assert.ok(sim.profit > 9n * E6, `about $9.3 on $1,000 (${sim.profit})`);

    const [ownerA, operatorA, treasuryA] = await Promise.all([owner.getAddress(), operator.getAddress(), treasury.getAddress()]);
    const real = await deploy(owner, art, [ownerA, operatorA, treasuryA, wl]);
    const call = build(real.target);
    const t0 = await Ut.balanceOf(treasuryA);
    const rc = await (await real.connect(operator).executeMorphoFlashArb(call.args[0], call.args[1], call.args[2], { ...call.args[3], minProfit: sim.profit })).wait();
    assert.equal(rc.status, 1);
    assert.equal((await Ut.balanceOf(treasuryA)) - t0, sim.profit, "virtual == deployed, to the wei (the exact simulated profit is the on-chain floor)");
    assert.equal(await Ut.allowance(real.target, router.target), 0n, "the router step's approval is reset to zero");
    assert.equal(await Ut.allowance(real.target, morpho.target), 0n);
    assert.equal(await Ut.balanceOf(real.target), 0n, "the profit was swept: the executor holds nothing");
    assert.equal(await Wt.balanceOf(real.target), 0n);
    const ev = rc.logs.map((l) => { try { return XI.parseLog(l); } catch { return null; } }).find((e) => e?.name === "AtomicProfitCaptured");
    assert.equal(ev.args.netProfit, sim.profit);

    // a paused WOOFi pool makes the router step fail: the simulation reports a failure, never a profit
    await (await wooPP.setPaused(true)).wait();
    const paused = await k.simulate(vCall.fn, [vCall.args[0], vCall.args[1], vCall.args[2], { ...vCall.args[3], minProfit: MAX }]);
    assert.equal(paused.ok, false);
    assert.equal(paused.reason, "SwapStepFailed");
    await (await wooPP.setPaused(false)).wait();
  });
});

// =================================================================================================================
// 2. WOOFi fail-closed gates
// =================================================================================================================
describe("WOOFi gates fail closed and never break the V3 / Algebra scans", () => {
  const ROUTER_CODE = { [WOOFI.router]: "0x60806040" };

  test("verifyWoofi: matching wooPool() and unpaused -> ok; mismatch, paused, unreadable or no router code -> off", async () => {
    const run = (o, codes = ROUTER_CODE) => verifyWoofi(fakeChain({ views: wooViews(o), codes }));
    assert.equal((await run({})).ok, true);
    const mm = await run({ wooPool: rand() });
    assert.equal(mm.ok, false);
    assert.equal(mm.mismatch, true);
    assert.match(mm.reason, /WOOFI_POOL_MISMATCH/);
    const p = await run({ paused: true });
    assert.equal(p.ok, false);
    assert.equal(p.paused, true);
    assert.equal((await run({ paused: null })).reason, "WOOFI_PAUSED_UNREADABLE");
    assert.match((await run({ wooPool: null })).reason, /WOOFI_POOL_UNREADABLE/);
    assert.equal((await run({}, {})).reason, "WOOFI_ROUTER_NO_BYTECODE");
    const throwing = { batch: async () => { throw new Error("socket hang up https://n.example/KEY77"); } };
    const t = await verifyWoofi(throwing);
    assert.equal(t.ok, false);
    assert.ok(!t.reason.includes("KEY77"), "redacted");
  });

  // two WHYPE/USDC pools 1.5 % apart: a 2-hop V3 spread that must be found whatever WOOFi does
  const pA = meta("dexA", W, C, 18, 6, 500);
  const pB = meta("dexB", W, C, 18, 6, 500);
  const spreadPools = { [pA.address]: { slot0: slot0Of(sq(60, 18, 6)), liquidity: 10n ** 18n }, [pB.address]: { slot0: slot0Of(sq(60.9, 18, 6)), liquidity: 10n ** 18n } };
  const v3Sims = (fn, args) => (fn === "executeV3FlashArb" ? (args[2] * 60n) / 10n ** 12n / 200n : 0n);   // 0.5 % of the notional, in USDC

  test("a wooPool() mismatch disables every WOOFi leg for good; the V3 spread is still found and nothing WOOFi is read", async () => {
    const hits = {};
    const rpc = fakeChain({ exec: VIRTUAL_EXECUTOR, sims: v3Sims, views: wooViews({ pools: spreadPools, wooPool: rand(), hits }), codes: ROUTER_CODE });
    let t = 1_000_000;
    const { k } = mkKeeper({ rpc, now: () => t });
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    k.state.pools = [pA, pB];
    const w = await k.checkWoofi();
    assert.equal(w.ok, false);
    assert.equal(w.mismatch, true);
    const r = await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.equal(r.opportunity.kind, "V3_FLASH_ARB", js(r.opportunity)?.slice(0, 300));
    assert.equal(r.opportunity.executable, true);
    assert.equal(r.woofi.live, false);
    assert.equal(hits[SEL.querySwap], undefined, "no WOOFi probe in the per-block read");
    assert.equal(hits[SEL.poolSize], undefined);
    const wooPoolReads = hits[SEL.wooPool];
    t += 120_000;
    await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.equal(hits[SEL.wooPool], wooPoolReads, "a mismatch is never re-checked: the address book is wrong");
  });

  test("verified at startup, then paused (or an unreadable pause flag) in a block: no WOOFi leg that block, V3 still scanned", async () => {
    let paused = false;
    const hits = {};
    const quote = (f, t, a) => (f === lc(C) && t === lc(W) ? (a * 10n ** 13n) / 594n : null);
    const rpc = fakeChain({ exec: VIRTUAL_EXECUTOR, sims: v3Sims, views: wooViews({ pools: spreadPools, paused: () => paused, poolSize: { [W]: 50n * E18 }, quote, hits }), codes: ROUTER_CODE });
    const { k } = mkKeeper({ rpc });
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: false };
    k.state.woofi = { ok: true, checkedAt: Date.now() };
    k.state.pools = [pA, pB];
    paused = true;
    const r = await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.equal(r.woofi.live, false);
    assert.match(r.woofi.reason, /WOOFI_PAUSED/);
    assert.equal(r.opportunity.kind, "V3_FLASH_ARB");
    assert.equal(r.opportunity.executable, true);
    assert.ok(hits[SEL.paused] >= 1, "paused() rides the per-block read");
    paused = null;
    const r2 = await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.match(r2.woofi.reason, /PAUSED_UNREADABLE/);
    assert.equal(r2.opportunity.kind, "V3_FLASH_ARB");
  });

  test("a live WOOFi quote below the DEX price is a WOOFi leg, never sized above 50 % of poolSize(toToken); an unreadable poolSize is no leg", async () => {
    const pool = meta("dex", W, C, 18, 6, 500);
    const pools = { [pool.address]: { slot0: slot0Of(sq(60, 18, 6)), liquidity: 10n ** 20n } };
    const quote = (f, t, a) => (f === lc(C) && t === lc(W) ? (a * 10n ** 13n) / 594n : null);   // WOOFi sells WHYPE at $59.40
    const amounts = [];
    const bad = [];                                     // checked after the scan (a throw in here would read as a revert)
    const sims = (fn, args) => {
      if (fn !== "executeMorphoFlashArb") return 0n;
      const [s0, s1] = args[3].steps;
      const sw = IFACE.wooRouter.decodeFunctionData("swap", s0.callData);
      if (Number(s0.kind) !== STEP_ROUTER) bad.push(`step 0 kind ${s0.kind}`);
      if (lc(s0.target) !== lc(WOOFI.router)) bad.push(`step 0 target ${s0.target}`);
      if (sw[2] !== args[2]) bad.push(`router amount ${sw[2]} != borrowed ${args[2]}`);
      if (lc(sw[4]) !== lc(VIRTUAL_EXECUTOR) || lc(sw[5]) !== lc(VIRTUAL_EXECUTOR)) bad.push("WOOFi must pay the executor");
      if (lc(s1.target) !== pool.address || lc(s1.tokenIn) !== lc(W) || lc(s1.tokenOut) !== lc(C)) bad.push("step 1 is the exit pool, WHYPE -> USDC");
      amounts.push(args[2]);
      return args[2] / 100n;                                                           // 1 % of the USDC notional
    };
    const mk = (poolSize) => {
      const hits = {};
      const rpc = fakeChain({ exec: VIRTUAL_EXECUTOR, sims, views: wooViews({ pools, poolSize, quote, hits }), codes: ROUTER_CODE });
      const { k } = mkKeeper({ rpc });
      k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: false };
      k.state.woofi = { ok: true, checkedAt: Date.now() };
      k.state.pools = [pool];
      return { k, hits };
    };
    const { k, hits } = mk({ [W]: 50n * E18 });
    const r = await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.equal(r.woofi.live, true);
    assert.equal(r.opportunity.kind, "WOOFI_MORPHO_FLASH", js(r.opportunity)?.slice(0, 400));
    assert.equal(r.opportunity.executable, true);
    assert.equal(r.opportunity.sell, "dex");
    assert.ok(hits[SEL.querySwap] >= 1 && hits[SEL.poolSize] >= 1);
    const inRaw = usdToRaw(1000, 6, 1);
    const [row] = findWoofiArbs([pool], new Map([[pool.address, sq(60, 18, 6)]]), [{ from: lc(C), to: lc(W), inRaw, outRaw: quote(lc(C), lc(W), inRaw), decFrom: 6, decTo: 18, poolSizeTo: 50n * E18 }], 3);
    assert.ok(Math.abs(Number(row.capInRaw) / 1e6 - 1485) < 1, `cap = 50 % of 50 WHYPE at $59.40 = $1,485 (${row.capInRaw})`);
    assert.deepEqual(bad, []);
    assert.ok(amounts.length >= 3);
    for (const a of amounts) assert.ok(a <= row.capInRaw, `size ${a} above the cap ${row.capInRaw}`);
    assert.ok(amounts.some((a) => a > (row.capInRaw * 9n) / 10n), "the cap, not the $250k bound, limits the size");

    amounts.length = 0;
    const blind = mk({});                                                              // poolSize unreadable
    const r2 = await blind.k.scanArb(gctx(), blind.k.pricer({ HYPE: 60 }));
    assert.equal(r2.woofi.live, true);
    assert.equal(r2.woofi.quotes, 0, "no quote without a readable poolSize(to)");
    assert.equal(r2.opportunity, null);
    assert.equal(amounts.length, 0, "nothing simulated through WOOFi");
  });

  test("checkWoofi: a deployed executor must whitelist the router; the virtual executor's whitelist gets it only once verified", async () => {
    let listed = false;
    const views = wooViews({});
    const EXEC = rand();
    const rpc = fakeChain({ exec: EXEC, views, codes: ROUTER_CODE, execView: (name) => (name === "whitelistedTarget" ? listed : undefined) });
    const { k } = mkKeeper({ rpc });
    k.state.exec = { address: EXEC, from: rand(), overrides: null, virtual: false };
    assert.match((await k.checkWoofi()).reason, /NOT_WHITELISTED/);
    listed = true;
    assert.equal((await k.checkWoofi()).ok, true);

    const slotKey = (a) => ethers.keccak256(ethers.AbiCoder.defaultAbiCoder().encode(["address", "uint256"], [a, art.storageSlots.whitelistedTarget.slot]));
    const initRpc = (wooPool) => fakeChain({
      views: (to, data) => (to === lc(HYPERLEND.addressesProvider) ? PROVIDER.encodeFunctionResult("getPool", [HYPERLEND.pool]) : wooViews({ wooPool })(to, data)),
      codes: ROUTER_CODE,
    });
    const ok = mkKeeper({ rpc: initRpc(WOOFI.pool) }).k;
    const info = await ok.init();
    assert.equal(info.woofi.ok, true);
    assert.equal(ok.state.exec.virtual, true);
    assert.ok(ok.state.exec.overrides[VIRTUAL_EXECUTOR].stateDiff[slotKey(WOOFI.router)], "the router is on the virtual whitelist");
    const off = mkKeeper({ rpc: initRpc(rand()) }).k;
    const info2 = await off.init();
    assert.equal(info2.woofi.ok, false);
    assert.equal(off.state.exec.overrides[VIRTUAL_EXECUTOR].stateDiff[slotKey(WOOFI.router)], undefined, "never whitelisted while unverified");
  });

  test("deploy preflight: the WOOFi router joins the initial whitelist only when verifyWoofi passes; a failure never blocks", async () => {
    const run = async (wooPool) => {
      const views = (to, data) => (to === lc(HYPERLEND.addressesProvider) ? PROVIDER.encodeFunctionResult("getPool", [HYPERLEND.pool]) : wooViews({ wooPool })(to, data));
      const base = fakeChain({ views, codes: { ...ROUTER_CODE, [ethers.getAddress("0x68e37dE8d93d3496ae143F2E900490f6280C57cD")]: "0x6080604052" } });
      const rpc = {
        batch: base.batch,
        call: async (m, p) => {
          if (m === "eth_chainId") return "0x3e7";
          if (m === "eth_gasPrice") return ethers.toQuantity(gwei(0.1));
          if (m === "eth_estimateGas") return ethers.toQuantity(2_000_000n);
          if (m === "eth_getBlockByNumber") return { number: "0x64", gasLimit: "0x2dc6c0" };
          return base.call(m, p);
        },
      };
      return preflight({ rpc });
    };
    const good = await run(WOOFI.pool);
    assert.equal(good.woofiOk, true);
    assert.ok(good.whitelist.map(lc).includes(lc(WOOFI.router)));
    const bad = await run(rand());
    assert.equal(bad.woofiOk, false);
    assert.match(bad.woofiReason, /WOOFI_POOL_MISMATCH/);
    assert.ok(!bad.whitelist.map(lc).includes(lc(WOOFI.router)));
    assert.ok(bad.whitelist.map(lc).includes(lc(HYPERLEND.pool)), "the rest of the whitelist is unaffected");
  });
});

// =================================================================================================================
// 3. EIP-1167 clones, 6-word slot0, the new address book entries
// =================================================================================================================
function poolChain({ pools = {}, codes = {}, tsFactory = {}, feeFactory = {}, decimals = {} }) {
  const P = Object.fromEntries(Object.entries(pools).map(([a, v]) => [lc(a), v]));
  const views = (to, data) => {
    const sel = data.slice(0, 10);
    if (P[to]) {
      for (const fn of ["token0", "token1", "fee", "factory", "tickSpacing"]) {
        if (IFACE.pool.getFunction(fn).selector === sel) return P[to][fn] == null ? null : IFACE.pool.encodeFunctionResult(fn, [P[to][fn]]);
      }
      return null;
    }
    if (to === lc(FACTORIES.hybra4.address) && sel === IFACE.tickSpacingFactory.getFunction("getPool").selector) {
      const [a, b, ts] = IFACE.tickSpacingFactory.decodeFunctionData("getPool", data);
      return ethers.AbiCoder.defaultAbiCoder().encode(["address"], [tsFactory[`${lc(a)}|${lc(b)}|${ts}`] || ethers.ZeroAddress]);
    }
    if (to === lc(FACTORIES.upheaval.address) && sel === IFACE.univ3Factory.getFunction("getPool").selector) {
      const [a, b, fee] = IFACE.univ3Factory.decodeFunctionData("getPool", data);
      return ethers.AbiCoder.defaultAbiCoder().encode(["address"], [feeFactory[`${lc(a)}|${lc(b)}|${fee}`] || ethers.ZeroAddress]);
    }
    const d = decimals[to];
    if (d != null && sel === IFACE.erc20.getFunction("decimals").selector) return IFACE.erc20.encodeFunctionResult("decimals", [d]);
    return null;
  };
  const allCodes = { ...codes };
  for (const [a, v] of Object.entries(P)) if (v.code) allCodes[a] = v.code;
  return fakeChain({ views, codes: allCodes });
}

describe("EIP-1167 clone pools, 6-word slot0 and the 31-pool address book", () => {
  const hybra = POOLS.find((p) => p.label === "hybra4_WHYPE_USDC");
  const impl = rand();
  const cloneCode = (a) => `0x363d3d373d3d3d363d73${lc(a).slice(2)}5af43d82803e903d91602b57fd5bf3`;
  const DEC = { [lc(W)]: 18, [lc(C)]: 6 };
  const chain = ({ implCode = "0x63fa461e3350", ts = 50, code = cloneCode(impl) } = {}) => poolChain({
    pools: { [hybra.address]: { code, token0: W, token1: C, fee: 2500, factory: FACTORIES.hybra4.address, tickSpacing: ts } },
    codes: implCode == null ? {} : { [impl]: implCode },
    tsFactory: { [`${lc(W)}|${lc(C)}|${ts}`]: hybra.address },
    decimals: DEC,
  });

  test("a 45-byte EIP-1167 clone passes when its implementation calls a supported callback (recorded as proxyImpl)", async () => {
    assert.equal((cloneCode(impl).length - 2) / 2, 45);
    assert.ok(EIP1167_RUNTIME.test(cloneCode(impl)));
    const r = await inspectPool(chain(), hybra);
    assert.equal(r.ok, true, js(r.reasons));
    assert.equal(r.proxyImpl, ethers.getAddress(impl));
    assert.equal(r.callback, "uniswapV3SwapCallback");
    assert.equal(r.tickSpacing, 50);
    assert.equal(r.isAlgebra, false);
  });

  test("fails closed: implementation without a supported callback, without code, itself a proxy, or a tick spacing other than the pin", async () => {
    const noCb = await inspectPool(chain({ implCode: "0x63deadbeef50" }), hybra);
    assert.equal(noCb.ok, false);
    assert.ok(noCb.reasons.some((x) => /no swap callback/.test(x)), js(noCb.reasons));
    const noCode = await inspectPool(chain({ implCode: null }), hybra);
    assert.equal(noCode.ok, false);
    assert.ok(noCode.reasons.some((x) => /has no bytecode/.test(x)));
    const nested = await inspectPool(chain({ implCode: cloneCode(rand()) }), hybra);
    assert.equal(nested.ok, false);
    assert.ok(nested.reasons.some((x) => /itself a proxy/.test(x)));
    const wrongTs = await inspectPool(chain({ ts: 100 }), hybra);
    assert.equal(wrongTs.ok, false);
    assert.ok(wrongTs.reasons.some((x) => /not the pinned 50/.test(x)));
    // the clone's own 45 bytes call nothing: without the implementation read it could never pass
    assert.equal(cloneCode(impl).includes("fa461e33"), false);
  });

  test("Upheaval (Uniswap V3 factory, fee-keyed) with a pinned fee: the pin must match the chain", async () => {
    const up = POOLS.find((p) => p.label === "upheaval_WHYPE_USDT0_500");
    const mk = (fee) => poolChain({
      pools: { [up.address]: { code: "0x63fa461e3350", token0: W, token1: T, fee, factory: FACTORIES.upheaval.address, tickSpacing: 10 } },
      feeFactory: { [`${lc(W)}|${lc(T)}|${fee}`]: up.address },
      decimals: { [lc(W)]: 18, [lc(T)]: 6 },
    });
    assert.equal((await inspectPool(mk(500), up)).ok, true);
    const r = await inspectPool(mk(3000), up);
    assert.equal(r.ok, false);
    assert.ok(r.reasons.some((x) => /not the pinned 500/.test(x)));
  });

  test("6-word Slipstream / Hybra V4 and 7-word Uniswap V3 slot0 decode identically, without BUFFER_OVERRUN", () => {
    const s = sq(61.23, 18, 6);
    const seven = IFACE.pool.encodeFunctionResult("slot0", [s, -276_324, 7, 8, 9, 0, true]);
    const six = IFACE.slot0Slipstream.encodeFunctionResult("slot0", [s, -276_324, 7, 8, 9, true]);
    assert.equal((seven.length - 2) / 2, 224);
    assert.equal((six.length - 2) / 2, 192);
    // ethers v6 reports the buffer overrun as BAD_DATA; v2.2's decodeResult turned it into "no price" and the pool was
    // silently never scanned
    assert.throws(() => IFACE.pool.decodeFunctionResult("slot0", six), /could not decode result data|BAD_DATA|overrun/i, "the v2.2 whole-tuple decode fails on a 6-word slot0");
    assert.deepEqual(decodePoolHead({ ok: true, result: seven }), { sqrtPriceX96: s, tick: -276_324 });
    assert.deepEqual(decodePoolHead({ ok: true, result: six }), { sqrtPriceX96: s, tick: -276_324 });
    assert.equal(decodeSqrtPrice({ isAlgebra: false }, { ok: true, result: six }), s);
    const gs = IFACE.pool.encodeFunctionResult("globalState", [s, 12, 455, 0, 0, true]);
    assert.equal(decodeSqrtPrice({ isAlgebra: true }, { ok: true, result: gs }), s, "Algebra globalState too");
    assert.equal(decodePoolHead({ ok: true, result: "0x1234" }), null, "short data: no price");
    assert.equal(decodePoolHead({ ok: true, result: ethers.toBeHex(1n << 200n, 32) }), null, "not a clean uint160: no price");
    assert.equal(decodePoolHead({ ok: false }), null);
    assert.equal(decodeLiquidity({ ok: true, result: IFACE.pool.encodeFunctionResult("liquidity", [123n]) }), 123n);
    assert.equal(decodeLiquidity({ ok: true, result: ethers.toBeHex(1n << 130n, 32) }), null);
  });

  test("readPoolPrices: one batched pass reads a 6-word and a 7-word slot0 plus liquidity of every pool", async () => {
    const p6 = meta("hybra", W, C, 18, 6, 2500);
    const p7 = meta("prjx", W, C, 18, 6, 500);
    const s6 = sq(60.5, 18, 6);
    const s7 = sq(60.1, 18, 6);
    const pools = {
      [p6.address]: { slot0: IFACE.slot0Slipstream.encodeFunctionResult("slot0", [s6, 5, 0, 0, 0, true]), liquidity: 777n },
      [p7.address]: { slot0: slot0Of(s7, 9), liquidity: 999n },
    };
    const rpc = fakeChain({ views: wooViews({ pools }) });
    const { k } = mkKeeper({ rpc });
    k.state.pools = [p6, p7];
    const r = await k.readPoolPrices(k.pricer({ HYPE: 60 }));
    assert.equal(r.sqrtBy.get(p6.address), s6);
    assert.equal(r.sqrtBy.get(p7.address), s7);
    assert.equal(r.tickBy.get(p6.address), 5);
    assert.equal(r.liqBy.get(p6.address), 777n);
    assert.equal(r.liqBy.get(p7.address), 999n);
    assert.equal(r.woofi.live, false, "WOOFi unverified: no probes");
  });

  test("address book: 31 pools (7 new, each with a verified factory), KNTQ, the two new factories and the WOOFi pair", () => {
    assert.equal(POOLS.length, 31);
    const added = {
      hybra4_WHYPE_USDC: ["0x4c3078122fe4f946a6dd3bff487c19661dea9314", "hybra4"],
      upheaval_WHYPE_USDT0_500: ["0x6df19a40aaf19d01c2616a1765d4d2a4842bffaf", "upheaval"],
      kitten_WHYPE_USDC_base: ["0x12df9913e9e08453440e3c4b1ae73819160b513e", "kittenswap"],
      hyperswap_WHYPE_USDC_3000: ["0xe712d505572b3f84c1b4deb99e1beab9dd0e23c9", "hyperswap"],
      hybra4_WHYPE_USDT0: ["0xc22fad66665343d385608cc45d2e1484f9ba8d6b", "hybra4"],
      nest_KNTQ_USDC: ["0xf4106e8f30bfec809ac92c2508a363cb8fb90556", "nest"],
      prjx_KNTQ_WHYPE_10000: ["0xd19a88824a363e9291a6d0fc3baafa93aafc12c5", "projectx"],
    };
    for (const [label, [addr, dex]] of Object.entries(added)) {
      const p = POOLS.find((x) => x.label === label);
      assert.ok(p, `missing ${label}`);
      assert.equal(lc(p.address), addr);
      assert.equal(p.dex, dex);
      assert.ok(FACTORIES[dex]);
    }
    assert.equal(POOLS.find((p) => p.label === "kitten_WHYPE_USDC_base").customDeployer, undefined, "the base pool round-trips through poolByPair");
    assert.ok(POOLS.find((p) => p.label === "kitten_WHYPE_USDC").customDeployer, "the custom pool keeps its pinned deployer");
    assert.equal(POOLS.find((p) => p.label === "hybra4_WHYPE_USDC").tickSpacing, 50);
    assert.equal(POOLS.find((p) => p.label === "prjx_KNTQ_WHYPE_10000").fee, 10000);
    assert.deepEqual(FACTORIES.hybra4, { address: "0x32b9dA73215255d50D84FeB51540B75acC1324c2", kind: "univ3_tickspacing" });
    assert.deepEqual(FACTORIES.upheaval, { address: "0x2566163ea012C9E67c1C7080e0a073f20B548030", kind: "univ3" });
    assert.deepEqual(TOKENS.KNTQ, { address: "0x000000000000780555bD0BCA3791f89f9542c2d6", decimals: 18, hlCoin: null });
    assert.equal(WOOFI.router, "0x4c4AF8DBc524681930a27b2F1Af5bcC8062E6fB7");
    assert.equal(WOOFI.pool, "0x5520385bFcf07Ec87C4c53A7d8d65595Dff69FA4");
    assert.deepEqual(WOOFI_PAIRS, [["WHYPE", "USDC"], ["UBTC", "USDC"], ["USDT0", "USDC"]]);
    assert.equal(Object.keys(SUPPORTED_CALLBACKS).length, 4, "no new callback: the sealed executor is unchanged");
    const labels = new Set(POOLS.map((p) => p.label));
    const addrs = new Set(POOLS.map((p) => lc(p.address)));
    assert.equal(labels.size, 31);
    assert.equal(addrs.size, 31);
  });

  test("the KittenSwap base pool and the custom pool of the same pair both verify on one chain", async () => {
    const base = POOLS.find((p) => p.label === "kitten_WHYPE_USDC_base");
    const custom = POOLS.find((p) => p.label === "kitten_WHYPE_USDC");
    const AF = IFACE.algebraIntegralFactory;
    const views = (to, data) => {
      const sel = data.slice(0, 10);
      const pool = { [lc(base.address)]: 620, [lc(custom.address)]: 2018 }[to];
      if (pool != null) {
        const vals = { token0: W, token1: C, fee: pool, factory: FACTORIES.kittenswap.address, tickSpacing: 10 };
        for (const fn of Object.keys(vals)) if (IFACE.pool.getFunction(fn).selector === sel) return IFACE.pool.encodeFunctionResult(fn, [vals[fn]]);
        return null;
      }
      if (to === lc(FACTORIES.kittenswap.address)) {
        if (sel === AF.getFunction("poolByPair").selector) return ethers.AbiCoder.defaultAbiCoder().encode(["address"], [base.address]);
        if (sel === AF.getFunction("customPoolByPair").selector) {
          const [d] = AF.decodeFunctionData("customPoolByPair", data);
          return ethers.AbiCoder.defaultAbiCoder().encode(["address"], [lc(d) === lc(custom.customDeployer) ? custom.address : ethers.ZeroAddress]);
        }
      }
      if (sel === IFACE.erc20.getFunction("decimals").selector) return IFACE.erc20.encodeFunctionResult("decimals", [to === lc(W) ? 18 : 6]);
      return null;
    };
    const rpc = fakeChain({ views, codes: { [base.address]: "0x632c8958f650", [custom.address]: "0x632c8958f650" } });
    const [rb, rc] = [await inspectPool(rpc, base), await inspectPool(rpc, custom)];
    assert.equal(rb.ok, true, js(rb.reasons));
    assert.equal(rc.ok, true, js(rc.reasons));
    assert.equal(rb.isAlgebra && rc.isAlgebra, true);
  });
});

// =================================================================================================================
// 4. Multi-hub 3-hop cycles
// =================================================================================================================
describe("multi-hub 3-hop cycles (WHYPE / USDC / USD₮0 roots, rotations de-duplicated)", () => {
  // token order follows address order: KNTQ (0x0000..) < WHYPE (0x5555..) < UBTC (0x9fdb..) < USDC (0xb883..) < USDT0 (0xb8ce..)
  const pKC = meta("nest_KNTQ_USDC", KN, C, 18, 6, 3000);
  const pKW = meta("prjx_KNTQ_WHYPE", KN, W, 18, 18, 10000);
  const pWC = meta("prjx_WHYPE_USDC", W, C, 18, 6, 500);

  test("USDC -> KNTQ -> WHYPE -> USDC is discovered once, rooted in USDC, and its rotations are not repeated", () => {
    // KNTQ costs $1.90 on Nest but is worth $2.00 through WHYPE ($60): a 3-hop edge no 2-hop pair shows
    const sqrt = new Map([[pKC.address, sq(1.9, 18, 6)], [pKW.address, sq(2 / 60, 18, 18)], [pWC.address, sq(60, 18, 6)]]);
    const cycles = findCycles([pKC, pKW, pWC], sqrt, CYCLE_HUBS, 3);
    assert.equal(cycles.length, 1, js(cycles.map((c) => c.legs.map((l) => l.pool.label))));
    const [c] = cycles;
    assert.equal(lc(c.root), lc(C));
    assert.deepEqual(c.legs.map((l) => [l.from, l.to]), [[lc(C), lc(KN)], [lc(KN), lc(W)], [lc(W), lc(C)]]);
    assert.deepEqual(c.legs.map((l) => l.pool.label), ["nest_KNTQ_USDC", "prjx_KNTQ_WHYPE", "prjx_WHYPE_USDC"]);
    assert.ok(c.edgeBp > 300 && c.edgeBp < 450, `${c.edgeBp}`);
    // the v2.2 WHYPE-only search finds the same trade as the rotation WHYPE -> USDC -> KNTQ -> WHYPE
    const whypeOnly = findCycles([pKC, pKW, pWC], sqrt, W, 3);
    assert.equal(whypeOnly.length, 1);
    assert.equal(whypeOnly[0].key, c.key, "the same directed cycle (same canonical key)");
    assert.deepEqual(whypeOnly[0].legs.map((l) => l.from), [lc(W), lc(C), lc(KN)]);
  });

  test("a cycle without WHYPE (USDC / USD₮0 / UBTC) is found from a stable root; both directions are distinct trades", () => {
    const pBC = meta("bc", B, C, 8, 6, 500);
    const pBT = meta("bt", B, T, 8, 6, 500);
    const pCT = meta("ct", C, T, 6, 6, 100);
    const sqrt = new Map([[pBC.address, sq(60_000, 8, 6)], [pBT.address, sq(61_200, 8, 6)], [pCT.address, sq(1, 6, 6)]]);
    const all = findCycles([pBC, pBT, pCT], sqrt, CYCLE_HUBS, 3);
    assert.equal(all.length, 1, "only the profitable direction");
    assert.equal(lc(all[0].root), lc(C), "USDC is preferred over USD₮0 as the root");
    assert.equal(new Set(all.map((x) => x.key)).size, all.length);
    assert.equal(findCycles([pBC, pBT, pCT], sqrt, W, 3).length, 0, "the v2.2 WHYPE-rooted search could not see it");
    // with no edge filter both directions appear, each once
    const both = findCycles([pBC, pBT, pCT], sqrt, CYCLE_HUBS, -10_000);
    assert.equal(both.length, 2);
    assert.notEqual(both[0].key, both[1].key);
  });

  test("ranked by liquidity-weighted edge: a deep 50 bp cycle beats a shallow 300 bp one", () => {
    const shallow = [meta("s1", W, C, 18, 6, 500), meta("s2", W, T, 18, 6, 500), meta("s3", C, T, 6, 6, 100)];
    const deep = [meta("d1", W, C, 18, 6, 500), meta("d2", W, T, 18, 6, 500), meta("d3", C, T, 6, 6, 100)];
    const sqrt = new Map([
      [shallow[0].address, sq(60, 18, 6)], [shallow[1].address, sq(61.98, 18, 6)], [shallow[2].address, sq(1, 6, 6)],
      [deep[0].address, sq(60, 18, 6)], [deep[1].address, sq(60.43, 18, 6)], [deep[2].address, sq(1, 6, 6)],
    ]);
    const depth = new Map([...shallow.map((p) => [p.address, 20_000]), ...deep.map((p) => [p.address, 5_000_000])]);
    const ranked = findCycles([...shallow, ...deep], sqrt, CYCLE_HUBS, 3, { depthByAddr: depth });
    const top = ranked[0];
    assert.ok(top.legs.every((l) => l.pool.label.startsWith("d")), js(ranked.map((r) => [r.legs.map((l) => l.pool.label).join(">"), r.edgeBp, r.score])));
    const shallowRow = ranked.find((r) => r.legs.every((l) => l.pool.label.startsWith("s")));
    assert.ok(shallowRow.edgeBp > top.edgeBp, "the shallow cycle has the larger mid edge...");
    assert.ok(top.score > shallowRow.score, "...but the deep one carries more edge x depth");
    assert.equal(top.minLegDepthUsd, 5_000_000);
    const byEdge = findCycles([...shallow, ...deep], sqrt, CYCLE_HUBS, 3);
    assert.ok(byEdge[0].legs.every((l) => l.pool.label.startsWith("s")), "without depths: by edge, as in v2.2");
  });
});

// =================================================================================================================
// 5. Analytical + golden-section continuous sizer
// =================================================================================================================
describe("analytical + 2-round golden-section sizer ($25 - $250k)", () => {
  // profit(x) = x (e - x sum 1/D): the slippage model the seed assumes, priced in USDC (6 dp)
  const model = (e, invSum) => (usd) => usd * e - usd * usd * invSum;
  const toRaw = (usd) => BigInt(Math.round(usd * 1e6));
  const runSizer = async ({ e, depths, seedDepths, extra = {} }) => {
    const invSum = depths.reduce((s, d) => s + 1 / d, 0);
    const f = model(e, invSum);
    let inFlight = 0;
    let wave = 0;                                        // a wave = simulations in flight together = one round trip
    const peak = {};
    const s = await sizeArbBySimulation({
      build: (usd) => ({ label: `$${usd}`, usd }),
      simulate: async (c) => {
        if (inFlight === 0) wave += 1;
        inFlight += 1;
        peak[wave] = Math.max(peak[wave] || 0, inFlight);
        await new Promise((r) => setTimeout(r, 5));
        inFlight -= 1;
        const p = f(c.usd);
        return p > 0 ? { ok: true, profit: toRaw(p) } : { ok: true, profit: 0n };
      },
      x0Usd: analyticSeedUsd(e * 10_000, seedDepths, { minUsd: 25, maxUsd: 250_000 }),
      minUsd: 25,
      maxUsd: 250_000,
      ...extra,
    });
    const grid = [100, 300, 1000, 3000, 10_000].map((u) => ({ u, p: f(u) })).sort((a, b) => b.p - a.p)[0];
    return { s, f, grid, peak, waves: wave, opt: e / (2 * invSum) };
  };

  test("the seed is x* = e / (2 sum 1/D), clamped; an unknown depth seeds the middle of the range", () => {
    assert.ok(Math.abs(analyticSeedUsd(40, [40_000, 40_000], { minUsd: 25, maxUsd: 250_000 }) - 40) < 1e-6);
    assert.ok(Math.abs(analyticSeedUsd(100, [32e6, 32e6], { minUsd: 25, maxUsd: 250_000 }) - 80_000) < 1e-6);
    assert.equal(analyticSeedUsd(100, [1e12], { minUsd: 25, maxUsd: 250_000 }), 250_000);
    assert.equal(analyticSeedUsd(1, [10], { minUsd: 25, maxUsd: 250_000 }), 25);
    assert.equal(analyticSeedUsd(50, [null, 1e6], { minUsd: 25, maxUsd: 250_000 }), 2500);
    assert.equal(analyticSeedUsd(-5, [1e6], { minUsd: 25, maxUsd: 250_000 }), 2500);
    const pool = { token0: lc(W), token1: lc(C), decimals0: 18, decimals1: 6 };
    const s = sq(60, 18, 6);
    const L = 10n ** 18n;
    const d = poolDepthUsd(pool, s, L, (a) => (a === lc(C) ? { usd: 1 } : null));
    const viaToken0 = poolDepthUsd(pool, s, L, (a) => (a === lc(W) ? { usd: 60 } : null));
    assert.ok(Math.abs(d - viaToken0) / d < 1e-6, "virtual reserves x and y have equal value at the pool price");
    assert.equal(poolDepthUsd(pool, s, null, () => ({ usd: 1 })), null);
  });

  test("shallow spread (optimum $40, seed off by 2x): the sizer captures it; the $100-$10k grid only loses", async () => {
    const { s, f, grid, opt } = await runSizer({ e: 0.004, depths: [40_000, 40_000], seedDepths: [20_000, 20_000] });
    assert.ok(Math.abs(opt - 40) < 1e-9);
    assert.ok(s.best, "a profitable size was found");
    assert.ok(Math.abs(s.best.usd - 40) / 40 < 0.15, `sized at $${s.best.usd}`);
    assert.ok(f(s.best.usd) > 0.97 * f(opt), "within 3 % of the optimum profit");
    assert.ok(grid.p <= 0, `every grid size loses (best ${grid.u}: ${grid.p})`);
    assert.equal(s.rounds, 2);
    assert.ok(s.tried.length <= 7);
  });

  test("whale spread (optimum $80k, seed off by 2x): 2 rounds, 7 simulations at most, 4x the grid's best", async () => {
    const { s, f, grid, peak, waves, opt } = await runSizer({ e: 0.01, depths: [32e6, 32e6], seedDepths: [64e6, 64e6] });
    assert.ok(Math.abs(opt - 80_000) < 1e-6);
    assert.ok(f(s.best.usd) > 0.95 * f(opt), `$${s.best.usd}: ${f(s.best.usd)} vs ${f(opt)}`);
    assert.equal(grid.u, 10_000);
    assert.ok(f(s.best.usd) > 4 * grid.p, `continuous ${f(s.best.usd)} vs grid ${grid.p}`);
    assert.equal(s.rounds, 2);
    assert.ok(s.tried.length <= 7);
    const r1 = s.tried.filter((t) => t.round === 1);
    const r2 = s.tried.filter((t) => t.round === 2);
    assert.equal(r1.length, 4, "x0 = $160k: 0.25 / 0.6 / 1 / 1.8 / 3.5 x clamp to four distinct sizes");
    assert.equal(r2.length, 2);
    assert.equal(waves, 2, "two round trips in all");
    assert.equal(peak[1], r1.length, "every bracket point was in flight at once: one round trip");
    assert.equal(peak[2], 2, "both golden-section points together: the second round trip");
    assert.ok(s.best.call.sim.ok && s.best.call.sizeUsd === s.best.usd, "the sized call carries its simulation for chooseBest");
    for (const t of r1) assert.ok(t.usd >= 25 && t.usd <= 250_000);
    assert.deepEqual(ARB_BRACKET, [0.25, 0.6, 1, 1.8, 3.5]);
  });

  test("a profit still rising at the top bracket point extends toward the bound; sizes that revert probe below the bracket", async () => {
    const lin = await sizeArbBySimulation({
      build: (usd) => ({ usd }), simulate: async (c) => ({ ok: true, profit: toRaw(c.usd * 0.01) }), x0Usd: 1_000, minUsd: 25, maxUsd: 250_000,
    });
    assert.ok(lin.best.usd > 10_000, `extended past 3.5 x the seed (${lin.best.usd})`);
    assert.equal(lin.interval[1], 250_000);
    const shallowPool = await sizeArbBySimulation({
      build: (usd) => ({ usd }),
      simulate: async (c) => (c.usd > 1_000 ? { ok: false, reason: "SwapStepFailed" } : { ok: true, profit: toRaw(c.usd * 0.004) }),
      x0Usd: 250_000, minUsd: 25, maxUsd: 250_000,
    });
    assert.equal(shallowPool.tried.filter((t) => t.round === 1).every((t) => !t.sim.ok), true);
    assert.ok(shallowPool.best && shallowPool.best.usd <= 1_000, `found a size the pool can take (${shallowPool.best?.usd})`);
    const losses = await sizeArbBySimulation({ build: (usd) => ({ usd }), simulate: async () => ({ ok: true, profit: 0n }), x0Usd: 500, minUsd: 25, maxUsd: 250_000 });
    assert.equal(losses.best, null);
    assert.equal(losses.rounds, 1, "only losses: no second round trip");
  });

  test("inside the keeper: a 2-hop spread is sized continuously and chooseBest still separates executable from priced", async () => {
    const pA = meta("a", W, C, 18, 6, 500);
    const pB = meta("b", W, C, 18, 6, 500);
    // L = 5e17 is ~$3.9M of depth per pool: the analytical seed (~$8.7k) lands near the modelled optimum ($9k)
    const pools = { [pA.address]: { slot0: slot0Of(sq(60, 18, 6)), liquidity: 5n * 10n ** 17n }, [pB.address]: { slot0: slot0Of(sq(60.6, 18, 6)), liquidity: 5n * 10n ** 17n } };
    // the pool flash borrows WHYPE; the profit is concave in the notional with its peak near the analytical seed
    const sims = (fn, args) => {
      if (fn !== "executeV3FlashArb") return 0n;
      const usd = (Number(args[2]) / 1e18) * 60;
      const p = usd * 0.009 - (usd * usd) / 2e6;
      return p > 0 ? BigInt(Math.floor(p * 1e6)) : 0n;
    };
    const stats = {};
    const rpc = fakeChain({ exec: VIRTUAL_EXECUTOR, sims, views: wooViews({ pools }), stats });
    const { k } = mkKeeper({ rpc });
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    k.state.pools = [pA, pB];
    const r = await k.scanArb(gctx(), k.pricer({ HYPE: 60 }));
    assert.equal(r.opportunity.kind, "V3_FLASH_ARB");
    assert.equal(r.opportunity.executable, true);
    const sz = r.opportunity.sizing;
    assert.equal(sz.rounds, 2);
    assert.ok(sz.points.length <= 7);
    assert.ok(Math.abs(sz.bestUsd - 9_000) / 9_000 < 0.35, `peak at $9,000; sized at $${sz.bestUsd}`);
    assert.ok(stats.eth_estimateGas <= 3, "only the top 3 sized calls are gas-estimated");
  });
});

// =================================================================================================================
// 6. HyperLend full backfill through the index RPC, 3-hop liquidation exits
// =================================================================================================================
describe("HyperLend v3.6 backfill through the index RPC and 3-hop liquidation exits", () => {
  const primary = () => ({ batch: async () => [], call: async (m) => { throw new Error(`the scan RPC must not serve ${m} here`); } });
  function indexChain({ maxRange = Infinity, borrows = [], failAll = false } = {}) {
    const calls = [];
    return {
      calls,
      batch: async () => [],
      call: async (method, params) => {
        if (method !== "eth_getLogs") throw new Error(`index rpc: unexpected ${method}`);
        const f = Number(BigInt(params[0].fromBlock));
        const t = Number(BigInt(params[0].toBlock));
        assert.equal(lc(params[0].address), lc(HYPERLEND.pool));
        assert.deepEqual(params[0].topics, [BORROW_TOPIC]);
        calls.push([f, t]);
        if (failAll || t - f + 1 > maxRange) throw new Error("query returned more than 10000 results / block range too large");
        return borrows.filter(([b]) => b >= f && b <= t).map(([, u]) => ({ topics: [BORROW_TOPIC, ethers.zeroPadValue(rand(), 32), ethers.zeroPadValue(u, 32)] }));
      },
    };
  }
  const users = [lc(rand()), lc(rand()), lc(rand())];
  const env = { APEX_HYPERLEND_START_BLOCK: "1000", APEX_HYPERLEND_LOG_CHUNK_BLOCKS: "200000", APEX_LOG_CHUNK_BLOCKS: "500" };

  test("ranges halve on errors and grow back, the whole history is indexed on the index RPC, and the cursor persists atomically", async () => {
    const idx = indexChain({ maxRange: 50_000, borrows: [[1_000, users[0]], [150_000, users[1]], [299_999, users[2]], [150_001, users[0]]] });
    const cachePath = path.join(tmp("hl"), "borrowers_cache.json");
    const { k } = mkKeeper({ rpc: primary(), indexRpc: idx, env, cachePath });
    k.loadBorrowerCache();
    const r = await k.refreshBorrowers(300_000);
    assert.equal(r.complete, true, js(r));
    assert.equal(r.via, "indexRpc");
    assert.equal(r.start, 1000);
    assert.equal(idx.calls[0][0], 1000, "starts at the HyperLend v3.6 start block, not head - 300k");
    assert.deepEqual(idx.calls.slice(0, 3).map(([f, t]) => t - f + 1), [200_000, 100_000, 50_000], "halved twice, then served");
    assert.ok(r.errors >= 3, `${r.errors}`);
    // calls 3-6 are four clean 50k ranges; the 7th asks for 100k (clipped at the head: 201,000..300,000), is refused,
    // and the run finishes on 50k ranges
    assert.deepEqual(idx.calls[6], [201_000, 300_000], "after 4 clean ranges the range doubles back");
    assert.ok(idx.calls.slice(2).filter((_, i) => i !== 4).every(([f, t]) => t - f + 1 <= 50_000), "every served range fits the endpoint");
    assert.deepEqual([...k.state.borrowers].sort(), [...users].sort());
    const cache = JSON.parse(fs.readFileSync(cachePath, "utf-8"));
    assert.equal(cache.schema, "APEX_HYPERLEND_BORROWERS_V2");
    assert.equal(lc(cache.pool), lc(HYPERLEND.pool));
    assert.equal(cache.start_block, 1000);
    assert.equal(cache.last_block, 300_000);
    assert.deepEqual([...cache.borrowers].sort(), [...users].sort());
    assert.ok(!fs.existsSync(`${cachePath}.tmp`), "written through a temp file and renamed");
    assert.equal(HYPERLEND_START_BLOCK, 779_363);
    assert.equal(loadConfig({}).hyperlendStartBlock, 779_363);
    assert.equal(loadConfig({}).hyperlendLogChunkBlocks, 200_000);

    // restart: resumes from the persisted cursor, nothing below it is scanned again
    const idx2 = indexChain({ maxRange: 50_000 });
    const k2 = mkKeeper({ rpc: primary(), indexRpc: idx2, env, cachePath }).k;
    k2.loadBorrowerCache();
    assert.equal(k2.state.lastBlockIndexed, 300_000);
    assert.deepEqual([...k2.state.borrowers].sort(), [...users].sort());
    await k2.refreshBorrowers(310_000);
    assert.equal(idx2.calls[0][0], 300_001);
    assert.ok(idx2.calls.every(([f]) => f > 300_000));
  });

  test("behind after a run with progress: the next run starts on the next scan; a dead index RPC waits APEX_INDEX_EVERY_MS", async () => {
    let t = 5_000_000;
    const slow = indexChain({ maxRange: 1_000 });
    const { k } = mkKeeper({ rpc: primary(), indexRpc: slow, env, now: () => t });
    const r = await k.refreshBorrowers(300_000);
    assert.equal(r.requests, 64, "a bounded run");
    assert.ok(r.behind > 0 && !r.complete);
    assert.equal(k.state.hlIndexContinue, true);
    t += 1_000;
    assert.equal(k.kickBorrowerIndex(300_000), true, "continues without waiting a minute");
    await k.state.borrowerIndexing;
    const dead = indexChain({ failAll: true });
    const d = mkKeeper({ rpc: primary(), indexRpc: dead, env, now: () => t }).k;
    const rd = await d.refreshBorrowers(300_000);
    assert.equal(rd.indexed, true);
    assert.ok(rd.lastError);
    assert.equal(d.state.hlIndexContinue, false);
    assert.ok(dead.calls.length <= 10, `halving to the floor, then stop (${dead.calls.length} requests)`);
    t += 1_000;
    assert.equal(d.kickBorrowerIndex(300_000), false, "a failing endpoint is not hammered every scan");
  });

  test("without an index RPC: only the last APEX_INDEX_BACKFILL_BLOCKS on the scan RPC, 20 requests a run; a legacy cache keeps its borrowers", async () => {
    const scanRpc = indexChain({ maxRange: 500 });
    const { k } = mkKeeper({ rpc: scanRpc, env: { ...env, APEX_INDEX_BACKFILL_BLOCKS: "100000" } });
    const r = await k.refreshBorrowers(300_000);
    assert.equal(r.via, "rpc");
    assert.equal(scanRpc.calls[0][0], 200_000);
    assert.ok(r.requests <= 20);

    const cachePath = path.join(tmp("legacy"), "borrowers_cache.json");
    fs.writeFileSync(cachePath, js({ borrowers: [users[0], "not-an-address"], last_block: 52_000_000 }));
    const idx = indexChain();
    const k2 = mkKeeper({ rpc: primary(), indexRpc: idx, env, cachePath }).k;
    k2.loadBorrowerCache();
    assert.deepEqual(k2.state.borrowers, [users[0]], "legacy borrowers kept (malformed entries dropped)");
    assert.equal(k2.state.lastBlockIndexed, 0);
    assert.match(k2.state.hlCacheNote, /LEGACY/);
    await k2.refreshBorrowers(5_000);
    assert.equal(idx.calls[0][0], 1000, "a legacy cursor (head - 300k) is re-indexed from the start block once");
  });

  test("planLiquidation: kHYPE collateral against USD₮0 debt exits kHYPE -> WHYPE -> USDC -> USD₮0 (findRoutesMulti, 3 hops)", async () => {
    const pKW = meta("prjx_kHYPE_WHYPE", W, K, 18, 18, 100);
    const pWC = meta("prjx_WHYPE_USDC_500", W, C, 18, 6, 500);
    const pCT = meta("prjx_USDC_USDT0", C, T, 6, 6, 100);
    const user = lc(rand());
    const DP = lc(rand());
    const OR = lc(rand());
    const views = (to, data) => {
      if (to === DP) {
        const [asset] = AAVE_DATA.decodeFunctionData("getUserReserveData", data);
        const isK = lc(asset) === lc(K);
        return AAVE_DATA.encodeFunctionResult("getUserReserveData", [isK ? 100n * E18 : 0n, 0n, isK ? 0n : 5_000n * E6, 0n, 0n, 0n, 0n, 0n, isK]);
      }
      if (to === OR) {
        const [asset] = AAVE_ORACLE.decodeFunctionData("getAssetPrice", data);
        return AAVE_ORACLE.encodeFunctionResult("getAssetPrice", [lc(asset) === lc(K) ? 62n * 10n ** 8n : 10n ** 8n]);
      }
      return null;
    };
    const { k } = mkKeeper({ rpc: fakeChain({ views }), env: { APEX_MORPHO_ADDRESS: "none" } });
    k.state.pools = [pKW, pWC, pCT];
    k.state.reserves = [K, T];
    k.state.dataProvider = DP;
    k.state.oracle = OR;
    k.state.decimals.set(lc(K), 18);
    k.state.decimals.set(lc(T), 6);
    assert.equal(findRoute(k.state.pools, K, T).length, 0, "the v2.2 two-hop router found no exit: NO_ROUTE");
    const plan = await k.planLiquidation({ user, healthFactor: 9n * 10n ** 17n });
    assert.ok(plan.calls.length > 0, plan.reason);
    const steps = plan.calls[0].args[0].swapBackSteps;
    assert.deepEqual(steps.map((s) => [lc(s.tokenIn), lc(s.tokenOut)]), [[lc(K), lc(W)], [lc(W), lc(C)], [lc(C), lc(T)]]);
    assert.deepEqual(steps.map((s) => s.zeroForOne), [false, true, true], "direction from each pool's token order");
    assert.deepEqual(steps.map((s) => s.target), [pKW.address, pWC.address, pCT.address]);
    assert.equal(plan.calls[0].args[0].collateralAsset, K);
    assert.equal(plan.calls[0].args[0].debtAsset, T);
    assert.equal(plan.calls[0].profitToken, T);
  });
});

describe("simulation revert reasons", () => {
  test("a plain Error(string) keeps its message (Morpho's 'transferFrom reverted' / 'position is healthy'), a Panic its code", async () => {
    const STR = new ethers.Interface(["error Error(string)", "error Panic(uint256)"]);
    let next = null;
    const rpc = fakeChain({ exec: VIRTUAL_EXECUTOR, sims: () => next });
    const { k } = mkKeeper({ rpc });
    k.state.exec = { address: VIRTUAL_EXECUTOR, from: rand(), overrides: null, virtual: true };
    const args = [rand(), W, E18, { minProfit: MAX_U, steps: [] }];
    next = Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Error", ["transferFrom reverted"]) });
    assert.deepEqual(await k.simulate("executeMorphoFlashArb", args), { ok: false, reason: "REVERT: transferFrom reverted" });
    next = Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Error", ["position is healthy"]) });
    assert.match((await k.simulate("executeMorphoFlashArb", args)).reason, /healthy/, "what the Morpho sizer's abort matches");
    next = Object.assign(new Error("execution reverted"), { data: STR.encodeErrorResult("Panic", [0x11]) });
    assert.equal((await k.simulate("executeMorphoFlashArb", args)).reason, "PANIC: 0x11");
    next = Object.assign(new Error("execution reverted"), { data: XI.encodeErrorResult("SwapStepFailed", [0]) });
    assert.equal((await k.simulate("executeMorphoFlashArb", args)).reason, "SwapStepFailed");
    next = 5n;
    assert.deepEqual(await k.simulate("executeMorphoFlashArb", args), { ok: true, profit: 5n });
  });
});

// =================================================================================================================
// 7. Budget calibration warning, shipped defaults
// =================================================================================================================
describe("budget calibration and shipped defaults", () => {
  test("calibrates a positive gas budget at startup and describes an explicitly low fixed budget", async () => {
    const c = loadConfig({});
    const w = budgetCalibrationWarning({ ...c, maxDailyGasHype: 0.5 }, 66);
    assert.match(w, /^BUDGET_CALIBRATION/);
    assert.match(w, /\$33\.00/);
    assert.match(w, />= 3\.79/, "names the gas budget that would let the $250 priority budget bind");
    assert.equal(budgetCalibrationWarning({ maxDailyGasHype: 10, maxDailyPrioritySpendUsd: 250 }, 66), null, "calibrated: no warning");
    assert.equal(budgetCalibrationWarning(c, null), null, "no price: nothing to judge by");
    assert.equal(budgetCalibrationWarning(c, Number.NaN), null);

    const logged = [];
    const rpc = fakeChain({ views: (to) => (to === lc(HYPERLEND.addressesProvider) ? PROVIDER.encodeFunctionResult("getPool", [HYPERLEND.pool]) : null) });
    const dir = tmp("warn");
    const k = createKeeper({
      rpc, config: loadConfig({ APEX_MORPHO_SCAN: "0" }), artifact: art, mids: async () => ({ HYPE: 66 }), stateDir: dir,
      borrowerCachePath: path.join(dir, "b.json"), poolsList: [], log: (m) => logged.push(m),
    });
    const info = await k.init();
    assert.equal(info.warnings.length, 0);
    assert.ok(!logged.some((m) => /WARNING BUDGET_CALIBRATION/.test(m)));
    assert.equal(info.armed, false);
    assert.equal(info.woofi.ok, false, "no router code on this chain: WOOFi off, startup continues");
    const calibrated = createKeeper({
      rpc, config: loadConfig({ APEX_MORPHO_SCAN: "0", APEX_MAX_DAILY_GAS_HYPE: "5" }), artifact: art, mids: async () => ({ HYPE: 66 }), stateDir: tmp("warn2"),
      borrowerCachePath: path.join(dir, "b2.json"), poolsList: [], log: () => {},
    });
    assert.equal((await calibrated.init()).warnings.length, 0);
  });

  test("env.example documents every PR-M2 setting, loads, and still ships disarmed", () => {
    const env = fs.readFileSync(path.join(KIT, "env.example"), "utf-8");
    assert.match(env, /^APEX_DEPLOY_ARMED=0$/m);
    assert.match(env, /^APEX_MEV_LIVE_ARMED=0$/m);
    for (const key of ["APEX_ARB_MIN_USD", "APEX_ARB_MAX_USD", "APEX_WOOFI_SCAN", "APEX_HYPERLEND_START_BLOCK", "APEX_HYPERLEND_LOG_CHUNK_BLOCKS", "APEX_INDEX_BACKFILL_BLOCKS"]) {
      assert.match(env, new RegExp(`^${key}=`, "m"), `${key} is documented`);
    }
    assert.match(env, /USD priority-budget parity/);
    const parsed = Object.fromEntries(env.split(/\r?\n/).filter((l) => /^[A-Z0-9_]+=/.test(l)).map((l) => [l.slice(0, l.indexOf("=")), l.slice(l.indexOf("=") + 1)]));
    const c = loadConfig(parsed);
    assert.equal(c.liveArmed, false);
    assert.equal(c.arbMinUsd, 25);
    assert.equal(c.arbMaxUsd, 250_000);
    assert.equal(c.woofiScan, true);
    assert.equal(c.hyperlendStartBlock, 779_363);
    assert.throws(() => loadConfig({ APEX_ARB_MIN_USD: "500", APEX_ARB_MAX_USD: "100" }), /APEX_ARB_MIN_USD/);
    assert.equal(loadConfig({ APEX_WOOFI_SCAN: "0" }).woofiScan, false);
  });
});
