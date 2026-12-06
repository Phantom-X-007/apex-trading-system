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
import { attachKeeperRealizedProbes, keeperDynamicBidSpec, loadRunnerConfig, openKeeperLive } from "../../keeper_runner.mjs";
import { createKeeperBreaker } from "../../evm_rpc.mjs";
import { GWEI, RPC_URL, armedEnv, createMockEvm, tempDir, word, writeKeyFile } from "./live_harness.mjs";

const A = (n) => `0x${BigInt(n).toString(16).padStart(40, "0")}`;
const WAD = 10n ** 18n;
const ETH = WAD;
const POOL = A(0x9001);
const POOLS = { KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([{ address: POOL }]) };
const SEL_BALANCE_OF = S.functionSelector("balanceOf(address)");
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
 * Wrap the mock chain: `lag.live.invalid` is a lagging backend that serves the same chain (nonce, head, calls) but
 * returns null for receipts while `hide.lag()` is true; `hide.all()` withholds receipts on every endpoint.
 * `balanceAt(blockTag)` answers block-tagged balanceOf probes (the realised-reward read).
 */
function lagFetch(mock, { hide = { lag: () => false, all: () => false }, balanceAt = null } = {}) {
  return async (url, init) => {
    const host = new URL(url).host;
    const isRead = host === "lag.live.invalid" || host === "rpc.live.invalid";
    if (isRead) {
      const body = JSON.parse(init.body);
      if (body.method === "eth_getTransactionReceipt" && (hide.all() || (host === "lag.live.invalid" && hide.lag()))) return reply(body.id, { result: null });
      if (body.method === "eth_call" && balanceAt && String(body.params?.[0]?.data ?? "").startsWith(SEL_BALANCE_OF) && body.params[1] !== "latest") {
        return reply(body.id, { result: `0x${word(balanceAt(body.params[1]))}` });
      }
      return mock.fetchImpl(RPC_URL, init);
    }
    return mock.fetchImpl(url, init);
  };
}

async function openKeeperSession(dir, mock, { extra = {}, breaker, fetchImpl = mock.fetchImpl, spec = keeperDynamicBidSpec } = {}) {
  fs.mkdirSync(dir, { recursive: true });
  const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { ...POOLS, ...extra } });
  const arming = S.resolveLiveArming(env, spec(env));
  const events = [];
  const session = await S.openEvmLiveSession({
    config: arming.config, env, stateDir: path.join(dir, "state"),
    deps: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [], breaker, onEvent: (e) => events.push(e) },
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
  const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state"), ...POOLS } });
  const config = loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
  const breaker = createKeeperBreaker({ statePath: config.breakerStatePath, haltPath: config.haltPath });
  const live = await openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
  return { live, breaker, config };
}

test("KEEPERS-A-2 repro: a mistyped pool that returns a positive word but pays nothing trips the breaker on the first mined success", () => withDir(async (dir) => {
  // the audit's probe: update() returns 50 LP (simulates as $50 profit) yet the beneficiary's LP balance never moves
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
  const { live, breaker } = await openKeeperRunnerLive(dir, mock, lagFetch(mock, { balanceAt: () => 7n * WAD }));
  try {
    const keepers = { curve_pegkeeper_v2: { opportunities: [pegOpportunity] } };
    const r1 = await live.execute({ keepers, ethPriceUsdWad: 3_000n * WAD });
    assert.equal(r1.broadcast, 1, JSON.stringify(r1.results));
    assert.ok(live.session.journal(1).record().realizedProbe, "the realised-reward probe is journalled with the transaction");
    // pre-fix: status 0x1 -> recordSuccess only, rolling gas $0, breaker green (30 of these spent 0.64 ETH)
    mock.mine(r1.results[0].txHash, 1, 210_000n, 12n * GWEI);
    await live.session.reconcileAll();
    const b = breaker.check();
    assert.equal(b.ok, false, "post-fix: the success that delivered 0 LP is charged its gas as a net loss");
    assert.match(b.reason, /ROLLING_REVERT_GAS_EXCEEDED|HALT_ACTIVE/);
    assert.ok(b.rollingGasUsdWad >= 7n * WAD, "0.00252 ETH x $3,000 = $7.56 charged");
    assert.equal(live.session.journal(1).record(), null, "the record is still settled exactly once");
    const r2 = await live.execute({ keepers, ethPriceUsdWad: 3_000n * WAD });
    assert.equal(r2.broadcast, 0);
    assert.equal(r2.results[0].outcome, "BREAKER", "nothing more is signed");
  } finally {
    live.close();
  }
}));

test("KEEPERS-A-2: a winning streak (realised reward above gas) is never charged and never trips", () => withDir(async (dir) => {
  const mock = createMockEvm({ onCall: () => ({ result: `0x${word(50n * WAD)}` }) });
  const minedBlocks = []; // each mined update pays 50 LP to the beneficiary in its block
  const balanceAt = (tag) => 50n * WAD * BigInt(minedBlocks.filter((b) => b <= BigInt(tag)).length);
  const { live, breaker } = await openKeeperRunnerLive(dir, mock, lagFetch(mock, { balanceAt }));
  try {
    const keepers = { curve_pegkeeper_v2: { opportunities: [pegOpportunity] } };
    for (let i = 0; i < 6; i++) {
      const r = await live.execute({ keepers, ethPriceUsdWad: 3_000n * WAD });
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
    if (body.method === "eth_call" && body.params[1] !== "latest") return reply(body.id, { error: { code: -32000, message: "header not found" } });
    return mock.fetchImpl(url, init);
  };
  const { session, events } = await openKeeperSession(dir, mock, { breaker, fetchImpl: failing });
  try {
    const probe = { to: POOL, data: `${SEL_BALANCE_OF}${mock.signer.address.slice(2).toLowerCase().padStart(64, "0")}`, scaleNum: 1n, scaleDen: 1n };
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
  const noVat = attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth });
  assert.equal(noVat[0].realizedProbe.to, POOL.toLowerCase());
  assert.equal(noVat[0].realizedProbe.data, `${SEL_BALANCE_OF}${ben.slice(2).padStart(64, "0")}`);
  // 50 LP at $1 and $2,000 ETH = 0.025 ETH
  assert.equal((50n * WAD * noVat[0].realizedProbe.scaleNum) / noVat[0].realizedProbe.scaleDen, 25n * ETH / 1_000n);
  assert.equal(noVat[1].realizedProbe, undefined, "no Vat configured -> no Sky probe");
  assert.equal(noVat[2].realizedProbe, undefined, "takes pay the callee, not the beneficiary");
  const vat = A(0x7a7);
  const withVat = attachKeeperRealizedProbes({ plans, keepers, beneficiary: ben, ethPriceUsdWad: eth, vatAddress: vat });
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

test("the keepers live spec stays disarmed by default and keeperLiveSpec itself is unchanged", () => {
  assert.deepEqual(S.resolveLiveArming({}, keeperDynamicBidSpec({})), { armed: false, config: null });
  assert.deepEqual(S.resolveLiveArming({ KEEPER_LIVE_ARMED: "0" }, keeperDynamicBidSpec({})), { armed: false, config: null });
  assert.equal(keeperLiveSpec({}).capDefaults(1).maxPriorityGwei, "2", "the shared spec keeps its value; the runner wraps it");
});
