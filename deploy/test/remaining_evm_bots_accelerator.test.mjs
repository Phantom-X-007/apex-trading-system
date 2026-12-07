/**
 * APEX Wave 27 — PR 12: Remaining 4 Standalone EVM Bots `arb-ath` Upgrade Tests (Pure Lane A).
 *
 * Verifies 100% fleet parity across:
 *   1. `keepers_evm/keeper_runner.mjs` (`createEvmKeeperAccelerator`)
 *   2. `evm_hidden_edges_bot/hidden_edges_runner.mjs` (`createHiddenEdgesAccelerator`)
 *   3. `oracle_rebase_bot/oracle_rebase_runner.mjs` (`createOracleRebaseAccelerator`)
 *   4. `pga_gas_optimizer/pga_runner.mjs` (`createPgaRaceTelemetryGuard`)
 *
 * Strictly offline, zero external dependencies, strictly disarmed (`*_LIVE_ARMED=0`).
 */

import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import * as engine from "../multichain_route_cache_engine.mjs";
import {
  LIVE_BROADCAST_CAPABLE as KEEPER_LIVE_BROADCAST_CAPABLE,
  assertKeeperDisarmed,
  createEvmKeeperAccelerator,
  loadRunnerConfig as loadKeeperConfig,
  runKeeperCycle,
} from "../../keepers_evm/keeper_runner.mjs";
import {
  GWEI,
  MULTICALL3_ADDRESS,
  WAD,
  makeEvmRpc,
  padAddress,
  padUint256,
} from "../../keepers_evm/evm_rpc.mjs";
import {
  createHiddenEdgesAccelerator,
  buildConfig as buildHiddenConfig,
  runCycle as runHiddenCycle,
} from "../../evm_hidden_edges_bot/hidden_edges_runner.mjs";
import {
  BROADCAST_CAPABLE as HIDDEN_BROADCAST_CAPABLE,
  SafetyError as HiddenSafetyError,
  createCircuitBreaker as createHiddenBreaker,
} from "../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { deriveEvcSubAccount } from "../../evm_hidden_edges_bot/euler_evc_scanner.mjs";
import {
  createOracleRebaseAccelerator,
  buildConfig as buildOracleConfig,
  runCycle as runOracleCycle,
} from "../../oracle_rebase_bot/oracle_rebase_runner.mjs";
import {
  BROADCAST_CAPABLE as ORACLE_BROADCAST_CAPABLE,
  SafetyError as OracleSafetyError,
  createCircuitBreaker as createOracleBreaker,
} from "../../oracle_rebase_bot/rpc_safety.mjs";
import {
  PGA_LIVE_CAPABLE,
  PGA_SHADOW_READINESS_SCHEMA,
  canonicalJson,
  createPgaRaceTelemetryGuard,
  loadConfig as loadPgaConfig,
  runCycle as runPgaCycle,
  verifyShadowReadinessSummary,
} from "../../pga_gas_optimizer/pga_runner.mjs";
import {
  ArmedRefusedError as PgaArmedRefusedError,
  RaceMonitor,
  createRpcClient,
} from "../../pga_gas_optimizer/rpc_race_monitor.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");

function hexHash(ch) {
  return ch.repeat(64);
}

function makeTempDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function makeStepClock(startNs = 1_000_000_000n, stepNs = 250_000n) {
  let cur = startNs;
  return () => {
    const out = cur;
    cur += stepNs;
    return out;
  };
}

function encodeWords(words) {
  return Buffer.from(words.join(""), "hex");
}

// =============================================================================
// 1. keepers_evm — createEvmKeeperAccelerator
// =============================================================================

test("keepers_evm: BoundedDecodeCache decodes Curve PegKeeperV2 / Sky Clipper / Avantis once per buffer & evicts on mutation", () => {
  const clockNs = makeStepClock(10_000_000n, 100_000n);
  const accel = createEvmKeeperAccelerator({
    env: { KEEPER_LIVE_ARMED: "0" },
    clockNs,
  });

  // Register 3 protocol targets with distinct on-chain vault/pool dependencies
  accel.registerTarget("peg:usdc-crvusd", ["0xpeg_usdc"], { protocol: "curve_pegkeeper_v2" });
  accel.registerTarget("sky:eth-a-clip42", ["0xsky_clip_eth_a", "0xsky_urn_01"], { protocol: "sky_dog_clipper" });
  accel.registerTarget("avantis:eth-long-7", ["0xavantis_trading", "0xpyth_eth"], { protocol: "avantis_base" });

  // Built-in ABI word buffers
  const pegBufV1 = encodeWords([
    padUint256(42n * WAD),
    padUint256(1_700_000_000n),
    padUint256(900n),
    padUint256(250_000n * WAD),
  ]);
  const skyUsr = "0x1111111111111111111111111111111111111111";
  const skyBufV1 = encodeWords([
    padUint256(1n),
    padUint256(50_000n * 10n ** 45n),
    padUint256(25n * WAD),
    padAddress(skyUsr),
    padUint256(1_700_001_000n),
    padUint256(3_000n * 10n ** 27n),
  ]);
  const avantisBufV1 = encodeWords([
    padUint256(1_000n * WAD),
    padUint256(3_200n * WAD),
    padUint256(3_600n * WAD),
    padUint256(3_000n * WAD),
    padUint256(1n),
  ]);

  // Initial block ingest
  const b100 = accel.ingestStateUpdate({
    blockNumber: 20_000_100n,
    updates: [
      { depId: "0xpeg_usdc", protocol: "curve_pegkeeper_v2", rawBytes: pegBufV1 },
      { depId: "0xsky_clip_eth_a", protocol: "sky_dog_clipper", rawBytes: skyBufV1 },
      { depId: "0xsky_urn_01", protocol: "sky_dog_clipper", dataSha256: hexHash("a") },
      { depId: "0xavantis_trading", protocol: "avantis_base", rawBytes: avantisBufV1 },
      { depId: "0xpyth_eth", protocol: "avantis_base", dataSha256: hexHash("b") },
    ],
  });
  assert.equal(b100.contentChangedDeps.length, 5);
  assert.deepEqual(b100.affectedTargets, ["avantis:eth-long-7", "peg:usdc-crvusd", "sky:eth-a-clip42"]);

  // Cold decodes across all 3 protocols + warm cache hits on identical buffers
  const peg1 = accel.decodeState({
    protocol: "curve_pegkeeper_v2",
    targetId: "peg:usdc-crvusd",
    rawBytes: pegBufV1,
    providerCreatedAtWallMs: 1_795_737_615_000, // +15s future wall-clock skew
    localReceiptWallMs: 1_795_737_600_000,
  });
  assert.equal(peg1.hit, false);
  assert.equal(peg1.value.estimatedCallerProfitRaw, 42n * WAD);
  assert.equal(peg1.value.actionDelayS, 900n);
  assert.equal(peg1.latency.ok, true);
  assert.equal(peg1.latency.clock, "MONOTONIC_HRTIME_BIGINT");
  assert.ok(peg1.latency.decisionLatencyNs > 0n);
  assert.equal(peg1.latency.uncalibratedProviderDelivery.calibrated, false);
  assert.equal(peg1.latency.uncalibratedProviderDelivery.usedForGate, false);
  assert.equal(peg1.latency.uncalibratedProviderDelivery.providerDeliveryEstimateMs, -15_000);

  const sky1 = accel.decodeState({ protocol: "sky_dog_clipper", targetId: "sky:eth-a-clip42", rawBytes: skyBufV1 });
  assert.equal(sky1.hit, false);
  assert.equal(sky1.value.usr, skyUsr);
  assert.equal(sky1.value.lotWad, 25n * WAD);

  const av1 = accel.decodeState({ protocol: "avantis_base", targetId: "avantis:eth-long-7", rawBytes: avantisBufV1 });
  assert.equal(av1.hit, false);
  assert.equal(av1.value.isLong, true);
  assert.equal(av1.value.openPriceUsdWad, 3_200n * WAD);

  // Repeat reads of the same buffers -> 100% BoundedDecodeCache hits
  let customDecodeCalls = 0;
  for (let i = 0; i < 4; i += 1) {
    assert.equal(accel.decodeState({ protocol: "curve_pegkeeper_v2", targetId: "peg:usdc-crvusd", rawBytes: pegBufV1 }).hit, true);
    assert.equal(accel.decodeState({ protocol: "sky_dog_clipper", targetId: "sky:eth-a-clip42", rawBytes: skyBufV1 }).hit, true);
    assert.equal(accel.decodeState({ protocol: "avantis_base", targetId: "avantis:eth-long-7", rawBytes: avantisBufV1 }).hit, true);
    accel.decodeState({
      protocol: "curve_pegkeeper_v2",
      targetId: "peg:usdc-crvusd",
      decoderKey: "custom_view",
      rawBytes: pegBufV1,
      decoder: (b) => {
        customDecodeCalls += 1;
        return { len: b.byteLength };
      },
    });
  }
  assert.equal(customDecodeCalls, 1, "custom decoder invoked exactly once for same buffer identity");
  assert.ok(accel.stats().decodeCache.hitRate > 0.75);

  // Block-only refresh with identical bytes -> ZERO targets invalidated!
  const b101 = accel.ingestStateUpdate({
    blockNumber: 20_000_101n,
    updates: [
      { depId: "0xpeg_usdc", protocol: "curve_pegkeeper_v2", rawBytes: pegBufV1 },
      { depId: "0xsky_clip_eth_a", protocol: "sky_dog_clipper", rawBytes: skyBufV1 },
    ],
  });
  assert.equal(b101.blockOnlyRefreshes, 2);
  assert.deepEqual(b101.affectedTargets, []);
  assert.equal(b101.unaffectedTargetsCount, 3);
  assert.equal(accel.decodeCache.has(skyBufV1, "sky_dog_clipper:sky:eth-a-clip42"), true);

  // Selective mutation on ONLY Sky Clipper buffer -> ONLY sky target invalidated & old buffer evicted!
  const skyBufV2 = encodeWords([
    padUint256(1n),
    padUint256(49_000n * 10n ** 45n),
    padUint256(24n * WAD),
    padAddress(skyUsr),
    padUint256(1_700_002_000n),
    padUint256(2_950n * 10n ** 27n),
  ]);
  const b102 = accel.ingestStateUpdate({
    blockNumber: 20_000_102n,
    updates: [{ depId: "0xsky_clip_eth_a", protocol: "sky_dog_clipper", rawBytes: skyBufV2 }],
  });
  assert.deepEqual(b102.contentChangedDeps, ["0xsky_clip_eth_a"]);
  assert.deepEqual(b102.affectedTargets, ["sky:eth-a-clip42"]);
  assert.equal(b102.unaffectedTargetsCount, 2);
  assert.equal(accel.decodeCache.has(skyBufV1, "sky_dog_clipper:sky:eth-a-clip42"), false, "stale buffer evicted");
  assert.equal(accel.decodeCache.has(pegBufV1, "curve_pegkeeper_v2:peg:usdc-crvusd"), true, "Curve cache untouched");
  assert.equal(accel.decodeCache.has(avantisBufV1, "avantis_base:avantis:eth-long-7"), true, "Avantis cache untouched");
});

test("keepers_evm: sanitizeWorkerEnv strips secrets/RPC URLs, enforces KEEPER_LIVE_ARMED=0, and integrates into runKeeperCycle", async () => {
  const accel = createEvmKeeperAccelerator({ env: { KEEPER_LIVE_ARMED: "0" } });

  const stripped = accel.sanitizeWorkerEnv({
    NODE_ENV: "production",
    KEEPER_POLL_MS: "3000",
    KEEPER_ETH_RPC_URLS: "https://eth.example.invalid/v2/SECRET_RPC_TOKEN",
    KEEPER_BASE_RPC_URLS: "https://base.example.invalid/v2/BASE_RPC_TOKEN",
    PRIVATE_KEY: "0x" + "11".repeat(32),
    ALCHEMY_API_KEY: "alchemy-secret-val",
    WALLET_MNEMONIC: "word1 word2 word3",
    NODE_OPTIONS: "--require=/evil.cjs",
  });
  assert.deepEqual(stripped, { NODE_ENV: "production", KEEPER_POLL_MS: "3000" });

  // Fail-closed disarmed guard
  for (const bad of ["1", "true", "yes", " 0 "]) {
    assert.throws(
      () => createEvmKeeperAccelerator({ env: { KEEPER_LIVE_ARMED: bad } }),
      (err) => err.code === "LIVE_ARMED_REFUSED",
    );
    assert.throws(() => assertKeeperDisarmed({ KEEPER_LIVE_ARMED: bad }), (err) => err.code === "LIVE_ARMED_REFUSED");
  }

  // Fail-closed non-monotonic clock and async decoder
  const badLat = accel.recordCycleLatency({
    latestLocalEventNs: 500n,
    calcStartNs: 200n,
    calcEndNs: 300n,
    decisionNs: 400n,
    snapshotInsertedNs: 100n,
  });
  assert.equal(badLat.ok, false);
  assert.equal(badLat.reason, "NON_MONOTONIC_ORDER");
  assert.throws(
    () =>
      accel.decodeState({
        protocol: "curve_pegkeeper_v2",
        rawBytes: Buffer.alloc(128),
        decoder: async () => ({}),
      }),
    /synchronous/,
  );

  // Full runKeeperCycle integration with accelerator
  const dir = makeTempDir("apex-w27pr12-keeper-");
  try {
    const cfg = loadKeeperConfig({
      KEEPER_STATE_DIR: dir,
      KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([{ id: "usdc-pk", address: "0x9999999999999999999999999999999999999991", lpTokenAddress: "0x9999999999999999999999999999999999999992" }]),
    });
    const blockTs = 1_795_737_600n;
    const ethRpc = makeEvmRpc("https://eth.example.invalid/v2/SUPER_SECRET_KEY_ABC", {
      fetchImpl: async (_url, init) => {
        const body = JSON.parse(init.body);
        const reply = (result) => ({ ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: body.id, result }) });
        if (body.method === "eth_chainId") return reply("0x1");
        if (body.method === "eth_getBlockByNumber") {
          return reply({ number: "0x1400200", timestamp: `0x${blockTs.toString(16)}`, baseFeePerGas: `0x${(5n * GWEI).toString(16)}` });
        }
        if (body.method === "eth_call") {
          const tx = body.params[0];
          if (tx.to === MULTICALL3_ADDRESS.toLowerCase()) {
            // 4 calls all returning 0 -> safe non-executable dry-run
            const emptyTuple = (n) => padUint256(BigInt(n));
            const tup = padUint256(1n) + padUint256(64n) + padUint256(32n) + padUint256(0n);
            const heads = [0, 1, 2, 3].map((i) => padUint256(BigInt(4 * 32 + i * 128)));
            return reply(`0x${padUint256(32n)}${emptyTuple(4)}${heads.join("")}${tup.repeat(4)}`);
          }
          return reply(`0x${padUint256(0n)}`);
        }
        throw new Error(`unexpected ${body.method}`);
      },
    });
    const out = await runKeeperCycle({ config: cfg, ethRpc, accelerator: accel, now: () => Number(blockTs) * 1000 });
    assert.equal(out.liveBroadcastCapable, false);
    assert.equal(out.accelerator.cycleLatency.ok, true);
    assert.equal(out.accelerator.cycleLatency.clock, "MONOTONIC_HRTIME_BIGINT");
    const diskText = fs.readFileSync(cfg.statusPath, "utf8");
    assert.ok(!diskText.includes("SUPER_SECRET_KEY_ABC"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 2. evm_hidden_edges_bot — createHiddenEdgesAccelerator (Engine + Standalone Parity)
// =============================================================================

for (const mode of ["injected_engine", "standalone_parity"]) {
  test(`evm_hidden_edges_bot [${mode}]: Firepit/Morpho/Euler EVC 256-subaccount block-versioned cache, decode LRU, selective invalidation & latency`, () => {
    const clockNs = makeStepClock(50_000_000n, 200_000n);
    const accel = createHiddenEdgesAccelerator({
      env: { HIDDEN_EDGES_LIVE_ARMED: "0" },
      ...(mode === "injected_engine" ? { engine } : {}),
      clockNs,
    });
    assert.equal(accel.engineMode, mode === "injected_engine" ? "injected_multichain_engine" : "standalone_parity");

    const owner = "0x1234567890abcdef1234567890abcdef12345600";
    const eulerVault = "0xe01e000000000000000000000000000000000001";
    const firepitJar = "0xf10e000000000000000000000000000000000001";
    const morphoMarket = "0x" + "ab".repeat(32);

    accel.registerOpportunity("firepit:mainnet-jar", [firepitJar], { scanner: "firepit" });
    accel.registerOpportunity("morpho:wsteth-usdc-preliq", [morphoMarket], { scanner: "morpho" });
    accel.registerOpportunity("euler:vault-1", [eulerVault], { scanner: "euler" });

    // Ingest initial snapshots: Firepit buffer + Morpho market + Euler vault + 256 EVC sub-account state hashes
    const firepitBuf = Buffer.from(JSON.stringify({ thresholdUni: "4000", tokens: 32 }), "utf8");
    const subAccountUpdates = Array.from({ length: 256 }, (_, id) => ({
      depId: deriveEvcSubAccount(owner, id),
      scanner: "euler",
      dataSha256: hexHash(((id % 15) + 1).toString(16)),
    }));
    const b1 = accel.ingestBlockUpdate({
      blockNumber: 24_000_001n,
      updates: [
        { depId: firepitJar, scanner: "firepit", rawBytes: firepitBuf },
        { depId: morphoMarket, scanner: "morpho", dataSha256: hexHash("c") },
        { depId: eulerVault, scanner: "euler", dataSha256: hexHash("d") },
        ...subAccountUpdates,
      ],
    });
    assert.equal(b1.totalUpdates, 259);
    assert.deepEqual(b1.affectedOpportunities, ["euler:vault-1", "firepit:mainnet-jar", "morpho:wsteth-usdc-preliq"]);

    // 1) BoundedDecodeCache on Firepit basket state buffer
    let fpDecodes = 0;
    const d1 = accel.decodeState({
      scanner: "firepit",
      targetId: "firepit:mainnet-jar",
      rawBytes: firepitBuf,
      decoder: (b) => {
        fpDecodes += 1;
        return JSON.parse(Buffer.from(b).toString("utf8"));
      },
    });
    const d2 = accel.decodeState({
      scanner: "firepit",
      targetId: "firepit:mainnet-jar",
      rawBytes: firepitBuf,
      decoder: () => {
        fpDecodes += 1;
        return null;
      },
    });
    assert.equal(d1.hit, false);
    assert.equal(d2.hit, true);
    assert.equal(fpDecodes, 1);
    assert.equal(d2.value.tokens, 32);

    // 2) ExactHopQuoteCache on Firepit & Morpho
    let morphoEvals = 0;
    const m1 = accel.evaluateCached({
      scanner: "morpho",
      opportunityId: "morpho:wsteth-usdc-preliq",
      direction: "PRELIQ_EVAL",
      amountIn: 50_000_000_000n,
      compute: () => {
        morphoEvals += 1;
        return { zone: "PRELIQ_EXCLUSIVE_WINDOW", netUsdMicro: 120_000_000n };
      },
      providerCreatedAtWallMs: 1_795_737_608_000,
      localReceiptWallMs: 1_795_737_600_000,
    });
    assert.equal(m1.hit, false);
    assert.equal(m1.key.length, 43);
    assert.equal(m1.latency.clock, "MONOTONIC_HRTIME_BIGINT");
    assert.ok(m1.latency.decisionLatencyNs > 0n);
    assert.equal(m1.latency.uncalibratedProviderDelivery.calibrated, false);
    assert.equal(m1.latency.uncalibratedProviderDelivery.providerDeliveryEstimateMs, -8_000);

    // 3) Euler V2 EVC 256-subaccount block-versioned sweep
    let evcComputeCalls = 0;
    const resolveDepIds = ({ violator, vault }) => [vault, violator];
    const resolveAmountIn = ({ subAccountId }) => BigInt(10_000 + subAccountId);
    const evcCompute = ({ subAccountId, violator }) => {
      evcComputeCalls += 1;
      return { subAccountId, violator, liquidatable: subAccountId === 42 };
    };

    const coldBatch = accel.evaluateEvcOwnerBatch({
      owner,
      vault: eulerVault,
      resolveDepIds,
      resolveAmountIn,
      compute: evcCompute,
    });
    assert.equal(coldBatch.evaluatedCount, 256);
    assert.equal(coldBatch.misses, 256);
    assert.equal(coldBatch.hits, 0);
    assert.equal(evcComputeCalls, 256);
    assert.equal(coldBatch.results[42].violator, deriveEvcSubAccount(owner, 42));
    assert.equal(coldBatch.results[42].value.liquidatable, true);
    assert.equal(coldBatch.results[255].violator, deriveEvcSubAccount(owner, 255));

    // Block-only refresh (block 24,000,002) with identical hashes -> 256/256 EVC cache hits + Morpho cache hit!
    const b2 = accel.ingestBlockUpdate({
      blockNumber: 24_000_002n,
      updates: [
        { depId: morphoMarket, scanner: "morpho", dataSha256: hexHash("c") },
        { depId: eulerVault, scanner: "euler", dataSha256: hexHash("d") },
        ...subAccountUpdates,
      ],
    });
    assert.equal(b2.blockOnlyRefreshes, 258);
    assert.deepEqual(b2.affectedOpportunities, []);

    const warmBatch = accel.evaluateEvcOwnerBatch({
      owner,
      vault: eulerVault,
      resolveDepIds,
      resolveAmountIn,
      compute: evcCompute,
    });
    assert.equal(warmBatch.hits, 256);
    assert.equal(warmBatch.misses, 0);
    assert.equal(warmBatch.hitRate, 1);
    assert.equal(evcComputeCalls, 256);

    const m2 = accel.evaluateCached({
      scanner: "morpho",
      opportunityId: "morpho:wsteth-usdc-preliq",
      direction: "PRELIQ_EVAL",
      amountIn: 50_000_000_000n,
      compute: () => {
        morphoEvals += 1;
        return null;
      },
    });
    assert.equal(m2.hit, true);
    assert.equal(morphoEvals, 1);

    // Block 24,000,003: mutate ONLY EVC sub-account #42 -> 255/256 stay cached, ONLY #42 recomputes!
    const violator42 = deriveEvcSubAccount(owner, 42);
    const b3 = accel.ingestBlockUpdate({
      blockNumber: 24_000_003n,
      updates: [{ depId: violator42, scanner: "euler", dataSha256: hexHash("f") }],
    });
    assert.deepEqual(b3.contentChangedDeps, [violator42]);
    const selectiveBatch = accel.evaluateEvcOwnerBatch({
      owner,
      vault: eulerVault,
      resolveDepIds,
      resolveAmountIn,
      compute: evcCompute,
    });
    assert.equal(selectiveBatch.hits, 255);
    assert.equal(selectiveBatch.misses, 1);
    assert.equal(selectiveBatch.results[42].hit, false);
    assert.equal(selectiveBatch.results[0].hit, true);
    assert.equal(selectiveBatch.results[255].hit, true);
    assert.equal(evcComputeCalls, 257);

    // Worker env secret stripping
    const safeEnv = accel.sanitizeWorkerEnv({
      NODE_ENV: "test",
      HIDDEN_EDGES_REVERT_WINDOW_S: "3600",
      FIREPIT_RPC_URLS: "https://rpc.example.invalid/SECRET_KEY_FP",
      MORPHO_RPC_URLS: "https://rpc.example.invalid/SECRET_KEY_MP",
      EULER_RPC_URLS: "https://rpc.example.invalid/SECRET_KEY_EU",
      PRIVATE_KEY: "0x" + "22".repeat(32),
      NODE_OPTIONS: "--inspect",
    });
    assert.deepEqual(safeEnv, { NODE_ENV: "test", HIDDEN_EDGES_REVERT_WINDOW_S: "3600" });

    // Fail-closed guards: out-of-range EVC subAccountId & armed refusal
    assert.throws(
      () => accel.evaluateEvcSubAccount({ owner, subAccountId: 256, vault: eulerVault, liabilityAmount: 100n, compute: () => 1n }),
      (e) => e instanceof HiddenSafetyError && e.code === "INVALID_INPUT",
    );
    assert.throws(
      () => createHiddenEdgesAccelerator({ env: { HIDDEN_EDGES_LIVE_ARMED: "1" }, ...(mode === "injected_engine" ? { engine } : {}) }),
      (e) => e instanceof HiddenSafetyError && e.code === "LIVE_ARMED_REFUSED",
    );
  });
}

test("evm_hidden_edges_bot: standalone parity matches multichain_route_cache_engine keys/env/latency bit-for-bit & wires runCycle", async () => {
  const standalone = createHiddenEdgesAccelerator({ env: { HIDDEN_EDGES_LIVE_ARMED: "0" } });
  const injected = createHiddenEdgesAccelerator({ env: { HIDDEN_EDGES_LIVE_ARMED: "0" }, engine });
  const deps = [{ address: "0xpool_a", dataSha256: hexHash("7"), owner: "morpho" }];

  const sRes = standalone.evaluateCached({
    scanner: "morpho",
    opportunityId: "parity-check",
    direction: "PRELIQ",
    amountIn: 123_456n,
    dependencies: deps,
    compute: () => 999n,
  });
  const iRes = injected.evaluateCached({
    scanner: "morpho",
    opportunityId: "parity-check",
    direction: "PRELIQ",
    amountIn: 123_456n,
    dependencies: deps,
    compute: () => 999n,
  });
  assert.equal(sRes.key, iRes.key, "standalone ExactHopQuoteCache key matches multichain_route_cache_engine bit-for-bit");
  assert.equal(engine.isCompactHopQuoteKey(sRes.key), true);

  const sampleEnv = {
    SAFE_KEY: "ok",
    RPC_URL_PRIMARY: "https://x.invalid/k",
    AUTH_TOKEN: "secret",
    NODE_OPTIONS: "--max-old-space-size=64",
  };
  assert.deepEqual(standalone.sanitizeWorkerEnv(sampleEnv), engine.stripSensitiveWorkerEnv(sampleEnv));

  // Offline-sample runCycle integration
  const dir = makeTempDir("apex-w27pr12-hidden-");
  try {
    const cfg = buildHiddenConfig({}, { stateDir: dir });
    const breaker = createHiddenBreaker({ stateDir: dir, now: () => 1_795_737_600_000 });
    const doc = await runHiddenCycle({
      cfg,
      now: () => 1_795_737_600_000,
      cycle: 1,
      sample: true,
      breaker,
      rpcFor: () => null,
      lastAlerts: new Map(),
      say: () => {},
      accelerator: injected,
    });
    assert.equal(doc.armed, false);
    assert.equal(doc.broadcastCapable, false);
    assert.equal(doc.accelerator.cycleLatency.ok, true);
    assert.equal(doc.accelerator.cycleLatency.clock, "MONOTONIC_HRTIME_BIGINT");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 3. oracle_rebase_bot — createOracleRebaseAccelerator
// =============================================================================

test("oracle_rebase_bot: selective Pyth/Chainlink + ERC-4626/Pendle invalidation, O3 monotonic latency wall-clock isolation & env strip", async () => {
  const clockNs = makeStepClock(200_000_000n, 150_000n);
  const accel = createOracleRebaseAccelerator({
    env: { ORACLE_REBASE_LIVE_ARMED: "0" },
    clockNs,
  });

  // Register 3 independent strategies across Pyth/Chainlink, ERC-4626, and Pendle
  accel.registerStrategy("o3:eth-usd-lag", ["pyth:eth_usd", "chainlink:eth_usd"], { scanner: "oracle_lag" });
  accel.registerStrategy("rebase:wsteth-eth", ["erc4626:wsteth", "dex:wsteth_weth_1bp"], { scanner: "rebase_arb" });
  accel.registerStrategy("pendle:susde-dec-parity", ["pendle:pt_susde_dec", "pendle:sy_susde"], { scanner: "pendle_arb" });

  // Block 1000: ingest initial state for all dependencies
  const b1000 = accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_000n,
    updates: [
      { depId: "pyth:eth_usd", kind: "pyth", dataSha256: hexHash("1"), providerPublishWallMs: 1_795_737_630_000 },
      { depId: "chainlink:eth_usd", kind: "chainlink", dataSha256: hexHash("2") },
      { depId: "erc4626:wsteth", kind: "erc4626", dataSha256: hexHash("3") },
      { depId: "dex:wsteth_weth_1bp", kind: "dex_pool", dataSha256: hexHash("4") },
      { depId: "pendle:pt_susde_dec", kind: "pendle_market", dataSha256: hexHash("5") },
      { depId: "pendle:sy_susde", kind: "pendle_market", dataSha256: hexHash("6") },
    ],
    providerCreatedAtWallMs: 1_795_737_630_000, // +30s future skewed provider clock!
    localReceiptWallMs: 1_795_737_600_000,
  });
  assert.equal(b1000.affectedStrategies.length, 3);
  assert.equal(b1000.uncalibratedProviderDelivery.calibrated, false);
  assert.equal(b1000.uncalibratedProviderDelivery.usedForGate, false);
  assert.equal(b1000.uncalibratedProviderDelivery.providerDeliveryEstimateMs, -30_000);

  let o3Calls = 0;
  let rebaseCalls = 0;
  let pendleCalls = 0;

  const evalAll = (localReceiptWallMs = 1_795_737_600_000) => ({
    o3: accel.evaluateO3OracleLag({
      strategyId: "o3:eth-usd-lag",
      feedId: "pyth:eth_usd",
      amountIn: 10_000_000_000n,
      localReceiptWallMs,
      compute: () => {
        o3Calls += 1;
        return { trigger: "DEVIATION_THRESHOLD", divergenceBp: 55n };
      },
    }),
    rebase: accel.evaluateCachedQuote({
      scanner: "rebase_arb",
      strategyId: "rebase:wsteth-eth",
      direction: "BUY_DEX_REDEEM_VAULT",
      amountIn: 50n * WAD,
      compute: () => {
        rebaseCalls += 1;
        return { deltaRateBp: 14n, netProfitUsdMicro: 42_000_000n };
      },
    }),
    pendle: accel.evaluateCachedQuote({
      scanner: "pendle_arb",
      strategyId: "pendle:susde-dec-parity",
      direction: "FLASH_MINT_AND_SELL_PT_YT",
      amountIn: 100_000_000_000n,
      compute: () => {
        pendleCalls += 1;
        return { parityDeviationBp: 18n, netProfitUsdMicro: 31_000_000n };
      },
    }),
  });

  // Cold pass -> all 3 compute; verify O3 monotonic latency strictly ignores +30s skewed Pyth wall clock!
  const cold = evalAll();
  assert.equal(cold.o3.hit, false);
  assert.equal(cold.rebase.hit, false);
  assert.equal(cold.pendle.hit, false);
  assert.equal(cold.o3.latency.ok, true);
  assert.equal(cold.o3.latency.clock, "MONOTONIC_HRTIME_BIGINT");
  assert.ok(cold.o3.latency.queueWaitNs >= 0n);
  assert.ok(cold.o3.latency.calcNs > 0n);
  assert.ok(cold.o3.latency.decisionLatencyNs > 0n);
  assert.ok(cold.o3.latency.latestSnapshotAgeNs > 0n);
  assert.equal(cold.o3.latency.uncalibratedProviderDelivery.calibrated, false);
  assert.equal(cold.o3.latency.uncalibratedProviderDelivery.usedForGate, false);
  assert.equal(cold.o3.latency.uncalibratedProviderDelivery.providerDeliveryEstimateMs, -30_000);

  // Poll/block-only refreshes (blocks 1001..1002) with unchanged hashes -> ZERO invalidations, 100% cache hits!
  for (const blk of [25_001_001n, 25_001_002n]) {
    const upd = accel.ingestFeedOrStateUpdate({
      blockNumber: blk,
      updates: [
        { depId: "pyth:eth_usd", kind: "pyth", dataSha256: hexHash("1") },
        { depId: "erc4626:wsteth", kind: "erc4626", dataSha256: hexHash("3") },
        { depId: "pendle:pt_susde_dec", kind: "pendle_market", dataSha256: hexHash("5") },
      ],
    });
    assert.equal(upd.unchangedRefreshes, 3);
    assert.deepEqual(upd.affectedStrategies, []);
    const warm = evalAll();
    assert.equal(warm.o3.hit, true);
    assert.equal(warm.rebase.hit, true);
    assert.equal(warm.pendle.hit, true);
  }
  assert.equal(o3Calls, 1);
  assert.equal(rebaseCalls, 1);
  assert.equal(pendleCalls, 1);

  // Selective Pyth feed update -> ONLY o3:eth-usd-lag invalidates; ERC-4626 & Pendle stay hot!
  const bPyth = accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_003n,
    updates: [{ depId: "pyth:eth_usd", kind: "pyth", dataSha256: hexHash("a"), providerPublishWallMs: 1_795_737_540_000 }],
  });
  assert.deepEqual(bPyth.affectedStrategies, ["o3:eth-usd-lag"]);
  assert.equal(bPyth.unaffectedStrategiesCount, 2);
  const afterPyth = evalAll(1_795_737_600_000);
  assert.equal(afterPyth.o3.hit, false);
  assert.equal(afterPyth.o3.latency.uncalibratedProviderDelivery.providerDeliveryEstimateMs, 60_000);
  assert.ok(afterPyth.o3.latency.decisionLatencyNs < 10_000_000n, "local monotonic latency stays sub-10ms despite +60s wall delta");
  assert.equal(afterPyth.rebase.hit, true);
  assert.equal(afterPyth.pendle.hit, true);
  assert.equal(o3Calls, 2);
  assert.equal(rebaseCalls, 1);
  assert.equal(pendleCalls, 1);

  // Selective ERC-4626 rebase update -> ONLY rebase:wsteth-eth invalidates!
  const bRebase = accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_004n,
    updates: [{ depId: "erc4626:wsteth", kind: "erc4626", dataSha256: hexHash("b") }],
  });
  assert.deepEqual(bRebase.affectedStrategies, ["rebase:wsteth-eth"]);
  const afterRebase = evalAll();
  assert.equal(afterRebase.o3.hit, true);
  assert.equal(afterRebase.rebase.hit, false);
  assert.equal(afterRebase.pendle.hit, true);

  // Selective Pendle market update -> ONLY pendle:susde-dec-parity invalidates!
  const bPendle = accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_005n,
    updates: [{ depId: "pendle:pt_susde_dec", kind: "pendle_market", dataSha256: hexHash("c") }],
  });
  assert.deepEqual(bPendle.affectedStrategies, ["pendle:susde-dec-parity"]);
  const afterPendle = evalAll();
  assert.equal(afterPendle.o3.hit, true);
  assert.equal(afterPendle.rebase.hit, true);
  assert.equal(afterPendle.pendle.hit, false);

  // Deterministic failure cache skips unchanged null O3 edge & recovers on feed mutation
  accel.registerStrategy("o3:btc-no-edge", ["pyth:btc_usd"], { scanner: "oracle_lag" });
  accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_006n,
    updates: [{ depId: "pyth:btc_usd", kind: "pyth", dataSha256: hexHash("d") }],
  });
  let btcCalls = 0;
  const f1 = accel.evaluateO3OracleLag({
    strategyId: "o3:btc-no-edge",
    feedId: "pyth:btc_usd",
    amountIn: 5_000n,
    compute: () => {
      btcCalls += 1;
      return null;
    },
  });
  assert.equal(f1.skippedByFailureCache, false);
  const f2 = accel.evaluateO3OracleLag({
    strategyId: "o3:btc-no-edge",
    feedId: "pyth:btc_usd",
    amountIn: 5_000n,
    compute: () => {
      btcCalls += 1;
      return { trigger: "HEARTBEAT_IMMINENT" };
    },
  });
  assert.equal(f2.skippedByFailureCache, true);
  assert.equal(btcCalls, 1);

  accel.ingestFeedOrStateUpdate({
    blockNumber: 25_001_007n,
    updates: [{ depId: "pyth:btc_usd", kind: "pyth", dataSha256: hexHash("e") }],
  });
  const f3 = accel.evaluateO3OracleLag({
    strategyId: "o3:btc-no-edge",
    feedId: "pyth:btc_usd",
    amountIn: 5_000n,
    compute: () => {
      btcCalls += 1;
      return { trigger: "HEARTBEAT_IMMINENT" };
    },
  });
  assert.equal(f3.skippedByFailureCache, false);
  assert.equal(f3.value.trigger, "HEARTBEAT_IMMINENT");
  assert.equal(btcCalls, 2);

  // Explicit non-monotonic event stamp fails closed
  const badMono = accel.evaluateO3OracleLag({
    strategyId: "o3:btc-no-edge",
    feedId: "pyth:btc_usd",
    amountIn: 5_000n,
    eventMonoNs: 999_999_999_999n,
    compute: () => ({ trigger: "OK" }),
  });
  assert.equal(badMono.latency.ok, false);
  assert.equal(badMono.latency.reason, "NON_MONOTONIC_ORDER");

  // Worker env secret stripping
  const safeEnv = accel.sanitizeWorkerEnv({
    ORACLE_REBASE_REVERT_WINDOW_S: "3600",
    ORACLE_LAG_RPC_URLS: "https://eth.example.invalid/KEY_1",
    REBASE_ARB_RPC_URLS: "https://eth.example.invalid/KEY_2",
    PENDLE_ARB_RPC_URLS: "https://arb.example.invalid/KEY_3",
    PRIVATE_KEY: "0x" + "33".repeat(32),
    NODE_OPTIONS: "--require=x",
  });
  assert.deepEqual(safeEnv, { ORACLE_REBASE_REVERT_WINDOW_S: "3600" });

  // Strict disarmed guard
  assert.throws(
    () => createOracleRebaseAccelerator({ env: { ORACLE_REBASE_LIVE_ARMED: "1" } }),
    (e) => e instanceof OracleSafetyError && e.code === "LIVE_ARMED_REFUSED",
  );

  // Offline-sample runCycle integration
  const dir = makeTempDir("apex-w27pr12-oracle-");
  try {
    const cfg = buildOracleConfig({}, { stateDir: dir });
    const breaker = createOracleBreaker({ stateDir: dir, now: () => 1_795_737_600_000 });
    const doc = await runOracleCycle({
      cfg,
      now: () => 1_795_737_600_000,
      cycle: 1,
      sample: true,
      breaker,
      rpcFor: () => null,
      fetchImpl: globalThis.fetch,
      lastAlerts: new Map(),
      rateHistory: new Map(),
      say: () => {},
      accelerator: accel,
    });
    assert.equal(doc.armed, false);
    assert.equal(doc.broadcastCapable, false);
    assert.equal(doc.accelerator.cycleLatency.ok, true);
    assert.equal(doc.accelerator.cycleLatency.clock, "MONOTONIC_HRTIME_BIGINT");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// =============================================================================
// 4. pga_gas_optimizer — createPgaRaceTelemetryGuard (Engine + Standalone Parity)
// =============================================================================

for (const mode of ["injected_engine", "standalone_parity"]) {
  test(`pga_gas_optimizer [${mode}]: stripSensitiveWorkerEnv, exact monotonic p50/p95/p99 head-race & deterministic zero-leak shadow readiness summary`, () => {
    const mkGuard = () =>
      createPgaRaceTelemetryGuard({
        env: { PGA_LIVE_ARMED: "0" },
        ...(mode === "injected_engine" ? { engine } : {}),
        slaP95Ms: 120,
        minRaceSamples: 10,
      });

    const g1 = mkGuard();
    const g2 = mkGuard();
    assert.equal(g1.engineMode, mode === "injected_engine" ? "injected_multichain_engine" : "standalone_parity");

    // 1) Worker env stripping
    const dirtyEnv = {
      PGA_CHAINS: "999,43114",
      PGA_POLL_MS: "1000",
      PGA_MAX_BID_SHARE_BP: "5000",
      PGA_RPC_URLS_999: "https://hyperevm.example.invalid/v2/SUPER_SECRET_RPC_999",
      PGA_RPC_URLS_43114: "https://avax.example.invalid/v2/SUPER_SECRET_RPC_43114",
      PRIVATE_KEY: "0x" + "44".repeat(32),
      ALCHEMY_API_KEY: "secret-alchemy-key",
      JITO_AUTH_KEYPAIR: "[1,2,3]",
      NODE_OPTIONS: "--inspect",
    };
    const cleaned = g1.sanitizeWorkerEnv(dirtyEnv);
    assert.deepEqual(cleaned, { PGA_CHAINS: "999,43114", PGA_POLL_MS: "1000", PGA_MAX_BID_SHARE_BP: "5000" });
    assert.deepEqual(cleaned, engine.stripSensitiveWorkerEnv(dirtyEnv));

    // 2) Record 100 exact monotonic samples (1ms..100ms) across chains 999 & 43114
    // Deliberately include a raw secret RPC URL and API-key-shaped endpointId to verify zero-leak anonymization!
    const leakyUrlEndpoint = "https://rpc.example.invalid/v2/TOP_SECRET_ALCHEMY_KEY_999999?api_key=ABCDEF123456";
    const leakySkEndpoint = "sk-" + "live-" + "secret".repeat(4);

    // Feed g1 in ascending chain order, g2 in reversed order -> MUST produce byte-for-byte identical sealed summary!
    const samples = [];
    for (let ms = 1; ms <= 100; ms += 1) {
      const baseNs = BigInt(ms) * 10_000_000n;
      const durNs = BigInt(ms) * 1_000_000n; // exact ms in ns
      const chainId = ms <= 50 ? 999 : 43114;
      const endpointId = ms % 3 === 0 ? leakyUrlEndpoint : ms % 3 === 1 ? leakySkEndpoint : `${chainId}-fast`;
      samples.push({
        chainId,
        endpointId,
        ok: true,
        lagBlocks: 0,
        headWin: ms % 2 === 0,
        latestLocalEventNs: baseNs,
        calcStartNs: baseNs + 100_000n, // 0.1ms queueWait
        calcEndNs: baseNs + durNs,
        decisionNs: baseNs + durNs,
        snapshotInsertedNs: baseNs + durNs - 50_000n,
        providerCreatedAtWallMs: 1_795_737_645_000, // +45s skewed provider wall clock!
        localReceiptWallMs: 1_795_737_600_000,
      });
    }
    for (const s of samples) assert.equal(g1.recordRaceSample(s).ok, true);
    for (const s of [...samples].reverse()) assert.equal(g2.recordRaceSample(s).ok, true);

    const s1 = g1.buildShadowReadinessSummary();
    const s2 = g2.buildShadowReadinessSummary();

    // Byte-for-byte deterministic & cryptographically sealed
    assert.equal(canonicalJson(s1), canonicalJson(s2), "shadow readiness summary must be byte-for-byte deterministic");
    assert.equal(s1.sha256, s2.sha256);
    assert.equal(verifyShadowReadinessSummary(s1), true);
    assert.equal(verifyShadowReadinessSummary({ ...s1, verdict: "TAMPERED" }), false);

    // Exact nearest-rank p50 / p95 / p99 verification (1ms..100ms -> p50=50ms, p95=95ms, p99=99ms)
    assert.equal(s1.schema, PGA_SHADOW_READINESS_SCHEMA);
    assert.equal(s1.mode, "SHADOW_ADVISORY_ONLY");
    assert.equal(s1.armed, false);
    assert.equal(s1.liveOrderCapable, false);
    assert.equal(s1.liveBroadcastCapable, false);
    assert.equal(s1.clock, "MONOTONIC_HRTIME_BIGINT");
    assert.equal(s1.verdict, "READY");
    assert.deepEqual(s1.blockers, []);
    assert.equal(s1.totals.totalSamples, 100);
    assert.equal(s1.totals.okSamples, 100);
    assert.equal(s1.totals.uncalibratedWallSamplesQuarantined, 100);
    assert.equal(s1.latency.decision.count, 100);
    assert.equal(s1.latency.decision.minUs, 1_000);
    assert.equal(s1.latency.decision.p50Us, 50_000);
    assert.equal(s1.latency.decision.p95Us, 95_000);
    assert.equal(s1.latency.decision.p99Us, 99_000);
    assert.equal(s1.latency.decision.maxUs, 100_000);
    assert.equal(s1.latency.decision.p50Ms, 50);
    assert.equal(s1.latency.decision.p95Ms, 95);
    assert.equal(s1.latency.decision.p99Ms, 99);
    assert.equal(s1.latency.queueWait.p50Us, 100);

    // Per-chain breakdown sorted by chainId ascending (999 -> 43114)
    assert.deepEqual(s1.chains.map((c) => c.chainId), [999, 43114]);
    assert.equal(s1.chains[0].decisionLatency.p50Ms, 25);
    assert.equal(s1.chains[1].decisionLatency.p50Ms, 75);

    // ZERO RPC URLs / API keys / tokens anywhere in serialized summary
    const serialized = JSON.stringify(s1);
    assert.ok(!serialized.includes("TOP_SECRET_ALCHEMY_KEY_999999"));
    assert.ok(!serialized.includes("ABCDEF123456"));
    assert.ok(!serialized.includes("https://"));
    assert.ok(!serialized.includes("http://"));
    assert.ok(!serialized.includes(leakySkEndpoint));
    assert.ok(s1.chains[0].endpoints.some((e) => e.endpointId.startsWith("ep_")));

    // HALT & SLA breach / non-monotonic fail-closed blockers
    const halted = g1.buildShadowReadinessSummary({ halted: true });
    assert.equal(halted.verdict, "NOT_READY");
    assert.deepEqual(halted.blockers, ["HALTED"]);

    const badRound = g1.recordRaceRound({
      chainId: 999,
      roundStartNs: 5_000_000n,
      roundEndNs: 4_000_000n, // backwards!
      results: [{ endpointId: "999-0", ok: true, rttUs: 1000 }],
    });
    assert.equal(badRound.ok, false);
    assert.equal(badRound.reason, "NON_MONOTONIC_ROUND_END");
    const afterBad = g1.buildShadowReadinessSummary();
    assert.equal(afterBad.verdict, "NOT_READY");
    assert.ok(afterBad.blockers.includes("NON_MONOTONIC_CLOCK_SAMPLES"));

    // Armed refusal
    assert.throws(
      () => createPgaRaceTelemetryGuard({ env: { PGA_LIVE_ARMED: "1" }, ...(mode === "injected_engine" ? { engine } : {}) }),
      PgaArmedRefusedError,
    );
  });
}

test("pga_gas_optimizer: runCycle integration records multi-RPC head-race telemetry with zero URL leaks", async () => {
  const guard = createPgaRaceTelemetryGuard({ env: { PGA_LIVE_ARMED: "0" }, engine, minRaceSamples: 2 });
  const cfg = loadPgaConfig({
    PGA_CHAINS: "999",
    PGA_NATIVE_USD_MICROS_999: "25000000",
  });
  const secretA = "https://fast-rpc.example.invalid/v2/KEY_ALPHA_SECRET_111";
  const secretB = "https://slow-rpc.example.invalid/v2/KEY_BETA_SECRET_222";
  const mkFetch = (head) => async (_url, init) => {
    const req = JSON.parse(init.body);
    let result;
    if (req.method === "eth_getBlockByNumber") {
      result = { number: `0x${head.toString(16)}`, timestamp: "0x6b000000", baseFeePerGas: "0x5f5e100" };
    } else if (req.method === "eth_feeHistory") {
      result = {
        oldestBlock: `0x${(head - 4n).toString(16)}`,
        baseFeePerGas: Array.from({ length: 6 }, () => "0x5f5e100"),
        gasUsedRatio: [0.4, 0.4, 0.4, 0.4, 0.4],
        reward: Array.from({ length: 5 }, () => ["0x989680", "0x1312d00", "0x2faf080", "0x5f5e100", "0xbebc200"]),
      };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify({ jsonrpc: "2.0", id: req.id, result }) };
  };
  const fixedClock = (rttUs) => ({ nowUs: () => 1_000_000, startTimer: () => 0, elapsedUs: () => rttUs });
  const cA = createRpcClient({ url: secretA, id: "999-0", fetchImpl: mkFetch(18_000_010n), clock: fixedClock(12_000), env: {} });
  const cB = createRpcClient({ url: secretB, id: "999-1", fetchImpl: mkFetch(18_000_010n), clock: fixedClock(45_000), env: {} });
  const monitor = new RaceMonitor({ endpoints: [{ id: cA.id, redacted: cA.redacted }, { id: cB.id, redacted: cB.redacted }] });

  const ctx = {
    state: { round: 0 },
    chains: [{ chain: cfg.chains[0], clients: [cA, cB], rejected: [], monitor, clock: { nowUs: () => 1_000_000 } }],
  };
  const res = await runPgaCycle({
    ctx,
    cfg,
    mode: "live",
    nowMsFn: () => 1_795_737_600_000,
    ttlMs: 5_000,
    outcomesFile: null,
    telemetryGuard: guard,
  });
  assert.equal(res.exitCode, 0);
  const summary = guard.buildShadowReadinessSummary();
  assert.equal(summary.verdict, "READY");
  assert.equal(summary.totals.totalSamples, 2);
  assert.equal(summary.totals.headWins, 1);
  assert.equal(verifyShadowReadinessSummary(summary), true);
  const text = JSON.stringify(summary);
  assert.ok(!text.includes("KEY_ALPHA_SECRET_111"));
  assert.ok(!text.includes("KEY_BETA_SECRET_222"));
  assert.ok(!text.includes("https://"));
});

// =============================================================================
// 5. Fleet-Wide Lane A Hygiene Check across All 4 Upgraded Runners
// =============================================================================

test("hygiene: all 4 upgraded runners stay Pure Lane A, zero npm deps, strictly disarmed & non-broadcast-capable", () => {
  assert.equal(KEEPER_LIVE_BROADCAST_CAPABLE, false);
  assert.equal(HIDDEN_BROADCAST_CAPABLE, false);
  assert.equal(ORACLE_BROADCAST_CAPABLE, false);
  assert.equal(PGA_LIVE_CAPABLE, false);

  const bots = [
    { dir: "keepers_evm", entry: "keeper_runner.mjs" },
    { dir: "evm_hidden_edges_bot", entry: "hidden_edges_runner.mjs" },
    { dir: "oracle_rebase_bot", entry: "oracle_rebase_runner.mjs" },
    { dir: "pga_gas_optimizer", entry: "pga_runner.mjs" },
  ];
  for (const b of bots) {
    const pkg = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, b.dir, "package.json"), "utf8"));
    assert.equal(pkg.private, true, `${b.dir} package.json private`);
    assert.equal(pkg.type, "module", `${b.dir} package.json ESM`);
    assert.equal(pkg.dependencies, undefined, `${b.dir} zero dependencies`);
    const src = fs.readFileSync(path.join(REPO_ROOT, b.dir, b.entry), "utf8");
    assert.ok(!/\bsignTransaction\b|\bchild_process\b|\brequire\(/.test(src), `${b.dir}/${b.entry} clean`);
  }
});
