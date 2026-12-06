// W68 (Lane B): oracle_rebase_runner wiring of the PR #709 oracle_lag_evidence module — Chainlink-vs-Pyth evidence
// gate, mandatory KEEPERS-B-7 V3 route lint and KEEPERS-B-11 L2 L1-data-fee accounting. Offline: sample scans and
// mocked live sessions only; no network, no keys.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import {
  ORACLE_EVIDENCE_WIRING_SCHEMA,
  applyOracleRebaseEvidenceGates,
  applyOracleRebaseProfitCaps,
  buildConfig,
  lintAcceptedOracleRebaseRoutes,
  parseRouteLintTargets,
  runCycle,
} from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe7e7);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const WSTETH = A(0x31);
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const DISARMED = { ORACLE_REBASE_LIVE_ARMED: "0" };
const GWEI = 1_000_000_000n;
const ETH_USD = 3_000_000_000n; // micro-USD per ETH

const freshCl = { answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt: NOW_S - 30n };
const freshPyth = { price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime: NOW_S - 1n }; // -80 bps
const goodOracle = { chainlink: freshCl, pyth: freshPyth, deviationBps: 50n, heartbeatS: 3_600n, maxChainlinkAgeS: 60n, maxPythAgeS: 2n };

const lagPlan = (id, chain = "ethereum") => ({ kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: id, chain, grossProfitUsdMicro: 80_000_000n, netProfitUsdMicro: 60_000_000n });
const rebasePlan = (id, extra = {}) => ({ kind: "REBASE_ARB_PLAN", opportunityId: id, grossProfitUsdMicro: 50_000_000n, ...extra });
const l2 = (over = {}) => ({ chainId: 42161, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 30_000_000_000_000n, nativeUsdMicro: ETH_USD, minNetProfitUsdMicro: 1_000_000n, ...over });

const flashRoute = (over = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000", flashUsdMicroToRaw: "1000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "FROM_PLAN" },
  steps: [
    { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});

describe("W68 applyOracleRebaseEvidenceGates", () => {
  const scans = [
    { scanner: "oracle_lag", plans: [lagPlan("lag-good"), lagPlan("lag-stale"), lagPlan("lag-missing"), lagPlan("lag-arb", "arbitrum"), lagPlan("lag-arb-nofee", "arbitrum")] },
    { scanner: "rebase_arb", plans: [rebasePlan("reb-l1"), rebasePlan("reb-base", { chainId: 8453 }), rebasePlan("reb-op-thin"), rebasePlan("reb-not-accepted")] },
  ];
  const acceptedIds = new Set(["lag-good", "lag-stale", "lag-missing", "lag-arb", "lag-arb-nofee", "reb-l1", "reb-base", "reb-op-thin"]);
  const evidence = {
    byOpportunity: {
      "lag-good": { oracle: goodOracle },
      "lag-stale": { oracle: { ...goodOracle, chainlink: { ...freshCl, updatedAt: NOW_S - 4_000n }, maxChainlinkAgeS: null } },
      "lag-arb": { oracle: goodOracle, l2: l2() },
      "lag-arb-nofee": { oracle: goodOracle, l2: l2({ l1DataFeeWei: null }) },
      "reb-op-thin": { l2: l2({ chainId: 10, l1DataFeeWei: 20_000_000_000_000_000n }) },
      "reb-not-accepted": { oracle: goodOracle },
    },
  };

  it("verifies oracle evidence, enforces the L2 L1 data fee and keeps evidence-free L1 plans", () => {
    const out = applyOracleRebaseEvidenceGates({ scans, acceptedIds, evidence, nowMs: NOW_MS });
    assert.equal(out.schema, ORACLE_EVIDENCE_WIRING_SCHEMA);
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by["lag-good"].status, "PASSED");
    assert.equal(by["lag-good"].oracle.divergenceBps, 80n);
    assert.equal(by["lag-stale"].status, "VETOED");
    assert.equal(by["lag-stale"].reason, "CHAINLINK_STALE");
    assert.equal(by["lag-missing"].reason, "ORACLE_EVIDENCE_MISSING");
    assert.equal(by["lag-arb"].status, "PASSED");
    assert.equal(by["lag-arb"].l2.isL2Rollup, true);
    assert.equal(by["lag-arb-nofee"].reason, "L2_L1_DATA_FEE_REQUIRED", "Arbitrum without an L1 data fee fails closed");
    assert.equal(by["reb-l1"].status, "PASSED");
    assert.equal(by["reb-base"].reason, "L2_L1_DATA_FEE_UNACCOUNTED", "Base plan with no L2 accounting fails closed");
    assert.equal(by["reb-op-thin"].reason, "L1_DATA_FEE_UNPROFITABLE", "Optimism L1 data fee eats the edge");
    assert.equal(by["reb-not-accepted"], undefined, "the latency gate still decides first");
    assert.deepEqual([...out.acceptedIds].sort(), ["lag-arb", "lag-good", "reb-l1"]);
    // the L1-fee-aware cap: (gross - non-gas costs) in wei minus the L1 data fee
    assert.equal(out.profitCapsWei.get("lag-arb"), (80_000_000n * 10n ** 18n) / ETH_USD - 30_000_000_000_000n);
  });

  it("an owner cannot switch the L1-fee requirement off; inherited keys are no evidence", () => {
    const out = applyOracleRebaseEvidenceGates({
      scans: [{ scanner: "rebase_arb", plans: [rebasePlan("x", { chainId: 8453 }), lagPlan("constructor")] }],
      acceptedIds: new Set(["x", "constructor"]),
      evidence: { byOpportunity: { x: { l2: l2({ chainId: 8453, l1DataFeeWei: 0n, requireL1FeeOnL2: false }) } } },
      nowMs: NOW_MS,
    });
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by.x.reason, "L2_L1_DATA_FEE_REQUIRED");
    assert.equal(by.constructor.reason, "ORACLE_EVIDENCE_MISSING");
    assert.equal(out.acceptedIds.size, 0);
  });

  it("profit caps never raise a lower figure", () => {
    const caps = new Map([["r1", 10n ** 16n]]);
    const [a, b, c] = applyOracleRebaseProfitCaps(
      [{ id: "rebase_arb:r1", expectedProfitWei: 10n ** 18n }, { id: "rebase_arb:r1", expectedProfitWei: 5n }, { id: "oracle_lag:other", expectedProfitWei: 7n }],
      caps,
    );
    assert.equal(a.expectedProfitWei, 10n ** 16n);
    assert.equal(b.expectedProfitWei, 5n);
    assert.equal(c.expectedProfitWei, 7n);
  });
});

describe("W68 KEEPERS-B-7 mandatory route lint", () => {
  const scans = [{ scanner: "rebase_arb", plans: [rebasePlan("ok"), rebasePlan("zero-min"), rebasePlan("smuggle"), rebasePlan("mixed"), rebasePlan("unrouted")] }];
  const routes = new Map([
    ["ok", flashRoute()],
    ["zero-min", flashRoute({ minProfit: "0" })],
    ["smuggle", flashRoute({ steps: [{ kind: "raw", target: A(0x33), callData: "0x095ea7b3" }] })],
    ["mixed", flashRoute({ profitToken: A(0x39) })],
  ]);
  const executorByChain = new Map([[1, EXECUTOR]]);

  it("refuses zero minProfit, raw-call smuggling and residual exposure; passes a clean flat route", () => {
    const out = lintAcceptedOracleRebaseRoutes({ scans, acceptedIds: new Set(["ok", "zero-min", "smuggle", "mixed", "unrouted"]), routes, executorByChain });
    assert.deepEqual([...out.acceptedIds].sort(), ["ok", "unrouted"]);
    const why = Object.fromEntries(out.skipped.map((s) => [s.id, s.reason]));
    assert.match(why["rebase_arb:zero-min"], /^ROUTE_LINT_REFUSED: .*NON_POSITIVE_MIN_PROFIT/);
    assert.match(why["rebase_arb:smuggle"], /^ROUTE_LINT_REFUSED: /);
    assert.match(why["rebase_arb:mixed"], /SETTLEMENT_LOAN_TOKEN_MISMATCH/);
  });

  it("an executor missing on the chain and an unapproved target both refuse", () => {
    const noExec = lintAcceptedOracleRebaseRoutes({ scans, acceptedIds: new Set(["ok"]), routes, executorByChain: new Map() });
    assert.equal(noExec.acceptedIds.size, 0);
    assert.match(noExec.skipped[0].reason, /ZERO_OR_INVALID_EXECUTOR/);
    const targets = parseRouteLintTargets(`${A(0x34)}`);
    const unapproved = lintAcceptedOracleRebaseRoutes({ scans, acceptedIds: new Set(["ok"]), routes, executorByChain, allowedTargets: targets });
    assert.match(unapproved.skipped[0].reason, /UNAPPROVED_TARGET/);
    const approved = lintAcceptedOracleRebaseRoutes({ scans, acceptedIds: new Set(["ok"]), routes, executorByChain, allowedTargets: parseRouteLintTargets(`${A(0x33)}, ${WSTETH}`) });
    assert.deepEqual([...approved.acceptedIds], ["ok"]);
    assert.equal(parseRouteLintTargets(""), null);
    assert.throws(() => parseRouteLintTargets("0xnope"), /ORACLE_REBASE_V3_ALLOWED_TARGETS/);
  });
});

describe("W68 runCycle evidence wiring", () => {
  const ctx = (dir, extra = {}) => {
    const cfg = buildConfig(DISARMED, { stateDir: dir });
    const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW_MS });
    return { cfg, now: () => NOW_MS, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, ...extra };
  };
  const mkLive = (sink) => ({
    isAtomicRoute: () => false,
    execute: async (args) => {
      sink.args = args;
      return { planned: 0, broadcast: 0, results: [] };
    },
    statusFields: () => ({}),
  });

  it("absent evidence: unchanged; supplied (empty) evidence vetoes every oracle-lag plan and every L2 plan", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-oracle-"));
    try {
      const base = {};
      const d0 = await runCycle(ctx(dir, { live: mkLive(base) }));
      assert.equal("oracleEvidenceGate" in d0, false);
      assert.equal("profitCapsWei" in base.args, false);

      const sink = {};
      const doc = await runCycle(ctx(dir, { live: mkLive(sink), oracleEvidence: async () => ({ byOpportunity: {} }) }));
      const plans = sink.args.scans.flatMap((s) => s.plans);
      assert.ok(base.args.acceptedIds.size >= 6, "sample baseline accepts oracle-lag, L1 and L2 plans");
      assert.deepEqual(
        [...sink.args.acceptedIds].sort(),
        ["pendle-eth-weeth-parity-mint-02", "rebase-eth-wsteth-daily-01", "rebase-hyperevm-khype-03"],
        "only evidence-free L1 (ethereum / hyperevm) non-oracle-lag plans survive",
      );
      for (const id of sink.args.acceptedIds) {
        const plan = plans.find((p) => p.opportunityId === id);
        assert.notEqual(plan.kind, "ORACLE_LAG_PRESTAGE_PLAN", `${id}: oracle-lag plan without verified evidence never reaches the signer`);
        assert.ok(!["arbitrum", "base", "optimism"].includes(String(plan.chain ?? "").toLowerCase()), `${id}: L2 plan without L1 fee accounting`);
        assert.ok(base.args.acceptedIds.has(id), "the evidence gate never widens the latency gate");
      }
      assert.equal(doc.oracleEvidenceGate.schema, ORACLE_EVIDENCE_WIRING_SCHEMA);
      const disk = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(disk.oracleEvidenceGate.passedCount + disk.oracleEvidenceGate.vetoedCount, doc.oracleEvidenceGate.evaluations.length);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("a throwing evidence source vetoes every candidate (fail closed)", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-oracle-"));
    try {
      const sink = {};
      const doc = await runCycle(ctx(dir, {
        live: mkLive(sink),
        oracleEvidence: () => {
          throw new Error("hermes down");
        },
      }));
      assert.equal(sink.args.acceptedIds.size, 0);
      assert.match(doc.oracleEvidenceGate.error, /hermes down/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
