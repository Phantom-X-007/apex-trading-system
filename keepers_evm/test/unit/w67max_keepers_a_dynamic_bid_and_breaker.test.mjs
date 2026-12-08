/**
 * W67 (lane-b) — Nino's audit register 2026-12-05, KEEPERS-A / KEEPERS-A-2 / KEEPERS-A-3 + the PR #674 review nit.
 *   KEEPERS-A   the 2 gwei priority cap (about $1.40 of tip against $250-$1,000 bounties) -> a dynamic profit-share bid
 *               under a runaway ceiling, still inside the 0.05 ETH per-transaction cost cap and min net profit.
 *   KEEPERS-A-2 a mined success that delivers less than its gas was never charged (30 txs, 0.64 ETH, breaker green).
 *   KEEPERS-A-3 a lagging read RPC (null receipt, advanced nonce) settled real reverts as NONCE_CONSUMED_BY_OTHER, uncharged.
 *   PR #674     an Euler route chainId of `true` / `[1]` was coerced to 1 by Number().
 * Offline only: in-memory chain + relays from live_harness.mjs, throwaway test keys, nothing armed outside the test.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import * as E from "../../executor_v3_encoder.mjs";
import * as S from "../../evm_live_signer.mjs";
import { keeperLiveSpec } from "../../keeper_live_plans.mjs";
import { attachKeeperRealizedProbes, keeperDynamicBidSpec, loadRunnerConfig, openKeeperLive, resolvePegKeeperLpTokens } from "../../keeper_runner.mjs";
import { createKeeperBreaker } from "../../evm_rpc.mjs";
import { GWEI, RPC_URL, SEQUENCER_URL, armedEnv, createMockEvm, tempDir, word, wordAddr, writeKeyFile } from "./live_harness.mjs";
import { answerPegKeeperMembership, pegKeeperRow } from "./pegkeeper_membership_fixture.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const WAD = 10n ** 18n;
const ETH = WAD;
const POOL = A(0x9001); // the PegKeeperV2 contract (plan.to): update(address), pool(); NOT an ERC-20
const LP = A(0x4dec); // its Curve StableSwap pool = the LP token that update(beneficiary) pays
const POOLS = { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(POOL, { lpTokenAddress: LP })]) };
const SEL_BALANCE_OF = S.functionSelector("balanceOf(address)");
const SEL_POOL = S.functionSelector("pool()");
const blockHashOf = (n) => `0x${(BigInt(n) + 0xb10c_0000n).toString(16).padStart(64, "0")}`;
/** onCall for the mock chain: PegKeeper.pool() -> LP, every other call -> `value`. */
const pegKeeperChain = (value) => ({ to, data }) => (to === POOL.toLowerCase() && data === SEL_POOL ? { result: `0x${wordAddr(LP)}` } : { result: `0x${word(value)}` });
const LAG_URL = "https://lag.live.invalid";
const MAX_TX_COST = 5n * ETH / 100n; // 0.05 ETH, the unchanged Ethereum per-transaction cap

async function withDir(fn) {
  const dir = tempDir("apex-w67max-");
  try {
    await fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const reply = (id, payload) => ({ status: 200, ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id, ...payload }) });

/**
 * Wrap the mock chain: `lag.live.invalid` is a lagging backend that serves the same chain but returns null receipts
 * while `hide.lag()` is true (and, with `lagNoHistory`, has no state / header for historical blocks); `hide.all()`
 * withholds receipts on every endpoint; `staleNonce()` (when not null) is the nonce the lagging backend still reports.
 * `balanceAt(blockNumber)` answers historical balanceOf probes, ONLY on `lpToken`: balanceOf on any other address (the
 * PegKeeper contract) reverts like a non-ERC-20. Every historical probe is logged in `probeLog`.
 * Historical blocks: eth_getBlockByNumber(<n>) -> { hash: blockHashOf(n), parentHash: blockHashOf(n - 1) } (or
 * `blockHashOverride(n)`), and EIP-1898 { blockHash } tags resolve back to their number.
 */
function lagFetch(mock, { hide = { lag: () => false, all: () => false }, balanceAt = null, lpToken = LP, lagNoHistory = () => false, staleNonce = () => null, blockHashOverride = null, probeLog = [] } = {}) {
  const hashOf = (n) => (blockHashOverride ? blockHashOverride(n) : blockHashOf(n));
  const numberOfTag = (tag) => (tag && typeof tag === "object" ? BigInt(tag.blockHash) - 0xb10c_0000n : BigInt(tag));
  return async (url, init) => {
    const host = new URL(url).host;
    const isRead = host === "lag.live.invalid" || host === "rpc.live.invalid";
    if (isRead) {
      const lagging = host === "lag.live.invalid";
      const body = JSON.parse(init.body);
      const p = body.params ?? [];
      const hidden = hide.all() || (lagging && hide.lag());
      if ((body.method === "eth_getTransactionReceipt" || body.method === "eth_getTransactionByHash") && hidden) return reply(body.id, { result: null });
      if (lagging && body.method === "eth_getTransactionCount" && staleNonce() !== null) return reply(body.id, { result: S.toQuantity(staleNonce()) });
      if (body.method === "eth_getBlockByNumber" && p[0] !== "latest") {
        if (lagging && lagNoHistory()) return reply(body.id, { result: null });
        const n = BigInt(p[0]);
        return reply(body.id, { result: { number: S.toQuantity(n), hash: hashOf(n), parentHash: hashOf(n - 1n), baseFeePerGas: S.toQuantity(mock.state.baseFeeWei) } });
      }
      // a historical reward probe (no `from`); the signer's own simulation carries `from` and, since W68 round 6, is
      // pinned to the head block, so it is served by the mock chain like a "latest" call
      // W69 r2: the armed startup PegKeeper membership proof (pinned, no `from`) is served by the mock chain, never a probe
      if (body.method === "eth_call" && answerPegKeeperMembership(p[0] ?? {})) return mock.fetchImpl(RPC_URL, init);
      if (body.method === "eth_call" && p[1] !== "latest" && !p[0]?.from) {
        if (lagging && lagNoHistory()) return reply(body.id, { error: { code: -32000, message: "header not found" } });
        const to = String(p[0]?.to ?? "").toLowerCase();
        const data = String(p[0]?.data ?? "");
        probeLog.push({ host, to, data, tag: p[1] });
        if (data.startsWith(SEL_BALANCE_OF) && to === String(lpToken).toLowerCase() && balanceAt) {
          return reply(body.id, { result: `0x${word(balanceAt(numberOfTag(p[1])))}` });
        }
        return reply(body.id, { error: { code: 3, message: "execution reverted" } });
      }
      return mock.fetchImpl(RPC_URL, init);
    }
    return mock.fetchImpl(url, init);
  };
}

/** Mine `hash` like mock.mine, with the receipt carrying its block hash (for EIP-1898 pinned reward reads). */
function mineWithHash(mock, hash, status = 1, gasUsed = 210_000n, price = 12n * GWEI) {
  mock.mine(hash, status, gasUsed, price);
  const rc = mock.state.receipts.get(hash.toLowerCase());
  rc.blockHash = blockHashOf(BigInt(rc.blockNumber));
}

async function openKeeperSession(dir, mock, { extra = {}, breaker, fetchImpl = mock.fetchImpl, spec = keeperDynamicBidSpec, prefix = "KEEPER", chainId = 1, now, fsImpl, mapConfig = (c) => c } = {}) {
  fs.mkdirSync(dir, { recursive: true });
  const keyFile = fs.existsSync(path.join(dir, "operator.key")) ? path.join(dir, "operator.key") : writeKeyFile(dir);
  const env = armedEnv(prefix, { keyFile, chainId, extra: { ...POOLS, ...extra } });
  const arming = S.resolveLiveArming(env, spec(env));
  const events = [];
  const session = await S.openEvmLiveSession({
    config: mapConfig(arming.config), env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker, onEvent: (e) => events.push(e), ...(now ? { now } : {}), ...(fsImpl ? { fsImpl } : {}) },
  });
  return { session, events, env, config: arming.config };
}

const pkPlan = (mock, { id = "pk", expectedProfitWei = 10n ** 16n, realizedProbe } = {}) => ({
  id, source: "curve_pegkeeper_v2", chainId: 1, kind: "EOA", to: POOL, data: E.encodePegKeeperUpdate({ beneficiary: mock.signer.address }), value: 0n,
  expectedProfitWei, ...(realizedProbe ? { realizedProbe } : {}),
});

const recordingBreaker = () => {
  const log = [];
  return { log, check: () => ({ ok: true, reason: null }), recordRevert: (x) => log.push(["revert", x.outcome, x.gasCostWei]), recordSuccess: (x) => log.push(["success", x?.realizedProfitWei ?? null]) };
};

// ---------------------------------------------------------------------------------------------------------------
// KEEPERS-A: dynamic profit-share priority bid
// ---------------------------------------------------------------------------------------------------------------
test("KEEPERS-A: the profit-share bid clears 2 gwei on a real bounty, inside the 0.05 ETH cost cap and min net profit", () => {
  // a $500 Sky bark at $1,553 ETH (0.32 ETH), 540k gas, 12 gwei window base fee, 24 gwei base headroom
  const expectedProfitWei = (500n * WAD * WAD) / (1_553n * WAD);
  const gasLimit = 540_000n;
  const args = {
    expectedProfitWei, gasLimit, baseFeeWei: 12n * GWEI, minPriorityWei: GWEI / 100n, maxPriorityWei: 500n * GWEI, bidBps: 5_000,
    maxTxCostWei: MAX_TX_COST, maxFeeBaseWei: 24n * GWEI, minNetProfitWei: 1n,
  };
  const bid = S.computePriorityBid(args);
  assert.ok(bid > 2n * GWEI, `bid ${bid} must clear the old 2 gwei cap`);
  assert.ok(gasLimit * (24n * GWEI + bid) <= MAX_TX_COST, "worst case gasLimit x maxFeePerGas stays within 0.05 ETH");
  assert.equal(bid, MAX_TX_COST / gasLimit - 24n * GWEI, "a rich bounty bids right up to the per-transaction cost cap");
  assert.ok(expectedProfitWei - gasLimit * (12n * GWEI + bid) >= 1n, "net after the bid stays >= minNetProfitWei > 0");
  // an explicit 2 gwei ceiling is still honoured
  assert.equal(S.computePriorityBid({ ...args, maxPriorityWei: 2n * GWEI }), 2n * GWEI);
  // a thin edge: the share leaves at least minNetProfitWei
  const thin = { ...args, minPriorityWei: 0n, expectedProfitWei: gasLimit * 12n * GWEI + gasLimit * 100n, minNetProfitWei: 50_000_000n, bidBps: 9_500 };
  const thinBid = S.computePriorityBid(thin);
  assert.ok(thinBid > 0n, "a thin edge still bids");
  assert.ok(gasLimit * 100n - gasLimit * thinBid >= 50_000_000n, "net - bid >= minNetProfitWei (a 95% share is cut back)");
  // older callers (no cost / net arguments) get exactly the pre-W67 answer
  assert.equal(S.computePriorityBid({ expectedProfitWei: 10n ** 16n, gasLimit: 300_000n, baseFeeWei: 10n * GWEI, minPriorityWei: 0n, maxPriorityWei: 5n * GWEI, bidBps: 5_000 }), 5n * GWEI);
});

test("KEEPERS-A property: for any inputs the bid keeps cost <= cap and net - bid >= minNet whenever the floor fits", () => {
  let seed = 0x5eed_67n;
  const rnd = (mod) => {
    seed = (seed * 6364136223846793005n + 1442695040888963407n) & ((1n << 64n) - 1n);
    return (seed >> 11n) % mod;
  };
  for (let i = 0; i < 2_000; i++) {
    const gasLimit = 21_000n + rnd(2_500_000n);
    const baseFeeWei = rnd(200n * GWEI);
    const maxFeeBaseWei = baseFeeWei + rnd(100n * GWEI);
    const minPriorityWei = rnd(GWEI / 10n);
    const maxPriorityWei = minPriorityWei + rnd(1_000n * GWEI);
    const minNetProfitWei = 1n + rnd(10n ** 15n);
    const expectedProfitWei = rnd(2n * ETH);
    const maxTxCostWei = 1n + rnd(MAX_TX_COST);
    const bidBps = Number(rnd(9_501n));
    const bid = S.computePriorityBid({ expectedProfitWei, gasLimit, baseFeeWei, minPriorityWei, maxPriorityWei, bidBps, maxTxCostWei, maxFeeBaseWei, minNetProfitWei });
    assert.ok(bid >= minPriorityWei && bid <= maxPriorityWei, `bid within [min, ceiling] (case ${i})`);
    const floorFitsCost = gasLimit * (maxFeeBaseWei + minPriorityWei) <= maxTxCostWei;
    if (floorFitsCost) assert.ok(gasLimit * (maxFeeBaseWei + bid) <= maxTxCostWei, `cost cap holds (case ${i})`);
    const floorFitsNet = expectedProfitWei - gasLimit * (baseFeeWei + minPriorityWei) >= minNetProfitWei;
    if (floorFitsNet && bid > minPriorityWei) {
      assert.ok(expectedProfitWei - gasLimit * (baseFeeWei + bid) >= minNetProfitWei, `net - bid >= minNet (case ${i})`);
    }
  }
});

test("KEEPERS-A config: keepers default to the 500 gwei dynamic ceiling; explicit KEEPER_*_MAX_PRIORITY_GWEI overrides win", () => {
  const base = armedEnv("KEEPER", { keyFile: "/k" });
  const dyn = S.loadEvmLiveConfig(base, keeperDynamicBidSpec(base));
  assert.equal(dyn.ok, true, dyn.problems.join("; "));
  assert.equal(dyn.config.chains.get(1).maxPriorityFeeWei, 500n * GWEI, "blank KEEPER_ETH_MAX_PRIORITY_GWEI -> dynamic ceiling");
  assert.equal(dyn.config.chains.get(1).maxFeeWei, 50n * GWEI, "the base-fee cap is unchanged; a ceiling above it is valid");
  assert.equal(dyn.config.chains.get(1).maxTxCostWei, MAX_TX_COST, "the 0.05 ETH per-transaction cap is unchanged");
  const blank = { ...base, KEEPER_ETH_MAX_PRIORITY_GWEI: "  " };
  assert.equal(S.loadEvmLiveConfig(blank, keeperDynamicBidSpec(blank)).config.chains.get(1).maxPriorityFeeWei, 500n * GWEI);
  const two = { ...base, KEEPER_ETH_MAX_PRIORITY_GWEI: "2" };
  assert.equal(S.loadEvmLiveConfig(two, keeperDynamicBidSpec(two)).config.chains.get(1).maxPriorityFeeWei, 2n * GWEI, "explicit 2 gwei is honoured");
  const perChain = { ...base, KEEPER_MAX_PRIORITY_GWEI_1: "3" };
  assert.equal(S.loadEvmLiveConfig(perChain, keeperDynamicBidSpec(perChain)).config.chains.get(1).maxPriorityFeeWei, 3n * GWEI, "per-chain override wins");
  const baseChain = armedEnv("KEEPER", { keyFile: "/k", chainId: 8453, extra: { KEEPER_SUBMIT_MODE_8453: "sequencer", KEEPER_SEQUENCER_URLS_8453: "https://seq.live.invalid" } });
  assert.equal(S.loadEvmLiveConfig(baseChain, keeperDynamicBidSpec(baseChain)).config.chains.get(8453).maxPriorityFeeWei, 50n * GWEI);
  // the shared defaults of the other four bots are untouched (their pinned signed bytes stay identical)
  assert.deepEqual(S.defaultChainCaps(1), { maxFeeGwei: "60", maxPriorityGwei: "5", minPriorityGwei: "0.01", maxGasLimit: 2_500_000, maxTxCostEth: "0.05" });
  assert.deepEqual(S.defaultChainCaps(8453), { maxFeeGwei: "2", maxPriorityGwei: "0.5", minPriorityGwei: "0", maxGasLimit: 8_000_000, maxTxCostEth: "0.01" });
  // the paper scan plane keeps its PGA advisory cap (2 gwei) when the ceiling is blank
  const paper = loadRunnerConfig({ KEEPER_LIVE_ARMED: "0", KEEPER_ETH_MAX_PRIORITY_GWEI: "" });
  assert.equal(paper.pegKeeper.maxPriorityFeeWei, 2n * GWEI);
});

test("KEEPERS-A end to end: a profitable PegKeeper update signs a tip above 2 gwei within 0.05 ETH; explicit 2 gwei still caps", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
  const { session } = await openKeeperSession(path.join(dir, "a"), mock);
  try {
    const r = (await session.executePlans([pkPlan(mock, { expectedProfitWei: 3n * ETH / 10n })])).results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const sent = S.parseSignedEip1559(mock.bundleTxs().at(-1));
    assert.ok(sent.tx.maxPriorityFeePerGas > 2n * GWEI, `tip ${sent.tx.maxPriorityFeePerGas} must beat the old 2 gwei cap`);
    assert.ok(sent.tx.gasLimit * sent.tx.maxFeePerGas <= MAX_TX_COST, "worst case within 0.05 ETH");
    assert.equal(sent.tx.maxFeePerGas, 20n * GWEI + sent.tx.maxPriorityFeePerGas, "base headroom (2 x 10 gwei) + tip");
    const rec = session.journal(1).record();
    assert.equal(rec.expectedProfitWei, (3n * ETH / 10n).toString(), "the gated profit is journalled");
  } finally {
    session.close();
  }
  const mock2 = createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
  const { session: s2 } = await openKeeperSession(path.join(dir, "b"), mock2, { extra: { KEEPER_ETH_MAX_PRIORITY_GWEI: "2" } });
  try {
    assert.equal((await s2.executePlans([pkPlan(mock2, { expectedProfitWei: 3n * ETH / 10n })])).results[0].outcome, "BROADCAST");
    assert.equal(S.parseSignedEip1559(mock2.bundleTxs().at(-1)).tx.maxPriorityFeePerGas, 2n * GWEI, "explicit KEEPER_ETH_MAX_PRIORITY_GWEI=2 honoured");
  } finally {
    s2.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// KEEPERS-A-2: success that earns nothing
// ---------------------------------------------------------------------------------------------------------------
const pegOpportunity = { keeper: "curve_pegkeeper_v2", poolId: "crvusd-usdc", poolAddress: POOL, action: "SIMULATED_READY", executable: true, rewardDecimals: 18, rewardTokenPriceUsdWad: WAD, estimatedCallerProfitRaw: (50n * WAD).toString(), grossRewardUsdWad: 50n * WAD };

async function openKeeperRunnerLive(dir, mock, fetchImpl) {
  // W68 scan price trust: the plan's block is proven canonical on two distinct signer providers
  const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${LAG_URL}`, ...POOLS } });
  const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
  const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
  const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
  return { live, breaker, config };
}

test("KEEPERS-A-2 repro: a mistyped pool that returns a positive word but pays nothing trips the breaker on the first mined success", () => withDir(async (dir) => {
  // the audit's probe: update() returns 50 LP (simulates as $50 profit) yet the beneficiary's LP balance never moves
  const mock = createMockEvm({ onCall: pegKeeperChain(50n * WAD) });
  const probeLog = [];
  const { live, breaker } = await openKeeperRunnerLive(dir, mock, lagFetch(mock, { balanceAt: () => 7n * WAD, probeLog }));
  try {
    const keepers = { curve_pegkeeper_v2: { baseFeeWei: String(mock.state.baseFeeWei), opportunities: [pegOpportunity] } }; // the scan block's base fee, as the scan reports it
    const r1 = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: blockHashOf(mock.state.headNumber) } });
    assert.equal(r1.broadcast, 1, JSON.stringify(r1.results));
    const probe = live.session.journal(1).record().realizedProbe;
    assert.equal(probe.to, LP.toLowerCase(), "P0: the probe reads the Curve LP token resolved via PegKeeper.pool(), never the PegKeeper");
    // pre-fix: status 0x1 -> recordSuccess only, rolling gas $0, breaker green (30 of these spent 0.64 ETH)
    mock.mine(r1.results[0].txHash, 1, 210_000n, 12n * GWEI);
    await live.session.reconcileAll();
    const b = breaker.check();
    assert.equal(b.ok, false, "post-fix: the success that delivered 0 LP is charged its gas as a net loss");
    assert.match(b.reason, /ROLLING_REVERT_GAS_EXCEEDED|HALT_ACTIVE/);
    assert.ok(b.rollingGasUsdWad >= 7n * WAD, "0.00252 ETH x $3,000 = $7.56 charged");
    assert.equal(live.session.journal(1).record(), null, "the record is still settled exactly once");
    assert.ok(probeLog.length >= 2 && probeLog.every((e) => e.to === LP.toLowerCase()), "every balanceOf probe went to the LP token");
    const r2 = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: blockHashOf(mock.state.headNumber) } });
    assert.equal(r2.broadcast, 0);
    assert.equal(r2.results[0].outcome, "BREAKER", "nothing more is signed");
  } finally {
    live.close();
  }
}));

test("KEEPERS-A-2: a winning streak (realised reward above gas) is never charged and never trips", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: pegKeeperChain(50n * WAD) });
  const minedBlocks = []; // each mined update pays 50 LP to the beneficiary in its block
  const balanceAt = (n) => 50n * WAD * BigInt(minedBlocks.filter((b) => b <= n).length);
  const { live, breaker } = await openKeeperRunnerLive(dir, mock, lagFetch(mock, { balanceAt }));
  try {
    const keepers = { curve_pegkeeper_v2: { baseFeeWei: String(mock.state.baseFeeWei), opportunities: [pegOpportunity] } }; // the scan block's base fee, as the scan reports it
    for (let i = 0; i < 6; i++) {
      const r = await live.execute({ scanHeads: new Map([[1, mock.state.headNumber]]), keepers, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: mock.state.headNumber, hash: blockHashOf(mock.state.headNumber) } });
      assert.equal(r.broadcast, 1, `win ${i}: ${JSON.stringify(r.results)}`);
      minedBlocks.push(mock.state.headNumber + 1n);
      mock.mine(r.results[0].txHash, 1, 210_000n, 12n * GWEI);
      await live.session.reconcileAll();
      mock.state.headNumber += 1n;
      const b = breaker.check();
      assert.equal(b.ok, true, `win ${i} must not trip: ${b.reason}`);
      assert.equal(b.consecutiveReverts, 0);
      assert.equal(b.rollingGasUsdWad, 0n, "winners add no loss");
    }
  } finally {
    live.close();
  }
}));

test("KEEPERS-A-2: an unreadable realised reward neither charges nor resets the streak; plans without a probe keep the old accounting", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  const failing = async (url, init) => {
    const body = JSON.parse(init.body);
    // only the historical reward probe (no `from`) fails; the signer's head-pinned simulation (W68 round 6) is served
    if (body.method === "eth_call" && body.params[1] !== "latest" && !body.params[0]?.from) return reply(body.id, { error: { code: -32000, message: "header not found" } });
    return mock.fetchImpl(url, init);
  };
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl: failing });
  try {
    const probe = { to: LP, data: `${SEL_BALANCE_OF}${mock.signer.address.slice(2).toLowerCase().padStart(64, "0")}`, scaleNum: 1n, scaleDen: 1n };
    const a = (await session.executePlans([pkPlan(mock, { realizedProbe: probe })])).results[0];
    mock.mine(a.txHash, 1);
    await session.reconcileAll();
    assert.deepEqual(breaker.log, [], "unknown realised reward: no charge, no streak reset");
    assert.ok(events.some((e) => e.type === "LIVE_TX_REALIZED_UNKNOWN"));
    const b = (await session.executePlans([pkPlan(mock)])).results[0];
    mock.mine(b.txHash, 1);
    await session.reconcileAll();
    assert.deepEqual(breaker.log, [["success", null]], "no probe -> recordSuccess exactly as before");
    // a malformed probe is refused before signing
    const bad = (await session.executePlans([pkPlan(mock, { realizedProbe: { ...probe, scaleDen: 0n } })])).results[0];
    assert.equal(bad.outcome, "PLAN_INVALID");
    assert.match(bad.reason, /^REALIZED_PROBE_INVALID/);
  } finally {
    session.close();
  }
}));

test("KEEPERS-A-2: keeper plans carry realised-reward probes (PegKeeper LP balance; Sky vat.dai only with a configured Vat)", () => {
  const ben = A(0xbe);
  const eth = 2_000n * WAD;
  const plans = [
    { id: "curve_pegkeeper_v2:crvusd-usdc", source: "curve_pegkeeper_v2", to: POOL },
    { id: "sky_dog_bark:ETH-A:0x1", source: "sky_dog_bark", to: A(0x700) },
    { id: "sky_clipper_take:x", source: "sky_clipper_take", to: A(0x800) },
  ];
  const keepers = { curve_pegkeeper_v2: { opportunities: [pegOpportunity] } };
  const lpTokenFor = new Map([[POOL.toLowerCase(), LP.toLowerCase()]]);
  assert.equal(attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth })[0].realizedProbe, undefined, "P0: no resolved LP token -> unprobed");
  const self = attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth, lpTokenFor: new Map([[POOL.toLowerCase(), POOL.toLowerCase()]]) });
  assert.equal(self[0].realizedProbe, undefined, "P0: an LP token equal to the PegKeeper is refused (never balanceOf on the PegKeeper)");
  const noVat = attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth, lpTokenFor });
  assert.equal(noVat[0].realizedProbe.to, LP.toLowerCase());
  assert.notEqual(noVat[0].realizedProbe.to, POOL.toLowerCase());
  assert.equal(noVat[0].realizedProbe.data, `${SEL_BALANCE_OF}${ben.slice(2).padStart(64, "0")}`);
  // 50 LP at $1 and $2,000 ETH = 0.025 ETH
  assert.equal((50n * WAD * noVat[0].realizedProbe.scaleNum) / noVat[0].realizedProbe.scaleDen, 25n * ETH / 1_000n);
  assert.equal(noVat[1].realizedProbe, undefined, "no Vat configured -> no Sky probe");
  assert.equal(noVat[2].realizedProbe, undefined, "takes pay the callee, not the beneficiary");
  const vat = A(0x7a7);
  const withVat = attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth, vatAddress: vat, lpTokenFor });
  const p = withVat[1].realizedProbe;
  assert.equal(p.to, vat.toLowerCase());
  assert.equal(p.data, `${S.functionSelector("dai(address)")}${ben.slice(2).padStart(64, "0")}`);
  // 250 DAI in rad (1e45) at $2,000 ETH = 0.125 ETH
  assert.equal((250n * 10n ** 45n * p.scaleNum) / p.scaleDen, 125n * ETH / 1_000n);
  assert.doesNotThrow(() => S.normalizeRealizedProbe(p));
});

// ---------------------------------------------------------------------------------------------------------------
// KEEPERS-A-3: lagging / load-balanced read RPC
// ---------------------------------------------------------------------------------------------------------------
test("KEEPERS-A-3 repro: a revert hidden by the lagging primary RPC is found on the healthy one and charged gasUsed x effectiveGasPrice", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  let lag = false;
  const fetchImpl = lagFetch(mock, { hide: { lag: () => lag, all: () => false } });
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra: { KEEPER_LIVE_RPC_URLS_1: `${LAG_URL},${RPC_URL}` } });
  try {
    const a = (await session.executePlans([pkPlan(mock)])).results[0];
    assert.equal(a.outcome, "BROADCAST");
    lag = true;
    mock.mine(a.txHash, 0, 200_000n, 11n * GWEI); // reverted on chain, nonce advanced
    // precondition of the audit probe: the failover client (lagging backend first) sees no receipt but the new nonce
    const failover = S.createLiveReadRpc([LAG_URL, RPC_URL], { fetchImpl });
    assert.equal(await failover.call("eth_getTransactionReceipt", [a.txHash]), null);
    assert.equal(BigInt(await failover.call("eth_getTransactionCount", [mock.signer.address, "latest"])), 1n);
    const out = await session.reconcileAll();
    assert.equal(out[1].state, "MINED_REVERTED", "pre-fix this settled as NONCE_CONSUMED_BY_OTHER, uncharged");
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 200_000n * 11n * GWEI]]);
    assert.ok(events.some((e) => e.type === "LIVE_TX_REVERTED"));
    assert.ok(!events.some((e) => e.type === "LIVE_NONCE_CONSUMED_BY_OTHER"));
    const next = (await session.executePlans([pkPlan(mock)])).results[0];
    assert.equal(next.outcome, "BROADCAST", "the mark moved past our own mined nonce: no FOREIGN_NONCE block");
    assert.equal(next.nonce, 1);
  } finally {
    session.close();
  }
}));

test("KEEPERS-A-3: no endpoint shows the receipt -> UNKNOWN_OUTCOME charged at the worst case (fail closed); repeats trip the streak", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const kb = createKeeperBreaker({ statePath: path.join(dir, "breaker.json"), haltPath: path.join(dir, "HALT"), maxRollingGasUsd: "1000000" });
  const charges = [];
  const breaker = {
    check: () => kb.check(),
    recordRevert: (x) => {
      charges.push([x.outcome, x.gasCostWei]);
      kb.recordRevert({ gasUsdWad: 0n, reason: x.outcome });
    },
    recordSuccess: () => kb.recordSuccess(),
  };
  const fetchImpl = lagFetch(mock, { hide: { lag: () => true, all: () => true } });
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra: { KEEPER_LIVE_RPC_URLS_1: `${LAG_URL},${RPC_URL}` } });
  const markFile = S.nonceMarkPath(path.join(dir, "state"), 1, mock.signer.address);
  try {
    for (let i = 0; i < 3; i++) {
      const r = (await session.executePlans([pkPlan(mock, { id: `pk${i}` })])).results[0];
      assert.equal(r.outcome, "BROADCAST", `round ${i}: ${JSON.stringify(r)}`);
      mock.mine(r.txHash, 0); // lands (reverted) but every endpoint withholds the receipt
      const out = await session.reconcileAll();
      assert.equal(out[1].state, "NONCE_CONSUMED_BY_OTHER");
      assert.equal(out[1].chargedWei, (BigInt(r.gasLimit) * BigInt(r.maxFeePerGas)).toString(), "worst case gasLimit x maxFeePerGas");
      assert.equal(session.journal(1).record(), null, "settled, never resent");
      if (i < 2) {
        assert.equal(kb.check().ok, true);
        fs.rmSync(markFile); // the operator checked the wallet (FOREIGN_NONCE otherwise blocks the next send)
      }
    }
    assert.deepEqual(charges.map((c) => c[0]), ["UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME"]);
    const b = kb.check();
    assert.equal(b.ok, false, "three consumed-by-other in a row trip the breaker");
    assert.match(String(b.tripped), /MAX_CONSECUTIVE_REVERTS_EXCEEDED/);
    assert.ok(events.filter((e) => e.type === "LIVE_NONCE_CONSUMED_BY_OTHER").every((e) => BigInt(e.chargedWei) > 0n));
    assert.equal((await session.executePlans([pkPlan(mock)])).results[0].outcome, "BREAKER");
  } finally {
    session.close();
  }
}));

// ---------------------------------------------------------------------------------------------------------------
// PR #674 review: strict route / owner-row chainId
// ---------------------------------------------------------------------------------------------------------------
test("PR #674 nit: an Euler route or owner-row chainId of true / [1] / {} / 1.5 / '0x1' is CALL_POLICY_INVALID; 1 and '1' still work", () => {
  const VAULT = A(0xa11);
  const COL = A(0xc01);
  const cfg = { prefix: "HIDDEN_EDGES", chains: new Map([[1, { chainId: 1 }]]) };
  const policy = (chainId) => S.buildEvmCallPolicy({
    config: cfg,
    env: { EULER_EVC: A(0xe0c), HIDDEN_EDGES_EULER_ROUTES_JSON: JSON.stringify({ [VAULT]: { chainId, collaterals: [COL], items: [] } }) },
  });
  for (const bad of [true, [1], { id: 1 }, 1.5, "0x1", 0, -1, "", null]) {
    assert.throws(() => policy(bad), (e) => e instanceof S.LiveSignerError && e.code === "CALL_POLICY_INVALID", JSON.stringify(bad));
  }
  assert.doesNotThrow(() => policy(1));
  assert.doesNotThrow(() => policy("1"));
  const keeperCfg = { prefix: "KEEPER", chains: new Map([[1, { chainId: 1 }]]) };
  const row = (chainId) => S.buildEvmCallPolicy({ config: keeperCfg, env: { KEEPER_ALLOWED_CALLS_JSON: JSON.stringify([{ chainId, to: A(0x123), selector: "0x12345678", maxValueWei: "0" }]) } });
  for (const bad of [true, [1], 2.5]) assert.throws(() => row(bad), (e) => e.code === "CALL_POLICY_INVALID", JSON.stringify(bad));
  assert.doesNotThrow(() => row(1));
});

test("P0 #2: the armed plane still arms through resolveLiveArming(env, keeperLiveSpec(env)), now the dynamic opt-in spec", () => {
  const src = fs.readFileSync(new URL("../../keeper_runner.mjs", import.meta.url), "utf8");
  assert.ok(src.includes("resolveLiveArming(env, keeperLiveSpec(env))"), "the guard string tests/test_wave58_evm_live_signers.py pins");
  assert.ok(src.includes("const keeperLiveSpec = keeperDynamicBidSpec;"));
  const env = armedEnv("KEEPER", { keyFile: "/k" });
  assert.equal(S.loadEvmLiveConfig(env, keeperDynamicBidSpec(env)).config.chains.get(1).maxFeeCapsBaseOnly, true, "keepers opt into the base-fee-only max fee");
  assert.equal(S.loadEvmLiveConfig(env, keeperLiveSpec(env)).config.chains.get(1).maxFeeCapsBaseOnly, false, "the plain spec stays inclusive");
});

test("the keepers live spec stays disarmed by default and keeperLiveSpec itself is unchanged", () => {
  assert.deepEqual(S.resolveLiveArming({}, keeperDynamicBidSpec({})), { armed: false, config: null });
  assert.deepEqual(S.resolveLiveArming({ KEEPER_LIVE_ARMED: "0" }, keeperDynamicBidSpec({})), { armed: false, config: null });
  assert.equal(keeperLiveSpec({}).capDefaults(1).maxPriorityGwei, "2", "the shared spec keeps its value; the runner wraps it");
});

// ---------------------------------------------------------------------------------------------------------------
// Review round 1 (PR #703): P0 #1 LP resolution, P1 #3 inclusive cap, P1 #4 lagging RPC, P2 #5 hint, P2 #6 fee mode
// checks, P2 #7 settle retry
// ---------------------------------------------------------------------------------------------------------------
test("P0 #1: PegKeeper LP token resolution: explicit lpTokenAddress wins, else pool(); the PegKeeper itself / garbage / reverts stay unresolved", async () => {
  const OTHER_PK = A(0x9002);
  const calls = [];
  const ethCall = async ({ to, data }) => {
    calls.push([to, data]);
    if (to === POOL.toLowerCase()) return `0x${wordAddr(LP)}`;
    if (to === OTHER_PK.toLowerCase()) return `0x${wordAddr(OTHER_PK)}`; // names itself: refused
    throw new Error("execution reverted");
  };
  const map = await resolvePegKeeperLpTokens({ pools: [], pegKeepers: [POOL, OTHER_PK, A(0x9003)], ethCall });
  assert.equal(map.get(POOL.toLowerCase()), LP.toLowerCase());
  assert.equal(map.has(OTHER_PK.toLowerCase()), false);
  assert.equal(map.has(A(0x9003)), false);
  assert.ok(calls.every(([, d]) => d === SEL_POOL));
  const explicitLp = A(0x5555);
  const cached = await resolvePegKeeperLpTokens({
    pools: [{ address: POOL, lpTokenAddress: explicitLp }, { address: OTHER_PK, lpTokenAddress: OTHER_PK }],
    pegKeepers: [POOL], ethCall: () => assert.fail("explicit config needs no call"),
  });
  assert.equal(cached.get(POOL.toLowerCase()), explicitLp.toLowerCase(), "explicit lpTokenAddress wins");
  assert.equal(cached.has(OTHER_PK.toLowerCase()), false, "an lpTokenAddress equal to the PegKeeper is ignored");
  const garbage = await resolvePegKeeperLpTokens({ pegKeepers: [POOL], ethCall: async () => `0x${"f".repeat(64)}` });
  assert.equal(garbage.size, 0, "a non-address word is ignored");
});

test("P0 #1: balanceOf on the PegKeeper reverts in the harness, so a mis-targeted probe can never pass as a reading", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  const probeLog = [];
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl: lagFetch(mock, { balanceAt: () => 0n, probeLog }) });
  try {
    const ben = mock.signer.address.slice(2).toLowerCase().padStart(64, "0");
    const wrong = { to: POOL, data: `${SEL_BALANCE_OF}${ben}`, scaleNum: 1n, scaleDen: 1n };
    const a = (await session.executePlans([pkPlan(mock, { realizedProbe: wrong })])).results[0];
    mock.mine(a.txHash, 1);
    await session.reconcileAll();
    assert.ok(probeLog.length > 0 && probeLog.every((e) => e.to === POOL.toLowerCase()));
    assert.deepEqual(breaker.log, [], "the PegKeeper has no balanceOf: the reading is unknown, never a $0 'win'");
    assert.ok(events.some((e) => e.type === "LIVE_TX_REALIZED_UNKNOWN"));
  } finally {
    session.close();
  }
}));

const TESTBOT = { botId: "testbot", prefix: "TESTBOT", armedKey: "TESTBOT_LIVE_ARMED", defaultChainIds: [1], requiresV3: () => false };
const testbotSpec = () => TESTBOT;
const testbotCalls = { TESTBOT_ALLOWED_CALLS_JSON: JSON.stringify([{ to: POOL, selector: S.POLICY_SELECTORS.pegKeeperUpdate, maxValueWei: "0" }]) };
/** univ4_fluid_bot narrows the session copy per cycle: maxFeeWei = feeCapWei, maxTxCostWei = gasUnits x feeCapWei. */
const reserve = (feeCapWei, gasUnits, rollupFeeRoomWei = 0n) => (cfg) => ({ ...cfg, chains: new Map([...cfg.chains].map(([id, c]) => [id, { ...c, maxFeeWei: feeCapWei, maxTxCostWei: gasUnits * feeCapWei + rollupFeeRoomWei }])) });

test("P1 #3: bots that do not opt in keep the inclusive cap: ETH high-base-fee reservation signs with maxFeePerGas <= feeCap", () => withDir(async (dir) => {
  // 2 x 25 gwei base >= the 50 gwei reservation; the base-fee-only rule would leave no room and refuse TX_COST_ABOVE_CAP
  const mock = createMockEvm({ baseFeeWei: 25n * GWEI, onCall: () => ({ result: `0x${word(1n)}` }) });
  const { session, config } = await openKeeperSession(dir, mock, { prefix: "TESTBOT", spec: testbotSpec, extra: testbotCalls, mapConfig: reserve(50n * GWEI, 300_000n) });
  try {
    assert.equal(config.chains.get(1).maxFeeCapsBaseOnly, false);
    const r = (await session.executePlans([pkPlan(mock, { expectedProfitWei: 3n * ETH / 10n })])).results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const tx = S.parseSignedEip1559(mock.bundleTxs().at(-1)).tx;
    assert.equal(tx.maxFeePerGas, 50n * GWEI, "never above the reserved fee cap");
    assert.equal(tx.maxPriorityFeePerGas, 5n * GWEI, "the shared 5 gwei default ceiling, exactly as before");
    assert.ok(tx.gasLimit * tx.maxFeePerGas <= 300_000n * 50n * GWEI, "within the reserved cost");
  } finally {
    session.close();
  }
}));

test("P1 #3: an L2 reservation (min tip 0) keeps a positive tip under the inclusive cap", () => withDir(async (dir) => {
  const mock = createMockEvm({ chainId: 8453, baseFeeWei: 9n * GWEI / 10n, onCall: () => ({ result: `0x${word(1n)}` }) });
  const extra = { ...testbotCalls, TESTBOT_SUBMIT_MODE_8453: "sequencer", TESTBOT_SEQUENCER_URLS_8453: SEQUENCER_URL };
  const spec = () => ({ ...TESTBOT, defaultChainIds: [8453] });
  // W68: on a rollup the reservation must also hold the L1 data fee (the mock oracle's 1 wei, carried one block = 2 wei);
  // gasUnits x feeCap alone leaves no room for it and is refused TX_COST_ABOVE_CAP (w68_rollup_l1_fee.test.mjs)
  const { session } = await openKeeperSession(dir, mock, { prefix: "TESTBOT", chainId: 8453, spec, extra, mapConfig: reserve(18n * GWEI / 10n, 300_000n, 2n) });
  try {
    const r = (await session.executePlans([{ ...pkPlan(mock), chainId: 8453 }])).results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    const sent = mock.state.sequencerLog.at(-1).tx;
    assert.equal(sent.maxPriorityFeePerGas, GWEI / 2n, "the tip is not crushed to 0");
    assert.ok(sent.maxFeePerGas <= 18n * GWEI / 10n, "maxFeePerGas <= the reserved fee cap");
  } finally {
    session.close();
  }
}));

test("P2 #6: config / window checks follow the fee mode (inclusive: min tip and ceiling <= max fee; base-only: base fee alone)", () => withDir(async (dir) => {
  const inclusive = (extra) => S.loadEvmLiveConfig(armedEnv("TESTBOT", { keyFile: "/k", extra }), TESTBOT).problems;
  assert.ok(inclusive({ TESTBOT_MAX_FEE_GWEI_1: "60", TESTBOT_MAX_PRIORITY_GWEI_1: "100" }).some((p) => /max priority fee exceeds max fee/.test(p)));
  assert.ok(inclusive({ TESTBOT_MAX_FEE_GWEI_1: "60", TESTBOT_MAX_PRIORITY_GWEI_1: "100", TESTBOT_MIN_PRIORITY_GWEI_1: "70" }).some((p) => /min priority fee exceeds max fee/.test(p)));
  const kEnv = armedEnv("KEEPER", { keyFile: "/k", extra: { KEEPER_MIN_PRIORITY_GWEI_1: "55" } });
  assert.deepEqual(S.loadEvmLiveConfig(kEnv, keeperDynamicBidSpec(kEnv)).problems, [], "base-only: a 55 gwei min tip over the 50 gwei base cap is valid");
  // base-only window check ignores the min tip: a 47.5 gwei window base <= 50 signs even with a 5 gwei min tip
  const mock = createMockEvm({ baseFeeWei: 37_500_000_000n, onCall: () => ({ result: `0x${word(1n)}` }) });
  const { session } = await openKeeperSession(dir, mock, { extra: { KEEPER_MIN_PRIORITY_GWEI_1: "5" } });
  try {
    const r = (await session.executePlans([pkPlan(mock, { expectedProfitWei: 3n * ETH / 10n })])).results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
    mock.mine(r.txHash, 1);
    mock.state.baseFeeWei = 45n * GWEI; // window 56.95 gwei > 50: refused
    const r2 = (await session.executePlans([pkPlan(mock, { id: "pk2", expectedProfitWei: 3n * ETH / 10n })])).results[0];
    assert.equal(r2.outcome, "GAS_CAP", JSON.stringify(r2));
    assert.match(r2.reason, /BASE_FEE_ABOVE_CAP/);
  } finally {
    session.close();
  }
}));

test("P1 #4a: receipt only on the healthy secondary -> the reward is read THERE, pinned to the receipt's block hash, and a 0-reward success is charged", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  let lag = false;
  const probeLog = [];
  const fetchImpl = lagFetch(mock, { hide: { lag: () => lag, all: () => false }, lagNoHistory: () => lag, balanceAt: () => 9n, probeLog });
  const { session } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra: { KEEPER_LIVE_RPC_URLS_1: `${LAG_URL},${RPC_URL}` } });
  try {
    const ben = mock.signer.address.slice(2).toLowerCase().padStart(64, "0");
    const a = (await session.executePlans([pkPlan(mock, { realizedProbe: { to: LP, data: `${SEL_BALANCE_OF}${ben}`, scaleNum: 1n, scaleDen: 1n } })])).results[0];
    lag = true;
    mineWithHash(mock, a.txHash, 1, 210_000n, 12n * GWEI);
    const bn = mock.state.headNumber + 1n;
    const out = await session.reconcileAll();
    assert.equal(out[1].state, "MINED_SUCCESS_NET_LOSS", JSON.stringify(out[1]));
    assert.deepEqual(breaker.log, [["revert", "SUCCESS_NET_LOSS", 210_000n * 12n * GWEI]]);
    assert.ok(probeLog.length === 2 && probeLog.every((e) => e.host === "rpc.live.invalid" && typeof e.tag === "object"), "read on the serving endpoint by EIP-1898 block hash");
    assert.deepEqual(probeLog.map((e) => e.tag.blockHash).sort(), [blockHashOf(bn - 1n), blockHashOf(bn)].sort(), "the receipt's block and its parent");
  } finally {
    session.close();
  }
}));

test("P1 #4a: a block-hash mismatch (reorged / other fork) is never trusted: the reward stays unknown, nothing charged", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  const fetchImpl = lagFetch(mock, { balanceAt: () => 0n, blockHashOverride: (n) => `0x${(BigInt(n) + 0xdead_0000n).toString(16).padStart(64, "0")}` });
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl });
  try {
    const ben = mock.signer.address.slice(2).toLowerCase().padStart(64, "0");
    const a = (await session.executePlans([pkPlan(mock, { realizedProbe: { to: LP, data: `${SEL_BALANCE_OF}${ben}`, scaleNum: 1n, scaleDen: 1n } })])).results[0];
    mineWithHash(mock, a.txHash, 1);
    await session.reconcileAll();
    assert.deepEqual(breaker.log, []);
    assert.ok(events.some((e) => e.type === "LIVE_TX_REALIZED_UNKNOWN"));
  } finally {
    session.close();
  }
}));

test("P1 #4b: stale nonce + null receipt on the lagging primary past the bundle window -> fan-out finds the revert (not EXPIRED_UNMINED)", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  let lag = false;
  const fetchImpl = lagFetch(mock, { hide: { lag: () => lag, all: () => false }, staleNonce: () => (lag ? 0n : null) });
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra: { KEEPER_LIVE_RPC_URLS_1: `${LAG_URL},${RPC_URL}` } });
  try {
    const a = (await session.executePlans([pkPlan(mock)])).results[0];
    lag = true;
    mock.mine(a.txHash, 0, 200_000n, 11n * GWEI);
    mock.state.headNumber += 10n; // the bundle window has long passed
    const out = await session.reconcileAll();
    assert.equal(out[1].state, "MINED_REVERTED", JSON.stringify(out[1]));
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 200_000n * 11n * GWEI]]);
    assert.ok(!events.some((e) => e.type === "LIVE_TX_EXPIRED_UNMINED"));
  } finally {
    session.close();
  }
}));

test("P1 #4b: a non-expiring record past dropAfterMs -> fan-out before DROPPED_UNKNOWN", () => withDir(async (dir) => {
  let t = 1_800_000_000_000;
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }), now: () => t }); // W68 round 8: head stamped on the test clock
  const breaker = recordingBreaker();
  let lag = false;
  const fetchImpl = lagFetch(mock, { hide: { lag: () => lag, all: () => false }, staleNonce: () => (lag ? 0n : null) });
  const extra = { KEEPER_LIVE_RPC_URLS_1: `${LAG_URL},${RPC_URL}`, KEEPER_SUBMIT_MODE_1: "sequencer", KEEPER_SEQUENCER_URLS_1: SEQUENCER_URL };
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra, now: () => t });
  try {
    const a = (await session.executePlans([pkPlan(mock)])).results[0];
    assert.equal(a.outcome, "BROADCAST", JSON.stringify(a));
    lag = true;
    mock.mine(a.txHash, 0, 200_000n, 11n * GWEI);
    t += 600_000;
    const out = await session.reconcileAll();
    assert.equal(out[1].state, "MINED_REVERTED", JSON.stringify(out[1]));
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 200_000n * 11n * GWEI]]);
    assert.ok(!events.some((e) => e.type === "LIVE_TX_DROPPED_UNKNOWN"));
  } finally {
    session.close();
  }
}));

test("P1 #4b: a revert seen only after EXPIRED_UNMINED is charged once on heal; an UNKNOWN_OUTCOME-charged hash is never charged twice", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  let hideAll = false;
  let stale = false;
  const fetchImpl = lagFetch(mock, { hide: { lag: () => hideAll, all: () => hideAll }, staleNonce: () => (stale ? mock.state.nonce - 1n : null) });
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl, extra: { KEEPER_LIVE_RPC_URLS_1: LAG_URL } });
  try {
    const a = (await session.executePlans([pkPlan(mock)])).results[0];
    assert.equal(a.outcome, "BROADCAST", JSON.stringify(a));
    hideAll = true;
    stale = true;
    mock.mine(a.txHash, 0, 200_000n, 11n * GWEI); // lands reverted; every endpoint is blind (stale nonce, no receipt)
    mock.state.headNumber += 10n;
    assert.equal((await session.reconcileAll())[1].state, "EXPIRED_UNMINED");
    assert.deepEqual(breaker.log, [], "nothing visible yet");
    hideAll = false;
    stale = false; // the endpoints catch up: nonce 1, our reverted receipt
    const b = (await session.executePlans([pkPlan(mock, { id: "pk2" })])).results[0];
    assert.equal(b.outcome, "BROADCAST", JSON.stringify(b));
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 200_000n * 11n * GWEI]], "the late revert is charged exactly once");
    assert.ok(events.some((e) => e.type === "LIVE_NONCE_MARK_HEALED"));
    // UNKNOWN_OUTCOME charged at the worst case, then the receipt shows up reverted: no second charge on heal
    hideAll = true;
    mock.mine(b.txHash, 0, 200_000n, 11n * GWEI);
    assert.equal((await session.reconcileAll())[1].state, "NONCE_CONSUMED_BY_OTHER");
    assert.equal(breaker.log.length, 2);
    assert.equal(breaker.log[1][1], "UNKNOWN_OUTCOME");
    hideAll = false;
    const c = (await session.executePlans([pkPlan(mock, { id: "pk3" })])).results[0];
    assert.equal(c.outcome, "BROADCAST", JSON.stringify(c));
    assert.equal(breaker.log.length, 2, "healing an already-charged hash charges nothing more");
  } finally {
    session.close();
  }
}));

test("P2 #5: a priority hint is clamped to the profit budget (net - bid >= minNetProfitWei) instead of failing NET_BELOW_MIN", () => withDir(async (dir) => {
  const gasLimit = 300_000n;
  const args = { expectedProfitWei: 10n ** 16n, gasLimit, baseFeeWei: 12n * GWEI, minPriorityWei: GWEI / 100n, maxPriorityWei: 500n * GWEI, bidBps: 5_000, maxTxCostWei: MAX_TX_COST, maxFeeBaseWei: 24n * GWEI, minNetProfitWei: 10n ** 15n };
  const bid = S.computePriorityBid({ ...args, hintWei: 400n * GWEI });
  assert.ok(bid < 400n * GWEI);
  assert.ok(args.expectedProfitWei - gasLimit * (args.baseFeeWei + bid) >= args.minNetProfitWei, "postcondition holds with a hint");
  assert.equal(bid, (args.expectedProfitWei - gasLimit * args.baseFeeWei - args.minNetProfitWei) / gasLimit);
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const { session } = await openKeeperSession(dir, mock, { extra: { KEEPER_MIN_NET_PROFIT_WEI_1: (10n ** 15n).toString() } });
  try {
    const r = (await session.executePlans([{ ...pkPlan(mock), priorityFeeHintWei: 400n * GWEI }])).results[0];
    assert.equal(r.outcome, "BROADCAST", JSON.stringify(r));
  } finally {
    session.close();
  }
}));

test("P2 #7: a transient SETTLE_FAILED never charges the breaker twice (same session, and after a restart)", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(1n)}` }) });
  const breaker = recordingBreaker();
  let failSettle = false;
  const fsImpl = {
    ...fs,
    rmSync: (f, o) => {
      if (failSettle && String(f).includes("live_pending_tx_")) throw new Error("EBUSY");
      return fs.rmSync(f, o);
    },
  };
  let { session } = await openKeeperSession(dir, mock, { breaker, fsImpl });
  try {
    const a = (await session.executePlans([pkPlan(mock)])).results[0];
    mock.mine(a.txHash, 0, 200_000n, 11n * GWEI);
    failSettle = true;
    assert.equal((await session.reconcileAll())[1].state, "SETTLE_FAILED");
    assert.equal((await session.reconcileAll())[1].state, "SETTLE_FAILED");
    assert.equal(breaker.log.length, 1, "retries in the same session charge nothing more");
    session.close();
    ({ session } = await openKeeperSession(dir, mock, { breaker, fsImpl })); // restart: the startup reconcile still fails
    assert.equal(breaker.log.length, 1, "the journal's breakerCharged flag survives the restart");
    failSettle = false;
    assert.equal((await session.reconcileAll())[1].state, "MINED_REVERTED");
    assert.equal(session.journal(1).record(), null);
    assert.deepEqual(breaker.log, [["revert", "REVERTED", 200_000n * 11n * GWEI]]);
  } finally {
    session.close();
  }
}));
