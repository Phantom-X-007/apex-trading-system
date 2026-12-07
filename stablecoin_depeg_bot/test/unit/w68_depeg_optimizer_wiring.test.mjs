// W68 (Lane B): depeg_runner wiring of the PR #709 global multi-lender split-route flashloan optimizer and the
// KEEPERS-B-11 L2 L1-data-fee accounting. Offline: sample scan, mocked live session; no network, no keys.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { scanBlockAt, twoSignerHosts } from "./two_provider_fixture.mjs";
import { depegLiveSpec } from "../../depeg_live_plans.mjs";
import {
  DEPEG_SIZING_WIRING_SCHEMA,
  applyDepegFlashloanSizing,
  applyDepegSizedBorrow,
  applyDepegSizingHints,
  buildConfig,
  openDepegLive,
  reconcileDepegRouteChains,
  reconcileDepegSizingWithRoutes,
  runCycle,
} from "../../depeg_runner.mjs";
import { isL2RollupChain, sizeDepegFlashloan } from "../../depeg_flashloan_optimizer.mjs";
import { USD_MICRO, createCircuitBreaker } from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW, ...o });
const DISARMED = { STABLE_DEPEG_LIVE_ARMED: "0" };
const GWEI = 1_000_000_000n;
const USDC_1 = 1_000_000n;
const ETH_3000 = 3_000n * USD_MICRO;
const BPS = 10_000n;
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "w68-depeg-"));

// 80 bps edge damped over $20M depth (same shape as the W67-MAX optimizer suite)
const goodQuote = (amount) => {
  const depth = 20_000_000n * USDC_1;
  const gross = (amount * 10_080n) / BPS;
  return (gross * depth) / (depth + amount / 12n);
};
const flatQuote = (amount) => amount; // no edge: flash fee + gas make it unprofitable

const sizingInput = (over = {}) => ({
  lenders: [
    { id: "BALANCER", capacity: 50_000n * USDC_1 },
    { id: "AAVE_V3", capacity: 2_000_000n * USDC_1 },
  ],
  quote: goodQuote,
  minBorrow: 1_000n * USDC_1,
  maxBorrow: 2_000_000n * USDC_1,
  chainId: 1,
  gasUnits: 300_000n,
  baseFeePerGasWei: 15n * GWEI,
  tokenDecimals: 6,
  nativeUsdMicro: ETH_3000,
  bidShareBps: 4_000n,
  minNetProfitWei: 1_000_000_000_000_000n,
  lots: 64n,
  ...over,
});

describe("W68 applyDepegFlashloanSizing", () => {
  const plans = [
    { opportunityId: "eth-good", chainId: 1 },
    { opportunityId: "eth-flat", chainId: 1 },
    { opportunityId: "eth-unsized", chainId: 1 },
    { opportunityId: "base-no-l1fee", chainId: 8453 },
    { opportunityId: "base-unsized", chainId: 8453 },
    { opportunityId: "base-good", chainId: 8453 },
    { opportunityId: "eth-mismatch", chainId: 1 },
    { opportunityId: "eth-not-gate-accepted", chainId: 1 },
  ];
  const accepted = new Set(plans.map((p) => p.opportunityId).filter((id) => id !== "eth-not-gate-accepted"));
  const sizing = {
    byOpportunity: {
      "eth-good": sizingInput(),
      "eth-flat": sizingInput({ quote: flatQuote }),
      "base-no-l1fee": sizingInput({ chainId: 8453, baseFeePerGasWei: GWEI / 100n, requireL1FeeOnL2: false }),
      "base-good": sizingInput({ chainId: 8453, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 20_000_000_000_000n }),
      "eth-mismatch": sizingInput({ chainId: 8453 }),
      "eth-not-gate-accepted": sizingInput(),
    },
  };

  it("sizes, vetoes fail-closed and keeps unsized L1 plans as before", () => {
    const out = applyDepegFlashloanSizing({ plans, acceptedIds: accepted, sizing });
    assert.equal(out.schema, DEPEG_SIZING_WIRING_SCHEMA);
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by["eth-good"].status, "SIZED");
    assert.equal(by["eth-good"].lenderId, "AAVE_V3", "deep 5 bps lender wins on exact net");
    assert.equal(by["eth-flat"].reason, "FLASHLOAN_UNPROFITABLE");
    assert.equal(by["eth-unsized"].status, "NOT_SIZED");
    // an owner cannot switch the L1-fee requirement off: missing L1 data fee on an L2 rollup vetoes
    assert.equal(by["base-no-l1fee"].reason, "L2_L1_DATA_FEE_REQUIRED");
    // the signer prices Base's L1 data fee itself at signing: an unsized Base plan keeps its gate decision
    assert.equal(by["base-unsized"].status, "NOT_SIZED");
    assert.equal(by["base-good"].status, "SIZED");
    assert.equal(by["base-good"].isL2Rollup, true);
    assert.equal(by["base-good"].l1DataFeeWei, 20_000_000_000_000n);
    assert.equal(by["eth-mismatch"].reason, "SIZING_CHAIN_MISMATCH");
    assert.equal(by["eth-not-gate-accepted"], undefined, "the redemption gate still decides first");
    assert.deepEqual([...out.acceptedIds].sort(), ["base-good", "base-unsized", "eth-good", "eth-unsized"]);
    assert.equal(isL2RollupChain(8453), true);

    const h = out.hints.get("eth-good");
    const direct = sizeDepegFlashloan({ ...sizingInput(), requireL1FeeOnL2: true });
    assert.equal(h.borrowAmount, direct.borrowAmount);
    assert.equal(h.priorityFeeHintWei, direct.priorityFeePerGasWei);
    assert.equal(h.maxExpectedProfitWei, direct.grossProfitWei);
    const hb = out.hints.get("base-good");
    assert.equal(hb.maxExpectedProfitWei, by["base-good"].grossProfitWei, "the sizing L1 fee estimate is never deducted (the signer charges it once)");
    assert.equal("l1DataFeeWei" in hb, false);
  });

  it("an L1 data fee too large for the edge vetoes the L2 candidate", () => {
    const out = applyDepegFlashloanSizing({
      plans: [{ opportunityId: "base-fat-fee", chainId: 8453 }],
      acceptedIds: new Set(["base-fat-fee"]),
      sizing: { byOpportunity: { "base-fat-fee": sizingInput({ chainId: 8453, quote: (a) => a + a / 2_000n, l1DataFeeWei: 49_000_000_000_000_000n }) } },
    });
    assert.equal(out.acceptedIds.size, 0);
    assert.equal(out.evaluations[0].status, "VETOED");
  });

  it("inherited keys never act as sizing inputs", () => {
    const out = applyDepegFlashloanSizing({
      plans: [{ opportunityId: "constructor", chainId: 1 }, { opportunityId: "toString", chainId: 196 }],
      acceptedIds: new Set(["constructor", "toString"]),
      sizing: { byOpportunity: {} },
    });
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by.constructor.status, "NOT_SIZED");
    assert.equal(by.toString.reason, "L2_L1_DATA_FEE_UNACCOUNTED");
  });

  it("armed helpers: exact sized borrow (floor) and capped profit + per-gas hint", () => {
    const hints = new Map([["eth-good", { borrowAmount: 1_234_567n, priorityFeeHintWei: 7n * GWEI, maxExpectedProfitWei: 10n ** 16n }]]);
    const routes = new Map([["eth-good", { path: "FLASH_STEPS", flash: { amount: "FROM_PLAN" }, flashUsdMicroToRaw: "1" }]]);
    const [p] = applyDepegSizedBorrow([{ opportunityId: "eth-good", optimalFlashUsdMicro: 1n }], hints, routes);
    assert.equal(p.optimalFlashUsdMicro, 1_234_567n);
    const [kept] = applyDepegSizedBorrow([{ opportunityId: "other", optimalFlashUsdMicro: 5n }], hints, routes);
    assert.equal(kept.optimalFlashUsdMicro, 5n);
    const [a, b, c] = applyDepegSizingHints(
      [
        { id: "stable_depeg:eth-good", expectedProfitWei: 10n ** 18n },
        { id: "stable_depeg:eth-good", expectedProfitWei: 10n ** 15n },
        { id: "stable_depeg:other", expectedProfitWei: 3n },
      ],
      hints,
    );
    assert.equal(a.expectedProfitWei, 10n ** 16n, "capped at the exact sized profit");
    assert.equal(a.priorityFeeHintWei, 7n * GWEI);
    assert.equal(b.expectedProfitWei, 10n ** 15n, "a lower figure is kept");
    assert.equal(c.priorityFeeHintWei, undefined);
  });
});

describe("W68 runCycle flashloan sizing wiring", () => {
  const mkLive = (sink) => ({
    isAtomicRoute: () => true,
    execute: async (args) => {
      sink.args = args;
      return { planned: 0, broadcast: 0, results: [] };
    },
    statusFields: () => ({}),
  });

  it("absent sizing: unchanged (no flashSizing passed, no status block)", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const sink = {};
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live: mkLive(sink) });
      assert.equal("flashloanSizing" in doc, false);
      assert.equal("flashSizing" in sink.args, false);
      assert.ok(sink.args.acceptedIds.size > 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("supplied sizing: vetoed candidates never reach the signer; sized ones carry hints", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const probe = {};
      await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live: mkLive(probe) });
      const baseline = [...probe.args.acceptedIds];
      const l1 = probe.args.plans.filter((p) => baseline.includes(p.opportunityId) && p.chainId === 1).map((p) => p.opportunityId);
      assert.ok(l1.length >= 2, "sample has at least two accepted L1 plans");
      const [good, flat] = l1;

      const sink = {};
      const doc = await runCycle({
        cfg, now: () => NOW, cycle: 2, sample: true, breaker, say: () => {}, live: mkLive(sink),
        flashloanSizing: async () => ({ byOpportunity: { [good]: sizingInput(), [flat]: sizingInput({ quote: flatQuote }) } }),
      });
      assert.equal(sink.args.acceptedIds.has(good), true);
      assert.equal(sink.args.acceptedIds.has(flat), false, "unprofitable exact sizing vetoes");
      assert.ok(sink.args.flashSizing.get(good).priorityFeeHintWei > 0n);
      for (const id of baseline) {
        const plan = probe.args.plans.find((p) => p.opportunityId === id);
        // an unsized plan passes only on a chain the signer can price (it charges the L1 data fee itself, once)
        if (isL2RollupChain(plan.chainId)) assert.equal(sink.args.acceptedIds.has(id), S.l1FeeModelOf(plan.chainId) !== null, `${id}: chain ${plan.chainId}`);
      }
      assert.equal(doc.flashloanSizing.schema, DEPEG_SIZING_WIRING_SCHEMA);
      assert.ok(doc.flashloanSizing.sizedCount >= 1 && doc.flashloanSizing.vetoedCount >= 1);
      const disk = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.sample.json"), "utf8"));
      assert.ok(disk.flashloanSizing.acceptedIds.includes(good));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a throwing sizing source vetoes every candidate (fail closed)", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      const sink = {};
      const doc = await runCycle({
        cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live: mkLive(sink),
        flashloanSizing: () => {
          throw new Error("pool snapshot unavailable");
        },
      });
      assert.equal(sink.args.acceptedIds.size, 0);
      assert.match(doc.flashloanSizing.error, /pool snapshot unavailable/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

// ---------------------------------------------------------------------------------------------------------------
// PR #715 review round 1 (P0-1, P1-2, P1-5, P2-3)
// ---------------------------------------------------------------------------------------------------------------

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
const L1_FEE = 2_000_000_000_000_000n; // 0.002 ETH L1 data fee
const baseFlashRoute = (over = {}) => ({
  chainId: 8453, path: "FLASH_STEPS", profitToken: BASE_WETH, minProfit: "1000", flashUsdMicroToRaw: "1",
  flash: { kind: "AAVE", provider: A(0xaa), loanToken: BASE_WETH, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: BASE_WETH, tokenOut: A(0x31), fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: A(0x31), asset: BASE_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});
const baseSizing = (over = {}) => sizingInput({
  chainId: 8453, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: L1_FEE, lenders: [{ id: "AAVE_V3", capacity: 2_000_000n * USDC_1 }], ...over,
});
const flashExecutor = (actual) => ({ to, data }) => {
  if (to !== EXECUTOR) return null;
  if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
  const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
  return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
};

async function runBaseLive({ actual, route = baseFlashRoute(), sizing = baseSizing() }) {
  const dir = tempDir();
  // the signer reads the OP-Stack oracle itself: it answers the 0.002 ETH L1 data fee
  const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: GWEI / 100n, l1FeeUpperBoundWei: L1_FEE, onCall: flashExecutor(actual) });
  try {
    const keyFile = writeKeyFile(dir);
    const env = {
      ...armedEnv("STABLE_DEPEG", { keyFile, chainId: 8453, executor: EXECUTOR, extra: { ...twoSignerHosts(8453), STABLE_DEPEG_SUBMIT_MODE_8453: "sequencer", STABLE_DEPEG_SEQUENCER_URLS_8453: SEQUENCER_URL, STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 8453: [BASE_WETH, A(0x31)] }) } }),
      STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify({ "base-x": route }),
    };
    const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
    const live = await openDepegLive({
      env, cfg, armedConfig: S.resolveLiveArming(env, depegLiveSpec(env)).config,
      breaker: createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW }),
      deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
    });
    try {
      const plans = [{ opportunityId: "base-x", chainId: 8453, optimalFlashUsdMicro: 1n, ...scanBlockAt(mock) }];
      const gated = applyDepegFlashloanSizing({ plans, acceptedIds: new Set(["base-x"]), sizing: { byOpportunity: { "base-x": sizing } } });
      const out = await live.execute({ plans, acceptedIds: gated.acceptedIds, flashSizing: gated.hints });
      return { out, mock, gated };
    } finally {
      live.close();
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("P0-1: a live V3 probe at or below the L1 data fee never broadcasts on Base 8453", () => {
  it("probe 0.001 ETH (> L2 execution gas, < 0.002 ETH L1 data fee) -> UNPROFITABLE: NET_BELOW_MIN, broadcast 0", async () => {
    const { out, mock, gated } = await runBaseLive({ actual: 1_000_000_000_000_000n });
    assert.equal(gated.acceptedIds.has("base-x"), true, "sizing alone accepts it (large modelled edge)");
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "UNPROFITABLE");
    assert.match(out.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(mock.state.sequencerLog.length, 0);
  });
  it("control: a probe well above the L1 data fee still broadcasts", async () => {
    const { out, mock } = await runBaseLive({ actual: 50_000_000_000_000_000n });
    assert.equal(out.broadcast, 1, JSON.stringify(out.results, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(mock.state.sequencerLog.length, 1);
    // the probed profit reaches the signer gross: the sizing hint's L1 fee estimate is not taken out a second time
    assert.equal(BigInt(out.results[0].probe.minProfitWei), 45_000_000_000_000_000n);
  });
});

describe("P1-5: sized hints bind only to the route that executes what was sized", () => {
  const hints = new Map([["x", { chainId: 8453, lenderId: "AAVE_V3", borrowAmount: 5_000_000n, l1DataFeeWei: L1_FEE }]]);
  const plans = [{ opportunityId: "x", chainId: 8453 }];
  const run = (route) => reconcileDepegSizingWithRoutes(plans, new Set(["x"]), hints, new Map([["x", route]]));
  it("vetoes lender mismatch, BATCH_STEPS, fixed-amount mismatch, unexecutable lenders and chain mismatch", () => {
    assert.equal(run(baseFlashRoute()).acceptedIds.has("x"), true);
    assert.equal(run(baseFlashRoute({ flash: { ...baseFlashRoute().flash, kind: 2 } })).acceptedIds.has("x"), true, "numeric AAVE id matches");
    assert.match(run(baseFlashRoute({ flash: { ...baseFlashRoute().flash, kind: "BALANCER" } })).skipped[0].reason, /^SIZING_LENDER_MISMATCH/);
    assert.equal(run(baseFlashRoute({ path: "BATCH_STEPS" })).skipped[0].reason, "SIZING_ROUTE_NOT_FLASH");
    assert.equal(run(baseFlashRoute({ flash: { ...baseFlashRoute().flash, amount: "4999999" } })).skipped[0].reason, "SIZING_AMOUNT_MISMATCH");
    assert.equal(run(baseFlashRoute({ flash: { ...baseFlashRoute().flash, amount: "5000000" } })).acceptedIds.has("x"), true, "exact fixed amount ok");
    assert.equal(run(baseFlashRoute({ chainId: 1 })).skipped[0].reason, "SIZING_ROUTE_CHAIN_MISMATCH");
    const sky = reconcileDepegSizingWithRoutes(plans, new Set(["x"]), new Map([["x", { ...hints.get("x"), lenderId: "SKY_FLASH" }]]), new Map([["x", baseFlashRoute()]]));
    assert.match(sky.skipped[0].reason, /^SIZING_LENDER_NOT_EXECUTABLE/);
  });
  it("end to end: a lender-mismatched route never reaches the signer", async () => {
    const { out, mock } = await runBaseLive({ actual: 50_000_000_000_000_000n, route: baseFlashRoute({ flash: { ...baseFlashRoute().flash, kind: "BALANCER" } }) });
    assert.equal(out.broadcast, 0);
    assert.equal(out.results.length, 0);
    assert.ok(out.planSkips.some((sk) => /^SIZING_LENDER_MISMATCH/.test(sk.reason)));
    assert.equal(mock.state.sequencerLog.length, 0);
  });
});

describe("P2-3: chains are strict and routes must match the plan's chain", () => {
  it("route chain != plan chain is vetoed; strict sizing chainId; unknown plan chain fails closed", () => {
    const rc = reconcileDepegRouteChains([{ opportunityId: "x", chainId: 1 }], new Set(["x"]), new Map([["x", baseFlashRoute()]]));
    assert.equal(rc.acceptedIds.size, 0);
    assert.match(rc.skipped[0].reason, /^ROUTE_CHAIN_MISMATCH/);
    const out = applyDepegFlashloanSizing({
      plans: [{ opportunityId: "t", chainId: 1 }, { opportunityId: "s", chainId: 1 }, { opportunityId: "u" }],
      acceptedIds: new Set(["t", "s", "u"]),
      sizing: { byOpportunity: { t: sizingInput({ chainId: true }), s: sizingInput({ chainId: "1" }) } },
    });
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e.reason]));
    assert.equal(by.t, "SIZING_CHAIN_INVALID");
    assert.equal(by.s, "SIZING_CHAIN_INVALID");
    assert.equal(by.u, "PLAN_CHAIN_UNKNOWN");
    assert.equal(out.acceptedIds.size, 0);
  });
});

describe("P1-2: a configured sizing source that returns nothing fails closed", () => {
  for (const [label, src] of [["null", () => null], ["undefined", async () => undefined], ["non-object", () => 7]]) {
    it(`flashloanSizing -> ${label}: no candidate reaches the signer`, async () => {
      const dir = tmp();
      try {
        const cfg = buildConfig(DISARMED, { stateDir: dir });
        const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
        const sink = {};
        const live = { isAtomicRoute: () => true, execute: async (a) => ((sink.args = a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
        const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live, flashloanSizing: src });
        assert.equal(sink.args.acceptedIds.size, 0);
        assert.equal(doc.flashloanSizing.error, "FLASHLOAN_SIZING_SOURCE_EMPTY");
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    });
  }
});
