import { randomUUID } from 'node:crypto';
import {
  appendFileSync, closeSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, renameSync,
  unlinkSync, writeFileSync,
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
  buildDeepBookLstArbPtb, buildLendingLiquidationPtb, encodePtb, epochMs, evaluatePtbProfitability,
  exactUint, normalizeAddress,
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
} from './ptb_signer_seam.mjs';
import { digestBytes } from './sui_bcs_ptb.mjs';
import { loadSuiKeypairFromEnv } from './sui_ed25519_signer.mjs';
import { createSuiLiveCandidateProducer, loadSuiRouteRegistry } from './sui_live_candidate_producer.mjs';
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
import {
  LIVE_BROADCAST_CAPABLE as SUI_GAS_POOL_LIVE_BROADCAST_CAPABLE,
  SCHEMA as GAS_POOL_SCHEMA,
  SUI_DEFAULT_FINALITY_MS,
  SUI_DEFAULT_POOL_SIZE,
  SUI_MIN_POOL_GAS_RESERVE_MIST,
  SuiGasCoinPoolN16,
  assertSuiDisarmed,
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

const DRY_RUN = 'DRY_RUN_SUI_PTB_KEEPER';
const SUI_TYPE = '0x2::sui::SUI';
const MAX_FILE_BYTES = 1_048_576;
const MAX_CANDIDATES = 100;
const DEFAULT_POLL_MS = 250;
export const BREAKER_STATE_FILE = 'breaker_state.json';
export const COIN_QUARANTINES_FILE = 'coin_quarantines.json';
export const MAX_ACCOUNTED_QUARANTINES = 2_048;
const STATE_DIR = fileURLToPath(new URL('../state/paper/sui_mev_bot/', import.meta.url));
const stringify = (value) => JSON.stringify(value, (_, entry) => typeof entry === 'bigint' ? entry.toString() : entry);

function error(message) { return new Error(redactUrl(message)); }
function amount(value, label, minimum = 1n) { return exactUint(value, label, minimum); }

export function loadSuiConfig(env = process.env) {
  const armed = env.SUI_MEV_LIVE_ARMED ?? '0';
  if (armed !== '0' && armed !== '1') throw error('Invalid Sui live arming value');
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
    allowedPackages: Object.freeze([...allowedPackages]),
    allowLegacyJsonRpc: env.APEX_SUI_ALLOW_LEGACY_JSONRPC === '1',
    signerLockDir: env.SUI_MEV_SIGNER_LOCK_DIR ? resolve(env.SUI_MEV_SIGNER_LOCK_DIR) : DEFAULT_SIGNER_LOCK_DIR,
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
      const fields = { spentMist, quarantined: qLedger.quarantined };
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
    recordSubmission(pending, status, mist, fallbackBudget, nowMs) {
      return assessment(nowMs, (state, qLedger, at) => {
        const id = stringify([pending.fingerprint, pending.txDigest, pending.ptbId, pending.timestampMs]);
        // This state is committed before unlinking the pre-send journal. A crash can replay the transition.
        if (state.lastSubmission === id) return false;
        if (status !== 'unresolved' && state.unresolved === 0 && (status !== 'failure' || mist <= 0n)) return false;
        state.lastSubmission = id;
        let quarantineDirty = false;
        if (status === 'unresolved') {
          state.unresolved = Math.min(3, state.unresolved + 1);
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
  if (/^0x0*2::sui::SUI$/.test(assetType.trim())) return units;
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

export function createSuiKeeper({
  config = loadSuiConfig(),
  rpc = createSuiStreamingTransport({
    urls: config.rpcUrls,
    graphqlUrls: config.graphqlUrls,
    grpcEndpoint: config.grpcEndpoint,
    chainIdentifier: config.chainIdentifier,
    allowLoopbackHttp: !config.liveArmed,
    fastPollMs: config.streamPollMs,
    gasPriceTtlMs: config.gasPriceTtlMs,
    gasPriceRefreshLeadMs: config.gasPriceRefreshLeadMs,
    simulationGasBudgetMist: config.maxGasBudgetMist,
  }),
  // Registry-driven live candidate producer (SUI_MEV_REGISTRY_FILE); the JSON feed file stays supported alongside it.
  producer = config.registryFile
    ? createSuiLiveCandidateProducer({ registry: loadSuiRouteRegistry({ file: config.registryFile }), operator: config.operator })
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
  haltFiles = null,
  now = Date.now,
  gasTelemetry = createSuiGasTelemetry({ now, floorMist: config.minOperatorSui ?? 1_000_000_000n }),
  // Wave 61 B10: cumulative soak totals embedded in keeper_status.json (observation only, never raises).
  soakMetrics = new SoakMetrics({ nowFn: now }),
} = {}) {
  const pending = join(config.stateDir, 'submission_pending');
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
      const retained = locked.size ? await submissionSeam.resyncQuarantinedCoins(coins, head.epoch) : locked;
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
  let tickSeq = 0;

  const fresh = (timestamp) => {
    const age = epochMs(now()) - epochMs(timestamp);
    return age >= 0 && age <= config.maxAgeMs;
  };

  function liveBroadcastCapableNow() {
    if (!config.liveArmed) return LIVE_BROADCAST_CAPABLE;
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
    // 0-RTT fast path: consume pushed checkpoint from stream if available and newer/fresh
    if (typeof rpc.getLatestPushedCheckpoint === 'function') {
      const pushed = rpc.getLatestPushedCheckpoint(config.maxAgeMs);
      if (pushed) {
        const ingested = ingestCheckpointHead(pushed);
        if (ingested.seq >= currentHead.seq) return ingested;
      }
    }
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

  function gate() {
    if (telemetryFault) return 'TELEMETRY_WRITE_FAILED';
    const state = breaker.status(now());
    if (state.blocked) return state.reason;
    if (stat(pending)) return 'SUBMISSION_RECONCILIATION_REQUIRED';
    // Armed (live signer OR external callback signer): enforce fail-closed GLOBAL_HALT + HALT probes.
    if (config.liveArmed) {
      const halt = liveSignerWired && typeof signer.haltStatus === 'function'
        ? signer.haltStatus()
        : checkHaltFiles(armedHaltFiles);
      if (halt.halted) return halt.reason;
    }
    return null;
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

  const submissionSeam = createPtbSubmissionSeam({
    config,
    gasPool: () => activeGasPool,
    breaker,
    pendingPath: pending,
    signer,
    verifyTreasury,
    now,
    gate,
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
    if (gasPriceCache.peek() === null) {
      tasks.push(gasPriceCache.get());
    }
    await Promise.all(tasks);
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
          preferPushed: true,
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

    const entries = await candidates({ rpc, checkpoint: head.seq, checkpointMs: head.timestamp });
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
        rttMetrics.cacheHits.gasPrice = true;
        gasPrice = await gasPriceCache.get({ epoch: head.epoch });
      } else {
        rttMetrics.gasPriceRtts += 1;
        rttMetrics.sequentialRounds += 1;
        gasPrice = await gasPriceCache.get({ epoch: head.epoch });
      }
    }
    gasPrice = amount(gasPrice, 'reference gas price').toString();

    // -------------------------------------------------------------------------
    // Local Synchronous Pre-Screen & PTB Compilation (0 RTTs)
    //   - Freshness check
    //   - DeepBook V3 exact BigInt lot_size / min_size CLOB abort pre-screen
    //   - PTB compilation & deterministic BCS TransactionKind encoding
    // -------------------------------------------------------------------------
    const prepared = [];
    for (let idx = 0; idx < entries.length; idx += 1) {
      const entry = entries[idx];
      try {
        const seq = amount(entry?.checkpoint, 'candidate checkpoint', 0n);
        const oracleMs = epochMs(entry.oracleMs);
        if (!snapshotFresh({ seq, oracleMs }, head)) throw error('Stale Sui candidate');

        const prescreen = prescreenDeepBookCandidate(entry);
        if (!prescreen.passed) {
          report.prescreenedOut += 1;
          report.rejected += 1;
          continue;
        }

        const build = entry.kind === 'lst' ? buildDeepBookLstArbPtb
          : entry.kind === 'lending' ? buildLendingLiquidationPtb : null;
        if (!build) throw error('Invalid Sui candidate kind');

        const ptb = build({ ...entry.plan, treasury: config.treasury });
        const bytes = encodePtb(ptb);
        prepared.push({ index: idx, entry, seq, oracleMs, ptb, bytes, prescreen });
      } catch {
        report.rejected += 1;
      }
    }

    if (!prepared.length) return finalizeMetrics(report.reason);

    const preSimBlocked = gate();
    if (preSimBlocked) return finalizeMetrics(preSimBlocked);

    // Load real chain gas coins BEFORE Wave 2 so GraphQL simulation passes 1 real coin ref in `gasData.payment`
    // (avoiding server-side multi-coin smashing and phantom `storageRebate` on live Sui mainnet).
    if (config.operator) {
      await ensureGasPool();
    }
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

    const profitableCandidates = [];
    for (const sim of simOutcomes) {
      if (!sim.ok) {
        report.rejected += 1;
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
          report.rejected += 1;
          continue;
        }
        profitableCandidates.push({ item, profit, grossEdgeMist, quote, grossGasMist, computationCost });
      } catch {
        report.rejected += 1;
      }
    }

    if (!profitableCandidates.length) return finalizeMetrics(report.reason);

    if (!activeGasPool) {
      report.gasPoolStatus = { source: 'CHAIN_LOAD_FAILED', error: gasPoolLoadError };
      // Live path never submits without a real leased gas coin; dry-run continues without leasing.
      if (config.liveArmed) return finalizeMetrics('GAS_COINS_UNAVAILABLE');
    }

    // -------------------------------------------------------------------------
    // Dry-Run Path: Parallel N=16 Gas Coin Leasing Across All Profitable PTBs
    //   - Enforces zero double-spend, owned-object equivocation mutex, and 1.00 SUI floor
    //   - Releases all dry-run leases cleanly at end of tick (activeLeases === 0)
    // -------------------------------------------------------------------------
    if (!config.liveArmed) {
      const leasedPtbIds = [];
      const leasesSummary = [];
      const currentTick = ++tickSeq;

      for (let i = 0; i < profitableCandidates.length; i += 1) {
        const { item, grossEdgeMist, quote } = profitableCandidates[i];
        const dryPtbId = `sui_dryrun_${head.seq.toString()}_${currentTick}_${i + 1}`;
        let gasPoolLease = null;
        if (activeGasPool) {
          const leaseBudget = quote.gasMist > 0n ? quote.gasMist : config.maxGasBudgetMist;
          const lease = activeGasPool.reservePtb({
            ptbId: dryPtbId,
            requiredGasBudgetMist: leaseBudget,
            ownedObjects: Array.isArray(item.entry.ownedObjects) ? item.entry.ownedObjects : [],
            sharedObjects: Array.isArray(item.entry.sharedObjects) ? item.entry.sharedObjects : [],
            nowMs: epochMs(now()),
            checkpointTsMs: head.timestamp,
            maxCheckpointAgeMs: config.maxAgeMs,
            env: { SUI_MEV_LIVE_ARMED: '0' },
          });
          if (!lease.reserved) {
            report.rejected += 1;
            report.gasPoolRejected = lease.reasons;
            report.gasPoolStatus = activeGasPool.poolStatus();
            continue;
          }
          leasedPtbIds.push(dryPtbId);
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

      if (leasedPtbIds.length > 0 && activeGasPool) {
        report.gasPoolLeases = leasesSummary;
        for (const pid of leasedPtbIds) {
          activeGasPool.releasePtb({
            ptbId: pid,
            gasSpentMist: 0n,
            settled: false,
            env: { SUI_MEV_LIVE_ARMED: '0' },
          });
        }
        report.gasPoolStatus = activeGasPool.poolStatus();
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
        ownedObjects: winner.item.entry.ownedObjects,
        sharedObjects: winner.item.entry.sharedObjects,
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

  async function reconcile() {
    try {
      return await submissionSeam.reconcilePending();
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
    try { report.reason = await scan(report); } catch { report.reason = 'SCAN_FAILED_CLOSED'; }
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

  async function startStream({ onReport = null } = {}) {
    if (typeof rpc.onCheckpoint === 'function' && !unsubscribeStream) {
      unsubscribeStream = rpc.onCheckpoint(() => {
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

  async function stopStream() {
    if (unsubscribeStream) {
      unsubscribeStream();
      unsubscribeStream = null;
    }
    if (typeof rpc.stopStream === 'function') {
      await rpc.stopStream();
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
  computeCongestionAwareGasBid,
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

const CLI_USAGE = 'Usage: node sui_keeper.mjs [--once] [--poll-ms <ms>] [--stream] [--concurrency <1..32>] [--state-dir <dir>] [--help]';

const ONCE_SUCCESS_REASONS = new Set(['SCAN_COMPLETE', 'NO_CANDIDATES', 'HALT', 'SUBMISSION_CONFIRMED']);

async function runKeeperLoop({ keeper, once, streamMode, pollMs, stdout }) {
  if (once) {
    const report = await keeper.tick();
    stdout(`${redactUrl(stringify(report))}\n`);
    return ONCE_SUCCESS_REASONS.has(report.reason) ? 0 : 1;
  }

  let stopping = false;
  const onStop = () => { stopping = true; };
  process.once('SIGINT', onStop);
  process.once('SIGTERM', onStop);
  try {
    if (streamMode) {
      await keeper.startStream({
        onReport: (report) => stdout(`${redactUrl(stringify(report))}\n`),
      });
      while (!stopping) {
        await new Promise((done) => {
          const timer = setTimeout(done, pollMs);
          timer.unref?.();
        });
      }
      await keeper.stopStream();
      return 0;
    }

    do {
      const report = await keeper.tick();
      stdout(`${redactUrl(stringify(report))}\n`);
      if (stopping) break;
      await new Promise((done) => setTimeout(done, pollMs));
    } while (!stopping);
    return 0;
  } finally {
    process.removeListener('SIGINT', onStop);
    process.removeListener('SIGTERM', onStop);
  }
}

/**
 * Armed path (SUI_MEV_LIVE_ARMED=1 after the static preflight passed). Disk / network I/O starts here: load the key,
 * require it to be SUI_MEV_OPERATOR, take the exclusive signer lock, then build the live signer + keeper. Any failure
 * releases the lock and exits 2; the lock is released on stop, SIGINT / SIGTERM and process exit.
 */
async function runArmedCli({ once, streamMode, pollMs, effectiveEnv, deps, stdout, stderr }) {
  let lock = null;
  let signer = null;
  let keeper = null;
  try {
    const config = deps.config ?? loadSuiConfig(effectiveEnv);
    if (!config.liveArmed) throw new SuiLiveArmViolationError('Sui live arming refused: configuration is not armed');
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
      gasPriceTtlMs: config.gasPriceTtlMs,
      gasPriceRefreshLeadMs: config.gasPriceRefreshLeadMs,
      simulationGasBudgetMist: config.maxGasBudgetMist,
    });
    const now = deps.now ?? Date.now;
    const gasTelemetry = createSuiGasTelemetry({ now, floorMist: config.minOperatorSui });
    const registry = config.registryFile ? loadSuiRouteRegistry({ file: config.registryFile }) : null;
    const producer = deps.producer ?? (registry ? createSuiLiveCandidateProducer({ registry, operator: config.operator }) : null);
    const allowedPackages = new Set([...config.allowedPackages, ...(registry?.packages ?? [])]);
    signer = createLiveSuiSigner({
      config,
      rpc,
      keypair,
      gasTelemetry,
      lock,
      env: effectiveEnv,
      allowedPackages,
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
    return await runKeeperLoop({ keeper, once, streamMode, pollMs, stdout });
  } finally {
    releaseAll();
    process.removeListener('exit', releaseAll);
  }
}

export async function runCli(args = process.argv.slice(2), deps = {}) {
  const env = deps.env ?? process.env;
  const stdout = deps.stdout ?? ((line) => process.stdout.write(line));
  const stderr = deps.stderr ?? ((line) => process.stderr.write(line));

  // CRITICAL FAIL-CLOSED INVARIANT (before parsing args, reading disk, or opening network):
  // unset / "0" -> dry run; "1" -> only with every static live gate (key source, operator + distinct treasury, strict
  // HTTPS endpoints, candidate source, package allowlist); anything else -> exit 2.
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

  try {
    for (let i = 0; i < args.length; i += 1) {
      if (args[i] === '--help' || args[i] === '-h') {
        stdout(`${CLI_USAGE}\n`);
        return 0;
      } else if (args[i] === '--once') {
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

  const config = deps.config ?? loadSuiConfig(effectiveEnv);
  const keeper = deps.keeper ?? createSuiKeeper({
    config,
    ...(deps.rpc ? { rpc: deps.rpc } : {}),
    ...(deps.candidates ? { candidates: deps.candidates } : {}),
    ...(deps.producer ? { producer: deps.producer } : {}),
    ...(deps.breaker ? { breaker: deps.breaker } : {}),
    ...(deps.gasPool ? { gasPool: deps.gasPool } : {}),
    ...(deps.now ? { now: deps.now } : {}),
  });

  return runKeeperLoop({ keeper, once, streamMode, pollMs, stdout });
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  runCli(process.argv.slice(2)).then(
    (code) => { process.exitCode = code; },
    (err) => {
      const code = err instanceof SuiLiveArmViolationError ? DISARMED_EXIT_CODE : 1;
      console.error(redactUrl('Sui keeper stopped due to invalid configuration or an internal error'));
      process.exitCode = code;
    },
  );
}
