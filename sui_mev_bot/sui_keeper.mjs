import { randomUUID } from 'node:crypto';
import {
  appendFileSync, closeSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, readdirSync,
  renameSync, unlinkSync, writeFileSync,
} from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import {
  MAINNET_CHAIN_IDENTIFIER,
  ReferenceGasPriceCache,
  createSuiStreamingTransport,
  graphqlUrlsFromEnv,
  grpcUrlFromEnv,
  mapWithConcurrency,
  parseSuiTimestampMs,
  redactUrl,
  rpcUrlsFromEnv,
} from './sui_rpc.mjs';
import {
  buildDeepBookLstArbPtb, buildLendingLiquidationPtb, buildOptimizedFlashloanPtb, encodePtb, epochMs,
  evaluatePtbProfitability, exactUint, normalizeAddress,
} from './ptb_builder.mjs';
import {
  prescreenDeepBookCandidate,
  quoteDeepBookV3Clob,
} from './deepbook_v3_prescreen.mjs';
import {
  DEFAULT_SIGNER_LOCK_DIR,
  DISARMED_EXIT_CODE,
  LANE_B_PROMOTION_REQUIRED,
  LIVE_BROADCAST_CAPABLE,
  MAX_BALANCE_CACHE_TTL_MS,
  SUI_SIGNER_SEAM_SCHEMA,
  SuiLiveArmViolationError,
  acquireSuiSignerLock,
  checkHaltFiles,
  createDisarmedLaneASigner,
  createLiveSuiSigner,
  createPtbSubmissionSeam,
  createSuiGasTelemetry,
  defaultSuiHaltFiles,
  durableAtomicWrite,
  enforceDisarmedCli,
  enforceLiveArmingPreflight,
  parseAllowedPackages,
  resolveSignerSeam,
  verifySignablePtb,
} from './ptb_signer_seam.mjs';
import { digestBytes, sameTypeTag } from './sui_bcs_ptb.mjs';
import { loadSuiKeypairFromEnv } from './sui_ed25519_signer.mjs';
import { createSuiLiveCandidateProducer, loadSuiRouteRegistry } from './sui_live_candidate_producer.mjs';
import {
  proveSuiRegistryOnChain, registryLenderOnlyPackages, registryPackagesOutsidePin,
} from './sui_registry_onchain_proof.mjs';
import { createSuiSampleFixture } from './sui_sample_fixture.mjs';
import {
  BPS as MC_BPS,
  DeterministicFailureCache,
  ExactHopQuoteCache,
  FEE_PPM as MC_FEE_PPM,
  RouteDependencyIndex,
  RoutePriorityQueue,
  WAD as MC_WAD,
  canonicalDependencyContentDigest,
  feeAdjustedCyclePrescreen,
  newBeamSearchStats,
  searchLiquidityAwareRoute,
  toStrictBigInt,
} from '../deploy/multichain_route_cache_engine.mjs';
import { SoakMetrics, elapsedMs, errorClass } from '../keepers_evm/soak_metrics.mjs';
import { createPushHeadGate, createPushTriggerSet } from '../keepers_evm/push_trigger.mjs';
import {
  LIVE_BROADCAST_CAPABLE as SUI_GAS_POOL_LIVE_BROADCAST_CAPABLE,
  SCHEMA as GAS_POOL_SCHEMA,
  SUI_DEFAULT_FINALITY_MS,
  SUI_DEFAULT_POOL_SIZE,
  SUI_MIN_POOL_GAS_RESERVE_MIST,
  SuiGasCoinPoolN16,
  assertSuiDisarmed,
  checkCandidateObjectSets,
  computeConcurrentPtbThroughput,
} from './gas_coin_pool_n16.mjs';
import {
  SUI_FLASHLOAN_LENDERS,
  computeCongestionAwareGasBid,
  optimizeSplitExecution,
  optimizeSuiFlashloan,
  quoteMultiHopCycle,
  quoteSuiClmmSwap,
  scheduleParallelGasCoinLanes,
} from './sui_flashloan_optimizer.mjs';
import {
  LIVE_BROADCAST_CAPABLE as SUI_SNAPSHOT_DECODER_LIVE_BROADCAST_CAPABLE,
  SCHEMA as SUI_SNAPSHOT_DECODER_SCHEMA,
  assertReadOnlyGraphqlQuery,
  assertReadOnlyRpcMethod,
  assertReadOnlyRpcRequest,
  decodeClmmPoolSnapshot,
  decodeDeepBookV3PoolSnapshot,
  decodeFlashloanLenderSnapshot,
  decodeSuiPoolSnapshot,
  fetchReadOnlySuiObjects,
  normalizeCanonicalSuiObjectId,
} from './sui_pool_snapshot_decoder.mjs';

const DRY_RUN = 'DRY_RUN_SUI_PTB_KEEPER';
const SUI_TYPE = '0x2::sui::SUI';
const MAX_FILE_BYTES = 1_048_576;
const MAX_CANDIDATES = 100;
const DEFAULT_POLL_MS = 250;
export const BREAKER_STATE_FILE = 'breaker_state.json';
export const COIN_QUARANTINES_FILE = 'coin_quarantines.json';
export const MAX_ACCOUNTED_QUARANTINES = 2_048;
export const MAX_CONSECUTIVE_UNRESOLVED = 3;
const STATE_DIR = fileURLToPath(new URL('../state/paper/sui_mev_bot/', import.meta.url));
const stringify = (value) => JSON.stringify(value, (_, entry) => typeof entry === 'bigint' ? entry.toString() : entry);

function error(message) { return new Error(redactUrl(message)); }
function amount(value, label, minimum = 1n) { return exactUint(value, label, minimum); }
/** One refused candidate, counted under its gate reason (`rejectionReasons` in keeper_status.json; observation only). */
function refuse(report, reason) {
  report.rejected += 1;
  report.rejectionReasons ??= {};
  report.rejectionReasons[reason] = (report.rejectionReasons[reason] ?? 0) + 1;
}

export function loadSuiConfig(env = process.env) {
  const armed = env.SUI_MEV_LIVE_ARMED ?? '0';
  if (armed !== '0' && armed !== '1') throw error('Invalid Sui live arming value');
  const optimizerEnabledRaw = env.SUI_MEV_OPTIMIZER_ENABLED ?? '0';
  if (optimizerEnabledRaw !== '0' && optimizerEnabledRaw !== '1') throw error('Invalid SUI_MEV_OPTIMIZER_ENABLED value');
  const registrySizingRaw = env.SUI_MEV_REGISTRY_SIZING ?? '1';
  if (registrySizingRaw !== '0' && registrySizingRaw !== '1') throw error('Invalid SUI_MEV_REGISTRY_SIZING value');
  const maxParallelLanes = Number(
    exactUint(env.SUI_MEV_MAX_PARALLEL_LANES ?? String(SUI_DEFAULT_POOL_SIZE), 'max parallel lanes', 1n, BigInt(SUI_DEFAULT_POOL_SIZE)),
  );
  const operator = env.SUI_MEV_OPERATOR ? normalizeAddress(env.SUI_MEV_OPERATOR) : null;
  const treasury = env.SUI_MEV_TREASURY ? normalizeAddress(env.SUI_MEV_TREASURY) : null;
  if ((operator && BigInt(operator) === 0n) || (treasury && BigInt(treasury) === 0n) ||
      (operator && operator === treasury)) throw error('Invalid operator or treasury address');
  const chainIdentifier = env.SUI_MEV_CHAIN_IDENTIFIER ?? MAINNET_CHAIN_IDENTIFIER;
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier)) throw error('Invalid Sui chain identifier');
  const gasPriceTtlMs = Number(exactUint(env.SUI_MEV_GAS_PRICE_TTL_MS ?? '300000', 'gas price TTL', 1_000n, 86_400_000n));
  const rawLead = Number(exactUint(env.SUI_MEV_GAS_PRICE_REFRESH_LEAD_MS ?? '30000', 'gas price refresh lead', 0n, 3_600_000n));
  const gasPriceRefreshLeadMs = Math.min(rawLead, gasPriceTtlMs);
  let allowedPackages;
  try {
    allowedPackages = parseAllowedPackages(env.SUI_MEV_ALLOWED_PACKAGES);
  } catch {
    throw error('Invalid SUI_MEV_ALLOWED_PACKAGES');
  }
  const allowLoopbackHttp = armed !== '1';
  return Object.freeze({
    liveArmed: armed === '1',
    chainIdentifier,
    rpcUrls: Object.freeze(rpcUrlsFromEnv(env, { allowLoopbackHttp })),
    graphqlUrls: Object.freeze(graphqlUrlsFromEnv(env, { allowLoopbackHttp })),
    grpcEndpoint: grpcUrlFromEnv(env, { allowLoopbackHttp }),
    operator,
    treasury,
    stateDir: resolve(env.SUI_MEV_STATE_DIR || STATE_DIR),
    candidatesFile: env.SUI_MEV_CANDIDATES_FILE ? resolve(env.SUI_MEV_CANDIDATES_FILE) : null,
    minOperatorSui: amount(env.SUI_MEV_MIN_OPERATOR_MIST ?? '1000000000', 'minimum operator gas'),
    maxGasBudgetMist: exactUint(env.SUI_MEV_MAX_GAS_BUDGET_MIST ?? '50000000', 'gas budget', 1n, 50_000_000_000n),
    revertGasLimitMist: amount(env.SUI_MEV_REVERT_GAS_LIMIT_MIST ?? '100000000', 'revert gas limit'),
    revertWindowMs: epochMs(env.SUI_MEV_REVERT_WINDOW_MS ?? '3600000'),
    minNetProfitMist: amount(env.SUI_MEV_MIN_NET_PROFIT_MIST ?? '1', 'minimum net profit'),
    maxAgeMs: epochMs(env.SUI_MEV_MAX_AGE_MS ?? '5000'),
    maxCheckpointLag: amount(env.SUI_MEV_MAX_CHECKPOINT_LAG ?? '3', 'max checkpoint lag', 0n),
    devInspectConcurrency: Number(exactUint(env.SUI_MEV_DEVINSPECT_CONCURRENCY ?? '8', 'devInspect concurrency', 1n, 32n)),
    gasPriceTtlMs,
    gasPriceRefreshLeadMs,
    gasBidBps: exactUint(env.SUI_MEV_GAS_BID_BPS ?? '2000', 'gas bid share', 0n, 10_000n),
    gasPriceMaxMultiple: exactUint(env.SUI_MEV_GAS_PRICE_MAX_MULTIPLE ?? '10', 'gas price multiple', 1n, 20n),
    congestionFloorMist: exactUint(env.SUI_MEV_CONGESTION_FLOOR_MIST ?? '0', 'congestion floor', 0n),
    balanceCacheTtlMs: Number(exactUint(env.SUI_MEV_BALANCE_CACHE_TTL_MS ?? '0', 'balance cache TTL', 0n, BigInt(MAX_BALANCE_CACHE_TTL_MS))),
    handoffCheckpointRecheckMs: Number(exactUint(env.SUI_MEV_HANDOFF_RECHECK_MS ?? '500', 'handoff checkpoint recheck ms', 0n, 5_000n)),
    streamPollMs: Number(exactUint(env.SUI_MEV_STREAM_POLL_MS ?? '250', 'stream poll ms', 50n, 10_000n)),
    // Wave 58 PR-B7 live signer / producer settings (none of them arms anything; SUI_MEV_LIVE_ARMED=1 + the CLI preflight do).
    registryFile: env.SUI_MEV_REGISTRY_FILE ? resolve(env.SUI_MEV_REGISTRY_FILE) : null,
    // W68: registry routes with a sizing model borrow the water-filled optimum (default on; 0 = listed fixed amounts).
    registrySizing: registrySizingRaw === '1',
    allowedPackages: Object.freeze([...allowedPackages]),
    allowLegacyJsonRpc: env.APEX_SUI_ALLOW_LEGACY_JSONRPC === '1',
    signerLockDir: env.SUI_MEV_SIGNER_LOCK_DIR ? resolve(env.SUI_MEV_SIGNER_LOCK_DIR) : DEFAULT_SIGNER_LOCK_DIR,
    // Wave 68 Track 2: opt-in live optimizer & N=16 parallel multi-wave dispatch (disarmed unless SUI_MEV_LIVE_ARMED=1).
    optimizerEnabled: optimizerEnabledRaw === '1',
    maxParallelLanes,
  });
}

function stat(path) {
  try { return lstatSync(path); } catch (cause) {
    if (cause.code !== 'ENOENT') throw error('Cannot inspect Sui keeper file');
    return null;
  }
}

function writeAtomic(path, body, exclusive = false) {
  const temp = path + '.' + randomUUID() + '.tmp';
  try {
    writeExclusive(temp, body);
    if (exclusive) {
      linkSync(temp, path);
      unlinkSync(temp);
    } else {
      renameSync(temp, path);
    }
  } catch {
    try { unlinkSync(temp); } catch { /* The temp file may never have been created. */ }
    throw error('Atomic Sui keeper state write failed');
  }
}

function writeExclusive(path, body) {
  const fd = openSync(path, 'wx', 0o600);
  try {
    writeFileSync(fd, body, 'utf8');
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

function readJson(path, info) {
  if (!info?.isFile() || info.size > MAX_FILE_BYTES) throw error('Invalid Sui keeper file');
  const bytes = readFileSync(path);
  if (bytes.length > MAX_FILE_BYTES) throw error('Sui keeper file exceeds size limit');
  return JSON.parse(bytes.toString('utf8'));
}

function validateQuarantineEntry(entry) {
  if (!entry || typeof entry !== 'object' || typeof entry.coinId !== 'string' || !entry.coinId || typeof entry.accounted !== 'boolean') {
    throw error('Invalid Sui gas coin quarantine');
  }
  const version = entry.version === null ? null : amount(entry.version, 'quarantined coin version').toString();
  const budgetMist = amount(entry.budgetMist, 'quarantined gas budget').toString();
  const expirationEpoch = entry.expirationEpoch === null ? null : amount(entry.expirationEpoch, 'expiration epoch', 0n).toString();
  return {
    coinId: entry.coinId,
    version,
    expirationEpoch,
    budgetMist,
    txDigest: entry.txDigest ?? null,
    fingerprint: entry.fingerprint ?? null,
    accounted: entry.accounted,
  };
}

function quarantineEntryKey(entry) {
  return stringify([entry.coinId, entry.txDigest ?? null, entry.fingerprint ?? null]);
}

function mergeQuarantineEntries(target, incoming) {
  let changed = false;
  const byKey = new Map(target.map((item) => [quarantineEntryKey(item), item]));
  for (const raw of incoming) {
    const valid = validateQuarantineEntry(raw);
    const key = quarantineEntryKey(valid);
    const existing = byKey.get(key);
    if (!existing) {
      target.push(valid);
      byKey.set(key, valid);
      changed = true;
    } else if (valid.accounted && !existing.accounted) {
      existing.accounted = true;
      changed = true;
    }
  }
  return changed;
}

function loadQuarantineLedger(quarantinePath, mustExist) {
  const info = stat(quarantinePath);
  if (!info && mustExist) throw error('Sui coin quarantine ledger is missing');
  const ledger = info ? readJson(quarantinePath, info) : { version: 1, quarantined: [] };
  if (ledger?.version !== 1 || !Array.isArray(ledger.quarantined)) {
    throw error('Invalid Sui coin quarantine ledger');
  }
  ledger.quarantined = ledger.quarantined.map(validateQuarantineEntry);
  return { info, ledger };
}

function writeCheckedLedger(path, payload, exclusive = false) {
  const body = stringify(payload);
  if (Buffer.byteLength(body) > MAX_FILE_BYTES) throw error('Sui keeper state exceeds size limit');
  durableAtomicWrite(path, body + '\n', { exclusive });
}

/**
 * Bound `state.accountedQuarantines` to at most `maxEntries` (default 2,048) while ALWAYS preserving every
 * key belonging to an active entry in `coin_quarantines.json` (plus an optional in-flight `keepKey`).
 */
function boundAccountedQuarantines(list, activeQuarantines = [], keepKey = null, maxEntries = MAX_ACCOUNTED_QUARANTINES) {
  if (!Array.isArray(list) || list.length === 0) return [];
  const activeKeys = new Set(activeQuarantines.map(quarantineEntryKey));
  if (keepKey) activeKeys.add(keepKey);
  const deduped = [];
  const seen = new Set();
  for (let i = list.length - 1; i >= 0; i -= 1) {
    const k = list[i];
    if (typeof k !== 'string' || seen.has(k)) continue;
    seen.add(k);
    deduped.push(k);
  }
  deduped.reverse();
  if (deduped.length <= maxEntries) return deduped;
  const active = deduped.filter((k) => activeKeys.has(k));
  const historicalBudget = Math.max(0, maxEntries - active.length);
  const historical = historicalBudget > 0
    ? deduped.filter((k) => !activeKeys.has(k)).slice(-historicalBudget)
    : [];
  return [...historical, ...active];
}

/**
 * Safely resets breaker trip/HALT counters in `breaker_state.json` (and removes the local `HALT` latch when
 * `clearHalt` is true) WITHOUT ever touching active epoch gas-coin quarantines in `coin_quarantines.json`
 * (PR #686 P2-2). Any legacy quarantines still present in `breaker_state.json` are durably migrated into
 * `coin_quarantines.json` FIRST before `breaker_state.json` is reset.
 */
export function resetBreakerTripState({ stateDir = STATE_DIR, clearHalt = true, clearReverts = true } = {}) {
  mkdirSync(stateDir, { recursive: true });
  const statePath = join(stateDir, BREAKER_STATE_FILE);
  const quarantinePath = join(stateDir, COIN_QUARANTINES_FILE);
  const haltPath = join(stateDir, 'HALT');

  // 1. Validate the separate durable quarantine ledger first (fail closed if corrupt).
  const { info: qInfo, ledger: qLedger } = loadQuarantineLedger(quarantinePath, false);

  // 2. Read existing breaker_state.json (if present) and migrate any legacy quarantines FIRST.
  let existingReverts = [];
  let lastSubmission;
  let accountedQuarantines = [];
  let migrated = false;
  const bInfo = stat(statePath);
  if (bInfo) {
    const prev = readJson(statePath, bInfo);
    if (prev?.version !== 1 || typeof prev.tripped !== 'boolean' || !Array.isArray(prev.reverts)) {
      throw error('Invalid Sui breaker state');
    }
    if (prev.quarantined !== undefined) {
      if (!Array.isArray(prev.quarantined)) throw error('Invalid Sui submission breaker state');
      if (mergeQuarantineEntries(qLedger.quarantined, prev.quarantined) || prev.quarantined.length > 0) {
        migrated = true;
      }
    }
    if (!clearReverts) existingReverts = prev.reverts;
    if (typeof prev.lastSubmission === 'string') lastSubmission = prev.lastSubmission;
    if (Array.isArray(prev.accountedQuarantines)) {
      accountedQuarantines = boundAccountedQuarantines(
        prev.accountedQuarantines.filter((k) => typeof k === 'string'),
        qLedger.quarantined,
      );
    }
  }
  if (!qInfo || migrated) {
    writeCheckedLedger(quarantinePath, qLedger, !qInfo);
  }

  // 3. Reset ONLY breaker_state.json trip/unresolved/revert counters (never coin_quarantines.json).
  const nextState = {
    version: 1,
    tripped: false,
    unresolved: 0,
    reverts: existingReverts,
    ...(lastSubmission !== undefined ? { lastSubmission } : {}),
    ...(accountedQuarantines.length ? { accountedQuarantines } : {}),
  };
  writeCheckedLedger(statePath, nextState, false);

  // 4. Clear ONLY the local breaker HALT file when requested (never GLOBAL_HALT).
  let haltCleared = false;
  if (clearHalt) {
    const hInfo = stat(haltPath);
    if (hInfo?.isFile()) {
      unlinkSync(haltPath);
      haltCleared = true;
    }
  }

  return Object.freeze({
    reset: true,
    haltCleared,
    activeQuarantines: qLedger.quarantined.length,
    quarantinedCoinIds: Object.freeze(qLedger.quarantined.map((entry) => entry.coinId)),
  });
}

export function createSuiBreaker({
  stateDir = STATE_DIR, limitMist = 100_000_000n, windowMs = 3_600_000, writeHalt = writeAtomic,
} = {}) {
  const limit = amount(limitMist, 'revert gas limit');
  const window = epochMs(windowMs);
  const statePath = join(stateDir, BREAKER_STATE_FILE);
  const quarantinePath = join(stateDir, COIN_QUARANTINES_FILE);
  const haltPath = join(stateDir, 'HALT');
  let opened = false;
  let fault;

  function assessment(nowMs, update) {
    if (fault) return { blocked: true, reason: fault };
    try {
      const now = epochMs(nowMs);
      const halted = Boolean(stat(haltPath));
      if (halted && !update) return { blocked: true, reason: 'HALT' };
      mkdirSync(stateDir, { recursive: true });

      const info = stat(statePath);
      if (!info && opened) throw error('Sui breaker state is missing');
      const state = info ? readJson(statePath, info) : { version: 1, tripped: false, unresolved: 0, reverts: [] };
      if (state?.version !== 1 || typeof state.tripped !== 'boolean' || !Array.isArray(state.reverts)) {
        throw error('Invalid Sui breaker state');
      }
      state.unresolved ??= 0;
      if (!Number.isInteger(state.unresolved) || state.unresolved < 0 || state.unresolved > 3) {
        throw error('Invalid Sui submission breaker state');
      }
      if (state.accountedQuarantines !== undefined &&
          (!Array.isArray(state.accountedQuarantines) || !state.accountedQuarantines.every((k) => typeof k === 'string'))) {
        throw error('Invalid Sui submission breaker state');
      }

      // Separate durable quarantine ledger (`coin_quarantines.json`), migrating any legacy entries from `breaker_state.json`.
      const { info: qInfo, ledger: qLedger } = loadQuarantineLedger(quarantinePath, opened);
      let migratedLegacy = false;
      let hadLegacyField = false;
      if (state.quarantined !== undefined) {
        if (!Array.isArray(state.quarantined)) throw error('Invalid Sui submission breaker state');
        hadLegacyField = true;
        if (state.quarantined.length > 0) {
          mergeQuarantineEntries(qLedger.quarantined, state.quarantined);
          migratedLegacy = true;
        }
        delete state.quarantined;
      }

      // Crash-safe initialization / migration order: persist coin_quarantines.json BEFORE stripping breaker_state.json.
      if (!qInfo || migratedLegacy) {
        writeCheckedLedger(quarantinePath, qLedger, !qInfo);
      }
      if (!info) {
        writeCheckedLedger(statePath, state, true);
      } else if (hadLegacyField) {
        writeCheckedLedger(statePath, state, false);
      }

      state.reverts = state.reverts.map((entry) => {
        const at = epochMs(entry.at);
        if (at > now) throw error('Invalid Sui breaker timestamp');
        return { at, mist: amount(entry.mist, 'recorded revert gas') };
      }).filter(({ at }) => now - at < window);

      const updateRes = update?.(state, qLedger, now);
      const breakerDirty = typeof updateRes === 'object' && updateRes !== null ? Boolean(updateRes.breakerDirty) : Boolean(updateRes);
      const quarantineDirty = typeof updateRes === 'object' && updateRes !== null && Boolean(updateRes.quarantineDirty);
      const writeOrder = typeof updateRes === 'object' && updateRes !== null ? updateRes.writeOrder : 'breaker_first';
      const keepAccountedKey = typeof updateRes === 'object' && updateRes !== null ? (updateRes.keepAccountedKey ?? null) : null;
      let accountedTrimmed = false;
      if (Array.isArray(state.accountedQuarantines) && state.accountedQuarantines.length > MAX_ACCOUNTED_QUARANTINES) {
        state.accountedQuarantines = boundAccountedQuarantines(
          state.accountedQuarantines,
          qLedger.quarantined,
          keepAccountedKey,
        );
        accountedTrimmed = true;
      }

      const spentMist = state.reverts.reduce((sum, entry) => sum + entry.mist, 0n);
      const haltReason = state.haltReason ?? (state.unresolved === 3
        ? 'three consecutive unresolved submissions' : 'rolling revert gas limit reached');
      const tripped = state.tripped || spentMist >= limit || state.unresolved === 3;
      const needBreakerWrite = breakerDirty || accountedTrimmed || (tripped && !state.tripped);

      if (needBreakerWrite) {
        state.tripped = tripped;
        if (tripped) state.haltReason = haltReason;
      }
      if (writeOrder === 'quarantine_first') {
        if (quarantineDirty) writeCheckedLedger(quarantinePath, qLedger, false);
        if (needBreakerWrite) writeCheckedLedger(statePath, state, false);
      } else {
        if (needBreakerWrite) writeCheckedLedger(statePath, state, false);
        if (quarantineDirty) writeCheckedLedger(quarantinePath, qLedger, false);
      }

      opened = true;
      const fields = {
        spentMist,
        quarantined: qLedger.quarantined,
        unresolved: state.unresolved,
        maxUnresolved: MAX_CONSECUTIVE_UNRESOLVED,
      };
      if (halted) return { blocked: true, reason: 'HALT', ...fields };
      if (!tripped) return { blocked: false, reason: 'READY', ...fields };
      try {
        writeHalt(haltPath, `HALT: ${haltReason}\n`);
        if (!stat(haltPath)) throw error('Sui HALT latch is missing');
      } catch {
        fault = 'HALT_WRITE_FAILED';
      }
      return { blocked: true, reason: fault ?? 'BREAKER_TRIPPED', ...fields };
    } catch {
      fault = 'BREAKER_STATE_ERROR';
      return { blocked: true, reason: fault };
    }
  }

  return Object.freeze({
    status: (nowMs = Date.now()) => assessment(nowMs),
    recordRevert: (mist, nowMs = Date.now()) => assessment(nowMs, (state, _qLedger, at) => {
      state.reverts.push({ at, mist: amount(mist, 'revert gas') });
      return { breakerDirty: true, quarantineDirty: false };
    }),
    recordSubmission(pending, status, mist, fallbackBudget, nowMs, { preserveUnresolved = false } = {}) {
      return assessment(nowMs, (state, qLedger, at) => {
        const id = stringify([pending.fingerprint, pending.txDigest, pending.ptbId, pending.timestampMs]);
        // This state is committed before unlinking the pre-send journal. A crash can replay the transition.
        if (state.lastSubmission === id) return false;
        if (status !== 'unresolved') {
          if (preserveUnresolved) {
            if (status !== 'failure' || mist <= 0n) return false;
            state.lastSubmission = id;
            state.reverts.push({ at, mist });
            return { breakerDirty: true, quarantineDirty: false };
          }
          if (state.unresolved === 0 && (status !== 'failure' || mist <= 0n)) return false;
        }
        state.lastSubmission = id;
        let quarantineDirty = false;
        if (status === 'unresolved') {
          state.unresolved = Math.min(MAX_CONSECUTIVE_UNRESOLVED, state.unresolved + 1);
          if (pending.gasCoinId) {
            const added = mergeQuarantineEntries(qLedger.quarantined, [{
              coinId: pending.gasCoinId,
              version: pending.gasCoinVersion == null ? null : amount(pending.gasCoinVersion, 'journaled coin version').toString(),
              expirationEpoch: pending.epoch == null ? null : amount(pending.epoch, 'expiration epoch', 0n).toString(),
              budgetMist: amount(pending.gasBudgetMist ?? fallbackBudget, 'journaled gas budget').toString(),
              txDigest: pending.txDigest ?? null,
              fingerprint: pending.fingerprint,
              accounted: false,
            }]);
            quarantineDirty = added;
          }
        } else {
          state.unresolved = 0;
          if (status === 'failure' && mist > 0n) state.reverts.push({ at, mist });
        }
        // Crash-safe order: persist coin_quarantines.json FIRST, then breaker_state.json, before unlinking submission_pending.
        return { breakerDirty: true, quarantineDirty, writeOrder: 'quarantine_first' };
      });
    },
    clearUnresolvedOnCleanWave(nowMs = Date.now()) {
      return assessment(nowMs, (state) => {
        if (state.tripped || state.unresolved === 0) return false;
        state.unresolved = 0;
        return { breakerDirty: true, quarantineDirty: false };
      });
    },
    quarantines(nowMs) {
      const state = assessment(nowMs, () => false);
      if (!state.quarantined) throw error(state.reason);
      return state.quarantined;
    },
    observeQuarantinedCoin(entry, { advanced, expired, confirmedSuccess }, nowMs) {
      return assessment(nowMs, (state, qLedger, at) => {
        const current = qLedger.quarantined.find((item) => item.coinId === entry.coinId && item.txDigest === entry.txDigest);
        if (!current) return false;
        let breakerDirty = false;
        let quarantineDirty = false;
        const qKey = quarantineEntryKey(current);
        let keepAccountedKey = null;
        if (advanced && !current.accounted) {
          if (!confirmedSuccess) {
            state.accountedQuarantines ??= [];
            if (!state.accountedQuarantines.includes(qKey)) {
              state.reverts.push({ at, mist: amount(current.budgetMist, 'quarantined gas budget') });
              state.accountedQuarantines.push(qKey);
              keepAccountedKey = qKey;
              breakerDirty = true;
            }
          }
          current.accounted = true;
          quarantineDirty = true;
        }
        if (expired) {
          qLedger.quarantined.splice(qLedger.quarantined.indexOf(current), 1);
          quarantineDirty = true;
        }
        if (Array.isArray(state.accountedQuarantines) && state.accountedQuarantines.length > 0) {
          const bounded = boundAccountedQuarantines(state.accountedQuarantines, qLedger.quarantined, keepAccountedKey);
          if (bounded.length !== state.accountedQuarantines.length) {
            state.accountedQuarantines = bounded;
            breakerDirty = true;
          }
        }
        // Crash-safe order: persist breaker_state.json (with accountedQuarantines idempotency key) BEFORE coin_quarantines.json.
        return { breakerDirty, quarantineDirty, writeOrder: 'breaker_first', keepAccountedKey };
      });
    },
    resetBreakerTripState(options = {}) {
      const res = resetBreakerTripState({ stateDir, ...options });
      fault = undefined;
      return res;
    },
  });
}

function writeStatus(stateDir, report) {
  const events = join(stateDir, 'sui_events.jsonl');
  const info = stat(events);
  if (info && !info.isFile()) throw error('Invalid Sui events file');
  const line = redactUrl(stringify(report)) + '\n';
  if (info && info.size + Buffer.byteLength(line) > MAX_FILE_BYTES) renameSync(events, events + '.1');
  writeAtomic(join(stateDir, 'keeper_status.json'), line);
  appendFileSync(events, line, { encoding: 'utf8', mode: 0o600 });
}

function valueInMist(units, assetType, valuation) {
  // Canonical BCS type identity: whitespace / short-address aliases of SUI can never pick up a spoofed valuation.
  if (sameTypeTag(assetType, SUI_TYPE)) return units;
  return units * amount(valuation?.numerator, 'price numerator') / amount(valuation?.denominator, 'price denominator');
}

export function competitiveGasBid(referencePrice, winner, config) {
  const storageCost = winner.grossGasMist - winner.computationCost;
  const entryFloor = exactUint(winner.congestionFloorMist ?? winner.item?.entry?.congestionFloorMist ?? 0n, 'congestion floor', 0n);
  const configFloor = exactUint(config.congestionFloorMist ?? 0n, 'congestion floor', 0n);
  const congestionFloorMist = entryFloor > configFloor ? entryFloor : configFloor;
  return computeCongestionAwareGasBid({
    referenceGasPrice: referencePrice,
    computationCost: winner.computationCost,
    storageCost,
    grossEdgeMist: winner.grossEdgeMist,
    directNetMist: winner.quote?.directNetMist,
    maxGasBudgetMist: config.maxGasBudgetMist,
    minNetProfitMist: config.minNetProfitMist,
    gasBidBps: config.gasBidBps ?? 2000n,
    gasPriceMaxMultiple: config.gasPriceMaxMultiple ?? 10n,
    congestionFloorMist,
  });
}

export function competitiveGasPrice(referencePrice, winner, config) {
  return competitiveGasBid(referencePrice, winner, config).gasPrice;
}

function observedProfit(inspection, ptb) {
  const values = inspection.results?.[ptb.profitResult]?.returnValues;
  const bytes = values?.[0]?.[0];
  if (values?.length !== 1 || values[0][1] !== 'u64' || !Array.isArray(bytes) || bytes.length !== 8 ||
      !bytes.every((byte) => Number.isInteger(byte) && byte >= 0 && byte <= 255)) {
    throw error('Missing dev-inspect coin value');
  }
  const profit = Buffer.from(bytes).readBigUInt64LE();
  if (profit < ptb.minProfitUnits) throw error('Simulated coin value is below the PTB floor');
  return profit;
}

function canonicalSharedObjectId(raw) {
  const s = String(raw ?? '').trim();
  if (/^0x[0-9a-fA-F]{1,64}$/.test(s)) return normalizeAddress(s);
  return s;
}

function isRawSuiObjectSnapshot(item) {
  if (!item || typeof item !== 'object' || Array.isArray(item)) return false;
  if (item.rawObject || item.object) return true;
  if (item.data && typeof item.data === 'object' && (item.data.content?.fields || item.data.objectId)) return true;
  if (item.content && typeof item.content === 'object' && item.content.fields) return true;
  if (item.asMoveObject && typeof item.asMoveObject === 'object') return true;
  if (item.json && typeof item.json === 'object' && (item.objectId || item.address)) return true;
  return false;
}

function decodeOptimizerPoolEntry(rawEntry) {
  if (!isRawSuiObjectSnapshot(rawEntry)) return rawEntry;
  const rawObj = rawEntry.rawObject ?? rawEntry.object ?? rawEntry;
  const opts = rawEntry.rawObject || rawEntry.object ? rawEntry : {};
  const moveType = String(
    rawObj?.data?.content?.type ??
    rawObj?.data?.type ??
    rawObj?.content?.type ??
    rawObj?.asMoveObject?.contents?.type?.repr ??
    rawObj?.type ??
    '',
  ).toLowerCase();
  const isDeepBook = String(opts.kind ?? '').toLowerCase() === 'clob' ||
    String(opts.venue ?? '').toLowerCase() === 'deepbook_v3' ||
    moveType.includes('deepbook');
  return isDeepBook ? decodeDeepBookV3PoolSnapshot(rawObj, opts) : decodeClmmPoolSnapshot(rawObj, opts);
}

function decodeOptimizerLenderEntry(rawEntry) {
  if (!isRawSuiObjectSnapshot(rawEntry)) return rawEntry;
  const rawObj = rawEntry.rawObject ?? rawEntry.object ?? rawEntry;
  const opts = rawEntry.rawObject || rawEntry.object ? rawEntry : {};
  return decodeFlashloanLenderSnapshot(rawObj, opts);
}

const SUI_CANDIDATE_OBJECTS_MALFORMED = 'SUI_CANDIDATE_OBJECTS_MALFORMED';

/** A candidate whose object lists break the pool's rule: refused before any simulation, schedule, lease or signature. */
class SuiCandidateObjectsError extends Error {
  constructor(reason, detail) {
    super(`${reason}: ${detail}`);
    this.name = 'SuiCandidateObjectsError';
    this.code = reason;
    this.reason = reason;
  }
}

const malformedObjects = (detail) => new SuiCandidateObjectsError(SUI_CANDIDATE_OBJECTS_MALFORMED, detail);

/**
 * The shared objects an optimizer candidate locks: the candidate's own `sharedObjects` (the pool's rule, unchanged),
 * plus the ids it lists as mutable / read-only, the compiled PTB's shared inputs and the optimizer's pools. Nothing is
 * rewritten, coerced or dropped: a version that is not a u64 >= 1, a `mutable` that is not a boolean, an id that is not
 * a non-empty string, a list that is not a list, or any item the pool would refuse makes the candidate malformed
 * (`SuiCandidateObjectsError`). An absent (undefined / null) version is 1 and an absent `mutable` is true, exactly as
 * the pool reads an object-form item.
 */
function mergeOpportunitySharedObjects(entry, optimization, ptb) {
  const byId = new Map();
  const listOf = (raw, label) => {
    if (raw === undefined) return [];
    if (!Array.isArray(raw)) throw malformedObjects(`${label} must be a list`);
    return raw;
  };
  const versionOf = (raw, label) => {
    if (raw === undefined || raw === null) return 1n;
    try {
      return exactUint(typeof raw === 'number' && Number.isSafeInteger(raw) ? BigInt(raw) : raw, label, 1n);
    } catch {
      throw malformedObjects(`${label} must be a version >= 1`);
    }
  };
  const mutableOf = (raw, label) => {
    if (raw === undefined || raw === null) return true;
    if (typeof raw !== 'boolean') throw malformedObjects(`${label} must be a boolean`);
    return raw;
  };
  const addShared = (rawId, version, mutable, label) => {
    if (typeof rawId !== 'string' || rawId.trim() === '') throw malformedObjects(`${label} must be an object id`);
    const oid = canonicalSharedObjectId(rawId);
    const prev = byId.get(oid);
    byId.set(oid, prev
      ? { version: version > prev.version ? version : prev.version, mutable: prev.mutable || mutable }
      : { version, mutable });
  };

  // The candidate's own list must pass the pool's rule as written (ids are checked again, with the pool's
  // strictness, before scheduling); its items are then read exactly the way the pool reads them.
  if (entry?.sharedObjects !== undefined) {
    const own = checkCandidateObjectSets({ sharedObjects: entry.sharedObjects }, { strict: false });
    if (!own.ok) throw new SuiCandidateObjectsError(own.reason, `sharedObjects (${own.detail})`);
    entry.sharedObjects.forEach((item, i) => {
      if (Array.isArray(item)) {
        addShared(item[0], versionOf(item[1], `sharedObjects[${i}][1]`), item[2], `sharedObjects[${i}][0]`);
      } else {
        addShared(item.objectId ?? item.object_id, versionOf(item.version, `sharedObjects[${i}].version`),
          mutableOf(item.mutable, `sharedObjects[${i}].mutable`), `sharedObjects[${i}].objectId`);
      }
    });
  }
  listOf(entry?.mutableSharedObjectIds, 'mutableSharedObjectIds')
    .forEach((id, i) => addShared(id, 1n, true, `mutableSharedObjectIds[${i}]`));
  listOf(entry?.readonlySharedObjectIds, 'readonlySharedObjectIds')
    .forEach((id, i) => addShared(id, 1n, false, `readonlySharedObjectIds[${i}]`));
  if (Array.isArray(ptb?.inputs)) {
    ptb.inputs.forEach((inp, i) => {
      if (inp?.kind !== 'shared') return;
      addShared(inp.objectId, versionOf(inp.initialSharedVersion, `ptb.inputs[${i}].initialSharedVersion`),
        mutableOf(inp.mutable, `ptb.inputs[${i}].mutable`), `ptb.inputs[${i}].objectId`);
    });
  }
  if (optimization) {
    if (optimization.poolId !== undefined && optimization.poolId !== null) {
      addShared(optimization.poolId, versionOf(optimization.initialSharedVersion, 'optimization.initialSharedVersion'),
        true, 'optimization.poolId');
    }
    for (const hop of optimization.cycle?.hopQuotes ?? []) {
      for (const alloc of hop.allocations ?? []) {
        if (alloc.poolId !== undefined && alloc.poolId !== null) addShared(alloc.poolId, 1n, true, 'optimization hop poolId');
      }
    }
  }

  return [...byId.entries()]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([objectId, info]) => [objectId, info.version, info.mutable]);
}

function isOptimizerCandidateEntry(entry) {
  if (!entry || typeof entry !== 'object') return false;
  if (entry.kind === 'optimizer' || entry.kind === 'flashloan_arb') return true;
  if (entry.optimizer && typeof entry.optimizer === 'object') return true;
  if (Array.isArray(entry.lenders) && (Array.isArray(entry.legs) || typeof entry.evaluateCycle === 'function')) return true;
  return false;
}

function samePtbArgRef(a, b) {
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Object.hasOwn(a, 'input') || Object.hasOwn(b, 'input')) {
    return Object.hasOwn(a, 'input') && Object.hasOwn(b, 'input') && a.input === b.input;
  }
  return Object.hasOwn(a, 'result') && Object.hasOwn(b, 'result') &&
    a.result === b.result && a.index === b.index;
}

/**
 * Deterministically verifies prebuilt / builder-supplied PTB parity (P1-3):
 *   1. Re-encodes `ptb` via `encodePtb(ptb)` (also validating hot-potato receipt balance).
 *   2. If `suppliedBytes` is present, requires exact base64 byte identity (`suppliedBytes === canonicalBytes`).
 *   3. Verifies `ptb.treasury` and every `TransferObjects` destination equal `expectedTreasury`.
 *   4. Verifies `ptb.profitResult` points to `0x2::coin::value<ptb.assetType>` on the exact coin
 *      enforced by the preceding `SplitCoins`/`MergeCoins` profit-floor guard matching `ptb.minProfitUnits`
 *      and transferred to `expectedTreasury` (closing metadata & coin-substitution spoofing).
 *   5. When `allowedPackages` is non-empty, additionally runs `verifySignablePtb`.
 */
function verifyPrebuiltPtbParity(ptb, suppliedBytes, expectedTreasury, allowedPackages = []) {
  if (!ptb || typeof ptb !== 'object') throw error('PTB_INVALID');
  const canonicalBytes = encodePtb(ptb);
  if (suppliedBytes !== undefined && suppliedBytes !== null) {
    if (typeof suppliedBytes !== 'string' || suppliedBytes !== canonicalBytes) {
      throw error('PTB_BYTES_MISMATCH');
    }
  }
  const treasuryNorm = normalizeAddress(expectedTreasury);
  if (!ptb.treasury || normalizeAddress(ptb.treasury) !== treasuryNorm) {
    throw error('PTB_TREASURY_MISMATCH');
  }
  if (typeof ptb.assetType !== 'string' || !ptb.assetType.trim()) {
    throw error('PTB_ASSET_TYPE_MISSING');
  }
  const minProfitUnits = exactUint(ptb.minProfitUnits, 'minimum profit', 1n);
  if (!Number.isInteger(ptb.profitResult) || ptb.profitResult < 2 || ptb.profitResult >= ptb.commands.length) {
    throw error('PTB_PROFIT_RESULT_INVALID');
  }
  const valueCmd = ptb.commands[ptb.profitResult];
  if (valueCmd?.kind !== 'MoveCall' || typeof valueCmd.target !== 'string') {
    throw error('PTB_PROFIT_RESULT_INVALID');
  }
  const targetParts = valueCmd.target.split('::');
  if (targetParts.length !== 3 || normalizeAddress(targetParts[0]) !== normalizeAddress('0x2') ||
      targetParts[1] !== 'coin' || targetParts[2] !== 'value') {
    throw error('PTB_PROFIT_RESULT_INVALID');
  }
  if (!Array.isArray(valueCmd.typeArgs) || valueCmd.typeArgs.length !== 1 ||
      valueCmd.typeArgs[0].trim() !== ptb.assetType.trim() ||
      !Array.isArray(valueCmd.args) || valueCmd.args.length !== 1) {
    throw error('PTB_PROFIT_RESULT_INVALID');
  }
  const profitCoinArg = valueCmd.args[0];

  // Verify on-chain SplitCoins + MergeCoins profit floor operates on the same coin & matches `ptb.minProfitUnits`.
  const floorSplitIdx = ptb.profitResult - 2;
  const floorMergeIdx = ptb.profitResult - 1;
  const splitCmd = ptb.commands[floorSplitIdx];
  const mergeCmd = ptb.commands[floorMergeIdx];
  const splitAmtInputIdx = splitCmd?.kind === 'SplitCoins' && splitCmd.amounts?.length === 1
    ? splitCmd.amounts[0]?.input
    : null;
  const splitAmtInput = Number.isInteger(splitAmtInputIdx) ? ptb.inputs[splitAmtInputIdx] : null;
  if (splitAmtInput?.kind !== 'pure' || splitAmtInput.type !== 'u64' ||
      exactUint(splitAmtInput.value, 'on-chain profit floor', 1n) !== minProfitUnits ||
      !samePtbArgRef(splitCmd.coin, profitCoinArg)) {
    throw error('PTB_PROFIT_FLOOR_MISMATCH');
  }
  if (mergeCmd?.kind !== 'MergeCoins' || !Array.isArray(mergeCmd.sources) || mergeCmd.sources.length !== 1 ||
      mergeCmd.sources[0]?.result !== floorSplitIdx || mergeCmd.sources[0]?.index !== 0 ||
      !samePtbArgRef(mergeCmd.destination, profitCoinArg)) {
    throw error('PTB_PROFIT_FLOOR_MISMATCH');
  }

  // Verify every TransferObjects destination is a pure address matching expectedTreasury and transfers profitCoinArg.
  let transferCount = 0;
  let transfersProfitCoin = false;
  for (const cmd of ptb.commands) {
    if (cmd?.kind !== 'TransferObjects') continue;
    transferCount += 1;
    const addrIdx = cmd.address?.input;
    const addrInput = Number.isInteger(addrIdx) ? ptb.inputs[addrIdx] : null;
    if (addrInput?.kind !== 'pure' || addrInput.type !== 'address' ||
        normalizeAddress(addrInput.value) !== treasuryNorm) {
      throw error('PTB_TREASURY_MISMATCH');
    }
    if (Array.isArray(cmd.objects) && cmd.objects.some((obj) => samePtbArgRef(obj, profitCoinArg))) {
      transfersProfitCoin = true;
    }
  }
  if (transferCount === 0 || !transfersProfitCoin) throw error('PTB_TREASURY_TRANSFER_REQUIRED');

  if (Array.isArray(allowedPackages) && allowedPackages.length > 0) {
    const check = verifySignablePtb(canonicalBytes, {
      treasury: treasuryNorm,
      allowedPackages: new Set(allowedPackages),
    });
    if (!check.ok) throw error(`PTB_SAFETY_REJECTED:${check.problems.join(',')}`);
  }

  return { ptb, bytes: canonicalBytes };
}

/**
 * Pure exact-BigInt evaluation of a single candidate against `sui_pool_snapshot_decoder.mjs`
 * and `sui_flashloan_optimizer.mjs` (`optimizeSuiFlashloan` + multi-hop split-route solver).
 */
/**
 * Descriptor-compiled routes (W68): resolves the valuation the optimizer may use and the minimum on-chain profit
 * floor in `coinType` base units, BEFORE optimizing, simulating or scheduling. SUI ignores any supplied valuation;
 * every other coin needs an exact `entry.valuation` (MIST per unit), and the floor is
 * ceilDiv((minNetProfitMist + maxGasBudgetMist) * denominator, numerator) so the seam's gross floor always holds.
 */
function resolveDescriptorRoute(entry, config) {
  const descriptors = entry.routeDescriptors;
  const requiredMist = config.minNetProfitMist + config.maxGasBudgetMist;
  const isSui = typeof descriptors.coinType === 'string' && sameTypeTag(descriptors.coinType, SUI_TYPE);
  let valuation = null;
  let requiredFloorUnits = requiredMist;
  if (!isSui) {
    const raw = entry.valuation;
    let numerator;
    let denominator;
    try {
      numerator = amount(raw?.numerator, 'price numerator');
      denominator = amount(raw?.denominator, 'price denominator');
    } catch {
      throw error('VALUATION_REQUIRED');
    }
    const spec = entry.optimizer && typeof entry.optimizer === 'object' ? entry.optimizer : entry;
    if (spec.valuation !== undefined && spec.valuation !== raw) {
      let same = false;
      try {
        same = amount(spec.valuation?.numerator, 'price numerator') === numerator &&
          amount(spec.valuation?.denominator, 'price denominator') === denominator;
      } catch {
        same = false;
      }
      if (!same) throw error('VALUATION_MISMATCH');
    }
    valuation = { numerator, denominator };
    requiredFloorUnits = (requiredMist * denominator + numerator - 1n) / numerator;
  }
  const explicit = descriptors.minProfitUnits ?? entry.minProfitUnits;
  const explicitUnits = explicit === undefined || explicit === null ? 0n : exactUint(explicit, 'minimum profit', 1n);
  // An untrusted descriptor may raise the floor, never lower it below the required one.
  return { valuation, minProfitUnits: explicitUnits > requiredFloorUnits ? explicitUnits : requiredFloorUnits };
}

function evaluateOptimizerCandidate(entry, { gasPrice, config, valuation = undefined }) {
  const spec = entry.optimizer && typeof entry.optimizer === 'object' ? entry.optimizer : entry;
  const decoderRejections = [];

  const rawLenders = Array.isArray(spec.lenders) ? spec.lenders : [];
  if (rawLenders.length === 0) {
    return { ok: false, reason: 'NO_USABLE_LENDERS', optimization: null, decoderRejections };
  }
  const decodedLenders = [];
  for (let i = 0; i < rawLenders.length; i += 1) {
    try {
      decodedLenders.push(decodeOptimizerLenderEntry(rawLenders[i]));
    } catch (err) {
      decoderRejections.push({ kind: 'lender', index: i, code: err?.code ?? 'LENDER_DECODE_FAILED' });
    }
  }
  if (decodedLenders.length === 0) {
    return { ok: false, reason: 'NO_USABLE_LENDERS', optimization: null, decoderRejections };
  }

  let decodedLegs = null;
  if (Array.isArray(spec.legs)) {
    decodedLegs = [];
    for (let li = 0; li < spec.legs.length; li += 1) {
      const legRaw = spec.legs[li];
      const legList = Array.isArray(legRaw)
        ? legRaw
        : (legRaw && typeof legRaw === 'object' && Array.isArray(legRaw.pools) ? legRaw.pools : [legRaw]);
      const legDecoded = [];
      for (let pi = 0; pi < legList.length; pi += 1) {
        try {
          legDecoded.push(decodeOptimizerPoolEntry(legList[pi]));
        } catch (err) {
          decoderRejections.push({ kind: 'pool', legIndex: li, poolIndex: pi, code: err?.code ?? 'POOL_DECODE_FAILED' });
        }
      }
      if (legDecoded.length === 0) {
        const lastCode = decoderRejections.at(-1)?.code ?? 'POOL_DECODE_FAILED';
        return { ok: false, reason: lastCode, optimization: null, decoderRejections };
      }
      decodedLegs.push(legDecoded);
    }
  }

  const refGas = exactUint(gasPrice, 'reference gas price', 1n);
  let estimatedComp;
  let estimatedStorage = 0n;
  const rawComp = spec.computationCostMist ?? entry.computationCostMist;
  const rawStorage = spec.storageCostMist ?? entry.storageCostMist;
  const rawGas = spec.gasCostMist ?? entry.gasCostMist;
  if (rawComp !== undefined && rawComp !== null) {
    estimatedComp = exactUint(rawComp, 'computation cost', 1n);
    estimatedStorage = rawStorage !== undefined && rawStorage !== null ? exactUint(rawStorage, 'storage cost', 0n) : 0n;
  } else if (rawGas !== undefined && rawGas !== null) {
    const g = exactUint(rawGas, 'gas cost', 0n);
    estimatedComp = g > 0n ? g : 1n;
    estimatedStorage = 0n;
  } else {
    estimatedComp = refGas * 1_000n;
    estimatedStorage = 0n;
  }
  const baseGasMist = estimatedComp + estimatedStorage;

  const opt = optimizeSuiFlashloan({
    lenders: decodedLenders,
    legs: decodedLegs,
    evaluateCycle: typeof spec.evaluateCycle === 'function' ? spec.evaluateCycle : null,
    minBorrow: spec.minBorrow ?? 1n,
    maxBorrow: spec.maxBorrow ?? null,
    gasCostMist: baseGasMist,
    minNetProfitMist: config.minNetProfitMist,
    valuation: valuation !== undefined ? valuation : (spec.valuation ?? entry.valuation ?? null),
    allowSplit: spec.allowSplit !== false,
    requireFullFill: spec.requireFullFill !== false,
  });

  if (!opt.ok || !opt.best) {
    return {
      ok: false,
      reason: opt.reason ?? 'NO_PROFITABLE_LENDER',
      optimization: null,
      optResult: opt,
      decoderRejections,
      estimatedComp,
      estimatedStorage,
      baseGasMist,
    };
  }

  // Reconcile lender-specific gas overhead into computationCost so grossEdgeMist - grossGasMist === opt.best.netProfitMist.
  const totalGasMist = opt.best.gasCostMist;
  const effectiveComp = totalGasMist > estimatedStorage ? totalGasMist - estimatedStorage : 1n;
  const effectiveGrossGas = effectiveComp + estimatedStorage;
  return {
    ok: true,
    reason: 'OPTIMAL_FLASHLOAN_FOUND',
    optimization: opt.best,
    optResult: opt,
    decoderRejections,
    estimatedComp: effectiveComp,
    estimatedStorage,
    baseGasMist: effectiveGrossGas,
  };
}

export function createSuiKeeper({
  config = loadSuiConfig(),
  rpc = createSuiStreamingTransport({
    urls: config.rpcUrls,
    graphqlUrls: config.graphqlUrls,
    grpcEndpoint: config.grpcEndpoint,
    chainIdentifier: config.chainIdentifier,
    allowLoopbackHttp: !config.liveArmed,
    fastPollMs: config.streamPollMs,
    pushMaxAgeMs: config.maxAgeMs,
    gasPriceTtlMs: config.gasPriceTtlMs,
    gasPriceRefreshLeadMs: config.gasPriceRefreshLeadMs,
    simulationGasBudgetMist: config.maxGasBudgetMist,
  }),
  // Registry-driven live candidate producer (SUI_MEV_REGISTRY_FILE); the JSON feed file stays supported alongside it.
  producer = config.registryFile
    ? createSuiLiveCandidateProducer({ registry: loadSuiRouteRegistry({ file: config.registryFile }), operator: config.operator, sizing: config.registrySizing })
    : null,
  candidates = async (context) => {
    const produced = producer ? await producer.produce(context) : [];
    const fed = config.candidatesFile ? readJson(config.candidatesFile, stat(config.candidatesFile)) : [];
    if (!Array.isArray(fed)) return fed;
    return [...produced, ...fed].slice(0, MAX_CANDIDATES);
  },
  breaker = createSuiBreaker({
    stateDir: config.stateDir,
    limitMist: config.revertGasLimitMist,
    windowMs: config.revertWindowMs,
  }),
  gasPool = null,
  signer,
  verifyTreasury,
  ptbSubmissionSeam = null,
  haltFiles = null,
  now = Date.now,
  gasTelemetry = createSuiGasTelemetry({ now, floorMist: config.minOperatorSui ?? 1_000_000_000n }),
  // Wave 61 B10: cumulative soak totals embedded in keeper_status.json (observation only, never raises).
  soakMetrics = new SoakMetrics({ nowFn: now }),
} = {}) {
  const pending = join(config.stateDir, 'submission_pending');
  const usingInjectedSeam = Boolean(ptbSubmissionSeam && typeof ptbSubmissionSeam === 'object');
  const seamRequiresCompiledPtb = !usingInjectedSeam ||
    ptbSubmissionSeam.schema === SUI_SIGNER_SEAM_SCHEMA ||
    ptbSubmissionSeam.requiresCompiledPtb === true;
  const liveSignerWired = Boolean(signer && typeof signer === 'object' && signer.liveSigner === true);
  const armedHaltFiles = haltFiles ?? defaultSuiHaltFiles(config.stateDir);
  // Wave 58: a configured operator NEVER gets invented `sui_gas_coin_NN` ids. Real coin refs are loaded lazily
  // from chain (`coins` query) right before leasing; deterministic synthetic coins exist only with no operator
  // (explicit offline/dry-run fixture mode).
  let activeGasPool = gasPool ?? (config.operator ? null : new SuiGasCoinPoolN16({ offlineFixture: true, env: { SUI_MEV_LIVE_ARMED: '0' } }));
  let gasPoolLoadError = null;
  let gasPoolLoadAttemptMs = null;
  let gasPoolResyncAttemptMs = null;
  let gasPoolResyncEpoch = null;
  const GAS_POOL_RELOAD_BACKOFF_MS = 30_000; // a failed coin load is retried at most every 30 s (no per-tick RTT)
  /** Re-read quarantined chain coins directly by exact object ID (dust-griefing proof, PR #686 P2-1). */
  async function resyncQuarantinedCoins(head) {
    if (!config.operator) return;
    const nowMs = epochMs(now());
    const locked = new Set(breaker.quarantines(nowMs).map((entry) => entry.coinId));
    activeGasPool?.resyncCoins([], locked);
    const poolNeedsResync = activeGasPool?.source === 'CHAIN' && typeof activeGasPool.needsResyncCoinIds === 'function'
      ? activeGasPool.needsResyncCoinIds()
      : [];
    const targetIds = [...new Set([...locked, ...poolNeedsResync])];
    if (targetIds.length === 0) return;
    const headEpoch = head?.epoch != null ? String(head.epoch) : null;
    const epochChanged = headEpoch !== null && gasPoolResyncEpoch !== null && headEpoch !== gasPoolResyncEpoch;
    if (!epochChanged && gasPoolResyncAttemptMs !== null && nowMs - gasPoolResyncAttemptMs < GAS_POOL_RELOAD_BACKOFF_MS) return;
    gasPoolResyncAttemptMs = nowMs;
    try {
      if (!head) {
        if (cachedChainId === null) {
          const chain = await rpc.sui_getChainIdentifier();
          if (chain !== config.chainIdentifier) return;
          cachedChainId = chain;
        }
        head = (await checkpointLegacy()).head;
      }
      if (!fresh(head.timestamp)) return;
      gasPoolResyncEpoch = head.epoch != null ? String(head.epoch) : gasPoolResyncEpoch;
      const coins = await SuiGasCoinPoolN16.loadCoinsByIds(rpc, targetIds, { owner: config.operator });
      const retained = locked.size && typeof submissionSeam.resyncQuarantinedCoins === 'function'
        ? await submissionSeam.resyncQuarantinedCoins(coins, head.epoch)
        : locked;
      activeGasPool?.resyncCoins(coins, retained);
      return locked.size > 0;
    } catch {
      // Still quarantined; retried after the backoff. A quarantined coin is never leased.
    }
  }
  async function ensureGasPool() {
    if (activeGasPool) return activeGasPool;
    const nowMs = epochMs(now());
    if (gasPoolLoadAttemptMs !== null && nowMs - gasPoolLoadAttemptMs < GAS_POOL_RELOAD_BACKOFF_MS) return null;
    gasPoolLoadAttemptMs = nowMs;
    try {
      const pool = await SuiGasCoinPoolN16.fromChain(rpc, { owner: config.operator, env: { SUI_MEV_LIVE_ARMED: '0' } });
      pool.resyncCoins([], new Set(breaker.quarantines(epochMs(now())).map((entry) => entry.coinId)));
      activeGasPool = pool;
      gasPoolLoadError = null;
    } catch (err) {
      gasPoolLoadError = String(err?.code ?? 'GAS_COINS_LOAD_FAILED');
    }
    return activeGasPool;
  }
  const gasPriceCache = rpc?.gasPriceCache instanceof ReferenceGasPriceCache
    ? rpc.gasPriceCache
    : new ReferenceGasPriceCache({
      fetcher: () => rpc.sui_getReferenceGasPrice(),
      ttlMs: config.gasPriceTtlMs ?? 300_000,
      refreshLeadMs: Math.min(config.gasPriceRefreshLeadMs ?? 30_000, config.gasPriceTtlMs ?? 300_000),
      now,
    });

  let inFlight;
  let lastCheckpoint;
  let cachedChainId = null;
  let cachedBalance = null; // { balance, fetchedAtMs }
  let telemetryFault = false;
  let unsubscribeStream = null;
  // W68 round 6: set by stopStream(); a checkpoint or a queued wake after it never starts a tick.
  let streamStopped = false;
  let streamRun = null;
  let tickSeq = 0;
  let pendingWaveHadUnresolved = false;

  const fresh = (timestamp) => {
    const age = epochMs(now()) - epochMs(timestamp);
    return age >= 0 && age <= config.maxAgeMs;
  };

  function liveBroadcastCapableNow() {
    if (!config.liveArmed) return LIVE_BROADCAST_CAPABLE;
    if (usingInjectedSeam) return ptbSubmissionSeam.ready === true;
    if (!resolveSignerSeam({ signer, verifyTreasury }).ready) return false;
    return liveSignerWired ? signer.broadcastCapable === true : true;
  }

  function status() {
    return {
      mode: config.liveArmed ? (liveSignerWired ? 'LIVE_SIGNER_SUI_PTB_KEEPER' : 'EXTERNAL_SIGNER_SUI_PTB_KEEPER') : DRY_RUN,
      liveBroadcastCapable: liveBroadcastCapableNow(),
      laneBPromotionRequired: config.liveArmed && liveSignerWired ? false : LANE_B_PROMOTION_REQUIRED,
      transport: rpc?.transportKind ?? 'json-rpc',
      timestampMs: epochMs(now()),
      reason: 'SCAN_COMPLETE',
      candidates: 0,
      prescreenedOut: 0,
      simulated: 0,
      reverted: 0,
      rejected: 0,
      profitable: 0,
      submitted: 0,
    };
  }

  function ingestCheckpointHead(rawHead) {
    const seq = amount(rawHead?.sequenceNumber ?? rawHead?.seq, 'checkpoint sequence', 0n);
    if (lastCheckpoint !== undefined && seq < lastCheckpoint) throw error('Regressed Sui checkpoint sequence');
    const timestamp = parseSuiTimestampMs(rawHead?.timestampMs ?? rawHead?.timestampNum ?? rawHead?.timestamp);
    if (fresh(timestamp)) lastCheckpoint = seq;
    const epoch = rawHead?.epoch ?? null;
    if (rawHead?.referenceGasPrice) {
      try {
        gasPriceCache.seed({ gasPrice: rawHead.referenceGasPrice, epoch, nowMs: now() });
      } catch {
        // Ignore malformed optional header gas price; cache will fetch cleanly
      }
    }
    return { seq, timestamp, epoch };
  }

  async function checkpointLegacy() {
    if (typeof rpc.getLatestCheckpointHeader === 'function') {
      const header = await rpc.getLatestCheckpointHeader();
      return { head: ingestCheckpointHead(header), rtts: 1 };
    }
    const seq = amount(await rpc.sui_getLatestCheckpointSequenceNumber(), 'checkpoint sequence', 0n);
    if (lastCheckpoint !== undefined && seq < lastCheckpoint) throw error('Regressed Sui checkpoint sequence');
    const data = await rpc.sui_getCheckpoint(seq.toString());
    if (amount(data?.sequenceNumber, 'checkpoint sequence', 0n) !== seq) throw error('Sui checkpoint mismatch');
    const timestamp = parseSuiTimestampMs(data.timestampMs);
    if (fresh(timestamp)) lastCheckpoint = seq;
    return { head: { seq, timestamp, epoch: data?.epoch ?? null }, rtts: 2 };
  }

  async function getFreshHead(currentHead, headFetchedAtMs) {
    // W68 round 3: a pushed (streamed) checkpoint is a wake-up only and never becomes the pre-sign head: the head is the
    // one this tick read from a verified endpoint, or a fresh re-read below.
    // 0-RTT fast path: reuse current head when verifyTreasury completed inside the recheck window
    const recheckMs = config.handoffCheckpointRecheckMs ?? 500;
    const elapsedSinceHead = epochMs(now()) - headFetchedAtMs;
    if (elapsedSinceHead >= 0 && elapsedSinceHead <= recheckMs && fresh(currentHead.timestamp)) {
      return currentHead;
    }
    // Slow path: re-fetch fresh checkpoint header (1 RTT GraphQL, 2 RTT legacy JSON-RPC)
    const refreshed = await checkpointLegacy();
    return refreshed.head;
  }

  /**
   * ALWAYS lists `submission_pending` AND every `submission_pending.lane_<N>` file in strict numeric
   * lane order (`submission_pending`, `lane_0`, `lane_1`, `lane_2`, ..., `lane_10`), regardless of
   * `config.optimizerEnabled` (P0-1: prevents gas-coin equivocation if restarted with optimizer off!).
   */
  function listPendingFiles() {
    const files = [];
    if (stat(pending)) files.push(pending);
    const laneEntries = [];
    try {
      for (const name of readdirSync(config.stateDir)) {
        const match = /^submission_pending\.lane_(\d+)$/.exec(name);
        if (!match) continue;
        const full = join(config.stateDir, name);
        if (stat(full)) laneEntries.push({ laneNum: Number(match[1]), full });
      }
    } catch (err) {
      if (err?.code !== 'ENOENT') throw error('Cannot inspect Sui pending lane directory');
    }
    laneEntries.sort((a, b) => a.laneNum - b.laneNum);
    for (const item of laneEntries) files.push(item.full);
    return files;
  }

  function gateForLane(lanePendingFile = null) {
    if (telemetryFault) return 'TELEMETRY_WRITE_FAILED';
    const state = breaker.status(now());
    if (state.blocked) return state.reason;
    if (lanePendingFile !== null) {
      if (stat(lanePendingFile)) return 'SUBMISSION_RECONCILIATION_REQUIRED';
    } else if (listPendingFiles().length > 0) {
      return 'SUBMISSION_RECONCILIATION_REQUIRED';
    }
    // Armed (live signer OR external callback signer): enforce fail-closed GLOBAL_HALT + HALT probes.
    if (config.liveArmed) {
      const halt = liveSignerWired && typeof signer.haltStatus === 'function'
        ? signer.haltStatus()
        : checkHaltFiles(armedHaltFiles);
      if (halt.halted) return halt.reason;
    }
    return null;
  }

  function gate() {
    return gateForLane(null);
  }

  function snapshotFresh(row, head) {
    return row.seq <= head.seq && head.seq - row.seq <= config.maxCheckpointLag &&
      fresh(head.timestamp) && fresh(row.oracleMs);
  }

  function readCachedBalance() {
    const ttl = config.balanceCacheTtlMs ?? 0;
    if (ttl <= 0 || !cachedBalance) return null;
    const age = epochMs(now()) - cachedBalance.fetchedAtMs;
    if (age < 0 || age > ttl) return null;
    return cachedBalance.balance;
  }

  function storeCachedBalance(balance) {
    if ((config.balanceCacheTtlMs ?? 0) > 0 && balance) {
      cachedBalance = { balance, fetchedAtMs: epochMs(now()) };
    }
  }

  function recordOperatorBalance(balance, observedAtMs, report = null) {
    if (!config.operator) return;
    try {
      if (balance && typeof balance.coinType === 'string' && /^0x0*2::sui::SUI$/.test(balance.coinType)) {
        const total = amount(balance.totalBalance, 'operator balance', 0n);
        gasTelemetry.record(total, observedAtMs);
        if (report && gasTelemetry.fresh()) {
          report.nativeBalanceBase = total.toString();
          report.nativeBalanceAsset = 'SUI';
          report.nativeBalanceDecimals = 9;
        }
      } else {
        gasTelemetry.fail(balance ? 'GAS_BALANCE_NOT_SUI' : 'GAS_BALANCE_UNREAD');
      }
    } catch {
      gasTelemetry.fail('GAS_BALANCE_INVALID');
    }
  }

  /**
   * Keep operator gas telemetry fresh while `submission_pending` waits out its 120s reconciliation grace window so
   * an armed `fleet_supervisor` never false-halts the keeper mid-reconciliation with MISSING_TELEMETRY_FAIL_CLOSED.
   */
  async function refreshOperatorGasDuringReconciliation(report, rttMetrics) {
    if (!config.operator) return;
    const nowMs = epochMs(now());
    const cachedBal = readCachedBalance();
    if (cachedBal) {
      rttMetrics.cacheHits.balance = true;
      recordOperatorBalance(cachedBal, cachedBalance?.fetchedAtMs ?? nowMs, report);
      return;
    }
    const existing = gasTelemetry.fresh();
    const refreshIntervalMs = Math.min(10_000, Math.max(1, Math.floor(gasTelemetry.maxAgeMs / 2)));
    if (existing && nowMs - existing.observedAtMs < refreshIntervalMs) {
      report.nativeBalanceBase = existing.balanceMist.toString();
      report.nativeBalanceAsset = 'SUI';
      report.nativeBalanceDecimals = 9;
      return;
    }
    if (typeof rpc?.suix_getBalance !== 'function') return;
    try {
      rttMetrics.balanceRtts += 1;
      rttMetrics.sequentialRounds += 1;
      const balance = await rpc.suix_getBalance(config.operator, SUI_TYPE);
      const observedAtMs = epochMs(now());
      storeCachedBalance(balance);
      recordOperatorBalance(balance, observedAtMs, report);
    } catch {
      gasTelemetry.fail('GAS_BALANCE_UNREAD');
    }
  }

  /** Wave-safe breaker wrapper: preserves `state.unresolved` during concurrent multi-lane dispatch/reconciliation (P1-2). */
  function createWavePreservingBreaker(baseBreaker) {
    return Object.freeze({
      status: (atMs) => baseBreaker.status(atMs),
      recordRevert: (mist, atMs) => baseBreaker.recordRevert(mist, atMs),
      recordSubmission: (pendingReq, outcomeStatus, mist, fallbackBudget, atMs) =>
        baseBreaker.recordSubmission(pendingReq, outcomeStatus, mist, fallbackBudget, atMs, { preserveUnresolved: true }),
      quarantines: (atMs) => baseBreaker.quarantines(atMs),
      observeQuarantinedCoin: (entry, obs, atMs) => baseBreaker.observeQuarantinedCoin(entry, obs, atMs),
    });
  }

  // Dry-run (disarmed) leases of the scan in progress. `tickOnce` releases them in a `finally`, so no exit path of a
  // scan (a reservation that throws, a malformed candidate, a failed read) leaves a gas coin or an object lock held.
  const dryRunLeaseIds = [];
  /** One dry-run lease. A reservation that is refused or throws is one skipped candidate with a reason code. */
  function reserveDryRun(report, opts) {
    let lease;
    try {
      lease = activeGasPool.reservePtb({ ...opts, env: { SUI_MEV_LIVE_ARMED: '0' } });
    } catch {
      lease = { reserved: false, reasons: ['GAS_POOL_RESERVE_FAILED'] };
    }
    if (lease.reserved) {
      dryRunLeaseIds.push(opts.ptbId);
    } else {
      refuse(report, lease.reasons?.[0] ?? 'GAS_POOL_RESERVE_FAILED');
      report.gasPoolRejected = lease.reasons;
      report.gasPoolStatus = activeGasPool.poolStatus();
    }
    return lease;
  }
  function releaseDryRunLeases(report) {
    if (dryRunLeaseIds.length === 0) return;
    for (const ptbId of dryRunLeaseIds.splice(0)) {
      try {
        activeGasPool.releasePtb({ ptbId, gasSpentMist: 0n, settled: false, env: { SUI_MEV_LIVE_ARMED: '0' } });
      } catch {
        // One lease that cannot be released must not keep the others held.
      }
    }
    try { report.gasPoolStatus = activeGasPool.poolStatus(); } catch { /* telemetry only; the leases are released */ }
  }

  /** Read-through gasPool observer proxy capturing the exact `leasedGasCoinId` reserved by `createPtbSubmissionSeam` (P2-6). */
  function createLeaseObserverGasPool(onReserved) {
    return () => {
      if (!activeGasPool) return null;
      return new Proxy(activeGasPool, {
        get(target, prop) {
          if (prop === 'reservePtb') {
            return (opts) => {
              const res = target.reservePtb(opts);
              if (res?.reserved) onReserved(res);
              return res;
            };
          }
          const value = Reflect.get(target, prop, target);
          return typeof value === 'function' ? value.bind(target) : value;
        },
      });
    };
  }

  function buildDefaultSubmissionSeam(
    pendingFile = pending,
    laneGate = gate,
    { laneBreaker = breaker, laneGasPool = null, laneSigner = signer } = {},
  ) {
    return createPtbSubmissionSeam({
      config,
      gasPool: laneGasPool ?? (() => activeGasPool),
      breaker: laneBreaker,
      pendingPath: pendingFile,
      signer: laneSigner,
      verifyTreasury,
      now,
      gate: laneGate,
      snapshotFresh,
      getFreshHead,
      // Durable pre-send journal: fsync'd temp file published by an exclusive hard link + directory fsync.
      writeExclusive: (path, body) => durableAtomicWrite(path, body, { exclusive: true }),
      unlink: unlinkSync,
      valueInMist,
      onSettled: () => {
        cachedBalance = null; // Invalidate operator balance cache immediately after any settled tx
      },
    });
  }

  const submissionSeam = usingInjectedSeam ? ptbSubmissionSeam : buildDefaultSubmissionSeam(pending, gate);

  async function warmup() {
    // Startup reconciliation of a crash-left `submission_pending` lock.
    const startupReconciliation = await reconcile();
    const tasks = [];
    if (cachedChainId === null) {
      tasks.push(
        Promise.resolve(rpc.sui_getChainIdentifier()).then((chain) => {
          if (chain !== config.chainIdentifier) throw error('Sui chain mismatch during warmup');
          cachedChainId = chain;
        }),
      );
    }
    let warmedGasPrice = gasPriceCache.peek();
    let warmedEpoch = null;
    if (warmedGasPrice === null) {
      tasks.push(
        gasPriceCache.get().then((price) => {
          warmedGasPrice = price;
        }),
      );
      if (typeof rpc.fetchTickSnapshot !== 'function') {
        if (typeof rpc.getLatestCheckpointHeader === 'function') {
          tasks.push(Promise.resolve(rpc.getLatestCheckpointHeader()).then((h) => { warmedEpoch = h?.epoch ?? null; }).catch(() => {}));
        } else if (typeof rpc.sui_getLatestCheckpointSequenceNumber === 'function' && typeof rpc.sui_getCheckpoint === 'function') {
          tasks.push(
            Promise.resolve(rpc.sui_getLatestCheckpointSequenceNumber())
              .then((seq) => rpc.sui_getCheckpoint(String(seq)))
              .then((cp) => { warmedEpoch = cp?.epoch ?? null; })
              .catch(() => {}),
          );
        }
      }
    }
    await Promise.all(tasks);
    if (warmedGasPrice !== null && warmedEpoch !== null && gasPriceCache.stats().cachedEpoch === null) {
      gasPriceCache.seed({ gasPrice: warmedGasPrice, epoch: warmedEpoch, nowMs: now() });
    }
    return Object.freeze({
      chainIdentifier: cachedChainId,
      referenceGasPrice: gasPriceCache.peek(),
      pendingReconciliation: startupReconciliation,
    });
  }

  async function scan(report) {
    const startedHr = process.hrtime.bigint();
    const rttMetrics = {
      chainIdRtts: 0,
      checkpointRtts: 0,
      balanceRtts: 0,
      gasPriceRtts: 0,
      devInspectRtts: 0,
      devInspectParallelWaves: 0,
      totalRtts: 0,
      sequentialRounds: 0,
      cacheHits: {
        chainId: false,
        gasPrice: false,
        checkpointStream: false,
        balance: false,
      },
      snapshotSource: 'legacy_jsonrpc',
      elapsedMs: 0,
    };

    const finalizeMetrics = (reason) => {
      rttMetrics.totalRtts =
        rttMetrics.chainIdRtts +
        rttMetrics.checkpointRtts +
        rttMetrics.balanceRtts +
        rttMetrics.gasPriceRtts +
        rttMetrics.devInspectRtts;
      rttMetrics.elapsedMs = Number(process.hrtime.bigint() - startedHr) / 1e6;
      report.rttMetrics = rttMetrics;
      return reason;
    };

    const blocked = gate();
    if (blocked) {
      if (blocked === 'SUBMISSION_RECONCILIATION_REQUIRED') {
        await refreshOperatorGasDuringReconciliation(report, rttMetrics);
      }
      if (config.liveArmed && (blocked === 'HALT' || blocked === 'BREAKER_TRIPPED')) await resyncQuarantinedCoins();
      return finalizeMetrics(blocked);
    }

    if (config.liveArmed && (!submissionSeam.ready || !config.operator || !config.treasury)) {
      return finalizeMetrics(submissionSeam.ready ? 'LIVE_GATES_REQUIRED' : submissionSeam.reason);
    }

    // -------------------------------------------------------------------------
    // Wave 1: Eliminate sequential RTT waterfall!
    //   - Chain ID cached at startup (0 RTTs on warm ticks)
    //   - Checkpoint + Balance fetched in 1 bundled GraphQL RTT, 0-RTT stream push,
    //     or concurrently via Promise.all on legacy JSON-RPC
    //   - ReferenceGasPrice served from epoch-aware cache (0 hot-path RTTs)
    // -------------------------------------------------------------------------
    const needChainId = cachedChainId === null;
    if (!needChainId) rttMetrics.cacheHits.chainId = true;

    const cachedBal = config.operator ? readCachedBalance() : null;
    const cachedBalAtMs = cachedBal ? cachedBalance?.fetchedAtMs ?? null : null;
    if (cachedBal) rttMetrics.cacheHits.balance = true;
    const needBalance = Boolean(config.operator) && !cachedBal;

    const gasWarmBeforeWave1 = gasPriceCache.peek() !== null;
    const useSnapshotApi = typeof rpc.fetchTickSnapshot === 'function';

    const chainPromise = needChainId
      ? Promise.resolve().then(() => {
        rttMetrics.chainIdRtts = 1;
        return rpc.sui_getChainIdentifier();
      })
      : Promise.resolve(cachedChainId);

    let snapshotPromise;
    let balancePromise;
    let gasPromise;

    if (useSnapshotApi) {
      snapshotPromise = Promise.resolve().then(() =>
        rpc.fetchTickSnapshot({
          owner: needBalance ? config.operator : null,
          coinType: SUI_TYPE,
          maxAgeMs: config.maxAgeMs,
          preferPushed: false, // W68 round 3: pushed checkpoints only wake the tick; the tick reads its own checkpoint
        }),
      );
      balancePromise = Promise.resolve(cachedBal);
      // On GraphQL snapshots, referenceGasPrice rides inside the single snapshot query for free!
      gasPromise = Promise.resolve(null);
    } else {
      snapshotPromise = checkpointLegacy();
      balancePromise = needBalance
        ? Promise.resolve().then(() => {
          rttMetrics.balanceRtts = 1;
          return rpc.suix_getBalance(config.operator, SUI_TYPE);
        })
        : Promise.resolve(cachedBal);
      gasPromise = !gasWarmBeforeWave1
        ? Promise.resolve().then(() => {
          rttMetrics.gasPriceRtts = 1;
          return gasPriceCache.get();
        })
        : Promise.resolve(null);
    }

    const [chainSettled, snapSettled, balSettled, gasSettled] = await Promise.allSettled([
      chainPromise,
      snapshotPromise,
      balancePromise,
      gasPromise,
    ]);

    if (chainSettled.status !== 'fulfilled') throw chainSettled.reason;
    if (chainSettled.value !== config.chainIdentifier) return finalizeMetrics('CHAIN_MISMATCH');
    cachedChainId = chainSettled.value;

    if (snapSettled.status !== 'fulfilled') throw snapSettled.reason;

    let head;
    let resolvedBalance = cachedBal;
    let wave1Rounds = 0;

    if (useSnapshotApi) {
      const snap = snapSettled.value;
      head = ingestCheckpointHead(snap.checkpoint);
      rttMetrics.checkpointRtts = snap.checkpointRtts ?? 0;
      rttMetrics.balanceRtts = snap.balanceRtts ?? 0;
      rttMetrics.snapshotSource = snap.source ?? 'graphql_poll';
      if (snap.checkpointRtts === 0) rttMetrics.cacheHits.checkpointStream = true;
      wave1Rounds = Math.max(needChainId ? 1 : 0, snap.bundledRtts ?? 0);
      if (needBalance && snap.balance) {
        resolvedBalance = snap.balance;
        storeCachedBalance(resolvedBalance);
      }
    } else {
      head = snapSettled.value.head;
      rttMetrics.checkpointRtts = snapSettled.value.rtts;
      rttMetrics.snapshotSource = 'legacy_jsonrpc';
      wave1Rounds = Math.max(
        needChainId ? 1 : 0,
        snapSettled.value.rtts,
        needBalance ? 1 : 0,
        !gasWarmBeforeWave1 ? 1 : 0,
      );
      if (needBalance && balSettled.status === 'fulfilled') {
        resolvedBalance = balSettled.value;
        storeCachedBalance(resolvedBalance);
      }
    }

    const headFetchedAtMs = epochMs(now());
    rttMetrics.sequentialRounds += wave1Rounds;
    if (!useSnapshotApi && !gasWarmBeforeWave1 && gasSettled.status === 'fulfilled' &&
        head.epoch !== null && head.epoch !== undefined && gasPriceCache.stats().cachedEpoch === null) {
      gasPriceCache.seed({ gasPrice: gasSettled.value, epoch: head.epoch, nowMs: headFetchedAtMs });
    }

    // Fleet supervisor gas telemetry: exact MIST + observation time of the operator's SUI balance (every tick that
    // read one, before any candidate early-return). Stale / unread readings are omitted from keeper_status.json.
    if (config.operator) {
      recordOperatorBalance(resolvedBalance, cachedBal && cachedBalAtMs ? cachedBalAtMs : headFetchedAtMs, report);
    }

    if (!fresh(head.timestamp)) return finalizeMetrics('STALE_CHECKPOINT');
    if (await resyncQuarantinedCoins(head)) {
      const blocked = gate();
      if (blocked) return finalizeMetrics(blocked);
    }

    // W69: sized registry routes charge the gas budget before their floor; with no reference gas price read for this
    // epoch they are refused this tick (NO_GAS_PRICE), never sized on an assumed price.
    let sizingGasPrice = gasPriceCache.peek({ epoch: head.epoch });
    if (sizingGasPrice === null && producer) { // head carried no price or epoch rolled over: read it now
      rttMetrics.gasPriceRtts += 1;
      rttMetrics.sequentialRounds += 1;
      sizingGasPrice = await gasPriceCache.get({ epoch: head.epoch }).catch(() => null);
    }
    const entries = await candidates({
      rpc, checkpoint: head.seq, checkpointMs: head.timestamp,
      gas: { referenceGasPrice: sizingGasPrice, gasBudgetMist: config.maxGasBudgetMist },
    });
    if (!Array.isArray(entries) || entries.length > MAX_CANDIDATES) {
      return finalizeMetrics('INVALID_CANDIDATE_FEED');
    }
    report.candidates = entries.length;
    if (!entries.length) return finalizeMetrics('NO_CANDIDATES');
    if (!config.operator || !config.treasury) return finalizeMetrics('ADDRESSES_REQUIRED');

    if (needBalance && !useSnapshotApi && balSettled.status !== 'fulfilled') throw balSettled.reason;
    const balance = resolvedBalance;
    const total = amount(balance?.totalBalance, 'operator balance', 0n);
    // Native SUI balance (MIST base units) for fleet telemetry; read-only.
    report.nativeBalanceBase = total.toString();
    report.nativeBalanceAsset = 'SUI';
    report.nativeBalanceDecimals = 9;
    if (typeof balance?.coinType !== 'string' || !/^0x0*2::sui::SUI$/.test(balance.coinType) ||
        total < config.minOperatorSui || (config.liveArmed && total < config.maxGasBudgetMist)) {
      return finalizeMetrics('LOW_OPERATOR_GAS');
    }

    // Resolve cached referenceGasPrice (0 hot-path RTTs when warm or seeded by snapshot/stream)
    let gasPrice;
    if (!useSnapshotApi && !gasWarmBeforeWave1) {
      if (gasSettled.status !== 'fulfilled') throw gasSettled.reason;
      gasPrice = gasSettled.value;
    } else {
      const peeked = gasPriceCache.peek({ epoch: head.epoch });
      if (peeked !== null) {
        if (rttMetrics.gasPriceRtts === 0) rttMetrics.cacheHits.gasPrice = true;
        gasPrice = await gasPriceCache.get({ epoch: head.epoch });
      } else {
        rttMetrics.gasPriceRtts += 1;
        rttMetrics.sequentialRounds += 1;
        gasPrice = await gasPriceCache.get({ epoch: head.epoch });
      }
    }
    gasPrice = amount(gasPrice, 'reference gas price').toString();

    // -------------------------------------------------------------------------
    // Local Synchronous Pre-Screen, Live Optimizer Evaluation & PTB Compilation (0 RTTs)
    //   - Freshness check
    //   - When SUI_MEV_OPTIMIZER_ENABLED=1: decodes raw Sui pool/lender snapshots via
    //     sui_pool_snapshot_decoder.mjs & runs optimizeSuiFlashloan (multi-lender + split-route)
    //   - DeepBook V3 exact BigInt lot_size / min_size CLOB abort pre-screen
    //   - PTB compilation & deterministic BCS TransactionKind encoding
    // -------------------------------------------------------------------------
    const prepared = [];
    const optimizerDirectCandidates = [];
    const optimizerRejections = [];
    let optimizerEvaluatedCount = 0;
    let ptbBytesRejectedCount = 0;
    let compiledFromOptimizerCount = 0;

    for (let idx = 0; idx < entries.length; idx += 1) {
      const entry = entries[idx];
      const entryId = entry?.id ?? entry?.routeId ?? `sui_opt_${head.seq.toString()}_${idx + 1}`;
      try {
        const seq = amount(entry?.checkpoint, 'candidate checkpoint', 0n);
        const oracleMs = epochMs(entry.oracleMs);
        if (!snapshotFresh({ seq, oracleMs }, head)) throw error('Stale Sui candidate');

        const prescreen = prescreenDeepBookCandidate(entry);
        if (!prescreen.passed) {
          report.prescreenedOut += 1;
          refuse(report, prescreen.reason ?? 'DEEPBOOK_PRESCREEN_FAILED');
          continue;
        }

        let optimization = null;
        let optEval = null;
        const descriptorRoute = config.optimizerEnabled && entry.routeDescriptors !== null &&
          typeof entry.routeDescriptors === 'object' && !Array.isArray(entry.routeDescriptors) &&
          !entry.plan && typeof entry.buildPtb !== 'function' && !entry.ptb
          ? resolveDescriptorRoute(entry, config) : null;
        if (config.optimizerEnabled && isOptimizerCandidateEntry(entry)) {
          optimizerEvaluatedCount += 1;
          optEval = evaluateOptimizerCandidate(entry, {
            gasPrice, config, ...(descriptorRoute ? { valuation: descriptorRoute.valuation } : {}),
          });
          if (!optEval.ok || !optEval.optimization) {
            refuse(report, optEval.reason ?? 'OPTIMIZER_NO_PROFITABLE_LENDER');
            optimizerRejections.push({
              index: idx,
              id: entryId,
              reason: optEval.reason ?? 'OPTIMIZER_NO_PROFITABLE_LENDER',
              decoderRejections: optEval.decoderRejections ?? [],
            });
            continue;
          }
          optimization = optEval.optimization;
        }

        const hasClassicPlan = (entry.kind === 'lst' || entry.kind === 'lending') && entry.plan;
        const hasPlanBuilder = config.optimizerEnabled && typeof entry.buildPtb === 'function';
        const hasPrebuiltPtb = config.optimizerEnabled && entry.ptb && typeof entry.bytes === 'string';
        // W68: optimizer-native routes with declarative Move descriptors compile to real BCS PTB bytes in-process.
        const hasRouteDescriptors = !hasClassicPlan && !hasPlanBuilder && !hasPrebuiltPtb &&
          optimization !== null && descriptorRoute !== null;

        if (hasClassicPlan || hasPlanBuilder || hasPrebuiltPtb || hasRouteDescriptors) {
          let ptb;
          let bytes;
          if (hasRouteDescriptors) {
            const compiled = buildOptimizedFlashloanPtb({
              optimization,
              routeDescriptors: entry.routeDescriptors,
              treasury: config.treasury,
              operator: config.operator,
              // Clamped floor: covers the net floor even if gas burns the whole budget (never below it).
              minProfitMist: descriptorRoute.minProfitUnits,
              allowedPackages: config.allowedPackages,
            });
            // Same fail-closed parity pipeline as builder-supplied PTBs: re-encode, treasury, floor, allowlist.
            const verified = verifyPrebuiltPtbParity(compiled.ptb, compiled.bytes, config.treasury, config.allowedPackages);
            ptb = verified.ptb;
            bytes = verified.bytes;
            compiledFromOptimizerCount += 1;
          } else if (hasPrebuiltPtb) {
            // P1-3: NEVER trust untrusted `entry.bytes` from a candidate feed without deterministic
            // byte-for-byte parity against `encodePtb(entry.ptb)` + treasury & profit-floor checks!
            const verified = verifyPrebuiltPtbParity(entry.ptb, entry.bytes, config.treasury, config.allowedPackages);
            ptb = verified.ptb;
            bytes = verified.bytes;
          } else if (hasPlanBuilder) {
            const built = entry.buildPtb(optimization, { treasury: config.treasury, head, gasPrice });
            const rawPtb = built?.ptb ?? built;
            const rawBytes = typeof built?.bytes === 'string' ? built.bytes : null;
            const verified = verifyPrebuiltPtbParity(rawPtb, rawBytes, config.treasury, config.allowedPackages);
            ptb = verified.ptb;
            bytes = verified.bytes;
          } else {
            const build = entry.kind === 'lst' ? buildDeepBookLstArbPtb : buildLendingLiquidationPtb;
            const plan = optimization && entry.syncOptimizedBorrow === true && entry.plan?.flash
              ? { ...entry.plan, flash: { ...entry.plan.flash, amount: optimization.borrowAmount.toString() } }
              : entry.plan;
            ptb = build({ ...plan, treasury: config.treasury });
            bytes = encodePtb(ptb);
          }
          // Object lists (`ownedObjects` / `sharedObjects`) are set by `admitCandidateObjects` once the gas pool is known.
          prepared.push({
            index: idx,
            entry,
            seq,
            oracleMs,
            ptb,
            bytes,
            prescreen,
            optimization,
          });
          continue;
        }

        if (config.optimizerEnabled && optimization) {
          // P2-7: When armed with a compiled-PTB seam, exclude optimizer-only candidates that lack an
          // executable PTB BEFORE Wave-0 lane scheduling, gas leasing, or counting in `report.profitable`!
          if (config.liveArmed && seamRequiresCompiledPtb) {
            ptbBytesRejectedCount += 1;
            refuse(report, 'PTB_BYTES_REQUIRED');
            optimizerRejections.push({
              index: idx,
              id: entryId,
              reason: 'PTB_BYTES_REQUIRED',
            });
            continue;
          }
          const grossEdgeMist = optimization.grossProfitMist;
          if (grossEdgeMist <= 0n || optimization.netProfitMist < config.minNetProfitMist) {
            refuse(report, 'NET_PROFIT_BELOW_MINIMUM');
            optimizerRejections.push({
              index: idx,
              id: entryId,
              reason: 'NET_PROFIT_BELOW_MINIMUM',
            });
            continue;
          }
          const item = {
            index: idx,
            entry,
            seq,
            oracleMs,
            ptb: null,
            bytes: null,
            prescreen,
            optimization,
          };
          optimizerDirectCandidates.push({
            item,
            profit: optimization.grossProfitUnits,
            grossEdgeMist,
            quote: {
              ok: true,
              gasMist: optEval.baseGasMist,
              directNetMist: optimization.netProfitMist,
            },
            grossGasMist: optEval.baseGasMist,
            computationCost: optEval.estimatedComp,
            optimization,
          });
          continue;
        }

        throw error('Invalid Sui candidate kind');
      } catch (err) {
        refuse(report, err?.message === 'Stale Sui candidate' ? 'STALE_CANDIDATE' : 'CANDIDATE_INVALID');
        if (config.optimizerEnabled) {
          optimizerRejections.push({
            index: idx,
            id: entryId,
            reason: redactUrl(err?.message ?? 'CANDIDATE_REJECTED'),
          });
        }
      }
    }

    if (config.optimizerEnabled) report.compiledFromOptimizerCount = compiledFromOptimizerCount;

    if (!prepared.length && !optimizerDirectCandidates.length) {
      if (config.optimizerEnabled) {
        report.optimizerEnabled = true;
        report.maxParallelLanes = config.maxParallelLanes;
        report.optimizerWaves = [];
        report.scheduledBatches = [];
        report.optimizerSummary = {
          evaluatedCount: optimizerEvaluatedCount,
          profitableCount: 0,
          rejectedCount: report.rejected,
          congestionRejectedCount: 0,
          ptbBytesRejectedCount,
          compiledFromOptimizerCount,
          waveCount: 0,
          wave0ScheduledCount: 0,
          deferredCount: 0,
          distinctGasCoinsUsed: 0,
          disjointMutableSharedVerified: true,
          rejections: optimizerRejections,
        };
        if (config.liveArmed && ptbBytesRejectedCount > 0 &&
            optimizerRejections.every((r) => r.reason === 'PTB_BYTES_REQUIRED')) {
          return finalizeMetrics('PTB_BYTES_REQUIRED');
        }
      }
      return finalizeMetrics(report.reason);
    }

    const preSimBlocked = gate();
    if (preSimBlocked) return finalizeMetrics(preSimBlocked);

    // Load real chain gas coins BEFORE Wave 2 so GraphQL simulation passes 1 real coin ref in `gasData.payment`
    // (avoiding server-side multi-coin smashing and phantom `storageRebate` on live Sui mainnet).
    if (config.operator) {
      await ensureGasPool();
    }

    // Every candidate's object lists pass the gas pool's own rule here, before any simulation, schedule, lease or
    // signature, in both optimizer settings. The lists are carried unchanged (an absent list stays absent) to the
    // pool's `reservePtb`, which applies the same rule again. A refused candidate is one rejected candidate with the
    // pool's reason; the others go on as if it were not in the feed, and it never fails the tick.
    const candidateObjectRejections = [];
    const admitCandidateObjects = (item) => {
      const ownedObjects = item.entry.ownedObjects;
      let sharedObjects = item.entry.sharedObjects;
      if (config.optimizerEnabled) {
        try {
          sharedObjects = mergeOpportunitySharedObjects(item.entry, item.optimization, item.ptb);
        } catch (err) {
          if (err instanceof SuiCandidateObjectsError) return err.reason;
          throw err;
        }
      }
      // The loaded pool's own rule (strict ids for every pool holding real coins). With no pool this tick nothing is
      // leased or signed (armed ends GAS_COINS_UNAVAILABLE), so only the structure is checked; a pool loaded on a
      // later tick applies its own rule then.
      const verdict = activeGasPool && typeof activeGasPool.checkCandidateObjects === 'function'
        ? activeGasPool.checkCandidateObjects({ ownedObjects, sharedObjects })
        : checkCandidateObjectSets({ ownedObjects, sharedObjects }, { strict: activeGasPool?._strictIds === true });
      if (!verdict.ok) return verdict.reason;
      item.ownedObjects = ownedObjects;
      item.sharedObjects = sharedObjects;
      return null;
    };
    const keepAdmitted = (list, itemOf) => {
      const kept = list.filter((row) => {
        const item = itemOf(row);
        const refused = admitCandidateObjects(item);
        if (!refused) return true;
        const rejection = {
          index: item.index,
          id: item.entry?.id ?? item.entry?.routeId ?? `sui_opt_${head.seq.toString()}_${item.index + 1}`,
          reason: refused,
        };
        refuse(report, refused);
        report.gasPoolRejected = [refused];
        candidateObjectRejections.push(rejection);
        if (config.optimizerEnabled) optimizerRejections.push(rejection);
        return false;
      });
      list.splice(0, list.length, ...kept);
    };
    keepAdmitted(prepared, (item) => item);
    keepAdmitted(optimizerDirectCandidates, (direct) => direct.item);
    if (candidateObjectRejections.length > 0) report.candidateObjectRejections = candidateObjectRejections;

    let simGasCoin = null;
    if (activeGasPool && typeof activeGasPool.peekSimulationGasCoin === 'function') {
      const candidateCoin = activeGasPool.peekSimulationGasCoin(config.maxGasBudgetMist);
      if (candidateCoin) {
        try {
          digestBytes(candidateCoin.digest);
          simGasCoin = candidateCoin;
        } catch {
          simGasCoin = null;
        }
      }
    }

    // -------------------------------------------------------------------------
    // Wave 2: Bounded-Concurrency Parallel devInspect / GraphQL simulateTransaction
    //   - Eliminates serial O(K) candidate RTT loop -> 1 parallel RTT wave!
    // -------------------------------------------------------------------------
    const profitableCandidates = [];
    if (prepared.length > 0) {
      const concurrency = config.devInspectConcurrency ?? 8;
      report.simulated += prepared.length;
      rttMetrics.devInspectRtts = prepared.length;
      rttMetrics.devInspectParallelWaves = Math.ceil(prepared.length / concurrency);
      rttMetrics.sequentialRounds += rttMetrics.devInspectParallelWaves;

      const simOptions = {
        gasPayment: simGasCoin ? [simGasCoin] : null,
        allowUnfundedFallback: !config.liveArmed,
      };
      const simOutcomes = await mapWithConcurrency(prepared, concurrency, async (item) => {
        try {
          const inspection = typeof rpc.simulateTransaction === 'function'
            ? await rpc.simulateTransaction(config.operator, item.bytes, gasPrice, simOptions)
            : await rpc.sui_devInspectTransactionBlock(config.operator, item.bytes, gasPrice);
          return { ok: true, item, inspection };
        } catch {
          return { ok: false, item, inspection: null };
        }
      });

      for (const sim of simOutcomes) {
        if (!sim.ok) {
          refuse(report, 'SIMULATION_FAILED');
          continue;
        }
        const { item, inspection } = sim;
        if (inspection?.effects?.status?.status !== 'success' || inspection.error) {
          report.reverted += 1;
          continue;
        }
        try {
          const profit = observedProfit(inspection, item.ptb);
          const grossEdgeMist = valueInMist(profit, item.ptb.assetType, item.entry.valuation);
          const computationCost = exactUint(inspection.effects.gasUsed?.computationCost, 'computation cost', 1n);
          const grossGasMist = computationCost + exactUint(inspection.effects.gasUsed?.storageCost, 'storage cost', 0n);
          const quote = evaluatePtbProfitability({
            grossEdgeMist,
            gasUsed: inspection.effects.gasUsed,
            minNetProfitMist: config.minNetProfitMist,
            nowMs: now(),
            checkpointMs: head.timestamp,
            oracleMs: item.oracleMs,
            maxAgeMs: config.maxAgeMs,
          });
          if (!quote.ok) {
            refuse(report, quote.reason ?? 'NET_PROFIT_BELOW_MINIMUM');
            continue;
          }
          profitableCandidates.push({
            item,
            profit,
            grossEdgeMist,
            quote,
            grossGasMist,
            computationCost,
            optimization: item.optimization ?? null,
          });
        } catch {
          refuse(report, 'SIMULATED_PROFIT_UNREADABLE');
        }
      }
    }

    for (const direct of optimizerDirectCandidates) {
      profitableCandidates.push(direct);
    }

    if (!profitableCandidates.length) return finalizeMetrics(report.reason);

    if (!activeGasPool) {
      report.gasPoolStatus = { source: 'CHAIN_LOAD_FAILED', error: gasPoolLoadError };
      // Live path never submits without a real leased gas coin; dry-run continues without leasing.
      if (config.liveArmed) return finalizeMetrics('GAS_COINS_UNAVAILABLE');
    }

    // -------------------------------------------------------------------------
    // Wave 68 Track 2: Opt-In Optimizer + Congestion Gas Bid + N=16 Parallel Wave Pipeline
    //   - Strictly gated behind `SUI_MEV_OPTIMIZER_ENABLED=1` (0 keeps legacy path untouched)
    //   - Evaluates `computeCongestionAwareGasBid` fail-closed (`CONGESTION_FLOOR_UNMET`)
    //   - Schedules disjoint shared-object waves via `scheduleParallelGasCoinLanes` over
    //     live `SuiGasCoinPoolN16` respecting `1.00 SUI` spendable reserve & `coin_quarantines.json`
    //   - Disarmed (`SUI_MEV_LIVE_ARMED=0`): deterministic telemetry + dry-run leasing, 0 broadcasts
    //   - Armed (`SUI_MEV_LIVE_ARMED=1`): parallel wave-0 dispatch capped by `SUI_MEV_MAX_PARALLEL_LANES`
    // -------------------------------------------------------------------------
    if (config.optimizerEnabled) {
      report.optimizerEnabled = true;
      report.maxParallelLanes = config.maxParallelLanes;

      const bidQualified = [];
      let congestionRejectedCount = 0;
      let budgetRejectedCount = 0;

      for (let i = 0; i < profitableCandidates.length; i += 1) {
        const cand = profitableCandidates[i];
        const oppId = typeof cand.item.entry.id === 'string' && cand.item.entry.id.trim()
          ? cand.item.entry.id.trim()
          : (typeof cand.item.entry.routeId === 'string' && cand.item.entry.routeId.trim()
            ? cand.item.entry.routeId.trim()
            : `sui_opt_${head.seq.toString()}_${cand.item.index + 1}`);

        if (cand.grossGasMist > config.maxGasBudgetMist) {
          budgetRejectedCount += 1;
          refuse(report, 'SIMULATED_GAS_ABOVE_BUDGET');
          optimizerRejections.push({ index: cand.item.index, id: oppId, reason: 'SIMULATED_GAS_ABOVE_BUDGET' });
          continue;
        }

        const bidInfo = competitiveGasBid(gasPrice, cand, config);
        if (bidInfo.congestionFloorMist > 0n && !bidInfo.clearsCongestionFloor) {
          congestionRejectedCount += 1;
          refuse(report, 'CONGESTION_FLOOR_UNMET');
          optimizerRejections.push({
            index: cand.item.index,
            id: oppId,
            reason: 'CONGESTION_FLOOR_UNMET',
            congestionFloorMist: bidInfo.congestionFloorMist,
            maxAffordablePrice: bidInfo.maxAffordablePrice,
          });
          continue;
        }
        if (!bidInfo.affordable) {
          const failReason = bidInfo.reason === 'CONGESTION_FLOOR_EXCEEDS_PROFIT_OR_CAP'
            ? 'CONGESTION_FLOOR_UNMET'
            : (bidInfo.reason === 'GAS_ABOVE_BUDGET' ? 'SIMULATED_GAS_ABOVE_BUDGET' : bidInfo.reason);
          if (failReason === 'CONGESTION_FLOOR_UNMET') congestionRejectedCount += 1;
          if (failReason === 'SIMULATED_GAS_ABOVE_BUDGET') budgetRejectedCount += 1;
          refuse(report, failReason);
          optimizerRejections.push({ index: cand.item.index, id: oppId, reason: failReason });
          continue;
        }

        const rawReqBudget = cand.item.entry.gasBudgetMist ?? cand.item.entry.requiredGasBudgetMist ?? config.maxGasBudgetMist;
        let reqBudget = exactUint(rawReqBudget, 'opportunity gas budget', 1n, config.maxGasBudgetMist);
        if (reqBudget < bidInfo.projectedGrossGasMist) reqBudget = bidInfo.projectedGrossGasMist;
        if (reqBudget > config.maxGasBudgetMist) {
          budgetRejectedCount += 1;
          refuse(report, 'SIMULATED_GAS_ABOVE_BUDGET');
          optimizerRejections.push({ index: cand.item.index, id: oppId, reason: 'SIMULATED_GAS_ABOVE_BUDGET' });
          continue;
        }

        // Admitted by `admitCandidateObjects` (the pool's rule) before simulation: passed on unchanged.
        const { sharedObjects, ownedObjects } = cand.item;

        bidQualified.push({
          id: oppId,
          netProfitMist: bidInfo.projectedNetProfitMist,
          requiredGasBudgetMist: reqBudget,
          sharedObjects,
          ownedObjects,
          ptb: cand.item.ptb,
          cand,
          bidInfo,
          optimization: cand.optimization,
        });
      }

      if (bidQualified.length === 0) {
        report.optimizerWaves = [];
        report.scheduledBatches = [];
        report.optimizerSummary = {
          evaluatedCount: optimizerEvaluatedCount,
          profitableCount: 0,
          rejectedCount: report.rejected,
          congestionRejectedCount,
          budgetRejectedCount,
          ptbBytesRejectedCount,
          compiledFromOptimizerCount,
          waveCount: 0,
          wave0ScheduledCount: 0,
          deferredCount: 0,
          distinctGasCoinsUsed: 0,
          disjointMutableSharedVerified: true,
          rejections: optimizerRejections,
        };
        if (congestionRejectedCount > 0 && budgetRejectedCount === 0) {
          return finalizeMetrics('CONGESTION_FLOOR_UNMET');
        }
        if (budgetRejectedCount > 0 && congestionRejectedCount === 0) {
          return finalizeMetrics('SIMULATED_GAS_ABOVE_BUDGET');
        }
        return finalizeMetrics(report.reason);
      }

      if (!activeGasPool) {
        report.optimizerWaves = [];
        report.scheduledBatches = [];
        return finalizeMetrics(config.liveArmed ? 'GAS_COINS_UNAVAILABLE' : report.reason);
      }

      // Sync active durable quarantines from `coin_quarantines.json` into `activeGasPool` & scheduler
      // so quarantined coins are NEVER scheduled and NEVER counted toward the 1.00 SUI spendable reserve floor.
      const activeQuarantinedIds = new Set(breaker.quarantines(epochMs(now())).map((entry) => entry.coinId));
      activeGasPool.resyncCoins([], activeQuarantinedIds);

      // P1-2: When armed, strictly cap parallel Wave-0 broadcast concurrency to the remaining
      // 3-unresolved breaker budget (`min(maxParallelLanes, max(0, 3 - unresolved))`) so a single
      // wave can NEVER exceed the 3-unresolved HALT cap! Disarmed planning keeps full N=16 telemetry.
      let effectiveMaxLanes = config.maxParallelLanes;
      if (config.liveArmed) {
        const preWaveBreaker = breaker.status(now());
        if (preWaveBreaker.blocked) return finalizeMetrics(preWaveBreaker.reason);
        const currentUnresolved = Number.isInteger(preWaveBreaker.unresolved) ? preWaveBreaker.unresolved : 0;
        const maxAllowedUnresolved = Number.isInteger(preWaveBreaker.maxUnresolved)
          ? preWaveBreaker.maxUnresolved
          : MAX_CONSECUTIVE_UNRESOLVED;
        const remainingBreakerBudget = Math.max(0, maxAllowedUnresolved - currentUnresolved);
        effectiveMaxLanes = Math.min(config.maxParallelLanes, remainingBreakerBudget);
        if (effectiveMaxLanes <= 0) return finalizeMetrics('BREAKER_TRIPPED');
      }

      const schedule = scheduleParallelGasCoinLanes({
        opportunities: bidQualified,
        gasPool: activeGasPool,
        quarantinedCoinIds: [...activeQuarantinedIds],
        minNetProfitMist: config.minNetProfitMist,
        minPoolReserveMist: SUI_MIN_POOL_GAS_RESERVE_MIST,
        defaultGasBudgetMist: config.maxGasBudgetMist,
        maxLanes: effectiveMaxLanes,
      });

      if (!schedule.disjointMutableSharedVerified) {
        return finalizeMetrics('PARALLEL_SCHEDULE_DISJOINT_FAILED');
      }
      // An opportunity the scheduler itself refused is a rejected candidate with the scheduler's reason.
      for (const r of schedule.rejected ?? []) {
        refuse(report, r.reason ?? 'SCHEDULER_REJECTED');
        optimizerRejections.push({ index: bidQualified[r.index]?.cand.item.index ?? r.index, id: r.id, reason: r.reason });
      }

      const formatWaveLanes = (waveScheduled) => waveScheduled.map((s) => ({
        laneIndex: s.laneIndex,
        id: s.id,
        gasCoinId: s.gasCoinId,
        gasCoinVersion: s.gasCoinVersion,
        netProfitMist: s.netProfitMist,
        requiredGasBudgetMist: s.requiredGasBudgetMist,
        mutableSharedObjectIds: s.mutableSharedObjectIds,
        readonlySharedObjectIds: s.readonlySharedObjectIds,
        ownedObjectIds: s.ownedObjectIds,
        lenderSource: s.opportunity.optimization?.source ?? null,
        lenderPoolId: s.opportunity.optimization?.poolId ?? null,
        borrowAmount: s.opportunity.optimization?.borrowAmount ?? null,
        flashFee: s.opportunity.optimization?.flashFee ?? null,
        splitExecutionUsed: s.opportunity.optimization?.splitExecutionUsed === true,
        bidGasPrice: s.opportunity.bidInfo.gasPrice,
        congestionFloorMist: s.opportunity.bidInfo.congestionFloorMist,
      }));

      report.optimizerWaves = schedule.waves.map((wave) => ({
        waveIndex: wave.waveIndex,
        waveNumber: wave.waveIndex + 1,
        scheduledCount: wave.scheduled.length,
        distinctGasCoinsUsed: wave.distinctGasCoinsUsed,
        totalNetProfitMist: wave.totalNetProfitMist,
        lanes: formatWaveLanes(wave.scheduled),
      }));

      report.scheduledBatches = schedule.waves.map((wave) => ({
        batchIndex: wave.waveIndex,
        waveIndex: wave.waveIndex,
        waveNumber: wave.waveIndex + 1,
        dispatchEligible: wave.waveIndex === 0,
        dispatched: false,
        scheduledCount: wave.scheduled.length,
        distinctGasCoinsUsed: wave.distinctGasCoinsUsed,
        totalNetProfitMist: wave.totalNetProfitMist,
        lanes: formatWaveLanes(wave.scheduled),
        ...(wave.waveIndex === 0 && schedule.deferred.length > 0 ? { deferredFromWave0: schedule.deferred } : {}),
      }));

      report.optimizerSummary = {
        evaluatedCount: optimizerEvaluatedCount,
        profitableCount: bidQualified.length,
        rejectedCount: report.rejected,
        congestionRejectedCount,
        budgetRejectedCount,
        ptbBytesRejectedCount,
        compiledFromOptimizerCount,
        armedWaveLaneCap: config.liveArmed ? effectiveMaxLanes : null,
        waveCount: schedule.waves.length,
        wave0ScheduledCount: schedule.scheduledCount,
        deferredCount: schedule.deferredCount,
        distinctGasCoinsUsed: schedule.distinctGasCoinsUsed,
        disjointMutableSharedVerified: schedule.disjointMutableSharedVerified,
        totalPoolBalanceMist: schedule.totalPoolBalanceMist,
        spendablePoolBalanceMist: schedule.spendablePoolBalanceMist,
        minPoolReserveMist: schedule.minPoolReserveMist,
        quarantinedCoinCount: activeQuarantinedIds.size,
        totalScheduledNetProfitMist: schedule.totalScheduledNetProfitMist,
        deferred: schedule.deferred,
        rejections: optimizerRejections,
      };

      if (schedule.scheduledCount === 0) {
        const deferredReasons = [...new Set(schedule.deferred.map((d) => d.reason))];
        if (deferredReasons.length > 0) report.gasPoolRejected = deferredReasons;
        report.gasPoolStatus = activeGasPool.poolStatus();
        if (config.liveArmed) return finalizeMetrics('GAS_POOL_REJECTED');
        return finalizeMetrics(report.reason);
      }

      // Disarmed (`SUI_MEV_LIVE_ARMED=0`): deterministic multi-wave telemetry + dry-run gas coin
      // reservation/release verification, strictly ZERO signing and ZERO broadcasting!
      if (!config.liveArmed) {
        const leasesSummary = [];
        const currentTick = ++tickSeq;
        const wave0 = schedule.scheduled.slice(0, effectiveMaxLanes);

        for (let i = 0; i < wave0.length; i += 1) {
          const lane = wave0[i];
          const opp = lane.opportunity;
          const dryPtbId = `sui_opt_dryrun_${head.seq.toString()}_${currentTick}_w0_l${lane.laneIndex}`;
          const lease = reserveDryRun(report, {
            ptbId: dryPtbId,
            requiredGasBudgetMist: lane.requiredGasBudgetMist,
            ownedObjects: opp.ownedObjects,
            sharedObjects: opp.sharedObjects,
            nowMs: epochMs(now()),
            checkpointTsMs: head.timestamp,
            maxCheckpointAgeMs: config.maxAgeMs,
          });
          if (!lease.reserved) continue;
          const gasPoolLease = {
            ptbId: dryPtbId,
            laneIndex: lane.laneIndex,
            leasedGasCoinId: lease.leasedGasCoinId,
            leasedGasCoinVersion: lease.leasedGasCoinVersion,
          };
          leasesSummary.push(gasPoolLease);
          if (report.optimizerWaves[0]?.lanes[i]) {
            report.optimizerWaves[0].lanes[i].scheduledGasCoinId = report.optimizerWaves[0].lanes[i].gasCoinId;
            report.optimizerWaves[0].lanes[i].gasCoinId = lease.leasedGasCoinId;
            report.optimizerWaves[0].lanes[i].gasCoinVersion = lease.leasedGasCoinVersion;
          }
          if (report.scheduledBatches[0]?.lanes[i]) {
            report.scheduledBatches[0].lanes[i].scheduledGasCoinId = report.scheduledBatches[0].lanes[i].gasCoinId;
            report.scheduledBatches[0].lanes[i].gasCoinId = lease.leasedGasCoinId;
            report.scheduledBatches[0].lanes[i].gasCoinVersion = lease.leasedGasCoinVersion;
          }
          report.profitable += 1;
          report.latestQuote = {
            grossEdgeMist: opp.cand.grossEdgeMist,
            gasMist: opp.bidInfo.projectedGrossGasMist,
            directNetMist: opp.bidInfo.projectedNetProfitMist,
            referenceGasPrice: gasPrice,
            bidGasPrice: opp.bidInfo.gasPrice.toString(),
            ...(opp.bidInfo.congestionFloorMist > 0n ? { congestionFloorMist: opp.bidInfo.congestionFloorMist.toString() } : {}),
            ...(opp.optimization
              ? {
                lenderSource: opp.optimization.source,
                borrowAmount: opp.optimization.borrowAmount.toString(),
                flashFee: opp.optimization.flashFee.toString(),
                splitExecutionUsed: opp.optimization.splitExecutionUsed,
              }
              : {}),
            gasPoolLease,
          };
        }

        if (leasesSummary.length > 0) {
          report.gasPoolLeases = leasesSummary;
          releaseDryRunLeases(report);
        }
        return finalizeMetrics(report.reason);
      }

      // Armed (`SUI_MEV_LIVE_ARMED=1`): re-check breaker / HALT / GLOBAL_HALT gate before ANY wave dispatch.
      const preDispatchBlocked = gate();
      if (preDispatchBlocked) return finalizeMetrics(preDispatchBlocked);

      const currentTick = ++tickSeq;
      const wave0 = schedule.scheduled.slice(0, effectiveMaxLanes);
      const waveConcurrency = Math.min(effectiveMaxLanes, wave0.length);
      const waveBreaker = !usingInjectedSeam && wave0.length > 1
        ? createWavePreservingBreaker(breaker)
        : breaker;

      const waveDispatches = await mapWithConcurrency(wave0, waveConcurrency, async (lane) => {
        const opp = lane.opportunity;
        const lanePending = lane.laneIndex === 0
          ? pending
          : join(config.stateDir, `submission_pending.lane_${lane.laneIndex}`);
        const laneBlocked = gateForLane(lanePending);
        if (laneBlocked) {
          return {
            laneIndex: lane.laneIndex,
            id: lane.id,
            ptbId: null,
            gasCoinId: null,
            scheduledGasCoinId: lane.gasCoinId,
            gasPrice: opp.bidInfo.gasPrice.toString(),
            dispatched: false,
            reason: laneBlocked,
            submitted: 0,
            rejected: 0,
            netProfitMist: lane.netProfitMist,
            lenderSource: opp.optimization?.source ?? null,
            borrowAmount: opp.optimization?.borrowAmount ?? null,
            splitExecutionUsed: opp.optimization?.splitExecutionUsed === true,
            lastSubmission: null,
            gasPoolStatus: null,
            gasPoolRejected: null,
          };
        }

        if (seamRequiresCompiledPtb && (!opp.cand.item.ptb || typeof opp.cand.item.bytes !== 'string')) {
          return {
            laneIndex: lane.laneIndex,
            id: lane.id,
            ptbId: null,
            gasCoinId: null,
            scheduledGasCoinId: lane.gasCoinId,
            gasPrice: opp.bidInfo.gasPrice.toString(),
            dispatched: false,
            reason: 'PTB_BYTES_REQUIRED',
            submitted: 0,
            rejected: 1,
            netProfitMist: lane.netProfitMist,
            lenderSource: opp.optimization?.source ?? null,
            borrowAmount: opp.optimization?.borrowAmount ?? null,
            splitExecutionUsed: opp.optimization?.splitExecutionUsed === true,
            lastSubmission: null,
            gasPoolStatus: null,
            gasPoolRejected: null,
          };
        }

        const ptbId = `sui_wave0_${head.seq.toString()}_${currentTick}_l${lane.laneIndex}`;
        const laneReport = {
          rejected: 0,
          submitted: 0,
          lastSubmission: null,
          gasPoolStatus: null,
          gasPoolRejected: null,
        };
        // P2-6: Capture the ACTUAL gas coin leased by `createPtbSubmissionSeam` via `activeGasPool.reservePtb`.
        let actualLeasedGasCoinId = null;
        let actualLeasedGasCoinVersion = null;
        const laneGasPool = createLeaseObserverGasPool((leaseRes) => {
          actualLeasedGasCoinId = leaseRes.leasedGasCoinId;
          actualLeasedGasCoinVersion = leaseRes.leasedGasCoinVersion;
        });
        const laneSeam = usingInjectedSeam
          ? submissionSeam
          : buildDefaultSubmissionSeam(lanePending, () => gateForLane(lanePending), {
            laneBreaker: waveBreaker,
            laneGasPool,
          });

        const rawOutcome = await laneSeam.submit({
          row: {
            seq: opp.cand.item.seq,
            oracleMs: opp.cand.item.oracleMs,
            ptb: opp.cand.item.ptb,
            valuation: opp.cand.item.entry.valuation,
            ownedObjects: opp.ownedObjects,
            sharedObjects: opp.sharedObjects,
          },
          bytes: opp.cand.item.bytes,
          gasPrice: opp.bidInfo.gasPrice,
          head,
          headFetchedAtMs,
          report: laneReport,
          ptbId,
          laneIndex: lane.laneIndex,
          waveIndex: 0,
          gasCoinId: lane.gasCoinId,
          gasCoinVersion: lane.gasCoinVersion,
          gasCoinDigest: lane.gasCoinDigest,
          gasCoinBalanceMist: lane.gasCoinBalanceMist,
          opportunityId: lane.id,
          optimization: opp.optimization,
          bidInfo: opp.bidInfo,
        });

        const reason = typeof rawOutcome === 'string'
          ? rawOutcome
          : (typeof rawOutcome?.reason === 'string'
            ? rawOutcome.reason
            : (rawOutcome?.ok === true ? 'SUBMISSION_CONFIRMED' : 'SUBMISSION_FAILED'));
        let submitted = laneReport.submitted;
        if (usingInjectedSeam && submitted === 0 && (reason === 'SUBMISSION_CONFIRMED' || reason === 'SUBMISSION_REVERTED')) {
          submitted = 1;
        }
        const reportedGasCoinId = !usingInjectedSeam
          ? actualLeasedGasCoinId
          : (typeof rawOutcome?.gasCoinId === 'string'
            ? rawOutcome.gasCoinId
            : (typeof laneReport.leasedGasCoinId === 'string' ? laneReport.leasedGasCoinId : lane.gasCoinId));
        return {
          laneIndex: lane.laneIndex,
          id: lane.id,
          ptbId,
          gasCoinId: reportedGasCoinId,
          gasCoinVersion: !usingInjectedSeam ? actualLeasedGasCoinVersion : lane.gasCoinVersion,
          scheduledGasCoinId: lane.gasCoinId,
          gasPrice: opp.bidInfo.gasPrice.toString(),
          dispatched: true,
          reason,
          submitted,
          rejected: laneReport.rejected,
          netProfitMist: lane.netProfitMist,
          lenderSource: opp.optimization?.source ?? null,
          borrowAmount: opp.optimization?.borrowAmount ?? null,
          splitExecutionUsed: opp.optimization?.splitExecutionUsed === true,
          lastSubmission: laneReport.lastSubmission,
          gasPoolStatus: laneReport.gasPoolStatus,
          gasPoolRejected: laneReport.gasPoolRejected,
        };
      });

      // P1-2: Only clear `state.unresolved` after a multi-lane wave when ZERO lanes remained ambiguous/pending
      // and at least one lane definitively settled on chain.
      if (!usingInjectedSeam && wave0.length > 1) {
        const waveHasAmbiguous = waveDispatches.some((d) => d.reason === 'SUBMISSION_RECONCILIATION_REQUIRED') ||
          listPendingFiles().length > 0;
        const waveSettledAny = waveDispatches.some(
          (d) => d.reason === 'SUBMISSION_CONFIRMED' || d.reason === 'SUBMISSION_REVERTED',
        );
        if (!waveHasAmbiguous && waveSettledAny && typeof breaker.clearUnresolvedOnCleanWave === 'function') {
          breaker.clearUnresolvedOnCleanWave(now());
        }
      }

      report.waveDispatches = waveDispatches;
      if (report.optimizerWaves.length > 0) {
        for (const d of waveDispatches) {
          const optLane = report.optimizerWaves[0].lanes.find((l) => l.laneIndex === d.laneIndex);
          if (optLane && d.dispatched && d.gasCoinId) {
            optLane.scheduledGasCoinId = optLane.gasCoinId;
            optLane.gasCoinId = d.gasCoinId;
            if (d.gasCoinVersion != null) optLane.gasCoinVersion = d.gasCoinVersion;
          }
        }
      }
      if (report.scheduledBatches.length > 0) {
        report.scheduledBatches[0].dispatched = waveDispatches.some((d) => d.dispatched);
        report.scheduledBatches[0].dispatches = waveDispatches;
        for (const d of waveDispatches) {
          const batchLane = report.scheduledBatches[0].lanes.find((l) => l.laneIndex === d.laneIndex);
          if (batchLane && d.dispatched && d.gasCoinId) {
            batchLane.scheduledGasCoinId = batchLane.gasCoinId;
            batchLane.gasCoinId = d.gasCoinId;
            if (d.gasCoinVersion != null) batchLane.gasCoinVersion = d.gasCoinVersion;
          }
        }
      }

      for (const d of waveDispatches) {
        report.submitted += d.submitted;
        report.rejected += d.rejected;
        if (d.lastSubmission) report.lastSubmission = d.lastSubmission;
        if (d.gasPoolStatus) report.gasPoolStatus = d.gasPoolStatus;
        if (d.gasPoolRejected) report.gasPoolRejected = d.gasPoolRejected;
      }

      const dispatchedLanes = waveDispatches.filter((d) => d.dispatched);
      const lead = wave0[0];
      report.profitable += dispatchedLanes.length;
      if (dispatchedLanes.length > 0) {
        report.latestQuote = {
          grossEdgeMist: lead.opportunity.cand.grossEdgeMist,
          gasMist: lead.opportunity.bidInfo.projectedGrossGasMist,
          directNetMist: lead.opportunity.bidInfo.projectedNetProfitMist,
          referenceGasPrice: gasPrice,
          bidGasPrice: lead.opportunity.bidInfo.gasPrice.toString(),
          ...(lead.opportunity.bidInfo.congestionFloorMist > 0n
            ? { congestionFloorMist: lead.opportunity.bidInfo.congestionFloorMist.toString() }
            : {}),
          ...(lead.opportunity.optimization
            ? {
              lenderSource: lead.opportunity.optimization.source,
              borrowAmount: lead.opportunity.optimization.borrowAmount.toString(),
              flashFee: lead.opportunity.optimization.flashFee.toString(),
              splitExecutionUsed: lead.opportunity.optimization.splitExecutionUsed,
            }
            : {}),
        };
      }
      if (!report.gasPoolStatus && activeGasPool) report.gasPoolStatus = activeGasPool.poolStatus();

      const faultOutcome = waveDispatches.find((d) => d.reason === 'BREAKER_STATE_ERROR' || d.reason === 'HALT_WRITE_FAILED');
      if (faultOutcome) return finalizeMetrics(faultOutcome.reason);
      const reconOutcome = waveDispatches.find((d) => d.reason === 'SUBMISSION_RECONCILIATION_REQUIRED');
      if (reconOutcome) return finalizeMetrics(reconOutcome.reason);
      const confirmed = waveDispatches.some((d) => d.reason === 'SUBMISSION_CONFIRMED');
      if (confirmed) return finalizeMetrics('SUBMISSION_CONFIRMED');
      const reverted = waveDispatches.some((d) => d.reason === 'SUBMISSION_REVERTED');
      if (reverted) return finalizeMetrics('SUBMISSION_REVERTED');
      return finalizeMetrics(waveDispatches[0]?.reason ?? 'SCAN_COMPLETE');
    }

    // -------------------------------------------------------------------------
    // Dry-Run Path: Parallel N=16 Gas Coin Leasing Across All Profitable PTBs
    //   - Enforces zero double-spend, owned-object equivocation mutex, and 1.00 SUI floor
    //   - Releases all dry-run leases cleanly at end of tick (activeLeases === 0)
    // -------------------------------------------------------------------------
    if (!config.liveArmed) {
      const leasesSummary = [];
      const currentTick = ++tickSeq;

      for (let i = 0; i < profitableCandidates.length; i += 1) {
        const { item, grossEdgeMist, quote } = profitableCandidates[i];
        const dryPtbId = `sui_dryrun_${head.seq.toString()}_${currentTick}_${i + 1}`;
        let gasPoolLease = null;
        if (activeGasPool) {
          const leaseBudget = quote.gasMist > 0n ? quote.gasMist : config.maxGasBudgetMist;
          const lease = reserveDryRun(report, {
            ptbId: dryPtbId,
            requiredGasBudgetMist: leaseBudget,
            ownedObjects: item.ownedObjects,
            sharedObjects: item.sharedObjects,
            nowMs: epochMs(now()),
            checkpointTsMs: head.timestamp,
            maxCheckpointAgeMs: config.maxAgeMs,
          });
          if (!lease.reserved) continue;
          gasPoolLease = {
            ptbId: dryPtbId,
            leasedGasCoinId: lease.leasedGasCoinId,
            leasedGasCoinVersion: lease.leasedGasCoinVersion,
          };
          leasesSummary.push(gasPoolLease);
        }
        report.profitable += 1;
        report.latestQuote = {
          grossEdgeMist,
          gasMist: quote.gasMist,
          directNetMist: quote.directNetMist,
          ...(gasPoolLease ? { gasPoolLease } : {}),
        };
      }

      if (leasesSummary.length > 0) {
        report.gasPoolLeases = leasesSummary;
        releaseDryRunLeases(report);
      }
      return finalizeMetrics(report.reason);
    }

    // -------------------------------------------------------------------------
    // Armed Programmatic Seam Path (Lane B Promotion Seam):
    //   Select highest directNetMist candidate and execute via submissionSeam
    // -------------------------------------------------------------------------
    profitableCandidates.sort((a, b) => {
      if (a.quote.directNetMist !== b.quote.directNetMist) {
        return a.quote.directNetMist > b.quote.directNetMist ? -1 : 1;
      }
      return a.item.index - b.item.index;
    });

    const winner = profitableCandidates[0];
    report.profitable += 1;
    report.latestQuote = {
      grossEdgeMist: winner.grossEdgeMist,
      gasMist: winner.quote.gasMist,
      directNetMist: winner.quote.directNetMist,
    };

    // Sui VM checks gross charged gas (computationCost + storageCost) against gasBudget BEFORE storageRebate is refunded.
    if (winner.grossGasMist > config.maxGasBudgetMist) {
      return finalizeMetrics('SIMULATED_GAS_ABOVE_BUDGET');
    }

    const bidInfo = competitiveGasBid(gasPrice, winner, config);
    const bid = bidInfo.gasPrice;
    report.latestQuote.referenceGasPrice = gasPrice;
    report.latestQuote.bidGasPrice = bid.toString();
    if (bidInfo.congestionFloorMist > 0n) {
      report.latestQuote.congestionFloorMist = bidInfo.congestionFloorMist.toString();
      if (!bidInfo.clearsCongestionFloor) {
        return finalizeMetrics('CONGESTION_FLOOR_UNMET');
      }
    }
    const ptbId = `sui_seam_${head.seq.toString()}_${++tickSeq}`;
    const outcomeReason = await submissionSeam.submit({
      row: {
        seq: winner.item.seq,
        oracleMs: winner.item.oracleMs,
        ptb: winner.item.ptb,
        valuation: winner.item.entry.valuation,
        ownedObjects: winner.item.ownedObjects,
        sharedObjects: winner.item.sharedObjects,
      },
      bytes: winner.item.bytes,
      gasPrice: bid,
      head,
      headFetchedAtMs,
      report,
      ptbId,
    });
    return finalizeMetrics(outcomeReason);
  }

  /**
   * ALWAYS reconciles `submission_pending` AND ALL `submission_pending.lane_*` files in strict
   * numeric lane order regardless of `config.optimizerEnabled` (P0-1 + P1-2). Preserves
   * `state.unresolved` across concurrent wave lanes so a single confirmed sibling lane can NEVER
   * erase unresolved outcomes from the same wave!
   */
  async function reconcile() {
    try {
      const pendingFiles = listPendingFiles();
      if (pendingFiles.length === 0) {
        pendingWaveHadUnresolved = false;
        if (usingInjectedSeam && typeof submissionSeam.reconcilePending === 'function') {
          return await submissionSeam.reconcilePending();
        }
        return Object.freeze({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' });
      }
      if (pendingFiles.length === 1 && pendingFiles[0] === pending && !pendingWaveHadUnresolved) {
        const singleRes = typeof submissionSeam.reconcilePending === 'function'
          ? await submissionSeam.reconcilePending()
          : Object.freeze({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' });
        if (singleRes?.reason === 'RECONCILED_EXPIRED_QUARANTINED') {
          activeGasPool?.resyncCoins([], new Set(breaker.quarantines(epochMs(now())).map((e) => e.coinId)));
        }
        return singleRes;
      }

      const reconcileSigner = signer ?? (
        usingInjectedSeam && typeof ptbSubmissionSeam.reconcilePending === 'function'
          ? { reconcilePending: (fp, p) => ptbSubmissionSeam.reconcilePending(fp, p) }
          : undefined
      );
      const preserveWaveUnresolved = pendingFiles.length > 1 || pendingWaveHadUnresolved;
      const laneBreaker = preserveWaveUnresolved ? createWavePreservingBreaker(breaker) : breaker;

      let firstKeep = null;
      let firstUnresolved = null;
      let firstCleared = null;
      let anyKeep = false;
      let anyUnresolved = false;
      let anyCleared = false;

      for (const laneFile of pendingFiles) {
        const laneSeam = buildDefaultSubmissionSeam(laneFile, () => gateForLane(laneFile), {
          laneBreaker,
          laneSigner: reconcileSigner,
        });
        const res = await laneSeam.reconcilePending();
        if (res.action === 'KEEP') {
          anyKeep = true;
          firstKeep ??= res;
        } else if (res.action === 'CLEARED') {
          anyCleared = true;
          firstCleared ??= res;
          if (res.reason === 'RECONCILED_EXPIRED_QUARANTINED') {
            anyUnresolved = true;
            firstUnresolved ??= res;
          }
        }
      }

      if (anyUnresolved) {
        activeGasPool?.resyncCoins([], new Set(breaker.quarantines(epochMs(now())).map((e) => e.coinId)));
      }
      if (anyKeep && anyUnresolved) {
        pendingWaveHadUnresolved = true;
      } else if (!anyKeep) {
        if (preserveWaveUnresolved && !anyUnresolved && !pendingWaveHadUnresolved && anyCleared &&
            typeof breaker.clearUnresolvedOnCleanWave === 'function') {
          breaker.clearUnresolvedOnCleanWave(now());
        }
        pendingWaveHadUnresolved = false;
      }

      if (anyKeep) return firstKeep;
      if (anyUnresolved) return firstUnresolved;
      return firstCleared ?? Object.freeze({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' });
    } catch {
      return Object.freeze({ action: 'KEEP', reason: 'RECONCILE_FAILED_CLOSED' });
    }
  }

  async function tickOnce() {
    const report = status();
    const soakStartNs = process.hrtime.bigint();
    // Reconcile any ambiguous `submission_pending` lock on every tick (never blindly resend).
    const rec = await reconcile();
    if (rec.action !== 'NONE') report.pendingReconciliation = rec;
    try { report.reason = await scan(report); } catch { report.reason = 'SCAN_FAILED_CLOSED'; } finally { releaseDryRunLeases(report); }
    Object.assign(report, gasTelemetry.fields());
    if (liveSignerWired) {
      try { report.liveSigner = signer.describe(); } catch { report.liveSigner = { error: 'LIVE_SIGNER_DESCRIBE_FAILED' }; }
    }
    if (producer) {
      try { report.producer = producer.describe(); } catch { report.producer = { error: 'PRODUCER_DESCRIBE_FAILED' }; }
    }
    const failedClosed = report.reason === 'SCAN_FAILED_CLOSED';
    soakMetrics.recordCycle({
      latencyMs: elapsedMs(soakStartNs),
      opportunities: report.profitable,
      profit: typeof report.latestQuote?.directNetMist === 'bigint' ? { baseUnits: report.latestQuote.directNetMist, unit: 'mist' } : null,
      rpcOk: failedClosed ? false : report.rttMetrics?.totalRtts > 0 ? true : null,
      rpcCalls: report.rttMetrics?.totalRtts,
      errors: failedClosed ? ['SCAN_FAILED_CLOSED'] : [],
    });
    report.soakMetrics = soakMetrics.snapshot();
    try {
      mkdirSync(config.stateDir, { recursive: true });
      writeStatus(config.stateDir, report);
    } catch (err) {
      telemetryFault = true;
      report.reason = 'TELEMETRY_WRITE_FAILED';
      soakMetrics.recordError(errorClass(err, 'TELEMETRY_WRITE_FAILED'));
    }
    return report;
  }

  function tick() {
    inFlight ??= tickOnce().finally(() => { inFlight = undefined; });
    return inFlight;
  }

  async function startStream({ onReport = null, gate = null, set = null } = {}) {
    streamStopped = false;
    if (typeof rpc.onCheckpoint === 'function' && !unsubscribeStream) {
      // W68: with a push gate, each checkpoint is a WAKE-UP only (round 4: no verification, no watermark; the tick reads
      // its own checkpoint). Wakes are coalesced latest-wins: a checkpoint landing mid-tick queues exactly one follow-up
      // tick, and with a trigger set the wake-driven ticks are spaced at least its minWakeSpacingMs apart. An exact
      // repeat (same sequence + digest) is skipped. Without a gate the original one-tick-per-checkpoint path is unchanged.
      const takeWake = set
        ? async () => Object.keys(await set.takeWakes()).length > 0
        : async () => gate.take() !== null;
      let streamQueued = false;
      const report = (rep) => {
        if (typeof onReport !== 'function' || !rep) return;
        try { onReport(rep); } catch { /* isolate callback errors */ }
      };
      const kick = () => {
        if (streamStopped) return;
        if (streamRun) {
          streamQueued = true;
          return;
        }
        const run = (async () => {
          do {
            streamQueued = false;
            try {
              if (streamStopped) break;
              if (!(await takeWake()) || streamStopped) continue; // stopped during the wake spacing: no tick
              report(await tick());
            } catch { /* tick() records its own failures */ }
          } while (streamQueued && !streamStopped);
        })().finally(() => { if (streamRun === run) streamRun = null; });
        streamRun = run;
      };
      unsubscribeStream = rpc.onCheckpoint((header) => {
        if (streamStopped) return;
        if (gate) {
          if (gate.offer({ seq: header?.seq, timestampMs: header?.timestampNum ?? null, hash: header?.digest ?? null })) {
            set?.notePush?.();
            kick();
          }
          return;
        }
        const run = tick();
        if (typeof onReport === 'function') {
          run.then((rep) => {
            try { onReport(rep); } catch { /* isolate callback errors */ }
          }).catch(() => {});
        }
      });
    }
    if (typeof rpc.startStream === 'function') {
      await rpc.startStream();
    }
  }

  /**
   * W68 round 6 (Gemini P1, finding 1): stop new wakes synchronously, stop the transport stream, then await the in-flight
   * wake run and tick, so the armed caller releases the signer lock only after the active tick is done.
   */
  async function stopStream() {
    streamStopped = true;
    if (unsubscribeStream) {
      unsubscribeStream();
      unsubscribeStream = null;
    }
    if (typeof rpc.stopStream === 'function') {
      await rpc.stopStream();
    }
    while (streamRun || inFlight) {
      try { await (streamRun ?? inFlight); } catch { /* tick() records its own failures */ }
    }
  }

  function close() {
    if (liveSignerWired) signer.close?.();
  }

  return Object.freeze({
    tick,
    warmup,
    reconcilePending: reconcile,
    startStream,
    stopStream,
    close,
    /** W68: embed the stream's push-trigger health in keeper_status.json (soakMetrics.pushTrigger). */
    attachPushTrigger: (fn) => soakMetrics.attachPushTrigger?.(fn),
    get gasPool() { return activeGasPool; },
    gasPriceCache,
    gasTelemetry,
    producer,
    get liveBroadcastCapable() { return liveBroadcastCapableNow(); },
  });
}

export {
  SuiGasCoinPoolN16,
  SUI_MIN_POOL_GAS_RESERVE_MIST,
  SUI_DEFAULT_POOL_SIZE,
  SUI_DEFAULT_FINALITY_MS,
  SUI_FLASHLOAN_LENDERS,
  SUI_SNAPSHOT_DECODER_SCHEMA,
  SUI_SNAPSHOT_DECODER_LIVE_BROADCAST_CAPABLE,
  assertReadOnlyGraphqlQuery,
  assertReadOnlyRpcMethod,
  assertReadOnlyRpcRequest,
  computeCongestionAwareGasBid,
  decodeClmmPoolSnapshot,
  decodeDeepBookV3PoolSnapshot,
  decodeFlashloanLenderSnapshot,
  decodeSuiPoolSnapshot,
  fetchReadOnlySuiObjects,
  normalizeCanonicalSuiObjectId,
  optimizeSplitExecution,
  optimizeSuiFlashloan,
  quoteMultiHopCycle,
  quoteSuiClmmSwap,
  scheduleParallelGasCoinLanes,
  enforceDisarmedCli,
  createDisarmedLaneASigner,
  DISARMED_EXIT_CODE,
  LIVE_BROADCAST_CAPABLE,
  LANE_B_PROMOTION_REQUIRED,
};

/**
 * Wave 42-C — Dry-run PTB scheduler wired directly to `gas_coin_pool_n16.mjs` (`N=16` owned gas-coin pool).
 * Guarantees strict lease/release mutex isolation (zero equivocation locks) and enforces the mandatory
 * `>= 1.00 SUI` (`1_000_000_000n` MIST) pool gas reserve floor while remaining strictly disarmed (`SUI_MEV_LIVE_ARMED=0`).
 */
export function scheduleDryRunPtbWithGasPool({
  ptbId = 'sui_dryrun_ptb_0',
  requiredGasBudgetMist = 25_000_000n,
  ownedObjects = [],
  sharedObjects = [],
  ptbs = null,
  nowMs = 1_795_996_800_000,
  checkpointTsMs = null,
  maxCheckpointAgeMs = 2_000,
  allowSharedMutableOverlap = false,
  autoRelease = false,
  gasSpentMist = 0n,
  settled = false,
  gasPool = null,
  poolOptions = null,
  env = process.env,
} = {}) {
  assertSuiDisarmed(env);
  // Dry-run scheduler: the default pool is the explicit deterministic offline fixture.
  const pool = gasPool ?? new SuiGasCoinPoolN16({ offlineFixture: true, ...(poolOptions ?? {}), env });

  if (Array.isArray(ptbs)) {
    const batch = pool.scheduleConcurrentBatch(ptbs, {
      nowMs,
      checkpointTsMs,
      maxCheckpointAgeMs,
      env,
    });
    const releases = [];
    if (autoRelease === true) {
      for (const r of batch.results) {
        if (r.reserved) {
          releases.push(pool.releasePtb({ ptbId: r.ptbId, gasSpentMist, settled, env }));
        }
      }
    }
    return {
      schema: GAS_POOL_SCHEMA,
      runnerWired: true,
      mode: 'BATCH',
      liveArmed: false,
      liveBroadcastCapable: SUI_GAS_POOL_LIVE_BROADCAST_CAPABLE,
      broadcastsAttempted: 0,
      ...batch,
      releases,
      poolStatus: pool.poolStatus(),
      gasPool: pool,
    };
  }

  const reservation = pool.reservePtb({
    ptbId,
    requiredGasBudgetMist,
    ownedObjects,
    sharedObjects,
    nowMs,
    checkpointTsMs,
    maxCheckpointAgeMs,
    allowSharedMutableOverlap,
    env,
  });

  let release = null;
  if (reservation.reserved && autoRelease === true) {
    release = pool.releasePtb({ ptbId, gasSpentMist, settled, env });
  }

  const statusSnapshot = pool.poolStatus();
  return {
    schema: GAS_POOL_SCHEMA,
    runnerWired: true,
    mode: 'SINGLE',
    liveArmed: false,
    liveBroadcastCapable: SUI_GAS_POOL_LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    ...reservation,
    release,
    throughput: computeConcurrentPtbThroughput({
      poolSizeN: statusSnapshot.poolSizeN,
      finalityLatencyMs: pool.finalityLatencyMs,
    }),
    poolStatus: statusSnapshot,
    gasPool: pool,
  };
}

const SUI_BEAM_VENUES = Object.freeze(
  new Set(['deepbook_v3', 'cetus', 'turbos', 'aftermath', 'bluefin', 'momentum', 'spring_sui', 'haedal', 'alphafi', 'volo']),
);

function extractSuiHopDependencies(hop) {
  const poolId = hop?.poolId ?? hop?.pool?.id ?? hop?.objectId ?? hop?.id;
  if (Array.isArray(hop?.dependencies) && hop.dependencies.length > 0) {
    return hop.dependencies.map((dep) => ({
      address: dep.objectId ?? dep.address ?? dep.poolId ?? dep.id ?? poolId,
      digest: dep.digest ?? dep.objectDigest ?? dep.contentHash ?? dep.stateHash,
      dataSha256: dep.dataSha256,
      owner: dep.owner ?? hop.venue,
      missing: dep.missing === true,
      missingAt: dep.missingAt,
    }));
  }
  const digest = hop?.objectDigest ?? hop?.digest ?? hop?.contentHash;
  if (hop?.dataSha256 !== undefined || digest !== undefined) {
    return [{
      address: hop?.objectId ?? poolId,
      digest,
      dataSha256: hop?.dataSha256,
      owner: hop?.venue,
    }];
  }
  throw error('Sui hop requires native objectDigest/digest or dependencies for versioned caching');
}

function defaultSuiHopQuote(hop, amountIn) {
  // Exact DeepBook V3 CLOB lot_size / min_size quoting when orderbook levels are supplied
  if (String(hop?.venue || '').toLowerCase() === 'deepbook_v3' &&
      Array.isArray(hop?.levels) &&
      (hop.lotSize !== undefined || hop.lot_size !== undefined) &&
      (hop.minSize !== undefined || hop.min_size !== undefined)) {
    try {
      const q = quoteDeepBookV3Clob(amountIn, hop);
      return q.bookExhausted ? null : q.amountOut;
    } catch {
      return null;
    }
  }

  const spotPriceWad = toStrictBigInt(hop.spotPriceWad ?? hop.priceWad, 'hop.spotPriceWad', { min: 1n });
  const feePpm = hop.feePpm !== undefined && hop.feePpm !== null
    ? toStrictBigInt(hop.feePpm, 'hop.feePpm', { min: 0n, max: MC_FEE_PPM - 1n })
    : hop.feeBps !== undefined && hop.feeBps !== null
      ? toStrictBigInt(hop.feeBps, 'hop.feeBps', { min: 0n, max: MC_BPS - 1n }) * 100n
      : 0n;
  const liquidity = toStrictBigInt(
    hop.liquidityMist ?? hop.liquidity ?? hop.pool?.liquidity ?? 0n,
    'hop.liquidity',
    { min: 0n },
  );
  const impactCoeffWad = hop.impactCoeffWad !== undefined
    ? toStrictBigInt(hop.impactCoeffWad, 'hop.impactCoeffWad', { min: 0n })
    : MC_WAD;
  const effIn = (amountIn * (MC_FEE_PPM - feePpm)) / MC_FEE_PPM;
  if (effIn <= 0n) return 0n;
  if (impactCoeffWad === 0n) return (effIn * spotPriceWad) / MC_WAD;
  if (liquidity <= 0n) return null;
  const impactTermWad = (impactCoeffWad * effIn + liquidity - 1n) / liquidity;
  return (effIn * spotPriceWad) / (MC_WAD + impactTermWad);
}

function hopNetSpotScore(hop) {
  const spot = hop.spotPriceWad ?? hop.priceWad;
  if (spot === undefined || spot === null) return null;
  try {
    const s = toStrictBigInt(spot, 'spotPriceWad', { min: 1n });
    const feePpm = hop.feePpm !== undefined && hop.feePpm !== null
      ? toStrictBigInt(hop.feePpm, 'hop.feePpm', { min: 0n, max: MC_FEE_PPM - 1n })
      : hop.feeBps !== undefined && hop.feeBps !== null
        ? toStrictBigInt(hop.feeBps, 'hop.feeBps', { min: 0n, max: MC_BPS - 1n }) * 100n
        : 0n;
    return (s * (MC_FEE_PPM - feePpm)) / MC_FEE_PPM;
  } catch {
    return null;
  }
}

function buildUpperBoundPrescreenHops(optionsByHop) {
  const best = [];
  for (const legOptions of optionsByHop) {
    if (!Array.isArray(legOptions) || legOptions.length === 0) return null;
    let bestHop = null;
    let bestScore = -1n;
    for (const hop of legOptions) {
      if (!hop || typeof hop !== 'object') continue;
      if (!SUI_BEAM_VENUES.has(String(hop.venue || '').toLowerCase())) continue;
      const score = hopNetSpotScore(hop);
      if (score === null) return null;
      if (score > bestScore) {
        bestScore = score;
        bestHop = hop;
      }
    }
    if (!bestHop) return null;
    best.push(bestHop);
  }
  return best;
}

/**
 * Multi-hop (2-4 distinct pools) Sui route scanner across DeepBook V3, Cetus, Turbos & LST pools.
 * Uses Sui native object digests inside `ExactHopQuoteCache` (checkpoint-only refreshes preserve
 * hits; object digest mutations invalidate immediately), `feeAdjustedCyclePrescreen`,
 * `RouteDependencyIndex`, `RoutePriorityQueue`, `DeterministicFailureCache`, and bounded
 * `searchLiquidityAwareRoute`. Strictly disarmed dry-run planning (`SUI_MEV_LIVE_ARMED=0`).
 */
export function scanMultiHopSuiBeamRoutes({
  routes = null,
  optionsByHop = null,
  routeId = 'sui-beam-route-0',
  inputMist = null,
  quoteHop = null,
  quoteCache = new ExactHopQuoteCache(),
  failureCache = new DeterministicFailureCache(),
  depIndex = new RouteDependencyIndex(),
  priorityQueue = new RoutePriorityQueue(),
  updatedObjectIds = null,
  checkpoint = null,
  nowMs = Date.now(),
  maxAgeMs = 5_000,
  beamWidth = 4,
  slippageBps = 2n,
  gasCostMist = 0n,
  flashFeeBps = 0n,
  minNetProfitMist = 1n,
  minHops = 2,
  maxHops = 4,
  env = process.env,
} = {}) {
  const armed = env?.SUI_MEV_LIVE_ARMED ?? '0';
  if (armed !== '0') {
    throw error('SUI_MEV_LIVE_ARMED must be 0 for dry-run multi-hop Sui beam scanning');
  }

  const normalizedRoutes = Array.isArray(routes)
    ? routes
    : Array.isArray(optionsByHop)
      ? [{
        id: routeId,
        optionsByHop,
        inputMist,
        gasCostMist,
        flashFeeBps,
        checkpoint,
        timestampMs: nowMs,
      }]
      : [];

  const minNet = toStrictBigInt(minNetProfitMist, 'minNetProfitMist', { min: 1n });
  const defaultGas = toStrictBigInt(gasCostMist, 'gasCostMist', { min: 0n });
  const defaultFlashBps = toStrictBigInt(flashFeeBps, 'flashFeeBps', { min: 0n, max: MC_BPS - 1n });
  const nowEpoch = epochMs(nowMs);
  const maxAge = epochMs(maxAgeMs);

  const routeMap = new Map();
  for (let i = 0; i < normalizedRoutes.length; i += 1) {
    const r = normalizedRoutes[i];
    if (!r || typeof r !== 'object') continue;
    const id = typeof r.id === 'string' && r.id.length > 0 ? r.id : `sui-route-${i}`;
    const legs = r.optionsByHop;
    if (!Array.isArray(legs)) continue;
    const depIds = new Set();
    for (const leg of legs) {
      if (!Array.isArray(leg)) continue;
      for (const hop of leg) {
        const pid = hop?.objectId ?? hop?.poolId ?? hop?.pool?.id ?? hop?.id;
        if (typeof pid === 'string' && pid.length > 0) depIds.add(pid);
        for (const d of hop?.dependencies ?? []) {
          const did = d?.objectId ?? d?.address ?? d?.poolId ?? d?.id;
          if (typeof did === 'string' && did.length > 0) depIds.add(did);
        }
      }
    }
    depIndex.register(id, depIds);
    routeMap.set(id, { ...r, id });
    priorityQueue.set({
      id,
      hydration: r.hydration ?? 1,
      executable: r.executable !== false,
      lastServed: r.lastServed ?? 0,
      liquidity: r.liquidity ?? 0n,
      effectiveSpot: r.effectiveSpot ?? r.spot ?? 0,
      receivedAt: r.receivedAt ?? i,
    });
  }

  const affectedSet = updatedObjectIds !== null ? depIndex.routesAffectedBy(updatedObjectIds) : null;
  let unaffectedSkipped = 0;
  let prescreenedOut = 0;
  let skippedDeterministicFailures = 0;
  let staleSkipped = 0;
  const results = [];
  const profitableRoutes = [];
  const beamStats = newBeamSearchStats();

  const orderedIds = [];
  const drained = [];
  while (priorityQueue.size > 0) {
    const item = priorityQueue.pop();
    if (!item) break;
    drained.push(item);
    if (routeMap.has(item.id)) orderedIds.push(item.id);
  }
  for (const item of drained) priorityQueue.set(item);

  for (const id of orderedIds) {
    if (affectedSet !== null && !affectedSet.has(id)) {
      unaffectedSkipped += 1;
      continue;
    }
    const route = routeMap.get(id);
    const legs = route.optionsByHop;
    if (!Array.isArray(legs) || legs.length < minHops || legs.length > maxHops) {
      results.push({ routeId: id, status: 'REJECTED', reason: 'HOP_COUNT_OUT_OF_RANGE', profitable: false });
      continue;
    }

    const routeTs = route.timestampMs ?? nowEpoch;
    let ageMs;
    try {
      ageMs = nowEpoch - epochMs(routeTs);
    } catch {
      staleSkipped += 1;
      results.push({ routeId: id, status: 'SKIPPED', reason: 'INVALID_TIMESTAMP', profitable: false });
      continue;
    }
    const isFresh = ageMs >= 0 && ageMs <= maxAge;
    const freshnessState = isFresh ? 'fresh' : 'stale';
    if (!isFresh) {
      staleSkipped += 1;
      results.push({ routeId: id, status: 'SKIPPED', reason: 'STALE_TELEMETRY', profitable: false });
      continue;
    }

    let routeDeps;
    try {
      routeDeps = [];
      for (const leg of legs) {
        for (const hop of leg) {
          if (SUI_BEAM_VENUES.has(String(hop?.venue || '').toLowerCase())) {
            routeDeps.push(...extractSuiHopDependencies(hop));
          }
        }
      }
    } catch {
      results.push({ routeId: id, status: 'REJECTED', reason: 'MISSING_SUI_OBJECT_DIGEST', profitable: false });
      continue;
    }

    let routeDepDigest;
    try {
      routeDepDigest = canonicalDependencyContentDigest(routeDeps);
    } catch {
      results.push({ routeId: id, status: 'REJECTED', reason: 'CONFLICTING_OBJECT_DIGESTS', profitable: false });
      continue;
    }

    if (failureCache.shouldSkip(id, routeDepDigest)) {
      skippedDeterministicFailures += 1;
      results.push({ routeId: id, status: 'SKIPPED', reason: 'DETERMINISTIC_FAILURE_CACHED', profitable: false });
      continue;
    }

    const routeFlashBps = route.flashFeeBps !== undefined
      ? toStrictBigInt(route.flashFeeBps, 'route.flashFeeBps', { min: 0n, max: MC_BPS - 1n })
      : defaultFlashBps;
    const upperBoundHops = buildUpperBoundPrescreenHops(legs);
    let prescreen = null;
    if (upperBoundHops !== null) {
      const singlePath = legs.every((leg) => leg.length === 1);
      prescreen = feeAdjustedCyclePrescreen(upperBoundHops, {
        minHops,
        maxHops,
        flashFeeBps: routeFlashBps,
        requireDistinctPools: singlePath,
        requireClosedCycle: true,
      });
      if (!prescreen.passed) {
        prescreenedOut += 1;
        failureCache.record(id, routeDepDigest, { reason: prescreen.reason });
        results.push({
          routeId: id,
          status: 'PRUNED',
          reason: prescreen.reason,
          prescreen,
          profitable: false,
        });
        continue;
      }
    }

    const routeInput = toStrictBigInt(route.inputMist ?? inputMist, 'inputMist', { min: 1n });
    const routeGas = route.gasCostMist !== undefined
      ? toStrictBigInt(route.gasCostMist, 'route.gasCostMist', { min: 0n })
      : defaultGas;

    let quoteHits = 0;
    let quoteMisses = 0;
    const cachedQuoter = (hop, amt) => {
      const deps = extractSuiHopDependencies(hop);
      const direction = hop.direction || `${hop.tokenIn ?? hop.from ?? 'IN'}->${hop.tokenOut ?? hop.to ?? 'OUT'}`;
      const hopId = hop.poolId ?? hop.pool?.id ?? hop.id;
      const entry = quoteCache.getOrCompute(
        { hopId, direction, amountIn: amt, dependencies: deps, freshnessState },
        () => (typeof quoteHop === 'function' ? quoteHop(hop, amt) : defaultSuiHopQuote(hop, amt)),
      );
      if (entry.hit) quoteHits += 1;
      else quoteMisses += 1;
      return entry.value;
    };

    const bestPath = searchLiquidityAwareRoute(legs, routeInput, cachedQuoter, {
      beamWidth,
      slippageBps,
      requireClosedCycle: true,
      filterHop: (hop) => SUI_BEAM_VENUES.has(String(hop?.venue || '').toLowerCase()),
      stats: beamStats,
    });

    if (!bestPath) {
      failureCache.record(id, routeDepDigest, { reason: 'NO_VIABLE_BEAM_ROUTE' });
      results.push({
        routeId: id,
        status: 'REJECTED',
        reason: 'NO_VIABLE_BEAM_ROUTE',
        prescreen,
        quoteHits,
        quoteMisses,
        profitable: false,
      });
      continue;
    }

    const flashFeeMist = routeFlashBps > 0n
      ? (routeInput * routeFlashBps + MC_BPS - 1n) / MC_BPS
      : 0n;
    const grossProfitMist = bestPath.expectedOut - routeInput - flashFeeMist;
    const netProfitMist = grossProfitMist - routeGas;
    const profitable = netProfitMist >= minNet;
    const winnerPrescreen = bestPath.hops.every((h) => (h.spotPriceWad ?? h.priceWad) !== undefined)
      ? feeAdjustedCyclePrescreen(bestPath.hops, {
        minHops,
        maxHops,
        flashFeeBps: routeFlashBps,
        requireDistinctPools: true,
        requireClosedCycle: true,
      })
      : prescreen;

    const record = {
      routeId: id,
      status: profitable ? 'PROFITABLE' : 'UNPROFITABLE',
      reason: profitable ? 'OK' : 'NET_PROFIT_BELOW_MINIMUM',
      profitable,
      dryRunOnly: true,
      checkpoint: route.checkpoint ?? checkpoint,
      inputMist: routeInput,
      expectedOutMist: bestPath.expectedOut,
      flashFeeMist,
      gasCostMist: routeGas,
      grossProfitMist,
      netProfitMist,
      poolIds: bestPath.poolIds,
      venues: bestPath.hops.map((h) => h.venue),
      hops: bestPath.hops,
      hopOutputs: bestPath.hopOutputs,
      bottleneckLiquidity: bestPath.bottleneckLiquidity,
      prescreen: winnerPrescreen,
      quoteHits,
      quoteMisses,
    };
    results.push(record);
    if (profitable) profitableRoutes.push(record);
  }

  profitableRoutes.sort((a, b) => {
    if (a.netProfitMist !== b.netProfitMist) return a.netProfitMist > b.netProfitMist ? -1 : 1;
    if (a.bottleneckLiquidity !== b.bottleneckLiquidity) {
      return (a.bottleneckLiquidity ?? 0n) > (b.bottleneckLiquidity ?? 0n) ? -1 : 1;
    }
    return a.routeId < b.routeId ? -1 : a.routeId > b.routeId ? 1 : 0;
  });

  return {
    dryRunOnly: true,
    liveArmed: false,
    liveBroadcastCapable: false,
    broadcastsAttempted: 0,
    checkpoint,
    scannedRoutes: orderedIds.length - unaffectedSkipped,
    unaffectedSkipped,
    prescreenedOut,
    skippedDeterministicFailures,
    staleSkipped,
    profitableCount: profitableRoutes.length,
    best: profitableRoutes[0] ?? null,
    profitableRoutes,
    results,
    cacheStats: quoteCache.stats(),
    failureStats: failureCache.stats(),
    beamStats,
    depIndexSize: depIndex.size,
  };
}

// -----------------------------------------------------------------------------
// Strictly Disarmed CLI Entry Point (Exits 2 BEFORE Any Network or Disk I/O)
// -----------------------------------------------------------------------------

const CLI_USAGE = 'Usage: node sui_keeper.mjs [--once] [--sample] [--poll-ms <ms>] [--stream] [--concurrency <1..32>] [--state-dir <dir>] [--help]';

const ONCE_SUCCESS_REASONS = new Set(['SCAN_COMPLETE', 'NO_CANDIDATES', 'HALT', 'SUBMISSION_CONFIRMED']);

/**
 * W68: `--stream` is the default whenever a stream endpoint is configured (APEX_SUI_GRPC_URL) unless SUI_MEV_STREAM=0;
 * SUI_MEV_STREAM=1 forces it on. Any other SUI_MEV_STREAM value is refused.
 */
export function suiStreamDefault(env = process.env) {
  const raw = env.SUI_MEV_STREAM === undefined ? '' : String(env.SUI_MEV_STREAM).trim();
  if (raw === '1') return true;
  if (raw === '0') return false;
  if (raw !== '') throw error('SUI_MEV_STREAM must be 0, 1 or unset');
  return Boolean(String(env.APEX_SUI_GRPC_URL ?? '').trim());
}

/**
 * W68 round 4: the wake / health gate for a Sui checkpoint stream (see push_trigger.mjs). A streamed checkpoint only
 * wakes a tick (the tick reads its own checkpoint); its timestamp only decides whether the stream counts as healthy
 * (|now - ts| <= maxHeadAgeMs). Nothing about it is verified or remembered beyond an exact-repeat dedup.
 */
export function createSuiCheckpointGate({ maxHeadAgeMs = 5_000, now = Date.now } = {}) {
  return createPushHeadGate({ label: 'sui_checkpoints', unit: 'checkpoint', expectedIntervalMs: 250, maxHeadAgeMs, now });
}

async function runKeeperLoop({ keeper, once, streamMode, pollMs, stdout, maxHeadAgeMs = 5_000, now = Date.now, stopSignal = null }) {
  if (once) {
    const report = await keeper.tick();
    stdout(`${redactUrl(stringify(report))}\n`);
    return ONCE_SUCCESS_REASONS.has(report.reason) ? 0 : 1;
  }

  // W68 round 6 (Gemini P1, finding 1): the pollMs wait is REF'd (it is what keeps a stream-mode process alive: the
  // fallback checkpoint poller and idle sockets are unref'd) and interruptible: onStop clears it and resolves it at once,
  // so SIGINT / SIGTERM never waits out pollMs. A tick in flight is awaited, never abandoned: stopStream() drains the
  // stream's tick before the armed caller's finally closes the signer and releases the lock. `stopSignal` (an
  // AbortSignal) calls the same onStop: the CLI wires it to a test-only stdin "stop" line (SUI_MEV_TEST_STDIN_STOP=1),
  // because a subprocess test cannot deliver SIGTERM portably on Windows.
  let stopping = false;
  let wakeSleep = null;
  const onStop = () => {
    stopping = true;
    wakeSleep?.();
  };
  const sleep = (ms) => new Promise((done) => {
    if (stopping) {
      done();
      return;
    }
    const timer = setTimeout(() => { wakeSleep = null; done(); }, ms);
    wakeSleep = () => { clearTimeout(timer); wakeSleep = null; done(); };
  });
  process.once('SIGINT', onStop);
  process.once('SIGTERM', onStop);
  if (stopSignal?.aborted) onStop();
  else stopSignal?.addEventListener?.('abort', onStop, { once: true });
  try {
    if (streamMode) {
      // W68 push gate: checkpoints (~250 ms) wake ticks; each tick reads its own checkpoint before any candidate. No sane
      // checkpoint within 1 s => the pollMs loop below (its own timer) runs ticks (poll fallback) and keeper_status.json
      // reports soakMetrics.pushTrigger.healthy=false.
      const gate = createSuiCheckpointGate({ maxHeadAgeMs, now });
      const push = createPushTriggerSet({ gates: [gate], coversAllChains: true, pollMs, now });
      keeper.attachPushTrigger?.(() => push.health());
      const write = (report) => stdout(`${redactUrl(stringify(report))}\n`);
      try {
        await keeper.startStream({ onReport: write, gate, set: push });
        while (!stopping) {
          await sleep(pollMs);
          if (!stopping && push.onPollTick()) write(await keeper.tick());
        }
      } finally {
        await keeper.stopStream();
      }
      return 0;
    }

    do {
      const report = await keeper.tick();
      stdout(`${redactUrl(stringify(report))}\n`);
      if (stopping) break;
      await sleep(pollMs);
    } while (!stopping);
    return 0;
  } finally {
    wakeSleep?.();
    process.removeListener('SIGINT', onStop);
    process.removeListener('SIGTERM', onStop);
    stopSignal?.removeEventListener?.('abort', onStop);
  }
}

/**
 * Armed path (SUI_MEV_LIVE_ARMED=1 after the static preflight passed). Disk / network I/O starts here. W69 round 2
 * order: load and strictly validate the registry and check it against the SUI_MEV_ALLOWED_PACKAGES pin (no key, no
 * lock yet), load the key, require it to be SUI_MEV_OPERATOR, take the exclusive signer lock, prove the registry on
 * chain once through the keeper's own verified transport (sui_registry_onchain_proof.mjs), then build the live
 * signer + keeper. Any failure releases the lock and exits 2 before a signer exists; the lock is released on stop,
 * SIGINT / SIGTERM and process exit.
 */
async function runArmedCli({ once, streamMode, pollMs, effectiveEnv, deps, stdout, stderr }) {
  let lock = null;
  let signer = null;
  let keeper = null;
  let streamMaxHeadAgeMs = 5_000;
  try {
    const config = deps.config ?? loadSuiConfig(effectiveEnv);
    if (config.maxAgeMs) streamMaxHeadAgeMs = config.maxAgeMs;
    if (!config.liveArmed) throw new SuiLiveArmViolationError('Sui live arming refused: configuration is not armed');
    // The pin is the operator's exact package set. A registry is held to it and never adds to it.
    const pin = new Set(config.allowedPackages);
    if (pin.size === 0) throw new SuiLiveArmViolationError('Sui live arming refused: PACKAGE_ALLOWLIST_REQUIRED');
    const registry = config.registryFile ? loadSuiRouteRegistry({ file: config.registryFile }) : null;
    if (registry && registryPackagesOutsidePin(registry, pin).length) {
      throw new SuiLiveArmViolationError('Sui live arming refused: REGISTRY_PACKAGE_NOT_ALLOWLISTED');
    }
    const keypair = deps.keypair ?? loadSuiKeypairFromEnv(effectiveEnv);
    if (keypair.address !== config.operator) {
      throw new SuiLiveArmViolationError('Sui live arming refused: SUI_MEV_OPERATOR is not the signing key address');
    }
    lock = acquireSuiSignerLock({ address: keypair.address, dir: config.signerLockDir, ...(deps.now ? { now: deps.now } : {}) });
    if (!lock.ok) throw new SuiLiveArmViolationError(`Sui live arming refused: ${lock.reason}`);
    const rpc = deps.rpc ?? createSuiStreamingTransport({
      urls: config.rpcUrls,
      graphqlUrls: config.graphqlUrls,
      grpcEndpoint: config.grpcEndpoint,
      chainIdentifier: config.chainIdentifier,
      allowLoopbackHttp: false,
      fastPollMs: config.streamPollMs,
      pushMaxAgeMs: config.maxAgeMs,
      gasPriceTtlMs: config.gasPriceTtlMs,
      gasPriceRefreshLeadMs: config.gasPriceRefreshLeadMs,
      simulationGasBudgetMist: config.maxGasBudgetMist,
    });
    const now = deps.now ?? Date.now;
    const gasTelemetry = createSuiGasTelemetry({ now, floorMist: config.minOperatorSui });
    if (registry) {
      const proof = await proveSuiRegistryOnChain({ rpc, registry, pin, ...(deps.registryLineageOriginals ? { originals: deps.registryLineageOriginals } : {}) });
      deps.onRegistryProof?.(proof);
      if (!proof.ok) {
        const first = proof.problems[0];
        throw new SuiLiveArmViolationError(`Sui live arming refused: REGISTRY_ONCHAIN_PROOF_FAILED (${first.code}${first.id ? ` ${first.id}` : ''}; ${proof.problems.length} problem(s))`);
      }
    }
    const producer = deps.producer ?? (registry ? createSuiLiveCandidateProducer({ registry, operator: config.operator, sizing: config.registrySizing }) : null);
    // Exactly the pin, minus lender-only packages (those are admitted by exact borrow / repay target, never whole).
    const lenderOnly = registry ? registryLenderOnlyPackages(registry) : new Set();
    const allowedPackages = new Set([...pin].filter((pkg) => !lenderOnly.has(pkg)));
    signer = createLiveSuiSigner({
      config,
      rpc,
      keypair,
      gasTelemetry,
      lock,
      env: effectiveEnv,
      allowedPackages,
      // W68: registry flash-loan lender pairs, allowlisted by exact target and only as a bijective borrow -> repay pair.
      lenderPairs: registry?.lenderPairs ?? null,
      allowLegacyJsonRpc: config.allowLegacyJsonRpc,
      now,
      ...(deps.haltFiles ? { haltFiles: deps.haltFiles } : {}),
    });
    keeper = createSuiKeeper({
      config,
      rpc,
      signer,
      gasTelemetry,
      producer,
      now,
      ...(deps.candidates ? { candidates: deps.candidates } : {}),
      ...(deps.breaker ? { breaker: deps.breaker } : {}),
      ...(deps.gasPool ? { gasPool: deps.gasPool } : {}),
      ...(deps.ptbSubmissionSeam ? { ptbSubmissionSeam: deps.ptbSubmissionSeam } : {}),
      ...(deps.haltFiles ? { haltFiles: deps.haltFiles } : {}),
    });
  } catch (err) {
    signer?.close?.();
    lock?.release?.();
    stderr(`${redactUrl(err instanceof SuiLiveArmViolationError ? err.message : `Sui live arming refused: ${err?.code ?? 'STARTUP_FAILED'}`)}\n`);
    return DISARMED_EXIT_CODE;
  }
  const releaseAll = () => {
    try { keeper?.close?.(); } catch { /* the lock release below still runs */ }
    signer?.close?.();
    lock?.release?.();
  };
  process.once('exit', releaseAll);
  try {
    return await runKeeperLoop({ keeper, once, streamMode, pollMs, stdout, maxHeadAgeMs: streamMaxHeadAgeMs, now: deps.now ?? Date.now, stopSignal: deps.stopSignal ?? null });
  } finally {
    releaseAll();
    process.removeListener('exit', releaseAll);
  }
}

/**
 * Offline `--sample` cycle (disarmed only): the fixture transport and candidate feed of `sui_sample_fixture.mjs` are
 * injected before any client exists, so no endpoint is contacted; no signer is built and nothing is sent. Runs one real
 * scan -> simulate -> gate -> plan tick, writes keeper_status.json + keeper_status.sample.json, exits 0 on SCAN_COMPLETE.
 */
async function runSampleCli({ effectiveEnv, stdout }) {
  const sample = createSuiSampleFixture();
  const config = loadSuiConfig({ ...effectiveEnv, ...sample.env });
  const keeper = createSuiKeeper({ config, rpc: sample.rpc, candidates: sample.candidates, now: sample.now });
  const report = await keeper.tick();
  const refusals = { ...(report.rejectionReasons ?? {}) };
  if (report.reverted > 0) refusals.SIMULATION_REVERTED = report.reverted;
  const summary = {
    offlineFixture: true,
    candidatesFound: report.candidates,
    plansBuilt: report.profitable,
    refused: report.rejected + report.reverted,
    refusals,
    submitted: report.submitted,
    transportCalls: { ...sample.calls },
  };
  const ok = report.reason === 'SCAN_COMPLETE' && report.submitted === 0 && report.liveBroadcastCapable === false;
  const payload = { ...report, sample: summary };
  try {
    writeAtomic(join(config.stateDir, 'keeper_status.sample.json'), `${stringify(payload)}\n`);
  } catch {
    payload.reason = 'TELEMETRY_WRITE_FAILED';
  }
  stdout(`${redactUrl(stringify(payload))}\n`);
  return ok && payload.reason === 'SCAN_COMPLETE' ? 0 : 1;
}

export async function runCli(args = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const stdout = deps.stdout ?? ((line) => process.stdout.write(line));
  const stderr = deps.stderr ?? ((line) => process.stderr.write(line));

  // CRITICAL FAIL-CLOSED INVARIANT (before parsing args, reading disk, or opening network):
  // unset / "0" -> dry run; "1" -> only with every static live gate (key source, operator + distinct treasury, strict
  // HTTPS endpoints, candidate source, package allowlist); anything else -> exit 2.
  // The offline --sample mode is disarmed-only: any arming value other than unset / "0" refuses it (exit 2, no I/O).
  if (args.includes('--sample') && (env.SUI_MEV_LIVE_ARMED ?? '0') !== '0') {
    stderr('SUI_MEV_LIVE_ARMED must be 0 for the offline --sample mode (refused)\n');
    return DISARMED_EXIT_CODE;
  }
  let arming;
  try {
    arming = enforceLiveArmingPreflight(env);
  } catch (err) {
    stderr(`${redactUrl(err?.message ?? 'SUI_MEV_LIVE_ARMED must be "0"')}\n`);
    return DISARMED_EXIT_CODE;
  }

  let once = false;
  let streamMode = false;
  let pollMs = DEFAULT_POLL_MS;
  let concurrencyOverride = null;
  let stateDirOverride = null;
  let sampleMode = false;

  try {
    for (let i = 0; i < args.length; i += 1) {
      if (args[i] === '--help' || args[i] === '-h') {
        stdout(`${CLI_USAGE}\n`);
        return 0;
      } else if (args[i] === '--once') {
        once = true;
      } else if (args[i] === '--sample') {
        sampleMode = true;
        once = true;
      } else if (args[i] === '--stream') {
        streamMode = true;
      } else if (args[i] === '--poll-ms') {
        pollMs = epochMs(args[++i]);
      } else if (args[i] === '--concurrency') {
        concurrencyOverride = Number(exactUint(args[++i], 'devInspect concurrency', 1n, 32n));
      } else if (args[i] === '--state-dir' || args[i].startsWith('--state-dir=')) {
        const value = args[i] === '--state-dir' ? args[++i] : args[i].slice('--state-dir='.length);
        if (typeof value !== 'string' || !value.trim() || value.startsWith('--')) throw error('--state-dir requires a directory');
        stateDirOverride = resolve(value.trim());
      } else {
        stderr(`${CLI_USAGE}\n`);
        return DISARMED_EXIT_CODE;
      }
    }
    if (sampleMode && streamMode) {
      stderr('--sample cannot be combined with --stream\n');
      return DISARMED_EXIT_CODE;
    }
    // W68: a configured stream endpoint makes checkpoint-driven stream mode the default (SUI_MEV_STREAM=0 opts out).
    if (!streamMode && !once && !sampleMode) streamMode = suiStreamDefault(env);
    if (pollMs < 50 || pollMs > 2_147_483_647) {
      stderr('Polling interval must be in [50, 2147483647] ms\n');
      return DISARMED_EXIT_CODE;
    }
  } catch (err) {
    stderr(`${redactUrl(err?.message ?? CLI_USAGE)}\n`);
    return DISARMED_EXIT_CODE;
  }

  const effectiveEnv = { ...env };
  if (concurrencyOverride !== null) effectiveEnv.SUI_MEV_DEVINSPECT_CONCURRENCY = String(concurrencyOverride);
  if (stateDirOverride !== null) effectiveEnv.SUI_MEV_STATE_DIR = stateDirOverride;

  if (arming.armed) return runArmedCli({ once, streamMode, pollMs, effectiveEnv, deps, stdout, stderr });
  if (sampleMode) return runSampleCli({ effectiveEnv, stdout });

  const config = deps.config ?? loadSuiConfig(effectiveEnv);
  const keeper = deps.keeper ?? createSuiKeeper({
    config,
    ...(deps.rpc ? { rpc: deps.rpc } : {}),
    ...(deps.candidates ? { candidates: deps.candidates } : {}),
    ...(deps.producer ? { producer: deps.producer } : {}),
    ...(deps.breaker ? { breaker: deps.breaker } : {}),
    ...(deps.gasPool ? { gasPool: deps.gasPool } : {}),
    ...(deps.ptbSubmissionSeam ? { ptbSubmissionSeam: deps.ptbSubmissionSeam } : {}),
    ...(deps.now ? { now: deps.now } : {}),
  });

  return runKeeperLoop({ keeper, once, streamMode, pollMs, stdout, maxHeadAgeMs: config.maxAgeMs, now: deps.now ?? Date.now, stopSignal: deps.stopSignal ?? null });
}

/**
 * W68 round 6: test-only stop channel (SUI_MEV_TEST_STDIN_STOP=1). A "stop" line on stdin calls the same onStop as
 * SIGINT / SIGTERM; on Windows a child cannot receive a catchable SIGTERM, so the subprocess shutdown test uses this.
 * stdin is unref'd: the channel never keeps the process alive by itself. It only stops; it reads nothing else.
 */
function testStdinStopSignal(env = process.env) {
  if (env.SUI_MEV_TEST_STDIN_STOP !== '1') return { signal: null, close: () => {} };
  const ac = new AbortController();
  let buf = '';
  const onData = (chunk) => {
    buf = `${buf}${chunk}`.slice(-64);
    if (/(^|\n)stop\r?\n/.test(buf)) ac.abort();
  };
  process.stdin.setEncoding('utf8');
  process.stdin.on('data', onData);
  process.stdin.unref?.();
  return {
    signal: ac.signal,
    close: () => {
      process.stdin.off('data', onData);
      process.stdin.pause();
    },
  };
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  const stdinStop = testStdinStopSignal();
  runCli(process.argv.slice(2), stdinStop.signal ? { stopSignal: stdinStop.signal } : {}).finally(() => stdinStop.close()).then(
    (code) => { process.exitCode = code; },
    (err) => {
      const code = err instanceof SuiLiveArmViolationError ? DISARMED_EXIT_CODE : 1;
      console.error(redactUrl('Sui keeper stopped due to invalid configuration or an internal error'));
      process.exitCode = code;
    },
  );
}
