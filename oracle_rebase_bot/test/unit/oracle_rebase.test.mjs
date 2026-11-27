/**
 * Comprehensive offline unit & mock-RPC integration test suite for Wave 18-B (`oracle_rebase_bot/`).
 * Pure Node 22 built-in `node:test` + `node:assert/strict` (ZERO external dependencies).
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  SCHEMA_VERSION,
  BROADCAST_CAPABLE,
  WAD,
  BPS,
  USD_MICRO,
  MULTICALL3_ADDRESS,
  FN_AGGREGATE3,
  FN_LATEST_ROUND_DATA,
  FN_DECIMALS,
  FN_PYTH_GET_PRICE_UNSAFE,
  FN_CONVERT_TO_ASSETS,
  FN_GET_POOLED_ETH_BY_SHARES,
  FN_GET_RATE,
  FN_SLOT0,
  FN_PENDLE_EXPIRY,
  FN_PENDLE_GET_PT_TO_SY_RATE,
  SafetyError,
  RpcAnswerError,
  redactUrl,
  errText,
  safeJson,
  assertDisarmed,
  assertReadOnlyMethod,
  keccak256,
  selector,
  abiEncode,
  abiDecode,
  makeRpc,
  makeFailoverRpc,
  checkHalt,
  writeHalt,
  createCircuitBreaker,
  appendEvent,
  mulDivFloor,
  mulDivCeil,
  isqrt,
  scaleToWad,
} from "../../rpc_safety.mjs";

import {
  ACTION_PRESTAGE,
  ACTION_SKIP as ORACLE_SKIP,
  TRIGGER_DEVIATION,
  TRIGGER_HEARTBEAT,
  TRIGGER_BOTH,
  TRIGGER_NONE,
  BUNDLE_LIQUIDATION_BACKRUN,
  BUNDLE_PMM_BACKRUN,
  evaluateOracleLagOpportunity,
  sampleOracleLagInputs,
  scanOracleLag,
} from "../../oracle_lag_watcher.mjs";

import {
  ACTION_EXECUTE as REBASE_EXECUTE,
  ACTION_SKIP as REBASE_SKIP,
  DIR_BUY_DEX_REDEEM_VAULT,
  DIR_DEPOSIT_VAULT_SELL_DEX,
  DIR_NO_DISLOCATION,
  poolRateWadFromSqrtPriceX96,
  sqrtPriceX96FromRateWad,
  poolRateWadFromReserves,
  evaluateRebaseArb,
  sampleRebaseArbInputs,
  scanRebaseArb,
} from "../../rebase_arb_scanner.mjs";

import {
  ACTION_EXECUTE as PENDLE_EXECUTE,
  ACTION_SKIP as PENDLE_SKIP,
  PARITY_DIR_MINT_SELL,
  PARITY_DIR_BUY_REDEEM,
  PARITY_DIR_ALIGNED,
  MATURITY_MODE_ATOMIC_REDEEM,
  MATURITY_MODE_PULL_TO_PAR,
  evaluatePendleParityArb,
  evaluatePtMaturityConvergence,
  samplePendleInputs,
  scanPendleArb,
} from "../../pendle_arb_scanner.mjs";

import {
  parseArgs,
  createCoalescedRunner,
  main,
} from "../../oracle_rebase_runner.mjs";

const FIXED_NOW_MS = 1_795_737_600_000;
const FIXED_NOW_S = BigInt(FIXED_NOW_MS / 1000);

function makeTmpDir(prefix = "apex-oracle-rebase-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeFakeBytes32(byteHex) {
  return `0x${byteHex.repeat(32)}`;
}

// ---------------------------------------------------------------------------------------------------------------
// 1. Disarmed enforcement, read-only RPC allowlist, redaction, ABI & persistence safety
// ---------------------------------------------------------------------------------------------------------------
test("ORACLE_REBASE_LIVE_ARMED=0 strictly enforced (fail-closed on any other value)", async () => {
  assert.equal(BROADCAST_CAPABLE, false);
  assert.equal(assertDisarmed({}), false);
  assert.equal(assertDisarmed({ ORACLE_REBASE_LIVE_ARMED: "" }), false);
  assert.equal(assertDisarmed({ ORACLE_REBASE_LIVE_ARMED: "0" }), false);

  for (const bad of ["1", "true", "TRUE", "yes", "on", " 0 ", "00", "false", "2"]) {
    assert.throws(
      () => assertDisarmed({ ORACLE_REBASE_LIVE_ARMED: bad }),
      (e) => e instanceof SafetyError && e.code === "LIVE_ARMED_REFUSED",
      `expected LIVE_ARMED_REFUSED for ${JSON.stringify(bad)}`,
    );
  }

  let captured = "";
  const code = await main(["--once", "--offline-sample"], {
    env: { ORACLE_REBASE_LIVE_ARMED: "1" },
    loadDotenv: false,
    stdout: { write: (s) => { captured += s; } },
  });
  assert.equal(code, 2);
  assert.match(captured, /LIVE_ARMED_REFUSED/);
});

test("read-only RPC allowlist blocks all write/send methods before network I/O", async () => {
  assert.doesNotThrow(() => assertReadOnlyMethod("eth_call"));
  assert.doesNotThrow(() => assertReadOnlyMethod("eth_getBlockByNumber"));
  assert.doesNotThrow(() => assertReadOnlyMethod("eth_chainId"));

  let fetchCalls = 0;
  const rpc = makeRpc("https://rpc.example.invalid/v2/placeholder", {
    fetchImpl: async () => {
      fetchCalls++;
      return { ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: 1, result: "0x1" }) };
    },
  });

  for (const forbidden of [
    "eth_sendRawTransaction",
    "eth_sendTransaction",
    "eth_sign",
    "personal_sign",
    "eth_signTypedData_v4",
    "eth_sendBundle",
    "mev_sendBundle",
    "debug_traceCall",
  ]) {
    await assert.rejects(
      () => rpc.call(forbidden, ["0x00"]),
      (e) => e instanceof SafetyError && e.code === "RPC_METHOD_FORBIDDEN",
    );
  }
  assert.equal(fetchCalls, 0, "forbidden RPC methods must throw BEFORE any fetch call");

  const chainId = await rpc.call("eth_chainId", []);
  assert.equal(chainId, "0x1");
  assert.equal(fetchCalls, 1);
});

test("failover RPC switches on transport failure, enforces expectChainId, and propagates reverts", async () => {
  const switches = [];
  const urls = [
    "https://primary.example.invalid/key/token_primary_secret",
    "https://wrongchain.example.invalid/key/token_wrong",
    "https://backup.example.invalid/key/token_backup_secret",
  ];

  const rpc = makeFailoverRpc(urls, {
    expectChainId: 1,
    retries: 0,
    onSwitch: (a, b) => switches.push([a, b]),
    fetchImpl: async (url, init) => {
      const body = JSON.parse(init.body);
      if (url.includes("primary")) {
        return { ok: false, status: 503, text: async () => "unavailable" };
      }
      if (url.includes("wrongchain")) {
        return { ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0xa4b1" }) };
      }
      if (body.method === "eth_chainId") {
        return { ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x1" }) };
      }
      if (body.method === "eth_call" && body.params?.[0]?.data === "0xdeadbeef") {
        return {
          ok: true,
          text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, error: { code: 3, message: "execution reverted" } }),
        };
      }
      return { ok: true, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result: "0x10" }) };
    },
  });

  assert.deepEqual(rpc.endpoints, [
    "https://primary.example.invalid/***",
    "https://wrongchain.example.invalid/***",
    "https://backup.example.invalid/***",
  ]);
  const bn = await rpc.call("eth_blockNumber", []);
  assert.equal(bn, "0x10");
  assert.equal(rpc.activeEndpoint, "https://backup.example.invalid/***");
  assert.equal(switches.length, 1);
  assert.equal(switches[0][0], "https://primary.example.invalid/***");
  assert.equal(switches[0][1], "https://backup.example.invalid/***");

  // JSON-RPC revert is an answer, not a transport failure
  await assert.rejects(
    () => rpc.call("eth_call", [{ to: MULTICALL3_ADDRESS, data: "0xdeadbeef" }, "latest"]),
    (e) => e instanceof RpcAnswerError && e.code === 3,
  );
});

test("redactUrl(), errText(), and safeJson() scrub URL tokens, userinfo, paths & queries", () => {
  const s1 = redactUrl("failed POST https://alice:s3cr3t@node.example.invalid:8545/v2/my_api_key_999?api-key=abc123#frag!");
  assert.equal(s1, "failed POST https://node.example.invalid:8545/***");
  assert.doesNotMatch(s1, /s3cr3t|my_api_key_999|abc123|alice/);

  const s2 = redactUrl("ws feed wss://stream.example.invalid/ws/token_xyz456 dropped.");
  assert.equal(s2, "ws feed wss://stream.example.invalid/*** dropped.");
  assert.doesNotMatch(s2, /token_xyz456/);

  const errObj = new Error("timeout calling https://rpc.example.invalid/secret_path_token_1234567890");
  const redactedErr = errText(errObj, 50);
  assert.doesNotMatch(redactedErr, /secret_path_token/);
  assert.match(redactedErr, /https:\/\/rpc\.example\.invalid\/\*\*\*/);

  const j = safeJson({ amt: 12345678901234567890n, endpoint: "https://rpc.example.invalid/v3/hidden_key" });
  assert.match(j, /"12345678901234567890"/);
  assert.doesNotMatch(j, /hidden_key/);

  assert.equal(redactUrl(null), "");
  assert.equal(redactUrl(undefined), "");
});

test("pure-BigInt keccak256, ABI selectors & encode/decode match canonical EVM specs", () => {
  assert.equal(selector("latestRoundData()"), "0xfeaf968c");
  assert.equal(selector("decimals()"), "0x313ce567");
  assert.equal(selector("convertToAssets(uint256)"), "0x07a2d13a");
  assert.equal(selector("getPooledEthByShares(uint256)"), "0x7a28fb88");
  assert.equal(selector("getRate()"), "0x679aefce");
  assert.equal(selector("slot0()"), "0x3850c7bd");
  assert.equal(selector("expiry()"), "0xe184c9be");
  assert.equal(selector("aggregate3((address,bool,bytes)[])"), "0x82ad56cb");

  // Round-trip Chainlink latestRoundData() including negative int256 answer
  const encodedNeg = abiEncode(["uint80", "int256", "uint256", "uint256", "uint80"], [101n, -500_000_000n, 1000n, 1005n, 101n]);
  const [rid, ans, st, uat, air] = FN_LATEST_ROUND_DATA.decode(encodedNeg);
  assert.equal(rid, 101n);
  assert.equal(ans, -500_000_000n);
  assert.equal(st, 1000n);
  assert.equal(uat, 1005n);
  assert.equal(air, 101n);

  // Round-trip Pyth getPriceUnsafe(bytes32) struct with negative expo
  const pythEncoded = abiEncode([{ tuple: ["int64", "uint64", "int32", "uint256"] }], [[320_000_000_000n, 15_000_000n, -8n, FIXED_NOW_S]]);
  const [[pPx, pConf, pExpo, pTs]] = FN_PYTH_GET_PRICE_UNSAFE.decode(pythEncoded);
  assert.equal(pPx, 320_000_000_000n);
  assert.equal(pConf, 15_000_000n);
  assert.equal(pExpo, -8n);
  assert.equal(pTs, FIXED_NOW_S);

  // Exact BigInt math helpers
  assert.equal(mulDivFloor(10n, 1n, 3n), 3n);
  assert.equal(mulDivCeil(10n, 1n, 3n), 4n);
  assert.equal(isqrt(10n ** 36n), 10n ** 18n);
  assert.equal(scaleToWad(320_000_000_000n, 8), 3_200n * WAD);
  assert.equal(keccak256("").length, 66);
});

test("HALT file and persisted rolling revert-gas circuit breaker fail closed", () => {
  const dir = makeTmpDir();
  try {
    assert.deepEqual(checkHalt(dir), { halted: false, reason: null });

    let t = FIXED_NOW_MS;
    const brk = createCircuitBreaker({
      stateDir: dir,
      maxRollingRevertGasUsdMicro: 10n * USD_MICRO,
      windowS: 3600,
      maxConsecutiveReverts: 3,
      now: () => t,
    });
    assert.equal(brk.status().tripped, false);

    // 2 reverts totaling $12 > $10 rolling limit -> trips & writes HALT
    const r1 = brk.recordRevert({ gasUsdMicro: 6n * USD_MICRO });
    assert.equal(r1.tripped, false);
    assert.equal(r1.consecutiveReverts, 1);

    const r2 = brk.recordRevert({ gasUsdMicro: 6n * USD_MICRO });
    assert.equal(r2.tripped, true);
    assert.ok(r2.reasons.includes("ROLLING_REVERT_GAS_EXCEEDED"));
    assert.equal(checkHalt(dir).halted, true);

    // Reloading persisted state still sees tripped breaker
    const brkReloaded = createCircuitBreaker({
      stateDir: dir,
      maxRollingRevertGasUsdMicro: 10n * USD_MICRO,
      windowS: 3600,
      maxConsecutiveReverts: 3,
      now: () => t,
    });
    assert.equal(brkReloaded.status().tripped, true);
    assert.equal(brkReloaded.status().rollingRevertGasUsdMicro, 12n * USD_MICRO);

    // After window passes, rolling gas clears; recordSuccess resets consecutive count
    t += 3_601_000;
    const afterSuccess = brkReloaded.recordSuccess();
    assert.equal(afterSuccess.tripped, false);
    assert.equal(afterSuccess.consecutiveReverts, 0);

    // Consecutive reverts trigger even when gas is tiny
    brkReloaded.recordRevert({ gasUsdMicro: 100n });
    brkReloaded.recordRevert({ gasUsdMicro: 100n });
    const r3 = brkReloaded.recordRevert({ gasUsdMicro: 100n });
    assert.equal(r3.tripped, true);
    assert.ok(r3.reasons.includes("CONSECUTIVE_REVERTS"));

    // Corrupt breaker_state.json -> fail closed!
    fs.writeFileSync(brk.file, "{corrupt json");
    assert.equal(brkReloaded.status().tripped, true);
    assert.ok(brkReloaded.status().reasons.includes("BREAKER_STATE_CORRUPT"));

    // HALT reason redacts embedded URLs
    writeHalt(dir, "tripped at https://rpc.example.invalid/v2/secret_halt_key");
    const h = checkHalt(dir);
    assert.equal(h.halted, true);
    assert.doesNotMatch(h.reason, /secret_halt_key/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------------------------------------------------------
// 2. Oracle-Lag Deviation & Heartbeat Pre-Stager tests
// ---------------------------------------------------------------------------------------------------------------
test("oracle-lag watcher triggers on deviation threshold breach and sizes liquidation backrun in exact BigInt", () => {
  const [ethLiq] = sampleOracleLagInputs(FIXED_NOW_MS);
  const res = evaluateOracleLagOpportunity(ethLiq);

  assert.equal(res.action, ACTION_PRESTAGE);
  assert.equal(res.executable, true);
  assert.equal(res.imminentPush, true);
  assert.equal(res.deviationTriggered, true);
  assert.equal(res.heartbeatTriggered, false);
  assert.equal(res.triggerReason, TRIGGER_DEVIATION);
  assert.equal(res.pushDirection, "DOWN");
  assert.equal(res.divergenceBp, -65n);
  assert.equal(res.bundleKind, BUNDLE_LIQUIDATION_BACKRUN);
  assert.equal(res.oevUnlock, true);
  assert.ok(res.currentHealthFactorWad >= WAD, "currently healthy on-chain before oracle push");
  assert.ok(res.projectedHealthFactorWad < WAD, "becomes liquidatable at pushed oracle price");
  assert.equal(res.repayUsdMicro, 110_000n * USD_MICRO);
  assert.equal(res.grossProfitUsdMicro, 4_950n * USD_MICRO); // 4.5% of $110k
  assert.equal(res.grossProfitUsdMicro - res.totalCostUsdMicro, res.netProfitUsdMicro);
  assert.ok(res.netProfitUsdMicro > 1_000n * USD_MICRO);
  assert.equal(res.dryRun, true);
  assert.equal(res.broadcast, false);
});

test("oracle-lag watcher triggers on heartbeat expiry pre-staging even below deviation threshold", () => {
  const [, hypeHb, btcCalm] = sampleOracleLagInputs(FIXED_NOW_MS);

  const resHb = evaluateOracleLagOpportunity(hypeHb);
  assert.equal(resHb.action, ACTION_PRESTAGE);
  assert.equal(resHb.executable, true);
  assert.equal(resHb.deviationTriggered, false);
  assert.equal(resHb.heartbeatTriggered, true);
  assert.equal(resHb.triggerReason, TRIGGER_HEARTBEAT);
  assert.equal(resHb.heartbeatRemainingS, 10n);
  assert.equal(resHb.pushDirection, "UP");
  assert.equal(resHb.bundleKind, BUNDLE_PMM_BACKRUN);
  assert.equal(resHb.grossProfitUsdMicro - resHb.totalCostUsdMicro, resHb.netProfitUsdMicro);
  assert.ok(resHb.netProfitUsdMicro > 100n * USD_MICRO);

  // Both deviation and heartbeat simultaneously
  const both = evaluateOracleLagOpportunity({
    ...hypeHb,
    refMidWad: 28_700_000_000_000_000_000n, // +70 bp >= 50 bp
  });
  assert.equal(both.triggerReason, TRIGGER_BOTH);
  assert.equal(both.executable, true);

  // Calm feed does not trigger
  const resCalm = evaluateOracleLagOpportunity(btcCalm);
  assert.equal(resCalm.action, ORACLE_SKIP);
  assert.equal(resCalm.executable, false);
  assert.equal(resCalm.imminentPush, false);
  assert.equal(resCalm.triggerReason, TRIGGER_NONE);
  assert.equal(resCalm.skipReason, "NO_IMMINENT_ORACLE_PUSH");
});

test("oracle-lag watcher fails closed on stale, future, zero, negative, incomplete, or wide-confidence oracle data", () => {
  const [base] = sampleOracleLagInputs(FIXED_NOW_MS);

  // Stale oracle (past heartbeat + grace)
  const stale = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, updatedAtS: FIXED_NOW_S - 4000n },
  });
  assert.equal(stale.executable, false);
  assert.equal(stale.skipReason, "STALE_ORACLE");

  // Future oracle timestamp
  const futureOracle = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, updatedAtS: FIXED_NOW_S + 10n },
  });
  assert.equal(futureOracle.executable, false);
  assert.equal(futureOracle.skipReason, "FUTURE_ORACLE_TIMESTAMP");

  // Zero oracle answer
  const zeroAns = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, answer: 0n },
  });
  assert.equal(zeroAns.executable, false);
  assert.equal(zeroAns.skipReason, "NON_POSITIVE_ORACLE_ANSWER");

  // Negative oracle answer
  const negAns = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, answer: -320_000_000_000n },
  });
  assert.equal(negAns.executable, false);
  assert.equal(negAns.skipReason, "NON_POSITIVE_ORACLE_ANSWER");

  // Incomplete Chainlink round (answeredInRound < roundId)
  const incRound = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, roundId: 100n, answeredInRound: 99n },
  });
  assert.equal(incRound.executable, false);
  assert.equal(incRound.skipReason, "INCOMPLETE_ORACLE_ROUND");

  // Zero updatedAt
  const zeroTs = evaluateOracleLagOpportunity({
    ...base,
    oracle: { ...base.oracle, updatedAtS: 0n },
  });
  assert.equal(zeroTs.executable, false);
  assert.equal(zeroTs.skipReason, "ZERO_ORACLE_TIMESTAMP");

  // Stale & future off-chain reference mid
  const staleRef = evaluateOracleLagOpportunity({
    ...base,
    refTimestampMs: BigInt(FIXED_NOW_MS) - 60_000n,
  });
  assert.equal(staleRef.executable, false);
  assert.equal(staleRef.skipReason, "REF_STALE_TELEMETRY");

  const futureRef = evaluateOracleLagOpportunity({
    ...base,
    refTimestampMs: BigInt(FIXED_NOW_MS) + 5_000n,
  });
  assert.equal(futureRef.executable, false);
  assert.equal(futureRef.skipReason, "REF_FUTURE_TELEMETRY");

  // Pyth oracle with wide confidence band fails closed; tight confidence succeeds
  const pythWide = evaluateOracleLagOpportunity({
    ...base,
    oracleProvider: "pyth",
    oracle: { oracleKind: "pyth", price: 320_000_000_000n, conf: 3_000_000_000n, expo: -8, publishTimeS: FIXED_NOW_S - 5n },
  });
  assert.equal(pythWide.executable, false);
  assert.equal(pythWide.skipReason, "WIDE_ORACLE_CONFIDENCE");

  const pythOk = evaluateOracleLagOpportunity({
    ...base,
    oracleProvider: "pyth",
    oracle: { oracleKind: "pyth", price: 320_000_000_000n, conf: 10_000_000n, expo: -8, publishTimeS: FIXED_NOW_S - 5n },
  });
  assert.equal(pythOk.executable, true);

  // Toxic liquidation (DEX slippage exceeds bonus)
  const toxic = evaluateOracleLagOpportunity({
    ...base,
    candidatePosition: { ...base.candidatePosition, dexSlippageBps: 600n },
  });
  assert.equal(toxic.executable, false);
  assert.equal(toxic.skipReason, "NON_POSITIVE_NET_PROFIT");
});

// ---------------------------------------------------------------------------------------------------------------
// 3. LST & Yield-Bearing Token Rebase-Block Arb Scanner tests
// ---------------------------------------------------------------------------------------------------------------
test("sqrtPriceX96 <-> WAD conversion is exact across equal and mixed token decimals", () => {
  const rate18 = 1_184_000_000_000_000_000n;
  const sp18 = sqrtPriceX96FromRateWad(rate18);
  const back18 = poolRateWadFromSqrtPriceX96(sp18);
  assert.ok(back18 >= rate18 - 10n && back18 <= rate18 + 10n, "18/18 round-trip within 10 wei");

  // Mixed decimals: 18-decimal sUSDS (token0) / 6-decimal USDC (token1)
  const rateMixed = 1_062_000_000_000_000_000n;
  const spMixed = sqrtPriceX96FromRateWad(rateMixed, { token0Decimals: 18, token1Decimals: 6, vaultIsToken0: true });
  const backMixed = poolRateWadFromSqrtPriceX96(spMixed, { token0Decimals: 18, token1Decimals: 6, vaultIsToken0: true });
  assert.ok(backMixed >= rateMixed - 100n && backMixed <= rateMixed + 100n);

  // Inverted ordering (vault is token1)
  const spInv = sqrtPriceX96FromRateWad(rate18, { token0Decimals: 18, token1Decimals: 18, vaultIsToken0: false });
  const backInv = poolRateWadFromSqrtPriceX96(spInv, { token0Decimals: 18, token1Decimals: 18, vaultIsToken0: false });
  assert.ok(backInv >= rate18 - 10n && backInv <= rate18 + 10n);

  // V2 reserve ratio helper
  const v2Rate = poolRateWadFromReserves(1000n * WAD, 1185n * WAD);
  assert.equal(v2Rate, 1_185_000_000_000_000_000n);
});

test("rebase-block scanner detects wstETH/sUSDS/kHYPE jumps vs lagging DEX and enforces buffer cap & fee band", () => {
  const [wsteth, susds, khype, susde] = sampleRebaseArbInputs(FIXED_NOW_MS);

  const rWst = evaluateRebaseArb(wsteth);
  assert.equal(rWst.action, REBASE_EXECUTE);
  assert.equal(rWst.executable, true);
  assert.equal(rWst.direction, DIR_BUY_DEX_REDEEM_VAULT);
  assert.equal(rWst.deltaRateBp, 14n);
  assert.equal(rWst.grossSpreadBp, 14n);
  assert.equal(rWst.zeroExcessRevertGuaranteed, true);
  assert.ok(rWst.bufferConsumedUsdMicro <= wsteth.vaultInstantCapacityUsdMicro);
  assert.equal(rWst.grossProfitUsdMicro - rWst.totalCostUsdMicro, rWst.netProfitUsdMicro);
  assert.ok(rWst.optimalFlashLoanUsdMicro > 50_000n * USD_MICRO && rWst.optimalFlashLoanUsdMicro < 60_000n * USD_MICRO);
  assert.ok(rWst.netProfitUsdMicro > 20n * USD_MICRO && rWst.netProfitUsdMicro < 30n * USD_MICRO);

  const rSusds = evaluateRebaseArb(susds);
  assert.equal(rSusds.executable, true);
  assert.equal(rSusds.deltaRateBp, 18n);
  assert.equal(rSusds.zeroExcessRevertGuaranteed, true);
  assert.ok(rSusds.netProfitUsdMicro > 10n * USD_MICRO);

  const rKhype = evaluateRebaseArb(khype);
  assert.equal(rKhype.executable, true);
  assert.equal(rKhype.deltaRateBp, 22n);
  assert.ok(rKhype.netProfitUsdMicro > 5n * USD_MICRO);

  // sUSDe +2 bp micro-drip < 5 bp DEX fee -> skipped cleanly
  const rSusde = evaluateRebaseArb(susde);
  assert.equal(rSusde.action, REBASE_SKIP);
  assert.equal(rSusde.executable, false);
  assert.equal(rSusde.skipReason, "INSIDE_NO_ARB_FEE_BAND");

  // Opposite direction: pool quotes premium above vault mint rate -> DEPOSIT_VAULT_SELL_DEX
  const premium = evaluateRebaseArb({
    ...susds,
    opportunityId: "rebase-weeth-premium",
    vaultSymbol: "weETH",
    prevRateWad: 1_050_000_000_000_000_000n,
    newRateWad: 1_050_000_000_000_000_000n,
    poolSqrtPriceX96: sqrtPriceX96FromRateWad(1_053_000_000_000_000_000n), // +28.5 bp pool premium
  });
  assert.equal(premium.executable, true);
  assert.equal(premium.direction, DIR_DEPOSIT_VAULT_SELL_DEX);
});

test("rebase-block scanner fails closed on expired window, paused vault, negative rebase drop, or bad telemetry", () => {
  const [wsteth] = sampleRebaseArbInputs(FIXED_NOW_MS);

  assert.equal(evaluateRebaseArb({ ...wsteth, blocksSinceRebase: 6n }).skipReason, "REPRICING_WINDOW_EXPIRED");
  assert.equal(evaluateRebaseArb({ ...wsteth, vaultPaused: true }).skipReason, "VAULT_OR_BUFFER_PAUSED");
  assert.equal(evaluateRebaseArb({ ...wsteth, vaultInstantCapacityUsdMicro: 0n }).skipReason, "ZERO_VAULT_CAPACITY");
  assert.equal(evaluateRebaseArb({ ...wsteth, maxFlashLoanUsdMicro: 0n }).skipReason, "ZERO_FLASH_LOAN_CAPACITY");
  assert.equal(evaluateRebaseArb({ ...wsteth, newRateWad: wsteth.prevRateWad - 1_000_000_000_000_000n }).skipReason, "NEGATIVE_REBASE_RATE_ANOMALY");
  assert.equal(evaluateRebaseArb({ ...wsteth, newRateWad: 0n }).skipReason, "INVALID_NEW_RATE");
  assert.equal(evaluateRebaseArb({ ...wsteth, poolSqrtPriceX96: null, poolRateWad: 0n }).skipReason, "INVALID_POOL_RATE");
  assert.equal(evaluateRebaseArb({ ...wsteth, timestampMs: BigInt(FIXED_NOW_MS) - 120_000n }).skipReason, "STALE_TELEMETRY");
  assert.equal(evaluateRebaseArb({ ...wsteth, timestampMs: BigInt(FIXED_NOW_MS) + 10_000n }).skipReason, "FUTURE_TELEMETRY");

  const flat = evaluateRebaseArb({
    ...wsteth,
    newRateWad: wsteth.prevRateWad,
    poolSqrtPriceX96: null,
    poolRateWad: wsteth.prevRateWad,
  });
  assert.equal(flat.direction, DIR_NO_DISLOCATION);
  assert.equal(flat.skipReason, "NO_RATE_DISLOCATION");

  // 1-wei sqrtPriceX96 quantization dust with no actual jump fails closed inside fee band
  const dust = evaluateRebaseArb({ ...wsteth, newRateWad: wsteth.prevRateWad });
  assert.equal(dust.executable, false);
  assert.equal(dust.skipReason, "INSIDE_NO_ARB_FEE_BAND");
});

// ---------------------------------------------------------------------------------------------------------------
// 4. Pendle SY <-> PT + YT Flash-Mint / Redeem & Maturity Convergence tests
// ---------------------------------------------------------------------------------------------------------------
test("Pendle parity scanner captures both PT+YT < 1 SY (flash buy+redeem) and PT+YT > 1 SY (flash mint+sell)", () => {
  const { parity } = samplePendleInputs(FIXED_NOW_MS);
  const [buyRedeem, mintSell, aligned] = parity;

  // PT + YT = 0.9930 < 1.0 SY -> FLASH_BUY_PT_YT_AND_REDEEM
  const rBuy = evaluatePendleParityArb(buyRedeem);
  assert.equal(rBuy.action, PENDLE_EXECUTE);
  assert.equal(rBuy.executable, true);
  assert.equal(rBuy.direction, PARITY_DIR_BUY_REDEEM);
  assert.equal(rBuy.sumPtYtWad, 993_000_000_000_000_000n);
  assert.equal(rBuy.parityDeviationBp, -70n);
  assert.equal(rBuy.zeroDirectionalRisk, true);
  assert.equal(rBuy.grossProfitUsdMicro - rBuy.totalCostUsdMicro, rBuy.netProfitUsdMicro);
  assert.ok(rBuy.optimalFlashLoanUsdMicro > 8_000n * USD_MICRO && rBuy.optimalFlashLoanUsdMicro < 9_000n * USD_MICRO);
  assert.ok(rBuy.netProfitUsdMicro > 15n * USD_MICRO && rBuy.netProfitUsdMicro < 25n * USD_MICRO);

  // PT + YT = 1.0085 > 1.0 SY -> FLASH_MINT_AND_SELL_PT_YT
  const rMint = evaluatePendleParityArb(mintSell);
  assert.equal(rMint.action, PENDLE_EXECUTE);
  assert.equal(rMint.executable, true);
  assert.equal(rMint.direction, PARITY_DIR_MINT_SELL);
  assert.equal(rMint.sumPtYtWad, 1_008_500_000_000_000_000n);
  assert.equal(rMint.parityDeviationBp, 85n);
  assert.equal(rMint.grossProfitUsdMicro - rMint.totalCostUsdMicro, rMint.netProfitUsdMicro);
  assert.ok(rMint.netProfitUsdMicro > 35n * USD_MICRO && rMint.netProfitUsdMicro < 55n * USD_MICRO);

  // PT + YT === 1.0 SY -> skipped cleanly
  const rAligned = evaluatePendleParityArb(aligned);
  assert.equal(rAligned.action, PENDLE_SKIP);
  assert.equal(rAligned.executable, false);
  assert.equal(rAligned.direction, PARITY_DIR_ALIGNED);
  assert.equal(rAligned.skipReason, "PARITY_ALIGNED");

  // Tiny 10 bp deviation inside 20 bp total fee band -> skipped
  const rInsideBand = evaluatePendleParityArb({
    ...buyRedeem,
    ptPriceInSyWad: 939_000_000_000_000_000n,
    ytPriceInSyWad: 60_000_000_000_000_000n, // sum = 0.9990 (-10 bp < 20 bp fees)
  });
  assert.equal(rInsideBand.executable, false);
  assert.equal(rInsideBand.skipReason, "INSIDE_PARITY_FEE_BAND");

  // Fail-closed parity checks: matured, paused, zero/negative, stale/future
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, maturityS: FIXED_NOW_S }).skipReason, "MARKET_MATURED");
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, marketPaused: true }).skipReason, "MARKET_PAUSED");
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, ptPriceInSyWad: 0n }).skipReason, "INVALID_PT_PRICE");
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, ytPriceInSyWad: -1n }).skipReason, "INVALID_YT_PRICE");
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, timestampMs: BigInt(FIXED_NOW_MS) - 90_000n }).skipReason, "STALE_TELEMETRY");
  assert.equal(evaluatePendleParityArb({ ...buyRedeem, timestampMs: BigInt(FIXED_NOW_MS) + 2_000n }).skipReason, "FUTURE_TELEMETRY");
});

test("Pendle maturity convergence scanner evaluates matured atomic 1:1 SY redeem and near-maturity pull-to-par", () => {
  const { maturity } = samplePendleInputs(FIXED_NOW_MS);
  const [matured] = maturity;

  // Post-maturity discounted PT -> atomic 0-capital 1:1 SY redemption
  const rMat = evaluatePtMaturityConvergence(matured);
  assert.equal(rMat.action, PENDLE_EXECUTE);
  assert.equal(rMat.executable, true);
  assert.equal(rMat.convergenceMode, MATURITY_MODE_ATOMIC_REDEEM);
  assert.equal(rMat.zeroCapitalRequired, true);
  assert.equal(rMat.fairPtInSyWad, WAD);
  assert.equal(rMat.carryCostUsdMicro, 0n);
  assert.equal(rMat.grossProfitUsdMicro - rMat.totalCostUsdMicro, rMat.netProfitUsdMicro);
  assert.ok(rMat.optimalNotionalUsdMicro > 19_000n * USD_MICRO && rMat.optimalNotionalUsdMicro < 21_000n * USD_MICRO);
  assert.ok(rMat.netProfitUsdMicro > 25n * USD_MICRO && rMat.netProfitUsdMicro < 40n * USD_MICRO);

  // Near-maturity pull-to-par mispricing (5 days left, PT at 0.9920 SY vs ~0.9993 fair at 5% APY)
  const rNear = evaluatePtMaturityConvergence({
    ...matured,
    opportunityId: "pendle-near-maturity-pull",
    ptPriceInSyWad: 992_000_000_000_000_000n,
    maturityS: FIXED_NOW_S + 5n * 86_400n,
    benchmarkApyBps: 500n,
    borrowCostApyBps: 500n,
  });
  assert.equal(rNear.executable, true);
  assert.equal(rNear.convergenceMode, MATURITY_MODE_PULL_TO_PAR);
  assert.ok(rNear.mispricingVsFairBp >= 70n);
  assert.ok(rNear.impliedAnnualizedYieldBp > 5_000n);
  assert.equal(rNear.grossProfitUsdMicro - rNear.totalCostUsdMicro, rNear.netProfitUsdMicro);

  // Beyond maturity horizon (45 days > 14 days default) -> skipped
  const rFar = evaluatePtMaturityConvergence({
    ...matured,
    ptPriceInSyWad: 980_000_000_000_000_000n,
    maturityS: FIXED_NOW_S + 45n * 86_400n,
  });
  assert.equal(rFar.executable, false);
  assert.equal(rFar.skipReason, "BEYOND_MATURITY_HORIZON");

  // PT at or above fair value -> skipped
  const rExpensive = evaluatePtMaturityConvergence({
    ...matured,
    ptPriceInSyWad: 999_800_000_000_000_000n,
    maturityS: FIXED_NOW_S + 5n * 86_400n,
    benchmarkApyBps: 500n,
  });
  assert.equal(rExpensive.executable, false);
  assert.equal(rExpensive.skipReason, "PT_AT_OR_ABOVE_FAIR_VALUE");
});

// ---------------------------------------------------------------------------------------------------------------
// 5. Mock-RPC Multicall3 live read-only integration + Unified Runner & Coalescing tests
// ---------------------------------------------------------------------------------------------------------------
test("live read-only scanners execute Multicall3 aggregate3 over mock RPC and track cross-cycle rebase jumps", async () => {
  const dir = makeTmpDir();
  try {
    const feedAddr = "0x1111111111111111111111111111111111111111";
    const vaultAddr = "0x2222222222222222222222222222222222222222";
    const poolAddr = "0x3333333333333333333333333333333333333333";
    const marketAddr = "0x4444444444444444444444444444444444444444";
    const pendleOracleAddr = "0x5555555555555555555555555555555555555555";

    const feedsFile = path.join(dir, "feeds.json");
    const vaultsFile = path.join(dir, "vaults.json");
    const marketsFile = path.join(dir, "markets.json");

    fs.writeFileSync(
      feedsFile,
      JSON.stringify([
        {
          opportunityId: "live-eth-feed",
          asset: "ETH",
          oracleKind: "chainlink",
          feedAddress: feedAddr,
          deviationThresholdBp: 50,
          heartbeatS: 3600,
          preStageLeadS: 30,
          pmmOpportunity: { venue: "mock_pmm", maxFillUsd: "100000", gasCostUsd: "2" },
        },
      ]),
    );
    fs.writeFileSync(
      vaultsFile,
      JSON.stringify([
        {
          opportunityId: "live-wsteth",
          vaultProtocol: "lido_wsteth",
          vaultSymbol: "wstETH",
          assetSymbol: "WETH",
          vaultAddress: vaultAddr,
          rateMethod: "convertToAssets",
          poolAddress: poolAddr,
          poolKind: "v3_slot0",
          dexPoolLiquidityUsd: "50000000",
          vaultInstantCapacityUsd: "1000000",
          maxFlashLoanUsd: "1500000",
          gasCostUsd: "5",
          dexSwapFeeBps: 1,
        },
      ]),
    );
    fs.writeFileSync(
      marketsFile,
      JSON.stringify([
        {
          opportunityId: "live-pendle-weeth",
          marketSymbol: "PT-YT-weETH",
          sySymbol: "SY-weETH",
          marketAddress: marketAddr,
          oracleAddress: pendleOracleAddr,
          twapDurationS: 1,
          ytPriceInSy: "0.068",
          syPriceUsd: "3300",
          ptAmmLiquidityUsd: "25000000",
          ytAmmLiquidityUsd: "5000000",
          maxFlashLoanUsd: "500000",
          gasCostUsd: "5",
        },
      ]),
    );

    let blockNum = 100n;
    let vaultRate = 1_184_000_000_000_000_000n;
    const poolSp = sqrtPriceX96FromRateWad(1_184_000_000_000_000_000n);

    const mockRpc = {
      async call(method, params) {
        assertReadOnlyMethod(method);
        if (method === "eth_getBlockByNumber") {
          return { number: `0x${blockNum.toString(16)}`, timestamp: `0x${FIXED_NOW_S.toString(16)}`, baseFeePerGas: "0x3b9aca00" };
        }
        if (method === "eth_call") {
          const [{ to, data }] = params;
          assert.equal(to.toLowerCase(), MULTICALL3_ADDRESS);
          const [calls] = abiDecode(FN_AGGREGATE3.inTypes, `0x${data.slice(10)}`);
          const results = calls.map(([target, _allowFail, callData]) => {
            const sel = callData.slice(0, 10);
            if (target === feedAddr && sel === FN_LATEST_ROUND_DATA.selector) {
              return [true, abiEncode(FN_LATEST_ROUND_DATA.outTypes, [55n, 320_000_000_000n, FIXED_NOW_S - 100n, FIXED_NOW_S - 100n, 55n])];
            }
            if (target === feedAddr && sel === FN_DECIMALS.selector) {
              return [true, abiEncode(FN_DECIMALS.outTypes, [8n])];
            }
            if (target === vaultAddr && sel === FN_CONVERT_TO_ASSETS.selector) {
              return [true, abiEncode(FN_CONVERT_TO_ASSETS.outTypes, [vaultRate])];
            }
            if (target === poolAddr && sel === FN_SLOT0.selector) {
              return [true, abiEncode(FN_SLOT0.outTypes, [poolSp, 0n, 0n, 1n, 1n, 0n, true])];
            }
            if (target === marketAddr && sel === FN_PENDLE_EXPIRY.selector) {
              return [true, abiEncode(FN_PENDLE_EXPIRY.outTypes, [FIXED_NOW_S + 30n * 86_400n])];
            }
            if (target === pendleOracleAddr && sel === FN_PENDLE_GET_PT_TO_SY_RATE.selector) {
              return [true, abiEncode(FN_PENDLE_GET_PT_TO_SY_RATE.outTypes, [941_000_000_000_000_000n])]; // 0.941 + 0.068 = 1.009 (+90 bp!)
            }
            return [false, "0x"];
          });
          return abiEncode(FN_AGGREGATE3.outTypes, [results]);
        }
        throw new Error(`unexpected method ${method}`);
      },
    };

    // 1. Oracle-lag live scan with mock Hyperliquid allMids showing ETH at $3,175 (-78 bp)
    const mockFetch = async () => ({
      ok: true,
      text: async () => JSON.stringify({ ETH: "3175.00" }),
    });
    const olScan = await scanOracleLag({
      cfg: {
        enabled: true,
        chainName: "ethereum",
        feedsFile,
        refQuotesFile: "",
        hlInfoUrl: "https://api.example.invalid/info",
        minNetProfitUsdMicro: 5n * USD_MICRO,
        maxRefAgeMs: 15_000n,
        maxStaleGraceS: 60n,
      },
      rpc: mockRpc,
      fetchImpl: mockFetch,
      nowMs: FIXED_NOW_MS,
    });
    assert.equal(olScan.status, "OK");
    assert.equal(olScan.plans.length, 1);
    assert.equal(olScan.plans[0].triggerReason, TRIGGER_DEVIATION);

    // 2. Rebase arb live scan across 2 blocks: cycle 1 baseline -> cycle 2 +20 bp jump detected!
    const rateHistory = new Map();
    const rebaseCfg = {
      enabled: true,
      chainName: "ethereum",
      vaultsFile,
      minNetProfitUsdMicro: 2n * USD_MICRO,
      minNetMarginBps: 1n,
      maxTelemetryAgeMs: 30_000n,
      maxRepricingWindowBlocks: 5n,
      minRebaseJumpBp: 5n,
    };
    const rb1 = await scanRebaseArb({ cfg: rebaseCfg, rpc: mockRpc, nowMs: FIXED_NOW_MS, rateHistory });
    assert.equal(rb1.status, "OK");
    assert.equal(rb1.plans.length, 0);

    blockNum = 101n;
    vaultRate = 1_186_368_000_000_000_000n; // +20 bp jump while DEX pool lags!
    const rb2 = await scanRebaseArb({ cfg: rebaseCfg, rpc: mockRpc, nowMs: FIXED_NOW_MS + 12_000, rateHistory });
    assert.equal(rb2.status, "OK");
    assert.equal(rb2.plans.length, 1);
    assert.equal(rb2.plans[0].deltaRateBp, 20n);
    assert.equal(rb2.plans[0].direction, DIR_BUY_DEX_REDEEM_VAULT);

    // 3. Pendle live scan: 0.941 + 0.068 = 1.009 SY (+90 bp -> FLASH_MINT_AND_SELL_PT_YT)
    const pdScan = await scanPendleArb({
      cfg: {
        enabled: true,
        chainName: "ethereum",
        marketsFile,
        minNetProfitUsdMicro: 3n * USD_MICRO,
        minNetMarginBps: 2n,
        maxTelemetryAgeMs: 30_000n,
        maxMaturityHorizonS: 14n * 86_400n,
      },
      rpc: mockRpc,
      nowMs: FIXED_NOW_MS,
    });
    assert.equal(pdScan.status, "OK");
    assert.equal(pdScan.plans.length, 1);
    assert.equal(pdScan.plans[0].direction, PARITY_DIR_MINT_SELL);

    // Sanity check fake bytes32 helper never uses raw hex64 literal
    assert.equal(makeFakeBytes32("ab").length, 66);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("unified runner --once --offline-sample writes atomic keeper_status.json, events.jsonl, and honors HALT", async () => {
  const dir = makeTmpDir();
  try {
    let out = "";
    const code = await main(["--once", "--offline-sample", "--state-dir", dir], {
      env: { ORACLE_REBASE_LIVE_ARMED: "0" },
      loadDotenv: false,
      now: () => FIXED_NOW_MS,
      stdout: { write: (s) => { out += s; } },
    });
    assert.equal(code, 0);
    assert.match(out, /ORACLE_REBASE_LIVE_ARMED=0/);

    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.schema, SCHEMA_VERSION);
    assert.equal(status.armed, false);
    assert.equal(status.dryRun, true);
    assert.equal(status.broadcastCapable, false);
    assert.equal(status.halted, false);
    assert.equal(status.scanners.oracle_lag.status, "OK");
    assert.equal(status.scanners.rebase_arb.status, "OK");
    assert.equal(status.scanners.pendle_arb.status, "OK");
    assert.ok(status.alerts >= 7, `expected >= 7 sample alerts across 3 scanners, got ${status.alerts}`);

    const eventLines = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").trim().split("\n");
    assert.equal(eventLines.length, status.alerts);

    // Create HALT file -> runner exits 3 and runs zero scanners
    writeHalt(dir, "operator maintenance");
    const haltCode = await main(["--once", "--offline-sample", "--state-dir", dir], {
      env: { ORACLE_REBASE_LIVE_ARMED: "0" },
      loadDotenv: false,
      now: () => FIXED_NOW_MS + 1000,
      stdout: { write: () => {} },
    });
    assert.equal(haltCode, 3);
    const haltedStatus = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(haltedStatus.halted, true);
    assert.deepEqual(haltedStatus.scanners, {});

    // Event log rotation check
    const rotFile = path.join(dir, "rot_events.jsonl");
    for (let i = 0; i < 6; i++) {
      appendEvent(rotFile, { i, msg: "x".repeat(60) }, { maxBytes: 150, keep: 2 });
    }
    assert.equal(fs.existsSync(`${rotFile}.1`), true);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("parseArgs validates CLI flags and createCoalescedRunner coalesces overlapping triggers", async () => {
  assert.deepEqual(parseArgs(["--once", "--poll-ms", "1500", "--offline-sample"]), {
    once: true,
    pollMs: 1500,
    offlineSample: true,
    stateDir: null,
    help: false,
  });
  assert.throws(() => parseArgs(["--poll-ms", "10"]), (e) => e instanceof SafetyError);
  assert.throws(() => parseArgs(["--unknown-flag"]), (e) => e instanceof SafetyError && e.code === "USAGE");

  let runs = 0;
  let active = 0;
  let maxConcurrent = 0;
  const runner = createCoalescedRunner(async () => {
    runs++;
    active++;
    if (active > maxConcurrent) maxConcurrent = active;
    await new Promise((r) => setTimeout(r, 20));
    active--;
  });

  const p1 = runner.trigger();
  runner.trigger();
  runner.trigger();
  runner.trigger();
  await p1;

  assert.equal(maxConcurrent, 1, "cycles must never overlap");
  assert.equal(runs, 2, "burst triggers during an active cycle must coalesce to exactly one follow-up run");
});
