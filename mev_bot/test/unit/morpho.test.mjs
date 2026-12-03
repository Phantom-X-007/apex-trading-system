// Kit v2.1 (PR 2): the Morpho Blue liquidation scanner.
//   - pure Morpho math (liquidation incentive, accrual, health, liquidate() conversions, market ids) and the route /
//     sizing helpers;
//   - end to end on an in-process EVM: a Morpho Blue mock with the real liquidate() math and interest accrual, a
//     depth-limited pool and the sealed executor at a virtual address. The keeper indexes the positions from logs, finds
//     the liquidatable one, sizes it by simulate-and-bisect (the full size reverts in the shallow pool), prices it, and a
//     real deployment captures exactly the simulated profit. Also: interest accrual alone making a position
//     liquidatable, an oracle feed update re-reading a market, Multicall3, the persisted cursor and adaptive log ranges.
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { ethers } from "ethers";
import { hre, executorArtifact, deploy, deployMock, mockArtifacts } from "../helpers.mjs";
import { rpcFromEip1193, TOKENS } from "../../hyperevm_common.mjs";
import { createKeeper, loadConfig, virtualExecutorOverrides, poolStep } from "../../keeper_engine.mjs";
import {
  WAD, liquidationIncentiveFactor, wTaylorCompounded, accrue, positionHealth, liquidationBySeized, liquidationByShares,
  maxLiquidation, marketId, findRoutesMulti, sizeBySimulation, toAssetsUp, MULTICALL3, MORPHO_MARKETS, positionKeyOfLog,
} from "../../morpho_scanner.mjs";

const E = (n, d = 18) => ethers.parseUnits(String(n), d);

describe("Morpho Blue math", () => {
  test("liquidation incentive factor matches research F (and the 1.15 cap)", () => {
    const lif = (l) => Number(liquidationIncentiveFactor(E(l))) / 1e18;
    assert.ok(Math.abs(lif(0.77) - 1.0741138560687433) < 1e-12);
    assert.ok(Math.abs(lif(0.625) - 1.1267605633802817) < 1e-12);
    assert.ok(Math.abs(lif(0.86) - 1.0438413361169103) < 1e-12);
    assert.equal(liquidationIncentiveFactor(E(0.3)), E(1.15), "capped");
  });

  test("interest accrues as Morpho compounds it (three-term Taylor of e^(rt) - 1)", () => {
    assert.equal(wTaylorCompounded(0n, 1000n), 0n);
    const r = (E(0.1) / 31_536_000n);                      // 10 % APR per second
    const m = { totalSupplyAssets: E(1_200_000, 6), totalSupplyShares: 0n, totalBorrowAssets: E(1_000_000, 6), totalBorrowShares: E(1_000_000, 12), lastUpdate: 1_000n, fee: 0n };
    const a = accrue(m, r, 1_000n + 31_536_000n);
    const grown = Number(a.totalBorrowAssets) / Number(m.totalBorrowAssets) - 1;
    assert.ok(Math.abs(grown - (Math.exp(0.1) - 1)) < 1e-4, `${grown}`);
    assert.equal(a.totalSupplyAssets - m.totalSupplyAssets, a.totalBorrowAssets - m.totalBorrowAssets, "suppliers earn the interest");
    assert.deepEqual(accrue(m, r, 999n), m, "no accrual backwards in time");
    assert.deepEqual(accrue(m, null, 5_000n), m, "no rate, no accrual (the scanner then skips the market)");
  });

  test("health: exactly at the limit is healthy, one more wei of debt is liquidatable (Morpho _isHealthy)", () => {
    const mkt = { totalBorrowAssets: E(1000, 6), totalBorrowShares: E(1000, 12) };
    const price = E(50, 24);                                 // 1 collateral (18 dp) = 50 loan (6 dp)
    const lltv = E(0.8);
    const pos = { borrowShares: E(800, 12), collateral: E(20) };   // max borrow 20 x 50 x 0.8 = 800
    const h = positionHealth(pos, mkt, price, lltv);
    assert.equal(h.maxBorrow, E(800, 6));
    assert.ok(h.borrowAssets <= h.maxBorrow + 1n);
    const over = positionHealth({ ...pos, borrowShares: pos.borrowShares + E(1, 9) }, mkt, price, lltv);
    assert.equal(over.liquidatable, true);
    assert.ok(over.hfWad < WAD);
    assert.equal(toAssetsUp(1n, 1n, E(1, 6)), 1n, "rounds up, never down");
  });

  test("liquidate() conversions: seize <-> repay agree, the full close uses the shares and bad debt seizes all collateral", () => {
    const mkt = { totalBorrowAssets: E(39_000, 6), totalBorrowShares: E(39_000, 12) };
    const price = E(50, 24);
    const lif = liquidationIncentiveFactor(E(0.77));
    const byShares = liquidationByShares(E(10_000, 12), mkt, price, lif);
    const bySeized = liquidationBySeized(byShares.seizedAssets, mkt, price, lif);
    assert.ok(bySeized.repaidShares >= E(10_000, 12) - E(1, 6) && bySeized.repaidShares <= E(10_000, 12) + E(1, 6));
    assert.ok(Math.abs(Number(byShares.seizedAssets) / 1e18 - (10_000 * 1.0741138560687433) / 50) < 1e-6);
    const full = maxLiquidation({ borrowShares: E(39_000, 12), collateral: E(1000) }, mkt, price, lif);
    assert.equal(full.mode, "shares");
    assert.equal(full.repaidShares, E(39_000, 12));
    const bad = maxLiquidation({ borrowShares: E(39_000, 12), collateral: E(100) }, mkt, price, lif);
    assert.equal(bad.mode, "seized");
    assert.equal(bad.seizedAssets, E(100));
  });

  test("market ids are keccak(abi.encode(params)): the real WHYPE/USDC@0.77 id from its on-chain params", () => {
    const id = marketId({
      loanToken: "0xb88339CB7199b77E23DB6E890353E22632Ba630f", collateralToken: "0x5555555555555555555555555555555555555555",
      oracle: "0x194FFF37872BAC3531a41fA5C426090ff84f4f31", irm: "0xD4a426F010986dCad727e8dd6eed44cA4A9b7483", lltv: E(0.77),
    });
    assert.equal(id, MORPHO_MARKETS.find((m) => m.label === "WHYPE/USDC@0.77").id);
    assert.equal(new Set(MORPHO_MARKETS.map((m) => m.id)).size, MORPHO_MARKETS.length);
    assert.ok(!MORPHO_MARKETS.some((m) => /AVLT|USR|limUSD|lstHYPE|beHYPE|wstHYPE|USDe|beat/i.test(m.label)), "F's skipped markets stay out");
  });
});

describe("launch lock", () => {
  test("the scanner module is sealed, every runtime module of the kit is sealed, and the seal is intact", async () => {
    const { SEALED_FILES, verifyLaunchLock } = await import("../../verify_launch_lock.mjs");
    assert.ok(SEALED_FILES.includes("mev_bot/morpho_scanner.mjs"));
    const kit = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
    for (const f of fs.readdirSync(kit).filter((x) => x.endsWith(".mjs"))) assert.ok(SEALED_FILES.includes(`mev_bot/${f}`), `${f} is not sealed`);
    const r = verifyLaunchLock({});
    assert.equal(r.ok, true, r.errors.join("; "));
    assert.equal(r.checkedFiles, SEALED_FILES.length);
  });
});

describe("routes and sizing", () => {
  const W = TOKENS.WHYPE.address.toLowerCase();
  const K = TOKENS.kHYPE.address.toLowerCase();
  const U = TOKENS.USDC.address.toLowerCase();
  const T = TOKENS.USDT0.address.toLowerCase();
  const p = (label, t0, t1, fee) => ({ label, address: ethers.Wallet.createRandom().address.toLowerCase(), token0: t0, token1: t1, feePpm: fee });
  const pools = [p("ramses_kw", W, K, 10), p("nest_kw", W, K, 100), p("prjx_wu", W, U, 500), p("ramses_ut", U, T, 19), p("prjx_wt", W, T, 500)];

  test("kHYPE -> USD₮0 finds the 3-hop USDC route and the 2-hop direct-WHYPE route, cheapest fee first, no pool reused", () => {
    const r = findRoutesMulti(pools, K, T, { limit: 10 });
    const labels = r.map((x) => x.map((l) => l.pool.label).join(">"));
    assert.ok(labels.includes("ramses_kw>prjx_wu>ramses_ut"));
    assert.ok(labels.includes("ramses_kw>prjx_wt"));
    assert.equal(labels[0], "ramses_kw>prjx_wt", "510 ppm before 529 ppm");
    for (const x of r) assert.equal(new Set(x.map((l) => l.pool.address)).size, x.length);
    assert.equal(findRoutesMulti(pools, K, T, { limit: 2 }).length, 2);
    assert.equal(findRoutesMulti(pools, K, T, { maxHops: 1 }).length, 0);
    assert.equal(findRoutesMulti(pools, K, TOKENS.UBTC.address).length, 0, "no route: the market is not planned");
    const steps = r[0].map((l) => poolStep(l.pool, l.from, l.to));
    assert.equal(steps[0].zeroForOne, false, "kHYPE is token1 of WHYPE/kHYPE");
    assert.equal(steps.at(-1).tokenOut, T);
  });

  test("simulate-and-bisect: sizes that revert are 'too large', and the interval below the first failure is bisected", async () => {
    const calls = [];
    const simAt = async (f) => {
      calls.push(f);
      return f <= 0.4 ? { ok: true, profit: BigInt(Math.round(f * 1e6)) } : { ok: false, reason: "REVERT: transferFrom" };
    };
    const r = await sizeBySimulation({ simAt, sizeAt: (f) => f, fractions: [1, 0.5, 0.2, 0.05], bisectSteps: 5 });
    assert.ok(r.best.f > 0.38 && r.best.f <= 0.4, `${r.best.f}`);
    assert.equal(r.tried.filter((t) => t.bisect).length, 5);
    assert.equal(r.tried.filter((t) => !t.ok && /transferFrom/.test(t.reason)).length >= 2, true);
    const aborted = await sizeBySimulation({ simAt: async () => ({ ok: false, reason: "REVERT: position is healthy" }), sizeAt: (f) => f, fractions: [1, 0.5], bisectSteps: 3, abortIf: (x) => /healthy/.test(x) });
    assert.equal(aborted.aborted, true);
    const none = await sizeBySimulation({ simAt: async () => ({ ok: false, reason: "x" }), sizeAt: (f) => f, fractions: [1], bisectSteps: 3 });
    assert.equal(none.best, null);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// End to end on an in-process EVM
// ---------------------------------------------------------------------------------------------------------------
describe("Morpho scanner end to end (in-process EVM, sealed executor bytecode)", () => {
  let H, provider, deployer, owner, operator, treasury, art, L, C, morpho, oracle, feed, pool, mp, id, users, dir;
  const PRICE = 50n * 10n ** 24n;                 // 1 C (18 dp) = 50 L (6 dp), scaled 1e36
  const lcs = (a) => String(a).toLowerCase();

  async function keeperFor({ markets, env = {}, indexRpc = null, cache = path.join(dir, "morpho_cache.json") } = {}) {
    const config = loadConfig({ APEX_MORPHO_ADDRESS: morpho.target, APEX_MORPHO_START_BLOCK: "0", APEX_MAX_DAILY_GAS_HYPE: "10", APEX_MIN_LIQ_DEBT_USD: "50", ...env });
    const k = createKeeper({
      rpc: rpcFromEip1193(H.network.provider), indexRpc, config, artifact: art, mids: async () => ({ HYPE: 50 }),
      stateDir: fs.mkdtempSync(path.join(dir, "k")), borrowerCachePath: path.join(dir, "b.json"), morphoCachePath: cache, poolsList: [],
      morphoMarkets: markets || [{ label: "C/L@0.77", id, oracle: "market" }],
    });
    const info = await k.init();
    k.state.pools = [{ label: "mock_C_L", address: lcs(pool.target), token0: lcs(C.target), token1: lcs(L.target), decimals0: 18, decimals1: 6, feePpm: 500, isAlgebra: false }];
    const v = virtualExecutorOverrides(art, [morpho.target, pool.target]);
    k.state.exec = { ...v, overrides: { ...v.overrides }, virtual: true };
    k.state.oraclePx.set(lcs(L.target), { usd: 1, decimals: 6, sym: "L" });
    k.state.oraclePx.set(lcs(C.target), { usd: 50, decimals: 18, sym: "C" });
    return { k, info };
  }

  before(async () => {
    H = hre();
    provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
    [deployer, owner, operator, treasury] = await Promise.all([0, 1, 2, 3].map((i) => provider.getSigner(i)));
    dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-morpho-"));
    art = executorArtifact();
    L = await deployMock(deployer, "MockERC20", ["Loan", "L", 6]);
    C = await deployMock(deployer, "MockERC20", ["Collateral", "C", 18]);
    feed = await deployMock(deployer, "MockFeed");
    oracle = await deployMock(deployer, "MockMorphoOracle", [PRICE, feed.target]);
    const irm = await deployMock(deployer, "MockIrm", [0]);
    morpho = await deployMock(deployer, "MockMorphoBlue");
    mp = { loanToken: L.target, collateralToken: C.target, oracle: oracle.target, irm: irm.target, lltv: E(0.77) };
    await (await morpho.createMarket(mp)).wait();
    id = marketId(mp);
    await (await C.mint(morpho.target, E(1_000_000))).wait();
    // A shallow exit: 20,000 L of depth at 49.9 L per C (oracle 50), 5 bp fee
    pool = await deployMock(deployer, "MockV3Pool", [C.target, L.target, 499n * 10n ** 5n, 500, 0]);
    await (await L.mint(pool.target, E(20_000, 6))).wait();
    await (await C.mint(pool.target, E(1000))).wait();
    users = [ethers.Wallet.createRandom().address, ethers.Wallet.createRandom().address, ethers.Wallet.createRandom().address];
    // U0 HF 0.987 ($39k debt), U1 HF 3.85, U2 HF 0.96 but $40 of debt (below APEX_MIN_LIQ_DEBT_USD)
    await (await morpho.setPosition(id, users[0], E(39_000, 6), E(1000))).wait();
    await (await morpho.setPosition(id, users[1], E(1_000, 6), E(100))).wait();
    await (await morpho.setPosition(id, users[2], E(40, 6), E(1))).wait();
  });

  test("indexes the positions from logs, finds the liquidatable one, sizes it by bisection and prices it on the sealed bytecode", async () => {
    const { k, info } = await keeperFor();
    assert.equal(info.morphoScanner.markets, 1, JSON.stringify(info.morphoScanner));
    assert.equal(info.morphoScanner.multicall, false, "no Multicall3 here: JSON-RPC batches");
    assert.equal(info.morphoScanner.oracleWatch, 1, "the oracle's BASE_FEED_1 is watched");
    const ev = await k.scanOnce();
    assert.equal(ev.morphoScan.known, 3);
    assert.equal(ev.morphoScan.positions, 3);
    assert.equal(ev.morphoScan.index.complete, true);
    assert.equal(ev.morphoLiquidatableNow, 1, "the $40 position is below the minimum debt");
    const o = ev.morphoOpportunity;
    assert.equal(o.kind, "MORPHO_LIQUIDATION", JSON.stringify(o));
    assert.equal(lcs(o.borrower), lcs(users[0]));
    assert.ok(Math.abs(o.hf - (1000 * 50 * 0.77) / 39_000) < 1e-4);
    const tried = o.sizing[0].tried;
    assert.ok(tried.some((t) => t.f === 1 && !t.ok), "the full close does not fit the 20k pool");
    assert.ok(tried.some((t) => t.f === 0.5 && !t.ok));
    assert.ok(o.fraction > 0.2 && o.fraction < 0.5, `bisected above the best ladder rung: ${o.fraction}`);
    assert.ok(o.profitUsd > 1000, `${o.profitUsd}`);
    assert.equal(o.bid.ok, true);
    assert.equal(ev.executionResult.status, "DRY_RUN_NOT_ARMED", "dry run: nothing is sent");
    const status = JSON.parse(fs.readFileSync(path.join(k.state.breaker.stateFile, "..", "keeper_status.json"), "utf-8"));
    assert.equal(status.morphoScanner.markets[0].sharesReconciled, true, "sum of position shares == market total");
    assert.equal(status.morphoScanner.markets[0].coverage, 1);
    const line = fs.readFileSync(path.join(k.state.breaker.stateFile, "..", "ws_events.jsonl"), "utf-8").trim().split("\n").pop();
    assert.equal(JSON.parse(line).morphoOpportunity.kind, "MORPHO_LIQUIDATION", "the event log carries the Morpho fields");
  });

  test("a real deployment captures exactly the profit the virtual executor simulated", async () => {
    const { k } = await keeperFor();
    const sum = await k.morpho.refresh({ head: await provider.getBlockNumber(), timestamp: (await provider.getBlock("latest")).timestamp, px: k.pricer({ HYPE: 50 }) });
    const plan = await k.morpho.plan(sum.targets[0], { simulate: k.simulate, poolStep });
    const call = plan.calls[0];
    assert.ok(call.sim.ok && call.sim.profit > 0n);
    const real = await deploy(owner, art, [await owner.getAddress(), await operator.getAddress(), await treasury.getAddress(), [morpho.target, pool.target]]);
    const before = await L.balanceOf(await treasury.getAddress());
    const args = [...call.args];
    args[5] = { ...args[5], minProfit: 1n };
    await (await real.connect(operator).executeMorphoLiquidation(...args)).wait();
    assert.equal((await L.balanceOf(await treasury.getAddress())) - before, call.sim.profit, "virtual == real, to the unit");
    const after = await morpho.position(id, users[0]);
    assert.ok(after.borrowShares > 0n, "a partial liquidation (the pool could not take the full size)");
  });

  test("an oracle feed update re-reads the market and a price move is caught in the same scan", async () => {
    const { k } = await keeperFor();
    await k.scanOnce();
    await (await feed.push(1)).wait();
    await (await oracle.setPrice(PRICE / 4n)).wait();           // U1: HF 3.85 -> 0.96
    const ev = await k.scanOnce();
    assert.ok(ev.morphoScan.triggers.some((t) => t.kind === "ORACLE_UPDATE_EVENT" && t.market === "C/L@0.77"), JSON.stringify(ev.morphoScan.triggers));
    assert.ok(ev.morphoScan.triggers.some((t) => t.kind === "ORACLE_PRICE_CHANGED"));
    assert.ok(ev.morphoLiquidatableNow >= 2, "the healthy position became liquidatable on the new price");
    await (await oracle.setPrice(PRICE)).wait();
  });

  test("interest accrual alone makes a position liquidatable; the scanner accrues it to the block timestamp", async () => {
    const rate = 3_838_980_000n;                                  // ~1 % per 30 days, per second (WAD)
    await (await L.mint(pool.target, E(20_000, 6))).wait();       // the previous test's liquidation drained the exit
    const irm2 = await deployMock(deployer, "MockIrm", [rate]);
    const mp2 = { ...mp, irm: irm2.target };
    await (await morpho.createMarket(mp2)).wait();
    const id2 = marketId(mp2);
    const u = ethers.Wallet.createRandom().address;
    await (await morpho.setPosition(id2, u, E(38_350, 6), E(1000))).wait();   // HF 1.0039 on stored totals
    await H.network.provider.request({ method: "evm_increaseTime", params: [30 * 86_400] });
    await H.network.provider.request({ method: "evm_mine", params: [] });
    const stored = await morpho.market(id2);
    const pos = await morpho.position(id2, u);
    const storedHealth = positionHealth({ borrowShares: pos.borrowShares, collateral: pos.collateral }, { totalBorrowAssets: stored.totalBorrowAssets, totalBorrowShares: stored.totalBorrowShares }, PRICE, E(0.77));
    assert.equal(storedHealth.liquidatable, false, "on stored totals the position looks healthy");
    const { k } = await keeperFor({ markets: [{ label: "C/L@0.77/accruing", id: id2, oracle: "fundamental" }], cache: path.join(dir, "m2.json") });
    const ev = await k.scanOnce();
    assert.equal(ev.morphoLiquidatableNow, 1, "with 30 days of interest it is liquidatable");
    assert.ok(ev.morphoOpportunity.hf < 1);
    assert.ok(ev.morphoOpportunity.profitUsd > 0, JSON.stringify(ev.morphoOpportunity).slice(0, 400));
    const st = k.morpho.status().markets[0];
    assert.ok(st.borrowApr > 0.11 && st.borrowApr < 0.13, `${st.borrowApr}`);
    assert.ok(st.accrualWatch, "exchange-rate markets report the accrual watch");
  });

  test("Multicall3 reads, a resumed cursor, and adaptive log ranges give the same book", async () => {
    // a restart resumes from the persisted cursor and known positions
    const cache = path.join(dir, "resume.json");
    const first = await keeperFor({ cache });
    await first.k.scanOnce();
    const head = await provider.getBlockNumber();
    const again = await keeperFor({ cache });
    assert.ok(again.info.morphoScanner.cursor >= head - 2 && again.info.morphoScanner.known === 3, JSON.stringify(again.info.morphoScanner));
    const ev = await again.k.scanOnce();
    assert.ok(ev.morphoScan.index.requests <= 1);
    assert.equal(ev.morphoScan.positions, 3);
    // a different market set is not trusted from the cache
    const other = await keeperFor({ cache, markets: [{ label: "x", id, oracle: "market" }, { label: "y", id: ethers.keccak256("0x01"), oracle: "market" }] });
    assert.equal(other.info.morphoScanner.known, 0);
    // Multicall3 at its canonical address
    await H.network.provider.request({ method: "hardhat_setCode", params: [MULTICALL3, mockArtifacts().MockMulticall3.deployedBytecode] });
    const mc = await keeperFor({ cache: path.join(dir, "mc.json") });
    assert.equal(mc.info.morphoScanner.multicall, true);
    const evMc = await mc.k.scanOnce();
    assert.equal(evMc.morphoScan.positions, 3);
    assert.equal(evMc.morphoLiquidatableNow, ev.morphoLiquidatableNow);
    // an index endpoint that refuses ranges over 1,000 blocks: the range halves until it is served
    await H.network.provider.request({ method: "hardhat_mine", params: ["0x1388"] });
    const base = rpcFromEip1193(H.network.provider);
    let refused = 0;
    const picky = {
      ...base,
      call: async (m, p) => {
        if (m === "eth_getLogs" && Number(BigInt(p[0].toBlock)) - Number(BigInt(p[0].fromBlock)) >= 1000) {
          refused += 1;
          throw new Error("query exceeds max block range 1000");
        }
        return base.call(m, p);
      },
    };
    const ad = await keeperFor({ cache: path.join(dir, "adaptive.json"), indexRpc: picky, env: { APEX_MORPHO_LOG_CHUNK_BLOCKS: "4000", APEX_MORPHO_INDEX_REQS_PER_SCAN: "40" } });
    // 5,000+ blocks behind with 4,000-block ranges: the first index runs in the background and the scan does not wait
    const evFirst = await ad.k.scanOnce();
    assert.equal(evFirst.morphoScan.index.background, true, JSON.stringify(evFirst.morphoScan.index));
    const bg = await ad.k.morpho.state.indexing;
    const evAd = await ad.k.scanOnce();
    assert.ok(refused >= 2, `refused ${refused}`);
    assert.equal(evAd.morphoScan.index.complete, true, JSON.stringify(evAd.morphoScan.index));
    assert.ok(bg.requests > 5 && bg.complete, `served in ranges of at most 1,000 blocks: ${JSON.stringify(bg)}`);
    assert.equal(evAd.morphoScan.known, 3);
    assert.ok(ad.k.morpho.status().indexErrors >= 2);
  });

  test("position events map to (market, borrower) for every event kind", async () => {
    const rc = await (await morpho.repayAll(id, users[1])).wait();
    const keys = rc.logs.map((l) => positionKeyOfLog({ topics: l.topics, data: l.data })).filter(Boolean);
    assert.deepEqual(keys, [`${lcs(id)}|${lcs(users[1])}`]);
    const { k } = await keeperFor({ cache: path.join(dir, "repaid.json") });
    const ev = await k.scanOnce();
    assert.equal(ev.morphoScan.known, 3);
    assert.equal(ev.morphoScan.positions, 2, "a fully repaid position leaves the book (it returns if it borrows again)");
  });
});
