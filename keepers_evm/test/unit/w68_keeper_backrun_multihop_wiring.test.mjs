/**
 * W68 (Lane B): keeper_runner wiring of the PR #710 backrun / 2-3-4-hop flashloan / adaptive multi-builder auction
 * engine. End-to-end through the real openKeeperLive -> evm_live_signer session against the in-memory EVM + private
 * relay mock (eth_call probe, call policy, gas / cost caps, durable pre-send journal). Offline only: no network, no keys.
 *
 * Whale backruns are planned and validated ([TARGET, OURS], bid, SSRF) but stay shadow-only: the signer submits a lone
 * [ourTx], so only atomic standalone multihop_flash_arb plans may reach it.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import * as BE from "../../backrun_multihop_auction_engine.mjs";
import * as S from "../../evm_live_signer.mjs";
import * as E from "../../executor_v3_encoder.mjs";
import { GWEI } from "../../flashloan_cascade_planner.mjs";
import { createKeeperBreaker } from "../../evm_rpc.mjs";
import { RPC_URL, RPC_URL_B, armedEnv, createMockEvm, headHashOf, tempDir, writeKeyFile } from "./live_harness.mjs";
import * as KR from "../../keeper_runner.mjs";
import {
  BACKRUN_L1_CHAIN_IDS,
  BACKRUN_MAX_BID_SHARE_CAP_BPS,
  BACKRUN_MIN_BID_SHARE_BPS,
  BACKRUN_MULTIHOP_SCHEMA,
  LIVE_BROADCAST_CAPABLE,
  buildBackrunMultihopLivePlan,
  keeperBackrunMultihopSettings,
  keeperCascadeSettings,
  keeperDynamicBidSpec,
  loadRunnerConfig,
  main,
  openKeeperLive,
  planKeeperBackrunMultihopOverdrive,
  rankKeeperOverdrivePlans,
  runKeeperCycle,
} from "../../keeper_runner.mjs";

const W = BE.WAD;
const e18 = (n) => BigInt(n) * W;
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const WHALE_TX = `0x${"ab".repeat(32)}`;
const FLASH_ARGS = ["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"];
const decodeFlash = (data) => E.abiDecode(FLASH_ARGS, `0x${data.slice(10)}`);

const EXECUTOR = A(0xe9e9);
const TOKENS = {
  WETH: { address: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", decimals: 18 },
  // the PR #710 3-hop fixture models USDC in 18-decimal units; it is never an anchor there
  USDC: { address: "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", decimals: 6 },
  DAI: { address: "0x6b175474e89094c44da98b954eedeac495271d0f", decimals: 18 },
  WBTC: { address: "0x2260fac5e5542a773aa44fbcb7dec7c95b20c599", decimals: 8 },
  D27: { address: A(0xd27), decimals: 27 },
};
const ROUTER_V3 = A(0x3301);
const ROUTER_V2 = A(0x3302);
const CURVE_POOL = A(0xc0c0);
const FLUID_DEX = A(0xf1f1);
const STEP_TARGETS = [ROUTER_V3, ROUTER_V2, CURVE_POOL, FLUID_DEX];

// ---- PR #710 fixtures: 3-hop whale backrun graph (WETH / USDC / DAI) ---------------------------------------------
const sp3000 = BE.sqrtPriceX96FromPriceWad(3_000n * W);
const L = BE.v3LiquidityFromReserve0(e18(5_000), sp3000);
const v3Pool = (id, token1) => ({
  id, kind: "v3", token0: "WETH", token1, feePpm: 500n, sqrtPriceX96: sp3000,
  segments: [
    { sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(2_000n * W), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(2_500n * W), liquidity: L / 2n },
    { sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(2_500n * W), sqrtUpperX96: sp3000, liquidity: L },
    { sqrtLowerX96: sp3000, sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(3_600n * W), liquidity: L },
    { sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(3_600n * W), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(4_500n * W), liquidity: L / 2n },
  ],
});
const POOLS_3HOP = [
  { id: "UNIV2_WETH_USDC", kind: "v2", token0: "WETH", token1: "USDC", feePpm: 3_000n, reserve0: e18(10_000), reserve1: e18(30_000_000) },
  v3Pool("UNIV3_WETH_USDC", "USDC"),
  { id: "CURVE_USDC_DAI", kind: "curve", token0: "USDC", token1: "DAI", feePpm: 100n, amp: 200n, balances: [e18(50_000_000), e18(50_000_000)] },
  {
    id: "FLUID_WETH_DAI", kind: "fluid", token0: "WETH", token1: "DAI", feePpm: 500n,
    imaginaryReserve0: e18(8_000), imaginaryReserve1: e18(24_000_000), realReserve0: e18(4_000), realReserve1: e18(12_000_000),
  },
];
const POOL_STEPS_3HOP = {
  UNIV2_WETH_USDC: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 3_000 },
  UNIV3_WETH_USDC: { kind: "uniV3ExactInputSingle", router: ROUTER_V3, fee: 500 },
  CURVE_USDC_DAI: { kind: "curveExchange", pool: CURVE_POOL },
  FLUID_WETH_DAI: { kind: "fluidSwapIn", dex: FLUID_DEX },
};
const LENDERS = [
  { name: "BALANCER", feeBps: 0n, liquidity: { WETH: e18(100) }, flashKind: "BALANCER", provider: A(0xba1) },
  { name: "MORPHO", feeBps: 0n, liquidity: { WETH: e18(1_500) }, flashKind: "MORPHO", provider: A(0xb0b) },
  { name: "AAVE_V3", feeBps: 5n, liquidity: { WETH: e18(100_000) }, flashKind: "AAVE", provider: A(0xaae) },
];
const WETH_ANCHOR = { token: "WETH", decimals: 18, weiPerTokenWad: W };
const BUILDERS = [
  { name: "flashbots", url: "https://relay.flashbots.net" },
  { name: "titan", url: "https://rpc.titanbuilder.xyz" },
  { name: "beaverbuild", url: "https://rpc.beaverbuild.org" },
  { name: "rsync", url: "https://rsync-builder.xyz" },
];
const whaleSwap = (extra = {}) => ({ targetTxHash: WHALE_TX, poolId: "FLUID_WETH_DAI", tokenIn: "WETH", amountIn: e18(300), source: "MEV_SHARE_HINT", ...extra });
const auction = (extra = {}) => ({
  chainId: 1, baseFeeWei: 10n * GWEI, builders: BUILDERS, targetBlock: 20_000_001n, nativeUsdWad: 3_000n * W,
  history: [{ won: false, winningBidShareBps: 7_000n }], ...extra,
});
/**
 * Review r5: every plan reaching the signer carries the block it was priced at. The fixtures' snapshots are priced at
 * the mock signer's head (createMockEvm's default headNumber), so the armed boundary's drift rule forwards them.
 */
const PRICED_AT = 20_000_000n;
/** W68 scan price trust: the hash of that block on the mock chain (the signer hosts prove the pair canonical). */
const PRICED_AT_HASH = headHashOf(PRICED_AT);
const whaleSrc = (extra = {}) => ({
  pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH,
  chainId: 1, executor: EXECUTOR, tokens: TOKENS, poolSteps: POOL_STEPS_3HOP, stepTargetAllowlist: STEP_TARGETS,
  pools: POOLS_3HOP, poolAllowlist: POOLS_3HOP.map((p) => p.id), anchors: [WETH_ANCHOR], lenders: LENDERS, maxHops: 3n,
  backrunTargets: [{ id: "whale-300", pendingSwap: whaleSwap() }],
  auctionContext: auction(),
  ...extra,
});

// ---- PR #710 P0-2 fixture: mainnet mixed-decimal DAI(18) <-> USDC(6) <-> WBTC(8) ---------------------------------
const BTC_SP = BE.sqrtPriceX96FromPriceWad(W / 600n);
const mixedPools = (wbtcDai = 61_800n, daiSym = "DAI") => [
  { id: `UNIV2_${daiSym}_USDC`, kind: "v2", token0: daiSym, token1: "USDC", feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
  {
    id: "UNIV3_USDC_WBTC", kind: "v3", token0: "USDC", token1: "WBTC", feePpm: 100n, sqrtPriceX96: BTC_SP,
    segments: [{ sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(W / 1_200n), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(W / 300n), liquidity: BE.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }],
  },
  // the dislocated WBTC/DAI pool (the dirty edge)
  { id: `UNIV2_WBTC_${daiSym}`, kind: "v2", token0: "WBTC", token1: daiSym, feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * wbtcDai * 10n ** 18n },
];
const MIXED = mixedPools();
const mixedSteps = (daiSym = "DAI") => ({
  [`UNIV2_${daiSym}_USDC`]: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
  UNIV3_USDC_WBTC: { kind: "uniV3ExactInputSingle", router: ROUTER_V3, fee: 100 },
  [`UNIV2_WBTC_${daiSym}`]: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
});
const DAI_ANCHOR = { token: "DAI", decimals: 18, weiPerTokenWad: W / 3_000n };
const MORPHO_DAI = { name: "MORPHO", feeBps: 0n, liquidity: { DAI: e18(100_000_000) }, flashKind: "MORPHO", provider: A(0xb0b) };
const mixedSrc = (extra = {}, pools = MIXED) => ({
  pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH,
  chainId: 1, executor: EXECUTOR, tokens: TOKENS, stepTargetAllowlist: STEP_TARGETS, poolSteps: mixedSteps(),
  graphState: { pools }, poolAllowlist: pools.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
  anchors: [DAI_ANCHOR], lenders: [MORPHO_DAI], maxHops: 3n,
  auctionContext: auction({ targetBlock: undefined }),
  ...extra,
});

const brSettings = (env = {}) => keeperBackrunMultihopSettings(env);
/** What profitToWei keeps away from the signer at the default settings: the minimum net profit, all but 1 wei. */
const RESERVE = keeperBackrunMultihopSettings({}).minNetProfitWei - 1n;
const noKeepers = { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" };
const refusal = (code) => (e) => e?.code === code;

/** Mock ApexAtomicFlashExecutorV3: probe (minProfit = max) -> InsufficientProfit(actual, max); real minProfit passes. */
const flashExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = decodeFlash(data)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** A real armed keeper session (openKeeperLive -> evm_live_signer) against the in-memory EVM + private relays. */
async function withLiveSession(onCall, fn, { chainId = 1, baseFeeWei = 10n * GWEI, estimateGas = 250_000n, extraEnv = {} } = {}) {
  const dir = tempDir("w68-backrun-");
  const mock = createMockEvm({ chainId, executor: EXECUTOR, onCall, baseFeeWei, estimateGas });
  try {
    const env = armedEnv("KEEPER", { chainId, keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), [`KEEPER_LIVE_RPC_URLS_${chainId}`]: `${RPC_URL},${RPC_URL_B}`, ...noKeepers, ...extraEnv } });
    const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
    const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
    const live = await openKeeperLive({
      env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker,
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } },
    });
    try {
      return await fn({ live, mock, config, breaker, dir });
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const mkConfig = (dir, brEnv = {}) => {
  const config = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_STATE_DIR: dir, ...noKeepers });
  config.backrunMultihop = brSettings(brEnv);
  return config;
};

/** The engine's own cycle for a mixed source (the reference the bridge must convert exactly). */
const engineCycle = (src, anchor) => BE.findBestMultiHopFlashArb({
  pools: src.graphState.pools, poolAllowlist: src.poolAllowlist, dirtyPoolIds: src.dirtyPools, lenders: src.lenders, maxHops: 3,
  anchors: [{ token: anchor.token, weiPerTokenWad: (anchor.weiPerTokenWad * W) / 10n ** BigInt(anchor.decimals) }],
  gasPriceWei: src.auctionContext.baseFeeWei, minNetProfitWei: 1n,
}).best;

// ---------------------------------------------------------------------------------------------------------------------

describe("W68 P0-1: whale backruns are validated [TARGET, OURS] shadow plans; never a standalone signer tx", () => {
  it("plans the 3-hop post-whale backrun with bid + SSRF-checked fanout, but forwards no signer plan", () => {
    const out = planKeeperBackrunMultihopOverdrive(whaleSrc(), brSettings());
    assert.equal(out.schema, BACKRUN_MULTIHOP_SCHEMA);
    assert.equal(out.liveBroadcastCapable, false);
    assert.equal(out.accepted.length, 1, jsonBig(out.rejected));
    assert.equal(out.shadowOnlyBackrunCount, 1);
    assert.deepEqual(out.signerPlans, [], "a lone [ourTx] could be ordered before the target: never forwarded");
    const a = out.accepted[0];
    assert.equal(a.forwardable, false);
    assert.equal(a.shadowReason, "BACKRUN_BUNDLE_SIGNER_REQUIRED");
    assert.equal(a.routeKind, "WHALE_BACKRUN_3HOP");
    assert.deepEqual(a.backrun, { placement: "BACKRUN_ONLY", order: ["TARGET", "OURS"], targetTxHash: WHALE_TX });
    assert.deepEqual(a.fanout.builders, ["flashbots", "titan", "beaverbuild", "rsync"]);
    assert.ok(a.netProfitWei > e18(1), `a $10k-$50k class backrun nets > 1 ETH (got ${a.netProfitWei})`);
    assert.ok(a.bid.bidShareBps >= BACKRUN_MIN_BID_SHARE_BPS && a.bid.bidShareBps <= BACKRUN_MAX_BID_SHARE_CAP_BPS, String(a.bid.bidShareBps));
    assert.ok(a.bid.bidShareBps > 7_000n, "outbids the observed 70 % rival");
    assert.ok(a.bid.revertExposureWei <= brSettings().maxTxCostCapWei);
    // the binding is still validated (own executor call, loan == profit token, allowlisted targets)
    const [, , loanToken, , steps, profitToken, minProfit] = decodeFlash(a.signerPlan.data);
    assert.equal(loanToken, profitToken);
    assert.ok(minProfit > 0n);
    for (const s of steps) assert.ok(STEP_TARGETS.includes(s[0]));
  });

  it("through openKeeperLive with both flags at 1: telemetry only, 0 signed, 0 relayed", async () => {
    await withLiveSession(flashExecutor(e18(1_000_000)), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const out = await runKeeperCycle({ config, live, backrunMultihop: async () => whaleSrc(), now: () => 1_000 });
      assert.equal(out.backrunMultihop.liveForwarding, true);
      assert.equal(out.backrunMultihop.shadowOnlyBackrunCount, 1);
      assert.equal(out.backrunMultihop.winning.shadowReason, "BACKRUN_BUNDLE_SIGNER_REQUIRED");
      assert.deepEqual(out.backrunMultihop.winning.order, ["TARGET", "OURS"]);
      assert.deepEqual(out.backrunMultihop.signerPlanIds, []);
      assert.equal(out.liveExecution.broadcast, 0);
      assert.equal(mock.state.relayLog.length, 0);
      assert.equal(live.statusFields().liveSigner.chains["1"].pending, null);
    });
  });
});

describe("W68 E2E: standalone mixed-decimal DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) zero-principal flashloan arb", () => {
  it("sizes, encodes, simulates, journals and broadcasts through openKeeperLive", async () => {
    const out = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    assert.equal(a.source, "multihop_flash_arb");
    assert.equal(a.routeKind, "FLASH_ARB_3HOP");
    assert.equal(a.forwardable, true);
    const [kind, provider, loanToken, amount, steps, profitToken, minProfit] = decodeFlash(a.signerPlan.data);
    assert.equal(kind, BigInt(E.FLASH_KIND.MORPHO));
    assert.equal(provider, A(0xb0b));
    assert.equal(loanToken, TOKENS.DAI.address);
    assert.equal(profitToken, TOKENS.DAI.address);
    assert.equal(amount, a.borrowAmount);
    assert.ok(minProfit > 0n);
    assert.deepEqual(steps.map((s) => [s[1], s[2]]), [
      [TOKENS.DAI.address, TOKENS.USDC.address],
      [TOKENS.USDC.address, TOKENS.WBTC.address],
      [TOKENS.WBTC.address, TOKENS.DAI.address],
    ]);
    // exact decimals-aware floor conversion: 3,000 DAI -> 1 ETH (floor), less the reserved minimum net profit
    assert.equal(a.signerPlan.v3.profitToWei(3_000n * W), (3_000n * W * (W / 3_000n)) / W - RESERVE);
    assert.equal(a.signerPlan.expectedProfitWei, a.netProfitWei, "the signer is handed the true net, never a clamp");

    await withLiveSession(flashExecutor(a.minProfit * 2n), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: mixedSrc(), now: () => 1_000 });
      assert.equal(cyc.liveExecution.broadcast, 1, jsonBig(cyc.liveExecution.results));
      const r = cyc.liveExecution.results.find((x) => x.outcome === "BROADCAST");
      assert.ok(r.probe && BigInt(r.probe.actualProfit) > 0n, "eth_call InsufficientProfit probe ran before signing");
      assert.equal(live.statusFields().liveSigner.chains["1"].pending.hash, r.txHash, "durable pre-send journal");
      assert.ok(mock.state.relayLog.every((e) => e.method === "eth_sendBundle"), "private relay only");
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.tx.to.toLowerCase(), EXECUTOR);
      assert.equal(sent.tx.value, 0n, "zero principal");
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      assert.equal(decodeFlash(sent.tx.data)[2], TOKENS.DAI.address);
      assert.ok(decodeFlash(sent.tx.data)[6] >= a.minProfit, "signed minProfit never below the plan floor");
      assert.equal(cyc.backrunMultihop.winning.routeKind, "FLASH_ARB_3HOP");
      assert.ok(BigInt(cyc.backrunMultihop.winning.expectedNetWei) > 0n);
      const disk = fs.readFileSync(config.statusPath, "utf8");
      assert.equal(disk.includes(sent.tx.data.slice(10)), false, "no calldata in keeper_status.json");
      const section = JSON.stringify(JSON.parse(disk).backrunMultihop);
      assert.equal(section.includes("https://"), false, "no builder URLs in the backrunMultihop telemetry");
      assert.equal(section.includes(E.V3_SELECTORS.executeFlashSteps), false);
    });
  });
});

describe("W68 P0-2: anchor decimals are explicit and exact", () => {
  it("a 6-decimal USDC anchor is accepted with exact ETH-wei net (not NO_EDGE, not 1e12x off)", () => {
    const usdc = { token: "USDC", decimals: 6, weiPerTokenWad: W / 3_000n };
    const src = mixedSrc({ anchors: [usdc], lenders: [{ ...MORPHO_DAI, liquidity: { USDC: 100_000_000n * 10n ** 6n } }] });
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    assert.equal(a.anchor, "USDC");
    const ref = engineCycle(src, usdc);
    const exactNet = (ref.grossProfit * (W / 3_000n)) / 10n ** 6n - ref.gasUnits * src.auctionContext.baseFeeWei;
    assert.equal(a.netProfitWei, exactNet);
    assert.ok(a.netProfitWei > W / 100n && a.netProfitWei < e18(10), `plausible ETH net ${a.netProfitWei}`);
    assert.equal(decodeFlash(a.signerPlan.data)[2], TOKENS.USDC.address);
    assert.equal(a.signerPlan.v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n - RESERVE, "3,000 USDC -> ~1 ETH");
  });

  it("a 27-decimal anchor with < $1 real profit is rejected (no hallucinated ETH)", () => {
    const pools = mixedPools(61_800n, "D27");
    const src = mixedSrc({
      poolSteps: mixedSteps("D27"), dirtyPools: ["UNIV2_WBTC_D27"], anchors: [{ token: "D27", decimals: 27, weiPerTokenWad: W / 3_000n }],
      lenders: [{ ...MORPHO_DAI, liquidity: { D27: e18(100_000_000) } }],
    }, pools);
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.deepEqual(out.signerPlans, []);
    assert.equal(out.accepted.length, 0);
    assert.ok(out.rejected.length >= 1 && out.rejected.every((r) => ["NO_EDGE", "NON_POSITIVE_NET_AFTER_FEES"].includes(r.reason)), jsonBig(out.rejected));
  });

  it("missing decimals, decimal mismatch and a non-1:1 wrapped native refuse", () => {
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mixedSrc({ anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }] }), brSettings()), refusal("DECIMALS_REQUIRED"));
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mixedSrc({ anchors: [{ ...DAI_ANCHOR, decimals: 6 }] }), brSettings()), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mixedSrc({ anchors: [{ ...DAI_ANCHOR, decimals: 37 }] }), brSettings()), refusal("DECIMALS_REQUIRED"));
    assert.throws(() => planKeeperBackrunMultihopOverdrive(whaleSrc({ anchors: [{ ...WETH_ANCHOR, weiPerTokenWad: 2n * W }] }), brSettings()), refusal("WRAPPED_NATIVE_NOT_1_TO_1"));
  });
});

describe("W68 P0-3: L1 data fee on every non-L1 chain, in the cost cap, the revert exposure and the minProfit floor", () => {
  // Base, 0.01 gwei base fee, a smaller (60,600) dislocation: ~64 DAI gross
  const BASE_FEE = 10_000_000n;
  const baseSrc = (l1, extra = {}) => mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, targetBlock: undefined, baseFeeWei: BASE_FEE, l1DataFeeWei: l1 }), ...extra }, mixedPools(60_600n));

  it("only Ethereum / HyperEVM / Avalanche are on the L1 allowlist; Mode (34443) without a positive L1 fee refuses", () => {
    assert.deepEqual([...BACKRUN_L1_CHAIN_IDS], [1, 999, 43114]);
    const mode = (fee) => mixedSrc({ chainId: 34443, auctionContext: auction({ chainId: 34443, targetBlock: undefined, ...(fee === undefined ? {} : { l1DataFeeWei: fee }) }) });
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mode(undefined), brSettings()), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mode(0n), brSettings()), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => planKeeperBackrunMultihopOverdrive(mode(-1n), brSettings()), refusal("L1_DATA_FEE_INVALID"));
    // a fee supplied on an L1 chain is charged, never silently zeroed
    const plain = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings()).accepted[0];
    const charged = planKeeperBackrunMultihopOverdrive(mixedSrc({ auctionContext: auction({ targetBlock: undefined, l1DataFeeWei: 7n * GWEI }) }), brSettings()).accepted[0];
    assert.equal(plain.netProfitWei - charged.netProfitWei, 7n * GWEI);
  });

  it("Base l1DataFeeWei = 0.045 ETH: total revertExposureWei (L2 worst + L1) stays <= the 0.05 ETH cap", () => {
    const l1 = 45_000_000_000_000_000n;
    const out = planKeeperBackrunMultihopOverdrive(mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, targetBlock: undefined, baseFeeWei: BASE_FEE, l1DataFeeWei: l1 }) }), brSettings());
    assert.equal(out.accepted.length, 1, jsonBig(out.rejected));
    const b = out.accepted[0].bid;
    assert.equal(b.revertExposureWei, b.l2WorstCaseWei + l1);
    assert.ok(b.revertExposureWei <= brSettings().maxTxCostCapWei, String(b.revertExposureWei));
    // the budget charge is never below the planner's quote and never above the cap (L1 fee included)
    const charged = out.accepted[0].signerPlan.worstCaseTxCostWei;
    assert.equal(charged, out.accepted[0].worstCaseTxCostWei);
    assert.ok(charged >= b.revertExposureWei && charged <= brSettings().maxTxCostCapWei, String(charged));
    // at a 10 gwei base fee the same L1 fee no longer fits the cap
    const hot = planKeeperBackrunMultihopOverdrive(mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, targetBlock: undefined, l1DataFeeWei: l1 }) }), brSettings());
    assert.deepEqual(hot.signerPlans, []);
    assert.deepEqual(hot.rejected.map((r) => r.reason), ["TX_COST_EXCEEDS_CAP"]);
    // and a budget smaller than L2 worst + L1 rejects it
    const tight = planKeeperBackrunMultihopOverdrive(mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, targetBlock: undefined, baseFeeWei: BASE_FEE, l1DataFeeWei: l1, revertBudgetRemainingWei: l1 }) }), brSettings());
    assert.deepEqual(tight.rejected.map((r) => r.reason), ["REVERT_BUDGET_EXHAUSTED"]);
  });

  it("Base: the on-chain minProfit floor covers L1 + L2 worst + min net; the plan is shadow-only (never a signer plan)", () => {
    const l1 = 13_000_000_000_000_000n;
    const src = baseSrc(l1);
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.equal(out.accepted.length, 1, jsonBig(out.rejected));
    assert.deepEqual(out.signerPlans, [], "a rollup plan is never a signer plan");
    const a = out.accepted[0];
    assert.equal(a.forwardable, false);
    assert.equal(a.shadowReason, "ROLLUP_SIGNER_L1_FEE_REQUIRED");
    const haircutMin = engineCycle(src, DAI_ANCHOR).minProfit;
    const need = l1 + a.bid.l2WorstCaseWei + brSettings().minNetProfitWei;
    assert.ok(a.signerPlan.v3.floor > haircutMin, "the fee floor binds above the 10 % haircut here");
    assert.equal(a.signerPlan.v3.floor, (need * 10n ** 18n + DAI_ANCHOR.weiPerTokenWad - 1n) / DAI_ANCHOR.weiPerTokenWad, "ceil(wei -> DAI atoms)");
    // profitToWei keeps the L1 fee and the minimum net (all but 1 wei) away from the signer: at minProfit it could
    // spend the L2 worst case + 1 wei and nothing more
    const spendable = a.signerPlan.v3.profitToWei(a.signerPlan.v3.floor);
    assert.ok(spendable >= a.bid.l2WorstCaseWei + 1n, "the planner's own worst case still fits");
    assert.ok(spendable < a.bid.l2WorstCaseWei + 1n + DAI_ANCHOR.weiPerTokenWad, "and neither the L1 fee nor the minimum net is spendable");
    assert.equal(decodeFlash(a.signerPlan.data)[6], a.signerPlan.v3.floor);
  });

  it("Ethereum: realised profit that slipped below the fee floor (inside the 10 % haircut) is refused, 0 broadcasts", async () => {
    // a small (60,600) dislocation with no rival history: about 64 DAI gross, 0.016 ETH net
    const src = mixedSrc({ auctionContext: { chainId: 1, baseFeeWei: 10n * GWEI } }, mixedPools(60_600n));
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    const haircutMin = engineCycle(src, DAI_ANCHOR).minProfit;
    assert.ok(a.signerPlan.v3.floor > haircutMin, "the fee floor binds above the 10 % haircut here");
    assert.equal(a.signerPlan.v3.floor, ((a.bid.l2WorstCaseWei + brSettings().minNetProfitWei) * 10n ** 18n + DAI_ANCHOR.weiPerTokenWad - 1n) / DAI_ANCHOR.weiPerTokenWad, "ceil(L2 worst + min net -> DAI atoms)");
    await withLiveSession(flashExecutor(haircutMin), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
      assert.equal(cyc.liveExecution.broadcast, 0, jsonBig(cyc.liveExecution.results));
      assert.match(cyc.liveExecution.results[0].reason, /PROBED_PROFIT_BELOW_FLOOR/);
      assert.equal(mock.state.relayLog.length, 0);
    });
  });

  it("an L1 fee larger than the floor can be reached refuses (no guaranteed-negative tx)", () => {
    const out = planKeeperBackrunMultihopOverdrive(baseSrc(20_000_000_000_000_000n), brSettings());
    assert.deepEqual(out.signerPlans, []);
    assert.ok(["NON_POSITIVE_NET_AFTER_FEES", "MIN_PROFIT_FLOOR_UNREACHABLE", "BID_UNPROFITABLE"].includes(out.rejected[0].reason), jsonBig(out.rejected));
  });
});

describe("W68 P1-1: EIP-55 checksummed pools, tokens and anchors are canonical", () => {
  it("checksummed Curve + Fluid pool tokens never invert (i, j) or swap0to1", () => {
    const CS_USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48";
    const CS_DAI = "0x6B175474E89094C44Da98b954EedeAC495271d0F";
    const CS_WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2";
    const CURVE_ID = S.toChecksumAddress("0x1111111111111111111111111111111111111abc");
    const FLUID_ID = S.toChecksumAddress("0x2222222222222222222222222222222222222def");
    const UNI_ID = S.toChecksumAddress("0x3333333333333333333333333333333333333abc");
    for (const id of [CURVE_ID, FLUID_ID, UNI_ID]) assert.notEqual(id, id.toLowerCase(), "a real mixed-case checksum");
    const pools = [
      { id: UNI_ID, kind: "v2", token0: CS_WETH, token1: CS_USDC, feePpm: 3_000n, reserve0: e18(10_000), reserve1: e18(30_000_000) },
      { id: CURVE_ID, kind: "curve", token0: CS_USDC, token1: CS_DAI, feePpm: 100n, amp: 200n, balances: [e18(50_000_000), e18(50_000_000)] },
      { id: FLUID_ID, kind: "fluid", token0: CS_DAI, token1: CS_WETH, feePpm: 500n, imaginaryReserve0: e18(24_000_000), imaginaryReserve1: e18(8_276), realReserve0: e18(12_000_000), realReserve1: e18(4_138) },
    ];
    const src = {
      chainId: 1, executor: EXECUTOR, stepTargetAllowlist: STEP_TARGETS,
      // an address-keyed registry (EIP-55 keys, `address` omitted): every pool token is found by its contract address
      tokens: { [CS_USDC]: { decimals: 18 }, [CS_DAI]: { decimals: 18 }, [CS_WETH]: { decimals: 18 } },
      poolSteps: { [UNI_ID]: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 3_000 }, [CURVE_ID]: { kind: "curveExchange", pool: CURVE_POOL }, [FLUID_ID]: { kind: "fluidSwapIn", dex: FLUID_DEX } },
      pools, poolAllowlist: pools.map((p) => p.id), dirtyPools: [FLUID_ID],
      anchors: [{ token: CS_WETH, decimals: 18, weiPerTokenWad: W }],
      lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { [CS_WETH]: e18(1_500) }, flashKind: "MORPHO", provider: A(0xb0b) }],
      maxHops: 3n, auctionContext: auction({ targetBlock: undefined }),
    };
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const steps = decodeFlash(out.signerPlans[0].data)[4];
    const byTarget = new Map(steps.map((s) => [s[0], s]));
    const curve = byTarget.get(CURVE_POOL);
    const fluid = byTarget.get(FLUID_DEX);
    assert.ok(curve && fluid, "both venues are on the route");
    const curveDir = E.abiDecode(["int128", "int128", "uint256", "uint256"], `0x${curve[6].slice(10)}`);
    const fluidDir = E.abiDecode(["bool", "uint256", "uint256", "address"], `0x${fluid[6].slice(10)}`)[0];
    if (curve[1] === CS_USDC.toLowerCase()) assert.deepEqual([curveDir[0], curveDir[1]], [0n, 1n], "USDC (token0) -> DAI is (0, 1)");
    else assert.deepEqual([curveDir[0], curveDir[1]], [1n, 0n]);
    assert.equal(fluidDir, fluid[1] === CS_DAI.toLowerCase(), "DAI (token0) in -> swap0to1 true");
    // WETH is cheap on Fluid (2,900 DAI): the route is WETH -> USDC -> DAI -> WETH, so both venues swap token0 in.
    // A case-sensitive token0 check would have produced (1, 0) and swap0to1 false here.
    assert.equal(curve[1], CS_USDC.toLowerCase());
    assert.equal(fluid[1], CS_DAI.toLowerCase());
    assert.deepEqual([curveDir[0], curveDir[1], fluidDir], [0n, 1n, true]);
  });
});

describe("W68 P1-2: I11 guards on caller targets", () => {
  const one = (t) => planKeeperBackrunMultihopOverdrive(whaleSrc({ backrunTargets: [{ id: "t", pendingSwap: whaleSwap(), ...t }] }), brSettings());
  it("an explicit legal order [TARGET, OURS] (and BACKRUN / BACKRUN_ONLY placement) is accepted", () => {
    for (const t of [{ order: ["TARGET", "OURS"] }, { placement: "BACKRUN_ONLY", mode: "backrun" }, { pendingSwap: whaleSwap({ placement: "BACKRUN" }) }]) {
      const out = one(t);
      assert.equal(out.accepted.length, 1, `${jsonBig(t)}: ${jsonBig(out.rejected)}`);
    }
  });
  it("frontrun / sandwich modes, placements, orders and caller bundles refuse", () => {
    const cases = [
      [{ mode: "frontrun" }, "I11_PLACEMENT_FORBIDDEN"],
      [{ placement: "FRONTRUN" }, "I11_PLACEMENT_FORBIDDEN"],
      [{ mode: "sandwich" }, "I11_PLACEMENT_FORBIDDEN"],
      [{ pendingSwap: whaleSwap({ mode: "frontrun" }) }, "I11_PLACEMENT_FORBIDDEN"],
      [{ pendingSwap: whaleSwap({ placement: "SANDWICH" }) }, "I11_PLACEMENT_FORBIDDEN"],
      [{ placement: 1 }, "I11_PLACEMENT_FORBIDDEN"],
      [{ txs: [] }, "I11_CALLER_BUNDLE_FORBIDDEN"],
      [{ bundle: { txs: [] } }, "I11_CALLER_BUNDLE_FORBIDDEN"],
      [{ pendingSwap: whaleSwap({ txs: [] }) }, "I11_CALLER_BUNDLE_FORBIDDEN"],
      [{ pendingSwap: whaleSwap({ order: ["OURS", "TARGET"] }) }, "I11_CALLER_BUNDLE_FORBIDDEN"],
      [{ pendingSwap: whaleSwap({ bundle: {} }) }, "I11_CALLER_BUNDLE_FORBIDDEN"],
      [{ order: ["OURS", "TARGET", "OURS"] }, "I11_SANDWICH_FORBIDDEN"],
      [{ order: ["OURS", "TARGET"] }, "I11_FRONTRUN_FORBIDDEN"],
      [{ order: ["TARGET", "OURS", "OURS"] }, "I11_BUNDLE_SHAPE_REFUSED"],
    ];
    for (const [t, code] of cases) {
      const out = one(t);
      assert.equal(out.accepted.length, 0, jsonBig(t));
      assert.deepEqual(out.rejected.map((r) => r.reason), [code], jsonBig(t));
    }
  });
});

describe("W68 KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS gate", () => {
  it("default 0: shadow telemetry only, 0 plans reach live.execute; a source cannot enable forwarding", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-"));
    try {
      const config = mkConfig(dir);
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, backrunMultihop: mixedSrc(), now: () => 1_000 });
      assert.equal(out.backrunMultihop.liveForwarding, false);
      assert.equal(out.backrunMultihop.acceptedCount, 1);
      assert.equal("cascadePlans" in seen, false, "nothing forwarded to the signer");
      assert.equal(LIVE_BROADCAST_CAPABLE, false);
      const disk = JSON.parse(fs.readFileSync(config.statusPath, "utf8"));
      assert.equal(disk.backrunMultihop.schema, BACKRUN_MULTIHOP_SCHEMA);
      assert.equal(disk.backrunMultihop.signerPlanIds.length, 1);
      assert.equal(typeof disk.backrunMultihop.winning.bidShareBps, "string");
      assert.equal("signerPlans" in disk.backrunMultihop, false);
      const out2 = await runKeeperCycle({ config, live, backrunMultihop: { ...mixedSrc(), settings: { liveForwarding: true }, liveForwarding: true }, now: () => 1_000 });
      assert.equal(out2.backrunMultihop.liveForwarding, false);
      assert.equal("cascadePlans" in seen, false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("disarmed runner (no live session) never executes even with the flag at 1", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-"));
    try {
      const out = await runKeeperCycle({ config: mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" }), backrunMultihop: mixedSrc(), now: () => 1_000 });
      assert.equal(out.mode, "DRY_RUN_SIMULATION_ONLY");
      assert.equal("liveExecution" in out, false);
      assert.equal(out.backrunMultihop.acceptedCount, 1);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("strict flag parse: only \"0\"/\"1\"; main exits 2 on \"yes\" before any cycle", async () => {
    assert.equal(brSettings({}).liveForwarding, false);
    assert.equal(brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "0" }).liveForwarding, false);
    assert.equal(brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" }).liveForwarding, true);
    for (const bad of ["yes", "true", "2", " 1", "on"]) {
      assert.throws(() => brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: bad }), /KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS/);
    }
    assert.throws(() => brSettings({ KEEPER_BACKRUN_MAX_BID_SHARE_BPS: "9600" }), /KEEPER_BACKRUN_MAX_BID_SHARE_BPS/);
    assert.throws(() => brSettings({ KEEPER_BACKRUN_MAX_TX_COST_ETH: "0.06" }), /KEEPER_BACKRUN_MAX_TX_COST_ETH/);
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-main-"));
    try {
      let err = "";
      let cycles = 0;
      const code = await main(["--once", "--state-dir", dir], { KEEPER_LIVE_ARMED: "0", KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "yes", ...noKeepers }, {
        stdout: { write: () => true }, stderr: { write: (s) => ((err += s), true) },
        backrunMultihop: () => ((cycles += 1), mixedSrc()),
      });
      assert.equal(code, 2);
      assert.match(err, /KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS must be "0" or "1"/);
      assert.equal(cycles, 0, "refused before any cycle");
      assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("W68 adversarial refusals through the armed signer sign and broadcast nothing", () => {
  const cases = [
    ["sandwich [ours, target, ours]", whaleSrc({ backrunTargets: [{ id: "s", pendingSwap: whaleSwap(), order: ["OURS", "TARGET", "OURS"] }] }), { reject: "I11_SANDWICH_FORBIDDEN" }],
    ["frontrun mode", whaleSrc({ backrunTargets: [{ id: "f", pendingSwap: whaleSwap(), mode: "frontrun" }] }), { reject: "I11_PLACEMENT_FORBIDDEN" }],
    ["unallowlisted target pool", whaleSrc({ backrunTargets: [{ id: "u", pendingSwap: whaleSwap({ poolId: "EVIL_POOL" }) }] }), { reject: "I11_POOL_NOT_ALLOWLISTED" }],
    ["unallowlisted step target", mixedSrc({ stepTargetAllowlist: [ROUTER_V3] }), { reject: "STEP_TARGET_NOT_ALLOWLISTED" }],
    ["target on another chain", whaleSrc({ backrunTargets: [{ id: "c", chainId: 8453, pendingSwap: whaleSwap() }] }), { reject: "CHAIN_ID_MISMATCH" }],
    ["SSRF builder http://169.254.169.254", mixedSrc({ auctionContext: auction({ builders: [{ name: "flashbots", url: "http://169.254.169.254" }] }) }), { error: "BUILDER_URL_NOT_HTTPS" }],
    ["SSRF builder https IP literal", mixedSrc({ auctionContext: auction({ builders: [{ name: "flashbots", url: "https://169.254.169.254/" }] }) }), { error: "BUILDER_URL_IP_LITERAL" }],
    ["L2 plan missing L1 data fee", mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453 }) }), { error: "L1_DATA_FEE_REQUIRED" }],
    ["auction chainId mismatch", mixedSrc({ auctionContext: auction({ chainId: 10 }) }), { error: "CHAIN_ID_MISMATCH" }],
    ["bid share above 9,500 bps", mixedSrc({ auctionContext: auction({ maxBidShareBps: 9_600n }) }), { error: "BID_SHARE_ABOVE_CAP" }],
  ];

  it("profitToken !== loanToken refuses before any binding", () => {
    const cycle = BE.findBestMultiHopFlashArb({
      pools: MIXED, poolAllowlist: MIXED.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"], anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }],
      lenders: [MORPHO_DAI], maxHops: 3,
    }).best;
    const args = { cycle, chainId: 1, executor: EXECUTOR, tokens: TOKENS, poolSteps: mixedSteps(), pools: MIXED, lenders: [MORPHO_DAI], stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n, decimals: 18 };
    assert.equal(buildBackrunMultihopLivePlan(args).profitToken, TOKENS.DAI.address);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, profitToken: "USDC" }), refusal("PROFIT_TOKEN_NOT_LOAN_TOKEN"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, cycle: { ...cycle, minProfit: 0n } }), refusal("I11_MIN_PROFIT_REQUIRED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, poolSteps: { ...args.poolSteps, UNIV2_WBTC_DAI: { kind: "constructor", router: ROUTER_V2 } } }), refusal("POOL_STEP_KIND_UNSUPPORTED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, lenders: [{ ...MORPHO_DAI, flashKind: "toString" }] }), refusal("LENDER_FLASH_KIND_UNKNOWN"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, decimals: undefined }), refusal("DECIMALS_REQUIRED"));
    // a floor above the simulated output refuses (_checkNoLoss)
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, minProfitFloor: cycle.grossProfit + 1n }), refusal("CHECK_NO_LOSS_FAILED"));
  });

  it("every adversarial cycle: planner verdict, 0 signed, 0 relayed", async () => {
    await withLiveSession(flashExecutor(e18(1_000_000)), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      for (const [label, src, want] of cases) {
        if (want.error) assert.throws(() => planKeeperBackrunMultihopOverdrive(src, brSettings()), refusal(want.error), label);
        const out = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
        assert.equal(out.liveExecution.broadcast, 0, label);
        assert.deepEqual(out.backrunMultihop.signerPlanIds, [], label);
        if (want.error) assert.match(out.backrunMultihop.error, new RegExp(want.error), label);
        else assert.equal(out.backrunMultihop.rejected[0].reason, want.reject, `${label}: ${jsonBig(out.backrunMultihop.rejected)}`);
      }
      assert.equal(mock.state.relayLog.length, 0, "nothing reached a relay");
      assert.equal(live.statusFields().liveSigner.chains["1"].pending, null, "nothing journaled");
    });
  });
});

describe("W68 P1-3: revert budget order and cascade + multi-hop merge", () => {
  const plan = (id, extra = {}) => ({ id, chainId: 1, kind: "EOA", to: A(0x22), data: "0xdeadbeef00", ...extra });

  it("rankKeeperOverdrivePlans: exact BigInt net, ties by profit per gas; budget spent top-down", () => {
    const r = rankKeeperOverdrivePlans({
      candidates: [
        { plan: plan("cascade:low"), netProfitWei: 5n, gasUnits: 100n, worstCaseTxCostWei: 10n },
        { plan: plan("backrun:high"), netProfitWei: 9n, gasUnits: 900n, worstCaseTxCostWei: 10n },
        { plan: plan("multihop:tie-dense"), netProfitWei: 5n, gasUnits: 50n, worstCaseTxCostWei: 10n },
        { plan: plan("bad:zero"), netProfitWei: 0n, gasUnits: 1n, worstCaseTxCostWei: 1n },
      ],
      revertBudgetRemainingWei: 20n,
    });
    assert.deepEqual(r.ids, ["backrun:high", "multihop:tie-dense"]);
    assert.deepEqual(r.dropped, [{ id: "cascade:low", reason: "REVERT_BUDGET_EXHAUSTED" }]);
  });

  it("planner: every candidate is scored before the budget is spent; the largest net wins it", () => {
    // two anchors on one graph -> two standalone arbs; a budget that fits exactly one
    const usdc = { token: "USDC", decimals: 6, weiPerTokenWad: W / 3_000n };
    const lenders = [{ ...MORPHO_DAI, liquidity: { DAI: e18(100_000_000), USDC: 100_000_000n * 10n ** 6n } }];
    const open = planKeeperBackrunMultihopOverdrive(mixedSrc({ anchors: [usdc, DAI_ANCHOR], lenders }), brSettings());
    assert.equal(open.signerPlans.length, 2, jsonBig(open.rejected));
    const [top, second] = open.accepted;
    assert.ok(top.netProfitWei >= second.netProfitWei);
    const tight = planKeeperBackrunMultihopOverdrive(mixedSrc({ anchors: [usdc, DAI_ANCHOR], lenders, auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: top.worstCaseTxCostWei }) }), brSettings());
    assert.deepEqual(tight.signerPlans.map((p) => p.id), [top.signerPlan.id]);
    assert.deepEqual(tight.rejected, [{ id: second.id, reason: "REVERT_BUDGET_EXHAUSTED" }]);
  });

  const E6 = 1_000_000n;
  const E8 = 100_000_000n;
  const aave = {
    debt: { decimals: 6n, priceBase: E8, userDebt: 2_000_000n * E6 },
    collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 700n * W, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
    healthFactorE18: 980_000_000_000_000_000n,
    lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * E6 }],
    pools: [{ kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * W, reserveOut: 60_000_000n * E6, feeBps: 30n }],
    debtUnitsPerEth: 3_000n * E6, gasUnits: 1_200_000n, gasPriceWei: 20n * GWEI, minNetProfitDebt: 100n * E6, grid: 8n, splitChunks: 8n,
  };
  const cascadeSrc = (livePlanExtra = {}, extra = {}) => ({
    candidates: { aaveV3: [{ id: "whale", input: aave, livePlan: { chainId: 1, kind: "EOA", to: A(0x22), data: "0xdeadbeef00", value: 0n, ...livePlanExtra } }] },
    baseFeeWei: 10n * GWEI, pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH, ...extra,
  });
  const fakeLive = () => {
    const box = { seen: null };
    box.live = { execute: async (x) => ((box.seen = x), { planned: x.cascadePlans?.length ?? 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
    return box;
  };
  const cycleWith = async (fn) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-rank-"));
    try {
      const config = mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      await fn(config);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };

  it("runKeeperCycle merge: both forwarded strictly by net; the cascade's own tighter budget binds the merge", async () => {
    await cycleWith(async (config) => {
      const box = fakeLive();
      const open = await runKeeperCycle({ config, live: box.live, cascade: cascadeSrc(), backrunMultihop: mixedSrc(), now: () => 1_000 });
      const cNet = BigInt(open.cascadeOverdrive.entries[0].netProfitWei);
      const bNet = BigInt(open.backrunMultihop.winning.expectedNetWei);
      const bId = open.backrunMultihop.signerPlanIds[0];
      const order = bNet > cNet ? [bId, "cascade:aaveV3:whale"] : ["cascade:aaveV3:whale", bId];
      assert.deepEqual(box.seen.cascadePlans.map((p) => p.id), order);
      // the cascade source's budget fits exactly the top plan's worst case: the other is dropped even though the
      // backrun source supplied no budget at all
      const brWorst = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings()).accepted[0].worstCaseTxCostWei;
      const cWorst = BigInt(open.cascadeOverdrive.entries[0].worstCaseTxCostWei);
      const topWorst = order[0] === bId ? brWorst : cWorst;
      const budget = topWorst > cWorst ? topWorst : cWorst; // never starve the cascade inside its own planner
      const tight = await runKeeperCycle({ config, live: box.live, cascade: cascadeSrc({}, { revertBudgetRemainingWei: budget }), backrunMultihop: mixedSrc({ sharedRevertBudgetWei: e18(1) }), now: () => 1_000 });
      assert.equal(tight.overdriveRanking.forwardedIds[0], order[0]);
      assert.deepEqual(tight.overdriveRanking.dropped, budget - topWorst >= (order[0] === bId ? cWorst : brWorst) ? [] : [{ id: order[1], reason: "REVERT_BUDGET_EXHAUSTED" }]);
      assert.deepEqual(box.seen.cascadePlans.map((p) => p.id), tight.overdriveRanking.forwardedIds);
    });
  });

  it("cascade plans rank on their capped expectedProfitWei, not the uncapped planner net", async () => {
    await cycleWith(async (config) => {
      const box = fakeLive();
      // the prebuilt cascade figure caps the plan at 1 wei: the multi-hop arb must outrank it
      const out = await runKeeperCycle({ config, live: box.live, cascade: cascadeSrc({ expectedProfitWei: 1n }), backrunMultihop: mixedSrc(), now: () => 1_000 });
      assert.ok(BigInt(out.cascadeOverdrive.entries[0].netProfitWei) > BigInt(out.backrunMultihop.winning.expectedNetWei), "uncapped cascade net is the larger one");
      assert.deepEqual(box.seen.cascadePlans.map((p) => p.id), [out.backrunMultihop.signerPlanIds[0], "cascade:aaveV3:whale"]);
    });
  });

  it("an optional native sizer is advisory: parity verified or ignored, JS BigInt always decides", () => {
    const ok = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: ({ borrowAmount }) => ({ borrowAmount, grossProfit: null }) }), brSettings());
    assert.equal(ok.accepted[0].engine, "JS_BIGINT_FALLBACK_PARITY_MISMATCH");
    const boom = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: () => { throw new Error("addon"); } }), brSettings());
    assert.equal(boom.accepted[0].engine, "JS_BIGINT_FALLBACK_NATIVE_ERROR");
    const ref = engineCycle(mixedSrc(), DAI_ANCHOR);
    const par = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: () => ({ borrowAmount: ref.borrowAmount, grossProfit: ref.grossProfit }) }), brSettings());
    assert.equal(par.accepted[0].engine, "NATIVE_PARITY_VERIFIED");
    assert.equal(par.accepted[0].signerPlan.data, ok.accepted[0].signerPlan.data, "the native path never changes the bound call");
  });
});

// =====================================================================================================================
// PR #728 review rounds 2 + 3 (round 3 head 393eacc7). Round 3 drops the assumption both earlier fixes shared, that
// the runner can make rollup execution safe without signer support: rollup plans are shadow-only, the profit clamp is
// gone, and the signer's own cost cap is the bound. Tests marked "fails on 393eacc7" are the round-3 regressions.
// =====================================================================================================================

/** Reviewer round-3 fixture: a 2-hop USDC(6) -> DAI(18) -> USDC(6) arb on two v2 pools, sized by reserves. */
const usdcArbSrc = ({ chainId = 1, planBaseFeeWei = 10n * GWEI, reservesUsd = 10_000_000n, dislocationBps = 300n, l1DataFeeWei, extra = {} } = {}) => ({
  pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH,
  chainId, executor: EXECUTOR, tokens: TOKENS, stepTargetAllowlist: STEP_TARGETS,
  poolSteps: { P1_USDC_DAI: { kind: "uniV3ExactInputSingle", router: ROUTER_V3, fee: 100 }, P2_DAI_USDC: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 } },
  pools: [
    { id: "P1_USDC_DAI", kind: "v2", token0: "USDC", token1: "DAI", feePpm: 100n, reserve0: reservesUsd * 10n ** 6n, reserve1: reservesUsd * 10n ** 18n },
    { id: "P2_DAI_USDC", kind: "v2", token0: "DAI", token1: "USDC", feePpm: 100n, reserve0: reservesUsd * 10n ** 18n, reserve1: (reservesUsd * (10_000n + dislocationBps) * 10n ** 6n) / 10_000n },
  ],
  poolAllowlist: ["P1_USDC_DAI", "P2_DAI_USDC"], dirtyPoolIds: ["P2_DAI_USDC"],
  anchors: [{ token: "USDC", decimals: 6, weiPerTokenWad: W / 2_500n }],
  lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { USDC: 50_000_000n * 10n ** 6n }, flashKind: "MORPHO", provider: A(0xb0b) }],
  maxHops: 2n,
  auctionContext: { chainId, baseFeeWei: planBaseFeeWei, nativeUsdWad: 2_500n * W, ...(l1DataFeeWei === undefined ? {} : { l1DataFeeWei }) },
  ...extra,
});
const usdcWei = (atoms) => (atoms * (W / 2_500n)) / 10n ** 6n; // independent of the plan's own profitToWei
// the harness runs relays mode with KEEPER_BUNDLE_BLOCKS=2: the signer judges profit at this base-fee bound
const windowBase = (b) => [0, 1].reduce((x) => (x * 1_125n + 999n) / 1_000n, b);

/** One armed cycle through the real openKeeperLive -> evm_live_signer.executeOne; the signed tx (or null) + the cycle. */
async function signOnce({ src, chainId = 1, baseFeeWei, estimateGas, actual, extraEnv = {}, brEnv = {}, cascade = null, casEnv = null }) {
  let res = null;
  await withLiveSession(flashExecutor(actual), async ({ live, mock, config }) => {
    config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1", ...brEnv });
    if (casEnv) config.cascade = keeperCascadeSettings(casEnv);
    const cyc = await runKeeperCycle({ config, live, backrunMultihop: src, ...(cascade ? { cascade } : {}), now: () => 1_000 });
    const raws = [...new Set(mock.bundleTxs())]; // one bundle per relay and target block: the distinct signed txs
    assert.equal(cyc.liveExecution.broadcast, raws.length);
    assert.equal(mock.state.sequencerLog.length, 0);
    res = {
      cyc, sent: raws.map((r) => S.parseSignedEip1559(r).tx), tx: raws[0] ? S.parseSignedEip1559(raws[0]).tx : null,
      reason: cyc.liveExecution.results[0]?.reason ?? null, relayed: mock.state.relayLog.length, pending: live.statusFields().liveSigner.chains[String(chainId)].pending,
    };
  }, { chainId, baseFeeWei, estimateGas, extraEnv });
  return res;
}

describe("PR #728 round 3 (design): rollup plans are shadow-only; nothing off the no-data-fee list reaches the signer", () => {
  const rollup = (chainId, l1 = 100_000_000_000_000n) => usdcArbSrc({ chainId, planBaseFeeWei: 10_000_000n, l1DataFeeWei: l1 });

  it("planner: Base, Arbitrum and an unknown chain are planned, scored and reported, never a signer plan (fails on 393eacc7)", () => {
    for (const chainId of [8453, 42161, 777_777]) {
      const out = planKeeperBackrunMultihopOverdrive(rollup(chainId), brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" }));
      assert.equal(out.accepted.length, 1, `${chainId}: ${jsonBig(out.rejected)}`);
      const a = out.accepted[0];
      assert.equal(a.forwardable, false, String(chainId));
      assert.equal(a.shadowReason, "ROLLUP_SIGNER_L1_FEE_REQUIRED", String(chainId));
      assert.ok(a.netProfitWei > 0n && a.bid.bidShareBps >= BACKRUN_MIN_BID_SHARE_BPS, "still scored and bid");
      assert.deepEqual(out.signerPlans, [], String(chainId));
      assert.equal(out.shadowOnlyRollupCount, 1);
      assert.equal(out.shadowOnlyBackrunCount, 0);
      const view = KR.summarizeBackrunMultihop(out);
      assert.equal(view.winning.shadowReason, "ROLLUP_SIGNER_L1_FEE_REQUIRED");
      assert.equal(view.winningForwardable, null);
      assert.deepEqual(view.signerPlanIds, []);
    }
    // the no-data-fee chains stay live-capable; a fee stated there makes that plan shadow-only too (the signer has no L1 term)
    for (const chainId of BACKRUN_L1_CHAIN_IDS) {
      const out = planKeeperBackrunMultihopOverdrive(usdcArbSrc({ chainId }), brSettings());
      assert.equal(out.signerPlans.length, 1, `${chainId}: ${jsonBig(out.rejected)}`);
      assert.equal(out.accepted[0].forwardable, true);
      assert.equal(out.shadowOnlyRollupCount, 0);
      const stated = planKeeperBackrunMultihopOverdrive(usdcArbSrc({ chainId, l1DataFeeWei: 7n * GWEI }), brSettings());
      assert.deepEqual(stated.signerPlans, []);
      assert.equal(stated.accepted[0].shadowReason, "ROLLUP_SIGNER_L1_FEE_REQUIRED");
    }
  });

  it("armed, both live flags at 1, on Base / Arbitrum / an unknown chain: 0 signed, 0 relayed, 0 journaled (fails on 393eacc7)", async () => {
    for (const chainId of [8453, 42161, 777_777]) {
      const src = rollup(chainId);
      const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
      await withLiveSession(flashExecutor(a.signerPlan.v3.floor * 5n), async ({ live, mock, config }) => {
        config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
        config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
        const cyc = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
        assert.equal(cyc.backrunMultihop.liveForwarding, true);
        assert.equal(cyc.backrunMultihop.acceptedCount, 1);
        assert.equal(cyc.backrunMultihop.shadowOnlyRollupCount, 1);
        assert.equal(cyc.backrunMultihop.winning.shadowReason, "ROLLUP_SIGNER_L1_FEE_REQUIRED");
        assert.deepEqual(cyc.backrunMultihop.signerPlanIds, []);
        assert.equal(cyc.liveExecution.broadcast, 0, `${chainId}: ${jsonBig(cyc.liveExecution.results)}`);
        assert.deepEqual(cyc.liveExecution.results, [], "the signer never saw the plan");
        // the session's own gate is the last check: a rollup plan handed straight to live.execute is refused as well,
        // also when it is relabelled as fee-free (the chain is not on the list) or loses its cost cap
        for (const forged of [a.signerPlan, { ...a.signerPlan, l1DataFeeWei: 0n }, { ...a.signerPlan, l1DataFeeWei: 0n, maxTxCostCapWei: undefined }]) {
          const direct = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, cascadePlans: [forged] });
          assert.equal(direct.broadcast, 0);
          assert.deepEqual(direct.results.map((r) => [r.outcome, r.reason]), [["SKIPPED", "ROLLUP_SIGNER_L1_FEE_REQUIRED"]]);
        }
        assert.equal(mock.state.relayLog.length, 0, "nothing reached a relay");
        assert.equal(mock.state.sequencerLog.length, 0, "nothing reached a sequencer");
        assert.equal(live.statusFields().liveSigner.chains[String(chainId)].pending, null, "nothing journaled");
      }, { chainId, baseFeeWei: 10_000_000n });
    }
  });

  it("the forwarding gate only refuses: whale backruns, rollups, a missing cap, and a signer cap above the plan cap", () => {
    const CAP = brSettings().maxTxCostCapWei;
    const plan = planKeeperBackrunMultihopOverdrive(usdcArbSrc(), brSettings()).signerPlans[0];
    assert.deepEqual([...KR.BACKRUN_PLAN_SOURCES], ["backrun_whale", "multihop_flash_arb"]);
    assert.equal(plan.maxTxCostCapWei, CAP);
    assert.equal(plan.l1DataFeeWei, 0n);
    assert.equal(KR.backrunSignerForwardRefusal(plan, CAP), null, "signer cap == plan cap");
    assert.equal(KR.backrunSignerForwardRefusal(plan, 1n), null, "signer cap below the plan cap");
    assert.equal(KR.backrunSignerForwardRefusal(plan, CAP + 1n), "SIGNER_COST_CAP_ABOVE_PLAN_CAP");
    for (const bad of [0n, -1n, undefined, null, Number(CAP), String(CAP)]) assert.equal(KR.backrunSignerForwardRefusal(plan, bad), "SIGNER_COST_CAP_UNKNOWN", String(bad));
    for (const bad of [undefined, 0n, -1n, Number(CAP)]) assert.equal(KR.backrunSignerForwardRefusal({ ...plan, maxTxCostCapWei: bad }, CAP), "PLAN_COST_CAP_REQUIRED", String(bad));
    assert.equal(KR.backrunSignerForwardRefusal({ ...plan, source: "backrun_whale" }, CAP), "BACKRUN_BUNDLE_SIGNER_REQUIRED");
    assert.equal(KR.backrunSignerForwardRefusal({ ...plan, chainId: 8453 }, CAP), "ROLLUP_SIGNER_L1_FEE_REQUIRED");
    for (const fee of [1n, undefined, 0, "0"]) assert.equal(KR.backrunSignerForwardRefusal({ ...plan, l1DataFeeWei: fee }, CAP), "ROLLUP_SIGNER_L1_FEE_REQUIRED", String(fee));
    // plans of another source keep their own gates (the cascade is not judged here)
    assert.equal(KR.backrunSignerForwardRefusal({ id: "cascade:x", source: "cascade_aaveV3", chainId: 8453 }, undefined), null);
    assert.equal(KR.backrunSignerForwardRefusal(null, CAP), null);
  });
});

describe("PR #728 round 3 P1-2: the profit clamp is gone; the signer is handed the true net and its own cost cap is the bound", () => {
  const CAP = brSettings().maxTxCostCapWei;
  const E6 = 1_000_000n;
  const E8 = 100_000_000n;
  const LIQ_TARGET = A(0x4444);
  // the reviewer's small liquidation (about +0.03 ETH), on Ethereum
  const smallCascade = {
    candidates: { aaveV3: [{
      id: "small_liq",
      input: {
        debt: { decimals: 6n, priceBase: E8, userDebt: 2_000n * E6 },
        collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 2n * W, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
        healthFactorE18: 940_000_000_000_000_000n, lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * E6 }],
        pools: [{ kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * W, reserveOut: 60_000_000n * E6, feeBps: 30n }],
        debtUnitsPerEth: 2_500n * E6, gasUnits: 300_000n, gasPriceWei: 1n * GWEI, minNetProfitDebt: 5n * E6, grid: 8n, splitChunks: 8n,
      },
      livePlan: { chainId: 1, kind: "EOA", to: LIQ_TARGET, data: "0x1234567800", value: 0n },
    }] },
    baseFeeWei: 1n * GWEI,
    pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH,
  };
  const CASCADE_ID = "cascade:aaveV3:small_liq";
  const bigArb = () => usdcArbSrc({ planBaseFeeWei: 1n * GWEI, dislocationBps: 400n });

  it("the clamp, its WeakMap bound and the lift function no longer exist (fails on 393eacc7)", () => {
    assert.equal(KR.liftBackrunSignerProfitClamp, undefined);
    assert.equal(KR.backrunSignerBoundOf, undefined);
    const out = planKeeperBackrunMultihopOverdrive(bigArb(), brSettings());
    const a = out.accepted[0];
    assert.ok(a.netProfitWei > CAP / 2n, "a net far above the old (cap - L1 fee) / 2 clamp");
    assert.equal(a.signerPlan.expectedProfitWei, a.netProfitWei, "expectedProfitWei is the exact planner net");
    assert.equal("signerProfitCapWei" in a, false);
    assert.equal("signerProfitCapWei" in KR.summarizeBackrunMultihop(out).winning, false);
    // a tighter plan cap changes what is charged to the budget, never the profit the signer ranks and spends on
    const tight = planKeeperBackrunMultihopOverdrive(bigArb(), brSettings({ KEEPER_BACKRUN_MAX_TX_COST_ETH: "0.01" })).accepted[0];
    assert.equal(tight.signerPlan.expectedProfitWei, tight.netProfitWei);
    assert.ok(tight.worstCaseTxCostWei <= 10_000_000_000_000_000n);
  });

  it("reviewer (i): a large arb outranks a smaller liquidation in the signer session's own order (fails on 393eacc7)", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-r3-rank-"));
    try {
      const config = mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const cyc = await runKeeperCycle({ config, live, cascade: smallCascade, backrunMultihop: bigArb(), now: () => 1_000 });
      const arbNet = BigInt(cyc.backrunMultihop.winning.expectedNetWei);
      const casNet = BigInt(cyc.cascadeOverdrive.entries[0].netProfitWei);
      const arbId = cyc.backrunMultihop.signerPlanIds[0];
      assert.ok(casNet > CAP / 2n && arbNet > 10n * casNet, `the old clamp (cap / 2) sat below the liquidation: arb ${arbNet}, liquidation ${casNet}`);
      assert.deepEqual(cyc.overdriveRanking.forwardedIds, [arbId, CASCADE_ID], "the runner ranks the arb first");
      // what evm_live_signer.executePlans does with the plans it is handed: best expectedProfitWei first
      const sessionOrder = [...seen.cascadePlans].sort((x, y) => (y.expectedProfitWei > x.expectedProfitWei ? 1 : y.expectedProfitWei < x.expectedProfitWei ? -1 : 0));
      assert.deepEqual(sessionOrder.map((p) => p.id), [arbId, CASCADE_ID], "and so does the signer session");
      assert.equal(seen.cascadePlans.find((p) => p.id === arbId).expectedProfitWei, arbNet);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("reviewer (i) end to end on Ethereum: the arb is broadcast, the liquidation is deferred ONE_IN_FLIGHT_PER_CHAIN", async () => {
    const src = bigArb();
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    const { cyc, sent } = await signOnce({
      src, baseFeeWei: 1n * GWEI, estimateGas: 250_000n, actual: a.signerPlan.v3.floor * 3n, cascade: smallCascade, casEnv: { KEEPER_CASCADE_LIVE_PLANS: "1" },
      extraEnv: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: LIQ_TARGET, selector: "0x12345678", maxValueWei: "0" }]) },
    });
    assert.deepEqual(cyc.liveExecution.results.map((r) => [r.id, r.outcome, r.reason]), [
      [a.signerPlan.id, "BROADCAST", null],
      [CASCADE_ID, "DEFERRED", "ONE_IN_FLIGHT_PER_CHAIN"],
    ]);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].to.toLowerCase(), EXECUTOR);
    // and the liquidation alone is executable, so the order above is a real choice, not a refusal of the liquidation
    const alone = await signOnce({
      src: async () => null, baseFeeWei: 1n * GWEI, estimateGas: 250_000n, actual: 0n, cascade: smallCascade, casEnv: { KEEPER_CASCADE_LIVE_PLANS: "1" },
      extraEnv: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: LIQ_TARGET, selector: "0x12345678", maxValueWei: "0" }]) },
    });
    assert.deepEqual(alone.cyc.liveExecution.results.map((r) => [r.id, r.outcome]), [[CASCADE_ID, "BROADCAST"]]);
  });

  it("reviewer (ii): Ethereum, 25 gwei base fee, a healthy arb whose worst case fits the cap is signed, never NET_BELOW_MIN (fails on 393eacc7)", async () => {
    const src = usdcArbSrc({ planBaseFeeWei: 25n * GWEI, dislocationBps: 400n });
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    const base = { src, baseFeeWei: 25n * GWEI, estimateGas: 750_000n, actual: a.signerPlan.v3.floor * 4n };
    // signer cap == plan cap (the defaults): signed; gasLimit 900k x (2 x 25 gwei + tip) stays inside 0.05 ETH
    const ok = await signOnce({ ...base, extraEnv: { KEEPER_ETH_MAX_GAS_GWEI: "60" } });
    assert.ok(ok.tx, `signed (${ok.reason})`);
    assert.equal(ok.tx.gasLimit, 900_000n);
    assert.ok(ok.tx.gasLimit * ok.tx.maxFeePerGas <= CAP, String(ok.tx.gasLimit * ok.tx.maxFeePerGas));
    assert.ok(usdcWei(decodeFlash(ok.tx.data)[6]) - ok.tx.gasLimit * (windowBase(25n * GWEI) + ok.tx.maxPriorityFeePerGas) >= brSettings().minNetProfitWei);
    // the reviewer's exact posture (signer cap 0.06 ETH above the 0.05 ETH plan cap): the plan cap would not hold, so
    // the plan is not forwarded, with a configuration reason; it is never reported as unprofitable (NET_BELOW_MIN)
    const over = await signOnce({ ...base, extraEnv: { KEEPER_ETH_MAX_GAS_GWEI: "60", KEEPER_MAX_TX_COST_ETH_1: "0.06" } });
    assert.equal(over.tx, null);
    assert.equal(over.relayed, 0);
    assert.deepEqual(over.cyc.backrunMultihop.signerGateRefused, [{ id: a.signerPlan.id, reason: "SIGNER_COST_CAP_ABOVE_PLAN_CAP" }]);
    assert.deepEqual(over.cyc.liveExecution.results, [], "it never reached the signer");
    assert.equal(JSON.stringify(over.cyc.liveExecution).includes("NET_BELOW_MIN"), false);
    // lowering the signer cap to the plan cap (or below) is the fix the reason code names
    const lowered = await signOnce({ ...base, extraEnv: { KEEPER_ETH_MAX_GAS_GWEI: "60", KEEPER_MAX_TX_COST_ETH_1: "0.046" } });
    assert.ok(lowered.tx && lowered.tx.gasLimit * lowered.tx.maxFeePerGas <= 46_000_000_000_000_000n, `signed inside the lower cap (${lowered.reason})`);
  });

  it("a gate refusal spends no shared budget and never displaces a cascade plan; live.execute refuses it as well", async () => {
    const src = bigArb();
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    const allow = { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId: 1, to: LIQ_TARGET, selector: "0x12345678", maxValueWei: "0" }]) };
    const { cyc, sent } = await signOnce({
      src: { ...src, sharedRevertBudgetWei: e18(1) }, baseFeeWei: 1n * GWEI, estimateGas: 250_000n, actual: a.signerPlan.v3.floor * 3n, cascade: smallCascade,
      casEnv: { KEEPER_CASCADE_LIVE_PLANS: "1" }, extraEnv: { ...allow, KEEPER_MAX_TX_COST_ETH_1: "0.2" },
    });
    assert.deepEqual(cyc.backrunMultihop.signerGateRefused, [{ id: a.signerPlan.id, reason: "SIGNER_COST_CAP_ABOVE_PLAN_CAP" }]);
    assert.deepEqual(cyc.overdriveRanking.forwardedIds, [CASCADE_ID]);
    assert.deepEqual(cyc.liveExecution.results.map((r) => [r.id, r.outcome]), [[CASCADE_ID, "BROADCAST"]]);
    assert.equal(sent.length, 1);
    await withLiveSession(flashExecutor(a.signerPlan.v3.floor * 3n), async ({ live, mock }) => {
      const direct = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers: {}, cascadePlans: [a.signerPlan] });
      assert.equal(direct.broadcast, 0);
      assert.equal(direct.planned, 1);
      assert.equal(direct.skipped, 1);
      assert.deepEqual(direct.results.map((r) => [r.id, r.outcome, r.reason]), [[a.signerPlan.id, "SKIPPED", "SIGNER_COST_CAP_ABOVE_PLAN_CAP"]]);
      assert.equal(mock.state.relayLog.length, 0);
    }, { baseFeeWei: 1n * GWEI, extraEnv: { KEEPER_MAX_TX_COST_ETH_1: "0.2" } });
  });
});

describe("PR #728 round 3 P1-1: KEEPER_BACKRUN_MIN_NET_PROFIT_ETH holds at the signing boundary", () => {
  const CAP = brSettings().maxTxCostCapWei;
  const daiWei = (atoms) => (atoms * DAI_ANCHOR.weiPerTokenWad) / W; // independent of the plan's own profitToWei

  it("reviewer 5A: configured 0.01 ETH, estimateGas == planned gas, KEEPER_PRIORITY_BID_BPS=9500 (fails on 393eacc7)", async () => {
    const brEnv = { KEEPER_BACKRUN_MIN_NET_PROFIT_ETH: "0.01" };
    const minNet = brSettings(brEnv).minNetProfitWei;
    const src = usdcArbSrc({ planBaseFeeWei: 2n * GWEI, reservesUsd: 1_000_000n, dislocationBps: 250n });
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings(brEnv)).accepted[0];
    assert.ok(a.netProfitWei > minNet && a.netProfitWei < 5n * minNet, `a mid-sized arb (${a.netProfitWei})`);
    const { tx, reason } = await signOnce({ src, baseFeeWei: 2n * GWEI, estimateGas: a.gasUnits, actual: a.signerPlan.v3.floor, extraEnv: { KEEPER_PRIORITY_BID_BPS: "9500" }, brEnv });
    assert.ok(tx, `still signed (${reason})`);
    const gross = usdcWei(decodeFlash(tx.data)[6]);
    const netAtJudgedBase = gross - tx.gasLimit * (windowBase(2n * GWEI) + tx.maxPriorityFeePerGas);
    assert.ok(netAtJudgedBase >= minNet, `realised net at the judged base fee ${netAtJudgedBase} < configured ${minNet}`);
    assert.ok(tx.maxPriorityFeePerGas > 0n, "and it still bids");
  });

  it("matrix on Ethereum (fixture x min net x base fee x estimateGas x bid bps x realised profit): every signed tx nets >= the configured minimum at the signer's judged base fee, and never costs more than the cap (fails on 393eacc7)", async (t) => {
    const fixtures = [
      // [label, source, configured minimum, anchor atoms -> wei]
      ["healthy 3-hop DAI arb", mixedSrc(), "0.001", daiWei],
      ["healthy 3-hop DAI arb", mixedSrc(), "0.01", daiWei],
      ["low-margin 3-hop DAI arb", mixedSrc({ auctionContext: { chainId: 1, baseFeeWei: 10n * GWEI } }, mixedPools(60_600n)), "0.001", daiWei],
      ["reviewer mid-sized 2-hop USDC arb", usdcArbSrc({ planBaseFeeWei: 2n * GWEI, reservesUsd: 1_000_000n, dislocationBps: 250n }), "0.01", usdcWei],
    ];
    let signed = 0;
    let trials = 0;
    let worst = null;
    for (const [name, src, minNetEth, toWei] of fixtures) {
      const brEnv = { KEEPER_BACKRUN_MIN_NET_PROFIT_ETH: minNetEth };
      const minNet = brSettings(brEnv).minNetProfitWei;
      const planBase = src.auctionContext.baseFeeWei;
      const out = planKeeperBackrunMultihopOverdrive(src, brSettings(brEnv));
      assert.equal(out.signerPlans.length, 1, `${name}: ${jsonBig(out.rejected)}`);
      const a = out.accepted[0];
      const floor = a.signerPlan.v3.floor;
      // the reserve is exactly the configured minimum less the signer's own 1 wei
      assert.equal(a.signerPlan.v3.profitToWei(floor), toWei(floor) - (minNet - 1n));
      assert.equal(a.signerPlan.v3.profitToWei(1n), 0n, "below the reserve: 0, which the signer refuses");
      assert.equal(a.signerPlan.expectedProfitWei, a.netProfitWei);
      for (const baseFeeWei of [planBase, (planBase * 5n) / 2n]) {
        for (const estimateGas of [250_000n, a.gasUnits, 600_000n, 1_200_000n]) {
          for (const bps of ["0", "5000", "9500"]) {
            for (const [tag, actual] of [["at the floor", floor], ["just above", floor + 1n], ["far above", floor * 5n]]) {
              const label = `${name} minNet=${minNetEth} base=${baseFeeWei} est=${estimateGas} bps=${bps} profit ${tag}`;
              trials += 1;
              const { tx, reason } = await signOnce({ src, baseFeeWei, estimateGas, actual, extraEnv: { KEEPER_PRIORITY_BID_BPS: bps, KEEPER_ETH_MAX_GAS_GWEI: "60" }, brEnv });
              if (!tx) {
                assert.match(String(reason), /NET_BELOW_MIN|TX_COST_ABOVE_CAP/, label); // refused, never signed below the minimum
                // at the planning base fee and less than the planned gas, a still-profitable plan is signed
                assert.equal(baseFeeWei === planBase && estimateGas === 250_000n, false, `${label}: refused (${reason})`);
                continue;
              }
              signed += 1;
              // a succeeding transaction realises at least its signed minProfit and burns at most its gas limit
              const net = toWei(decodeFlash(tx.data)[6]) - tx.gasLimit * (windowBase(baseFeeWei) + tx.maxPriorityFeePerGas);
              assert.ok(net >= minNet, `${label}: realised net ${net} < configured minimum ${minNet}`);
              assert.ok(tx.gasLimit * tx.maxFeePerGas <= CAP, `${label}: worst case ${tx.gasLimit * tx.maxFeePerGas} > cap ${CAP}`);
              assert.ok(tx.gasLimit * tx.maxFeePerGas <= a.signerPlan.worstCaseTxCostWei, `${label}: above the budget charge`);
              if (worst === null || net - minNet < worst.margin) worst = { margin: net - minNet, net, minNet, label, gasLimit: tx.gasLimit };
            }
          }
        }
      }
    }
    assert.equal(trials, 288);
    assert.ok(signed >= 144, `the reserve is not a refusal: ${signed} of ${trials} signed`);
    // the matrix reaches the boundary: the tightest signed tx keeps the minimum plus less than one wei per gas unit
    assert.ok(worst.margin >= 0n && worst.margin < worst.gasLimit, `tightest margin ${worst.margin} wei [${worst.label}]`);
    t.diagnostic(`min-net matrix: ${signed}/${trials} signed; worst realised net at the judged base fee ${worst.net} wei vs configured ${worst.minNet} wei (margin ${worst.margin} wei) [${worst.label}]`);
  });

  it("a healthy arb well above the minimum bids at full capacity: the reserve costs it no tip", async () => {
    const src = mixedSrc();
    const baseFeeWei = src.auctionContext.baseFeeWei;
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    const run = (brEnv) => signOnce({ src, baseFeeWei, estimateGas: 400_000n, actual: a.signerPlan.v3.floor * 5n, brEnv });
    const withReserve = await run({});
    const noReserve = await run({ KEEPER_BACKRUN_MIN_NET_PROFIT_ETH: "0.000000000000000001" }); // 1 wei: reserves nothing
    assert.ok(withReserve.tx && noReserve.tx);
    assert.equal(withReserve.tx.maxPriorityFeePerGas, noReserve.tx.maxPriorityFeePerGas, "same tip with and without the reserve");
    const tx = withReserve.tx;
    assert.ok(tx.gasLimit * tx.maxPriorityFeePerGas > CAP / 2n, "a tip above anything the old clamp (cap / 2) could pay");
    assert.ok(CAP - tx.gasLimit * tx.maxFeePerGas < tx.gasLimit, "the bid runs to the per-transaction cost cap: only the cap binds");
  });

  it("buildBackrunMultihopLivePlan: profitToWei reserves the L1 fee and the minimum net; bad reserves refuse", () => {
    const cycle = engineCycle(mixedSrc(), DAI_ANCHOR);
    const args = { cycle, executor: EXECUTOR, tokens: TOKENS, poolSteps: mixedSteps(), pools: MIXED, lenders: [MORPHO_DAI], stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n, decimals: 18 };
    const l1 = 13_000_000_000_000_000n;
    const p = buildBackrunMultihopLivePlan({ ...args, chainId: 8453, l1DataFeeWei: l1 });
    assert.equal(p.v3.profitToWei(3_000n * W), daiWei(3_000n * W) - l1);
    assert.equal(p.v3.profitToWei(30n * W), 0n, "30 DAI (0.01 ETH) < the L1 fee: 0, which the signer refuses");
    assert.equal(p.v3.profitToWei(-1n), null);
    const minNet = daiWei(30n * W); // 30 DAI, about 0.01 ETH
    const m = buildBackrunMultihopLivePlan({ ...args, chainId: 1, minNetProfitWei: minNet });
    assert.equal(m.v3.profitToWei(3_000n * W), daiWei(3_000n * W) - (minNet - 1n));
    assert.equal(m.v3.profitToWei(30n * W), 1n, "exactly the minimum: 1 wei spendable");
    assert.equal(m.v3.profitToWei(30n * W - 3_001n), 0n, "one wei short of the minimum: 0, which the signer refuses");
    assert.equal(buildBackrunMultihopLivePlan({ ...args, chainId: 8453, l1DataFeeWei: l1, minNetProfitWei: minNet }).v3.profitToWei(3_000n * W), daiWei(3_000n * W) - l1 - (minNet - 1n));
    for (const bad of [0n, -1n, 1, "1", null]) assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 1, minNetProfitWei: bad }), refusal("MIN_NET_PROFIT_INVALID"), String(bad));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 8453 }), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 8453, l1DataFeeWei: 0n }), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 1, l1DataFeeWei: -1n }), refusal("L1_DATA_FEE_INVALID"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 1, l1DataFeeWei: 1 }), refusal("L1_DATA_FEE_INVALID"));
    assert.equal(buildBackrunMultihopLivePlan({ ...args, chainId: 1 }).v3.profitToWei(3_000n * W), daiWei(3_000n * W), "default: nothing reserved beyond the signer's own 1 wei");
  });
});

describe("PR #728 F2 / round 3 P1-3: one token registry keyed by contract address, read for every decimals lookup", () => {
  const CS_USDC = S.toChecksumAddress(TOKENS.USDC.address);
  const LC_USDC = TOKENS.USDC.address;
  const DAI = TOKENS.DAI.address;
  const WBTC = TOKENS.WBTC.address;
  const pools = [
    { id: "UNIV2_DAI_USDC", kind: "v2", token0: DAI, token1: CS_USDC, feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
    {
      id: "UNIV3_USDC_WBTC", kind: "v3", token0: CS_USDC, token1: WBTC, feePpm: 100n, sqrtPriceX96: BTC_SP,
      segments: [{ sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(W / 1_200n), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(W / 300n), liquidity: BE.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }],
    },
    { id: "UNIV2_WBTC_DAI", kind: "v2", token0: WBTC, token1: DAI, feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * 61_800n * 10n ** 18n },
  ];
  const usdcLenders = [{ ...MORPHO_DAI, liquidity: { [CS_USDC]: 100_000_000n * 10n ** 6n } }];
  const src = (tokens, anchor, extra = {}) => ({
    chainId: 1, executor: EXECUTOR, tokens, stepTargetAllowlist: STEP_TARGETS, poolSteps: mixedSteps(),
    graphState: { pools }, poolAllowlist: pools.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
    anchors: [anchor], lenders: usdcLenders, maxHops: 3n, auctionContext: { chainId: 1, baseFeeWei: 10n * GWEI }, ...extra,
  });
  const plan = (tokens, anchor, extra) => planKeeperBackrunMultihopOverdrive(src(tokens, anchor, extra), brSettings());
  const REST = { [DAI]: { address: DAI, decimals: 18 }, [WBTC]: { address: WBTC, decimals: 8 } }; // the other pool tokens
  const usdcAnchor = (extra = {}) => ({ token: LC_USDC, decimals: 6, weiPerTokenWad: W / 3_000n, ...extra });
  /** Flip the case of one hex letter so the result is mixed-case with a broken EIP-55 checksum (same 20 bytes). */
  const badChecksum = (cs) => {
    for (let i = 2; i < cs.length; i += 1) {
      if (!/[a-f]/i.test(cs[i])) continue;
      const flipped = cs[i] === cs[i].toLowerCase() ? cs[i].toUpperCase() : cs[i].toLowerCase();
      const out = `${cs.slice(0, i)}${flipped}${cs.slice(i + 1)}`;
      if (!S.isValidAddress(out)) return out;
    }
    throw new Error(`no broken-checksum variant of ${cs}`);
  };

  it("reviewer 2A: an EIP-55 keyed token still cross-checks a lower-case anchor (no ~195,870 ETH hallucination)", () => {
    assert.equal(CS_USDC !== LC_USDC && CS_USDC.toLowerCase() === LC_USDC, true);
    const wrong = usdcAnchor({ decimals: 0 });
    // the reviewer's exact input: case-equivalent duplicate keys
    assert.throws(() => plan({ ...REST, [CS_USDC]: { address: CS_USDC, decimals: 6 }, [LC_USDC]: { address: LC_USDC } }, wrong), refusal("DUPLICATE_CANONICAL_ID"));
    // one EIP-55 key, lower-case anchor with wrong decimals (0 overstates 1e6x, 18 understates 1e12x)
    assert.throws(() => plan({ ...REST, [CS_USDC]: { address: CS_USDC, decimals: 6 } }, wrong), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => plan({ ...REST, [CS_USDC]: { address: CS_USDC, decimals: 6 } }, usdcAnchor({ decimals: 18 })), refusal("DECIMALS_MISMATCH"));
    // the mirror image: lower-case key, EIP-55 anchor
    assert.throws(() => plan({ ...REST, [LC_USDC]: { address: LC_USDC, decimals: 6 } }, { ...wrong, token: CS_USDC }), refusal("DECIMALS_MISMATCH"));
  });

  it("round 3 reviewer case: a SYMBOL-keyed registry cross-checks an ADDRESS-keyed anchor (fails on 393eacc7)", () => {
    // the repo's standard registry shape, with address-keyed pools and anchor
    const symbols = { USDC: { address: LC_USDC, decimals: 6 }, DAI: { address: DAI, decimals: 18 }, WBTC: { address: WBTC, decimals: 8 } };
    for (const decimals of [0, 2, 18]) {
      assert.throws(() => plan(symbols, usdcAnchor({ decimals })), refusal("DECIMALS_MISMATCH"), `anchor decimals ${decimals}`);
      assert.throws(() => plan(symbols, usdcAnchor({ decimals, token: CS_USDC })), refusal("DECIMALS_MISMATCH"), `EIP-55 anchor, decimals ${decimals}`);
      assert.throws(() => plan(new Map(Object.entries(symbols)), usdcAnchor({ decimals })), refusal("DECIMALS_MISMATCH"), `Map registry, decimals ${decimals}`);
    }
    // the same registry with the correct anchor is planned exactly, with the address taken from the registry entry
    const out = plan(symbols, usdcAnchor());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    assert.ok(out.accepted[0].netProfitWei > W / 100n && out.accepted[0].netProfitWei < e18(10), `plausible ETH net ${out.accepted[0].netProfitWei}`);
    assert.equal(decodeFlash(out.signerPlans[0].data)[2], LC_USDC);
    assert.deepEqual(decodeFlash(out.signerPlans[0].data)[4].map((s) => [s[1], s[2]]), [[LC_USDC, WBTC], [WBTC, DAI], [DAI, LC_USDC]]);
  });

  it("round 3 reviewer case end to end: the 302-atom arb behind a decimals-0 anchor is never signed (fails on 393eacc7)", async () => {
    const dust = [
      { id: "P1_USDC_DAI", kind: "v2", token0: CS_USDC, token1: DAI, feePpm: 100n, reserve0: 100_000n * 10n ** 6n, reserve1: 100_000n * 10n ** 18n },
      { id: "P2_DAI_USDC", kind: "v2", token0: DAI, token1: LC_USDC, feePpm: 100n, reserve0: 100_000n * 10n ** 18n, reserve1: 100_035n * 10n ** 6n },
    ];
    const dustSrc = (decimals) => usdcArbSrc({ extra: {
      tokens: { USDC: { address: LC_USDC, decimals: 6 }, DAI: { address: DAI, decimals: 18 } }, pools: dust,
      anchors: [{ token: LC_USDC, decimals, weiPerTokenWad: W / 2_500n }],
      lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { [CS_USDC]: 50_000_000n * 10n ** 6n }, flashKind: "MORPHO", provider: A(0xb0b) }],
    } });
    await withLiveSession(flashExecutor(302n), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: dustSrc(0), now: () => 1_000 });
      assert.match(cyc.backrunMultihop.error, /DECIMALS_MISMATCH/);
      assert.deepEqual(cyc.backrunMultihop.signerPlanIds, []);
      assert.equal(cyc.liveExecution.broadcast, 0);
      // with the true decimals the same dust is simply not an edge
      const honest = await runKeeperCycle({ config, live, backrunMultihop: dustSrc(6), now: () => 1_000 });
      assert.equal(honest.backrunMultihop.acceptedCount, 0, jsonBig(honest.backrunMultihop.rejected));
      assert.equal(honest.liveExecution.broadcast, 0);
      assert.equal(mock.state.relayLog.length, 0, "nothing reached a relay");
      assert.equal(live.statusFields().liveSigner.chains["1"].pending, null);
    });
  });

  it("two entries naming one contract refuse: DECIMALS_MISMATCH when they differ, DUPLICATE_CANONICAL_ID when equal (fails on 393eacc7)", () => {
    const dup = (first, second) => ({ ...REST, USDC: first, [LC_USDC]: second });
    // the reviewer's case: a symbol entry (6) and an address entry (0) for the same contract
    assert.throws(() => plan(dup({ address: CS_USDC, decimals: 6 }, { address: LC_USDC, decimals: 0 }), usdcAnchor({ decimals: 0 })), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => plan(dup({ address: CS_USDC, decimals: 6 }, { address: LC_USDC, decimals: 0 }), usdcAnchor()), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => plan({ ...REST, USDC: { address: LC_USDC, decimals: 6 }, "USDC.e": { address: CS_USDC, decimals: 18 } }, usdcAnchor()), refusal("DECIMALS_MISMATCH"));
    // exact duplicates are refused too (not merged): one contract, one entry
    assert.throws(() => plan(dup({ address: CS_USDC, decimals: 6 }, { address: LC_USDC, decimals: 6 }), usdcAnchor()), refusal("DUPLICATE_CANONICAL_ID"));
    assert.throws(() => plan(new Map([...Object.entries(REST), [CS_USDC, { address: CS_USDC, decimals: 6 }], [LC_USDC, { address: LC_USDC, decimals: 6 }]]), usdcAnchor()), refusal("DUPLICATE_CANONICAL_ID"));
    // an address key that names a different address, a bad address, missing decimals, a non-object registry
    assert.throws(() => plan({ ...REST, [LC_USDC]: { address: DAI, decimals: 6 } }, usdcAnchor()), refusal("TOKEN_KEY_ADDRESS_MISMATCH"));
    assert.throws(() => plan({ ...REST, USDC: { address: "0x1234", decimals: 6 } }, usdcAnchor()), refusal("TOKEN_ADDRESS_INVALID"));
    assert.throws(() => plan({ ...REST, USDC: { address: `0x${"0".repeat(40)}`, decimals: 6 } }, usdcAnchor()), refusal("TOKEN_ADDRESS_INVALID"));
    assert.throws(() => plan({ ...REST, USDC: { decimals: 6 } }, usdcAnchor()), refusal("TOKEN_ADDRESS_UNKNOWN"));
    assert.throws(() => plan({ ...REST, USDC: { address: LC_USDC } }, usdcAnchor()), refusal("DECIMALS_REQUIRED"));
    assert.throws(() => plan({ ...REST, USDC: LC_USDC }, usdcAnchor()), refusal("DECIMALS_REQUIRED"));
    assert.throws(() => plan({ ...REST, [LC_USDC]: { decimals: "6" } }, usdcAnchor()), refusal("DECIMALS_REQUIRED"));
    assert.throws(() => plan([LC_USDC], usdcAnchor()), refusal("TOKENS_INVALID"));
    // two anchors naming one contract (one by symbol, one by address) refuse as well
    assert.throws(() => plan({ ...REST, USDC: { address: LC_USDC, decimals: 6 } }, usdcAnchor(), { anchors: [usdcAnchor(), usdcAnchor({ token: "USDC" })] }), refusal("DUPLICATE_CANONICAL_ID"));
  });

  it("a token the registry does not hold refuses: decimals are never taken from the anchor alone (fails on 393eacc7)", () => {
    // the anchor's own contract is missing: a context fault
    assert.throws(() => plan({}, usdcAnchor()), refusal("TOKEN_ADDRESS_UNKNOWN"));
    assert.throws(() => plan(REST, usdcAnchor()), refusal("TOKEN_ADDRESS_UNKNOWN"));
    assert.throws(() => plan(undefined, usdcAnchor()), refusal("TOKEN_ADDRESS_UNKNOWN"));
    assert.throws(() => plan(REST, usdcAnchor({ token: "USDC" })), refusal("TOKEN_ADDRESS_UNKNOWN"));
    // a leg token is missing: that candidate is rejected, nothing is forwarded
    const noWbtc = plan({ [DAI]: { address: DAI, decimals: 18 }, [LC_USDC]: { address: LC_USDC, decimals: 6 } }, usdcAnchor());
    assert.deepEqual(noWbtc.signerPlans, []);
    assert.equal(noWbtc.accepted.length, 0);
    assert.ok(noWbtc.rejected.length >= 1 && noWbtc.rejected.every((r) => r.reason === "TOKEN_ADDRESS_UNKNOWN"), jsonBig(noWbtc.rejected));
  });

  it("an invalid mixed-case checksum is refused before it is lower-cased (fails on 393eacc7)", () => {
    const BAD = badChecksum(CS_USDC);
    assert.equal(BAD.toLowerCase(), LC_USDC);
    assert.equal(S.isValidAddress(BAD), false);
    const tokens = { ...REST, [LC_USDC]: { address: LC_USDC, decimals: 6 } };
    assert.throws(() => plan(tokens, usdcAnchor({ token: BAD })), refusal("ADDRESS_INVALID"), "anchor");
    assert.throws(() => plan({ ...REST, [BAD]: { decimals: 6 } }, usdcAnchor()), refusal("ADDRESS_INVALID"), "registry key");
    assert.throws(() => plan({ ...REST, USDC: { address: BAD, decimals: 6 } }, usdcAnchor()), refusal("TOKEN_ADDRESS_INVALID"), "registry address");
    assert.throws(() => plan(tokens, usdcAnchor(), { graphState: { pools: [{ ...pools[0], token1: BAD }, pools[1], pools[2]] } }), refusal("ADDRESS_INVALID"), "pool token");
    assert.throws(() => plan(tokens, usdcAnchor(), { lenders: [{ ...MORPHO_DAI, liquidity: { [BAD]: 100_000_000n * 10n ** 6n } }] }), refusal("ADDRESS_INVALID"), "lender liquidity key");
    assert.throws(() => plan(tokens, usdcAnchor(), { poolSteps: { ...mixedSteps(), [badChecksum(S.toChecksumAddress(A(0xabcdef)))]: { kind: "curveExchange", pool: CURVE_POOL } } }), refusal("ADDRESS_INVALID"), "poolSteps key");
    // the addresses that are encoded into the call are held to the same rule
    const cyc = BE.findBestMultiHopFlashArb({
      pools, poolAllowlist: pools.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"], anchors: [{ token: LC_USDC, weiPerTokenWad: (W / 3_000n) * 10n ** 12n }],
      lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { [LC_USDC]: 100_000_000n * 10n ** 6n } }], maxHops: 3,
    }).best;
    const args = { cycle: cyc, chainId: 1, executor: EXECUTOR, tokens, poolSteps: mixedSteps(), pools, lenders: usdcLenders, stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n, decimals: 6 };
    const badAddr = badChecksum(S.toChecksumAddress(A(0xabcdef)));
    assert.equal(buildBackrunMultihopLivePlan(args).loanToken, LC_USDC);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, executor: badAddr }), refusal("EXECUTOR_INVALID"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, lenders: [{ ...usdcLenders[0], provider: badAddr }] }), refusal("LENDER_PROVIDER_INVALID"));
    const CS_ROUTER = S.toChecksumAddress(A(0xabc123));
    const oneRouter = Object.fromEntries(Object.keys(mixedSteps()).map((id) => [id, { kind: "uniV3ExactInputSingle", router: CS_ROUTER, fee: 100 }]));
    assert.equal(buildBackrunMultihopLivePlan({ ...args, poolSteps: oneRouter, stepTargetAllowlist: [CS_ROUTER.toLowerCase()] }).loanToken, LC_USDC);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, poolSteps: oneRouter, stepTargetAllowlist: [badChecksum(CS_ROUTER), ROUTER_V3] }), refusal("STEP_TARGET_NOT_ALLOWLISTED"), "a bad allowlist entry allowlists nothing");
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, poolSteps: oneRouter, stepTargetAllowlist: [badChecksum(CS_ROUTER)] }), refusal("STEP_TARGET_ALLOWLIST_REQUIRED"));
    const badRouter = Object.fromEntries(Object.keys(oneRouter).map((id) => [id, { ...oneRouter[id], router: badChecksum(CS_ROUTER) }]));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, poolSteps: badRouter, stepTargetAllowlist: [CS_ROUTER] }), refusal("STEP_TARGET_NOT_ALLOWLISTED"), "a bad step target is never encoded");
    // all-lower-case, all-upper-case and a valid checksum are one token
    for (const token of [LC_USDC, CS_USDC, `0x${LC_USDC.slice(2).toUpperCase()}`]) assert.equal(plan(tokens, usdcAnchor({ token })).signerPlans.length, 1, token);
  });

  it("the correct 6-decimal anchor with EIP-55 keyed tokens is still planned exactly (not refused)", () => {
    const out = plan({ ...REST, [CS_USDC]: { address: CS_USDC, decimals: 6 } }, usdcAnchor());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    assert.ok(out.accepted[0].netProfitWei > W / 100n && out.accepted[0].netProfitWei < e18(10), `plausible ETH net ${out.accepted[0].netProfitWei}`);
    assert.equal(out.signerPlans[0].v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n - RESERVE, "3,000 USDC -> ~1 ETH");
    assert.equal(decodeFlash(out.signerPlans[0].data)[2], LC_USDC);
  });

  it("reviewer 2B: buildBackrunMultihopLivePlan (lower-case cycle.anchor, EIP-55 or symbol registry) refuses wrong decimals", () => {
    const cycle = BE.findBestMultiHopFlashArb({
      pools, poolAllowlist: pools.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"],
      anchors: [{ token: CS_USDC, weiPerTokenWad: (W / 3_000n) * 10n ** 12n }],
      lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { [LC_USDC]: 100_000_000n * 10n ** 6n } }], maxHops: 3,
    }).best;
    assert.equal(cycle.anchor, LC_USDC, "the engine lower-cases the anchor");
    const args = { cycle, chainId: 1, executor: EXECUTOR, poolSteps: mixedSteps(), pools, lenders: usdcLenders, stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n };
    const tokens = { ...REST, [CS_USDC]: { address: CS_USDC, decimals: 6 } };
    const symbols = { USDC: { address: CS_USDC, decimals: 6 }, DAI: { address: DAI, decimals: 18 }, WBTC: { address: WBTC, decimals: 8 } };
    for (const reg of [tokens, new Map(Object.entries(tokens)), symbols, new Map(Object.entries(symbols))]) {
      assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: reg, decimals: 18 }), refusal("DECIMALS_MISMATCH"));
      assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: reg, decimals: 0 }), refusal("DECIMALS_MISMATCH"));
      assert.equal(buildBackrunMultihopLivePlan({ ...args, tokens: reg, decimals: 6 }).v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n);
    }
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: { ...tokens, [LC_USDC]: { address: LC_USDC, decimals: 18 } }, decimals: 18 }), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: { ...tokens, [LC_USDC]: { address: LC_USDC, decimals: 6 } }, decimals: 6 }), refusal("DUPLICATE_CANONICAL_ID"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: REST, decimals: 6 }), refusal("TOKEN_ADDRESS_UNKNOWN"));
    // the profit token is resolved through the same registry, by symbol or by address
    assert.equal(buildBackrunMultihopLivePlan({ ...args, tokens: symbols, decimals: 6, profitToken: "USDC" }).profitToken, LC_USDC);
    assert.equal(buildBackrunMultihopLivePlan({ ...args, tokens: symbols, decimals: 6, profitToken: CS_USDC }).profitToken, LC_USDC);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: symbols, decimals: 6, profitToken: "DAI" }), refusal("PROFIT_TOKEN_NOT_LOAN_TOKEN"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: symbols, decimals: 6, profitToken: "NOPE" }), refusal("TOKEN_ADDRESS_UNKNOWN"));
  });
});

describe("PR #728 F3 / round 3 P2-1: the shared revert budget binds live planners only; a malformed one refuses; a throwing source never starves the cascade", () => {
  const E6 = 1_000_000n;
  const E8 = 100_000_000n;
  const aave = {
    debt: { decimals: 6n, priceBase: E8, userDebt: 2_000_000n * E6 },
    collateral: { decimals: 18n, priceBase: 3_000n * E8, userBalance: 700n * W, liquidationBonusBps: 10_500n, protocolFeeBps: 1_000n },
    healthFactorE18: 980_000_000_000_000_000n,
    lenders: [{ id: "AAVE_V3", capacity: 10_000_000n * E6 }],
    pools: [{ kind: "V2", id: "uni-v2-deep", reserveIn: 20_000n * W, reserveOut: 60_000_000n * E6, feeBps: 30n }],
    debtUnitsPerEth: 3_000n * E6, gasUnits: 1_200_000n, gasPriceWei: 20n * GWEI, minNetProfitDebt: 100n * E6, grid: 8n, splitChunks: 8n,
  };
  const cascadeSrc = (extra = {}) => ({ candidates: { aaveV3: [{ id: "whale", input: aave, livePlan: { chainId: 1, kind: "EOA", to: A(0x22), data: "0xdeadbeef00", value: 0n } }] }, baseFeeWei: 10n * GWEI, pricedAtBlock: PRICED_AT, pricedAtBlockHash: PRICED_AT_HASH, ...extra });
  const CASCADE_ID = "cascade:aaveV3:whale";
  /** One cycle into a recording fake live session; cascade live-forwarding, backrun live-forwarding per `backrunLive`. */
  const cycle = async (backrunMultihop, { backrunLive = "1", cascade = cascadeSrc() } = {}) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-f3-"));
    try {
      const config = mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: backrunLive });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: x.cascadePlans?.length ?? 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, cascade, ...(backrunMultihop === undefined ? {} : { backrunMultihop }), now: () => 1_000 });
      return { out, forwarded: (seen?.cascadePlans ?? []).map((p) => p.id) };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };
  const throwing = async () => { throw new Error("mempool hint websocket disconnected"); };

  it("reviewer 3A: an exhausted budget (0n) forwards nothing, cascade included", async () => {
    for (const src of [
      mixedSrc({ sharedRevertBudgetWei: 0n, auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: 0n }) }),
      mixedSrc({ sharedRevertBudgetWei: 0n }),
      mixedSrc({ auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: 0n }) }),
      mixedSrc({ sharedRevertBudgetWei: 0n, dirtyPools: [] }), // the backrun planner has nothing at all
    ]) {
      const { out, forwarded } = await cycle(src);
      assert.deepEqual(forwarded, [], "nothing reaches live.execute");
      assert.deepEqual(out.overdriveRanking.forwardedIds, []);
      assert.deepEqual(out.overdriveRanking.dropped, [{ id: CASCADE_ID, reason: "REVERT_BUDGET_EXHAUSTED" }]);
      assert.deepEqual(out.backrunMultihop.signerPlanIds, []);
    }
  });

  it("a budget that fits only the cascade plan forwards exactly it, even when the backrun planner forwards nothing", async () => {
    const open = await cycle(undefined);
    assert.deepEqual(open.forwarded, [CASCADE_ID], "no backrun source: the cascade is unchanged");
    const cWorst = BigInt(open.out.cascadeOverdrive.entries[0].worstCaseTxCostWei);
    const fits = await cycle(mixedSrc({ sharedRevertBudgetWei: cWorst, dirtyPools: [] }));
    assert.deepEqual(fits.forwarded, [CASCADE_ID]);
    const short = await cycle(mixedSrc({ sharedRevertBudgetWei: cWorst - 1n, dirtyPools: [] }));
    assert.deepEqual(short.forwarded, []);
    assert.deepEqual(short.out.overdriveRanking.dropped, [{ id: CASCADE_ID, reason: "REVERT_BUDGET_EXHAUSTED" }]);
    // a generous budget forwards both planners' plans; a source with no budget is not limited
    const both = await cycle(mixedSrc({ sharedRevertBudgetWei: e18(1) }));
    assert.equal(both.forwarded.length, 2);
    assert.equal((await cycle(mixedSrc())).forwarded.length, 2);
    assert.deepEqual((await cycle(async () => null)).forwarded, [CASCADE_ID], "a source with nothing this cycle supplies no budget");
  });

  it("reviewer 3B: -1n, 0 (number), \"0\", NaN, null refuse (REVERT_BUDGET_INVALID) and fail closed", async () => {
    for (const bad of [-1n, 0, "0", Number.NaN, null, 1.5, {}]) {
      const label = `sharedRevertBudgetWei=${String(bad)}`;
      assert.throws(() => KR.sharedRevertBudgetOf({ sharedRevertBudgetWei: bad }), refusal("REVERT_BUDGET_INVALID"), label);
      assert.throws(() => planKeeperBackrunMultihopOverdrive(mixedSrc({ sharedRevertBudgetWei: bad }), brSettings()), refusal("REVERT_BUDGET_INVALID"), label);
      assert.throws(() => rankKeeperOverdrivePlans({ candidates: [], revertBudgetRemainingWei: bad === null ? "x" : bad }), refusal("REVERT_BUDGET_INVALID"), label);
      const { out, forwarded } = await cycle(mixedSrc({ sharedRevertBudgetWei: bad }));
      assert.deepEqual(forwarded, [], `${label}: nothing forwarded`);
      assert.match(out.backrunMultihop.error, /REVERT_BUDGET_INVALID/, label);
      assert.deepEqual(out.overdriveRanking.dropped, [{ id: CASCADE_ID, reason: "REVERT_BUDGET_EXHAUSTED" }], label);
    }
    // the auction-context budget refuses the same way and also binds the cascade
    const viaCtx = await cycle(mixedSrc({ auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: -1n }) }));
    assert.deepEqual(viaCtx.forwarded, []);
    assert.match(viaCtx.out.backrunMultihop.error, /REVERT_BUDGET_INVALID/);
    // a source that answers with something that is not a source at all fails closed too
    const garbage = await cycle(async () => "0");
    assert.deepEqual(garbage.forwarded, []);
    assert.match(garbage.out.backrunMultihop.error, /INPUT_INVALID/);
    // a valid budget is read before planning: a later planner refusal still binds the cascade under it
    const refused = await cycle(mixedSrc({ sharedRevertBudgetWei: 0n, auctionContext: auction({ chainId: 10 }) }));
    assert.match(refused.out.backrunMultihop.error, /CHAIN_ID_MISMATCH/);
    assert.deepEqual(refused.forwarded, []);
    assert.equal(KR.sharedRevertBudgetOf({}), null);
    assert.equal(KR.sharedRevertBudgetOf({ sharedRevertBudgetWei: 5n, auctionContext: { revertBudgetRemainingWei: 3n } }), 3n, "the tighter one");
    assert.throws(() => KR.sharedRevertBudgetOf("0"), refusal("INPUT_INVALID"));
  });

  it("round 3 reviewer case: a SHADOW-ONLY backrun source that throws never touches the live cascade (fails on 393eacc7)", async () => {
    const { out, forwarded } = await cycle(throwing, { backrunLive: "0", cascade: cascadeSrc({ revertBudgetRemainingWei: W }) });
    assert.equal(out.backrunMultihop.error.includes("mempool hint websocket disconnected"), true, "the outage is still reported");
    assert.deepEqual(out.cascadeOverdrive.signerPlanIds, [CASCADE_ID]);
    assert.deepEqual(forwarded, [CASCADE_ID], "the live liquidation is forwarded");
    assert.equal("overdriveRanking" in out, false, "exactly the path with no backrun source at all");
  });

  it("a shadow-only planner can never affect live execution: no budget of its source binds the cascade (fails on 393eacc7)", async () => {
    for (const src of [
      mixedSrc({ sharedRevertBudgetWei: 0n }), // a valid, exhausted budget
      mixedSrc({ sharedRevertBudgetWei: -1n }), // a malformed one: reported, not applied
      mixedSrc({ auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: 0n }) }),
      mixedSrc({ auctionContext: auction({ chainId: 10 }) }), // a planner refusal
      async () => "0",
      async () => null,
      mixedSrc(),
    ]) {
      const { out, forwarded } = await cycle(src, { backrunLive: "0" });
      assert.deepEqual(forwarded, [CASCADE_ID]);
      assert.equal("overdriveRanking" in out, false);
      if (out.backrunMultihop) assert.deepEqual(out.backrunMultihop.signerGateRefused, []);
    }
    const shadow = await cycle(mixedSrc({ sharedRevertBudgetWei: -1n }), { backrunLive: "0" });
    assert.match(shadow.out.backrunMultihop.error, /REVERT_BUDGET_INVALID/, "the malformed budget is still reported");
    // the shadow planner still plans and reports
    const ok = await cycle(mixedSrc(), { backrunLive: "0" });
    assert.equal(ok.out.backrunMultihop.liveForwarding, false);
    assert.equal(ok.out.backrunMultihop.acceptedCount, 1);
  });

  it("both live, the backrun source THROWS before supplying a budget: the cascade proceeds under its own budget; no backrun plan is forwarded (fails on 393eacc7)", async () => {
    const open = await cycle(throwing);
    assert.deepEqual(open.forwarded, [CASCADE_ID]);
    assert.deepEqual(open.out.backrunMultihop.signerPlanIds, []);
    assert.match(open.out.backrunMultihop.error, /PLANNER_ERROR/);
    assert.equal("overdriveRanking" in open.out, false);
    // the cascade's own revertBudgetRemainingWei still binds it (inside the cascade planner: the bid shrinks to fit it,
    // and with no budget left nothing is forwarded), exactly as with no backrun source at all
    const cWorst = BigInt(open.out.cascadeOverdrive.entries[0].worstCaseTxCostWei);
    for (const budget of [cWorst, cWorst - 1n, cWorst / 2n, 0n]) {
      const own = await cycle(throwing, { cascade: cascadeSrc({ revertBudgetRemainingWei: budget }) });
      const alone = await cycle(undefined, { cascade: cascadeSrc({ revertBudgetRemainingWei: budget }) });
      assert.deepEqual(own.forwarded, alone.forwarded, `budget ${budget}`);
      assert.deepEqual(own.out.cascadeOverdrive.entries, alone.out.cascadeOverdrive.entries, `budget ${budget}`);
      if (own.forwarded.length) assert.ok(BigInt(own.out.cascadeOverdrive.entries[0].worstCaseTxCostWei) <= budget, `budget ${budget}`);
    }
    assert.deepEqual((await cycle(throwing, { cascade: cascadeSrc({ revertBudgetRemainingWei: 0n }) })).forwarded, [], "its own budget is exhausted: not forwarded");
    // a synchronous throw and a rejected promise are the same case
    assert.deepEqual((await cycle(() => { throw new Error("boom"); })).forwarded, [CASCADE_ID]);
    assert.deepEqual((await cycle(() => Promise.reject(new Error("boom")))).forwarded, [CASCADE_ID]);
  });

  it("the planner spends the tighter of both budgets itself; equal ids tie-break to 0 (stable order)", () => {
    const open = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings()).accepted[0];
    const tight = planKeeperBackrunMultihopOverdrive(mixedSrc({ sharedRevertBudgetWei: open.worstCaseTxCostWei - 1n, auctionContext: auction({ targetBlock: undefined, revertBudgetRemainingWei: e18(1) }) }), brSettings());
    assert.deepEqual(tight.rejected.map((r) => r.reason), ["REVERT_BUDGET_EXHAUSTED"]);
    const twin = (tag) => ({ plan: { id: "same", tag }, netProfitWei: 5n, gasUnits: 10n, worstCaseTxCostWei: 1n });
    assert.deepEqual(rankKeeperOverdrivePlans({ candidates: [twin("a"), twin("b")] }).plans.map((p) => p.tag), ["a", "b"]);
    assert.deepEqual(rankKeeperOverdrivePlans({ candidates: [twin("b"), twin("a")] }).plans.map((p) => p.tag), ["b", "a"]);
  });
});
