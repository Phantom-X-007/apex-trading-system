/**
 * W68 (Lane B): keeper_runner wiring of the PR #710 backrun / 2-3-4-hop flashloan / adaptive multi-builder auction
 * engine. End-to-end through the real openKeeperLive -> evm_live_signer session against the in-memory EVM + private
 * relay mock (eth_call probe, call policy, gas / cost caps, durable pre-send journal). Offline only: no network, no keys.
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
import {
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
  USDC: { address: "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", decimals: 6 },
  USDT: { address: "0xdac17f958d2ee523a2206206994597c13d831ec7", decimals: 6 },
  DAI: { address: "0x6b175474e89094c44da98b954eedeac495271d0f", decimals: 18 },
  WBTC: { address: "0x2260fac5e5542a773aa44fbcb7dec7c95b20c599", decimals: 8 },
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
  { name: "BALANCER", feeBps: 0n, liquidity: { WETH: e18(100), USDC: e18(500_000) }, flashKind: "BALANCER", provider: A(0xba1) },
  { name: "MORPHO", feeBps: 0n, liquidity: { WETH: e18(1_500), USDC: e18(800_000) }, flashKind: "MORPHO", provider: A(0xb0b) },
  { name: "AAVE_V3", feeBps: 5n, liquidity: { WETH: e18(100_000), USDC: e18(100_000_000) }, flashKind: "AAVE", provider: A(0xaae) },
];
const ANCHORS = [{ token: "WETH", weiPerTokenWad: W }, { token: "USDC", weiPerTokenWad: W / 3_000n }];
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
  pools: POOLS_3HOP, poolAllowlist: POOLS_3HOP.map((p) => p.id), anchors: ANCHORS, lenders: LENDERS, maxHops: 3n,
  backrunTargets: [{ id: "whale-300", pendingSwap: whaleSwap() }],
  auctionContext: auction(),
  ...extra,
});

// ---- PR #710 P0-2 fixture: mainnet mixed-decimal DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) --------------------------
const BTC_SP = BE.sqrtPriceX96FromPriceWad(W / 600n);
const MIXED = [
  { id: "UNIV2_DAI_USDC", kind: "v2", token0: "DAI", token1: "USDC", feePpm: 100n, reserve0: 10_000_000n * 10n ** 18n, reserve1: 10_000_000n * 10n ** 6n },
  {
    id: "UNIV3_USDC_WBTC", kind: "v3", token0: "USDC", token1: "WBTC", feePpm: 100n, sqrtPriceX96: BTC_SP,
    segments: [{ sqrtLowerX96: BE.sqrtPriceX96FromPriceWad(W / 1_200n), sqrtUpperX96: BE.sqrtPriceX96FromPriceWad(W / 300n), liquidity: BE.v3LiquidityFromReserve0(10n ** 13n, BTC_SP) }],
  },
  // a 3 % dislocated WBTC/DAI pool (the dirty edge)
  { id: "UNIV2_WBTC_DAI", kind: "v2", token0: "WBTC", token1: "DAI", feePpm: 100n, reserve0: 100n * 10n ** 8n, reserve1: 100n * 61_800n * 10n ** 18n },
];
const mixedSrc = (extra = {}) => ({
  chainId: 1, executor: EXECUTOR, tokens: TOKENS, stepTargetAllowlist: STEP_TARGETS,
  poolSteps: {
    UNIV2_DAI_USDC: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
    UNIV3_USDC_WBTC: { kind: "uniV3ExactInputSingle", router: ROUTER_V3, fee: 100 },
    UNIV2_WBTC_DAI: { kind: "uniV3ExactInputSingle", router: ROUTER_V2, fee: 100 },
  },
  graphState: { pools: MIXED }, poolAllowlist: MIXED.map((p) => p.id), dirtyPools: ["UNIV2_WBTC_DAI"],
  anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }],
  lenders: [{ name: "MORPHO", feeBps: 0n, liquidity: { DAI: e18(100_000_000) }, flashKind: "MORPHO", provider: A(0xb0b) }],
  maxHops: 3n,
  auctionContext: auction({ targetBlock: undefined }),
  ...extra,
});

const brSettings = (env = {}) => keeperBackrunMultihopSettings(env);
const noKeepers = { KEEPER_ENABLE_PEGKEEPER: "0", KEEPER_ENABLE_SKY: "0", KEEPER_ENABLE_AVANTIS: "0" };

/** Mock ApexAtomicFlashExecutorV3: probe (minProfit = max) -> InsufficientProfit(actual, max); real minProfit passes. */
const flashExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = decodeFlash(data)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

/** A real armed keeper session (openKeeperLive -> evm_live_signer) against the in-memory EVM + private relays. */
async function withLiveSession(onCall, fn) {
  const dir = tempDir("w68-backrun-");
  const mock = createMockEvm({ executor: EXECUTOR, onCall });
  try {
    const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), executor: EXECUTOR, extra: { KEEPER_STATE_DIR: path.join(dir, "state"), ...noKeepers } });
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

// ---------------------------------------------------------------------------------------------------------------------

describe("W68 E2E 1: legal whale backrun [targetTx, ourTx] -> auction bid -> V3 calldata -> signer -> relay", () => {
  it("plans the 3-hop post-whale backrun, bids 45-95 %, binds executeFlashSteps and stays backrun-only", () => {
    const out = planKeeperBackrunMultihopOverdrive(whaleSrc(), brSettings());
    assert.equal(out.schema, BACKRUN_MULTIHOP_SCHEMA);
    assert.equal(out.liveBroadcastCapable, false);
    assert.equal(out.accepted.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    assert.equal(a.source, "backrun_whale");
    assert.equal(a.routeKind, "WHALE_BACKRUN_3HOP");
    assert.equal(a.engine, "JS_BIGINT");
    assert.ok(a.netProfitWei > e18(1), `a $10k-$50k class backrun nets > 1 ETH (got ${a.netProfitWei})`);
    // adaptive auction: lost to a 70 % rival -> escalated share inside the 45 %..95 % band
    assert.ok(a.bid.bidShareBps >= BACKRUN_MIN_BID_SHARE_BPS && a.bid.bidShareBps <= BACKRUN_MAX_BID_SHARE_CAP_BPS, String(a.bid.bidShareBps));
    assert.ok(a.bid.bidShareBps > 7_000n, "outbids the observed 70 % rival");
    assert.ok(a.netProfitWei - a.bid.auctionBidWei >= brSettings().minNetProfitWei, "retains >= minNetProfitWei > 0");
    assert.equal(a.bid.coinbaseMode, "PRIORITY_FEE_ONLY_EXECUTOR_V3");
    assert.ok(a.bid.revertExposureWei <= brSettings().maxTxCostCapWei);
    // I11: [target, ours] only, the target referenced by hash
    assert.deepEqual(a.backrun, { placement: "BACKRUN_ONLY", targetTxHash: WHALE_TX });
    assert.deepEqual(a.signerPlan.backrun.order, ["TARGET", "OURS"]);
    assert.deepEqual(a.fanout.builders, ["flashbots", "titan", "beaverbuild", "rsync"]);
    // our own executeFlashSteps call: one flash loan, loanToken === profitToken, minProfit > 0, allowlisted targets
    const p = a.signerPlan;
    assert.equal(p.kind, "V3");
    assert.equal(p.to, EXECUTOR);
    assert.equal(p.value, 0n, "zero collateral: no value sent");
    assert.equal(p.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
    const [, , loanToken, amount, steps, profitToken, minProfit] = decodeFlash(p.data);
    assert.equal(loanToken, profitToken);
    assert.equal(amount, a.borrowAmount);
    assert.ok(minProfit > 0n && minProfit === a.minProfit);
    assert.equal(steps.length, 3);
    for (const s of steps) assert.ok(STEP_TARGETS.includes(s[0]), `step target ${s[0]} allowlisted`);
    assert.equal(typeof p.priorityFeeHintWei, "bigint");
    assert.ok(p.priorityFeeHintWei > 2n * GWEI, "profit-share bid beats a flat 2 gwei tip");
  });

  it("dispatches through runKeeperCycle -> openKeeperLive -> evm_live_signer (probe, policy, caps, journal) when both flags are 1", async () => {
    const planned = planKeeperBackrunMultihopOverdrive(whaleSrc(), brSettings()).accepted[0];
    await withLiveSession(flashExecutor(planned.minProfit + planned.minProfit / 9n), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const out = await runKeeperCycle({ config, live, backrunMultihop: async () => whaleSrc(), now: () => 1_000 });
      assert.equal(out.backrunMultihop.liveForwarding, true);
      assert.equal(out.liveExecution.broadcast, 1, jsonBig(out.liveExecution.results));
      const r = out.liveExecution.results.find((x) => x.outcome === "BROADCAST");
      assert.equal(r.id, "backrun_whale:whale-300");
      assert.ok(r.probe && BigInt(r.probe.actualProfit) > 0n, "eth_call InsufficientProfit probe ran before signing");
      // durable pre-send journal holds the signed hash
      assert.equal(live.statusFields().liveSigner.chains["1"].pending.hash, r.txHash);
      // the relay got our own executor call only (never rival calldata), privately as a bundle
      assert.equal(mock.state.relayLog.length > 0, true);
      assert.ok(mock.state.relayLog.every((e) => e.method === "eth_sendBundle"));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.tx.to.toLowerCase(), EXECUTOR);
      assert.equal(sent.tx.data.slice(0, 10), E.V3_SELECTORS.executeFlashSteps);
      assert.equal(sent.tx.value, 0n);
      assert.ok(decodeFlash(sent.tx.data)[6] > 0n, "signed minProfit > 0");
      // secret-free telemetry
      const disk = fs.readFileSync(config.statusPath, "utf8");
      assert.equal(disk.includes(sent.tx.data.slice(10)), false, "no calldata in keeper_status.json");
      const section = JSON.stringify(JSON.parse(disk).backrunMultihop);
      assert.equal(section.includes("https://"), false, "no builder URLs in the backrunMultihop telemetry");
      assert.equal(section.includes(sent.tx.data.slice(0, 10)), false, "no selector / calldata in the backrunMultihop telemetry");
      assert.deepEqual(JSON.parse(section).builders, ["flashbots", "titan", "beaverbuild", "rsync"]);
    });
  });
});

describe("W68 E2E 2: mixed-decimal DAI(18) -> USDC(6) -> WBTC(8) -> DAI(18) zero-principal flashloan arb", () => {
  it("sizes, encodes, simulates and executes the 3-hop with strict net > 0", async () => {
    const out = planKeeperBackrunMultihopOverdrive(mixedSrc(), brSettings());
    assert.equal(out.accepted.length, 1, jsonBig(out.rejected));
    const a = out.accepted[0];
    assert.equal(a.source, "multihop_flash_arb");
    assert.equal(a.routeKind, "FLASH_ARB_3HOP");
    assert.equal(a.anchor, "DAI");
    assert.ok(a.netProfitWei > 0n && a.minProfit > 0n);
    assert.equal(a.backrun, undefined, "standalone arb: no target tx");
    const [kind, provider, loanToken, amount, steps, profitToken] = decodeFlash(a.signerPlan.data);
    assert.equal(kind, BigInt(E.FLASH_KIND.MORPHO));
    assert.equal(provider, A(0xb0b));
    assert.equal(loanToken, TOKENS.DAI.address);
    assert.equal(profitToken, TOKENS.DAI.address);
    assert.equal(amount, a.borrowAmount);
    assert.deepEqual(steps.map((s) => [s[1], s[2]]), [
      [TOKENS.DAI.address, TOKENS.USDC.address],
      [TOKENS.USDC.address, TOKENS.WBTC.address],
      [TOKENS.WBTC.address, TOKENS.DAI.address],
    ]);
    // exact floor conversion DAI raw -> wei at the anchor price
    assert.equal(a.signerPlan.v3.profitToWei(3_000n * W), (3_000n * W * (W / 3_000n)) / W);
    assert.ok(a.signerPlan.v3.profitToWei(3_000n * W) <= W, "never overstates");

    await withLiveSession(flashExecutor(a.minProfit * 2n), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      const cyc = await runKeeperCycle({ config, live, backrunMultihop: mixedSrc(), now: () => 1_000 });
      assert.equal(cyc.liveExecution.broadcast, 1, jsonBig(cyc.liveExecution.results));
      const sent = S.parseSignedEip1559(mock.bundleTxs()[0]);
      assert.equal(sent.tx.value, 0n, "zero principal");
      assert.equal(decodeFlash(sent.tx.data)[2], TOKENS.DAI.address);
      assert.equal(cyc.backrunMultihop.winning.routeKind, "FLASH_ARB_3HOP");
      assert.ok(BigInt(cyc.backrunMultihop.winning.expectedNetWei) > 0n);
    });
  });
});

describe("W68 E2E 3: KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS gate", () => {
  it("default 0: shadow telemetry only, 0 plans reach live.execute", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-"));
    try {
      const config = mkConfig(dir);
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const out = await runKeeperCycle({ config, live, backrunMultihop: whaleSrc(), now: () => 1_000 });
      assert.equal(out.backrunMultihop.liveForwarding, false);
      assert.equal(out.backrunMultihop.acceptedCount, 1);
      assert.equal(out.backrunMultihop.winning.routeKind, "WHALE_BACKRUN_3HOP");
      assert.equal("cascadePlans" in seen, false, "nothing forwarded to the signer");
      assert.equal(LIVE_BROADCAST_CAPABLE, false);
      const disk = JSON.parse(fs.readFileSync(config.statusPath, "utf8"));
      assert.equal(disk.backrunMultihop.schema, BACKRUN_MULTIHOP_SCHEMA);
      assert.deepEqual(disk.backrunMultihop.signerPlanIds, ["backrun_whale:whale-300"]);
      assert.equal(typeof disk.backrunMultihop.winning.bidShareBps, "string");
      assert.equal("signerPlans" in disk.backrunMultihop, false);
      // a source can never enable forwarding on its own
      const out2 = await runKeeperCycle({ config, live, backrunMultihop: { ...whaleSrc(), settings: { liveForwarding: true }, liveForwarding: true }, now: () => 1_000 });
      assert.equal(out2.backrunMultihop.liveForwarding, false);
      assert.equal("cascadePlans" in seen, false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("disarmed runner (no live session) never executes even with the flag at 1", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-"));
    try {
      const out = await runKeeperCycle({ config: mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" }), backrunMultihop: whaleSrc(), now: () => 1_000 });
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
        backrunMultihop: () => ((cycles += 1), whaleSrc()),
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

describe("W68 E2E 4: adversarial I11 / security refusals sign and broadcast nothing", () => {
  const cases = [
    ["sandwich [ours, target, ours]", whaleSrc({ backrunTargets: [{ id: "s", pendingSwap: whaleSwap(), order: ["OURS", "TARGET", "OURS"] }] }), { reject: "I11_SANDWICH_FORBIDDEN" }],
    ["frontrun [ours, target]", whaleSrc({ backrunTargets: [{ id: "f", pendingSwap: whaleSwap(), order: ["OURS", "TARGET"] }] }), { reject: "I11_FRONTRUN_FORBIDDEN" }],
    ["unallowlisted target pool", whaleSrc({ backrunTargets: [{ id: "u", pendingSwap: whaleSwap({ poolId: "EVIL_POOL" }) }] }), { reject: "I11_POOL_NOT_ALLOWLISTED" }],
    ["unallowlisted step target", whaleSrc({ stepTargetAllowlist: [ROUTER_V3] }), { reject: "STEP_TARGET_NOT_ALLOWLISTED" }],
    ["target on another chain", whaleSrc({ backrunTargets: [{ id: "c", chainId: 8453, pendingSwap: whaleSwap() }] }), { reject: "CHAIN_ID_MISMATCH" }],
    ["SSRF builder http://169.254.169.254", whaleSrc({ auctionContext: auction({ builders: [{ name: "flashbots", url: "http://169.254.169.254" }] }) }), { error: "BUILDER_URL_NOT_HTTPS" }],
    ["SSRF builder https IP literal", whaleSrc({ auctionContext: auction({ builders: [{ name: "flashbots", url: "https://169.254.169.254/" }] }) }), { error: "BUILDER_URL_IP_LITERAL" }],
    ["L2 plan missing L1 data fee", whaleSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453 }) }), { error: "L1_DATA_FEE_REQUIRED" }],
    ["L2 L1 data fee eats the edge", whaleSrc({ chainId: 8453, auctionContext: auction({ chainId: 8453, l1DataFeeWei: e18(1_000) }) }), { reject: "NON_POSITIVE_NET_AFTER_L1_FEE" }],
    ["auction chainId mismatch", whaleSrc({ auctionContext: auction({ chainId: 10 }) }), { error: "CHAIN_ID_MISMATCH" }],
    ["bid share above 9,500 bps", whaleSrc({ auctionContext: auction({ maxBidShareBps: 9_600n }) }), { error: "BID_SHARE_ABOVE_CAP" }],
  ];

  it("planner verdicts", () => {
    for (const [label, src, want] of cases) {
      if (want.error) {
        assert.throws(() => planKeeperBackrunMultihopOverdrive(src, brSettings()), (e) => e.code === want.error, label);
      } else {
        const out = planKeeperBackrunMultihopOverdrive(src, brSettings());
        assert.equal(out.signerPlans.length, 0, label);
        assert.deepEqual(out.rejected.map((r) => r.reason), [want.reject], `${label}: ${jsonBig(out.rejected)}`);
      }
    }
  });

  it("profitToken !== loanToken refuses before any binding", () => {
    const cycle = BE.findBestMultiHopFlashArb({
      pools: MIXED, poolAllowlist: MIXED.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"], anchors: [{ token: "DAI", weiPerTokenWad: W / 3_000n }],
      lenders: mixedSrc().lenders, maxHops: 3,
    }).best;
    const args = { cycle, chainId: 1, executor: EXECUTOR, tokens: TOKENS, poolSteps: mixedSrc().poolSteps, pools: MIXED, lenders: mixedSrc().lenders, stepTargetAllowlist: STEP_TARGETS, weiPerTokenWad: W / 3_000n };
    assert.equal(buildBackrunMultihopLivePlan(args).profitToken, TOKENS.DAI.address);
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, profitToken: "USDC" }), (e) => e.code === "PROFIT_TOKEN_NOT_LOAN_TOKEN");
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, cycle: { ...cycle, minProfit: 0n } }), (e) => e.code === "I11_MIN_PROFIT_REQUIRED");
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, poolSteps: { ...args.poolSteps, UNIV2_WBTC_DAI: { kind: "constructor", router: ROUTER_V2 } } }), (e) => e.code === "POOL_STEP_KIND_UNSUPPORTED");
    assert.throws(() => buildBackrunMultihopLivePlan({ ...args, lenders: [{ ...args.lenders[0], flashKind: "toString" }] }), (e) => e.code === "LENDER_FLASH_KIND_UNKNOWN");
  });

  it("every adversarial cycle through the armed signer: 0 signed, 0 relayed", async () => {
    await withLiveSession(flashExecutor(e18(1_000_000)), async ({ live, mock, config }) => {
      config.backrunMultihop = brSettings({ KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      for (const [label, src, want] of cases) {
        const out = await runKeeperCycle({ config, live, backrunMultihop: src, now: () => 1_000 });
        assert.equal(out.liveExecution.broadcast, 0, label);
        assert.deepEqual(out.backrunMultihop.signerPlanIds, [], label);
        if (want.error) assert.match(out.backrunMultihop.error, new RegExp(want.error), label);
        else assert.equal(out.backrunMultihop.rejected[0].reason, want.reject, label);
      }
      assert.equal(mock.state.relayLog.length, 0, "nothing reached a relay");
      assert.equal(live.statusFields().liveSigner.chains["1"].pending, null, "nothing journaled");
    });
  });
});

describe("W68 E2E 5: cascade vs backrun/multi-hop ranking under the shared revert budget", () => {
  const plan = (id) => ({ id, chainId: 1, kind: "EOA", to: A(0x22), data: "0xdeadbeef00" });

  it("strictly by exact BigInt net, ties by profit per gas; the budget is spent top-down", () => {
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
    assert.deepEqual(rankKeeperOverdrivePlans({ candidates: [{ plan: plan("x"), netProfitWei: 1n, gasUnits: 1n }], revertBudgetRemainingWei: 5n }).dropped[0].reason, "REVERT_BUDGET_EXHAUSTED");
  });

  it("runKeeperCycle merges a cascade Aave liquidation with the whale backrun; the higher net value wins the budget", async () => {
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
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-br-rank-"));
    try {
      const config = mkConfig(dir, { KEEPER_BACKRUN_MULTIHOP_LIVE_PLANS: "1" });
      config.cascade = keeperCascadeSettings({ KEEPER_CASCADE_LIVE_PLANS: "1" });
      let seen = null;
      const live = { execute: async (x) => ((seen = x), { planned: x.cascadePlans?.length ?? 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      // unbounded: both forwarded, ranked by exact net
      const open = await runKeeperCycle({ config, live, cascade: cascadeSrc, backrunMultihop: whaleSrc(), now: () => 1_000 });
      const cNet = BigInt(open.cascadeOverdrive.entries[0].netProfitWei);
      const bNet = BigInt(open.backrunMultihop.winning.expectedNetWei);
      assert.equal(seen.cascadePlans.length, 2);
      const expectOrder = bNet > cNet ? ["backrun_whale:whale-300", "cascade:aaveV3:whale"] : ["cascade:aaveV3:whale", "backrun_whale:whale-300"];
      assert.deepEqual(seen.cascadePlans.map((p) => p.id), expectOrder);
      assert.deepEqual(open.overdriveRanking.forwardedIds, expectOrder);
      // shared budget that fits exactly one worst case: only the higher-value plan reaches the signer
      const brWorst = planKeeperBackrunMultihopOverdrive(whaleSrc(), brSettings()).accepted[0].bid.revertExposureWei;
      const cWorst = BigInt(open.cascadeOverdrive.entries[0].worstCaseTxCostWei);
      const topWorst = bNet > cNet ? brWorst : cWorst;
      const tight = await runKeeperCycle({ config, live, cascade: cascadeSrc, backrunMultihop: whaleSrc({ sharedRevertBudgetWei: topWorst }), now: () => 1_000 });
      assert.deepEqual(seen.cascadePlans.map((p) => p.id), [expectOrder[0]]);
      assert.deepEqual(tight.overdriveRanking.dropped, [{ id: expectOrder[1], reason: "REVERT_BUDGET_EXHAUSTED" }]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("an optional native sizer is advisory: parity verified or ignored, JS BigInt always decides", () => {
    const ok = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: ({ borrowAmount }) => ({ borrowAmount, grossProfit: null }) }), brSettings());
    assert.equal(ok.accepted[0].engine, "JS_BIGINT_FALLBACK_PARITY_MISMATCH");
    const boom = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: () => { throw new Error("addon"); } }), brSettings());
    assert.equal(boom.accepted[0].engine, "JS_BIGINT_FALLBACK_NATIVE_ERROR");
    const ref = BE.findBestMultiHopFlashArb({ pools: MIXED, poolAllowlist: MIXED.map((p) => p.id), dirtyPoolIds: ["UNIV2_WBTC_DAI"], anchors: mixedSrc().anchors, lenders: mixedSrc().lenders, maxHops: 3, gasPriceWei: 10n * GWEI, minNetProfitWei: brSettings().minNetProfitWei }).best;
    const par = planKeeperBackrunMultihopOverdrive(mixedSrc({ nativeCycleSizer: () => ({ borrowAmount: ref.borrowAmount, grossProfit: ref.grossProfit }) }), brSettings());
    assert.equal(par.accepted[0].engine, "NATIVE_PARITY_VERIFIED");
    assert.equal(par.accepted[0].signerPlan.data, ok.accepted[0].signerPlan.data, "the native path never changes the bound call");
  });
});
