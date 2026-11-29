/**
 * APEX Wave 27 — PR 10: `meme_jito_bot` `arb-ath`-Grade Shadow Telemetry,
 * Bounded Decode/Shield Cache, Worker Secret-Stripping, Mainnet Genesis Guard,
 * Drift Hard-Blocklist & 30-Minute Micro-Live Readiness Go/No-Go Gate.
 *
 * Pure Lane A, offline / shadow-only module:
 *   - ZERO external npm dependencies (Node 22 ESM built-ins + local sibling modules ONLY).
 *   - STRICTLY DISARMED: `MEME_JITO_LIVE_ARMED` must be unset or `'0'` (fail-closed before work).
 *   - ZERO signing, ZERO private keys, ZERO network broadcast (`LIVE_ORDER_CAPABLE = false`).
 *   - Monotonic `process.hrtime.bigint()` timing isolates local latest-event -> shield decision
 *     SLA (`< 50 ms`) from uncalibrated provider `createdAt` wall clocks (no negative clock skew).
 *   - Viewer-safe deterministic `apex.meme_shadow_gate.v1` JSON (zero secrets, RPC URLs, keys,
 *     or raw host filesystem paths).
 */

import { createHash } from 'node:crypto';
import {
  assertDisarmed,
  canonicalHash,
  compare,
  identity,
  jsonExact,
  scrubSecrets,
  stamp,
  stampOrder,
} from './meme_rpc_jito.mjs';
import { fastShield } from './fast_shield.mjs';

// --------------------------------------------------------------------------- safety posture & constants

export const LIVE_ORDER_CAPABLE = false;
export const LIVE_BROADCAST_CAPABLE = false;
export const EXECUTION_MODE = 'PAPER_SHADOW_ONLY';
export const MEME_SHADOW_GATE_SCHEMA = 'apex.meme_shadow_gate.v1';
export const MEME_SHADOW_TELEMETRY_VERSION = 'w27pr10.1';

export const MEME_SHIELD_SLA_MS = 50;
export const DEFAULT_MAX_RSS_MB = 500;
export const DEFAULT_MIN_SHADOW_EVENTS = 100;
export const DEFAULT_SOAK_DURATION_SEC = 1800;

export const DEFAULT_CACHE_MAX_ENTRIES = 4096;
export const DEFAULT_CACHE_MAX_BYTES = 64 * 1024 * 1024; // 64 MiB
export const CACHE_MIN_ENTRY_BYTES = 256;

export const SOLANA_MAINNET_GENESIS_HASH = '5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d';
export const SOLANA_DEVNET_GENESIS_HASH = 'EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG';
export const SOLANA_TESTNET_GENESIS_HASH = '4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY';

export const DRIFT_PROGRAM_ID = 'dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH';

export const BLOCKED_PROTOCOL_IDS = Object.freeze(
  new Set([
    'drift',
    'drift_v2',
    'driftv2',
    'drift-v2',
    'drift_protocol',
    'drift-protocol',
    'drift_lend',
    'drift_perp',
    'drift_spot',
    DRIFT_PROGRAM_ID.toLowerCase(),
  ]),
);

const SHA256_HEX_RE = /^[0-9a-f]{64}$/;
const BASE58_HASH_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const NS_PER_MS = 1_000_000;

// --------------------------------------------------------------------------- typed fail-closed errors

export class BlockedProtocolError extends Error {
  constructor(protocol, context = 'program') {
    super(
      `Protocol explicitly blocked by APEX Drift safety policy in ${String(context)}: ${sanitizeViewerString(String(protocol ?? '<empty>')).slice(0, 64)}`,
    );
    this.name = 'BlockedProtocolError';
    this.code = 'BLOCKED_PROTOCOL_DRIFT';
    this.context = String(context ?? 'program');
  }
}

export class MainnetGenesisError extends Error {
  constructor(reason, detail = '') {
    const suffix = detail ? `: ${sanitizeViewerString(detail).slice(0, 120)}` : '';
    super(`Solana mainnet genesis verification failed (${String(reason)})${suffix}`);
    this.name = 'MainnetGenesisError';
    this.code = 'INVALID_MAINNET_GENESIS';
    this.reason = String(reason);
  }
}

export class ViewerLeakError extends Error {
  constructor(rule) {
    super(`Viewer-safe output check failed closed (${String(rule)})`);
    this.name = 'ViewerLeakError';
    this.code = 'VIEWER_SECRET_LEAK';
    this.rule = String(rule);
  }
}

// --------------------------------------------------------------------------- viewer-safe redaction & leak audit

const ANY_URL_RE = /\b[a-z][a-z0-9+.-]{1,15}:\/\/[^\s"'`<>\\]+/gi;
const BEARER_OR_BASIC_RE = /\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}/gi;
const PEM_KEY_RE = /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/gi;
const HEX64_RE = /\b0x[0-9a-fA-F]{64}\b/g;
const BARE_HEX128_RE = /\b[0-9a-fA-F]{128,}\b/g;
const BASE58_SECRET_RE = /\b[1-9A-HJ-NP-Za-km-z]{80,}\b/g;
const SK_TOKEN_RE = /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b/g;
const GH_TOKEN_RE = /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g;
const AWS_KEY_RE = /\bAKIA[0-9A-Z]{16}\b/g;
const KEYPAIR_ARRAY_RE = /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/g;
const HOST_PATH_RE = /(?:[A-Za-z]:\\{1,2}Users\\{1,2}[^\s"'`]+|[A-Za-z]:\/Users\/[^\s"'`]+|\/Users\/[^/\s"'`]+\/[^\s"'`]*|\/home\/[^/\s"'`]+\/[^\s"'`]*|\/tmp\/[^\s"'`]+)/g;

const LEAK_AUDIT_RULES = Object.freeze([
  ['RAW_URL', /\b(?:https?|wss?|grpcs?|postgres(?:ql)?|redis|mongodb|ftp|socks5?):\/\//i],
  ['PEM_PRIVATE_KEY', /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/i],
  ['HEX64_KEY', /\b0x[0-9a-fA-F]{64}\b/],
  ['BARE_HEX128', /\b[0-9a-fA-F]{128,}\b/],
  ['BASE58_SECRET', /\b[1-9A-HJ-NP-Za-km-z]{80,}\b/],
  ['SK_TOKEN', /\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b/],
  ['GITHUB_TOKEN', /\bgh[pousr]_[A-Za-z0-9]{20,}\b/],
  ['AWS_ACCESS_KEY', /\bAKIA[0-9A-Z]{16}\b/],
  ['BEARER_OR_BASIC', /\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}/i],
  ['SOLANA_KEYPAIR_ARRAY', /\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\]/],
  ['RAW_HOST_PATH', /(?:[A-Za-z]:\\{1,2}Users\\{1,2}|[A-Za-z]:\/Users\/|\/Users\/[^/\s]+\/|\/home\/[^/\s]+\/)/],
]);

/**
 * Strips every URL (including RPC hosts/paths), private key, Bearer/API token, keypair array,
 * and OS host filesystem path so strings are strictly safe for unprivileged viewers.
 */
export function sanitizeViewerString(input) {
  const text = scrubSecrets(String(input ?? ''));
  return text
    .replace(PEM_KEY_RE, '[redacted]')
    .replace(ANY_URL_RE, '[redacted-url]')
    .replace(BEARER_OR_BASIC_RE, '[redacted]')
    .replace(HEX64_RE, '[redacted]')
    .replace(BARE_HEX128_RE, '[redacted]')
    .replace(BASE58_SECRET_RE, '[redacted]')
    .replace(SK_TOKEN_RE, '[redacted]')
    .replace(GH_TOKEN_RE, '[redacted]')
    .replace(AWS_KEY_RE, '[redacted]')
    .replace(KEYPAIR_ARRAY_RE, '[redacted]')
    .replace(HOST_PATH_RE, '[redacted-path]');
}

/** Recursively produces a deterministic, sorted-key, viewer-safe clone of JSON-compatible data. */
export function sanitizeViewerValue(value, depth = 0) {
  if (depth > 32) return '[max-depth]';
  if (value === null || value === undefined) return null;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'bigint') return value.toString();
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return null;
    return Object.is(value, -0) ? 0 : value;
  }
  if (typeof value === 'string') return sanitizeViewerString(value);
  if (Array.isArray(value)) return value.map((item) => sanitizeViewerValue(item, depth + 1));
  if (value instanceof Set) {
    return [...value].map((item) => sanitizeViewerValue(item, depth + 1)).sort();
  }
  if (typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      const safeKey = sanitizeViewerString(key);
      out[safeKey] = sanitizeViewerValue(value[key], depth + 1);
    }
    return out;
  }
  return sanitizeViewerString(String(value));
}

/** Fails closed with ViewerLeakError if serialized viewer JSON contains any secret/URL/path pattern. */
export function assertViewerSafeJson(serializedJson) {
  if (typeof serializedJson !== 'string') {
    throw new ViewerLeakError('NON_STRING_PAYLOAD');
  }
  for (const [rule, pattern] of LEAK_AUDIT_RULES) {
    if (pattern.test(serializedJson)) {
      throw new ViewerLeakError(rule);
    }
  }
  return serializedJson;
}

// --------------------------------------------------------------------------- Drift hard-blocklist

/**
 * Returns true if `value` references Drift (program ID `dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`
 * or any `drift` / `drift_v2` / `drift-*` venue/protocol identifier).
 */
export function isBlockedProtocol(value) {
  if (value === null || value === undefined) return false;
  const raw = String(value).trim();
  if (!raw) return false;
  const lower = raw.toLowerCase();
  if (BLOCKED_PROTOCOL_IDS.has(lower)) return true;
  if (lower.includes(DRIFT_PROGRAM_ID.toLowerCase())) return true;
  if (/(?:^|[^a-z0-9])drift(?:[^a-z0-9]|v\d|lend|perp|spot|amm|vault|protocol|$)/i.test(lower)) {
    return true;
  }
  if (lower.startsWith('drift')) return true;
  return false;
}

/** Throws BlockedProtocolError immediately if `value` matches Drift. */
export function assertNotBlockedProtocol(value, context = 'program') {
  if (isBlockedProtocol(value)) {
    throw new BlockedProtocolError(value, context);
  }
  return value;
}

/** Inspects a Meme Shield view fail-closed so no Drift venue/program can ever enter evaluation. */
export function assertViewNotBlocked(view) {
  if (!view || typeof view !== 'object') {
    throw new TypeError('Meme Shield view must be an object');
  }
  const launch = view.launch;
  if (launch && typeof launch === 'object') {
    for (const field of ['venue', 'protocol', 'programId', 'pool', 'asset', 'deployer']) {
      if (launch[field] !== undefined) {
        assertNotBlockedProtocol(launch[field], `launch.${field}`);
      }
    }
  }
  const programLists = [view.programIds, view.programs];
  for (const list of programLists) {
    if (Array.isArray(list)) {
      for (const item of list) {
        assertNotBlockedProtocol(item, 'view.programIds');
      }
    }
  }
  if (view.migration && typeof view.migration === 'object') {
    for (const field of ['pool', 'venue', 'protocol', 'programId']) {
      if (view.migration[field] !== undefined) {
        assertNotBlockedProtocol(view.migration[field], `migration.${field}`);
      }
    }
  }
  if (Array.isArray(view.events)) {
    for (const ev of view.events) {
      if (!ev || typeof ev !== 'object') continue;
      for (const field of ['venue', 'protocol', 'programId', 'pool']) {
        if (ev[field] !== undefined) {
          assertNotBlockedProtocol(ev[field], `event.${field}`);
        }
      }
      for (const field of ['buyer', 'seller', 'sender', 'recipient', 'deployer']) {
        if (typeof ev[field] === 'string' && ev[field].toLowerCase().includes(DRIFT_PROGRAM_ID.toLowerCase())) {
          throw new BlockedProtocolError(ev[field], `event.${field}`);
        }
      }
    }
  }
  return view;
}

// --------------------------------------------------------------------------- Mainnet Genesis Guard

/**
 * Verifies a Solana cluster genesis hash against Mainnet-Beta
 * (`5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d`). Fails closed on devnet, testnet,
 * unknown clusters, whitespace-padded values, or non-strings.
 */
export function verifySolanaMainnetGenesisHash(genesisHash) {
  if (typeof genesisHash !== 'string' || genesisHash.length === 0) {
    return {
      ok: false,
      cluster: 'unknown',
      genesisHash: null,
      expectedGenesisHash: SOLANA_MAINNET_GENESIS_HASH,
      reason: 'INVALID_GENESIS_HASH',
    };
  }
  if (genesisHash === SOLANA_MAINNET_GENESIS_HASH) {
    return {
      ok: true,
      cluster: 'mainnet-beta',
      genesisHash: SOLANA_MAINNET_GENESIS_HASH,
      expectedGenesisHash: SOLANA_MAINNET_GENESIS_HASH,
      reason: 'MAINNET_GENESIS_VERIFIED',
    };
  }
  const safeObserved = BASE58_HASH_RE.test(genesisHash) ? genesisHash : null;
  let cluster = 'unknown';
  if (genesisHash === SOLANA_DEVNET_GENESIS_HASH) cluster = 'devnet';
  else if (genesisHash === SOLANA_TESTNET_GENESIS_HASH) cluster = 'testnet';
  const reason = safeObserved ? 'NON_MAINNET_GENESIS_HASH' : 'INVALID_GENESIS_HASH';
  return {
    ok: false,
    cluster,
    genesisHash: safeObserved,
    expectedGenesisHash: SOLANA_MAINNET_GENESIS_HASH,
    reason,
  };
}

/** Throws MainnetGenesisError unless `genesisHash` strictly equals Solana Mainnet-Beta genesis. */
export function assertSolanaMainnetGenesisHash(genesisHash) {
  const result = verifySolanaMainnetGenesisHash(genesisHash);
  if (!result.ok) {
    throw new MainnetGenesisError(result.reason, `cluster=${result.cluster}`);
  }
  return result;
}

// --------------------------------------------------------------------------- Worker Secret-Stripping

const SENSITIVE_ENV_KEY_RE =
  /(?:PRIVATE[_-]?KEY|SECRET|MNEMONIC|SEED|SIGNER|SIGNING|KEYPAIR|WALLET|API[_-]?KEY|APIKEY|TOKEN|AUTH|PASS(?:WORD|WD|PHRASE)?|CRED(?:ENTIAL)?|COOKIE|SESSION|RPC|URL|URI|ENDPOINT|GRPC|(?:^|_)WS(?:S)?(?:_|$)|WEBHOOK|JITO[_-]?AUTH|JITO[_-]?UUID|HELIUS|TRITON|ALCHEMY|QUICKNODE|TELEGRAM|DISCORD|SLACK|AWS_|GCP_|AZURE_|GITHUB_|GH_|NPM_|OPENAI|ANTHROPIC|GEMINI|DATABASE|DB_|REDIS|POSTGRES|MONGO|HL_MAINNET|HL_TESTNET|APEX_TOKEN|PROXY|SSH_|GPG_|PEM|CERT|JWT|OAUTH|BEARER|(?:^|_)KEYS?(?:_|$)|_KEY$|_ARMED$)/i;

const SENSITIVE_ENV_VALUE_RE =
  /(?:[a-z][a-z0-9+.-]{1,15}:\/\/|\b(?:Bearer|Basic)\s+\S|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\b0x[0-9a-fA-F]{64}\b|\b[0-9a-fA-F]{64,}\b|\b[1-9A-HJ-NP-Za-km-z]{80,}\b|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b|\[\s*(?:\d{1,3}\s*,\s*){31,63}\d{1,3}\s*\])/i;

const MNEMONIC_VALUE_RE = /^(?:[a-z]{3,10}\s+){11,23}[a-z]{3,10}$/;

const SAFE_WORKER_ALLOWLIST = Object.freeze(
  new Set([
    'PATH',
    'PATHEXT',
    'SYSTEMROOT',
    'COMSPEC',
    'WINDIR',
    'HOME',
    'USERPROFILE',
    'TMP',
    'TEMP',
    'TMPDIR',
    'TZ',
    'LANG',
    'LC_ALL',
    'NODE_ENV',
    'MEME_JITO_LIVE_ARMED',
    'MEME_JITO_DAILY_LOSS_LAMPORTS',
    'MEME_JITO_ROLLING_LOSS_LAMPORTS',
    'MEME_JITO_STAKE_LAMPORTS',
    'MEME_JITO_MAX_CONCURRENT',
    'MEME_JITO_MAX_TIP_LAMPORTS',
    'MEME_JITO_READ_TIP_FLOOR',
  ]),
);

function isSensitiveEnvValue(value) {
  const trimmed = value.trim();
  if (!trimmed) return false;
  if (SENSITIVE_ENV_VALUE_RE.test(trimmed)) return true;
  if (MNEMONIC_VALUE_RE.test(trimmed)) return true;
  return false;
}

/**
 * Strips all secret, signing, private-key, RPC/gRPC URL, auth token, and foreign `*_ARMED`
 * variables from a parent environment before spawning a Meme Shield decode/telemetry worker.
 * Always forces `MEME_JITO_LIVE_ARMED = '0'` and never mutates the input object.
 */
export function stripMemeWorkerEnv(
  env = process.env,
  { strictAllowlist = false, extraAllowed = [], extraStripPatterns = [] } = {},
) {
  if (env === null || typeof env !== 'object' || Array.isArray(env)) {
    throw new TypeError('env must be a non-null object');
  }
  const allowSet = strictAllowlist
    ? new Set([...SAFE_WORKER_ALLOWLIST, ...(Array.isArray(extraAllowed) ? extraAllowed : [])])
    : null;
  const extras = Array.isArray(extraStripPatterns) ? extraStripPatterns : [];
  for (const pat of extras) {
    if (!(pat instanceof RegExp)) {
      throw new TypeError('extraStripPatterns must contain only RegExp instances');
    }
  }
  const compiledExtras = extras.map((p) => new RegExp(p.source, p.flags.replace(/[gy]/g, '')));

  const out = {};
  for (const [key, rawValue] of Object.entries(env)) {
    if (typeof rawValue !== 'string') continue;
    if (key === 'MEME_JITO_LIVE_ARMED') continue;
    if (allowSet && !allowSet.has(key)) continue;
    if (SENSITIVE_ENV_KEY_RE.test(key)) continue;
    if (compiledExtras.some((re) => re.test(key))) continue;
    if (isSensitiveEnvValue(rawValue)) continue;
    out[key] = rawValue;
  }
  // Always enforce disarmed posture in spawned worker env.
  out.MEME_JITO_LIVE_ARMED = '0';
  return out;
}

// --------------------------------------------------------------------------- Monotonic Latency Instrumentation

function roundMs(value) {
  if (!Number.isFinite(value)) return null;
  const rounded = Math.round(value * 1_000_000) / 1_000_000;
  return Object.is(rounded, -0) ? 0 : rounded;
}

function nsToMs(ns) {
  return roundMs(Number(ns) / NS_PER_MS);
}

/** Nearest-rank deterministic percentile over finite numbers. Returns null for empty arrays. */
export function computePercentile(values, percentile) {
  if (!Array.isArray(values)) throw new TypeError('values must be an array');
  if (typeof percentile !== 'number' || !Number.isFinite(percentile) || percentile < 0 || percentile > 100) {
    throw new RangeError('percentile must be a finite number in [0, 100]');
  }
  if (values.length === 0) return null;
  const copy = new Array(values.length);
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (typeof v !== 'number' || !Number.isFinite(v)) {
      throw new RangeError(`Non-finite latency sample at index ${i}`);
    }
    copy[i] = v;
  }
  copy.sort((a, b) => a - b);
  if (percentile === 0) return roundMs(copy[0]);
  const rank = Math.ceil((percentile / 100) * copy.length);
  const idx = Math.min(copy.length - 1, Math.max(0, rank - 1));
  return roundMs(copy[idx]);
}

function summarizeSeries(values) {
  const count = values.length;
  if (count === 0) {
    return { count: 0, minMs: null, meanMs: null, p50Ms: null, p95Ms: null, p99Ms: null, maxMs: null };
  }
  const sorted = [...values].sort((a, b) => a - b);
  let sum = 0;
  for (let i = 0; i < count; i++) sum += sorted[i];
  const atPct = (p) => sorted[Math.min(count - 1, Math.max(0, Math.ceil((p / 100) * count) - 1))];
  return {
    count,
    minMs: roundMs(sorted[0]),
    meanMs: roundMs(sum / count),
    p50Ms: roundMs(atPct(50)),
    p95Ms: roundMs(atPct(95)),
    p99Ms: roundMs(atPct(99)),
    maxMs: roundMs(sorted[count - 1]),
  };
}

/**
 * Ordinary Least Squares (OLS) slope of queue depth over time/sample index.
 * Accepts either non-negative finite numbers `[d0, d1, ...]` or `{ elapsedSec|elapsedMs|tMs, depth }`.
 * Constant depth returns exact `0`; growing backlog returns `> 0`; draining returns `< 0`.
 */
export function computeQueueDepthSlope(samples) {
  if (!Array.isArray(samples)) {
    throw new TypeError('queueDepthSamples must be an array');
  }
  if (samples.length === 0) return 0;

  const xs = new Array(samples.length);
  const ys = new Array(samples.length);
  let yMin = Infinity;
  let yMax = -Infinity;

  for (let i = 0; i < samples.length; i++) {
    const item = samples[i];
    let x;
    let y;
    if (typeof item === 'number') {
      x = i;
      y = item;
    } else if (item && typeof item === 'object') {
      y = item.depth;
      if (typeof item.elapsedSec === 'number') x = item.elapsedSec;
      else if (typeof item.elapsedMs === 'number') x = item.elapsedMs / 1000;
      else if (typeof item.tMs === 'number') x = item.tMs / 1000;
      else x = i;
    } else {
      throw new TypeError(`Invalid queue depth sample at index ${i}`);
    }
    if (typeof x !== 'number' || !Number.isFinite(x)) {
      throw new RangeError(`Non-finite queue depth time coordinate at index ${i}`);
    }
    if (typeof y !== 'number' || !Number.isFinite(y) || y < 0) {
      throw new RangeError(`Queue depth must be a finite non-negative number at index ${i}`);
    }
    if (i > 0 && x < xs[i - 1]) {
      throw new RangeError(`Queue depth timestamps must be non-decreasing at index ${i}`);
    }
    xs[i] = x;
    ys[i] = y;
    if (y < yMin) yMin = y;
    if (y > yMax) yMax = y;
  }

  if (samples.length < 2 || yMin === yMax) return 0;

  let sumX = 0;
  let sumY = 0;
  for (let i = 0; i < samples.length; i++) {
    sumX += xs[i];
    sumY += ys[i];
  }
  const meanX = sumX / samples.length;
  const meanY = sumY / samples.length;
  let num = 0;
  let den = 0;
  for (let i = 0; i < samples.length; i++) {
    const dx = xs[i] - meanX;
    num += dx * (ys[i] - meanY);
    den += dx * dx;
  }
  if (den === 0) return 0;
  const slope = num / den;
  return Object.is(slope, -0) ? 0 : slope;
}

function assertMonotonicBigIntNs(value, label) {
  if (typeof value !== 'bigint' || value < 0n) {
    throw new TypeError(`${label} must be a non-negative monotonic BigInt (process.hrtime.bigint())`);
  }
  return value;
}

/**
 * Bounded-memory monotonic latency tracker for `meme_jito_bot`.
 *
 * Strictly separates:
 *   - `queueWaitMs`             = dequeuedNs - latestLocalEventNs
 *   - `shieldCalcMs`            = decisionCompleteNs - dequeuedNs
 *   - `latestEventToDecisionMs` = decisionCompleteNs - latestLocalEventNs
 *
 * Provider `createdAt` wall-clock timestamps are NEVER mixed with local monotonic clocks,
 * preventing the ENGINE-AUDIT negative-clock-skew trap.
 */
export class MemeShadowLatencyTracker {
  #slaMs;
  #slaNs;
  #maxSamples;
  #nowNs;
  #totalEvents = 0;
  #slaBreachCount = 0;
  #cursor = 0;
  #filled = 0;
  #e2eMs = [];
  #queueWaitMs = [];
  #shieldCalcMs = [];
  #queueDepths = [];
  #maxQueueDepth = 0;
  #providerSkewObs = 0;
  #providerNegativeSkewCount = 0;

  constructor({
    slaMs = MEME_SHIELD_SLA_MS,
    maxSamples = 50_000,
    nowNs = () => process.hrtime.bigint(),
  } = {}) {
    if (typeof slaMs !== 'number' || !Number.isFinite(slaMs) || slaMs <= 0) {
      throw new RangeError('slaMs must be a positive finite number');
    }
    if (!Number.isSafeInteger(maxSamples) || maxSamples < 1) {
      throw new RangeError('maxSamples must be a positive safe integer');
    }
    if (typeof nowNs !== 'function') {
      throw new TypeError('nowNs must be a function returning monotonic BigInt nanoseconds');
    }
    this.#slaMs = slaMs;
    this.#slaNs = BigInt(Math.round(slaMs * NS_PER_MS));
    this.#maxSamples = maxSamples;
    this.#nowNs = nowNs;
  }

  /** Capture a local monotonic nanosecond timestamp via `process.hrtime.bigint()`. */
  markLocalEvent() {
    return assertMonotonicBigIntNs(this.#nowNs(), 'nowNs()');
  }

  /**
   * Record one monotonic decision sample. Fails closed on reversed or non-BigInt clocks.
   * Optional `providerCreatedAtMs` is strictly isolated from monotonic SLA buckets.
   */
  recordDecision({
    latestLocalEventNs,
    dequeuedNs,
    decisionCompleteNs,
    queueDepth = 0,
    providerCreatedAtMs = undefined,
    localWallMs = undefined,
  }) {
    const tEvent = assertMonotonicBigIntNs(latestLocalEventNs, 'latestLocalEventNs');
    const tDequeue = assertMonotonicBigIntNs(dequeuedNs, 'dequeuedNs');
    const tDone = assertMonotonicBigIntNs(decisionCompleteNs, 'decisionCompleteNs');
    if (tDequeue < tEvent) {
      throw new RangeError('Monotonic clock violated: dequeuedNs precedes latestLocalEventNs');
    }
    if (tDone < tDequeue) {
      throw new RangeError('Monotonic clock violated: decisionCompleteNs precedes dequeuedNs');
    }
    if (!Number.isSafeInteger(queueDepth) || queueDepth < 0) {
      throw new RangeError('queueDepth must be a non-negative safe integer');
    }

    const queueWaitNs = tDequeue - tEvent;
    const shieldCalcNs = tDone - tDequeue;
    const latestEventToDecisionNs = tDone - tEvent;

    const queueWaitMs = nsToMs(queueWaitNs);
    const shieldCalcMs = nsToMs(shieldCalcNs);
    const latestEventToDecisionMs = nsToMs(latestEventToDecisionNs);
    const slaBreached = latestEventToDecisionNs >= this.#slaNs;

    // Provider wall-clock timestamps are tracked strictly as isolated skew diagnostics only.
    let providerWallDeltaMs = null;
    if (
      typeof providerCreatedAtMs === 'number' &&
      Number.isFinite(providerCreatedAtMs) &&
      typeof localWallMs === 'number' &&
      Number.isFinite(localWallMs)
    ) {
      providerWallDeltaMs = roundMs(localWallMs - providerCreatedAtMs);
      this.#providerSkewObs++;
      if (providerWallDeltaMs < 0) this.#providerNegativeSkewCount++;
    }

    const slot = this.#cursor;
    if (this.#filled < this.#maxSamples) {
      this.#e2eMs.push(latestEventToDecisionMs);
      this.#queueWaitMs.push(queueWaitMs);
      this.#shieldCalcMs.push(shieldCalcMs);
      this.#queueDepths.push(queueDepth);
      this.#filled++;
    } else {
      this.#e2eMs[slot] = latestEventToDecisionMs;
      this.#queueWaitMs[slot] = queueWaitMs;
      this.#shieldCalcMs[slot] = shieldCalcMs;
      this.#queueDepths[slot] = queueDepth;
    }
    this.#cursor = (slot + 1) % this.#maxSamples;
    this.#totalEvents++;
    if (slaBreached) this.#slaBreachCount++;
    if (queueDepth > this.#maxQueueDepth) this.#maxQueueDepth = queueDepth;

    return {
      latestEventToDecisionNs,
      queueWaitNs,
      shieldCalcNs,
      latestEventToDecisionMs,
      queueWaitMs,
      shieldCalcMs,
      queueDepth,
      slaBreached,
      providerSkewIsolated: true,
      providerWallDeltaMs,
    };
  }

  #orderedBuffer(buf) {
    if (this.#filled < this.#maxSamples || this.#cursor === 0) {
      return [...buf];
    }
    return [...buf.slice(this.#cursor), ...buf.slice(0, this.#cursor)];
  }

  summary() {
    const e2e = this.#orderedBuffer(this.#e2eMs);
    const qWait = this.#orderedBuffer(this.#queueWaitMs);
    const sCalc = this.#orderedBuffer(this.#shieldCalcMs);
    const qDepths = this.#orderedBuffer(this.#queueDepths);
    const latestEventToDecision = summarizeSeries(e2e);
    const queueWait = summarizeSeries(qWait);
    const shieldCalc = summarizeSeries(sCalc);
    const slope = computeQueueDepthSlope(qDepths);

    return {
      count: this.#totalEvents,
      retainedSamples: this.#filled,
      slaTargetMs: this.#slaMs,
      slaBreachCount: this.#slaBreachCount,
      slaPassed: latestEventToDecision.p99Ms !== null && latestEventToDecision.p99Ms < this.#slaMs,
      latestEventToDecision,
      queueWait,
      shieldCalc,
      queueDepth: {
        samples: qDepths.length,
        max: this.#maxQueueDepth,
        latest: qDepths.length ? qDepths[qDepths.length - 1] : null,
        slope,
      },
      providerClockSkew: {
        isolatedFromMonotonicSla: true,
        observations: this.#providerSkewObs,
        negativeSkewCount: this.#providerNegativeSkewCount,
      },
    };
  }

  reset() {
    this.#totalEvents = 0;
    this.#slaBreachCount = 0;
    this.#cursor = 0;
    this.#filled = 0;
    this.#e2eMs = [];
    this.#queueWaitMs = [];
    this.#shieldCalcMs = [];
    this.#queueDepths = [];
    this.#maxQueueDepth = 0;
    this.#providerSkewObs = 0;
    this.#providerNegativeSkewCount = 0;
  }
}

// --------------------------------------------------------------------------- Bounded Pool/Token Decode & Shield Cache

function canonicalizeForDigest(value, seen = new WeakSet()) {
  if (value === null || value === undefined) return null;
  if (typeof value === 'bigint') return { __bigint: value.toString() };
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new RangeError('Non-finite number in cache state');
    return Object.is(value, -0) ? 0 : value;
  }
  if (typeof value === 'boolean' || typeof value === 'string') return value;
  if (Buffer.isBuffer(value) || value instanceof Uint8Array) {
    return {
      __bytesSha256: createHash('sha256').update(value).digest('hex'),
      byteLength: value.byteLength,
    };
  }
  if (typeof value === 'object') {
    if (seen.has(value)) throw new TypeError('Circular reference in cache state');
    seen.add(value);
    try {
      if (Array.isArray(value)) {
        return value.map((item) => canonicalizeForDigest(item, seen));
      }
      if (value instanceof Set) {
        return {
          __set: [...value]
            .map((item) => canonicalizeForDigest(item, seen))
            .sort((a, b) => compare(JSON.stringify(a), JSON.stringify(b))),
        };
      }
      if (value instanceof Map) {
        const entries = [...value.entries()]
          .map(([k, v]) => [canonicalizeForDigest(k, seen), canonicalizeForDigest(v, seen)])
          .sort((a, b) => compare(JSON.stringify(a[0]), JSON.stringify(b[0])));
        return { __map: entries };
      }
      const out = {};
      for (const key of Object.keys(value).sort()) {
        out[key] = canonicalizeForDigest(value[key], seen);
      }
      return out;
    } finally {
      seen.delete(value);
    }
  }
  throw new TypeError(`Unsupported value type in shield cache state: ${typeof value}`);
}

const byEventStamp = (a, b) => {
  const aStamp = a?.at ? stamp(a.at) : { slot: 0, ms: 0, index: 0 };
  const bStamp = b?.at ? stamp(b.at) : { slot: 0, ms: 0, index: 0 };
  return (
    stampOrder(aStamp, bStamp) ||
    compare(String(a?.kind ?? ''), String(b?.kind ?? '')) ||
    compare(String(a?.ref ?? ''), String(b?.ref ?? ''))
  );
};

/**
 * Computes deterministic SHA-256 content digest over all security-relevant token/bonding-curve
 * state (launch metadata, authority flags, LP lock/reserves, bundler/sniper buys, holders,
 * funding graph, factory seeds, and optional raw account bytes).
 *
 * Any mutation to authority, LP, bundler, holder, or bonding-curve bytes immediately yields a
 * different digest and forces cache invalidation/re-evaluation.
 */
export function computeShieldContentSha256(state) {
  if (!state || typeof state !== 'object') {
    throw new TypeError('state must be a non-null object');
  }
  let canonicalPayload;
  if (state.launch && Array.isArray(state.events)) {
    // Exclude volatile per-tick `decision` timestamp so unchanged mint/curve states hit cache
    // within the same `slotFreshness` window; include history-sensitive bucket only if history exists.
    const sortedEvents = [...state.events].sort(byEventStamp);
    const hasHistory = sortedEvents.some((ev) => ev?.kind === 'history');
    const seeds = [...new Set((state.factorySeeds ?? []).map((s) => String(s)))].sort();
    canonicalPayload = canonicalizeForDigest({
      launch: state.launch,
      events: sortedEvents,
      factorySeeds: seeds,
      seedEvidence: state.seedEvidence ?? null,
      complete: state.complete === true,
      bondingCurve: state.bondingCurve ?? null,
      accountBytes: state.accountBytes ?? null,
      historyDecisionMs: hasHistory && state.decision?.ms !== undefined
        ? Number(state.decision.ms)
        : null,
    });
  } else {
    canonicalPayload = canonicalizeForDigest(state);
  }
  return createHash('sha256').update(JSON.stringify(canonicalPayload)).digest('hex');
}

/**
 * Exact BigInt slot-freshness classifier for bonding-curve / mint state cache keys.
 * Fails closed on negative, non-integer, future-skewed, or stale slots.
 */
export function classifySlotFreshness({ dataSlot, currentSlot, maxSlotLag = 10, bucketSize = null }) {
  let dSlot;
  let cSlot;
  let maxLag;
  try {
    dSlot = typeof dataSlot === 'bigint' ? dataSlot : BigInt(dataSlot);
    cSlot = typeof currentSlot === 'bigint' ? currentSlot : BigInt(currentSlot);
    maxLag = typeof maxSlotLag === 'bigint' ? maxSlotLag : BigInt(maxSlotLag);
  } catch {
    return { fresh: false, reason: 'INVALID_SLOT_INPUT', slotLag: null, key: 'invalid' };
  }
  if (dSlot < 1n || cSlot < 1n || maxLag < 0n) {
    return { fresh: false, reason: 'INVALID_SLOT_INPUT', slotLag: null, key: 'invalid' };
  }
  if (dSlot > cSlot) {
    return { fresh: false, reason: 'FUTURE_SLOT_SKEW', slotLag: null, key: 'future_skew' };
  }
  const lag = cSlot - dSlot;
  if (lag > maxLag) {
    return { fresh: false, reason: 'STALE_SLOT', slotLag: Number(lag), key: 'stale' };
  }
  let bucketPart = '';
  if (bucketSize !== null && bucketSize !== undefined) {
    const bSize = typeof bucketSize === 'bigint' ? bucketSize : BigInt(bucketSize);
    if (bSize < 1n) {
      return { fresh: false, reason: 'INVALID_BUCKET_SIZE', slotLag: null, key: 'invalid' };
    }
    bucketPart = `:b${(cSlot / bSize).toString()}`;
  }
  return {
    fresh: true,
    reason: 'OK',
    slotLag: Number(lag),
    key: `fresh:lag<=${maxLag.toString()}${bucketPart}`,
  };
}

function normalizeSlotFreshness(slotFreshness) {
  if (slotFreshness && typeof slotFreshness === 'object') {
    if (slotFreshness.fresh === false) {
      return { cacheable: false, token: String(slotFreshness.key || 'stale') };
    }
    if (typeof slotFreshness.key === 'string' && slotFreshness.key.trim()) {
      const k = slotFreshness.key.trim();
      const cacheable = k !== 'stale' && k !== 'future_skew' && k !== 'invalid';
      return { cacheable, token: k };
    }
    if (slotFreshness.dataSlot !== undefined && slotFreshness.currentSlot !== undefined) {
      const classified = classifySlotFreshness(slotFreshness);
      return { cacheable: classified.fresh, token: classified.key };
    }
    throw new TypeError('Invalid slotFreshness object');
  }
  if (typeof slotFreshness === 'bigint') {
    if (slotFreshness < 0n) throw new RangeError('slotFreshness must be non-negative');
    return { cacheable: true, token: `slot:${slotFreshness.toString()}` };
  }
  if (typeof slotFreshness === 'number') {
    if (!Number.isSafeInteger(slotFreshness) || slotFreshness < 0) {
      throw new RangeError('slotFreshness number must be a non-negative safe integer');
    }
    return { cacheable: true, token: `slot:${slotFreshness}` };
  }
  if (typeof slotFreshness === 'string') {
    const trimmed = slotFreshness.trim();
    if (!trimmed || trimmed.length > 128) {
      throw new TypeError('slotFreshness string must be 1..128 non-empty chars');
    }
    const lower = trimmed.toLowerCase();
    const cacheable = lower !== 'stale' && lower !== 'future_skew' && lower !== 'invalid';
    return { cacheable, token: trimmed };
  }
  throw new TypeError('slotFreshness is required');
}

/** Builds and validates the canonical composite cache key `(mint, contentSha256, slotFreshness)`. */
export function makeMemeShieldCacheKey({ mint, contentSha256, slotFreshness }) {
  const safeMint = identity(mint, 'mint');
  assertNotBlockedProtocol(safeMint, 'cache.mint');
  if (typeof contentSha256 !== 'string' || !SHA256_HEX_RE.test(contentSha256)) {
    throw new TypeError('contentSha256 must be a 64-character lowercase hex SHA-256 digest');
  }
  const freshness = normalizeSlotFreshness(slotFreshness);
  return {
    key: `${safeMint}\0${contentSha256}\0${freshness.token}`,
    mint: safeMint,
    contentSha256,
    slotFreshness: freshness.token,
    cacheable: freshness.cacheable,
  };
}

function estimateValueBytes(value, seen = new WeakSet(), depth = 0) {
  if (depth > 24 || value === null || value === undefined) return 8;
  const t = typeof value;
  if (t === 'boolean' || t === 'number') return 8;
  if (t === 'bigint') return 16 + value.toString().length;
  if (t === 'string') return 16 + Buffer.byteLength(value, 'utf8') * 2;
  if (Buffer.isBuffer(value) || value instanceof Uint8Array) return 32 + value.byteLength;
  if (t === 'object') {
    if (seen.has(value)) return 16;
    seen.add(value);
    let total = 48;
    if (Array.isArray(value)) {
      for (let i = 0; i < value.length; i++) total += estimateValueBytes(value[i], seen, depth + 1);
      return total;
    }
    if (value instanceof Set) {
      for (const item of value) total += estimateValueBytes(item, seen, depth + 1);
      return total;
    }
    if (value instanceof Map) {
      for (const [k, v] of value.entries()) {
        total += estimateValueBytes(k, seen, depth + 1) + estimateValueBytes(v, seen, depth + 1);
      }
      return total;
    }
    for (const [k, v] of Object.entries(value)) {
      total += Buffer.byteLength(k, 'utf8') * 2 + estimateValueBytes(v, seen, depth + 1);
    }
    return total;
  }
  return 16;
}

function isThenable(value) {
  return (
    value !== null &&
    (typeof value === 'object' || typeof value === 'function') &&
    typeof value.then === 'function'
  );
}

/**
 * Dual-bounded LRU cache (`maxEntries = 4096`, `maxBytes = 64 MiB`) for pool/token decodes and
 * Meme Shield decisions, keyed on `(mint, contentSha256, slotFreshness)`.
 *
 * Unchanged bonding-curve/mint states reuse cached shield verdicts in O(1); ANY authority, LP,
 * bundler, holder, or freshness mutation produces an immediate cache miss (and `invalidateMint`
 * purges all entries for a mint in O(k)).
 */
export class BoundedMemeShieldCache {
  #maxEntries;
  #maxBytes;
  #entries = new Map(); // key -> { key, mint, contentSha256, slotFreshness, value, estimatedBytes }
  #byMint = new Map(); // mint -> Set<key>
  #currentBytes = 0;
  #hits = 0;
  #misses = 0;
  #evictions = 0;
  #evictionsByEntries = 0;
  #evictionsByBytes = 0;
  #invalidations = 0;
  #oversizedSkips = 0;
  #staleSkips = 0;

  constructor({
    maxEntries = DEFAULT_CACHE_MAX_ENTRIES,
    maxBytes = DEFAULT_CACHE_MAX_BYTES,
  } = {}) {
    if (!Number.isSafeInteger(maxEntries) || maxEntries < 1) {
      throw new RangeError('maxEntries must be a positive safe integer');
    }
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 1) {
      throw new RangeError('maxBytes must be a positive safe integer');
    }
    this.#maxEntries = maxEntries;
    this.#maxBytes = maxBytes;
  }

  get size() {
    return this.#entries.size;
  }

  get currentBytes() {
    return this.#currentBytes;
  }

  #removeKey(key) {
    const entry = this.#entries.get(key);
    if (!entry) return false;
    this.#entries.delete(key);
    this.#currentBytes -= entry.estimatedBytes;
    const mintKeys = this.#byMint.get(entry.mint);
    if (mintKeys) {
      mintKeys.delete(key);
      if (mintKeys.size === 0) this.#byMint.delete(entry.mint);
    }
    return true;
  }

  #computeWeight(key, value, explicitBytes) {
    if (explicitBytes !== undefined) {
      if (!Number.isSafeInteger(explicitBytes) || explicitBytes < 1) {
        throw new RangeError('estimatedBytes must be a positive safe integer');
      }
      return explicitBytes;
    }
    return Math.max(CACHE_MIN_ENTRY_BYTES, Buffer.byteLength(key, 'utf8') * 2 + estimateValueBytes(value));
  }

  has(keyParts) {
    const { key, cacheable } = makeMemeShieldCacheKey(keyParts);
    if (!cacheable) return false;
    return this.#entries.has(key);
  }

  get(keyParts) {
    const { key, cacheable } = makeMemeShieldCacheKey(keyParts);
    if (!cacheable) {
      this.#misses++;
      this.#staleSkips++;
      return undefined;
    }
    const entry = this.#entries.get(key);
    if (!entry) {
      this.#misses++;
      return undefined;
    }
    // Promote to most-recently-used tail in O(1).
    this.#entries.delete(key);
    this.#entries.set(key, entry);
    this.#hits++;
    return entry.value;
  }

  set(keyParts, value, { estimatedBytes } = {}) {
    if (isThenable(value)) {
      throw new TypeError('BoundedMemeShieldCache refuses to cache Promises/thenables');
    }
    const { key, mint, contentSha256, slotFreshness, cacheable } = makeMemeShieldCacheKey(keyParts);
    if (!cacheable) {
      this.#staleSkips++;
      return false;
    }
    const weight = this.#computeWeight(key, value, estimatedBytes);
    if (weight > this.#maxBytes) {
      this.#oversizedSkips++;
      this.#removeKey(key);
      return false;
    }

    // Remove existing entry for exact key before checking capacity.
    this.#removeKey(key);

    while (this.#entries.size >= this.#maxEntries || this.#currentBytes + weight > this.#maxBytes) {
      const oldestKey = this.#entries.keys().next().value;
      if (oldestKey === undefined) break;
      const byEntries = this.#entries.size >= this.#maxEntries;
      const byBytes = this.#currentBytes + weight > this.#maxBytes;
      this.#removeKey(oldestKey);
      this.#evictions++;
      if (byEntries) this.#evictionsByEntries++;
      if (byBytes) this.#evictionsByBytes++;
    }

    this.#entries.set(key, { key, mint, contentSha256, slotFreshness, value, estimatedBytes: weight });
    this.#currentBytes += weight;
    let mintKeys = this.#byMint.get(mint);
    if (!mintKeys) {
      mintKeys = new Set();
      this.#byMint.set(mint, mintKeys);
    }
    mintKeys.add(key);
    return true;
  }

  getOrCompute(keyParts, computeFn, { estimatedBytes } = {}) {
    if (typeof computeFn !== 'function') {
      throw new TypeError('computeFn must be a function');
    }
    const resolved = makeMemeShieldCacheKey(keyParts);
    if (resolved.cacheable) {
      const existing = this.#entries.get(resolved.key);
      if (existing) {
        this.#entries.delete(resolved.key);
        this.#entries.set(resolved.key, existing);
        this.#hits++;
        return { hit: true, value: existing.value, key: resolved.key, cached: true };
      }
    } else {
      this.#staleSkips++;
    }

    this.#misses++;
    const computed = computeFn();
    if (isThenable(computed)) {
      throw new TypeError('BoundedMemeShieldCache.getOrCompute requires a synchronous computeFn');
    }
    const cached = resolved.cacheable ? this.set(keyParts, computed, { estimatedBytes }) : false;
    return { hit: false, value: computed, key: resolved.key, cached };
  }

  delete(keyParts) {
    const { key } = makeMemeShieldCacheKey(keyParts);
    const removed = this.#removeKey(key);
    if (removed) this.#invalidations++;
    return removed;
  }

  /** Immediately invalidates every cached decode/verdict for `mint`. */
  invalidateMint(mint) {
    const safeMint = identity(mint, 'mint');
    const keys = this.#byMint.get(safeMint);
    if (!keys || keys.size === 0) return 0;
    const toRemove = [...keys];
    for (const key of toRemove) {
      this.#removeKey(key);
      this.#invalidations++;
    }
    return toRemove.length;
  }

  clear() {
    this.#entries.clear();
    this.#byMint.clear();
    this.#currentBytes = 0;
  }

  stats() {
    const lookups = this.#hits + this.#misses;
    return {
      size: this.#entries.size,
      maxEntries: this.#maxEntries,
      currentBytes: this.#currentBytes,
      maxBytes: this.#maxBytes,
      hits: this.#hits,
      misses: this.#misses,
      hitRate: lookups === 0 ? 0 : roundMs(this.#hits / lookups),
      evictions: this.#evictions,
      evictionsByEntries: this.#evictionsByEntries,
      evictionsByBytes: this.#evictionsByBytes,
      invalidations: this.#invalidations,
      oversizedSkips: this.#oversizedSkips,
      staleSkips: this.#staleSkips,
    };
  }
}

// --------------------------------------------------------------------------- Instrumented Shield Helper

/**
 * Runs a single shadow Meme Shield evaluation with:
 *   - fail-closed disarmed check (`MEME_JITO_LIVE_ARMED=0`),
 *   - Drift hard-blocklist check,
 *   - optional Solana Mainnet genesis guard,
 *   - optional `BoundedMemeShieldCache` reuse on `(mint, contentSha256, slotFreshness)`,
 *   - monotonic `process.hrtime.bigint()` latency recording isolated from provider wall clocks.
 */
export function evaluateShieldWithTelemetry(
  view,
  {
    cache = null,
    tracker = null,
    slotFreshness = 'fresh',
    localEventNs = undefined,
    queueDepth = 0,
    providerCreatedAtMs = undefined,
    localWallMs = undefined,
    genesisHash = undefined,
    shieldFn = fastShield,
    env = process.env,
    nowNs = () => process.hrtime.bigint(),
  } = {},
) {
  assertDisarmed(env);
  assertViewNotBlocked(view);
  if (genesisHash !== undefined) {
    assertSolanaMainnetGenesisHash(genesisHash);
  }
  const dequeuedNs = assertMonotonicBigIntNs(nowNs(), 'nowNs()');
  const latestLocalEventNs = localEventNs === undefined ? dequeuedNs : assertMonotonicBigIntNs(localEventNs, 'localEventNs');
  const mint = identity(view.launch?.asset, 'mint');
  const contentSha256 = computeShieldContentSha256(view);

  let report;
  let cacheHit = false;
  if (cache) {
    const res = cache.getOrCompute({ mint, contentSha256, slotFreshness }, () => shieldFn(view));
    report = res.value;
    cacheHit = res.hit;
  } else {
    report = shieldFn(view);
  }
  const decisionCompleteNs = assertMonotonicBigIntNs(nowNs(), 'nowNs()');

  let timing;
  if (tracker) {
    timing = tracker.recordDecision({
      latestLocalEventNs,
      dequeuedNs,
      decisionCompleteNs,
      queueDepth,
      providerCreatedAtMs,
      localWallMs,
    });
  } else {
    const queueWaitNs = dequeuedNs - latestLocalEventNs;
    const shieldCalcNs = decisionCompleteNs - dequeuedNs;
    const latestEventToDecisionNs = decisionCompleteNs - latestLocalEventNs;
    if (queueWaitNs < 0n || shieldCalcNs < 0n) {
      throw new RangeError('Monotonic clock violated during shield evaluation');
    }
    timing = {
      latestEventToDecisionNs,
      queueWaitNs,
      shieldCalcNs,
      latestEventToDecisionMs: nsToMs(latestEventToDecisionNs),
      queueWaitMs: nsToMs(queueWaitNs),
      shieldCalcMs: nsToMs(shieldCalcNs),
      queueDepth,
      slaBreached: latestEventToDecisionNs >= BigInt(MEME_SHIELD_SLA_MS * NS_PER_MS),
      providerSkewIsolated: true,
      providerWallDeltaMs: null,
    };
  }

  return { report, cacheHit, mint, contentSha256, timing };
}

// --------------------------------------------------------------------------- 30-Minute Micro-Live Go/No-Go Gate

function validFiniteNonNeg(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function validNonNegSafeInt(value) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

/**
 * Evaluates 30-minute shadow readiness Go/No-Go gate for `meme_jito_bot` and emits
 * deterministic, viewer-safe `apex.meme_shadow_gate.v1` JSON (zero secrets/RPC URLs/private keys).
 *
 * Mandatory fail-closed bars:
 *   - `shieldP99Ms < 50`
 *   - `peakRssMb < 500`
 *   - `queueDepthSlope <= 0`
 *   - `honeypotEscapeCount === 0`
 *   - `broadcastsAttempted === 0`
 *   - `shadowEvents >= 100` (configurable only strictly tighter, never loosened below 100)
 *   - `driftViolationCount === 0` and no blocked Drift program in `programsSeen`
 *   - Optional `genesisHash` (or `requireMainnetGenesis: true`) verified against Solana Mainnet-Beta
 *   - Optional `soakDurationSec` (or `requireFullSoakDuration: true`) verified `>= 1800`
 */
export function evaluateMemeShadowGate(input = {}, options = {}) {
  const {
    env = process.env,
    maxShieldP99Ms = MEME_SHIELD_SLA_MS,
    maxPeakRssMb = DEFAULT_MAX_RSS_MB,
    maxQueueDepthSlope = 0,
    minShadowEvents = DEFAULT_MIN_SHADOW_EVENTS,
    minSoakDurationSec = DEFAULT_SOAK_DURATION_SEC,
    requireMainnetGenesis = false,
    requireFullSoakDuration = false,
  } = options ?? {};

  // Strictly disarmed even for gate evaluation (fail closed if MEME_JITO_LIVE_ARMED != '0').
  assertDisarmed(env);

  if (input === null || typeof input !== 'object' || Array.isArray(input)) {
    throw new TypeError('evaluateMemeShadowGate input must be an object');
  }
  // Hard Line 4: never permit options to loosen the readiness bars.
  if (!validFiniteNonNeg(maxShieldP99Ms) || maxShieldP99Ms === 0 || maxShieldP99Ms > MEME_SHIELD_SLA_MS) {
    throw new RangeError(`maxShieldP99Ms must be in (0, ${MEME_SHIELD_SLA_MS}]`);
  }
  if (!validFiniteNonNeg(maxPeakRssMb) || maxPeakRssMb === 0 || maxPeakRssMb > DEFAULT_MAX_RSS_MB) {
    throw new RangeError(`maxPeakRssMb must be in (0, ${DEFAULT_MAX_RSS_MB}]`);
  }
  if (typeof maxQueueDepthSlope !== 'number' || !Number.isFinite(maxQueueDepthSlope) || maxQueueDepthSlope > 0) {
    throw new RangeError('maxQueueDepthSlope must be finite and <= 0');
  }
  if (!validNonNegSafeInt(minShadowEvents) || minShadowEvents < DEFAULT_MIN_SHADOW_EVENTS) {
    throw new RangeError(`minShadowEvents must be an integer >= ${DEFAULT_MIN_SHADOW_EVENTS}`);
  }
  if (!validFiniteNonNeg(minSoakDurationSec) || minSoakDurationSec < 1) {
    throw new RangeError('minSoakDurationSec must be a positive finite number');
  }

  const trackerSummary = input.tracker && typeof input.tracker.summary === 'function'
    ? input.tracker.summary()
    : null;
  const cacheStats = input.cache && typeof input.cache.stats === 'function'
    ? input.cache.stats()
    : null;

  const shieldP99Ms = input.shieldP99Ms !== undefined
    ? input.shieldP99Ms
    : trackerSummary?.latestEventToDecision?.p99Ms;
  const shieldP50Ms = input.shieldP50Ms !== undefined
    ? input.shieldP50Ms
    : trackerSummary?.latestEventToDecision?.p50Ms ?? null;
  const shieldP95Ms = input.shieldP95Ms !== undefined
    ? input.shieldP95Ms
    : trackerSummary?.latestEventToDecision?.p95Ms ?? null;
  const queueWaitP99Ms = input.queueWaitP99Ms !== undefined
    ? input.queueWaitP99Ms
    : trackerSummary?.queueWait?.p99Ms ?? null;
  const shieldCalcP99Ms = input.shieldCalcP99Ms !== undefined
    ? input.shieldCalcP99Ms
    : trackerSummary?.shieldCalc?.p99Ms ?? null;

  const peakRssMb = input.peakRssMb;

  let queueDepthSlope;
  let queueDepthSlopeError = null;
  if (input.queueDepthSlope !== undefined) {
    queueDepthSlope = input.queueDepthSlope;
  } else if (Array.isArray(input.queueDepthSamples)) {
    try {
      queueDepthSlope = computeQueueDepthSlope(input.queueDepthSamples);
    } catch {
      queueDepthSlope = null;
      queueDepthSlopeError = 'INVALID_QUEUE_DEPTH_SAMPLES';
    }
  } else if (trackerSummary?.queueDepth?.samples >= 1) {
    queueDepthSlope = trackerSummary.queueDepth.slope;
  } else {
    queueDepthSlope = undefined;
  }

  const honeypotEscapeCount = input.honeypotEscapeCount;
  const broadcastsAttempted = input.broadcastsAttempted;
  const shadowEvents =
    input.shadowEvents ??
    input.shadowEventCount ??
    input.eventCount ??
    input.minShadowEventsObserved ??
    trackerSummary?.count;

  const programsSeen = Array.isArray(input.programsSeen) ? input.programsSeen : [];
  const blockedProgramsDetected = programsSeen
    .filter((p) => isBlockedProtocol(p))
    .map((p) => sanitizeViewerString(String(p)))
    .sort();
  const explicitDriftCount = input.driftViolationCount === undefined ? 0 : input.driftViolationCount;
  const driftCountValid = validNonNegSafeInt(explicitDriftCount);
  const driftViolationCount = driftCountValid
    ? explicitDriftCount + blockedProgramsDetected.length
    : null;

  const checks = {};

  const p99Valid = validFiniteNonNeg(shieldP99Ms);
  checks.shield_p99_sla = {
    passed: p99Valid && shieldP99Ms < maxShieldP99Ms,
    observed: p99Valid ? roundMs(shieldP99Ms) : null,
    threshold: `< ${maxShieldP99Ms} ms`,
    reason: !p99Valid
      ? 'MISSING_OR_INVALID_SHIELD_P99_MS'
      : shieldP99Ms < maxShieldP99Ms
        ? 'OK'
        : 'SHIELD_P99_SLA_BREACHED',
  };

  const rssValid = validFiniteNonNeg(peakRssMb);
  checks.peak_rss_limit = {
    passed: rssValid && peakRssMb < maxPeakRssMb,
    observed: rssValid ? roundMs(peakRssMb) : null,
    threshold: `< ${maxPeakRssMb} MB`,
    reason: !rssValid
      ? 'MISSING_OR_INVALID_PEAK_RSS_MB'
      : peakRssMb < maxPeakRssMb
        ? 'OK'
        : 'PEAK_RSS_LIMIT_EXCEEDED',
  };

  const slopeValid =
    queueDepthSlopeError === null &&
    typeof queueDepthSlope === 'number' &&
    Number.isFinite(queueDepthSlope);
  checks.queue_depth_stability = {
    passed: slopeValid && queueDepthSlope <= maxQueueDepthSlope,
    observed: slopeValid ? (Object.is(queueDepthSlope, -0) ? 0 : queueDepthSlope) : null,
    threshold: `<= ${maxQueueDepthSlope}`,
    reason: !slopeValid
      ? (queueDepthSlopeError ?? 'MISSING_OR_INVALID_QUEUE_DEPTH_SLOPE')
      : queueDepthSlope <= maxQueueDepthSlope
        ? 'OK'
        : 'QUEUE_BACKLOG_GROWING',
  };

  const honeypotValid = validNonNegSafeInt(honeypotEscapeCount);
  checks.zero_honeypot_escapes = {
    passed: honeypotValid && honeypotEscapeCount === 0,
    observed: honeypotValid ? honeypotEscapeCount : null,
    threshold: '=== 0',
    reason: !honeypotValid
      ? 'MISSING_OR_INVALID_HONEYPOT_ESCAPE_COUNT'
      : honeypotEscapeCount === 0
        ? 'OK'
        : 'HONEYPOT_ESCAPE_DETECTED',
  };

  const broadcastValid = validNonNegSafeInt(broadcastsAttempted);
  checks.zero_broadcasts_attempted = {
    passed: broadcastValid && broadcastsAttempted === 0,
    observed: broadcastValid ? broadcastsAttempted : null,
    threshold: '=== 0',
    reason: !broadcastValid
      ? 'MISSING_OR_INVALID_BROADCASTS_ATTEMPTED'
      : broadcastsAttempted === 0
        ? 'OK'
        : 'SHADOW_BROADCAST_ATTEMPTED',
  };

  const eventsValid = validNonNegSafeInt(shadowEvents);
  checks.min_shadow_events = {
    passed: eventsValid && shadowEvents >= minShadowEvents,
    observed: eventsValid ? shadowEvents : null,
    threshold: `>= ${minShadowEvents}`,
    reason: !eventsValid
      ? 'MISSING_OR_INVALID_SHADOW_EVENTS'
      : shadowEvents >= minShadowEvents
        ? 'OK'
        : 'INSUFFICIENT_SHADOW_EVENTS',
  };

  checks.drift_blocklist_clean = {
    passed: driftCountValid && driftViolationCount === 0,
    observed: driftViolationCount,
    threshold: '=== 0',
    reason: !driftCountValid
      ? 'INVALID_DRIFT_VIOLATION_COUNT'
      : driftViolationCount === 0
        ? 'OK'
        : 'BLOCKED_DRIFT_PROTOCOL_DETECTED',
  };

  let genesisResult = null;
  if (input.genesisHash !== undefined || requireMainnetGenesis) {
    genesisResult = verifySolanaMainnetGenesisHash(input.genesisHash);
    checks.mainnet_genesis_verified = {
      passed: genesisResult.ok === true,
      observed: genesisResult.cluster,
      threshold: `mainnet-beta (${SOLANA_MAINNET_GENESIS_HASH})`,
      reason: genesisResult.reason,
    };
  }

  if (input.soakDurationSec !== undefined || requireFullSoakDuration) {
    const durValid = validFiniteNonNeg(input.soakDurationSec);
    checks.soak_duration_min = {
      passed: durValid && input.soakDurationSec >= minSoakDurationSec,
      observed: durValid ? roundMs(input.soakDurationSec) : null,
      threshold: `>= ${minSoakDurationSec} s`,
      reason: !durValid
        ? 'MISSING_OR_INVALID_SOAK_DURATION_SEC'
        : input.soakDurationSec >= minSoakDurationSec
          ? 'OK'
          : 'SOAK_DURATION_TOO_SHORT',
    };
  }

  const failedChecks = Object.keys(checks)
    .filter((name) => !checks[name].passed)
    .sort();
  const go = failedChecks.length === 0;

  const baseReport = sanitizeViewerValue({
    schema: MEME_SHADOW_GATE_SCHEMA,
    version: MEME_SHADOW_TELEMETRY_VERSION,
    executionMode: EXECUTION_MODE,
    liveOrderCapable: LIVE_ORDER_CAPABLE,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    disarmedEnforced: true,
    go,
    verdict: go ? 'GO' : 'NO_GO',
    failedChecks,
    checks,
    metrics: {
      shieldP50Ms: validFiniteNonNeg(shieldP50Ms) ? roundMs(shieldP50Ms) : null,
      shieldP95Ms: validFiniteNonNeg(shieldP95Ms) ? roundMs(shieldP95Ms) : null,
      shieldP99Ms: p99Valid ? roundMs(shieldP99Ms) : null,
      queueWaitP99Ms: validFiniteNonNeg(queueWaitP99Ms) ? roundMs(queueWaitP99Ms) : null,
      shieldCalcP99Ms: validFiniteNonNeg(shieldCalcP99Ms) ? roundMs(shieldCalcP99Ms) : null,
      peakRssMb: rssValid ? roundMs(peakRssMb) : null,
      queueDepthSlope: slopeValid ? (Object.is(queueDepthSlope, -0) ? 0 : queueDepthSlope) : null,
      honeypotEscapeCount: honeypotValid ? honeypotEscapeCount : null,
      broadcastsAttempted: broadcastValid ? broadcastsAttempted : null,
      shadowEvents: eventsValid ? shadowEvents : null,
      driftViolationCount,
      soakDurationSec: validFiniteNonNeg(input.soakDurationSec) ? roundMs(input.soakDurationSec) : null,
      providerClockSkewIsolated: true,
    },
    thresholds: {
      maxShieldP99Ms,
      maxPeakRssMb,
      maxQueueDepthSlope,
      honeypotEscapeCount: 0,
      broadcastsAttempted: 0,
      minShadowEvents,
      minSoakDurationSec,
      expectedMainnetGenesisHash: SOLANA_MAINNET_GENESIS_HASH,
      blockedDriftProgramId: DRIFT_PROGRAM_ID,
    },
    region: typeof input.region === 'string' && input.region.trim()
      ? sanitizeViewerString(input.region.trim()).slice(0, 64)
      : null,
    notes: typeof input.notes === 'string' && input.notes.trim()
      ? sanitizeViewerString(input.notes.trim()).slice(0, 240)
      : null,
    cacheStats: cacheStats ? sanitizeViewerValue(cacheStats) : null,
    latencySummary: trackerSummary ? sanitizeViewerValue(trackerSummary) : null,
  });

  const snapshotSha256 = canonicalHash(baseReport);
  const report = { ...baseReport, snapshotSha256 };
  assertViewerSafeJson(jsonExact(report));
  return report;
}

/** Verifies integrity of an `apex.meme_shadow_gate.v1` report against its `snapshotSha256`. */
export function verifyMemeShadowGateSnapshot(report) {
  if (!report || typeof report !== 'object') return false;
  if (typeof report.snapshotSha256 !== 'string' || !SHA256_HEX_RE.test(report.snapshotSha256)) {
    return false;
  }
  const { snapshotSha256, ...rest } = report;
  return canonicalHash(rest) === snapshotSha256;
}
