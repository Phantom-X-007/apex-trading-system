// W69 (Lane B): oracle_rebase_bot safety pass. Every case failed on feat/agent-desk @ 96513dae and passes after the fix.
//   P0  an armed L2 cycle with no L1-data-fee evidence reached the signer and broadcast
//   P1  a lagging RPC head produced plans in all three scanners (our stale read looked like a lagging oracle / pool)
//   P1  a reference OLDER than the on-chain oracle's own update still qualified as oracle lag
//   P1  a replayed hours-old Hermes price was fresh by receipt time
//   P1  a failed decimals() read silently became 8 decimals
//   P2  V2 pool decimals swapped when the vault is token1; failed PT oracle read fell back to a static price;
//       pyth_hermes was accepted with no endpoint / no price ids
//   latency: head + reads in ONE Multicall3 round trip (was two)
// Review round 2 (cross-vendor review of ff6e9643; every "round 2" case below failed there):
//   P0  duplicate opportunity ids / chain labels bypassed the L1 data fee veto (decisions were looked up by id)
//   P1  a slow PC clock hid a stale head; the evidence path aged oracles against the PC clock
//   P1  ApeChain / Xai (Arbitrum Orbit) read an ancestor-chain height on the single-call fast path
//   P1  future / millisecond / string / array Hermes publish_time qualified as fresh
//   P2  null decimals, missing pool decimals, a failed expiry() read and a malformed price id still produced plans;
//       V2 reserve ratio rounded in our favour; the two-step path serialized the reference request and the head read
// Offline: mock RPC / mock EVM only. No key, no network, nothing signed for a real chain.
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import { SEQUENCER_URL, armedEnv, createMockEvm, tempDir, writeKeyFile } from "../../../keepers_evm/test/unit/live_harness.mjs";
import { buildOracleLagEvidence } from "../../oracle_lag_evidence.mjs";
import { createLiveRefPriceStreamAdapter, evaluateOracleLagOpportunity, normalizeOnChainOracle, oracleLagConfigFromEnv, sampleOracleLagInputs, scanOracleLag } from "../../oracle_lag_watcher.mjs";
import * as LP from "../../oracle_rebase_live_plans.mjs";
import { oracleRebaseLiveSpec } from "../../oracle_rebase_live_plans.mjs";
import * as R from "../../oracle_rebase_runner.mjs";
import { buildConfig, openOracleRebaseLive, runCycle } from "../../oracle_rebase_runner.mjs";
import { evaluatePtMaturityConvergence, pendleArbConfigFromEnv, scanPendleArb } from "../../pendle_arb_scanner.mjs";
import { evaluateRebaseArb, poolRateWadFromReserves, rebaseArbConfigFromEnv, scanRebaseArb, sqrtPriceX96FromRateWad } from "../../rebase_arb_scanner.mjs";
import * as RS from "../../rpc_safety.mjs";

// namespace import: on a tree without the new helpers each case fails on its own instead of the file failing to load
const {
  FN_AGGREGATE3, FN_GET_RESERVES, FN_LATEST_ROUND_DATA, FN_MC_GET_BLOCK_NUMBER, FN_MC_GET_BLOCK_TIMESTAMP, FN_SLOT0, HEAD_MAX_AHEAD_MS,
  MULTICALL3_ADDRESS, MULTICALL_HEAD_FAST_PATH_CHAIN_IDS, abiDecode, abiEncode, assertHeadLive, callManyWithHead, createCircuitBreaker, createHeadLiveness,
} = RS;

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const GWEI = 1_000_000_000n;
const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const FEED = A(0x1111), VAULT = A(0x2222), POOL = A(0x3333), MARKET = A(0x4444), PT_ORACLE = A(0x5555);
const u256 = (v) => [true, abiEncode(["uint256"], [v])];
const round = (answer, updatedAtS) => [true, abiEncode(FN_LATEST_ROUND_DATA.outTypes, [5n, answer, updatedAtS, updatedAtS, 5n])];

/**
 * Mock read RPC. `chainId` is the chain it is pinned to (`verifiedChainId`, as a failover client built with
 * expectChainId exposes it); `probe: true` drops that and answers eth_chainId instead. `mcHead: true` answers
 * Multicall3 getBlockNumber / getCurrentBlockTimestamp inside the aggregate3 with `opcodeNumber` (default: the real
 * head). `rpc.head` is mutable so a test can advance or freeze the chain between scans.
 */
function mockRpc({ headTsS = NOW_S, headNumber = 100n, mcHead = true, chainId = 1, probe = false, opcodeNumber = null, handlers }) {
  const log = [];
  const rpc = {
    log,
    head: { number: headNumber, tsS: headTsS },
    ...(probe ? {} : { verifiedChainId: chainId }),
    async call(method, params) {
      log.push(method === "eth_call" ? `eth_call@${params[1]}` : method);
      if (method === "eth_chainId") return `0x${chainId.toString(16)}`;
      if (method === "eth_getBlockByNumber") return { number: `0x${rpc.head.number.toString(16)}`, timestamp: `0x${rpc.head.tsS.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
      assert.equal(method, "eth_call");
      const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${params[0].data.slice(10)}`);
      return abiEncode(FN_AGGREGATE3.outTypes, [calls.map(([target, , callData]) => {
        const sel = callData.slice(0, 10);
        if (target === MULTICALL3_ADDRESS) {
          if (!mcHead) return [false, "0x"];
          return sel === FN_MC_GET_BLOCK_NUMBER.selector ? u256(opcodeNumber ?? rpc.head.number) : sel === FN_MC_GET_BLOCK_TIMESTAMP.selector ? u256(rpc.head.tsS) : [false, "0x"];
        }
        return handlers(target, sel) ?? [false, "0x"];
      })]);
    },
  };
  return rpc;
}

/**
 * A head-liveness tracker on its own fake monotonic clock that has already seen block `number - 1` one block interval
 * earlier: the head a test serves next is an in-step ADVANCE (rule 4a). `tick(ms)` moves the monotonic clock.
 */
function warm({ number = 100n, timestampS = NOW_S, stepS = 12n } = {}) {
  let mono = 1_000;
  const tracker = createHeadLiveness({ monoMs: () => mono });
  try {
    tracker.admit({ number: number - 1n, timestampS: timestampS - stepS }, { pcNowMs: Number((timestampS - stepS) * 1_000n), maxAgeMs: 30_000n });
  } catch { /* the first sight of a client is never admitted; it is only recorded */ }
  mono += Number(stepS) * 1_000;
  return Object.assign(tracker, { tick: (ms) => { mono += ms; } });
}

function withTmp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-oracle-"));
  const file = (name, value) => {
    const p = path.join(dir, name);
    fs.writeFileSync(p, JSON.stringify(value));
    return p;
  };
  return Promise.resolve(fn({ dir, file })).finally(() => fs.rmSync(dir, { recursive: true, force: true }));
}

const feedRow = (over = {}) => ({ opportunityId: "f1", asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600, pmmOpportunity: { venue: "v", maxFillUsd: "100000", gasCostUsd: "2" }, ...over });
const vaultRow = (over = {}) => ({ opportunityId: "v1", vaultSymbol: "wstETH", assetSymbol: "WETH", vaultAddress: VAULT, poolAddress: POOL, poolKind: "v3_slot0", token0Decimals: 18, token1Decimals: 18, vaultIsToken0: true, dexPoolLiquidityUsd: "50000000", vaultInstantCapacityUsd: "1000000", maxFlashLoanUsd: "1500000", gasCostUsd: "5", ...over });
const marketRow = (over = {}) => ({ opportunityId: "m1", marketSymbol: "PT-X", sySymbol: "SY-X", marketAddress: MARKET, oracleAddress: PT_ORACLE, ytPriceInSy: "0.068", ptAmmLiquidityUsd: "25000000", ytAmmLiquidityUsd: "5000000", maxFlashLoanUsd: "500000", gasCostUsd: "5", ...over });
const SP = sqrtPriceX96FromRateWad(1_184_000_000_000_000_000n);
const lagHandlers = (headTsS) => (t, sel) => (t === FEED && sel === FN_LATEST_ROUND_DATA.selector ? round(320_000_000_000n, headTsS - 100n) : null);
const rebaseHandlers = (t, sel) => (t === VAULT ? u256(1_186_000_000_000_000_000n) : t === POOL && sel === FN_SLOT0.selector ? [true, abiEncode(FN_SLOT0.outTypes, [SP, 0n, 0n, 0n, 0n, 0n, true])] : null);
const pendleHandlers = (headTsS) => (t) => (t === MARKET ? u256(headTsS + 86_400n * 40n) : t === PT_ORACLE ? u256(942_000_000_000_000_000n) : null);

describe("P0: an armed L2 cycle with no L1-data-fee evidence never reaches the signer", () => {
  const EXECUTOR = A(0xe7e7);
  const BASE_WETH = E.WRAPPED_NATIVE_BY_CHAIN[8453];
  const SHARE = A(0x31);
  const ID = "rebase-base-susds-drip-02"; // the sample scan's Base plan
  const route = {
    chainId: 8453, path: "FLASH_STEPS", profitToken: BASE_WETH, minProfit: "1000", flashUsdMicroToRaw: "1000000000000",
    flash: { kind: "BALANCER", provider: A(0xba), loanToken: BASE_WETH, amount: "FROM_PLAN" },
    steps: [
      { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: BASE_WETH, tokenOut: SHARE, fee: 100, recipient: "$EXECUTOR" },
      { kind: "erc4626Redeem", vault: SHARE, asset: BASE_WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
    ],
  };
  const PROBED = 1_000_000_000_000_000n; // the executor reports 0.001 ETH: above L2 execution gas, the L1 data fee is unknown
  const onCall = ({ to, data }) => {
    if (to !== EXECUTOR) return null;
    const minProfit = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${data.slice(10)}`)[6];
    return minProfit > PROBED ? { revert: E.encodeV3Error("InsufficientProfit(uint256,uint256)", [PROBED, minProfit]) } : { result: "0x" };
  };

  /** One real armed cycle on Base 8453 (real openOracleRebaseLive + signer against the mock EVM), as main() runs it. */
  async function armedBaseCycle(extraCtx = {}) {
    const dir = tempDir();
    const mock = createMockEvm({ chainId: 8453, executor: EXECUTOR, baseFeeWei: GWEI / 100n, onCall });
    try {
      const env = {
        ...armedEnv("ORACLE_REBASE", { keyFile: writeKeyFile(dir), chainId: 8453, executor: EXECUTOR, extra: { ORACLE_REBASE_SUBMIT_MODE_8453: "sequencer", ORACLE_REBASE_SEQUENCER_URLS_8453: SEQUENCER_URL } }),
        ORACLE_REBASE_EXECUTION_ROUTES_JSON: JSON.stringify({ [ID]: route }),
      };
      const cfg = buildConfig({ ...env, ORACLE_REBASE_LIVE_ARMED: "0" }, { stateDir: path.join(dir, "s") });
      const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS });
      const live = await openOracleRebaseLive({
        env, cfg, armedConfig: S.resolveLiveArming(env, oracleRebaseLiveSpec(env)).config, breaker,
        deps: { live: { fetchImpl: mock.fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } }, now: () => NOW_MS,
      });
      try {
        const doc = await runCycle({ cfg, now: () => NOW_MS, cycle: 1, sample: true, breaker, rpcFor: () => null, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live, ...extraCtx });
        return { doc, sequencerSends: mock.state.sequencerLog.length };
      } finally {
        live.close();
      }
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  it("no evidence source (the CLI default): vetoed L2_L1_DATA_FEE_UNACCOUNTED, nothing signed or sent", async () => {
    const { doc, sequencerSends } = await armedBaseCycle();
    assert.equal(sequencerSends, 0, "nothing may reach the sequencer");
    assert.equal(doc.liveExecution.broadcast, 0);
    const ev = doc.oracleEvidenceGate.evaluations.find((e) => e.opportunityId === ID);
    assert.deepEqual([ev.status, ev.reason, ev.chainId], ["VETOED", "L2_L1_DATA_FEE_UNACCOUNTED", 8453]);
    assert.equal(doc.oracleEvidenceGate.acceptedIds.includes(ID), false);
    assert.equal(doc.liveExecution.results.length, 0, "the vetoed plan was never handed to the binder or the signer");
  });

  it("control: the same cycle WITH L1-data-fee evidence below the probed profit still broadcasts once", async () => {
    const l2 = { chainId: 8453, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 100_000_000_000_000n, nativeUsdMicro: 3_000_000_000n, minNetProfitUsdMicro: 1n };
    const { doc, sequencerSends } = await armedBaseCycle({ oracleEvidence: { byOpportunity: { [ID]: { l2 } } } });
    assert.equal(doc.liveExecution.broadcast, 1, JSON.stringify(doc.liveExecution.results));
    assert.equal(sequencerSends, 1);
  });
});

describe("round 2 P0: the verified scan chain and the plan object carry every decision", () => {
  const EXECUTOR = A(0xe7e7);
  const SHARE = A(0x31);
  const routeOn = (chainId) => {
    const weth = E.WRAPPED_NATIVE_BY_CHAIN[chainId];
    return {
      chainId, path: "FLASH_STEPS", profitToken: weth, minProfit: "1000", flashUsdMicroToRaw: "1000000000000",
      flash: { kind: "BALANCER", provider: A(0xba), loanToken: weth, amount: "FROM_PLAN" },
      steps: [
        { kind: "uniV3ExactInputSingle", router: A(0x33), tokenIn: weth, tokenOut: SHARE, fee: 100, recipient: "$EXECUTOR" },
        { kind: "erc4626Redeem", vault: SHARE, asset: weth, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
      ],
    };
  };
  const l2Fee = { chainId: 8453, gasUnits: 900_000n, baseFeePerGasWei: GWEI / 100n, l1DataFeeWei: 100_000_000_000_000n, nativeUsdMicro: 3_000_000_000n, minNetProfitUsdMicro: 1n };

  /**
   * One armed-shaped rebase cycle on a Base RPC (verified chain 8453): the real runCycle, evidence gate, route lint and
   * binder; only the signer session is replaced by a recorder of what would reach it.
   */
  async function baseCycle({ dir, file }, label, vaultRows, { routeChain = 8453, rpcChain = 8453, evidence = null, probe = false } = {}) {
    const routes = new Map([["same", routeOn(routeChain)]]);
    const executorByChain = new Map([[1, EXECUTOR], [8453, EXECUTOR]]);
    const cfg = buildConfig(
      { ORACLE_LAG_ENABLED: "0", PENDLE_ARB_ENABLED: "0", REBASE_ARB_CHAIN_ID: "8453", REBASE_ARB_VAULTS_FILE: file(`vaults-${label}.json`, vaultRows) },
      { stateDir: path.join(dir, `cycle-${label}`) },
    );
    const breaker = createCircuitBreaker({ stateDir: cfg.stateDir, ...cfg.breaker, now: () => NOW_MS });
    let atSigner = null;
    const live = {
      statusFields: () => ({}), isAtomicRoute: () => true,
      execute: async (args) => {
        const linted = R.lintAcceptedOracleRebaseRoutes({ ...args, routes, executorByChain });
        const built = LP.buildOracleRebaseLivePlans({ accepted: linted.accepted, routes, executorByChain, nativeUsdMicro: 3_000_000_000n });
        atSigner = { args, plans: R.applyOracleRebaseProfitCaps(built.plans), skips: [...linted.skipped, ...built.skipped] };
        return { broadcast: 0, planned: atSigner.plans.length, results: [] };
      },
    };
    const rpc = mockRpc({ chainId: rpcChain, probe, handlers: rebaseHandlers });
    const tracker = warm();
    const doc = await runCycle({
      cfg, now: () => NOW_MS, cycle: 1, sample: false, breaker, rpcFor: () => rpc, lastAlerts: new Map(), rateHistory: new Map(), say: () => {}, live,
      headLivenessFor: () => tracker, pendleStatePath: path.join(dir, "absent-pendle-state.json"), ...(evidence ? { oracleEvidence: evidence } : {}),
    });
    return { doc, atSigner, scan: doc.scanners.rebase_arb, gate: doc.oracleEvidenceGate.evaluations.map((e) => [e.status, e.chainId ?? null, e.reason ?? null]) };
  }

  it("control: a Base plan with no L1-data-fee evidence is vetoed; with it, ONE plan reaches the signer on 8453 with its own cap", () => withTmp(async (t) => {
    const noFee = await baseCycle(t, "nofee", [vaultRow({ opportunityId: "same", chain: "base" })]);
    assert.deepEqual([noFee.scan.status, noFee.scan.plans], ["OK", 1]);
    assert.deepEqual(noFee.gate, [["VETOED", 8453, "L2_L1_DATA_FEE_UNACCOUNTED"]]);
    assert.deepEqual(noFee.atSigner.plans, []);

    const withFee = await baseCycle(t, "fee", [vaultRow({ opportunityId: "same", chain: "base" })], { evidence: { byOpportunity: { same: { l2: l2Fee } } } });
    assert.deepEqual(withFee.gate, [["PASSED", 8453, null]]);
    assert.deepEqual(Object.keys(withFee.atSigner.args), ["accepted"], "the signer path is handed the gate's entries, no id set and no cap table");
    assert.deepEqual(withFee.atSigner.plans.map((p) => [p.id, p.chainId, p.profitCap.l1DataFeeWei, p.profitCap.chainId]), [["rebase_arb:same", 8453, 100_000_000_000_000n, 8453]]);
    assert.ok(withFee.atSigner.plans[0].expectedProfitWei <= withFee.atSigner.plans[0].profitCap.capWei);
  }));

  it("reviewer case DUPLICATE: two rows with one id (one labelled Base, one Ethereum) fail the scan closed; nothing reaches the signer", () => withTmp(async (t) => {
    const out = await baseCycle(t, "dup", [vaultRow({ opportunityId: "same", chain: "base" }), vaultRow({ opportunityId: "same", chain: "ethereum" })]);
    assert.deepEqual([out.scan.status, out.scan.error, out.scan.plans], ["ERROR", "INPUT_FILE_INVALID", 0]);
    assert.match(out.scan.summary.detail, /duplicate opportunityId same/);
    assert.deepEqual(out.gate, []);
    assert.deepEqual(out.atSigner.plans, [], "ff6e9643 bound TWO Base plans here with no fee cap");
    const caseOnly = await baseCycle(t, "dup-case", [vaultRow({ opportunityId: "Same" }), vaultRow({ opportunityId: "same" })]);
    assert.equal(caseOnly.scan.error, "INPUT_FILE_INVALID", "ids are compared the way routes are keyed: case-insensitively");
  }));

  it("reviewer cases SPOOFED LABEL / SPOOFED TO ETHEREUM: a row labelled Ethereum on a Base RPC is refused, whatever the route claims", () => withTmp(async (t) => {
    for (const routeChain of [8453, 1]) {
      const out = await baseCycle(t, `spoof-${routeChain}`, [vaultRow({ opportunityId: "same", chain: "ethereum" })], { routeChain });
      assert.deepEqual([out.scan.status, out.scan.plans], ["OK", 0], `route ${routeChain}`);
      assert.deepEqual(out.gate, []);
      assert.deepEqual(out.atSigner.plans, [], "ff6e9643 passed this as an L1 plan and bound Base telemetry to the Ethereum route");
    }
    const rows = async (row) => (await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_CHAIN_ID: "8453", REBASE_ARB_VAULTS_FILE: t.file("row.json", [vaultRow(row)]) }), rpc: mockRpc({ chainId: 8453, handlers: rebaseHandlers }), nowMs: NOW_MS, rateHistory: new Map(), headLiveness: warm() })).results[0];
    assert.equal((await rows({ chain: "ethereum" })).skipReason, "ROW_CHAIN_MISMATCH");
    assert.equal((await rows({ chainId: 1 })).skipReason, "ROW_CHAIN_MISMATCH");
    assert.equal((await rows({ chain: "no-such-chain" })).skipReason, "ROW_CHAIN_UNKNOWN");
    const ok = await rows({ chain: "base", chainId: 8453 });
    assert.deepEqual([ok.skipReason, ok.chain, ok.chainId], [null, "base", 8453]);
    const unlabelled = await rows({});
    assert.deepEqual([unlabelled.chain, unlabelled.chainId], ["base", 8453], "an unlabelled row takes the VERIFIED chain, not a config name");
    // the oracle-lag and Pendle scanners apply the same rule to their rows
    const lag = await scanOracleLag({
      cfg: oracleLagConfigFromEnv({ ORACLE_LAG_CHAIN_ID: "8453", ORACLE_LAG_FEEDS_FILE: t.file("feeds.json", [feedRow({ opportunityId: "a", chain: "ethereum" }), feedRow({ opportunityId: "b" })]), ORACLE_LAG_REF_QUOTES_FILE: t.file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: "3232" } }) }),
      rpc: mockRpc({ chainId: 8453, handlers: lagHandlers(NOW_S) }), nowMs: NOW_MS, headLiveness: warm(),
    });
    assert.deepEqual(lag.results.map((r) => [r.opportunityId, r.skipReason, r.chainId]), [["a", "ROW_CHAIN_MISMATCH", 8453], ["b", null, 8453]]);
    assert.deepEqual(lag.plans.map((p) => [p.opportunityId, p.chain, p.chainId]), [["b", "base", 8453]]);
    const pen = await scanPendleArb({
      cfg: pendleArbConfigFromEnv({ PENDLE_ARB_CHAIN_ID: "8453", PENDLE_ARB_MARKETS_FILE: t.file("markets.json", [marketRow({ chain: "ethereum" })]) }),
      rpc: mockRpc({ chainId: 8453, handlers: pendleHandlers(NOW_S) }), nowMs: NOW_MS, headLiveness: warm(),
    });
    assert.deepEqual([pen.plans.length, pen.results.map((r) => r.skipReason)], [0, ["ROW_CHAIN_MISMATCH"]]);
  }));

  it("the scan chain is what the RPC answers: a Base-configured scanner on an RPC that answers chain 1 refuses", () => withTmp(async (t) => {
    for (const probe of [false, true]) {
      const out = await baseCycle(t, `wrong-${probe}`, [vaultRow({ opportunityId: "same" })], { rpcChain: 1, probe });
      assert.deepEqual([out.scan.status, out.scan.error, out.scan.plans], ["ERROR", "RPC_WRONG_CHAIN", 0]);
      assert.deepEqual(out.atSigner.plans, []);
    }
    assert.throws(() => rebaseArbConfigFromEnv({ REBASE_ARB_CHAIN_ID: "8453", REBASE_ARB_CHAIN_NAME: "ethereum" }), /BAD_CONFIG.*names chain 1 but the scanner chain id is 8453/);
    assert.equal(rebaseArbConfigFromEnv({ REBASE_ARB_CHAIN_ID: "8453" }).chainName, "base", "an unset name is derived from the chain id");
    assert.equal(pendleArbConfigFromEnv({ PENDLE_ARB_CHAIN_ID: "33139" }).chainName, "chain-33139");
  }));

  it("an opportunity id carried by plans of two scanners vetoes BOTH (the L2 veto cannot be bypassed by a second plan)", () => {
    const plan = (over) => ({ kind: "LST_REBASE_ARB_PLAN", opportunityId: "same", grossProfitUsdMicro: 200_000_000n, totalCostUsdMicro: 1_000_000n, netProfitUsdMicro: 199_000_000n, optimalFlashLoanUsdMicro: 250_000_000n, ...over });
    const scans = [
      { scanner: "rebase_arb", chainId: 8453, plans: [plan({ chain: "base", chainId: 8453 })] },
      { scanner: "pendle_arb", chainId: 1, plans: [plan({ kind: "PENDLE_PARITY_ARB_PLAN", opportunityId: "SAME", chain: "ethereum", chainId: 1 })] },
    ];
    const gate = R.applyOracleRebaseEvidenceGates({ candidates: R.oracleRebaseCandidates(scans), scans, evidence: {} });
    assert.deepEqual(gate.evaluations.map((e) => [e.scanner, e.status, e.reason]), [["rebase_arb", "VETOED", "DUPLICATE_OPPORTUNITY_ID"], ["pendle_arb", "VETOED", "DUPLICATE_OPPORTUNITY_ID"]]);
    assert.deepEqual(gate.accepted, []);
    // only the L1 plan was latency-accepted: the duplicate elsewhere in the cycle still vetoes it
    const partial = R.applyOracleRebaseEvidenceGates({ candidates: R.oracleRebaseCandidates(scans).slice(1), scans, evidence: {} });
    assert.deepEqual(partial.evaluations.map((e) => e.reason), ["DUPLICATE_OPPORTUNITY_ID"]);
    // control: alone, the L1 plan passes and the Base plan is vetoed for its missing L1 data fee
    assert.deepEqual(R.applyOracleRebaseEvidenceGates({ candidates: R.oracleRebaseCandidates([scans[1]]), scans: [scans[1]], evidence: {} }).evaluations.map((e) => e.status), ["PASSED"]);
    assert.deepEqual(R.applyOracleRebaseEvidenceGates({ candidates: R.oracleRebaseCandidates([scans[0]]), scans: [scans[0]], evidence: {} }).evaluations.map((e) => e.reason), ["L2_L1_DATA_FEE_UNACCOUNTED"]);
  });

  it("the binder refuses duplicate ids, an unverified chain, a plan / route on another chain, and ignores id sets", () => {
    const routes = new Map([["same", routeOn(8453)]]);
    const executorByChain = new Map([[1, EXECUTOR], [8453, EXECUTOR]]);
    const plan = { kind: "LST_REBASE_ARB_PLAN", opportunityId: "same", chain: "base", chainId: 8453, optimalFlashLoanUsdMicro: 250_000_000n, grossProfitUsdMicro: 1_000_000n };
    const entry = (over = {}) => ({ scanner: "rebase_arb", chainId: 8453, plan, profitCap: null, ...over });
    const build = (accepted) => LP.buildOracleRebaseLivePlans({ accepted, routes, executorByChain, nativeUsdMicro: 3_000_000_000n });
    assert.deepEqual(build([entry()]).plans.map((p) => [p.id, p.chainId]), [["rebase_arb:same", 8453]]);
    assert.deepEqual(build([entry(), entry({ plan: { ...plan, opportunityId: "SAME" } })]).skipped.map((s) => s.reason), ["DUPLICATE_OPPORTUNITY_ID", "DUPLICATE_OPPORTUNITY_ID"]);
    assert.deepEqual(build([entry({ chainId: null })]).skipped.map((s) => s.reason), ["PLAN_CHAIN_UNVERIFIED"]);
    assert.deepEqual(build([entry({ chainId: 1 })]).skipped.map((s) => s.reason), ["PLAN_CHAIN_MISMATCH"], "the plan was scanned on Base");
    const ethPlan = { ...plan, chain: "ethereum", chainId: 1 };
    assert.match(build([entry({ chainId: 1, plan: ethPlan })]).skipped[0].reason, /^ROUTE_CHAIN_MISMATCH/, "a Base route never executes a chain-1 scan's plan");
    assert.deepEqual(build([]).plans, []);
    assert.deepEqual(LP.buildOracleRebaseLivePlans({ scans: [{ scanner: "rebase_arb", plans: [plan] }], acceptedIds: new Set(["same"]), routes, executorByChain }).plans, []);
    assert.equal(LP.routeChainIdOf({ chainId: "8453" }), 8453);
    for (const bad of [{ chainId: "0x2105" }, { chainId: 8453.5 }, { chainId: true }, {}]) assert.equal(LP.routeChainIdOf(bad), null);
  });
});

describe("P1: a lagging RPC head is our stale read, never an edge", () => {
  const scanAll = ({ file }, headTsS, nowMs = NOW_MS, tracker = () => warm({ timestampS: headTsS })) => Promise.all([
    scanOracleLag({
      cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: nowMs - 200, mids: { ETH: "3232" } }) }),
      rpc: mockRpc({ headTsS, handlers: lagHandlers(headTsS) }), nowMs, headLiveness: tracker(),
    }),
    scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: mockRpc({ headTsS, handlers: rebaseHandlers }), nowMs, rateHistory: new Map(), headLiveness: tracker() }),
    scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: mockRpc({ headTsS, handlers: pendleHandlers(headTsS) }), nowMs, headLiveness: tracker() }),
  ]);

  it("control: a live head yields one plan per scanner (healthy Ethereum oracle-lag, rebase and Pendle)", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S - 12n)) {
      assert.deepEqual([scan.status, scan.plans.length, scan.chainId, scan.summary.headEvidence], ["OK", 1, 1, "HEAD_ADVANCED"], scan.scanner);
      assert.deepEqual([scan.plans[0].chain, scan.plans[0].chainId], ["ethereum", 1]);
    }
  }));

  it("control: the three no-edge fixtures still produce no plan", () => withTmp(async ({ file }) => {
    const quiet = (t, sel) => (t === FEED && sel === FN_LATEST_ROUND_DATA.selector ? round(323_200_000_000n, NOW_S - 1n) : null);
    const lag = await scanOracleLag({
      cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: "3232" } }) }),
      rpc: mockRpc({ handlers: quiet }), nowMs: NOW_MS, headLiveness: warm(),
    });
    const reb = await scanRebaseArb({
      cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), nowMs: NOW_MS, rateHistory: new Map(), headLiveness: warm(),
      rpc: mockRpc({ handlers: (t, sel) => (t === VAULT ? u256(1_184_000_000_000_000_000n) : rebaseHandlers(t, sel)) }),
    });
    const pen = await scanPendleArb({
      cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), nowMs: NOW_MS, headLiveness: warm(),
      rpc: mockRpc({ handlers: (t) => (t === MARKET ? u256(NOW_S + 86_400n * 40n) : t === PT_ORACLE ? u256(932_000_000_000_000_000n) : null) }),
    });
    assert.deepEqual([lag, reb, pen].map((s) => [s.status, s.plans.length, s.results[0].skipReason]),
      [["OK", 0, "NO_IMMINENT_ORACLE_PUSH"], ["OK", 0, "NO_RATE_DISLOCATION"], ["OK", 0, "PARITY_ALIGNED"]]);
    // (the rebase fixture read INSIDE_NO_ARB_FEE_BAND before round 2: a few wei of sqrtPrice rounding dust counted as
    // a sub-fee spread; with the pool rate rounded against us on the buy side an equal rate is no dislocation at all)
  }));

  it("a head two hours behind the local clock: every scanner reports ERROR STALE_HEAD and emits no plan", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S - 7_200n)) {
      assert.deepEqual([scan.status, scan.error, scan.plans.length, scan.results.length], ["ERROR", "STALE_HEAD", 0, 0], scan.scanner);
      assert.match(scan.summary.detail, /RPC lagging or sequencer down/);
    }
  }));

  it("a head far ahead of the local clock (one clock is wrong) refuses too; the default bound is 30 s", () => withTmp(async (t) => {
    for (const scan of await scanAll(t, NOW_S + 3_600n)) assert.deepEqual([scan.status, scan.error, scan.plans.length], ["ERROR", "HEAD_AHEAD_OF_CLOCK", 0], scan.scanner);
    for (const scan of await scanAll(t, NOW_S - 31n)) assert.equal(scan.error, "STALE_HEAD", scan.scanner);
    for (const scan of await scanAll(t, NOW_S - 30n)) assert.equal(scan.status, "OK", scan.scanner);
  }));

  it("assertHeadLive (the PC window, refuse-only): exact boundaries, small forward skew tolerated, junk refused", () => {
    const head = (ts) => ({ number: 7n, timestampS: ts });
    assert.equal(assertHeadLive(head(NOW_S - 30n), NOW_MS, 30_000n).number, 7n);
    assert.throws(() => assertHeadLive(head(NOW_S - 30n), NOW_MS + 1, 30_000n), /STALE_HEAD/);
    assert.equal(assertHeadLive(head(NOW_S + HEAD_MAX_AHEAD_MS / 1_000n), NOW_MS, 30_000n).number, 7n, "a block a few seconds ahead of the PC clock is live");
    assert.throws(() => assertHeadLive(head(NOW_S + HEAD_MAX_AHEAD_MS / 1_000n + 1n), NOW_MS, 30_000n), /HEAD_AHEAD_OF_CLOCK/);
    for (const [h, now] of [[head(0n), NOW_MS], [{ number: 7n, timestampS: 1_800_000_000 }, NOW_MS], [null, NOW_MS], [head(NOW_S), Number.NaN], [head(NOW_S), 0]]) {
      assert.throws(() => assertHeadLive(h, now, 30_000n), /INVALID_HEAD/);
    }
  });

  it("ORACLE_LAG_MAX_HEAD_AGE_MS is read from env and bounded", () => {
    assert.equal(oracleLagConfigFromEnv({}).maxHeadAgeMs, 30_000n);
    assert.equal(oracleLagConfigFromEnv({ ORACLE_LAG_MAX_HEAD_AGE_MS: "5000" }).maxHeadAgeMs, 5_000n);
    assert.throws(() => oracleLagConfigFromEnv({ ORACLE_LAG_MAX_HEAD_AGE_MS: "abc" }), /ORACLE_LAG_MAX_HEAD_AGE_MS/);
  });
});

describe("round 2 P1: the PC clock can refuse a head, it can never be what admits one", () => {
  // True time is TRUE_S; the PC clock reads true time + skew. The tracker's monotonic clock advances with true time.
  const TRUE_S = NOW_S;
  const code = (fn) => {
    try {
      return fn().evidence;
    } catch (e) {
      return e.code;
    }
  };
  /** One client: `polls` are [secondsBeforeTrueNow, blockNumber, blockAgeSecondsAtThatPoll]; returns the last verdict. */
  function verdict(polls, { skewS = 0, trustedAtLast = [] } = {}) {
    let mono = 50_000;
    const tracker = createHeadLiveness({ monoMs: () => mono });
    let out = null;
    const first = polls[0][0];
    polls.forEach(([before, number, ageS], i) => {
      mono = 50_000 + (first - before) * 1_000;
      const trueNowS = TRUE_S - BigInt(before);
      out = code(() => tracker.admit({ number: BigInt(number), timestampS: trueNowS - BigInt(ageS) }, {
        pcNowMs: Number((trueNowS + BigInt(skewS)) * 1_000n), maxAgeMs: 30_000n, trusted: i === polls.length - 1 ? trustedAtLast : [],
      }));
    });
    return out;
  }
  const FRESH = [[12, 99, 12], [0, 100, 12]]; // block 100 is 12 s old, and it followed block 99 in step
  const FROZEN_72 = [[60, 100, 12], [0, 100, 72]]; // the RPC stopped: the same block, now 72 s old
  const FIRST_SIGHT_72 = [[0, 100, 72]]; // a 72 s old head on a client we have never read before
  const LAGGING_72 = [[12, 99, 72], [0, 100, 72]]; // an RPC that is steadily 72 s behind (blocks keep arriving)
  const hermes = (ageS, heldMs = 200n) => [{ timeS: TRUE_S - BigInt(ageS), heldMs }];

  it("+/-60 s host skew, fresh head: only the correct clock yields a verdict of live", () => {
    assert.equal(verdict(FRESH), "HEAD_ADVANCED");
    assert.equal(verdict(FRESH, { skewS: 60 }), "STALE_HEAD", "PC 60 s fast: the head looks 72 s old; refuse");
    assert.equal(verdict(FRESH, { skewS: -60 }), "HEAD_AHEAD_OF_CLOCK", "PC 60 s slow: the head looks 48 s in the future; refuse");
  });

  it("+/-60 s host skew, 72 s old head: refused at every skew (reviewer case: -60 s made it look 12 s old and it passed)", () => {
    for (const skewS of [0, 60, -60]) {
      assert.equal(verdict(FROZEN_72, { skewS }), "STALE_HEAD", `frozen head, skew ${skewS}`);
      assert.notEqual(verdict(FIRST_SIGHT_72, { skewS }), "HEAD_ADVANCED", `first sight, skew ${skewS}`);
    }
    assert.equal(verdict(FIRST_SIGHT_72, { skewS: -60 }), "HEAD_LIVENESS_UNPROVEN", "the PC clock says 12 s old; the PC clock alone admits nothing");
    assert.equal(verdict(FIRST_SIGHT_72), "STALE_HEAD");
    // the frozen head is refused by the monotonic bound alone: its message does not come from the PC window
    let mono = 0;
    const tracker = createHeadLiveness({ monoMs: () => mono });
    const head = { number: 100n, timestampS: TRUE_S - 72n };
    assert.throws(() => tracker.admit(head, { pcNowMs: Number((TRUE_S - 120n) * 1_000n), maxAgeMs: 30_000n }), /HEAD_AHEAD_OF_CLOCK/, "60 s earlier the slow PC clock saw this (then fresh) head as 48 s in the future");
    mono = 60_000;
    assert.throws(() => tracker.admit(head, { pcNowMs: Number((TRUE_S - 60n) * 1_000n), maxAgeMs: 30_000n }), /STALE_HEAD: block 100 is at least 60000 ms old by the monotonic clock/);
  });

  it("a trusted publisher time (Hermes publish_time) exposes a lagging head the skewed PC clock hides, and admits a fresh one at first sight", () => {
    assert.equal(verdict(LAGGING_72, { skewS: -60, trustedAtLast: hermes(1) }), "STALE_HEAD");
    assert.equal(verdict(FIRST_SIGHT_72, { skewS: -60, trustedAtLast: hermes(1) }), "STALE_HEAD");
    assert.equal(verdict([[0, 100, 12]], { trustedAtLast: hermes(1) }), "TRUSTED_TIME");
    assert.equal(verdict([[0, 100, 12]], { skewS: 60, trustedAtLast: hermes(1) }), "STALE_HEAD", "trusted time never overrides a PC-clock refusal");
    assert.equal(verdict([[0, 100, 12]], { trustedAtLast: hermes(120) }), "HEAD_LIVENESS_UNPROVEN", "a publish time 108 s behind the block is not evidence for it");
    for (const junk of [[{ timeS: 1_800_000_000, heldMs: 0n }], [{ timeS: TRUE_S, heldMs: -1n }], [{}], [null]]) assert.equal(verdict([[0, 100, 12]], { trustedAtLast: junk }), "HEAD_LIVENESS_UNPROVEN");
  });

  it("known limit, stated in the rule: a steadily lagging RPC, an equally slow PC clock and no trusted time are indistinguishable from health", () => {
    assert.equal(verdict(LAGGING_72, { skewS: -60 }), "HEAD_ADVANCED");
    assert.equal(verdict(LAGGING_72), "STALE_HEAD", "with a correct PC clock the same lag is refused");
  });

  it("regression, catch-up and stall on one client", () => {
    // a block older than the newest seen (scanners share a client; load-balanced endpoints answer a block apart) is
    // not an error while it is inside the bound; far behind, it is stale; a NEWER number dated EARLIER is another fork
    assert.equal(verdict([[4, 100, 2], [2, 101, 2], [0, 100, 6]]), "HEAD_ADVANCED");
    assert.equal(verdict([[62, 100, 2], [60, 101, 2], [0, 100, 64]]), "STALE_HEAD");
    assert.equal(verdict([[12, 100, 12], [0, 101, 40]]), "HEAD_REGRESSED");
    // block time jumps 300 s past the monotonic clock (node catching up): not proof of liveness until the next in-step block
    assert.equal(verdict([[24, 99, 312], [12, 100, 12]]), "HEAD_LIVENESS_UNPROVEN");
    assert.equal(verdict([[24, 99, 312], [12, 100, 12], [0, 101, 12]]), "HEAD_ADVANCED");
    assert.equal(verdict([[40, 99, 12], [28, 100, 12], [0, 100, 40]]), "STALE_HEAD", "a head that stops advancing ages on the monotonic clock");
    assert.equal(verdict([[30, 99, 12], [18, 100, 12], [0, 100, 30]]), "HEAD_ADVANCED", "same head re-read inside the bound stays live");
    assert.throws(() => createHeadLiveness().admit({ number: 1, timestampS: NOW_S }, { pcNowMs: NOW_MS, maxAgeMs: 30_000n }), /INVALID_HEAD/);
  });

  it("the monotonic bound looks back 10 minutes: clock drift never adds up to a refusal, a frozen head stays refused for as long as it is frozen", () => {
    // a healthy chain (12 s blocks, each seen when 2 s old) on a host whose monotonic clock runs 200 ppm fast: after
    // 20,000 blocks the drift is 48 s of accumulated error, more than the 30 s bound
    let mono = 0;
    let trueS = NOW_S;
    const tracker = createHeadLiveness({ monoMs: () => mono });
    const admit = (number, blockS) => tracker.admit({ number, timestampS: blockS }, { pcNowMs: Number(trueS * 1_000n), maxAgeMs: 30_000n });
    assert.throws(() => admit(1n, trueS - 2n), /HEAD_LIVENESS_UNPROVEN/);
    let worst = 0n;
    for (let n = 2n; n <= 20_000n; n++) {
      trueS += 12n;
      mono += 12_000 * 1.0002;
      const v = admit(n, trueS - 2n);
      if (v.ageFloorMs > worst) worst = v.ageFloorMs;
    }
    assert.ok(worst < 1_000n, `the age floor of a live head stays near zero (worst ${worst} ms)`);
    assert.equal(RS.HEAD_ANCHOR_WINDOW_MS, 600_000n);
    // now the RPC freezes on its last block: refused 40 s later, and still refused an hour later (window long gone)
    const frozenAt = trueS - 2n;
    for (const laterS of [40n, 3_600n]) {
      trueS += laterS;
      mono += Number(laterS) * 1_000;
      assert.throws(() => tracker.admit({ number: 20_000n, timestampS: frozenAt }, { pcNowMs: Number((frozenAt + 10n) * 1_000n), maxAgeMs: 30_000n }), /STALE_HEAD.*by the monotonic clock/, `frozen for ${laterS} s more, PC clock claiming 10 s`);
    }
  });

  it("all three scanners, two cycles each: +/-60 s skew with a fresh and with a 72 s old head", () => withTmp(async ({ file }) => {
    /** cycle 1 at true time T-60 (head h1), cycle 2 at T (head h2); the PC clock is off by skewS in both. */
    async function twoCycles(label, [n1, age1], [n2, age2], skewS) {
      const pc = (trueS) => Number((trueS + BigInt(skewS)) * 1_000n);
      const out = [];
      for (const kind of ["oracle_lag", "rebase_arb", "pendle_arb"]) {
        let mono = 0;
        const headLiveness = createHeadLiveness({ monoMs: () => mono });
        const t1 = TRUE_S - 60n;
        const handlers = (headTsS) => (kind === "oracle_lag" ? lagHandlers(headTsS) : kind === "rebase_arb" ? rebaseHandlers : pendleHandlers(headTsS));
        const rpc = mockRpc({ headNumber: BigInt(n1), headTsS: t1 - BigInt(age1), handlers: (t, sel) => handlers(rpc.head.tsS)(t, sel) });
        const run = (nowMs) => (kind === "oracle_lag"
          ? scanOracleLag({ cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file(`f-${label}.json`, [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file(`r-${label}.json`, { generatedAtMs: nowMs - 200, mids: { ETH: "3232" } }) }), rpc, nowMs, headLiveness })
          : kind === "rebase_arb"
            ? scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file(`v-${label}.json`, [vaultRow()]) }), rpc, nowMs, rateHistory: new Map(), headLiveness })
            : scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file(`m-${label}.json`, [marketRow()]) }), rpc, nowMs, headLiveness }));
        const first = await run(pc(t1));
        assert.equal(first.plans.length, 0, `${label} ${kind}: the first read of a client never yields a plan`);
        mono = 60_000;
        rpc.head = { number: BigInt(n2), tsS: TRUE_S - BigInt(age2) };
        const second = await run(pc(TRUE_S));
        out.push([second.status, second.error ?? null, second.plans.length]);
      }
      return out;
    }
    const all = (row) => [row, row, row];
    // fresh: block 105 (12 s old) follows block 100 (12 s old) exactly 60 s later
    assert.deepEqual(await twoCycles("fresh", [100, 12], [105, 12], 0), all(["OK", null, 1]));
    assert.deepEqual(await twoCycles("fresh+60", [100, 12], [105, 12], 60), all(["ERROR", "STALE_HEAD", 0]));
    assert.deepEqual(await twoCycles("fresh-60", [100, 12], [105, 12], -60), all(["ERROR", "HEAD_AHEAD_OF_CLOCK", 0]));
    // 72 s old: the RPC froze on block 100
    assert.deepEqual(await twoCycles("old", [100, 12], [100, 72], 0), all(["ERROR", "STALE_HEAD", 0]));
    assert.deepEqual(await twoCycles("old+60", [100, 12], [100, 72], 60), all(["ERROR", "STALE_HEAD", 0]));
    assert.deepEqual(await twoCycles("old-60", [100, 12], [100, 72], -60), all(["ERROR", "STALE_HEAD", 0]), "ff6e9643: OK with one plan per scanner");
  }));

  it("reviewer case, single scan: a 72 s old head with the host 60 s slow yields no plan in any scanner", () => withTmp(async ({ file }) => {
    const headTsS = NOW_S - 72n;
    const nowMs = NOW_MS - 60_000;
    const scans = await Promise.all([
      scanOracleLag({ cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: nowMs - 200, mids: { ETH: "3232" } }) }), rpc: mockRpc({ headTsS, handlers: lagHandlers(headTsS) }), nowMs }),
      scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: mockRpc({ headTsS, handlers: rebaseHandlers }), nowMs, rateHistory: new Map() }),
      scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: mockRpc({ headTsS, handlers: pendleHandlers(headTsS) }), nowMs }),
    ]);
    for (const scan of scans) assert.deepEqual([scan.status, scan.error, scan.plans.length], ["ERROR", "HEAD_LIVENESS_UNPROVEN", 0], scan.scanner);
  }));

  it("a fresh Hermes frame in hand is trusted time for every scanner: it exposes a lagging head under a slow PC clock and admits a live head at first sight", () => withTmp(async ({ file }) => {
    class Ws {
      constructor() { Ws.last = this; this.h = {}; }
      addEventListener(type, fn) { this.h[type] = fn; }
      send() {}
      close() {}
    }
    const id = "ff".repeat(32);
    const hermes = (pcNowMs, publishTimeS) => {
      const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [id]: "ETH" }, WebSocketImpl: Ws, nowMs: () => pcNowMs, env: {} });
      Ws.last.h.open();
      Ws.last.h.message({ data: JSON.stringify({ type: "price_update", price_feed: { id, price: { price: "323200000000", conf: "100000000", expo: -8, publish_time: Number(publishTimeS) } } }) });
      return stream;
    };
    // host 60 s slow, RPC steadily 72 s behind (blocks keep arriving): the PC clock says 12 s, the publisher says 71 s
    const slowPc = NOW_MS - 60_000;
    const lagTs = NOW_S - 72n;
    const stream = hermes(slowPc, NOW_S - 1n);
    assert.deepEqual(stream.trustedTimes({ nowMs: slowPc }), [{ timeS: NOW_S - 1n, heldMs: 0n }], "held-time is an interval on one clock: the skew does not hide the frame");
    assert.deepEqual(Object.keys(stream.getFreshMids({ nowMs: slowPc }).mids), [], "as a PRICE the frame is refused on this PC (it looks 59 s in the future)");
    const rebase = (trustedTimes) => scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: mockRpc({ headTsS: lagTs, handlers: rebaseHandlers }), nowMs: slowPc, rateHistory: new Map(), headLiveness: warm({ timestampS: lagTs }), trustedTimes });
    const pendle = (trustedTimes) => scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: mockRpc({ headTsS: lagTs, handlers: pendleHandlers(lagTs) }), nowMs: slowPc, headLiveness: warm({ timestampS: lagTs }), trustedTimes });
    for (const scan of [await rebase(stream.trustedTimes({ nowMs: slowPc })), await pendle(stream.trustedTimes({ nowMs: slowPc }))]) {
      assert.deepEqual([scan.status, scan.error, scan.plans.length], ["ERROR", "STALE_HEAD", 0], scan.scanner);
      assert.match(scan.summary.detail, /at least 71000 ms old against a trusted time in hand/);
    }
    assert.equal((await rebase([])).plans.length, 1, "without trusted time this is the stated limit of rule 4a");
    stream.close();
    // correct PC clock, first read of a client: the frame both prices the feed and proves the head live
    const live = hermes(NOW_MS, NOW_S - 1n);
    const cfg = oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]) });
    const first = await scanOracleLag({ cfg, rpc: mockRpc({ headTsS: NOW_S - 12n, handlers: lagHandlers(NOW_S - 12n) }), refStream: live, nowMs: NOW_MS });
    assert.deepEqual([first.status, first.plans.length, first.summary.headEvidence], ["OK", 1, "TRUSTED_TIME"]);
    // the same frame against a head 40 s behind it: refused by the publisher's clock although no block was seen before
    const behind = await scanOracleLag({ cfg, rpc: mockRpc({ headTsS: NOW_S - 41n, handlers: lagHandlers(NOW_S - 41n) }), refStream: live, nowMs: NOW_MS });
    assert.deepEqual([behind.status, behind.error, behind.plans.length], ["ERROR", "STALE_HEAD", 0]);
    live.close();
  }));

  it("the RPC endpoint's own HTTP Date header is trusted time: a steadily lagging node behind it is refused under a slow PC clock, a live one is admitted at first read", () => withTmp(async ({ file }) => {
    /** A real makeFailoverRpc client over a fetch stub that serves `node` (a mockRpc) with a `Date` header of `trueNowS`. */
    const httpRpc = (node, trueNowS) => RS.makeFailoverRpc(["https://rpc.example.invalid"], {
      expectChainId: 1, retries: 0,
      fetchImpl: async (_url, init) => {
        const body = JSON.parse(init.body);
        const result = await node.call(body.method, body.params);
        return {
          ok: true, status: 200,
          headers: { get: (k) => (trueNowS !== null && k.toLowerCase() === "date" ? new Date(Number(trueNowS) * 1_000).toUTCString() : null) },
          text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }, (_, v) => (typeof v === "bigint" ? `0x${v.toString(16)}` : v)),
        };
      },
    });
    const cfg = rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) });
    const scan = (rpc, nowMs, headLiveness) => scanRebaseArb({ cfg, rpc, nowMs, rateHistory: new Map(), ...(headLiveness ? { headLiveness } : {}) });
    const view = (s) => [s.status, s.error ?? null, s.plans.length];
    const lagTs = NOW_S - 72n; // the node is 72 s behind; blocks keep arriving in step (warm), the PC clock is 60 s slow
    const slowPc = NOW_MS - 60_000;
    const lagging = () => mockRpc({ probe: true, headTsS: lagTs, handlers: rebaseHandlers });
    const withDate = await scan(httpRpc(lagging(), NOW_S), slowPc, warm({ timestampS: lagTs }));
    assert.deepEqual(view(withDate), ["ERROR", "STALE_HEAD", 0]);
    assert.match(withDate.summary.detail, /at least 72\d\d\d ms old against a trusted time in hand/);
    assert.deepEqual(view(await scan(httpRpc(lagging(), null), slowPc, warm({ timestampS: lagTs }))), ["OK", null, 1], "no Date header and no other trusted time: the stated limit");
    // a live node, correct PC clock, the very first read of this client: the Date header is the proof of liveness
    const fresh = () => mockRpc({ probe: true, headTsS: NOW_S - 12n, handlers: rebaseHandlers });
    const first = await scan(httpRpc(fresh(), NOW_S), NOW_MS);
    assert.deepEqual([...view(first), first.summary.headEvidence], ["OK", null, 1, "TRUSTED_TIME"]);
    assert.deepEqual(view(await scan(httpRpc(fresh(), null), NOW_MS)), ["ERROR", "HEAD_LIVENESS_UNPROVEN", 0], "without it the first read admits nothing");
    assert.deepEqual(view(await scan(httpRpc(fresh(), NOW_S), NOW_MS + 60_000)), ["ERROR", "STALE_HEAD", 0], "a Date header never overrides a PC-clock refusal");
    // junk Date headers are ignored, never trusted
    const junk = RS.makeRpc("https://rpc.example.invalid", { retries: 0, fetchImpl: async (_u, init) => ({ ok: true, status: 200, headers: { get: () => "not a date" }, text: async () => JSON.stringify({ jsonrpc: "2.0", id: JSON.parse(init.body).id, result: "0x1" }) }) });
    await junk.call("eth_chainId", []);
    assert.equal(junk.serverTime(), null);
  }));

  it("oracle ages in the evidence path are block time only: a +/-60 s PC clock changes nothing, and a wall clock is refused", () => {
    const cl = (updatedAt) => ({ answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt });
    const py = (publishTime) => ({ price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime });
    const oracle = { chainlink: cl(NOW_S - 3n), pyth: py(NOW_S - 2n), deviationBps: 50n, maxChainlinkAgeS: 60n };
    const plan = { kind: "ORACLE_LAG_PRESTAGE_PLAN", opportunityId: "attach", chain: "ethereum", chainId: 1 };
    const attach = (entryClock, summary = { blockTimestampS: NOW_S }) => {
      const scans = [{ scanner: "oracle_lag", chainId: 1, summary, plans: [plan] }];
      const out = R.attachOracleEvidenceToScans({ scans, evidence: { byOpportunity: { attach: { oracle: { ...oracle, ...entryClock } } } } });
      return { verdict: out.planVerdicts.get(scans[0].plans[0]), plan: scans[0].plans[0] };
    };
    for (const entryClock of [{}, { nowMs: NOW_MS + 60_000 }, { nowMs: NOW_MS - 60_000 }, { nowS: NOW_S + 60n }]) {
      const { verdict, plan: attached } = attach(entryClock);
      assert.deepEqual([verdict.qualified, verdict.summary.chainlinkAgeS, verdict.summary.pythAgeS], [true, 3n, 2n], JSON.stringify(Object.keys(entryClock)));
      assert.equal(attached.oracleEvidence.nowS, NOW_S, "ages are against the scan's own head time");
      // the latency gate's clock is that block time too, whatever the PC clock (evalNowMs) says
      for (const evalNowMs of [NOW_MS, NOW_MS + 60_000, NOW_MS - 60_000]) assert.equal(R.latencyGateInputsForPlan(attached, { sample: false, evalNowMs }).oracle.nowMs, NOW_MS);
    }
    assert.equal(attach({ nowMs: NOW_MS }, {}).verdict.reason, "EVIDENCE_BLOCK_TIME_MISSING", "no head time and no stated block time: refused, never PC time");
    assert.equal(attach({ nowS: NOW_S }, {}).verdict.qualified, true, "a source may state the block time it read at");
    const base = { chainlink: cl(NOW_S - 3n), pyth: py(NOW_S - 2n), deviationBps: 50n, maxChainlinkAgeS: 60n };
    assert.throws(() => buildOracleLagEvidence({ ...base, nowMs: NOW_MS - 60_000 }), /WALL_CLOCK_REFUSED/);
    assert.throws(() => buildOracleLagEvidence({ ...base, nowS: NOW_S, nowMs: NOW_MS }), /WALL_CLOCK_REFUSED/);
    assert.throws(() => buildOracleLagEvidence(base), /MISSING_CLOCK/);
    assert.equal(buildOracleLagEvidence({ ...base, nowS: NOW_S }).nowS, NOW_S);
  });
});

describe("latency: head and reads in one Multicall3 round trip", () => {
  const items = [{ target: FEED, fn: FN_LATEST_ROUND_DATA, args: [] }];
  const handlers = lagHandlers(NOW_S);

  it("fast path: ONE eth_call at latest returns the head and the same replies as the two-step path", async () => {
    const fast = mockRpc({ headNumber: 4_242n, handlers });
    const a = await callManyWithHead(fast, items, { chainId: 1 });
    assert.deepEqual(fast.log, ["eth_call@latest"]);
    assert.deepEqual([a.head.number, a.head.timestampS], [4_242n, NOW_S]);
    const slow = mockRpc({ headNumber: 4_242n, handlers });
    const b = await callManyWithHead(slow, items, { chainId: 42161 });
    assert.deepEqual(slow.log, ["eth_getBlockByNumber", "eth_call@0x1092"], "Arbitrum: block.number is the L1 block, so the head comes from eth_getBlockByNumber");
    assert.deepEqual([b.head.number, b.head.timestampS], [4_242n, NOW_S]);
    assert.deepEqual(a.replies, b.replies);
  });

  it("a Multicall3 without the head calls falls back once, then goes straight to the two-step path", async () => {
    const rpc = mockRpc({ mcHead: false, handlers });
    const first = await callManyWithHead(rpc, items, { chainId: 1 });
    assert.deepEqual(rpc.log, ["eth_call@latest", "eth_getBlockByNumber", "eth_call@0x64"]);
    assert.equal(first.replies[0].ok, true);
    rpc.log.length = 0;
    await callManyWithHead(rpc, items, { chainId: 1 });
    assert.deepEqual(rpc.log, ["eth_getBlockByNumber", "eth_call@0x64"]);
  });

  it("a batch too large for one aggregate3 keeps the block-pinned two-step path", async () => {
    const rpc = mockRpc({ handlers });
    const many = Array.from({ length: 9 }, () => items[0]);
    const out = await callManyWithHead(rpc, many, { chainId: 1, chunkSize: 10 });
    assert.equal(rpc.log[0], "eth_getBlockByNumber");
    assert.ok(rpc.log.slice(1).every((l) => l === "eth_call@0x64"));
    assert.equal(out.replies.length, 9);
  });

  it("each scanner costs one RPC round trip on Ethereum (was two)", () => withTmp(async ({ file }) => {
    const lag = mockRpc({ handlers });
    await scanOracleLag({ cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: "3232" } }) }), rpc: lag, nowMs: NOW_MS, headLiveness: warm() });
    const reb = mockRpc({ handlers: rebaseHandlers });
    await scanRebaseArb({ cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow()]) }), rpc: reb, nowMs: NOW_MS, rateHistory: new Map(), headLiveness: warm() });
    const pen = mockRpc({ handlers: pendleHandlers(NOW_S) });
    await scanPendleArb({ cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [marketRow()]) }), rpc: pen, nowMs: NOW_MS, headLiveness: warm() });
    for (const rpc of [lag, reb, pen]) assert.deepEqual(rpc.log, ["eth_call@latest"]);
  }));
});

describe("round 2 P1: the single-call fast path is an allowlist of verified chains", () => {
  const items = [{ target: FEED, fn: FN_LATEST_ROUND_DATA, args: [] }];
  const RPC_HEIGHT = 40_000_100n;
  const ANCESTOR_HEIGHT = 20_000_000n; // what block.number reports inside a contract on an Arbitrum-family chain

  it("the allowlist is exactly the verified set; every Arbitrum-family chain, zkSync, Base and any unknown id are outside it", () => {
    assert.deepEqual([...MULTICALL_HEAD_FAST_PATH_CHAIN_IDS].sort((a, b) => a - b), [1, 10, 130, 480, 34443, 57073, 7777777]);
    for (const id of [42161, 42170, 421614, 33139, 660279, 324, 8453, 59144, 534352, 81457, 5000, 999, 43114, 999_999]) assert.equal(MULTICALL_HEAD_FAST_PATH_CHAIN_IDS.has(id), false, String(id));
  });

  it("reviewer cases CHAIN 33139 / 660279 (ApeChain, Xai): the head is the RPC's own height, never the in-contract one", async () => {
    for (const chainId of [42161, 42170, 421614, 324, 33139, 660279, 8453, 999_999, null, undefined, "1", 1n]) {
      const rpc = mockRpc({ chainId: 1, headNumber: RPC_HEIGHT, opcodeNumber: ANCESTOR_HEIGHT, handlers: lagHandlers(NOW_S) });
      const out = await callManyWithHead(rpc, items, { chainId });
      assert.deepEqual(rpc.log, ["eth_getBlockByNumber", "eth_call@0x2625a64"], `chain ${String(chainId)}: two-step, reads pinned to the head`);
      assert.equal(out.head.number, RPC_HEIGHT);
    }
    const eth = mockRpc({ headNumber: RPC_HEIGHT, handlers: lagHandlers(NOW_S) });
    assert.equal((await callManyWithHead(eth, items, { chainId: 1 })).head.number, RPC_HEIGHT);
    assert.deepEqual(eth.log, ["eth_call@latest"]);
  });

  it("reviewer case REBASE chain 33139 / 660279: twenty blocks after the jump the repricing window is expired, as on Arbitrum One", () => withTmp(async ({ file }) => {
    for (const chainId of [42161, 33139, 660279]) {
      const rateHistory = new Map();
      const cfg = rebaseArbConfigFromEnv({ REBASE_ARB_CHAIN_ID: String(chainId), REBASE_ARB_VAULTS_FILE: file("orbit-vault.json", [vaultRow()]) });
      let rate = 1_184_000_000_000_000_000n;
      const rpc = mockRpc({ chainId, headNumber: RPC_HEIGHT, opcodeNumber: ANCESTOR_HEIGHT, handlers: (t, sel) => (t === VAULT ? u256(rate) : rebaseHandlers(t, sel)) });
      const headLiveness = warm({ number: RPC_HEIGHT });
      const step = async (height, newRate) => {
        rpc.head = { number: height, tsS: NOW_S };
        rate = newRate;
        const s = await scanRebaseArb({ cfg, rpc, rateHistory, nowMs: NOW_MS, headLiveness });
        return [s.status, s.plans.length, s.results[0]?.skipReason ?? null, s.summary.blockNumber, s.results[0]?.blocksSinceRebase];
      };
      assert.deepEqual(await step(RPC_HEIGHT, 1_184_000_000_000_000_000n), ["OK", 0, "NO_RATE_DISLOCATION", RPC_HEIGHT, 0n], `seed ${chainId}`);
      assert.deepEqual(await step(RPC_HEIGHT + 1n, 1_186_000_000_000_000_000n), ["OK", 1, null, RPC_HEIGHT + 1n, 0n], `jump ${chainId}`);
      assert.deepEqual(await step(RPC_HEIGHT + 21n, 1_186_000_000_000_000_000n), ["OK", 0, "REPRICING_WINDOW_EXPIRED", RPC_HEIGHT + 21n, 20n], `ff6e9643 on ${chainId}: blocksSinceRebase 0 and a plan`);
    }
  }));
});

describe("P1: the reference must be the newer side", () => {
  const cl = (updatedAt) => ({ answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt });
  const py = (publishTime) => ({ price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime }); // -80 bp
  const build = (over) => buildOracleLagEvidence({ nowS: NOW_S, deviationBps: 50n, heartbeatS: 3_600n, maxPythAgeS: 5n, ...over });

  it("evidence: Pyth published BEFORE the Chainlink update is refused REFERENCE_OLDER_THAN_ORACLE", () => {
    const ev = build({ chainlink: cl(NOW_S - 1n), pyth: py(NOW_S - 4n) });
    assert.deepEqual([ev.verified, ev.oracleLagDetected, ev.stale, ev.reason], [false, false, true, "REFERENCE_OLDER_THAN_ORACLE"]);
    assert.equal(ev.pyth, null, "an unverified record carries no feed payload");
    const dex = build({ chainlink: cl(NOW_S - 1n), dexSpot: { priceWad: 3_174_400_000_000_000_000_000n, publishTime: NOW_S - 4n } });
    assert.equal(dex.reason, "REFERENCE_OLDER_THAN_ORACLE");
  });

  it("round 2: the SAME second refuses (1 s stamps cannot prove the reference came second); one second newer qualifies", () => {
    const equal = build({ chainlink: cl(NOW_S - 1n), pyth: py(NOW_S - 1n) });
    assert.deepEqual([equal.verified, equal.oracleLagDetected, equal.reason], [false, false, "REFERENCE_OLDER_THAN_ORACLE"]);
    const newer = build({ chainlink: cl(NOW_S - 1n), pyth: py(NOW_S) });
    assert.deepEqual([newer.verified, newer.oracleLagDetected, newer.reason], [true, true, "ORACLE_LAG_DEVIATION"]);
  });

  it("watcher: a Hermes reference published at or before the on-chain update skips REF_OLDER_THAN_ORACLE", () => {
    const [sample] = sampleOracleLagInputs(NOW_MS); // executable; oracle updated at nowS - 420
    const base = { ...sample, oracle: { ...sample.oracle, updatedAtS: sample.nowS - 5n } }; // a recent on-chain update
    const updatedAtS = base.oracle.updatedAtS;
    assert.equal(evaluateOracleLagOpportunity(base).executable, true);
    for (const pub of [updatedAtS - 1n, updatedAtS]) {
      const r = evaluateOracleLagOpportunity({ ...base, refPublishTimeS: pub });
      assert.deepEqual([r.executable, r.skipReason], [false, "REF_OLDER_THAN_ORACLE"]);
    }
    assert.equal(evaluateOracleLagOpportunity({ ...base, refPublishTimeS: updatedAtS + 1n }).executable, true);
  });

  it("round 2: a reference publish time is judged against BLOCK time (not ahead of a live head, not stale behind it)", () => {
    const [sample] = sampleOracleLagInputs(NOW_MS);
    const nowS = sample.nowS;
    const at = (refPublishTimeS, cfg = {}) => evaluateOracleLagOpportunity({ ...sample, refPublishTimeS }, cfg).skipReason;
    assert.equal(at(nowS + 30n), null, "a publish up to maxHeadAge past the block time is consistent with a live head");
    assert.equal(at(nowS + 31n), "REF_PUBLISH_AHEAD_OF_BLOCK");
    assert.equal(at(nowS + 3_600n), "REF_PUBLISH_AHEAD_OF_BLOCK", "reviewer case: +1 h qualified on ff6e9643");
    assert.equal(at(nowS * 1_000n), "REF_PUBLISH_AHEAD_OF_BLOCK", "reviewer case: a millisecond epoch");
    assert.equal(at(nowS + 6n, { maxHeadAgeMs: 5_000n }), "REF_PUBLISH_AHEAD_OF_BLOCK");
    assert.equal(at(nowS - 16n), null, "15 s maxRefAge plus the 1 s resolution");
    assert.equal(at(nowS - 17n), "REF_STALE_VS_BLOCK");
  });
});

describe("P1: Hermes freshness is the publisher's publish_time, not our receipt time", () => {
  class FakeWs {
    constructor() { FakeWs.last = this; this.h = {}; this.sent = []; }
    addEventListener(type, fn) { this.h[type] = fn; }
    send(msg) { this.sent.push(msg); }
    close() {}
  }
  const id = "ff".repeat(32);
  const open = (nowMs = () => NOW_MS) => {
    const stream = createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { [id]: "ETH" }, WebSocketImpl: FakeWs, nowMs, env: {} });
    FakeWs.last.h.open();
    return stream;
  };
  const frame = (price) => ({ data: JSON.stringify({ type: "price_update", price_feed: { id, price: { price: "323200000000", conf: "100000000", expo: -8, ...price } } }) });
  const fresh = (stream) => stream.getFreshMids({ nowMs: NOW_MS, maxAgeMs: 15_000n }).mids;

  it("a six-hour-old price replayed on connect is not a fresh mid", () => {
    const stream = open();
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 6 * 3_600 }));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    stream.close();
  });

  it("a frame with no usable publish_time is rejected", () => {
    const stream = open();
    for (const p of [{}, { publish_time: "soon" }, { publish_time: 0 }, { publish_time: 1.5 }]) FakeWs.last.h.message(frame(p));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    assert.equal(stream.stats().rejectedFrames, 4);
    stream.close();
  });

  it("round 2 (reviewer matrix): publish_time must be a JSON integer of seconds; strings, arrays and millisecond values are rejected, never coerced", () => {
    const rejected = [
      ["integer string", String(NOW_S - 1n)], ["array", [Number(NOW_S)]], ["fraction", Number(NOW_S) - 0.5], ["millisecond epoch", NOW_MS],
      ["negative", -1], ["zero", 0], ["null", null], ["boolean", true], ["object", { s: Number(NOW_S) }], ["1e11 (not seconds)", 100_000_000_000], ["year 2000", 946_684_800],
    ];
    for (const [label, value] of rejected) {
      const stream = open();
      FakeWs.last.h.message(frame({ publish_time: value }));
      assert.deepEqual([Object.keys(fresh(stream)), stream.stats().rejectedFrames], [[], 1], label);
      stream.close();
    }
  });

  it("round 2: a frame ahead of the PC clock is not served (refuse-only); the +1 h frame never becomes a plan", () => withTmp(async ({ file }) => {
    const cfg = oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]) });
    const headTsS = NOW_S - 12n;
    const run = async (publishTimeS) => {
      const stream = open();
      FakeWs.last.h.message(frame({ publish_time: publishTimeS }));
      const cached = Boolean(fresh(stream).ETH);
      const scan = await scanOracleLag({ cfg, rpc: mockRpc({ headTsS, handlers: lagHandlers(headTsS) }), refStream: stream, nowMs: NOW_MS, clockMs: () => NOW_MS, headLiveness: warm({ timestampS: headTsS }) });
      stream.close();
      return [cached, scan.status, scan.plans.length];
    };
    assert.deepEqual(await run(Number(NOW_S) + 3_600), [false, "UNCONFIGURED", 0], "reviewer case HERMES future +1h: cached and one plan on ff6e9643");
    assert.deepEqual(await run(Number(NOW_S) + 6), [false, "UNCONFIGURED", 0], "5 s is the PC-side bound");
    assert.deepEqual(await run(Number(NOW_S) + 5), [true, "OK", 1]);
    assert.deepEqual(await run(Number(NOW_S) - 1), [true, "OK", 1], "control: 11 s after the head, 1 s before now");
  }));

  it("control: a current price is fresh and carries its publish time; 17 s old is past the 15 s bound", () => {
    const stream = open();
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 16 }));
    assert.equal(fresh(stream).ETH.publishTimeS, NOW_S - 16n, "16 s: inside maxAgeMs plus the 1 s publish_time resolution");
    FakeWs.last.h.message(frame({ publish_time: Number(NOW_S) - 17 }));
    assert.deepEqual(Object.keys(fresh(stream)), []);
    stream.close();
  });

  it("pyth_hermes refuses to start incomplete instead of degrading to the fallback feed", () => {
    const hl = { ORACLE_LAG_HL_INFO_URL: "https://api.example.invalid/info" };
    assert.throws(() => oracleLagConfigFromEnv({ ...hl, ORACLE_LAG_WS_PROTOCOL: "pyth_hermes" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_URL/);
    assert.throws(() => oracleLagConfigFromEnv({ ...hl, ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws" }), /BAD_CONFIG.*needs ORACLE_LAG_WS_PRICE_IDS_JSON/);
    const ok = oracleLagConfigFromEnv({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify({ [`0x${id}`]: "ETH" }) });
    assert.equal(ok.wsProtocol, "pyth_hermes");
    assert.equal(oracleLagConfigFromEnv({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_ENABLED: "0" }).enabled, false, "a disabled scanner is not validated");
    assert.equal(oracleLagConfigFromEnv({}).wsProtocol, "hyperliquid_allmids", "the default protocol needs no stream");
  });

  it("round 2 (reviewer case): a malformed price id is refused at configuration and by the adapter; a valid one subscribes", () => {
    const env = (ids) => ({ ORACLE_LAG_WS_PROTOCOL: "pyth_hermes", ORACLE_LAG_WS_URL: "wss://hermes.example.invalid/ws", ORACLE_LAG_WS_PRICE_IDS_JSON: JSON.stringify(ids) });
    for (const ids of [{ "0x": "ETH" }, { "0xabc": "ETH" }, { [`0x${"g".repeat(64)}`]: "ETH" }, { [`0x${id}`]: "" }, { [`0x${id}`]: 5 }, { [`0x${id}ff`]: "ETH" }]) {
      assert.throws(() => oracleLagConfigFromEnv(env(ids)), /BAD_CONFIG.*ORACLE_LAG_WS_PRICE_IDS_JSON entries/, JSON.stringify(ids));
    }
    assert.throws(() => createLiveRefPriceStreamAdapter({ url: "wss://hermes.example.invalid/ws", protocol: "pyth_hermes", priceIdToSymbol: { "0x": "ETH" }, WebSocketImpl: FakeWs, env: {} }), /BAD_CONFIG.*at least one 32-byte price id/);
    const cfg = oracleLagConfigFromEnv(env({ [`0x${id}`]: "ETH", [id.replace(/f/g, "a")]: "BTC" }));
    const stream = createLiveRefPriceStreamAdapter({ url: cfg.wsUrl, protocol: cfg.wsProtocol, priceIdToSymbol: cfg.wsPriceIds, WebSocketImpl: FakeWs, env: {} });
    FakeWs.last.h.open();
    assert.deepEqual(JSON.parse(FakeWs.last.sent[0]).ids, [`0x${id}`, `0x${"aa".repeat(32)}`]);
    stream.close();
  });
});

describe("unit safety on the scanner reads", () => {
  const lagScan = ({ file }, row, handlers, ref = "3200") => scanOracleLag({
    cfg: oracleLagConfigFromEnv({ ORACLE_LAG_FEEDS_FILE: file("feeds.json", [row]), ORACLE_LAG_REF_QUOTES_FILE: file("refs.json", { generatedAtMs: NOW_MS - 200, mids: { ETH: ref } }) }),
    nowMs: NOW_MS, rpc: mockRpc({ handlers }), headLiveness: warm(),
  });
  const feed18 = (t, sel) => (t === FEED && sel === FN_LATEST_ROUND_DATA.selector ? round(3_200n * 10n ** 18n, NOW_S - 100n) : null);

  it("P1: a failed decimals() read is INVALID_ORACLE_DECIMALS, never an assumed 8", () => withTmp(async (t) => {
    // an 18-decimal feed at exactly the reference price: no edge exists
    const scan = await lagScan(t, feedRow({ decimals: undefined }), feed18);
    assert.deepEqual([scan.status, scan.plans.length, scan.results[0].skipReason], ["OK", 0, "INVALID_ORACLE_DECIMALS"]);
  }));

  it("round 2 P2 (reviewer case): explicit decimals null / string / fraction refuse the feed; they are never coerced to a number", () => withTmp(async (t) => {
    for (const decimals of [null, "8", "18", 8.5, true, [8], {}]) {
      const scan = await lagScan(t, feedRow({ decimals }), feed18);
      assert.deepEqual([scan.status, scan.plans.length, scan.results[0].skipReason], ["OK", 0, "INVALID_ORACLE_DECIMALS"], `decimals ${JSON.stringify(decimals)}: null became 0 and a -9999 bp plan on ff6e9643`);
    }
    const ok = await lagScan(t, feedRow({ decimals: 18 }), feed18);
    assert.deepEqual([ok.plans.length, ok.results[0].skipReason, ok.results[0].divergenceBp], [0, "NO_IMMINENT_ORACLE_PUSH", 0n], "control: the stated 18 is used");
    assert.equal(normalizeOnChainOracle({ answer: 1n, updatedAtS: NOW_S, roundId: 1n, answeredInRound: 1n }, { nowS: NOW_S, heartbeatS: 3_600n }).skipReason, "INVALID_ORACLE_DECIMALS");
  }));

  it("P2: V2 pool with the vault as token1 reads each token's own decimals", () => withTmp(async ({ file }) => {
    // token0 = USDC (6 dec) reserve 1,000,000; token1 = vault share (18 dec) reserve 900,000 -> 1.1111 asset per share
    const r0 = 1_000_000n * 10n ** 6n;
    const r1 = 900_000n * 10n ** 18n;
    const cfg = rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vaults.json", [vaultRow({ poolKind: "v2_reserves", vaultIsToken0: false, token0Decimals: 6, token1Decimals: 18 })]) });
    const scan = await scanRebaseArb({
      cfg, nowMs: NOW_MS, rateHistory: new Map(), headLiveness: warm(),
      rpc: mockRpc({ handlers: (t, sel) => (t === VAULT ? u256(1_111_111_111_111_111_111n) : t === POOL && sel === FN_GET_RESERVES.selector ? [true, abiEncode(FN_GET_RESERVES.outTypes, [r0, r1, 0n])] : null) }),
    });
    assert.equal(scan.status, "OK", scan.summary?.detail);
    assert.equal(scan.results[0].poolRateWad, 1_111_111_111_111_111_111n);
    assert.deepEqual([scan.plans.length, scan.results[0].skipReason], [0, "NO_RATE_DISLOCATION"]);
  }));

  it("round 2 P2 (reviewer case): a pool row without its decimals or orientation is refused, V2 and V3 alike", () => withTmp(async ({ file }) => {
    // asset 18 dec (token0), share 6 dec (token1): with correct decimals there is no dislocation at all
    const reserves = [true, abiEncode(FN_GET_RESERVES.outTypes, [1_000_000n * 10n ** 18n, 900_000n * 10n ** 6n, 0n])];
    const scan = (row) => scanRebaseArb({
      cfg: rebaseArbConfigFromEnv({ REBASE_ARB_VAULTS_FILE: file("vault.json", [row]) }), nowMs: NOW_MS, rateHistory: new Map(), headLiveness: warm(),
      rpc: mockRpc({ handlers: (t, sel) => (t === VAULT ? u256(1_111_111_111_111_111_111n) : t === POOL && sel === FN_GET_RESERVES.selector ? reserves : rebaseHandlers(t, sel)) }),
    });
    const v2 = (over) => vaultRow({ poolKind: "v2_reserves", vaultIsToken0: false, token0Decimals: 18, token1Decimals: 6, ...over });
    const correct = await scan(v2({}));
    assert.deepEqual([correct.plans.length, correct.results[0].skipReason], [0, "NO_RATE_DISLOCATION"]);
    for (const missing of [{ token0Decimals: undefined, token1Decimals: undefined }, { token0Decimals: undefined }, { token1Decimals: null }, { token0Decimals: "18" }, { vaultIsToken0: undefined }, { vaultIsToken0: "false" }]) {
      const out = await scan(v2(missing));
      assert.deepEqual([out.status, out.plans.length, out.results[0].skipReason], ["OK", 0, "POOL_DECIMALS_REQUIRED"], `${JSON.stringify(missing)}: a plan on ff6e9643`);
    }
    const v3 = await scan(vaultRow({ token0Decimals: undefined }));
    assert.deepEqual([v3.plans.length, v3.results[0].skipReason], [0, "POOL_DECIMALS_REQUIRED"]);
    assert.equal(evaluateRebaseArb({ opportunityId: "x", chain: "ethereum", vaultProtocol: "p", vaultSymbol: "V", assetSymbol: "A", prevRateWad: 10n ** 18n, newRateWad: 10n ** 18n, poolSqrtPriceX96: SP }).skipReason, "POOL_DECIMALS_REQUIRED");
    assert.throws(() => poolRateWadFromReserves(1n, 1n), /vaultDecimals/);
  }));

  it("round 2 P2 (reviewer case ROUNDING): the buy side rounds the pool rate UP, so the spread is never overstated", () => {
    const WAD = 10n ** 18n;
    // reserves 3 shares : 4 assets -> the true pool rate is 4/3, not representable in WAD
    const down = poolRateWadFromReserves(3n * WAD, 4n * WAD, { vaultDecimals: 18, assetDecimals: 18 });
    const up = poolRateWadFromReserves(3n * WAD, 4n * WAD, { vaultDecimals: 18, assetDecimals: 18, roundUp: true });
    assert.deepEqual([down, up], [(4n * WAD) / 3n, (4n * WAD) / 3n + 1n]);
    assert.equal(poolRateWadFromReserves(WAD, 2n * WAD, { vaultDecimals: 18, assetDecimals: 18, roundUp: true }), 2n * WAD, "an exact ratio is not bumped");
    const vaultRate = 1_400_000_000_000_000_001n;
    const exactSpread = ((vaultRate * 3n - 4n * WAD) * WAD) / (4n * WAD); // floor of the spread against the true 4/3 rate
    const base = { opportunityId: "r", chain: "ethereum", vaultProtocol: "p", vaultSymbol: "V", assetSymbol: "A", prevRateWad: vaultRate, newRateWad: vaultRate, dexPoolLiquidityUsdMicro: 10n ** 13n, vaultInstantCapacityUsdMicro: 10n ** 12n, maxFlashLoanUsdMicro: 10n ** 12n };
    const buy = evaluateRebaseArb({ ...base, poolRateWad: down, poolRateUpWad: up });
    assert.equal(buy.direction, "BUY_DEX_REDEEM_VAULT");
    assert.ok(buy.grossSpreadWad <= exactSpread, `quoted ${buy.grossSpreadWad} must not exceed exact ${exactSpread}`);
    assert.equal(RS.mulDivFloor(vaultRate - down, WAD, down), exactSpread + 1n, "the floor-only quote of ff6e9643 was one unit too high");
    // a caller that gives only one pool rate gets the conservative +1 on the buy side; the sell side keeps the floor
    assert.equal(evaluateRebaseArb({ ...base, poolRateWad: down }).grossSpreadWad, buy.grossSpreadWad);
    assert.equal(evaluateRebaseArb({ ...base, newRateWad: down + 1n, prevRateWad: down + 1n, poolRateWad: down, poolRateUpWad: up }).skipReason, "NO_RATE_DISLOCATION", "inside the rounding band is no dislocation");
    const sell = evaluateRebaseArb({ ...base, newRateWad: WAD, prevRateWad: WAD, poolRateWad: down, poolRateUpWad: up });
    assert.equal(sell.grossSpreadWad, RS.mulDivFloor(down - WAD, WAD, WAD));
  });

  it("P2: a failed PT oracle read never falls back to the static ptPriceInSy", () => withTmp(async ({ file }) => {
    const run = (row, ptOracleAnswers) => scanPendleArb({
      cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [row]) }), nowMs: NOW_MS, headLiveness: warm(),
      rpc: mockRpc({ handlers: (t) => (t === MARKET ? u256(NOW_S + 86_400n * 40n) : t === PT_ORACLE && ptOracleAnswers ? u256(942_000_000_000_000_000n) : null) }),
    });
    const failed = await run(marketRow({ ptPriceInSy: "0.920" }), false);
    assert.deepEqual([failed.plans.length, failed.results.map((r) => r.skipReason)], [0, ["INVALID_PT_PRICE", "INVALID_PT_PRICE"]]);
    const read = await run(marketRow({ ptPriceInSy: "0.920" }), true);
    assert.equal(read.results[0].ptPriceInSyWad, 942_000_000_000_000_000n, "the on-chain read wins over the static value");
    const staticOnly = await run(marketRow({ oracleAddress: undefined, ptPriceInSy: "0.920" }), false);
    assert.equal(staticOnly.results[0].ptPriceInSyWad, 920_000_000_000_000_000n, "no oracle configured: the operator's static price is still the documented source");
  }));

  it("round 2 P2 (reviewer case): a failed expiry() read never falls back to a typed maturity; a typed maturity is only a cross-check", () => withTmp(async ({ file }) => {
    const LIVE_EXPIRY = NOW_S + 86_400n * 40n; // the market has 40 days left
    const run = (row, expiryAnswers) => scanPendleArb({
      cfg: pendleArbConfigFromEnv({ PENDLE_ARB_MARKETS_FILE: file("markets.json", [row]) }), nowMs: NOW_MS, headLiveness: warm(),
      rpc: mockRpc({ handlers: (t) => (t === MARKET ? (expiryAnswers ? u256(LIVE_EXPIRY) : null) : t === PT_ORACLE ? u256(942_000_000_000_000_000n) : null) }),
    });
    const view = (s) => [s.status, s.plans.map((p) => p.kind), s.results.map((r) => r.skipReason)];
    const pastMaturity = Number(NOW_S - 120n);
    assert.deepEqual(view(await run(marketRow({ maturityS: pastMaturity }), false)), ["OK", [], ["INVALID_MATURITY", "INVALID_MATURITY"]],
      "ff6e9643: a MATURITY_CONVERGENCE plan for a market with 40 days left");
    assert.deepEqual(view(await run(marketRow(), false)), ["OK", [], ["INVALID_MATURITY", "INVALID_MATURITY"]]);
    assert.deepEqual(view(await run(marketRow({ maturityS: pastMaturity }), true)), ["OK", [], ["MATURITY_CONFIG_MISMATCH"]], "the typed value disagrees with expiry(): the row is refused");
    assert.deepEqual(view(await run(marketRow({ maturityS: Number(LIVE_EXPIRY) }), true)), ["OK", ["PENDLE_PARITY_ARB_PLAN"], [null, "BEYOND_MATURITY_HORIZON"]], "control: an agreeing typed value changes nothing");
    assert.deepEqual(view(await run(marketRow(), true)), ["OK", ["PENDLE_PARITY_ARB_PLAN"], [null, "BEYOND_MATURITY_HORIZON"]]);
  }));

  it("round 2 P2: pull-to-par yields never default (a matured redeem needs none)", () => {
    const base = { opportunityId: "m", chain: "ethereum", marketSymbol: "PT-X", ptPriceInSyWad: 990_000_000_000_000_000n, nowS: NOW_S, ptAmmLiquidityUsdMicro: 10n ** 13n };
    const near = { ...base, maturityS: NOW_S + 5n * 86_400n };
    assert.equal(evaluatePtMaturityConvergence(near).skipReason, "PULL_TO_PAR_RATES_REQUIRED");
    assert.equal(evaluatePtMaturityConvergence({ ...near, benchmarkApyBps: 500n }).skipReason, "PULL_TO_PAR_RATES_REQUIRED");
    assert.notEqual(evaluatePtMaturityConvergence({ ...near, benchmarkApyBps: 500n, borrowCostApyBps: 500n }).skipReason, "PULL_TO_PAR_RATES_REQUIRED");
    assert.equal(evaluatePtMaturityConvergence({ ...base, maturityS: NOW_S - 120n }).convergenceMode, "MATURED_PT_ATOMIC_REDEEM");
  });
});

describe("round 2 P2: the reference request and the chain read run concurrently, block-pinned", () => {
  it("Arbitrum two-step path: the head read starts before the HTTP reference returns, and the reads stay pinned to that head", () => withTmp(async ({ file }) => {
    const events = [];
    const rpc = mockRpc({ chainId: 42161, handlers: lagHandlers(NOW_S) });
    const rawCall = rpc.call.bind(rpc);
    rpc.call = async (method, params) => {
      events.push(`rpc:${method}`);
      await new Promise((resolve) => setTimeout(resolve, 5));
      return rawCall(method, params);
    };
    const fetchImpl = async () => {
      events.push("http:start");
      await new Promise((resolve) => setTimeout(resolve, 40));
      events.push("http:end");
      return new Response(JSON.stringify({ ETH: "3232" }));
    };
    const cfg = oracleLagConfigFromEnv({ ORACLE_LAG_CHAIN_ID: "42161", ORACLE_LAG_FEEDS_FILE: file("feeds.json", [feedRow()]), ORACLE_LAG_HL_INFO_URL: "https://price.example.invalid" });
    const scan = await scanOracleLag({ cfg, rpc, nowMs: NOW_MS, clockMs: () => NOW_MS, fetchImpl, headLiveness: warm() });
    assert.deepEqual([scan.status, scan.plans.length, scan.chainId], ["OK", 1, 42161], scan.summary?.detail);
    assert.deepEqual(rpc.log, ["eth_getBlockByNumber", "eth_call@0x64"], "two-step, every read pinned to the head block");
    assert.ok(events.indexOf("rpc:eth_getBlockByNumber") < events.indexOf("http:end"), `head read must not wait for the reference: ${events.join(" ")}`);
    assert.ok(events.indexOf("rpc:eth_call") < events.indexOf("http:end"), `ff6e9643 started the chain read only after http:end: ${events.join(" ")}`);
  }));
});
