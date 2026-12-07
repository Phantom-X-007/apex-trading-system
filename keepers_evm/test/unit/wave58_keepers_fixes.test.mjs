// Wave 58 PR-A1 — Sky Clipper getStatus/chost/list, live ETH/USD oracle, sim-evidence-only gate, priority cap.
import test from "node:test";
import assert from "node:assert/strict";

import { makeEvmRpc, openScan, padUint256 } from "../../evm_rpc.mjs";
import { attestingFetch } from "./attested_multicall_fixture.mjs";
import { SKY_SELECTORS, decodeUint256Array, discoverClipperAuctions } from "../../sky_bark_redo.mjs";
import {
  CHAINLINK_ETH_USD_MAINNET,
  keeperSimulationEvidence,
  loadRunnerConfig,
  readChainlinkEthUsd,
} from "../../keeper_runner.mjs";

const WAD = 10n ** 18n;
const NOW_S = 1_795_996_800;

/** Review r3: the feed is read INSIDE a scan (one attested batch at the scan's block); its age is against that block. */
async function feedScan({ updatedAtS, answer = 3_412_50000000n, decimals = 8n, answeredInRound = 9n, roundId = 9n, down = false }) {
  const rpc = makeEvmRpc("https://eth.example.invalid", {
    expectedChainId: 1,
    retries: 0,
    fetchImpl: attestingFetch(async (_url, init) => {
      const body = JSON.parse(init.body);
      const ok = (result) => ({ status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
      if (body.method === "eth_chainId") return ok("0x1");
      if (body.method === "eth_getBlockByNumber") return ok({ number: "0x64", hash: `0x${"ab".repeat(32)}`, timestamp: `0x${NOW_S.toString(16)}`, baseFeePerGas: "0x1" });
      if (down) throw new Error("rpc down");
      if (body.params[0].data === "0x313ce567") return ok(`0x${padUint256(decimals)}`);
      return ok(`0x${padUint256(roundId)}${padUint256(answer)}${padUint256(BigInt(updatedAtS))}${padUint256(BigInt(updatedAtS))}${padUint256(answeredInRound)}`);
    }),
  });
  return openScan(rpc, { expectedChainId: 1, nowS: NOW_S });
}

test("Clipper selectors: getStatus(uint256) 0x5c622a0e, chost(), list()", () => {
  assert.equal(SKY_SELECTORS.clipperStatus, "0x5c622a0e");
  assert.notEqual(SKY_SELECTORS.clipperStatus, "0x42d21ef7");
  assert.equal(SKY_SELECTORS.clipperChost, "0xba2cdc75");
  assert.equal(SKY_SELECTORS.clipperList, "0x0f560cd7");
});

test("Clipper.list() discovery decodes uint256[] and drops id 0", async () => {
  const ret = `0x${padUint256(32n)}${padUint256(3n)}${padUint256(7n)}${padUint256(0n)}${padUint256(12n)}`;
  assert.deepEqual(decodeUint256Array(ret), [7n, 0n, 12n]);
  const clip = "0x" + "ab".repeat(20);
  const rpc = { eth_call: async (tx) => { assert.equal(tx.data, SKY_SELECTORS.clipperList); return ret; } };
  const found = await discoverClipperAuctions(rpc, { clipper: clip, ilkLabel: "ETH-A" });
  assert.deepEqual(found.map((a) => a.auctionId), [7n, 12n]);
  assert.throws(() => decodeUint256Array("0x1234"), /32-byte words/);
});

test("live Chainlink ETH/USD read: fresh ok, stale / incomplete / non-positive fail closed", async () => {
  const feed = { feed: CHAINLINK_ETH_USD_MAINNET };
  const ok = await readChainlinkEthUsd(await feedScan({ updatedAtS: NOW_S - 120 }), feed);
  assert.equal(ok.ok, true);
  assert.equal(ok.priceUsdWad, 3_412_50n * 10n ** 16n);
  const stale = await readChainlinkEthUsd(await feedScan({ updatedAtS: NOW_S - 10_000 }), feed);
  assert.equal(stale.ok, false);
  assert.equal(stale.reason, "ORACLE_STALE");
  const incomplete = await readChainlinkEthUsd(await feedScan({ updatedAtS: NOW_S, answeredInRound: 8n }), feed);
  assert.equal(incomplete.reason, "ORACLE_INCOMPLETE_ROUND");
  const zero = await readChainlinkEthUsd(await feedScan({ updatedAtS: NOW_S, answer: 0n }), feed);
  assert.equal(zero.reason, "ORACLE_NON_POSITIVE_ANSWER");
  const down = await readChainlinkEthUsd(await feedScan({ updatedAtS: NOW_S, down: true }), feed);
  assert.equal(down.ok, false);
  // a client is not a scan: the price must be pinned to the block it prices
  assert.equal((await readChainlinkEthUsd({ eth_call: async () => "0x" }, feed)).ok, false);
});

test("runner config: no static $3,000 ETH by default; priority fee has its own cap", () => {
  const cfg = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_ETH_PRICE_USD: "3000" });
  assert.equal(cfg.ethPriceUsdWad, null, "static ETH price requires the explicit offline override");
  assert.equal(cfg.ethUsdFeed, CHAINLINK_ETH_USD_MAINNET);
  assert.equal(cfg.pegKeeper.maxPriorityFeeWei, 2n * 10n ** 9n);
  assert.equal(cfg.sky.maxPriorityFeeWei, 2n * 10n ** 9n);
  assert.equal(cfg.avantis.maxL2PriorityFeeWei, 5n * 10n ** 7n);
  const over = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_ETH_PRICE_USD: "3100", KEEPER_ALLOW_STATIC_ETH_PRICE: "1" });
  assert.equal(over.ethPriceUsdWad, 3_100n * WAD);
});

test("pre-trade gate inputs come only from scan evidence (never hardcoded simReverted:false)", () => {
  const ethUsdWad = 3_000n * WAD;
  assert.equal(keeperSimulationEvidence({ executable: true, netProfitUsdWad: 10n * WAD }, { blockNumber: "100" }, { ethUsdWad }).reason, "NO_SIMULATION_EVIDENCE");
  assert.equal(
    keeperSimulationEvidence({ simulated: true, simRawGasUnits: "200000", netProfitUsdWad: 10n * WAD, gasCostWei: "2000000000000000", gasUnits: "230000" }, { blockNumber: "100" }, { ethUsdWad: null }).reason,
    "ETH_USD_ORACLE_UNAVAILABLE",
  );
  const ev = keeperSimulationEvidence(
    { simulated: true, simRawGasUnits: "200000", netProfitUsdWad: 30n * WAD, gasCostWei: "2300000000000000", gasUnits: "230000" },
    { blockNumber: "22000123", baseFeeWei: "8000000000" },
    { ethUsdWad },
  );
  assert.equal(ev.ok, true);
  assert.equal(ev.gasUnits, 200_000n);
  assert.equal(ev.blockNumber, 22_000_123);
  assert.equal(ev.gasPriceWei, 10_000_000_000n);
  assert.equal(ev.expectedNetWei, 10n ** 16n); // $30 / $3,000
});
