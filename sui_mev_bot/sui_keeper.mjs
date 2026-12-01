import { createHash, randomUUID } from 'node:crypto';
import {
  appendFileSync, closeSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, renameSync,
  unlinkSync, writeFileSync,
} from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { MAINNET_CHAIN_IDENTIFIER, makeFailoverSuiRpc, redactUrl, rpcUrlsFromEnv } from './sui_rpc.mjs';
import {
  buildDeepBookLstArbPtb, buildLendingLiquidationPtb, encodePtb, epochMs, evaluatePtbProfitability,
  exactUint, normalizeAddress, suiGasMist,
} from './ptb_builder.mjs';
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

const DRY_RUN = 'DRY_RUN_SUI_PTB_KEEPER';
const SUI_TYPE = '0x2::sui::SUI';
const MAX_FILE_BYTES = 1_048_576;
const MAX_CANDIDATES = 100;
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
  return Object.freeze({
    liveArmed: armed === '1',
    chainIdentifier,
    rpcUrls: Object.freeze(rpcUrlsFromEnv(env)),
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
    shioBidBps: exactUint(env.SUI_MEV_SHIO_BID_BPS ?? '0', 'Shio bid bps', 0n, 10_000n),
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

export function createSuiBreaker({
  stateDir = STATE_DIR, limitMist = 100_000_000n, windowMs = 3_600_000, writeHalt = writeAtomic,
} = {}) {
  const limit = amount(limitMist, 'revert gas limit');
  const window = epochMs(windowMs);
  const statePath = join(stateDir, 'breaker_state.json');
  const haltPath = join(stateDir, 'HALT');
  let opened = false;
  let fault;

  function assessment(nowMs, revertMist) {
    if (fault) return { blocked: true, reason: fault };
    try {
      const now = epochMs(nowMs);
      const halted = Boolean(stat(haltPath));
      if (halted && revertMist === undefined) return { blocked: true, reason: 'HALT' };
      mkdirSync(stateDir, { recursive: true });
      const info = stat(statePath);
      if (!info && opened) throw error('Sui breaker state is missing');
      const state = info ? readJson(statePath, info) : { version: 1, tripped: false, reverts: [] };
      if (!info) writeAtomic(statePath, stringify(state) + '\n', true);
      if (state?.version !== 1 || typeof state.tripped !== 'boolean' || !Array.isArray(state.reverts)) {
        throw error('Invalid Sui breaker state');
      }
      if (state.tripped) return { blocked: true, reason: 'BREAKER_TRIPPED' };
      const reverts = state.reverts.map((entry) => {
        const at = epochMs(entry.at);
        if (at > now) throw error('Invalid Sui breaker timestamp');
        return { at, mist: amount(entry.mist, 'recorded revert gas') };
      }).filter(({ at }) => now - at < window);
      if (revertMist !== undefined) reverts.push({ at: now, mist: amount(revertMist, 'revert gas') });
      const spentMist = reverts.reduce((sum, entry) => sum + entry.mist, 0n);
      const tripped = spentMist >= limit;
      if (revertMist !== undefined || tripped) {
        const body = stringify({ version: 1, tripped, reverts });
        if (Buffer.byteLength(body) > MAX_FILE_BYTES) throw error('Sui breaker state exceeds size limit');
        writeAtomic(statePath, body + '\n');
      }
      opened = true;
      if (halted) return { blocked: true, reason: 'HALT', spentMist };
      if (!tripped) return { blocked: false, reason: 'READY', spentMist };
      try {
        writeHalt(haltPath, redactUrl('HALT: rolling revert gas limit reached') + '\n');
        if (!stat(haltPath)) throw error('Sui HALT latch is missing');
      } catch {
        fault = 'HALT_WRITE_FAILED';
      }
      return { blocked: true, reason: fault ?? 'BREAKER_TRIPPED', spentMist };
    } catch {
      fault = 'BREAKER_STATE_ERROR';
      return { blocked: true, reason: fault };
    }
  }

  return Object.freeze({
    status: (nowMs = Date.now()) => assessment(nowMs),
    recordRevert: (mist, nowMs = Date.now()) => assessment(nowMs, mist),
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
  config = loadSuiConfig(), rpc = makeFailoverSuiRpc(config.rpcUrls, { chainIdentifier: config.chainIdentifier }),
  candidates = () => config.candidatesFile ? readJson(config.candidatesFile, stat(config.candidatesFile)) : [],
  breaker = createSuiBreaker({ stateDir: config.stateDir, limitMist: config.revertGasLimitMist,
    windowMs: config.revertWindowMs }),
  gasPool = null,
  signer, verifyTreasury, now = Date.now,
} = {}) {
  const pending = join(config.stateDir, 'submission_pending');
  const activeGasPool = gasPool ?? (config.liveArmed ? null : new SuiGasCoinPoolN16({ env: { SUI_MEV_LIVE_ARMED: '0' } }));
  let inFlight;
  let lastCheckpoint;
  let telemetryFault = false;
  const fresh = (timestamp) => {
    const age = epochMs(now()) - epochMs(timestamp);
    return age >= 0 && age <= config.maxAgeMs;
  };

  function status() {
    return {
      mode: config.liveArmed ? 'EXTERNAL_SIGNER_SUI_PTB_KEEPER' : DRY_RUN,
      timestampMs: epochMs(now()), reason: 'SCAN_COMPLETE', candidates: 0, simulated: 0,
      reverted: 0, rejected: 0, profitable: 0, submitted: 0,
    };
  }

  async function checkpoint() {
    const seq = amount(await rpc.sui_getLatestCheckpointSequenceNumber(), 'checkpoint sequence', 0n);
    if (lastCheckpoint !== undefined && seq < lastCheckpoint) throw error('Regressed Sui checkpoint sequence');
    const data = await rpc.sui_getCheckpoint(seq.toString());
    if (amount(data?.sequenceNumber, 'checkpoint sequence', 0n) !== seq) throw error('Sui checkpoint mismatch');
    const timestamp = epochMs(data.timestampMs);
    if (fresh(timestamp)) lastCheckpoint = seq;
    return { seq, timestamp };
  }

  function gate() {
    if (telemetryFault) return 'TELEMETRY_WRITE_FAILED';
    const state = breaker.status(now());
    if (state.blocked) return state.reason;
    if (stat(pending)) return 'SUBMISSION_RECONCILIATION_REQUIRED';
    return null;
  }

  function snapshotFresh(row, head) {
    return row.seq <= head.seq && head.seq - row.seq <= config.maxCheckpointLag &&
      fresh(head.timestamp) && fresh(row.oracleMs);
  }

  async function handoff(row, request, report) {
    const netFloor = valueInMist(row.ptb.minProfitUnits, row.ptb.assetType, row.valuation);
    if (netFloor < config.minNetProfitMist + config.maxGasBudgetMist) return 'LIVE_PROFIT_FLOOR_REQUIRED';
    if (await verifyTreasury(request) !== true) return 'TREASURY_UNVERIFIED';
    const head = await checkpoint();
    if (!snapshotFresh(row, head) || epochMs(now()) > request.expiresAtMs) return 'STALE_CANDIDATE';
    const blocked = gate();
    if (blocked) return blocked;
    const fingerprint = createHash('sha256').update(Buffer.from(request.bytes, 'base64')).digest('hex');
    try {
      writeExclusive(pending, redactUrl(stringify({ fingerprint, timestampMs: epochMs(now()) })) + '\n');
    } catch {
      return 'SUBMISSION_LOCK_FAILED';
    }
    const state = breaker.status(now());
    const expired = epochMs(now()) > request.expiresAtMs;
    if (state.blocked || expired) {
      unlinkSync(pending);
      return state.blocked ? state.reason : 'STALE_CANDIDATE';
    }
    let outcome;
    try {
      outcome = await signer(request);
      if (!['success', 'failure'].includes(outcome?.status)) return 'SUBMISSION_RECONCILIATION_REQUIRED';
      if (outcome.status === 'failure') {
        const spent = suiGasMist(outcome.gasUsed);
        if (spent > 0n) {
          const charged = breaker.recordRevert(spent, now());
          if (['BREAKER_STATE_ERROR', 'HALT_WRITE_FAILED'].includes(charged.reason)) return charged.reason;
        }
      }
      report.submitted += 1;
      unlinkSync(pending);
    } catch {
      return 'SUBMISSION_RECONCILIATION_REQUIRED';
    }
    return outcome.status === 'success' ? 'SUBMISSION_CONFIRMED' : 'SUBMISSION_REVERTED';
  }

  async function scan(report) {
    const blocked = gate();
    if (blocked) return blocked;
    if (config.liveArmed && (typeof signer !== 'function' || typeof verifyTreasury !== 'function' ||
        !config.operator || !config.treasury)) return 'LIVE_GATES_REQUIRED';
    if (await rpc.sui_getChainIdentifier() !== config.chainIdentifier) return 'CHAIN_MISMATCH';
    const head = await checkpoint();
    if (!fresh(head.timestamp)) return 'STALE_CHECKPOINT';
    const entries = await candidates({ rpc, checkpoint: head.seq, checkpointMs: head.timestamp });
    if (!Array.isArray(entries) || entries.length > MAX_CANDIDATES) return 'INVALID_CANDIDATE_FEED';
    report.candidates = entries.length;
    if (!entries.length) return 'NO_CANDIDATES';
    if (!config.operator || !config.treasury) return 'ADDRESSES_REQUIRED';
    const balance = await rpc.suix_getBalance(config.operator, SUI_TYPE);
    const total = amount(balance?.totalBalance, 'operator balance', 0n);
    if (typeof balance.coinType !== 'string' || !/^0x0*2::sui::SUI$/.test(balance.coinType) ||
        total < config.minOperatorSui || (config.liveArmed && total < config.maxGasBudgetMist)) return 'LOW_OPERATOR_GAS';
    const gasPrice = amount(await rpc.sui_getReferenceGasPrice(), 'reference gas price').toString();
    for (const entry of entries) {
      const blocked = gate();
      if (blocked) return blocked;
      try {
        const seq = amount(entry?.checkpoint, 'candidate checkpoint', 0n);
        const oracleMs = epochMs(entry.oracleMs);
        if (!snapshotFresh({ seq, oracleMs }, head)) throw error('Stale Sui candidate');
        const build = entry.kind === 'lst' ? buildDeepBookLstArbPtb
          : entry.kind === 'lending' ? buildLendingLiquidationPtb : null;
        if (!build) throw error('Invalid Sui candidate kind');
        const ptb = build({ ...entry.plan, treasury: config.treasury });
        const bytes = encodePtb(ptb);
        report.simulated += 1;
        const inspection = await rpc.sui_devInspectTransactionBlock(config.operator, bytes, gasPrice);
        if (inspection?.effects?.status?.status !== 'success' || inspection.error) {
          report.reverted += 1;
          continue;
        }
        const profit = observedProfit(inspection, ptb);
        const quote = evaluatePtbProfitability({
          grossEdgeMist: valueInMist(profit, ptb.assetType, entry.valuation),
          gasUsed: inspection.effects.gasUsed, minNetProfitMist: config.minNetProfitMist,
          shioBidBps: config.shioBidBps, nowMs: now(), checkpointMs: head.timestamp, oracleMs, maxAgeMs: config.maxAgeMs,
        });
        if (!quote.ok) {
          report.rejected += 1;
          continue;
        }
        let gasPoolLease = null;
        if (!config.liveArmed && activeGasPool) {
          const dryPtbId = `sui_dryrun_${head.seq.toString()}_${report.simulated}`;
          const leaseBudget = quote.gasMist > 0n ? quote.gasMist : config.maxGasBudgetMist;
          const lease = activeGasPool.reservePtb({
            ptbId: dryPtbId,
            requiredGasBudgetMist: leaseBudget,
            ownedObjects: Array.isArray(entry.ownedObjects) ? entry.ownedObjects : [],
            sharedObjects: Array.isArray(entry.sharedObjects) ? entry.sharedObjects : [],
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
          gasPoolLease = {
            ptbId: dryPtbId,
            leasedGasCoinId: lease.leasedGasCoinId,
            leasedGasCoinVersion: lease.leasedGasCoinVersion,
          };
          activeGasPool.releasePtb({
            ptbId: dryPtbId,
            gasSpentMist: 0n,
            settled: false,
            env: { SUI_MEV_LIVE_ARMED: '0' },
          });
          report.gasPoolStatus = activeGasPool.poolStatus();
        }
        report.profitable += 1;
        report.latestQuote = {
          grossEdgeMist: valueInMist(profit, ptb.assetType, entry.valuation),
          gasMist: quote.gasMist, directNetMist: quote.directNetMist, shioBidMist: quote.shio.bidMist,
          shioNetMist: quote.shioNetMist,
          ...(gasPoolLease ? { gasPoolLease } : {}),
        };
        if (config.liveArmed) {
          if (quote.gasMist >= config.maxGasBudgetMist) return 'SIMULATED_GAS_ABOVE_BUDGET';
          const request = Object.freeze({
            chainIdentifier: config.chainIdentifier, sender: config.operator, treasury: config.treasury,
            bytes, gasPrice, gasBudgetMist: config.maxGasBudgetMist.toString(),
            expiresAtMs: Math.min(oracleMs, head.timestamp) + config.maxAgeMs,
          });
          return await handoff({ seq, oracleMs, ptb, valuation: entry.valuation }, request, report);
        }
      } catch {
        report.rejected += 1;
      }
    }
    return report.reason;
  }

  async function tickOnce() {
    const report = status();
    try { report.reason = await scan(report); } catch { report.reason = 'SCAN_FAILED_CLOSED'; }
    try {
      mkdirSync(config.stateDir, { recursive: true });
      writeStatus(config.stateDir, report);
    } catch {
      telemetryFault = true;
      report.reason = 'TELEMETRY_WRITE_FAILED';
    }
    return report;
  }

  return Object.freeze({
    tick() {
      inFlight ??= tickOnce().finally(() => { inFlight = undefined; });
      return inFlight;
    },
  });
}

export { SuiGasCoinPoolN16, SUI_MIN_POOL_GAS_RESERVE_MIST, SUI_DEFAULT_POOL_SIZE, SUI_DEFAULT_FINALITY_MS };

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
  const pool = gasPool ?? new SuiGasCoinPoolN16({ ...(poolOptions ?? {}), env });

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
      ? toStrictBigInt(hop.feePpm, 'feePpm', { min: 0n, max: MC_FEE_PPM - 1n })
      : hop.feeBps !== undefined && hop.feeBps !== null
        ? toStrictBigInt(hop.feeBps, 'feeBps', { min: 0n, max: MC_BPS - 1n }) * 100n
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

async function main(args) {
  let once = false;
  let pollMs = 1000;
  for (let i = 0; i < args.length; i += 1) {
    if (args[i] === '--once') once = true;
    else if (args[i] === '--poll-ms') pollMs = epochMs(args[++i]);
    else throw error('Usage: node sui_keeper.mjs [--once] [--poll-ms <ms>]');
  }
  if (pollMs > 2_147_483_647) throw error('Polling interval too large');
  const keeper = createSuiKeeper();
  let stopping = false;
  process.once('SIGINT', () => { stopping = true; });
  process.once('SIGTERM', () => { stopping = true; });
  do {
    const report = await keeper.tick();
    console.log(redactUrl(stringify(report)));
    if (once && !['SCAN_COMPLETE', 'NO_CANDIDATES', 'HALT'].includes(report.reason)) process.exitCode = 1;
    if (once || stopping) break;
    await new Promise((done) => setTimeout(done, pollMs));
  } while (!stopping);
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  main(process.argv.slice(2)).catch(() => {
    console.error(redactUrl('Sui keeper stopped due to invalid configuration or an internal error'));
    process.exitCode = 1;
  });
}
