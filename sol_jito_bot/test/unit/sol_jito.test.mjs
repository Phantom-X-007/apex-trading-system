import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  LAMPORTS_PER_SOL,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  READ_ONLY_SOL_RPC_METHODS,
  ReadOnlyRpcError,
  SOL_BASE_SIGNATURE_FEE_LAMPORTS,
  SOL_MAX_TX_COMPUTE_UNITS,
  assertProtocolAllowed,
  assertReadOnlyRpcMethod,
  checkSlotFreshness,
  createSolanaReadOnlyRpcClient,
  createSolanaSafetyBreaker,
  enforceDisarmedMode,
  errText,
  isBlockedProtocol,
  mulDivDown,
  mulDivUp,
  redactUrl,
  toStrictBigInt,
} from "../../sol_rpc_safety.mjs";
import {
  JITO_MAINNET_TIP_ACCOUNTS,
  URGENCY_TIERS,
  calibrateJitoBundleBid,
  computePriorityFeeLamports,
  computeSolanaTxFeeLamports,
  verifyBundleEv,
} from "../../jito_tip_engine.mjs";
import {
  KAMINO_FRACTION_ONE,
  KAMINO_MAIN_MARKET,
  KAMINO_U64_MAX,
  SAMPLE_LENDING_OBLIGATIONS,
  VERIFIED_LENDING_PROTOCOLS,
  evaluateLendingLiquidation,
  kaminoFlashFeeSfFromBp,
  scanLendingLiquidations,
} from "../../lending_liq_scanner.mjs";
import {
  ARB_DIRECTIONS,
  SAMPLE_LST_CLMM_OPPORTUNITIES,
  SUPPORTED_LSTS,
  VERIFIED_CLMM_VENUES,
  evaluateLstClmmArb,
  scanLstClmmOpportunities,
} from "../../lst_clmm_scanner.mjs";
import {
  SCHEMA,
  loadRunnerConfig,
  parseCliArgs,
  runScanOnce,
} from "../../sol_jito_runner.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const RUNNER_PATH = path.resolve(__dirname, "..", "..", "sol_jito_runner.mjs");

function makeTempDir(prefix = "sol-jito-test-") {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

// =============================================================================
// 1. Disarmed Enforcement (SOL_JITO_LIVE_ARMED=0) & Constants
// =============================================================================

test("SOL_JITO_LIVE_ARMED=0 enforcement fails closed on any non-zero value", () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);

  const disarmedDefault = enforceDisarmedMode({});
  assert.equal(disarmedDefault.armed, false);
  assert.equal(disarmedDefault.value, "0");

  const disarmedExplicit = enforceDisarmedMode({ SOL_JITO_LIVE_ARMED: "0" });
  assert.equal(disarmedExplicit.armed, false);
  assert.equal(disarmedExplicit.mode, "DISARMED_DRY_RUN_ONLY");

  for (const bad of ["1", "true", "TRUE", "yes", "", "0 ", " 0", "false"]) {
    assert.throws(
      () => enforceDisarmedMode({ SOL_JITO_LIVE_ARMED: bad }),
      LiveArmViolationError,
      `Expected LiveArmViolationError for SOL_JITO_LIVE_ARMED=${JSON.stringify(bad)}`,
    );
  }

  assert.throws(
    () => enforceDisarmedMode({}, { requireExplicitZero: true }),
    LiveArmViolationError,
  );
  assert.throws(() => enforceDisarmedMode(null), LiveArmViolationError);
});

test("CLI armed (SOL_JITO_LIVE_ARMED=1) fails closed with exit 2 before network I/O or file writes: offline --sample, or no live config", () => {
  // Wave 58 PR-B9: "1" arms the live path instead of the old unconditional exit-2 stub. The offline sample is refused
  // outright, and an armed run without key / https RPC / Block Engine stops at the preflight, still before any I/O.
  const dir = makeTempDir();
  try {
    const env = { ...process.env, SOL_JITO_LIVE_ARMED: "1" };
    for (const name of ["APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE", "SOL_RPC_PRIMARY_URL", "SOL_RPC_FALLBACK_URL", "SOL_RPC_URLS", "JITO_BLOCK_ENGINE_URL", "SOL_JITO_BLOCK_ENGINE_URLS", "SOL_JITO_BLOCK_ENGINE_REGIONS"]) {
      delete env[name];
    }
    const sample = spawnSync(process.execPath, [RUNNER_PATH, "--sample", "--state-dir", dir], { env, encoding: "utf8" });
    assert.equal(sample.status, 2);
    assert.match(sample.stderr, /SOL_JITO_LIVE_ARMED=1 refuses the offline --sample/);
    const once = spawnSync(process.execPath, [RUNNER_PATH, "--once", "--state-dir", dir], { env, encoding: "utf8" });
    assert.equal(once.status, 2);
    assert.match(once.stderr, /ARMED PREFLIGHT REFUSED \(SOL_JITO_LIVE_ARMED=1\): SOL_RPC_URL_REQUIRED/);
    const ambiguous = spawnSync(process.execPath, [RUNNER_PATH, "--sample", "--state-dir", dir], { env: { ...env, SOL_JITO_LIVE_ARMED: "true" }, encoding: "utf8" });
    assert.equal(ambiguous.status, 2);
    assert.match(ambiguous.stderr, /SOL_JITO_LIVE_ARMED must be "0"/);
    assert.equal(fs.existsSync(path.join(dir, "keeper_status.json")), false);
    assert.equal(fs.existsSync(path.join(dir, "events.jsonl")), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 2. Strict Read-Only Solana JSON-RPC Allowlist, Failover & URL Redaction
// =============================================================================

test("Read-only Solana JSON-RPC allowlist permits exact 9 methods and blocks broadcast methods BEFORE fetch()", async () => {
  const expectedAllowed = [
    "getSlot",
    "getBlockHeight",
    "getLatestBlockhash",
    "getAccountInfo",
    "getMultipleAccounts",
    "getRecentPrioritizationFees",
    "getGenesisHash",
    "simulateTransaction",
    "isBlockhashValid", // W69 head quorum: confirm a lower-slot blockhash on a provider ahead of it (pure read)
  ];
  assert.equal(READ_ONLY_SOL_RPC_METHODS.size, 9);
  assert.deepEqual([...READ_ONLY_SOL_RPC_METHODS].sort(), [...expectedAllowed].sort());
  for (const m of expectedAllowed) {
    assert.equal(assertReadOnlyRpcMethod(m), m);
  }

  const forbidden = [
    "sendTransaction",
    "sendBundle",
    "sendRawTransaction",
    "requestAirdrop",
    "simulateBundle",
    "",
    null,
    123,
  ];
  for (const m of forbidden) {
    assert.throws(() => assertReadOnlyRpcMethod(m), ReadOnlyRpcError);
  }

  let fetchCalls = 0;
  const mockFetch = async () => {
    fetchCalls += 1;
    return {
      ok: true,
      async json() {
        return { jsonrpc: "2.0", id: 1, result: 310000100 };
      },
    };
  };

  const client = createSolanaReadOnlyRpcClient({
    rpcUrls: ["https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_KEY_12345"],
    fetchImpl: mockFetch,
    env: { SOL_JITO_LIVE_ARMED: "0" },
  });

  await assert.rejects(() => client.call("sendTransaction", ["AA=="]), ReadOnlyRpcError);
  await assert.rejects(() => client.call("sendBundle", [["AA=="]]), ReadOnlyRpcError);
  await assert.rejects(() => client.sendTransaction("AA=="), ReadOnlyRpcError);
  await assert.rejects(() => client.sendBundle(["AA=="]), ReadOnlyRpcError);
  assert.equal(fetchCalls, 0, "Forbidden RPC methods must throw BEFORE calling fetch()");

  const slot = await client.getSlot();
  assert.equal(slot, 310000100n);
  assert.equal(fetchCalls, 1);
  assert.equal(client.redactedUrls[0], "https://mainnet.helius-rpc.com/***");
  assert.doesNotMatch(client.redactedUrls[0], /PLACEHOLDER_KEY/);
});

test("getGenesisHash is a read-only allowlisted call while every signing, broadcast and mutating method stays blocked", async () => {
  const MAINNET_GENESIS = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d";
  assert.equal(READ_ONLY_SOL_RPC_METHODS.has("getGenesisHash"), true);
  assert.equal(assertReadOnlyRpcMethod("getGenesisHash"), "getGenesisHash");

  // The allowlist is exact-match: near-misses of the new method are still refused.
  for (const near of [
    "getgenesishash",
    "GetGenesisHash",
    "getGenesisHash ",
    " getGenesisHash",
    "getGenesisHash\n",
    "getGenesisHash2",
    "setGenesisHash",
    "getGenesis",
  ]) {
    assert.throws(() => assertReadOnlyRpcMethod(near), ReadOnlyRpcError, `near-miss ${JSON.stringify(near)} must be blocked`);
  }

  // Every signing, broadcast, airdrop or otherwise state-changing method is blocked before any network I/O.
  const mutating = [
    "sendTransaction",
    "sendRawTransaction",
    "sendBundle",
    "simulateBundle",
    "requestAirdrop",
    "signTransaction",
    "signAllTransactions",
    "signMessage",
    "signAndSendTransaction",
    "addSignature",
    "setAuthority",
    "createAccount",
    "transfer",
    "minimumLedgerSlot",
    "__proto__",
    "constructor",
    "toString",
  ];
  let fetchCalls = 0;
  const bodies = [];
  const client = createSolanaReadOnlyRpcClient({
    rpcUrls: ["https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_KEY_GENESIS"],
    fetchImpl: async (_url, init) => {
      fetchCalls += 1;
      const body = JSON.parse(init.body);
      bodies.push(body);
      return {
        ok: true,
        async json() {
          return { jsonrpc: "2.0", id: body.id, result: MAINNET_GENESIS };
        },
      };
    },
    env: { SOL_JITO_LIVE_ARMED: "0" },
  });
  for (const m of mutating) {
    assert.throws(() => assertReadOnlyRpcMethod(m), ReadOnlyRpcError, `${m} must be blocked`);
    await assert.rejects(() => client.call(m, []), ReadOnlyRpcError, `${m} must reject on the client`);
  }
  assert.equal(fetchCalls, 0, "blocked methods must never reach fetch()");

  // getGenesisHash goes out exactly once, as a parameterless JSON-RPC read, and the mainnet hash comes back.
  const genesis = await client.call("getGenesisHash");
  assert.equal(genesis, MAINNET_GENESIS);
  assert.equal(fetchCalls, 1);
  assert.equal(bodies[0].method, "getGenesisHash");
  assert.deepEqual(bodies[0].params, []);

  // The disarm guard still wins over the new method: an armed environment throws before any fetch.
  const armedClientEnv = { SOL_JITO_LIVE_ARMED: "0" };
  const guarded = createSolanaReadOnlyRpcClient({
    rpcUrls: ["https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_KEY_GENESIS"],
    fetchImpl: async () => {
      fetchCalls += 1;
      return { ok: true, async json() { return { jsonrpc: "2.0", id: 1, result: MAINNET_GENESIS }; } };
    },
    env: armedClientEnv,
  });
  armedClientEnv.SOL_JITO_LIVE_ARMED = "1";
  await assert.rejects(() => guarded.call("getGenesisHash"), LiveArmViolationError);
  assert.equal(fetchCalls, 1, "an armed environment must not reach fetch() even for the new read");
});

test("Solana read-only RPC client fails over cleanly and scrubs URL secrets in errors", async () => {
  const seenHosts = [];
  const mockFetch = async (url, init) => {
    seenHosts.push(new URL(url).hostname);
    const body = JSON.parse(init.body);
    if (url.includes("primary-rpc.invalid")) {
      throw new Error(`connect ECONNREFUSED ${url}`);
    }
    const results = {
      getSlot: 310000200,
      getBlockHeight: 289500100,
      getLatestBlockhash: {
        context: { slot: 310000200 },
        value: { blockhash: "MockHash111111111111111111111111111111111111", lastValidBlockHeight: 289500250 },
      },
      getRecentPrioritizationFees: [
        { slot: 310000198, prioritizationFee: 10000 },
        { slot: 310000199, prioritizationFee: 20000 },
        { slot: 310000200, prioritizationFee: 40000 },
      ],
    };
    return {
      ok: true,
      async json() {
        return { jsonrpc: "2.0", id: body.id, result: results[body.method] };
      },
    };
  };

  const client = createSolanaReadOnlyRpcClient({
    rpcUrls: [
      "https://primary-rpc.invalid/?api-key=PLACEHOLDER_PRIMARY_SECRET",
      "https://fallback-rpc.invalid/PLACEHOLDER_PATH_TOKEN",
      "https://fallback-b-rpc.invalid/PLACEHOLDER_PATH_TOKEN_2",
    ],
    fetchImpl: mockFetch,
    env: { SOL_JITO_LIVE_ARMED: "0" },
  });

  const head = await client.fetchChainHead();
  assert.equal(head.slot, 310000200n);
  assert.equal(head.blockHeight, 289500100n);
  assert.equal(head.p50MicroLamportsPerCu, 20000n);
  assert.equal(head.p75MicroLamportsPerCu, 20000n);
  assert.ok(seenHosts.includes("fallback-rpc.invalid"));

  // All-fail error must redact both primary and fallback secrets
  const allFailClient = createSolanaReadOnlyRpcClient({
    rpcUrls: ["https://primary-rpc.invalid/?api-key=PLACEHOLDER_NEVER_LEAK_999"],
    fetchImpl: async (url) => {
      throw new Error(`timeout hitting ${url} with x-jito-auth=PLACEHOLDER_JITO_SECRET`);
    },
    env: { SOL_JITO_LIVE_ARMED: "0" },
  });
  await assert.rejects(
    () => allFailClient.getSlot(),
    (err) => {
      assert.doesNotMatch(err.message, /PLACEHOLDER_NEVER_LEAK_999/);
      assert.doesNotMatch(err.message, /PLACEHOLDER_JITO_SECRET/);
      assert.match(err.message, /https:\/\/primary-rpc\.invalid\/\*\*\*/);
      return true;
    },
  );
});

test("redactUrl() and errText() scrub URLs, query keys, userinfo, Bearer headers, and keypairs", () => {
  const helius = "https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_SECRET_ABC123";
  assert.equal(redactUrl(helius), "https://mainnet.helius-rpc.com/***");

  const triton = "https://user:PLACEHOLDER_PASS@pool.rpcpool.com/PLACEHOLDER_TOKEN_XYZ";
  const redactedTriton = redactUrl(triton);
  assert.equal(redactedTriton, "https://pool.rpcpool.com/***");
  assert.doesNotMatch(redactedTriton, /PLACEHOLDER_PASS|PLACEHOLDER_TOKEN_XYZ/);

  const bearerMsg = "Auth failed: " + "Bearer " + "PLACEHOLDER_BEARER_TOKEN_123456";
  assert.equal(redactUrl(bearerMsg), "Auth failed: Bearer ***");

  const kvMsg = "x-jito-auth=PLACEHOLDER_UUID_999 private_key=PLACEHOLDER_KEY_888";
  const scrubbedKv = redactUrl(kvMsg);
  assert.doesNotMatch(scrubbedKv, /PLACEHOLDER_UUID_999|PLACEHOLDER_KEY_888/);

  // 64-byte Solana JSON keypair array scrub
  const fakeKeypair = `[${Array.from({ length: 64 }, (_, i) => (i + 1) % 255).join(",")}]`;
  assert.equal(redactUrl(`leaked ${fakeKeypair}`), "leaked [***KEYPAIR_REDACTED***]");

  // errText redacts BEFORE slicing so truncated URLs never leak secret tails
  const err = new Error(`RPC error at ${helius}`);
  const short = errText(err, 45);
  assert.doesNotMatch(short, /PLACEHOLDER_SECRET/);
});

// =============================================================================
// 3. HALT Kill-Switch & Atomic Persisted Rolling-Failure Breaker
// =============================================================================

test("HALT file and atomic persisted rolling-failure breaker fail closed", () => {
  const dir = makeTempDir();
  try {
    const statePath = path.join(dir, "breaker_state.json");
    const haltPath = path.join(dir, "HALT");
    let now = 1_700_000_000_000;

    const breaker = createSolanaSafetyBreaker({
      statePath,
      haltPath,
      windowS: 600,
      maxRollingFailures: 5,
      maxConsecutiveFailures: 2,
      nowFn: () => now,
    });

    assert.equal(breaker.check().ok, true);

    // HALT file immediately fails closed
    fs.writeFileSync(haltPath, "manual halt\n", "utf8");
    const halted = breaker.check();
    assert.equal(halted.ok, false);
    assert.equal(halted.reason, "HALT_FILE_PRESENT");
    fs.unlinkSync(haltPath);
    assert.equal(breaker.check().ok, true);

    // Consecutive failures persist across fresh breaker instances
    breaker.recordFailure({ kind: "RPC_TIMEOUT", detail: "https://rpc.example/?api-key=PLACEHOLDER_X" });
    assert.equal(breaker.check().ok, true);
    breaker.recordFailure({ kind: "RPC_TIMEOUT", detail: "second timeout" });

    const reloaded = createSolanaSafetyBreaker({
      statePath,
      haltPath,
      windowS: 600,
      maxRollingFailures: 5,
      maxConsecutiveFailures: 2,
      nowFn: () => now,
    });
    const tripped = reloaded.check();
    assert.equal(tripped.ok, false);
    assert.equal(tripped.reason, "MAX_CONSECUTIVE_FAILURES_TRIPPED");
    // Persisted JSON must never retain secret query params
    assert.doesNotMatch(fs.readFileSync(statePath, "utf8"), /PLACEHOLDER_X/);

    // Reset consecutive counter via recordSuccess, then trip non-zero revert burn invariant!
    reloaded.recordSuccess();
    assert.equal(reloaded.check().ok, true);
    const burnStatus = reloaded.recordFailure({
      kind: "UNEXPECTED_REVERT_BURN",
      detail: "violated zero revert burn",
      revertBurnLamports: 1_000n,
    });
    assert.equal(burnStatus.ok, false);
    assert.equal(burnStatus.reason, "NON_ZERO_REVERT_BURN_INVARIANT_BREACH");

    // Corrupt breaker state JSON must fail closed (never silently reset)
    fs.writeFileSync(statePath, "{corrupt json", "utf8");
    const corruptCheck = reloaded.check();
    assert.equal(corruptCheck.ok, false);
    assert.equal(corruptCheck.reason, "BREAKER_STATE_CORRUPT");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 4. Exact BigInt Math, Slot Freshness & Jito Tip-Floor / CU Auction Engine
// =============================================================================

test("Exact BigInt lamport, CU priority fee ceiling, and slot freshness checks", () => {
  assert.equal(SOL_BASE_SIGNATURE_FEE_LAMPORTS, 5_000n);
  assert.equal(SOL_MAX_TX_COMPUTE_UNITS, 1_400_000n);
  assert.equal(LAMPORTS_PER_SOL, 1_000_000_000n);

  // Exact ceiling: 400_000 * 3 / 1_000_000 = 1.2 -> 2 lamports (rounds UP!)
  assert.equal(computePriorityFeeLamports(400_000n, 3n), 2n);
  assert.equal(computePriorityFeeLamports(1_400_000n, 1_000_000n), 1_400_000n);
  assert.equal(computePriorityFeeLamports(400_000n, 0n), 0n);

  // > 1,400,000 CU throws fail-closed
  assert.throws(() => computePriorityFeeLamports(1_400_001n, 1_000n), RangeError);
  assert.throws(() => computePriorityFeeLamports(0n, 1_000n), RangeError);
  assert.throws(() => computePriorityFeeLamports(NaN, 1_000n), RangeError);

  const fee = computeSolanaTxFeeLamports({
    signatureCount: 2n,
    computeUnits: 500_000n,
    microLamportsPerCu: 25_000n,
  });
  assert.equal(fee.ok, true);
  assert.equal(fee.baseSignatureFeeLamports, 10_000n);
  assert.equal(fee.priorityFeeLamports, 12_500n);
  assert.equal(fee.totalTxFeeLamports, 22_500n);

  // Slot freshness checks
  assert.equal(checkSlotFreshness({ dataSlot: 100n, currentSlot: 105n, maxSlotLag: 10n }).ok, true);
  assert.equal(checkSlotFreshness({ dataSlot: 100n, currentSlot: 111n, maxSlotLag: 10n }).reason, "STALE_SLOT");
  assert.equal(checkSlotFreshness({ dataSlot: 120n, currentSlot: 110n, maxSlotLag: 10n }).reason, "FUTURE_SLOT_SKEW");
  assert.equal(checkSlotFreshness({ dataSlot: NaN, currentSlot: 110n }).reason, "INVALID_SLOT_INPUT");

  // Strict BigInt rejection of floats / booleans / NaN
  assert.throws(() => toStrictBigInt(12.34, "x"), RangeError);
  assert.throws(() => toStrictBigInt(true, "x"), TypeError);
  assert.equal(mulDivDown(5n, 3n, 2n), 7n);
  assert.equal(mulDivUp(5n, 3n, 2n), 8n);
});

test("Jito tip-floor auction calibrator enforces CU cap, tip share cap, min profit, and zero revert burn", () => {
  const okPlan = calibrateJitoBundleBid({
    grossProfitLamports: 1_000_000n, // 0.001 SOL
    computeUnits: 400_000n,
    microLamportsPerCu: 25_000n, // priority fee = 10_000; base sig = 5_000 -> total tx fee = 15_000
    tipFloorP50Lamports: 20_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 200_000n,
    urgencyTier: URGENCY_TIERS.COMPETITIVE,
    targetTipShareBp: 5_000n,
    maxTipShareBp: 7_500n,
    minProfitLamports: 50_000n,
    dataSlot: 310_000_100n,
    currentSlot: 310_000_102n,
  });

  assert.equal(okPlan.executable, true);
  assert.equal(okPlan.zeroRevertBurnVerified, false);
  assert.equal(okPlan.revertTipBurnLamports, 0n);
  assert.equal(okPlan.totalTxFeeLamports, 15_000n);
  assert.equal(okPlan.preTipSurplusLamports, 985_000n);
  // 50% target share of 985_000 = 492_500 (>= P75 floor 60_000 and <= 75% cap)
  assert.equal(okPlan.optimalTipLamports, 492_500n);
  assert.equal(okPlan.netProfitLamports, 492_500n);
  assert.ok(JITO_MAINNET_TIP_ACCOUNTS.includes(okPlan.jitoTipAccount));
  assert.equal(verifyBundleEv(okPlan).ok, true);

  // Reject > 1,400,000 CU
  const cuOverflow = calibrateJitoBundleBid({
    grossProfitLamports: 10_000_000n,
    computeUnits: 1_400_001n,
    microLamportsPerCu: 10_000n,
  });
  assert.equal(cuOverflow.executable, false);
  assert.equal(cuOverflow.reason, "CU_LIMIT_EXCEEDED");

  // Reject when required tip floor exceeds maxTipShareBp cap
  const tipShareExceeded = calibrateJitoBundleBid({
    grossProfitLamports: 300_000n,
    computeUnits: 200_000n,
    microLamportsPerCu: 0n, // preTip = 295_000; 75% cap = 221_250 < P95 floor 250_000
    tipFloorP50Lamports: 20_000n,
    tipFloorP75Lamports: 80_000n,
    tipFloorP95Lamports: 250_000n,
    urgencyTier: URGENCY_TIERS.URGENT,
    maxTipShareBp: 7_500n,
    minProfitLamports: 20_000n,
  });
  assert.equal(tipShareExceeded.executable, false);
  assert.equal(tipShareExceeded.reason, "TIP_FLOOR_EXCEEDS_MAX_SHARE_CAP");

  // Reject when tip floor is within share cap but breaches minProfitLamports
  const minProfitBreach = calibrateJitoBundleBid({
    grossProfitLamports: 205_000n,
    computeUnits: 200_000n,
    microLamportsPerCu: 0n, // preTip = 200_000; 75% cap = 150_000 >= P75 120_000, leaving 80_000 < minProfit 100_000
    tipFloorP50Lamports: 20_000n,
    tipFloorP75Lamports: 120_000n,
    tipFloorP95Lamports: 250_000n,
    urgencyTier: URGENCY_TIERS.COMPETITIVE,
    maxTipShareBp: 7_500n,
    minProfitLamports: 100_000n,
  });
  assert.equal(minProfitBreach.executable, false);
  assert.equal(minProfitBreach.reason, "TIP_FLOOR_BREACHES_MIN_PROFIT");

  // Reject negative EV after base + priority fees
  const negEv = calibrateJitoBundleBid({
    grossProfitLamports: 10_000n,
    computeUnits: 400_000n,
    microLamportsPerCu: 50_000n, // priority = 20_000 + base 5_000 = 25_000 > 10_000
  });
  assert.equal(negEv.executable, false);
  assert.equal(negEv.reason, "NEGATIVE_EV_AFTER_TX_FEES");

  // Reject non-monotonic tip floor curve
  const badCurve = calibrateJitoBundleBid({
    grossProfitLamports: 1_000_000n,
    computeUnits: 300_000n,
    tipFloorP50Lamports: 100_000n,
    tipFloorP75Lamports: 50_000n,
    tipFloorP95Lamports: 200_000n,
  });
  assert.equal(badCurve.executable, false);
  assert.equal(badCurve.reason, "INVALID_NUMERIC_INPUT");

  // Reject stale slot in calibrator
  const staleBundle = calibrateJitoBundleBid({
    grossProfitLamports: 1_000_000n,
    computeUnits: 300_000n,
    dataSlot: 100n,
    currentSlot: 125n,
    maxSlotLag: 10n,
  });
  assert.equal(staleBundle.executable, false);
  assert.equal(staleBundle.reason, "STALE_SLOT");
});

// =============================================================================
// 5. Explicit Drift Blocklist & Kamino / MarginFi / Save Lending Liquidations
// =============================================================================

test("Drift protocol is strictly blocked fail-closed across all identifiers and legs", () => {
  for (const blocked of ["drift", "drift_v2", "DRIFT", "drift-v2", "drift_protocol", DRIFT_PROGRAM_ID]) {
    assert.equal(isBlockedProtocol(blocked), true, `Expected blocked for ${blocked}`);
    assert.throws(() => assertProtocolAllowed(blocked, "test"), BlockedProtocolError);
  }
  for (const ok of ["klend", "marginfi", "save", "orca_whirlpool", "sanctum_infinity"]) {
    assert.equal(isBlockedProtocol(ok), false);
    assert.equal(assertProtocolAllowed(ok, "test"), ok);
  }

  // Drift in lending protocol, flashProvider, swapVenue, and programId ALL fail closed
  const baseOb = { ...SAMPLE_LENDING_OBLIGATIONS[0] };
  for (const patch of [
    { protocol: "drift" },
    { protocol: "drift_v2" },
    { programId: DRIFT_PROGRAM_ID },
    { flashProvider: "drift_v2" },
    { swapVenue: "drift_spot" },
  ]) {
    const res = evaluateLendingLiquidation({ ...baseOb, ...patch });
    assert.equal(res.executable, false);
    assert.equal(res.blocked, true);
    assert.equal(res.reason, "BLOCKED_PROTOCOL_DRIFT");
    assert.equal(res.revertTipBurnLamports, 0n);
  }
});

test("Kamino, MarginFi, and Save atomic flash-liquidations compute exact BigInt EV and reject healthy/stale/bad cases", () => {
  assert.deepEqual(Object.keys(VERIFIED_LENDING_PROTOCOLS).sort(), ["klend", "marginfi", "save"]);

  const scan = scanLendingLiquidations(SAMPLE_LENDING_OBLIGATIONS, {
    solPriceUsdMicros: 150_000_000n,
    microLamportsPerCu: 25_000n,
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
  });

  assert.equal(scan.scannedCount, 5);
  assert.equal(scan.executableCount, 3, "Kamino, MarginFi, and Save unhealthy obligations should be executable");
  assert.equal(scan.blockedDriftCount, 1, "Drift fixture must be counted as blocked");
  assert.ok(scan.best !== null);
  assert.equal(scan.best.protocol, "klend");
  assert.ok(scan.best.netProfitLamports > 0n);
  assert.equal(scan.best.atomicV0Plan.txVersion, "v0");
  assert.equal(scan.best.atomicV0Plan.usesAddressLookupTable, true);
  assert.equal(scan.best.atomicV0Plan.revertTipBurnLamports, 0n);

  // Verify healthy obligation rejection
  const healthy = scan.results.find((r) => r.obligationId === "klend-healthy-004");
  assert.equal(healthy.executable, false);
  assert.equal(healthy.reason, "OBLIGATION_HEALTHY");

  // Verify exact boundary: LTV == liqThresholdBp is liquidatable; 1 USD-micro below is healthy
  const atThreshold = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    collateralValueUsdMicros: 100_000_000_000n,
    debtValueUsdMicros: 85_000_000_000n, // exactly 85.00%
    liqThresholdBp: 8_500n,
  });
  assert.equal(atThreshold.executable, true);

  const justHealthy = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    collateralValueUsdMicros: 100_000_000_000n,
    debtValueUsdMicros: 84_999_999_999n, // 1 micro below 85%
    liqThresholdBp: 8_500n,
  });
  assert.equal(justHealthy.executable, false);
  assert.equal(justHealthy.reason, "OBLIGATION_HEALTHY");

  // Reject unverified lending protocol, stale slot, CU overflow, and negative unwind spread
  const unknownProto = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    protocol: "random_unverified_lend",
  });
  assert.equal(unknownProto.reason, "UNVERIFIED_LENDING_PROTOCOL");

  const staleOb = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    dataSlot: 310_000_050n,
    currentSlot: 310_000_102n,
    maxSlotLag: 10n,
  });
  assert.equal(staleOb.reason, "STALE_SLOT");

  const overCuOb = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    computeUnits: 1_500_000n,
  });
  assert.equal(overCuOb.reason, "CU_LIMIT_EXCEEDED");

  const negSpreadOb = evaluateLendingLiquidation({
    ...SAMPLE_LENDING_OBLIGATIONS[0],
    liqBonusBp: 50n, // 0.5% bonus < 2% swap friction
    swapFeeBp: 100n,
    priceImpactBp: 100n,
  });
  assert.equal(negSpreadOb.reason, "NEGATIVE_GROSS_UNWIND_SPREAD");
});

// =============================================================================
// 6. Sanctum Infinity LST Instant-Unstake & CLMM Atomic Flash-Arb Scanner
// =============================================================================

test("Sanctum LST + CLMM scanner handles JitoSOL/mSOL/bSOL/INF across Orca/Raydium/Meteora/Phoenix and blocks Drift and its dSOL", () => {
  assert.deepEqual(Object.keys(SUPPORTED_LSTS).sort(), ["INF", "JitoSOL", "bSOL", "dSOL", "mSOL"]);
  assert.deepEqual(Object.keys(VERIFIED_CLMM_VENUES).sort(), [
    "meteora_dlmm",
    "orca_whirlpool",
    "phoenix",
    "raydium_clmm",
  ]);

  const scan = scanLstClmmOpportunities(SAMPLE_LST_CLMM_OPPORTUNITIES, {
    solPriceUsdMicros: 150_000_000n,
    microLamportsPerCu: 20_000n,
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
  });

  assert.equal(scan.scannedCount, 5);
  // Hard Line 5: the dSOL sample (Drift's staked SOL) is refused, so 3 of the 5 samples are executable.
  assert.equal(scan.executableCount, 3);
  assert.equal(scan.blockedDriftCount, 1);
  assert.equal(scan.results.find((r) => r.opportunityId === "dsol-orca-discount-005").reason, "BLOCKED_PROTOCOL_DRIFT");
  assert.ok(scan.best !== null);
  assert.equal(scan.best.lstSymbol, "JitoSOL");
  assert.equal(scan.best.direction, ARB_DIRECTIONS.DISCOUNT_UNSTAKE);
  assert.ok(scan.best.netProfitLamports > 0n);

  const msolPremium = scan.results.find((r) => r.opportunityId === "msol-raydium-premium-002");
  assert.equal(msolPremium.executable, true);
  assert.equal(msolPremium.direction, ARB_DIRECTIONS.PREMIUM_MINT_SELL);

  const tightBsol = scan.results.find((r) => r.opportunityId === "bsol-phoenix-tight-004");
  assert.equal(tightBsol.executable, false);
  assert.equal(tightBsol.reason, "NEGATIVE_GROSS_ARB_SPREAD");

  // Drift blocked in LST scanner too
  const driftLst = evaluateLstClmmArb({
    ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
    flashProvider: "drift",
  });
  assert.equal(driftLst.executable, false);
  assert.equal(driftLst.blocked, true);
  assert.equal(driftLst.reason, "BLOCKED_PROTOCOL_DRIFT");

  // Unsupported LST, pool depth cap, Sanctum reserve cap, stale DEX slot, CU cap
  assert.equal(
    evaluateLstClmmArb({ ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], lstSymbol: "scamSOL" }).reason,
    "UNSUPPORTED_LST",
  );
  assert.equal(
    evaluateLstClmmArb({
      ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
      borrowSolLamports: 10_000n * LAMPORTS_PER_SOL,
      poolDepthSolLamports: 5_000n * LAMPORTS_PER_SOL,
    }).reason,
    "EXCEEDS_DEX_POOL_DEPTH",
  );
  assert.equal(
    evaluateLstClmmArb({
      ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
      sanctumReserveSolLamports: 50n * LAMPORTS_PER_SOL,
    }).reason,
    "INSUFFICIENT_SANCTUM_RESERVE_SOL",
  );
  assert.equal(
    evaluateLstClmmArb({
      ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
      dexSlot: 310_000_050n,
      currentSlot: 310_000_102n,
    }).reason,
    "STALE_SLOT",
  );
  assert.equal(
    evaluateLstClmmArb({
      ...SAMPLE_LST_CLMM_OPPORTUNITIES[0],
      computeUnits: 1_400_001n,
    }).reason,
    "CU_LIMIT_EXCEEDED",
  );
});

test("LST scanner: Kamino is never a 0 bp flash venue; 0 bp stays reserved for verified MarginFi V2", () => {
  const jito = {
    solPriceUsdMicros: 150_000_000n,
    microLamportsPerCu: 20_000n,
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
  };
  const kamino = SAMPLE_LST_CLMM_OPPORTUNITIES[0]; // klend, 1 bp
  const marginfi = SAMPLE_LST_CLMM_OPPORTUNITIES[1]; // marginfi, 0 bp
  assert.equal(kamino.flashProvider, "klend");
  assert.equal(marginfi.flashProvider, "marginfi");

  // An explicit 0 bp on Kamino is refused whatever its spelling, and so is an omitted provider (defaults to klend).
  for (const zero of [0n, 0, "0"]) {
    for (const provider of ["klend", "KLEND", " klend "]) {
      const r = evaluateLstClmmArb({ ...kamino, flashProvider: provider, flashFeeBp: zero }, jito);
      assert.equal(r.executable, false, `0 bp ${String(zero)} on ${provider}`);
      assert.equal(r.reason, "KAMINO_ZERO_FLASH_FEE_UNVERIFIED");
      assert.match(r.detail, /0 bp is reserved for MarginFi V2/);
    }
  }
  const { flashProvider: _omitted, ...noProvider } = kamino;
  assert.equal(evaluateLstClmmArb({ ...noProvider, flashFeeBp: 0n }, jito).reason, "KAMINO_ZERO_FLASH_FEE_UNVERIFIED");

  // 0 bp is still correct for MarginFi V2 (its native flash loan), and the default is untouched.
  const mfi = evaluateLstClmmArb({ ...marginfi, flashFeeBp: 0n }, jito);
  assert.equal(mfi.executable, true);
  assert.equal(mfi.flashFeeLamports, 0n);
  assert.equal(mfi.flashFeeSource, "PROVIDER_BP_PARAM");
  assert.equal(mfi.kaminoFlash, null);
  const { flashFeeBp: _dropped, ...noFee } = marginfi;
  assert.equal(evaluateLstClmmArb(noFee, jito).flashFeeLamports, 0n);

  // Without an explicit fee Kamino charges the conservative 1 bp ceiling, never 0.
  const { flashFeeBp: _kfee, ...kaminoNoFee } = kamino;
  const dflt = evaluateLstClmmArb(kaminoNoFee, jito);
  assert.equal(dflt.executable, true);
  assert.equal(dflt.flashFeeSource, "ASSUMED_CONSERVATIVE_BP");
  assert.equal(dflt.flashFeeLamports, mulDivUp(kamino.borrowSolLamports, 1n, 10_000n));
  assert.ok(dflt.flashFeeLamports > 0n);

  // Exact BigInt ceiling: 123_456_789_012 lamports * 1 bp = 12_345_678.9012 -> 12_345_679 (never the floor).
  const odd = evaluateLstClmmArb({ ...kamino, borrowSolLamports: 123_456_789_012n }, jito);
  assert.equal(odd.executable, true);
  assert.equal(odd.flashFeeLamports, 12_345_679n);
  assert.equal(odd.flashFeeLamports, mulDivUp(123_456_789_012n, 1n, 10_000n));
  assert.equal(odd.flashFeeLamports - mulDivDown(123_456_789_012n, 1n, 10_000n), 1n);
  assert.equal(odd.grossProfitLamports, odd.returnedSolLamports - odd.borrowSolLamports - odd.flashFeeLamports);
});

test("LST scanner: a decoded Kamino reserve fee is exact, ceiling-rounded, market-pinned and fail-closed", () => {
  const jito = {
    solPriceUsdMicros: 150_000_000n,
    microLamportsPerCu: 20_000n,
    tipFloorP50Lamports: 15_000n,
    tipFloorP75Lamports: 60_000n,
    tipFloorP95Lamports: 250_000n,
  };
  const borrow = 123_456_789_012n;
  const kamino = { ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], borrowSolLamports: borrow };
  const sf = kaminoFlashFeeSfFromBp(1n);

  // A decoded reserve fee replaces the assumed bp, even when the caller also passes flashFeeBp = 0.
  const decoded = evaluateLstClmmArb(
    { ...kamino, flashFeeBp: 0n, kaminoReserve: { flashLoanFeeSf: sf, lendingMarket: KAMINO_MAIN_MARKET } },
    jito,
  );
  assert.equal(decoded.executable, true);
  assert.equal(decoded.flashFeeSource, "DECODED_RESERVE");
  assert.equal(decoded.flashFeeLamports, mulDivUp(borrow, sf, KAMINO_FRACTION_ONE));
  assert.ok(decoded.flashFeeLamports >= mulDivUp(borrow, 1n, 10_000n));
  assert.equal(decoded.kaminoFlash.referralFee, 0n);

  // A referral share is layered on a sub-ceiling protocol rate, each division a ceiling.
  const subCeiling = sf / 2n;
  const referred = evaluateLstClmmArb(
    { ...kamino, kaminoReserve: { flashLoanFeeSf: subCeiling, referralFeeBps: 2_000n } },
    jito,
  );
  const protocolFee = mulDivUp(borrow, subCeiling, KAMINO_FRACTION_ONE);
  const referralFee = mulDivUp(protocolFee, 2_000n, 10_000n);
  assert.equal(referred.kaminoFlash.protocolFee, protocolFee);
  assert.equal(referred.kaminoFlash.referralFee, referralFee);
  assert.equal(referred.flashFeeLamports, protocolFee + referralFee);

  // A decoded reserve fee of exactly 0 is verified on-chain fact, so it is the one way Kamino can read 0.
  const free = evaluateLstClmmArb(
    { ...kamino, flashFeeBp: 0n, kaminoReserve: { flashLoanFeeSf: 0n, lendingMarket: KAMINO_MAIN_MARKET } },
    jito,
  );
  assert.equal(free.executable, true);
  assert.equal(free.flashFeeLamports, 0n);
  assert.equal(free.flashFeeSource, "DECODED_RESERVE_ZERO");

  // Fail closed: disabled sentinel, unverified market, malformed fee.
  const disabled = evaluateLstClmmArb({ ...kamino, kaminoReserve: { flashLoanFeeSf: KAMINO_U64_MAX } }, jito);
  assert.equal(disabled.executable, false);
  assert.equal(disabled.reason, "KAMINO_FLASH_LOANS_DISABLED");
  const wrongMarket = evaluateLstClmmArb(
    { ...kamino, kaminoReserve: { flashLoanFeeSf: sf, lendingMarket: "NotTheKaminoMainMarket1111111111111111111111" } },
    jito,
  );
  assert.equal(wrongMarket.executable, false);
  assert.equal(wrongMarket.reason, "UNVERIFIED_KAMINO_MARKET");
  for (const badSf of [-1n, KAMINO_U64_MAX + 1n, 1.5, "abc", null]) {
    assert.equal(
      evaluateLstClmmArb({ ...kamino, kaminoReserve: { flashLoanFeeSf: badSf } }, jito).reason,
      "INVALID_LST_ARB_INPUT",
      `flashLoanFeeSf ${String(badSf)}`,
    );
  }
  assert.equal(
    evaluateLstClmmArb({ ...kamino, kaminoReserve: { flashLoanFeeSf: sf, referralFeeBps: 10_001n } }, jito).reason,
    "INVALID_LST_ARB_INPUT",
  );

  // A Kamino reserve is meaningless for other providers: MarginFi still prices from its own bp parameter.
  const mfi = evaluateLstClmmArb(
    { ...SAMPLE_LST_CLMM_OPPORTUNITIES[1], kaminoReserve: { flashLoanFeeSf: sf } },
    jito,
  );
  assert.equal(mfi.executable, true);
  assert.equal(mfi.flashFeeLamports, 0n);
  assert.equal(mfi.flashFeeSource, "PROVIDER_BP_PARAM");

  // The shipped sample set is unchanged by the guard (3 executable: the dSOL sample is refused under Hard Line 5).
  const scan = scanLstClmmOpportunities(SAMPLE_LST_CLMM_OPPORTUNITIES, jito);
  assert.equal(scan.executableCount, 3);
});

// =============================================================================
// 7. Unified Runner End-to-End (--sample, Atomic Status, Rotation, HALT)
// =============================================================================

test("Unified runner executes --sample cleanly, writes atomic status/sample/events, and honors HALT", async () => {
  assert.deepEqual(parseCliArgs(["--sample"]), {
    once: true,
    useSample: true,
    pollMs: null,
    stateDir: null,
  });
  assert.throws(() => parseCliArgs(["--poll-ms", "50"]), RangeError);

  const dir = makeTempDir();
  try {
    const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: dir, useSample: true });
    const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg });

    assert.equal(res.status.schema, SCHEMA);
    assert.equal(res.status.liveArmed, false);
    assert.equal(res.status.liveBroadcastCapable, false);
    assert.equal(res.status.zeroRevertBurnModel, true);
    assert.equal(res.status.revertTipBurnLamports, "0");
    assert.equal(res.status.broadcastsAttempted, 0);
    assert.equal(res.status.engines.lendingLiquidations.executableCount, 3);
    assert.equal(res.status.engines.lendingLiquidations.blockedDriftCount, 1);
    assert.equal(res.status.engines.sanctumLstClmm.executableCount, 3);
    assert.equal(res.status.dryRunGuardDecisionsCount, 6);

    // Atomic files exist and parse cleanly
    assert.equal(fs.existsSync(cfg.statusPath), true);
    assert.equal(fs.existsSync(cfg.sampleStatusPath), true);
    assert.equal(fs.existsSync(cfg.eventsPath), true);
    const written = JSON.parse(fs.readFileSync(cfg.sampleStatusPath, "utf8"));
    assert.equal(written.schema, SCHEMA);
    assert.equal(written.broadcastsAttempted, 0);

    // Engaging HALT prevents candidate planning on subsequent scan
    fs.writeFileSync(cfg.haltPath, "emergency stop\n", "utf8");
    const haltedRes = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg });
    assert.equal(haltedRes.status.breaker.ok, false);
    assert.equal(haltedRes.status.breaker.reason, "HALT_FILE_PRESENT");
    assert.equal(haltedRes.status.dryRunGuardDecisionsCount, 0);
    assert.equal(haltedRes.status.broadcastsAttempted, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
test("read-only RPC honors Retry-After without delaying endpoint failover", async () => {
  let now = 1_800_000_000_000;
  const calls = [];
  const client = createSolanaReadOnlyRpcClient({
    rpcUrls: ["https://primary.example", "https://backup.example"], nowFn: () => now,
    fetchImpl: async (endpoint) => {
      const host = new URL(endpoint).hostname;
      calls.push(host);
      if (calls.length === 1) return new Response("", { status: 429, headers: { "Retry-After": "2" } });
      if (host === "backup.example" && calls.length > 2) throw new Error("backup unavailable");
      return Response.json({ result: 123 });
    },
  });
  assert.equal(await client.getSlot(), 123n);
  now += 1999;
  await assert.rejects(client.getSlot(), /cooldown active/);
  assert.deepEqual(calls, ["primary.example", "backup.example", "backup.example"]);
  now++;
  assert.equal(await client.getSlot(), 123n);
  assert.equal(calls.at(-1), "primary.example");
});
