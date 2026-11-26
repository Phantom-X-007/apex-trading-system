// Keeper engine v2: pure policy, breaker, config validation, the virtual-executor state overrides (checked against a
// real deployment on an in-process EVM), and Hyperliquid L1-action hashing (checked against ccxt's action_hash).
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { hre, executorArtifact, deploy, deployMock, poolStep as rawPoolStep, MAX } from "../helpers.mjs";
import {
  feePlan, minProfitFloor, findSpreads, findRoute, Breaker, loadConfig, virtualExecutorOverrides, usdToRaw, rawToUsd, v3ArbCall,
  smallBlockLimit, usdToRawCeil, createKeeper, findCycles,
} from "../../keeper_engine.mjs";
import { msgpackEncode, l1ActionHash, signL1Action, push4Selectors, SUPPORTED_CALLBACKS, TOKENS } from "../../hyperevm_common.mjs";
import { bigBlocksAction } from "../../hl_big_blocks.mjs";

const gwei = (n) => ethers.parseUnits(String(n), "gwei");

describe("fee and profit policy", () => {
  test("fee plan: the cap bounds the base-fee allowance, the priority fee sits on top, and a base fee above the cap refuses", () => {
    const ok = feePlan({ baseFeeWei: gwei(0.1), priorityWei: gwei(0.01), maxGasWei: gwei(2) });
    assert.equal(ok.ok, true);
    assert.equal(ok.maxFeePerGas, gwei(0.21));
    assert.equal(ok.baseAllowanceWei, gwei(0.2));
    const capped = feePlan({ baseFeeWei: gwei(1.5), priorityWei: gwei(0.5), maxGasWei: gwei(2) });
    assert.equal(capped.baseAllowanceWei, gwei(2), "the base-fee allowance never exceeds the configured cap");
    assert.equal(capped.maxFeePerGas, gwei(2.5), "v2.1: the bid is added on top of the capped allowance");
    assert.equal(capped.maxPriorityFeePerGas, gwei(0.5), "the whole bid stays payable (allowance >= base fee)");
    assert.equal(feePlan({ baseFeeWei: gwei(3), priorityWei: 0n, maxGasWei: gwei(2) }).ok, false);
  });

  test("minProfit floor never goes below 1.2x gas cost and keeps within the slack of the simulation", () => {
    assert.equal(minProfitFloor({ simulatedProfitRaw: 1000n, gasCostRaw: 100n, slack: 0.3 }), 700n);
    assert.equal(minProfitFloor({ simulatedProfitRaw: 1000n, gasCostRaw: 900n, slack: 0.3 }), 1081n, "gas dominates");
  });

  test("USD conversions respect token decimals (the v1 bug: one raw number for 8- and 18-decimal tokens)", () => {
    assert.equal(usdToRaw(1000, 8, 100_000), 1_000_000n);                  // $1,000 of BTC = 0.01 BTC = 1e6 sats
    assert.equal(usdToRaw(1000, 18, 40), 25n * 10n ** 18n);                 // $1,000 of HYPE at $40 = 25 WHYPE
    assert.ok(Math.abs(rawToUsd(1_000_000n, 8, 100_000) - 1000) < 1e-9);
  });
});

describe("opportunity search", () => {
  const W = TOKENS.WHYPE.address.toLowerCase();
  const B = TOKENS.UBTC.address.toLowerCase();
  const E = TOKENS.UETH.address.toLowerCase();
  const pool = (label, t0, t1, fee, algebra = false) => ({ label, address: ethers.Wallet.createRandom().address, token0: t0, token1: t1, feePpm: fee, isAlgebra: algebra });

  test("spreads below fees are reported but not executable; above fees the cheap pool is `lo`", () => {
    const p1 = pool("a", W, B, 3000);
    const p2 = pool("b", W, B, 3000);
    const s = (x) => BigInt(Math.round(Math.sqrt(x) * 2 ** 48)) * 2n ** 48n;
    const flat = findSpreads([p1, p2], new Map([[p1.address.toLowerCase(), s(1)], [p2.address.toLowerCase(), s(1.003)]]), 3);
    assert.equal(flat.candidates.length, 0);
    assert.equal(flat.all.length, 1);
    const wide = findSpreads([p1, p2], new Map([[p1.address.toLowerCase(), s(1.02)], [p2.address.toLowerCase(), s(1)]]), 3);
    assert.equal(wide.candidates.length, 1);
    assert.equal(wide.candidates[0].lo.label, "b", "lower sqrtP = token0 cheaper there = borrow from it");
    const call = v3ArbCall(wide.candidates[0], 10n ** 18n, 1n);
    assert.equal(call.fn, "executeV3FlashArb");
    assert.equal(call.args[1], false, "pay token1, receive token0 from the cheap pool");
    assert.equal(call.args[5].steps[0].zeroForOne, true, "sell token0 on the dear pool");
    assert.equal(call.profitToken, B);
  });

  test("routes: direct pair first, else two hops through WHYPE; step direction from token order", () => {
    const pWB = pool("wb", W, B, 3000);
    const pWE = pool("we", W, E, 2500, true);
    const direct = findRoute([pWB, pWE], W, B);
    assert.equal(direct.length, 1);
    assert.equal(direct[0][0].zeroForOne, true);
    const twoHop = findRoute([pWB, pWE], E, B);
    assert.equal(twoHop.length, 1);
    assert.deepEqual(twoHop[0].map((s) => s.kind), [2, 1], "Algebra leg then V3 leg");
    assert.equal(twoHop[0][0].zeroForOne, false, "UETH is token1 in WHYPE/UETH");
    assert.equal(findRoute([pWB], E, B).length, 0);
  });
});

describe("triangular cycles", () => {
  test("a mispriced WHYPE -> USDT0 -> UBTC -> WHYPE triangle is found; a consistent one is not", () => {
    const W = TOKENS.WHYPE.address.toLowerCase();
    const U = TOKENS.USDT0.address.toLowerCase();
    const B = TOKENS.UBTC.address.toLowerCase();
    const sq = (price, d0, d1) => BigInt(Math.round(Math.sqrt(price / 10 ** (d0 - d1)) * 2 ** 48)) * 2n ** 48n;
    // token order follows address order: WHYPE (0x55..) < UBTC (0x9f..) < USDT0 (0xb8..)
    const pWU = { label: "wu", address: ethers.Wallet.createRandom().address, token0: W, token1: U, decimals0: 18, decimals1: 6, feePpm: 500 };
    const pBU = { label: "bu", address: ethers.Wallet.createRandom().address, token0: B, token1: U, decimals0: 8, decimals1: 6, feePpm: 500 };
    const pWB = { label: "wb", address: ethers.Wallet.createRandom().address, token0: W, token1: B, decimals0: 18, decimals1: 8, feePpm: 3000 };
    const consistent = new Map([[pWU.address.toLowerCase(), sq(60, 18, 6)], [pBU.address.toLowerCase(), sq(60000, 8, 6)], [pWB.address.toLowerCase(), sq(0.001, 18, 8)]]);
    assert.equal(findCycles([pWU, pBU, pWB], consistent, W, 3).length, 0, "fees make a consistent triangle a loss");
    const skewed = new Map([[pWU.address.toLowerCase(), sq(61.5, 18, 6)], [pBU.address.toLowerCase(), sq(60000, 8, 6)], [pWB.address.toLowerCase(), sq(0.001, 18, 8)]]);
    const cyc = findCycles([pWU, pBU, pWB], skewed, W, 3);
    assert.equal(cyc.length, 1);
    assert.deepEqual(cyc[0].legs.map((l) => l.pool.label), ["wu", "bu", "wb"]);
    assert.ok(cyc[0].edgeBp > 100);
  });
});

describe("circuit breaker", () => {
  test("trips after N consecutive reverts, persists a HALT file, and a success resets the streak", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-breaker-"));
    const halt = path.join(dir, "HALT");
    const b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: halt });
    b.record({ status: "TX_REVERTED_ONCHAIN" });
    b.record({ status: "TX_REVERTED_ONCHAIN" });
    b.record({ status: "EXECUTED_PROFIT_CAPTURED" });
    assert.equal(b.consecutiveReverts, 0);
    for (let i = 0; i < 3; i++) b.record({ status: "TX_REVERTED_ONCHAIN" });
    assert.equal(b.canBroadcast().ok, false);
    assert.ok(fs.existsSync(halt), "the trip survives a restart");
    const fresh = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 18n, haltFile: halt });
    assert.equal(fresh.canBroadcast().ok, false, "a new process sees the HALT file");
    fs.rmSync(halt);
    assert.equal(fresh.canBroadcast().ok, true);
  });

  test("a stuck transaction trips immediately; the daily gas budget blocks and resets at UTC midnight", () => {
    let t = Date.parse("2026-11-25T23:59:00Z");
    const b = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 1000n, haltFile: null, now: () => t });
    b.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 1000n });
    assert.equal(b.canBroadcast().reason, "DAILY_GAS_BUDGET_SPENT");
    t = Date.parse("2026-11-26T00:00:01Z");
    assert.equal(b.canBroadcast().ok, true);
    b.record({ status: "TX_TIMEOUT" });
    assert.match(b.canBroadcast().reason, /not mined in time/);
  });
});

describe("review H1/H2/M5 regressions", () => {
  test("the small-block gas limit never rises with a big block in latest (H2)", () => {
    assert.equal(smallBlockLimit(30_000_000n), 3_000_000n);
    assert.equal(smallBlockLimit(2_000_000n), 2_000_000n);
    assert.equal(smallBlockLimit(0n), 3_000_000n);
    assert.throws(() => loadConfig({ APEX_MAX_TX_GAS: "3000000" }), /APEX_MAX_TX_GAS/);
  });

  test("gas costs round up, never down (H1 sub-bug)", () => {
    assert.ok(usdToRawCeil(0.0019, 8, 100_000) >= usdToRaw(0.0019, 8, 100_000));
    assert.equal(usdToRawCeil(0.0019, 8, 100_000), 2n);
  });

  test("a trade whose on-chain floor exceeds its simulated profit is never sent (H1)", async () => {
    const art = executorArtifact();
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-keeper-"));
    const rpc = { call: async () => { throw new Error("no network in this test"); }, batch: async () => [] };
    const k = createKeeper({ rpc, config: loadConfig({}), artifact: art, mids: async () => ({}), stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    k.state.armed = true;
    const gctx = { fees: { ok: true, maxFeePerGas: 1n, maxPriorityFeePerGas: 1n }, blockGasLimit: 3_000_000n, baseFeeWei: 1n };
    const r = await k.maybeExecute({ gasEstimated: true, fits: true, floorOk: false, minProfit: 3600n, profitRaw: 3550n, netUsd: 0.55 }, gctx);
    assert.equal(r.status, "SKIP_MIN_PROFIT_EXCEEDS_SIM");
  });

  test("deleting the HALT file resumes a tripped breaker; a zero daily budget blocks every send (M5)", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-breaker2-"));
    const halt = path.join(dir, "HALT");
    const b = new Breaker({ maxConsecutiveReverts: 1, maxDailyGasWei: 10n ** 18n, haltFile: halt, stateFile: path.join(dir, "s.json") });
    b.record({ status: "TX_REVERTED_ONCHAIN" });
    assert.equal(b.canBroadcast().ok, false);
    fs.rmSync(halt);
    assert.equal(b.canBroadcast().ok, true, "the owner deleted HALT: resume without a restart");
    const z = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 0n, haltFile: null });
    assert.match(z.canBroadcast().reason, /ZERO/);
    const p1 = new Breaker({ maxConsecutiveReverts: 9, maxDailyGasWei: 10n ** 18n, haltFile: null, stateFile: path.join(dir, "g.json") });
    p1.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 123n });
    const p2 = new Breaker({ maxConsecutiveReverts: 9, maxDailyGasWei: 10n ** 18n, haltFile: null, stateFile: path.join(dir, "g.json") });
    assert.equal(p2.dailyGasWei, 123n, "the day's gas survives a restart");
  });
});

describe("config", () => {
  test("defaults are safe and invalid numbers are refused (fail closed)", () => {
    const c = loadConfig({});
    assert.equal(c.liveArmed, false);
    assert.equal(c.maxTxGas, 2_500_000);
    assert.ok(c.arbSizesUsd.length > 0);
    assert.throws(() => loadConfig({ APEX_MAX_GAS_GWEI: "abc" }), /APEX_MAX_GAS_GWEI/);
    assert.throws(() => loadConfig({ APEX_MAX_TX_GAS: "50000000" }), /APEX_MAX_TX_GAS/);
    assert.throws(() => loadConfig({ APEX_EXECUTOR_ADDRESS: "0x123" }), /not an address/);
    assert.equal(loadConfig({ APEX_MEV_LIVE_ARMED: "true" }).liveArmed, false, "only the exact string 1 arms");
  });
});

describe("virtual executor (dry-run pricing of the sealed bytecode)", () => {
  let H, provider, owner, operator, treasury, lp;
  before(async () => {
    H = hre();
    provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
    [owner, operator, treasury, lp] = await Promise.all([0, 1, 2, 3].map((i) => provider.getSigner(i)));
  });

  test("state-override slots read back as operator, treasury, unpaused, unlocked and whitelisted", async () => {
    const art = executorArtifact();
    const wl = [ethers.Wallet.createRandom().address, ethers.Wallet.createRandom().address];
    const v = virtualExecutorOverrides(art, wl);
    await H.network.provider.request({ method: "hardhat_setCode", params: [v.address, art.deployedBytecode] });
    for (const [slot, val] of Object.entries(v.overrides[v.address].stateDiff)) {
      await H.network.provider.request({ method: "hardhat_setStorageAt", params: [v.address, slot, val] });
    }
    const ex = new ethers.Contract(v.address, art.abi, provider);
    assert.equal((await ex.operator()).toLowerCase(), v.from.toLowerCase());
    assert.notEqual(await ex.treasury(), ethers.ZeroAddress);
    assert.equal(await ex.paused(), false);
    for (const a of wl) assert.equal(await ex.whitelistedTarget(a), true);
    assert.equal(await ex.whitelistedTarget(ethers.Wallet.createRandom().address), false);
  });

  test("a virtual simulation prices exactly what a real deployment captures", async () => {
    const A = await deployMock(lp, "MockERC20", ["A", "A", 18]);
    const B = await deployMock(lp, "MockERC20", ["B", "B", 8]);
    const morpho = await deployMock(lp, "MockMorpho");
    const p1 = await deployMock(lp, "MockV3Pool", [A.target, B.target, 40000n, 3000, 0]);
    const p2 = await deployMock(lp, "MockV3Pool", [A.target, B.target, 40400n, 3000, 0]);
    for (const c of [morpho, p1, p2]) {
      await (await A.mint(c.target, 10n ** 24n)).wait();
      await (await B.mint(c.target, 10n ** 14n)).wait();
    }
    const art = executorArtifact();
    const wl = [morpho.target, p1.target, p2.target];
    const steps = [rawPoolStep(p2.target, A.target, B.target, true), rawPoolStep(p1.target, B.target, A.target, false)];
    const v = virtualExecutorOverrides(art, wl);
    const iface = new ethers.Interface(art.abi);
    const data = iface.encodeFunctionData("executeMorphoFlashArb", [morpho.target, A.target, 1000n * 10n ** 18n, { minProfit: MAX, steps }]);
    let simulated = null;
    try {
      await H.network.provider.request({ method: "eth_call", params: [{ from: v.from, to: v.address, data }, "latest", v.overrides] });
    } catch (err) {
      const d = err?.data?.data || err?.data;
      simulated = iface.parseError(typeof d === "string" ? d : d?.data).args[0];
    }
    assert.ok(simulated > 0n, "virtual simulation reverted with the profit");

    const real = await deploy(owner, art, [await owner.getAddress(), await operator.getAddress(), await treasury.getAddress(), wl]);
    const t0 = await A.balanceOf(await treasury.getAddress());
    await (await real.connect(operator).executeMorphoFlashArb(morpho.target, A.target, 1000n * 10n ** 18n, { minProfit: 1n, steps })).wait();
    assert.equal((await A.balanceOf(await treasury.getAddress())) - t0, simulated, "virtual == real, to the wei");
  });
});

describe("Hyperliquid L1 action signing (big-blocks toggle)", () => {
  test("msgpack and action hash match ccxt's action_hash byte for byte", () => {
    assert.equal(msgpackEncode(bigBlocksAction(true)).toString("hex"), "82a474797065ad65766d557365724d6f64696679ae7573696e67426967426c6f636b73c3");
    assert.equal(l1ActionHash(bigBlocksAction(true), 1764000000000), "0x40e380c9750eb20a951e6b3e7e933b43105521e2546201423aee903f0e5f5663");
    assert.equal(l1ActionHash(bigBlocksAction(false), 1764000000000), "0xbbb0c948e2f950f239264216453ff9f795447e4300426672eab6f80f1dba1048");
  });

  test("the phantom-agent signature recovers to the signing wallet", async () => {
    const w = ethers.Wallet.createRandom();
    const nonce = 1764000000123;
    const sig = await signL1Action(w, bigBlocksAction(true), nonce);
    const domain = { name: "Exchange", version: "1", chainId: 1337, verifyingContract: ethers.ZeroAddress };
    const types = { Agent: [{ name: "source", type: "string" }, { name: "connectionId", type: "bytes32" }] };
    const rec = ethers.verifyTypedData(domain, types, { source: "a", connectionId: l1ActionHash(bigBlocksAction(true), nonce) }, ethers.Signature.from(sig));
    assert.equal(rec, w.address);
  });
});

describe("pool bytecode callback scan", () => {
  test("finds PUSH4 selectors and maps the four supported callbacks", () => {
    const code = "0x6063" + "fa85398b" + "00";           // PUSH1 0x63 (data, skipped), then STOP...
    assert.equal(push4Selectors(code).has("0xfa85398b"), false, "PUSH1 data is not an opcode");
    const real = "0x63fa85398b5063deadbeef";
    const sels = push4Selectors(real);
    assert.ok(sels.has("0xfa85398b") && sels.has("0xdeadbeef"));
    assert.equal(SUPPORTED_CALLBACKS["0xfa85398b"], "hyperswapV3SwapCallback");
    assert.equal(Object.keys(SUPPORTED_CALLBACKS).length, 4);
  });
});
