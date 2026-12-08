// W69 (Lane B): the live supplier of the latency gate's simulation record (oracle_lag_sim_evidence.mjs). Before it
// every ORACLE_LAG_PRESTAGE_PLAN stopped at the gate NO_SIMULATION_EVIDENCE. Covers: the read-only eth_call of the
// exact V3 plan at the oracle evidence's own attested block (EIP-1898 { blockHash, requireCanonical }) on >= 2
// providers, the exact BigInt profit / revert decode, the block / provider stamp, every fail-closed refusal, Gemini
// #802 follow-up 3 (the gate re-checks oracle evidence under the feed's own bounds), and main() --once passing the
// latency gate on live (mocked-transport) inputs. Offline: mocked RPC transport + fake WebSocket. No key, no network,
// nothing signed, nothing sent.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { buildOracleLagEvidence } from "../../oracle_lag_evidence.mjs";
import * as S from "../../oracle_lag_sim_evidence.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import * as RS from "../../rpc_safety.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { MAX_UINT256, functionSelector, maskAddress } from "../../../keepers_evm/evm_live_signer.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const q = (n) => `0x${BigInt(n).toString(16)}`;
const word = (addr) => `0x${addr.slice(2).padStart(64, "0")}`;
const EXECUTOR = A(0xe7e7);
const OPERATOR = A(0x0b0b);
const FEED = A(0x1111);
const USDC = A(0x41);
const BLOCK = 100n;
const TS = 1_800_000_000n;
const NOW_MS = Number((TS + 2n) * 1_000n);
const HASH = `0x${"ab".repeat(32)}`;
const FORK = `0x${"cd".repeat(32)}`;
const TAG = { blockHash: HASH, requireCanonical: true };
const ID = "eth-lag";
const GWEI = 1_000_000_000n;
const PROFIT = 50_000_000n; // 50 USDC (6 decimals) = 50 / 3000 ETH
const PROFIT_WEI = (50n * 10n ** 18n) / 3_000n;
const SEL_OPERATOR = functionSelector("operator()");
const BATCH_IN = [`${E.STEP_TUPLE}[]`, "address", "uint256"];

const route = (over = {}) => ({
  chainId: 1, path: "BATCH_STEPS", profitToken: USDC, profitTokenDecimals: 6, profitTokenPriceUsd: "1", minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: A(0x43), gem: USDC, outToken: A(0x42), usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: A(0x44), i: 1, j: 0, tokenIn: A(0x42), tokenOut: USDC },
  ],
  ...over,
});
const ENV = { ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: EXECUTOR, ORACLE_REBASE_NATIVE_USD: "3000", ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route() }) };
const revertErr = (sig, args = []) => new RS.RpcAnswerError("execution reverted", 3, E.encodeV3Error(sig, args));

/**
 * What the executor answers one simulation call (`data` = the V3 calldata, `from` = the caller): returns "0x" or
 * throws the revert. `actual` is the profit the probe reports; `floorRevert` reverts the exact (floor) calldata.
 */
function executorAnswer({ from, data }, { operator = OPERATOR, actual = PROFIT, probeError = null, probeReturns = false, exactError = null } = {}) {
  if (from !== operator) throw revertErr("Unauthorized()");
  const [, , minProfit] = E.abiDecode(BATCH_IN, `0x${data.slice(10)}`);
  if (minProfit === MAX_UINT256) {
    if (probeReturns) return "0x";
    throw probeError ?? revertErr("InsufficientProfit(uint256,uint256)", [actual, MAX_UINT256]);
  }
  if (exactError) throw exactError;
  return "0x";
}

/** Mock read transport of one provider for the simulation round. */
function simProbe(provider, o = {}) {
  const { hash = HASH, head = BLOCK, baseFee = GWEI, operator = OPERATOR, gas = 300_000n, has = true, down = false, unknownBlock = false } = o;
  const calls = [];
  const froms = [];
  return {
    provider, calls, froms,
    async call(method, params) {
      calls.push(method);
      assert.ok(RS.READ_ONLY_METHODS.has(method), `${method} is read-only`);
      if (down) throw new RS.RpcTransportError("down", { network: true });
      if (method === "eth_blockNumber") return q(head);
      if (method === "eth_getBlockByNumber") {
        assert.deepEqual(params, [q(BLOCK), false]);
        return has ? { number: q(BLOCK), hash, timestamp: q(TS), ...(baseFee === null ? {} : { baseFeePerGas: q(baseFee) }) } : null;
      }
      const [tx, at] = params;
      // #816 round 8: the pin check (Multicall3.getBlockNumber at the pinned hash) answers the block it executes at
      if (method === "eth_call" && String(tx?.to).toLowerCase() === RS.MULTICALL3_ADDRESS) {
        assert.deepEqual(at, TAG, "the pin check is pinned to the evidence block hash");
        if (unknownBlock) throw new RS.RpcAnswerError("header not found", -32000);
        return `0x${BLOCK.toString(16).padStart(64, "0")}`;
      }
      assert.equal(tx.to, EXECUTOR, "only the executor (and the Multicall3 pin check) is called");
      if (method === "eth_estimateGas") {
        assert.deepEqual(at, TAG, "eth_estimateGas is pinned by EIP-1898 to the evidence block hash too (#816 round 7)");
        executorAnswer(tx, o);
        return q(gas);
      }
      assert.equal(method, "eth_call");
      assert.deepEqual(at, TAG, "every eth_call is pinned by EIP-1898 to the evidence block hash, requireCanonical");
      if (unknownBlock) throw new RS.RpcAnswerError("header not found", -32000);
      if (tx.data === SEL_OPERATOR && operator === "revert") throw new RS.RpcAnswerError("execution reverted", 3, "0x");
      if (tx.data === SEL_OPERATOR) return operator === null ? "0x" : word(operator);
      froms.push(tx.from);
      assert.equal(tx.value, "0x0");
      return executorAnswer(tx, o);
    },
  };
}

const oracleInputs = (over = {}) => ({
  chainlink: { roundId: 5n, answer: 320_000_000_000n, updatedAt: TS - 30n, answeredInRound: 5n, decimals: 8 },
  pyth: { price: 322_000_000_000n, conf: 100_000_000n, expo: -8, publishTime: TS - 1n },
  nowS: TS, deviationBps: 50n, heartbeatS: 3_600n, preStageLeadS: 30n, maxStaleGraceS: 60n, maxPythAgeS: 5n, maxConfidenceRatioBps: 25n,
  ...over,
});
const lagPlan = () => ({ kind: "ORACLE_LAG_PRESTAGE_PLAN", scanner: "oracle_lag", opportunityId: ID, asset: "ETH", chain: "ethereum", chainId: 1, grossProfitUsdMicro: 80_000_000n, totalCostUsdMicro: 20_000_000n, netProfitUsdMicro: 60_000_000n });
const provenance = (over = {}) => ({ chainlink: { source: "onchain_multicall3", chainId: 1, feedAddress: FEED, blockNumber: BLOCK, blockHash: HASH, blockTimestampS: TS, providers: ["a.example", "b.example"], ...over } });

/** A scan whose oracle-lag plan carries verified evidence (the runner's own attach), plus the evidence it came from. */
function attested({ oracle = oracleInputs(), prov = provenance() } = {}) {
  const scan = { scanner: "oracle_lag", chainId: 1, summary: { blockNumber: BLOCK, blockTimestampS: TS }, plans: [lagPlan()] };
  const evidence = { byOpportunity: { [ID]: { oracle, ...(prov ? { provenance: prov } : {}) } } };
  const att = R.attachOracleEvidenceToScans({ scans: [scan], evidence });
  assert.equal(att.oracleResults.get(ID).qualified, true, String(att.oracleResults.get(ID).reason));
  return { scan, evidence, plan: scan.plans[0] };
}

async function simulate({ probes = [simProbe("a.example"), simProbe("b.example")], env = ENV, world = attested(), nowMs = NOW_MS, source = null } = {}) {
  const src = source ?? S.createLiveOracleLagSimulationSource({ probes, buildPlan: R.oracleLagSimPlanBuilder(env), now: () => nowMs });
  const out = await src({ scans: [world.scan], evidence: world.evidence });
  return { res: out.get(world.plan), out, probes, world, src };
}

const gateOf = (plan, res, nowMs = NOW_MS) => {
  const { missingEvidence, evidenceSource, ...args } = R.latencyGateInputsForPlan(plan, { evalNowMs: nowMs, simulation: res?.simulation ?? null, gateNowMs: nowMs });
  return { missingEvidence, gated: R.evaluateOracleRebaseWithLatencyGate({ ...args, env: { ORACLE_REBASE_LIVE_ARMED: "0" } }) };
};

describe("W69 simulation supplier: a real eth_call of the exact plan at the attested block", () => {
  it("the exact V3 plan, from the on-chain operator, pinned by block hash on 2 providers; stamped; the latency gate passes on it", async () => {
    const { res, probes, world } = await simulate({ probes: [simProbe("a.example", { gas: 300_000n }), simProbe("b.example", { gas: 310_000n })] });
    const built = R.oracleLagSimPlanBuilder(ENV)({ scanner: "oracle_lag", chainId: 1, plan: world.plan }).plan;
    assert.equal(built.to, EXECUTOR);
    assert.deepEqual(res.simulation, {
      schema: S.SIM_EVIDENCE_SCHEMA, simEngine: "local_eth_call", simReverted: false,
      gasUsed: 310_000n, gasPriceWei: 1_125_000_000n, baseFeePerGasWei: GWEI,
      grossProfitWei: PROFIT_WEI, profitRaw: PROFIT, profitToken: USDC, minProfitFloorRaw: 250_000n,
      blockNumber: BLOCK, blockHash: HASH, headBlock: BLOCK, simTsMs: NOW_MS, providers: ["a.example", "b.example"], from: OPERATOR, to: EXECUTOR,
    });
    for (const p of probes) {
      assert.deepEqual([...p.calls].sort(), ["eth_blockNumber", "eth_call", "eth_call", "eth_call", "eth_call", "eth_estimateGas", "eth_getBlockByNumber"], "reads only, nothing sent");
      assert.deepEqual(p.froms, [OPERATOR, OPERATOR], "probe + exact calldata, both from the executor's operator");
    }
    const { missingEvidence, gated } = gateOf(world.plan, res);
    assert.deepEqual([missingEvidence, gated.accepted, gated.oraclePassed, gated.revmGateVerified, gated.reasons], [[], true, true, true, []]);
    assert.equal(gated.revmGate.netProfitWei, PROFIT_WEI - 310_000n * 1_125_000_000n, "exact BigInt: probed profit less gas at the carried base fee");
    assert.equal(gated.broadcastsAttempted, 0);
  });

  it("the second cycle sends the simulation in the same round as the header read; a changed operator is re-read, never trusted", async () => {
    const order = [];
    const timed = (name, o = {}) => {
      const p = simProbe(name, o);
      return { ...p, call: async (m, params) => { order.push(m === "eth_call" && params[0].data !== SEL_OPERATOR ? "sim" : m); await new Promise((r) => setImmediate(r)); return p.call(m, params); }, inner: p };
    };
    const probes = [timed("a.example"), timed("b.example")];
    const first = await simulate({ probes });
    assert.ok(first.res.simulation);
    assert.ok(order.indexOf("sim") > order.lastIndexOf("eth_getBlockByNumber"), "first cycle: no operator known, the simulation waits for it");
    order.length = 0;
    const second = await simulate({ world: attested(), source: first.src });
    assert.ok(second.res.simulation);
    assert.ok(order.indexOf("sim") < order.lastIndexOf("eth_blockNumber"), "second cycle: one round");
    // the operator changed on-chain: the speculative calls (old operator) revert Unauthorized and are discarded
    const moved = [simProbe("a.example", { operator: A(0x0c0c) }), simProbe("b.example", { operator: A(0x0c0c) })];
    const src = S.createLiveOracleLagSimulationSource({ probes: moved, buildPlan: R.oracleLagSimPlanBuilder(ENV), now: () => NOW_MS });
    const w = attested();
    const hinted = await S.simulatePlanAtBlock({ probes: moved, built: R.oracleLagSimPlanBuilder(ENV)({ scanner: "oracle_lag", chainId: 1, plan: w.plan }).plan, block: { number: BLOCK, hash: HASH }, fromHint: OPERATOR, now: () => NOW_MS });
    assert.equal(hinted.simulation.from, A(0x0c0c));
    assert.equal((await src({ scans: [w.scan], evidence: w.evidence })).get(w.plan).simulation.from, A(0x0c0c));
  });

  it("no oracle-lag plan with verified evidence: no I/O at all", async () => {
    const probes = [simProbe("a.example"), simProbe("b.example")];
    const src = S.createLiveOracleLagSimulationSource({ probes, buildPlan: () => assert.fail("nothing to build"), now: () => NOW_MS });
    const unverified = { scanner: "oracle_lag", chainId: 1, summary: { blockNumber: BLOCK, blockTimestampS: TS }, plans: [lagPlan()] };
    assert.equal((await src({ scans: [unverified], evidence: { byOpportunity: {} } })).size, 0);
    assert.equal((await src({ scans: [], evidence: null })).size, 0);
    assert.deepEqual(probes.flatMap((p) => p.calls), []);
  });

  const two = (o) => [simProbe("a.example", o), simProbe("b.example", o)];
  const cases = [
    ["the probe reverts with another executor error", { probes: two({ probeError: revertErr("StepFailed(uint256)", [1n]) }) }, "SIM_REVERTED", /probe:StepFailed/],
    ["the probe reverts with an undecodable payload", { probes: two({ probeError: new RS.RpcAnswerError("execution reverted", 3, "0xdeadbeef") }) }, "SIM_REVERTED", /probe:UNDECODED/],
    ["the exact plan calldata reverts (profit under the owner's floor)", { probes: two({ exactError: revertErr("InsufficientProfit(uint256,uint256)", [PROFIT, 250_000n]) }) }, "SIM_REVERTED", /plan:InsufficientProfit/],
    ["the executor is paused", { probes: two({ probeError: revertErr("IsPaused()"), exactError: revertErr("IsPaused()") }) }, "SIM_REVERTED", /probe:IsPaused/],
    ["the profit probe does not revert", { probes: two({ probeReturns: true }) }, "SIM_PROBE_DID_NOT_REVERT", null],
    ["one provider reverts, one does not", { probes: [simProbe("a.example"), simProbe("b.example", { probeError: revertErr("StepFailed(uint256)", [0n]) })] }, "SIM_REVERTED", /b\.example/],
    ["providers disagree on the profit by 1 raw unit", { probes: [simProbe("a.example"), simProbe("b.example", { actual: PROFIT + 1n })] }, "SIM_PROVIDER_DISAGREE", null],
    ["providers disagree on the base fee", { probes: [simProbe("a.example"), simProbe("b.example", { baseFee: GWEI + 1n })] }, "SIM_PROVIDER_DISAGREE", null],
    ["a stale block: one provider's head is past the simulated block", { probes: [simProbe("a.example"), simProbe("b.example", { head: BLOCK + 1n })] }, "SIM_BLOCK_STALE", /head 101 > simulated 100/],
    // #816 round 6: with two providers a forked one leaves too few attesting; with three, the two on the evidence block attest
    ["a provider's block N is not the evidence block (fork / reorg)", { probes: [simProbe("a.example"), simProbe("b.example", { hash: FORK })] }, "SIM_BLOCK_MISMATCH", /b\.example/],
    ["the evidence block is not the scan block", { world: attested({ prov: provenance({ blockNumber: BLOCK - 1n }) }) }, "SIM_BLOCK_MISMATCH", /not the scan block/],
    ["the evidence names no block", { world: attested({ prov: null }) }, "SIM_EVIDENCE_BLOCK_UNKNOWN", null],
    ["no executor address", { env: { ...ENV, ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: "" } }, "SIM_NO_EXECUTOR", null],
    ["a malformed executor address", { env: { ...ENV, ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: "0x1234" } }, "SIM_NO_EXECUTOR", null],
    ["the zero executor address", { env: { ...ENV, ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: A(0) } }, "SIM_NO_EXECUTOR", null],
    ["no owner route for the opportunity", { env: { ...ENV, ORACLE_REBASE_EXECUTION_ROUTES_JSON: "" } }, "SIM_NO_ROUTE", null],
    ["a route the KEEPERS-B-7 lint refuses", { env: { ...ENV, ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route({ minProfit: "0" }) }) } }, "SIM_ROUTE_REFUSED", /ROUTE_LINT_REFUSED/],
    ["a route on another chain", { env: { ...ENV, ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route({ chainId: 8453 }) }) } }, "SIM_ROUTE_REFUSED", /ROUTE_CHAIN_MISMATCH/],
    ["an unparseable route table", { env: { ...ENV, ORACLE_REBASE_EXECUTION_ROUTES_JSON: "{not json" } }, "SIM_FAILED", null],
    ["no native price for a non-native profit token", { env: { ...ENV, ORACLE_REBASE_NATIVE_USD: "" } }, "SIM_PROFIT_WEI_UNKNOWN", null],
    ["a single provider", { probes: [simProbe("a.example")] }, "SIM_UNATTESTED", null],
    ["one provider down", { probes: [simProbe("a.example"), simProbe("b.example", { down: true })] }, "SIM_UNATTESTED", /b\.example:BLOCK_UNAVAILABLE/],
    ["one provider without block N", { probes: [simProbe("a.example"), simProbe("b.example", { has: false })] }, "SIM_UNATTESTED", /b\.example:BLOCK_UNAVAILABLE/],
    ["one provider cannot serve the block hash (no revert payload)", { probes: [simProbe("a.example"), simProbe("b.example", { unknownBlock: true })] }, "SIM_UNATTESTED", /b\.example:OPERATOR_UNREADABLE/],
    ["two endpoints of one provider are one witness", { probes: [simProbe("a.example"), simProbe("a.example")] }, "SIM_UNATTESTED", null],
    ["no probe at all", { probes: [] }, "SIM_UNATTESTED", null],
    ["operator() is the zero address", { probes: two({ operator: A(0) }) }, "SIM_EXECUTOR_UNREADABLE", null],
    ["operator() returns no data (no executor code)", { probes: two({ operator: null }) }, "SIM_EXECUTOR_UNREADABLE", null],
    ["operator() reverts (the address is not an executor)", { probes: two({ operator: "revert" }) }, "SIM_EXECUTOR_UNREADABLE", /operator\(\) reverted/],
    ["a block without a base fee", { probes: two({ baseFee: null }) }, "SIM_HEAD_OR_BASE_FEE_MALFORMED", null],
    ["a zero gas estimate", { probes: two({ gas: 0n }) }, "SIM_GAS_MALFORMED", null],
  ];
  for (const [label, opts, reason, detail] of cases) {
    it(`fails closed: ${label} -> ${reason}, no simulation record`, async () => {
      const { res, world } = await simulate(opts);
      assert.equal(res.refusedReason, reason, RS.safeJson(res));
      assert.equal(res.simulation, undefined);
      if (detail) assert.match(res.detail, detail);
      const { missingEvidence, gated } = gateOf(world.plan, res);
      assert.deepEqual(missingEvidence, ["NO_SIMULATION_EVIDENCE"]);
      assert.equal(gated.accepted, false);
      assert.ok(gated.reasons.includes("REVM_PREGATE_REQUIRED_OR_FAILED"));
    });
  }

  it("a third provider that cannot answer does not veto two that agree; the gate still judges profit and age itself", async () => {
    const { res, world } = await simulate({ probes: [simProbe("a.example"), simProbe("b.example"), simProbe("c.example", { down: true })] });
    assert.deepEqual(res.simulation.providers, ["a.example", "b.example"]);
    // a probed profit that does not cover gas is a real record, and the gate refuses it on its own arithmetic
    const thin = await simulate({ probes: [simProbe("a.example", { actual: 300_000n }), simProbe("b.example", { actual: 300_000n })] });
    assert.equal(thin.res.simulation.profitRaw, 300_000n);
    assert.ok(gateOf(thin.world.plan, thin.res).gated.reasons.includes("NET_PROFIT_AT_OR_BELOW_SAFETY_MARGIN"));
    // a record older than the gate's 1 s simulation age is refused by the gate (a cached record can never pass)
    assert.ok(gateOf(world.plan, res, NOW_MS + 1_001).gated.reasons.includes("STALE_SIMULATION_TIMESTAMP"));
    assert.equal(gateOf(world.plan, res, NOW_MS + 1_000).gated.accepted, true);
  });
});

describe("Gemini #802 follow-up 3: the latency gate re-checks oracle evidence under the feed's own bounds", () => {
  // a 3600 s-heartbeat Chainlink feed 600 s old, a Hermes quote 4 s older than the block, 150 bps apart: verified
  // oracle-lag evidence that the gate's legacy 60 s / 2.5 s / 100 bps defaults refuse on all three counts
  const slow = oracleInputs({
    chainlink: { roundId: 5n, answer: 320_000_000_000n, updatedAt: TS - 600n, answeredInRound: 5n, decimals: 8 },
    pyth: { price: 324_800_000_000n, conf: 100_000_000n, expo: -8, publishTime: TS - 4n },
  });

  it("the evidence record carries the bounds it was verified under, and the gate inputs forward them", () => {
    const ev = buildOracleLagEvidence(slow);
    assert.deepEqual([ev.verified, ev.oracleLagDetected, ev.divergenceBps], [true, true, 150n]);
    assert.deepEqual([ev.maxChainlinkAgeS, ev.maxPythAgeS, ev.maxConfidenceRatioBps, ev.maxSanityDivergenceBps], [3_660n, 5n, 25n, 5_000n]);
    const { plan } = attested({ oracle: slow });
    const { oracle } = R.latencyGateInputsForPlan(plan, { evalNowMs: NOW_MS });
    assert.deepEqual([oracle.maxChainlinkAgeMs, oracle.maxPythAgeMs, oracle.maxConfidenceBp, oracle.maxOracleDivergenceBp, oracle.nowMs], [3_660_000, 5_000, 25n, 5_000n, Number(TS * 1_000n)]);
    const g = R.verifyOracleFreshnessAndConfidence({ ...oracle, env: { ORACLE_REBASE_LIVE_ARMED: "0" } });
    assert.deepEqual([g.passed, g.reasons, g.chainlinkAgeMs, g.pythAgeMs, g.maxChainlinkAgeMs, g.maxPythAgeMs], [true, [], 600_000, 4_000, 3_660_000, 5_000]);
  });

  it("evidence that names no bounds keeps the gate's legacy defaults (fails closed); the forwarded bounds still bind", () => {
    const { plan } = attested({ oracle: slow });
    const { maxChainlinkAgeS, maxPythAgeS, maxConfidenceRatioBps, maxSanityDivergenceBps, ...bare } = plan.oracleEvidence;
    const legacy = R.latencyGateInputsForPlan({ ...plan, oracleEvidence: bare }, { evalNowMs: NOW_MS }).oracle;
    const g = R.verifyOracleFreshnessAndConfidence({ ...legacy, env: { ORACLE_REBASE_LIVE_ARMED: "0" } });
    assert.deepEqual(g.reasons, ["PYTH_STALE_ORACLE_TIMESTAMP", "CHAINLINK_STALE_ORACLE_TIMESTAMP", "ORACLE_CROSS_FEED_DIVERGENCE"]);
    // tighter bounds on the record are honoured too: a 300 s heartbeat (+60 s grace) refuses the 600 s-old round
    const tight = R.latencyGateInputsForPlan({ ...plan, oracleEvidence: { ...plan.oracleEvidence, maxChainlinkAgeS: 360n, maxPythAgeS: 3n, maxSanityDivergenceBps: 100n } }, { evalNowMs: NOW_MS }).oracle;
    assert.deepEqual(R.verifyOracleFreshnessAndConfidence({ ...tight, env: { ORACLE_REBASE_LIVE_ARMED: "0" } }).reasons, ["PYTH_STALE_ORACLE_TIMESTAMP", "CHAINLINK_STALE_ORACLE_TIMESTAMP", "ORACLE_CROSS_FEED_DIVERGENCE"]);
  });

  it("bounds above the gate's own maxima are clamped to them, never thrown on or widened past them", () => {
    const { plan } = attested({ oracle: slow });
    const big = R.latencyGateInputsForPlan({ ...plan, oracleEvidence: { ...plan.oracleEvidence, maxChainlinkAgeS: 86_400n * 30n, maxPythAgeS: 86_400n, maxSanityDivergenceBps: 50_000n, maxConfidenceRatioBps: 10_001n } }, { evalNowMs: NOW_MS }).oracle;
    assert.deepEqual([big.maxChainlinkAgeMs, big.maxPythAgeMs, big.maxOracleDivergenceBp, big.maxConfidenceBp], [86_400_000, 300_000, 10_000n, 10_000n]);
    assert.equal(R.verifyOracleFreshnessAndConfidence({ ...big, env: { ORACLE_REBASE_LIVE_ARMED: "0" } }).passed, true);
  });
});

// ---- main() --once: live inputs (mocked transport, fake Hermes socket) pass the latency gate, nothing is sent ----
const PRICE_ID = "ff".repeat(32);
const TRUE_S = TS + 2n;
class FakeWs {
  static onCreate = null;
  constructor() { this.h = {}; setImmediate(() => FakeWs.onCreate?.(this)); }
  addEventListener(type, fn) { this.h[type] = fn; }
  send() {}
  close() {}
  emit(pub) { this.h.message?.({ data: JSON.stringify({ type: "price_update", price_feed: { id: PRICE_ID, price: { price: "322000000000", conf: "100000000", expo: -8, publish_time: Number(pub) } } }) }); }
}

/** JSON-RPC fetch stub for chain 1 at block N on hosts a / b: Multicall3 feed reads plus the executor simulation. */
function fetchStub(sim = {}) {
  const log = [];
  return {
    log,
    fetchImpl: async (url, init) => {
      const host = new URL(url).hostname;
      const body = JSON.parse(init.body);
      const [tx, at] = body.params;
      log.push(`${host}:${body.method}${tx?.to === EXECUTOR ? ":executor" : ""}`);
      const reply = (payload) => ({ ok: true, status: 200, headers: { get: () => null }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, ...payload }) });
      try {
        if (body.method === "eth_chainId") return reply({ result: "0x1" });
        if (body.method === "eth_blockNumber") return reply({ result: q(BLOCK) });
        if (body.method === "eth_getBlockByNumber") return reply({ result: { number: q(BLOCK), hash: HASH, timestamp: q(TS), baseFeePerGas: q(GWEI) } });
        if (tx.to === EXECUTOR) {
          if (body.method === "eth_call") assert.deepEqual(at, TAG, "the simulation is pinned to the evidence block hash");
          if (tx.data === SEL_OPERATOR) return reply({ result: word(OPERATOR) });
          const ret = executorAnswer(tx, host.startsWith("b.") ? { ...sim, ...(sim.b ?? {}) } : sim);
          return reply({ result: body.method === "eth_estimateGas" ? q(300_000n) : ret });
        }
        assert.equal(body.method, "eth_call");
        if (tx.data === RS.FN_MC_GET_BLOCK_NUMBER.selector) return reply({ result: RS.abiEncode(["uint256"], [BLOCK]) }); // #816 round 8 pin check
        const [items] = RS.abiDecode(RS.FN_AGGREGATE3.inTypes, `0x${tx.data.slice(10)}`);
        return reply({ result: RS.abiEncode(RS.FN_AGGREGATE3.outTypes, [items.map(([target, , data]) => {
          const sel = data.slice(0, 10);
          if (target === RS.MULTICALL3_ADDRESS) return [true, RS.abiEncode(["uint256"], [sel === RS.FN_MC_GET_BLOCK_NUMBER.selector ? BLOCK : TS])];
          if (target !== FEED.toLowerCase()) return [false, "0x"];
          return sel === RS.FN_DECIMALS.selector ? [true, RS.abiEncode(["uint8"], [8n])] : [true, RS.abiEncode(RS.FN_LATEST_ROUND_DATA.outTypes, [5n, 320_000_000_000n, TS - 30n, TS - 30n, 5n])];
        })]) });
      } catch (e) {
        if (!(e instanceof RS.RpcAnswerError)) throw e;
        return reply({ error: { code: e.code, message: e.message, data: e.data } });
      }
    },
  };
}

async function runOnce({ sim = {}, env = {} } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-sim-evidence-"));
  try {
    const feeds = path.join(dir, "feeds.json");
    fs.writeFileSync(feeds, JSON.stringify([{ opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "pmm", maxFillUsd: "100000", gasCostUsd: "2" } }]));
    const stub = fetchStub(sim);
    FakeWs.onCreate = (ws) => { ws.h.open?.(); ws.emit(TS - 1n); ws.emit(TRUE_S - 1n); };
    const code = await R.main(["--once", "--state-dir", dir], {
      env: {
        ORACLE_REBASE_LIVE_ARMED: "0", ORACLE_LAG_RPC_URLS: "https://a.lag.invalid,https://b.lag.invalid", ORACLE_LAG_FEEDS_FILE: feeds,
        ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${PRICE_ID}`]: "ETH" }),
        ...ENV, ...env,
      },
      loadDotenv: false, now: () => Number(TRUE_S * 1_000n), stdout: { write: () => {} },
      fetchImpl: stub.fetchImpl, WebSocketImpl: FakeWs, onceWitnessTimeoutMs: 500, onceWitnessPollMs: 5,
    });
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    return { code, status, log: stub.log, lat: status.nextgenPendlePythGate.evaluations.find((e) => e.opportunityId === ID) };
  } finally {
    FakeWs.onCreate = null;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe("W69 main() --once wires the live simulation supplier (dry run)", () => {
  it("live oracle evidence + a live simulation at the same attested block -> the plan passes the latency gate; nothing is sent", async () => {
    const { code, status, log, lat } = await runOnce();
    assert.equal(code, 0);
    assert.deepEqual([lat.accepted, lat.oraclePassed, lat.revmGateVerified, lat.evidenceSource, lat.reasons], [true, true, true, "PLAN_EVIDENCE", []]);
    const rec = status.simulationEvidence.byOpportunity[ID].simulation;
    assert.deepEqual(
      [rec.simReverted, rec.blockNumber, rec.blockHash, rec.headBlock, rec.providers, rec.profitRaw, rec.grossProfitWei, rec.gasUsed, rec.from, rec.to],
      [false, "100", HASH, "100", ["a.lag.invalid", "b.lag.invalid"], String(PROFIT), String(PROFIT_WEI), "300000", maskAddress(OPERATOR), maskAddress(EXECUTOR)],
    );
    assert.equal(typeof status.simulationEvidence.latencyMs, "number");
    assert.equal(status.oracleEvidenceVerdicts[ID].qualified, true);
    assert.deepEqual([status.armed, status.dryRun, status.nextgenPendlePythGate.broadcastsAttempted, status.liveExecution], [false, true, 0, undefined]);
    for (const host of ["a.lag.invalid", "b.lag.invalid"]) {
      assert.equal(log.filter((l) => l === `${host}:eth_call:executor`).length, 3, `${host}: operator(), profit probe, exact calldata`);
      assert.equal(log.filter((l) => l === `${host}:eth_estimateGas:executor`).length, 1);
    }
    assert.ok(log.every((l) => /:(eth_chainId|eth_blockNumber|eth_getBlockByNumber|eth_call|eth_estimateGas)(:executor)?$/.test(l)), "read-only methods only");
  });

  it("bad live simulations -> no record, coded refusal: a revert; a provider disagreement; no executor", async () => {
    const rev = await runOnce({ sim: { probeError: revertErr("StepFailed(uint256)", [1n]) } });
    assert.equal(rev.code, 0);
    assert.deepEqual([rev.lat.accepted, rev.lat.revmGateVerified, rev.status.simulationEvidence.byOpportunity[ID].refusedReason], [false, false, "SIM_REVERTED"]);
    assert.ok(rev.lat.reasons.includes("NO_SIMULATION_EVIDENCE") && rev.lat.reasons.includes("SIM_REVERTED"), JSON.stringify(rev.lat.reasons));
    const dis = await runOnce({ sim: { b: { actual: PROFIT - 1n } } });
    assert.deepEqual([dis.lat.accepted, dis.status.simulationEvidence.byOpportunity[ID].refusedReason], [false, "SIM_PROVIDER_DISAGREE"]);
    const none = await runOnce({ env: { ORACLE_REBASE_EXECUTOR_V3_ADDRESS_1: "" } });
    assert.deepEqual([none.lat.accepted, none.status.simulationEvidence.byOpportunity[ID].refusedReason], [false, "SIM_NO_EXECUTOR"]);
    assert.ok(none.log.every((l) => !l.endsWith(":executor")), "no executor, no simulation call");
  });
});
