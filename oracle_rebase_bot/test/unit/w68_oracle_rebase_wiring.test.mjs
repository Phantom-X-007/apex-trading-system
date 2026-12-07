// W68 (Lane B): oracle_rebase_runner wiring of the PR #709 oracle_lag_evidence module — Chainlink-vs-Pyth evidence
// gate, mandatory KEEPERS-B-7 V3 route lint and KEEPERS-B-11 L2 L1-data-fee accounting, plus the PR #715 review
// round 1 regressions (P0-1, P0-2, P1-2, P1-4, P2-3). Offline: sample scans and mocked live sessions only.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm as createMockEvmAt, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import {
  ORACLE_EVIDENCE_WIRING_SCHEMA,
  applyOracleRebaseEvidenceGates,
  applyOracleRebaseProfitCaps,
  attachOracleEvidenceToScans,
  buildConfig,
  conservativeL2AccountingPlan,
  evaluateOracleRebaseWithLatencyGate,
  latencyGateInputsForPlan,
  candidateChainVeto,
  lintAcceptedOracleRebaseRoutes,
  openOracleRebaseLive,
  oracleRebaseCandidates,
  parseRouteLintTargets,
  runCycle,
} from "../../oracle_rebase_runner.mjs";
import { createCircuitBreaker } from "../../rpc_safety.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe7e7);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
const WSTETH = A(0x31);
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
// W68 round 8 (R7-2b): the mock chain stamps its head from this file's fixed clock, not the wall clock
const createMockEvm = (o = {}) => createMockEvmAt({ now: () => NOW_MS, ...o });
const DISARMED = { ORACLE_REBASE_LIVE_ARMED: "0" };
const GWEI = 1_000_000_000n;
const ETH_USD = 3_000_000_000n; // micro-USD per ETH

const freshCl = { answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt: NOW_S - 30n };
const freshPyth = { price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime: NOW_S - 1n }; // -80 bps
// nowS: the block time the evidence was read at. Ages are block time against block time; a PC clock is never used.
const goodOracle = { chainlink: freshCl, pyth: freshPyth, nowS: NOW_S, deviationBps: 50n, heartbeatS: 3_600n, maxChainlinkAgeS: 60n, maxPythAgeS: 2n };
const CHAIN = { ethereum: 1, arbitrum: 42161, base: 8453, optimism: 10 };
// One gate candidate as a scan produces it: the chain is the one the scan's RPC was VERIFIED to be (here the id the
// test states for that scan), never the label on the plan.
const cand = (plan, scanner = plan.kind === "ORACLE_LAG_PRESTAGE_PLAN" ? "oracle_lag" : "rebase_arb", chainId = CHAIN[plan.chain]) => ({ scanner, chainId, plan });

const lagPlan = (id, chain = "ethereum") => ({
  kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: id, chain, grossProfitUsdMicro: 80_000_000n, totalCostUsdMicro: 20_000_000n, netProfitUsdMicro: 60_000_000n,
});
const rebasePlan = (id, chain = "ethereum", extra = {}) => ({
  kind: "LST_REBASE_ARB_PLAN", opportunityId: id, chain, grossProfitUsdMicro: 50_000_000n, totalCostUsdMicro: 10_000_000n, netProfitUsdMicro: 40_000_000n, ...extra,
});
const l2 = (over = {}) => ({ chainId: 42161, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 30_000_000_000_000n, nativeUsdMicro: ETH_USD, minNetProfitUsdMicro: 1_000_000n, ...over });

const flatSteps = (token) => [
  { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: token, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
  { kind: "erc4626Redeem", vault: WSTETH, asset: token, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
];
const flashRoute = (over = {}) => ({
  chainId: 1, path: "FLASH_STEPS", profitToken: WETH, minProfit: "1000000000000000", flashUsdMicroToRaw: "1000000000000",
  flash: { kind: "BALANCER", provider: A(0xba), loanToken: WETH, amount: "FROM_PLAN" },
  steps: flatSteps(WETH),
  ...over,
});

describe("W68 applyOracleRebaseEvidenceGates", () => {
  // the candidates the latency gate accepted ("reb-not-accepted" was not, so it is simply not among them)
  const candidates = [
    lagPlan("lag-good"), lagPlan("lag-stale"), lagPlan("lag-missing"), lagPlan("lag-arb", "arbitrum"), lagPlan("lag-arb-nofee", "arbitrum"),
    rebasePlan("reb-l1"), rebasePlan("reb-base", "base"), rebasePlan("reb-op-thin", "optimism"),
  ].map((p) => cand(p));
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

  it("verifies oracle evidence, leaves the L1 data fee to the signer and keeps evidence-free plans", () => {
    const out = applyOracleRebaseEvidenceGates({ candidates, evidence });
    assert.equal(out.schema, ORACLE_EVIDENCE_WIRING_SCHEMA);
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by["lag-good"].status, "PASSED");
    assert.equal(by["lag-good"].oracle.divergenceBps, 80n);
    assert.equal(by["lag-stale"].reason, "CHAINLINK_STALE");
    assert.equal(by["lag-missing"].reason, "ORACLE_EVIDENCE_MISSING");
    assert.equal(by["lag-arb"].status, "PASSED");
    assert.equal(by["lag-arb"].l2.isL2Rollup, true);
    // W70: the signer reads and charges the rollup L1 data fee for the exact transaction (evm_live_signer l1FeeModelOf);
    // the gate neither requires nor subtracts one, so these three are no longer refused here (one charge, not two)
    assert.equal(by["lag-arb-nofee"].status, "PASSED");
    assert.equal(by["reb-l1"].status, "PASSED");
    assert.equal(by["reb-base"].status, "PASSED");
    assert.equal(by["reb-op-thin"].status, "PASSED");
    assert.equal(by["reb-op-thin"].l2.l1DataFeeChargedBy, "SIGNER");
    assert.equal(by["reb-not-accepted"], undefined, "the latency gate still decides first");
    assert.deepEqual([...out.acceptedIds].sort(), ["lag-arb", "lag-arb-nofee", "lag-good", "reb-base", "reb-l1", "reb-op-thin"]);
    // the decision travels with the plan object: each accepted entry is { scanner, chainId, plan, profitCap }
    const arb = out.accepted.find((e) => e.plan.opportunityId === "lag-arb");
    assert.equal(arb.plan, candidates.find((c) => c.plan.opportunityId === "lag-arb").plan, "the very plan object that was gated");
    assert.deepEqual([arb.scanner, arb.chainId], ["oracle_lag", 42161]);
    assert.equal(out.accepted.find((e) => e.plan.opportunityId === "reb-l1").profitCap, null);
    // the cap: (gross - scanner cost) in wei, gross of the L1 data fee (the signer subtracts the fee it reads)
    const cap = arb.profitCap;
    assert.deepEqual(cap, { capWei: (60_000_000n * 10n ** 18n) / ETH_USD, chainId: 42161 });
  });

  it("evidence L1-fee fields cannot move the cap (the signer charges its own read); inherited keys are no evidence", () => {
    const run = (l2Entry) => applyOracleRebaseEvidenceGates({
      candidates: [cand(rebasePlan("x", "base")), cand(lagPlan("constructor"))],
      evidence: { byOpportunity: { x: { l2: l2Entry } } },
    });
    const out = run(l2({ chainId: 8453, l1DataFeeWei: 0n, requireL1FeeOnL2: false }));
    const by = Object.fromEntries(out.evaluations.map((e) => [e.opportunityId, e]));
    assert.equal(by.x.status, "PASSED");
    assert.equal(by.constructor.reason, "ORACLE_EVIDENCE_MISSING");
    assert.deepEqual([...out.acceptedIds], ["x"]);
    const big = run(l2({ chainId: 8453, l1DataFeeWei: 10n ** 18n }));
    assert.deepEqual(big.accepted[0].profitCap, out.accepted[0].profitCap);
  });
});

describe("P0-2: the verified scan chain decides; evidence and labels cannot spoof it", () => {
  const gate = (plan, l2Entry, chainId = CHAIN[plan.chain]) =>
    applyOracleRebaseEvidenceGates({ candidates: [cand(plan, "rebase_arb", chainId)], evidence: { byOpportunity: { [plan.opportunityId]: { l2: l2Entry } } } });
  it("l2.chainId 1 / true / '42161' on an Arbitrum plan is vetoed", () => {
    assert.equal(gate(rebasePlan("a", "arbitrum"), l2({ chainId: 1, l1DataFeeWei: null })).evaluations[0].reason, "L2_CHAIN_MISMATCH");
    assert.equal(gate(rebasePlan("b", "arbitrum"), l2({ chainId: true, l1DataFeeWei: null })).evaluations[0].reason, "L2_CHAIN_INVALID");
    assert.equal(gate(rebasePlan("c", "arbitrum"), l2({ chainId: "42161" })).evaluations[0].reason, "L2_CHAIN_INVALID");
    assert.equal(gate(rebasePlan("d", "arbitrum"), l2()).evaluations[0].status, "PASSED");
    // omitting l2.chainId uses the verified scan chain (Arbitrum); no L1 fee is needed (the signer charges it)
    const { chainId: _omit, ...noChain } = l2({ l1DataFeeWei: null });
    const e = gate(rebasePlan("e", "arbitrum"), noChain);
    assert.deepEqual([e.evaluations[0].status, e.accepted[0].chainId, e.accepted[0].profitCap.chainId], ["PASSED", 42161, 42161]);
  });
  it("no verified chain, a malformed plan chainId, and unknown or disagreeing chain names fail closed", () => {
    assert.equal(gate(rebasePlan("f", "ethereum", { chainId: true }), undefined).evaluations[0].reason, "PLAN_CHAIN_INVALID");
    assert.equal(gate(rebasePlan("g", "fraxtal"), undefined, 1).evaluations[0].reason, "PLAN_CHAIN_UNKNOWN");
    assert.equal(gate(rebasePlan("h", ""), undefined, 1).evaluations[0].reason, "PLAN_CHAIN_UNKNOWN");
    // a plan that only CLAIMS a chain (label or its own chainId) with no verified scan chain is not on any chain
    assert.equal(gate(rebasePlan("i", "ethereum"), undefined, null).evaluations[0].reason, "PLAN_CHAIN_UNVERIFIED");
    assert.equal(gate(rebasePlan("j", "ethereum", { chainId: 1 }), undefined, "1").evaluations[0].reason, "PLAN_CHAIN_UNVERIFIED");
    // the label says Ethereum, the scan's RPC is Base: refused, never relabelled, never treated as an L1 plan
    assert.equal(gate(rebasePlan("k", "ethereum"), undefined, 8453).evaluations[0].reason, "PLAN_CHAIN_MISMATCH");
    assert.equal(gate(rebasePlan("l", "base", { chainId: 1 }), undefined, 8453).evaluations[0].reason, "PLAN_CHAIN_MISMATCH");
    assert.equal(candidateChainVeto({ chainId: 8453, plan: { chain: "Base" } }), null);
    assert.equal(candidateChainVeto({ chainId: 33139, plan: { chain: "chain-33139", chainId: 33139 } }), null, "an unnamed chain keeps its derived name");
    // scans without a verified chain produce candidates with chainId null; --offline-sample fixtures carry their own
    assert.deepEqual(oracleRebaseCandidates([{ scanner: "rebase_arb", plans: [{ opportunityId: "m", chainId: 1 }] }])[0].chainId, null);
    assert.deepEqual(oracleRebaseCandidates([{ scanner: "rebase_arb", chainId: 8453, plans: [{ opportunityId: "m", chainId: 1 }] }])[0].chainId, 8453);
    assert.deepEqual(oracleRebaseCandidates([{ scanner: "rebase_arb", summary: { mode: "offline_sample" }, plans: [{ opportunityId: "m", chainId: 10 }] }])[0].chainId, 10);
  });
});

describe("P1-4: real scanner plans never inflate L2 profit", () => {
  // gross $80, scanner total cost $79 (net $1), on Base with a $9 L1 data fee: a real net loss
  const realPlan = { kind: "LST_REBASE_ARB_PLAN", opportunityId: "real", chain: "base", grossProfitUsdMicro: 80_000_000n, totalCostUsdMicro: 79_000_000n, netProfitUsdMicro: 1_000_000n };
  const entry = { l2: l2({ chainId: 8453, l1DataFeeWei: 3_000_000_000_000_000n }) };
  const run = (plan) => applyOracleRebaseEvidenceGates({ candidates: [cand(plan)], evidence: { byOpportunity: { [plan.opportunityId]: entry } } });
  it("charges the scanner's totalCostUsdMicro (or caps at its net) before the L1 data fee", () => {
    assert.equal(run(realPlan).evaluations[0].status, "VETOED");
    const { totalCostUsdMicro: _t, ...netOnly } = realPlan;
    assert.equal(run(netOnly).evaluations[0].status, "VETOED");
    const { netProfitUsdMicro: _n, totalCostUsdMicro: _c, ...grossOnly } = realPlan;
    assert.equal(run(grossOnly).evaluations[0].reason, "L2_COSTS_UNKNOWN");
    assert.equal(conservativeL2AccountingPlan(realPlan).dexCostUsdMicro, 79_000_000n);
    assert.equal(conservativeL2AccountingPlan(netOnly).grossProfitUsdMicro, 1_000_000n);
    const itemized = { ...realPlan, flashFeeUsdMicro: 1n };
    assert.equal(conservativeL2AccountingPlan(itemized), itemized, "itemized plans are used as given");
  });
});

describe("P2-3: verified evidence is attached before the latency gate", () => {
  it("attachOracleEvidenceToScans puts verified oracleEvidence on the plan; the live latency inputs then carry it", () => {
    const scans = [{ scanner: "oracle_lag", plans: [lagPlan("lag-good"), lagPlan("lag-stale")] }];
    const { oracleResults, planVerdicts } = attachOracleEvidenceToScans({
      scans,
      evidence: { byOpportunity: { "lag-good": { oracle: goodOracle }, "lag-stale": { oracle: { ...goodOracle, pyth: { ...freshPyth, publishTime: NOW_S - 60n } } } } },
    });
    assert.equal(oracleResults.get("lag-good").qualified, true);
    assert.equal(oracleResults.get("lag-stale").qualified, false);
    const good = scans[0].plans.find((p) => p.opportunityId === "lag-good");
    const stale = scans[0].plans.find((p) => p.opportunityId === "lag-stale");
    assert.deepEqual([planVerdicts.get(good).qualified, planVerdicts.get(stale).qualified], [true, false], "the verdict the gate reads is keyed by the plan object");
    assert.equal(good.oracleEvidence.verified, true);
    assert.equal(stale.oracleEvidence, undefined, "unverified evidence is never attached");
    const inputs = latencyGateInputsForPlan(good, { sample: false, evalNowMs: NOW_MS });
    assert.ok(inputs.oracle, "live latency inputs now carry the verified Chainlink + Pyth evidence");
    assert.ok(!inputs.missingEvidence.includes("ORACLE_EVIDENCE_MISSING"));
    const { missingEvidence: _m, evidenceSource: _e, ...args } = inputs;
    const g = evaluateOracleRebaseWithLatencyGate({ ...args, env: DISARMED });
    assert.equal(g.oraclePassed, true, JSON.stringify(g.reasons));
    const bare = latencyGateInputsForPlan(lagPlan("x"), { sample: false, evalNowMs: NOW_MS });
    assert.ok(bare.missingEvidence.includes("ORACLE_EVIDENCE_MISSING"));
  });

  it("runCycle hands the evidence-carrying plan to the signer path", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-oracle-"));
    try {
      const cfg = buildConfig(DISARMED, { stateDir: dir });
      const breaker = createCircuitBreaker({ stateDir: dir, ...cfg.breaker, now: () => NOW_MS });
      const sink = {};
      const live = { isAtomicRoute: () => false, execute: async (a) => ((sink.args = a), { planned: 0, broadcast: 0, results: [] }), statusFields: () => ({}) };
      await runCycle({
        cfg, now: () => NOW_MS, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live,
        oracleEvidence: { byOpportunity: { "oracle-eth-chainlink-liq-01": { oracle: goodOracle } } },
      });
      assert.deepEqual(Object.keys(sink.args), ["accepted"], "the signer path receives the gate's accepted entries and nothing else");
      const entry = sink.args.accepted.find((e) => e.plan.opportunityId === "oracle-eth-chainlink-liq-01");
      assert.equal(entry.plan.oracleEvidence.verified, true);
      assert.deepEqual([entry.scanner, entry.chainId], ["oracle_lag", 1]);
      assert.equal(sink.args.accepted.some((e) => e.plan.opportunityId === "oracle-hyperevm-hype-hb-02"), false, "no evidence supplied: vetoed");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("W68 KEEPERS-B-7 mandatory route lint", () => {
  const entry = (id, chain = "ethereum", chainId = CHAIN[chain]) => ({ scanner: "rebase_arb", chainId, plan: rebasePlan(id, chain), profitCap: null });
  const ids = (out) => out.accepted.map((e) => e.plan.opportunityId).sort();
  const routes = new Map([
    ["ok", flashRoute()],
    ["zero-min", flashRoute({ minProfit: "0" })],
    ["smuggle", flashRoute({ steps: [{ kind: "raw", target: A(0x33), callData: "0x095ea7b3" }] })],
    ["mixed", flashRoute({ profitToken: A(0x39) })],
  ]);
  const executorByChain = new Map([[1, EXECUTOR]]);

  it("refuses zero minProfit, raw-call smuggling and residual exposure; passes a clean flat route", () => {
    const accepted = ["ok", "zero-min", "smuggle", "mixed", "unrouted"].map((id) => entry(id));
    const out = lintAcceptedOracleRebaseRoutes({ accepted, routes, executorByChain });
    assert.deepEqual(ids(out), ["ok", "unrouted"]);
    assert.equal(out.accepted[0], accepted[0], "an entry leaves the lint as the same object");
    const why = Object.fromEntries(out.skipped.map((s) => [s.id, s.reason]));
    assert.match(why["rebase_arb:zero-min"], /^ROUTE_LINT_REFUSED: .*NON_POSITIVE_MIN_PROFIT/);
    assert.match(why["rebase_arb:smuggle"], /^ROUTE_LINT_REFUSED: /);
    assert.match(why["rebase_arb:mixed"], /SETTLEMENT_LOAN_TOKEN_MISMATCH/);
  });

  it("no executor on the chain never falls back to route.executor; route chain must be the VERIFIED scan chain", () => {
    const spoof = new Map([["ok", flashRoute({ executor: A(0xbad) })]]);
    const noExec = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok")], routes: spoof, executorByChain: new Map() });
    assert.equal(noExec.accepted.length, 0);
    assert.equal(noExec.skipped[0].reason, "ROUTE_LINT_REFUSED: NO_EXECUTOR_FOR_CHAIN");
    const mismatch = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok", "base")], routes, executorByChain });
    assert.match(mismatch.skipped[0].reason, /ROUTE_CHAIN_MISMATCH/);
    // the plan label agrees with the chain-1 route, the scan's RPC was Base: the verified chain wins and it is refused
    const labelled = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok", "ethereum", 8453)], routes, executorByChain: new Map([[1, EXECUTOR], [8453, EXECUTOR]]) });
    assert.match(labelled.skipped[0].reason, /ROUTE_CHAIN_MISMATCH \(route 1 != verified scan chain 8453\)/);
    const unverified = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok", "ethereum", null)], routes, executorByChain });
    assert.match(unverified.skipped[0].reason, /PLAN_CHAIN_UNVERIFIED/);
    assert.deepEqual(lintAcceptedOracleRebaseRoutes({ scans: [{ scanner: "rebase_arb", plans: [rebasePlan("ok")] }], acceptedIds: new Set(["ok"]), routes, executorByChain }).accepted, [], "the old id-set call shape accepts nothing");
  });

  it("target allowlist: unapproved targets refuse; zero / bad-checksum entries are refused at parse", () => {
    const unapproved = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok")], routes, executorByChain, allowedTargets: parseRouteLintTargets(A(0x34)) });
    assert.match(unapproved.skipped[0].reason, /UNAPPROVED_TARGET/);
    const approved = lintAcceptedOracleRebaseRoutes({ accepted: [entry("ok")], routes, executorByChain, allowedTargets: parseRouteLintTargets(`${A(0x33)}, ${WSTETH}`) });
    assert.deepEqual(ids(approved), ["ok"]);
    assert.equal(parseRouteLintTargets(""), null);
    assert.throws(() => parseRouteLintTargets("0xnope"), /ORACLE_REBASE_V3_ALLOWED_TARGETS/);
    assert.throws(() => parseRouteLintTargets("0x0000000000000000000000000000000000000000"), /ORACLE_REBASE_V3_ALLOWED_TARGETS/);
    assert.ok(parseRouteLintTargets("0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"), "a valid EIP-55 checksum passes");
    assert.throws(() => parseRouteLintTargets("0xc02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"), /ORACLE_REBASE_V3_ALLOWED_TARGETS/, "a broken checksum refuses");
  });
});

// W70: the fee is the chain's own (the mock GasPriceOracle), read and charged by the signer; the bot's evidence fee is ignored
describe("P0-1: a live V3 probe at or below the L1 data fee never broadcasts on Base 8453", () => {
  const L1_FEE = 2_000_000_000_000_000n;
  const baseRoute = flashRoute({ chainId: 8453, profitToken: BASE_WETH, minProfit: "1000", flash: { kind: "BALANCER", provider: A(0xba), loanToken: BASE_WETH, amount: "FROM_PLAN" }, steps: flatSteps(BASE_WETH) });
  const flashExecutor = (actual) => ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    if (data.slice(0, 10) !== E.V3_SELECTORS.executeFlashSteps) return { revert: E.encodeV3Error("Unauthorized()") };
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > actual ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [actual, minProfit]) } : { result: "0x" };
  };
  async function runBase(actual) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: GWEI / 100n, onCall: flashExecutor(actual), l1FeeUpperBoundWei: L1_FEE });
    try {
      const keyFile = writeKeyFile(dir);
      const env = {
        ...armedEnv("ORACLE_REBASE", { keyFile, chainId: 8453, executor: EXECUTOR, extra: { ORACLE_REBASE_SUBMIT_MODE_8453: "sequencer", ORACLE_REBASE_SEQUENCER_URLS_8453: SEQUENCER_URL } }),
        ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ "base-x": baseRoute }),
      };
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      const live = await openOracleRebaseLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config,
        breaker: createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS }),
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW_MS,
      });
      try {
        const plan = rebasePlan("base-x", "base", { grossProfitUsdMicro: 1_000_000_000n, totalCostUsdMicro: 10_000_000n, optimalFlashLoanUsdMicro: 250_000_000n });
        const gate = applyOracleRebaseEvidenceGates({ candidates: [cand(plan)], evidence: { byOpportunity: { "base-x": { l2: l2({ chainId: 8453, l1DataFeeWei: L1_FEE }) } } } });
        assert.equal(gate.acceptedIds.has("base-x"), true, "the modelled edge passes the gate");
        const out = await live.execute({ accepted: gate.accepted });
        return { out, mock };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
  it("probe 0.001 ETH (> L2 execution gas, < 0.002 ETH L1 data fee) -> UNPROFITABLE: NET_BELOW_MIN, broadcast 0", async () => {
    const { out, mock } = await runBase(1_000_000_000_000_000n);
    assert.equal(out.broadcast, 0);
    assert.equal(out.results[0].outcome, "UNPROFITABLE");
    assert.match(out.results[0].reason, /^NET_BELOW_MIN/);
    assert.equal(mock.state.sequencerLog.length, 0);
    assert.ok(mock.state.l1FeeLog.length >= 1, "refused on the fee the signer read itself");
  });
  it("control: a probe well above the L1 data fee still broadcasts", async () => {
    const { out, mock } = await runBase(50_000_000_000_000_000n);
    assert.equal(out.broadcast, 1, JSON.stringify(out.results, (_, v) => (typeof v === "bigint" ? String(v) : v)));
    assert.equal(mock.state.sequencerLog.length, 1);
  });
  it("applyOracleRebaseProfitCaps never raises a lower figure and never nets the V3 conversion of an L1 fee", () => {
    // each built plan carries its OWN cap (from the gate entry it was built from); nothing is looked up by id
    const cap = { capWei: 10n ** 16n, l1DataFeeWei: 100n }; // a stray fee field is ignored (W70: the signer charges it)
    const [a, b, c, d] = applyOracleRebaseProfitCaps([
      { id: "rebase_arb:r1", expectedProfitWei: 10n ** 18n, v3: { profitToWei: (r) => r }, profitCap: cap },
      { id: "rebase_arb:r1b", expectedProfitWei: 5n, profitCap: cap },
      { id: "rebase_arb:r1", expectedProfitWei: 7n, profitCap: null }, // same id as the first, no cap of its own: untouched
      { id: "rebase_arb:r2", expectedProfitWei: 10n ** 18n, profitCap: { capWei: 10n ** 16n, l1DataFeeWei: 0n } },
    ]);
    assert.equal(a.expectedProfitWei, 10n ** 16n);
    assert.equal(a.v3.profitToWei(150n), 150n);
    assert.equal(a.v3.profitToWei(100n), 100n);
    assert.equal(b.expectedProfitWei, 5n);
    assert.equal(c.expectedProfitWei, 7n);
    assert.equal(d.expectedProfitWei, 10n ** 16n);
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

  it("disarmed + no evidence: no gate; armed with no / empty evidence vetoes every oracle-lag plan, not L2 plans", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-oracle-"));
    try {
      const d0 = await runCycle(ctx(dir));
      assert.equal("oracleEvidenceGate" in d0, false, "a disarmed cycle with no evidence source is unchanged");
      // W70: L2 plans are no longer vetoed for a missing L1-fee record: the signer reads and charges the fee itself
      const NON_LAG = ["pendle-arb-pt-matured-redeem-04", "pendle-arb-susde-parity-buy-01", "pendle-eth-weeth-parity-mint-02", "rebase-base-susds-drip-02", "rebase-eth-wsteth-daily-01", "rebase-hyperevm-khype-03"];

      // W69: an armed session with NO evidence source (the CLI wires none) still runs the gate, on empty evidence
      const base = {};
      const d1 = await runCycle(ctx(dir, { live: mkLive(base) }));
      const sent = (sinkArgs) => sinkArgs.accepted.map((e) => e.plan.opportunityId).sort();
      assert.deepEqual(sent(base.args), NON_LAG, "no evidence source still vetoes every oracle-lag plan");
      const by = Object.fromEntries(d1.oracleEvidenceGate.evaluations.map((e) => [e.opportunityId, e.reason ?? e.status]));
      assert.equal(by["rebase-base-susds-drip-02"], "PASSED");
      assert.equal(by["pendle-arb-susde-parity-buy-01"], "PASSED");
      assert.deepEqual(base.args.accepted.map((e) => [e.plan.opportunityId, e.chainId]).filter(([id]) => /-(base|arb)-/.test(id)).sort(),
        [["pendle-arb-pt-matured-redeem-04", 42161], ["pendle-arb-susde-parity-buy-01", 42161], ["rebase-base-susds-drip-02", 8453]], "each on its own verified chain");
      assert.ok(d1.nextgenPendlePythGate.acceptedCount >= 6, "the sample latency gate still accepts oracle-lag, L1 and L2 plans");

      const sink = {};
      const doc = await runCycle(ctx(dir, { live: mkLive(sink), oracleEvidence: async () => ({ byOpportunity: {} }) }));
      assert.deepEqual(sent(sink.args), NON_LAG, "only non-oracle-lag plans survive empty evidence");
      assert.equal(doc.oracleEvidenceGate.schema, ORACLE_EVIDENCE_WIRING_SCHEMA);
      const disk = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
      assert.equal(disk.oracleEvidenceGate.passedCount + disk.oracleEvidenceGate.vetoedCount, doc.oracleEvidenceGate.evaluations.length);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  for (const [label, src, why] of [
    ["throws", () => { throw new Error("hermes down"); }, /hermes down/],
    ["returns null (P1-2)", () => null, /ORACLE_EVIDENCE_SOURCE_EMPTY/],
    ["resolves undefined (P1-2)", async () => undefined, /ORACLE_EVIDENCE_SOURCE_EMPTY/],
  ]) {
    it(`an evidence source that ${label} vetoes every candidate (fail closed)`, async () => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w68-oracle-"));
      try {
        const sink = {};
        const doc = await runCycle(ctx(dir, { live: mkLive(sink), oracleEvidence: src }));
        assert.deepEqual(sink.args.accepted, []);
        assert.match(doc.oracleEvidenceGate.error, why);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    });
  }
});
