/**
 * W67-MAX (Lane B) — Unit tests for `oracle_rebase_bot/oracle_lag_evidence.mjs`:
 *   - Deterministic fail-closed `buildOracleLagEvidence` + `attachVerifiedOracleLagEvidence`
 *     (and end-to-end compatibility with `oracle_rebase_runner.mjs::latencyGateInputsForPlan`)
 *   - KEEPERS-B-7 `lintOracleRebaseV3Route` & `bindLintedOracleRebaseV3Route`
 *   - KEEPERS-B-11 exact L2 L1-data-fee accounting for Pendle / matured-PT / LST rebase plans
 *     + global multi-lender flashloan optimal sizer (`sizeOracleRebaseFlashloan`)
 */
import { describe, it } from "node:test";
import assert from "node:assert/strict";

import * as E from "../../../keepers_evm/executor_v3_encoder.mjs";
import * as S from "../../../keepers_evm/evm_live_signer.mjs";
import {
  APPROVED_ORACLE_REBASE_SELECTORS,
  BPS,
  DISARMED_BY_DEFAULT,
  EXTRA_APPROVED_SIGNATURES,
  GWEI,
  KNOWN_L1_CHAIN_IDS,
  LIVE_BROADCAST_CAPABLE,
  ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS,
  OracleEvidenceError,
  USD_MICRO,
  WAD,
  applyL2DataFeeToOracleRebasePlan,
  attachVerifiedOracleLagEvidence,
  bindLintedOracleRebaseV3Route,
  buildOracleLagEvidence,
  computeOracleRebaseGasAccounting,
  computeOracleRebasePriorityBidWei,
  isKnownL1Chain,
  isL2RollupChain,
  lintOracleRebaseV3Route,
  makeOracleRebaseArbQuote,
  sizeOracleRebaseFlashloan,
} from "../../oracle_lag_evidence.mjs";
import {
  evaluateOracleRebaseWithLatencyGate,
  latencyGateInputsForPlan,
} from "../../oracle_rebase_runner.mjs";

const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const EXECUTOR = A(0xe7e7);
const BALANCER = A(0xba10);
const ROUTER = A(0x3333);
const WETH = E.WRAPPED_NATIVE_BY_CHAIN[1];
const WSTETH = A(0x31);
const USDC = A(0x41);
const USDS = A(0x42);
const PSM = A(0x43);
const CURVE = A(0x44);
const PENDLE = A(0x55);

const NOW_S = 1_800_000_000n;
const NOW_MS = Number(NOW_S * 1_000n);
const DISARMED = { ORACLE_REBASE_LIVE_ARMED: "0" };

const validFlashRoute = (over = {}) => ({
  chainId: 1,
  path: "FLASH_STEPS",
  profitToken: WETH,
  minProfit: "1000000000000000",
  flashUsdMicroToRaw: "1000000000000",
  flash: {
    kind: "BALANCER",
    provider: BALANCER,
    loanToken: WETH,
    amount: "FROM_PLAN",
  },
  steps: [
    { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
    { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
  ],
  ...over,
});

const validBatchRoute = (over = {}) => ({
  chainId: 1,
  path: "BATCH_STEPS",
  profitToken: USDC,
  profitTokenDecimals: 6,
  profitTokenPriceUsd: "1",
  minProfit: "250000",
  steps: [
    { kind: "psmSellGem", psm: PSM, gem: USDC, outToken: USDS, usr: "$EXECUTOR", amountIn: "100000000000" },
    { kind: "curveExchange", pool: CURVE, i: 1, j: 0, tokenIn: USDS, tokenOut: USDC },
  ],
  ...over,
});

describe("W67-MAX oracle_lag_evidence: safety invariants & buildOracleLagEvidence", () => {
  it("ships strictly disarmed with zero broadcast capability", () => {
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
    assert.equal(DISARMED_BY_DEFAULT, true);
    assert.deepEqual(ORACLE_REBASE_FLASHLOAN_LENDER_FEES_BPS, {
      BALANCER: 0n,
      MORPHO: 0n,
      UNIV4: 0n,
      EULER: 0n,
      SKY_FLASH: 0n,
      AAVE_V3: 5n,
    });
  });

  it("qualifies genuine verified Chainlink-vs-Pyth divergence (UP and DOWN) and integrates cleanly with latencyGateInputsForPlan", () => {
    // Chainlink ETH = $3,200.00 (30s old); Pyth ETH = $3,179.20 (-65 bps, 1s old, 6.3 bps conf)
    const evDown = buildOracleLagEvidence({
      chainlink: {
        answer: 320_000_000_000n,
        decimals: 8,
        roundId: 110680464442257320001n,
        answeredInRound: 110680464442257320001n,
        updatedAt: NOW_S - 30n,
      },
      pyth: {
        price: 317_920_000_000n,
        conf: 200_000_000n, // ~6.3 bp
        expo: -8,
        publishTime: NOW_S - 1n,
      },
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      maxChainlinkAgeS: 60n,
      maxPythAgeS: 2n,
      maxConfidenceRatioBps: 25n,
    });

    assert.equal(evDown.verified, true);
    assert.equal(evDown.oracleLagDetected, true);
    assert.equal(evDown.stale, false);
    assert.equal(evDown.direction, "DOWN");
    assert.equal(evDown.divergenceBps, 65n);
    assert.equal(evDown.signedDivergenceBps, -65n);
    assert.equal(evDown.chainlinkAgeS, 30n);
    assert.equal(evDown.pythAgeS, 1n);
    assert.equal(evDown.confidenceRatioBps, 7n); // ceil(2e8 * 10000 / 3.1792e11) = 7 bp
    assert.equal(evDown.reason, "ORACLE_LAG_DEVIATION");
    assert.deepEqual(evDown.reasons, []);

    // End-to-end integration with ORACLE_LAG_PRESTAGE_PLAN + latencyGateInputsForPlan + evaluateOracleRebaseWithLatencyGate
    const basePlan = {
      kind: "ORACLE_LAG_PRESTAGE_PLAN",
      opportunityId: "oracle-eth-chainlink-liq-01",
      chain: "ethereum",
      simulation: {
        simReverted: false,
        gasUsed: 280_000n,
        blockNumber: 22_500_000,
        gasPriceWei: 10n * GWEI,
        grossProfitWei: 25_000_000_000_000_000n,
      },
    };
    const attached = attachVerifiedOracleLagEvidence(basePlan, evDown);
    assert.equal(attached.qualified, true);
    assert.ok(attached.plan !== null);

    const gateInputs = latencyGateInputsForPlan(attached.plan, { sample: false, evalNowMs: NOW_MS });
    assert.equal(gateInputs.evidenceSource, "PLAN_EVIDENCE");
    assert.deepEqual(gateInputs.missingEvidence, []);
    const { missingEvidence: _m, evidenceSource: _s, ...gateArgs } = gateInputs;
    const gateRes = evaluateOracleRebaseWithLatencyGate({ ...gateArgs, env: DISARMED });
    assert.equal(gateRes.accepted, true, JSON.stringify(gateRes.reasons));
    assert.equal(gateRes.oraclePassed, true);

    // UP divergence + heartbeat imminent trigger
    const evUpHb = buildOracleLagEvidence({
      chainlink: { answer: 320_000_000_000n, decimals: 8, roundId: 50n, updatedAt: NOW_S - 3_580n },
      pyth: { price: 322_240_000_000n, conf: 100_000_000n, expo: -8, publishTime: NOW_S - 1n },
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      preStageLeadS: 30n,
      maxPythAgeS: 5n,
    });
    assert.equal(evUpHb.oracleLagDetected, true);
    assert.equal(evUpHb.direction, "UP");
    assert.equal(evUpHb.divergenceBps, 70n);
    assert.equal(evUpHb.reason, "ORACLE_LAG_DEVIATION_AND_HEARTBEAT");
  });

  it("fails closed on stale Chainlink, stale Pyth, wide Pyth confidence, future timestamps, incomplete rounds, and sub-threshold noise", () => {
    const freshCl = { answer: 320_000_000_000n, decimals: 8, roundId: 100n, answeredInRound: 100n, updatedAt: NOW_S - 30n };
    const freshPyth = { price: 317_440_000_000n, conf: 150_000_000n, expo: -8, publishTime: NOW_S - 1n }; // -80 bps

    // 1. Stale Chainlink
    const staleCl = buildOracleLagEvidence({
      chainlink: { ...freshCl, updatedAt: NOW_S - 4_000n },
      pyth: freshPyth,
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      maxStaleGraceS: 60n,
    });
    assert.equal(staleCl.oracleLagDetected, false);
    assert.equal(staleCl.verified, false);
    assert.equal(staleCl.stale, true);
    assert.equal(staleCl.reason, "CHAINLINK_STALE");
    // P2-4: failed verification clears raw pyth/chainlink payloads
    assert.equal(staleCl.pyth, null);
    assert.equal(staleCl.chainlink, null);
    assert.equal(attachVerifiedOracleLagEvidence({ kind: "ORACLE_LAG_PRESTAGE_PLAN" }, staleCl).qualified, false);

    // 2. Stale Pyth
    const stalePyth = buildOracleLagEvidence({
      chainlink: freshCl,
      pyth: { ...freshPyth, publishTime: NOW_S - 10n },
      nowS: NOW_S,
      deviationBps: 50n,
      maxPythAgeS: 5n,
    });
    assert.equal(stalePyth.oracleLagDetected, false);
    assert.equal(stalePyth.stale, true);
    assert.equal(stalePyth.reason, "PYTH_STALE");
    assert.equal(stalePyth.pyth, null);
    assert.equal(stalePyth.chainlink, null);

    // 3. Wide Pyth confidence (> 25 bps)
    const wideConf = buildOracleLagEvidence({
      chainlink: freshCl,
      pyth: { ...freshPyth, conf: 2_000_000_000n }, // ~63 bps > 25 bps
      nowS: NOW_S,
      deviationBps: 50n,
      maxConfidenceRatioBps: 25n,
    });
    assert.equal(wideConf.oracleLagDetected, false);
    assert.equal(wideConf.verified, false);
    assert.equal(wideConf.stale, false);
    assert.ok(wideConf.confidenceRatioBps > 25n);
    assert.equal(wideConf.reason, "PYTH_WIDE_CONFIDENCE");
    assert.equal(wideConf.pyth, null);
    assert.equal(wideConf.chainlink, null);

    // 4. Future Chainlink timestamp
    const futureCl = buildOracleLagEvidence({
      chainlink: { ...freshCl, updatedAt: NOW_S + 5n },
      pyth: freshPyth,
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(futureCl.oracleLagDetected, false);
    assert.equal(futureCl.stale, true);
    assert.equal(futureCl.chainlinkAgeS, -5n);
    assert.equal(futureCl.reason, "CHAINLINK_FUTURE_TIMESTAMP");
    assert.equal(futureCl.pyth, null);
    assert.equal(futureCl.chainlink, null);

    // 5. Future Pyth timestamp
    const futurePyth = buildOracleLagEvidence({
      chainlink: freshCl,
      pyth: { ...freshPyth, publishTime: NOW_S + 2n },
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(futurePyth.oracleLagDetected, false);
    assert.equal(futurePyth.stale, true);
    assert.equal(futurePyth.pythAgeS, -2n);
    assert.equal(futurePyth.reason, "PYTH_FUTURE_TIMESTAMP");
    assert.equal(futurePyth.pyth, null);
    assert.equal(futurePyth.chainlink, null);

    // 6. Sub-threshold noise (15 bps < 50 bps threshold, not near heartbeat)
    const noise = buildOracleLagEvidence({
      chainlink: freshCl,
      pyth: { price: 320_480_000_000n, conf: 100_000_000n, expo: -8, publishTime: NOW_S - 1n }, // +15 bps
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
    });
    assert.equal(noise.verified, true);
    assert.equal(noise.stale, false);
    assert.equal(noise.oracleLagDetected, false);
    assert.equal(noise.divergenceBps, 15n);
    assert.equal(noise.reason, "SUB_THRESHOLD_DIVERGENCE");

    // 7. Incomplete Chainlink round
    const incomplete = buildOracleLagEvidence({
      chainlink: { ...freshCl, roundId: 101n, answeredInRound: 100n },
      pyth: freshPyth,
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(incomplete.oracleLagDetected, false);
    assert.equal(incomplete.reason, "CHAINLINK_INCOMPLETE_ROUND");

    // 8. Zero divergence at imminent heartbeat still fails closed (no price edge!)
    const zeroDivHb = buildOracleLagEvidence({
      chainlink: { ...freshCl, updatedAt: NOW_S - 3_580n },
      pyth: { price: 320_000_000_000n, conf: 100_000_000n, expo: -8, publishTime: NOW_S - 1n },
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      preStageLeadS: 30n,
    });
    assert.equal(zeroDivHb.verified, true);
    assert.equal(zeroDivHb.oracleLagDetected, false);
    assert.equal(zeroDivHb.reason, "ZERO_DIVERGENCE");

    // 9. P2-1: DEX spot populates ev.dexSpot (NEVER spoofs ev.pyth with conf=0) and guards tiny prices
    const dexEv = buildOracleLagEvidence({
      chainlink: freshCl,
      dexSpot: { priceWad: 3_225_600_000_000_000_000_000n, publishTime: NOW_S - 1n }, // +80 bps
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(dexEv.oracleLagDetected, true);
    assert.equal(dexEv.divergenceBps, 80n);
    assert.equal(dexEv.refSource, "dex_spot");
    assert.equal(dexEv.pyth, null, "DEX spot must NEVER spoof ev.pyth");
    assert.equal(dexEv.pythPriceWad, null);
    assert.equal(dexEv.dexSpot.priceWad, 3_225_600_000_000_000_000_000n);
    assert.equal(attachVerifiedOracleLagEvidence({ kind: "ORACLE_LAG_PRESTAGE_PLAN" }, dexEv).qualified, false);

    // Tiny DEX spot price underflow (raw 1n at 25 decimals -> 0n in WAD) fails closed
    const tinyUnderflow = buildOracleLagEvidence({
      chainlink: freshCl,
      dexSpot: { price: 1n, decimals: 25, publishTime: NOW_S - 1n },
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(tinyUnderflow.verified, false);
    assert.equal(tinyUnderflow.reason, "DEX_SPOT_PRICE_UNDERFLOW");
    assert.equal(tinyUnderflow.dexSpot, null);

    // 10. P2-2: Heartbeat-only trigger refused when requireConfidenceAdjusted=true and confAdj===0
    const hbInConfBand = buildOracleLagEvidence({
      chainlink: { ...freshCl, updatedAt: NOW_S - 3_580n }, // 20s to heartbeat
      pyth: { price: 320_320_000_000n, conf: 480_000_000n, expo: -8, publishTime: NOW_S - 1n }, // +10 bps div, 15 bps conf -> confAdj = 0
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      preStageLeadS: 30n,
      requireConfidenceAdjusted: true,
    });
    assert.equal(hbInConfBand.verified, true);
    assert.equal(hbInConfBand.confidenceAdjustedDivergenceBps, 0n);
    assert.equal(hbInConfBand.oracleLagDetected, false);
    assert.equal(hbInConfBand.reason, "DIVERGENCE_WITHIN_CONFIDENCE_BAND");

    const hbAboveConfBand = buildOracleLagEvidence({
      chainlink: { ...freshCl, updatedAt: NOW_S - 3_580n },
      pyth: { price: 320_960_000_000n, conf: 320_000_000n, expo: -8, publishTime: NOW_S - 1n }, // +30 bps div, 10 bps conf -> confAdj = 20 > 0
      nowS: NOW_S,
      deviationBps: 50n,
      heartbeatS: 3_600n,
      preStageLeadS: 30n,
      requireConfidenceAdjusted: true,
    });
    assert.equal(hbAboveConfBand.oracleLagDetected, true);
    assert.equal(hbAboveConfBand.reason, "ORACLE_LAG_HEARTBEAT_IMMINENT");

    // 11. P2-3: Explicit Chainlink decimals and Pyth expo required (no silent 8 / -8 fallback)
    const { decimals: _d, ...clNoDec } = freshCl;
    const missingDec = buildOracleLagEvidence({ chainlink: clNoDec, pyth: freshPyth, nowS: NOW_S, deviationBps: 50n });
    assert.equal(missingDec.verified, false);
    assert.equal(missingDec.reason, "CHAINLINK_MALFORMED");
    assert.equal(missingDec.chainlink, null);
    assert.equal(missingDec.pyth, null);

    const { expo: _e, ...pythNoExpo } = freshPyth;
    const missingExpo = buildOracleLagEvidence({ chainlink: freshCl, pyth: pythNoExpo, nowS: NOW_S, deviationBps: 50n });
    assert.equal(missingExpo.verified, false);
    assert.equal(missingExpo.reason, "PYTH_MALFORMED");
    assert.equal(missingExpo.pyth, null);
    assert.equal(missingExpo.chainlink, null);

    const floatMalformed = buildOracleLagEvidence({
      chainlink: { ...freshCl, answer: 3200.5 }, // float refused!
      pyth: freshPyth,
      nowS: NOW_S,
      deviationBps: 50n,
    });
    assert.equal(floatMalformed.oracleLagDetected, false);
    assert.equal(floatMalformed.reason, "CHAINLINK_MALFORMED");
    assert.equal(floatMalformed.chainlink, null);
    assert.equal(floatMalformed.pyth, null);
  });
});

describe("W67-MAX KEEPERS-B-7 atomic V3 route lint (`lintOracleRebaseV3Route`)", () => {
  it("passes valid atomic FLASH_STEPS (FROM_PLAN & FROM_BORROW), BATCH_STEPS, and explicitly allowlisted raw Pendle routes", () => {
    const resPlan = lintOracleRebaseV3Route(validFlashRoute(), { executor: EXECUTOR });
    assert.equal(resPlan.ok, true, JSON.stringify(resPlan.reasons));
    assert.equal(resPlan.borrowBinding, "FROM_PLAN");
    assert.equal(resPlan.stepCount, 2);

    // FROM_BORROW binding + bindLintedOracleRebaseV3Route encodes exact raw borrowAmount!
    const borrowRoute = validFlashRoute({
      flashUsdMicroToRaw: undefined,
      flash: { kind: "BALANCER", provider: BALANCER, loanToken: WETH, amount: "FROM_BORROW" },
    });
    const resBorrow = lintOracleRebaseV3Route(borrowRoute, { executor: EXECUTOR });
    assert.equal(resBorrow.ok, true, JSON.stringify(resBorrow.reasons));
    assert.equal(resBorrow.borrowBinding, "FROM_BORROW");

    const rawBorrow = 42n * WAD;
    const bound = bindLintedOracleRebaseV3Route(borrowRoute, { executor: EXECUTOR, borrowAmount: rawBorrow });
    const decoded = E.abiDecode(["uint8", "address", "address", "uint256", `${E.STEP_TUPLE}[]`, "address", "uint256"], `0x${bound.binding.data.slice(10)}`);
    assert.equal(decoded[3], rawBorrow, "FROM_BORROW encodes exact borrowAmount into executeFlashSteps");

    // Valid BATCH_STEPS route
    const resBatch = lintOracleRebaseV3Route(validBatchRoute(), { executor: EXECUTOR });
    assert.equal(resBatch.ok, true, JSON.stringify(resBatch.reasons));
    assert.equal(resBatch.borrowBinding, "BATCH_EXPLICIT");

    // Valid raw Pendle redeemPyToSy step ONLY when allowRawSteps=true (approved selector!)
    const redeemCall = E.encodeFunctionCall(EXTRA_APPROVED_SIGNATURES.pendleRedeemPyToSy, [A(0x70), EXECUTOR, 1n, 0n]);
    const rawPendleRoute = validFlashRoute({
      flash: { kind: "MORPHO", provider: A(0xbb), loanToken: WETH, amount: "FROM_BORROW" },
      flashUsdMicroToRaw: undefined,
      steps: [
        { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: WETH, tokenOut: A(0x70), fee: 100, recipient: "$EXECUTOR" },
        { kind: "raw", target: PENDLE, tokenIn: A(0x70), tokenOut: WETH, mode: 0, amountIn: 0n, patchOffset: 68n, callData: redeemCall },
      ],
    });
    assert.equal(lintOracleRebaseV3Route(rawPendleRoute, { executor: EXECUTOR }).ok, false, "raw step refused by default");
    assert.ok(lintOracleRebaseV3Route(rawPendleRoute, { executor: EXECUTOR }).reasons.includes("ARBITRARY_RAW_STEP_FORBIDDEN"));
    assert.equal(lintOracleRebaseV3Route(rawPendleRoute, { executor: EXECUTOR, allowRawSteps: true }).ok, true);
  });

  it("refuses minProfit <= 0, empty steps, forbidden/unapproved selectors, call smuggling, missing borrow binding, bad token parity, and zero executor", () => {
    // 1. minProfit <= 0 / missing
    for (const badMin of ["0", 0n, "-1", "", null, undefined]) {
      const r = lintOracleRebaseV3Route(validFlashRoute({ minProfit: badMin }), { executor: EXECUTOR });
      assert.equal(r.ok, false);
      assert.ok(r.reasons.includes("NON_POSITIVE_MIN_PROFIT"), `expected NON_POSITIVE_MIN_PROFIT for ${String(badMin)}`);
    }

    // 2. Empty steps
    const empty = lintOracleRebaseV3Route(validFlashRoute({ steps: [] }), { executor: EXECUTOR });
    assert.equal(empty.ok, false);
    assert.ok(empty.reasons.includes("EMPTY_STEPS"));

    // 3. Forbidden approval / permit selectors (refused even with allowRawSteps=true AND even if passed in allowedSelectors!)
    const approveData = E.encodeFunctionCall("approve(address,uint256)", [A(0x99), 1_000_000n]);
    const approveRoute = validFlashRoute({
      steps: [
        { kind: "raw", target: WETH, tokenIn: WETH, tokenOut: WETH, mode: 0, amountIn: 0n, patchOffset: 36n, callData: approveData },
      ],
    });
    const approveLint = lintOracleRebaseV3Route(approveRoute, {
      executor: EXECUTOR,
      allowRawSteps: true,
      allowedSelectors: new Set([...APPROVED_ORACLE_REBASE_SELECTORS, approveData.slice(0, 10)]),
    });
    assert.equal(approveLint.ok, false);
    assert.ok(approveLint.reasons.includes("FORBIDDEN_SELECTOR"));

    // 4. Arbitrary-call smuggling: multicall(bytes[]) & unapproved selector 0xdeadbeef
    const multicallData = E.encodeFunctionCall("multicall(bytes[])", [["0x12345678"]]);
    const smuggleRoute = validFlashRoute({
      steps: [
        { kind: "raw", target: ROUTER, tokenIn: WETH, tokenOut: WETH, mode: 0, amountIn: 0n, patchOffset: 0n, callData: multicallData },
      ],
    });
    const smuggleLint = lintOracleRebaseV3Route(smuggleRoute, { executor: EXECUTOR, allowRawSteps: true });
    assert.equal(smuggleLint.ok, false);
    assert.ok(smuggleLint.reasons.includes("ARBITRARY_CALL_SMUGGLING"));

    const unknownSelRoute = validFlashRoute({
      steps: [
        { kind: "raw", target: ROUTER, tokenIn: WETH, tokenOut: WETH, mode: 0, amountIn: 0n, patchOffset: 4n, callData: `0xdeadbeef${"00".repeat(32)}` },
      ],
    });
    const unknownLint = lintOracleRebaseV3Route(unknownSelRoute, { executor: EXECUTOR, allowRawSteps: true });
    assert.equal(unknownLint.ok, false);
    assert.ok(unknownLint.reasons.includes("UNAPPROVED_SELECTOR"));

    // 5. Missing / unbound borrow amount & missing flashUsdMicroToRaw & unbound step 0
    for (const badAmt of [undefined, null, "0", "5000000000000000000", "FIXED"]) {
      const r = lintOracleRebaseV3Route(
        validFlashRoute({ flash: { kind: "BALANCER", provider: BALANCER, loanToken: WETH, amount: badAmt } }),
        { executor: EXECUTOR },
      );
      assert.equal(r.ok, false);
      assert.ok(r.reasons.includes("MISSING_OR_UNBOUND_BORROW_AMOUNT"), `expected borrow refusal for ${String(badAmt)}`);
    }
    const noScale = lintOracleRebaseV3Route(validFlashRoute({ flashUsdMicroToRaw: undefined }), { executor: EXECUTOR });
    assert.equal(noScale.ok, false);
    assert.ok(noScale.reasons.includes("MISSING_FLASH_SCALE"));

    const fixedStep0 = validFlashRoute({
      steps: [
        { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR", amountIn: "1000000" },
        { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
      ],
    });
    assert.ok(lintOracleRebaseV3Route(fixedStep0, { executor: EXECUTOR }).reasons.includes("FIRST_STEP_UNBOUND_TO_BORROW"));

    // 6. Flat settlement token parity violations
    const loanMismatch = lintOracleRebaseV3Route(validFlashRoute({ profitToken: USDC }), { executor: EXECUTOR });
    assert.equal(loanMismatch.ok, false);
    assert.ok(loanMismatch.reasons.includes("SETTLEMENT_LOAN_TOKEN_MISMATCH"));
    assert.ok(loanMismatch.reasons.includes("SETTLEMENT_FINAL_TOKEN_MISMATCH"));

    const brokenChain = lintOracleRebaseV3Route(
      validFlashRoute({
        steps: [
          { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: WETH, tokenOut: USDC, fee: 100, recipient: "$EXECUTOR" },
          { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
        ],
      }),
      { executor: EXECUTOR },
    );
    assert.equal(brokenChain.ok, false);
    assert.ok(brokenChain.reasons.includes("STEP_TOKEN_CHAIN_BROKEN"));

    // 7. Zero executor, self-call target, and unsafe step recipient draining funds outside $EXECUTOR
    assert.ok(lintOracleRebaseV3Route(validFlashRoute(), { executor: S.ZERO_ADDRESS }).reasons.includes("ZERO_OR_INVALID_EXECUTOR"));
    assert.ok(lintOracleRebaseV3Route(validFlashRoute(), { executor: E.NATIVE }).reasons.includes("ZERO_OR_INVALID_EXECUTOR"));

    const selfCall = validFlashRoute({
      steps: [
        { kind: "uniV3ExactInputSingle", router: EXECUTOR, tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: "$EXECUTOR" },
        { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
      ],
    });
    assert.ok(lintOracleRebaseV3Route(selfCall, { executor: EXECUTOR }).reasons.includes("SELF_CALL_OR_ZERO_TARGET"));

    const drainRecip = validFlashRoute({
      steps: [
        { kind: "uniV3ExactInputSingle", router: ROUTER, tokenIn: WETH, tokenOut: WSTETH, fee: 100, recipient: A(0xdead) },
        { kind: "erc4626Redeem", vault: WSTETH, asset: WETH, receiver: "$EXECUTOR", owner: "$EXECUTOR" },
      ],
    });
    assert.ok(lintOracleRebaseV3Route(drainRecip, { executor: EXECUTOR }).reasons.includes("UNSAFE_STEP_RECIPIENT"));

    // 8. P2-6: Optional allowedTargets strictly enforces target/router allowlist
    const targetOk = lintOracleRebaseV3Route(validFlashRoute(), {
      executor: EXECUTOR,
      allowedTargets: [ROUTER, WSTETH],
    });
    assert.equal(targetOk.ok, true);
    const targetBlocked = lintOracleRebaseV3Route(validFlashRoute(), {
      executor: EXECUTOR,
      allowedTargets: [WSTETH], // ROUTER missing!
    });
    assert.equal(targetBlocked.ok, false);
    assert.ok(targetBlocked.reasons.includes("UNAPPROVED_TARGET"));
    assert.throws(
      () => bindLintedOracleRebaseV3Route(validFlashRoute(), {
        executor: EXECUTOR,
        flashUsdMicro: 1_000_000n,
        allowedTargets: [WSTETH],
      }),
      (err) => err instanceof OracleEvidenceError && err.code === "UNAPPROVED_TARGET",
    );

    // 9. bindLintedOracleRebaseV3Route throws OracleEvidenceError BEFORE encoding unsafe routes
    assert.throws(
      () => bindLintedOracleRebaseV3Route(validFlashRoute({ minProfit: "0" }), { executor: EXECUTOR, flashUsdMicro: 1_000_000n }),
      (err) => err instanceof OracleEvidenceError && err.code === "NON_POSITIVE_MIN_PROFIT",
    );
  });
});

describe("W67-MAX KEEPERS-B-11 L2 L1-data-fee accounting & global multi-lender flashloan sizer", () => {
  const ETH_3000 = 3_000n * USD_MICRO;

  it("P1-1: enforces strictly positive L1 data fee on ALL non-L1 chains (including Base/OP/Arb Sepolia, Nova, zkSync & explicit 0n) for Pendle / matured-PT / LST rebase plans", () => {
    for (const l1Cid of [1, 11155111, 17000, 560048, 999]) {
      assert.equal(KNOWN_L1_CHAIN_IDS.has(l1Cid), true);
      assert.equal(isKnownL1Chain(l1Cid), true);
      assert.equal(isL2RollupChain(l1Cid), false);
      const l1Gas = computeOracleRebaseGasAccounting({ chainId: l1Cid, gasUnits: 250_000n, baseFeePerGasWei: 10n * GWEI });
      assert.equal(l1Gas.l1DataFeeWei, 0n);
    }

    const nonL1Chains = [42161, 421614, 42170, 8453, 84532, 10, 11155420, 324, 5000, 34443, 7777777, 57073];
    for (const cid of nonL1Chains) {
      assert.equal(isL2RollupChain(cid), true);
      assert.throws(
        () => computeOracleRebaseGasAccounting({ chainId: cid, gasUnits: 320_000n, baseFeePerGasWei: 100_000_000n }),
        (err) => err instanceof OracleEvidenceError && err.code === "L2_L1_DATA_FEE_REQUIRED",
        `chainId=${cid} must refuse omitted l1DataFeeWei`,
      );
      assert.throws(
        () => computeOracleRebaseGasAccounting({ chainId: cid, gasUnits: 320_000n, baseFeePerGasWei: 100_000_000n, l1DataFeeWei: 0n }),
        (err) => err instanceof OracleEvidenceError && err.code === "L2_L1_DATA_FEE_REQUIRED",
        `chainId=${cid} must refuse explicit l1DataFeeWei=0n`,
      );
    }

    // Explicit opt-out requireL1FeeOnL2: false permits 0n when explicitly requested
    const optOut = computeOracleRebaseGasAccounting({
      chainId: 421614,
      gasUnits: 320_000n,
      baseFeePerGasWei: 100_000_000n,
      l1DataFeeWei: 0n,
      requireL1FeeOnL2: false,
    });
    assert.equal(optOut.l1DataFeeWei, 0n);

    const pendlePlan = {
      kind: "PENDLE_PARITY_ARB_PLAN",
      opportunityId: "pendle-arb-usde-42161",
      grossProfitUsdMicro: 8_000_000n, // $8.00 gross
      flashFeeUsdMicro: 0n,
      swapFeeUsdMicro: 2_500_000n, // $2.50 swap -> $5.50 left before gas
    };

    // Base/Arbitrum execution gas = 350k * 0.1 gwei = 35e12 wei (~$0.11).
    // With low L1 data fee (0.0002 ETH = $0.60) -> net ~$4.79 > $2.00 hurdle -> ACCEPTED
    const okArb = applyL2DataFeeToOracleRebasePlan(pendlePlan, {
      chainId: 42161,
      gasUnits: 350_000n,
      baseFeePerGasWei: 100_000_000n,
      l1DataFeeWei: 200_000_000_000_000n,
      nativeUsdMicro: ETH_3000,
      minNetProfitUsdMicro: 2n * USD_MICRO,
    });
    assert.equal(okArb.accepted, true);
    assert.equal(okArb.isL2Rollup, true);
    assert.equal(okArb.l1DataFeeUsdMicro, 600_000n);
    assert.ok(okArb.netProfitUsdMicro > 4_000_000n);

    // With L1 data fee spike (0.0015 ETH = $4.50) -> net ~$0.89 < $2.00 hurdle -> REJECTED L1_DATA_FEE_UNPROFITABLE
    const rejArb = applyL2DataFeeToOracleRebasePlan(pendlePlan, {
      chainId: 42161,
      gasUnits: 350_000n,
      baseFeePerGasWei: 100_000_000n,
      l1DataFeeWei: 1_500_000_000_000_000n,
      nativeUsdMicro: ETH_3000,
      minNetProfitUsdMicro: 2n * USD_MICRO,
    });
    assert.equal(rejArb.accepted, false);
    assert.equal(rejArb.reason, "L1_DATA_FEE_UNPROFITABLE");
    assert.ok(rejArb.netBeforeL1UsdMicro >= 2n * USD_MICRO && rejArb.netProfitUsdMicro < 2n * USD_MICRO);

    // Matured-PT atomic redeem on Base (8453) & LST rebase arb on Optimism (10)
    const maturedPt = applyL2DataFeeToOracleRebasePlan(
      {
        kind: "PENDLE_MATURITY_CONVERGENCE_PLAN",
        convergenceMode: "MATURED_PT_ATOMIC_REDEEM",
        opportunityId: "pendle-pt-matured-base",
        grossProfitUsdMicro: 12_000_000n,
        swapFeeUsdMicro: 1_500_000n,
      },
      {
        chainId: 8453,
        gasUnits: 280_000n,
        baseFeePerGasWei: 40_000_000n,
        l1DataFeeWei: 400_000_000_000_000n, // $1.20 L1 fee
        nativeUsdMicro: ETH_3000,
        minNetProfitUsdMicro: 2n * USD_MICRO,
      },
    );
    assert.equal(maturedPt.accepted, true);
    assert.equal(maturedPt.l1DataFeeUsdMicro, 1_200_000n);

    const rebaseOp = applyL2DataFeeToOracleRebasePlan(
      {
        kind: "LST_REBASE_ARB_PLAN",
        opportunityId: "rebase-wsteth-op",
        grossProfitUsdMicro: 4_000_000n,
        swapFeeUsdMicro: 500_000n,
      },
      {
        chainId: 10,
        gasUnits: 300_000n,
        baseFeePerGasWei: 50_000_000n,
        l1DataFeeWei: 1_000_000_000_000_000n, // $3.00 L1 fee -> $0.45 net < $2 hurdle
        nativeUsdMicro: ETH_3000,
        minNetProfitUsdMicro: 2n * USD_MICRO,
      },
    );
    assert.equal(rebaseOp.accepted, false);
    assert.equal(rebaseOp.reason, "L1_DATA_FEE_UNPROFITABLE");
  });

  it("sizeOracleRebaseFlashloan optimizes globally across all lenders, accounts for L2 L1 data fee, and enforces priority bid floor", () => {
    // LST rebase arb on Base: 45 bps gross edge, 5 bps DEX fee, 50,000 ETH pool depth -> optimal borrow ~87 ETH
    const quote = makeOracleRebaseArbQuote({
      grossEdgeBps: 45n,
      venueFeeBps: 5n,
      impactDepthRaw: 50_000n * WAD,
      maxInput: 500n * WAD,
    });

    // P1-2: omitting wei conversion (or omitting tokenUsdMicro) MUST fail closed with MISSING_WEI_CONVERSION
    assert.throws(
      () => sizeOracleRebaseFlashloan({
        lenders: [{ id: "BALANCER", capacity: 100n * WAD }],
        quote,
        minBorrow: 1n * WAD,
        maxBorrow: 100n * WAD,
        chainId: 1,
        gasUnits: 350_000n,
        baseFeePerGasWei: 10n * GWEI,
      }),
      (err) => err instanceof OracleEvidenceError && err.code === "MISSING_WEI_CONVERSION",
    );
    assert.throws(
      () => sizeOracleRebaseFlashloan({
        lenders: [{ id: "BALANCER", capacity: 100n * WAD }],
        quote,
        minBorrow: 1n * WAD,
        maxBorrow: 100n * WAD,
        chainId: 1,
        gasUnits: 350_000n,
        baseFeePerGasWei: 10n * GWEI,
        tokenDecimals: 6,
        nativeUsdMicro: ETH_3000, // missing tokenUsdMicro!
      }),
      (err) => err instanceof OracleEvidenceError && err.code === "MISSING_WEI_CONVERSION",
    );

    // Deep 5-bps AAVE_V3 beats shallow 0-bps BALANCER/MORPHO/EULER!
    const sized = sizeOracleRebaseFlashloan({
      lenders: [
        { id: "BALANCER", capacity: 10n * WAD },
        { id: "MORPHO", capacity: 12n * WAD },
        { id: "EULER", capacity: 8n * WAD },
        { id: "AAVE_V3", capacity: 300n * WAD },
      ],
      quote,
      minBorrow: 1n * WAD,
      maxBorrow: 300n * WAD,
      chainId: 8453, // Base
      gasUnits: 350_000n,
      baseFeePerGasWei: 50_000_000n, // 0.05 gwei
      l1DataFeeWei: 300_000_000_000_000n, // 0.0003 ETH L1 data fee
      weiNumerator: 1n,
      weiDenominator: 1n,
      bidShareBps: 5_000n,
      minNetProfitWei: 1_000_000_000_000_000n, // 0.001 ETH floor
    });

    assert.ok(sized !== null);
    assert.equal(sized.lenderId, "AAVE_V3");
    assert.equal(sized.flashFeeBps, 5n);
    assert.equal(sized.isL2Rollup, true);
    assert.equal(sized.l1DataFeeWei, 300_000_000_000_000n);
    assert.equal(sized.fixedGasCostWei, sized.baseGasWei + sized.l1DataFeeWei);
    assert.ok(sized.netProfitWei - sized.priorityBidWei >= 1_000_000_000_000_000n);
    assert.equal(sized.netProfitAfterBidWei, sized.netProfitWei - sized.priorityBidWei);

    // Same opportunity with huge L1 data fee (1 ETH) -> rejected fail-closed!
    const rejectedByL1 = sizeOracleRebaseFlashloan({
      lenders: [{ id: "AAVE_V3", capacity: 300n * WAD }],
      quote,
      minBorrow: 1n * WAD,
      maxBorrow: 300n * WAD,
      chainId: 8453,
      gasUnits: 350_000n,
      baseFeePerGasWei: 50_000_000n,
      l1DataFeeWei: 1n * WAD,
      weiNumerator: 1n,
      weiDenominator: 1n,
      maxTxCostWei: 2n * WAD,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(rejectedByL1, null, "rejected when L1 data fee wipes out rebase arb profit");

    // Equal capacity -> 0-bps lender strictly beats 5-bps AAVE_V3
    const zeroBpsWins = sizeOracleRebaseFlashloan({
      lenders: [
        { id: "AAVE_V3", capacity: 100n * WAD },
        { id: "EULER", capacity: 100n * WAD },
      ],
      quote,
      minBorrow: 1n * WAD,
      maxBorrow: 100n * WAD,
      chainId: 10, // Optimism
      gasUnits: 350_000n,
      baseFeePerGasWei: 50_000_000n,
      l1DataFeeWei: 200_000_000_000_000n,
      weiNumerator: 1n,
      weiDenominator: 1n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(zeroBpsWins.lenderId, "EULER");
    assert.equal(zeroBpsWins.flashFeeBps, 0n);

    // P2-5: Geometric probes find small exact optimum (2.5e7) inside huge maxBorrow (1e30) to unit granularity
    const tinyPeak = 25_000_000n;
    const hugeDomain = sizeOracleRebaseFlashloan({
      lenders: [{ id: "BALANCER", capacity: 10n ** 30n }],
      quote: (x) => (x >= 2n * tinyPeak ? x : x + x * (2n * tinyPeak - x)),
      minBorrow: 1n,
      maxBorrow: 10n ** 30n,
      chainId: 1,
      gasUnits: 100_000n,
      baseFeePerGasWei: 1n * GWEI,
      weiNumerator: 1n,
      weiDenominator: 1n,
      maxTxCostWei: 10n ** 24n,
      minNetProfitWei: 1n,
    });
    assert.ok(hugeDomain !== null, "must locate small optimum inside 1e30 borrow domain");
    assert.equal(hugeDomain.borrowAmount, tinyPeak);

    // Priority bid floor clamping check
    const bidClamp = computeOracleRebasePriorityBidWei({
      netProfitWei: 1_500_000_000_000_000n,
      baseGasWei: 100_000_000_000_000n,
      l1DataFeeWei: 200_000_000_000_000n,
      gasUnits: 300_000n,
      bidShareBps: 8_000n,
      minNetProfitWei: 1_000_000_000_000_000n,
    });
    assert.equal(bidClamp.feasible, true);
    assert.equal(bidClamp.priorityBidWei, 500_000_000_000_000n);
    assert.equal(bidClamp.netProfitAfterBidWei, 1_000_000_000_000_000n);
  });
});
