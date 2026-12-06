// W68 (Lane B): depeg_runner wiring of the PR #709 global multi-lender split-route flashloan optimizer and the
// KEEPERS-B-11 L2 L1-data-fee accounting. Offline: sample scan, mocked live session; no network, no keys.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  DEPEG_SIZING_WIRING_SCHEMA,
  applyDepegFlashloanSizing,
  applyDepegSizedBorrow,
  applyDepegSizingHints,
  buildConfig,
  runCycle,
} from "../../depeg_runner.mjs";
import { isL2RollupChain, sizeDepegFlashloan } from "../../depeg_flashloan_optimizer.mjs";
import { USD_MICRO, createCircuitBreaker } from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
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
    assert.equal(by["base-unsized"].reason, "L2_L1_DATA_FEE_UNACCOUNTED");
    assert.equal(by["base-good"].status, "SIZED");
    assert.equal(by["base-good"].isL2Rollup, true);
    assert.equal(by["base-good"].l1DataFeeWei, 20_000_000_000_000n);
    assert.equal(by["eth-mismatch"].reason, "SIZING_CHAIN_MISMATCH");
    assert.equal(by["eth-not-gate-accepted"], undefined, "the redemption gate still decides first");
    assert.deepEqual([...out.acceptedIds].sort(), ["base-good", "eth-good", "eth-unsized"]);
    assert.equal(isL2RollupChain(8453), true);

    const h = out.hints.get("eth-good");
    const direct = sizeDepegFlashloan({ ...sizingInput(), requireL1FeeOnL2: true });
    assert.equal(h.borrowAmount, direct.borrowAmount);
    assert.equal(h.priorityFeeHintWei, direct.priorityFeePerGasWei);
    assert.equal(h.maxExpectedProfitWei, direct.grossProfitWei);
    const hb = out.hints.get("base-good");
    assert.equal(hb.maxExpectedProfitWei, by["base-good"].grossProfitWei - 20_000_000_000_000n, "L1 data fee is taken out");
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
      plans: [{ opportunityId: "constructor", chainId: 1 }, { opportunityId: "toString", chainId: 8453 }],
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
        if (isL2RollupChain(plan.chainId)) assert.equal(sink.args.acceptedIds.has(id), false, `${id}: L2 without L1 fee accounting vetoed`);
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
