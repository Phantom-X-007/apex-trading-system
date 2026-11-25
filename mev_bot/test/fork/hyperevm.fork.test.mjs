// ApexAtomicFlashExecutor v2 against REAL HyperEVM (chain 999) state, on a local hardhat fork. Nothing is signed or
// sent to the real chain: the fork only reads state from the RPC. Run: cd mev_bot && npm run test:fork
//   APEX_FORK_RPC   upstream RPC (default https://rpc.hyperliquid.xyz/evm)
//   APEX_FORK_BLOCK block to fork at (default latest - 3)
import { describe, test, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import { ethers } from "ethers";
import { hre, executorArtifact, deploy, deployMock, mockArtifacts, expectCustomError, poolStep, STEP_ALGEBRA, FLASH_AAVE, MAX } from "../helpers.mjs";
import { compileSources } from "../../compile_contract.mjs";

const UPSTREAM = process.env.APEX_FORK_RPC || "https://rpc.hyperliquid.xyz/evm";
const WHYPE = "0x5555555555555555555555555555555555555555";
const UBTC = "0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463";
const UETH = "0xBe6727B535545C67d5cAa73dEa54865B92CF7907";
const HYPERLEND_POOL = "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b";
const HYPERLEND_PROVIDER = "0x72c98246a98bfe64022a3190e7710e157497170c";
const PRJX_WHYPE_UBTC = "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525";
const HSWAP_WHYPE_UBTC = "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7";
const PRJX_WHYPE_UETH = "0xaf80230eB13222DB743C21762f65A046bb5F5437";
const NEST_WHYPE_UETH = "0x998007a512531d9081e116F85605C40d41Abd4f1";

const ERC20 = new ethers.Interface([
  "function balanceOf(address) view returns (uint256)",
  "function approve(address,uint256) returns (bool)",
  "function transfer(address,uint256) returns (bool)",
  "function deposit() payable",
  "function decimals() view returns (uint8)",
]);
const POOL = new ethers.Interface([
  "function supply(address asset,uint256 amount,address onBehalfOf,uint16 referralCode)",
  "function borrow(address asset,uint256 amount,uint256 interestRateMode,uint16 referralCode,address onBehalfOf)",
  "function getUserAccountData(address user) view returns (uint256 totalCollateralBase,uint256 totalDebtBase,uint256 availableBorrowsBase,uint256 currentLiquidationThreshold,uint256 ltv,uint256 healthFactor)",
]);
const PROVIDER = new ethers.Interface(["function getPriceOracle() view returns (address)"]);
const ORACLE = new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]);

const MOCK_ORACLE_SRC = `// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;
contract ForkMockOracle {
    uint256[64] private _gap;                       // keep clear of the replaced oracle's own storage slots
    mapping(address => uint256) private _px;
    function setPrice(address a, uint256 p) external { _px[a] = p; }
    function getAssetPrice(address a) external view returns (uint256) { return _px[a]; }
    function BASE_CURRENCY() external pure returns (address) { return address(0); }
    function BASE_CURRENCY_UNIT() external pure returns (uint256) { return 1e8; }
}`;

// Local proxy that retries the public RPC's rate-limit answers, so a fork's burst of state reads does not fail.
function startRetryProxy(upstream) {
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const c of req) chunks.push(c);
    const body = Buffer.concat(chunks).toString("utf-8");
    let out = null;
    for (let attempt = 0; attempt < 12; attempt++) {
      try {
        const r = await fetch(upstream, { method: "POST", headers: { "Content-Type": "application/json" }, body, signal: AbortSignal.timeout(20000) });
        const text = await r.text();
        if (r.status === 429 || text.includes("-32005") || text.includes("rate limited")) throw new Error("rate limited");
        out = text;
        break;
      } catch {
        await new Promise((s) => setTimeout(s, 150 * (attempt + 1)));
      }
    }
    res.writeHead(out ? 200 : 502, { "Content-Type": "application/json" });
    res.end(out || JSON.stringify({ jsonrpc: "2.0", id: null, error: { code: -32000, message: "upstream unavailable" } }));
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve({ server, url: `http://127.0.0.1:${server.address().port}` })));
}

let H, provider, owner, operator, treasury, whale, borrower, proxy, ex, I, swapper, baseSnap, tokens = {};
const gasReport = {};

async function rpc(method, params) {
  return H.network.provider.request({ method, params });
}

function erc20(addr, runner) {
  return new ethers.Contract(addr, ERC20, runner || provider);
}

async function fundWhype(signer, amountWei) {
  await rpc("hardhat_setBalance", [await signer.getAddress(), ethers.toQuantity(amountWei * 2n)]);
  await (await erc20(WHYPE, signer).deposit({ value: amountWei })).wait();
}

before(async () => {
  H = hre();
  proxy = await startRetryProxy(UPSTREAM);
  const head = Number(await new ethers.JsonRpcProvider(proxy.url, 999, { staticNetwork: true }).getBlockNumber());
  const blockNumber = process.env.APEX_FORK_BLOCK ? Number(process.env.APEX_FORK_BLOCK) : head - 3;
  await rpc("hardhat_reset", [{ forking: { jsonRpcUrl: proxy.url, blockNumber } }]);
  provider = new ethers.BrowserProvider(H.network.provider, undefined, { cacheTimeout: -1 });
  [owner, operator, treasury, whale, borrower] = await Promise.all([0, 1, 2, 3, 4].map((i) => provider.getSigner(i)));
  // Hardhat stamps new blocks from this PC's clock; if it runs behind chain time, HyperLend's interest math
  // (now - lastUpdateTimestamp) underflows. Start the fork's clock just after the forked block.
  const forked = await provider.getBlock("latest");
  await rpc("evm_setNextBlockTimestamp", [ethers.toQuantity(forked.timestamp + 60)]);
  console.log(`# forked HyperEVM at block ${blockNumber} (ts ${forked.timestamp}, local ${Math.floor(Date.now() / 1000)})`);

  const art = executorArtifact();
  ex = await deploy(owner, art, [
    await owner.getAddress(), await operator.getAddress(), await treasury.getAddress(),
    [HYPERLEND_POOL, PRJX_WHYPE_UBTC, HSWAP_WHYPE_UBTC, PRJX_WHYPE_UETH, NEST_WHYPE_UETH],
  ]);
  const dep = await provider.getTransactionReceipt(ex.deploymentTransaction().hash);
  gasReport.deploy = dep.gasUsed;
  I = ex.interface;
  swapper = await deployMock(whale, "PoolSwapper");
  tokens = { whype: erc20(WHYPE), ubtc: erc20(UBTC), ueth: erc20(UETH) };
  baseSnap = await rpc("evm_snapshot", []);
});

beforeEach(async () => {
  await rpc("evm_revert", [baseSnap]);
  baseSnap = await rpc("evm_snapshot", []);
});

after(async () => {
  console.log("# gas used:", JSON.stringify(Object.fromEntries(Object.entries(gasReport).map(([k, v]) => [k, Number(v)]))));
  proxy?.server.close();
});

// Push WHYPE down on `pool` by selling `amountWei` WHYPE into it (WHYPE is token0 in all four pools).
async function dumpWhype(pool, amountWei) {
  await fundWhype(whale, amountWei);
  await (await erc20(WHYPE, whale).transfer(swapper.target, amountWei)).wait();
  await (await swapper.swapExactIn(pool, true, amountWei, WHYPE)).wait();
}

async function simulateProfit(promise) {
  try {
    await promise;
  } catch (err) {
    const d = err?.data || err?.info?.error?.data;
    if (typeof d === "string" && d.length >= 10) {
      const p = I.parseError(d);
      if (p?.name === "InsufficientProfit") return p.args[0];
      return `reverted ${p ? p.name : d.slice(0, 10)}`;
    }
    return `reverted ${err.shortMessage || err.message}`.slice(0, 160);
  }
  return "did not revert";
}

const SMALL_BLOCK_SAFE_GAS = 2_500_000n;
const WH = 10n ** 18n;

/** Simulate each candidate (free: minProfit = MaxUint256) and return the most profitable one. */
async function ladder(label, candidates) {
  let best = null;
  const rows = [];
  for (const c of candidates) {
    const r = await simulateProfit(c.sim());
    rows.push(`${c.label}=${typeof r === "bigint" ? r.toString() : String(r).replace(/^reverted /, "rev:").slice(0, 28)}`);
    if (typeof r === "bigint" && r > 0n && c.gas) {
      try { c.gasUsedEst = await c.gas(r / 2n > 0n ? r / 2n : 1n); rows[rows.length - 1] += `(gas ${c.gasUsedEst})`; } catch { rows[rows.length - 1] += "(gas ?)"; }
    }
    const fits = !c.gasUsedEst || c.gasUsedEst < SMALL_BLOCK_SAFE_GAS;
    if (typeof r === "bigint" && r > 0n && fits && (!best || r > best.profit)) best = { ...c, profit: r };
  }
  console.log(`# ${label}: ${rows.join(" | ")} -> best ${best ? best.label : "none"}`);
  return best;
}

describe("HyperEVM fork: real pools, real HyperLend", () => {
  test("deploy gas: needs big blocks (over the 3M small-block limit)", () => {
    console.log(`# executor deploy gasUsed ${gasReport.deploy}`);
    assert.ok(gasReport.deploy > 3_000_000n, "if this ever fits a small block the big-block step can be skipped");
    assert.ok(gasReport.deploy < 30_000_000n);
  });

  test("live state: simulate both directions on the real UBTC pools; nothing changes", async () => {
    const bal0 = await tokens.ubtc.balanceOf(ex.target);
    for (const [pa, pb] of [[PRJX_WHYPE_UBTC, HSWAP_WHYPE_UBTC], [HSWAP_WHYPE_UBTC, PRJX_WHYPE_UBTC]]) {
      await ladder(`live ${pa.slice(0, 8)}->${pb.slice(0, 8)}`, [1n, 5n, 25n].map((n) => ({
        label: `${n}`,
        sim: () => ex.connect(operator).executeV3FlashArb.staticCall(pa, false, n * WH, WHYPE, UBTC, { minProfit: MAX, steps: [poolStep(pb, WHYPE, UBTC, true)] }),
      })));
    }
    assert.equal(await tokens.ubtc.balanceOf(ex.target), bal0);
    assert.equal(await tokens.ubtc.balanceOf(await treasury.getAddress()), 0n);
  });

  test("V3 flash arb ProjectX -> HyperSwap (hyperswapV3SwapCallback) captures a created spread", async () => {
    await dumpWhype(PRJX_WHYPE_UBTC, 6000n * WH);                   // ProjectX is deep (~55k WHYPE): push WHYPE well below HyperSwap
    const steps = [poolStep(HSWAP_WHYPE_UBTC, WHYPE, UBTC, true)];
    const best = await ladder("prjx->hswap", [1n, 3n, 10n, 30n, 100n].map((n) => ({
      label: `${n}`, n,
      sim: () => ex.connect(operator).executeV3FlashArb.staticCall(PRJX_WHYPE_UBTC, false, n * WH, WHYPE, UBTC, { minProfit: MAX, steps }),
      gas: (mp) => ex.connect(operator).executeV3FlashArb.estimateGas(PRJX_WHYPE_UBTC, false, n * WH, WHYPE, UBTC, { minProfit: mp, steps }),
    })));
    assert.ok(best, "some size must be profitable after a 400 WHYPE dump");
    const t0 = await tokens.ubtc.balanceOf(await treasury.getAddress());
    const rc = await (await ex.connect(operator).executeV3FlashArb(PRJX_WHYPE_UBTC, false, best.n * WH, WHYPE, UBTC, { minProfit: best.profit / 2n, steps })).wait();
    gasReport.v3FlashArb = rc.gasUsed;
    assert.equal((await tokens.ubtc.balanceOf(await treasury.getAddress())) - t0, best.profit, "realised = simulated");
    assert.equal(await tokens.ubtc.balanceOf(ex.target), 0n);
    assert.equal(await tokens.whype.balanceOf(ex.target), 0n);
    assert.ok(rc.gasUsed < SMALL_BLOCK_SAFE_GAS, `gas ${rc.gasUsed} must fit a small block`);
  });

  test("HyperLend flashLoanSimple arb (real Aave V3 fork, real premium)", async () => {
    await dumpWhype(PRJX_WHYPE_UBTC, 6000n * WH);
    const steps = [poolStep(HSWAP_WHYPE_UBTC, WHYPE, UBTC, true), poolStep(PRJX_WHYPE_UBTC, UBTC, WHYPE, false)];
    const best = await ladder("hyperlend flash", [1n, 3n, 10n, 30n, 100n].map((n) => ({
      label: `${n}`, n,
      sim: () => ex.connect(operator).executeAaveFlashArb.staticCall(HYPERLEND_POOL, WHYPE, n * WH, { minProfit: MAX, steps }),
    })));
    assert.ok(best);
    const t0 = await tokens.whype.balanceOf(await treasury.getAddress());
    const rc = await (await ex.connect(operator).executeAaveFlashArb(HYPERLEND_POOL, WHYPE, best.n * WH, { minProfit: best.profit / 2n, steps })).wait();
    gasReport.hyperlendFlashArb = rc.gasUsed;
    assert.equal((await tokens.whype.balanceOf(await treasury.getAddress())) - t0, best.profit);
    assert.ok(rc.gasUsed < SMALL_BLOCK_SAFE_GAS);
  });

  test("Algebra: flash from the real Nest pool, sell on ProjectX; Algebra step inside a HyperLend flash", async () => {
    await dumpWhype(NEST_WHYPE_UETH, 400n * WH);                    // WHYPE now cheap on Nest
    const steps = [poolStep(PRJX_WHYPE_UETH, WHYPE, UETH, true)];
    const best = await ladder("nest->prjx", [1n, 3n, 10n, 30n].map((n) => ({
      label: `${n}`, n,
      sim: () => ex.connect(operator).executeV3FlashArb.staticCall(NEST_WHYPE_UETH, false, n * WH, WHYPE, UETH, { minProfit: MAX, steps }),
      gas: (mp) => ex.connect(operator).executeV3FlashArb.estimateGas(NEST_WHYPE_UETH, false, n * WH, WHYPE, UETH, { minProfit: mp, steps }),
    })));
    assert.ok(best, "no Nest size both profitable and under the small-block gas cap");
    const rc = await (await ex.connect(operator).executeV3FlashArb(NEST_WHYPE_UETH, false, best.n * WH, WHYPE, UETH, { minProfit: best.profit / 2n, steps })).wait();
    gasReport.algebraFlashArb = rc.gasUsed;
    assert.ok(rc.gasUsed < SMALL_BLOCK_SAFE_GAS, `gas ${rc.gasUsed}`);

    await rpc("evm_revert", [baseSnap]);
    baseSnap = await rpc("evm_snapshot", []);
    await dumpWhype(NEST_WHYPE_UETH, 400n * WH);
    const steps2 = [poolStep(PRJX_WHYPE_UETH, WHYPE, UETH, true), poolStep(NEST_WHYPE_UETH, UETH, WHYPE, false, STEP_ALGEBRA)];
    const best2 = await ladder("hyperlend flash w/ Algebra step", [1n, 3n, 10n, 30n].map((n) => ({
      label: `${n}`, n,
      sim: () => ex.connect(operator).executeAaveFlashArb.staticCall(HYPERLEND_POOL, WHYPE, n * WH, { minProfit: MAX, steps: steps2 }),
      gas: (mp) => ex.connect(operator).executeAaveFlashArb.estimateGas(HYPERLEND_POOL, WHYPE, n * WH, { minProfit: mp, steps: steps2 }),
    })));
    assert.ok(best2);
    const rc2 = await (await ex.connect(operator).executeAaveFlashArb(HYPERLEND_POOL, WHYPE, best2.n * WH, { minProfit: best2.profit / 2n, steps: steps2 })).wait();
    assert.ok(rc2.gasUsed < SMALL_BLOCK_SAFE_GAS);
  });

  test("end-to-end HyperLend liquidation: open a position, drop the oracle price, liquidate with zero capital", async () => {
    const supply = 300n * WH;
    await fundWhype(borrower, supply);
    const pool = new ethers.Contract(HYPERLEND_POOL, POOL, borrower);
    await (await erc20(WHYPE, borrower).approve(HYPERLEND_POOL, supply)).wait();
    await (await pool.supply(WHYPE, supply, await borrower.getAddress(), 0)).wait();
    const oracleAddr = await new ethers.Contract(HYPERLEND_PROVIDER, PROVIDER, provider).getPriceOracle();
    const oracle = new ethers.Contract(oracleAddr, ORACLE, provider);
    const pxWhype = await oracle.getAssetPrice(WHYPE);
    const pxUbtc = await oracle.getAssetPrice(UBTC);
    const acct0 = await pool.getUserAccountData(await borrower.getAddress());
    const borrowSats = (acct0.availableBorrowsBase * 97n / 100n) * 10n ** 8n / pxUbtc;
    await (await pool.borrow(UBTC, borrowSats, 2, 0, await borrower.getAddress())).wait();

    const mo = compileSources({ "ForkMockOracle.sol": MOCK_ORACLE_SRC }).contracts["ForkMockOracle.sol"].ForkMockOracle;
    await rpc("hardhat_setCode", [oracleAddr, mo.deployedBytecode]);
    const mock = new ethers.Contract(oracleAddr, ["function setPrice(address,uint256)"], owner);
    await (await mock.setPrice(UBTC, pxUbtc)).wait();
    await (await mock.setPrice(WHYPE, pxWhype * 70n / 100n)).wait();
    const acct1 = await pool.getUserAccountData(await borrower.getAddress());
    console.log(`# borrower HF ${ethers.formatUnits(acct1.healthFactor, 18)} (debt ${borrowSats} sats UBTC)`);
    assert.ok(acct1.healthFactor < 10n ** 18n);

    const who = await borrower.getAddress();
    const plan = (cover, route, minProfit) => ({
      flashKind: FLASH_AAVE, flashLender: HYPERLEND_POOL, aavePool: HYPERLEND_POOL, collateralAsset: WHYPE, debtAsset: UBTC,
      borrower: who, debtToCover: cover, minProfit, swapBackSteps: [poolStep(route, WHYPE, UBTC, true)],
    });
    const cands = [];
    for (const [fl, frac] of [["1/2", 2n], ["1/4", 4n], ["1/10", 10n]]) {
      for (const [rl, route] of [["prjx", PRJX_WHYPE_UBTC], ["hswap", HSWAP_WHYPE_UBTC]]) {
        cands.push({ label: `${fl}@${rl}`, cover: borrowSats / frac, route, sim: () => ex.connect(operator).executeAaveLiquidation.staticCall(plan(borrowSats / frac, route, MAX)) });
      }
    }
    const best = await ladder("liquidation", cands);
    assert.ok(best, "a zero-capital liquidation must be profitable at some size/route");
    const t0 = await tokens.ubtc.balanceOf(await treasury.getAddress());
    const rc = await (await ex.connect(operator).executeAaveLiquidation(plan(best.cover, best.route, best.profit / 2n))).wait();
    gasReport.hyperlendLiquidation = rc.gasUsed;
    assert.equal((await tokens.ubtc.balanceOf(await treasury.getAddress())) - t0, best.profit);
    assert.equal(await tokens.whype.balanceOf(ex.target), 0n, "all seized collateral sold");
    const acct2 = await pool.getUserAccountData(who);
    assert.ok(acct2.totalDebtBase < acct1.totalDebtBase, "debt reduced");
    assert.ok(rc.gasUsed < SMALL_BLOCK_SAFE_GAS, `gas ${rc.gasUsed}`);
  });

  test("a non-operator still cannot touch the fork deployment", async () => {
    await expectCustomError(ex.connect(whale).executeAaveFlashArb(HYPERLEND_POOL, WHYPE, WH, { minProfit: 1n, steps: [] }), I, "Unauthorized");
  });
});
