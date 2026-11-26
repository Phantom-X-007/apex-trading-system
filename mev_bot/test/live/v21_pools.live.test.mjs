// Kit v2.1 pools against the REAL HyperEVM node (chain 999), read-only: eth_call only (with state overrides for the
// virtual executor). Nothing is signed or sent.
//   1. every pool added in v2.1 passes inspectPool (factory round-trip including Ramses by tick spacing and the
//      KittenSwap custom pool, decimals, a callback the executor implements) and has a readable price;
//   2. every added pool swaps through the sealed runtime bytecode: a Morpho-funded WHYPE cycle through it reaches the
//      settlement check (InsufficientProfit), so the pool called the executor back and was paid;
//   3. kHYPE gets its price from HyperLend's oracle only inside the anchor band around the HYPE mid.
// Run: cd mev_bot && npm run test:live   (APEX_HYPEREVM_RPC_URL overrides the endpoint; rpc.hyperlend.finance handles
// batches and is the default here because the public endpoint drops batch items under load)
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import {
  makeRpc, TOKENS, POOLS, FACTORIES, MORPHO_BLUE, SUPPORTED_CALLBACKS, ORACLE_ANCHOR_BAND,
  inspectPool, priceRequests, decodeSqrtPrice, priceToken0InToken1, fetchHlMids,
} from "../../hyperevm_common.mjs";
import { virtualExecutorOverrides, poolStep, createKeeper, loadConfig } from "../../keeper_engine.mjs";
import { executorArtifact } from "../helpers.mjs";

const rpc = makeRpc(process.env.APEX_HYPEREVM_RPC_URL || "https://rpc.hyperlend.finance", { retries: 10, timeoutMs: 20000 });
const ADDED = [
  "prjx_WHYPE_USDC_500", "prjx_WHYPE_USDC", "nest_WHYPE_USDC", "kitten_WHYPE_USDC", "ramses_USDC_USDT0", "nest_USDC_USDT0",
  "prjx_USDC_USDT0", "nest_kHYPE_WHYPE", "prjx_kHYPE_WHYPE", "ramses_kHYPE_WHYPE", "nest_UBTC_WHYPE", "nest_UBTC_USDC", "ramses_UBTC_UETH",
];
const W = TOKENS.WHYPE.address;
const coder = ethers.AbiCoder.defaultAbiCoder();
const mapSlot = (key, slot) => ethers.keccak256(coder.encode(["address", "uint256"], [key, slot]));
let byLabel, mids, art, iface, v;

before(async () => {
  mids = await fetchHlMids();
  byLabel = new Map();
  for (const p of POOLS) byLabel.set(p.label, await inspectPool(rpc, p));
  art = executorArtifact();
  iface = new ethers.Interface(art.abi);
  v = virtualExecutorOverrides(art, [MORPHO_BLUE, ...POOLS.map((p) => p.address)]);
  console.log(`# live block ${Number(BigInt(await rpc.call("eth_blockNumber", [])))}, HYPE mid ${mids.HYPE}`);
});

describe("v2.1 pools on the real node", () => {
  test("every added pool passes inspectPool, with the new Ramses and KittenSwap round-trips", () => {
    for (const label of ADDED) {
      const p = byLabel.get(label);
      assert.ok(p, `${label} not in POOLS`);
      assert.equal(p.ok, true, `${label}: ${p.reasons.join("; ")}`);
      assert.ok(Object.values(SUPPORTED_CALLBACKS).includes(p.callback), `${label}: ${p.callback}`);
      assert.equal(p.factory.toLowerCase(), FACTORIES[p.dex].address.toLowerCase());
    }
    const kinds = new Set(ADDED.map((l) => FACTORIES[byLabel.get(l).dex].kind));
    for (const k of ["univ3", "univ3_tickspacing", "algebra", "algebra_integral"]) assert.ok(kinds.has(k), `no ${k} pool exercised`);
    assert.ok(byLabel.get("kitten_WHYPE_USDC").customDeployer, "the KittenSwap pool is a custom pool");
    console.log(`# ${ADDED.length} added pools: ${ADDED.map((l) => `${l}(${byLabel.get(l).callback.replace("SwapCallback", "")},fee ${byLabel.get(l).feePpm})`).join(" ")}`);
    const all = [...byLabel.values()];
    assert.ok(all.every((p) => p.ok), JSON.stringify(all.filter((p) => !p.ok).map((p) => [p.label, p.reasons])));
  });

  test("every added pool has a readable price consistent with HyperCore mids / pegs / kHYPE NAV", async () => {
    const pools = ADDED.map((l) => byLabel.get(l));
    const res = await rpc.batch(priceRequests(pools));
    const usd = { [W.toLowerCase()]: mids.HYPE, [TOKENS.USDC.address.toLowerCase()]: 1, [TOKENS.USDT0.address.toLowerCase()]: 1,
      [TOKENS.UBTC.address.toLowerCase()]: mids.BTC, [TOKENS.UETH.address.toLowerCase()]: mids.ETH, [TOKENS.kHYPE.address.toLowerCase()]: mids.HYPE * 1.03 };
    const rows = [];
    pools.forEach((p, i) => {
      const s = decodeSqrtPrice(p, res[i]);
      assert.ok(s > 0n, `${p.label}: no price`);
      const px = priceToken0InToken1(s, p.decimals0, p.decimals1);
      const fair = usd[p.token0] / usd[p.token1];
      rows.push(`${p.label}=${px.toPrecision(6)} (fair ${fair.toPrecision(6)})`);
      // UBTC trades ~45 bp under BTC and kHYPE ~10 bp under NAV; 5 % catches a wrong decimal or a dead pool
      assert.ok(Math.abs(px / fair - 1) < 0.05, `${p.label}: price ${px} vs fair ${fair}`);
    });
    console.log(`# prices: ${rows.join(" | ")}`);
  });

  test("every added pool swaps through the sealed bytecode (Morpho-funded WHYPE cycles reach settlement)", async () => {
    const P = (l) => byLabel.get(l);
    const U = TOKENS.USDC.address;
    const T = TOKENS.USDT0.address;
    const K = TOKENS.kHYPE.address;
    const B = TOKENS.UBTC.address;
    const E = TOKENS.UETH.address;
    const cycles = [
      [["prjx_WHYPE_USDC_500", W, U], ["kitten_WHYPE_USDC", U, W]],
      [["nest_WHYPE_USDC", W, U], ["prjx_WHYPE_USDC", U, W]],
      [["ramses_kHYPE_WHYPE", W, K], ["nest_kHYPE_WHYPE", K, W]],
      [["prjx_kHYPE_WHYPE", W, K], ["ramses_kHYPE_WHYPE", K, W]],
      [["prjx_WHYPE_USDC_500", W, U], ["ramses_USDC_USDT0", U, T], ["prjx_WHYPE_USDT0_500", T, W]],
      [["prjx_WHYPE_USDC_500", W, U], ["nest_USDC_USDT0", U, T], ["prjx_WHYPE_USDT0_500", T, W]],
      [["prjx_WHYPE_USDC_500", W, U], ["prjx_USDC_USDT0", U, T], ["prjx_WHYPE_USDT0_500", T, W]],
      [["nest_UBTC_WHYPE", W, B], ["ramses_UBTC_UETH", B, E], ["prjx_WHYPE_UETH", E, W]],
      [["prjx_WHYPE_UBTC", W, B], ["nest_UBTC_USDC", B, U], ["prjx_WHYPE_USDC_500", U, W]],
    ];
    const covered = new Set(cycles.flat().map(([l]) => l));
    for (const l of ADDED) assert.ok(covered.has(l), `${l} is in no cycle`);
    // 10 idle WHYPE at the virtual executor let a losing cycle still repay Morpho, so the call reaches _settle
    const idle = { [W]: { stateDiff: { [mapSlot(v.address, 3)]: ethers.toBeHex(10n ** 19n, 32) } } };
    const rows = [];
    for (const cyc of cycles) {
      const steps = cyc.map(([l, a, b]) => poolStep(P(l), a, b));
      const data = iface.encodeFunctionData("executeMorphoFlashArb", [MORPHO_BLUE, W, 10n ** 18n, { minProfit: ethers.MaxUint256, steps }]);
      let out = null;
      try {
        await rpc.call("eth_call", [{ from: v.from, to: v.address, data, gas: ethers.toQuantity(20_000_000) }, "latest", { ...v.overrides, ...idle }]);
        out = "DID_NOT_REVERT";
      } catch (err) {
        const d = typeof err?.data === "string" ? err.data : err?.data?.data;
        const p = d ? iface.parseError(d) : null;
        out = p?.name === "InsufficientProfit" ? { profit: BigInt(p.args[0]) } : `${p?.name || "?"} ${String(err?.message).slice(0, 60)}`;
      }
      rows.push(`${cyc.map(([l]) => l).join(">")}: ${typeof out === "object" ? `profit ${out.profit}` : out}`);
      assert.equal(typeof out, "object", `${cyc.map(([l]) => l).join(">")}: ${out}`);
    }
    console.log(`# cycles (1 WHYPE, Morpho flash, sealed runtime): ${rows.join(" | ")}`);
  });

  test("kHYPE is priced from HyperLend's oracle inside the anchor band, and unpriced without a HYPE mid", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-khype-"));
    const k = createKeeper({ rpc, config: loadConfig({}), artifact: art, mids: async () => mids, stateDir: dir, borrowerCachePath: path.join(dir, "b.json") });
    await k.refreshTokenOracles(mids);
    const px = k.pricer(mids)(TOKENS.kHYPE.address);
    assert.ok(px && px.usd > 0, "kHYPE priced");
    const ratio = px.usd / mids.HYPE;
    assert.ok(ratio >= ORACLE_ANCHOR_BAND.min && ratio <= ORACLE_ANCHOR_BAND.max, `ratio ${ratio}`);
    console.log(`# kHYPE $${px.usd} = ${ratio.toFixed(5)} x HYPE (HyperLend oracle)`);
    k.state.tokenOracleAt = 0;
    await k.refreshTokenOracles({});
    assert.equal(k.pricer({})(TOKENS.kHYPE.address), null, "no HYPE mid: no kHYPE price (fail closed)");
  });
});
