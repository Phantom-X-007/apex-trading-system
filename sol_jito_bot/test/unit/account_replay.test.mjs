import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  BlockedProtocolError,
  DRIFT_PROGRAM_ID,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  ReadOnlyRpcError,
  createSolanaReadOnlyRpcClient,
} from "../../sol_rpc_safety.mjs";
import {
  DEFAULT_GOLDEN_FIXTURE_PATH,
  DEFAULT_REPLAY_DIR,
  METEORA_DLMM_PROGRAM_ID,
  ORCA_WHIRLPOOL_PROGRAM_ID,
  RAYDIUM_CLMM_PROGRAM_ID,
  REPLAY_SCHEMA,
  REPLAY_SCHEMA_VERSION,
  ReplayPathViolationError,
  ReplaySecretLeakError,
  ReplayValidationError,
  SPL_TOKEN_2022_PROGRAM_ID,
  SPL_TOKEN_PROGRAM_ID,
  SYSVAR_CLOCK_ADDRESS,
  SYSVAR_OWNER_ID,
  TOKEN_2022_EXTENSIONS,
  assertNoSecretsOrUrls,
  binIdToBinArrayIndex,
  calculateToken2022TransferFee,
  cloneRaydiumPoolStateForQuote,
  computeDependencyDigest,
  createAccountReplayStore,
  decodeOrcaTickArray,
  decodeSplMint,
  decodeSysvarClock,
  deterministicPubkey,
  encodeOrcaDynamicTickArray,
  encodeOrcaFixedTickArray,
  encodeSplMint,
  encodeSysvarClock,
  makeReplayAccountRecord,
  makeReplayUpdateRecord,
  orderDirectionalBinArrays,
  quotePoolFromStore,
  readReplayArtifact,
  replayAccountDeltas,
  resolveSafeReplayPath,
  tickToSqrtPriceX64,
  validateReplaySchema,
  verifyGoldenReplayFixture,
  writeReplayArtifact,
} from "../../account_replay.mjs";
import {
  parseRecorderArgs,
  recordSolanaPoolReplay,
} from "../../../scripts/record_solana_pool_replay.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
const RECORDER_CLI_PATH = path.join(REPO_ROOT, "scripts", "record_solana_pool_replay.mjs");

function makeReplayTestSubdir(prefix = "_unit_test_") {
  const nonce = `${prefix}${process.pid}_${crypto.randomBytes(4).toString("hex")}`;
  const dir = path.join(DEFAULT_REPLAY_DIR, nonce);
  fs.mkdirSync(dir, { recursive: true });
  return { relPrefix: nonce, absDir: dir };
}

function loadGoldenFixture() {
  return JSON.parse(fs.readFileSync(DEFAULT_GOLDEN_FIXTURE_PATH, "utf8"));
}

// =============================================================================
// 1. Disarmed Posture, Path Traversal & Mainnet State Guard (Fail-Closed)
// =============================================================================

test("Strictly disarmed posture and fail-closed path guard enforce state/paper/sol_jito_bot/replays/ ONLY", () => {
  assert.equal(LIVE_BROADCAST_CAPABLE, false);

  // Allowed paths strictly inside DEFAULT_REPLAY_DIR
  const safeRel = resolveSafeReplayPath("capture_001.v1.json");
  assert.equal(safeRel, path.join(DEFAULT_REPLAY_DIR, "capture_001.v1.json"));

  const safeNested = resolveSafeReplayPath("sub/dir/capture_002.v1.json");
  assert.equal(safeNested, path.join(DEFAULT_REPLAY_DIR, "sub", "dir", "capture_002.v1.json"));

  // Forbidden paths: mainnet, testnet, path traversal, absolute escapes, UNC, NUL
  const forbiddenPaths = [
    "../HALT",
    "../../mainnet/ARMED",
    "../../../state/mainnet/ARMED",
    "sub/../../escape.json",
    "state/mainnet/replay.json",
    "state\\mainnet\\replay.json",
    path.join(REPO_ROOT, "state", "mainnet", "replay.json"),
    path.join(REPO_ROOT, "state", "testnet", "replay.json"),
    path.join(REPO_ROOT, "state", "paper", "sol_jito_bot", "keeper_status.json"),
    path.join(REPO_ROOT, "sol_jito_bot", "evil.json"),
    "C:relative_drive_escape.json",
    "\\\\server\\share\\replay.json",
    "bad\0null.json",
    "",
    "   ",
  ];
  for (const bad of forbiddenPaths) {
    assert.throws(
      () => resolveSafeReplayPath(bad),
      ReplayPathViolationError,
      `Expected ReplayPathViolationError for ${JSON.stringify(bad)}`,
    );
  }

  // Even explicit baseDir pointing at state/mainnet is refused unconditionally
  assert.throws(
    () =>
      resolveSafeReplayPath("replay.json", {
        baseDir: path.join(REPO_ROOT, "state", "mainnet"),
      }),
    ReplayPathViolationError,
  );

  // Armed mode throws BEFORE touching disk
  const fixture = loadGoldenFixture();
  assert.throws(
    () =>
      writeReplayArtifact("never_written.v1.json", fixture.scenarios[0].replay, {
        env: { SOL_JITO_LIVE_ARMED: "1" },
      }),
    LiveArmViolationError,
  );
  assert.equal(fs.existsSync(path.join(DEFAULT_REPLAY_DIR, "never_written.v1.json")), false);
});

// =============================================================================
// 2. Fail-Closed Drift Exclusion & Zero-Secret / RPC-URL Enforcement
// =============================================================================

test("Drift program/account references and secret/RPC URL fields fail closed across schema and digests", () => {
  const fixture = loadGoldenFixture();
  const baseReplay = structuredClone(fixture.scenarios[0].replay);

  // Drift in poolCatalog.venue
  const driftVenue = structuredClone(baseReplay);
  driftVenue.poolCatalog[0].venue = "drift_v2";
  assert.throws(() => validateReplaySchema(driftVenue), BlockedProtocolError);

  // Drift in poolCatalog.programId
  const driftProg = structuredClone(baseReplay);
  driftProg.poolCatalog[0].programId = DRIFT_PROGRAM_ID;
  assert.throws(() => validateReplaySchema(driftProg), BlockedProtocolError);

  // Drift in baseAccounts.owner
  const driftOwner = structuredClone(baseReplay);
  driftOwner.baseAccounts[1].owner = DRIFT_PROGRAM_ID;
  assert.throws(() => validateReplaySchema(driftOwner), BlockedProtocolError);

  // Drift in baseAccounts.address
  const driftAddr = structuredClone(baseReplay);
  driftAddr.baseAccounts[1].address = DRIFT_PROGRAM_ID;
  assert.throws(() => validateReplaySchema(driftAddr), BlockedProtocolError);

  // Drift in updates.owner
  const driftUpdate = structuredClone(baseReplay);
  driftUpdate.updates[0].owner = DRIFT_PROGRAM_ID;
  assert.throws(() => validateReplaySchema(driftUpdate), BlockedProtocolError);

  // Drift in computeDependencyDigest
  assert.throws(
    () =>
      computeDependencyDigest([
        {
          address: deterministicPubkey("drift-acc"),
          slot: 100n,
          owner: DRIFT_PROGRAM_ID,
          lamports: 1n,
          executable: false,
          data: Buffer.from([1, 2, 3]),
        },
      ]),
    BlockedProtocolError,
  );

  // Secret & RPC URL rejection (forbidden keys + embedded URL/Bearer/API key values)
  const withRpcUrlKey = structuredClone(baseReplay);
  withRpcUrlKey.rpcUrl = "https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_SECRET_12345";
  assert.throws(() => validateReplaySchema(withRpcUrlKey), ReplaySecretLeakError);

  const withEmbeddedUrl = structuredClone(baseReplay);
  withEmbeddedUrl.note = "captured from https://rpc.example.invalid/token";
  assert.throws(() => validateReplaySchema(withEmbeddedUrl), ReplaySecretLeakError);

  const withBearer = structuredClone(baseReplay);
  withBearer.metaNote = "Bearer " + "PLACEHOLDER_TOKEN_ABCDEFGH1234";
  assert.throws(() => assertNoSecretsOrUrls(withBearer), ReplaySecretLeakError);

  // Truncated replay & unsupported schemaVersion fail closed
  const truncated = structuredClone(baseReplay);
  truncated.truncated = true;
  assert.throws(() => validateReplaySchema(truncated), (err) => err instanceof ReplayValidationError && err.code === "REPLAY_TRUNCATED");

  const badVer = structuredClone(baseReplay);
  badVer.schemaVersion = 2;
  assert.throws(() => validateReplaySchema(badVer), (err) => err instanceof ReplayValidationError && err.code === "UNSUPPORTED_SCHEMA_VERSION");

  // Non-monotonic update sequence fails closed
  const badSeq = structuredClone(baseReplay);
  badSeq.updates[1].seq = 1;
  assert.throws(() => validateReplaySchema(badSeq), (err) => err instanceof ReplayValidationError && err.code === "NON_MONOTONIC_UPDATE_SEQ");
});

// =============================================================================
// 3. Canonical SHA-256 Dependency Digest Determinism & Slot Monotonicity
// =============================================================================

test("computeDependencyDigest is order-independent, BigInt-exact, tamper-evident, and respects slot monotonicity", () => {
  const a1 = makeReplayAccountRecord({
    address: deterministicPubkey("digest-a"),
    slot: 310_000_999n,
    owner: ORCA_WHIRLPOOL_PROGRAM_ID,
    lamports: 9_007_199_254_740_995n, // exceeds Number.MAX_SAFE_INTEGER -> proves exact BigInt!
    data: Buffer.from([10, 20, 30, 40]),
  });
  const a2 = makeReplayAccountRecord({
    address: deterministicPubkey("digest-b"),
    slot: 310_000_999n,
    owner: RAYDIUM_CLMM_PROGRAM_ID,
    lamports: 2_039_280n,
    data: Buffer.from([50, 60, 70]),
  });
  const m1 = { address: deterministicPubkey("digest-missing"), missing: true, slot: "310000999" };

  const d1 = computeDependencyDigest([a1, a2, m1]);
  const d2 = computeDependencyDigest([m1, a2, a1]);
  const d3 = computeDependencyDigest([a2, m1, a1]);
  assert.match(d1, /^[0-9a-f]{64}$/);
  assert.equal(d1, d2);
  assert.equal(d1, d3);

  // 1-lamport BigInt delta changes canonical digest
  const a1Plus1Lamport = { ...a1, lamports: "9007199254740996" };
  assert.notEqual(computeDependencyDigest([a1Plus1Lamport, a2, m1]), d1);

  // Tampered dataSha256 fails closed
  const tampered = { ...a1, dataSha256: "0".repeat(64) };
  assert.throws(
    () => computeDependencyDigest([tampered]),
    (err) => err instanceof ReplayValidationError && err.code === "DATA_SHA256_MISMATCH",
  );

  // Duplicate addresses fail closed
  assert.throws(() => computeDependencyDigest([a1, a1]), ReplayValidationError);

  // Slot monotonicity: stale update (slot < existing.slot) is ignored without altering state
  const miniReplay = {
    schema: REPLAY_SCHEMA,
    schemaVersion: REPLAY_SCHEMA_VERSION,
    liveBroadcastCapable: false,
    truncated: false,
    recordedAtSlot: "310000999",
    clockAddress: SYSVAR_CLOCK_ADDRESS,
    poolCatalog: [],
    baseAccounts: [a1],
    baseMissing: [],
    updates: [
      makeReplayUpdateRecord({
        seq: 1,
        elapsedMs: 100,
        address: a1.address,
        slot: 310_000_998n, // stale slot!
        owner: ORCA_WHIRLPOOL_PROGRAM_ID,
        lamports: 1n,
        data: Buffer.from([99, 99]),
      }),
      makeReplayUpdateRecord({
        seq: 2,
        elapsedMs: 200,
        address: a1.address,
        slot: 310_001_000n, // newer slot!
        owner: ORCA_WHIRLPOOL_PROGRAM_ID,
        lamports: 9_007_199_254_740_999n,
        data: Buffer.from([11, 22, 33, 44]),
      }),
    ],
  };

  const store = createAccountReplayStore(miniReplay);
  const baseDigest = store.dependencyDigest();
  store.applyUpdatesThrough(1);
  assert.equal(store.dependencyDigest(), baseDigest, "stale slot update must be ignored");
  assert.equal(store.stats().staleUpdatesIgnored, 1);
  store.applyUpdatesThrough(2);
  assert.notEqual(store.dependencyDigest(), baseDigest, "newer slot update must apply");
  assert.equal(store.getAccount(a1.address).lamports, 9_007_199_254_740_999n);
});

// =============================================================================
// 4. Golden Multi-Tick & Multi-Bin Parity Fixture — All 4 Real-World Traps
// =============================================================================

test("Golden fixture verifies all 4 Solana traps with 0 output mismatches, 0 digest mismatches, and NEVER reads Date.now()", () => {
  // Prove NO quoter ever calls host Date.now() during offline replay verification!
  const originalDateNow = Date.now;
  Date.now = () => {
    throw new Error("FORBIDDEN_HOST_WALL_CLOCK_READ: quoting must pin strictly to SysvarClock");
  };

  let report;
  try {
    report = verifyGoldenReplayFixture(DEFAULT_GOLDEN_FIXTURE_PATH, { repetitions: 5 });
  } finally {
    Date.now = originalDateNow;
  }

  assert.equal(report.ok, true, `Golden fixture failures: ${report.failures.join(" | ")}`);
  assert.equal(report.liveBroadcastCapable, false);
  assert.equal(report.scenariosVerified, 4);
  assert.equal(report.totalQuotesEvaluated, 16);
  assert.equal(report.totalOutputMismatches, 0);
  assert.equal(report.totalDependencyDigestMismatches, 0);
  assert.equal(report.totalOrderInvarianceMismatches, 0);
  assert.deepEqual(report.failures, []);

  // Verify all 4 scenarios by ID
  const byId = new Map(report.scenarioReports.map((s) => [s.id, s]));
  assert.ok(byId.has("orca_whirlpool_dynamic_tick_adaptive_fee"));
  assert.ok(byId.has("raydium_clmm_bitmap_ext_dynamic_fee_immutability"));
  assert.ok(byId.has("meteora_dlmm_directional_bins_clock_pinned_fee"));
  assert.ok(byId.has("token2022_transfer_fee_epoch_boundary"));
});

test("Trap 1 (Orca Whirlpool): Fixed + DynamicTickArray discriminators + Adaptive-Fee Oracle PDA + SysvarClock decay", () => {
  const fixture = loadGoldenFixture();
  const s1 = fixture.scenarios.find((s) => s.id === "orca_whirlpool_dynamic_tick_adaptive_fee");
  const res = replayAccountDeltas(s1.replay, s1.checkpoints, { repetitions: 3 });

  assert.equal(res.ok, true);
  assert.equal(res.outputMismatches, 0);
  assert.equal(res.dependencyDigestMismatches, 0);

  const qBase = res.checkpoints[0].quotes[0].quote;
  const qDecayed = res.checkpoints[1].quotes[0].quote;
  const qDeeper = res.checkpoints[2].quotes[0].quote;

  // Crossed multiple ticks across BOTH Fixed TickArray AND DynamicTickArray
  assert.ok(qBase.ticksOrBinsCrossed >= 3);
  assert.deepEqual(qBase.meta.arrayKindsTouched, ["dynamic", "fixed"]);
  assert.equal(qBase.meta.adaptiveFeeApplied, true);
  assert.ok(qBase.meta.oracleAddress);

  // SysvarClock decay strictly reduces adaptive fee and increases output
  assert.ok(qDecayed.feeAmount < qBase.feeAmount, "decayed adaptive fee must be strictly lower");
  assert.ok(qDecayed.amountOut > qBase.amountOut, "decayed adaptive fee must produce strictly higher output");

  // DynamicTickArray depth delta strictly increases output and updates dependencyDigest
  assert.ok(qDeeper.amountOut > qDecayed.amountOut);
  assert.notEqual(qDeeper.dependencyDigest, qDecayed.dependencyDigest);

  // Reject unknown TickArray discriminator fail-closed
  const badDiscBuf = Buffer.alloc(128, 0xaa);
  assert.throws(
    () => decodeOrcaTickArray(badDiscBuf, 64),
    (err) => err instanceof ReplayValidationError && err.code === "ORCA_TICK_ARRAY_BAD_DISCRIMINATOR",
  );

  // Fixed & DynamicTickArray round-trip encode/decode parity
  const poolPk = deterministicPubkey("orca-rt-pool");
  const fixedBuf = encodeOrcaFixedTickArray({
    startTickIndex: 0,
    whirlpool: poolPk,
    tickSpacing: 64,
    ticks: [{ tickIndex: 64, liquidityNet: -123456n }],
  });
  const dynBuf = encodeOrcaDynamicTickArray({
    startTickIndex: 0,
    whirlpool: poolPk,
    tickSpacing: 64,
    ticks: [{ tickIndex: 64, liquidityNet: -123456n }],
  });
  assert.equal(decodeOrcaTickArray(fixedBuf, 64).kind, "fixed");
  assert.equal(decodeOrcaTickArray(dynBuf, 64).kind, "dynamic");
  assert.equal(
    decodeOrcaTickArray(fixedBuf, 64).ticks.get(64).liquidityNet,
    decodeOrcaTickArray(dynBuf, 64).ticks.get(64).liquidityNet,
  );

  // Removing Oracle PDA from adaptive-fee pool fails closed
  const noOracleReplay = structuredClone(s1.replay);
  noOracleReplay.baseAccounts = noOracleReplay.baseAccounts.filter(
    (a) => a.address !== qBase.meta.oracleAddress,
  );
  delete noOracleReplay.baseDependencyDigest;
  delete noOracleReplay.finalDependencyDigest;
  const noOracleStore = createAccountReplayStore(noOracleReplay);
  assert.throws(
    () => quotePoolFromStore(noOracleStore, s1.checkpoints[0].quotes[0]),
    (err) => err instanceof ReplayValidationError && err.code === "ORCA_ORACLE_MISSING",
  );
});

test("Trap 2 (Raydium CLMM): TickArrayBitmapExtension PDA + immutable dynamicFeeInfo cloning (A->B vs B->A parity)", () => {
  const fixture = loadGoldenFixture();
  const s2 = fixture.scenarios.find((s) => s.id === "raydium_clmm_bitmap_ext_dynamic_fee_immutability");
  const qAtoB = s2.checkpoints[0].quotes[0];
  const qBtoA = s2.checkpoints[0].quotes[1];

  // Standalone deep-clone unit check
  const sampleDecoded = Object.freeze({
    tickArrayBitmap: Object.freeze([1n, 2n]),
    dynamicFeeInfo: Object.freeze({
      enabled: true,
      volatilityAccumulator: 100n,
      lastUpdateTimestamp: 1_764_400_000n,
    }),
  });
  const cloned = cloneRaydiumPoolStateForQuote(sampleDecoded);
  cloned.dynamicFeeInfo.volatilityAccumulator = 999_999n;
  cloned.dynamicFeeInfo.lastUpdateTimestamp = 1_764_500_000n;
  cloned.tickArrayBitmap[0] = 99n;
  assert.equal(sampleDecoded.dynamicFeeInfo.volatilityAccumulator, 100n);
  assert.equal(sampleDecoded.dynamicFeeInfo.lastUpdateTimestamp, 1_764_400_000n);
  assert.equal(sampleDecoded.tickArrayBitmap[0], 1n);

  // Order 1: A->B then B->A on a single shared decoded cache
  const storeAB = createAccountReplayStore(s2.replay);
  const ab1 = quotePoolFromStore(storeAB, qAtoB);
  const ab2 = quotePoolFromStore(storeAB, qBtoA);

  // Order 2: B->A then A->B on a single shared decoded cache
  const storeBA = createAccountReplayStore(s2.replay);
  const ba1 = quotePoolFromStore(storeBA, qBtoA);
  const ba2 = quotePoolFromStore(storeBA, qAtoB);

  // Bit-exact identical outputs regardless of quoting order!
  assert.equal(ab1.amountOut, ba2.amountOut, "A->B output must be invariant to prior B->A quote");
  assert.equal(ab2.amountOut, ba1.amountOut, "B->A output must be invariant to prior A->B quote");
  assert.equal(ab1.feeAmount, ba2.feeAmount);
  assert.equal(ab2.feeAmount, ba1.feeAmount);

  // Proves bitmap extension PDA was used and cloned dynamicFeeInfo mutated during quote while cache stayed clean
  assert.equal(ab1.meta.bitmapExtensionUsed, true);
  assert.equal(ab2.meta.bitmapExtensionUsed, true);
  assert.ok(ab1.ticksOrBinsCrossed >= 3);
  assert.ok(ab2.ticksOrBinsCrossed >= 3);
  assert.equal(ab1.arraysTouched.length, 2);
  assert.equal(ab2.arraysTouched.length, 2);
  assert.notEqual(
    ab1.meta.mutatedClonedVolatilityAccumulator,
    ab1.meta.cachedVolatilityAccumulatorUnchanged,
  );
  assert.equal(ab1.meta.cachedVolatilityAccumulatorUnchanged, "20000");

  // Removing TickArrayBitmapExtension PDA fails closed!
  const noExtReplay = structuredClone(s2.replay);
  noExtReplay.baseAccounts = noExtReplay.baseAccounts.filter(
    (a) => a.address !== ab1.meta.bitmapExtensionAddress,
  );
  delete noExtReplay.baseDependencyDigest;
  delete noExtReplay.finalDependencyDigest;
  const noExtStore = createAccountReplayStore(noExtReplay);
  assert.throws(
    () => quotePoolFromStore(noExtStore, qAtoB),
    (err) => err instanceof ReplayValidationError && err.code === "RAYDIUM_BITMAP_EXT_MISSING",
  );
});

test("Trap 3 (Meteora DLMM): Strict directional bin-array ordering & SysvarClock-pinned variable fee", () => {
  // Unit verification of orderDirectionalBinArrays
  assert.equal(binIdToBinArrayIndex(10), 0);
  assert.equal(binIdToBinArrayIndex(-1), -1);
  assert.equal(binIdToBinArrayIndex(-70), -1);
  assert.equal(binIdToBinArrayIndex(-71), -2);
  assert.equal(binIdToBinArrayIndex(70), 1);

  const entries = [
    [-2, "left-2"],
    [-1, "left-1"],
    [0, "active"],
    [1, "right-1"],
    [2, "right-2"],
  ];
  assert.deepEqual(
    orderDirectionalBinArrays(entries, 10, true).map(([, v]) => v),
    ["active", "left-1", "left-2"],
  );
  assert.deepEqual(
    orderDirectionalBinArrays(entries, 10, false).map(([, v]) => v),
    ["active", "right-1", "right-2"],
  );

  // Strict opposite-side rejection mode fails closed
  assert.throws(
    () => orderDirectionalBinArrays(entries, 10, true, { rejectOppositeSide: true }),
    (err) => err instanceof ReplayValidationError && err.code === "OPPOSITE_SIDE_BIN_ARRAY_FORBIDDEN",
  );

  const fixture = loadGoldenFixture();
  const s3 = fixture.scenarios.find((s) => s.id === "meteora_dlmm_directional_bins_clock_pinned_fee");
  const res = replayAccountDeltas(s3.replay, s3.checkpoints, { repetitions: 3 });

  assert.equal(res.ok, true);
  const qHotY = res.checkpoints[0].quotes[0].quote;
  const qHotX = res.checkpoints[0].quotes[1].quote;
  const qFilteredY = res.checkpoints[1].quotes[0].quote;
  const qDecayedY = res.checkpoints[2].quotes[0].quote;

  // Directional filtering verified for both directions
  assert.deepEqual(qHotY.meta.directionalArrayIndices, [0, -1, -2]);
  assert.deepEqual(qHotY.meta.omittedOppositeArrayIndices, [1, 2]);
  assert.deepEqual(qHotX.meta.directionalArrayIndices, [0, 1, 2]);
  assert.deepEqual(qHotX.meta.omittedOppositeArrayIndices, [-2, -1]);

  // Strict rejectOppositeSideBinArrays mode rejects mixed store fail-closed
  const mixedStore = createAccountReplayStore(s3.replay);
  assert.throws(
    () =>
      quotePoolFromStore(mixedStore, {
        ...s3.checkpoints[0].quotes[0],
        rejectOppositeSideBinArrays: true,
      }),
    (err) => err instanceof ReplayValidationError && err.code === "OPPOSITE_SIDE_BIN_ARRAY_FORBIDDEN",
  );

  // Clock-pinned variable volatility fee progression: hot -> filterPeriod -> decayPeriod
  assert.ok(qHotY.feeAmount > qFilteredY.feeAmount);
  assert.ok(qFilteredY.feeAmount > qDecayedY.feeAmount);
  assert.ok(qHotY.amountOut < qFilteredY.amountOut);
  assert.ok(qFilteredY.amountOut < qDecayedY.amountOut);
});

test("Trap 4 (Token-2022): Epoch-aware ceiling-rounded input/output transfer fees & unsupported extension rejection", () => {
  // Exact ceiling rounding & epoch activation boundary check
  const cfg = {
    olderTransferFee: { epoch: 699n, transferFeeBasisPoints: 50n, maximumFee: 500_000n },
    newerTransferFee: { epoch: 700n, transferFeeBasisPoints: 250n, maximumFee: 2_000_000n },
  };
  const preBoundary = calculateToken2022TransferFee(cfg, 699n, 10_001n);
  assert.equal(preBoundary.activeTier, "older");
  assert.equal(preBoundary.fee, 51n, "ceil(10001 * 50 / 10000) must be 51, not floor 50");
  assert.equal(preBoundary.postFeeAmount, 9_950n);

  const atBoundary = calculateToken2022TransferFee(cfg, 700n, 10_001n);
  assert.equal(atBoundary.activeTier, "newer");
  assert.equal(atBoundary.fee, 251n, "ceil(10001 * 250 / 10000) must be 251, not floor 250");
  assert.equal(atBoundary.postFeeAmount, 9_750n);

  // maximumFee cap check
  const capped = calculateToken2022TransferFee(cfg, 700n, 150_000_000n);
  assert.equal(capped.fee, 2_000_000n);

  // Verify Golden Fixture scenario 4 across epoch 699 -> epoch 700 delta
  const fixture = loadGoldenFixture();
  const s4 = fixture.scenarios.find((s) => s.id === "token2022_transfer_fee_epoch_boundary");
  const res = replayAccountDeltas(s4.replay, s4.checkpoints, { repetitions: 3 });
  assert.equal(res.ok, true);

  const [ep699Small, ep699Large] = res.checkpoints[0].quotes.map((x) => x.quote);
  const [ep700Small, ep700Large] = res.checkpoints[1].quotes.map((x) => x.quote);

  assert.equal(ep699Small.clockEpoch, 699n);
  assert.equal(ep699Small.inputTransferFeeTier, "older");
  assert.equal(ep699Small.outputTransferFeeTier, "older");
  assert.equal(ep699Small.inputTransferFee, 51n);
  assert.equal(ep699Small.outputTransferFee, 25n);
  assert.equal(ep699Large.inputTransferFee, 500_000n);

  assert.equal(ep700Small.clockEpoch, 700n);
  assert.equal(ep700Small.inputTransferFeeTier, "newer");
  assert.equal(ep700Small.outputTransferFeeTier, "newer");
  assert.equal(ep700Small.inputTransferFee, 251n);
  assert.equal(ep700Small.outputTransferFee, 98n);
  assert.equal(ep700Large.inputTransferFee, 2_000_000n);
  assert.equal(ep700Large.outputTransferFee, 400_000n);
  assert.ok(ep700Small.amountOut < ep699Small.amountOut);
  assert.ok(ep700Large.amountOut < ep699Large.amountOut);

  // Unsupported Token-2022 TransferHook extension MUST fail closed!
  const hookMintBuf = encodeSplMint({
    decimals: 9,
    extraExtensions: [{ type: TOKEN_2022_EXTENSIONS.TRANSFER_HOOK, data: Buffer.alloc(64) }],
  });
  assert.throws(
    () => decodeSplMint(hookMintBuf, SPL_TOKEN_2022_PROGRAM_ID),
    (err) => err instanceof ReplayValidationError && err.code === "UNSUPPORTED_TOKEN2022_EXTENSION",
  );
});

// =============================================================================
// 5. Read-Only Recorder Library & CLI End-to-End (Offline + Mocked RPC)
// =============================================================================

test("recordSolanaPoolReplay records ordered deltas via read-only RPC, blocks Drift, strips RPC URLs, and verifies offline", async () => {
  const { relPrefix, absDir } = makeReplayTestSubdir("_rpc_rec_");
  const outRel = path.join(relPrefix, "mock_capture.v1.json");

  const poolAddr = deterministicPubkey("rec-mock-orca-pool");
  const mintA = deterministicPubkey("rec-mock-mint-a");
  const methodsCalled = [];
  let pollNum = 0;

  const clockPoll0 = encodeSysvarClock({ slot: 320_000_000n, epoch: 712n, unixTimestamp: 1_764_500_000n });
  const clockPoll1 = encodeSysvarClock({ slot: 320_000_002n, epoch: 712n, unixTimestamp: 1_764_500_001n });
  const mintBuf0 = encodeSplMint({ decimals: 9, supply: 1000n });
  const mintBuf1 = encodeSplMint({ decimals: 9, supply: 2000n });

  const mockFetch = async (_url, init) => {
    const body = JSON.parse(init.body);
    methodsCalled.push(body.method);
    assert.equal(body.method, "getMultipleAccounts");
    const keys = body.params[0];
    const isSecondPoll = pollNum > 0;
    const slot = isSecondPoll ? 320_000_002 : 320_000_000;
    pollNum += 1;

    const value = keys.map((k) => {
      if (k === SYSVAR_CLOCK_ADDRESS) {
        return {
          owner: SYSVAR_OWNER_ID,
          lamports: 1_169_280,
          executable: false,
          data: [(isSecondPoll ? clockPoll1 : clockPoll0).toString("base64"), "base64"],
        };
      }
      if (k === mintA) {
        return {
          owner: SPL_TOKEN_PROGRAM_ID,
          lamports: 1_461_600,
          executable: false,
          data: [(isSecondPoll ? mintBuf1 : mintBuf0).toString("base64"), "base64"],
        };
      }
      if (k === poolAddr) {
        return {
          owner: ORCA_WHIRLPOOL_PROGRAM_ID,
          lamports: 5_435_760,
          executable: false,
          data: [Buffer.from([1, 2, 3, 4]).toString("base64"), "base64"],
        };
      }
      return null;
    });

    return {
      ok: true,
      async json() {
        return { jsonrpc: "2.0", id: body.id, result: { context: { slot }, value } };
      },
    };
  };

  try {
    const rpcClient = createSolanaReadOnlyRpcClient({
      rpcUrls: ["https://mainnet.helius-rpc.com/?api-key=PLACEHOLDER_SUPER_SECRET_KEY_777"],
      fetchImpl: mockFetch,
      env: { SOL_JITO_LIVE_ARMED: "0" },
    });

    // Verify client still blocks broadcast methods
    await assert.rejects(() => rpcClient.sendTransaction("AA=="), ReadOnlyRpcError);

    const rec = await recordSolanaPoolReplay({
      out: outRel,
      pool: poolAddr,
      venue: "orca_whirlpool",
      accounts: [mintA, deterministicPubkey("rec-missing-acc")],
      polls: 2,
      intervalMs: 50,
      verify: true,
      rpcClient,
      env: { SOL_JITO_LIVE_ARMED: "0" },
      sleepFn: async () => {},
    });

    assert.equal(rec.ok, true);
    assert.equal(rec.liveBroadcastCapable, false);
    assert.equal(rec.updatesCount, 2, "Clock + changed mintA should emit 2 ordered deltas");
    assert.equal(rec.verification.ok, true);
    assert.equal(rec.verification.outputMismatches, 0);
    assert.equal(rec.verification.dependencyDigestMismatches, 0);
    assert.deepEqual(methodsCalled, ["getMultipleAccounts", "getMultipleAccounts"]);

    // Verify ZERO secrets or RPC URLs persisted to disk
    const rawDisk = fs.readFileSync(rec.outputPath, "utf8");
    assert.doesNotMatch(rawDisk, /helius-rpc\.com/i);
    assert.doesNotMatch(rawDisk, /PLACEHOLDER_SUPER_SECRET_KEY_777/);
    assert.doesNotMatch(rawDisk, /https?:\/\//i);

    const reloaded = readReplayArtifact(rec.outputPath);
    assert.equal(reloaded.schemaVersion, 1);
    assert.equal(reloaded.baseMissing.length, 1);
    const clockUpd = reloaded.updates.find((u) => u.address === SYSVAR_CLOCK_ADDRESS);
    const mintUpd = reloaded.updates.find((u) => u.address === mintA);
    assert.ok(clockUpd, "Clock update must be recorded");
    assert.ok(mintUpd, "Changed mintA update must be recorded");
    assert.equal(decodeSysvarClock(Buffer.from(clockUpd.dataBase64, "base64")).slot, 320_000_002n);
    assert.equal(decodeSplMint(Buffer.from(mintUpd.dataBase64, "base64"), SPL_TOKEN_PROGRAM_ID).supply, 2000n);

    // RPC returning a Drift-owned account MUST fail closed without writing file!
    const driftRpc = createSolanaReadOnlyRpcClient({
      rpcUrls: ["https://rpc.example.invalid/"],
      fetchImpl: async (_url, init) => {
        const body = JSON.parse(init.body);
        return {
          ok: true,
          async json() {
            return {
              jsonrpc: "2.0",
              id: body.id,
              result: {
                context: { slot: 320_000_010 },
                value: body.params[0].map(() => ({
                  owner: DRIFT_PROGRAM_ID,
                  lamports: 1000,
                  executable: false,
                  data: ["AA==", "base64"],
                })),
              },
            };
          },
        };
      },
      env: { SOL_JITO_LIVE_ARMED: "0" },
    });
    const blockedOut = path.join(relPrefix, "must_not_exist.v1.json");
    await assert.rejects(
      () =>
        recordSolanaPoolReplay({
          out: blockedOut,
          accounts: [deterministicPubkey("some-acc")],
          polls: 1,
          rpcClient: driftRpc,
          env: { SOL_JITO_LIVE_ARMED: "0" },
        }),
      BlockedProtocolError,
    );
    assert.equal(fs.existsSync(path.join(DEFAULT_REPLAY_DIR, blockedOut)), false);
  } finally {
    fs.rmSync(absDir, { recursive: true, force: true });
  }
});

test("CLI scripts/record_solana_pool_replay.mjs enforces --sample verify, disarmed guard, path guard, and Drift blocklist", () => {
  assert.deepEqual(
    parseRecorderArgs(["--sample", "--out", "demo.v1.json", "--verify"]),
    {
      sample: true,
      fromFixture: null,
      scenario: null,
      out: "demo.v1.json",
      pool: null,
      venue: null,
      mintA: null,
      mintB: null,
      accounts: [],
      polls: 1,
      intervalMs: 250,
      commitment: "confirmed",
      verify: true,
      help: false,
    },
  );

  const { relPrefix, absDir } = makeReplayTestSubdir("_cli_rec_");
  try {
    // 1. Offline --sample --verify succeeds and writes strictly inside state/paper/sol_jito_bot/replays/
    const outRel = path.join(relPrefix, "cli_sample.v1.json");
    const okProc = spawnSync(
      process.execPath,
      [RECORDER_CLI_PATH, "--sample", "--out", outRel, "--verify"],
      { env: { ...process.env, SOL_JITO_LIVE_ARMED: "0" }, encoding: "utf8" },
    );
    assert.equal(okProc.status, 0, `stderr: ${okProc.stderr}`);
    const parsedOut = JSON.parse(okProc.stdout.trim());
    assert.equal(parsedOut.ok, true);
    assert.equal(parsedOut.liveBroadcastCapable, false);
    assert.equal(parsedOut.verification.ok, true);
    assert.equal(parsedOut.verification.totalOutputMismatches, 0);
    assert.equal(parsedOut.verification.totalDependencyDigestMismatches, 0);
    assert.equal(fs.existsSync(path.join(DEFAULT_REPLAY_DIR, outRel)), true);

    // 2. Armed mode exits with code 2 BEFORE writing
    const armedOut = path.join(relPrefix, "armed_must_not_exist.v1.json");
    const armedProc = spawnSync(
      process.execPath,
      [RECORDER_CLI_PATH, "--sample", "--out", armedOut],
      { env: { ...process.env, SOL_JITO_LIVE_ARMED: "1" }, encoding: "utf8" },
    );
    assert.equal(armedProc.status, 2);
    assert.equal(fs.existsSync(path.join(DEFAULT_REPLAY_DIR, armedOut)), false);

    // 3. Path traversal to state/mainnet exits with code 4 BEFORE writing
    const travProc = spawnSync(
      process.execPath,
      [RECORDER_CLI_PATH, "--sample", "--out", "../../../state/mainnet/ARMED"],
      { env: { ...process.env, SOL_JITO_LIVE_ARMED: "0" }, encoding: "utf8" },
    );
    assert.equal(travProc.status, 4);

    // 4. Drift account CLI input exits with code 3 BEFORE network I/O
    const driftProc = spawnSync(
      process.execPath,
      [RECORDER_CLI_PATH, "--accounts", DRIFT_PROGRAM_ID, "--out", path.join(relPrefix, "drift.v1.json")],
      { env: { ...process.env, SOL_JITO_LIVE_ARMED: "0" }, encoding: "utf8" },
    );
    assert.equal(driftProc.status, 3);
    assert.equal(fs.existsSync(path.join(DEFAULT_REPLAY_DIR, relPrefix, "drift.v1.json")), false);
  } finally {
    fs.rmSync(absDir, { recursive: true, force: true });
  }
});

test("tickToSqrtPriceX64 is strictly monotonic across the full CLMM tick range", () => {
  const ticks = [-443636, -50000, -128, -64, -1, 0, 1, 64, 128, 31220, 50000, 443636];
  assert.equal(tickToSqrtPriceX64(0), 1n << 64n);
  for (let i = 1; i < ticks.length; i++) {
    assert.ok(
      tickToSqrtPriceX64(ticks[i]) > tickToSqrtPriceX64(ticks[i - 1]),
      `Expected tickToSqrtPriceX64(${ticks[i]}) > tickToSqrtPriceX64(${ticks[i - 1]})`,
    );
  }
});
