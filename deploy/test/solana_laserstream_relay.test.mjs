/**
 * Offline unit & integration test suite for Wave 27 — PR 5:
 *   - deploy/solana_laserstream_relay.mjs
 *   - deploy/benchmark_solana_relay.mjs
 *
 * Run:
 *   node --test deploy/test/solana_laserstream_relay.test.mjs
 *
 * Note: apex/security_audit.py scans deploy/test/, so every secret-shaped fixture below is
 * assembled dynamically at runtime via join()/repeat() — zero hardcoded secret literals exist.
 */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, it } from "node:test";
import { fileURLToPath } from "node:url";

import {
  DRIFT_PROGRAM_ID,
  EXIT,
  LIVE_BROADCAST_CAPABLE,
  LiveArmViolationError,
  RELAY_STATUS_SCHEMA,
  SOL_DELTA_SCHEMA,
  SYSVAR_CLOCK_PUBKEY,
  SharedAccountStateCache,
  SolanaLaserstreamRelay,
  checkSlotLiveness,
  createReplayTransport,
  createYellowstoneStreamTransport,
  decodeSolanaAccount,
  enforceRelayDisarmed,
  redactRelaySecrets,
  scrubRelayDeep,
} from "../solana_laserstream_relay.mjs";
import {
  BENCHMARK_SCHEMA,
  INTEL_SNAPSHOT_SCHEMA,
  SHADOW_SCHEDULE_PRESETS_SEC,
  VPS_SHADOW_PROFILES,
  assertIntelSnapshotSafe,
  buildSolanaSpeedStackIntelSnapshot,
  computeKaminoFlashFeeLamports,
  computeMarginFiBonusCutUsdMicros,
  computeQueueDepthSlope,
  intelCanonicalJson,
  parseBenchmarkCliArgs,
  probeStaleSlotDiscard,
  runSolanaRelayBenchmark,
  toGateQueueSamples,
} from "../benchmark_solana_relay.mjs";
import { verifyGoldenReplayFixture } from "../../sol_jito_bot/account_replay.mjs";
import { runOnce as runMemeJitoOnce, sampleFrames as memeSampleFrames } from "../../meme_jito_bot/meme_jito_runner.mjs";
import { parseFeedJson } from "../../meme_jito_bot/meme_rpc_jito.mjs";
import { evaluateLstClmmArb } from "../../sol_jito_bot/lst_clmm_scanner.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BENCH_CLI = path.resolve(HERE, "..", "benchmark_solana_relay.mjs");
const RELAY_CLI = path.resolve(HERE, "..", "solana_laserstream_relay.mjs");

// Runtime-assembled synthetic secrets (never contiguous literals in source)
const j = (...parts) => parts.join("");
const SYN_HEX64 = j("0x", "ab".repeat(32));
const SYN_BEARER = j("Bear", "er ", "Q".repeat(24));
const SYN_BASIC = j("Bas", "ic ", "YWJjZGVmZ2hpamtsbW5vcA==");
const SYN_SK = j("sk", "-proj-", "Z".repeat(28));
const SYN_HELIUS_URL = j("https://mainnet.hel", "ius-rpc.com/?api-key=", "H".repeat(24));
const SYN_GRPC_URL = j("grpcs://user:pass", "@yellowstone.example/stream?x-token=", "Y".repeat(24));
const SYN_X_TOKEN = j("x-tok", "en: ", "X".repeat(24));
const SYN_BASE58_PRIV = "5".repeat(88);
const SYN_KEYPAIR_ARR = `[${Array.from({ length: 64 }, (_, i) => (i * 3 + 7) % 256).join(",")}]`;
const SYN_RAW_PARTS = [
  SYN_HEX64,
  "Q".repeat(24),
  "YWJjZGVmZ2hpamtsbW5vcA==",
  SYN_SK,
  "H".repeat(24),
  "Y".repeat(24),
  "X".repeat(24),
  SYN_BASE58_PRIV,
];

const tmpDirs = [];
function mkTmp(prefix = "apex-sol-relay-") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tmpDirs.push(dir);
  return dir;
}

function cleanEnv(extra = {}) {
  const out = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (!/ARMED$/i.test(k)) out[k] = v;
  }
  return { ...out, SOL_JITO_LIVE_ARMED: "0", MEME_JITO_LIVE_ARMED: "0", SOL_RELAY_LIVE_ARMED: "0", ...extra };
}

function buildOrcaWhirlpoolBuf({ tickSpacing = 64, feeRate = 400, protocolFee = 1300, liq = 9_000_000_000n, tick = 42 } = {}) {
  const buf = Buffer.alloc(128);
  buf.writeUInt16LE(tickSpacing, 41);
  buf.writeUInt16LE(feeRate, 45);
  buf.writeUInt16LE(protocolFee, 47);
  buf.writeBigUInt64LE(liq, 49);
  buf.writeBigUInt64LE(0n, 57);
  buf.writeBigUInt64LE(500_000_000n, 65);
  buf.writeBigUInt64LE(1n, 73);
  buf.writeInt32LE(tick, 81);
  return buf;
}

function buildClockBuf(slot, unixSec) {
  const buf = Buffer.alloc(40);
  buf.writeBigUInt64LE(slot, 0);
  buf.writeBigInt64LE(unixSec - 10_000n, 8);
  buf.writeBigUInt64LE(715n, 16);
  buf.writeBigUInt64LE(716n, 24);
  buf.writeBigInt64LE(unixSec, 32);
  return buf;
}

after(() => {
  for (const dir of tmpDirs) {
    try {
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 50 });
    } catch {
      /* best effort */
    }
  }
});

// ------------------------------------------------------------------------------------------------------------------
// 1. SharedAccountStateCache: Single-Hash-on-Write, Monotonic Slot & VersionId
// ------------------------------------------------------------------------------------------------------------------
describe("SharedAccountStateCache", () => {
  it("computes dataSha256 once on write and never re-hashes on reads or unchanged slot refreshes", () => {
    let hashCalls = 0;
    const spyHash = (buf) => {
      hashCalls++;
      return crypto.createHash("sha256").update(buf).digest("hex");
    };

    let now = 1_800_000_000_000;
    const cache = new SharedAccountStateCache({ hashFn: spyHash, nowFn: () => now });
    const orcaOwner = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";
    const poolAddr = "OrcaPoolSharedCache1111111111111111111111111";
    const buf1 = buildOrcaWhirlpoolBuf({ tick: 10 });

    const r1 = cache.upsert({ address: poolAddr, owner: orcaOwner, slot: 310_000_100n, data: buf1, lamports: 5_000_000n });
    assert.equal(r1.accepted, true);
    assert.equal(r1.contentChanged, true);
    assert.equal(r1.entry.versionId, 1n);
    assert.equal(r1.entry.contentVersionId, 1n);
    assert.equal(typeof r1.entry.versionId, "bigint");
    assert.equal(hashCalls, 1);

    // 25 reads across get / getSnapshot / getDataSha256 / getMultiple -> ZERO extra hashes
    for (let i = 0; i < 25; i++) {
      const snap = cache.getSnapshot(poolAddr);
      assert.equal(snap.dataSha256, r1.entry.dataSha256);
      assert.equal(snap.data, buf1); // shared buffer reference, zero duplication
      assert.equal(cache.getDataSha256(poolAddr), r1.entry.dataSha256);
    }
    assert.equal(cache.getMultiple([poolAddr]).length, 1);
    assert.equal(hashCalls, 1);

    // Slot-only refresh with byte-identical copy -> ZERO re-hash, same Buffer ref, versionId advances
    now += 400;
    const r2 = cache.upsert({
      address: poolAddr,
      owner: orcaOwner,
      slot: 310_000_101n,
      data: Buffer.from(buf1),
      lamports: 5_000_000n,
    });
    assert.equal(r2.accepted, true);
    assert.equal(r2.duplicate, false);
    assert.equal(r2.contentChanged, false);
    assert.equal(r2.entry.slot, 310_000_101n);
    assert.equal(r2.entry.versionId, 2n);
    assert.equal(r2.entry.contentVersionId, 1n);
    assert.equal(r2.entry.dataSha256, r1.entry.dataSha256);
    assert.equal(r2.entry.data, buf1);
    assert.equal(hashCalls, 1);

    // Same-slot duplicate delivery -> idempotent, ZERO re-hash, versionId unchanged
    const rDup = cache.upsert({
      address: poolAddr,
      owner: orcaOwner,
      slot: 310_000_101n,
      data: Buffer.from(buf1),
      lamports: 5_000_000n,
    });
    assert.equal(rDup.accepted, true);
    assert.equal(rDup.duplicate, true);
    assert.equal(rDup.entry.versionId, 2n);
    assert.equal(hashCalls, 1);

    // Genuine mutation at newer slot -> computes SHA-256 exactly ONCE more
    now += 400;
    const buf2 = buildOrcaWhirlpoolBuf({ tick: 99 });
    const r3 = cache.upsert({ address: poolAddr, owner: orcaOwner, slot: 310_000_102n, data: buf2, lamports: 5_000_000n });
    assert.equal(r3.accepted, true);
    assert.equal(r3.contentChanged, true);
    assert.equal(r3.entry.versionId, 3n);
    assert.equal(r3.entry.contentVersionId, 2n);
    assert.notEqual(r3.entry.dataSha256, r1.entry.dataSha256);
    assert.equal(r3.entry.decoded.tickCurrentIndex, 99);
    assert.equal(hashCalls, 2);
  });

  it("strictly rejects monotonic slot regressions and lower same-slot writeVersions", () => {
    const cache = new SharedAccountStateCache();
    const owner = "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK";
    const addr = "RaydiumPoolMonotonic111111111111111111111111";

    const ok1 = cache.upsert({
      address: addr,
      owner,
      slot: 310_000_500n,
      writeVersion: 10n,
      data: Buffer.from("state-slot-500"),
    });
    assert.equal(ok1.accepted, true);

    // Older slot MUST be rejected fail-closed without overwriting cache
    const reg = cache.upsert({
      address: addr,
      owner,
      slot: 310_000_499n,
      writeVersion: 99n,
      data: Buffer.from("stale-slot-499"),
    });
    assert.equal(reg.accepted, false);
    assert.equal(reg.reason, "SLOT_REGRESSION");
    assert.equal(reg.currentSlot, 310_000_500n);
    assert.equal(reg.rejectedSlot, 310_000_499n);
    assert.equal(cache.getSlot(addr), 310_000_500n);
    assert.equal(cache.get(addr).dataSha256, ok1.entry.dataSha256);

    // Same slot with lower writeVersion MUST also be rejected
    const wvReg = cache.upsert({
      address: addr,
      owner,
      slot: 310_000_500n,
      writeVersion: 9n,
      data: Buffer.from("stale-write-version"),
    });
    assert.equal(wvReg.accepted, false);
    assert.equal(wvReg.reason, "WRITE_VERSION_REGRESSION");
    assert.equal(cache.getStats().slotRegressionsRejected, 1);
    assert.equal(cache.getStats().writeVersionRegressionsRejected, 1);
  });

  it("tracks slot-liveness heartbeat strictly separate from wall-clock receipt time", () => {
    let now = 1_800_000_000_000;
    const cache = new SharedAccountStateCache({
      maxSlotLag: 10n,
      maxSlotSilenceMs: 10_000,
      maxWallSilenceMs: 10_000,
      clockMaxAgeMs: 2_500,
      nowFn: () => now,
    });

    // No slot yet -> fail closed
    assert.equal(cache.checkSlotLiveness().reason, "NO_SLOT_OBSERVED");

    // Seed SysvarClock and a normal pool at slot 310_000_100
    cache.upsert({
      address: SYSVAR_CLOCK_PUBKEY,
      owner: SYSVAR_CLOCK_PUBKEY,
      slot: 310_000_100n,
      data: buildClockBuf(310_000_100n, BigInt(Math.floor(now / 1000))),
      receivedAtMs: now,
    });
    const poolAddr = "OrcaPoolLiveness1111111111111111111111111111";
    cache.upsert({
      address: poolAddr,
      owner: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
      slot: 310_000_100n,
      data: buildOrcaWhirlpoolBuf(),
      receivedAtMs: now,
    });

    const healthy = cache.checkSlotLiveness({ nowMs: now + 500, referenceSlot: 310_000_105n });
    assert.equal(healthy.ok, true);
    assert.equal(healthy.clockSeparated, true);
    assert.equal(healthy.slotLag, 5n);
    assert.equal(healthy.streamAlive, true);
    assert.equal(healthy.slotAdvancing, true);

    // Simulate live transport emitting frozen-slot heartbeats for 12s:
    // wallReceiptAgeMs stays tiny (100ms), yet chain slot stalled -> SLOT_STALLED!
    for (let s = 1; s <= 12; s++) {
      now += 1_000;
      cache.recordHeartbeat({ slot: 310_000_100n, receivedAtMs: now });
    }
    const stalled = cache.checkSlotLiveness({ nowMs: now + 100 });
    assert.equal(stalled.ok, false);
    assert.equal(stalled.reason, "SLOT_STALLED");
    assert.equal(stalled.streamAlive, true);
    assert.equal(stalled.slotAdvancing, false);
    assert.equal(stalled.wallReceiptAgeMs, 100);
    assert.equal(stalled.slotAdvanceAgeMs, 12_100);

    // Advance slot -> liveness recovers; SysvarClock still enforces strict 2.5s wall budget
    now += 400;
    cache.recordHeartbeat({ slot: 310_000_101n, receivedAtMs: now });
    assert.equal(cache.checkSlotLiveness({ nowMs: now + 100 }).ok, true);
    assert.equal(cache.checkSlotLiveness({ nowMs: now + 100, address: poolAddr }).ok, true);
    assert.equal(cache.checkSlotLiveness({ nowMs: now + 100, address: SYSVAR_CLOCK_PUBKEY }).reason, "CLOCK_STALE");

    // Reference RPC slot lag > maxSlotLag -> SLOT_LAG_EXCEEDED
    assert.equal(
      cache.checkSlotLiveness({ nowMs: now + 100, referenceSlot: 310_000_120n }).reason,
      "SLOT_LAG_EXCEEDED",
    );

    // Complete stream silence past maxWallSilenceMs -> STREAM_SILENT
    assert.equal(cache.checkSlotLiveness({ nowMs: now + 15_000 }).reason, "STREAM_SILENT");

    // Standalone helper sanity check
    const direct = checkSlotLiveness({ headSlot: 500n, lastSlotAdvanceAtMs: 1_000, lastReceiptAtMs: 1_000 }, { nowMs: 1_200, referenceSlot: 499n });
    assert.equal(direct.ok, false);
    assert.equal(direct.reason, "FUTURE_SLOT_SKEW");
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 2. Drift Fail-Closed Rejection
// ------------------------------------------------------------------------------------------------------------------
describe("Drift fail-closed exclusion", () => {
  it("drops all Drift program/account updates and meme frames fail-closed before cache or fan-out", () => {
    const tmp = mkTmp("apex-drift-");
    const relay = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      memeFeedPath: path.join(tmp, "feed.jsonl"),
      env: cleanEnv(),
    });

    const solReceived = [];
    const memeReceived = [];
    relay.subscribeSolJito((d) => solReceived.push(d));
    relay.subscribeMemeJito((f) => memeReceived.push(f));

    // Direct Drift program owner
    const r1 = relay.ingestAccountUpdate({
      address: "DriftUserAccount1111111111111111111111111111",
      owner: DRIFT_PROGRAM_ID,
      slot: 310_000_200n,
      data: Buffer.from([1, 2, 3]),
    });
    assert.equal(r1.accepted, false);
    assert.equal(r1.blocked, true);
    assert.equal(r1.reason, "BLOCKED_PROTOCOL_DRIFT");

    // Drift program ID as address or protocol variant in decoded metadata
    const r2 = relay.enqueueAccountUpdate({
      address: DRIFT_PROGRAM_ID,
      owner: "11111111111111111111111111111111",
      slot: 310_000_201n,
      data: Buffer.from([4, 5]),
    });
    assert.equal(r2.enqueued, false);
    assert.equal(r2.reason, "BLOCKED_PROTOCOL_DRIFT");

    const r3 = relay.ingestAccountUpdate({
      address: "DisguisedVault111111111111111111111111111111",
      owner: "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD",
      slot: 310_000_202n,
      data: Buffer.from([6, 7]),
      decoded: { protocol: "drift_v2" },
    });
    assert.equal(r3.accepted, false);
    assert.equal(r3.reason, "BLOCKED_PROTOCOL_DRIFT");

    // Drift decode direct call throws BlockedProtocolError
    assert.throws(
      () => decodeSolanaAccount({ address: "A", owner: DRIFT_PROGRAM_ID, data: Buffer.alloc(16) }),
      /Drift/i,
    );

    // Drift-tagged meme frame dropped fail-closed
    const m1 = relay.ingestMemeFrame({
      launch: {
        kind: "launch",
        ref: "drift-launch",
        at: { slot: 310_000_200, ms: 1_800_000_000_000, index: 0 },
        chain: "solana",
        venue: "drift_v2",
        asset: "mint",
        deployer: "dev",
        supply: "1000",
        earlierSuccess: true,
        socialsPresent: true,
        metadataBps: "9000",
      },
      decision: { slot: 310_000_200, ms: 1_800_000_000_010, index: 0 },
      events: [],
      complete: true,
    });
    assert.equal(m1.ok, false);
    assert.equal(m1.reason, "BLOCKED_PROTOCOL_DRIFT");

    assert.equal(relay.cache.size, 0);
    assert.equal(solReceived.length, 0);
    assert.equal(memeReceived.length, 0);
    assert.equal(fs.existsSync(path.join(tmp, "feed.jsonl")), false);
    assert.ok(relay.getStatus().fanOut.driftDroppedTotal >= 4);
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 3. Dual-Bot Fan-Out: sol_jito_bot + meme_jito_bot (exact feed.jsonl integration)
// ------------------------------------------------------------------------------------------------------------------
describe("Dual-bot fan-out (sol_jito_bot + meme_jito_bot feed.jsonl)", () => {
  it("fans out shared single-hash account deltas to 3 sol_jito subscribers and exact feed.jsonl to meme_jito_runner", async () => {
    const tmp = mkTmp("apex-dual-fanout-");
    const memeDir = path.join(tmp, "meme_state");
    const feedPath = path.join(memeDir, "feed.jsonl");

    let hashCalls = 0;
    const sharedCache = new SharedAccountStateCache({
      hashFn: (buf) => {
        hashCalls++;
        return crypto.createHash("sha256").update(buf).digest("hex");
      },
    });

    const sampleMeme = memeSampleFrames();
    const orcaBuf = buildOrcaWhirlpoolBuf({ tick: 77 });
    const frames = [
      {
        kind: "account",
        payload: {
          address: "OrcaJitoSolPool11111111111111111111111111111",
          owner: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
          slot: 310_000_101n,
          lamports: 10_000_000n,
          data: orcaBuf,
          decoded: {
            opportunityId: "dual-jitosol-001",
            lstSymbol: "JitoSOL",
            dexVenue: "orca_whirlpool",
            flashProvider: "klend",
            sanctumVenue: "sanctum_infinity",
            borrowSolLamports: 200_000_000_000n,
            sanctumNavSolPerLst: 1_162_000_000n,
            dexSpotSolPerLst: 1_157_800_000n,
            sanctumFeeBp: 4n,
            dexFeeBp: 4n,
            priceImpactBp: 6n,
            slippageBufferBp: 3n,
          },
        },
      },
      // Slot-only refresh (identical bytes -> zero extra hash!)
      {
        kind: "account",
        payload: {
          address: "OrcaJitoSolPool11111111111111111111111111111",
          owner: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
          slot: 310_000_102n,
          lamports: 10_000_000n,
          data: Buffer.from(orcaBuf),
        },
      },
      // Full 4-frame meme_jito_bot lifecycle (launch -> entry fill -> 2x half exit -> dev sell close)
      ...sampleMeme.map((payload) => ({ kind: "meme", payload })),
    ];

    const relay = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      memeFeedPath: feedPath,
      cache: sharedCache,
      transport: createReplayTransport({ frames }),
      env: cleanEnv(),
    });

    // Attach 3 independent sol_jito consumers reading from the SINGLE shared cache
    const subA = [];
    const subB = [];
    const subC = [];
    relay.subscribeSolJito((d) => subA.push(d), { categories: ["clmm"] });
    relay.subscribeSolJito((d) => subB.push(d), { venues: ["orca_whirlpool"] });
    relay.subscribeSolJito((d) => subC.push(d));

    const memeSeen = [];
    relay.subscribeMemeJito((frame, line) => memeSeen.push({ frame, line }));

    const startRes = await relay.start();
    assert.equal(startRes.ok, true);
    await relay.stop();

    // 1. Verify 3 sol_jito subscribers received exact same shared delta, single SHA-256 computation!
    assert.equal(hashCalls, 1);
    assert.equal(subA.length, 2);
    assert.equal(subB.length, 2);
    assert.equal(subC.length, 2);
    assert.equal(subA[0].schema, SOL_DELTA_SCHEMA);
    assert.equal(subA[0].dataSha256, subB[0].dataSha256);
    assert.equal(subA[0].data, subC[0].data); // zero 3x buffer duplication
    assert.equal(subA[0].versionId, 1n);
    assert.equal(subA[1].versionId, 2n);
    assert.equal(subA[1].contentChanged, false);

    // Verify sol_jito_bot LST/CLMM evaluator directly consumes the decoded delta
    const arb = evaluateLstClmmArb(
      { ...subA[0].decoded, sanctumSlot: subA[0].slot, dexSlot: subA[0].slot, currentSlot: 310_000_102n },
      { tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n },
    );
    assert.equal(arb.executable, true);
    assert.equal(arb.revertTipBurnLamports, 0n);

    // 2. Verify meme_jito_bot atomic feed.jsonl lines pass strict parseFeedJson AND execute end-to-end
    //    inside the real meme_jito_bot/meme_jito_runner.mjs::runOnce()!
    assert.equal(memeSeen.length, 4);
    const rawLines = fs.readFileSync(feedPath, "utf8").trim().split("\n");
    assert.equal(rawLines.length, 4);
    for (const line of rawLines) {
      assert.doesNotThrow(() => parseFeedJson(line));
    }

    const runnerStatus = await runMemeJitoOnce({
      stateDir: memeDir,
      feedPath,
      env: { MEME_JITO_LIVE_ARMED: "0" },
    });
    assert.equal(runnerStatus.mode, "shadow");
    assert.equal(runnerStatus.sequence, 4);
    assert.equal(runnerStatus.openCount, 0);
    assert.equal(runnerStatus.pendingCount, 0);

    const tape = fs
      .readFileSync(path.join(memeDir, "tape.jsonl"), "utf8")
      .trim()
      .split("\n")
      .map((l) => JSON.parse(l));
    assert.equal(tape.length, 4);
    assert.ok(tape[0].actions.some((a) => a.kind === "entry_intent"));
    assert.ok(tape[1].actions.some((a) => a.kind === "entry_fill"));
    assert.ok(tape[2].actions.some((a) => a.reason === "take_profit"));
    assert.ok(tape[3].actions.some((a) => a.kind === "exit_fill" && a.closed === true));

    // Verify regressing meme watermark is rejected fail-closed
    const regRelay = new SolanaLaserstreamRelay({ root: tmp, stateRoot: tmp, env: cleanEnv() });
    assert.equal(regRelay.ingestMemeFrame(sampleMeme[1]).ok, true);
    const regressed = regRelay.ingestMemeFrame(sampleMeme[0]);
    assert.equal(regressed.ok, false);
    assert.equal(regressed.reason, "DECISION_TIME_REGRESSION");
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 4. Secret Redaction
// ------------------------------------------------------------------------------------------------------------------
describe("Secret redaction", () => {
  it("scrubs RPC/gRPC URLs, x-token, Bearer/Basic, sk-, hex64, base58 private keys, and keypair arrays everywhere", async () => {
    const dirty = [
      `rpc=${SYN_HELIUS_URL}`,
      `grpc=${SYN_GRPC_URL}`,
      SYN_X_TOKEN,
      `Authorization: ${SYN_BEARER}`,
      `Proxy-Authorization: ${SYN_BASIC}`,
      `key=${SYN_SK}`,
      `priv=${SYN_HEX64}`,
      `sol=${SYN_BASE58_PRIV}`,
      `kp=${SYN_KEYPAIR_ARR}`,
    ].join(" ; ");

    const cleaned = redactRelaySecrets(dirty);
    for (const secret of SYN_RAW_PARTS) {
      assert.equal(cleaned.includes(secret), false, `Secret leaked into redacted output: ${secret.slice(0, 8)}`);
    }
    assert.equal(cleaned.includes("[7,10,13,"), false);
    // Hostname preserved without token/path
    assert.ok(cleaned.includes("helius-rpc.com"));
    assert.ok(cleaned.includes("yellowstone.example"));

    // Legitimate 44-char Solana program IDs & SHA-256 under safe key survive scrubRelayDeep
    const deep = scrubRelayDeep({
      programId: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
      dataSha256: "a".repeat(64),
      xToken: "X".repeat(24),
      laserstreamApiKey: "H".repeat(24),
      endpoint: SYN_GRPC_URL,
      seed: 20261129,
    });
    assert.equal(deep.programId, "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc");
    assert.equal(deep.dataSha256, "a".repeat(64));
    assert.equal(deep.xToken, "[REDACTED]");
    assert.equal(deep.laserstreamApiKey, "[REDACTED]");
    assert.equal(deep.endpoint.includes("Y".repeat(12)), false);
    assert.equal(deep.seed, 20261129);

    // Transport error containing raw x-token & URL is scrubbed before escaping
    const transport = createYellowstoneStreamTransport({
      endpoint: SYN_GRPC_URL,
      xToken: "X".repeat(24),
      streamFactory: async () => {
        throw new Error(`connect failed ${SYN_GRPC_URL} ${SYN_X_TOKEN} ${SYN_BEARER}`);
      },
    });
    await assert.rejects(
      () => transport.connect({ onAccount() {}, onMemeFrame() {}, onHeartbeat() {} }),
      (err) => {
        for (const secret of ["Y".repeat(24), "X".repeat(24), "Q".repeat(24)]) {
          assert.equal(err.message.includes(secret), false);
        }
        return true;
      },
    );
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 5. Disarmed Guard, GLOBAL_HALT Clean Shutdown & Bounded Queue Backpressure
// ------------------------------------------------------------------------------------------------------------------
describe("Disarmed posture, GLOBAL_HALT shutdown & bounded backpressure", () => {
  it("refuses any non-0 arming flag before transport or I/O", () => {
    for (const key of ["SOL_JITO_LIVE_ARMED", "MEME_JITO_LIVE_ARMED", "SOL_RELAY_LIVE_ARMED"]) {
      assert.throws(() => enforceRelayDisarmed(cleanEnv({ [key]: "1" })), LiveArmViolationError);
    }
    assert.equal(enforceRelayDisarmed(cleanEnv()).liveBroadcastCapable, false);
    assert.equal(LIVE_BROADCAST_CAPABLE, false);
  });

  it("stops cleanly on GLOBAL_HALT (both pre-existing and mid-run) and fails closed on probe error", async () => {
    const tmp = mkTmp("apex-halt-");
    const globalHaltPath = path.join(tmp, "GLOBAL_HALT");

    // 1. Pre-existing GLOBAL_HALT blocks connect
    fs.writeFileSync(globalHaltPath, "OWNER_HALT\n");
    let connectCalls = 0;
    const preHalted = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      transport: {
        async connect() {
          connectCalls++;
        },
        async disconnect() {},
      },
      env: cleanEnv(),
    });
    const res1 = await preHalted.start();
    assert.equal(res1.halted, true);
    assert.equal(res1.exitCode, EXIT.GLOBAL_HALT);
    assert.equal(connectCalls, 0);
    assert.equal(preHalted.getStatus().state, "GLOBAL_HALTED");
    fs.unlinkSync(globalHaltPath);

    // 2. Mid-run GLOBAL_HALT disconnects transport & drops subsequent updates
    let disconnected = false;
    const relay = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      haltPollMs: 25,
      transport: {
        async connect() {},
        async disconnect() {
          disconnected = true;
        },
      },
      env: cleanEnv(),
    });
    const started = await relay.start();
    assert.equal(started.ok, true);
    assert.equal(relay.getStatus().schema, RELAY_STATUS_SCHEMA);

    fs.writeFileSync(globalHaltPath, "MID_RUN_HALT\n");
    const dropped = relay.ingestAccountUpdate({
      address: "PoolAfterHalt1111111111111111111111111111111",
      owner: "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
      slot: 310_000_300n,
      data: buildOrcaWhirlpoolBuf(),
    });
    assert.equal(dropped.accepted, false);
    assert.equal(dropped.reason, "GLOBAL_HALT");
    assert.equal(relay.state, "GLOBAL_HALTED");
    await relay.stop();
    assert.equal(disconnected, true);

    // 3. Probe error (e.g. EIO) fails closed as halted
    const eioRelay = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      probe: () => ({ present: true, error: "EIO" }),
      env: cleanEnv(),
    });
    assert.equal(eioRelay.checkGlobalHalt().halted, true);
    assert.equal(eioRelay.checkGlobalHalt().reason, "GLOBAL_HALT_PROBE_EIO");
  });

  it("enforces bounded queue coalescing and backpressure drop accounting", () => {
    const tmp = mkTmp("apex-bp-");
    const relay = new SolanaLaserstreamRelay({
      root: tmp,
      stateRoot: tmp,
      maxQueueDepth: 3,
      env: cleanEnv(),
    });
    const owner = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc";

    // Enqueue 5 distinct accounts into capacity-3 queue + 1 coalesced newer slot on account 3
    for (let i = 1; i <= 5; i++) {
      relay.enqueueAccountUpdate({
        address: `PoolBP${i}111111111111111111111111111111111111`,
        owner,
        slot: BigInt(310_000_100 + i),
        data: Buffer.from([i]),
      });
    }
    const coalesced = relay.enqueueAccountUpdate({
      address: "PoolBP5111111111111111111111111111111111111",
      owner,
      slot: 310_000_110n,
      data: Buffer.from([99]),
    });
    assert.equal(coalesced.coalesced, true);
    assert.equal(relay.currentQueueDepth, 3);

    const status = relay.getStatus();
    assert.equal(status.backpressure.droppedBackpressureTotal, 2);
    assert.equal(status.backpressure.coalescedTotal, 1);
    assert.equal(status.backpressure.maxQueueDepthObserved, 3);

    const drained = relay.drainQueue(10);
    assert.equal(drained.processed, 3);
    assert.equal(drained.remaining, 0);
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 6. Benchmark Harness: apex.solana_relay_benchmark.v1, Kamino mulDivUp, MarginFi, Jito tip_floor, RSS < 500 MB
// ------------------------------------------------------------------------------------------------------------------
describe("Benchmark harness (apex.solana_relay_benchmark.v1)", () => {
  it("uses exact ceiling rounding (mulDivUp) for Kamino flash fee and MarginFi bonus cut", () => {
    assert.equal(computeKaminoFlashFeeLamports(1n, 1n), 1n); // ceil(1 * 1 / 10000) = 1
    assert.equal(computeKaminoFlashFeeLamports(10_000n, 1n), 1n);
    assert.equal(computeKaminoFlashFeeLamports(10_001n, 1n), 2n);
    assert.equal(computeKaminoFlashFeeLamports(0n, 1n), 0n);

    assert.equal(computeMarginFiBonusCutUsdMicros(101n, 5_000n), 51n); // ceil(101 * 5000 / 10000) = 51
    assert.equal(computeMarginFiBonusCutUsdMicros(100n, 5_000n), 50n);

    const flat = computeQueueDepthSlope([
      { elapsedSec: 0, depth: 32 },
      { elapsedSec: 0.5, depth: 4 },
      { elapsedSec: 1.0, depth: 0 },
    ]);
    assert.equal(flat.stable, true);
    assert.equal(flat.nonDivergent, true);
    assert.ok(flat.slopePerSec < 0);
  });

  it("produces deterministic apex.solana_relay_benchmark.v1 metrics with peakRssMb < 500 and real fee filtering", async () => {
    const tmp = mkTmp("apex-bench-");
    const opts = {
      mode: "offline-bench",
      durationSec: 1,
      seed: 20261129,
      poolCount: 64,
      targetEventsPerSec: 1_000,
      root: tmp,
      stateRoot: tmp,
      env: cleanEnv(),
    };

    const r1 = await runSolanaRelayBenchmark(opts);
    const r2 = await runSolanaRelayBenchmark(opts);

    assert.equal(r1.schema, BENCHMARK_SCHEMA);
    assert.equal(r1.state, "PASS");
    assert.equal(r1.disarmed, true);
    assert.equal(r1.liveBroadcastCapable, false);
    assert.equal(r1.broadcastsAttempted, 0);
    assert.equal(r1.seed, 20261129);

    // Deterministic count parity across runs with same seed
    assert.deepEqual(r1.opportunities, r2.opportunities);
    assert.deepEqual(r1.poolCoverage, r2.poolCoverage);
    assert.deepEqual(r1.simulation, r2.simulation);

    // Decision latency via hrtime.bigint
    assert.equal(r1.decisionLatencyMs.clock, "hrtime.bigint");
    assert.ok(r1.decisionLatencyMs.samples >= 900);
    assert.ok(r1.decisionLatencyMs.p50Ms >= 0);
    assert.ok(r1.decisionLatencyMs.p95Ms >= r1.decisionLatencyMs.p50Ms);
    assert.ok(r1.decisionLatencyMs.p99Ms >= r1.decisionLatencyMs.p95Ms);

    // Queue depth stability (slope <= 0, zero overflow)
    assert.equal(r1.queueStability.stable, true);
    assert.equal(r1.queueStability.nonDivergent, true);
    assert.equal(r1.queueStability.overflowDrops, 0);
    assert.ok(r1.queueStability.slopePerSec <= 0);

    // Unique quoteable pool coverage across all 7 verified venues, 0 Drift executed
    assert.equal(r1.poolCoverage.catalogPoolsCount, 64);
    assert.equal(r1.poolCoverage.uniqueQuoteablePoolsCount, 64);
    assert.equal(r1.poolCoverage.coverageRatio, 1);
    for (const venue of ["orca_whirlpool", "raydium_clmm", "meteora_dlmm", "phoenix", "klend", "marginfi", "save"]) {
      assert.ok((r1.poolCoverage.byVenue[venue] ?? 0) > 0, `expected coverage for venue ${venue}`);
    }
    assert.ok(r1.poolCoverage.driftBlockedCount > 0);
    assert.equal(r1.poolCoverage.driftExecutedCount, 0);

    // Peak RSS strictly below 500 MB target
    assert.equal(r1.memory.rssTargetMb, 500);
    assert.equal(r1.memory.rssWithinTarget, true);
    assert.ok(r1.memory.peakRssMb > 0 && r1.memory.peakRssMb < 500);

    // Single-hash-on-write invariant verified across full benchmark
    assert.equal(r1.sharedCache.hashComputations, r1.sharedCache.writesNew + r1.sharedCache.writesContentChanged);
    assert.ok(r1.sharedCache.hashCacheHits > 0);
    assert.ok(r1.sharedCache.slotRegressionsRejected > 0);

    // Gross vs net opportunity waterfall after Kamino mulDivUp + MarginFi + Jito tip_floor
    assert.equal(r1.opportunities.kaminoRoundingMode, "mulDivUp");
    assert.ok(r1.opportunities.grossPositiveCount > r1.opportunities.netPositiveAfterJitoTipFloorCount);
    assert.ok(r1.opportunities.netPositiveAfterJitoTipFloorCount > 0);
    assert.ok(BigInt(r1.opportunities.feeBreakdownLamports.totalKaminoFlashFeeLamports) > 0n);
    assert.ok(BigInt(r1.opportunities.feeBreakdownLamports.totalMarginFiProtocolCutLamports) > 0n);
    assert.ok(BigInt(r1.opportunities.feeBreakdownLamports.totalJitoTipLamports) > 0n);
    assert.equal(r1.opportunities.feeBreakdownLamports.revertTipBurnLamports, "0");

    // Unsigned simulateTransaction pass rate
    assert.equal(r1.simulation.unsignedOnly, true);
    assert.equal(r1.simulation.sigVerify, false);
    assert.equal(r1.simulation.broadcastsAttempted, 0);
    assert.equal(r1.simulation.attempted, r1.opportunities.netPositiveAfterJitoTipFloorCount);
    assert.ok(r1.simulation.passRate > 0.7 && r1.simulation.passRate <= 1);

    // Dual fan-out metrics
    assert.ok(r1.dualFanOut.solJitoDeltasDelivered > 0);
    assert.ok(r1.dualFanOut.memeFramesEmitted > 0);
  });

  it("supports live-shadow mode with injectable transport & simulator and EU/NY/Tokyo 60s/1800s schedules", async () => {
    const tmp = mkTmp("apex-shadow-");
    assert.equal(SHADOW_SCHEDULE_PRESETS_SEC.canary, 60);
    assert.equal(SHADOW_SCHEDULE_PRESETS_SEC.soak, 1_800);
    for (const region of ["eu", "ny", "tokyo"]) {
      assert.ok(VPS_SHADOW_PROFILES[region].recommendedDurationsSec.includes(60));
      assert.ok(VPS_SHADOW_PROFILES[region].recommendedDurationsSec.includes(1_800));
    }

    let customSimCalls = 0;
    const report = await runSolanaRelayBenchmark({
      mode: "live-shadow",
      region: "eu",
      durationSec: 0.25,
      poolCount: 12,
      root: tmp,
      stateRoot: tmp,
      endpoint: SYN_HELIUS_URL,
      env: cleanEnv(),
      simulateTransaction: async (cand, opts) => {
        customSimCalls++;
        assert.equal(opts.sigVerify, false);
        assert.equal(cand.revertTipBurnLamports, 0n);
        return { ok: true, unsignedOnly: true, sigVerify: false, reason: "OK" };
      },
    });

    assert.equal(report.schema, BENCHMARK_SCHEMA);
    assert.equal(report.mode, "live-shadow");
    assert.equal(report.region, "eu");
    assert.equal(report.memory.rssWithinTarget, true);
    assert.equal(report.simulation.attempted, customSimCalls);
    assert.equal(report.simulation.passRate, 1);
    // Secret query param in endpoint must never appear in report JSON
    const serialized = JSON.stringify(report);
    assert.equal(serialized.includes("H".repeat(16)), false);
  });

  it("runs cleanly via CLI for both benchmark_solana_relay.mjs and solana_laserstream_relay.mjs", () => {
    const tmp = mkTmp("apex-cli-");
    const outFile = path.join(tmp, "bench.json");

    const benchRun = spawnSync(
      process.execPath,
      [BENCH_CLI, "--duration-sec", "1", "--mode", "offline-bench", "--state-root", tmp, "--output", outFile, "--json"],
      { env: cleanEnv(), encoding: "utf8", timeout: 30_000 },
    );
    assert.equal(benchRun.status, 0, benchRun.stderr);
    const parsed = JSON.parse(benchRun.stdout.trim());
    assert.equal(parsed.schema, BENCHMARK_SCHEMA);
    assert.equal(parsed.memory.rssWithinTarget, true);
    assert.ok(parsed.memory.peakRssMb < 500);
    assert.equal(fs.existsSync(outFile), true);

    // Armed CLI refusal exits 2 before any work
    const armedRun = spawnSync(
      process.execPath,
      [BENCH_CLI, "--duration-sec", "1", "--mode", "offline-bench", "--json"],
      { env: cleanEnv({ SOL_JITO_LIVE_ARMED: "1" }), encoding: "utf8", timeout: 15_000 },
    );
    assert.equal(armedRun.status, 2);

    // Relay CLI --sample smoke check
    const feedOut = path.join(tmp, "cli_feed.jsonl");
    const relayRun = spawnSync(
      process.execPath,
      [RELAY_CLI, "--sample", "--root", tmp, "--state-dir", path.join(tmp, "relay"), "--meme-feed", feedOut, "--json"],
      { env: cleanEnv(), encoding: "utf8", timeout: 15_000 },
    );
    assert.equal(relayRun.status, 0, relayRun.stderr);
    const relayStatus = JSON.parse(relayRun.stdout.trim());
    assert.equal(relayStatus.schema, RELAY_STATUS_SCHEMA);
    assert.equal(relayStatus.disarmed, true);
    assert.equal(relayStatus.fanOut.memeFramesEmitted, 1);
    assert.equal(fs.existsSync(feedOut), true);
  });
});

// ------------------------------------------------------------------------------------------------------------------
// 7. Wave 27 PR 11: `apex.solana_speed_stack.v1` intel snapshot producer (--emit-intel-snapshot)
// ------------------------------------------------------------------------------------------------------------------
describe("Intel snapshot producer (apex.solana_speed_stack.v1)", () => {
  const NOW_MS = 1_800_000_000_000;
  const DECIMAL = /^-?\d+(\.\d+)?$/;

  async function realRun(extra = {}) {
    const tmp = mkTmp("apex-intel-");
    const gateEvidence = {};
    const report = await runSolanaRelayBenchmark({
      mode: "offline-bench",
      durationSec: 1,
      seed: 20261129,
      poolCount: 64,
      root: tmp,
      stateRoot: tmp,
      env: cleanEnv(),
      gateEvidence,
      ...extra,
    });
    return { report, gateEvidence, golden: verifyGoldenReplayFixture() };
  }

  function integersOnly(value) {
    if (typeof value === "number") return Number.isSafeInteger(value);
    if (Array.isArray(value)) return value.every(integersOnly);
    if (value && typeof value === "object") return Object.values(value).every(integersOnly);
    return true;
  }

  it("builds a GO snapshot from a real run: integers + exact decimal strings, stamped, deterministic", async () => {
    const { report, gateEvidence, golden } = await realRun();
    assert.equal(golden.ok, true);
    assert.equal(gateEvidence.staleResultDiscardActive, true);
    assert.ok(gateEvidence.queueDepthSamples.length >= 3);

    const snap = buildSolanaSpeedStackIntelSnapshot(report, { nowMs: NOW_MS, gateEvidence, goldenReplay: golden });
    assert.equal(snap.schema, INTEL_SNAPSHOT_SCHEMA);
    assert.equal(snap.paper_shadow_only, true);
    assert.equal(snap.live_order_capable, false);
    assert.equal(snap.now_ms, NOW_MS);
    assert.deepEqual(snap.thirty_min_benchmark_gate, { verdict: "GO", blockers: [] });
    assert.equal(snap.golden_replay_mismatches, 0);
    assert.equal(snap.drift_executed_count, 0);
    assert.ok(snap.drift_blocked_count > 0);
    assert.equal(snap.kamino_real_flash_fee_bps, "1");
    for (const value of Object.values(snap.relay)) assert.match(value, DECIMAL);
    assert.match(snap.unsigned_sim_pass_rate_pct, DECIMAL);
    assert.deepEqual(Object.keys(snap.rust_hot_path_status).sort(), ["hl_alo", "jito_ev", "meme_shield", "solana_amm"]);
    assert.equal(Object.values(snap.rust_hot_path_status).every((s) => s === "DISABLED"), true);
    assert.equal(integersOnly(snap), true);

    // Stamped over the canonical body; re-stamping the same inputs is byte-identical.
    const { content_sha256: stamped, ...body } = snap;
    assert.equal(stamped, crypto.createHash("sha256").update(intelCanonicalJson(body), "utf8").digest("hex"));
    const again = buildSolanaSpeedStackIntelSnapshot(report, { nowMs: NOW_MS, gateEvidence, goldenReplay: golden });
    assert.equal(intelCanonicalJson(again), intelCanonicalJson(snap));
    assert.equal(intelCanonicalJson({ b: [true, null, "x"], a: 1 }), '{"a":1,"b":[true,null,"x"]}');
    assert.throws(() => intelCanonicalJson({ a: 0.5 }), RangeError);
    assert.throws(() => intelCanonicalJson({ a: "é" }), RangeError);
  });

  it("fails closed: missing golden replay throws, missing gate evidence is NO_GO, mismatches are surfaced", async () => {
    const { report, gateEvidence, golden } = await realRun();
    assert.throws(() => buildSolanaSpeedStackIntelSnapshot(report, { nowMs: NOW_MS, gateEvidence }), TypeError);
    assert.throws(() => buildSolanaSpeedStackIntelSnapshot({ ...report, schema: "other" }, { goldenReplay: golden }), TypeError);
    assert.throws(
      () => buildSolanaSpeedStackIntelSnapshot({ schema: BENCHMARK_SCHEMA, state: "GLOBAL_HALTED" }, { goldenReplay: golden }),
      RangeError,
    );
    for (const nowMs of [-1, 1.5, "1", 253_402_300_800_000]) {
      assert.throws(() => buildSolanaSpeedStackIntelSnapshot(report, { nowMs, gateEvidence, goldenReplay: golden }), RangeError);
    }

    const blind = buildSolanaSpeedStackIntelSnapshot(report, { nowMs: NOW_MS, goldenReplay: golden });
    assert.equal(blind.thirty_min_benchmark_gate.verdict, "NO_GO");
    assert.ok(blind.thirty_min_benchmark_gate.blockers.includes("queue_depth_slope_non_positive"));
    assert.ok(blind.thirty_min_benchmark_gate.blockers.includes("stale_result_discard_active"));

    const mismatched = buildSolanaSpeedStackIntelSnapshot(report, {
      nowMs: NOW_MS,
      gateEvidence,
      goldenReplay: { ...golden, ok: false, totalOutputMismatches: 2, totalDependencyDigestMismatches: 1 },
    });
    assert.equal(mismatched.golden_replay_mismatches, 3);
    assert.equal(mismatched.thirty_min_benchmark_gate.verdict, "NO_GO");
    assert.ok(mismatched.thirty_min_benchmark_gate.blockers.includes("quote_parity_zero_mismatches"));
    // A failed verification with no counted mismatch can never read as 0.
    const unclear = buildSolanaSpeedStackIntelSnapshot(report, {
      nowMs: NOW_MS,
      gateEvidence,
      goldenReplay: { ...golden, ok: false, failures: ["x"] },
    });
    assert.equal(unclear.golden_replay_mismatches, 1);

    const failedRun = buildSolanaSpeedStackIntelSnapshot(
      { ...report, state: "RSS_LIMIT_EXCEEDED" },
      { nowMs: NOW_MS, gateEvidence, goldenReplay: golden },
    );
    assert.deepEqual(failedRun.thirty_min_benchmark_gate, { verdict: "NO_GO", blockers: ["bench_not_pass"] });
    const hot = buildSolanaSpeedStackIntelSnapshot(
      { ...report, memory: { ...report.memory, peakRssBytes: 500_000_000 } },
      { nowMs: NOW_MS, gateEvidence, goldenReplay: golden },
    );
    assert.deepEqual(hot.thirty_min_benchmark_gate.blockers, ["peak_rss_below_limit"]);
  });

  it("renders exact decimals and percents with no float scaling or exponent notation", async () => {
    const { report, gateEvidence, golden } = await realRun();
    const build = (patch) =>
      buildSolanaSpeedStackIntelSnapshot(
        {
          ...report,
          decisionLatencyMs: { ...report.decisionLatencyMs, ...(patch.latency ?? {}) },
          queueStability: { ...report.queueStability, ...(patch.queue ?? {}) },
          memory: { ...report.memory, ...(patch.memory ?? {}) },
          sharedCache: { ...report.sharedCache, ...(patch.cache ?? {}) },
          simulation: { ...report.simulation, ...(patch.sim ?? {}) },
        },
        { nowMs: NOW_MS, gateEvidence, goldenReplay: golden },
      );

    const a = build({
      latency: { p50Ms: 0.0135, p95Ms: 0.1005, p99Ms: 12 },
      queue: { slopePerSec: -0.0000004 },
      memory: { peakRssMb: 312.5 },
      cache: { hashCacheHitRate: 0.2704 },
      sim: { passRate: 0.899 },
    });
    assert.deepEqual(a.relay, {
      exact_quote_cache_hit_rate_pct: "27.04",
      p50_ms: "0.0135",
      p95_ms: "0.1005",
      p99_ms: "12",
      peak_rss_mb: "312.5",
      queue_depth_slope: "0",
    });
    assert.equal(a.unsigned_sim_pass_rate_pct, "89.9");

    const b = build({ cache: { hashCacheHitRate: 1 }, sim: { passRate: 0 } });
    assert.equal(b.relay.exact_quote_cache_hit_rate_pct, "100");
    assert.equal(b.unsigned_sim_pass_rate_pct, "0");
    assert.equal(build({ sim: { passRate: 0.05 } }).unsigned_sim_pass_rate_pct, "5");
    assert.equal(build({ sim: { passRate: 0.9705 } }).unsigned_sim_pass_rate_pct, "97.05");

    for (const patch of [
      { sim: { passRate: 1.01 } },
      { sim: { passRate: Number.NaN } },
      { cache: { hashCacheHitRate: -0.1 } },
      { memory: { peakRssMb: Number.POSITIVE_INFINITY } },
      { memory: { peakRssMb: 1e12 } },
      { latency: { p50Ms: 5, p95Ms: 1, p99Ms: 9 } },
      { queue: { slopePerSec: "-1" } },
    ]) {
      assert.throws(() => build(patch), RangeError);
    }
  });

  it("never lets Kamino read as 0 bp and validates the Rust engine table", async () => {
    const { report, gateEvidence, golden } = await realRun();
    const base = { nowMs: NOW_MS, gateEvidence, goldenReplay: golden };
    assert.equal(buildSolanaSpeedStackIntelSnapshot(report, base).kamino_real_flash_fee_bps, "1");
    assert.equal(buildSolanaSpeedStackIntelSnapshot(report, { ...base, kaminoFlashFeeBp: 3n }).kamino_real_flash_fee_bps, "3");
    assert.equal(buildSolanaSpeedStackIntelSnapshot(report, { ...base, kaminoFlashFeeBp: "2" }).kamino_real_flash_fee_bps, "2");
    for (const bad of [0n, 0, "0", -1n, 501n, 1.5, "abc"]) {
      assert.throws(() => buildSolanaSpeedStackIntelSnapshot(report, { ...base, kaminoFlashFeeBp: bad }), `bad kamino bp ${String(bad)}`);
    }

    const rust = buildSolanaSpeedStackIntelSnapshot(report, {
      ...base,
      rustHotPathStatus: { jito_ev: "RUST_ACTIVE", hl_alo: "PARITY_MISMATCH" },
    }).rust_hot_path_status;
    assert.deepEqual(rust, { hl_alo: "PARITY_MISMATCH", jito_ev: "RUST_ACTIVE", meme_shield: "DISABLED", solana_amm: "DISABLED" });
    assert.throws(() => buildSolanaSpeedStackIntelSnapshot(report, { ...base, rustHotPathStatus: { jito_ev: "FAST" } }), RangeError);
    assert.throws(() => buildSolanaSpeedStackIntelSnapshot(report, { ...base, rustHotPathStatus: { rpc: "DISABLED" } }), RangeError);
  });

  it("refuses URL-, key- and wallet-shaped keys and values before anything is written", () => {
    const clean = { schema: INTEL_SNAPSHOT_SCHEMA, relay: { p99_ms: "1.5" }, blockers: ["queue_depth_slope_non_positive"], n: 3 };
    assert.equal(assertIntelSnapshotSafe(clean), true);
    const evm = j("0x", "ab".repeat(20));
    const bad = [
      { endpoint_label: "x" },
      { rpc_url: "x" },
      { wallet_owner: "x" },
      { signer_address: "x" },
      { api_token: "x" },
      { x: SYN_HELIUS_URL },
      { x: SYN_GRPC_URL },
      { x: SYN_BASE58_PRIV },
      { x: SYN_HEX64.slice(2) },
      { x: evm },
      { x: SYN_BEARER },
      { x: SYN_SK },
      { x: j("https:", "//example.invalid/path") },
      { x: "node.rpcpool.com" },
      { x: 1.5 },
      { x: Number.NaN },
      { x: undefined },
      { x: 10n },
      { x: "café" },
    ];
    for (const value of bad) assert.throws(() => assertIntelSnapshotSafe(value), RangeError, JSON.stringify(Object.keys(value)));
  });

  it("probes the stale-slot discard and decimates queue evidence deterministically", () => {
    assert.equal(probeStaleSlotDiscard(), true);

    const small = [
      { elapsedSec: 0, depth: 66 },
      { elapsedSec: 0.001, depth: 0 },
      { elapsedSec: 0.002, depth: 8 },
    ];
    assert.deepEqual(toGateQueueSamples(small), [
      { tMonoMs: 0, depth: 66 },
      { tMonoMs: 1, depth: 0 },
      { tMonoMs: 2, depth: 8 },
    ]);
    assert.deepEqual(
      toGateQueueSamples([null, { elapsedSec: -1, depth: 1 }, { elapsedSec: 1, depth: 1.5 }, { elapsedSec: Number.NaN, depth: 1 }]),
      [],
    );
    assert.deepEqual(toGateQueueSamples(undefined), []);

    const big = Array.from({ length: 10_000 }, (_, i) => ({ elapsedSec: i / 100, depth: i % 7 }));
    const cut = toGateQueueSamples(big, 512);
    assert.ok(cut.length <= 512 && cut.length > 400);
    assert.equal(cut[0].tMonoMs, 0);
    assert.equal(cut.at(-1).tMonoMs, 99_990);
    for (let i = 1; i < cut.length; i++) assert.ok(cut[i].tMonoMs > cut[i - 1].tMonoMs);
    assert.deepEqual(toGateQueueSamples(big, 512), cut);
  });

  it("CLI: --emit-intel-snapshot writes one atomic GO file, refuses clashes, and never writes when armed", () => {
    const tmp = mkTmp("apex-emit-");
    const snapFile = path.join(tmp, "nested", "solana_speed_stack.json");
    const run = spawnSync(
      process.execPath,
      [BENCH_CLI, "--duration-sec", "1", "--mode", "offline-bench", "--state-root", tmp, `--emit-intel-snapshot=${snapFile}`, "--json"],
      { env: cleanEnv(), encoding: "utf8", timeout: 30_000 },
    );
    assert.equal(run.status, 0, run.stderr);
    assert.match(run.stderr, /intel snapshot written \(gate=GO\)/);
    assert.equal(JSON.parse(run.stdout.trim()).schema, BENCHMARK_SCHEMA); // stdout stays the single report document
    assert.deepEqual(fs.readdirSync(path.dirname(snapFile)), ["solana_speed_stack.json"]);
    const raw = fs.readFileSync(snapFile, "utf8");
    assert.ok(raw.endsWith("}\n"));
    const snap = JSON.parse(raw);
    assert.equal(snap.schema, INTEL_SNAPSHOT_SCHEMA);
    assert.equal(snap.thirty_min_benchmark_gate.verdict, "GO");
    assert.equal(raw, `${intelCanonicalJson(snap)}\n`);
    assert.equal(/https?:|:\/\/|api[-_]?key/i.test(raw), false);

    const parsed = parseBenchmarkCliArgs(["--emit-intel-snapshot", snapFile]);
    assert.equal(parsed.emitIntelSnapshot, path.resolve(snapFile));
    assert.equal(parseBenchmarkCliArgs([]).emitIntelSnapshot, null);
    assert.throws(() => parseBenchmarkCliArgs(["--emit-intel-snapshot"]), RangeError);
    assert.throws(() => parseBenchmarkCliArgs(["--emit-intel-snapshot", "--json"]), RangeError);
    assert.throws(() => parseBenchmarkCliArgs(["--emit-intel-snapshot="]), RangeError);
    assert.throws(() => parseBenchmarkCliArgs(["--output", snapFile, "--emit-intel-snapshot", snapFile]), RangeError);

    const clash = spawnSync(
      process.execPath,
      [BENCH_CLI, "--output", snapFile, "--emit-intel-snapshot", snapFile],
      { env: cleanEnv(), encoding: "utf8", timeout: 15_000 },
    );
    assert.equal(clash.status, 2);

    const armedFile = path.join(tmp, "armed.json");
    const armed = spawnSync(
      process.execPath,
      [BENCH_CLI, "--duration-sec", "1", "--emit-intel-snapshot", armedFile],
      { env: cleanEnv({ SOL_RELAY_LIVE_ARMED: "1" }), encoding: "utf8", timeout: 15_000 },
    );
    assert.equal(armed.status, 2);
    assert.equal(fs.existsSync(armedFile), false);

    const help = spawnSync(process.execPath, [BENCH_CLI, "--help"], { env: cleanEnv(), encoding: "utf8", timeout: 15_000 });
    assert.equal(help.status, 0);
    assert.match(help.stdout, /--emit-intel-snapshot FILE/);
  });
});
