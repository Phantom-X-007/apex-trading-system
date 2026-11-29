import assert from 'node:assert/strict';
import test from 'node:test';
import {
  BLOCKED_PROTOCOL_IDS,
  BoundedMemeShieldCache,
  BlockedProtocolError,
  DEFAULT_CACHE_MAX_BYTES,
  DEFAULT_CACHE_MAX_ENTRIES,
  DEFAULT_MAX_RSS_MB,
  DEFAULT_MIN_SHADOW_EVENTS,
  DRIFT_PROGRAM_ID,
  EXECUTION_MODE,
  LIVE_BROADCAST_CAPABLE,
  LIVE_ORDER_CAPABLE,
  MEME_SHADOW_GATE_SCHEMA,
  MEME_SHIELD_SLA_MS,
  MainnetGenesisError,
  MemeShadowLatencyTracker,
  SOLANA_DEVNET_GENESIS_HASH,
  SOLANA_MAINNET_GENESIS_HASH,
  SOLANA_TESTNET_GENESIS_HASH,
  ViewerLeakError,
  assertNotBlockedProtocol,
  assertSolanaMainnetGenesisHash,
  assertViewNotBlocked,
  assertViewerSafeJson,
  classifySlotFreshness,
  computePercentile,
  computeQueueDepthSlope,
  computeShieldContentSha256,
  evaluateMemeShadowGate,
  evaluateShieldWithTelemetry,
  isBlockedProtocol,
  makeMemeShieldCacheKey,
  sanitizeViewerString,
  stripMemeWorkerEnv,
  verifyMemeShadowGateSnapshot,
  verifySolanaMainnetGenesisHash,
} from '../../meme_shadow_telemetry.mjs';
import { fastShield } from '../../fast_shield.mjs';

const EPOCH = 1_800_000_000_000;
const stamp = (slot = 100, ms = 0, index = 0) => ({ slot, ms: EPOCH + ms, index });
const event = (kind, ref, data = {}, at = stamp()) => ({ kind, ref, at, ...data });
const auth = (overrides = {}, at = stamp()) =>
  event('authority', 'auth', { mintLive: false, freezeLive: false, lpLocked: true, ...overrides }, at);

function makeView({
  asset = 'So1MemeMint11111111111111111111111111111111',
  events = [auth()],
  decision = stamp(100, 10),
  launchOverrides = {},
  extra = {},
} = {}) {
  return {
    launch: event(
      'launch',
      'launch-' + asset,
      {
        chain: 'solana',
        venue: 'pump.fun',
        asset,
        deployer: 'dev-wallet',
        supply: 1_000_000n,
        earlierSuccess: true,
        socialsPresent: true,
        metadataBps: 9000n,
        ...launchOverrides,
      },
      stamp(100, 0),
    ),
    decision,
    events,
    complete: true,
    ...extra,
  };
}

// --------------------------------------------------------------------------- 1. Safety posture

test('safety constants lock module to disarmed shadow-only posture', () => {
  assert.equal(LIVE_ORDER_CAPABLE, false);
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.equal(EXECUTION_MODE, 'PAPER_SHADOW_ONLY');
  assert.equal(MEME_SHADOW_GATE_SCHEMA, 'apex.meme_shadow_gate.v1');
  assert.equal(MEME_SHIELD_SLA_MS, 50);
  assert.equal(DEFAULT_MAX_RSS_MB, 500);
  assert.equal(DEFAULT_MIN_SHADOW_EVENTS, 100);
  assert.equal(DEFAULT_CACHE_MAX_ENTRIES, 4096);
  assert.equal(DEFAULT_CACHE_MAX_BYTES, 64 * 1024 * 1024);
  assert.equal(SOLANA_MAINNET_GENESIS_HASH, '5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d');
  assert.equal(DRIFT_PROGRAM_ID, 'dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH');
});

// --------------------------------------------------------------------------- 2. Monotonic latest-event latency

test('monotonic latency tracker separates queueWaitMs, shieldCalcMs, and latestEventToDecisionMs without negative clock skew', () => {
  const tracker = new MemeShadowLatencyTracker({ slaMs: 50, maxSamples: 1000 });

  // Simulate 100 events where provider createdAt is skewed +8,500 ms ahead of local wall clock
  // (the ENGINE-AUDIT negative-clock-skew trap!). Monotonic hrtime must remain strictly positive & accurate.
  for (let i = 1; i <= 100; i++) {
    const base = BigInt(i) * 100_000_000n;
    const queueWaitNs = BigInt(i) * 100_000n; // 0.1 ms .. 10.0 ms
    const shieldCalcNs = BigInt(i) * 50_000n; // 0.05 ms .. 5.0 ms
    const sample = tracker.recordDecision({
      latestLocalEventNs: base,
      dequeuedNs: base + queueWaitNs,
      decisionCompleteNs: base + queueWaitNs + shieldCalcNs,
      queueDepth: 2,
      providerCreatedAtMs: EPOCH + i * 100 + 8500, // uncalibrated provider clock in the future
      localWallMs: EPOCH + i * 100,
    });
    assert.equal(sample.providerSkewIsolated, true);
    assert.equal(sample.providerWallDeltaMs, -8500);
    assert.ok(sample.latestEventToDecisionMs > 0);
    assert.ok(sample.queueWaitMs > 0);
    assert.ok(sample.shieldCalcMs > 0);
    assert.equal(sample.latestEventToDecisionNs, sample.queueWaitNs + sample.shieldCalcNs);
    assert.equal(sample.slaBreached, false);
  }

  const summary = tracker.summary();
  assert.equal(summary.count, 100);
  assert.equal(summary.slaBreachCount, 0);
  assert.equal(summary.slaPassed, true);
  assert.equal(summary.latestEventToDecision.p50Ms, 7.5);
  assert.equal(summary.latestEventToDecision.p95Ms, 14.25);
  assert.equal(summary.latestEventToDecision.p99Ms, 14.85);
  assert.equal(summary.queueWait.p99Ms, 9.9);
  assert.equal(summary.shieldCalc.p99Ms, 4.95);
  assert.equal(summary.queueDepth.slope, 0);
  assert.equal(summary.providerClockSkew.isolatedFromMonotonicSla, true);
  assert.equal(summary.providerClockSkew.observations, 100);
  assert.equal(summary.providerClockSkew.negativeSkewCount, 100);
});

test('monotonic latency tracker fails closed on reversed or non-BigInt clocks and enforces ring buffer cap', () => {
  const tracker = new MemeShadowLatencyTracker({ slaMs: 50, maxSamples: 4 });
  assert.throws(
    () =>
      tracker.recordDecision({
        latestLocalEventNs: 1000, // number instead of BigInt
        dequeuedNs: 2000n,
        decisionCompleteNs: 3000n,
      }),
    /BigInt/i,
  );
  assert.throws(
    () =>
      tracker.recordDecision({
        latestLocalEventNs: 5000n,
        dequeuedNs: 4999n,
        decisionCompleteNs: 6000n,
      }),
    /Monotonic clock violated/i,
  );
  assert.throws(
    () =>
      tracker.recordDecision({
        latestLocalEventNs: 5000n,
        dequeuedNs: 6000n,
        decisionCompleteNs: 5500n,
      }),
    /Monotonic clock violated/i,
  );

  // Push 6 samples into maxSamples=4 ring buffer; oldest 2 (including an SLA breach) roll out of retained window
  // while totalEvents & slaBreachCount keep exact lifetime counts.
  const durationsMs = [60, 55, 2, 4, 6, 8];
  for (let i = 0; i < durationsMs.length; i++) {
    const start = BigInt(i + 1) * 1_000_000_000n;
    const dur = BigInt(durationsMs[i]) * 1_000_000n;
    tracker.recordDecision({
      latestLocalEventNs: start,
      dequeuedNs: start + 1_000_000n,
      decisionCompleteNs: start + dur,
      queueDepth: 0,
    });
  }
  const summary = tracker.summary();
  assert.equal(summary.count, 6);
  assert.equal(summary.retainedSamples, 4);
  assert.equal(summary.slaBreachCount, 2);
  assert.equal(summary.latestEventToDecision.minMs, 2);
  assert.equal(summary.latestEventToDecision.maxMs, 8);
});

test('computePercentile and computeQueueDepthSlope handle edge cases and fail closed on bad samples', () => {
  assert.equal(computePercentile([], 99), null);
  assert.equal(computePercentile([5, 1, 3, 2, 4], 50), 3);
  assert.equal(computePercentile([5, 1, 3, 2, 4], 99), 5);
  assert.throws(() => computePercentile([1, Number.NaN], 50), /Non-finite/i);
  assert.throws(() => computePercentile([1, 2], 101), /percentile/i);

  assert.equal(computeQueueDepthSlope([]), 0);
  assert.equal(computeQueueDepthSlope([3]), 0);
  assert.equal(computeQueueDepthSlope([4, 4, 4, 4, 4]), 0);
  assert.ok(computeQueueDepthSlope([1, 2, 3, 4, 5]) > 0);
  assert.ok(computeQueueDepthSlope([5, 4, 3, 2, 1]) < 0);
  assert.equal(
    computeQueueDepthSlope([
      { elapsedSec: 0, depth: 10 },
      { elapsedSec: 10, depth: 5 },
      { elapsedSec: 20, depth: 0 },
    ]),
    -0.5,
  );
  assert.throws(() => computeQueueDepthSlope([1, -1]), /non-negative/i);
  assert.throws(() => computeQueueDepthSlope([1, Number.POSITIVE_INFINITY]), /non-negative/i);
  assert.throws(
    () =>
      computeQueueDepthSlope([
        { elapsedSec: 10, depth: 1 },
        { elapsedSec: 5, depth: 2 },
      ]),
    /non-decreasing/i,
  );
});

// --------------------------------------------------------------------------- 3. BoundedMemeShieldCache

test('BoundedMemeShieldCache reuses unchanged shield verdicts and immediately invalidates on authority, LP, bundler, or slotFreshness mutation', () => {
  const cache = new BoundedMemeShieldCache();
  let computeCalls = 0;
  const runShield = (view, freshness = 'fresh:lag<=2') => {
    const contentSha256 = computeShieldContentSha256(view);
    return cache.getOrCompute(
      { mint: view.launch.asset, contentSha256, slotFreshness: freshness },
      () => {
        computeCalls++;
        return fastShield(view);
      },
    );
  };

  // Same mint/bonding-curve state evaluated at two subsequent decision ticks -> HIT!
  const v1 = makeView({ decision: stamp(100, 10) });
  const v2Unchanged = makeView({ decision: stamp(101, 410) });
  const r1 = runShield(v1);
  const r2 = runShield(v2Unchanged);
  assert.equal(r1.hit, false);
  assert.equal(r2.hit, true);
  assert.equal(r1.value.allowed, true);
  assert.equal(r2.value.allowed, true);
  assert.equal(computeCalls, 1);

  // Authority mutation (mintLive flips true) -> IMMEDIATE MISS & rejection!
  const vMintLive = makeView({ events: [auth({ mintLive: true })], decision: stamp(101, 420) });
  const rMintLive = runShield(vMintLive);
  assert.equal(rMintLive.hit, false);
  assert.equal(rMintLive.value.allowed, false);
  assert.ok(rMintLive.value.flags.includes('authorities'));
  assert.equal(computeCalls, 2);

  // LP mutation (lpLocked flips false) -> IMMEDIATE MISS & rejection!
  const vLpUnlocked = makeView({ events: [auth({ lpLocked: false })], decision: stamp(101, 430) });
  const rLp = runShield(vLpUnlocked);
  assert.equal(rLp.hit, false);
  assert.equal(rLp.value.allowed, false);
  assert.equal(computeCalls, 3);

  // Bundler mutation (same-block bundle > 10%) -> IMMEDIATE MISS & rejection!
  const vBundler = makeView({
    events: [auth(), event('buy', 'bundle-1', { buyer: 'bundler-a', quantity: 150_000n, bundle: 'launch' }, stamp(100, 1))],
    decision: stamp(101, 440),
  });
  const rBundler = runShield(vBundler);
  assert.equal(rBundler.hit, false);
  assert.equal(rBundler.value.allowed, false);
  assert.ok(rBundler.value.flags.includes('same_block_bundle'));
  assert.equal(computeCalls, 4);

  // Raw bonding-curve byte mutation -> IMMEDIATE MISS!
  const vBytesA = makeView({ extra: { accountBytes: Buffer.from([1, 2, 3, 4]) } });
  const vBytesB = makeView({ extra: { accountBytes: Buffer.from([1, 2, 3, 5]) } });
  assert.equal(runShield(vBytesA).hit, false);
  assert.equal(runShield(vBytesA).hit, true);
  assert.equal(runShield(vBytesB).hit, false);

  // slotFreshness change -> IMMEDIATE MISS; stale freshness is NEVER served or cached!
  const rNewFreshness = runShield(v1, 'fresh:lag<=1');
  assert.equal(rNewFreshness.hit, false);
  const stale = classifySlotFreshness({ dataSlot: 100n, currentSlot: 125n, maxSlotLag: 10n });
  assert.equal(stale.fresh, false);
  const rStale1 = runShield(v1, stale);
  const rStale2 = runShield(v1, stale);
  assert.equal(rStale1.hit, false);
  assert.equal(rStale1.cached, false);
  assert.equal(rStale2.hit, false);

  // Explicit mint invalidation clears all entries for that mint.
  const removed = cache.invalidateMint(v1.launch.asset);
  assert.ok(removed >= 5);
  assert.equal(cache.size, 0);
  assert.equal(cache.currentBytes, 0);
});

test('BoundedMemeShieldCache enforces both maxEntries and maxBytes LRU bounds strictly', () => {
  // 1) Entry-count bound + true LRU promotion
  const entryCache = new BoundedMemeShieldCache({ maxEntries: 3, maxBytes: 1024 * 1024 });
  const sha = 'a'.repeat(64);
  entryCache.set({ mint: 'mint-1', contentSha256: sha, slotFreshness: 'fresh' }, { ok: 1 }, { estimatedBytes: 512 });
  entryCache.set({ mint: 'mint-2', contentSha256: sha, slotFreshness: 'fresh' }, { ok: 2 }, { estimatedBytes: 512 });
  entryCache.set({ mint: 'mint-3', contentSha256: sha, slotFreshness: 'fresh' }, { ok: 3 }, { estimatedBytes: 512 });
  // Touch mint-1 so mint-2 becomes least-recently-used.
  assert.deepEqual(entryCache.get({ mint: 'mint-1', contentSha256: sha, slotFreshness: 'fresh' }), { ok: 1 });
  entryCache.set({ mint: 'mint-4', contentSha256: sha, slotFreshness: 'fresh' }, { ok: 4 }, { estimatedBytes: 512 });

  assert.equal(entryCache.size, 3);
  assert.equal(entryCache.has({ mint: 'mint-2', contentSha256: sha, slotFreshness: 'fresh' }), false);
  assert.equal(entryCache.has({ mint: 'mint-1', contentSha256: sha, slotFreshness: 'fresh' }), true);
  assert.equal(entryCache.stats().evictionsByEntries, 1);

  // 2) Byte bound + oversized skip (never violates currentBytes <= maxBytes)
  const byteCache = new BoundedMemeShieldCache({ maxEntries: 100, maxBytes: 1000 });
  assert.equal(
    byteCache.set({ mint: 'mint-a', contentSha256: sha, slotFreshness: 'fresh' }, { v: 'a' }, { estimatedBytes: 400 }),
    true,
  );
  assert.equal(
    byteCache.set({ mint: 'mint-b', contentSha256: sha, slotFreshness: 'fresh' }, { v: 'b' }, { estimatedBytes: 400 }),
    true,
  );
  assert.equal(byteCache.currentBytes, 800);
  // Adding 400 bytes must evict mint-a to stay <= 1000 bytes.
  assert.equal(
    byteCache.set({ mint: 'mint-c', contentSha256: sha, slotFreshness: 'fresh' }, { v: 'c' }, { estimatedBytes: 400 }),
    true,
  );
  assert.equal(byteCache.currentBytes, 800);
  assert.equal(byteCache.has({ mint: 'mint-a', contentSha256: sha, slotFreshness: 'fresh' }), false);
  assert.equal(byteCache.stats().evictionsByBytes, 1);

  // Single entry larger than maxBytes is rejected without blowing the bound.
  assert.equal(
    byteCache.set({ mint: 'mint-huge', contentSha256: sha, slotFreshness: 'fresh' }, { v: 'huge' }, { estimatedBytes: 1001 }),
    false,
  );
  assert.equal(byteCache.currentBytes, 800);
  assert.equal(byteCache.stats().oversizedSkips, 1);

  // Promises/thenables are refused.
  assert.throws(
    () => byteCache.set({ mint: 'mint-p', contentSha256: sha, slotFreshness: 'fresh' }, Promise.resolve(1)),
    /thenables/i,
  );
});

// --------------------------------------------------------------------------- 4. Worker Secret-Stripping, Mainnet Genesis, Drift Blocklist

test('stripMemeWorkerEnv strips all secrets, keys, RPC URLs, and armed flags while forcing MEME_JITO_LIVE_ARMED=0', () => {
  const dirtyEnv = {
    PATH: '/usr/local/bin:/usr/bin',
    TZ: 'UTC',
    NODE_ENV: 'production',
    MEME_JITO_MAX_CONCURRENT: '3',
    MEME_JITO_STAKE_LAMPORTS: '200000000',
    MEME_JITO_LIVE_ARMED: '1',
    SOL_JITO_LIVE_ARMED: '1',
    APEX_MEV_LIVE_ARMED: '1',
    PRIVATE_KEY: '0x' + 'a'.repeat(64),
    SOLANA_PRIVATE_KEY: '[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32]',
    HL_MAINNET_AGENT_KEY: '0x' + 'b'.repeat(64),
    HELIUS_API_KEY: 'helius-secret-key-99999',
    TRITON_TOKEN: 'triton-secret-token',
    MEME_JITO_RPC_URLS: 'https://mainnet.helius-rpc.com/?api-key=supersecret123456',
    X_JITO_AUTH: 'jito-uuid-secret',
    MNEMONIC: 'abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about',
    INNOCENT_URL_VAR: 'grpcs://user:pass@laserstream.example/secret-path',
    INNOCENT_HEX_VAR: '0x' + 'f'.repeat(64),
    INNOCENT_MNEMONIC_VAR: 'alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima',
    AWS_SECRET_ACCESS_KEY: 'AKIA1234567890ABCDEF',
    TELEGRAM_BOT_TOKEN: '123456:ABC-DEF',
    SOLANA_KEY_PATH: '/etc/apex/hot.json',
    CUSTOM_SAFE_TAG: 'eu-frankfurt-shadow',
  };
  const snapshot = { ...dirtyEnv };
  const cleaned = stripMemeWorkerEnv(dirtyEnv);

  // Input must not be mutated.
  assert.deepEqual(dirtyEnv, snapshot);

  // Forced disarmed!
  assert.equal(cleaned.MEME_JITO_LIVE_ARMED, '0');
  // Safe runtime vars preserved.
  assert.equal(cleaned.PATH, '/usr/local/bin:/usr/bin');
  assert.equal(cleaned.TZ, 'UTC');
  assert.equal(cleaned.NODE_ENV, 'production');
  assert.equal(cleaned.MEME_JITO_MAX_CONCURRENT, '3');
  assert.equal(cleaned.MEME_JITO_STAKE_LAMPORTS, '200000000');
  assert.equal(cleaned.CUSTOM_SAFE_TAG, 'eu-frankfurt-shadow');

  // Every secret/URL/foreign-armed var stripped!
  for (const forbidden of [
    'SOL_JITO_LIVE_ARMED',
    'APEX_MEV_LIVE_ARMED',
    'PRIVATE_KEY',
    'SOLANA_PRIVATE_KEY',
    'HL_MAINNET_AGENT_KEY',
    'HELIUS_API_KEY',
    'TRITON_TOKEN',
    'MEME_JITO_RPC_URLS',
    'X_JITO_AUTH',
    'MNEMONIC',
    'INNOCENT_URL_VAR',
    'INNOCENT_HEX_VAR',
    'INNOCENT_MNEMONIC_VAR',
    'AWS_SECRET_ACCESS_KEY',
    'TELEGRAM_BOT_TOKEN',
    'SOLANA_KEY_PATH',
  ]) {
    assert.equal(Object.hasOwn(cleaned, forbidden), false, `Expected ${forbidden} to be stripped`);
  }

  // Strict allowlist mode drops unknown custom keys too.
  const strict = stripMemeWorkerEnv(dirtyEnv, { strictAllowlist: true });
  assert.equal(strict.MEME_JITO_LIVE_ARMED, '0');
  assert.equal(strict.TZ, 'UTC');
  assert.equal(Object.hasOwn(strict, 'CUSTOM_SAFE_TAG'), false);
});

test('verifySolanaMainnetGenesisHash accepts only exact mainnet-beta genesis and rejects devnet/testnet/malformed', () => {
  const ok = verifySolanaMainnetGenesisHash(SOLANA_MAINNET_GENESIS_HASH);
  assert.equal(ok.ok, true);
  assert.equal(ok.cluster, 'mainnet-beta');
  assert.equal(ok.genesisHash, SOLANA_MAINNET_GENESIS_HASH);
  assert.doesNotThrow(() => assertSolanaMainnetGenesisHash(SOLANA_MAINNET_GENESIS_HASH));

  const devnet = verifySolanaMainnetGenesisHash(SOLANA_DEVNET_GENESIS_HASH);
  assert.equal(devnet.ok, false);
  assert.equal(devnet.cluster, 'devnet');
  assert.equal(devnet.reason, 'NON_MAINNET_GENESIS_HASH');

  const testnet = verifySolanaMainnetGenesisHash(SOLANA_TESTNET_GENESIS_HASH);
  assert.equal(testnet.ok, false);
  assert.equal(testnet.cluster, 'testnet');

  for (const bad of ['', '   ', ` ${SOLANA_MAINNET_GENESIS_HASH}`, null, undefined, 123, 'https://secret.rpc/?api-key=xyz']) {
    const res = verifySolanaMainnetGenesisHash(bad);
    assert.equal(res.ok, false);
    assert.throws(() => assertSolanaMainnetGenesisHash(bad), MainnetGenesisError);
  }
});

test('Drift hard-blocklist blocks Drift program ID and protocol variants across helpers, cache, and views', () => {
  assert.ok(BLOCKED_PROTOCOL_IDS.has(DRIFT_PROGRAM_ID.toLowerCase()));
  for (const bad of [
    DRIFT_PROGRAM_ID,
    DRIFT_PROGRAM_ID.toLowerCase(),
    'drift',
    'drift_v2',
    'DRIFT-PROTOCOL',
    'drift_perp',
    `program:${DRIFT_PROGRAM_ID}`,
  ]) {
    assert.equal(isBlockedProtocol(bad), true, bad);
    assert.throws(() => assertNotBlockedProtocol(bad), BlockedProtocolError);
  }
  for (const ok of ['pump.fun', 'letsbonk', 'raydium', 'pumpswap', 'orca', 'meteora']) {
    assert.equal(isBlockedProtocol(ok), false, ok);
  }

  assert.throws(
    () => assertViewNotBlocked(makeView({ extra: { programIds: [DRIFT_PROGRAM_ID] } })),
    BlockedProtocolError,
  );
  assert.throws(
    () =>
      assertViewNotBlocked(
        makeView({
          events: [auth(), event('buy', 'b1', { buyer: 'u1', quantity: 1n, programId: DRIFT_PROGRAM_ID })],
        }),
      ),
    BlockedProtocolError,
  );
  assert.throws(
    () => makeMemeShieldCacheKey({ mint: DRIFT_PROGRAM_ID, contentSha256: 'b'.repeat(64), slotFreshness: 'fresh' }),
    BlockedProtocolError,
  );
});

// --------------------------------------------------------------------------- 5. Integrated evaluation & 30m Go/No-Go Gate

test('evaluateShieldWithTelemetry runs disarmed, caches unchanged state, isolates skew, and blocks Drift & non-mainnet', () => {
  const cache = new BoundedMemeShieldCache();
  const ticks = [1_000_000_000n, 1_002_000_000n, 2_000_000_000n, 2_000_200_000n];
  let idx = 0;
  const nowNs = () => ticks[idx++];
  const tracker = new MemeShadowLatencyTracker({ slaMs: 50, nowNs });
  const view = makeView();

  const first = evaluateShieldWithTelemetry(view, {
    cache,
    tracker,
    slotFreshness: 'fresh:lag<=2',
    localEventNs: 999_000_000n, // 1 ms queue wait + 2 ms shield calc = 3 ms e2e
    queueDepth: 1,
    providerCreatedAtMs: EPOCH + 999_999,
    localWallMs: EPOCH,
    genesisHash: SOLANA_MAINNET_GENESIS_HASH,
    env: { MEME_JITO_LIVE_ARMED: '0' },
    nowNs,
  });
  assert.equal(first.cacheHit, false);
  assert.equal(first.report.allowed, true);
  assert.equal(first.timing.queueWaitMs, 1);
  assert.equal(first.timing.shieldCalcMs, 2);
  assert.equal(first.timing.latestEventToDecisionMs, 3);

  const second = evaluateShieldWithTelemetry(makeView({ decision: stamp(101, 400) }), {
    cache,
    tracker,
    slotFreshness: 'fresh:lag<=2',
    localEventNs: 1_999_500_000n, // 0.5 ms queue wait + 0.2 ms cache hit = 0.7 ms e2e
    queueDepth: 1,
    genesisHash: SOLANA_MAINNET_GENESIS_HASH,
    env: { MEME_JITO_LIVE_ARMED: '0' },
    nowNs,
  });
  assert.equal(second.cacheHit, true);
  assert.equal(second.timing.latestEventToDecisionMs, 0.7);

  // Armed env fails closed immediately.
  assert.throws(
    () => evaluateShieldWithTelemetry(view, { env: { MEME_JITO_LIVE_ARMED: '1' } }),
    /must be 0/i,
  );
  // Devnet genesis fails closed immediately.
  assert.throws(
    () => evaluateShieldWithTelemetry(view, { genesisHash: SOLANA_DEVNET_GENESIS_HASH, env: {} }),
    MainnetGenesisError,
  );
});

test('evaluateMemeShadowGate emits deterministic viewer-safe apex.meme_shadow_gate.v1 GO report when all bars pass', () => {
  const tracker = new MemeShadowLatencyTracker({ slaMs: 50 });
  for (let i = 0; i < 120; i++) {
    const t0 = BigInt(i + 1) * 100_000_000n;
    tracker.recordDecision({
      latestLocalEventNs: t0,
      dequeuedNs: t0 + 1_500_000n,
      decisionCompleteNs: t0 + 4_500_000n, // 4.5 ms e2e (< 50 ms)
      queueDepth: 2,
    });
  }
  const cache = new BoundedMemeShieldCache();
  cache.set({ mint: 'mint-x', contentSha256: 'c'.repeat(64), slotFreshness: 'fresh' }, { allowed: true });

  const params = {
    tracker,
    cache,
    peakRssMb: 215.4,
    honeypotEscapeCount: 0,
    broadcastsAttempted: 0,
    genesisHash: SOLANA_MAINNET_GENESIS_HASH,
    soakDurationSec: 1800,
    programsSeen: ['6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P'],
    region: 'eu-frankfurt',
    notes: '30m shadow soak clean',
  };

  const r1 = evaluateMemeShadowGate(params, { env: { MEME_JITO_LIVE_ARMED: '0' }, requireMainnetGenesis: true, requireFullSoakDuration: true });
  const r2 = evaluateMemeShadowGate(params, { env: { MEME_JITO_LIVE_ARMED: '0' }, requireMainnetGenesis: true, requireFullSoakDuration: true });

  assert.equal(r1.schema, 'apex.meme_shadow_gate.v1');
  assert.equal(r1.go, true);
  assert.equal(r1.verdict, 'GO');
  assert.deepEqual(r1.failedChecks, []);
  assert.equal(r1.liveOrderCapable, false);
  assert.equal(r1.liveBroadcastCapable, false);
  assert.equal(r1.metrics.shieldP99Ms, 4.5);
  assert.equal(r1.metrics.peakRssMb, 215.4);
  assert.equal(r1.metrics.queueDepthSlope, 0);
  assert.equal(r1.metrics.honeypotEscapeCount, 0);
  assert.equal(r1.metrics.broadcastsAttempted, 0);
  assert.equal(r1.metrics.shadowEvents, 120);
  assert.equal(r1.snapshotSha256, r2.snapshotSha256);
  assert.equal(JSON.stringify(r1), JSON.stringify(r2));
  assert.equal(verifyMemeShadowGateSnapshot(r1), true);
  assert.equal(verifyMemeShadowGateSnapshot({ ...r1, go: false }), false);
});

test('evaluateMemeShadowGate fails closed on EVERY breached threshold, missing/NaN metric, Drift hit, non-mainnet, or loosened bar', () => {
  const passing = {
    shieldP99Ms: 18.2,
    peakRssMb: 310,
    queueDepthSlope: 0,
    honeypotEscapeCount: 0,
    broadcastsAttempted: 0,
    shadowEvents: 100,
    genesisHash: SOLANA_MAINNET_GENESIS_HASH,
    soakDurationSec: 1800,
  };
  assert.equal(evaluateMemeShadowGate(passing, { env: {} }).go, true);

  const cases = [
    ['shield_p99_sla', { shieldP99Ms: 50 }],
    ['shield_p99_sla', { shieldP99Ms: Number.NaN }],
    ['shield_p99_sla', { shieldP99Ms: undefined }],
    ['peak_rss_limit', { peakRssMb: 500 }],
    ['peak_rss_limit', { peakRssMb: Number.POSITIVE_INFINITY }],
    ['queue_depth_stability', { queueDepthSlope: 0.001 }],
    ['queue_depth_stability', { queueDepthSlope: undefined, queueDepthSamples: [1, 2, 4, 8] }],
    ['zero_honeypot_escapes', { honeypotEscapeCount: 1 }],
    ['zero_honeypot_escapes', { honeypotEscapeCount: -1 }],
    ['zero_broadcasts_attempted', { broadcastsAttempted: 1 }],
    ['min_shadow_events', { shadowEvents: 99 }],
    ['drift_blocklist_clean', { programsSeen: [DRIFT_PROGRAM_ID] }],
    ['drift_blocklist_clean', { driftViolationCount: 1 }],
    ['mainnet_genesis_verified', { genesisHash: SOLANA_DEVNET_GENESIS_HASH }],
    ['soak_duration_min', { soakDurationSec: 1799 }],
  ];

  for (const [expectedFailedCheck, override] of cases) {
    const res = evaluateMemeShadowGate({ ...passing, ...override }, { env: {} });
    assert.equal(res.go, false, `Expected NO_GO for ${expectedFailedCheck}`);
    assert.equal(res.verdict, 'NO_GO');
    assert.ok(res.failedChecks.includes(expectedFailedCheck), `Expected ${expectedFailedCheck} in ${res.failedChecks}`);
  }

  // Armed env fails closed.
  assert.throws(() => evaluateMemeShadowGate(passing, { env: { MEME_JITO_LIVE_ARMED: '1' } }), /must be 0/i);

  // Hard Line 4: loosening bars via options is strictly rejected.
  assert.throws(() => evaluateMemeShadowGate(passing, { env: {}, maxShieldP99Ms: 55 }), /maxShieldP99Ms/i);
  assert.throws(() => evaluateMemeShadowGate(passing, { env: {}, maxPeakRssMb: 600 }), /maxPeakRssMb/i);
  assert.throws(() => evaluateMemeShadowGate(passing, { env: {}, maxQueueDepthSlope: 0.1 }), /maxQueueDepthSlope/i);
  assert.throws(() => evaluateMemeShadowGate(passing, { env: {}, minShadowEvents: 50 }), /minShadowEvents/i);
});

test('viewer-safe gate report strips RPC URLs, API keys, private keys, and host paths with zero leakage', () => {
  const hostPath = 'C:\\Users\\Owner\\apex\\secret.env';
  const rawKey = '0x' + 'a1'.repeat(32);
  const rpcUrl = 'https://mainnet.helius-rpc.com/?api-key=live-secret-token-987654321';
  const report = evaluateMemeShadowGate(
    {
      shieldP99Ms: 12.5,
      peakRssMb: 240,
      queueDepthSlope: -0.02,
      honeypotEscapeCount: 0,
      broadcastsAttempted: 0,
      shadowEvents: 250,
      region: 'eu-ams',
      notes: `rpc=${rpcUrl} key=${rawKey} path=${hostPath} Bearer secretBearerToken12345`,
    },
    { env: {} },
  );

  const serialized = JSON.stringify(report);
  assert.doesNotThrow(() => assertViewerSafeJson(serialized));
  for (const leak of ['helius-rpc.com', 'live-secret-token', rawKey, 'Users', 'secretBearerToken']) {
    assert.equal(serialized.includes(leak), false, `Viewer JSON leaked ${leak}`);
  }

  // Direct leak auditor rejects unsanitized secrets/URLs/paths.
  for (const bad of [
    `{"rpc":"${rpcUrl}"}`,
    `{"k":"${rawKey}"}`,
    '{"pem":"-----BEGIN PRIVATE KEY-----"}',
    '{"p":"C:/Users/Alice/repo"}',
    '{"kp":[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32]}',
  ]) {
    assert.throws(() => assertViewerSafeJson(bad), ViewerLeakError);
  }
  assert.ok(!sanitizeViewerString(rpcUrl).includes('helius-rpc.com'));
});
