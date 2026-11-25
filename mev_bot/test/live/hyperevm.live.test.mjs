// ApexAtomicFlashExecutor v2 against the REAL HyperEVM node (chain 999), read-only: every check is an eth_call with
// state overrides (the sealed runtime bytecode at a virtual address, a test oracle, an idle balance). Nothing is
// signed or sent. This covers what the hardhat fork cannot (HyperLend uses MCOPY; see hardhat.config.cjs).
// Run: cd mev_bot && npm run test:live      (APEX_HYPEREVM_RPC_URL overrides the public RPC)
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { ethers } from "ethers";
import { compileSources } from "../../compile_contract.mjs";
import { makeRpc, PUBLIC_RPC, TOKENS, HYPERLEND, POOLS, inspectPool, ROOT, MORPHO_BLUE } from "../../hyperevm_common.mjs";
import { virtualExecutorOverrides, poolStep, findRoute, FLASH_AAVE, FLASH_MORPHO, decodeAccountData } from "../../keeper_engine.mjs";
import { executorArtifact } from "../helpers.mjs";

const rpc = makeRpc(process.env.APEX_HYPEREVM_RPC_URL || PUBLIC_RPC, { retries: 10, timeoutMs: 15000 });
const MAX = ethers.MaxUint256;
const WHYPE = TOKENS.WHYPE.address;
const coder = ethers.AbiCoder.defaultAbiCoder();
const mapSlot = (key, slot) => ethers.keccak256(coder.encode(["address", "uint256"], [key, slot]));
const word = (n) => ethers.toBeHex(n, 32);

const HELPERS_SRC = `// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;
contract LiveMockOracle {
    uint256[64] private _gap;
    mapping(address => uint256) private _px;
    function getAssetPrice(address a) external view returns (uint256) { return _px[a]; }
    function getAssetsPrices(address[] calldata a) external view returns (uint256[] memory p) {
        p = new uint256[](a.length);
        for (uint256 i = 0; i < a.length; i++) p[i] = _px[a[i]];
    }
    function BASE_CURRENCY() external pure returns (address) { return address(0); }
    function BASE_CURRENCY_UNIT() external pure returns (uint256) { return 1e8; }
}
interface IT { function transfer(address, uint256) external returns (bool); }
contract GasProbe {
    function measure(address pool, bool zeroForOne, int256 amountIn, address tokenIn) external returns (uint256 used) {
        uint256 g = gasleft();
        (bool ok, bytes memory ret) = pool.call(abi.encodeWithSignature("swap(address,bool,int256,uint160,bytes)", address(this), zeroForOne, amountIn,
            zeroForOne ? uint160(4295128740) : uint160(1461446703485210103287273052203988822378723970341), abi.encode(tokenIn)));
        if (!ok) { assembly { revert(add(ret, 32), mload(ret)) } }
        used = g - gasleft();
    }
    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata d) external { _pay(a0, a1, d); }
    function algebraSwapCallback(int256 a0, int256 a1, bytes calldata d) external { _pay(a0, a1, d); }
    function hyperswapV3SwapCallback(int256 a0, int256 a1, bytes calldata d) external { _pay(a0, a1, d); }
    function _pay(int256 a0, int256 a1, bytes calldata d) internal {
        IT(abi.decode(d, (address))).transfer(msg.sender, a0 > 0 ? uint256(a0) : uint256(a1));
    }
}`;

const AAVE = {
  provider: new ethers.Interface(["function getPoolDataProvider() view returns (address)", "function getPriceOracle() view returns (address)"]),
  pool: new ethers.Interface(["function getReservesList() view returns (address[])", "function getUserAccountData(address) view returns (uint256,uint256,uint256,uint256,uint256,uint256)"]),
  data: new ethers.Interface(["function getUserReserveData(address,address) view returns (uint256,uint256,uint256,uint256,uint256,uint256,uint256,uint40,bool)"]),
  oracle: new ethers.Interface(["function getAssetPrice(address) view returns (uint256)"]),
};

let art, iface, helpers, pools, whitelist, v;

async function call(to, ifc, fn, args = [], overrides = null, from = undefined) {
  const params = [{ to, data: ifc.encodeFunctionData(fn, args), ...(from ? { from } : {}) }, "latest"];
  if (overrides) params.push(overrides);
  return ifc.decodeFunctionResult(fn, await rpc.call("eth_call", params));
}

/** eth_call the virtual executor; returns {profit} on InsufficientProfit, else {error}. */
async function simulate(fn, args, extra = {}) {
  const overrides = { ...v.overrides, ...extra };
  if (extra[v.address]) overrides[v.address] = { ...v.overrides[v.address], stateDiff: { ...v.overrides[v.address].stateDiff, ...extra[v.address].stateDiff } };
  try {
    await rpc.call("eth_call", [{ from: v.from, to: v.address, data: iface.encodeFunctionData(fn, args), gas: ethers.toQuantity(25_000_000) }, "latest", overrides]);
    return { error: "DID_NOT_REVERT" };
  } catch (err) {
    const d = typeof err?.data === "string" ? err.data : err?.data?.data;
    if (typeof d === "string" && d.length >= 10) {
      try {
        const p = iface.parseError(d);
        if (p?.name === "InsufficientProfit") return { profit: BigInt(p.args[0]), min: BigInt(p.args[1]) };
        return { error: p ? p.name : d.slice(0, 10), args: p?.args?.map(String) };
      } catch {
        return { error: `raw ${d.slice(0, 74)}` };
      }
    }
    return { error: `no revert data: ${String(err?.message).slice(0, 80)}` };
  }
}

before(async () => {
  art = executorArtifact();
  iface = new ethers.Interface(art.abi);
  helpers = compileSources({ "LiveHelpers.sol": HELPERS_SRC }).contracts["LiveHelpers.sol"];
  pools = [];
  for (const p of POOLS) pools.push(await inspectPool(rpc, p));
  assert.ok(pools.every((p) => p.ok), JSON.stringify(pools.filter((p) => !p.ok).map((p) => [p.label, p.reasons])));
  whitelist = [HYPERLEND.pool, MORPHO_BLUE, ...pools.map((p) => p.address)];
  v = virtualExecutorOverrides(art, whitelist);
  console.log(`# live chain ${Number(BigInt(await rpc.call("eth_chainId", [])))} block ${Number(BigInt(await rpc.call("eth_blockNumber", [])))}`);
});

describe("real HyperEVM node (read-only eth_call + state overrides)", () => {
  test("the virtual executor reads back operator/treasury/whitelist on the real node", async () => {
    const [op] = await call(v.address, iface, "operator", [], v.overrides);
    const [wl] = await call(v.address, iface, "whitelistedTarget", [HYPERLEND.pool], v.overrides);
    assert.equal(op.toLowerCase(), v.from.toLowerCase());
    assert.equal(wl, true);
  });

  test("HyperLend flashLoanSimple round-trip executes end to end (callback, real pools, repayment, settlement)", async () => {
    const steps = [poolStep(pools[1], WHYPE, TOKENS.UBTC.address), poolStep(pools[0], TOKENS.UBTC.address, WHYPE)];
    const plan = { minProfit: MAX, steps };
    // Without idle WHYPE the round trip cannot repay 1 WHYPE + 4 bp after two 0.3 % fees: it must revert before settling.
    const bare = await simulate("executeAaveFlashArb", [HYPERLEND.pool, WHYPE, 10n ** 18n, plan]);
    console.log(`# no idle balance: ${JSON.stringify(bare)}`);
    assert.ok(bare.error, "an unprofitable plan must revert");
    // With 10 idle WHYPE the repayment succeeds, so the call reaches _settle, which must report the LOSS as
    // InsufficientProfit(0, ...): proof that HyperLend called back, both real pools swapped and HyperLend pulled the repayment.
    const idle = { [WHYPE]: { stateDiff: { [mapSlot(v.address, 3)]: word(10n ** 19n) } } };
    const withIdle = await simulate("executeAaveFlashArb", [HYPERLEND.pool, WHYPE, 10n ** 18n, plan], idle);
    console.log(`# with 10 idle WHYPE: ${JSON.stringify(withIdle, (k, x) => (typeof x === "bigint" ? x.toString() : x))}`);
    assert.equal(withIdle.profit, 0n, "loss reported as zero profit by the settlement check");
    assert.equal(withIdle.min, MAX);
  });

  test("Morpho Blue flash loan (0 fee) round-trip executes end to end on the real singleton", async () => {
    const steps = [poolStep(pools[1], WHYPE, TOKENS.UBTC.address), poolStep(pools[0], TOKENS.UBTC.address, WHYPE)];
    const idle = { [WHYPE]: { stateDiff: { [mapSlot(v.address, 3)]: word(10n ** 19n) } } };
    const r = await simulate("executeMorphoFlashArb", [MORPHO_BLUE, WHYPE, 10n ** 18n, { minProfit: MAX, steps }], idle);
    console.log(`# Morpho flash round trip with idle WHYPE: ${JSON.stringify(r, (k, x) => (typeof x === "bigint" ? x.toString() : x))}`);
    assert.equal(r.profit, 0n, "Morpho called back, both pools swapped, Morpho pulled the repayment, settlement reported the loss");
  });

  test("swap gas on the real chain per pool and size (is any venue gas-toxic for small blocks?)", async () => {
    const probeAddr = "0x00000000000000000000000000000000a9e7feed";
    const probe = new ethers.Interface(helpers.GasProbe.abi);
    const rows = [];
    for (const p of pools) {
      for (const n of [1n, 10n, 30n]) {
        const amt = n * 10n ** 18n;
        const ov = { [probeAddr]: { code: helpers.GasProbe.deployedBytecode }, [WHYPE]: { stateDiff: { [mapSlot(probeAddr, 3)]: word(amt) } } };
        try {
          const [used] = await call(probeAddr, probe, "measure", [p.address, true, amt, WHYPE], ov);
          rows.push(`${p.label}@${n}=${used}`);
        } catch (err) {
          rows.push(`${p.label}@${n}=ERR(${String(err?.message).slice(0, 30)})`);
        }
      }
    }
    console.log(`# real swap gas (WHYPE in): ${rows.join(" | ")}`);
    const nums = rows.map((r) => Number(r.split("=")[1])).filter(Number.isFinite);
    assert.ok(nums.length >= 4, "at least most swaps measured");
    assert.ok(Math.max(...nums) < 2_500_000, "every measured single swap fits a small block");
  });

  test("zero-capital liquidation of a REAL HyperLend borrower, with the oracle overridden inside the call", async () => {
    const cachePaths = [process.env.APEX_BORROWER_CACHE, path.join(ROOT, "state/paper/hyperlend_keeper/borrowers_cache.json"), "C:/Users/User/apex-trading-system/state/paper/hyperlend_keeper/borrowers_cache.json"].filter(Boolean);
    let borrowers = [];
    for (const c of cachePaths) {
      try {
        borrowers = JSON.parse(fs.readFileSync(c, "utf-8")).borrowers || [];
        if (borrowers.length) break;
      } catch {
        // try the next location
      }
    }
    if (!borrowers.length) {
      console.log("# no borrower cache available: skipping (run the keeper once to index borrowers)");
      return;
    }
    const [dp] = await call(HYPERLEND.addressesProvider, AAVE.provider, "getPoolDataProvider");
    const [oracleAddr] = await call(HYPERLEND.addressesProvider, AAVE.provider, "getPriceOracle");
    const [reserves] = await call(HYPERLEND.pool, AAVE.pool, "getReservesList");
    const prices = {};
    for (const r of reserves) prices[r.toLowerCase()] = (await call(oracleAddr, AAVE.oracle, "getAssetPrice", [r]))[0];

    // Every cached borrower with WHYPE collateral and a debt we can route to (UBTC / UETH on the verified pools);
    // the one closest to liquidation is the target.
    const qualifying = [];
    const accts = [];
    for (let k = 0; k < borrowers.length; k += 30) {
      const chunk = borrowers.slice(k, k + 30);
      const res = await rpc.batch(chunk.map((b) => ["eth_call", [{ to: HYPERLEND.pool, data: AAVE.pool.encodeFunctionData("getUserAccountData", [b]) }, "latest"]]));
      res.forEach((r, n) => { const a = r.ok ? decodeAccountData(r.result) : null; if (a && a.debtBase > 0n) accts.push({ borrower: chunk[n], acct: a }); });
    }
    accts.sort((a, b2) => (a.acct.healthFactor < b2.acct.healthFactor ? -1 : 1));
    for (const { borrower: b, acct } of accts.slice(0, 25)) {
      const res = await rpc.batch(reserves.map((r) => ["eth_call", [{ to: dp, data: AAVE.data.encodeFunctionData("getUserReserveData", [r, b]) }, "latest"]]));
      const rows = res.map((r, n) => {
        if (!r.ok) return null;
        const d = AAVE.data.decodeFunctionResult("getUserReserveData", r.result);
        return { asset: reserves[n].toLowerCase(), col: BigInt(d[0]), debt: BigInt(d[1]) + BigInt(d[2]), colOn: d[8] };
      }).filter(Boolean);
      const col = rows.find((x) => x.asset === WHYPE.toLowerCase() && x.colOn && x.col > 0n);
      const debt = rows.filter((x) => x.debt > 0n && findRoute(pools, WHYPE, x.asset).length > 0).sort((a, b2) => (a.debt > b2.debt ? -1 : 1))[0];
      if (col && debt) qualifying.push({ borrower: b, acct, col, debt });
    }
    qualifying.sort((a, b2) => (a.acct.healthFactor < b2.acct.healthFactor ? -1 : 1));
    console.log(`# ${borrowers.length} cached borrowers, ${qualifying.length} with WHYPE collateral + UBTC/UETH debt; lowest HF ${qualifying[0] ? Number(qualifying[0].acct.healthFactor) / 1e18 : "n/a"}`);
    if (!qualifying.length) {
      console.log("# no cached borrower has WHYPE collateral with UBTC/UETH debt today: skipping");
      return;
    }
    const pick = qualifying[0];
    // Override the oracle with a settable one: every reserve at its real price, except the debt being repaid, raised until
    // the position is liquidatable (raising the debt price lowers HF whatever else the borrower holds).
    const mock = helpers.LiveMockOracle;
    let oracleOv = null;
    let acct = null;
    let mult = null;
    for (const m of [12n, 15n, 20n, 30n, 50n, 100n]) {
      const diff = {};
      for (const r of reserves) {
        const base = prices[r.toLowerCase()];
        diff[mapSlot(r, 64)] = word(r.toLowerCase() === pick.debt.asset ? (base * m) / 10n : base);
      }
      oracleOv = { [oracleAddr]: { code: mock.deployedBytecode, stateDiff: diff } };
      acct = decodeAccountData(await rpc.call("eth_call", [{ to: HYPERLEND.pool, data: AAVE.pool.encodeFunctionData("getUserAccountData", [pick.borrower]) }, "latest", oracleOv]));
      mult = Number(m) / 10;
      if (acct.healthFactor < 10n ** 18n) break;
    }
    console.log(`# borrower ${pick.borrower}: HF now ${Number(pick.acct.healthFactor) / 1e18}, with the debt asset's oracle price x${mult}: ${Number(acct.healthFactor) / 1e18}; debt asset ${pick.debt.asset}`);
    if (acct.healthFactor >= 10n ** 18n) {
      console.log("# still healthy even with the debt price x10: skipping");
      return;
    }
    const routes = findRoute(pools, WHYPE, pick.debt.asset);
    const erc = new ethers.Interface(["function balanceOf(address) view returns (uint256)"]);
    const [morphoDebtBal] = await call(pick.debt.asset, erc, "balanceOf", [MORPHO_BLUE]);
    const results = [];
    let best = null;
    for (const frac of [500n, 250n, 100n, 50n, 20n, 10n]) {
      const cover = (pick.debt.debt * frac) / 1000n;
      const sources = [[FLASH_AAVE, HYPERLEND.pool, "hyperlend"]];
      if (morphoDebtBal >= cover) sources.unshift([FLASH_MORPHO, MORPHO_BLUE, "morpho"]);
      for (const [kind, lender, tag] of sources) {
        for (const [ri, steps] of routes.entries()) {
          const plan = { flashKind: kind, flashLender: lender, aavePool: HYPERLEND.pool, collateralAsset: WHYPE, debtAsset: pick.debt.asset, borrower: pick.borrower, debtToCover: cover, minProfit: MAX, swapBackSteps: steps };
          const r = await simulate("executeAaveLiquidation", [plan], oracleOv);
          results.push(`${Number(frac) / 10}%@${tag}/r${ri}=${r.profit ?? r.error}`);
          if (r.profit != null && r.profit > 0n && (!best || r.profit > best)) best = r.profit;
        }
      }
    }
    console.log(`# liquidation simulations: ${results.join(" | ")}`);
    assert.ok(best && best > 0n, "a zero-capital liquidation of a real position must price as profitable under the shock");
  });
});
