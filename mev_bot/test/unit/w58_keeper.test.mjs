import assert from "node:assert/strict";
import { test } from "node:test";
import { ethers } from "ethers";
import * as keeper from "../../keeper_engine.mjs";
import * as felix from "../../felix_cdp_keeper.mjs";
import * as common from "../../hyperevm_common.mjs";
import { loadMultiChainConfig } from "../../chains.mjs";
import { buildRoute } from "../../multichain_evm_keeper.mjs";

test("crash defaults retain the USD priority budget after a 20% HYPE drop and honor a zero budget", () => {
  const config = keeper.loadConfig({});
  assert.deepEqual([config.maxDailyGasHype, config.maxRollingRevertGasUsd, config.maxGasGwei,
    config.minProfitUsd, config.minLiqDebtUsd, config.minOperatorHype, config.liveArmed],
  [12.5, 75, 500, 0.08, 10, 0.5, false]);
  assert.equal(keeper.dailyGasCapWei(config, 20), ethers.parseEther("12.5"));
  assert.equal(keeper.dailyGasCapWei(config, 16), ethers.parseEther("15.625"));
  assert.equal(keeper.dailyGasCapWei(config, 16, ethers.parseEther("0.05")), ethers.parseEther("15.675"));
  for (const badPrice of [1e-300, 0.001, 0.1, 1, NaN, Infinity, 0]) {
    assert.equal(keeper.dailyGasCapWei(config, badPrice), ethers.parseEther("12.5"), String(badPrice));
  }
  assert.equal(keeper.dailyGasCapWei({ ...config, maxDailyGasHype: 0 }, 16), 0n);
});

test("the shared HALT blocks sends without copying its contents into the reason", async (t) => {
  const { default: fs } = await import("node:fs");
  const { default: os } = await import("node:os");
  const { default: path } = await import("node:path");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w58-halt-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const globalHaltFile = path.join(dir, "GLOBAL_HALT");
  const breaker = new keeper.Breaker({ globalHaltFile, maxDailyGasWei: 10n, maxConsecutiveReverts: 3 });
  assert.equal(breaker.canBroadcast().ok, true);
  fs.writeFileSync(globalHaltFile, "owner-private-note");
  assert.deepEqual(breaker.canBroadcast(), { ok: false, reason: "GLOBAL_HALT file present" });
});

test("only high-surplus liquidations get the 70% default and the hard ceiling is 85%", () => {
  const config = keeper.loadConfig({});
  assert.equal(keeper.candidateBidShare(config, "executeAaveLiquidation", 50), 0.7);
  assert.equal(keeper.candidateBidShare(config, "executeMorphoLiquidation", 49.99), 0.3);
  assert.equal(keeper.candidateBidShare(config, "executeMorphoFlashArb", 500), 0.3);
  assert.equal(keeper.priorityBid({ netProfitWei: 10_000n, gasLimit: 1n, bidShare: 1,
    floorWei: 0n, maxPerGasWei: 10_000n, maxSpendWei: 10_000n }).spendWei, 8_500n);
});

test("Felix checks the correct HyperCore perp, scaled to 18 decimals, and fails closed", async () => {
  for (const [branch, cap, id, raw, usd] of [
    ["WHYPE", 200, 159, 400_000, "40"], ["UBTC", 2, 0, 850_000, "85000"], ["UETH", 2, 1, 300_000, "3000"],
  ]) {
    assert.equal(felix.DEFAULT_FELIX_BRANCHES.find((b) => b.branch === branch)?.collCompCap, cap);
    const rpc = { async call(method, [tx, tag]) {
      assert.equal(method, "eth_call");
      assert.equal(tx.to, "0x0000000000000000000000000000000000000807");
      assert.equal(BigInt(tx.data), BigInt(id));
      assert.equal(tag, "latest");
      return ethers.toBeHex(raw, 32);
    } };
    const px = ethers.parseEther(usd);
    assert.equal(await felix.checkCoreOracle(rpc, branch, px, 500), true);
    assert.equal(await felix.checkCoreOracle(rpc, branch, px * 2n, 500), false);
    assert.equal(await felix.checkCoreOracle({ call: async () => { throw Error("unavailable"); } }, branch, px, 500), false);
  }
});

test("optional token entries never displace an existing verified address", () => {
  const address = ethers.getAddress(ethers.toBeHex(0xab, 20));
  const tokens = common.loadHyperEvmTokens({ APEX_TOKEN_BEHYPE_ADDRESS: address, APEX_TOKEN_USDE_ADDRESS: "invalid" });
  assert.equal(tokens.beHYPE.address, address);
  assert.equal(tokens.USDe, undefined);
  assert.equal(tokens.WHYPE.address, common.TOKENS.WHYPE.address);
});

test("multichain builds Path A router calldata and applies chain-level net floors", () => {
  const { chains } = loadMultiChainConfig({});
  for (const name of ["xlayer", "flare", "hyperevm"]) assert.equal(chains[name].minNetUsdE18, ethers.parseEther("0.08"));
  assert.equal(chains.avalanche.minNetUsdE18, ethers.parseEther("0.25"));
  const addr = (n) => ethers.toBeHex(n, 20);
  const route = buildRoute(chains.xlayer.profile, { path: "A", morpho: addr(1), loanToken: addr(2), amountIn: "1000",
    profitUsdFeed: addr(3), steps: [{ kind: 3, target: addr(4), tokenIn: addr(2), tokenOut: addr(5), callData: "0x12345678" }] });
  const abi = new ethers.Interface(["function executeMorphoFlashArb(address,address,uint256,(uint256,(uint8,address,address,address,bool,uint160,bytes)[]))"]);
  const [, , amount, [, steps]] = abi.decodeFunctionData("executeMorphoFlashArb", route.call(1n));
  assert.equal(amount, 1000n);
  assert.equal(steps[0][0], 3n);
  assert.equal(steps[0][6], "0x12345678");
});
