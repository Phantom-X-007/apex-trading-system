// W67 (Lane B) — Nino 2026-12-05 audit: R-118 / KEEPERS-B-2 (atomic routes skip the inventory solvency gate, hard
// broken-peg breaker kept), KEEPERS-B-8 (L2 cost lane on the revert breaker, strict mainnet latch kept) and
// R-234 / SPEED-6 (JS Curve twin refuses on overflow exactly where the Rust kernel / Python twin refuse).
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { isAtomicDepegRoute } from "../../depeg_live_plans.mjs";
import { buildConfig, runCycle, signerBreakerBridge } from "../../depeg_runner.mjs";
import { createCurveStableswapQuoteHook, quoteCurveStableswapExactTwin } from "../../psm_depeg_scanner.mjs";
import { evaluateAtomicDepegRouteGate } from "../../redemption_par_arb_gate.mjs";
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
