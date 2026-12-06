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
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "./live_harness.mjs";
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
const whaleSrc = (extra = {}) => ({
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
  chainId: 1, executor: EXECUTOR, tokens: TOKENS, stepTargetAllowlist: STEP_TARGETS, poolSteps: mixedSteps(),
  graphState: { pools }, poolAllowlist: pools.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
  anchors: [DAI_ANCHOR], lenders: [MORPHO_DAI], maxHops: 3n,
  auctionContext: auction({ targetBlock: undefined }),
  ...extra,
});

const brSettings = (env = {}) => keeperBackrunMultihopSettings(env);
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
    const env = armedEnv("KEEPER", { chainId, keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), ...noKeepers, ...extraEnv } });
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
    // exact decimals-aware floor conversion: 3,000 DAI -> 1 ETH (floor)
    assert.equal(a.signerPlan.v3.profitToWei(3_000n * W), (3_000n * W * (W / 3_000n)) / W);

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
    assert.equal(a.signerPlan.v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n, "3,000 USDC -> ~1 ETH");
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

  it("Base: the on-chain minProfit floor covers L1 + L2 worst + min net; slippage inside the haircut is refused (0 broadcasts)", async () => {
    const l1 = 13_000_000_000_000_000n;
    const src = baseSrc(l1);
    const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    const haircutMin = engineCycle(src, DAI_ANCHOR).minProfit;
    const need = l1 + a.bid.l2WorstCaseWei + brSettings().minNetProfitWei;
    assert.ok(a.signerPlan.v3.floor > haircutMin, "the fee floor binds above the 10 % haircut here");
    assert.equal(a.signerPlan.v3.floor, (need * 10n ** 18n + DAI_ANCHOR.weiPerTokenWad - 1n) / DAI_ANCHOR.weiPerTokenWad, "ceil(wei -> DAI atoms)");
    // profitToWei is net of the L1 fee: at minProfit the signer may spend at most the L2 worst case + the min net
    assert.ok(a.signerPlan.v3.profitToWei(a.signerPlan.v3.floor) >= need - l1, "even at minProfit the tx nets >= minNetProfitWei");
    assert.ok(a.signerPlan.v3.profitToWei(a.signerPlan.v3.floor) < need - l1 + DAI_ANCHOR.weiPerTokenWad, "and never counts the L1 fee as spendable");
    assert.equal(decodeFlash(a.signerPlan.data)[6], a.signerPlan.v3.floor);
    // realised profit slipped to the engine's haircut minimum: above the haircut, below the fee floor -> refused
    await withLiveSession(flashExecutor(haircutMin), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
      assert.equal(cyc.liveExecution.broadcast, 0, jsonBig(cyc.liveExecution.results));
      assert.match(cyc.liveExecution.results[0].reason, /PROBED_PROFIT_BELOW_FLOOR/);
      assert.equal(mock.state.relayLog.length, 0);
    }, { chainId: 8453, baseFeeWei: BASE_FEE });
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
    const CURVE_ID = "0x1111111111111111111111111111111111111AbC";
    const FLUID_ID = "0x2222222222222222222222222222222222222dEf";
    const UNI_ID = "0x3333333333333333333333333333333333333aBc";
    const pools = [
      { id: UNI_ID, kind: "v2", token0: CS_WETH, token1: CS_USDC, feePpm: 3_000n, reserve0: e18(10_000), reserve1: e18(30_000_000) },
      { id: CURVE_ID, kind: "curve", token0: CS_USDC, token1: CS_DAI, feePpm: 100n, amp: 200n, balances: [e18(50_000_000), e18(50_000_000)] },
      { id: FLUID_ID, kind: "fluid", token0: CS_DAI, token1: CS_WETH, feePpm: 500n, imaginaryReserve0: e18(24_000_000), imaginaryReserve1: e18(8_276), realReserve0: e18(12_000_000), realReserve1: e18(4_138) },
    ];
    const src = {
      chainId: 1, executor: EXECUTOR, tokens: {}, stepTargetAllowlist: STEP_TARGETS,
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
    baseFeeWei: 10n * GWEI, ...extra,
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
// PR #728 review round 2 (head 9c554fea): F1 signer boundary, F2 token-map canonicalisation, F3 shared revert budget.
// Every test below fails on 9c554fea.
// =====================================================================================================================

describe("PR #728 F1 (P0): what the signer consumes is net of the L1 data fee and bounded by the cost cap", () => {
  const BASE_FEE = 10_000_000n; // 0.01 gwei
  const CAP = brSettings().maxTxCostCapWei;
  const daiWei = (atoms) => (atoms * DAI_ANCHOR.weiPerTokenWad) / W; // independent of the plan's own profitToWei
  // the harness runs relays mode with KEEPER_BUNDLE_BLOCKS=2: the signer judges profit at this base-fee bound
  const windowBase = (b) => [0, 1].reduce((x) => (x * 1_125n + 999n) / 1_000n, b);
  const rollupSrc = (l1, wbtcDai, extra = {}) => mixedSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, targetBlock: undefined, baseFeeWei: BASE_FEE, l1DataFeeWei: l1 }), ...extra }, mixedPools(wbtcDai));

  /** One armed cycle through the real openKeeperLive -> evm_live_signer.executeOne; the signed tx or null. */
  const signOnce = async ({ src, chainId, baseFeeWei, estimateGas, actual, extraEnv = {}, brEnv = {} }) => {
    let res = null;
    await withLiveSession(flashExecutor(actual), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1", ...brEnv });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
      const raw = mock.bundleTxs()[0];
      assert.equal(cyc.liveExecution.broadcast, raw ? 1 : 0);
      res = { tx: raw ? S.parseSignedEip1559(raw).tx : null, reason: cyc.liveExecution.results[0]?.reason ?? null };
    }, { chainId, baseFeeWei, estimateGas, extraEnv });
    return res;
  };

  /** Exact accounting of one signed tx: a succeeding tx realises at least its signed minProfit (it reverts below). */
  const account = ({ tx, l1, baseFeeWei }) => {
    const gross = daiWei(decodeFlash(tx.data)[6]);
    return {
      netAtWindowBase: gross - tx.gasLimit * (windowBase(baseFeeWei) + tx.maxPriorityFeePerGas) - l1,
      netAtCurrentBase: gross - tx.gasLimit * (baseFeeWei + tx.maxPriorityFeePerGas) - l1, // the reviewer's realizedNetWei
      totalWorstWei: tx.gasLimit * tx.maxFeePerGas + l1,
    };
  };

  it("reviewer 1A-i / 1A-ii (Base, L1 fee 0.013 ETH, actual == v3.floor): no net-losing broadcast", async () => {
    const l1 = 13_000_000_000_000_000n;
    const src = rollupSrc(l1, 60_600n);
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    for (const [label, estimateGas, extraEnv] of [
      ["1A-i default KEEPER_PRIORITY_BID_BPS=5000, estimateGas 600k", 600_000n, {}],
      ["1A-ii KEEPER_PRIORITY_BID_BPS=9000, estimateGas 250k", 250_000n, { KEEPER_PRIORITY_BID_BPS: "9000" }],
    ]) {
      const { tx, reason } = await signOnce({ src, chainId: 8453, baseFeeWei: BASE_FEE, estimateGas, actual: a.signerPlan.v3.floor, extraEnv });
      assert.ok(tx, `${label}: a still-profitable plan is signed, not refused (${reason})`);
      const acc = account({ tx, l1, baseFeeWei: BASE_FEE });
      assert.ok(acc.netAtCurrentBase > 0n, `${label}: realizedNetWei ${acc.netAtCurrentBase}`);
      assert.ok(acc.netAtWindowBase > 0n, `${label}: net at the window base fee ${acc.netAtWindowBase}`);
      assert.ok(acc.totalWorstWei <= CAP, `${label}: ${acc.totalWorstWei}`);
    }
  });

  it("reviewer 1B (Base, L1 fee 0.045 ETH, signer cap 0.05 ETH): L2 worst case + L1 fee stays inside the 0.05 ETH cap", async () => {
    const l1 = 45_000_000_000_000_000n;
    const src = rollupSrc(l1, 61_800n);
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    assert.equal(a.signerPlan.expectedProfitWei, (CAP - l1) / 2n, "profit clamp = (cap - L1 fee) / 2");
    assert.ok(a.netProfitWei > a.signerPlan.expectedProfitWei, "the exact net is larger; only the signer's spend is clamped");
    const { tx, reason } = await signOnce({ src, chainId: 8453, baseFeeWei: BASE_FEE, estimateGas: 400_000n, actual: a.signerPlan.v3.floor * 2n, extraEnv: { KEEPER_MAX_TX_COST_ETH_8453: "0.05" } });
    assert.ok(tx, `the plan is still signed (${reason})`);
    const acc = account({ tx, l1, baseFeeWei: BASE_FEE });
    assert.ok(acc.totalWorstWei <= CAP, `totalWorstWei ${acc.totalWorstWei} > cap ${CAP}`);
    assert.ok(acc.totalWorstWei <= a.signerPlan.worstCaseTxCostWei, "and inside the worst case charged to the revert budget");
    assert.ok(acc.netAtWindowBase > 0n);
  });

  it("rollup matrix (estimateGas x KEEPER_PRIORITY_BID_BPS x realised profit x signer cap): never net-negative, never above the cap", async () => {
    let signed = 0;
    for (const [l1, wbtcDai, signerCap] of [
      [13_000_000_000_000_000n, 60_600n, null], // default 0.01 ETH Base cap: clamp lifted (0.01 + 0.013 <= 0.05)
      [100_000_000_000_000n, 61_800n, null], // realistic L1 fee, large net
      [100_000_000_000_000n, 61_800n, "0.2"], // a signer cap far above the plan cap: clamp stays
      [45_000_000_000_000_000n, 61_800n, "0.05"], // signer cap + L1 fee > cap: clamp stays
    ]) {
      const src = rollupSrc(l1, wbtcDai);
      const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
      assert.ok(a.signerPlan.worstCaseTxCostWei <= CAP);
      for (const estimateGas of [250_000n, 600_000n, 1_200_000n]) {
        for (const bps of ["0", "5000", "9500"]) {
          for (const actual of [a.signerPlan.v3.floor, a.signerPlan.v3.floor * 2n]) {
            const label = `l1=${l1} cap=${signerCap} est=${estimateGas} bps=${bps} actual=${actual}`;
            const extraEnv = { KEEPER_PRIORITY_BID_BPS: bps, ...(signerCap ? { KEEPER_MAX_TX_COST_ETH_8453: signerCap } : {}) };
            const { tx, reason } = await signOnce({ src, chainId: 8453, baseFeeWei: BASE_FEE, estimateGas, actual, extraEnv });
            if (!tx) {
              assert.match(String(reason), /NET_BELOW_MIN|TX_COST_ABOVE_CAP/, label); // refused, never signed at a loss
              continue;
            }
            signed += 1;
            const acc = account({ tx, l1, baseFeeWei: BASE_FEE });
            assert.ok(acc.netAtWindowBase > 0n, `${label}: net ${acc.netAtWindowBase}`);
            assert.ok(acc.totalWorstWei <= CAP, `${label}: worst ${acc.totalWorstWei}`);
            assert.ok(acc.totalWorstWei <= a.signerPlan.worstCaseTxCostWei, `${label}: above the budget charge`);
          }
        }
      }
    }
    assert.equal(signed, 72, "the bound is not a refusal: every still-profitable rollup case is signed");
  });

  it("L1 chain (Ethereum): the same escalation path cannot go net-negative or above the plan cap; a healthy arb is signed", async () => {
    const src = mixedSrc();
    const baseFeeWei = src.auctionContext.baseFeeWei;
    const signedBy = [];
    for (const [brEnv, signerCap] of [
      [{}, null], // defaults: plan cap 0.05 == signer cap 0.05, clamp lifted
      [{ KEEPER_BACKRUN_MAX_TX_COST_ETH: "0.01" }, null], // plan cap below the signer's 0.05 ETH: clamp stays
      [{}, "0.2"], // signer cap raised above the plan cap: clamp stays
    ]) {
      const cap = brSettings(brEnv).maxTxCostCapWei;
      let signed = 0;
      const a = planKeeperBackrunMultihopOverdrive(src, brSettings(brEnv)).accepted[0];
      assert.equal(a.signerPlan.v3.profitToWei(3_000n * W), daiWei(3_000n * W), "no L1 fee on Ethereum: profitToWei is the exact gross");
      for (const estimateGas of [250_000n, 600_000n, 1_200_000n]) {
        for (const bps of ["0", "5000", "9500"]) {
          for (const actual of [a.signerPlan.v3.floor, a.signerPlan.v3.floor * 2n]) {
            const label = `brEnv=${jsonBig(brEnv)} cap=${signerCap} est=${estimateGas} bps=${bps} actual=${actual}`;
            const extraEnv = { KEEPER_PRIORITY_BID_BPS: bps, ...(signerCap ? { KEEPER_MAX_TX_COST_ETH_1: signerCap } : {}) };
            const { tx, reason } = await signOnce({ src, chainId: 1, baseFeeWei, estimateGas, actual, extraEnv, brEnv });
            if (!tx) {
              assert.match(String(reason), /NET_BELOW_MIN|TX_COST_ABOVE_CAP/, label);
              continue;
            }
            signed += 1;
            const acc = account({ tx, l1: 0n, baseFeeWei });
            assert.ok(acc.netAtWindowBase > 0n, `${label}: net ${acc.netAtWindowBase}`);
            assert.ok(acc.totalWorstWei <= cap, `${label}: worst ${acc.totalWorstWei} > plan cap ${cap}`);
            assert.ok(acc.totalWorstWei <= a.signerPlan.worstCaseTxCostWei, label);
          }
        }
      }
      signedBy.push(signed);
    }
    assert.equal(signedBy[0], 18, "default posture: every healthy L1-chain case is signed");
    assert.ok(signedBy[1] >= 6 && signedBy[2] >= 6, `a tighter plan cap shrinks the bid, it does not refuse everything (${signedBy})`);
    // the default posture lifts the clamp (signer cap 0.05 == plan cap, no L1 fee): the healthy arb is signed with a tip
    // above anything the clamped profit (cap / 2) could pay, i.e. the bound costs no bid capacity here
    const a = planKeeperBackrunMultihopOverdrive(src, brSettings()).accepted[0];
    const { tx } = await signOnce({ src, chainId: 1, baseFeeWei, estimateGas: 400_000n, actual: a.signerPlan.v3.floor * 2n });
    assert.ok(tx && tx.gasLimit * tx.maxPriorityFeePerGas > CAP / 2n, "default posture: full bid capacity");
  });

  it("the profit clamp is planner-owned: lifted only for the planner's own plan when the armed cap + L1 fee fits", () => {
    const a = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings()).accepted[0];
    const plan = a.signerPlan;
    assert.equal(plan.expectedProfitWei, CAP / 2n);
    assert.equal(a.signerProfitCapWei, CAP / 2n);
    assert.equal(plan.worstCaseTxCostWei, CAP);
    assert.equal(KR.backrunSignerBoundOf(plan).netProfitWei, a.netProfitWei);
    assert.equal(Object.isFrozen(KR.backrunSignerBoundOf(plan)), true);
    assert.equal(KR.liftBackrunSignerProfitClamp(plan, CAP).expectedProfitWei, a.netProfitWei, "signer cap == plan cap, no L1 fee");
    for (const bad of [CAP + 1n, 0n, -1n, undefined, null, Number(CAP), String(CAP)]) {
      assert.equal(KR.liftBackrunSignerProfitClamp(plan, bad), plan, `not lifted for ${String(bad)}`);
    }
    // a copy, or a foreign plan that claims a bound, is never lifted (the bound lives in a private WeakMap)
    const forged = { ...plan, signerBound: { netProfitWei: e18(1_000), l2AllowanceWei: e18(1_000) } };
    assert.equal(KR.backrunSignerBoundOf(forged), null);
    assert.equal(KR.liftBackrunSignerProfitClamp(forged, 1n), forged);
    assert.equal(KR.liftBackrunSignerProfitClamp({ id: "cascade:x", expectedProfitWei: 1n }, 1n).expectedProfitWei, 1n);
    // with an L1 fee the allowance shrinks: signer cap 0.01 fits 0.05 - 0.013, 0.04 does not
    const r = planKeeperBackrunMultihopOverdrive(rollupSrc(13_000_000_000_000_000n, 61_800n), brSettings()).accepted[0];
    assert.equal(r.signerPlan.expectedProfitWei, (CAP - 13_000_000_000_000_000n) / 2n);
    assert.equal(KR.liftBackrunSignerProfitClamp(r.signerPlan, 10_000_000_000_000_000n).expectedProfitWei, r.netProfitWei);
    assert.equal(KR.liftBackrunSignerProfitClamp(r.signerPlan, 40_000_000_000_000_000n), r.signerPlan);
  });

  it("buildBackrunMultihopLivePlan: profitToWei is net of l1DataFeeWei (floored at 0); a rollup without one refuses", () => {
    const cycle = engineCycle(mixedSrc(), DAI_ANCHOR);
    const args = { cycle, executor: EXECUTOR, tokens: TOKENS, poolSteps: mixedSteps(), pools: MIXED, lenders: [MORPHO_DAI], stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n, decimals: 18 };
    const l1 = 13_000_000_000_000_000n;
    const p = buildBackrunMultihopLivePlan({ ...args, chainId: 8453, l1DataFeeWei: l1 });
    assert.equal(p.v3.profitToWei(3_000n * W), daiWei(3_000n * W) - l1);
    assert.equal(p.v3.profitToWei(30n * W), 0n, "30 DAI (0.01 ETH) < the L1 fee: 0, which the signer refuses");
    assert.equal(p.v3.profitToWei(-1n), null);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 8453 }), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 8453, l1DataFeeWei: 0n }), refusal("L1_DATA_FEE_REQUIRED"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 1, l1DataFeeWei: -1n }), refusal("L1_DATA_FEE_INVALID"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, chainId: 1, l1DataFeeWei: 1 }), refusal("L1_DATA_FEE_INVALID"));
    assert.equal(buildBackrunMultihopLivePlan({ ...args, chainId: 1 }).v3.profitToWei(3_000n * W), daiWei(3_000n * W));
  });
});

describe("PR #728 F2 (P1): src.tokens is canonical in every path that reads it", () => {
  const CS_USDC = S.toChecksumAddress(TOKENS.USDC.address);
  const LC_USDC = TOKENS.USDC.address;
  const pools = [
    { id: "UNIV2_DAI_USDC", kind: "v2", token0: TOKENS.DAI.address, token1: CS_USDC, feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
    {
      id: "UNIV3_USDC_WBTC", kind: "v3", token0: CS_USDC, token1: TOKENS.WBTC.address, feePpm: 100n, sqrtPriceX96: BTC_SP,
      segments: [{ sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(W / 1_200n), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(W / 300n), liquidity: BE.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }],
    },
    { id: "UNIV2_WBTC_DAI", kind: "v2", token0: TOKENS.WBTC.address, token1: TOKENS.DAI.address, feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * 61_800n * 10n ** 18n },
  ];
  const usdcLenders = [{ ...MORPHO_DAI, liquidity: { [CS_USDC]: 100_000_000n * 10n ** 6n } }];
  const src = (tokens, anchor) => ({
    chainId: 1, executor: EXECUTOR, tokens, stepTargetAllowlist: STEP_TARGETS, poolSteps: mixedSteps(),
    graphState: { pools }, poolAllowlist: pools.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
    anchors: [anchor], lenders: usdcLenders, maxHops: 3n, auctionContext: { chainId: 1, baseFeeWei: 10n * GWEI },
  });
  const plan = (tokens, anchor) => planKeeperBackrunMultihopOverdrive(src(tokens, anchor), brSettings());

  it("reviewer 2A: an EIP-55 keyed token still cross-checks a lower-case anchor (no ~195,870 ETH hallucination)", () => {
    assert.equal(CS_USDC !== LC_USDC && CS_USDC.toLowerCase() === LC_USDC, true);
    const wrong = { token: LC_USDC, decimals: 0, weiPerTokenWad: W / 3_000n };
    // the reviewer's exact input: case-equivalent duplicate keys
    assert.throws(() => plan({ [CS_USDC]: { address: CS_USDC, decimals: 6 }, [LC_USDC]: { address: LC_USDC } }, wrong), refusal("DUPLICATE_CANONICAL_ID"));
    // one EIP-55 key, lower-case anchor with wrong decimals (0 overstates 1e6x, 18 understates 1e12x)
    assert.throws(() => plan({ [CS_USDC]: { address: CS_USDC, decimals: 6 } }, wrong), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => plan({ [CS_USDC]: { address: CS_USDC, decimals: 6 } }, { ...wrong, decimals: 18 }), refusal("DECIMALS_MISMATCH"));
    // the mirror image: lower-case key, EIP-55 anchor
    assert.throws(() => plan({ [LC_USDC]: { address: LC_USDC, decimals: 6 } }, { ...wrong, token: CS_USDC }), refusal("DECIMALS_MISMATCH"));
  });

  it("the correct 6-decimal anchor with EIP-55 keyed tokens is still planned exactly (not refused)", () => {
    const out = plan({ [CS_USDC]: { address: CS_USDC, decimals: 6 } }, { token: LC_USDC, decimals: 6, weiPerTokenWad: W / 3_000n });
    assert.equal(out.signerPlans.length, 1, jsonBig(out.rejected));
    assert.ok(out.accepted[0].netProfitWei > W / 100n && out.accepted[0].netProfitWei < e18(10), `plausible ETH net ${out.accepted[0].netProfitWei}`);
    assert.equal(out.signerPlans[0].v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n, "3,000 USDC -> ~1 ETH");
    assert.equal(decodeFlash(out.signerPlans[0].data)[2], LC_USDC);
  });

  it("reviewer 2B: buildBackrunMultihopLivePlan (lower-case cycle.anchor, EIP-55 tokens) refuses wrong decimals", () => {
    const cycle = BE.findBestMultiHopFlashArb({
      pools, poolAllowlist: pools.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"],
      anchors: [{ token: CS_USDC, weiPerTokenWad: (W / 3_000n) * 10n ** 12n }],
      lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { [LC_USDC]: 100_000_000n * 10n ** 6n } }], maxHops: 3,
    }).best;
    assert.equal(cycle.anchor, LC_USDC, "the engine lower-cases the anchor");
    const args = { cycle, chainId: 1, executor: EXECUTOR, poolSteps: mixedSteps(), pools, lenders: usdcLenders, stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n };
    const tokens = { [CS_USDC]: { address: CS_USDC, decimals: 6 } };
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens, decimals: 18 }), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: new Map(Object.entries(tokens)), decimals: 18 }), refusal("DECIMALS_MISMATCH"));
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, tokens: { ...tokens, [LC_USDC]: { address: LC_USDC, decimals: 18 } }, decimals: 18 }), refusal("DUPLICATE_CANONICAL_ID"));
    assert.equal(buildBackrunMultihopLivePlan({ ...args, tokens, decimals: 6 }).v3.profitToWei(3_000n * 10n ** 6n), (3_000n * 10n ** 6n * (W / 3_000n)) / 10n ** 6n);
  });
});

describe("PR #728 F3 (P1): the shared revert budget binds whichever planner produced plans; a malformed one refuses", () => {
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
  const cascadeSrc = { candidates: { aaveV3: [{ id: "whale", input: aave, livePlan: { chainId: 1, kind: "EOA", to: A(0x22), data: "0xdeadbeef00", value: 0n } }] }, baseFeeWei: 10n * GWEI };
  const CASCADE_ID = "cascade:aaveV3:whale";
  /** One cycle with both planners live-forwarding into a recording fake live session. */
  const cycle = async (backrunMultihop) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-f3-"));
    try {
      const config = mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: x.cascadePlans?.length ?? 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, cascade: cascadeSrc, ...(backrunMultihop === undefined ? {} : { backrunMultihop }), now: () => 1_000 });
      return { out, forwarded: (seen?.cascadePlans ?? []).map((p) => p.id) };
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  };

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
    // a source that throws leaves the budget unknown: fail closed for the merged plans this cycle
    const thrown = await cycle(async () => { throw new Error("source down"); });
    assert.deepEqual(thrown.forwarded, []);
    assert.deepEqual(thrown.out.overdriveRanking.dropped, [{ id: CASCADE_ID, reason: "REVERT_BUDGET_EXHAUSTED" }]);
    // a valid budget is read before planning: a later planner refusal still binds the cascade under it
    const refused = await cycle(mixedSrc({ sharedRevertBudgetWei: 0n, auctionContext: auction({ chainId: 10 }) }));
    assert.match(refused.out.backrunMultihop.error, /CHAIN_ID_MISMATCH/);
    assert.deepEqual(refused.forwarded, []);
    assert.equal(KR.sharedRevertBudgetOf({}), null);
    assert.equal(KR.sharedRevertBudgetOf({ sharedRevertBudgetWei: 5n, auctionContext: { revertBudgetRemainingWei: 3n } }), 3n, "the tighter one");
    assert.throws(() => KR.sharedRevertBudgetOf("0"), refusal("INPUT_INVALID"));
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
