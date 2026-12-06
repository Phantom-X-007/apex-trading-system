// W67 (Lane B) — Nino 2026-12-05 audit: R-118 / KEEPERS-B-2 (atomic routes skip the inventory solvency gate, hard
// broken-peg breaker kept), KEEPERS-B-8 (L2 cost lane on the revert breaker, strict mainnet latch kept) and
// R-234 / SPEED-6 (JS Curve twin refuses on overflow exactly where the Rust kernel / Python twin refuse).
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import { armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { depegLiveSpec, isAtomicDepegRoute, isBindableAtomicDepegRoute } from "../../depeg_live_plans.mjs";
import { breakerAlertHandler, buildConfig, depegPlanLegs, openDepegLive, runCycle, signerBreakerBridge } from "../../depeg_runner.mjs";
import { buildSampleScenarios, createCurveStableswapQuoteHook, quoteCurveStableswapExactTwin } from "../../psm_depeg_scanner.mjs";
import { canonicalSha256, evaluateAtomicDepegRouteGate } from "../../redemption_par_arb_gate.mjs";
import { USD_MICRO, createCircuitBreaker, revertLaneFor } from "../../rpc_safety.mjs";

const NOW = 1_800_000_000_000;
const DISARMED = { STABLE_DEPEG_LIVE_ARMED: "0" };
const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "w67-depeg-"));
const haltPresent = (dir) => fs.existsSync(path.join(dir, "HALT"));

describe("R-118 / KEEPERS-B-2: atomic routes are not blocked by the inventory solvency gate", () => {
  it("runCycle: plans bound to an atomic V3 route reach the signer; the broken-peg plan never does", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      let acceptedIds = null;
      const live = {
        isAtomicRoute: () => true, // every opportunity bound to an owner FLASH_STEPS / BATCH_STEPS route
        execute: async (args) => {
          acceptedIds = args.acceptedIds;
          return { planned: 0, broadcast: 0, results: [] };
        },
        statusFields: () => ({}),
      };
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live });
      const evals = doc.nextgenRedemptionParArb.evaluations;
      const planIds = doc.scanner.plans.map((p) => p.opportunityId);
      assert.ok(planIds.some((id) => id.includes("curve")) && planIds.some((id) => id.includes("psm")), "PSM and Curve plans both present");
      assert.deepEqual([...acceptedIds].sort(), [...planIds].sort(), "every PSM and Curve atomic plan is accepted");
      const broken = evals.find((e) => e.opportunityId === "eth-unbacked-usdx-broken-peg-blocked");
      assert.equal(broken.accepted, false);
      assert.equal(broken.hardKnifeCatchBlocked, true);
      assert.equal(acceptedIds.has("eth-unbacked-usdx-broken-peg-blocked"), false);
      assert.ok(evals.every((e) => !(e.accepted && e.hardKnifeCatchBlocked)), "no accepted plan is ever a knife-catch");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("runCycle: a plan with no atomic route keeps the full redemption-solvency gate (refused)", async () => {
    const dir = tmp();
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW });
      let acceptedIds = null;
      const live = { isAtomicRoute: () => false, execute: async (a) => ((acceptedIds = a.acceptedIds), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      const doc = await runCycle({ cfg, now: () => NOW, cycle: 1, sample: true, breaker, say: () => {}, live });
      assert.equal(acceptedIds.size, 0);
      const sky = doc.nextgenRedemptionParArb.evaluations.find((e) => e.opportunityId === "eth-usds-usdc-sky-litepsm");
      assert.equal(sky.gate, "REDEMPTION_SOLVENCY");
      assert.ok(sky.reasons.includes("SAFETY_FLAGS_UNVERIFIED"));
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("route classification: only V3 FLASH_STEPS / BATCH_STEPS routes are atomic", () => {
    assert.equal(isAtomicDepegRoute({ path: "FLASH_STEPS" }), true);
    assert.equal(isAtomicDepegRoute({ path: "BATCH_STEPS" }), true);
    for (const r of [{ path: "MORPHO_PRELIQ" }, { path: "UNIV4_UNLOCK" }, {}, null, undefined]) assert.equal(isAtomicDepegRoute(r), false);
  });

  it("atomic gate keeps the hard broken-peg breaker, the algorithmic list and the scanner hurdle", () => {
    const ok = { asset: "USDS", regime: "MODERATE_DISLOCATION", depegBp: 38n, netProfitUsdMicro: 395_944_097n, netMarginBps: 17n, env: DISARMED };
    assert.equal(evaluateAtomicDepegRouteGate(ok).accepted, true);
    const knife = (over, reason) => {
      const g = evaluateAtomicDepegRouteGate({ ...ok, ...over });
      assert.equal(g.accepted, false);
      assert.equal(g.hardKnifeCatchBlocked, true);
      assert.ok(g.reasons.includes(reason), g.reasons.join(","));
    };
    knife({ regime: "BROKEN_PEG_BLOCKED" }, "BROKEN_PEG_CIRCUIT_BREAKER");
    knife({ depegBp: 1_001n }, "BROKEN_PEG_CIRCUIT_BREAKER");
    knife({ depegBp: 301n, hardDepegCircuitBreakerBp: 300n }, "BROKEN_PEG_CIRCUIT_BREAKER");
    knife({ depegBp: null }, "BROKEN_PEG_CIRCUIT_BREAKER");
    knife({ asset: "UST" }, "ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED");
    const liveState = { verified: true, stablecoins: [{ asset: "USDS", pegDeviationBps: -1_500n }] };
    knife({ depegLiveState: liveState }, "BROKEN_PEG_CIRCUIT_BREAKER");
    assert.equal(evaluateAtomicDepegRouteGate({ ...ok, depegLiveState: { ...liveState, verified: false } }).accepted, true, "an unverified file never feeds the breaker");
    const thin = evaluateAtomicDepegRouteGate({ ...ok, netProfitUsdMicro: 0n });
    assert.deepEqual([thin.accepted, thin.hardKnifeCatchBlocked, thin.reasons], [false, false, ["NON_POSITIVE_NET_PROFIT"]]);
    const margin = evaluateAtomicDepegRouteGate({ ...ok, minNetMarginBps: 18n });
    assert.deepEqual(margin.reasons, ["NET_MARGIN_BELOW_MIN"]);
    assert.throws(() => evaluateAtomicDepegRouteGate({ ...ok, env: { STABLE_DEPEG_LIVE_ARMED: "1" } }), /LIVE_ARMED_REFUSED/);
  });
});

describe("KEEPERS-B-8: L2 cost lane on the revert breaker, strict latch on mainnet relays", () => {
  it("lane: L2 rollups in sequencer / public mode are cost-lane; Ethereum, other L1s and relays mode are strict", () => {
    assert.equal(revertLaneFor(8453, "sequencer"), "l2");
    assert.equal(revertLaneFor(42161, "sequencer"), "l2");
    assert.equal(revertLaneFor(10, "public"), "l2");
    assert.equal(revertLaneFor(1, "relays"), "strict");
    assert.equal(revertLaneFor(1, "public"), "strict");
    assert.equal(revertLaneFor(8453, "relays"), "strict");
    assert.equal(revertLaneFor(999, "sequencer"), "strict");
    assert.equal(revertLaneFor(43114, "sequencer"), "strict");
  });

  it("three lost Base races ($0.02 each) do not latch a HALT; ten trip a paged cooldown that auto-clears after the window", () => {
    const dir = tmp();
    let t = NOW;
    const alerts = [];
    try {
      const brk = createCircuitBreaker({ stateDir: dir, windowS: 3600, now: () => t, onAlert: (a) => alerts.push(a) });
      const bridge = signerBreakerBridge({ breaker: brk, armedConfig: { chains: new Map([[8453, { submitMode: "sequencer" }]]) }, nativeUsdFor: () => 2_000n * USD_MICRO });
      for (let i = 0; i < 3; i++) bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n }); // 0.00001 ETH = $0.02
      assert.equal(brk.status().tripped, false, "3 cheap L2 reverts are a lost race, not a fault");
      assert.equal(haltPresent(dir), false);
      let last;
      for (let i = 3; i < 10; i++) {
        t += 1_000;
        last = bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n });
      }
      assert.equal(last.tripped, true);
      assert.deepEqual(last.reasons, ["L2_CONSECUTIVE_REVERTS"]);
      assert.equal(last.latched, false);
      assert.equal(haltPresent(dir), false, "an L2 cooldown never writes the HALT file");
      assert.equal(alerts.length, 1);
      assert.equal(alerts[0].type, "L2_REVERT_COOLDOWN");
      assert.equal(alerts[0].page, true);
      assert.equal(bridge.check().ok, false, "the signer is blocked during the cooldown");
      t = last.clearsByMs + 1;
      assert.equal(brk.status().tripped, false, "auto-clears once the window rolls");
      assert.equal(bridge.check().ok, true);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("L2: the rolling USD cap still trips (cooldown); a success resets the streak; the 3rd cooldown in 24 h latches HALT", () => {
    const dir = tmp();
    let t = NOW;
    try {
      const brk = createCircuitBreaker({ stateDir: dir, maxRollingRevertGasUsdMicro: 25n * USD_MICRO, windowS: 600, now: () => t });
      const r1 = brk.recordRevert({ gasUsdMicro: 26n * USD_MICRO, lane: "l2" });
      assert.deepEqual([r1.tripped, r1.reasons, r1.latched, haltPresent(dir)], [true, ["ROLLING_REVERT_GAS_EXCEEDED"], false, false]);
      t += 601_000;
      assert.equal(brk.status().tripped, false);
      for (let i = 0; i < 9; i++) brk.recordRevert({ gasUsdMicro: 1n, lane: "l2" });
      brk.recordSuccess(); // same millisecond as the reverts: the streak is cleared by entry, not by timestamp
      const afterSuccess = brk.recordRevert({ gasUsdMicro: 1n, lane: "l2" });
      assert.deepEqual([afterSuccess.tripped, afterSuccess.l2ConsecutiveReverts], [false, 1], "success resets the L2 streak");
      t += 601_000;
      const r2 = brk.recordRevert({ gasUsdMicro: 26n * USD_MICRO, lane: "l2" });
      assert.deepEqual([r2.tripped, r2.latched, r2.l2CooldownsToday, haltPresent(dir)], [true, false, 2, false]);
      t += 601_000;
      const r3 = brk.recordRevert({ gasUsdMicro: 26n * USD_MICRO, lane: "l2" });
      assert.deepEqual([r3.tripped, r3.latched, r3.l2CooldownsToday, haltPresent(dir)], [true, true, 3, true]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("Ethereum mainnet relay reverts keep the strict 3-revert latch; legacy state loads; a bad lane fails closed", () => {
    const dir = tmp();
    try {
      const brk = createCircuitBreaker({ stateDir: dir, now: () => NOW });
      const bridge = signerBreakerBridge({ breaker: brk, armedConfig: { chains: new Map([[1, { submitMode: "relays" }]]) }, nativeUsdFor: () => 2_000n * USD_MICRO });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      assert.equal(haltPresent(dir), false);
      const r = bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      assert.deepEqual([r.tripped, r.reasons, r.latched, haltPresent(dir)], [true, ["CONSECUTIVE_REVERTS"], true, true]);

      const legacy = tmp();
      fs.writeFileSync(path.join(legacy, "breaker_state.json"), JSON.stringify({ schema: JSON.parse(fs.readFileSync(brk.file, "utf8")).schema, reverts: [{ ts: NOW, gasUsdMicro: "5" }], consecutive: 2 }));
      const old = createCircuitBreaker({ stateDir: legacy, now: () => NOW });
      assert.deepEqual([old.status().tripped, old.status().consecutiveReverts], [false, 2]);
      assert.equal(old.recordRevert({ gasUsdMicro: 1n }).latched, true, "legacy reverts count on the strict lane");
      const badDir = tmp();
      const bad = createCircuitBreaker({ stateDir: badDir, now: () => NOW });
      assert.equal(bad.recordRevert({ gasUsdMicro: 1n, lane: "base" }).tripped, true);
      assert.equal(haltPresent(badDir), true);
      fs.rmSync(legacy, { recursive: true, force: true });
      fs.rmSync(badDir, { recursive: true, force: true });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("R-234 / SPEED-6: JS Curve twin overflow parity with the Rust kernel / Python twin", () => {
  // Reference: apex/core_bridge.py _mc_curve_stableswap_quote_py (bit-exact twin of rust/apex-core multichain_amm.rs).
  const OVERFLOW_POOL = {
    balances: [1n, 186n, 229_880_863_394_929_591_496_309_266_004_297_786_414n],
    precision_multipliers: [1n, 1n, 1n],
    coin_in: 0n, coin_out: 1n, a_precise: 100n, fee_ppm: 400n, offpeg_fee_multiplier_ppm: 1_000_000n, max_iterations: 255n,
  };
  it("refuses with the Rust / Python overflow text where they refuse (the old twin answered 92)", () => {
    assert.throws(() => quoteCurveStableswapExactTwin(1n, OVERFLOW_POOL), /overflow: a value does not fit its integer type/);
  });
  it("valid vector matches the reference exactly", () => {
    const q = quoteCurveStableswapExactTwin(1_000_000n, {
      balances: [10n ** 12n, 10n ** 12n], precision_multipliers: [1n, 1n], coin_in: 0n, coin_out: 1n,
      a_precise: 20_000n, fee_ppm: 400n, offpeg_fee_multiplier_ppm: 20_000_000n, max_iterations: 255n,
    });
    assert.deepEqual([q.amount_out, q.fee, q.effective_fee_ppm, q.d_invariant, q.iterations_d, q.iterations_y], [999_598n, 401n, 401n, 2_000_000_000_000n, 1n, 7n]);
  });
  it("a native overflow refusal is never overridden by a JS answer", () => {
    const hook = createCurveStableswapQuoteHook({
      nativeAddon: { mc_curve_stableswap_quote: () => { throw new Error("overflow: a value does not fit its integer type"); } },
      env: {},
    });
    assert.throws(() => hook.quoteRaw(1n, OVERFLOW_POOL), /overflow/);
  });
});

// ---------------------------------------------------------------------------------------------------------------
// PR #692 review (Gemini cross-provider, CHANGES_REQUESTED): P1-1..P1-4, P2-1, P2-2
// ---------------------------------------------------------------------------------------------------------------
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe8e8);
const atomicLive = (sink) => ({
  isAtomicRoute: () => true,
  execute: async (a) => ((sink.acceptedIds = a.acceptedIds), { planned: 0, broadcast: 0, results: [] }),
  statusFields: () => ({}),
});
const curveOpp = (over = {}) => ({ ...buildSampleScenarios(NOW).find((o) => o.opportunityId === "base-crvusd-usdc-curve-univ4"), ...over });
const writeVerifiedState = (dir, stablecoins) => {
  const body = { schema: "apex.stable_depeg_kimchi_live.v1", observed_at_ms: NOW - 1_000, paper_shadow_only: true, live_order_capable: false, stablecoins };
  const file = path.join(dir, "stable_depeg_kimchi_live.json");
  fs.writeFileSync(file, JSON.stringify({ ...body, snapshot_sha256: canonicalSha256(body) }));
  return file;
};
const liveCycle = async (dir, opportunities, depegStatePath) => {
  const cfg = { ...buildConfig(DISARMED, { stateDir: dir }), opportunities };
  const sink = {};
  const doc = await runCycle({
    cfg, now: () => NOW, cycle: 1, sample: false, breaker: createCircuitBreaker({ stateDir: dir, now: () => NOW }), say: () => {},
    depegStatePath: depegStatePath ?? path.join(dir, "no_state.json"), live: atomicLive(sink),
  });
  return { doc, acceptedIds: sink.acceptedIds, ev: doc.nextgenRedemptionParArb.evaluations[0] };
};
const psmRoute = (over = {}) => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: A(0x41), profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: A(0x43), gem: A(0x41), outToken: A(0x42), usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: A(0x42), tokenOut: A(0x41) },
  ],
  ...over,
});

describe("P1-1: the atomic gate inspects every leg of the plan", () => {
  it("UST/USDC (forbidden algorithmic tokenA) on an atomic route is knife-catch blocked by runCycle", async () => {
    const dir = tmp();
    try {
      const control = await liveCycle(dir, [curveOpp()]);
      assert.equal(control.ev.accepted, true, `control plan is actionable: ${control.ev.reasons}`);
      const { acceptedIds, ev } = await liveCycle(dir, [curveOpp({ pair: "UST/USDC", tokenA: "UST" })]);
      assert.equal(ev.gate, "ATOMIC_V3_ROUTE");
      assert.deepEqual([ev.accepted, ev.hardKnifeCatchBlocked], [false, true]);
      assert.ok(ev.reasons.includes("ALGORITHMIC_OR_UNBACKED_STABLECOIN_HARD_REFUSED"), ev.reasons.join(","));
      assert.equal(acceptedIds.size, 0);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("crvUSD/USDC with a verified -1600 bp crvUSD row is broken-peg blocked by runCycle", async () => {
    const dir = tmp();
    try {
      const state = writeVerifiedState(dir, [{ asset: "crvUSD", price_usd: "0.84", peg_deviation_bps: "-1600" }]);
      const { acceptedIds, ev } = await liveCycle(dir, [curveOpp()], state);
      assert.deepEqual([ev.accepted, ev.hardKnifeCatchBlocked], [false, true]);
      assert.ok(ev.reasons.includes("BROKEN_PEG_CIRCUIT_BREAKER"), ev.reasons.join(","));
      assert.equal(acceptedIds.size, 0);
      const calm = writeVerifiedState(dir, [{ asset: "crvUSD", price_usd: "0.999", peg_deviation_bps: "-10" }]);
      assert.equal((await liveCycle(dir, [curveOpp()], calm)).ev.accepted, true, "a calm verified row does not block");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("depegPlanLegs normalizes and deduplicates stable, borrow, intermediate and pair legs", () => {
    assert.deepEqual(depegPlanLegs({ protocolStable: "USDS", borrowToken: "USDC", pair: "USDS/USDC" }), ["USDS", "USDC"]);
    assert.deepEqual(depegPlanLegs({ borrowToken: "crvUSD", intermediateToken: "USDC", pair: "crvUSD/USDC" }), ["CRVUSD", "USDC"]);
    const g = evaluateAtomicDepegRouteGate({ asset: "USDC", legs: [], regime: "QUIET_MICRO_ARB", depegBp: 5n, netProfitUsdMicro: 1n, netMarginBps: 1n, env: DISARMED });
    assert.equal(g.accepted, true);
    const none = evaluateAtomicDepegRouteGate({ asset: "", legs: [], regime: "QUIET_MICRO_ARB", depegBp: 5n, netProfitUsdMicro: 1n, netMarginBps: 1n, env: DISARMED });
    assert.deepEqual([none.accepted, none.hardKnifeCatchBlocked, none.reasons[0]], [false, true, "PLAN_LEGS_UNKNOWN"]);
  });
});

describe("P1-2 / P2-1: lane-aware success, fail-closed lane, mixed-lane spend latch", () => {
  const armedConfig = { chains: new Map([[1, { submitMode: "relays" }], [8453, { submitMode: "sequencer" }]]) };
  const usd2000 = () => 2_000n * USD_MICRO;
  it("2 mainnet reverts -> 1 Base fill -> 3rd mainnet revert trips and latches HALT", () => {
    const dir = tmp();
    try {
      const bridge = signerBreakerBridge({ breaker: createCircuitBreaker({ stateDir: dir, now: () => NOW }), armedConfig, nativeUsdFor: usd2000 });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      bridge.recordSuccess({ chainId: 8453 });
      const r = bridge.recordRevert({ chainId: 1, gasCostWei: 10n ** 13n });
      assert.deepEqual([r.tripped, r.reasons, r.latched, haltPresent(dir)], [true, ["CONSECUTIVE_REVERTS"], true, true]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("a mainnet fill never clears the L2 streak; a legacy lane-less success clears both", () => {
    const dir = tmp();
    try {
      const brk = createCircuitBreaker({ stateDir: dir, now: () => NOW });
      const bridge = signerBreakerBridge({ breaker: brk, armedConfig, nativeUsdFor: usd2000 });
      for (let i = 0; i < 9; i++) bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n });
      bridge.recordSuccess({ chainId: 1 });
      assert.deepEqual(bridge.recordRevert({ chainId: 8453, gasCostWei: 10n ** 13n }).reasons, ["L2_CONSECUTIVE_REVERTS"]);
      const dir2 = tmp();
      const legacy = createCircuitBreaker({ stateDir: dir2, now: () => NOW });
      legacy.recordRevert({ gasUsdMicro: 1n });
      for (let i = 0; i < 9; i++) legacy.recordRevert({ gasUsdMicro: 1n, lane: "l2" });
      const ok = legacy.recordSuccess();
      assert.deepEqual([ok.consecutiveReverts, ok.l2ConsecutiveReverts], [0, 0]);
      assert.equal(legacy.recordSuccess({ lane: "bogus" }).tripped, true, "an unknown success lane fails closed");
      fs.rmSync(dir2, { recursive: true, force: true });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("revertLaneFor fails closed to strict on a missing / unknown submit mode", () => {
    assert.equal(revertLaneFor(8453, undefined), "strict");
    assert.equal(revertLaneFor(8453, "bogus"), "strict");
    assert.equal(revertLaneFor(8453, ""), "strict");
    assert.equal(signerBreakerBridge({ breaker: { recordRevert: (x) => x }, armedConfig: { chains: new Map() }, nativeUsdFor: usd2000 }).recordRevert({ chainId: 8453, gasCostWei: 1n }).lane, "strict");
  });
  it("strict $24 + L2 $2 exceeds the $25 cap with strict spend in the window: HALT latched", () => {
    const dir = tmp();
    try {
      const brk = createCircuitBreaker({ stateDir: dir, maxRollingRevertGasUsdMicro: 25n * USD_MICRO, now: () => NOW });
      assert.equal(brk.recordRevert({ gasUsdMicro: 24n * USD_MICRO, lane: "strict" }).tripped, false);
      const r = brk.recordRevert({ gasUsdMicro: 2n * USD_MICRO, lane: "l2" });
      assert.deepEqual([r.tripped, r.reasons, r.latched, haltPresent(dir)], [true, ["ROLLING_REVERT_GAS_EXCEEDED"], true, true]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("P1-4: the L2 pager event keeps type BREAKER_L2_ALERT", () => {
  it("events.jsonl line: type BREAKER_L2_ALERT, alertType L2_REVERT_COOLDOWN, page true; stdout gets a PAGE line", () => {
    const dir = tmp();
    try {
      const lines = [];
      const brk = createCircuitBreaker({ stateDir: dir, now: () => NOW, onAlert: breakerAlertHandler({ stateDir: dir, now: () => NOW, say: (l) => lines.push(l) }) });
      brk.recordRevert({ gasUsdMicro: 26n * USD_MICRO, lane: "l2" });
      const events = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
      assert.equal(events.length, 1);
      assert.deepEqual([events[0].type, events[0].alertType, events[0].page, events[0].ts], ["BREAKER_L2_ALERT", "L2_REVERT_COOLDOWN", true, NOW]);
      assert.match(lines[0], /^PAGE L2_REVERT_COOLDOWN reasons=ROLLING_REVERT_GAS_EXCEEDED/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("P2-2: only routes that bind on an armed executor count as atomic", () => {
  const executorByChain = new Map([[1, EXECUTOR]]);
  // W69 review round 2: no route binds without a token allowlist naming every token it touches
  const tokenAllowlist = new Map([[1, new Set([A(0x41), A(0x42)])]]);
  const flashRoute = (over = {}) => psmRoute({ path: "FLASH_STEPS", flash: { kind: "MORPHO", provider: A(0x50), loanToken: A(0x41), amount: "FROM_PLAN" }, flashUsdMicroToRaw: "1", ...over });
  it("isBindableAtomicDepegRoute: armed chain + encodable route only", () => {
    assert.equal(isBindableAtomicDepegRoute(psmRoute(), { executorByChain, tokenAllowlist }), true);
    assert.equal(isBindableAtomicDepegRoute(flashRoute(), { executorByChain, tokenAllowlist }), true);
    assert.equal(isBindableAtomicDepegRoute(psmRoute({ chainId: 8453 }), { executorByChain, tokenAllowlist }), false, "no V3 executor on that chain");
    assert.equal(isBindableAtomicDepegRoute(flashRoute({ flashUsdMicroToRaw: undefined }), { executorByChain, tokenAllowlist }), false, "FROM_PLAN without a scale");
    assert.equal(isBindableAtomicDepegRoute(psmRoute({ minProfit: "0" }), { executorByChain, tokenAllowlist }), false, "ZeroMinProfit");
    assert.equal(isBindableAtomicDepegRoute(psmRoute({ profitToken: "0xnot-an-address" }), { executorByChain, tokenAllowlist }), false);
    assert.equal(isBindableAtomicDepegRoute(psmRoute({ path: "MORPHO_PRELIQ" }), { executorByChain, tokenAllowlist }), false);
  });
  it("openDepegLive: an unbindable route stays on the solvency gate", async () => {
    const dir = tempDir();
    const mock = createMockEvm({ executor: EXECUTOR, onCall: () => null });
    try {
      const keyFile = writeKeyFile(dir);
      const routes = { "good-psm": psmRoute(), "zero-profit": psmRoute({ minProfit: "0" }), "other-chain": psmRoute({ chainId: 8453 }) };
      const env = { ...armedEnv("STABLE_DEPEG", { keyFile, executor: EXECUTOR }), STABLE_DEPEG_NATIVE_USD: "3000", STABLE_DEPEG_TOKEN_ALLOWLIST_JSON: JSON.stringify({ 1: [A(0x41), A(0x42)] }), STABLE_DEPEG_EXECUTION_ROUTES_JSON: JSON.stringify(routes) };
      const cfg = buildConfig({ ...env, STABLE_DEPEG_LIVE_ARMED: "0" }, { stateDir: dir });
      const live = await openDepegLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, depegLiveSpec(env)).config, breaker: createCircuitBreaker({ stateDir: dir, now: () => NOW }),
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW,
      });
      try {
        assert.deepEqual(["GOOD-PSM", "zero-profit", "other-chain", "missing"].map((id) => live.isAtomicRoute(id)), [true, false, false, false]);
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
