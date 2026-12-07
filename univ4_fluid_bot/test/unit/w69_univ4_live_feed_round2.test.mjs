/**
 * W69 round 2 (Lane B) univ4_fluid_bot live feed: the cross-vendor review's reproduced findings.
 *   P1  one lying provider must not set the pinned head: Multicall3 header getters inside the byte-compared batch
 *       attest chainId / number / timestamp / base fee (Gemini Repro A and Repro B, mocked transports)
 *   P2  per-feed staleness: only the settlement token and the native token read a USD feed, each with its own bound
 *   (a) zero WAD depth, (b) a non-array UNIV4_OPPORTUNITIES_JSON beside the live feed, (c) native decimals and the
 *   rounded-down native settlement price, (d) minBlockNumber on a plan priced at the feed's block.
 * Imports only names that exist before the fix (new exports are read off the module namespace), so this file runs
 * against the pre-fix module too and shows each finding failing there. No network, nothing signed or sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as feed from "../../univ4_hook_live_feed.mjs";
import { decodeUniV4LiveHop, LIVE_FEED_SELECTORS as SEL, parseUniV4HookLiveFeedConfig, readUniV4HookLiveFeed } from "../../univ4_hook_live_feed.mjs";
import { buildUniv4FluidLivePlans, NO_L1_DATA_FEE_CHAIN_IDS, v4PoolKey } from "../../univ4_fluid_live_plans.mjs";
import { loadRunnerConfig } from "../../univ4_fluid_runner.mjs";
import { scanUniV4Opportunities } from "../../univ4_scanner.mjs";
import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import {
  BLOCK, BLOCK_TS_MS, ETH_USD, MC3, REAL, USDC, USDC_USD, ZERO, decodeAggregate3Calls, feedConfig, hop, mockProvider, realState,
  roundData, stateKey, u256,
} from "./live_feed_harness.mjs";

const NOW = BLOCK_TS_MS + 3_000;
const N = BigInt(BLOCK.number);
const TS = BigInt(BLOCK.timestamp);
const hex = (v) => `0x${BigInt(v).toString(16)}`;
const cfg = (over) => parseUniV4HookLiveFeedConfig(feedConfig(over));
const read = (providers, config = cfg(), nowMs = NOW) => readUniV4HookLiveFeed({ providers, config, nowMs });
const refusal = (p) => p.then((res) => assert.fail(`expected a refusal, got rows at block ${res.blockNumber} (baseFee ${res.rows[0]?.baseFeePerGasWei})`), (err) => err);
const usdcFeedAt = (updatedAt) => ({ [stateKey(USDC_USD, SEL.latestRoundData)]: roundData({ roundId: 9n, answer: 99_990_000n, updatedAt }) });

describe("P1: the pinned head is attested by every quorum provider's own EVM execution", () => {
  it("Multicall3 header getter selectors are keccak256 of their signatures", () => {
    assert.equal(SEL.getChainId, functionSelector("getChainId()"));
    assert.equal(SEL.getBlockNumber, functionSelector("getBlockNumber()"));
    assert.equal(SEL.getCurrentBlockTimestamp, functionSelector("getCurrentBlockTimestamp()"));
    assert.equal(SEL.getBasefee, functionSelector("getBasefee()"));
  });

  it("Repro A (Gemini): a liar claims number N-1 with the real hash and timestamp and baseFee 0x1 -> refused, never pinned", async () => {
    const liar = { ...BLOCK, number: hex(N - 1n), baseFeePerGas: "0x1" };
    // a node that enforces gasPrice >= base fee refuses the batch outright
    const a = await refusal(read([mockProvider(), mockProvider({ block: liar })]));
    assert.equal(a.code, "LIVE_FEED_READ_FAILED");
    // an endpoint that skips that check (eth.drpc.org did, 2026-12-07) executes it: the attested number exposes the lie
    const b = await refusal(read([mockProvider({ enforceBaseFee: false }), mockProvider({ block: liar, enforceBaseFee: false })]));
    assert.equal(b.code, "LIVE_FEED_HEADER_MISMATCH");
    assert.equal(b.field, "number");
  });

  it("Repro A, one field at a time: a lie on the number, the base fee or the timestamp alone is refused", async () => {
    const lies = [
      [{ number: hex(N - 1n) }, "number"],
      [{ baseFeePerGas: hex(BigInt(BLOCK.baseFeePerGas) * 2n) }, "baseFeePerGasWei"], // higher: the node accepts the gasPrice
      [{ timestamp: hex(TS + 2n) }, "timestampS"],
    ];
    for (const [lie, field] of lies) {
      // the liar's head is the lowest (or tied lowest: provider order) so it wins the pin
      const err = await refusal(read([mockProvider({ block: { ...BLOCK, ...lie } }), mockProvider()]));
      assert.equal(err.code, "LIVE_FEED_HEADER_MISMATCH", JSON.stringify(lie));
      assert.equal(err.field, field);
    }
  });

  it("Repro B (Gemini, seen live): a liar claims number N-1 with the canonical hash of a block 50 back -> stale state refused", async () => {
    const OLD = { number: hex(N - 50n), hash: `0x${"0b".repeat(32)}`, timestamp: hex(TS - 600n), baseFeePerGas: hex(BigInt(BLOCK.baseFeePerGas) - 1_000n) };
    const liar = { ...BLOCK, number: hex(N - 1n), hash: OLD.hash };
    // both providers serve the old block honestly (it IS canonical): identical bytes, only the header tells
    const canonical = [BLOCK.hash, OLD.hash];
    const err = await refusal(read([mockProvider({ canonical, headers: [OLD] }), mockProvider({ block: liar, canonical, headers: [OLD] })]));
    assert.equal(err.code, "LIVE_FEED_HEADER_MISMATCH");
    assert.equal(err.field, "number");
    // the same old hash claimed with its true number is too far behind the honest head, and with its true time stale
    const truthful = await refusal(read([mockProvider({ canonical, headers: [OLD] }), mockProvider({ block: OLD, canonical, headers: [OLD] })]));
    assert.match(truthful.code, /^LIVE_FEED_(STALE_HEAD|HEAD_DIVERGENCE|QUORUM_UNMET)$/);
  });

  it("an endpoint that ignores the block tag (executes at its moving head) cannot pass", async () => {
    // rpc.hyperliquid.xyz/evm did this on 2026-12-07: an eth_call at a pinned hash ran at head+1, +4 three seconds later
    const moved = { ...BLOCK, number: hex(N + 1n), timestamp: hex(TS + 1n) };
    const ignoring = mockProvider({ headers: [moved] });
    const one = await refusal(read([mockProvider(), ignoring]));
    assert.equal(one.code, "LIVE_FEED_PROVIDER_DISAGREEMENT");
    const both = await refusal(read([mockProvider({ headers: [moved] }), mockProvider({ headers: [moved] })]));
    assert.equal(both.code, "LIVE_FEED_HEADER_MISMATCH");
    assert.equal(both.field, "number");
  });

  it("the batch is sent with gasPrice = the pinned base fee (an eth_call with none runs at BASEFEE 0) and a fixed gas bound", async () => {
    const a = mockProvider();
    const b = mockProvider();
    const res = await read([a, b]);
    assert.equal(res.rows[0].baseFeePerGasWei, BigInt(BLOCK.baseFeePerGas));
    for (const p of [a, b]) {
      const [tx, tag] = p.log.find((r) => r.method === "eth_call").params;
      assert.equal(BigInt(tx.gasPrice), BigInt(BLOCK.baseFeePerGas));
      assert.equal(BigInt(tx.gas), 30_000_000n);
      assert.deepEqual(tag, { blockHash: BLOCK.hash, requireCanonical: true });
      const calls = decodeAggregate3Calls(tx.data).slice(0, 4);
      assert.deepEqual(calls.map((c) => [c.target, c.callData]), [SEL.getChainId, SEL.getBlockNumber, SEL.getCurrentBlockTimestamp, SEL.getBasefee].map((s) => [MC3, s]));
    }
  });

  it("attestPinnedHeader: a reverted or short getter is unattested; the read's age check runs on the attested timestamp", () => {
    assert.equal(typeof feed.attestPinnedHeader, "function");
    const c = cfg();
    const at = { "hdr:chainId": 0, "hdr:number": 1, "hdr:timestampS": 2, "hdr:baseFeePerGasWei": 3 };
    const head = { number: N, timestampS: TS, baseFeePerGasWei: BigInt(BLOCK.baseFeePerGas) };
    const good = [u256(1n), u256(N), u256(TS), u256(head.baseFeePerGasWei)].map((d) => ({ success: true, returnData: d }));
    assert.deepEqual(feed.attestPinnedHeader(c, good, at, head), { chainId: 1n, number: N, timestampS: TS, baseFeePerGasWei: head.baseFeePerGasWei });
    for (const i of [0, 1, 2, 3]) {
      const reverted = good.map((r, j) => (j === i ? { success: false, returnData: "0x" } : r));
      assert.throws(() => feed.attestPinnedHeader(c, reverted, at, head), { code: "LIVE_FEED_HEADER_UNATTESTED" });
      const short = good.map((r, j) => (j === i ? { success: true, returnData: "0x01" } : r));
      assert.throws(() => feed.attestPinnedHeader(c, short, at, head), { code: "LIVE_FEED_HEADER_UNATTESTED" });
    }
    const wrongChain = good.map((r, j) => (j === 0 ? { success: true, returnData: u256(999n) } : r));
    assert.throws(() => feed.attestPinnedHeader(c, wrongChain, at, head), { code: "LIVE_FEED_HEADER_MISMATCH", field: "chainId" });
  });

  it("config: every chain the feed accepts is one where the header getters were verified", () => {
    assert.ok(feed.HEADER_ATTESTED_CHAIN_IDS instanceof Set);
    for (const id of NO_L1_DATA_FEE_CHAIN_IDS) assert.ok(feed.HEADER_ATTESTED_CHAIN_IDS.has(id), String(id));
    for (const id of [1, 999, 43114, 11155111]) assert.doesNotThrow(() => cfg({ chainId: id }));
  });
});

describe("P2: each USD feed is read only where it prices something, under its own staleness bound", () => {
  it("Repro: an ETH-settled cycle is not refused because the 24h-heartbeat USDC/USD feed is 20 h old (default 3600 s bound)", async () => {
    const st = realState(usdcFeedAt(TS - 72_000n));
    const a = mockProvider({ state: st });
    const res = await read([a, mockProvider({ state: st })]);
    assert.equal(res.rows[0].onChainHydrationError, undefined);
    assert.equal(res.rows[0].nativePriceUsdMicros, 1_505_697_515n);
    // the intermediate USDC hop needs its decimals only: the batch does not read the USDC/USD feed or a USDC balance
    const calls = decodeAggregate3Calls(a.log.find((r) => r.method === "eth_call").params[0].data);
    assert.equal(calls.some((c) => c.target === USDC_USD), false);
    assert.equal(calls.some((c) => c.target === USDC && c.callData.startsWith(SEL.balanceOf)), false);
    assert.equal(calls.some((c) => c.target === USDC && c.callData === SEL.decimals), true);
  });

  it("a USDC-settled cycle uses tokens.USDC.maxFeedAgeS; the native ETH/USD bound stays at the 3600 s default", async () => {
    const usdcCycle = { id: "usdc-eth-usdc", settlementToken: "USDC", maxFlashAmount: "1000", hops: [hop(3000, 60, false), hop(500, 10, true)] };
    const tokens = (extra = {}) => ({ ETH: { address: ZERO, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD, ...extra } });
    const st = realState(usdcFeedAt(TS - 72_000n));
    const rd = (config, state = st) => read([mockProvider({ state }), mockProvider({ state })], config);
    const ok = await rd(cfg({ tokens: tokens({ maxFeedAgeS: 90_000 }), cycles: [usdcCycle] }));
    assert.equal(ok.rows[0].onChainHydrationError, undefined);
    assert.equal(ok.rows[0].settlementTokenPriceUsdMicros, 999_900n);
    const strict = await rd(cfg({ cycles: [usdcCycle] }));
    assert.equal(strict.rows[0].onChainHydrationError, "LIVE_FEED_PRICE_FEED_STALE");
    const tooOld = await rd(cfg({ tokens: tokens({ maxFeedAgeS: 90_000 }), cycles: [usdcCycle] }), realState(usdcFeedAt(TS - 90_001n)));
    assert.equal(tooOld.rows[0].onChainHydrationError, "LIVE_FEED_PRICE_FEED_STALE");
    // raising USDC's bound never loosens ETH/USD: a 2 h old native round still refuses the whole feed
    const ethOld = realState({ ...usdcFeedAt(TS - 72_000n), [stateKey(ETH_USD, SEL.latestRoundData)]: roundData({ roundId: 3n, answer: 150_000_000_000n, updatedAt: TS - 7_200n }) });
    const err = await refusal(rd(cfg({ tokens: tokens({ maxFeedAgeS: 90_000 }), cycles: [usdcCycle] }), ethOld));
    assert.equal(err.code, "PRICE_FEED_STALE");
  });

  it("config: a per-token maxFeedAgeS needs that token's own usdFeed and the same 60..172800 s range", () => {
    assert.equal(cfg({ tokens: { ETH: { address: ZERO, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD, maxFeedAgeS: 90_000 } } }).tokens.get("USDC").maxFeedAgeS, 90_000n);
    assert.equal(cfg().maxFeedAgeS, 3_600n);
    assert.throws(() => cfg({ tokens: { ETH: { address: ZERO, decimals: 18, maxFeedAgeS: 90_000 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD } } }), /needs its own usdFeed/);
    for (const v of [59, 172_801, "x"]) {
      assert.throws(() => cfg({ tokens: { ETH: { address: ZERO, decimals: 18 }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD, maxFeedAgeS: v } } }), /maxFeedAgeS must be an integer/);
    }
  });
});

describe("follow-ups", () => {
  it("(a) a depth that rounds to 0 WAD (decimals > 18) refuses the pool instead of emitting zero liquidity", () => {
    const h0 = cfg().cycles[0].hops[0];
    const hop36 = { ...h0, tokenIn: { ...h0.tokenIn, decimals: 36n } };
    assert.throws(() => decodeUniV4LiveHop(hop36, REAL.slot0_500, u256(1_000n)), { code: "V4_POOL_UNAVAILABLE" });
    const live = decodeUniV4LiveHop(hop36, REAL.slot0_500, REAL.liq_500); // real depth still decodes at 36 decimals
    assert.ok(live.poolLiquidityInWad > 0n);
  });

  it("(b) with the live feed set, a non-array UNIV4_OPPORTUNITIES_JSON refuses as a non-empty one does", () => {
    const env = (over) => ({
      UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_RPC_URLS: "https://rpc-a.example.invalid,https://rpc-b.example.invalid",
      UNIV4_HOOK_LIVE_FEED_JSON: JSON.stringify(feedConfig()), UNIV4_FLUID_STATE_DIR: fs.mkdtempSync(path.join(os.tmpdir(), "apex-univ4-r2-")), ...over,
    });
    for (const v of ["{}", "{\"opportunityId\":\"x\"}", "1", "\"rows\""]) {
      assert.throws(() => loadRunnerConfig(env({ UNIV4_OPPORTUNITIES_JSON: v })), /UNIV4_OPPORTUNITIES_JSON must be unset or \[\]/, v);
    }
    assert.throws(() => loadRunnerConfig(env({ UNIV4_OPPORTUNITIES_JSON: "[{\"opportunityId\":\"x\"}]" })), /not both/);
    assert.ok(loadRunnerConfig(env({ UNIV4_OPPORTUNITIES_JSON: "[]" })).hookLiveFeed);
    assert.ok(loadRunnerConfig(env({})).hookLiveFeed);
  });

  it("(c) the native token must be 18 decimals; a native settlement price is rounded down, gas up", async () => {
    for (const d of [0, 6, 17, 19, 36]) {
      assert.throws(() => cfg({ tokens: { ETH: { address: ZERO, decimals: d }, USDC: { address: USDC, decimals: 6, usdFeed: USDC_USD } } }), /native token .* 18 decimals/, String(d));
    }
    const res = await read([mockProvider(), mockProvider()]);
    assert.equal(res.rows[0].nativePriceUsdMicros, 1_505_697_515n);
    assert.equal(res.rows[0].settlementTokenPriceUsdMicros, 1_505_697_514n);
  });

  it("(d) a plan priced at the feed's block carries minBlockNumber = that block; a row with no bigint block carries none", () => {
    const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
    const EXECUTOR = A(0xe6e6); const PM = A(0x4444); const TOKEN0 = A(0x10); const TOKEN1 = A(0x20);
    const route = {
      chainId: 1, path: "UNIV4_UNLOCK", poolManager: PM, profitToken: TOKEN0, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "1",
      steps: [
        { kind: "v4Swap", poolManager: PM, currency0: TOKEN0, currency1: TOKEN1, fee: 500, tickSpacing: 10, zeroForOne: true, amountSpecified: "-1000000000" },
        { kind: "v4Take", poolManager: PM, currency: TOKEN0, to: "$EXECUTOR", amount: "6000000" },
      ],
    };
    const key = v4PoolKey({ currency0: TOKEN0, currency1: TOKEN1, fee: 500, tickSpacing: 10, hooks: ZERO });
    const build = (row) => buildUniv4FluidLivePlans({
      candidates: [{ opportunityId: "u1", rawNetProfitUsdMicros: 6_000_000n }], feedById: new Map([["u1", { execution: route, ...row }]]),
      gateById: new Map([["u1", { hookSafetyPassed: true, v4Pools: [{ id: key.id, hook: key.hooks, fee: key.fee }] }]]), routes: new Map(),
      executorByChain: new Map([[1, EXECUTOR]]), nativeUsdMicro: 3_000_000_000n,
    });
    const priced = build({ blockNumber: N });
    assert.equal(priced.plans.length, 1, JSON.stringify(priced.skipped));
    assert.equal(priced.plans[0].minBlockNumber, N);
    for (const row of [{}, { blockNumber: 123 }, { blockNumber: "123" }, { blockNumber: 0n }]) {
      const p = build(row);
      assert.equal(p.plans.length, 1);
      assert.equal(Object.hasOwn(p.plans[0], "minBlockNumber"), false, JSON.stringify(row, (_, v) => (typeof v === "bigint" ? `${v}n` : v)));
    }
  });

  it("the honest two-provider read still scans: rows stamped with the attested block", async () => {
    const res = await read([mockProvider(), mockProvider()]);
    assert.equal(res.blockNumber, N);
    assert.equal(res.rows[0].blockNumber, N);
    assert.equal(res.rows[0].timestampMs, TS * 1000n);
    assert.equal(scanUniV4Opportunities(res.rows, {}, NOW).results[0].skipReason, "NO_POSITIVE_CYCLIC_EDGE");
  });
});
