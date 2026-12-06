/**
 * W67-MAX (lane-b): backrun-only multi-hop flash-arb engine, oracle same-block backrun, I11 order guard, adaptive
 * auction bidder and multi-builder fan-out. Offline, pure BigInt, no keys, no network.
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as E from "../../backrun_multihop_auction_engine.mjs";

const W = E.WAD;
const e18 = (n) => BigInt(n) * W;
const usd = (wei) => wei * 3_000n; // USD in WAD, WETH at $3,000
const hash = (byte) => `0x${byte.repeat(32)}`;
const WHALE_TX = hash("ab");
const ORACLE_TX = hash("cd");

const sp3000 = E.sqrtPriceX96FromPriceWad(3_000n * W);
const L = E.v3LiquidityFromReserve0(e18(5_000), sp3000);
const v3Pool = (id, token1) => ({
  id, kind: "v3", token0: "WETH", token1, feePpm: 500n, sqrtPriceX96: sp3000,
  segments: [
    { sqrtLowerX96: E.sqrtPriceX96FromPriceWad(2_000n * W), sqrtUpperX96: E.sqrtPriceX96FromPriceWad(2_500n * W), liquidity: L / 2n },
    { sqrtLowerX96: E.sqrtPriceX96FromPriceWad(2_500n * W), sqrtUpperX96: sp3000, liquidity: L },
    { sqrtLowerX96: sp3000, sqrtUpperX96: E.sqrtPriceX96FromPriceWad(3_600n * W), liquidity: L },
    { sqrtLowerX96: E.sqrtPriceX96FromPriceWad(3_600n * W), sqrtUpperX96: E.sqrtPriceX96FromPriceWad(4_500n * W), liquidity: L / 2n },
  ],
});
const FLUID = {
  id: "FLUID_WETH_DAI", kind: "fluid", token0: "WETH", token1: "DAI", feePpm: 500n,
  imaginaryReserve0: e18(8_000), imaginaryReserve1: e18(24_000_000), realReserve0: e18(4_000), realReserve1: e18(12_000_000),
};
const CURVE_USDC_DAI = { id: "CURVE_USDC_DAI", kind: "curve", token0: "USDC", token1: "DAI", feePpm: 100n, amp: 200n, balances: [e18(50_000_000), e18(50_000_000)] };
const POOLS_3HOP = [
  { id: "UNIV2_WETH_USDC", kind: "v2", token0: "WETH", token1: "USDC", feePpm: 3_000n, reserve0: e18(10_000), reserve1: e18(30_000_000) },
  v3Pool("UNIV3_WETH_USDC", "USDC"),
  CURVE_USDC_DAI,
  FLUID,
];
const POOLS_4HOP = [
  v3Pool("UNIV3_WETH_USDT", "USDT"),
  { id: "CURVE_USDT_USDC", kind: "curve", token0: "USDT", token1: "USDC", feePpm: 100n, amp: 500n, balances: [e18(40_000_000), e18(40_000_000)] },
  CURVE_USDC_DAI,
  FLUID,
];
const LENDERS = [
  { name: "BALANCER", feeBps: 0n, liquidity: { WETH: e18(100), USDC: e18(500_000) } },
  { name: "MORPHO", feeBps: 0n, liquidity: { WETH: e18(1_500), USDC: e18(800_000) } },
  { name: "UNIV4", feeBps: 0n, liquidity: { WETH: e18(500) } },
  { name: "AAVE_V3", feeBps: 5n, liquidity: { WETH: e18(100_000), USDC: e18(100_000_000) } },
];
const ANCHORS = [{ token: "WETH", weiPerTokenWad: W }, { token: "USDC", weiPerTokenWad: W / 3_000n }];
const ARB = (pools, extra = {}) => ({ pools, poolAllowlist: pools.map((p) => p.id), anchors: ANCHORS, lenders: LENDERS, gasPriceWei: 20n * 10n ** 9n, ...extra });
const whale = (amountWeth, extra = {}) => ({ targetTxHash: WHALE_TX, poolId: "FLUID_WETH_DAI", tokenIn: "WETH", amountIn: e18(amountWeth), source: "MEV_SHARE_HINT", ...extra });

function refusal(code) {
  return (err) => err instanceof E.BackrunEngineRefusal && err.code === code;
}

test("module ships disarmed: no broadcast, no signing, no network, no I/O imports", () => {
  assert.equal(E.LIVE_BROADCAST_CAPABLE, false);
  assert.equal(E.SIGNS_TRANSACTIONS, false);
  assert.equal(E.NETWORK_CALLS, false);
  const src = fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "backrun_multihop_auction_engine.mjs"), "utf8");
  assert.ok(!src.includes("\r"), "LF line endings");
  const imports = [...src.matchAll(/^import .* from "([^"]+)";$/gm)].map((m) => m[1]);
  assert.deepEqual(imports, ["node:crypto"]);
  assert.ok(!/\bfetch\(|WebSocket|node:https?|node:net|node:fs|evm_live_signer|signTransaction/.test(src));
});

test("exact math: isqrt, v2 / v3 multi-tick / curve / fluid quotes are pure and never mutate the input", () => {
  for (const n of [0n, 1n, 2n, 99n, 10n ** 40n + 7n, 3_000n * E.Q192]) {
    const r = E.isqrt(n);
    assert.ok(r * r <= n && (r + 1n) * (r + 1n) > n);
  }
  for (const raw of POOLS_3HOP) {
    const pool = E.normalizePool(raw);
    const snap = JSON.stringify(pool, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
    const tIn = pool.token0;
    const q = E.quotePool(pool, tIn, e18(10));
    assert.ok(q.amountOut > 0n, raw.id);
    assert.equal(JSON.stringify(pool, (_k, v) => (typeof v === "bigint" ? v.toString() : v)), snap, `${raw.id} not mutated`);
    // Round trip through the same pool always loses (fees), so no free money from one pool.
    const back = E.quotePool(q.nextPool, q.tokenOut, q.amountOut);
    assert.ok(back.amountOut < e18(10), `${raw.id} round trip loses`);
  }
  // v3: a swap big enough to cross two tick segments still prices consistently (more in -> more out, worse rate).
  const v3 = E.normalizePool(POOLS_3HOP[1]);
  const small = E.quotePool(v3, "WETH", e18(10)).amountOut;
  const big = E.quotePool(v3, "WETH", e18(3_000));
  assert.ok(big.nextPool.activeIndex < v3.activeIndex, "crossed into a lower segment");
  assert.ok(big.amountOut * 10n < small * 3_000n, "average rate worsens with size");
  assert.throws(() => E.quotePool(v3, "WETH", 1.5), refusal("INPUT_NOT_EXACT_INTEGER"));
  // Fluid: a swap larger than the real reserve returns 0 (the venue reverts).
  assert.equal(E.quotePool(E.normalizePool(FLUID), "DAI", e18(40_000_000)).amountOut, 0n);
});

test("$15k-$25k 3-hop whale-swap backrun that the naive 2-hop scanner misses entirely", () => {
  const twoHop = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP, { maxHops: 2 }) });
  assert.equal(twoHop.status, "NO_EDGE");
  assert.equal(twoHop.ranked.length, 0);

  const snapshot = JSON.stringify(POOLS_3HOP, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP, { maxHops: 3 }) });
  assert.equal(JSON.stringify(POOLS_3HOP, (_k, v) => (typeof v === "bigint" ? v.toString() : v)), snapshot, "base graph not mutated");
  assert.equal(r.status, "PLANNED");
  const o = r.opportunity;
  assert.equal(o.hops, 3);
  assert.equal(o.anchor, "WETH");
  assert.deepEqual(o.path.map((e) => e.poolId), ["UNIV2_WETH_USDC", "CURVE_USDC_DAI", "FLUID_WETH_DAI"]);
  assert.deepEqual(o.dirtyPools, ["FLUID_WETH_DAI"]);
  assert.ok(o.spotProductWad > W);
  assert.ok(usd(o.netProfitWei) >= 15_000n * W && usd(o.netProfitWei) <= 25_000n * W, `net $${usd(o.netProfitWei) / W}`);
  // Global multi-lender sizing: borrow > Balancer's 100 WETH, so the 0-bps lenders fill first and Aave (5 bps) is unused.
  assert.ok(o.borrowAmount > e18(100));
  assert.deepEqual(o.lenderAllocation.map((p) => p.lender), ["BALANCER", "MORPHO"]);
  assert.equal(o.lenderAllocation[0].amount, e18(100));
  assert.equal(o.flashFee, 0n);
  // _checkNoLoss: output covers borrow + fee + minProfit, minProfit > 0.
  assert.ok(o.minProfit > 0n && o.grossOut >= o.borrowAmount + o.flashFee + o.minProfit);
  // Ranked list holds the alternative v3 route too, best first.
  assert.ok(r.ranked.length >= 2);
  for (let i = 1; i < r.ranked.length; i += 1) assert.ok(r.ranked[i - 1].netProfitWei >= r.ranked[i].netProfitWei);
  // Bundle is exactly [whale tx, our executor plan].
  const b = r.bundle;
  assert.equal(b.placement, "BACKRUN_ONLY");
  assert.equal(b.targetIndex, 0);
  assert.equal(b.ourIndex, 1);
  assert.equal(b.txs[0].txHash, WHALE_TX);
  assert.equal(b.txs[1].plan.executor, "ApexAtomicFlashExecutorV3");
  assert.equal(b.txs[1].plan.calldataOrigin, "OWN_DETERMINISTIC");
  assert.equal(b.txs[1].plan.signed, false);
  assert.equal(E.assertBackrunOnlyOrder(b), true);
});

test("$10k-$25k 4-hop dislocation that 2-hop and 3-hop scans both miss", () => {
  for (const h of [2, 3]) {
    assert.equal(E.planPendingWhaleSwapBackrun({ pendingSwap: whale(350), ...ARB(POOLS_4HOP, { maxHops: h }) }).status, "NO_EDGE");
  }
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(350), ...ARB(POOLS_4HOP, { maxHops: 4 }) });
  assert.equal(r.status, "PLANNED");
  assert.equal(r.opportunity.hops, 4);
  const net = usd(r.opportunity.netProfitWei);
  assert.ok(net >= 10_000n * W && net <= 25_000n * W, `net $${net / W}`);
  assert.ok(r.stats.cyclesExamined > 0 && r.stats.maxHops === 4);
});

test("dirty-edge filter and spot-product prune: an untouched graph yields nothing", () => {
  const r = E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: ["FLUID_WETH_DAI"] });
  assert.equal(r.best, null);
  assert.ok(r.stats.prunedBySpot > 0, "balanced cycles are pruned before sizing");
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: [] }), refusal("DIRTY_POOLS_REQUIRED"));
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: ["FLUID_WETH_DAI"], maxHops: 5 }), refusal("MAX_HOPS_INVALID"));
});

test("honeypot defense: unlisted pools refuse, both as the target and anywhere in the graph", () => {
  const allowlist = POOLS_3HOP.map((p) => p.id).filter((id) => id !== "FLUID_WETH_DAI");
  assert.throws(
    () => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), poolAllowlist: allowlist }),
    refusal("I11_POOL_NOT_ALLOWLISTED"),
  );
  const bait = { id: "BAIT_WETH_USDC", kind: "v2", token0: "WETH", token1: "USDC", feePpm: 0n, reserve0: e18(1), reserve1: e18(1_000_000) };
  assert.throws(
    () => E.findBestMultiHopFlashArb({ ...ARB([...POOLS_3HOP, bait]), poolAllowlist: POOLS_3HOP.map((p) => p.id), dirtyPoolIds: ["FLUID_WETH_DAI"] }),
    refusal("I11_POOL_NOT_ALLOWLISTED"),
  );
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), poolAllowlist: undefined, dirtyPoolIds: ["FLUID_WETH_DAI"] }), refusal("POOL_ALLOWLIST_REQUIRED"));
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300, { source: "GUESS" }), ...ARB(POOLS_3HOP) }), refusal("PENDING_SOURCE_UNSUPPORTED"));
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300, { targetTxHash: "0x1234" }), ...ARB(POOLS_3HOP) }), refusal("TX_HASH_INVALID"));
});

test("I11: frontrun, sandwich, copied calldata and odd shapes are refused", () => {
  const good = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP) }).bundle;
  const target = good.txs[0];
  const ours = good.txs[1];
  const mk = (txs, extra = {}) => ({ placement: "BACKRUN_ONLY", targetIndex: 0, ourIndex: 1, txs, ...extra });
  assert.throws(() => E.assertBackrunOnlyOrder(mk([ours, target], { targetIndex: 1, ourIndex: 0 })), refusal("I11_FRONTRUN_FORBIDDEN"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([ours, target, ours])), refusal("I11_SANDWICH_FORBIDDEN"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, ours, target])), refusal("I11_FRONTRUN_FORBIDDEN"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, ours], { placement: "FRONTRUN" })), refusal("I11_PLACEMENT_FORBIDDEN"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, ours, ours])), refusal("I11_BUNDLE_SHAPE_REFUSED"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, ours], { ourIndex: 2 })), refusal("I11_BUNDLE_SHAPE_REFUSED"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([ours])), refusal("I11_NO_TARGET_TX"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, { role: "RIVAL" }])), refusal("I11_UNKNOWN_LEG"));
  const copied = { role: "OURS", plan: { ...ours.plan, calldataOrigin: "COPIED_FROM_PENDING_TX" } };
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, copied])), refusal("I11_CALLDATA_COPY_FORBIDDEN"));
  const zeroFloor = { role: "OURS", plan: { ...ours.plan, minProfit: 0n } };
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, zeroFloor])), refusal("I11_MIN_PROFIT_REQUIRED"));
  const signed = { role: "OURS", plan: { ...ours.plan, signed: true } };
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, signed])), refusal("DISARMED_PLAN_REQUIRED"));
});

const ORACLE_BASE = () => ({
  pendingOracle: { feedId: "ETH/USD", newAnswer: 2_400n * 10n ** 8n, updatedAt: 1_000n, targetTxHash: ORACLE_TX, blockNumber: 21_000_000n, txIndex: 42n },
  nowSec: 1_005n,
  feeds: { "ETH/USD": { asset: "WETH", decimals: 8n } },
  pricesWad: { WETH: 3_000n * W, USDC: W },
  tokenDecimals: { WETH: 18n, USDC: 6n },
  borrowers: [
    { id: "whale-morpho", protocol: "MORPHO", collateralToken: "WETH", collateralAmount: e18(1_000), debtToken: "USDC", debtAmount: 2_200_000n * 10n ** 6n, liquidationThresholdBps: 8_250n, liquidationBonusBps: 500n, closeFactorBps: 5_000n },
    { id: "healthy-aave", protocol: "AAVE_V3", collateralToken: "WETH", collateralAmount: e18(1_000), debtToken: "USDC", debtAmount: 1_000_000n * 10n ** 6n, liquidationThresholdBps: 8_250n },
    { id: "already-under", protocol: "FLUID", collateralToken: "WETH", collateralAmount: e18(100), debtToken: "USDC", debtAmount: 260_000n * 10n ** 6n, liquidationThresholdBps: 8_250n },
    { id: "unknown-venue", protocol: "RANDOM_LENDER", collateralToken: "WETH", collateralAmount: e18(1), debtToken: "USDC", debtAmount: 2_500n * 10n ** 6n, liquidationThresholdBps: 8_250n },
  ],
  lenders: [
    { name: "BALANCER", feeBps: 0n, liquidity: { USDC: 500_000n * 10n ** 6n } },
    { name: "MORPHO", feeBps: 0n, liquidity: { USDC: 800_000n * 10n ** 6n } },
    { name: "AAVE_V3", feeBps: 5n, liquidity: { USDC: 10_000_000n * 10n ** 6n } },
  ],
  nativeUsdWad: 2_400n * W,
  gasPriceWei: 30n * 10n ** 9n,
});

test("Chainlink transmit() same-block backrun liquidates the newly underwater whale at txIndex + 1", () => {
  const r = E.planPendingOracleBackrun(ORACLE_BASE());
  assert.equal(r.status, "PLANNED");
  assert.equal(r.opportunity.borrower, "whale-morpho");
  assert.ok(r.opportunity.hfBefore >= W && r.opportunity.hfAfter < W);
  assert.equal(r.opportunity.hfAfter, (9n * W) / 10n);
  assert.equal(r.opportunity.repay, 1_100_000n * 10n ** 6n);
  // 1.1M USDC * 1.05 / $2,400 = 481.25 WETH seized.
  assert.equal(r.opportunity.seize, 48_125n * 10n ** 16n);
  // Multi-lender: 500k Balancer + 600k Morpho, both 0 bps, so no Aave fee.
  assert.deepEqual(r.opportunity.lenderAllocation.map((p) => [p.lender, p.amount]), [["BALANCER", 500_000n * 10n ** 6n], ["MORPHO", 600_000n * 10n ** 6n]]);
  assert.equal(r.opportunity.flashFee, 0n);
  assert.ok(r.opportunity.netProfitWei > e18(20), "> 20 ETH net after slippage and gas");
  assert.deepEqual(r.landing, { blockNumber: 21_000_000n, txIndex: 43n, sameBlock: true });
  assert.equal(r.bundle.txs[0].txHash, ORACLE_TX);
  assert.equal(r.bundle.txs[1].plan.action, "FLASH_LIQUIDATE");
  assert.ok(r.bundle.txs[1].plan.minProfit > 0n);
  assert.equal(E.assertBackrunOnlyOrder(r.bundle), true);
  const reasons = Object.fromEntries(r.skipped.map((s) => [s.id, s.reason]));
  assert.deepEqual(reasons, { "healthy-aave": "STILL_HEALTHY", "already-under": "ALREADY_LIQUIDATABLE", "unknown-venue": "PROTOCOL_NOT_SUPPORTED" });
});

test("oracle backrun refuses stale, future, non-positive and unknown-feed updates", () => {
  const with_ = (patch, top = {}) => { const b = ORACLE_BASE(); Object.assign(b.pendingOracle, patch); return { ...b, ...top }; };
  assert.throws(() => E.planPendingOracleBackrun(with_({ newAnswer: 0n })), refusal("ORACLE_ANSWER_NON_POSITIVE"));
  assert.throws(() => E.planPendingOracleBackrun(with_({ newAnswer: -5n })), refusal("ORACLE_ANSWER_NON_POSITIVE"));
  assert.throws(() => E.planPendingOracleBackrun(with_({ updatedAt: 500n })), refusal("ORACLE_UPDATE_STALE"));
  assert.throws(() => E.planPendingOracleBackrun(with_({ updatedAt: 2_000n })), refusal("ORACLE_UPDATE_FUTURE"));
  assert.throws(() => E.planPendingOracleBackrun(with_({ feedId: "BTC/USD" })), refusal("ORACLE_FEED_UNKNOWN"));
  // A mild update that liquidates nobody plans nothing.
  assert.equal(E.planPendingOracleBackrun(with_({ newAnswer: 2_950n * 10n ** 8n })).status, "NO_LIQUIDATABLE");
});

test("adaptive bidder escalates 55% -> 90%+ to take the win from an 80% rival, then shades back when uncontested", () => {
  const bidder = E.createAdaptiveAuctionBidder();
  const key = { chainId: 1, venue: "UNIV3_WETH_USDC", sizeBucket: E.sizeBucketForUsdWad(18_000n * W) };
  assert.equal(key.sizeBucket, "5K_50K");
  const opp = { ...key, netProfitWei: e18(6), minNetProfitWei: e18(1) / 4n, gasCostWei: 10n ** 16n, maxTxCostWei: 10n ** 17n };

  const q1 = bidder.quoteBid(opp);
  assert.equal(q1.status, "BID");
  assert.equal(q1.bidShareBps, 5_500n);
  // Static 80% rival bot wins the first auction.
  const rivalBid = (opp.netProfitWei * 8_000n) / 10_000n;
  assert.ok(q1.totalBidWei < rivalBid);
  assert.equal(bidder.recordOutcome({ ...key, won: false, ourBidShareBps: q1.bidShareBps, winningBidShareBps: 8_000n, contested: true }).mode, "ESCALATE");

  const q2 = bidder.quoteBid(opp);
  assert.ok(q2.bidShareBps >= 9_000n && q2.bidShareBps <= 9_200n, `escalated to ${q2.bidShareBps}`);
  assert.ok(q2.totalBidWei > rivalBid, "now outbids the 80% rival");
  assert.ok(q2.retainedWei >= opp.minNetProfitWei && q2.retainedWei > 0n);
  assert.equal(opp.netProfitWei - q2.totalBidWei, q2.retainedWei);
  bidder.recordOutcome({ ...key, won: true, ourBidShareBps: q2.bidShareBps, contested: true });
  assert.ok(bidder.nextShareBps(key) > 8_000n, "holds above the rival while contested");

  // Rival leaves; uncontested wins shade the share back down into [45%, 60%].
  const seen = [];
  for (let i = 0; i < 6; i += 1) {
    const q = bidder.quoteBid(opp);
    seen.push(q.bidShareBps);
    bidder.recordOutcome({ ...key, won: true, ourBidShareBps: q.bidShareBps, contested: false });
  }
  const final = bidder.nextShareBps(key);
  assert.ok(final >= 4_500n && final <= 6_000n, `shaded to ${final}`);
  assert.equal(final, 4_500n);
  for (let i = 1; i < seen.length; i += 1) assert.ok(seen[i] <= seen[i - 1]);
});

test("bidder hard limits: 96% ceiling, min net profit floor, tx-cost cap, radar prior", () => {
  assert.throws(() => E.createAdaptiveAuctionBidder({ maxBidShareBps: 9_700n }), refusal("BID_CEILING_EXCEEDED"));
  const bidder = E.createAdaptiveAuctionBidder({ maxBidShareBps: 9_600n });
  const key = { chainId: 8453, venue: "AERO", sizeBucket: "GT_50K" };
  bidder.recordOutcome({ ...key, won: false, ourBidShareBps: 9_000n, winningBidShareBps: 9_900n, contested: true });
  assert.equal(bidder.nextShareBps(key), 9_600n, "never above the hard ceiling");
  // Bid shrinks so that netProfit - bid >= minNetProfit.
  const q = bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: e18(1) / 2n, gasCostWei: 0n, maxTxCostWei: 1n });
  assert.equal(q.cappedByMinNet, true);
  assert.equal(q.retainedWei, e18(1) / 2n);
  assert.equal(bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: e18(1), maxTxCostWei: 1n }).status, "SKIP");
  assert.throws(() => bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: 0n, maxTxCostWei: 1n }), refusal("BID_MIN_NET_PROFIT_REQUIRED"));
  assert.throws(() => bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: 1n, gasCostWei: 10n, maxTxCostWei: 9n }), refusal("TX_COST_EXCEEDS_CAP"));
  // Competitor radar prior seeds a fresh key just above the observed winning share.
  const fresh = { chainId: 1, venue: "MORPHO_LIQ", sizeBucket: "5K_50K" };
  assert.equal(bidder.nextShareBps({ ...fresh, radarPriorBps: 8_500n }), 8_700n);
});

test("conditional coinbase bribe split: 0 wei bribe on revert, priority part counted in revert exposure", () => {
  const split = E.splitBidPriorityAndCoinbase({ totalBidWei: e18(5), gasUnits: 500_000n, baseFeeWei: 10n * 10n ** 9n, priorityShareBps: 1_000n, maxTxCostWei: e18(2) });
  assert.equal(split.priorityWei + split.coinbaseBribeWei, e18(5));
  assert.equal(split.maxPriorityFeePerGas, e18(5) / 10n / 500_000n);
  assert.equal(split.coinbaseBribePaidOnlyOnSuccess, true);
  assert.equal(split.coinbaseBribeCostOnRevertWei, 0n);
  assert.equal(split.revertExposureWei, 500_000n * (10n * 10n ** 9n + split.maxPriorityFeePerGas));
  assert.throws(
    () => E.splitBidPriorityAndCoinbase({ totalBidWei: e18(5), gasUnits: 500_000n, baseFeeWei: 0n, priorityShareBps: 5_000n, maxTxCostWei: e18(1) }),
    refusal("TX_COST_EXCEEDS_CAP"),
  );
});

test("multi-builder fan-out: 5 private builders, HTTPS only, no credentials, I11 re-checked, idempotent client id", () => {
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), conditionalCoinbaseBribeWei: e18(3) });
  assert.equal(r.bundle.txs[1].plan.coinbaseBribe.paidOnlyOnSuccess, true);
  const builders = [
    { name: "beaverbuild", url: "https://rpc.beaverbuild.org/" },
    { name: "titan", url: "https://rpc.titanbuilder.xyz" },
    { name: "flashbots", url: "https://relay.flashbots.net" },
    { name: "rsync", url: "https://rsync-builder.xyz" },
    { name: "mev-share", url: "https://relay.flashbots.net" },
  ];
  const plan = E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders, targetBlock: 21_000_001n });
  assert.equal(plan.liveBroadcastCapable, false);
  assert.equal(plan.builders.length, 5);
  assert.deepEqual(plan.builders.map((b) => b.builder), ["beaverbuild", "titan", "flashbots", "rsync", "mev-share"]);
  for (const b of plan.builders) {
    assert.equal(b.dispatch, "DISARMED");
    assert.ok(b.url.startsWith("https://"));
    const txs = b.payload.method === "mev_sendBundle" ? b.payload.params[0].body : b.payload.params[0].txs;
    assert.equal(txs[0].hash, WHALE_TX, "target leads");
    assert.ok(txs[1].unsignedPlanRef, "ours second, unsigned");
    assert.equal(txs.length, 2);
  }
  assert.equal(plan.builders.find((b) => b.builder === "mev-share").payload.method, "mev_sendBundle");
  // Same inputs -> same idempotent client id.
  assert.equal(E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders, targetBlock: 21_000_001n }).clientId, plan.clientId);
  assert.notEqual(E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders, targetBlock: 21_000_002n }).clientId, plan.clientId);

  const one = (b) => E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: [b], targetBlock: 1n });
  assert.throws(() => one({ name: "titan", url: "http://rpc.titanbuilder.xyz" }), refusal("BUILDER_URL_NOT_HTTPS"));
  assert.throws(() => one({ name: "titan", url: "https://user:pw@rpc.titanbuilder.xyz" }), refusal("BUILDER_URL_CREDENTIALS"));
  assert.throws(() => one({ name: "titan", url: "https://rpc.titanbuilder.xyz/?token=abc" }), refusal("BUILDER_URL_HAS_QUERY"));
  assert.throws(() => one({ name: "shady", url: "https://example.org" }), refusal("BUILDER_UNKNOWN"));
  assert.throws(() => E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: [builders[1], builders[1]], targetBlock: 1n }), refusal("BUILDER_DUPLICATE"));
  // A frontrun bundle never reaches a builder.
  const bad = { ...r.bundle, txs: [r.bundle.txs[1], r.bundle.txs[0]] };
  assert.throws(() => E.buildMultiBuilderFanoutPlan({ bundle: bad, builders, targetBlock: 1n }), refusal("I11_FRONTRUN_FORBIDDEN"));
});
