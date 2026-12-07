/**
 * W69 (Lane B) univ4_fluid_bot: the UniV4 sleeve reads a live, quorum-attested feed instead of a hand-written file.
 * Decoders are checked on real Ethereum mainnet return data (block 26,577,549); every fail-closed path is driven
 * through in-memory providers (live_feed_harness.mjs). No network, nothing signed or sent.
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { functionSelector } from "../../../keepers_evm/evm_live_signer.mjs";
import { Q192, WAD } from "../../rpc_safety.mjs";
import { STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR, scanUniV4Opportunities } from "../../univ4_scanner.mjs";
import {
  decodeChainlinkUsdMicros, decodeUniV4LiveHop, LIVE_FEED_SELECTORS, parseUniV4HookLiveFeedConfig, readUniV4HookLiveFeed,
} from "../../univ4_hook_live_feed.mjs";
import {
  BLOCK, BLOCK_TS_MS, ETH_USD, POOL_3000, POOL_500, REAL, ZERO, USDC, feedConfig, hop, liqKey, mockProvider, realState,
  roundData, slot0AtTick, slot0Key, stateKey, u256,
} from "./live_feed_harness.mjs";

const NOW = BLOCK_TS_MS + 3_000;
const cfg = (over) => parseUniV4HookLiveFeedConfig(feedConfig(over));
const read = (providers, over, nowMs = NOW) => readUniV4HookLiveFeed({ providers, config: cfg(over), nowMs });
const code = (p) => p.then(() => assert.fail("expected a refusal"), (err) => err.code);

describe("selectors and decoders on real mainnet return layouts", () => {
  it("every selector is keccak256 of its signature", () => {
    assert.equal(LIVE_FEED_SELECTORS.latestRoundData, functionSelector("latestRoundData()"));
    assert.equal(LIVE_FEED_SELECTORS.decimals, functionSelector("decimals()"));
    assert.equal(LIVE_FEED_SELECTORS.balanceOf, functionSelector("balanceOf(address)"));
    assert.equal(LIVE_FEED_SELECTORS.getEthBalance, functionSelector("getEthBalance(address)"));
    assert.equal(LIVE_FEED_SELECTORS.poolManager, functionSelector("poolManager()"));
    assert.equal(STATE_VIEW_GET_SLOT0_SELECTOR, functionSelector("getSlot0(bytes32)"));
    assert.equal(STATE_VIEW_GET_LIQUIDITY_SELECTOR, functionSelector("getLiquidity(bytes32)"));
  });

  it("the configured PoolKeys hash to the real ETH/USDC pool ids", () => {
    const c = cfg();
    assert.deepEqual(c.cycles[0].hops.map((h) => h.key.id), [POOL_500, POOL_3000]);
  });

  it("decodes the real 0.05% pool: exact price net of the 125-pip protocol fee, virtual depth and in-range cap", () => {
    const h = cfg().cycles[0].hops[0];
    const live = decodeUniV4LiveHop(h, REAL.slot0_500, REAL.liq_500);
    const P = 0x28ad6ff02e7b6fb15f09bn;
    const L = 0x106936feda04bbcn;
    assert.equal(live.slot.tick, -203156);
    assert.equal(live.slot.protocolFee, 0x07d07dn);
    assert.equal(live.slot.lpFee, 500n);
    // ETH (18) -> USDC (6): USDC per ETH in WAD = P^2 * 1e18 * 1e18 / (2^192 * 1e6), then x (1 - 125e-6)
    const gross = (P * P * WAD * 10n ** 18n) / (Q192 * 10n ** 6n);
    assert.equal(live.spotPriceWad, (gross * (1_000_000n - 125n)) / 1_000_000n);
    assert.ok(live.spotPriceWad > 1500n * WAD && live.spotPriceWad < 1510n * WAD, String(live.spotPriceWad));
    assert.equal(live.poolLiquidityInWad, (L * (1n << 96n)) / P); // ETH virtual reserve (18 decimals: raw == WAD)
    assert.ok(live.segmentCapWad > 0n && live.segmentCapWad < live.poolLiquidityInWad);
  });

  it("decodes the real 0.30% pool in the USDC -> ETH direction without a rounded reciprocal", () => {
    const h = cfg().cycles[0].hops[1];
    const live = decodeUniV4LiveHop(h, REAL.slot0_3000, REAL.liq_3000);
    const P = 0x28b704a6beb40675307d3n;
    const gross = (Q192 * WAD * 10n ** 6n) / (P * P * 10n ** 18n);
    assert.equal(live.spotPriceWad, (gross * (1_000_000n - 500n)) / 1_000_000n); // upper 12 bits: 0x1f4 = 500 pips
    assert.equal(live.poolLiquidityInWad, ((0x1e61c3bef6bc4fan * P) / (1n << 96n)) * 10n ** 12n); // USDC 6 -> WAD
  });

  it("refuses a static pool whose slot0 lpFee is not its key fee, a paused pool and a zero-liquidity pool", () => {
    const h = cfg().cycles[0].hops[0];
    assert.throws(() => decodeUniV4LiveHop(h, slot0AtTick(-203156, 0n, 3000n), REAL.liq_500), { code: "V4_POOL_FEE_MISMATCH_OR_PAUSED" });
    assert.throws(() => decodeUniV4LiveHop(h, REAL.slot0_500, u256(0n)), { code: "V4_POOL_UNAVAILABLE" });
    assert.throws(() => decodeUniV4LiveHop(h, "0x1234", REAL.liq_500), { code: "V4_POOL_UNAVAILABLE" });
  });

  it("Chainlink: real ETH/USD round, rounded up for gas and down for profit; stale, bad and incomplete rounds refuse", () => {
    const ts = BigInt(BLOCK.timestamp);
    assert.equal(decodeChainlinkUsdMicros(REAL.ethUsdRound, REAL.feedDecimals, ts, 3600n, { roundUp: true }), 1_505_697_515n);
    assert.equal(decodeChainlinkUsdMicros(REAL.ethUsdRound, REAL.feedDecimals, ts, 3600n), 1_505_697_514n);
    assert.throws(() => decodeChainlinkUsdMicros(REAL.ethUsdRound, REAL.feedDecimals, ts + 4000n, 3600n), { code: "PRICE_FEED_STALE" });
    assert.throws(() => decodeChainlinkUsdMicros(roundData({ answer: 0n, updatedAt: ts }), REAL.feedDecimals, ts, 3600n), { code: "PRICE_FEED_INVALID" });
    assert.throws(() => decodeChainlinkUsdMicros(roundData({ roundId: 5n, answeredInRound: 4n, answer: 1n, updatedAt: ts }), REAL.feedDecimals, ts, 3600n), { code: "PRICE_FEED_INVALID" });
    assert.throws(() => decodeChainlinkUsdMicros(roundData({ answer: 1n, updatedAt: ts + 1n }), REAL.feedDecimals, ts, 3600n), { code: "PRICE_FEED_STALE" });
  });
});

describe("config", () => {
  it("refuses unknown keys, an L2 chain, a broken cycle, a dynamic pool with no stated hook fee and a bare settlement token", () => {
    assert.throws(() => cfg({ extra: 1 }), /unsupported key/);
    assert.throws(() => cfg({ chainId: 8453 }), /L1 data fee/);
    const broken = feedConfig();
    broken.cycles[0].hops[1].zeroForOne = true;
    assert.throws(() => parseUniV4HookLiveFeedConfig(broken), /must start at USDC/);
    const dyn = feedConfig();
    dyn.cycles[0].hops[0] = hop(0x800000, 10, true, { hooks: "0x00000000000000000000000000000000000000c0" });
    assert.throws(() => parseUniV4HookLiveFeedConfig(dyn), /beforeSwapFeePpm/);
    const bare = feedConfig();
    delete bare.tokens.USDC.usdFeed;
    bare.cycles[0].settlementToken = "USDC";
    bare.cycles[0].hops = [hop(500, 10, false), hop(3000, 60, true)];
    assert.throws(() => parseUniV4HookLiveFeedConfig(bare), /needs a usdFeed/);
  });
});

describe("readUniV4HookLiveFeed: one quorum-attested pinned read", () => {
  it("reads the real state: rows and hops stamped with the block, two round trips, both providers pinned by hash", async () => {
    const a = mockProvider();
    const b = mockProvider();
    const res = await read([a, b]);
    assert.equal(res.blockNumber, BigInt(BLOCK.number));
    assert.equal(res.blockHash, BLOCK.hash);
    assert.equal(res.providersAgreed, 2);
    const [row] = res.rows;
    assert.equal(row.onChainHydrationError, undefined);
    assert.equal(row.opportunityId, "univ4-live:1:eth-usdc-500-3000");
    assert.equal(row.blockNumber, BigInt(BLOCK.number));
    assert.equal(row.blockHash, BLOCK.hash);
    assert.equal(row.timestampMs, BigInt(BLOCK_TS_MS));
    assert.equal(row.baseFeePerGasWei, BigInt(BLOCK.baseFeePerGas));
    assert.equal(row.priorityFeePerGasWei, 10_000_000n);
    assert.equal(row.nativePriceUsdMicros, 1_505_697_515n);
    assert.equal(row.settlementTokenPriceUsdMicros, 1_505_697_514n); // native settlement: the ETH/USD feed, rounded DOWN (profit)
    assert.ok(row.maxFlashAmountWad > 0n && row.maxFlashAmountWad <= 50n * WAD);
    assert.equal(row.maxFlashAmountWad, row.hops[0].inRangeInputCapWad, "the 0.05% pool's tick range binds first");
    for (const h of row.hops) {
      assert.equal(h.blockNumber, BigInt(BLOCK.number));
      assert.equal(h.blockHash, BLOCK.hash);
      assert.equal(h.poolKey.hooks, ZERO);
    }
    for (const p of [a, b]) {
      assert.deepEqual(p.log.map((r) => r.method).sort(), ["eth_call", "eth_chainId", "eth_getBlockByNumber"]);
      assert.deepEqual(p.log.find((r) => r.method === "eth_call").params[1], { blockHash: BLOCK.hash, requireCanonical: true });
    }
    // the scanner accepts the live row as is (the real pools are ~20 bp apart: no edge after fees)
    const scan = scanUniV4Opportunities(res.rows, {}, NOW);
    assert.equal(scan.results[0].skipReason, "NO_POSITIVE_CYCLIC_EDGE");
  });

  it("pins the LOWEST head when providers are within maxHeadSpreadBlocks", async () => {
    const ahead = { ...BLOCK, number: "0x1958a8e", hash: `0x${"ab".repeat(32)}`, timestamp: "0x6b168160" };
    const a = mockProvider({ block: ahead });
    const b = mockProvider();
    const res = await read([a, b], {}, Number(BigInt(ahead.timestamp)) * 1000 + 1000);
    assert.equal(res.blockHash, BLOCK.hash);
  });

  it("fails closed: stale head, future head, wrong chain, single provider, head divergence", async () => {
    assert.equal(await code(read([mockProvider(), mockProvider()], {}, BLOCK_TS_MS + 20_000)), "LIVE_FEED_STALE_HEAD");
    assert.equal(await code(read([mockProvider(), mockProvider()], {}, BLOCK_TS_MS - 5_000)), "LIVE_FEED_STALE_HEAD");
    assert.equal(await code(read([mockProvider(), mockProvider({ chainId: "0x2105" })])), "LIVE_FEED_WRONG_CHAIN");
    assert.equal(await code(read([mockProvider()])), "LIVE_FEED_QUORUM_UNMET");
    const down = mockProvider({ onCall: () => { throw new Error("ECONNRESET"); } });
    assert.equal(await code(read([mockProvider(), down])), "LIVE_FEED_QUORUM_UNMET");
    const far = mockProvider({ block: { ...BLOCK, number: "0x1958a91", hash: `0x${"cd".repeat(32)}` } });
    assert.equal(await code(read([mockProvider(), far])), "LIVE_FEED_HEAD_DIVERGENCE");
  });

  it("fails closed: a provider that disagrees on state, a non-canonical block, a reverted batch, a malformed return", async () => {
    const lying = realState({ [slot0Key(POOL_500)]: slot0AtTick(-203000, 0x07d07dn, 500n) });
    assert.equal(await code(read([mockProvider(), mockProvider({ state: lying })])), "LIVE_FEED_PROVIDER_DISAGREEMENT");
    assert.equal(await code(read([mockProvider(), mockProvider({ canonical: [] })])), "LIVE_FEED_READ_FAILED");
    const revert = mockProvider({ onCall: (m) => (m === "eth_call" ? Promise.reject(Object.assign(new Error("execution reverted"), { code: 3 })) : undefined) });
    assert.equal(await code(read([revert, mockProvider()])), "LIVE_FEED_READ_FAILED");
    const junk = (ret) => mockProvider({ onCall: (m) => (m === "eth_call" ? ret : undefined) });
    assert.equal(await code(read([junk("0x1234"), junk("0x1234")])), "LIVE_FEED_MALFORMED_RETURN");
    assert.equal(await code(read([junk({ not: "hex" }), junk({ not: "hex" })])), "LIVE_FEED_READ_FAILED");
  });

  it("refuses the whole feed on a wrong StateView manager or a stale native price", async () => {
    const wrongPm = realState({ [stateKey("0x7ffe42c4a5deea5b0fec41c94c136cf115597227", LIVE_FEED_SELECTORS.poolManager)]: u256(1n) });
    assert.equal(await code(read([mockProvider({ state: wrongPm }), mockProvider({ state: wrongPm })])), "STATE_VIEW_MANAGER_MISMATCH");
    const old = realState({ [stateKey(ETH_USD, LIVE_FEED_SELECTORS.latestRoundData)]: roundData({ answer: 150_000_000_000n, updatedAt: BigInt(BLOCK.timestamp) - 100_000n }) });
    assert.equal(await code(read([mockProvider({ state: old }), mockProvider({ state: old })])), "PRICE_FEED_STALE");
  });

  it("one reverted pool fails only its own cycle, with a reason", async () => {
    const over = feedConfig();
    over.cycles.push({ id: "eth-usdc-3000-500", settlementToken: "ETH", maxFlashAmount: "5", hops: [hop(3000, 60, true), hop(500, 10, false)] });
    over.cycles.push({ id: "usdc-eth-usdc", settlementToken: "USDC", maxFlashAmount: "1000", hops: [hop(3000, 60, false), hop(0x800000, 10, true, { hooks: "0x00000000000000000000000000000000000000c0", beforeSwapFeePpm: 2500 })] });
    const st = realState();
    const providers = [mockProvider({ state: st }), mockProvider({ state: st })];
    const res = await readUniV4HookLiveFeed({ providers, config: parseUniV4HookLiveFeedConfig(over), nowMs: NOW });
    assert.equal(res.rows.length, 3);
    assert.equal(res.rows[0].onChainHydrationError, undefined);
    assert.equal(res.rows[1].onChainHydrationError, undefined);
    assert.equal(res.rows[2].onChainHydrationError, "LIVE_FEED_READ_FAILED:s0", "the hooked pool is not in the state map: it reverts");
    assert.equal(res.rows[2].blockHash, BLOCK.hash);
  });

  it("a hooked dynamic-fee pool prices the higher of the stated hook fee and the live slot0 lpFee", async () => {
    const hook = "0x00000000000000000000000000000000000000c0";
    const over = feedConfig();
    over.cycles[0].hops[0] = hop(0x800000, 10, true, { hooks: hook, beforeSwapFeePpm: 2500, afterSwapFeePpm: 100 });
    const c = parseUniV4HookLiveFeedConfig(over);
    const id = c.cycles[0].hops[0].key.id;
    const st = realState({ [slot0Key(id)]: slot0AtTick(-203155, 0n, 3000n), [liqKey(id)]: REAL.liq_500 });
    const res = await readUniV4HookLiveFeed({ providers: [mockProvider({ state: st }), mockProvider({ state: st })], config: c, nowMs: NOW });
    const h0 = res.rows[0].hops[0];
    assert.equal(res.rows[0].onChainHydrationError, undefined);
    assert.equal(h0.poolKey.hooks, hook);
    assert.equal(h0.isDynamicFeeHook, true);
    assert.equal(h0.beforeSwapFeePpm, 3000n);
    assert.equal(h0.afterSwapFeePpm, 100n);
    const lower = parseUniV4HookLiveFeedConfig({ ...over, cycles: [{ ...over.cycles[0], hops: [hop(0x800000, 10, true, { hooks: hook, beforeSwapFeePpm: 4000 }), over.cycles[0].hops[1]] }] });
    const res2 = await readUniV4HookLiveFeed({ providers: [mockProvider({ state: st }), mockProvider({ state: st })], config: lower, nowMs: NOW });
    assert.equal(res2.rows[0].hops[0].beforeSwapFeePpm, 4000n);
  });

  it("the token decimals read on chain must match the config", async () => {
    const st = realState({ [stateKey(USDC, LIVE_FEED_SELECTORS.decimals)]: u256(18n) });
    const res = await read([mockProvider({ state: st }), mockProvider({ state: st })]);
    assert.equal(res.rows[0].onChainHydrationError, "LIVE_FEED_TOKEN_DECIMALS_MISMATCH");
  });
});
