import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  MAINNET_CHAIN_IDENTIFIER,
  ReferenceGasPriceCache,
  createSuiStreamingTransport,
  makeSuiGraphqlClient,
  mapWithConcurrency,
  normalizeGraphqlSimulation,
  parseSuiTimestampMs,
  redactUrl,
  validateArmedSuiRpcUrl,
} from '../../sui_rpc.mjs';
import {
  DeepBookV3Error,
  MC_Q64_ONE,
  MULTICHAIN_AMM_CONTRACT,
  getDeepBookKernelStatus,
  loadDeepBookNativeKernel,
  prescreenDeepBookCandidate,
  quoteDeepBookV3Clob,
  registerDeepBookNativeKernel,
  unregisterDeepBookNativeKernel,
} from '../../deepbook_v3_prescreen.mjs';
import {
  DISARMED_EXIT_CODE,
  LANE_B_PROMOTION_REQUIRED,
  LIVE_BROADCAST_CAPABLE,
  SuiLiveArmViolationError,
  createDisarmedLaneASigner,
  enforceDisarmedCli,
} from '../../ptb_signer_seam.mjs';
import {
  SuiGasCoinPoolN16,
  createSuiBreaker,
  createSuiKeeper,
  loadSuiConfig,
  runCli,
  scanMultiHopSuiBeamRoutes,
} from '../../sui_keeper.mjs';
import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';

const MODULE_DIR = fileURLToPath(new URL('.', import.meta.url));
const KEEPER_SCRIPT = resolve(MODULE_DIR, '../../sui_keeper.mjs');

const SUI = '0x2::sui::SUI';
const LST = '0x9::lst::LST';
const TREASURY = `0x${'b'.repeat(64)}`;
const OPERATOR = `0x${'a'.repeat(64)}`;
const NOW = 1_795_737_600_000;
const GAS = { computationCost: '100', storageCost: '20', storageRebate: '40' };

const baseFlash = {
  packageId: '0x5',
  pool: { objectId: '0x12', initialSharedVersion: '2', mutable: true },
  baseType: SUI,
  quoteType: '0x8::usdc::USDC',
  side: 'base',
  amount: '10000',
};

const makeStage = (name, inputType, outputType) => ({
  inputType,
  outputType,
  calls: [{ target: `0x14::protocol::${name}`, args: ['$coin'] }],
});

const makePlan = (overrides = {}) => ({
  flash: baseFlash,
  treasury: TREASURY,
  minProfitUnits: '200',
  protocol: 'spring_sui',
  dex: 'cetus',
  direction: 'discount',
  conversion: makeStage('unstake', LST, SUI),
  swap: makeStage('swap', SUI, LST),
  ...overrides,
});

function tempDir(t) {
  const dir = mkdtempSync(join(process.env.TEMP ?? process.env.TMPDIR ?? '/tmp', 'sui-stream-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function encodeU64ProfitB64(mist) {
  const buf = Buffer.alloc(8);
  buf.writeBigUInt64LE(BigInt(mist));
  return buf.toString('base64');
}

function makeGraphqlFetchFixture({
  chainId = MAINNET_CHAIN_IDENTIFIER,
  seq = 100,
  timestampIso = new Date(NOW - 20).toISOString(),
  epoch = '510',
  referenceGasPrice = '750',
  balance = '5000000000',
  profitMist = 500n,
  rttDelayMs = 0,
  failGraphql = false,
  onCall = null,
} = {}) {
  const calls = [];
  let inFlightSim = 0;
  let peakInFlightSim = 0;

  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    const isGql = typeof body.query === 'string';
    const isSim = isGql
      ? body.query.includes('simulateTransaction')
      : body.method === 'sui_devInspectTransactionBlock';
    if (isSim) {
      inFlightSim += 1;
      if (inFlightSim > peakInFlightSim) peakInFlightSim = inFlightSim;
    }
    calls.push({ url, body, isGql, isSim });
    onCall?.({ url, body, isGql, isSim });
    if (rttDelayMs > 0) await new Promise((r) => setTimeout(r, rttDelayMs));
    try {
      if (isGql) {
        if (failGraphql) {
          return { ok: false, status: 503, json: async () => ({ errors: [{ message: 'secret-provider-error' }] }) };
        }
        const q = body.query;
        if (q.includes('chainIdentifier')) {
          return { ok: true, json: async () => ({ data: { chainIdentifier: chainId } }) };
        }
        if (q.includes('simulateTransaction')) {
          const outputs = Array.from({ length: 8 }, () => ({ returnValues: [] }));
          // Live schema (Wave 58): transaction: JSON!, effects.executionError, CommandOutput { argument value { type bcs } }
          assert.ok(q.includes('transaction: $transaction') && q.includes('doGasSelection: true') && q.includes('executionError'));
          assert.ok(!/error(?!\w)/.test(q.replace(/executionError/g, '')), 'no top-level error field');
          assert.equal(typeof body.variables?.transaction?.bcs?.value, 'string');
          outputs[7] = {
            returnValues: [{ argument: { __typename: 'Result' }, value: { type: { repr: 'u64' }, bcs: encodeU64ProfitB64(profitMist) } }],
          };
          return {
            ok: true,
            json: async () => ({
              data: {
                simulateTransaction: {
                  effects: {
                    status: 'SUCCESS',
                    executionError: null,
                    gasEffects: { gasSummary: GAS },
                  },
                  outputs,
                },
              },
            }),
          };
        }
        if (q.includes('ApexTickSnapshot') || q.includes('ApexCheckpointHeader') || q.includes('ApexCheckpointBySeq')) {
          const data = {
            checkpoint: {
              sequenceNumber: seq,
              timestamp: timestampIso,
              digest: 'DigestCheckpoint123',
              epoch: { epochId: epoch, referenceGasPrice },
            },
          };
          if (q.includes('ApexCheckpointBySeq')) assert.ok(q.includes('checkpoint(sequenceNumber: $seq)'), 'live checkpoint arg');
          if (q.includes('address(')) {
            assert.ok(q.includes('balance(coinType: $coinType)') && !q.includes('balance(type:'), 'live balance arg');
            data.address = {
              balance: { totalBalance: balance, coinType: { repr: SUI } },
            };
          }
          return { ok: true, json: async () => ({ data }) };
        }
        if (q.includes('ApexRefGasPrice')) {
          return { ok: true, json: async () => ({ data: { epoch: { epochId: epoch, referenceGasPrice } } }) };
        }
        if (q.includes('ApexBalance')) {
          return {
            ok: true,
            json: async () => ({
              data: { address: { balance: { totalBalance: balance, coinType: { repr: SUI } } } },
            }),
          };
        }
        return { ok: false, status: 400, json: async () => ({ errors: [{ message: 'unknown query' }] }) };
      }

      // JSON-RPC private fullnode fallback
      const { id, method } = body;
      let result;
      if (method === 'sui_getChainIdentifier') result = chainId;
      else if (method === 'sui_getLatestCheckpointSequenceNumber') result = String(seq);
      else if (method === 'sui_getCheckpoint') result = { sequenceNumber: String(seq), timestampMs: String(Date.parse(timestampIso)), epoch };
      else if (method === 'sui_getReferenceGasPrice') result = referenceGasPrice;
      else if (method === 'suix_getBalance') result = { totalBalance: balance, coinType: SUI };
      else if (method === 'sui_devInspectTransactionBlock') {
        const profitBytes = Buffer.alloc(8);
        profitBytes.writeBigUInt64LE(BigInt(profitMist));
        const results = [];
        results[7] = { returnValues: [[Array.from(profitBytes), 'u64']] };
        result = { effects: { status: { status: 'success' }, gasUsed: GAS }, results };
      }
      return { ok: true, json: async () => ({ jsonrpc: '2.0', id, result }) };
    } finally {
      if (isSim) inFlightSim -= 1;
    }
  };

  return {
    fetch: fetchImpl,
    calls,
    get peakInFlightSim() { return peakInFlightSim; },
    setFailGraphql(flag) { failGraphql = flag; },
    setSeq(nextSeq, nextIso) {
      seq = nextSeq;
      if (nextIso) timestampIso = nextIso;
    },
  };
}

// =============================================================================
// 1. Strict Armed RPC URL Validation & Secret Redaction
// =============================================================================

test('validateArmedSuiRpcUrl enforces strict HTTPS-only (loopback HTTP allowed) and rejects credentials & bad schemes', () => {
  const gql = validateArmedSuiRpcUrl('https://graphql.mainnet.sui.io/graphql');
  assert.equal(gql.ok, true);
  assert.equal(gql.protocolKind, 'graphql');
  assert.equal(gql.redacted, 'https://graphql.mainnet.sui.io');

  const loop = validateArmedSuiRpcUrl('http://127.0.0.1:9000/graphql');
  assert.equal(loop.ok, true);
  assert.equal(loop.loopback, true);
  assert.equal(loop.protocolKind, 'graphql');

  const loopV6 = validateArmedSuiRpcUrl('http://[::1]:9000');
  assert.equal(loopV6.ok, true);
  assert.equal(loopV6.loopback, true);

  assert.equal(validateArmedSuiRpcUrl('http://127.0.0.1:9000', { allowLoopbackHttp: false }).reason, 'HTTP_NOT_LOOPBACK');
  assert.equal(validateArmedSuiRpcUrl('http://remote-node.example.com:9000').reason, 'HTTP_NOT_LOOPBACK');
  assert.equal(validateArmedSuiRpcUrl('https://user:secret@rpc.example.com/graphql').reason, 'CREDENTIALS_IN_URL');
  assert.equal(validateArmedSuiRpcUrl('https://rpc.example.com/graphql#frag').reason, 'HASH_NOT_ALLOWED');
  assert.equal(validateArmedSuiRpcUrl('ws://rpc.example.com').reason, 'SCHEME_NOT_ALLOWED');
  assert.equal(validateArmedSuiRpcUrl('grpcs://private-sui-grpc.internal:443').reason, 'SCHEME_NOT_ALLOWED');

  const grpcOk = validateArmedSuiRpcUrl('grpcs://private-sui-grpc.internal:443', { allowGrpc: true });
  assert.equal(grpcOk.ok, true);
  assert.equal(grpcOk.protocolKind, 'grpc');
  assert.equal(validateArmedSuiRpcUrl('grpc://remote-grpc.example.com:443', { allowGrpc: true }).reason, 'HTTP_NOT_LOOPBACK');
  assert.equal(validateArmedSuiRpcUrl('grpc://localhost:9000', { allowGrpc: true }).ok, true);

  // Redaction of gRPC URLs, x-api-key, x-token, Bearer tokens
  const dirty = 'err grpcs://u:s3cr3t@host.internal:443/v2/key123 x-api-key=myApiKey99 x-token:tokABC Bearer jwtVal';
  const clean = redactUrl(dirty);
  for (const leaked of ['s3cr3t', 'key123', 'myApiKey99', 'tokABC', 'jwtVal']) {
    assert.ok(!clean.includes(leaked), `secret leaked: ${leaked}`);
  }
});

// =============================================================================
// 2. Sui GraphQL Client, Normalization, Streaming Transport & JSON-RPC Failover
// =============================================================================

test('makeSuiGraphqlClient bundles tick snapshot into 1 RTT, parses ISO timestamps, and normalizes simulateTransaction', async () => {
  const fx = makeGraphqlFetchFixture({ seq: 420, epoch: '512', referenceGasPrice: '800' });
  const client = makeSuiGraphqlClient('https://sui-gql.test/graphql', { fetch: fx.fetch });

  assert.equal(await client.verify(), MAINNET_CHAIN_IDENTIFIER);
  assert.equal(await client.verify(), MAINNET_CHAIN_IDENTIFIER); // cached
  assert.equal(fx.calls.length, 1);

  const snap = await client.fetchTickSnapshot({ owner: OPERATOR });
  assert.equal(fx.calls.length, 2); // exactly 1 RTT for checkpoint + epoch + gasPrice + balance!
  assert.equal(snap.checkpoint.sequenceNumber, '420');
  assert.equal(snap.checkpoint.epoch, '512');
  assert.equal(snap.checkpoint.referenceGasPrice, '800');
  assert.equal(snap.checkpoint.timestampNum, NOW - 20);
  assert.equal(snap.balance.totalBalance, '5000000000');

  const sim = await client.simulateTransaction(OPERATOR, encodePtb(buildDeepBookLstArbPtb(makePlan())), '800');
  assert.equal(sim.effects.status.status, 'success');
  assert.equal(sim.effects.gasUsed.computationCost, '100');
  const rawBytes = sim.results[7].returnValues[0][0];
  assert.equal(Buffer.from(rawBytes).readBigUInt64LE(), 500n);

  const errSim = normalizeGraphqlSimulation({
    effects: { status: 'FAILURE', executionError: { message: 'MoveAbort at https://node.test/api-secret' } },
  });
  assert.equal(errSim.effects.status.status, 'failure');
  assert.ok(!errSim.error.includes('api-secret'));
  assert.equal(parseSuiTimestampMs('2026-12-01T12:00:00.250Z'), Date.parse('2026-12-01T12:00:00.250Z'));
});

test('createSuiStreamingTransport prefers GraphQL, falls back to private JSON-RPC fullnode, and ingests gRPC stream pushes', async () => {
  const fx = makeGraphqlFetchFixture({ seq: 500, epoch: '515', referenceGasPrice: '777' });
  const pushedEvents = [];
  let emitPush = null;

  const transport = createSuiStreamingTransport({
    urls: ['https://private-fullnode.test:443', 'https://sui-gql.test/graphql'],
    grpcEndpoint: 'grpcs://private-sui-grpc.test:443',
    fetch: fx.fetch,
    now: () => NOW,
    streamFactory: ({ onCheckpoint }) => {
      emitPush = onCheckpoint;
      return { close() {} };
    },
  });

  // GraphQL endpoint is prioritized over JSON-RPC even when listed second
  const snap1 = await transport.fetchTickSnapshot({ owner: OPERATOR });
  assert.equal(snap1.source, 'graphql_poll');
  assert.equal(snap1.bundledRtts, 1);
  assert.equal(transport.getTelemetry().preferredTransport, 'graphql');

  // Fail GraphQL -> automatic seamless failover to verified private JSON-RPC fullnode!
  fx.setFailGraphql(true);
  const snap2 = await transport.fetchTickSnapshot({ owner: OPERATOR });
  assert.equal(snap2.source, 'jsonrpc_poll');
  assert.equal(transport.getTelemetry().failovers, 1);

  // Start injectable gRPC stream -> a pushed checkpoint wakes the listeners (W68 round 3: wake-up only).
  const unsub = transport.onCheckpoint((h) => pushedEvents.push(h));
  await transport.startStream();
  emitPush({ sequenceNumber: '501', timestampMs: String(NOW - 5), epoch: '516', referenceGasPrice: '810' });
  assert.equal(pushedEvents.length, 1);
  assert.equal(transport.gasPriceCache.peek({ epoch: '516' }), null, 'a streamed header never seeds the gas price');

  // W68 round 4: a lower checkpoint is no error and is not refused either (no sequence watermark that could wedge the
  // stream): it is only a wake-up. The next higher one flows as usual.
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '500', timestampMs: String(NOW - 2) }));
  assert.equal(pushedEvents.length, 2);
  assert.equal(transport.getTelemetry().pushedCheckpointsRejected.regressed, undefined);
  assert.ok(transport.pushCheckpoint({ sequenceNumber: '501', timestampMs: String(NOW - 1), epoch: '516' }));
  assert.equal(pushedEvents.length, 3);
  assert.equal(transport.getTelemetry().latestPushedCheckpointSeq, '501');

  // The tick snapshot reads its own checkpoint: a pushed one is never consumed by default
  const snapDefault = await transport.fetchTickSnapshot({ owner: null });
  assert.equal(snapDefault.checkpointRtts > 0, true);
  assert.notEqual(snapDefault.source, 'grpc_stream');
  // (explicit opt-in kept for offline benches only)
  const snapPushed = await transport.fetchTickSnapshot({ owner: null, preferPushed: true });
  assert.equal(snapPushed.checkpointRtts, 0);
  assert.equal(snapPushed.checkpoint.sequenceNumber, '501');

  unsub();
  await transport.stopStream();
  assert.equal(transport.getTelemetry().streamActive, false);
});

// =============================================================================
// 3. Epoch-Aware ReferenceGasPriceCache + Non-Blocking Background Refresh
// =============================================================================

test('ReferenceGasPriceCache caches within TTL, refreshes in background with zero hot-path stall, and invalidates on epoch change', async () => {
  let clock = NOW;
  let fetchCount = 0;
  let nextPrice = '750';
  let resolveBg = null;

  const cache = new ReferenceGasPriceCache({
    ttlMs: 300_000,
    refreshLeadMs: 30_000,
    now: () => clock,
    fetcher: () => {
      fetchCount += 1;
      if (fetchCount === 2) {
        return new Promise((res) => { resolveBg = () => res({ gasPrice: nextPrice, epoch: '510' }); });
      }
      return Promise.resolve({ gasPrice: nextPrice, epoch: fetchCount >= 3 ? '511' : '510' });
    },
  });

  // Cold miss -> 1 fetch
  assert.equal(await cache.get({ epoch: '510' }), '750');
  assert.equal(fetchCount, 1);

  // Warm hit -> 0 fetches
  clock += 100_000;
  assert.equal(await cache.get({ epoch: '510' }), '750');
  assert.equal(fetchCount, 1);
  assert.equal(cache.stats().hits, 1);

  // Inside refresh lead window (280s of 300s) -> returns '750' IMMEDIATELY while refreshing in background!
  clock = NOW + 280_000;
  nextPrice = '760';
  const immediate = await cache.get({ epoch: '510' });
  assert.equal(immediate, '750'); // did NOT block on resolveBg!
  assert.equal(fetchCount, 2);
  assert.equal(cache.stats().backgroundRefreshes, 1);

  // Complete background refresh -> subsequent read sees updated '760' with 0 RTTs!
  resolveBg();
  await new Promise((r) => setTimeout(r, 5));
  assert.equal(await cache.get({ epoch: '510' }), '760');
  assert.equal(fetchCount, 2);

  // Epoch change -> invalidates immediately and fetches epoch 511 price
  nextPrice = '820';
  assert.equal(await cache.get({ epoch: '511' }), '820');
  assert.equal(fetchCount, 3);
});

// =============================================================================
// 4. RTT-Reduction & Latency Benchmark (8+ Sequential RTTs -> <= 2 RTTs, Parallel devInspect)
// =============================================================================

test('BENCHMARK: GraphQL fast-poll reduces 6-candidate scan to <= 2 RTT waves (~30-60ms), and a gRPC-stream-woken tick still reads its own checkpoint (W68 round 3: wake-up only)', async (t) => {
  const stateDir = tempDir(t);
  const RTT_MS = 15;
  const CANDIDATE_COUNT = 6;

  const fx = makeGraphqlFetchFixture({
    seq: 900,
    timestampIso: new Date(NOW - 10).toISOString(),
    epoch: '600',
    referenceGasPrice: '750',
    balance: '5000000000',
    profitMist: 600n,
    rttDelayMs: RTT_MS,
  });

  const transport = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'],
    fetch: fx.fetch,
    now: () => NOW,
  });

  const config = loadSuiConfig({
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: stateDir,
    SUI_MEV_DEVINSPECT_CONCURRENCY: '8',
    SUI_MEV_BALANCE_CACHE_TTL_MS: '5000',
  });

  const makeCandidates = (seqStr) => Array.from({ length: CANDIDATE_COUNT }, (_, i) => ({
    kind: 'lst',
    plan: makePlan({ minProfitUnits: String(200 + i) }),
    checkpoint: seqStr,
    oracleMs: NOW - 15,
    valuation: { numerator: '1', denominator: '1' },
    ownedObjects: [[`owned_vault_${i}`, 1n]],
  }));

  const keeper = createSuiKeeper({
    config,
    rpc: transport,
    candidates: async ({ checkpoint }) => makeCandidates(checkpoint.toString()),
    now: () => NOW,
  });

  // Startup warmup caches chainId + referenceGasPrice once
  await keeper.warmup();

  // Steady-state GraphQL fast-poll tick (no pushed checkpoint yet, balance warm from tick 1 or bundled in GraphQL)
  const tick1 = await keeper.tick();
  assert.equal(tick1.reason, 'SCAN_COMPLETE');
  assert.equal(tick1.simulated, CANDIDATE_COUNT);
  assert.equal(tick1.profitable, CANDIDATE_COUNT);
  assert.equal(tick1.rttMetrics.chainIdRtts, 0, 'chainId cached at startup -> 0 RTTs');
  assert.equal(tick1.rttMetrics.gasPriceRtts, 0, 'referenceGasPrice cached -> 0 RTTs');
  assert.equal(tick1.rttMetrics.checkpointRtts, 1, 'GraphQL bundled snapshot -> 1 RTT');
  assert.equal(tick1.rttMetrics.balanceRtts, 0, 'balance bundled inside GraphQL snapshot -> 0 extra RTTs');
  assert.equal(tick1.rttMetrics.devInspectParallelWaves, 1, '6 candidates simulated in 1 parallel wave');
  assert.ok(tick1.rttMetrics.sequentialRounds <= 2, `expected <= 2 sequential RTT waves, got ${tick1.rttMetrics.sequentialRounds}`);
  // 2 parallel waves * 15ms = ~30ms (vs 13+ sequential RTTs * 15ms >= 195ms previously!). The scan is fast because its
  // simulations overlap, and that is what is asserted: all 6 requests are in flight at once on the stubbed fetch. The
  // wall clock is reported, never asserted: an absolute bound (140 ms) measured the machine, not the keeper, and failed
  // whenever other bot suites ran beside this one (201.6 ms in the fleet soak, 242 ms on the 2-vCPU Fast Gate runner).
  assert.equal(fx.peakInFlightSim, CANDIDATE_COUNT, `expected all ${CANDIDATE_COUNT} simulations in flight at once, got ${fx.peakInFlightSim}`);
  t.diagnostic(`parallel scan: ${tick1.rttMetrics.elapsedMs.toFixed(1)} ms for ${CANDIDATE_COUNT} simulations at ${RTT_MS} ms RTT (informational, not asserted)`);

  // Control in the same process: the same scan with concurrency 1 never overlaps two requests and needs 6 waves, so
  // the peak above is the keeper's concurrency and not an artefact of the stub.
  const serialFx = makeGraphqlFetchFixture({
    seq: 900, timestampIso: new Date(NOW - 10).toISOString(), epoch: '600', referenceGasPrice: '750', balance: '5000000000', profitMist: 600n, rttDelayMs: RTT_MS,
  });
  const serialKeeper = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: tempDir(t), SUI_MEV_DEVINSPECT_CONCURRENCY: '1', SUI_MEV_BALANCE_CACHE_TTL_MS: '5000',
    }),
    rpc: createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: serialFx.fetch, now: () => NOW }),
    candidates: async ({ checkpoint }) => makeCandidates(checkpoint.toString()),
    now: () => NOW,
  });
  await serialKeeper.warmup();
  const serialTick = await serialKeeper.tick();
  assert.deepEqual([serialTick.reason, serialTick.profitable], ['SCAN_COMPLETE', CANDIDATE_COUNT]);
  assert.deepEqual([serialFx.peakInFlightSim, serialTick.rttMetrics.devInspectParallelWaves], [1, CANDIDATE_COUNT], 'serial control: one request at a time');
  t.diagnostic(`serial control: ${serialTick.rttMetrics.elapsedMs.toFixed(1)} ms (informational, not asserted)`);

  // Pushed gRPC checkpoint: W68 round 3 makes it a wake-up only, so the woken tick still reads its own checkpoint from
  // the verified endpoint (1 bundled GraphQL RTT) and a pushed header (here with a gas price) seeds nothing.
  transport.pushCheckpoint({
    sequenceNumber: '901',
    timestampMs: String(NOW - 5),
    epoch: '600',
    referenceGasPrice: '750',
  });
  const callsBeforeStreamTick = fx.calls.length;
  const tickStream = await keeper.tick();
  assert.equal(tickStream.reason, 'SCAN_COMPLETE');
  assert.equal(tickStream.profitable, CANDIDATE_COUNT);
  assert.equal(tickStream.rttMetrics.checkpointRtts, 1, 'a pushed checkpoint is never the tick head: 1 bundled read');
  assert.equal(tickStream.rttMetrics.balanceRtts, 0, 'cached balance -> 0 RTTs');
  assert.ok(tickStream.rttMetrics.sequentialRounds <= 2, `expected <= 2 RTT waves, got ${tickStream.rttMetrics.sequentialRounds}`);
  assert.equal(fx.calls.length - callsBeforeStreamTick, CANDIDATE_COUNT + 1, 'the snapshot read + the 6 parallel simulations');

  // Verify bounded concurrency cap (e.g. concurrency=3 across 9 items -> peakInFlight === 3)
  let inFlight = 0;
  let peak = 0;
  const out = await mapWithConcurrency([0, 1, 2, 3, 4, 5, 6, 7, 8], 3, async (x) => {
    inFlight += 1;
    if (inFlight > peak) peak = inFlight;
    await new Promise((r) => setTimeout(r, 5));
    inFlight -= 1;
    return x * 2;
  });
  assert.deepEqual(out, [0, 2, 4, 6, 8, 10, 12, 14, 16]);
  assert.equal(peak, 3);
});

// =============================================================================
// 5. DeepBook V3 lot_size / min_size Pre-Screening & Optional N-API Rust Hook
// =============================================================================

test('DeepBook V3 exact BigInt pre-screen catches lot_size/min_size aborts with 0 devInspect RTTs and supports N-API hook auto-load', async (t) => {
  t.after(async () => {
    await loadDeepBookNativeKernel({ env: process.env, force: true });
  });

  // 1. Exact BigInt book walk + lot_size floor + min_size abort checks (verify both active auto-loaded kernel and JS twin)
  const validPool = {
    levels: [
      [MC_Q64_ONE * 2n, 10_000n],
      [MC_Q64_ONE * 19n / 10n, 20_000n],
    ],
    sellBase: true,
    takerFeePpm: 500n,
    lotSize: 1_000n,
    minSize: 2_000n,
  };
  const initialStatus = getDeepBookKernelStatus();
  const qAuto = quoteDeepBookV3Clob(10_000n, validPool);
  assert.equal(qAuto.ok, true);
  assert.equal(qAuto.kernel, initialStatus.nativeLoaded ? 'rust_napi' : 'js_bigint');
  assert.ok(qAuto.amountOut > 0n);
  assert.equal(qAuto.baseFilledTotal % 1_000n, 0n);

  // Switch explicitly to JS twin via APEX_NAPI_DISABLE=1 & APEX_RUST_CORE=0 and verify bit-exact parity!
  const disabledStatus = await loadDeepBookNativeKernel({ env: { APEX_NAPI_DISABLE: '1' }, force: true });
  assert.equal(disabledStatus.activeKernel, 'js_bigint');
  assert.equal(disabledStatus.nativeLoaded, false);
  const offStatus = await loadDeepBookNativeKernel({ env: { APEX_RUST_CORE: '0' }, force: true });
  assert.equal(offStatus.activeKernel, 'js_bigint');

  const q = quoteDeepBookV3Clob(10_000n, validPool);
  assert.equal(q.ok, true);
  assert.equal(q.kernel, 'js_bigint');
  assert.equal(q.amountInUsed, qAuto.amountInUsed);
  assert.equal(q.fee, qAuto.fee);
  assert.equal(q.amountOut, qAuto.amountOut);
  assert.equal(q.levelsUsed, qAuto.levelsUsed);
  assert.equal(q.lastPriceQ64, qAuto.lastPriceQ64);
  assert.equal(q.baseFilledTotal, qAuto.baseFilledTotal);
  assert.equal(q.bookExhausted, qAuto.bookExhausted);

  // Re-enable auto-load and confirm abort codes match bit-for-bit across native and JS twin
  await loadDeepBookNativeKernel({ env: process.env, force: true });
  // Below min_size -> deterministic DEEPBOOK_BELOW_MIN_SIZE abort
  assert.throws(() => quoteDeepBookV3Clob(1_500n, validPool), (err) => err instanceof DeepBookV3Error && err.code === 'DEEPBOOK_BELOW_MIN_SIZE');

  // Lot-size dust (< 1 lot) -> deterministic DEEPBOOK_LOT_SIZE_DUST_ABORT
  assert.throws(() => quoteDeepBookV3Clob(500n, validPool), (err) => err instanceof DeepBookV3Error && err.code === 'DEEPBOOK_LOT_SIZE_DUST_ABORT');

  // Non-monotonic levels -> DEEPBOOK_INVALID_BOOK
  assert.throws(
    () => quoteDeepBookV3Clob(5_000n, { ...validPool, levels: [[MC_Q64_ONE, 5_000n], [MC_Q64_ONE * 2n, 5_000n]] }),
    (err) => err instanceof DeepBookV3Error && err.code === 'DEEPBOOK_INVALID_BOOK',
  );

  // 2. End-to-end keeper pre-screening skips guaranteed aborts BEFORE devInspect (0 wasted RTTs!)
  const stateDir = tempDir(t);
  const fx = makeGraphqlFetchFixture({ seq: 700 });
  const transport = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'],
    fetch: fx.fetch,
    now: () => NOW,
  });
  const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir });
  const keeper = createSuiKeeper({
    config,
    rpc: transport,
    now: () => NOW,
    candidates: async () => [
      // Candidate 0: fails min_size -> pre-screened out locally (0 devInspect RTT!)
      {
        kind: 'lst',
        plan: makePlan(),
        checkpoint: '700',
        oracleMs: NOW - 10,
        valuation: { numerator: '1', denominator: '1' },
        deepbookPool: { ...validPool, amountIn: 1_500n },
      },
      // Candidate 1: book exhausted -> pre-screened out locally (0 devInspect RTT!)
      {
        kind: 'lst',
        plan: makePlan(),
        checkpoint: '700',
        oracleMs: NOW - 10,
        valuation: { numerator: '1', denominator: '1' },
        deepbookPool: { ...validPool, amountIn: 100_000n },
      },
      // Candidate 2: passes pre-screen -> simulated!
      {
        kind: 'lst',
        plan: makePlan(),
        checkpoint: '700',
        oracleMs: NOW - 10,
        valuation: { numerator: '1', denominator: '1' },
        deepbookPool: { ...validPool, amountIn: 10_000n, minOutUnits: 10_000n },
      },
    ],
  });

  const rep = await keeper.tick();
  assert.equal(rep.candidates, 3);
  assert.equal(rep.prescreenedOut, 2);
  assert.equal(rep.simulated, 1, 'only 1 of 3 candidates reached devInspect!');
  assert.equal(rep.profitable, 1);

  // 3. Optional N-API Rust kernel hook registration (contract verification + nativeLoaded guard + dispatch + unregister)
  unregisterDeepBookNativeKernel();
  assert.equal(getDeepBookKernelStatus().activeKernel, 'js_bigint');
  assert.throws(
    () => registerDeepBookNativeKernel({
      nativeLoaded: false,
      multichain_amm_contract: () => MULTICHAIN_AMM_CONTRACT,
      mc_sui_deepbook_clob_quote: () => ({ amount_in_used: 0n, fee: 0n, amount_out: 0n, levels_used: 0n, last_price_q64: 0n, exhausted: false }),
    }),
    (err) => err instanceof DeepBookV3Error && err.code === 'NATIVE_KERNEL_UNLOADED',
  );
  assert.throws(
    () => registerDeepBookNativeKernel({
      multichain_amm_contract: () => 'multichain_amm/999;BAD',
      mc_sui_deepbook_clob_quote: () => [0n, 0n, 0n, 0, 0n, false],
    }),
    (err) => err instanceof DeepBookV3Error && err.code === 'NATIVE_KERNEL_CONTRACT_MISMATCH',
  );

  let nativeCalls = 0;
  const reg = registerDeepBookNativeKernel({
    nativeLoaded: true,
    multichain_amm_contract: () => MULTICHAIN_AMM_CONTRACT,
    mc_sui_deepbook_clob_quote: (amt, poolObj) => {
      nativeCalls += 1;
      assert.equal(amt, 10_000n);
      assert.equal(poolObj.lot_size, 1_000n);
      assert.equal(poolObj.sell_base, true);
      return {
        amount_in_used: 10_000n,
        fee: 5n,
        amount_out: 19_990n,
        levels_used: 1n,
        last_price_q64: MC_Q64_ONE * 2n,
        exhausted: false,
      };
    },
  });
  assert.equal(reg.registered, true);
  assert.equal(getDeepBookKernelStatus().activeKernel, 'rust_napi');
  const nativeQuote = quoteDeepBookV3Clob(10_000n, validPool);
  assert.equal(nativeCalls, 1);
  assert.equal(nativeQuote.kernel, 'rust_napi');
  assert.equal(nativeQuote.amountOut, 19_990n);
  assert.equal(nativeQuote.baseFilledTotal, 9_995n);

  unregisterDeepBookNativeKernel();
  assert.equal(getDeepBookKernelStatus().activeKernel, 'js_bigint');

  // 4. DeepBook V3 prescreen direct check on insufficient output
  const ins = prescreenDeepBookCandidate({ deepbookPool: { ...validPool, amountIn: 10_000n, minOutUnits: 999_999_999n } });
  assert.equal(ins.passed, false);
  assert.equal(ins.reason, 'DEEPBOOK_INSUFFICIENT_OUTPUT');

  // 5. scanMultiHopSuiBeamRoutes quotes DeepBook V3 hops with exact CLOB math when levels supplied
  const d1 = '1'.repeat(43);
  const d2 = '2'.repeat(43);
  const beam = scanMultiHopSuiBeamRoutes({
    nowMs: NOW,
    checkpoint: 700n,
    routes: [{
      id: 'db-clob-cycle',
      checkpoint: 700n,
      timestampMs: NOW,
      inputMist: 10_000n,
      optionsByHop: [
        [{
          poolId: '0xdb_leg1',
          venue: 'deepbook_v3',
          tokenIn: SUI,
          tokenOut: LST,
          objectDigest: d1,
          sellBase: true,
          takerFeePpm: 0n,
          lotSize: 1_000n,
          minSize: 2_000n,
          levels: [[MC_Q64_ONE * 11n / 10n, 50_000n]],
        }],
        [{
          poolId: '0xdb_leg2',
          venue: 'deepbook_v3',
          tokenIn: LST,
          tokenOut: SUI,
          objectDigest: d2,
          sellBase: true,
          takerFeePpm: 0n,
          lotSize: 1_000n,
          minSize: 2_000n,
          levels: [[MC_Q64_ONE * 105n / 100n, 50_000n]],
        }],
      ],
    }],
    env: { SUI_MEV_LIVE_ARMED: '0' },
  });
  assert.equal(beam.profitableCount, 1);
  // Leg 1: 10_000 * floor(1.1) -> 10_999 -> 2bp slippage -> 10_996;
  // Leg 2: DeepBook lot_size=1_000 floors 10_996 -> 10_000 (drops 996 lot dust) * floor(1.05) -> 10_499 -> 2bp slippage -> 10_496!
  assert.equal(beam.best.expectedOutMist, 10_496n);
});

// =============================================================================
// 6. Gas Coin Pool N=16 Parallel Zero-Equivocation Leasing & PTB Signer Seam
// =============================================================================

test('dry-run tick leases distinct N=16 gas coins concurrently, blocks owned-object equivocation, and releases cleanly', async (t) => {
  const stateDir = tempDir(t);
  const fx = makeGraphqlFetchFixture({ seq: 800 });
  const transport = createSuiStreamingTransport({
    urls: ['https://sui-gql.test/graphql'],
    fetch: fx.fetch,
    now: () => NOW,
  });
  const config = loadSuiConfig({ SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir });
  const gasPool = new SuiGasCoinPoolN16({ offlineFixture: true, env: { SUI_MEV_LIVE_ARMED: '0' } });

  const keeper = createSuiKeeper({
    config,
    rpc: transport,
    gasPool,
    now: () => NOW,
    candidates: async () => [
      { kind: 'lst', plan: makePlan(), checkpoint: '800', oracleMs: NOW - 10, valuation: { numerator: '1', denominator: '1' }, ownedObjects: [['vault_alpha', 1n]] },
      { kind: 'lst', plan: makePlan(), checkpoint: '800', oracleMs: NOW - 10, valuation: { numerator: '1', denominator: '1' }, ownedObjects: [['vault_beta', 1n]] },
      // Equivocation collision with candidate 0 on vault_alpha!
      { kind: 'lst', plan: makePlan(), checkpoint: '800', oracleMs: NOW - 10, valuation: { numerator: '1', denominator: '1' }, ownedObjects: [['vault_alpha', 1n]] },
    ],
  });

  const rep = await keeper.tick();
  assert.equal(rep.reason, 'SCAN_COMPLETE');
  assert.equal(rep.profitable, 2);
  assert.equal(rep.rejected, 1);
  assert.ok(rep.gasPoolRejected.includes('SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT'));
  assert.equal(rep.gasPoolLeases.length, 2);
  assert.notEqual(rep.gasPoolLeases[0].leasedGasCoinId, rep.gasPoolLeases[1].leasedGasCoinId);
  assert.equal(rep.gasPoolStatus.activeLeases, 0, 'all dry-run leases released at end of tick');
});

test('Lane A disarmed signer seam refuses broadcasts, and structured Lane B seam binds gasPayment, handles rebates, and quarantines ambiguous coins', async (t) => {
  // 1. Default Lane A disarmed signer never signs/broadcasts
  const disarmed = createDisarmedLaneASigner();
  assert.equal(LIVE_BROADCAST_CAPABLE, false);
  assert.equal(LANE_B_PROMOTION_REQUIRED, true);
  assert.equal(disarmed.liveBroadcastCapable, false);
  assert.equal(disarmed.broadcastsAttempted, 0);
  assert.equal(await disarmed.verifyTreasury({}), false);
  await assert.rejects(() => disarmed.signAndExecute({}), SuiLiveArmViolationError);

  // Keeper refuses to arm with Lane A disarmed signer
  const stateDir0 = tempDir(t);
  const fx0 = makeGraphqlFetchFixture({ seq: 810 });
  const kDisarmed = createSuiKeeper({
    config: loadSuiConfig({ SUI_MEV_LIVE_ARMED: '1', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: stateDir0 }),
    rpc: createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: fx0.fetch, now: () => NOW }),
    signer: disarmed,
    now: () => NOW,
  });
  assert.equal((await kDisarmed.tick()).reason, 'LANE_B_PROMOTION_REQUIRED');
  assert.equal(fx0.calls.length, 0);

  // 2. Structured Lane B signer adapter: binds gasPayment + SHA-256 fingerprint, 0 extra handoff checkpoint RTTs, bumps versions on confirmed settlement
  const stateDir1 = tempDir(t);
  const fx1 = makeGraphqlFetchFixture({ seq: 820 });
  const transport1 = createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: fx1.fetch, now: () => NOW });
  const pool1 = new SuiGasCoinPoolN16({ offlineFixture: true, env: { SUI_MEV_LIVE_ARMED: '0' } });
  let capturedReq = null;
  let callsBeforeSign = 0;

  const adapter = {
    verifyTreasury: async (req) => {
      capturedReq = req;
      callsBeforeSign = fx1.calls.length;
      return req.treasury === TREASURY && Boolean(req.gasPayment?.coinId) && /^[a-f0-9]{64}$/.test(req.fingerprint);
    },
    signAndExecute: async () => {
      // Zero extra checkpoint RTTs between verifyTreasury and signAndExecute!
      assert.equal(fx1.calls.length, callsBeforeSign, 'fast handoff incurred 0 extra checkpoint RTTs');
      // Test negative net gas (storageRebate > computationCost + storageCost) edge case!
      return { status: 'success', gasUsed: { computationCost: '50', storageCost: '10', storageRebate: '90' } };
    },
  };

  const kSeam = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir1,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '150',
    }),
    rpc: transport1,
    gasPool: pool1,
    signer: adapter,
    candidates: async () => [{
      kind: 'lst',
      plan: makePlan(),
      checkpoint: '820',
      oracleMs: NOW - 10,
      valuation: { numerator: '1', denominator: '1' },
      ownedObjects: [['vault_seam_1', 3n]],
    }],
    now: () => NOW,
  });

  const res1 = await kSeam.tick();
  assert.equal(res1.reason, 'SUBMISSION_CONFIRMED');
  assert.equal(res1.submitted, 1);
  assert.ok(Object.isFrozen(capturedReq));
  assert.ok(Object.isFrozen(capturedReq.gasPayment));
  assert.equal(pool1.activeLeaseCount(), 0);
  // Owned object version was bumped from 3n -> 4n on settlement; stale version 3n is now blocked!
  const staleProbe = pool1.reservePtb({ ptbId: 'stale_check', requiredGasBudgetMist: 100n, ownedObjects: [['vault_seam_1', 3n]], env: { SUI_MEV_LIVE_ARMED: '0' } });
  assert.equal(staleProbe.reserved, false);
  assert.ok(staleProbe.reasons.includes('SUI_OWNED_OBJECT_STALE_VERSION'));

  // 3. Ambiguous outcome quarantines the leased gas coin AND persists submission_pending (zero equivocation!)
  const stateDir2 = tempDir(t);
  const fx2 = makeGraphqlFetchFixture({ seq: 830 });
  const pool2 = new SuiGasCoinPoolN16({ offlineFixture: true, env: { SUI_MEV_LIVE_ARMED: '0' } });
  const kAmb = createSuiKeeper({
    config: loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '1',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: stateDir2,
      SUI_MEV_MAX_GAS_BUDGET_MIST: '150',
    }),
    rpc: createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: fx2.fetch, now: () => NOW }),
    gasPool: pool2,
    signer: {
      verifyTreasury: async () => true,
      signAndExecute: async () => ({ status: 'timeout_unknown' }),
    },
    candidates: async () => [{
      kind: 'lst',
      plan: makePlan(),
      checkpoint: '830',
      oracleMs: NOW - 10,
      valuation: { numerator: '1', denominator: '1' },
      ownedObjects: [['vault_quarantined', 5n]],
    }],
    now: () => NOW,
  });

  const resAmb = await kAmb.tick();
  assert.equal(resAmb.reason, 'SUBMISSION_RECONCILIATION_REQUIRED');
  assert.equal(existsSync(join(stateDir2, 'submission_pending')), true);
  assert.equal(pool2.activeLeaseCount(), 1, 'ambiguous outcome MUST quarantine gas coin to prevent equivocation');
  assert.equal(pool2.availableCoinCount(), 15);
  assert.equal(createSuiBreaker({ stateDir: stateDir2 }).status(NOW).spentMist, 0n);
});

// =============================================================================
// 7. Strict Disarmed Fail-Closed CLI Exit-2 Enforcement (Before Any I/O!)
// =============================================================================

test('CLI exits 2 BEFORE any network or disk I/O for every non-0 SUI_MEV_LIVE_ARMED value', async (t) => {
  for (const badVal of ['1', 'true', 'yes', '', ' 0 ', 'armed']) {
    const nonExistentStateDir = join(tempDir(t), 'must_never_be_created');
    // Subprocess check (exact process exit code 2, zero disk creation, zero network calls)
    const proc = spawnSync(process.execPath, [KEEPER_SCRIPT, '--once'], {
      env: {
        ...process.env,
        SUI_MEV_LIVE_ARMED: badVal,
        SUI_MEV_STATE_DIR: nonExistentStateDir,
        APEX_SUI_RPC_URL: 'https://user:superSecretPass@unreachable.invalid/token123',
      },
      encoding: 'utf8',
      windowsHide: true,
      timeout: 15_000,
    });
    assert.equal(proc.status, DISARMED_EXIT_CODE, `expected exit 2 for SUI_MEV_LIVE_ARMED=${JSON.stringify(badVal)}, got ${proc.status} stderr=${proc.stderr}`);
    assert.equal(existsSync(nonExistentStateDir), false, `stateDir must NOT be created when armed=${JSON.stringify(badVal)}`);
    assert.ok(!proc.stderr.includes('superSecretPass') && !proc.stderr.includes('token123'), 'stderr must never leak secrets');
  }

  // Direct unit check on enforceDisarmedCli & runCli
  assert.equal(enforceDisarmedCli({}).armed, false);
  assert.equal(enforceDisarmedCli({ SUI_MEV_LIVE_ARMED: '0' }).armed, false);
  assert.throws(() => enforceDisarmedCli({ SUI_MEV_LIVE_ARMED: '1' }), SuiLiveArmViolationError);

  // Clean disarmed runCli --once with injected transport returns exit 0 and liveBroadcastCapable=false
  const okDir = tempDir(t);
  const fx = makeGraphqlFetchFixture({ seq: 950 });
  let outBuf = '';
  const exitCode = await runCli(['--once'], {
    env: {
      SUI_MEV_LIVE_ARMED: '0',
      SUI_MEV_OPERATOR: OPERATOR,
      SUI_MEV_TREASURY: TREASURY,
      SUI_MEV_STATE_DIR: okDir,
      APEX_SUI_RPC_URL: 'https://sui-gql.test/graphql',
    },
    rpc: createSuiStreamingTransport({ urls: ['https://sui-gql.test/graphql'], fetch: fx.fetch, now: () => NOW }),
    candidates: async () => [],
    now: () => NOW,
    stdout: (s) => { outBuf += s; },
    stderr: () => {},
  });
  assert.equal(exitCode, 0);
  const parsed = JSON.parse(outBuf.trim());
  assert.equal(parsed.reason, 'NO_CANDIDATES');
  assert.equal(parsed.liveBroadcastCapable, false);
  assert.equal(parsed.laneBPromotionRequired, true);
  assert.match(readFileSync(join(okDir, 'keeper_status.json'), 'utf8'), /NO_CANDIDATES/);
});
