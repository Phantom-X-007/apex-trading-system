// Morpho scanner end to end on REAL HyperEVM state (chain 999), read-only: eth_call / eth_getLogs only. Nothing is
// signed or sent.
//   1. The keeper indexes real WHYPE/USDC@0.77 borrowers from Morpho logs (a recent window), reads their positions
//      through Multicall3 and computes their health with accrued interest.
//   2. The market's oracle code is replaced, inside every eth_call, by a stub that reports a price just low enough to
//      put the lowest-HF sizeable position at HF ~0.985 (the way a real RedStone push makes it liquidatable).
//   3. The next scan finds it liquidatable, plans executeMorphoLiquidation over the whitelisted pools, sizes it by
//      simulate-and-bisect, and the sealed runtime bytecode at the virtual executor prices it profitable.
// Run: cd mev_bot && npm run test:live   (APEX_HYPEREVM_RPC_URL overrides the endpoint; the default here is
// rpc.hyperlend.finance, which serves wide eth_getLogs ranges and state overrides)
import { describe, test, before } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { ethers } from "ethers";
import { compileSources } from "../../compile_contract.mjs";
import { makeRpc, fetchHlMids } from "../../hyperevm_common.mjs";
import { createKeeper, loadConfig } from "../../keeper_engine.mjs";
import { MORPHO_MARKETS, positionHealth, WAD } from "../../morpho_scanner.mjs";
import { executorArtifact } from "../helpers.mjs";

const base = makeRpc(process.env.APEX_HYPEREVM_RPC_URL || "https://rpc.hyperlend.finance", { retries: 10, timeoutMs: 30000 });
let stateOverride = {};
/** Every eth_call / eth_estimateGas sees `stateOverride` merged into its own overrides. */
const rpc = {
  url: base.url,
  call: (m, p) => base.call(m, withOv(m, p)),
  batch: (reqs) => base.batch(reqs.map(([m, p]) => [m, withOv(m, p)])),
};
function withOv(m, p) {
  if ((m !== "eth_call" && m !== "eth_estimateGas") || !Object.keys(stateOverride).length) return p;
  const [tx, tag = "latest", own = {}] = p;
  return [tx, tag, { ...own, ...stateOverride }];
}

const MARKET = MORPHO_MARKETS.find((m) => m.label === "WHYPE/USDC@0.77");
const STUB = `// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;
contract StubOracle { uint256 public price; }`;
let k;
let dir;

before(async () => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-morpho-live-"));
  const head = Number(BigInt(await base.call("eth_blockNumber", [])));
  const mids = await fetchHlMids();
  const config = loadConfig({
    APEX_MORPHO_START_BLOCK: String(head - 1_500_000),        // a recent window is enough to find real borrowers
    APEX_MORPHO_LOG_CHUNK_BLOCKS: "500000",
    APEX_MORPHO_INDEX_REQS_PER_SCAN: "20",
    APEX_MIN_LIQ_DEBT_USD: "1000",
  });
  k = createKeeper({
    rpc, config, artifact: executorArtifact(), mids: async () => mids, stateDir: path.join(dir, "state"),
    borrowerCachePath: path.join(dir, "borrowers.json"), morphoCachePath: path.join(dir, "morpho.json"), morphoMarkets: [MARKET],
  });
  const info = await k.init();
  assert.equal(info.morphoScanner.markets, 1, JSON.stringify(info.morphoScanner));
  console.log(`# live block ${head}; ${info.pools} pools; Morpho scanner ${JSON.stringify(info.morphoScanner)}`);
});

describe("Morpho scanner on real chain state", () => {
  test("finds a real position made liquidatable by an oracle code override, plans it, and the virtual executor prices it profitable", async () => {
    let ev1 = await k.scanOnce();
    for (let i = 0; i < 10 && !ev1.morphoScan.index?.complete; i++) {
      await k.morpho.state.indexing;                           // the first index runs in the background
      ev1 = await k.scanOnce();
    }
    console.log(`# scan 1: ${JSON.stringify(ev1.morphoScan)} closest ${JSON.stringify(ev1.morphoClosest)}`);
    assert.equal(ev1.morphoScan.index.complete, true);
    assert.ok(ev1.morphoScan.positions > 0, "real borrowers indexed from Morpho logs");
    assert.equal(k.morpho.state.useMulticall, true, "reads through Multicall3 on HyperEVM");

    // the lowest-HF position with at least $5k of debt
    const m = k.morpho.state.byId.get(MARKET.id);
    assert.ok(m.ok && m.accrued && m.borrowRate != null, "market, price and IRM rate read");
    const rows = [...k.morpho.state.positions.values()].map((pos) => ({ pos, h: positionHealth(pos, m.accrued, m.price, m.params.lltv) }))
      .filter((r) => Number(r.h.borrowAssets) / 1e6 >= 5_000 && !r.h.liquidatable)
      .sort((a, b) => (a.h.hfWad < b.h.hfWad ? -1 : 1));
    assert.ok(rows.length > 0, "a sizeable healthy position exists");
    const target = rows[0];
    // price that puts this position at HF 0.985: HF scales linearly with the collateral price
    const stubPrice = (m.price * 985n * WAD) / (1000n * target.h.hfWad);
    const stub = compileSources({ "StubOracle.sol": STUB }).contracts["StubOracle.sol"].StubOracle;
    stateOverride = { [m.params.oracle]: { code: stub.deployedBytecode, stateDiff: { [ethers.toBeHex(0, 32)]: ethers.toBeHex(stubPrice, 32) } } };
    console.log(`# target ${target.pos.user}: HF ${Number(target.h.hfWad) / 1e18}, debt $${(Number(target.h.borrowAssets) / 1e6).toFixed(0)}; oracle ${m.params.oracle} stubbed ${(Number(stubPrice) / Number(m.price) - 1) * 100}%`);

    const ev2 = await k.scanOnce();
    const sum = k.morpho.state.lastSummary;
    console.log(`# scan 2: ${JSON.stringify(ev2.morphoScan)}`);
    assert.ok(sum.liquidatable.some((x) => x.borrower === target.pos.user), "the target is liquidatable at the stubbed price");
    assert.ok(ev2.morphoScan.triggers.some((t) => t.kind === "ORACLE_PRICE_CHANGED"), "the price change is the trigger");
    const o = ev2.morphoOpportunity;
    console.log(`# opportunity: ${JSON.stringify({ ...o, considered: o?.considered?.length, sizing: o?.sizing?.map((s) => ({ route: s.route, best: s.best, tried: s.tried.map((t) => `${t.f}:${t.ok ? t.profit : t.reason}`) })) })}`);
    assert.equal(o?.kind, "MORPHO_LIQUIDATION");
    assert.ok(o.profitUsd > 0, "priced profitable by the sealed runtime bytecode at the virtual executor");
    assert.ok(o.netUsd > 0, "after gas and the priority bid");
    assert.equal(o.bid.ok, true);
    assert.match(o.route, /USDC/, "exits over a whitelisted WHYPE/USDC pool");
    assert.equal(ev2.executionResult?.status, "DRY_RUN_NOT_ARMED");
    const last = JSON.parse(fs.readFileSync(path.join(dir, "state", "ws_events.jsonl"), "utf-8").trim().split("\n").pop());
    assert.equal(last.morphoOpportunity.kind, "MORPHO_LIQUIDATION", "telemetry carries the Morpho fields");
    const status = JSON.parse(fs.readFileSync(path.join(dir, "state", "keeper_status.json"), "utf-8"));
    assert.equal(status.morphoScanner.markets[0].label, MARKET.label);
  });
});
