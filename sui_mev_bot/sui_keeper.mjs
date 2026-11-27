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
  signer, verifyTreasury, now = Date.now,
} = {}) {
  const pending = join(config.stateDir, 'submission_pending');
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
        report.profitable += 1;
        report.latestQuote = {
          grossEdgeMist: valueInMist(profit, ptb.assetType, entry.valuation),
          gasMist: quote.gasMist, directNetMist: quote.directNetMist, shioBidMist: quote.shio.bidMist,
          shioNetMist: quote.shioNetMist,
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
