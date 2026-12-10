/**
 * W67-MAX (lane-b): backrun-only multi-hop flash-arb engine, oracle same-block backrun, I11 order guard, adaptive
 * auction bidder and multi-builder fan-out. Offline, pure BigInt, no keys, no network.
 * Review regressions are tagged with their item ids (P0-1 .. P2-6).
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
const ser = (v) => JSON.stringify(v, (_k, x) => (typeof x === "bigint" ? x.toString() : x));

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
const planned3 = () => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP) });

function refusal(code) {
  return (err) => err instanceof E.BackrunEngineRefusal && err.code === code;
}

const BUILDERS = [
  { name: "beaverbuild", url: "https://rpc.beaverbuild.org/" },
  { name: "titan", url: "https://rpc.titanbuilder.xyz" },
  { name: "flashbots", url: "https://relay.flashbots.net" },
  { name: "rsync", url: "https://rsync-builder.xyz" },
  { name: "mev-share", url: "https://relay.flashbots.net" },
];

// ------------------------------------------------------------------------------------------------ basics

test("module ships disarmed: no broadcast, no signing, no network, no I/O imports, LF only", () => {
  assert.equal(E.LIVE_BROADCAST_CAPABLE, false);
  assert.equal(E.SIGNS_TRANSACTIONS, false);
  assert.equal(E.NETWORK_CALLS, false);
  const here = path.dirname(fileURLToPath(import.meta.url));
  const src = fs.readFileSync(path.join(here, "..", "..", "backrun_multihop_auction_engine.mjs"), "utf8");
  assert.ok(!src.includes("\r"), "LF line endings (engine)");
  assert.ok(!fs.readFileSync(fileURLToPath(import.meta.url), "utf8").includes("\r"), "LF line endings (test)");
  const imports = [...src.matchAll(/^import .* from "([^"]+)";$/gm)].map((m) => m[1]);
  assert.deepEqual(imports, ["node:crypto"]);
  assert.ok(!/\bfetch\(|WebSocket|node:https?|node:net|node:dns|node:fs|evm_live_signer|signTransaction/.test(src));
});

test("exact math: isqrt, v2 / v3 multi-tick / curve / fluid quotes are pure and never mutate the input", () => {
  for (const n of [0n, 1n, 2n, 99n, 10n ** 40n + 7n, 3_000n * E.Q192, (1n << 256n) - 1n]) {
    const r = E.isqrt(n);
    assert.ok(r * r <= n && (r + 1n) * (r + 1n) > n);
  }
  for (const raw of POOLS_3HOP) {
    const pool = E.normalizePool(raw);
    const snap = ser(pool);
    const q = E.quotePool(pool, pool.token0, e18(10));
    assert.ok(q.amountOut > 0n, raw.id);
    assert.equal(q.tokenOut, pool.token1);
    assert.equal(ser(pool), snap, `${raw.id} not mutated`);
    const back = E.quotePool(q.nextPool, q.tokenOut, q.amountOut);
    assert.ok(back.amountOut < e18(10), `${raw.id} round trip loses`);
  }
  const v3 = E.normalizePool(POOLS_3HOP[1]);
  const small = E.quotePool(v3, "WETH", e18(10)).amountOut;
  const bigQ = E.quotePool(v3, "WETH", e18(600));
  assert.ok(bigQ.nextPool.activeIndex < v3.activeIndex, "crossed into a lower segment");
  assert.equal(bigQ.exhausted, false);
  assert.ok(bigQ.amountOut * 10n < small * 600n, "average rate worsens with size");
  assert.throws(() => E.quotePool(v3, "WETH", 1.5), refusal("INPUT_NOT_EXACT_INTEGER"));
  const fl = E.quotePool(E.normalizePool(FLUID), "DAI", e18(40_000_000));
  assert.equal(fl.amountOut, 0n);
  assert.equal(fl.exhausted, true);
  // Curve exact marginal rate agrees with a small probe quote to within 0.01 %.
  const cv = E.normalizePool({ ...CURVE_USDC_DAI, balances: [e18(30_000_000), e18(70_000_000)] });
  const [n, d] = E.spotRateFraction(cv, "USDC");
  const probe = e18(1);
  const quoted = E.quotePool(cv, "USDC", probe).amountOut;
  const exact = (probe * n) / d;
  assert.ok((exact > quoted ? exact - quoted : quoted - exact) * 10_000n < exact, `${exact} vs ${quoted}`);
});

// ------------------------------------------------------------------------------------------------ engine 1 / 2a

test("$15k-$25k 3-hop whale-swap backrun that the naive 2-hop scanner misses entirely", () => {
  const twoHop = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP, { maxHops: 2 }) });
  assert.equal(twoHop.status, "NO_EDGE");
  const snapshot = ser(POOLS_3HOP);
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP, { maxHops: 3 }) });
  assert.equal(ser(POOLS_3HOP), snapshot, "base graph not mutated");
  assert.equal(r.status, "PLANNED");
  const o = r.opportunity;
  assert.equal(o.hops, 3);
  assert.deepEqual(o.path.map((e) => e.poolId), ["UNIV2_WETH_USDC", "CURVE_USDC_DAI", "FLUID_WETH_DAI"]);
  assert.deepEqual(o.dirtyPools, ["FLUID_WETH_DAI"]);
  assert.ok(o.spotProductNum > o.spotProductDen);
  assert.ok(usd(o.netProfitWei) >= 15_000n * W && usd(o.netProfitWei) <= 25_000n * W, `net $${usd(o.netProfitWei) / W}`);
  assert.ok(o.minProfit > 0n && o.grossOut >= o.borrowAmount + o.flashFee + o.minProfit);
  for (let i = 1; i < r.ranked.length; i += 1) assert.ok(r.ranked[i - 1].netProfitWei >= r.ranked[i].netProfitWei);
  const b = r.bundle;
  assert.equal(b.placement, "BACKRUN_ONLY");
  assert.equal(b.targetIndex, 0);
  assert.equal(b.ourIndex, 1);
  assert.equal(b.txs[0].txHash, WHALE_TX);
  assert.equal(b.txs[1].plan.executor, "ApexAtomicFlashExecutorV3");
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
});

test("dirty-edge filter and exact spot-product prune: an untouched graph yields nothing", () => {
  const r = E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: ["FLUID_WETH_DAI"] });
  assert.equal(r.best, null);
  assert.ok(r.stats.prunedBySpot > 0);
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: [] }), refusal("DIRTY_POOLS_REQUIRED"));
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), dirtyPoolIds: ["FLUID_WETH_DAI"], maxHops: 5 }), refusal("MAX_HOPS_INVALID"));
});

test("honeypot defense: unlisted pools refuse, both as the target and anywhere in the graph", () => {
  const allowlist = POOLS_3HOP.map((p) => p.id).filter((id) => id !== "FLUID_WETH_DAI");
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), poolAllowlist: allowlist }), refusal("I11_POOL_NOT_ALLOWLISTED"));
  const bait = { id: "BAIT_WETH_USDC", kind: "v2", token0: "WETH", token1: "USDC", feePpm: 0n, reserve0: e18(1), reserve1: e18(1_000_000) };
  assert.throws(
    () => E.findBestMultiHopFlashArb({ ...ARB([...POOLS_3HOP, bait]), poolAllowlist: POOLS_3HOP.map((p) => p.id), dirtyPoolIds: ["FLUID_WETH_DAI"] }),
    refusal("I11_POOL_NOT_ALLOWLISTED"),
  );
  assert.throws(() => E.findBestMultiHopFlashArb({ ...ARB(POOLS_3HOP), poolAllowlist: undefined, dirtyPoolIds: ["FLUID_WETH_DAI"] }), refusal("POOL_ALLOWLIST_REQUIRED"));
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300, { source: "GUESS" }), ...ARB(POOLS_3HOP) }), refusal("PENDING_SOURCE_UNSUPPORTED"));
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300, { targetTxHash: "0x1234" }), ...ARB(POOLS_3HOP) }), refusal("TX_HASH_INVALID"));
});

// P0-2
const BTC_SP = E.sqrtPriceX96FromPriceWad(W / 600n); // WBTC(8) per USDC(6) raw at $60,000
const MIXED = [
  { id: "UNIV2_DAI_USDC", kind: "v2", token0: "DAI", token1: "USDC", feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
  {
    id: "UNIV3_USDC_WBTC", kind: "v3", token0: "USDC", token1: "WBTC", feePpm: 100n, sqrtPriceX96: BTC_SP,
    segments: [{ sqrtLowerX96: E.sqrtPriceX96FromPriceWad(W / 1_200n), sqrtUpperX96: E.sqrtPriceX96FromPriceWad(W / 300n), liquidity: E.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }],
  },
  { id: "UNIV2_WBTC_DAI", kind: "v2", token0: "WBTC", token1: "DAI", feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * 60_030n * 10n ** 18n },
];

test("P0-2: mainnet mixed-decimal DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) cycle is found, not pruned by per-hop rounding", () => {
  const norm = MIXED.map(E.normalizePool);
  // The old per-hop WAD-floored product says <= 1 and would have pruned this cycle.
  let legacy = W;
  for (const [t, i] of [["DAI", 0], ["USDC", 1], ["WBTC", 2]]) legacy = (legacy * E.spotRateWad(norm[i], t)) / W;
  assert.ok(legacy <= W, `legacy product ${legacy}`);
  const r = E.findBestMultiHopFlashArb({
    pools: MIXED, poolAllowlist: MIXED.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"],
    anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }], lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { DAI: e18(100_000_000) } }], maxHops: 3,
  });
  assert.ok(r.best, "profitable mixed-decimal cycle found");
  assert.equal(r.best.hops, 3);
  assert.deepEqual(r.best.path.map((e) => e.tokenIn), ["DAI", "USDC", "WBTC"]);
  assert.ok(r.best.grossProfit > 10n ** 16n, `profit ${r.best.grossProfit}`);
  assert.ok(r.best.spotProductNum > r.best.spotProductDen);
  // MEME(18) -> USDC(6): the WAD rate underflows to 0, the exact fraction does not.
  const meme = E.normalizePool({ id: "MEME_USDC", kind: "v2", token0: "MEME", token1: "USDC", reserve0: 10n ** 30n, reserve1: 10n ** 6n });
  assert.equal(E.spotRateWad(meme, "MEME"), 0n);
  assert.ok(E.spotRateFraction(meme, "MEME")[0] > 0n);
});

test("P0-3: Curve zero effective input returns 0 (no phantom wei); zero scaled balance refuses", () => {
  const cv = E.normalizePool(CURVE_USDC_DAI);
  for (const a of [1n, 2n]) assert.equal(E.quotePool(cv, "USDC", a).amountOut, 0n, `${a} wei in`);
  for (const a of [3n, 10n, 1_000n]) assert.ok(E.quotePool(cv, "USDC", a).amountOut < a, `${a} wei in never returns more`);
  const lowRate = E.normalizePool({ id: "C_LOW", kind: "curve", token0: "X", token1: "Y", amp: 100n, balances: [10n ** 30n, 10n ** 12n], rates: [1n, W] });
  assert.equal(E.quotePool(lowRate, "X", 10n ** 17n).amountOut, 0n, "dxXp === 0n");
  assert.throws(() => E.normalizePool({ id: "C_ZERO", kind: "curve", token0: "X", token1: "Y", amp: 100n, balances: [1n, e18(1)], rates: [1n, W] }), refusal("CURVE_BALANCE_ZERO"));
});

test("P1-4: one lender per V3 executor tx; the deepest net-best lender wins; split only when strictly cheaper", () => {
  const r = planned3();
  assert.equal(r.opportunity.lenderAllocation.length, 1);
  assert.deepEqual(r.opportunity.lenderAllocation.map((p) => p.lender), ["MORPHO"], "Morpho covers alone at 0 bps; Balancer (100) is too shallow");
  assert.equal(r.opportunity.lenderAllocation[0].amount, r.opportunity.borrowAmount);
  // Only a shallow 0-bps lender and a deep 5-bps lender: the deep lender nets more and is chosen.
  const wethOnly = [{ token: "WETH", weiPerTokenWad: W }];
  const deep = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), anchors: wethOnly, lenders: [LENDERS[0], LENDERS[3]] });
  const capped = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), anchors: wethOnly, lenders: [LENDERS[0]] });
  assert.deepEqual(deep.opportunity.lenderAllocation.map((p) => p.lender), ["AAVE_V3"]);
  assert.deepEqual(capped.opportunity.lenderAllocation.map((p) => [p.lender, p.amount]), [["BALANCER", e18(100)]]);
  assert.ok(deep.opportunity.netProfitWei > capped.opportunity.netProfitWei, "deep 5-bps lender nets more than the capped 0-bps one");
  // allowMultiLenderSplit never splits when one 0-bps lender covers the whole amount.
  const split = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), allowMultiLenderSplit: true });
  assert.deepEqual(split.opportunity.lenderAllocation.map((p) => p.lender), ["MORPHO"]);
  const ls = [{ name: "BALANCER", feeBps: 0n, cap: e18(100) }, { name: "MORPHO", feeBps: 0n, cap: e18(1_500) }];
  assert.deepEqual(E.allocateFlashBorrow(e18(155), ls, { allowSplit: true }).parts.map((p) => p.lender), ["MORPHO"]);
  assert.equal(E.allocateFlashBorrow(e18(2_000), ls), null, "no single lender covers 2,000");
  assert.equal(E.allocateFlashBorrow(e18(1_600), ls, { allowSplit: true }).parts.length, 2);
});

test("P1-5 / P2-1: quantisation dip (DAI 18 -> USDC 6 -> DAI 18) is found and a 2^256 - 1 cap terminates fast", () => {
  const q = [
    { id: "A", kind: "v2", token0: "DAI", token1: "USDC", feePpm: 100n, reserve0: 1_000_000n * 10n ** 18n, reserve1: 1_010_000n * 10n ** 6n },
    { id: "B", kind: "v2", token0: "USDC", token1: "DAI", feePpm: 100n, reserve0: 1_000_000n * 10n ** 6n, reserve1: 1_010_000n * 10n ** 18n },
  ];
  assert.equal(E.quotePool(E.normalizePool(q[0]), "DAI", 10n ** 11n).amountOut, 0n, "profit(x) = -x below 1e12 wei");
  const t0 = Date.now();
  const r = E.findBestMultiHopFlashArb({
    pools: q, poolAllowlist: ["A", "B"], dirtyPoolIds: ["B"], anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }],
    lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { DAI: (1n << 256n) - 1n } }], maxHops: 2,
  });
  assert.ok(Date.now() - t0 < 5_000, "bounded search");
  assert.ok(r.best && r.best.grossProfit > e18(40), `profit ${r.best?.grossProfit}`);
  assert.ok(r.best.borrowAmount > e18(1_000) && r.best.borrowAmount < e18(10_000));
});

test("P1-6: v3 input beyond modeled segments fails closed instead of dropping unspent input", () => {
  const v3 = E.normalizePool(POOLS_3HOP[1]);
  const q = E.quotePool(v3, "WETH", e18(100_000));
  assert.equal(q.exhausted, true);
  assert.equal(q.amountOut, 0n);
  assert.ok(q.unspentIn > 0n);
  assert.equal(q.nextPool, v3, "no post-state is invented");
  const pools = [POOLS_3HOP[0], { ...POOLS_3HOP[1] }, CURVE_USDC_DAI, FLUID];
  assert.throws(
    () => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(100_000, { poolId: "UNIV3_WETH_USDC" }), ...ARB(pools) }),
    refusal("PENDING_SWAP_EXCEEDS_MODELED_LIQUIDITY"),
  );
});

test("P2-2: pool / token ids are canonical; case-variant duplicates and float activeIndex refuse", () => {
  const addr = "0x" + "aB".repeat(20);
  assert.throws(() => E.normalizePool({ ...POOLS_3HOP[0], token1: "" }), refusal("ID_INVALID"));
  assert.throws(() => E.normalizePool({ ...POOLS_3HOP[0], token0: addr, token1: addr.toLowerCase() }), refusal("POOL_INVALID"));
  assert.throws(() => E.normalizePool({ ...POOLS_3HOP[1], activeIndex: 0.5 }), refusal("POOL_INVALID"));
  assert.equal(E.normalizePool({ ...POOLS_3HOP[0], id: addr }).id, addr.toLowerCase());
  const dupA = { ...POOLS_3HOP[0], id: addr };
  const dupB = { ...POOLS_3HOP[0], id: addr.toUpperCase().replace("0X", "0x") };
  assert.throws(() => E.buildPoolGraph([dupA, dupB], [addr]), refusal("POOL_DUPLICATE"));
});

test("P2-3: iterative deepening finds the 2-hop edge before 4-hop cycles can use up maxCycles", () => {
  const v2WethDai = { id: "UNIV2_WETH_DAI", kind: "v2", token0: "WETH", token1: "DAI", feePpm: 3_000n, reserve0: e18(5_000), reserve1: e18(15_000_000) };
  const pools = [...POOLS_4HOP, v2WethDai];
  // Budget of 2 = both directions of the 2-hop cycle; a depth-first search would spend it on 4-hop cycles first.
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(350), ...ARB(pools), maxCycles: 2 });
  assert.equal(r.status, "PLANNED");
  assert.equal(r.opportunity.hops, 2);
  assert.deepEqual(Object.keys(r.stats.cyclesByHops), ["2"]);
});

// ------------------------------------------------------------------------------------------------ I11

test("I11: frontrun, sandwich, copied calldata and odd shapes are refused", () => {
  const good = planned3().bundle;
  const [target, ours] = good.txs;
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
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, { role: "OURS", plan: { ...ours.plan, minProfit: 0n } }])), refusal("I11_MIN_PROFIT_REQUIRED"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk([target, { role: "OURS", plan: { ...ours.plan, signed: true } }])), refusal("DISARMED_PLAN_REQUIRED"));
});

test("P1-7 / P2-5: our leg can never smuggle raw / signed bytes, signature parts or rival calldata; tx index order enforced", () => {
  const good = planned3().bundle;
  const [target, ours] = good.txs;
  const mk = (t, o) => ({ placement: "BACKRUN_ONLY", targetIndex: 0, ourIndex: 1, txs: [t, o] });
  const rivalCalldata = "0x38ed1739" + "00".repeat(64);
  const targetWithData = { ...target, calldata: rivalCalldata };
  assert.throws(() => E.assertBackrunOnlyOrder(mk(targetWithData, { ...ours, plan: { ...ours.plan, calldata: rivalCalldata } })), refusal("I11_CALLDATA_COPY_FORBIDDEN"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, calldata: "0xdeadbeef" })), refusal("I11_CALLDATA_COPY_FORBIDDEN"));
  for (const k of ["rawTx", "signedTx", "signature", "v", "r", "s"]) {
    assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, plan: { ...ours.plan, [k]: "0x01" } })), refusal("I11_RAW_OR_SIGNED_TX_FORBIDDEN"), k);
    assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, [k]: "0x01" })), refusal("I11_RAW_OR_SIGNED_TX_FORBIDDEN"), `leg ${k}`);
  }
  assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, plan: { ...ours.plan, legs: [] } })), refusal("I11_PLAN_EMPTY"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, plan: { ...ours.plan, flashLoans: [] } })), refusal("I11_PLAN_EMPTY"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk(target, { ...ours, plan: { ...ours.plan, action: "WHATEVER" } })), refusal("I11_PLAN_EMPTY"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk({ ...target, txIndex: 5n }, { ...ours, txIndex: 5n })), refusal("I11_TX_INDEX_ORDER"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk({ ...target, txIndex: 5n }, { ...ours, txIndex: 4n })), refusal("I11_TX_INDEX_ORDER"));
  assert.throws(() => E.assertBackrunOnlyOrder(mk({ ...target, txIndex: 5n }, ours)), refusal("I11_TX_INDEX_ORDER"));
  assert.equal(E.assertBackrunOnlyOrder(mk({ ...target, txIndex: 5n }, { ...ours, txIndex: 6n })), true);
  assert.throws(() => E.assertBackrunOnlyOrder(mk({ ...target, txHash: `0x${"0".repeat(64)}` }, ours)), refusal("TX_HASH_INVALID"));
});

// ------------------------------------------------------------------------------------------------ engine 2b: oracle

const ORACLE_BASE = () => ({
  pendingOracle: {
    feedId: "ETH/USD", roundId: 110n, answeredInRound: 110n, newAnswer: 2_400n * 10n ** 8n, updatedAt: 1_000n,
    targetTxHash: ORACLE_TX, blockNumber: 21_000_000n, txIndex: 42n,
  },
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
const withOracle = (patch, top = {}) => { const b = ORACLE_BASE(); Object.assign(b.pendingOracle, patch); return { ...b, ...top }; };

test("Chainlink transmit() same-block backrun liquidates the newly underwater whale at txIndex + 1", () => {
  const r = E.planPendingOracleBackrun(ORACLE_BASE());
  assert.equal(r.status, "PLANNED");
  assert.equal(r.opportunity.borrower, "whale-morpho");
  assert.ok(r.opportunity.hfBefore >= W && r.opportunity.hfAfter < W);
  assert.equal(r.opportunity.hfAfter, (9n * W) / 10n);
  assert.equal(r.opportunity.repay, 1_100_000n * 10n ** 6n);
  assert.equal(r.opportunity.seize, 48_125n * 10n ** 16n); // 1.1M * 1.05 / $2,400 = 481.25 WETH
  // One lender per V3 executor tx: only Aave covers 1.1M alone (5 bps = 550 USDC).
  assert.deepEqual(r.opportunity.lenderAllocation.map((p) => [p.lender, p.amount]), [["AAVE_V3", 1_100_000n * 10n ** 6n]]);
  assert.equal(r.opportunity.flashFee, 550n * 10n ** 6n);
  assert.ok(r.opportunity.netProfitWei > e18(20));
  assert.deepEqual(r.landing, { blockNumber: 21_000_000n, txIndex: 43n, sameBlock: true });
  assert.equal(r.bundle.txs[0].txIndex, 42n);
  assert.equal(r.bundle.txs[1].txIndex, 43n);
  assert.equal(r.bundle.txs[1].plan.action, "FLASH_LIQUIDATE");
  assert.equal(E.assertBackrunOnlyOrder(r.bundle), true);
  const reasons = Object.fromEntries(r.skipped.map((s) => [s.id, s.reason]));
  assert.deepEqual(reasons, { "healthy-aave": "STILL_HEALTHY", "already-under": "ALREADY_LIQUIDATABLE", "unknown-venue": "PROTOCOL_NOT_SUPPORTED" });
  // Opt-in split (parallel execution): two 0-bps lenders beat Aave's 550 USDC fee.
  const split = E.planPendingOracleBackrun({ ...ORACLE_BASE(), allowMultiLenderSplit: true });
  assert.deepEqual(split.opportunity.lenderAllocation.map((p) => [p.lender, p.amount]), [["BALANCER", 500_000n * 10n ** 6n], ["MORPHO", 600_000n * 10n ** 6n]]);
  assert.equal(split.opportunity.flashFee, 0n);
});

test("oracle backrun refuses stale, future, non-positive and unknown-feed updates", () => {
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ newAnswer: 0n })), refusal("ORACLE_ANSWER_NON_POSITIVE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ newAnswer: -5n })), refusal("ORACLE_ANSWER_NON_POSITIVE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ updatedAt: 500n })), refusal("ORACLE_UPDATE_STALE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ updatedAt: 2_000n })), refusal("ORACLE_UPDATE_FUTURE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ feedId: "BTC/USD" })), refusal("ORACLE_FEED_UNKNOWN"));
  assert.equal(E.planPendingOracleBackrun(withOracle({ newAnswer: 2_950n * 10n ** 8n })).status, "NO_LIQUIDATABLE");
});

test("P1-1 / P2-4: incomplete Chainlink rounds, updatedAt 0, any future timestamp and bad decimals refuse", () => {
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ roundId: 0n })), refusal("ORACLE_ROUND_INCOMPLETE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ answeredInRound: 109n })), refusal("ORACLE_ROUND_INCOMPLETE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ updatedAt: 0n })), refusal("ORACLE_ROUND_INCOMPLETE"));
  assert.throws(() => E.planPendingOracleBackrun(withOracle({ updatedAt: 1_006n })), refusal("ORACLE_UPDATE_FUTURE"), "default skew is 0");
  assert.equal(E.planPendingOracleBackrun(withOracle({ updatedAt: 1_006n }, { maxFutureSkewSec: 5n })).status, "PLANNED");
  const badDec = ORACLE_BASE();
  badDec.tokenDecimals = { WETH: 37n, USDC: 6n };
  assert.throws(() => E.planPendingOracleBackrun(badDec), refusal("DECIMALS_INVALID"));
});

test("P2-4: a negative-gross skip reports netProfitWei in wei, not USD-WAD", () => {
  const r = E.planPendingOracleBackrun({ ...ORACLE_BASE(), swapSlippageBps: 9_000n });
  const skip = r.skipped.find((s) => s.id === "whale-morpho");
  assert.equal(skip.reason, "UNPROFITABLE");
  // Gross is about -$1.0M -> about -420 ETH; a raw USD-WAD value would be about -1e24.
  assert.ok(skip.netProfitWei < -e18(300) && skip.netProfitWei > -e18(600), `${skip.netProfitWei}`);
});

const aaveOnly = (borrower, extra = {}) => ({ ...ORACLE_BASE(), borrowers: [borrower], ...extra });

test("P1-2: Aave V3.3 close factor (100 % when HF < 0.95) and dust rule; bps inputs are validated", () => {
  const whaleAave = { ...ORACLE_BASE().borrowers[0], id: "whale-aave", protocol: "AAVE_V3", closeFactorBps: undefined };
  const full = E.planPendingOracleBackrun(aaveOnly(whaleAave));
  assert.equal(full.opportunity.closeFactorBps, 10_000n, "HF 0.90 < 0.95 -> full close");
  assert.equal(full.opportunity.repay, 2_200_000n * 10n ** 6n);
  // HF 0.97, $2,100 debt: a 50 % close would leave $1,042 collateral minus bonus -> < $1,000 -> refused.
  const dusty = {
    id: "dusty", protocol: "AAVE_V3", collateralToken: "WETH", collateralAmount: 893_421_000_000_000_000n, debtToken: "USDC",
    debtAmount: 2_100n * 10n ** 6n, liquidationThresholdBps: 9_500n, liquidationBonusBps: 1_000n,
  };
  const d = E.planPendingOracleBackrun(aaveOnly(dusty, { gasPriceWei: 1n }));
  assert.equal(d.status, "NO_LIQUIDATABLE");
  assert.equal(d.skipped[0].reason, "AAVE_DUST_RULE");
  // The same position on Morpho (no Aave rules) is planned.
  assert.equal(E.planPendingOracleBackrun(aaveOnly({ ...dusty, protocol: "MORPHO", closeFactorBps: 5_000n }, { gasPriceWei: 1n })).status, "PLANNED");
  assert.throws(() => E.planPendingOracleBackrun(aaveOnly({ ...whaleAave, closeFactorBps: 10_001n })), refusal("INPUT_INVALID"));
  assert.throws(() => E.planPendingOracleBackrun({ ...ORACLE_BASE(), profitHaircutBps: 10_000n }), refusal("INPUT_INVALID"));
  assert.throws(() => E.planPendingOracleBackrun({ ...ORACLE_BASE(), swapSlippageBps: 10_000n }), refusal("INPUT_INVALID"));
});

test("P1-3: bad-debt branch never plans repay 0; zero-size positions are skipped", () => {
  const bad = { ...ORACLE_BASE().borrowers[0], id: "bad-debt", closeFactorBps: 10_000n };
  const r = E.planPendingOracleBackrun(aaveOnly(bad, { pendingOracle: { ...ORACLE_BASE().pendingOracle, newAnswer: 1_000n * 10n ** 8n } }));
  assert.equal(r.status, "PLANNED");
  assert.equal(r.opportunity.seize, e18(1_000), "seizure capped at collateral");
  assert.ok(r.opportunity.repay > 0n && r.opportunity.repay < 2_200_000n * 10n ** 6n);
  assert.ok(r.bundle.txs[1].plan.flashLoans.length === 1);
  const dust = {
    id: "one-wei", protocol: "MORPHO", collateralToken: "WETH", collateralAmount: 1n, debtToken: "DAI", debtAmount: 1n,
    liquidationThresholdBps: 8_250n, closeFactorBps: 5_000n,
  };
  const z = E.planPendingOracleBackrun({
    ...ORACLE_BASE(), borrowers: [dust], pricesWad: { WETH: 3_000n * W, DAI: W }, tokenDecimals: { WETH: 18n, DAI: 18n },
    pendingOracle: { ...ORACLE_BASE().pendingOracle, newAnswer: 1n },
  });
  assert.equal(z.status, "NO_LIQUIDATABLE");
  assert.equal(z.skipped[0].reason, "ZERO_SIZE");
});

// ------------------------------------------------------------------------------------------------ engine 3

test("adaptive bidder escalates 55% -> 90%+ to take the win from an 80% rival, then shades back smoothly (P1-10)", () => {
  const bidder = E.createAdaptiveAuctionBidder();
  const key = { chainId: 1, venue: "UNIV3_WETH_USDC", sizeBucket: E.sizeBucketForUsdWad(18_000n * W) };
  assert.equal(key.sizeBucket, "5K_50K");
  const opp = { ...key, netProfitWei: e18(6), minNetProfitWei: e18(1) / 4n, gasCostWei: 10n ** 16n, maxTxCostWei: 10n ** 17n };
  const q1 = bidder.quoteBid(opp);
  assert.equal(q1.bidShareBps, 5_500n);
  const rivalBid = (opp.netProfitWei * 8_000n) / 10_000n;
  assert.ok(q1.totalBidWei < rivalBid);
  assert.equal(bidder.recordOutcome({ ...key, won: false, ourBidShareBps: q1.bidShareBps, winningBidShareBps: 8_000n, contested: true }).mode, "ESCALATE");
  const q2 = bidder.quoteBid(opp);
  assert.ok(q2.bidShareBps >= 9_000n && q2.bidShareBps <= 9_200n, `escalated to ${q2.bidShareBps}`);
  assert.ok(q2.totalBidWei > rivalBid, "outbids the 80% rival");
  assert.ok(q2.retainedWei >= opp.minNetProfitWei && q2.retainedWei > 0n);
  bidder.recordOutcome({ ...key, won: true, ourBidShareBps: q2.bidShareBps, contested: true });
  assert.ok(bidder.nextShareBps(key) > 8_000n, "holds above the rival while contested");
  const seen = [bidder.nextShareBps(key)];
  for (let i = 0; i < 15; i += 1) {
    const q = bidder.quoteBid(opp);
    bidder.recordOutcome({ ...key, won: true, ourBidShareBps: q.bidShareBps, contested: false });
    seen.push(bidder.nextShareBps(key));
  }
  for (let i = 1; i < seen.length; i += 1) {
    assert.ok(seen[i] <= seen[i - 1], "never rises while shading");
    assert.ok(seen[i - 1] - seen[i] <= 500n, `smooth step ${seen[i - 1]} -> ${seen[i]}`);
  }
  assert.equal(seen.at(-1), 4_500n);
  // At the floor, shading never raises a bid that is below the floor.
  const low = E.createAdaptiveAuctionBidder({ minBidShareBps: 1_000n });
  const k2 = { chainId: 1, venue: "X", sizeBucket: "LT_5K" };
  assert.equal(low.recordOutcome({ ...k2, won: true, ourBidShareBps: 3_000n }).nextShareBps, 3_000n);
});

test("P1-10: a poisoned rival share cannot corrupt bidder state", () => {
  const bidder = E.createAdaptiveAuctionBidder();
  const key = { chainId: 1, venue: "V", sizeBucket: "5K_50K" };
  assert.throws(() => bidder.recordOutcome({ ...key, won: false, winningBidShareBps: 1_000_000n }), refusal("BID_SHARE_INVALID"));
  assert.throws(() => bidder.recordOutcome({ ...key, won: false, winningBidShareBps: -1n }), refusal("BID_SHARE_INVALID"));
  assert.throws(() => bidder.recordOutcome({ ...key, won: true, ourBidShareBps: 20_000n }), refusal("BID_SHARE_INVALID"));
  assert.equal(bidder.snapshot(1, "V", "5K_50K").lastRivalBps, 0n);
  assert.equal(bidder.snapshot(1, "V", "5K_50K").samples, 0);
});

test("bidder hard limits: 96% ceiling, min net profit floor, tx-cost cap, radar prior", () => {
  assert.throws(() => E.createAdaptiveAuctionBidder({ maxBidShareBps: 9_700n }), refusal("BID_CEILING_EXCEEDED"));
  const bidder = E.createAdaptiveAuctionBidder({ maxBidShareBps: 9_600n });
  const key = { chainId: 8453, venue: "AERO", sizeBucket: "GT_50K" };
  bidder.recordOutcome({ ...key, won: false, ourBidShareBps: 9_000n, winningBidShareBps: 9_900n, contested: true });
  assert.equal(bidder.nextShareBps(key), 9_600n);
  const q = bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: e18(1) / 2n, gasCostWei: 0n, maxTxCostWei: 1n });
  assert.equal(q.cappedByMinNet, true);
  assert.equal(q.retainedWei, e18(1) / 2n);
  assert.equal(bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: e18(1), maxTxCostWei: 1n }).status, "SKIP");
  assert.throws(() => bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: 0n, maxTxCostWei: 1n }), refusal("BID_MIN_NET_PROFIT_REQUIRED"));
  assert.throws(() => bidder.quoteBid({ ...key, netProfitWei: e18(1), minNetProfitWei: 1n, gasCostWei: 10n, maxTxCostWei: 9n }), refusal("TX_COST_EXCEEDS_CAP"));
  assert.equal(bidder.nextShareBps({ chainId: 1, venue: "MORPHO_LIQ", sizeBucket: "5K_50K", radarPriorBps: 8_500n }), 8_700n);
});

test("P2-6: bidder config, chainId and isqrt inputs are validated with typed refusals", () => {
  assert.throws(() => E.createAdaptiveAuctionBidder({ window: 0 }), refusal("BID_CONFIG_INVALID"));
  assert.throws(() => E.createAdaptiveAuctionBidder({ window: 1.5 }), refusal("BID_CONFIG_INVALID"));
  assert.throws(() => E.createAdaptiveAuctionBidder({ shadeStepBps: -1n }), refusal("BID_CONFIG_INVALID"));
  assert.throws(() => E.createAdaptiveAuctionBidder({ escalateStepBps: -5n }), refusal("BID_CONFIG_INVALID"));
  const b = E.createAdaptiveAuctionBidder();
  assert.throws(() => b.nextShareBps({ chainId: 0, venue: "V", sizeBucket: "LT_5K" }), refusal("BID_KEY_INVALID"));
  assert.throws(() => E.isqrt(5), refusal("INPUT_NOT_BIGINT"));
  assert.throws(() => E.isqrt(-1n), refusal("INPUT_NEGATIVE"));
});

test("P1-11: worst-case revert cost units * maxFeePerGas stays within maxTxCostWei; coinbase bribe costs 0 on revert", () => {
  const base = { totalBidWei: e18(5), gasUnits: 500_000n, baseFeeWei: 10n * 10n ** 9n, priorityShareBps: 1_000n };
  const split = E.splitBidPriorityAndCoinbase({ ...base, maxTxCostWei: e18(2) });
  assert.equal(split.priorityWei + split.coinbaseBribeWei, e18(5));
  assert.equal(split.maxPriorityFeePerGas, e18(5) / 10n / 500_000n);
  assert.equal(split.coinbaseBribeCostOnRevertWei, 0n);
  assert.equal(split.maxFeePerGas, 2n * base.baseFeeWei + split.maxPriorityFeePerGas);
  assert.equal(split.revertExposureWei, 500_000n * split.maxFeePerGas);
  assert.ok(split.revertExposureWei <= e18(2));
  // Cap between next-block (+12.5 %) and 2x base fee: maxFeePerGas is capped to fit.
  const cap = 500_000n * (split.maxPriorityFeePerGas + 15n * 10n ** 9n);
  const capped = E.splitBidPriorityAndCoinbase({ ...base, maxTxCostWei: cap });
  assert.equal(capped.maxFeeCappedByTxCost, true);
  assert.ok(500_000n * capped.maxFeePerGas <= cap);
  assert.ok(capped.maxFeePerGas >= (base.baseFeeWei * 1_125n) / 1_000n + capped.maxPriorityFeePerGas);
  // Cap below the next-block base fee + priority refuses.
  const tooLow = 500_000n * (split.maxPriorityFeePerGas + 11n * 10n ** 9n);
  assert.throws(() => E.splitBidPriorityAndCoinbase({ ...base, maxTxCostWei: tooLow }), refusal("TX_COST_EXCEEDS_CAP"));
});

// ------------------------------------------------------------------------------------------------ fan-out

test("multi-builder fan-out: 5 private builders, pinned hosts, I11 re-checked, idempotent client id", () => {
  const r = E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300), ...ARB(POOLS_3HOP), conditionalCoinbaseBribeWei: e18(3) });
  assert.equal(r.bundle.txs[1].plan.coinbaseBribe.paidOnlyOnSuccess, true);
  const plan = E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: BUILDERS, targetBlock: 21_000_001n });
  assert.equal(plan.liveBroadcastCapable, false);
  assert.deepEqual(plan.builders.map((b) => b.builder), ["beaverbuild", "titan", "flashbots", "rsync", "mev-share"]);
  for (const b of plan.builders) {
    assert.ok(b.url.startsWith("https://"));
    if (b.builder !== "mev-share") {
      // OEV P4: a {hash} reference never rides in eth_sendBundle; only MEV-Share mev_sendBundle may carry it
      assert.equal(b.dispatch, "REFUSED");
      assert.equal(b.refusal, "BUNDLE_HASH_NEEDS_MEVSHARE");
      assert.equal(b.payload, null);
      continue;
    }
    assert.equal(b.dispatch, "DISARMED");
    assert.equal(b.payload.method, "mev_sendBundle");
    const txs = b.payload.params[0].body;
    assert.equal(txs.length, 2);
    assert.equal(txs[0].hash, WHALE_TX, "target leads");
    assert.ok(txs[1].unsignedPlanRef, "ours second, unsigned");
  }
  assert.ok(!JSON.stringify(plan.builders).includes("eth_sendBundle"), "no eth_sendBundle plan for a {hash} bundle");
  assert.equal(E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: BUILDERS, targetBlock: 21_000_001n }).clientId, plan.clientId);
  assert.notEqual(E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: BUILDERS, targetBlock: 21_000_002n }).clientId, plan.clientId);
  const one = (b) => E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: [b], targetBlock: 1n });
  assert.throws(() => one({ name: "titan", url: "http://rpc.titanbuilder.xyz" }), refusal("BUILDER_URL_NOT_HTTPS"));
  assert.throws(() => one({ name: "titan", url: "https://user:pw@rpc.titanbuilder.xyz" }), refusal("BUILDER_URL_CREDENTIALS"));
  assert.throws(() => one({ name: "titan", url: "https://rpc.titanbuilder.xyz/?token=abc" }), refusal("BUILDER_URL_HAS_QUERY"));
  assert.throws(() => one({ name: "titan", url: "https://rpc.titanbuilder.xyz/#frag" }), refusal("BUILDER_URL_HAS_QUERY"));
  assert.throws(() => one({ name: "shady", url: "https://example.org" }), refusal("BUILDER_UNKNOWN"));
  assert.throws(() => E.buildMultiBuilderFanoutPlan({ bundle: r.bundle, builders: [BUILDERS[1], BUILDERS[1]], targetBlock: 1n }), refusal("BUILDER_DUPLICATE"));
  const bad = { ...r.bundle, txs: [r.bundle.txs[1], r.bundle.txs[0]] };
  assert.throws(() => E.buildMultiBuilderFanoutPlan({ bundle: bad, builders: BUILDERS, targetBlock: 1n }), refusal("I11_FRONTRUN_FORBIDDEN"));
});

test("P0-1: SSRF - 12 internal / attacker URLs, IP literals, odd ports and cross-builder hosts are refused", () => {
  const bundle = planned3().bundle;
  const ssrf = [
    "https://127.0.0.1/",
    "https://localhost/",
    "https://[::1]/",
    "https://169.254.169.254/latest/meta-data/",
    "https://10.0.0.5/",
    "https://172.16.0.1/",
    "https://192.168.1.1/",
    "https://0.0.0.0/",
    "https://[::ffff:127.0.0.1]/",
    "https://[fd00::1]/",
    "https://[fe80::1]/",
    "https://evil-attacker.example/steal",
  ];
  assert.equal(ssrf.length, 12);
  for (const url of ssrf) {
    for (const name of E.PRIVATE_BUILDERS) {
      assert.throws(
        () => E.buildMultiBuilderFanoutPlan({ bundle, builders: [{ name, url }], targetBlock: 1n }),
        (err) => err instanceof E.BackrunEngineRefusal && ["BUILDER_URL_IP_LITERAL", "BUILDER_HOST_NOT_ALLOWLISTED"].includes(err.code),
        `${name} ${url}`,
      );
    }
  }
  const v = (name, url) => () => E.validateBuilderEndpoint({ name, url });
  assert.throws(v("flashbots", "https://2130706433/"), refusal("BUILDER_URL_IP_LITERAL"), "decimal IPv4 normalises to 127.0.0.1");
  assert.throws(v("flashbots", "https://relay.flashbots.net:8443/"), refusal("BUILDER_URL_PORT_FORBIDDEN"));
  assert.throws(v("titan", "https://relay.flashbots.net/"), refusal("BUILDER_HOST_NOT_ALLOWLISTED"), "host pinned per builder");
  assert.throws(v("flashbots", "https://relay.flashbots.net.evil.example/"), refusal("BUILDER_HOST_NOT_ALLOWLISTED"));
  assert.throws(v("flashbots", "https://relay.flashbots.net./"), refusal("BUILDER_HOST_NOT_ALLOWLISTED"));
  assert.equal(E.validateBuilderEndpoint({ name: "flashbots", url: "https://RELAY.flashbots.net:443/" }).url, "https://relay.flashbots.net/");
  assert.equal(E.validateBuilderEndpoint({ name: "mev-share", url: "https://mev-share.flashbots.net" }).host, "mev-share.flashbots.net");
});

test("P1-8: secret-like fields in any caller input or in the bundle refuse before fan-out", () => {
  const bundle = planned3().bundle;
  const withPlanField = (k) => ({ ...bundle, txs: [bundle.txs[0], { ...bundle.txs[1], plan: { ...bundle.txs[1].plan, [k]: "x" } }] });
  for (const k of ["apiKey", "mnemonic", "authToken", "seedPhrase", "password"]) {
    assert.throws(() => E.buildMultiBuilderFanoutPlan({ bundle: withPlanField(k), builders: BUILDERS, targetBlock: 1n }), refusal("BUILDER_PAYLOAD_SECRET_FIELD"), k);
  }
  assert.throws(
    () => E.buildMultiBuilderFanoutPlan({ bundle, builders: [{ ...BUILDERS[0], authHeader: "x" }], targetBlock: 1n }),
    refusal("BUILDER_PAYLOAD_SECRET_FIELD"),
  );
  assert.throws(
    () => E.buildMultiBuilderFanoutPlan({ bundle, builders: BUILDERS, targetBlock: 1n, bidSplit: { nested: { cookie: "x" } } }),
    refusal("BUILDER_PAYLOAD_SECRET_FIELD"),
  );
  assert.throws(
    () => E.buildMultiBuilderFanoutPlan({ bundle: { ...bundle, bearer: "x" }, builders: BUILDERS, targetBlock: 1n }),
    refusal("BUILDER_PAYLOAD_SECRET_FIELD"),
  );
  const split = E.splitBidPriorityAndCoinbase({ totalBidWei: e18(1), gasUnits: 500_000n, baseFeeWei: 10n ** 9n, maxTxCostWei: e18(1) });
  assert.equal(E.buildMultiBuilderFanoutPlan({ bundle, builders: BUILDERS, targetBlock: 1n, bidSplit: split }).bidSplit, split);
});

test("P1-9 / P2-5: client id is case-insensitive in the target hash and independent of plan key order", () => {
  const bundle = planned3().bundle;
  const base = E.buildMultiBuilderFanoutPlan({ bundle, builders: BUILDERS, targetBlock: 7n });
  const upper = { ...bundle, txs: [{ ...bundle.txs[0], txHash: `0x${"AB".repeat(32)}` }, bundle.txs[1]] };
  const u = E.buildMultiBuilderFanoutPlan({ bundle: upper, builders: BUILDERS, targetBlock: 7n });
  assert.equal(u.clientId, base.clientId);
  assert.equal(u.targetTxHash, WHALE_TX);
  assert.equal(u.builders.find((b) => b.builder === "mev-share").payload.params[0].body[0].hash, WHALE_TX);
  const plan = bundle.txs[1].plan;
  const reordered = Object.fromEntries(Object.entries(plan).reverse());
  const r = E.buildMultiBuilderFanoutPlan({ bundle: { ...bundle, txs: [bundle.txs[0], { ...bundle.txs[1], plan: reordered }] }, builders: BUILDERS, targetBlock: 7n });
  assert.equal(r.planRef, base.planRef);
  assert.equal(r.clientId, base.clientId);
  assert.equal(E.stableJson({ b: 1, a: { d: 2n, c: [3, { z: 1, y: 2 }] } }), E.stableJson({ a: { c: [3, { y: 2, z: 1 }], d: 2n }, b: 1 }));
  assert.throws(() => E.planPendingWhaleSwapBackrun({ pendingSwap: whale(300, { targetTxHash: `0x${"0".repeat(64)}` }), ...ARB(POOLS_3HOP) }), refusal("TX_HASH_INVALID"));
});
