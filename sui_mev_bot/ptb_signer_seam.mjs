/**
 * APEX Sui PTB signer seam, live Ed25519 signer, signer lock & durable pre-send journal (Lane B).
 *
 * Posture:
 *   - Disarmed by default: `SUI_MEV_LIVE_ARMED` unset / "0" keeps every path dry-run. `LIVE_BROADCAST_CAPABLE` (the
 *     module's static posture) stays `false`; a live signer instance reports `broadcastCapable === true` ONLY while
 *     armed + valid keypair + signer lock held + zero HALT / GLOBAL_HALT files + fresh SUI gas above the floor, and
 *     each transaction must additionally pass an exact dry run of the very bytes it signs.
 *   - `enforceLiveArmingPreflight(env)` runs BEFORE any disk or network I/O: anything but "0" / "1" (and "1" without
 *     a key source, operator + distinct treasury, strict HTTPS endpoints, a candidate source and a package allowlist)
 *     fails closed (CLI exit `2`). `enforceDisarmedCli(env)` remains the strict dry-run-only guard.
 *
 * Submission lifecycle (`createPtbSubmissionSeam`):
 *   lease a disjoint owned gas coin -> frozen request (SHA-256 PTB fingerprint + bound gas coin ref) -> treasury /
 *   PTB safety verification -> live `prepare`: TransactionData BCS, pre-send digest, exact dry run (digest parity, gas
 *   within budget, profit floor) -> freshness + HALT re-check -> durable `submission_pending` (fsync'd temp file
 *   published by an exclusive hard link + directory fsync) holding the pre-send `txDigest` -> breaker re-check ->
 *   sign + broadcast (direct RPC) -> settle from effects.
 *   Ambiguous outcomes keep the pending record AND the leased gas coin quarantined; `reconcilePending()` looks the
 *   pre-send digest up on chain first and never re-sends.
 */

import { createHash, randomUUID } from 'node:crypto';
import {
  closeSync, fsyncSync, linkSync, lstatSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, statSync, writeFileSync,
} from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { epochMs, exactUint, suiGasMist } from './ptb_builder.mjs';
import { DEFAULT_RPC_URL, distinctSuiProviders, isGraphqlUrl, redactUrl, validateArmedSuiRpcUrl } from './sui_rpc.mjs';
import {
  commandArguments, decodeTransactionData, decodeTransactionKind, encodeTransactionData, fromBase64Strict, normalizeSuiAddress,
  sameTypeTag,
} from './sui_bcs_ptb.mjs';
import { suiTransactionDigest, verifySuiTransactionSignature } from './sui_ed25519_signer.mjs';
import {
  LIVE_BROADCAST_CAPABLE as GAS_POOL_LIVE_BROADCAST_CAPABLE,
  SUI_MIN_POOL_GAS_RESERVE_MIST,
  SuiLiveArmViolationError,
  assertSuiDisarmed,
} from './gas_coin_pool_n16.mjs';

export const SUI_SIGNER_SEAM_SCHEMA = 'apex.sui_mev_bot.ptb_signer_seam.v1';
export const SUI_PRESEND_JOURNAL_SCHEMA = 'apex.sui_mev_bot.presend_journal.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const LANE_B_PROMOTION_REQUIRED = true;
export const DISARMED_EXIT_CODE = 2;
/** Grace after a frozen request's `expiresAtMs` before an unresolved pending submission is quarantined & cleared. */
export const DEFAULT_PENDING_RECONCILE_GRACE_MS = 120_000;
/** Gas telemetry older than this is "unread": the fleet supervisor sees MISSING_TELEMETRY_FAIL_CLOSED, never a breach. */
export const GAS_TELEMETRY_MAX_AGE_MS = 30_000;
/** Balance cache TTL ceiling, strictly below GAS_TELEMETRY_MAX_AGE_MS so cached balances never age past freshness. */
export const MAX_BALANCE_CACHE_TTL_MS = 25_000;

const REPO_ROOT = fileURLToPath(new URL('../', import.meta.url));
export const DEFAULT_SIGNER_LOCK_DIR = join(REPO_ROOT, 'state', 'paper');
export const DEFAULT_GLOBAL_HALT_FILE = join(REPO_ROOT, 'state', 'paper', 'GLOBAL_HALT');
export const DEFAULT_SUI_HALT_FILE = join(REPO_ROOT, 'state', 'paper', 'sui_mev_bot', 'HALT');

/** Framework calls a signed PTB may make; every other 0x1 / 0x2 / 0x3 function (transfer::*, pay::*, ...) is refused. */
export const FRAMEWORK_CALL_ALLOWLIST = Object.freeze(new Set([
  '0x2::coin::value', '0x2::coin::split', '0x2::coin::join', '0x2::coin::into_balance', '0x2::coin::from_balance',
  '0x2::coin::zero', '0x2::coin::destroy_zero', '0x2::balance::value', '0x2::balance::split', '0x2::balance::join',
  '0x2::balance::zero', '0x2::balance::destroy_zero',
].map((target) => {
  const [pkg, mod, fn] = target.split('::');
  return `${normalizeSuiAddress(pkg)}::${mod}::${fn}`;
})));
const FRAMEWORK_PACKAGES = new Set(['0x1', '0x2', '0x3'].map(normalizeSuiAddress));
const TX_DIGEST_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

const stringify = (value) => JSON.stringify(value, (_, entry) => (typeof entry === 'bigint' ? entry.toString() : entry));

/**
 * Fail-closed CLI disarmed guard. Must be called BEFORE any CLI flag side-effects,
 * filesystem directory creation, state reads, or network calls.
 * Throws `SuiLiveArmViolationError` (mapped to exit code `2`) on any non-"0" SUI_MEV_LIVE_ARMED.
 */
export function enforceDisarmedCli(env = process.env) {
  return assertSuiDisarmed(env);
}

// -----------------------------------------------------------------------------------------------------------------
// Static arming preflight (no disk or network I/O)
// -----------------------------------------------------------------------------------------------------------------

function envUrls(value) {
  return [...new Set(String(value ?? '').trim().split(/[\s,]+/).filter(Boolean))];
}

/** Comma / whitespace separated package ids (strict 0x addresses); framework packages can never be allowlisted whole. */
export function parseAllowedPackages(value) {
  const out = new Set();
  for (const item of envUrls(value)) {
    const pkg = normalizeSuiAddress(item);
    if (FRAMEWORK_PACKAGES.has(pkg)) throw new SuiLiveArmViolationError('SUI_MEV_ALLOWED_PACKAGES may not allowlist framework packages');
    out.add(pkg);
  }
  return out;
}

/**
 * Static live-arming preflight, run before ANY disk or network I/O.
 *   unset / "0" -> `{ armed: false }` (dry run); "1" -> every static live gate must hold; anything else -> refused.
 * Throws `SuiLiveArmViolationError` with reason codes only (never URLs, paths or key material).
 */
export function enforceLiveArmingPreflight(env = process.env) {
  if (env == null || typeof env !== 'object') throw new SuiLiveArmViolationError('Environment missing; cannot verify SUI_MEV_LIVE_ARMED');
  if (String(env.APEX_SUI_SHIO_ENDPOINT ?? '').trim()) throw new SuiLiveArmViolationError('SHIO_ENDPOINT_REMOVED');
  const raw = env.SUI_MEV_LIVE_ARMED;
  if (raw === undefined || raw === '0') return Object.freeze({ armed: false });
  if (raw !== '1') throw new SuiLiveArmViolationError('SUI_MEV_LIVE_ARMED must be exactly "0" (dry run) or "1" (armed)');
  const problems = [];
  const inline = String(env.APEX_SUI_PRIVATE_KEY ?? '').trim();
  const keyFile = String(env.APEX_SUI_PRIVATE_KEY_FILE ?? '').trim();
  if (!inline && !keyFile) problems.push('SUI_KEY_MISSING');
  if (inline && keyFile) problems.push('SUI_KEY_SOURCE_AMBIGUOUS');
  let operator = null;
  let treasury = null;
  try {
    operator = env.SUI_MEV_OPERATOR ? normalizeSuiAddress(String(env.SUI_MEV_OPERATOR)) : null;
    treasury = env.SUI_MEV_TREASURY ? normalizeSuiAddress(String(env.SUI_MEV_TREASURY)) : null;
  } catch {
    problems.push('INVALID_OPERATOR_OR_TREASURY');
  }
  if (!operator || !treasury) problems.push('OPERATOR_AND_TREASURY_REQUIRED');
  else if (operator === treasury || BigInt(operator) === 0n || BigInt(treasury) === 0n) problems.push('TREASURY_MUST_BE_DISTINCT_COLD_WALLET');
  const rpcUrls = envUrls(env.APEX_SUI_RPC_URLS?.trim() ? env.APEX_SUI_RPC_URLS : env.APEX_SUI_RPC_URL);
  const graphqlUrls = envUrls(env.APEX_SUI_GRAPHQL_URLS?.trim() ? env.APEX_SUI_GRAPHQL_URLS : env.APEX_SUI_GRAPHQL_URL);
  // With no URL configured the keeper uses the public Sui GraphQL mainnet endpoint (HTTPS).
  const allUrls = rpcUrls.length || graphqlUrls.length ? [...rpcUrls, ...graphqlUrls] : [DEFAULT_RPC_URL];
  const validUrls = [];
  for (const url of allUrls) {
    const verdict = validateArmedSuiRpcUrl(url, { allowLoopbackHttp: false });
    if (!verdict.ok) problems.push(`RPC_URL_${verdict.reason}`);
    else validUrls.push(url);
  }
  const grpc = String(env.APEX_SUI_GRPC_URL ?? '').trim();
  if (grpc) {
    const verdict = validateArmedSuiRpcUrl(grpc, { allowLoopbackHttp: false, allowGrpc: true });
    if (!verdict.ok) problems.push(`GRPC_URL_${verdict.reason}`);
  }
  const allowLegacy = env.APEX_SUI_ALLOW_LEGACY_JSONRPC === '1';
  if (!validUrls.some(isGraphqlUrl) && !allowLegacy) {
    problems.push('GRAPHQL_EXECUTION_ENDPOINT_REQUIRED');
  } else if (distinctSuiProviders(validUrls, { graphqlOnly: !allowLegacy }).size < 2) {
    problems.push(allowLegacy ? 'ARMED_NEEDS_TWO_RPC_HOSTS' : 'ARMED_NEEDS_TWO_GRAPHQL_HOSTS');
  }
  const registry = String(env.SUI_MEV_REGISTRY_FILE ?? '').trim();
  if (!registry && !String(env.SUI_MEV_CANDIDATES_FILE ?? '').trim()) problems.push('CANDIDATE_SOURCE_REQUIRED');
  let allowed = new Set();
  try {
    allowed = parseAllowedPackages(env.SUI_MEV_ALLOWED_PACKAGES);
  } catch {
    problems.push('INVALID_PACKAGE_ALLOWLIST');
  }
  // W69 round 2: armed always needs the operator's package PIN, registry or not. A registry never widens it; the armed
  // CLI refuses to start (REGISTRY_PACKAGE_NOT_ALLOWLISTED) if an enabled route or lender pair needs a package outside it.
  if (allowed.size === 0) problems.push('PACKAGE_ALLOWLIST_REQUIRED');
  if (problems.length) throw new SuiLiveArmViolationError(`Sui live arming refused: ${[...new Set(problems)].join(', ')}`);
  return Object.freeze({ armed: true, operator, treasury });
}

// -----------------------------------------------------------------------------------------------------------------
// Fail-closed HALT / GLOBAL_HALT probes
// -----------------------------------------------------------------------------------------------------------------

/** A HALT file counts as present on ANY probe error other than ENOENT (and a dangling symlink still counts). */
export function haltFilePresent(file, { stat = statSync, lstat = lstatSync } = {}) {
  try {
    stat(file);
    return true;
  } catch (err) {
    if (err?.code !== 'ENOENT') return true;
    try {
      lstat(file);
      return true;
    } catch (inner) {
      return inner?.code !== 'ENOENT';
    }
  }
}

export function checkHaltFiles(files, probes = {}) {
  for (const file of files) {
    if (haltFilePresent(file, probes)) {
      return Object.freeze({
        halted: true,
        reason: basename(file) === 'GLOBAL_HALT' ? 'GLOBAL_HALT' : 'HALT',
        file: `${basename(dirname(file))}/${basename(file)}`,
      });
    }
  }
  return Object.freeze({ halted: false, reason: null, file: null });
}

/** state/paper/GLOBAL_HALT + state/paper/sui_mev_bot/HALT always, plus `<stateDir>/HALT` and `<stateDir>/../GLOBAL_HALT`. */
export function defaultSuiHaltFiles(stateDir = null, extra = []) {
  const files = [DEFAULT_GLOBAL_HALT_FILE, DEFAULT_SUI_HALT_FILE];
  if (stateDir) files.push(join(resolve(stateDir), 'HALT'), join(dirname(resolve(stateDir)), 'GLOBAL_HALT'));
  for (const file of extra) if (typeof file === 'string' && file.trim()) files.push(file.trim());
  return Object.freeze([...new Set(files.map((file) => resolve(file)))]);
}

// -----------------------------------------------------------------------------------------------------------------
// Exclusive OS signer lock: state/paper/.signer_lock_sui_<addr>.lock
// -----------------------------------------------------------------------------------------------------------------

const LOCKS_HELD_IN_PROCESS = new Set();
const pidAlive = (pid) => {
  try {
    return process.kill(pid, 0);
  } catch (err) {
    return err?.code === 'EPERM'; // EPERM: the process exists
  }
};
const readLockPid = (file) => {
  try {
    const pid = JSON.parse(readFileSync(file, 'utf8'))?.pid;
    return Number.isSafeInteger(pid) && pid > 0 ? pid : null;
  } catch {
    return null;
  }
};

// The lock's own random token. ext4 hands a freed inode number straight to the next file, so (dev, ino) alone cannot tell
// our lock from a replacement written a moment later (Linux CI, W65 #637); the token in the content can.
const readLockToken = (file) => {
  try {
    const token = JSON.parse(readFileSync(file, 'utf8'))?.token;
    return typeof token === 'string' && token.length >= 16 ? token : null;
  } catch {
    return null;
  }
};

export function suiSignerLockPath(address, dir = DEFAULT_SIGNER_LOCK_DIR) {
  return join(dir, `.signer_lock_sui_${normalizeSuiAddress(address)}.lock`);
}

const safeLstat = (file) => {
  try {
    return lstatSync(file, { bigint: true });
  } catch {
    return null;
  }
};
const sameFile = (a, b) => Boolean(a && b && a.ino === b.ino && a.dev === b.dev);

/**
 * Remove a dead holder's lock under the exclusive reaper lock `<lock>.reap`. `.reap` is published atomically via a
 * temp file + `linkSync`, and both `.reap` and `<lock>` are verified by inode (`lstatSync(..., { bigint: true })`)
 * before every `rmSync` so concurrent reapers can never unlink a newly-linked lock or another reaper's `.reap`.
 */
function reapStaleLock(file, holder, holderStat, pid, isAlive, holderToken = null) {
  const reap = `${file}.reap`;
  const take = () => {
    const tmp = `${reap}.${pid}.${randomUUID()}.tmp`;
    try {
      writeFileSync(tmp, JSON.stringify({ pid }), { flag: 'wx', mode: 0o600 });
      const st = lstatSync(tmp, { bigint: true });
      linkSync(tmp, reap);
      return st;
    } catch (err) {
      if (err?.code !== 'EEXIST') throw err;
      return null;
    } finally {
      rmSync(tmp, { force: true });
    }
  };
  let myReapStat = take();
  if (!myReapStat) {
    const staleReapStat = safeLstat(reap);
    const reaper = readLockPid(reap);
    if (!staleReapStat || reaper == null || (reaper !== pid && isAlive(reaper))) return false; // a live (or still-writing) reaper: back off
    if (!sameFile(safeLstat(reap), staleReapStat)) return false;
    rmSync(reap, { force: true }); // a dead reaper's leftover
    myReapStat = take();
    if (!myReapStat) return false;
  }
  try {
    if (!sameFile(safeLstat(reap), myReapStat)) return false;
    const currentLockStat = safeLstat(file);
    if (!currentLockStat) return true;
    // replaced by a new contender (the token catches a replacement that reused the freed inode number)
    if (!sameFile(currentLockStat, holderStat) || readLockPid(file) !== holder || readLockToken(file) !== holderToken) return false;
    rmSync(file, { force: true });
    return true;
  } finally {
    if (sameFile(safeLstat(reap), myReapStat)) rmSync(reap, { force: true });
  }
}

/**
 * Take the exclusive signer lock for `address`: a temp file hard-linked into place (atomic, fails if held). A live or
 * unreadable holder refuses; a dead holder (or a stale lock carrying this PID from a previous process) is reaped under
 * `<lock>.reap` with inode verification. A second signer in the same process is refused too.
 */
export function acquireSuiSignerLock({ address, dir = DEFAULT_SIGNER_LOCK_DIR, pid = process.pid, isAlive = pidAlive, now = Date.now } = {}) {
  const file = suiSignerLockPath(address, dir);
  const refuse = (reason) => Object.freeze({ ok: false, file, reason, release: () => false, held: () => false });
  if (LOCKS_HELD_IN_PROCESS.has(file)) return refuse('SIGNER_LOCK_HELD: this process already signs for this key');
  let released = false;
  let myLockStat = null;
  const myToken = randomUUID();
  const mine = () => sameFile(safeLstat(file), myLockStat) && readLockPid(file) === pid && readLockToken(file) === myToken;
  const release = () => {
    if (released) return false;
    released = true;
    LOCKS_HELD_IN_PROCESS.delete(file);
    if (mine()) {
      rmSync(file, { force: true });
      return true;
    }
    return false;
  };
  const held = () => !released && mine();
  try {
    mkdirSync(dir, { recursive: true });
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const tmp = `${file}.${pid}.${randomUUID()}.tmp`;
      let code = null;
      let tmpStat = null;
      try {
        writeFileSync(tmp, JSON.stringify({ pid, token: myToken, chain: 'sui', address: normalizeSuiAddress(address), acquiredAtUtc: new Date(now()).toISOString() }), { flag: 'wx', mode: 0o600 });
        tmpStat = lstatSync(tmp, { bigint: true });
        linkSync(tmp, file);
      } catch (err) {
        code = err?.code || 'ERROR';
      } finally {
        rmSync(tmp, { force: true });
      }
      if (!code) {
        myLockStat = tmpStat;
        LOCKS_HELD_IN_PROCESS.add(file);
        return Object.freeze({ ok: true, file, reason: null, release, held });
      }
      if (code !== 'EEXIST') return refuse(`SIGNER_LOCK_UNAVAILABLE (${code})`);
      const holderStat = safeLstat(file);
      const holder = readLockPid(file);
      const holderToken = readLockToken(file);
      if (!holderStat) continue;
      if (holder == null) return refuse('SIGNER_LOCK_CORRUPT: delete it once no keeper signs with this key');
      if (holder !== pid && isAlive(holder)) return refuse(`SIGNER_LOCK_HELD: pid ${holder} already signs for this key`);
      if (!sameFile(safeLstat(file), holderStat)) return refuse('SIGNER_LOCK_RACE: another keeper is reclaiming this lock');
      if (!reapStaleLock(file, holder, holderStat, pid, isAlive, holderToken)) return refuse('SIGNER_LOCK_RACE: another keeper is reclaiming this lock');
    }
  } catch (err) {
    return refuse(`SIGNER_LOCK_UNAVAILABLE (${err?.code || 'ERROR'})`);
  }
  return refuse('SIGNER_LOCK_RACE: another keeper is taking this lock');
}

// -----------------------------------------------------------------------------------------------------------------
// Durable writes (pre-send journal)
// -----------------------------------------------------------------------------------------------------------------

function fsyncDirectory(dir) {
  let fd;
  try {
    fd = openSync(dir, 'r');
    fsyncSync(fd);
  } catch (err) {
    // Windows cannot open / fsync a directory (EISDIR / EPERM); NTFS journals the rename itself.
    if (!['EISDIR', 'EPERM', 'EINVAL', 'EBADF', 'EACCES', 'ENOTSUP'].includes(err?.code)) throw err;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

/**
 * Write `body` durably: an fsync'd 0600 temp file atomically published by rename (or, with `exclusive`, by a hard link
 * that fails with EEXIST when the target already exists), then the directory is fsync'd.
 */
export function durableAtomicWrite(path, body, { exclusive = false } = {}) {
  const dir = dirname(path);
  mkdirSync(dir, { recursive: true });
  const temp = `${path}.${process.pid}.${randomUUID()}.tmp`;
  const fd = openSync(temp, 'wx', 0o600);
  try {
    writeFileSync(fd, body, 'utf8');
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
  try {
    if (exclusive) linkSync(temp, path);
    else renameSync(temp, path);
  } finally {
    rmSync(temp, { force: true });
  }
  fsyncDirectory(dir);
}

// -----------------------------------------------------------------------------------------------------------------
// Operator gas telemetry (fleet_supervisor GAS_BALANCE_KEYS contract)
// -----------------------------------------------------------------------------------------------------------------

/**
 * The operator's SUI balance as observed by the keeper. `fields()` carries the exact MIST string
 * `gas_balance_base_units` + `gasObservedAtMs` ONLY while the reading is at most `maxAgeMs` old: a stale or unread
 * balance is omitted so an armed supervisor reports MISSING_TELEMETRY_FAIL_CLOSED, never a false floor breach.
 */
export function createSuiGasTelemetry({ now = Date.now, maxAgeMs = GAS_TELEMETRY_MAX_AGE_MS, floorMist = SUI_MIN_POOL_GAS_RESERVE_MIST } = {}) {
  const floor = exactUint(typeof floorMist === 'bigint' ? floorMist : String(floorMist), 'gas floor', 0n);
  const maxAge = Number(exactUint(String(maxAgeMs), 'gas telemetry max age', 1n, 600_000n));
  let balance = null;
  let observedAtMs = null;
  let lastError = null;
  const fresh = () => {
    if (balance === null || observedAtMs === null) return null;
    const age = epochMs(now()) - observedAtMs;
    return age >= 0 && age <= maxAge ? Object.freeze({ balanceMist: balance, observedAtMs }) : null;
  };
  return Object.freeze({
    maxAgeMs: maxAge,
    floorMist: floor,
    record(balanceMist, atMs = now()) {
      balance = exactUint(typeof balanceMist === 'bigint' ? balanceMist : String(balanceMist), 'operator balance', 0n);
      observedAtMs = epochMs(atMs);
      lastError = null;
    },
    fail(code) {
      lastError = redactUrl(String(code ?? 'GAS_READ_FAILED')).slice(0, 64);
    },
    fresh,
    fields() {
      const reading = fresh();
      if (!reading) return { gasAsset: 'SUI', gasFresh: false, gasFloorMist: floor.toString(), ...(lastError ? { gasError: lastError } : {}) };
      return {
        gasAsset: 'SUI',
        gas_balance_base_units: reading.balanceMist.toString(),
        gasObservedAtMs: reading.observedAtMs,
        gasFresh: true,
        gasFloorMist: floor.toString(),
        gasFloorBreached: reading.balanceMist < floor,
      };
    },
  });
}

// -----------------------------------------------------------------------------------------------------------------
// Pre-sign PTB safety policy
// -----------------------------------------------------------------------------------------------------------------

function normalizedTarget(target) {
  const [pkg, mod, fn] = String(target).split('::');
  return `${normalizeSuiAddress(pkg)}::${mod}::${fn}`;
}

/**
 * Registry flash-loan lender calls (W68): exact `pkg::module::function` -> 'borrow' | 'repay'. They are allowlisted by
 * exact target only (a lender's package is never allowlisted whole for them), never in a framework package. Throws on
 * anything else.
 */
export function normalizeLenderCalls(raw) {
  const out = new Map();
  if (raw === null || raw === undefined) return out;
  const rows = raw instanceof Map ? [...raw.entries()] : Array.isArray(raw) ? raw : null;
  if (!rows) throw new TypeError('lenderCalls must be a Map or [target, role] pairs');
  for (const row of rows) {
    const [target, role] = Array.isArray(row) ? row : [];
    const parts = String(target).split('::');
    if (parts.length !== 3 || !/^[A-Za-z_]\w*$/.test(parts[1]) || !/^[A-Za-z_]\w*$/.test(parts[2])) throw new TypeError('lender call target is invalid');
    const norm = normalizedTarget(target);
    if (FRAMEWORK_PACKAGES.has(norm.split('::')[0])) throw new TypeError('a framework function cannot be a lender call');
    if ((role !== 'borrow' && role !== 'repay') || (out.has(norm) && out.get(norm) !== role)) throw new TypeError('lender call role is invalid');
    out.set(norm, role);
  }
  return out;
}

const NORMALIZED_LENDER_PAIRS = new WeakSet(); // results of normalizeLenderPairs only (never a caller-built object)

/**
 * Registry flash-loan lender PAIRS (W68 round 3): `[borrowTarget, repayTarget]` rows, one per declared lender. Returns
 * `{ roles: target -> 'borrow' | 'repay', pairs: borrowTarget -> Set(repayTarget) }`; a signed PTB may only repay a
 * borrow through a repay target its registry lender declared with it. Throws on anything else.
 */
export function normalizeLenderPairs(raw) {
  const pairs = new Map();
  const rows = raw === null || raw === undefined ? [] : Array.isArray(raw) ? raw : raw instanceof Set ? [...raw] : null;
  if (!rows) throw new TypeError('lenderPairs must be [borrowTarget, repayTarget] pairs');
  const flat = [];
  for (const row of rows) {
    if (!Array.isArray(row) || row.length !== 2) throw new TypeError('lender pair is invalid');
    flat.push([row[0], 'borrow'], [row[1], 'repay']);
  }
  const roles = normalizeLenderCalls(flat);
  for (const [borrow, repay] of rows) {
    const [b, r] = [normalizedTarget(borrow), normalizedTarget(repay)];
    if (b === r) throw new TypeError('lender pair borrow and repay must differ');
    pairs.set(b, (pairs.get(b) ?? new Set()).add(r));
  }
  const normalized = Object.freeze({ roles, pairs });
  NORMALIZED_LENDER_PAIRS.add(normalized);
  return normalized;
}

/**
 * Structural safety check of the TransactionKind about to be signed: strict decode (no Publish / Upgrade), the gas coin
 * is never an argument (no gas draining / transfer), every TransferObjects destination is a pure input equal to the
 * treasury, and every MoveCall targets an allowlisted package (framework calls only from FRAMEWORK_CALL_ALLOWLIST) or
 * is an exact registry lender call (`lenderPairs`). Lender calls must form an exact bijection (W68 round 3): a borrow
 * result is referenced only as its coin NestedResult(b, 0) and its receipt NestedResult(b, 1); the receipt is consumed
 * exactly once, by a repay command whose target the registry paired with that borrow target; each repay consumes
 * exactly one borrow receipt; and the borrow and repay counts match. Any other reference to a borrow result (Result(b),
 * NestedResult(b, k >= 2)) is LENDER_CALL_UNPAIRED.
 */
export function verifySignablePtb(kindBytes, { treasury, allowedPackages, lenderPairs = null }) {
  const problems = [];
  let kind;
  try {
    kind = decodeTransactionKind(typeof kindBytes === 'string' ? fromBase64Strict(kindBytes, 'kind bytes') : kindBytes);
  } catch {
    return Object.freeze({ ok: false, problems: ['PTB_DECODE_FAILED'] });
  }
  const treasuryNorm = normalizeSuiAddress(treasury);
  if (BigInt(treasuryNorm) === 0n) return Object.freeze({ ok: false, problems: Object.freeze(['ZERO_TREASURY_ADDRESS']) });
  const treasuryHex = treasuryNorm.slice(2);
  const allowed = allowedPackages instanceof Set ? allowedPackages : new Set();
  if (allowed.size === 0) problems.push('PACKAGE_ALLOWLIST_REQUIRED');
  let lenders;
  try {
    lenders = NORMALIZED_LENDER_PAIRS.has(lenderPairs) ? lenderPairs : normalizeLenderPairs(lenderPairs);
  } catch {
    return Object.freeze({ ok: false, problems: Object.freeze(['LENDER_CALLS_INVALID']) });
  }
  const targets = kind.commands.map((command) => (command.kind === 'MoveCall' ? normalizedTarget(command.target) : null));
  const roles = targets.map((target) => (target === null ? null : lenders.roles.get(target) ?? null));
  const receiptUses = new Map(); // borrow command index -> [consuming command index, ...]
  const strayRefs = new Set(); // borrow command indexes referenced other than as NestedResult(b, 0 | 1)
  kind.commands.forEach((command, index) => {
    for (const arg of commandArguments(command)) {
      if (!Number.isInteger(arg?.result) || roles[arg.result] !== 'borrow' || arg.index === 0) continue;
      if (arg.index === 1) receiptUses.set(arg.result, [...(receiptUses.get(arg.result) ?? []), index]);
      else strayRefs.add(arg.result);
    }
  });
  let borrows = 0;
  let repays = 0;
  kind.commands.forEach((command, index) => {
    if (roles[index] === 'borrow') {
      borrows += 1;
      const uses = receiptUses.get(index) ?? [];
      if (strayRefs.has(index) || uses.length !== 1 || roles[uses[0]] !== 'repay' || !lenders.pairs.get(targets[index])?.has(targets[uses[0]])) {
        problems.push(`LENDER_CALL_UNPAIRED@${index}`);
      }
    } else if (roles[index] === 'repay') {
      repays += 1;
      const receipts = command.args.filter((arg) => Number.isInteger(arg?.result) && roles[arg.result] === 'borrow' && arg.index === 1);
      if (receipts.length !== 1) problems.push(`LENDER_CALL_UNPAIRED@${index}`);
    }
    for (const arg of commandArguments(command)) if (arg.gasCoin === true) problems.push(`GAS_COIN_ARGUMENT@${index}`);
    if (command.kind === 'TransferObjects') {
      const dest = command.address;
      const input = Object.hasOwn(dest, 'input') ? kind.inputs[dest.input] : null;
      if (!input || input.kind !== 'pure' || input.bytes !== treasuryHex) problems.push(`TRANSFER_NOT_TO_TREASURY@${index}`);
    }
    if (command.kind === 'MoveCall') {
      const pkg = targets[index].split('::')[0];
      if (FRAMEWORK_PACKAGES.has(pkg) ? !FRAMEWORK_CALL_ALLOWLIST.has(targets[index]) : !allowed.has(pkg) && roles[index] === null) {
        problems.push(`MOVE_CALL_NOT_ALLOWED@${index}`);
      }
    }
  });
  if (borrows !== repays) problems.push('LENDER_CALL_COUNT_MISMATCH');
  return Object.freeze({ ok: problems.length === 0, problems: Object.freeze([...new Set(problems)]), commands: kind.commands.length });
}

// -----------------------------------------------------------------------------------------------------------------
// Default disarmed signer & seam plumbing
// -----------------------------------------------------------------------------------------------------------------

/**
 * Default disarmed signer stub: holds zero keys, attempts zero broadcasts,
 * and fails closed with `SuiLiveArmViolationError` if invoked to sign/execute.
 */
export function createDisarmedLaneASigner() {
  const broadcastsAttempted = 0;
  return Object.freeze({
    schema: SUI_SIGNER_SEAM_SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    laneBPromotionRequired: LANE_B_PROMOTION_REQUIRED,
    get broadcastsAttempted() {
      return broadcastsAttempted;
    },
    async verifyTreasury() {
      return false;
    },
    async signAndExecute() {
      throw new SuiLiveArmViolationError(
        'LANE_B_PROMOTION_REQUIRED: the disarmed signer stub cannot sign or broadcast live Sui transactions',
      );
    },
    async reconcilePending() {
      return Object.freeze({
        reconciled: false,
        reason: 'LANE_B_PROMOTION_REQUIRED',
        broadcastsAttempted: 0,
      });
    },
    describe() {
      return Object.freeze({
        schema: SUI_SIGNER_SEAM_SCHEMA,
        liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
        laneBPromotionRequired: LANE_B_PROMOTION_REQUIRED,
        gasPoolBroadcastCapable: GAS_POOL_LIVE_BROADCAST_CAPABLE,
        broadcastsAttempted,
      });
    },
  });
}

/**
 * Normalizes either a legacy `(signerFn, verifyTreasuryFn)` callback pair or a structured signer adapter
 * (`{ signAndExecute, verifyTreasury?, reconcilePending?, prepare? }`) behind the seam.
 */
export function resolveSignerSeam({ signer, verifyTreasury } = {}) {
  let signAndExecute = null;
  let verify = typeof verifyTreasury === 'function' ? verifyTreasury : null;
  let reconcilePending = null;
  let prepare = null;

  if (typeof signer === 'function') {
    signAndExecute = signer;
  } else if (signer && typeof signer === 'object') {
    if (signer.liveBroadcastCapable === false || signer.laneBPromotionRequired === true) {
      return Object.freeze({
        ready: false, reason: 'LANE_B_PROMOTION_REQUIRED', signAndExecute: null, verifyTreasury: null, reconcilePending: null, prepare: null,
      });
    }
    if (typeof signer.signAndExecute === 'function') {
      signAndExecute = (request, prepared) => signer.signAndExecute(request, prepared);
    }
    if (!verify && typeof signer.verifyTreasury === 'function') {
      verify = (request) => signer.verifyTreasury(request);
    }
    if (typeof signer.reconcilePending === 'function') {
      reconcilePending = (fingerprint, pending) => signer.reconcilePending(fingerprint, pending);
    }
    if (typeof signer.prepare === 'function') {
      prepare = (request) => signer.prepare(request);
    }
  }

  if (typeof signAndExecute !== 'function' || typeof verify !== 'function') {
    return Object.freeze({
      ready: false, reason: 'LIVE_GATES_REQUIRED', signAndExecute: null, verifyTreasury: null, reconcilePending: null, prepare: null,
    });
  }

  return Object.freeze({
    ready: true,
    reason: null,
    signAndExecute,
    verifyTreasury: verify,
    reconcilePending,
    prepare,
  });
}

/**
 * Builds a deeply frozen PTB execution request binding the exact BCS TransactionKind bytes,
 * SHA-256 deterministic idempotency fingerprint, and N=16 leased owned gas coin payment ref.
 */
export function buildFrozenPtbExecutionRequest({
  chainIdentifier,
  sender,
  treasury,
  bytes,
  gasPrice,
  gasBudgetMist,
  expiresAtMs,
  checkpointSeq = null,
  gasCoinLease = null,
  epoch = null,
  profitResult = null,
  minProfitUnits = null,
  assetType = null,
} = {}) {
  const fingerprint = createHash('sha256').update(Buffer.from(bytes, 'base64')).digest('hex');
  const gasPayment = gasCoinLease
    ? Object.freeze({
      ptbId: gasCoinLease.ptbId,
      coinId: gasCoinLease.leasedGasCoinId,
      version: String(gasCoinLease.leasedGasCoinVersion),
      digest: typeof gasCoinLease.leasedGasCoinDigest === 'string' ? gasCoinLease.leasedGasCoinDigest : null,
      balanceMist: gasCoinLease.leasedGasCoinBalanceMist.toString(),
    })
    : null;

  return Object.freeze({
    chainIdentifier,
    sender,
    treasury,
    bytes,
    gasPrice: String(gasPrice),
    gasBudgetMist: typeof gasBudgetMist === 'bigint' ? gasBudgetMist.toString() : String(gasBudgetMist),
    expiresAtMs,
    checkpointSeq: checkpointSeq !== null && checkpointSeq !== undefined ? String(checkpointSeq) : null,
    epoch: epoch !== null && epoch !== undefined ? String(epoch) : null,
    profitResult: Number.isInteger(profitResult) && profitResult >= 0 ? profitResult : null,
    minProfitUnits: minProfitUnits !== null && minProfitUnits !== undefined ? String(minProfitUnits) : null,
    assetType: typeof assetType === 'string' && assetType.trim() ? assetType : null,
    fingerprint,
    gasPayment,
  });
}

// -----------------------------------------------------------------------------------------------------------------
// Live Sui signer (Lane B)
// -----------------------------------------------------------------------------------------------------------------

function outcomeFromEffects(executed, base) {
  return Object.freeze({
    ...base,
    status: executed.status,
    digest: executed.digest,
    gasUsed: executed.gasUsed,
    effects: executed.effects,
    checkpoint: executed.checkpoint ?? null,
    error: executed.error ?? null,
  });
}

function balanceChangeOwner(owner) {
  const raw = typeof owner === 'string' ? owner : owner?.AddressOwner ?? owner?.address ?? null;
  return typeof raw === 'string' ? normalizeSuiAddress(raw) : null;
}

/**
 * Cross-checks the dry run's balance changes (the caller refuses a missing or empty list): the treasury's delta in the
 * PTB asset must reach the profit floor, and the operator may lose at most the gas budget in SUI and nothing in any
 * other coin. Returns null when consistent, else a refusal reason. Unparseable rows fail closed.
 */
function balanceChangeProblem(changes, { treasury, operator, assetType, minProfitUnits, gasBudgetMist }) {
  let treasuryDelta = 0n;
  let operatorSui = 0n;
  try {
    for (const change of changes) {
      const owner = balanceChangeOwner(change?.owner);
      const amount = typeof change?.amount === 'string' && /^-?[0-9]{1,40}$/.test(change.amount) ? BigInt(change.amount)
        : (typeof change?.amount === 'bigint' ? change.amount : null);
      if (owner === null || amount === null || typeof change?.coinType !== 'string') return 'LIVE_SIMULATION_BALANCE_CHANGES_INVALID';
      if (owner === treasury && assetType && sameTypeTag(change.coinType, assetType)) treasuryDelta += amount;
      if (owner === operator) {
        if (sameTypeTag(change.coinType, '0x2::sui::SUI')) operatorSui += amount;
        else if (amount < 0n) return 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS';
      }
    }
  } catch {
    return 'LIVE_SIMULATION_BALANCE_CHANGES_INVALID';
  }
  if (operatorSui < -gasBudgetMist) return 'LIVE_SIMULATION_OPERATOR_PRINCIPAL_LOSS';
  if (assetType && minProfitUnits !== null && treasuryDelta < minProfitUnits) return 'LIVE_SIMULATION_TREASURY_DELTA_BELOW_FLOOR';
  return null;
}

function profitFromSimulation(sim, profitResult) {
  const values = sim?.results?.[profitResult]?.returnValues;
  const bytes = values?.[0]?.[0];
  if (values?.length !== 1 || values[0][1] !== 'u64' || !Array.isArray(bytes) || bytes.length !== 8 ||
      !bytes.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) {
    return null;
  }
  return Buffer.from(bytes).readBigUInt64LE();
}

/**
 * Live Ed25519 signer adapter for `createPtbSubmissionSeam`. Fails closed at construction unless armed with a keypair
 * whose address is the configured operator, a distinct treasury, an RPC transport that can simulate / execute / look
 * up effects, gas telemetry, a non-empty package allowlist and the exclusive signer lock (taken here unless supplied).
 */
export function createLiveSuiSigner({
  config,
  rpc,
  keypair,
  gasTelemetry,
  env = process.env,
  haltFiles = null,
  lock = null,
  signerLockDir = null,
  allowLegacyJsonRpc = undefined,
  allowedPackages = null,
  lenderPairs = null,
  probes = {},
  now = Date.now,
} = {}) {
  const refuse = (message) => new SuiLiveArmViolationError(`Sui live signer refused: ${message}`);
  if (String(env?.APEX_SUI_SHIO_ENDPOINT ?? '').trim()) throw refuse('SHIO_ENDPOINT_REMOVED');
  if (!config || config.liveArmed !== true) throw refuse('SUI_MEV_LIVE_ARMED=1 is required');
  if (!keypair || typeof keypair.signTransactionData !== 'function') throw refuse('a valid Ed25519 keypair is required');
  const address = normalizeSuiAddress(keypair.address);
  if (!config.operator || normalizeSuiAddress(config.operator) !== address) throw refuse('SUI_MEV_OPERATOR must equal the signing key address');
  const treasury = config.treasury ? normalizeSuiAddress(config.treasury) : null;
  if (!treasury || BigInt(treasury) === 0n || treasury === address) {
    throw refuse('a non-zero treasury distinct from the operator is required');
  }
  for (const fn of ['simulateTransactionData', 'executeTransaction', 'getTransactionEffects']) {
    if (typeof rpc?.[fn] !== 'function') throw refuse(`RPC transport lacks ${fn}`);
  }
  if (!gasTelemetry || typeof gasTelemetry.fresh !== 'function') throw refuse('gas telemetry is required');
  const allowed = new Set([...(allowedPackages ?? [])].map((pkg) => normalizeSuiAddress(String(pkg))));
  if (allowed.size === 0) throw refuse('a non-empty package allowlist is required');
  for (const pkg of allowed) if (FRAMEWORK_PACKAGES.has(pkg)) throw refuse('framework packages may not be allowlisted whole');
  let lenders;
  try {
    lenders = normalizeLenderPairs(lenderPairs);
  } catch {
    throw refuse('registry lender pairs are invalid');
  }
  const legacy = allowLegacyJsonRpc ?? env?.APEX_SUI_ALLOW_LEGACY_JSONRPC === '1';
  const halts = haltFiles ?? defaultSuiHaltFiles(config.stateDir);
  const gasFloor = [config.minOperatorSui, config.maxGasBudgetMist, gasTelemetry.floorMist]
    .filter((v) => typeof v === 'bigint').reduce((a, b) => (b > a ? b : a), 0n);

  const signerLock = lock ?? acquireSuiSignerLock({ address, dir: signerLockDir ?? DEFAULT_SIGNER_LOCK_DIR, now });
  if (!signerLock?.ok) throw refuse(signerLock?.reason ?? 'SIGNER_LOCK_UNAVAILABLE');

  let closed = false;
  let broadcastsAttempted = 0;
  let lastGateFailure = null;
  const route = 'graphql_execute';

  function gates() {
    const reasons = [];
    if (closed || typeof signerLock.held !== 'function' || !signerLock.held()) reasons.push('SIGNER_LOCK_NOT_HELD');
    const halt = checkHaltFiles(halts, probes);
    if (halt.halted) reasons.push(halt.reason);
    const gas = gasTelemetry.fresh();
    if (!gas) reasons.push('GAS_TELEMETRY_STALE');
    else if (gas.balanceMist < gasFloor) reasons.push('LOW_OPERATOR_GAS');
    lastGateFailure = reasons[0] ?? null;
    return reasons;
  }

  async function verifyTreasury(request) {
    if (!request || normalizeSuiAddress(String(request.treasury ?? '0x0')) !== treasury) return false;
    if (normalizeSuiAddress(String(request.sender ?? '0x0')) !== address) return false;
    return verifySignablePtb(request.bytes, { treasury, allowedPackages: allowed, lenderPairs: lenders }).ok;
  }

  async function prepare(request) {
    const no = (reason) => Object.freeze({ ok: false, reason });
    const blocked = gates();
    if (blocked.length) return no(blocked[0]);
    if (!(await verifyTreasury(request))) return no('PTB_SAFETY_REJECTED');
    const pay = request.gasPayment;
    if (!pay?.coinId || !pay.version || typeof pay.digest !== 'string' || !TX_DIGEST_RE.test(pay.digest)) return no('GAS_COIN_REF_INCOMPLETE');
    if (request.epoch === null || request.epoch === undefined) return no('EXPIRATION_EPOCH_REQUIRED');
    let txBytes;
    try {
      txBytes = encodeTransactionData({
        kindBytes: request.bytes,
        sender: address,
        gasData: {
          payment: [{ objectId: pay.coinId, version: pay.version, digest: pay.digest }],
          owner: address,
          price: request.gasPrice,
          budget: request.gasBudgetMist,
        },
        expiration: { epoch: request.epoch },
      });
      const decoded = decodeTransactionData(txBytes);
      if (decoded.sender !== address || decoded.gasData.owner !== address || decoded.gasData.payment.length !== 1 ||
          decoded.gasData.payment[0].objectId !== normalizeSuiAddress(pay.coinId) || decoded.gasData.budget !== String(request.gasBudgetMist)) {
        return no('TX_BUILD_MISMATCH');
      }
    } catch {
      return no('TX_BUILD_FAILED');
    }
    const txDigest = suiTransactionDigest(txBytes);
    const txBytesB64 = txBytes.toString('base64');
    let sim;
    try {
      sim = await rpc.simulateTransactionData(txBytesB64);
    } catch {
      return no('LIVE_SIMULATION_UNAVAILABLE');
    }
    const executed = sim?.executed;
    if (!executed || executed.status !== 'success') return no('LIVE_SIMULATION_FAILED');
    if (executed.digest !== txDigest) return no('SIMULATION_DIGEST_MISMATCH');
    let gasMist;
    let grossGasMist;
    try {
      gasMist = suiGasMist(executed.gasUsed);
      grossGasMist = exactUint(executed.gasUsed.computationCost, 'computation cost', 1n) + exactUint(executed.gasUsed.storageCost, 'storage cost', 0n);
      if (grossGasMist > exactUint(String(request.gasBudgetMist), 'gas budget', 1n)) return no('LIVE_SIMULATION_GAS_ABOVE_BUDGET');
    } catch {
      return no('LIVE_SIMULATION_GAS_INVALID');
    }
    let profitUnits = null;
    if (request.profitResult != null || request.minProfitUnits != null) {
      if (!Array.isArray(sim.results) || sim.results.length === 0) return no('SIMULATION_RESULTS_MISSING');
      profitUnits = profitFromSimulation(sim, request.profitResult);
      if (profitUnits === null) return no('LIVE_SIMULATION_PROFIT_UNREADABLE');
      if (request.minProfitUnits != null && profitUnits < exactUint(String(request.minProfitUnits), 'minimum profit', 0n)) {
        return no('LIVE_SIMULATION_PROFIT_BELOW_FLOOR');
      }
    }
    // Unavailable evidence never skips the guard: without this dry run's balance changes nothing is signed.
    const changes = sim.balanceChanges;
    if (changes === undefined || changes === null) return no('LIVE_SIMULATION_BALANCE_CHANGES_MISSING');
    if (!Array.isArray(changes)) return no('LIVE_SIMULATION_BALANCE_CHANGES_INVALID');
    const problem = balanceChangeProblem(changes, {
      treasury,
      operator: address,
      assetType: request.assetType ?? null,
      minProfitUnits: request.minProfitUnits != null ? exactUint(String(request.minProfitUnits), 'minimum profit', 0n) : null,
      gasBudgetMist: exactUint(String(request.gasBudgetMist), 'gas budget', 1n),
    });
    if (problem) return no(problem);
    // Rows are net per (owner, coin) and the operator's gas coin is always spent from, so an empty list is legitimate
    // only if the gas charge equals the storage rebate to the MIST and no coin reaches any address. Such a transaction
    // pays the treasury nothing and cannot be told apart from a transport that dropped the rows, so it is refused.
    if (changes.length === 0) return no('LIVE_SIMULATION_BALANCE_CHANGES_EMPTY');
    const after = gates();
    if (after.length) return no(after[0]);
    return Object.freeze({
      ok: true,
      fingerprint: request.fingerprint,
      txDigest,
      txBytesB64,
      simulatedGasMist: gasMist.toString(),
      simulatedGrossGasMist: grossGasMist.toString(),
      simulatedProfitUnits: profitUnits === null ? null : profitUnits.toString(),
      simulatedAtMs: epochMs(now()),
      route,
    });
  }

  async function signAndExecute(request, prepared) {
    const rejected = (reason) => Object.freeze({ status: 'rejected', reason, digest: prepared?.txDigest ?? null, route });
    if (!prepared || prepared.ok !== true || prepared.fingerprint !== request?.fingerprint) return rejected('PREPARE_REQUIRED');
    const blocked = gates();
    if (blocked.length) return rejected(blocked[0]);
    let txBytes;
    let signed;
    try {
      txBytes = fromBase64Strict(prepared.txBytesB64, 'transaction bytes');
      if (suiTransactionDigest(txBytes) !== prepared.txDigest) return rejected('DIGEST_MISMATCH');
      signed = keypair.signTransactionData(txBytes);
    } catch {
      return rejected('SIGNING_FAILED');
    }
    if (signed.txDigest !== prepared.txDigest || !verifySuiTransactionSignature(txBytes, signed.signature, { expectedAddress: address })) {
      return rejected('SIGNATURE_SELF_CHECK_FAILED');
    }
    // From here on a broadcast may have happened: anything not proven by matching effects is ambiguous.
    broadcastsAttempted += 1;
    const base = { digest: prepared.txDigest, route };
    try {
      const via = route;
      const executed = await rpc.executeTransaction(prepared.txBytesB64, [signed.signature], { allowLegacyJsonRpc: legacy });
      if (!executed || executed.digest !== prepared.txDigest) return Object.freeze({ status: 'unknown', reason: 'EFFECTS_DIGEST_MISMATCH', ...base, via });
      return outcomeFromEffects(executed, { ...base, via });
    } catch {
      return Object.freeze({ status: 'unknown', reason: 'EXECUTION_AMBIGUOUS', ...base });
    }
  }

  /** Look the journaled pre-send digest up on chain (never re-sends). */
  async function reconcilePending(_fingerprint, pending = null) {
    const digest = pending?.txDigest;
    if (typeof digest !== 'string' || !TX_DIGEST_RE.test(digest)) return Object.freeze({ status: 'unknown', reason: 'NO_PRESEND_DIGEST' });
    const executed = await rpc.getTransactionEffects(digest);
    if (!executed) return Object.freeze({ status: 'not_found', digest });
    if (executed.digest !== digest) return Object.freeze({ status: 'unknown', reason: 'EFFECTS_DIGEST_MISMATCH', digest });
    return outcomeFromEffects(executed, { digest, route: 'reconcile_lookup' });
  }

  function haltStatus() {
    return checkHaltFiles(halts, probes);
  }

  function describe() {
    const reasons = gates();
    return Object.freeze({
      schema: SUI_SIGNER_SEAM_SCHEMA,
      liveSigner: true,
      address,
      broadcastCapable: reasons.length === 0,
      gateFailures: Object.freeze([...reasons]),
      route,
      lockFile: basename(signerLock.file ?? ''),
      allowedPackages: allowed.size,
      broadcastsAttempted,
    });
  }

  function close() {
    if (closed) return;
    closed = true;
    signerLock.release?.();
  }

  return Object.freeze({
    schema: SUI_SIGNER_SEAM_SCHEMA,
    liveSigner: true,
    address,
    get broadcastCapable() {
      return gates().length === 0;
    },
    get broadcastsAttempted() {
      return broadcastsAttempted;
    },
    get lastGateFailure() {
      return lastGateFailure;
    },
    verifyTreasury,
    prepare,
    signAndExecute,
    reconcilePending,
    haltStatus,
    describe,
    toJSON: describe,
    close,
  });
}

// -----------------------------------------------------------------------------------------------------------------
// Submission seam
// -----------------------------------------------------------------------------------------------------------------

/**
 * Production-grade PTB submission seam wired directly to `SuiGasCoinPoolN16` and the durable
 * circuit breaker + `submission_pending` crash-recovery interlock.
 *
 * Equivocation invariant:
 *   - Every submission leases a disjoint owned gas coin + locks owned/shared objects BEFORE signing.
 *   - Pre-send rejections (TREASURY_UNVERIFIED, live prepare refusals, HALT, STALE_CANDIDATE, LOCK_FAILED) and a
 *     live signer's definitive `rejected` outcome release the lease unsettled (zero debit, zero version bump).
 *   - Confirmed `success` / `failure` releases the lease settled with exact gas debit and effects versions.
 *   - Ambiguous / thrown / unconfirmed outcomes KEEP `submission_pending` on disk AND keep the
 *     gas coin quarantined in the pool so it can NEVER be double-spent / equivocated before
 *     reconciliation!
 */
export function createPtbSubmissionSeam({
  config,
  gasPool,
  breaker,
  pendingPath,
  signer,
  verifyTreasury,
  now = Date.now,
  gate,
  snapshotFresh,
  getFreshHead,
  writeExclusive,
  unlink,
  valueInMist,
  onSettled = null,
  readPending = (path) => readFileSync(path, 'utf8'),
  pendingReconcileGraceMs = DEFAULT_PENDING_RECONCILE_GRACE_MS,
}) {
  const seam = resolveSignerSeam({ signer, verifyTreasury });
  // `gasPool` may be a pool instance or a getter (the keeper loads real coin refs from chain lazily).
  const currentPool = () => (typeof gasPool === 'function' ? gasPool() : gasPool);
  // Structured signers may expose a lookup even when not (yet) sign-ready (e.g. the disarmed stub).
  const lookup = seam.reconcilePending
    ?? (signer && typeof signer === 'object' && typeof signer.reconcilePending === 'function'
      ? (fingerprint, pending) => signer.reconcilePending(fingerprint, pending)
      : null);
  const breakerFault = (result) => ['BREAKER_STATE_ERROR', 'HALT_WRITE_FAILED'].includes(result.reason);

  async function lookupOutcome(pending) {
    try {
      return await lookup?.(pending.fingerprint, Object.freeze({ ...pending }));
    } catch {
      return { status: 'unknown', reason: 'RECONCILIATION_LOOKUP_FAILED' };
    }
  }

  const canonicalCoinKey = (id) => (typeof id === 'string' && /^0x[0-9a-fA-F]{1,64}$/.test(id.trim()) ? normalizeSuiAddress(id.trim()) : String(id ?? ''));

  async function resyncQuarantinedCoins(coins, epoch) {
    const nowMs = epochMs(now());
    const byId = new Map();
    for (const coin of coins) {
      byId.set(coin.coinId, coin);
      byId.set(canonicalCoinKey(coin.coinId), coin);
    }
    for (const entry of breaker.quarantines(nowMs)) {
      const coin = byId.get(entry.coinId) ?? byId.get(canonicalCoinKey(entry.coinId));
      if (!coin) continue;
      const version = entry.version === null ? null : BigInt(entry.version);
      if (version !== null && coin.version < version) continue;
      const advanced = version !== null && coin.version > version;
      const expired = epoch != null && entry.expirationEpoch !== null && BigInt(epoch) > BigInt(entry.expirationEpoch);
      if (!expired && (!advanced || entry.accounted)) continue;
      const result = advanced && !entry.accounted ? await lookupOutcome(entry) : null;
      const confirmedSuccess = result?.status === 'success' && result.digest === entry.txDigest;
      const state = breaker.observeQuarantinedCoin(entry, { advanced, expired, confirmedSuccess }, nowMs);
      if (breakerFault(state)) throw new Error(state.reason);
      if (advanced) onSettled?.({ gasCoinId: entry.coinId });
    }
    return new Set(breaker.quarantines(nowMs).map((entry) => entry.coinId));
  }

  /**
   * Reconcile an on-disk `submission_pending` lock so an ambiguous submission can never deadlock the keeper:
   *   - signer lookup (by the journaled pre-send digest) reports `success` / `failure` -> settle from the tx effects;
   *   - still unknown after `expiresAtMs + pendingReconcileGraceMs` -> quarantine the gas coin & owned objects
   *     (`needsResync`, so a late-landing tx can never be equivocated) and clear the lock;
   *   - otherwise keep the lock (fail closed). Never re-sends anything ("lookup first, never blindly resend").
   */
  async function reconcilePending() {
    let raw;
    try {
      raw = readPending(pendingPath);
    } catch (err) {
      if (err?.code === 'ENOENT') return Object.freeze({ action: 'NONE', reason: 'NO_PENDING_SUBMISSION' });
      return Object.freeze({ action: 'KEEP', reason: 'PENDING_READ_FAILED' });
    }
    let pending;
    try {
      pending = JSON.parse(String(raw).trim());
    } catch {
      pending = null;
    }
    if (!pending || typeof pending !== 'object' || typeof pending.fingerprint !== 'string') {
      return Object.freeze({ action: 'KEEP', reason: 'PENDING_CORRUPT_MANUAL_REVIEW' });
    }
    const pool = currentPool();
    const nowMs = epochMs(now());
    const expiresAtMs = Number.isSafeInteger(Number(pending.expiresAtMs))
      ? Number(pending.expiresAtMs)
      : (Number.isSafeInteger(Number(pending.timestampMs)) ? Number(pending.timestampMs) + Number(config.maxAgeMs ?? 0) : 0);

    const res = await lookupOutcome(pending);
    const status = res && typeof res === 'object' ? res.status : null;
    const digest = typeof pending.txDigest === 'string' ? pending.txDigest : null;
    if (status === 'success' || status === 'failure') {
      const spent = res.gasUsed ? suiGasMist(res.gasUsed) : 0n;
      const state = breaker.recordSubmission(pending, status, spent, config.maxGasBudgetMist, now());
      if (breakerFault(state)) return Object.freeze({ action: 'KEEP', reason: state.reason, txDigest: digest });
      if (pool && pending.ptbId) {
        try {
          pool.releasePtb({
            ptbId: pending.ptbId,
            gasSpentMist: spent > 0n ? spent : 0n,
            settled: true,
            effects: res.effects ?? null,
            env: { SUI_MEV_LIVE_ARMED: '0' },
          });
        } catch {
          // No active lease (e.g. after a restart): the coin refs are re-read from chain on load.
        }
      }
      unlink(pendingPath);
      onSettled?.({ outcome: res, spent, gasCoinId: pending.gasCoinId ?? null });
      return Object.freeze({ action: 'CLEARED', reason: status === 'success' ? 'RECONCILED_CONFIRMED' : 'RECONCILED_REVERTED', txDigest: digest });
    }
    if (nowMs > expiresAtMs + pendingReconcileGraceMs) {
      const state = breaker.recordSubmission(pending, 'unresolved', 0n, config.maxGasBudgetMist, now());
      if (breakerFault(state)) return Object.freeze({ action: 'KEEP', reason: state.reason, txDigest: digest });
      if (pool && pending.ptbId) {
        try {
          pool.quarantinePtb({ ptbId: pending.ptbId, env: { SUI_MEV_LIVE_ARMED: '0' } });
        } catch {
          // Lease already gone; nothing to quarantine in memory.
        }
      }
      unlink(pendingPath);
      return Object.freeze({ action: 'CLEARED', reason: 'RECONCILED_EXPIRED_QUARANTINED', txDigest: digest,
        ...(res?.reason === 'RECONCILIATION_LOOKUP_FAILED' ? { lookupFailure: res.reason } : {}) });
    }
    return Object.freeze({ action: 'KEEP', reason: res?.reason === 'RECONCILIATION_LOOKUP_FAILED'
      ? res.reason : lookup ? 'RECONCILIATION_WAITING' : 'RECONCILIATION_WAITING_FOR_EXPIRY', txDigest: digest });
  }

  async function submit({ row, bytes, gasPrice, head, headFetchedAtMs, report, ptbId }) {
    if (!seam.ready) return seam.reason;
    const gasPool = currentPool();

    // The on-chain split must leave the configured net floor even if the chosen price burns the entire budget.
    const grossFloor = valueInMist(row.ptb.minProfitUnits, row.ptb.assetType, row.valuation);
    if (grossFloor < config.minNetProfitMist + config.maxGasBudgetMist) return 'LIVE_PROFIT_FLOOR_REQUIRED';

    let lease = null;
    let leaseReleased = false;
    const releaseUnsettled = () => {
      if (!lease || leaseReleased || !gasPool) return;
      leaseReleased = true;
      try {
        gasPool.releasePtb({
          ptbId: lease.ptbId,
          gasSpentMist: 0n,
          settled: false,
          env: { SUI_MEV_LIVE_ARMED: '0' },
        });
        report.gasPoolStatus = gasPool.poolStatus();
      } catch {
        // Lease state already cleared or corrupted; fail closed on next gate
      }
    };

    if (gasPool) {
      lease = gasPool.reservePtb({
        ptbId,
        requiredGasBudgetMist: config.maxGasBudgetMist,
        // Unchanged: an absent list is empty, anything else that is not a well-formed list is refused by the pool
        // (`SUI_CANDIDATE_OBJECTS_MALFORMED`) before any signature, never cleaned into "locks nothing".
        ownedObjects: row.ownedObjects,
        sharedObjects: row.sharedObjects,
        nowMs: epochMs(now()),
        checkpointTsMs: head.timestamp,
        maxCheckpointAgeMs: config.maxAgeMs,
        env: { SUI_MEV_LIVE_ARMED: '0' },
      });
      if (!lease.reserved) {
        report.rejected += 1;
        report.gasPoolRejected = lease.reasons;
        report.gasPoolStatus = gasPool.poolStatus();
        return 'GAS_POOL_REJECTED';
      }
    }

    const request = buildFrozenPtbExecutionRequest({
      chainIdentifier: config.chainIdentifier,
      sender: config.operator,
      treasury: config.treasury,
      bytes,
      gasPrice,
      gasBudgetMist: config.maxGasBudgetMist,
      expiresAtMs: Math.min(row.oracleMs, head.timestamp) + config.maxAgeMs,
      checkpointSeq: head.seq,
      gasCoinLease: lease,
      epoch: head.epoch ?? null,
      profitResult: row.ptb.profitResult ?? null,
      minProfitUnits: row.ptb.minProfitUnits ?? null,
      assetType: row.ptb.assetType ?? null,
    });

    let treasuryVerified = false;
    try {
      treasuryVerified = (await seam.verifyTreasury(request)) === true;
    } catch {
      releaseUnsettled();
      return 'TREASURY_UNVERIFIED';
    }
    if (!treasuryVerified) {
      releaseUnsettled();
      return 'TREASURY_UNVERIFIED';
    }

    // Live signers build the exact TransactionData, its pre-send digest and dry-run it before anything is journaled.
    let prepared = null;
    if (seam.prepare) {
      try {
        prepared = await seam.prepare(request);
        if (prepared?.ok && prepared.simulatedProfitUnits != null) {
          const gross = valueInMist(BigInt(prepared.simulatedProfitUnits), row.ptb.assetType, row.valuation);
          // P2-2: align the final off-chain minNet guard with gross charged gas (before storage rebates),
          // matching dynamic gas bid selection and README_SUI_DEPLOY.md.
          const gasForFloor = prepared.simulatedGrossGasMist != null
            ? BigInt(prepared.simulatedGrossGasMist)
            : BigInt(prepared.simulatedGasMist);
          if (gross - gasForFloor < config.minNetProfitMist) {
            prepared = { ok: false, reason: 'LIVE_SIMULATION_NET_PROFIT_BELOW_FLOOR' };
          }
        }
      } catch {
        prepared = null;
      }
      if (!prepared || prepared.ok !== true) {
        releaseUnsettled();
        report.lastSubmission = { status: 'not_sent', reason: prepared?.reason ?? 'LIVE_PREPARE_FAILED' };
        return prepared?.reason ?? 'LIVE_PREPARE_FAILED';
      }
    }

    let latestHead;
    try {
      latestHead = await getFreshHead(head, headFetchedAtMs);
    } catch {
      releaseUnsettled();
      return 'CHECKPOINT_RECHECK_UNAVAILABLE';
    }
    if (!snapshotFresh(row, latestHead) || epochMs(now()) > request.expiresAtMs ||
        (request.epoch !== null && String(latestHead.epoch) !== request.epoch)) {
      releaseUnsettled();
      return 'STALE_CANDIDATE';
    }

    const blocked = gate();
    if (blocked) {
      releaseUnsettled();
      return blocked;
    }

    // Durable pre-send journal (fsync'd + atomically published BEFORE any broadcast), keyed by the pre-send digest.
    const pendingRequest = {
      schema: SUI_PRESEND_JOURNAL_SCHEMA,
      phase: prepared ? 'PRESEND_SIGNING' : 'EXTERNAL_HANDOFF',
      fingerprint: request.fingerprint,
      txDigest: prepared?.txDigest ?? null,
      ptbId,
      gasCoinId: lease?.leasedGasCoinId ?? null,
      gasCoinVersion: lease ? String(lease.leasedGasCoinVersion) : null,
      gasCoinDigest: lease?.leasedGasCoinDigest ?? null,
      gasBudgetMist: request.gasBudgetMist,
      timestampMs: epochMs(now()),
      expiresAtMs: request.expiresAtMs,
      epoch: request.epoch,
    };
    try {
      writeExclusive(pendingPath, redactUrl(stringify(pendingRequest)) + '\n');
    } catch {
      releaseUnsettled();
      return 'SUBMISSION_LOCK_FAILED';
    }

    const state = breaker.status(now());
    const expired = epochMs(now()) > request.expiresAtMs;
    if (state.blocked || expired) {
      unlink(pendingPath);
      releaseUnsettled();
      return state.blocked ? state.reason : 'STALE_CANDIDATE';
    }

    let outcome;
    try {
      outcome = await seam.signAndExecute(request, prepared);
      if (outcome?.status === 'rejected') {
        // A live signer proved nothing was signed or broadcast: clear the journal, release the lease unsettled.
        unlink(pendingPath);
        releaseUnsettled();
        report.lastSubmission = { status: 'not_sent', reason: outcome.reason ?? 'LIVE_SEND_REJECTED', txDigest: outcome.digest ?? null };
        return outcome.reason ?? 'LIVE_SEND_REJECTED';
      }
      if (!['success', 'failure'].includes(outcome?.status)) {
        // Ambiguous outcome: keep submission_pending lock AND quarantine leased gas coin!
        if (gasPool) report.gasPoolStatus = gasPool.poolStatus();
        report.lastSubmission = { status: 'ambiguous', txDigest: prepared?.txDigest ?? null };
        return 'SUBMISSION_RECONCILIATION_REQUIRED';
      }

      const spent = outcome.gasUsed ? suiGasMist(outcome.gasUsed) : 0n;
      const recorded = breaker.recordSubmission(pendingRequest, outcome.status, spent, config.maxGasBudgetMist, now());
      if (breakerFault(recorded)) return recorded.reason;

      if (lease && !leaseReleased && gasPool) {
        leaseReleased = true;
        const clampedDebit = spent <= 0n
          ? 0n
          : (spent > lease.leasedGasCoinBalanceMist ? lease.leasedGasCoinBalanceMist : spent);
        gasPool.releasePtb({
          ptbId: lease.ptbId,
          gasSpentMist: clampedDebit,
          settled: true,
          bumpedOwnedVersions: outcome.bumpedOwnedVersions ?? null,
          effects: outcome.effects ?? null,
          env: { SUI_MEV_LIVE_ARMED: '0' },
        });
        report.gasPoolStatus = gasPool.poolStatus();
      }

      report.submitted += 1;
      report.lastSubmission = {
        status: outcome.status,
        txDigest: outcome.digest ?? prepared?.txDigest ?? null,
        via: outcome.via ?? null,
        gasMist: spent.toString(),
      };
      unlink(pendingPath);
      onSettled?.({ outcome, spent, gasCoinId: lease?.leasedGasCoinId ?? null });
    } catch {
      // Thrown signer error: keep submission_pending lock AND quarantine leased gas coin!
      if (gasPool) report.gasPoolStatus = gasPool.poolStatus();
      return 'SUBMISSION_RECONCILIATION_REQUIRED';
    }

    return outcome.status === 'success' ? 'SUBMISSION_CONFIRMED' : 'SUBMISSION_REVERTED';
  }

  return Object.freeze({
    schema: SUI_SIGNER_SEAM_SCHEMA,
    ready: seam.ready,
    reason: seam.reason,
    live: typeof seam.prepare === 'function',
    submit,
    reconcilePending,
    resyncQuarantinedCoins,
  });
}

export { SuiLiveArmViolationError };
