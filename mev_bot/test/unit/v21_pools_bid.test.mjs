// Kit v2.1 (PR 1): the new factory round-trips (Ramses V3 by tick spacing, KittenSwap Algebra Integral custom pools)
// against a mock chain, the pool and token tables, and the owner's priority-fee bid rule (pure policy, the breaker's
// daily budgets, chooseBest pricing and maybeExecute charging a revert to the budgets).
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { executorArtifact } from "../helpers.mjs";
import { FACTORIES, POOLS, TOKENS, IFACE, inspectPool, factoryLookup, SUPPORTED_CALLBACKS } from "../../hyperevm_common.mjs";
import { priorityBid, feePlan, Breaker, loadConfig, createKeeper, tokenUsd } from "../../keeper_engine.mjs";

const gwei = (n) => ethers.parseUnits(String(n), "gwei");
const E18 = 10n ** 18n;
const W = TOKENS.WHYPE.address;
const K = TOKENS.kHYPE.address;
const U = TOKENS.USDC.address;
const T = TOKENS.USDT0.address;

// ---------------------------------------------------------------------------------------------------------------
// Mock chain: pools and factories answer eth_getCode / eth_call the way the real contracts do (a function a contract
// does not have reverts). Factories are JS lookups keyed by their real lookup arguments.
// ---------------------------------------------------------------------------------------------------------------
const CODE = {
  uniswap: "0x63fa461e3350",      // PUSH4 uniswapV3SwapCallback, POP
  algebra: "0x632c8958f650",      // PUSH4 algebraSwapCallback, POP
  none: "0x63deadbeef50",
};
const ERC20 = new ethers.Interface(["function decimals() view returns (uint8)"]);
const FUNCS = {
  getPoolFee: IFACE.univ3Factory.getFunction("getPool"),
  getPoolTs: IFACE.tickSpacingFactory.getFunction("getPool"),
  poolByPair: IFACE.algebraIntegralFactory.getFunction("poolByPair"),
  customPoolByPair: IFACE.algebraIntegralFactory.getFunction("customPoolByPair"),
};

function mockChain({ pools = {}, factories = {}, decimals = {} }) {
  const lc = (a) => String(a).toLowerCase();
  const P = Object.fromEntries(Object.entries(pools).map(([a, v]) => [lc(a), v]));
  const F = Object.fromEntries(Object.entries(factories).map(([a, v]) => [lc(a), v]));
  const D = Object.fromEntries(Object.entries(decimals).map(([a, v]) => [lc(a), v]));
  const calls = [];
  function answer(to, data) {
    const a = lc(to);
    const sel = data.slice(0, 10);
    calls.push({ to: a, sel });
    if (P[a]) {
      for (const fn of ["token0", "token1", "fee", "factory", "tickSpacing"]) {
        if (IFACE.pool.getFunction(fn).selector === sel) {
          if (P[a][fn] == null) throw new Error("execution reverted");
          return IFACE.pool.encodeFunctionResult(fn, [P[a][fn]]);
        }
      }
      throw new Error("execution reverted");
    }
    if (F[a]) {
      for (const [name, frag] of Object.entries(FUNCS)) {
        if (frag.selector !== sel || typeof F[a][name] !== "function") continue;
        const args = ethers.AbiCoder.defaultAbiCoder().decode(frag.inputs.map((i) => i.type), "0x" + data.slice(10));
        return ethers.AbiCoder.defaultAbiCoder().encode(["address"], [F[a][name](...args.map((x) => (typeof x === "string" ? lc(x) : x)))]);
      }
      throw new Error("execution reverted");
    }
    if (D[a] != null && sel === ERC20.getFunction("decimals").selector) return ERC20.encodeFunctionResult("decimals", [D[a]]);
    throw new Error("execution reverted");
  }
  const one = ([m, params]) => {
    try {
      if (m === "eth_getCode") return { ok: true, result: P[lc(params[0])]?.code ?? "0x" };
      if (m === "eth_call") return { ok: true, result: answer(params[0].to, params[0].data) };
      return { ok: false, error: { message: `unsupported ${m}` } };
    } catch (err) {
      return { ok: false, error: { message: err.message } };
    }
  };
  return {
    calls,
    batch: async (reqs) => reqs.map(one),
    call: async (m, p) => {
      const r = one([m, p]);
      if (!r.ok) throw new Error(r.error.message);
      return r.result;
    },
  };
}

const sorted = (a, b) => (a.toLowerCase() < b.toLowerCase() ? [a, b] : [b, a]);
const DEC = { [W]: 18, [K]: 18, [U]: 6, [T]: 6 };

describe("v2.1 factory round-trips (mock chain)", () => {
  const ramsesPool = POOLS.find((p) => p.label === "ramses_kHYPE_WHYPE");
  const kittenPool = POOLS.find((p) => p.label === "kitten_WHYPE_USDC");
  const [w0, k1] = sorted(W, K);
  const [w0b, u1] = sorted(W, U);
  const kittenBase = "0x12df9913e9e08453440e3c4b1ae73819160b513e";

  const ramsesFactory = (pools) => ({ getPoolTs: (a, b, ts) => pools[`${a}|${b}|${ts}`] || ethers.ZeroAddress });
  const kittenFactory = { poolByPair: (a, b) => (a === w0b.toLowerCase() && b === u1.toLowerCase() ? kittenBase : ethers.ZeroAddress),
    customPoolByPair: (d, a, b) => (d === kittenPool.customDeployer && a === w0b.toLowerCase() && b === u1.toLowerCase() ? kittenPool.address.toLowerCase() : ethers.ZeroAddress) };

  test("Ramses V3: the pool is found by getPool(t0, t1, int24 tickSpacing); the fee-keyed lookup would not find it", async () => {
    const rpc = mockChain({
      pools: { [ramsesPool.address]: { code: CODE.uniswap, token0: w0, token1: k1, fee: 10, factory: FACTORIES.ramses.address, tickSpacing: 1 } },
      factories: { [FACTORIES.ramses.address]: ramsesFactory({ [`${w0.toLowerCase()}|${k1.toLowerCase()}|1`]: ramsesPool.address.toLowerCase() }) },
      decimals: DEC,
    });
    const r = await inspectPool(rpc, ramsesPool);
    assert.equal(r.ok, true, JSON.stringify(r.reasons));
    assert.equal(r.tickSpacing, 1);
    assert.equal(r.callback, "uniswapV3SwapCallback");
    assert.ok(rpc.calls.some((c) => c.to === FACTORIES.ramses.address && c.sel === FUNCS.getPoolTs.selector), "asked by tick spacing");
    // The v2 lookup (getPool by fee) reverts on Ramses: the same pool under a univ3-kind factory entry is refused.
    const asUniv3 = factoryLookup({ ...FACTORIES.ramses, kind: "univ3" }, ramsesPool, { token0: w0, token1: k1, fee: 10, tickSpacing: 1 });
    const [rt] = await rpc.batch([asUniv3.req]);
    assert.equal(rt.ok, false, "getPool(t0, t1, uint24 fee) is not implemented by the Ramses factory");
  });

  test("Ramses V3: a factory that returns another pool, or an unreadable tick spacing, is refused (fail closed)", async () => {
    const other = ethers.Wallet.createRandom().address.toLowerCase();
    const wrong = mockChain({
      pools: { [ramsesPool.address]: { code: CODE.uniswap, token0: w0, token1: k1, fee: 10, factory: FACTORIES.ramses.address, tickSpacing: 1 } },
      factories: { [FACTORIES.ramses.address]: ramsesFactory({ [`${w0.toLowerCase()}|${k1.toLowerCase()}|1`]: other }) },
      decimals: DEC,
    });
    const r1 = await inspectPool(wrong, ramsesPool);
    assert.equal(r1.ok, false);
    assert.ok(r1.reasons.includes("factory round-trip does not return this pool"));
    const noTs = mockChain({
      pools: { [ramsesPool.address]: { code: CODE.uniswap, token0: w0, token1: k1, fee: 10, factory: FACTORIES.ramses.address, tickSpacing: null } },
      factories: { [FACTORIES.ramses.address]: ramsesFactory({}) },
      decimals: DEC,
    });
    const r2 = await inspectPool(noTs, ramsesPool);
    assert.equal(r2.ok, false);
    assert.ok(r2.reasons.some((x) => /tickSpacing unreadable/.test(x)), JSON.stringify(r2.reasons));
  });

  test("KittenSwap: a custom pool round-trips through customPoolByPair(pinned deployer, t0, t1); without the pin or with another deployer it is refused", async () => {
    const chain = () => mockChain({
      pools: { [kittenPool.address]: { code: CODE.algebra, token0: w0b, token1: u1, fee: 2018, factory: FACTORIES.kittenswap.address, tickSpacing: 10 } },
      factories: { [FACTORIES.kittenswap.address]: kittenFactory },
      decimals: DEC,
    });
    const ok = await inspectPool(chain(), kittenPool);
    assert.equal(ok.ok, true, JSON.stringify(ok.reasons));
    assert.equal(ok.isAlgebra, true, "priced through globalState");
    const unpinned = await inspectPool(chain(), { ...kittenPool, customDeployer: undefined });
    assert.equal(unpinned.ok, false, "poolByPair returns the base pool, not this custom one");
    assert.ok(unpinned.reasons.includes("factory round-trip does not return this pool"));
    const otherDeployer = await inspectPool(chain(), { ...kittenPool, customDeployer: ethers.Wallet.createRandom().address });
    assert.equal(otherDeployer.ok, false);
    const badPin = await inspectPool(chain(), { ...kittenPool, customDeployer: "0x1234" });
    assert.equal(badPin.ok, false);
    assert.ok(badPin.reasons.some((x) => /not an address/.test(x)));
  });

  test("KittenSwap: a base pool round-trips through poolByPair", async () => {
    const base = { label: "kitten_base", dex: "kittenswap", address: kittenBase };
    const rpc = mockChain({
      pools: { [kittenBase]: { code: CODE.algebra, token0: w0b, token1: u1, fee: 620, factory: FACTORIES.kittenswap.address, tickSpacing: 10 } },
      factories: { [FACTORIES.kittenswap.address]: kittenFactory },
      decimals: DEC,
    });
    assert.equal((await inspectPool(rpc, base)).ok, true);
  });

  test("unknown dex, unknown factory kind, a factory mismatch and an unsupported callback are all refused", async () => {
    const pools = { [kittenPool.address]: { code: CODE.algebra, token0: w0b, token1: u1, fee: 2018, factory: FACTORIES.kittenswap.address, tickSpacing: 10 } };
    const rpc = () => mockChain({ pools, factories: { [FACTORIES.kittenswap.address]: kittenFactory }, decimals: DEC });
    const unknownDex = await inspectPool(rpc(), { ...kittenPool, dex: "mystery" });
    assert.equal(unknownDex.ok, false);
    assert.ok(unknownDex.reasons.some((x) => /unknown dex/.test(x)));
    const mislabeled = await inspectPool(rpc(), { ...kittenPool, dex: "ramses" });
    assert.equal(mislabeled.ok, false);
    assert.ok(mislabeled.reasons.some((x) => /is not the expected ramses factory/.test(x)));
    assert.match(factoryLookup({ address: FACTORIES.ramses.address, kind: "curve" }, kittenPool, { token0: w0b, token1: u1 }).error, /unknown factory kind/);
    assert.match(factoryLookup(FACTORIES.projectx, kittenPool, { token0: w0b, token1: u1, fee: null }).error, /fee unreadable/);
    const noCb = mockChain({ pools: { [kittenPool.address]: { ...pools[kittenPool.address], code: CODE.none } }, factories: { [FACTORIES.kittenswap.address]: kittenFactory }, decimals: DEC });
    const r = await inspectPool(noCb, kittenPool);
    assert.equal(r.ok, false);
    assert.ok(r.reasons.some((x) => /no swap callback/.test(x)));
  });
});

describe("v2.1 address book", () => {
  test("every pool names a known factory; labels and addresses are unique; the Morpho swap-back legs are present", () => {
    const labels = new Set();
    const addrs = new Set();
    for (const p of POOLS) {
      assert.ok(FACTORIES[p.dex], `${p.label}: dex ${p.dex} has no factory`);
      assert.ok(ethers.isAddress(p.address), p.label);
      assert.ok(!labels.has(p.label) && !addrs.has(p.address.toLowerCase()), `duplicate ${p.label}`);
      labels.add(p.label);
      addrs.add(p.address.toLowerCase());
      if (FACTORIES[p.dex].kind === "algebra_integral" && p.customDeployer) assert.ok(ethers.isAddress(p.customDeployer));
    }
    for (const l of ["prjx_WHYPE_USDC_500", "prjx_WHYPE_USDC", "nest_WHYPE_USDC", "kitten_WHYPE_USDC", "ramses_USDC_USDT0", "nest_USDC_USDT0",
      "nest_kHYPE_WHYPE", "prjx_kHYPE_WHYPE", "ramses_kHYPE_WHYPE", "nest_UBTC_WHYPE", "ramses_UBTC_UETH", "prjx_USDC_USDT0", "nest_UBTC_USDC"]) {
      assert.ok(labels.has(l), `missing ${l}`);
    }
    assert.equal(Object.keys(SUPPORTED_CALLBACKS).length, 4, "no new callback: every added pool uses one the executor implements");
  });

  test("USDC is pegged; kHYPE has no HyperCore mid and is oracle-priced only (no price from the mids alone)", () => {
    assert.equal(TOKENS.USDC.decimals, 6);
    assert.deepEqual(tokenUsd(U, {}), { usd: 1, decimals: 6, sym: "USDC" });
    assert.equal(TOKENS.kHYPE.decimals, 18);
    assert.equal(TOKENS.kHYPE.hlCoin, null);
    assert.equal(tokenUsd(K, { HYPE: 60, kHYPE: 99 }), null, "never priced from a mid");
    assert.equal(TOKENS.kHYPE.oracle, "hyperlend");
  });
});

// ---------------------------------------------------------------------------------------------------------------
// Priority-fee bid
// ---------------------------------------------------------------------------------------------------------------
const BID = { bidShare: 0.3, floorWei: gwei(0.01), maxPerGasWei: gwei(50_000), maxSpendWei: 100n * E18, budgetWei: null, minProfitWei: E18 / 100n };

describe("priority-fee bid rule (owner decision 2026-11-26)", () => {
  test("the bid scales with the simulated net profit: 30 % of it, spread over the gas limit", () => {
    const a = priorityBid({ ...BID, netProfitWei: E18, gasLimit: 1_000_000n });
    const b = priorityBid({ ...BID, netProfitWei: 2n * E18, gasLimit: 1_000_000n });
    assert.equal(a.ok, true);
    assert.equal(a.perGasWei, gwei(300), "0.3 HYPE over 1M gas = 300 gwei");
    assert.equal(a.spendWei, (3n * E18) / 10n);
    assert.equal(a.limitedBy, "share");
    assert.equal(b.perGasWei, 2n * a.perGasWei, "twice the profit, twice the bid");
    assert.equal(a.netAfterWei, E18 - a.spendWei);
  });

  test("the share has a hard maximum of 0.85 (also in config), and the floor applies to tiny profits", () => {
    assert.equal(priorityBid({ ...BID, bidShare: 0.9, netProfitWei: E18, gasLimit: 1_000_000n }).perGasWei, gwei(850));
    assert.throws(() => loadConfig({ APEX_PRIORITY_BID_SHARE: "0.86" }), /APEX_PRIORITY_BID_SHARE/);
    const c = loadConfig({});
    assert.equal(c.priorityBidShare, 0.3);
    assert.equal(c.maxPrioritySpendUsd, 250);
    assert.throws(() => loadConfig({ APEX_PRIORITY_GWEI: "10", APEX_MAX_PRIORITY_GWEI: "5" }), /bid floor/);
    const tiny = priorityBid({ ...BID, netProfitWei: E18 / 10n, gasLimit: 3_000_000n, minProfitWei: 0n, bidShare: 0 });
    assert.equal(tiny.perGasWei, BID.floorWei);
    assert.equal(tiny.limitedBy, "floor");
  });

  test("caps hold: per gas, per transaction (APEX_MAX_PRIORITY_SPEND_USD) and today's budget", () => {
    const perGas = priorityBid({ ...BID, maxPerGasWei: gwei(100), netProfitWei: E18, gasLimit: 1_000_000n });
    assert.equal(perGas.perGasWei, gwei(100));
    assert.equal(perGas.limitedBy, "perGasCap");
    const perTx = priorityBid({ ...BID, maxSpendWei: E18 / 10n, netProfitWei: E18, gasLimit: 1_000_000n });
    assert.equal(perTx.spendWei, E18 / 10n);
    assert.equal(perTx.limitedBy, "perTxCap");
    const daily = priorityBid({ ...BID, budgetWei: E18 / 20n, netProfitWei: E18, gasLimit: 1_000_000n });
    assert.equal(daily.spendWei, E18 / 20n);
    assert.equal(daily.limitedBy, "dailyBudget");
    const spent = priorityBid({ ...BID, budgetWei: -5n, netProfitWei: E18, gasLimit: 1_000_000n });
    assert.equal(spent.ok, false, "a spent budget leaves less than the floor: no bid, nothing sent");
    assert.match(spent.reason, /PRIORITY_CAP_BELOW_FLOOR \(dailyBudget\)/);
  });

  test("never bids when the net after the bid is at or below the min-profit floor", () => {
    const min = E18 / 100n;
    assert.equal(priorityBid({ ...BID, netProfitWei: min, gasLimit: 1_000_000n }).ok, false, "net == floor before any bid");
    assert.equal(priorityBid({ ...BID, netProfitWei: 0n, gasLimit: 1_000_000n }).ok, false);
    assert.equal(priorityBid({ ...BID, netProfitWei: -E18, gasLimit: 1_000_000n }).ok, false);
    // The floor bid alone (0.01 gwei x 3M gas = 3e16 wei) would eat the whole margin: refused.
    const r = priorityBid({ ...BID, netProfitWei: min + gwei(0.01) * 3_000_000n - 1n, gasLimit: 3_000_000n });
    assert.equal(r.ok, false);
    assert.equal(r.reason, "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT");
    // A 30 % bid that would cut into the floor is lowered so the net stays above it.
    const lowered = priorityBid({ ...BID, netProfitWei: (min * 12n) / 10n, gasLimit: 1_000_000n });
    assert.equal(lowered.ok, true);
    assert.equal(lowered.limitedBy, "minProfit");
    assert.ok(lowered.netAfterWei > min);
  });

  test("property: across random inputs every bid stays within its caps and keeps the net above the floor", () => {
    let seed = 7;
    const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31);
    for (let i = 0; i < 2000; i++) {
      const p = {
        netProfitWei: BigInt(Math.floor(rnd() * 1e6)) * 10n ** 13n - 10n ** 17n,
        gasLimit: BigInt(100_000 + Math.floor(rnd() * 2_800_000)),
        bidShare: rnd() * 0.6,
        floorWei: gwei(0.01),
        maxPerGasWei: gwei(Math.floor(rnd() * 60_000)),
        maxSpendWei: BigInt(Math.floor(rnd() * 1e6)) * 10n ** 13n,
        budgetWei: rnd() < 0.3 ? null : BigInt(Math.floor(rnd() * 1e6)) * 10n ** 13n - 10n ** 16n,
        minProfitWei: BigInt(Math.floor(rnd() * 1e4)) * 10n ** 13n,
      };
      const r = priorityBid(p);
      if (!r.ok) continue;
      assert.ok(r.perGasWei >= p.floorWei);
      assert.ok(r.perGasWei <= p.maxPerGasWei);
      assert.ok(r.spendWei <= p.maxSpendWei);
      if (p.budgetWei != null) assert.ok(r.spendWei <= p.budgetWei);
      assert.ok(r.netAfterWei > p.minProfitWei);
      const share = Math.min(p.bidShare, 0.85);
      if (r.limitedBy !== "floor") assert.ok(Number(r.spendWei) <= share * Number(p.netProfitWei) * 1.000001 + Number(p.gasLimit), "never above the share");
    }
  });
});

describe("breaker: daily gas and priority budgets", () => {
  test("priority spend is charged, persisted, checked against the worst case and reset at UTC midnight", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-bid-"));
    let t = Date.parse("2026-11-26T23:59:00Z");
    const mk = () => new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: E18, haltFile: null, stateFile: path.join(dir, "s.json"), now: () => t });
    const b = mk();
    b.record({ status: "TX_REVERTED_ONCHAIN", gasWei: E18 / 4n, priorityWei: E18 / 5n });
    assert.equal(b.dailyGasWei, E18 / 4n, "a revert is charged to the gas budget");
    assert.equal(b.dailyPriorityWei, E18 / 5n, "and to the priority budget");
    assert.equal(b.consecutiveReverts, 1);
    const again = mk();
    assert.equal(again.dailyPriorityWei, E18 / 5n, "survives a restart");
    assert.deepEqual(again.left(E18 / 2n), { gasWei: (3n * E18) / 4n, priorityWei: (3n * E18) / 10n });
    assert.equal(again.room({ gasWei: (3n * E18) / 4n, priorityWei: 0n }).ok, true);
    assert.match(again.room({ gasWei: (3n * E18) / 4n + 1n }).reason, /DAILY_GAS_BUDGET/);
    assert.match(again.room({ gasWei: 1n, priorityWei: (3n * E18) / 10n + 1n, maxDailyPriorityWei: E18 / 2n }).reason, /DAILY_PRIORITY_BUDGET/);
    t = Date.parse("2026-11-27T00:00:01Z");
    assert.deepEqual(again.left(E18 / 2n), { gasWei: E18, priorityWei: E18 / 2n });
  });
});

// ---------------------------------------------------------------------------------------------------------------
// chooseBest and maybeExecute with the bid (fake RPC / fake provider: nothing leaves the process)
// ---------------------------------------------------------------------------------------------------------------
function simRpc(art, { profitByAmount, gas = 400_000n }) {
  const iface = new ethers.Interface(art.abi);
  return {
    batch: async () => [],
    call: async (method, params) => {
      if (method === "eth_estimateGas") return ethers.toQuantity(gas);
      if (method === "eth_call") {
        const tx = iface.parseTransaction({ data: params[0].data });
        const err = new Error("execution reverted");
        err.data = iface.encodeErrorResult("InsufficientProfit", [profitByAmount(tx.args[2]), tx.args[3].minProfit]);
        throw err;
      }
      throw new Error(`unexpected ${method}`);
    },
  };
}

function arbCall(amount, profitToken) {
  const step = { kind: 1, target: ethers.Wallet.createRandom().address, tokenIn: W, tokenOut: W, zeroForOne: true, sqrtPriceLimitX96: 0n, callData: "0x" };
  return { label: `amt${amount}`, fn: "executeMorphoFlashArb", args: [ethers.Wallet.createRandom().address, W, amount, { minProfit: 1n, steps: [step] }], profitToken };
}

describe("the bid inside the keeper", () => {
  const art = executorArtifact();
  const px = (a) => (String(a).toLowerCase() === W.toLowerCase() ? { usd: 50, decimals: 18 } : null);
  const gctx = (base = gwei(0.1)) => ({ baseFeeWei: base, blockGasLimit: 3_000_000n, fees: feePlan({ baseFeeWei: base, priorityWei: gwei(0.01), maxGasWei: gwei(2) }) });

  test("chooseBest bids 30 % of the net and charges it in the gas cost; twice the profit, twice the bid", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-cb-"));
    const config = loadConfig({ APEX_MAX_GAS_GWEI: "1000", APEX_MAX_DAILY_GAS_HYPE: "100", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10000", APEX_MAX_PRIORITY_SPEND_USD: "10000" });
    const rpc = simRpc(art, { profitByAmount: (amt) => amt });      // profit == amount, in WHYPE wei
    const k = createKeeper({ rpc, config, artifact: art, mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    k.state.exec = { address: ethers.Wallet.createRandom().address, from: ethers.Wallet.createRandom().address, overrides: null, virtual: true };
    const one = (await k.chooseBest([arbCall(E18 / 2n, W)], gctx(), px)).best;          // $25 profit
    const two = (await k.chooseBest([arbCall(E18, W)], gctx(), px)).best;          // $50 profit
    assert.equal(one.bid.ok, true);
    assert.equal(one.gasLimit, 480_000n, "1.2 x the estimate");
    const net1 = E18 / 2n - one.gasLimit * gwei(0.2);
    assert.equal(one.bid.perGasWei, (net1 * 3000n) / 10_000n / one.gasLimit);
    assert.ok(two.bid.perGasWei > one.bid.perGasWei * 2n - 10n && two.bid.perGasWei < one.bid.perGasWei * 2n + gwei(1));
    assert.equal(one.gasCostWei, one.gasLimit * (gwei(0.2) + one.bid.perGasWei), "the gas cost includes the bid");
    assert.ok(Math.abs(one.netUsd - (25 - (Number(one.gasCostWei) / 1e18) * 50)) < 1e-6);
    assert.ok(one.minProfit <= one.profitRaw && one.floorOk, "the on-chain floor covers 1.2 x gas with the bid and stays under the simulation");
  });

  test("with most of the daily priority budget spent, the bid is held to what remains", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-cb2-"));
    const k = createKeeper({ rpc: simRpc(art, { profitByAmount: (a) => a }), config: loadConfig({}), artifact: art, mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    k.state.exec = { address: ethers.Wallet.createRandom().address, from: ethers.Wallet.createRandom().address, overrides: null, virtual: true };
    k.state.breaker.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: ethers.parseEther("4.99"), priorityWei: ethers.parseEther("4.99") });
    const { best } = await k.chooseBest([arbCall(100n * E18, W)], gctx(), px);       // $5,000 profit
    assert.equal(best.bid.ok, true);
    assert.equal(best.bid.limitedBy, "dailyBudget");
    assert.ok(best.bid.spendWei <= ethers.parseEther("0.01"), "the bid fits the remaining priority budget");
  });

  test("a crash-day bid fits under the 500 gwei all-in cap", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-crash-bid-"));
    const config = loadConfig({});
    const k = createKeeper({ rpc: simRpc(art, { profitByAmount: (a) => a }), config, artifact: art,
      mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    k.state.exec = { address: ethers.Wallet.createRandom().address, from: ethers.Wallet.createRandom().address, virtual: true };
    const baseFeeWei = gwei(400);
    const gas = { baseFeeWei, blockGasLimit: 3_000_000n,
      fees: feePlan({ baseFeeWei, maxGasWei: gwei(config.maxGasGwei), priorityWei: 0n }) };
    const { best } = await k.chooseBest([arbCall(20n * E18, W)], gas, px);
    assert.equal(best.bid.perGasWei, gwei(100));
    assert.equal(best.gasCostWei, best.gasLimit * gwei(500));
  });

  test("maybeExecute sends the planned bid and charges a reverted transaction to both daily budgets", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-me-"));
    const config = loadConfig({ APEX_MAX_DAILY_GAS_HYPE: "5", APEX_MAX_DAILY_PRIORITY_SPEND_USD: "1000", APEX_MAX_CONSECUTIVE_REVERTS: "3" });
    let sent = null;
    const effPrice = gwei(0.1) + gwei(450);
    const provider = {
      getTransactionCount: async () => 7,
      getBalance: async () => 10n * E18,                                         // v2.2: the operator HYPE floor is checked
      broadcastTransaction: async (raw) => { sent = ethers.Transaction.from(raw); },
      getTransaction: async () => ({}),
      waitForTransaction: async () => ({ status: 0, gasUsed: 400_000n, gasPrice: effPrice, logs: [] }),
    };
    const signer = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    // v2.2: the send path reads a fresh head and re-simulates at "latest" right before signing (the profit is still there)
    const sim = simRpc(art, { profitByAmount: (amt) => amt });
    const rpc = {
      batch: async () => [],
      call: async (method, params) => (method === "eth_getBlockByNumber"
        ? { number: "0x10", timestamp: ethers.toQuantity(Math.floor(Date.now() / 1000)), baseFeePerGas: ethers.toQuantity(gwei(0.1)), gasLimit: "0x2dc6c0" }
        : sim.call(method, params)),
    };
    const k = createKeeper({ rpc, config, artifact: art, signer, provider, mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    k.state.exec = { address: ethers.Wallet.createRandom().address, from: signer.address, overrides: null, virtual: false };
    k.state.armed = true;
    const best = {
      ...arbCall(E18, W), gasEstimated: true, fits: true, floorOk: true, netUsd: 40, profitUsd: 70, hypeUsd: 50, minProfit: 10n ** 16n,
      profitRaw: E18, gasLimit: 500_000n, bid: { ok: true, perGasWei: gwei(450) },
    };
    const r = await k.maybeExecute(best, gctx());
    assert.equal(r.status, "TX_REVERTED_ONCHAIN");
    assert.equal(sent.maxPriorityFeePerGas, gwei(450), "the planned bid is the priority fee");
    assert.equal(sent.maxFeePerGas, gwei(0.2) + gwei(450), "min(2 x base, cap) + bid");
    assert.equal(sent.gasLimit, 500_000n);
    assert.equal(k.state.breaker.dailyGasWei, 400_000n * effPrice, "the revert's whole gas is charged");
    assert.equal(k.state.breaker.dailyPriorityWei, 400_000n * gwei(450), "and its bid is charged to the priority budget");
    assert.equal(k.state.breaker.consecutiveReverts, 1);
    assert.equal(r.priorityWei, (400_000n * gwei(450)).toString());
  });

  test("maybeExecute refuses a send whose worst case does not fit today's budgets, or that carries no bid plan", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-me2-"));
    const provider = { getTransactionCount: async () => { throw new Error("must not be reached"); } };
    const signer = new ethers.Wallet(ethers.Wallet.createRandom().privateKey);
    const mk = (env) => {
      const k = createKeeper({ rpc: { batch: async () => [], call: async () => { throw new Error("offline"); } }, config: loadConfig(env), artifact: art, signer, provider, mids: async () => ({}), stateDir: fs.mkdtempSync(path.join(dir, "k")), borrowerCachePath: path.join(dir, "b.json") });
      k.state.exec = { address: ethers.Wallet.createRandom().address, from: signer.address, overrides: null, virtual: false };
      k.state.armed = true;
      return k;
    };
    const best = { ...arbCall(E18, W), gasEstimated: true, fits: true, floorOk: true, netUsd: 40, profitUsd: 70, hypeUsd: 50, minProfit: 1n, profitRaw: E18, gasLimit: 500_000n, bid: { ok: true, perGasWei: gwei(450) } };
    // The signed bid needs 0.225 HYPE but the daily priority budget allows 0.2 HYPE at $50.
    assert.equal((await mk({ APEX_MAX_DAILY_PRIORITY_SPEND_USD: "10" }).maybeExecute(best, gctx())).status, "SKIP_DAILY_BUDGET");
    assert.equal((await mk({ APEX_MAX_DAILY_GAS_HYPE: "0" }).maybeExecute(best, gctx())).status, "BREAKER_BLOCKED");
    assert.equal((await mk({ APEX_MAX_DAILY_GAS_HYPE: "5" }).maybeExecute({ ...best, bid: { ok: false, reason: "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT" } }, gctx())).status, "SKIP_NO_BID");
  });
});
