import { Buffer } from 'node:buffer';

import { rpcProviderKey } from '../keepers_evm/evm_rpc.mjs';
import {
  encodeTransactionData,
  fromBase58,
  fromBase64Strict,
  normalizeSuiAddress,
  sameTypeTag,
} from './sui_bcs_ptb.mjs';

export const MAINNET_CHAIN_IDENTIFIER = '35834a8a';
// Live Sui Mainnet GraphQL `query { chainIdentifier }` returns the 32-byte Base58 genesis checkpoint digest
// whose first 4 bytes are `35834a8a`.
export const MAINNET_GENESIS_DIGEST_HEX = '35834a8ac17ca48fb14ac8f99c17c98747e95dd07294ae41a46b382246a4499b';
export const MAINNET_GENESIS_DIGEST_BASE58 = '4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S';
export const DEFAULT_GRAPHQL_URL = 'https://graphql.mainnet.sui.io/graphql';
// Wave 58: the public JSON-RPC fullnode answers `-32601` (method not found) for the JSON-RPC API. The default is the
// Sui GraphQL mainnet endpoint; the public legacy JSON-RPC host is refused unless APEX_SUI_ALLOW_LEGACY_JSONRPC=1.
export const DEFAULT_RPC_URL = DEFAULT_GRAPHQL_URL;
export const LEGACY_PUBLIC_JSONRPC_URL = 'https://fullnode.mainnet.sui.io:443';
const LEGACY_PUBLIC_JSONRPC_HOSTS = new Set(['fullnode.mainnet.sui.io']);
export const SUI_TRANSPORT_SCHEMA = 'apex.sui_mev_bot.streaming_transport.v1';

const SUI_COIN_TYPE = '0x2::sui::SUI';
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);
const MAX_URL_CHARS = 2048;
const MAX_CONCURRENCY = 32;
const DEFAULT_GAS_PRICE_TTL_MS = 300_000;
const DEFAULT_GAS_PRICE_REFRESH_LEAD_MS = 30_000;
const DEFAULT_FAST_POLL_MS = 250;
const U64_MAX = (1n << 64n) - 1n;
/** Gas budget placed in the TransactionData that wraps a dev-inspect TransactionKind for GraphQL simulation. */
export const DEFAULT_SIMULATION_GAS_BUDGET_MIST = 50_000_000n;
/** GraphQL `multiGetObjects` keys per request (service limit is 200; contents JSON keeps pages small). */
export const MAX_OBJECTS_PER_QUERY = 50;
/** Balance-change rows read from an exact dry run; a longer (truncated) list fails closed. */
export const MAX_BALANCE_CHANGES = 50;
/** How long a GraphQL endpoint whose exact dry run failed stays demoted before it is re-probed in the background. */
export const DRY_RUN_REPROBE_MS = 30_000;
// An endpoint down at start-up (or later failing verification) is re-probed in the background with this backoff.
export const ENDPOINT_REPROBE_BASE_MS = 1_000;
export const ENDPOINT_REPROBE_MAX_MS = 30_000;
// Quorum reads wait this long past the second reply for the remaining providers (so the confirmed checkpoint does not
// depend on reply order), and treat a by-number read unanswered this long past the head RTT as stalled.
export const DEFAULT_QUORUM_GRACE_MS = 25;
const TX_DIGEST_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

const METHODS = [
  'sui_getChainIdentifier', 'sui_getLatestCheckpointSequenceNumber', 'sui_getCheckpoint',
  'sui_multiGetObjects', 'suix_getDynamicFields', 'sui_getReferenceGasPrice', 'suix_getBalance',
  'sui_devInspectTransactionBlock', 'suix_getCoins',
];

const ISO_TIMESTAMP_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$/;

export function redactUrl(input) {
  return String(input)
    .replace(/\b[a-z][a-z0-9+.-]*(?:%3a|:)(?:(?:%2f|\\\/|\/){2})[^\s"'<>]+/gi, (match) => {
      if (!/^https?:\/\//i.test(match)) return '[redacted URL]';
      try { return new URL(match).origin; } catch { return '[redacted URL]'; }
    })
    .replace(/(?:\/\/|(?:[a-z0-9-]+\.)+[a-z]{2,}(?=[:/?#]))[^\s"'<>,;]+/gi,
      (match, offset, source) => /https?:$/i.test(source.slice(0, offset)) ? match : '[redacted URL]')
    .replace(/\bBearer\s+[^\s"',;]+/gi, 'Bearer [redacted]')
    .replace(/\b(x[-_]?api[-_]?key|x[-_]?token|authorization|api[-_]?key|(?:access[-_]?)?token|secret|password|private[-_]?key)(\s*[=:]\s*)[^\s"',;&]+/gi,
      '$1$2[redacted]')
    .replace(/[\x00-\x1f\x7f\u2028\u2029]/g, ' ');
}

function error(message) {
  return new Error(redactUrl(message));
}

/** A request that never got a reply (timeout, connection failure, HTTP error): the endpoint, not its data, failed. */
function transportError(message) {
  return Object.assign(error(message), { transport: true });
}

export class SuiQuorumError extends Error {
  constructor(code, message) {
    super(redactUrl(message));
    this.name = 'SuiQuorumError'; this.code = code; this.quorumRefusal = true;
  }
}

export function distinctSuiProviders(urls, { graphqlOnly = false } = {}) {
  const out = new Set();
  for (const url of Array.isArray(urls) ? urls : []) {
    if (!graphqlOnly || isGraphqlUrl(url)) { const key = rpcProviderKey(url); if (key) out.add(key); }
  }
  return out;
}

export function isGraphqlUrl(value) {
  try {
    return /\/graphql\/?$/i.test(new URL(String(value).trim()).pathname);
  } catch {
    return false;
  }
}

/**
 * Strict armed Sui RPC / GraphQL / gRPC endpoint validator.
 * Mirrors deploy/soak_all_bots.mjs policy: HTTPS (or GRPCS when allowGrpc=true) only;
 * plaintext HTTP (or GRPC) allowed ONLY for loopback hosts when allowLoopbackHttp=true.
 * Embedded credentials, fragments, control chars, whitespace and non-allowed schemes fail closed.
 * The returned object NEVER carries the raw URL.
 */
export function validateArmedSuiRpcUrl(input, { allowLoopbackHttp = true, allowGrpc = false } = {}) {
  const refuse = (reason, extra = {}) => Object.freeze({
    ok: false,
    reason,
    scheme: null,
    host: null,
    loopback: false,
    protocolKind: null,
    redacted: '[invalid url]',
    ...extra,
  });
  if (typeof input !== 'string') return refuse('NOT_A_STRING');
  const raw = input.trim();
  if (!raw) return refuse('EMPTY');
  if (raw.length > MAX_URL_CHARS) return refuse('TOO_LONG');
  if (/[\x00-\x20\x7f-\x9f\\]/.test(raw)) return refuse('CONTROL_OR_WHITESPACE');
  let url;
  try {
    url = new URL(raw);
  } catch {
    return refuse('INVALID_URL');
  }
  const scheme = url.protocol.replace(/:$/, '').toLowerCase();
  const loopback = LOOPBACK_HOSTS.has(url.hostname.toLowerCase());
  const redacted = url.protocol === 'https:' || url.protocol === 'http:'
    ? url.origin
    : `${scheme}://${url.host || '[invalid]'}`;
  const protocolKind = /\/graphql\/?$/i.test(url.pathname)
    ? 'graphql'
    : (scheme === 'grpc' || scheme === 'grpcs')
      ? 'grpc'
      : 'json-rpc';
  const base = { scheme, host: url.host || null, loopback, protocolKind, redacted };
  if (url.hash) return refuse('HASH_NOT_ALLOWED', base);
  if (url.username || url.password) return refuse('CREDENTIALS_IN_URL', base);
  if (!url.hostname) return refuse('NO_HOST', base);
  const secure = scheme === 'https' || (allowGrpc && scheme === 'grpcs');
  const plaintext = scheme === 'http' || (allowGrpc && scheme === 'grpc');
  if (!secure && !plaintext) return refuse('SCHEME_NOT_ALLOWED', base);
  if (secure) return Object.freeze({ ok: true, reason: null, ...base });
  if (allowLoopbackHttp === true && loopback) return Object.freeze({ ok: true, reason: null, ...base });
  return refuse('HTTP_NOT_LOOPBACK', base);
}

function parseEndpoint(value, { allowLoopbackHttp = true, allowGrpc = false } = {}) {
  const verdict = validateArmedSuiRpcUrl(value, { allowLoopbackHttp, allowGrpc });
  if (!verdict.ok) throw error(`Invalid Sui RPC URL (${verdict.reason})`);
  return { url: new URL(value.trim()), verdict };
}

/** True for the public (dead for JSON-RPC) `fullnode.mainnet.sui.io` legacy JSON-RPC host. */
export function isLegacyPublicJsonRpcUrl(value) {
  try {
    const url = new URL(String(value).trim());
    return LEGACY_PUBLIC_JSONRPC_HOSTS.has(url.hostname.toLowerCase()) && !/\/graphql\/?$/i.test(url.pathname);
  } catch {
    return false;
  }
}

export function rpcUrlsFromEnv(env = process.env, { allowLoopbackHttp = true } = {}) {
  const raw = env.APEX_SUI_RPC_URLS?.trim() || env.APEX_SUI_RPC_URL?.trim() || DEFAULT_RPC_URL;
  const urls = [...new Set(raw.split(/[\s,]+/).filter(Boolean))];
  if (!urls.length) throw error('Missing Sui RPC URLs');
  const allowLegacy = env.APEX_SUI_ALLOW_LEGACY_JSONRPC === '1';
  for (const url of urls) {
    parseEndpoint(url, { allowLoopbackHttp });
    if (isLegacyPublicJsonRpcUrl(url) && !allowLegacy) {
      throw error('Sui RPC URL is the retired public JSON-RPC fullnode (set APEX_SUI_ALLOW_LEGACY_JSONRPC=1 to override)');
    }
  }
  return urls;
}

export function graphqlUrlsFromEnv(env = process.env, { allowLoopbackHttp = true } = {}) {
  const raw = env.APEX_SUI_GRAPHQL_URLS?.trim() || env.APEX_SUI_GRAPHQL_URL?.trim() || '';
  if (!raw) return [];
  const urls = [...new Set(raw.split(/[\s,]+/).filter(Boolean))];
  for (const url of urls) parseEndpoint(url, { allowLoopbackHttp });
  return urls;
}

export function grpcUrlFromEnv(env = process.env, { allowLoopbackHttp = true } = {}) {
  const raw = env.APEX_SUI_GRPC_URL?.trim() || '';
  if (!raw) return null;
  parseEndpoint(raw, { allowLoopbackHttp, allowGrpc: true });
  return raw;
}

export function parseSuiTimestampMs(value) {
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value) || value <= 0) throw error('Invalid Sui timestamp');
    return value;
  }
  if (typeof value === 'bigint') {
    if (value <= 0n || value > BigInt(Number.MAX_SAFE_INTEGER)) throw error('Invalid Sui timestamp');
    return Number(value);
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (/^[1-9][0-9]{0,15}$/.test(trimmed)) {
      const n = Number(trimmed);
      if (Number.isSafeInteger(n) && n > 0) return n;
    }
    if (ISO_TIMESTAMP_RE.test(trimmed)) {
      const parsed = Date.parse(trimmed);
      if (Number.isSafeInteger(parsed) && parsed > 0) return parsed;
    }
  }
  throw error('Invalid Sui timestamp');
}

function parseExactUint(value, label, minimum = 0n, maximum = U64_MAX) {
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value) || value < 0) throw error(`Invalid ${label}`);
    const n = BigInt(value);
    if (n < minimum || n > maximum) throw error(`Invalid ${label}`);
    return n;
  }
  if (typeof value !== 'bigint' && !(typeof value === 'string' && /^[0-9]{1,40}$/.test(value.trim()))) {
    throw error(`Invalid ${label}`);
  }
  const amount = BigInt(typeof value === 'string' ? value.trim() : value);
  if (amount < minimum || amount > maximum) throw error(`Invalid ${label}`);
  return amount;
}

function parseOptionalEpoch(value) {
  if (value === undefined || value === null || value === '') return null;
  return parseExactUint(value, 'epoch', 0n).toString();
}

/**
 * Bounded-concurrency async mapper for parallel devInspect / GraphQL simulateTransaction waves.
 * Preserves input ordering in output array while capping concurrent in-flight RPC requests.
 */
export async function mapWithConcurrency(items, concurrency, workerFn) {
  if (!Array.isArray(items)) throw error('items must be an array');
  if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > MAX_CONCURRENCY) {
    throw error('Invalid concurrency bound');
  }
  if (typeof workerFn !== 'function') throw error('workerFn must be a function');
  if (items.length === 0) return [];
  const results = new Array(items.length);
  let cursor = 0;
  const lanes = Math.min(concurrency, items.length);
  await Promise.all(Array.from({ length: lanes }, async () => {
    while (true) {
      const index = cursor;
      cursor += 1;
      if (index >= items.length) return;
      results[index] = await workerFn(items[index], index);
    }
  }));
  return results;
}

/**
 * Epoch-aware reference gas price cache with non-blocking background refresh.
 * Eliminates serial sui_getReferenceGasPrice RTTs from the hot path (Sui updates
 * referenceGasPrice once per ~24h epoch).
 */
export class ReferenceGasPriceCache {
  constructor({
    fetcher,
    ttlMs = DEFAULT_GAS_PRICE_TTL_MS,
    refreshLeadMs = DEFAULT_GAS_PRICE_REFRESH_LEAD_MS,
    now = Date.now,
  } = {}) {
    if (typeof fetcher !== 'function') throw error('ReferenceGasPriceCache requires fetcher function');
    if (!Number.isInteger(ttlMs) || ttlMs < 1_000 || ttlMs > 86_400_000) throw error('Invalid gas price TTL');
    if (!Number.isInteger(refreshLeadMs) || refreshLeadMs < 0 || refreshLeadMs > ttlMs) {
      throw error('Invalid gas price refresh lead');
    }
    if (typeof now !== 'function') throw error('Invalid clock function');
    this._fetcher = fetcher;
    this._ttlMs = ttlMs;
    this._refreshLeadMs = refreshLeadMs;
    this._now = now;
    this._gasPrice = null;
    this._epoch = null;
    this._fetchedAtMs = null;
    this._inFlight = null;
    this._inFlightEpoch = null;
    this._hits = 0;
    this._misses = 0;
    this._backgroundRefreshes = 0;
    this._refreshes = 0;
    this._errors = 0;
  }

  seed({ gasPrice, epoch = null, nowMs = this._now() } = {}) {
    const validated = parseExactUint(gasPrice, 'reference gas price', 1n).toString();
    const ts = parseSuiTimestampMs(nowMs);
    this._gasPrice = validated;
    this._epoch = parseOptionalEpoch(epoch);
    this._fetchedAtMs = ts;
    return validated;
  }

  peek({ epoch = null, nowMs = this._now() } = {}) {
    if (this._gasPrice === null || this._fetchedAtMs === null) return null;
    const ts = parseSuiTimestampMs(nowMs);
    const age = ts - this._fetchedAtMs;
    if (age < 0 || age > this._ttlMs) return null;
    const normalizedEpoch = parseOptionalEpoch(epoch);
    if (normalizedEpoch !== null && this._epoch !== normalizedEpoch) return null;
    return this._gasPrice;
  }

  _runRefresh(epochHint, isBackground) {
    if (this._inFlight && (epochHint === null || this._inFlightEpoch === epochHint)) return this._inFlight;
    if (isBackground) this._backgroundRefreshes += 1;
    this._refreshes += 1;
    const prev = this._inFlight;
    this._inFlightEpoch = epochHint;
    const run = (prev ? prev.catch(() => {}) : Promise.resolve())
      .then(() => this._fetcher(epochHint))
      .then((raw) => {
        const isObject = raw !== null && typeof raw === 'object';
        const value = isObject ? raw.gasPrice ?? raw.referenceGasPrice : raw;
        // W69 R3: a price is labelled only with the epoch its own reply carries (a bare scalar proves none), and a
        // reply for another epoch than the one asked for is refused, never cached: no previous-epoch price leaks in.
        const provenEpoch = isObject ? parseOptionalEpoch(raw.epoch) : null;
        if (epochHint !== null && provenEpoch !== epochHint) throw error('Sui reference gas price epoch mismatch');
        return this.seed({ gasPrice: value, epoch: provenEpoch, nowMs: this._now() });
      })
      .catch((cause) => {
        this._errors += 1;
        throw cause;
      })
      .finally(() => {
        if (this._inFlight === run) {
          this._inFlight = null;
          this._inFlightEpoch = null;
        }
      });
    this._inFlight = run;
    return run;
  }

  async get({ epoch = null, forceRefresh = false } = {}) {
    const normalizedEpoch = parseOptionalEpoch(epoch);
    const nowMs = parseSuiTimestampMs(this._now());
    const hasValue = this._gasPrice !== null && this._fetchedAtMs !== null;
    const age = hasValue ? nowMs - this._fetchedAtMs : Infinity;
    const epochMismatch = normalizedEpoch !== null && this._epoch !== normalizedEpoch;

    if (!forceRefresh && hasValue && !epochMismatch && age >= 0 && age <= this._ttlMs) {
      this._hits += 1;
      if (this._refreshLeadMs > 0 && age >= this._ttlMs - this._refreshLeadMs) {
        // Non-blocking background refresh — zero hot-path stall
        this._runRefresh(normalizedEpoch ?? this._epoch, true).catch(() => {});
      }
      return this._gasPrice;
    }

    this._misses += 1;
    return this._runRefresh(normalizedEpoch, false);
  }

  stats() {
    return Object.freeze({
      hits: this._hits,
      misses: this._misses,
      backgroundRefreshes: this._backgroundRefreshes,
      refreshes: this._refreshes,
      errors: this._errors,
      cachedGasPrice: this._gasPrice,
      cachedEpoch: this._epoch,
      fetchedAtMs: this._fetchedAtMs,
      ttlMs: this._ttlMs,
      refreshLeadMs: this._refreshLeadMs,
    });
  }
}

function expose(verify, request, extra = {}) {
  return Object.freeze({
    verify,
    ...Object.fromEntries(METHODS.map((method) => [method, (...params) => request(method, params)])),
    ...extra,
  });
}

// -----------------------------------------------------------------------------
// Sui GraphQL RPC Queries & Response Normalizers (Zero External Dependencies)
// -----------------------------------------------------------------------------

const GQL_CHAIN_ID_QUERY = 'query ApexChainId { chainIdentifier }';

const GQL_CHECKPOINT_HEADER_QUERY = `query ApexCheckpointHeader {
  checkpoint {
    sequenceNumber
    timestamp
    digest
    epoch {
      epochId
      referenceGasPrice
    }
  }
}`;

const GQL_TICK_SNAPSHOT_WITH_BALANCE_QUERY = `query ApexTickSnapshot($owner: SuiAddress!, $coinType: String!) {
  checkpoint {
    sequenceNumber
    timestamp
    digest
    epoch {
      epochId
      referenceGasPrice
    }
  }
  address(address: $owner) {
    balance(coinType: $coinType) {
      totalBalance
      coinType {
        repr
      }
    }
  }
}`;

const GQL_CHECKPOINT_BY_SEQ_QUERY = `query ApexCheckpointBySeq($seq: UInt53!) {
  checkpoint(sequenceNumber: $seq) {
    sequenceNumber
    timestamp
    digest
    epoch {
      epochId
      referenceGasPrice
    }
  }
}`;

const GQL_REF_GAS_PRICE_QUERY = `query ApexRefGasPrice {
  epoch {
    epochId
    referenceGasPrice
  }
}`;

const GQL_BALANCE_QUERY = `query ApexBalance($owner: SuiAddress!, $coinType: String!) {
  address(address: $owner) {
    balance(coinType: $coinType) {
      totalBalance
      coinType {
        repr
      }
    }
  }
}`;

// Wave 58: live schema is `simulateTransaction(transaction: JSON!, checksEnabled, doGasSelection)`; failures are reported
// in `effects.executionError` (there is no top-level `error`), and each return value is a
// `CommandOutput { argument value { type { repr } bcs } }`.
const GQL_SIMULATE_TX_QUERY = `query ApexSimulateTransaction($transaction: JSON!) {
  simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: true) {
    effects {
      status
      executionError {
        message
      }
      gasEffects {
        gasSummary {
          computationCost
          storageCost
          storageRebate
        }
      }
    }
    outputs {
      returnValues {
        argument {
          __typename
        }
        value {
          type {
            repr
          }
          bcs
        }
      }
    }
  }
}`;

// Paper-only fallback when an unfunded sender has no gas coins and `doGasSelection: true` rejects (BAD_USER_INPUT).
const GQL_SIMULATE_UNFUNDED_SCAN_QUERY = `query ApexSimulateUnfundedScan($transaction: JSON!) {
  simulateTransaction(transaction: $transaction, checksEnabled: false, doGasSelection: false) {
    effects {
      status
      executionError {
        message
      }
      gasEffects {
        gasSummary {
          computationCost
          storageCost
          storageRebate
        }
      }
    }
    outputs {
      returnValues {
        argument {
          __typename
        }
        value {
          type {
            repr
          }
          bcs
        }
      }
    }
  }
}`;

// Wave 58 PR-B7: the live schema has no `Address.coins`; owned SUI coins are `Address.objects` filtered by the
// `0x2::coin::Coin<T>` type, and a coin's balance is the u64 after its 32-byte UID in the object's BCS contents.
const GQL_COINS_QUERY = `query ApexCoins($owner: SuiAddress!, $coinStructType: String!, $first: Int!, $after: String) {
  address(address: $owner) {
    objects(first: $first, after: $after, filter: { type: $coinStructType }) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        address
        version
        digest
        contents {
          type {
            repr
          }
          bcs
        }
      }
    }
  }
}`;

// Transaction effects selection shared by execution, exact simulation and digest lookups (live schema, Wave 58 B7).
const GQL_EFFECTS_FIELDS = `
    digest
    status
    executionError {
      message
    }
    checkpoint {
      sequenceNumber
    }
    gasEffects {
      gasObject {
        address
        version
        digest
      }
      gasSummary {
        computationCost
        storageCost
        storageRebate
        nonRefundableStorageFee
      }
    }
    objectChanges(first: 50) {
      pageInfo {
        hasNextPage
      }
      nodes {
        address
        idCreated
        idDeleted
        outputState {
          version
          digest
        }
      }
    }`;

// Live mutation: executeTransaction(transactionDataBcs: Base64!, signatures: [Base64!]!): ExecutionResult! (the retired
// beta schema's executeTransactionBlock(txBytes, signatures) no longer exists on graphql.mainnet.sui.io).
const GQL_EXECUTE_TX_MUTATION = `mutation ApexExecuteTransaction($transactionDataBcs: Base64!, $signatures: [Base64!]!) {
  executeTransaction(transactionDataBcs: $transactionDataBcs, signatures: $signatures) {
    effects {${GQL_EFFECTS_FIELDS}
    }
  }
}`;

// Exact pre-sign dry run of the very bytes that will be signed: checks on, no server-side gas selection (any
// rewrite of the gas data would change the digest). It is the only query that selects `balanceChanges` (live schema:
// `BalanceChange { owner: Address, coinType: MoveType, amount: BigInt }`), which the signer cross-checks before signing.
const GQL_SIMULATE_EXACT_QUERY = `query ApexSimulateExactTransaction($transaction: JSON!) {
  simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: false) {
    effects {${GQL_EFFECTS_FIELDS}
    balanceChanges(first: ${MAX_BALANCE_CHANGES}) {
      pageInfo {
        hasNextPage
      }
      nodes {
        owner {
          address
        }
        coinType {
          repr
        }
        amount
      }
    }
    }
    outputs {
      returnValues {
        argument {
          __typename
        }
        value {
          type {
            repr
          }
          bcs
        }
      }
    }
  }
}`;

const GQL_TX_EFFECTS_QUERY = `query ApexTransactionEffects($digest: String!) {
  transactionEffects(digest: $digest) {${GQL_EFFECTS_FIELDS}
  }
}`;

// W69 round 2: a package's upgrade lineage (every version of the package at `address`), read once at armed startup to prove
// each registry package descends from a pinned original. Read-only.
const GQL_PACKAGE_VERSIONS_QUERY = `query ApexPackageVersions($address: SuiAddress!, $after: String) {
  packageVersions(address: $address, first: 50, after: $after) {
    nodes {
      address
      version
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}`;
/** Upper bound on lineage pages (50 versions each) one `packageLineage` call reads. */
const MAX_PACKAGE_VERSION_PAGES = 8;

/**
 * Normalize `packageVersions` nodes to `{ original, latest, versions: [{ address, version }] }` (sorted by version).
 * Fails closed on an empty lineage, a malformed node, duplicate versions, or a lineage that does not contain `pkg`.
 */
export function normalizePackageLineage(pkg, nodes) {
  const want = normalizeSuiAddress(String(pkg));
  if (!Array.isArray(nodes) || nodes.length === 0) throw error('Empty package lineage');
  const versions = nodes.map((node) => ({
    address: normalizeSuiAddress(String(node?.address ?? '')),
    version: Number(parseExactUint(node?.version, 'package version', 1n)),
  })).sort((a, b) => a.version - b.version);
  for (let i = 1; i < versions.length; i += 1) {
    if (versions[i].version === versions[i - 1].version) throw error('Duplicate package version');
  }
  if (!versions.some((v) => v.address === want)) throw error('Package lineage does not contain the package');
  return Object.freeze({ original: versions[0].address, latest: versions.at(-1).address, versions: Object.freeze(versions) });
}

/**
 * W69 R3: one GraphQL query is served at one checkpoint ("the checkpoint being viewed"): `checkpoint` with no argument
 * is that checkpoint and every un-versioned key is read at it, so the page carries proof of a shared snapshot.
 */
export const GQL_MULTI_GET_OBJECTS_QUERY = `query ApexMultiGetObjects($keys: [ObjectKey!]!) {
  checkpoint {
    sequenceNumber
  }
  multiGetObjects(keys: $keys) {
    address
    version
    digest
    owner {
      __typename
      ... on Shared {
        initialSharedVersion
      }
      ... on AddressOwner {
        address {
          address
        }
      }
      ... on ObjectOwner {
        address {
          address
        }
      }
    }
    asMoveObject {
      contents {
        type {
          repr
        }
        json
      }
    }
  }
}`;

/** Build the `transaction: JSON!` argument for GraphQL `simulateTransaction` from base64 BCS TransactionData. */
export function graphqlSimulationTransactionArg(txBytesB64) {
  if (typeof txBytesB64 !== 'string' || !/^[A-Za-z0-9+/]+={0,2}$/.test(txBytesB64)) {
    throw error('Invalid Sui transaction bytes');
  }
  return { bcs: { value: txBytesB64 } };
}

/**
 * Normalize GraphQL `chainIdentifier` to its 8-hex-char chain id (e.g. `35834a8a`).
 * Live Sui Mainnet GraphQL returns the 32-byte Base58 genesis checkpoint digest; mock/JSON-RPC responses return the
 * 8-hex prefix directly. When expecting mainnet (`35834a8a`), a Base58 digest MUST match the full 32-byte mainnet
 * genesis digest (a spoofed digest that merely shares the 4-byte prefix is rejected).
 */
export function normalizeGraphqlChainIdentifier(raw, expectedChainId = MAINNET_CHAIN_IDENTIFIER, origin = 'Sui GraphQL') {
  if (typeof raw !== 'string') throw error(`Unexpected Sui chain at ${origin}`);
  const value = raw.trim();
  if (/^[a-f0-9]{8}$/.test(value)) {
    if (value !== expectedChainId) throw error(`Unexpected Sui chain at ${origin}`);
    return value;
  }
  if (TX_DIGEST_RE.test(value)) {
    let bytes;
    try {
      bytes = fromBase58(value);
    } catch {
      throw error(`Unexpected Sui chain at ${origin}`);
    }
    if (bytes.length !== 32) throw error(`Unexpected Sui chain at ${origin}`);
    const hex = bytes.toString('hex');
    const prefix = bytes.subarray(0, 4).toString('hex');
    if (expectedChainId === MAINNET_CHAIN_IDENTIFIER) {
      if (hex !== MAINNET_GENESIS_DIGEST_HEX) throw error(`Unexpected Sui chain at ${origin}`);
      return prefix;
    }
    if (prefix !== expectedChainId) throw error(`Unexpected Sui chain at ${origin}`);
    return prefix;
  }
  throw error(`Unexpected Sui chain at ${origin}`);
}

/**
 * Wrap dev-inspect `TransactionKind` bytes into `TransactionData` (1 real gas coin ref when supplied, or empty gas
 * payment for gas-selected scan simulation). Passing 1 real gas coin makes `doGasSelection: true` a no-op on mainnet
 * so the node does not smash multiple operator coins and fabricate phantom `storageRebate`.
 */
export function wrapKindForGraphqlSimulation(
  kindBytesB64,
  sender,
  gasPrice,
  budget = DEFAULT_SIMULATION_GAS_BUDGET_MIST,
  { gasPayment = null } = {},
) {
  const payment = Array.isArray(gasPayment)
    ? gasPayment.slice(0, 1)
    : (gasPayment && typeof gasPayment === 'object' ? [gasPayment] : []);
  const bytes = encodeTransactionData({
    kindBytes: fromBase64Strict(kindBytesB64, 'transaction kind bytes'),
    sender: normalizeSuiAddress(sender),
    gasData: { payment, owner: normalizeSuiAddress(sender), price: parseExactUint(gasPrice, 'gas price', 1n), budget },
    expiration: null,
  });
  return bytes.toString('base64');
}

/**
 * When GraphQL simulates with `payment: []`, server-side gas selection can smash 20+ gas coins and credit phantom
 * `storageRebate` (turning net gas negative). Clamp `storageRebate <= storageCost` so empty-payment scans can never
 * report negative net gas or erase real computation cost.
 */
function clampEmptyPaymentGasUsed(sim) {
  const gas = sim?.effects?.gasUsed;
  if (!gas || typeof gas !== 'object') return sim;
  try {
    const storageCost = parseExactUint(gas.storageCost ?? '0', 'storage cost', 0n);
    const storageRebate = parseExactUint(gas.storageRebate ?? '0', 'storage rebate', 0n);
    if (storageRebate <= storageCost) return sim;
    return {
      ...sim,
      effects: {
        ...sim.effects,
        gasUsed: {
          ...gas,
          storageRebate: storageCost.toString(),
        },
      },
    };
  } catch {
    return sim;
  }
}

function coinBalanceFromContents(contents, coinObjectId, coinType) {
  const repr = contents?.type?.repr;
  if (typeof repr !== 'string' || !sameTypeTag(repr, `0x2::coin::Coin<${coinType}>`)) throw error('Unexpected Sui coin type');
  if (typeof contents.bcs === 'string') {
    const raw = Buffer.from(contents.bcs, 'base64');
    // Coin<T> = { id: UID (32 bytes), balance: Balance<T> { value: u64 } }
    if (raw.length !== 40 || `0x${raw.subarray(0, 32).toString('hex')}` !== normalizeSuiAddress(coinObjectId)) {
      throw error('Invalid Sui coin contents');
    }
    return raw.readBigUInt64LE(32).toString();
  }
  return parseExactUint(contents?.json?.balance, 'coin balance', 0n).toString();
}

/**
 * Normalize a GraphQL `objects` / legacy `coins` connection (or a JSON-RPC `suix_getCoins` page) into the JSON-RPC page
 * shape `{ data: [{ coinObjectId, version, digest, balance }], nextCursor, hasNextPage }`. Fails closed on any malformed
 * ref, a non-`Coin<coinType>` object, or a coin whose BCS contents do not match its id.
 */
export function normalizeCoinsPage(page, { coinType = SUI_COIN_TYPE } = {}) {
  if (!page || typeof page !== 'object') throw error('Invalid Sui coins payload');
  const rows = Array.isArray(page.nodes) ? page.nodes : Array.isArray(page.data) ? page.data : null;
  if (!rows) throw error('Invalid Sui coins payload');
  const data = rows.map((row) => {
    const coinObjectId = row?.coinObjectId ?? row?.address;
    if (typeof coinObjectId !== 'string' || !/^0x[0-9a-fA-F]{1,64}$/.test(coinObjectId)) throw error('Invalid Sui coin id');
    const version = parseExactUint(row.version, 'coin version', 1n).toString();
    const digest = typeof row.digest === 'string' && row.digest.length > 0 ? row.digest : null;
    if (!digest) throw error('Invalid Sui coin digest');
    if (typeof row.coinType === 'string' && !sameTypeTag(row.coinType, coinType)) throw error('Unexpected Sui coin type');
    const rawBalance = row.balance ?? row.coinBalance;
    const balance = rawBalance !== undefined && rawBalance !== null
      ? parseExactUint(rawBalance, 'coin balance', 0n).toString()
      : coinBalanceFromContents(row.contents, coinObjectId, coinType);
    return { coinObjectId: normalizeSuiAddress(coinObjectId), version, digest, balance };
  });
  const hasNextPage = page.pageInfo ? page.pageInfo.hasNextPage === true : page.hasNextPage === true;
  const nextCursor = page.pageInfo ? (page.pageInfo.endCursor ?? null) : (page.nextCursor ?? null);
  return { data, nextCursor: hasNextPage ? nextCursor : null, hasNextPage };
}

function gasSummaryStrings(summary) {
  if (!summary || typeof summary !== 'object') return null;
  return {
    computationCost: parseExactUint(summary.computationCost ?? 0, 'computation cost', 0n).toString(),
    storageCost: parseExactUint(summary.storageCost ?? 0, 'storage cost', 0n).toString(),
    storageRebate: parseExactUint(summary.storageRebate ?? 0, 'storage rebate', 0n).toString(),
    nonRefundableStorageFee: parseExactUint(summary.nonRefundableStorageFee ?? 0, 'non-refundable storage fee', 0n).toString(),
  };
}

function objectRefOrNull(objectId, version, digest) {
  if (typeof objectId !== 'string' || !/^0x[0-9a-fA-F]{1,64}$/.test(objectId)) return null;
  if (typeof digest !== 'string' || !TX_DIGEST_RE.test(digest)) return null;
  return { objectId: normalizeSuiAddress(objectId), version: parseExactUint(version, 'object version', 1n).toString(), digest };
}

/**
 * Normalize GraphQL `TransactionEffects` (execution, exact simulation or digest lookup) into the shape the signer seam
 * and `SuiGasCoinPoolN16.releasePtb` consume: `{ digest, status, error, gasUsed, checkpoint, effects: { gasObject,
 * mutated } }`. Object versions come only from the effects (never `old + 1`).
 */
export function normalizeGraphqlEffects(raw) {
  if (!raw || typeof raw !== 'object') throw error('Invalid Sui transaction effects');
  const digest = typeof raw.digest === 'string' && TX_DIGEST_RE.test(raw.digest) ? raw.digest : null;
  if (!digest) throw error('Invalid Sui transaction digest in effects');
  const rawStatus = typeof raw.status === 'string' ? raw.status.toUpperCase() : null;
  if (rawStatus !== 'SUCCESS' && rawStatus !== 'FAILURE') throw error('Invalid Sui execution status');
  const gas = raw.gasEffects?.gasObject;
  const gasObject = gas ? objectRefOrNull(gas.address, gas.version, gas.digest) : null;
  const mutated = [];
  for (const node of Array.isArray(raw.objectChanges?.nodes) ? raw.objectChanges.nodes : []) {
    if (!node?.outputState || node.idDeleted === true) continue;
    const ref = objectRefOrNull(node.address, node.outputState.version, node.outputState.digest);
    if (ref) mutated.push({ reference: ref });
  }
  return Object.freeze({
    digest,
    status: rawStatus === 'SUCCESS' ? 'success' : 'failure',
    error: raw.executionError ? redactUrl(String(raw.executionError.message ?? 'EXECUTION_ERROR')).slice(0, 240) : null,
    gasUsed: gasSummaryStrings(raw.gasEffects?.gasSummary),
    checkpoint: raw.checkpoint?.sequenceNumber !== undefined && raw.checkpoint?.sequenceNumber !== null
      ? parseExactUint(raw.checkpoint.sequenceNumber, 'checkpoint sequence', 0n).toString()
      : null,
    objectChangesTruncated: raw.objectChanges?.pageInfo?.hasNextPage === true,
    effects: Object.freeze({ gasObject: gasObject ? { reference: gasObject } : null, mutated }),
  });
}

/** Normalize JSON-RPC (`sui_executeTransactionBlock` / `sui_getTransactionBlock` / dry run) effects into the same shape. */
export function normalizeJsonRpcEffects(raw, digestHint = null) {
  const effects = raw?.effects ?? raw;
  if (!effects || typeof effects !== 'object') throw error('Invalid Sui transaction effects');
  // Every digest the reply names, and the caller's hint, must be the same valid digest: a reply that contradicts
  // itself, or answers for another transaction, is refused.
  const named = [raw?.digest, effects.transactionDigest, digestHint].filter((d) => d !== undefined && d !== null);
  const digest = named[0];
  if (!named.length || named.some((d) => typeof d !== 'string' || !TX_DIGEST_RE.test(d))) throw error('Invalid Sui transaction digest in effects');
  if (named.some((d) => d !== digest)) throw error('Contradictory Sui transaction digest in effects');
  const statusRaw = typeof effects.status?.status === 'string' ? effects.status.status.toLowerCase() : null;
  if (statusRaw !== 'success' && statusRaw !== 'failure') throw error('Invalid Sui execution status');
  const ref = (row) => objectRefOrNull(row?.reference?.objectId, row?.reference?.version, row?.reference?.digest);
  const gasObject = ref(effects.gasObject);
  const mutated = [...(effects.mutated ?? []), ...(effects.created ?? []), ...(effects.unwrapped ?? [])]
    .map(ref).filter(Boolean).map((reference) => ({ reference }));
  return Object.freeze({
    digest,
    status: statusRaw,
    error: statusRaw === 'failure' ? redactUrl(String(effects.status?.error ?? 'EXECUTION_ERROR')).slice(0, 240) : null,
    gasUsed: gasSummaryStrings(effects.gasUsed),
    checkpoint: raw?.checkpoint !== undefined && raw?.checkpoint !== null ? parseExactUint(raw.checkpoint, 'checkpoint sequence', 0n).toString() : null,
    objectChangesTruncated: false,
    effects: Object.freeze({ gasObject: gasObject ? { reference: gasObject } : null, mutated }),
  });
}

/**
 * Normalize a GraphQL `multiGetObjects` row: `{ objectId, version, digest, owner: { kind, initialSharedVersion?,
 * address?, parentOwner? }, type, json }` (null when the object does not exist / was pruned). An object-owned row
 * (`ObjectOwner { address { address } }`) carries its parent as `owner.parentOwner`, the same field as on JSON-RPC.
 */
export function normalizeGraphqlObject(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw !== 'object') throw error('Invalid Sui object payload');
  const objectId = normalizeSuiAddress(String(raw.address ?? ''));
  const version = parseExactUint(raw.version, 'object version', 1n).toString();
  const digest = typeof raw.digest === 'string' && TX_DIGEST_RE.test(raw.digest) ? raw.digest : null;
  if (!digest) throw error('Invalid Sui object digest');
  const ownerKind = typeof raw.owner?.__typename === 'string' ? raw.owner.__typename : 'Unknown';
  const owner = { kind: ownerKind };
  if (ownerKind === 'Shared') owner.initialSharedVersion = parseExactUint(raw.owner.initialSharedVersion, 'initial shared version', 1n).toString();
  if (ownerKind === 'AddressOwner') owner.address = normalizeSuiAddress(String(raw.owner.address?.address ?? ''));
  if (ownerKind === 'ObjectOwner' && raw.owner.address?.address !== undefined && raw.owner.address?.address !== null) {
    owner.parentOwner = normalizeSuiAddress(String(raw.owner.address.address));
  }
  const contents = raw.asMoveObject?.contents ?? null;
  return Object.freeze({
    objectId,
    version,
    digest,
    owner: Object.freeze(owner),
    type: typeof contents?.type?.repr === 'string' ? contents.type.repr : null,
    json: contents?.json ?? null,
  });
}

function normalizeJsonRpcObject(row) {
  const data = row?.data;
  if (!data) return null;
  const owner = data.owner;
  let normalizedOwner = { kind: 'Unknown' };
  if (owner && typeof owner === 'object' && owner.Shared) {
    normalizedOwner = { kind: 'Shared', initialSharedVersion: parseExactUint(owner.Shared.initial_shared_version, 'initial shared version', 1n).toString() };
  } else if (owner && typeof owner === 'object' && typeof owner.AddressOwner === 'string') {
    normalizedOwner = { kind: 'AddressOwner', address: normalizeSuiAddress(owner.AddressOwner) };
  } else if (owner && typeof owner === 'object' && typeof owner.ObjectOwner === 'string') {
    normalizedOwner = { kind: 'ObjectOwner', parentOwner: normalizeSuiAddress(owner.ObjectOwner) };
  } else if (owner === 'Immutable') {
    normalizedOwner = { kind: 'Immutable' };
  }
  if (typeof data.digest !== 'string' || !TX_DIGEST_RE.test(data.digest)) throw error('Invalid Sui object digest');
  return Object.freeze({
    objectId: normalizeSuiAddress(String(data.objectId ?? '')),
    version: parseExactUint(data.version, 'object version', 1n).toString(),
    digest: data.digest,
    owner: Object.freeze(normalizedOwner),
    type: typeof data.type === 'string' ? data.type : null,
    json: data.content?.fields ?? null,
  });
}

function validateObjectIds(ids) {
  if (!Array.isArray(ids) || ids.length === 0 || ids.length > MAX_OBJECTS_PER_QUERY) throw error('Invalid Sui object id list');
  return ids.map((id) => normalizeSuiAddress(String(id)));
}

function sameCanonicalJson(a, b) {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) return a.length === b.length && a.every((v, i) => sameCanonicalJson(v, b[i]));
  const [keysA, keysB] = [Object.keys(a).sort(), Object.keys(b).sort()];
  return keysA.length === keysB.length && keysA.every((k, i) => k === keysB[i] && sameCanonicalJson(a[k], b[k]));
}

/**
 * JSON-RPC renders a Move struct as `{ type, fields }`, a UID as `{ id }` and small integers as numbers; GraphQL Move
 * JSON renders structs and UIDs bare. Both sides go through this before a GraphQL row is compared with a JSON-RPC row.
 */
function canonicalMoveJson(value) {
  if (typeof value === 'number' || typeof value === 'bigint') return String(value);
  if (value === null || typeof value !== 'object') return value;
  if (Array.isArray(value)) return value.map(canonicalMoveJson);
  const keys = Object.keys(value);
  if (keys.length === 2 && typeof value.type === 'string' && value.fields && typeof value.fields === 'object' && !Array.isArray(value.fields)) {
    return canonicalMoveJson(value.fields);
  }
  const out = Object.fromEntries(keys.map((k) => [k, canonicalMoveJson(value[k])]));
  return keys.length === 1 && keys[0] === 'id' && typeof out.id === 'string' ? out.id : out;
}

/** Two providers' rows of one object agree on every normalized field (the whole owner, the type and the Move JSON). */
function sameNormalizedObjectRow(a, b, { crossTransport = false } = {}) {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (a.objectId !== b.objectId || a.version !== b.version || a.digest !== b.digest) return false;
  if (!sameCanonicalJson(a.owner ?? null, b.owner ?? null)) return false;
  if (a.type === null || b.type === null ? a.type !== b.type : !sameTypeTag(a.type, b.type)) return false;
  return crossTransport ? sameCanonicalJson(canonicalMoveJson(a.json), canonicalMoveJson(b.json)) : sameCanonicalJson(a.json, b.json);
}

function validateTxDigest(digest) {
  if (typeof digest !== 'string' || !TX_DIGEST_RE.test(digest)) throw error('Invalid Sui transaction digest');
  return digest;
}

function normalizeCheckpointNode(node) {
  if (!node || typeof node !== 'object') throw error('Invalid Sui GraphQL checkpoint payload');
  const seq = parseExactUint(node.sequenceNumber, 'checkpoint sequence', 0n).toString();
  const timestampMs = parseSuiTimestampMs(node.timestampMs ?? node.timestamp);
  const epoch = parseOptionalEpoch(node.epoch?.epochId ?? node.epoch);
  const refGasRaw = node.epoch?.referenceGasPrice ?? node.referenceGasPrice;
  const referenceGasPrice = refGasRaw !== undefined && refGasRaw !== null
    ? parseExactUint(refGasRaw, 'reference gas price', 1n).toString()
    : null;
  const digest = typeof node.digest === 'string' && node.digest.length > 0 ? node.digest : null;
  return Object.freeze({
    sequenceNumber: seq,
    timestampMs: String(timestampMs),
    timestampNum: timestampMs,
    epoch,
    referenceGasPrice,
    digest,
  });
}

function normalizeBalanceNode(balanceNode, fallbackCoinType = SUI_COIN_TYPE) {
  if (!balanceNode || typeof balanceNode !== 'object') {
    return { totalBalance: '0', coinType: fallbackCoinType };
  }
  const totalBalance = parseExactUint(balanceNode.totalBalance ?? '0', 'operator balance', 0n).toString();
  const coinType = typeof balanceNode.coinType === 'string'
    ? balanceNode.coinType
    : typeof balanceNode.coinType?.repr === 'string'
      ? balanceNode.coinType.repr
      : fallbackCoinType;
  return { totalBalance, coinType };
}

/**
 * Normalize the exact dry run's `effects.balanceChanges` connection into `[{ owner, coinType, amount }]` (canonical
 * 0x address, Move type string, signed decimal string): the rows the live signer cross-checks (treasury gain reaches
 * the floor, the operator loses nothing but gas). Fails closed: a missing or truncated connection, or any malformed
 * row, throws, so a transport that cannot prove where the money went can never satisfy a live prepare.
 */
export function normalizeGraphqlBalanceChanges(raw) {
  if (!raw || typeof raw !== 'object' || !Array.isArray(raw.nodes) || raw.pageInfo?.hasNextPage !== false ||
      raw.nodes.length > MAX_BALANCE_CHANGES) {
    throw error('Sui simulation balance changes missing or truncated');
  }
  return Object.freeze(raw.nodes.map((node) => balanceChangeRow(node?.owner?.address, node?.coinType?.repr, node?.amount)));
}

function balanceChangeRow(owner, coinType, rawAmount) {
  const amount = typeof rawAmount === 'number' && Number.isSafeInteger(rawAmount) ? String(rawAmount) : rawAmount;
  if (typeof amount !== 'string' || !/^-?[0-9]{1,40}$/.test(amount) || typeof coinType !== 'string' ||
      !sameTypeTag(coinType, coinType) || typeof owner !== 'string' || !/^0x[0-9a-fA-F]{1,64}$/.test(owner)) {
    throw error('Invalid Sui simulation balance change');
  }
  return Object.freeze({ owner: normalizeSuiAddress(owner), coinType, amount });
}

/**
 * The same rows from a JSON-RPC dry run's `balanceChanges` array (`[{ owner: { AddressOwner }, coinType, amount }]`).
 * JSON-RPC returns the whole list in one reply, so a present array is complete; a missing field, more rows than
 * `MAX_BALANCE_CHANGES`, an owner that is not an address or object id (`Shared`, `Immutable`) or a malformed row
 * throws, as on GraphQL.
 */
export function normalizeJsonRpcBalanceChanges(raw) {
  if (!Array.isArray(raw) || raw.length > MAX_BALANCE_CHANGES) throw error('Sui simulation balance changes missing or truncated');
  return Object.freeze(raw.map((row) => {
    const owner = row?.owner;
    const address = owner?.AddressOwner ?? owner?.ObjectOwner ?? owner?.ConsensusAddressOwner?.owner;
    return balanceChangeRow(address, row?.coinType, row?.amount);
  }));
}

/**
 * Normalizes Sui GraphQL `simulateTransaction` (or `dryRunTransactionBlock`) output into the
 * exact canonical shape consumed by `sui_keeper.mjs` (`effects.status.status`, `effects.gasUsed`,
 * and `results[i].returnValues = [[byteArray, typeRepr]]`).
 */
export function normalizeGraphqlSimulation(sim) {
  if (!sim || typeof sim !== 'object') throw error('Invalid Sui GraphQL simulation payload');
  const rawEffects = sim.effects ?? {};
  const execErr = rawEffects.executionError;
  if (execErr) {
    const msg = typeof execErr === 'string' ? execErr : (execErr.message ?? 'EXECUTION_ERROR');
    return {
      error: redactUrl(String(msg)),
      effects: { status: { status: 'failure' }, gasUsed: null },
      results: [],
    };
  }
  const rawStatus = typeof rawEffects.status === 'string'
    ? rawEffects.status.toLowerCase()
    : typeof rawEffects.status?.status === 'string'
      ? rawEffects.status.status.toLowerCase()
      : 'failure';
  const normalizedStatus = rawStatus === 'success' ? 'success' : 'failure';
  const gasSummary = rawEffects.gasEffects?.gasSummary ?? rawEffects.gasUsed ?? null;
  const gasUsed = gasSummary && typeof gasSummary === 'object'
    ? {
      computationCost: String(gasSummary.computationCost ?? '0'),
      storageCost: String(gasSummary.storageCost ?? '0'),
      storageRebate: String(gasSummary.storageRebate ?? '0'),
    }
    : null;

  const rawOutputs = Array.isArray(sim.outputs) ? sim.outputs : Array.isArray(sim.results) ? sim.results : [];
  const results = rawOutputs.map((out) => {
    if (!out || typeof out !== 'object') return { returnValues: [] };
    const rvs = Array.isArray(out.returnValues) ? out.returnValues : [];
    return {
      returnValues: rvs.map((rv) => {
        if (Array.isArray(rv)) return rv;
        // CommandOutput { argument value { type { repr } bcs } } (legacy fixtures: { type, value: { bcs } })
        const typeRepr = typeof rv?.value?.type?.repr === 'string'
          ? rv.value.type.repr
          : typeof rv?.type === 'string' ? rv.type : String(rv?.type?.repr ?? '');
        const bcs = rv?.value?.bcs ?? rv?.bcs;
        let bytes = [];
        if (Array.isArray(bcs)) {
          bytes = bcs;
        } else if (typeof bcs === 'string') {
          bytes = Array.from(Buffer.from(bcs, 'base64'));
        }
        return [bytes, typeRepr];
      }),
    };
  });

  return {
    effects: {
      status: { status: normalizedStatus },
      gasUsed,
    },
    results,
  };
}

export function makeSuiGraphqlClient(url, {
  fetch: fetchImpl = globalThis.fetch,
  chainIdentifier = MAINNET_CHAIN_IDENTIFIER,
  timeoutMs = 4000,
  allowLoopbackHttp = true,
  simulationGasBudgetMist = DEFAULT_SIMULATION_GAS_BUDGET_MIST,
  executeTimeoutMs = 15_000,
} = {}) {
  const { url: endpoint } = parseEndpoint(url, { allowLoopbackHttp });
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier) || !Number.isInteger(timeoutMs) ||
      timeoutMs < 1 || timeoutMs > 60_000 || typeof fetchImpl !== 'function' ||
      !Number.isInteger(executeTimeoutMs) || executeTimeoutMs < 1 || executeTimeoutMs > 120_000) {
    throw error('Invalid Sui GraphQL options');
  }
  const simulationBudget = parseExactUint(simulationGasBudgetMist, 'simulation gas budget', 1n, 50_000_000_000n);
  const origin = endpoint.origin;
  const providerKey = rpcProviderKey(endpoint.href) ?? origin.toLowerCase();
  const headers = { 'content-type': 'application/json', accept: 'application/json' };
  let requests = 0;
  let errors = 0;
  let verified;

  async function gql(query, variables = undefined, label = 'query', requestTimeoutMs = timeoutMs) {
    requests += 1;
    let replied = false;
    try {
      const payload = variables ? { query, variables } : { query };
      const response = await fetchImpl(endpoint.href, {
        method: 'POST',
        headers,
        redirect: 'error',
        signal: AbortSignal.timeout(requestTimeoutMs),
        body: JSON.stringify(payload),
      });
      if (!response?.ok) throw error('HTTP failure');
      const reply = await response.json();
      replied = true;
      if (!reply || typeof reply !== 'object' || Array.isArray(reply)) throw error('Invalid GraphQL reply');
      if (Array.isArray(reply.errors) && reply.errors.length > 0) throw error('GraphQL error');
      if (!reply.data || typeof reply.data !== 'object') throw error('Missing GraphQL data');
      return reply.data;
    } catch {
      errors += 1;
      throw (replied ? error : transportError)(`Sui GraphQL ${label} failed at ${origin}`);
    }
  }

  function verify() {
    verified ??= gql(GQL_CHAIN_ID_QUERY, undefined, 'chainIdentifier').then((data) => {
      return normalizeGraphqlChainIdentifier(data.chainIdentifier, chainIdentifier, origin);
    }).catch((err) => {
      verified = undefined;
      throw err;
    });
    return verified;
  }

  async function getLatestCheckpointHeader() {
    await verify();
    const data = await gql(GQL_CHECKPOINT_HEADER_QUERY, undefined, 'checkpoint');
    return normalizeCheckpointNode(data.checkpoint);
  }

  async function fetchTickSnapshot({ owner = null, coinType = SUI_COIN_TYPE } = {}) {
    await verify();
    if (owner) {
      const data = await gql(
        GQL_TICK_SNAPSHOT_WITH_BALANCE_QUERY,
        { owner, coinType },
        'tickSnapshot',
      );
      return {
        checkpoint: normalizeCheckpointNode(data.checkpoint),
        balance: normalizeBalanceNode(data.address?.balance, coinType),
      };
    }
    const data = await gql(GQL_CHECKPOINT_HEADER_QUERY, undefined, 'tickSnapshot');
    return {
      checkpoint: normalizeCheckpointNode(data.checkpoint),
      balance: null,
    };
  }

  async function simulateTransaction(_sender, txBytesB64, _gasPrice) {
    await verify();
    const data = await gql(GQL_SIMULATE_TX_QUERY, { transaction: graphqlSimulationTransactionArg(txBytesB64) }, 'simulateTransaction');
    return normalizeGraphqlSimulation(data.simulateTransaction);
  }

  /**
   * Dev-inspect semantics (TransactionKind bytes): wrapped into TransactionData for GraphQL.
   * When `gasPayment` supplies 1 real gas coin ref, `doGasSelection: true` is a no-op on mainnet (0 coins smashed).
   * When `gasPayment` is empty, phantom coin-smash `storageRebate` is clamped (`<= storageCost`), and in disarmed
   * paper mode (`allowUnfundedFallback: true`) an unfunded sender falls back to `checksEnabled: false, doGasSelection: false`.
   */
  async function simulateKind(sender, kindBytesB64, gasPrice, { gasPayment = null, allowUnfundedFallback = false } = {}) {
    const hasPayment = Array.isArray(gasPayment) ? gasPayment.length > 0 : Boolean(gasPayment && typeof gasPayment === 'object');
    const wrapped = wrapKindForGraphqlSimulation(kindBytesB64, sender, gasPrice, simulationBudget, { gasPayment });
    try {
      const sim = await simulateTransaction(sender, wrapped, gasPrice);
      return hasPayment ? sim : clampEmptyPaymentGasUsed(sim);
    } catch (err) {
      if (hasPayment || allowUnfundedFallback !== true) throw err;
      await verify();
      const data = await gql(
        GQL_SIMULATE_UNFUNDED_SCAN_QUERY,
        { transaction: graphqlSimulationTransactionArg(wrapped) },
        'simulateUnfundedScan',
      );
      return clampEmptyPaymentGasUsed(normalizeGraphqlSimulation(data.simulateTransaction));
    }
  }

  /**
   * Exact dry run of signed-to-be TransactionData bytes (no gas selection); returns `{ ...simulation, executed,
   * balanceChanges }`. A successful dry run without a complete balance-change list throws (fail closed).
   */
  async function simulateTransactionData(txBytesB64) {
    await verify();
    const data = await gql(GQL_SIMULATE_EXACT_QUERY, { transaction: graphqlSimulationTransactionArg(txBytesB64) }, 'simulateExact');
    const sim = data.simulateTransaction;
    const executed = normalizeGraphqlEffects(sim?.effects);
    const balanceChanges = executed.status === 'success' ? normalizeGraphqlBalanceChanges(sim.effects.balanceChanges) : null;
    return Object.freeze({ ...normalizeGraphqlSimulation(sim), executed, balanceChanges });
  }

  /** Submit signed TransactionData (single attempt). Throws on any transport/GraphQL error (caller reconciles). */
  async function executeTransaction(txBytesB64, signatures) {
    await verify();
    fromBase64Strict(txBytesB64, 'transaction bytes');
    if (!Array.isArray(signatures) || signatures.length === 0 || signatures.length > 2) throw error('Invalid signature list');
    signatures.forEach((sig) => fromBase64Strict(sig, 'signature'));
    const data = await gql(
      GQL_EXECUTE_TX_MUTATION,
      { transactionDataBcs: txBytesB64, signatures },
      'executeTransaction',
      executeTimeoutMs,
    );
    return normalizeGraphqlEffects(data.executeTransaction?.effects);
  }

  /** On-chain effects for a digest, or null when the chain has no record of it (never executed or pruned). */
  async function getTransactionEffects(digest) {
    await verify();
    const data = await gql(GQL_TX_EFFECTS_QUERY, { digest: validateTxDigest(digest) }, 'transactionEffects');
    if (!data.transactionEffects) return null;
    const executed = normalizeGraphqlEffects(data.transactionEffects);
    // A reply about another transaction is not the answer to this lookup (same rule as the JSON-RPC client).
    if (executed.digest !== digest) throw error('GraphQL transactionEffects reply names another transaction digest');
    return executed;
  }

  /**
   * `atCheckpoint` pins every key to that checkpoint (`ObjectKey.atCheckpoint`, live schema read 2026-12-07): the same
   * checkpoint answers the same version on every provider; one past the provider's head is a GraphQL error.
   */
  async function multiGetObjects(ids, { atCheckpoint = null } = {}) {
    await verify();
    const at = atCheckpoint === null ? null : Number(parseExactUint(atCheckpoint, 'checkpoint sequence', 0n, BigInt(Number.MAX_SAFE_INTEGER)));
    const keys = validateObjectIds(ids).map((address) => (at === null ? { address } : { address, atCheckpoint: at }));
    const data = await gql(GQL_MULTI_GET_OBJECTS_QUERY, { keys }, 'multiGetObjects');
    if (!Array.isArray(data.multiGetObjects) || data.multiGetObjects.length !== keys.length) throw error('Invalid multiGetObjects reply');
    const rows = data.multiGetObjects.map((raw) => normalizeGraphqlObject(raw));
    // W69 R3: every row of this page was read at this one checkpoint (non-enumerable: rows compare as before). A pinned
    // page was read at `atCheckpoint`; the root `checkpoint` is then only the provider's head.
    const seq = at !== null ? at : data.checkpoint?.sequenceNumber;
    if (seq !== undefined && seq !== null) {
      Object.defineProperty(rows, 'snapshotCheckpoint', { value: parseExactUint(seq, 'checkpoint sequence', 0n).toString() });
    }
    return rows;
  }

  async function packageLineage(pkg) {
    await verify();
    const address = normalizeSuiAddress(String(pkg));
    const nodes = [];
    let after = null;
    for (let page = 0; page < MAX_PACKAGE_VERSION_PAGES; page += 1) {
      const data = await gql(GQL_PACKAGE_VERSIONS_QUERY, { address, after }, 'packageVersions');
      const conn = data.packageVersions;
      if (!conn || !Array.isArray(conn.nodes)) throw error('Invalid packageVersions reply');
      nodes.push(...conn.nodes);
      if (!conn.pageInfo?.hasNextPage) return normalizePackageLineage(address, nodes);
      after = String(conn.pageInfo.endCursor ?? '');
      if (!after) throw error('Invalid packageVersions cursor');
    }
    throw error('Package lineage too long');
  }

  async function getReferenceGasPriceWithEpoch() {
    await verify();
    const data = await gql(GQL_REF_GAS_PRICE_QUERY, undefined, 'referenceGasPrice');
    return Object.freeze({
      referenceGasPrice: parseExactUint(data.epoch?.referenceGasPrice, 'reference gas price', 1n).toString(),
      epoch: parseOptionalEpoch(data.epoch?.epochId),
    });
  }

  async function dispatch(method, params) {
    const chain = await verify();
    switch (method) {
      case 'sui_getChainIdentifier':
        return chain;
      case 'sui_getLatestCheckpointSequenceNumber': {
        const head = await getLatestCheckpointHeader();
        return head.sequenceNumber;
      }
      case 'sui_getCheckpoint': {
        const seqNum = Number(parseExactUint(params[0], 'checkpoint sequence', 0n, BigInt(Number.MAX_SAFE_INTEGER)));
        const data = await gql(GQL_CHECKPOINT_BY_SEQ_QUERY, { seq: seqNum }, 'getCheckpoint');
        return normalizeCheckpointNode(data.checkpoint);
      }
      case 'sui_getReferenceGasPrice': {
        return (await getReferenceGasPriceWithEpoch()).referenceGasPrice;
      }
      case 'suix_getBalance': {
        const [owner, coinType = SUI_COIN_TYPE] = params;
        const data = await gql(GQL_BALANCE_QUERY, { owner, coinType }, 'balance');
        return normalizeBalanceNode(data.address?.balance, coinType);
      }
      case 'sui_devInspectTransactionBlock':
        return simulateKind(params[0], params[1], params[2]);
      case 'suix_getCoins': {
        const [owner, coinType = SUI_COIN_TYPE, cursor = null, limit = 50] = params;
        const first = Number(parseExactUint(limit ?? 50, 'coins page size', 1n, 50n));
        const data = await gql(
          GQL_COINS_QUERY,
          { owner, coinStructType: `0x2::coin::Coin<${coinType}>`, first, after: cursor ?? null },
          'coins',
        );
        if (!data.address) return { data: [], nextCursor: null, hasNextPage: false };
        return normalizeCoinsPage(data.address.objects ?? data.address.coins, { coinType });
      }
      default:
        throw error(`Sui GraphQL method ${method} unsupported at ${origin}`);
    }
  }

  return expose(verify, dispatch, {
    transportKind: 'graphql',
    origin,
    providerKey,
    getLatestCheckpointHeader,
    getReferenceGasPriceWithEpoch,
    fetchTickSnapshot,
    simulateTransaction,
    simulateKind,
    simulateTransactionData,
    executeTransaction,
    getTransactionEffects,
    multiGetObjects,
    packageLineage,
    stats: () => Object.freeze({ requests, errors, transportKind: 'graphql', origin }),
  });
}

// -----------------------------------------------------------------------------
// Private Fullnode JSON-RPC Client (Fallback for non-GraphQL Private Fullnodes)
// -----------------------------------------------------------------------------

export function makeSuiRpc(url, {
  fetch: fetchImpl = globalThis.fetch,
  chainIdentifier = MAINNET_CHAIN_IDENTIFIER,
  timeoutMs = 4000,
  allowLoopbackHttp = true,
  simulationGasBudgetMist = DEFAULT_SIMULATION_GAS_BUDGET_MIST,
  executeTimeoutMs = 15_000,
} = {}) {
  const { url: endpoint, verdict } = parseEndpoint(url, { allowLoopbackHttp });
  if (verdict.protocolKind === 'graphql') {
    return makeSuiGraphqlClient(url, {
      fetch: fetchImpl, chainIdentifier, timeoutMs, allowLoopbackHttp, simulationGasBudgetMist, executeTimeoutMs,
    });
  }
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier) || !Number.isInteger(timeoutMs) ||
      timeoutMs < 1 || timeoutMs > 60_000 || typeof fetchImpl !== 'function' ||
      !Number.isInteger(executeTimeoutMs) || executeTimeoutMs < 1 || executeTimeoutMs > 120_000) {
    throw error('Invalid Sui RPC options');
  }
  const origin = endpoint.origin;
  const providerKey = rpcProviderKey(endpoint.href) ?? origin.toLowerCase();
  const headers = { 'content-type': 'application/json' };
  let requestId = 0;
  let requests = 0;
  let errors = 0;
  let verified;

  async function sendRaw(method, params, requestTimeoutMs = timeoutMs) {
    const id = ++requestId;
    requests += 1;
    let replied = false;
    try {
      const response = await fetchImpl(endpoint.href, {
        method: 'POST', headers, redirect: 'error', signal: AbortSignal.timeout(requestTimeoutMs),
        body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      });
      if (!response.ok) throw error('HTTP failure');
      const reply = await response.json();
      replied = true;
      if (reply?.jsonrpc !== '2.0' || reply.id !== id) throw error('Invalid RPC reply');
      return reply;
    } catch {
      errors += 1;
      throw (replied ? error : transportError)('Sui RPC ' + method + ' failed at ' + origin);
    }
  }

  async function send(method, params, requestTimeoutMs = timeoutMs) {
    const reply = await sendRaw(method, params, requestTimeoutMs);
    if (Object.hasOwn(reply, 'error') || !Object.hasOwn(reply, 'result') || reply.result == null) {
      errors += 1;
      throw error('Sui RPC ' + method + ' failed at ' + origin);
    }
    return reply.result;
  }

  /**
   * Exact dry run of signed-to-be TransactionData bytes; returns `{ effects, results: [], executed, balanceChanges }`.
   * As on GraphQL, a successful dry run without a complete balance-change list throws (fail closed). JSON-RPC dry runs
   * carry no command return values, so `results` stays empty and a profit-checked PTB cannot be signed on this reply.
   */
  async function simulateTransactionData(txBytesB64) {
    await verify();
    fromBase64Strict(txBytesB64, 'transaction bytes');
    const result = await send('sui_dryRunTransactionBlock', [txBytesB64]);
    const executed = normalizeJsonRpcEffects(result);
    const balanceChanges = executed.status === 'success' ? normalizeJsonRpcBalanceChanges(result.balanceChanges) : null;
    return Object.freeze({
      effects: { status: { status: executed.status }, gasUsed: executed.gasUsed },
      results: [],
      ...(executed.error ? { error: executed.error } : {}),
      executed,
      balanceChanges,
    });
  }

  async function executeTransaction(txBytesB64, signatures) {
    await verify();
    fromBase64Strict(txBytesB64, 'transaction bytes');
    if (!Array.isArray(signatures) || signatures.length === 0 || signatures.length > 2) throw error('Invalid signature list');
    signatures.forEach((sig) => fromBase64Strict(sig, 'signature'));
    const result = await send(
      'sui_executeTransactionBlock',
      [txBytesB64, signatures, { showEffects: true }, 'WaitForEffectsCert'],
      executeTimeoutMs,
    );
    return normalizeJsonRpcEffects(result);
  }

  async function getTransactionEffects(digest) {
    await verify();
    const reply = await sendRaw('sui_getTransactionBlock', [validateTxDigest(digest), { showEffects: true }]);
    if (Object.hasOwn(reply, 'error')) {
      if (/could not find|not found|does not exist/i.test(String(reply.error?.message ?? ''))) return null;
      errors += 1;
      throw error('Sui RPC sui_getTransactionBlock failed at ' + origin);
    }
    return reply.result ? normalizeJsonRpcEffects(reply.result, digest) : null;
  }

  async function multiGetObjects(ids) {
    await verify();
    const rows = await send('sui_multiGetObjects', [validateObjectIds(ids), { showOwner: true, showType: true, showContent: true }]);
    if (!Array.isArray(rows) || rows.length !== ids.length) throw error('Invalid sui_multiGetObjects reply');
    // Each id is a separate latest-object read on the node: a JSON-RPC page carries NO shared-snapshot proof.
    return rows.map(normalizeJsonRpcObject);
  }

  /** W69 R3: the reference gas price with the epoch it belongs to, both read from ONE system-state reply. */
  async function getReferenceGasPriceWithEpoch() {
    await verify();
    const state = await send('suix_getLatestSuiSystemState', []);
    return Object.freeze({
      referenceGasPrice: parseExactUint(state?.referenceGasPrice, 'reference gas price', 1n).toString(),
      epoch: parseExactUint(state?.epoch, 'epoch', 0n).toString(),
    });
  }

  function verify() {
    verified ??= send('sui_getChainIdentifier', []).then((chain) => {
      if (chain !== chainIdentifier) {
        verified = undefined;
        throw error('Unexpected Sui chain at ' + origin);
      }
      return chain;
    }).catch((err) => {
      verified = undefined;
      throw err;
    });
    return verified;
  }

  return expose(verify, async (method, params) => {
    const chain = await verify();
    if (method === 'sui_getChainIdentifier') return chain;
    // The documented JSON-RPC method is `suix_getReferenceGasPrice` (`sui_getReferenceGasPrice` is not served).
    const result = await send(method === 'sui_getReferenceGasPrice' ? 'suix_getReferenceGasPrice' : method, params);
    // Same row validation as the GraphQL client: a malformed coin ref never reaches the gas-coin pool.
    return method === 'suix_getCoins' ? normalizeCoinsPage(result, { coinType: params[1] ?? SUI_COIN_TYPE }) : result;
  }, {
    transportKind: 'json-rpc',
    origin,
    providerKey,
    simulateTransactionData,
    executeTransaction,
    getTransactionEffects,
    multiGetObjects,
    getReferenceGasPriceWithEpoch,
    stats: () => Object.freeze({ requests, errors, transportKind: 'json-rpc', origin }),
  });
}

export function makeFailoverSuiRpc(urls, opts = {}) {
  if (!Array.isArray(urls) || !urls.length) throw error('Missing Sui RPC URLs');
  const endpoints = [...new Set(urls)].map((url) => makeSuiRpc(url, opts));
  let startup;
  let preferred;

  function ready() {
    startup ??= Promise.allSettled(endpoints.map((endpoint) => endpoint.verify())).then((results) => {
      const active = endpoints.filter((_, index) => results[index].status === 'fulfilled');
      if (!active.length) throw error('No Sui RPC endpoints passed startup chain verification');
      return active;
    });
    return startup;
  }

  return expose(async () => (await ready())[0].verify(), async (method, params) => {
    const active = await ready();
    const ordered = preferred ? [preferred, ...active.filter((rpc) => rpc !== preferred)] : active;
    for (const rpc of ordered) {
      try {
        const value = await rpc[method](...params);
        preferred = rpc;
        return value;
      } catch {
        // All endpoints are already chain-verified. Discard untrusted provider errors.
      }
    }
    throw error('Sui RPC ' + method + ' failed on all verified endpoints');
  });
}

// -----------------------------------------------------------------------------
// Zero-Dependency Sui GraphQL + gRPC-Ready Streaming Transport Adapter
// -----------------------------------------------------------------------------

/** Checkpoint timestamps have ms resolution but PC clocks drift: a pushed header up to this far ahead is accepted. */
export const PUSHED_MAX_AHEAD_MS = 3_000;

function normalizePushedHeader(header, nowMs, defaultSource = 'grpc_stream') {
  if (!header || typeof header !== 'object') throw error('Invalid pushed checkpoint header');
  const seq = parseExactUint(header.sequenceNumber ?? header.seq, 'checkpoint sequence', 0n);
  const timestampMs = parseSuiTimestampMs(header.timestampMs ?? header.timestamp);
  const epoch = parseOptionalEpoch(header.epoch?.epochId ?? header.epoch);
  const rawGas = header.referenceGasPrice ?? header.epoch?.referenceGasPrice;
  const referenceGasPrice = rawGas !== undefined && rawGas !== null
    ? parseExactUint(rawGas, 'reference gas price', 1n).toString()
    : null;
  const digest = typeof header.digest === 'string' && header.digest.length > 0 ? header.digest : null;
  return Object.freeze({
    seq,
    sequenceNumber: seq.toString(),
    timestampMs: String(timestampMs),
    timestampNum: timestampMs,
    epoch,
    referenceGasPrice,
    digest,
    receivedAtMs: parseSuiTimestampMs(nowMs),
    source: typeof header.source === 'string' ? header.source : defaultSource,
  });
}

/**
 * Production zero-dependency Sui GraphQL + gRPC-ready streaming transport with automatic
 * private JSON-RPC fullnode fallback, startup-only chain verification, epoch-aware cached
 * referenceGasPrice, single-RTT snapshot reads, and bounded-concurrency parallel simulation.
 */
export function createSuiStreamingTransport({
  urls = [DEFAULT_GRAPHQL_URL],
  graphqlUrls = [],
  grpcEndpoint = null,
  streamFactory = null,
  fetch: fetchImpl = globalThis.fetch,
  chainIdentifier = MAINNET_CHAIN_IDENTIFIER,
  timeoutMs = 4000,
  allowLoopbackHttp = true,
  fastPollMs = DEFAULT_FAST_POLL_MS,
  // W68 round 3: a pushed checkpoint older than this (or > PUSHED_MAX_AHEAD_MS in the future) is refused at ingestion.
  pushMaxAgeMs = 5_000,
  gasPriceTtlMs = DEFAULT_GAS_PRICE_TTL_MS,
  gasPriceRefreshLeadMs = DEFAULT_GAS_PRICE_REFRESH_LEAD_MS,
  simulationGasBudgetMist = DEFAULT_SIMULATION_GAS_BUDGET_MIST,
  executeTimeoutMs = 15_000,
  requireQuorum = false,
  quorumGraceMs = DEFAULT_QUORUM_GRACE_MS,
  now = Date.now,
} = {}) {
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier)) throw error('Invalid Sui chain identifier');
  if (!Number.isInteger(quorumGraceMs) || quorumGraceMs < 0 || quorumGraceMs > 1_000) throw error('Invalid Sui quorum grace');
  if (!Number.isInteger(fastPollMs) || fastPollMs < 50 || fastPollMs > 10_000) {
    throw error('Invalid Sui stream fast-poll interval');
  }
  const grpcValidated = grpcEndpoint
    ? parseEndpoint(grpcEndpoint, { allowLoopbackHttp, allowGrpc: true }).verdict
    : null;
  // No gRPC client ships in this folder: a configured endpoint streams only through an injected `streamFactory`.
  // Without one, checkpoints arrive by polling and every label below says so (never "grpc_stream").
  const grpcStream = Boolean(grpcValidated) && typeof streamFactory === 'function';

  const combinedUrls = [...new Set([...(Array.isArray(graphqlUrls) ? graphqlUrls : []), ...(Array.isArray(urls) ? urls : [])])];
  if (!combinedUrls.length) throw error('Missing Sui transport URLs');

  // Prefer GraphQL endpoints first; private JSON-RPC fullnodes act as automatic fallback
  const gqlEntries = [];
  const rpcEntries = [];
  for (const u of combinedUrls) {
    const client = makeSuiRpc(u, {
      fetch: fetchImpl, chainIdentifier, timeoutMs, allowLoopbackHttp, simulationGasBudgetMist, executeTimeoutMs,
    });
    if (client.transportKind === 'graphql') gqlEntries.push(client);
    else rpcEntries.push(client);
  }
  const endpoints = [...gqlEntries, ...rpcEntries];

  function groupByProvider(eps) {
    const byKey = new Map();
    for (const ep of eps) {
      const key = ep.providerKey ?? ep.origin;
      if (!byKey.has(key)) byKey.set(key, []);
      byKey.get(key).push(ep);
    }
    return [...byKey.entries()].map(([providerKey, list]) => ({ providerKey, endpoints: list }));
  }

  async function callBucket(bucket, invoker) {
    let lastErr = null;
    for (const ep of bucket.endpoints) {
      try { return { providerKey: bucket.providerKey, ep, value: await invoker(ep) }; } catch (err) {
        lastErr = err;
        // No reply at all (timeout, connection, HTTP): out of the active set until a background re-probe answers.
        if (err?.transport === true && startupDone && health.get(ep)?.up) markProbe(ep, false);
      }
    }
    throw lastErr ?? error('Sui provider bucket failed');
  }

  /**
   * One call per provider, in parallel. Resolves with every provider's outcome so far (`undefined` = still pending) once
   * all have settled or `final(outcomes)` holds, else `graceMs` after `enough(outcomes)` first held: a slow provider
   * costs a quorum at most the grace (nothing at all once the pending replies can no longer change the answer).
   */
  function settleUntil(tasks, enough, { graceMs = 0, final = enough } = {}) {
    return new Promise((resolve) => {
      const outcomes = tasks.map(() => undefined);
      let left = tasks.length;
      let timer = null;
      const finish = () => { clearTimeout(timer); resolve([...outcomes]); }; // a copy: a reply after the bound stays out
      const done = () => {
        if (left === 0 || final(outcomes)) finish();
        else if (timer === null && enough(outcomes)) timer = setTimeout(finish, graceMs);
      };
      if (!tasks.length) resolve(outcomes);
      tasks.forEach((task, i) => task.then(
        (value) => { outcomes[i] = { status: 'fulfilled', value }; left -= 1; done(); },
        (reason) => { outcomes[i] = { status: 'rejected', reason }; left -= 1; done(); },
      ));
    });
  }
  const twoAnswered = (outcomes) => outcomes.filter((o) => o?.status === 'fulfilled').length >= 2;

  /**
   * The quorum: >= 2 GraphQL providers when configured (compared among themselves, object reads pinned to the confirmed
   * checkpoint); else every provider (legacy JSON-RPC quorum: no checkpoint pin, rows compared across shapes).
   */
  function quorumBuckets(active) {
    const gql = groupByProvider(active.filter((ep) => ep.transportKind === 'graphql'));
    return gql.length >= 2 ? { buckets: gql, pinned: true } : { buckets: groupByProvider(active), pinned: false };
  }

  const configuredQuorum = requireQuorum === true || groupByProvider(gqlEntries).length >= 2;
  // >= 2 distinct providers of any transport: the gas price is asked of all of them, never taken from one alone.
  const gasQuorum = configuredQuorum || groupByProvider(endpoints).length >= 2;
  let tickPin = null; // { seq, pinned }: the checkpoint this tick's object reads are pinned to
  let pinTask = null;

  let startupPromise = null;
  let preferred = null;
  // GraphQL endpoint -> when its exact dry run last failed (or was last re-probed). Asked after the healthy ones.
  const dryRunDemoted = new Map();
  let latestPushed = null;
  let latestReadEpoch = null; // epoch of the last checkpoint READ from a verified endpoint (never from a pushed header)
  const pushRejected = { future: 0, stale: 0, invalid: 0 };
  const pushMaxAge = Math.floor(Number(pushMaxAgeMs));
  if (!Number.isSafeInteger(pushMaxAge) || pushMaxAge <= 0) throw error('pushMaxAgeMs must be a positive integer');
  let streamAbort = null;
  let streamTask = null;
  let streamActive = false;
  let failovers = 0;
  let streamCheckpointsReceived = 0;
  let streamErrors = 0;
  let chainVerified = false;
  const listeners = new Set();

  // Endpoint health: one that failed chain verification, or a quorum read without any reply (timeout), is re-probed in the
  // background (never awaited by a read) on the next call, then after 1 s, 2 s, ... capped at ENDPOINT_REPROBE_MAX_MS,
  // and rejoins the active set when it answers both its chain check and a head read.
  const health = new Map();
  let startupDone = false;
  let reprobeTask = null;
  let endpointRecoveries = 0;
  const activeEndpoints = () => endpoints.filter((ep) => health.get(ep)?.up === true);
  function markProbe(ep, ok) {
    const h = health.get(ep) ?? { up: false, failures: 0, nextProbeMs: 0 };
    if (ok && startupDone && !h.up) endpointRecoveries += 1;
    if (ok) Object.assign(h, { up: true, failures: 0 });
    else {
      h.up = false;
      h.failures += 1;
      h.nextProbeMs = parseSuiTimestampMs(now()) + (h.failures === 1 ? 0 : Math.min(ENDPOINT_REPROBE_BASE_MS * 2 ** (h.failures - 2), ENDPOINT_REPROBE_MAX_MS));
    }
    health.set(ep, h);
  }
  function reprobeDownEndpoints() {
    if (reprobeTask) return;
    const nowMs = parseSuiTimestampMs(now());
    const due = endpoints.filter((ep) => health.get(ep)?.up === false && health.get(ep).nextProbeMs <= nowMs);
    if (!due.length) return;
    reprobeTask = Promise.allSettled(due.map((ep) => ep.verify().then(() => probeFullRead(ep))))
      .then((results) => results.forEach((r, i) => markProbe(due[i], r.status === 'fulfilled')))
      .catch(() => {})
      .finally(() => { reprobeTask = null; });
  }

  function ready() {
    if (startupDone) {
      reprobeDownEndpoints();
      return Promise.resolve(activeEndpoints());
    }
    startupPromise ??= Promise.allSettled(endpoints.map((ep) => ep.verify())).then((results) => {
      results.forEach((r, i) => markProbe(endpoints[i], r.status === 'fulfilled'));
      const active = activeEndpoints();
      if (!active.length) {
        startupPromise = null;
        health.clear();
        throw error('No Sui endpoints passed startup chain verification');
      }
      startupDone = true;
      chainVerified = true;
      preferred ??= active[0];
      return active;
    });
    return startupPromise;
  }

  async function callWithFailover(fnName, invoker) {
    const active = await ready();
    // `preferred` leads only while it is in the active set (one marked down is left to the background re-probe).
    const ordered = preferred && active.includes(preferred) ? [preferred, ...active.filter((ep) => ep !== preferred)] : active;
    for (let i = 0; i < ordered.length; i += 1) {
      const ep = ordered[i];
      try {
        const result = await invoker(ep);
        if (preferred && preferred !== ep) failovers += 1;
        preferred = ep;
        return result;
      } catch {
        // Verified endpoint failed; fail over to next verified GraphQL or JSON-RPC endpoint
      }
    }
    throw error(`Sui transport ${fnName} failed on all verified endpoints`);
  }

  const gasPriceCache = new ReferenceGasPriceCache({
    ttlMs: gasPriceTtlMs,
    refreshLeadMs: gasPriceRefreshLeadMs,
    now,
    fetcher: (expectedEpoch = null) => (gasQuorum ? fetchQuorumGasPrice(expectedEpoch) : callWithFailover('sui_getReferenceGasPrice', async (ep) => {
      if (typeof ep.getReferenceGasPriceWithEpoch !== 'function') return ep.sui_getReferenceGasPrice();
      const reply = await ep.getReferenceGasPriceWithEpoch();
      // W69 R3: an endpoint still serving another epoch is skipped (failover), never cached under this one.
      if (expectedEpoch !== null && reply.epoch !== expectedEpoch) throw error('Sui reference gas price epoch mismatch');
      return reply;
    })),
  });

  /**
   * `{ epoch, referenceGasPrice }` agreed by >= 2 distinct providers, each pair read from ONE reply. Only a reply for the
   * requested epoch is a witness (a reply without an epoch never is); any two witnesses that differ refuse.
   */
  async function fetchQuorumGasPrice(expectedEpoch = null) {
    const { buckets } = quorumBuckets(await ready());
    if (buckets.length < 2) throw new SuiQuorumError('QUORUM_NEEDS_TWO_PROVIDERS', 'Sui gas price quorum requires >= 2 distinct providers');
    const read = async (ep) => {
      const r = await ep.getReferenceGasPriceWithEpoch();
      return { epoch: parseOptionalEpoch(r?.epoch), referenceGasPrice: parseExactUint(r?.referenceGasPrice, 'reference gas price', 1n).toString() };
    };
    const witnesses = (outcomes) => outcomes.filter((o) => o?.status === 'fulfilled' && o.value.value.epoch !== null &&
      (expectedEpoch === null || o.value.value.epoch === expectedEpoch)).map((o) => o.value.value);
    const pairs = witnesses(await settleUntil(buckets.map((b) => callBucket(b, read)), (o) => witnesses(o).length >= 2));
    if (pairs.some((p) => p.epoch !== pairs[0].epoch || p.referenceGasPrice !== pairs[0].referenceGasPrice)) {
      throw new SuiQuorumError('GAS_PRICE_QUORUM_MISMATCH', 'Sui providers disagreed on the reference gas price');
    }
    if (pairs.length < 2) throw new SuiQuorumError('GAS_PRICE_QUORUM_UNCONFIRMED', 'Fewer than 2 distinct Sui providers confirmed the reference gas price for the epoch');
    return Object.freeze({ ...pairs[0] });
  }

  /**
   * W68: a pushed checkpoint is a WAKE-UP only. It is validated (shape, not in the future, not older than pushMaxAgeMs)
   * BEFORE it touches any state; a refused header returns null and changes nothing but a counter. Round 4: there is no
   * sequence watermark (a bogus high header can never hold back a later one). An accepted header only becomes
   * `latestPushed` (telemetry / explicit offline benches) and wakes the listeners: it never seeds the gas price cache
   * and never becomes a tick's checkpoint.
   */
  function pushCheckpoint(rawHeader) {
    const nowMs = now();
    let header;
    try {
      header = normalizePushedHeader(rawHeader, nowMs, grpcStream ? 'grpc_stream' : 'graphql_stream');
    } catch {
      pushRejected.invalid += 1;
      return null;
    }
    const age = parseSuiTimestampMs(nowMs) - header.timestampNum;
    if (age < -PUSHED_MAX_AHEAD_MS) {
      pushRejected.future += 1;
      return null;
    }
    if (age > pushMaxAge) {
      pushRejected.stale += 1;
      return null;
    }
    latestPushed = header;
    streamCheckpointsReceived += 1;
    for (const listener of listeners) {
      try {
        listener(header);
      } catch {
        // Isolate subscriber errors from stream ingestion
      }
    }
    return header;
  }

  function getLatestPushedCheckpoint(maxAgeMs = 5_000) {
    if (!latestPushed) return null;
    const age = parseSuiTimestampMs(now()) - latestPushed.timestampNum;
    if (age < 0 || age > maxAgeMs) return null;
    return latestPushed;
  }

  function onCheckpoint(listener) {
    if (typeof listener !== 'function') throw error('onCheckpoint listener must be a function');
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  }

  async function readEndpointCheckpoint(ep) {
    if (typeof ep.getLatestCheckpointHeader === 'function') return ep.getLatestCheckpointHeader();
    const seq = parseExactUint(await ep.sui_getLatestCheckpointSequenceNumber(), 'checkpoint sequence', 0n);
    const cp = await ep.sui_getCheckpoint(seq.toString());
    if (parseExactUint(cp?.sequenceNumber, 'checkpoint sequence', 0n) !== seq) throw error('Sui checkpoint mismatch');
    const ts = parseSuiTimestampMs(cp.timestampMs);
    return Object.freeze({
      sequenceNumber: seq.toString(), timestampMs: String(ts), timestampNum: ts,
      epoch: parseOptionalEpoch(cp.epoch), referenceGasPrice: null, digest: typeof cp.digest === 'string' ? cp.digest : null,
    });
  }

  async function readEndpointSnapshot(ep, { owner = null, coinType = SUI_COIN_TYPE } = {}) {
    if (typeof ep.fetchTickSnapshot === 'function') {
      const snap = await ep.fetchTickSnapshot({ owner, coinType });
      return { checkpoint: snap.checkpoint, balance: snap.balance, source: 'graphql_poll', checkpointRtts: 1, balanceRtts: 0, bundledRtts: 1 };
    }
    const [checkpoint, balance] = await Promise.all([readEndpointCheckpoint(ep), owner ? ep.suix_getBalance(owner, coinType) : null]);
    return { checkpoint, balance, source: 'jsonrpc_poll', checkpointRtts: 2, balanceRtts: owner ? 1 : 0, bundledRtts: 2 };
  }

  async function readCheckpointOn(ep, seq) {
    const raw = await ep.sui_getCheckpoint(seq.toString());
    const cp = raw?.timestampNum !== undefined ? raw : normalizeCheckpointNode(raw);
    if (cp.sequenceNumber !== seq.toString()) throw error('Sui checkpoint mismatch');
    return cp;
  }

  /** Checkpoint `seq` from one provider (the endpoint that answered its head first, then the rest of its bucket). */
  async function readCheckpointAt(bucket, ep, seq) {
    const ordered = { providerKey: bucket.providerKey, endpoints: [ep, ...bucket.endpoints.filter((e) => e !== ep)] };
    return (await callBucket(ordered, (e) => readCheckpointOn(e, seq))).value;
  }

  /** A re-probe readmits an endpoint only after a full read: its head AND that checkpoint by number (same digest). */
  async function probeFullRead(ep) {
    const head = await readEndpointCheckpoint(ep);
    if (typeof ep.getLatestCheckpointHeader !== 'function') return head; // JSON-RPC: the head read is already by number
    const cp = await readCheckpointOn(ep, BigInt(head.sequenceNumber));
    if (!head.digest || cp.digest !== head.digest) throw error('Sui checkpoint mismatch');
    return head;
  }

  /**
   * Headers for checkpoint `seq`: witnesses at it answer from their head; only while those are < 2, the ones ahead read it
   * by number. Resolves once >= 2 headers are in or nothing left can make 2. When the reads in flight can no longer make 2
   * (one failed), or one is unanswered after `stallMs`, the providers without a known head (`others`: late or failed
   * head read, not marked down) are asked as well. Past `stallMs` only those fallback reads are awaited: a stalled read
   * never holds the step-down (its provider stays a candidate lower down until a timeout marks it down). A head reply that
   * lands while this runs (`late.onHead`) is a witness when it reports `seq` itself; headers are kept per provider, so a
   * provider counts once whichever of its replies lands first.
   */
  function confirmAt(seq, witnesses, others, stallMs, late) {
    return new Promise((resolve) => {
      const headers = new Map(witnesses.filter((a) => a.seq === seq).map((a) => [a.bucket, a.value.checkpoint]));
      let inflight = 0;
      let fallbackInflight = 0;
      let reads = 0;
      let fellBack = false;
      let stalled = false;
      let done = false;
      let stallTimer = null;
      let unsubscribe = () => {};
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(stallTimer);
        unsubscribe();
        resolve({ headers: [...headers.values()], waves: reads ? 1 + (fellBack ? 1 : 0) : 0 });
      };
      const check = () => {
        if (done) return;
        if (headers.size >= 2) return finish();
        if (headers.size + inflight < 2) fallBack();
        if (stalled ? !fallbackInflight : !inflight) finish();
      };
      const add = (bucket, cp) => { if (!done && !headers.has(bucket)) headers.set(bucket, cp); };
      function ask(bucket, ep, fallback) {
        inflight += 1;
        if (fallback) fallbackInflight += 1;
        reads += 1;
        readCheckpointAt(bucket, ep, seq)
          .then((cp) => add(bucket, cp), () => {}) // a transport failure marked it down in callBucket
          .finally(() => { inflight -= 1; if (fallback) fallbackInflight -= 1; check(); });
      }
      function fallBack() {
        if (fellBack || !others.length) return;
        fellBack = true;
        // A provider whose head has landed since is asked only when that head is ahead of `seq` (one at it is already a
        // witness; one below cannot serve it).
        for (const bucket of others) {
          const head = late.headOf(bucket);
          if (!headers.has(bucket) && (!head || head.seq > seq)) ask(bucket, bucket.endpoints[0], true);
        }
      }
      if (headers.size < 2) {
        unsubscribe = late.onHead((a) => { if (a.seq === seq && late.isUp(a.bucket)) { add(a.bucket, a.value.checkpoint); check(); } });
        for (const a of witnesses) if (a.seq > seq) ask(a.bucket, a.ep, false);
        if (inflight) stallTimer = setTimeout(() => { if (!done) { stalled = true; fallBack(); check(); } }, stallMs);
      }
      check();
    });
  }

  /**
   * Checkpoint quorum. Wave 1: every provider's head in parallel (the first configured one also bundles the operator
   * balance); replies are taken until all answered, or the pending ones can no longer change the result, or
   * `quorumGraceMs` past the second, so the result does not depend on reply order. The confirmed checkpoint is the highest one >= 2 of those providers reached and can confirm: those at it
   * answer from their head, those ahead read it by number (wave 2, only when heads differ). A witness that fails or stalls
   * on that read is replaced by a provider whose head missed the bound; if the checkpoint still lacks 2 headers, the next
   * lower head reported this tick (late replies included) is tried with every provider not marked down, until one has 2
   * headers or none is left that 2 providers could serve. Every header received must report the same digest, timestamp and
   * epoch (provider vs provider: a missing digest or epoch is a disagreement, in any order); the reference gas price is
   * kept only when >= 2 witnesses report it and all agree.
   */
  async function fetchQuorumSnapshot(active, { owner = null, coinType = SUI_COIN_TYPE } = {}) {
    const { buckets, pinned } = quorumBuckets(active);
    if (buckets.length < 2) throw new SuiQuorumError('QUORUM_NEEDS_TWO_PROVIDERS', 'Sui checkpoint quorum requires >= 2 distinct providers');
    const waveStart = performance.now();
    let headRttMs = null;
    const desc = (x, y) => (x > y ? -1 : x < y ? 1 : 0);
    // The target is the 2nd-highest head: one pending reply cannot raise it once the top two answered heads are equal.
    const headsFinal = (o) => {
      const seqs = o.filter((x) => x?.status === 'fulfilled').map((x) => x.value.seq).sort(desc);
      const pending = o.filter((x) => x === undefined).length;
      return seqs.length >= 2 && (pending === 0 || (pending === 1 && seqs[0] === seqs[1]));
    };
    const headTasks = buckets.map((bucket, idx) => callBucket(bucket, (ep) => readEndpointSnapshot(ep, idx === 0 ? { owner, coinType } : {}))
      .then((r) => ({ ...r, seq: parseExactUint(r.value.checkpoint.sequenceNumber, 'checkpoint sequence', 0n), bucket })));
    const settled = await settleUntil(
      headTasks,
      (o) => { const ok = twoAnswered(o); if (ok) headRttMs ??= performance.now() - waveStart; return ok; },
      { graceMs: quorumGraceMs, final: headsFinal },
    );
    const answered = settled.flatMap((s) => (s?.status === 'fulfilled' ? [s.value] : []));
    if (answered.length < 2) throw new SuiQuorumError('CHECKPOINT_QUORUM_UNCONFIRMED', 'Fewer than 2 distinct Sui providers answered checkpoint head');
    const primary = answered[0];
    const needBalance = Boolean(owner) && primary.value.balance === null;
    const balanceTask = needBalance ? callBucket(primary.bucket, (ep) => ep.suix_getBalance(owner, coinType)).then((r) => r.value) : Promise.resolve(primary.value.balance);
    balanceTask.catch(() => {}); // awaited below; never an unhandled rejection when the checkpoint refuses first
    // Heads past the bound never move the first target (chosen from the replies inside it), but once in they are
    // witnesses and step-down candidates like any other.
    const heads = new Map(answered.map((a) => [a.bucket, a]));
    const pending = new Set();
    const headListeners = new Set();
    headTasks.forEach((task, idx) => {
      if (settled[idx] !== undefined) return;
      const p = task.then((a) => { heads.set(a.bucket, a); for (const fn of headListeners) fn(a); }, () => {}).finally(() => pending.delete(p));
      pending.add(p);
    });
    // Every provider not marked down is a candidate at every step (a failed by-number read refuses only that checkpoint).
    const isUp = (bucket) => bucket.endpoints.some((ep) => health.get(ep)?.up === true);
    const canServe = (bucket, seq) => isUp(bucket) && (!heads.has(bucket) || heads.get(bucket).seq >= seq);
    const late = { isUp, headOf: (bucket) => heads.get(bucket), onHead: (fn) => { headListeners.add(fn); return () => headListeners.delete(fn); } };
    // Next checkpoint to try after `seq` failed: `seq` again once >= 2 providers' heads report it (late replies that landed
    // after its round; never a higher one), else the highest lower head reported this tick that >= 2 candidates can serve;
    // while none is, a head still in flight may add one. null = no 2 providers can confirm any checkpoint left in range.
    async function nextBelow(seq) {
      for (;;) {
        if ([...heads.values()].filter((a) => a.seq === seq && isUp(a.bucket)).length >= 2) return seq;
        const lower = [...new Set([...heads.values()].map((a) => a.seq).filter((s) => s < seq))].sort(desc);
        const s = lower.find((x) => buckets.filter((b) => canServe(b, x)).length >= 2);
        if (s !== undefined) return s;
        if (!pending.size) return null;
        await Promise.race(pending);
      }
    }
    let confirmed = [];
    let target = null;
    let waves = 0;
    for (let seq = answered.map((a) => a.seq).sort(desc)[1]; seq !== null; seq = await nextBelow(seq)) {
      const witnesses = [...heads.values()].filter((a) => a.seq >= seq && isUp(a.bucket));
      const others = buckets.filter((b) => !heads.has(b) && isUp(b));
      const round = await confirmAt(seq, witnesses, others, quorumGraceMs + (headRttMs ?? 0), late);
      waves += round.waves;
      const ref = round.headers[0];
      if (round.headers.some((cp) => !cp.digest || cp.digest !== ref.digest || cp.timestampNum !== ref.timestampNum ||
          cp.epoch === null || cp.epoch !== ref.epoch)) {
        throw new SuiQuorumError('CHECKPOINT_QUORUM_MISMATCH', 'Sui providers disagreed on checkpoint header');
      }
      if (round.headers.length >= 2) { confirmed = round.headers; target = seq; break; }
    }
    if (confirmed.length < 2) throw new SuiQuorumError('CHECKPOINT_QUORUM_UNCONFIRMED', 'Fewer than 2 distinct Sui providers confirmed checkpoint');
    const balance = await balanceTask;
    const ref = confirmed[0];
    const rgps = confirmed.map((cp) => cp.referenceGasPrice).filter((v) => v !== null);
    if (new Set(rgps).size > 1) throw new SuiQuorumError('GAS_PRICE_QUORUM_MISMATCH', 'Sui providers disagreed on the reference gas price');
    const checkpoint = Object.freeze({ ...ref, referenceGasPrice: rgps.length >= 2 ? rgps[0] : null });
    latestReadEpoch = checkpoint.epoch ?? latestReadEpoch;
    if (checkpoint.referenceGasPrice) gasPriceCache.seed({ gasPrice: checkpoint.referenceGasPrice, epoch: checkpoint.epoch, nowMs: now() });
    if (preferred && preferred !== primary.ep) failovers += 1;
    preferred = primary.ep;
    const extra = Math.max(waves, needBalance ? 1 : 0);
    const snap = {
      checkpoint, balance, source: primary.value.source, checkpointRtts: primary.value.checkpointRtts + extra,
      balanceRtts: primary.value.balanceRtts, bundledRtts: primary.value.bundledRtts + extra,
      quorum: Object.freeze({ checkpoint: checkpoint.sequenceNumber, providers: confirmed.length, pinnedReads: pinned }),
    };
    return { snap, pin: Object.freeze({ seq: target, pinned }) };
  }

  // A checkpoint answered by ONE provider (failover or pushed stream) never carries a gas price onward when other
  // providers are configured to be asked: the keeper seeds its gas cache from the head, which would bypass the gas
  // quorum (#813 round-3 cross-vendor review lead). The quorum snapshot keeps a price only when >= 2 providers agree.
  const withoutUnconfirmedGas = (cp) => (gasQuorum && cp && cp.referenceGasPrice ? Object.freeze({ ...cp, referenceGasPrice: null }) : cp);

  async function getLatestCheckpointHeader() {
    if (configuredQuorum) return (await fetchQuorumSnapshot(await ready())).snap.checkpoint;
    return callWithFailover('getLatestCheckpointHeader', async (ep) => {
      const head = await readEndpointCheckpoint(ep);
      latestReadEpoch = head.epoch ?? latestReadEpoch;
      // One provider's header price is cached only when no other provider is configured to be asked.
      if (head.referenceGasPrice && !gasQuorum) gasPriceCache.seed({ gasPrice: head.referenceGasPrice, epoch: head.epoch, nowMs: now() });
      return withoutUnconfirmedGas(head);
    });
  }

  /** Single-RTT tick snapshot (quorum-confirmed in 1 parallel wave across >= 2 distinct providers when configured). */
  async function fetchTickSnapshot({ owner = null, coinType = SUI_COIN_TYPE, maxAgeMs = 5_000, preferPushed = false } = {}) {
    tickPin = null;
    const active = await ready();
    const pushed = !requireQuorum && preferPushed ? getLatestPushedCheckpoint(maxAgeMs) : null;
    if (pushed) {
      const balance = owner ? await callWithFailover('suix_getBalance', (ep) => ep.suix_getBalance(owner, coinType)) : null;
      const balanceRtts = owner ? 1 : 0;
      return { checkpoint: withoutUnconfirmedGas(pushed), balance, source: pushed.source, checkpointRtts: 0, balanceRtts, bundledRtts: balanceRtts };
    }
    if (configuredQuorum) {
      const { snap, pin } = await fetchQuorumSnapshot(active, { owner, coinType });
      tickPin = pin;
      return snap;
    }
    return callWithFailover('fetchTickSnapshot', async (ep) => {
      const snap = await readEndpointSnapshot(ep, { owner, coinType });
      latestReadEpoch = snap.checkpoint.epoch ?? latestReadEpoch;
      if (snap.checkpoint.referenceGasPrice && !gasQuorum) {
        gasPriceCache.seed({ gasPrice: snap.checkpoint.referenceGasPrice, epoch: snap.checkpoint.epoch, nowMs: now() });
      }
      return gasQuorum ? { ...snap, checkpoint: withoutUnconfirmedGas(snap.checkpoint) } : snap;
    });
  }

  /** Dev-inspect a TransactionKind (GraphQL endpoints wrap it into TransactionData, passing 1 gas coin when supplied). */
  async function simulateTransaction(sender, txBytesB64, gasPrice, opts = {}) {
    return callWithFailover('simulateTransaction', (ep) => {
      if (typeof ep.simulateKind === 'function') {
        return ep.simulateKind(sender, txBytesB64, gasPrice, opts);
      }
      return ep.sui_devInspectTransactionBlock(sender, txBytesB64, gasPrice);
    });
  }

  /** One endpoint's exact dry run; a successful one without its complete balance-change list is not an answer. */
  async function askExactDryRun(ep, txBytesB64) {
    const sim = await ep.simulateTransactionData(txBytesB64);
    if (sim?.executed?.status === 'success' && !Array.isArray(sim.balanceChanges)) throw error('balance changes missing');
    return sim;
  }

  /**
   * Exact dry run of full TransactionData bytes (read-only: fails over across verified endpoints). A failover never
   * downgrades the evidence: an endpoint's successful dry run counts only with its complete balance-change list for
   * these bytes, and endpoints are asked in evidence order (GraphQL: command results and balance changes; JSON-RPC:
   * balance changes only) on every call, so one GraphQL miss cannot pin later dry runs to JSON-RPC. Among GraphQL
   * endpoints, one whose dry run failed is demoted behind those that answer, so a hanging endpoint costs its timeout
   * once, not on every dry run. After `DRY_RUN_REPROBE_MS` a demoted endpoint is sent the same read in the background
   * (the caller never waits for it) and takes its place back when it answers.
   */
  async function simulateTransactionData(txBytesB64) {
    const active = await ready();
    const nowMs = parseSuiTimestampMs(now());
    const graphqlActive = active.filter((ep) => ep.transportKind === 'graphql');
    const graphqlOrdered = [...(graphqlActive.includes(preferred) ? [preferred] : []), ...graphqlActive.filter((ep) => ep !== preferred)];
    const ordered = [
      ...graphqlOrdered.filter((ep) => !dryRunDemoted.has(ep)),
      ...graphqlOrdered.filter((ep) => dryRunDemoted.has(ep)),
      ...active.filter((ep) => ep.transportKind !== 'graphql'),
    ];
    for (let i = 0; i < ordered.length; i += 1) {
      const ep = ordered[i];
      try {
        const sim = await askExactDryRun(ep, txBytesB64);
        dryRunDemoted.delete(ep);
        if (i > 0) failovers += 1;
        for (const [demoted, sinceMs] of dryRunDemoted) {
          if (nowMs - sinceMs < DRY_RUN_REPROBE_MS) continue;
          dryRunDemoted.set(demoted, nowMs);
          askExactDryRun(demoted, txBytesB64).then(() => { dryRunDemoted.delete(demoted); }, () => {});
        }
        return sim;
      } catch {
        // Verified endpoint failed or returned incomplete evidence; ask the next one
        if (ep.transportKind === 'graphql') dryRunDemoted.set(ep, nowMs);
      }
    }
    throw error('Sui transport simulateTransactionData failed on all verified endpoints');
  }

  /** On-chain effects by digest, or null if the chain has no record (read-only: fails over). */
  async function getTransactionEffects(digest) {
    return callWithFailover('getTransactionEffects', (ep) => ep.getTransactionEffects(digest));
  }

  /** The checkpoint object reads are pinned to: this tick's confirmed one, else one confirmed now (shared by concurrent pages). */
  async function objectPin(active) {
    if (tickPin) return tickPin;
    pinTask ??= fetchQuorumSnapshot(active).then(({ pin }) => { tickPin = pin; return pin; }).finally(() => { pinTask = null; });
    return pinTask;
  }

  /**
   * Object rows confirmed by >= 2 distinct providers. With >= 2 GraphQL providers every read is pinned to the confirmed
   * checkpoint (`atCheckpoint`), so a busy pool answers the same version on providers at different heads; rows must agree
   * on version, digest, the whole owner, type and Move JSON (JSON-RPC rows are compared in GraphQL's JSON shape).
   */
  async function multiGetObjects(ids) {
    const active = await ready();
    const { buckets } = quorumBuckets(active);
    if (buckets.length < 2) throw new SuiQuorumError('QUORUM_NEEDS_TWO_PROVIDERS', 'Sui multiGetObjects requires >= 2 distinct providers');
    const pin = await objectPin(active);
    const opts = pin.pinned ? { atCheckpoint: pin.seq } : undefined;
    const settled = await settleUntil(buckets.map((bucket) => callBucket(bucket, (ep) => (opts ? ep.multiGetObjects(ids, opts) : ep.multiGetObjects(ids)))), twoAnswered);
    const [base, ...others] = settled.filter((s) => s?.status === 'fulfilled').map((s) => s.value);
    if (others.length < 1) throw new SuiQuorumError('QUORUM_NEEDS_TWO_PROVIDERS', 'Fewer than 2 distinct Sui providers answered multiGetObjects');
    for (const other of others) {
      const crossTransport = other.ep.transportKind !== base.ep.transportKind;
      if (!Array.isArray(other.value) || other.value.length !== base.value.length ||
          base.value.some((row, i) => !sameNormalizedObjectRow(row, other.value[i], { crossTransport }))) {
        throw new SuiQuorumError('OBJECT_QUORUM_MISMATCH', 'Sui providers disagreed on object state');
      }
    }
    return base.value;
  }

  async function graphqlProviderClients() {
    const gql = (await ready()).filter((ep) => ep.transportKind === 'graphql' && typeof ep.packageLineage === 'function' && typeof ep.multiGetObjects === 'function');
    return groupByProvider(gql).map((b) => Object.freeze({
      providerKey: b.providerKey,
      packageLineage: (pkg) => callBucket(b, (ep) => ep.packageLineage(pkg)).then((r) => r.value),
      multiGetObjects: (ids) => callBucket(b, (ep) => ep.multiGetObjects(ids)).then((r) => r.value),
    }));
  }

  /** A package's upgrade lineage (GraphQL endpoints only; a JSON-RPC fullnode has no lineage read and is skipped). */
  async function packageLineage(pkg) {
    return callWithFailover('packageLineage', (ep) => {
      if (typeof ep.packageLineage !== 'function') throw error('packageLineage needs a GraphQL endpoint');
      return ep.packageLineage(pkg);
    });
  }

  /**
   * Submit signed TransactionData exactly once, never failing over (an ambiguous error is reconciled by digest lookup,
   * never re-sent). GraphQL `executeTransaction` is the primary path; a JSON-RPC fullnode is used only with
   * `allowLegacyJsonRpc` (APEX_SUI_ALLOW_LEGACY_JSONRPC=1) and no verified GraphQL endpoint.
   */
  async function executeTransaction(txBytesB64, signatures, { allowLegacyJsonRpc = false } = {}) {
    const active = await ready();
    const gqlActive = active.filter((ep) => ep.transportKind === 'graphql');
    const target = (preferred && preferred.transportKind === 'graphql' && gqlActive.includes(preferred) ? preferred : gqlActive[0])
      ?? (allowLegacyJsonRpc === true ? active.find((ep) => ep.transportKind === 'json-rpc') : undefined);
    if (!target) throw error('No Sui execution endpoint (GraphQL required unless APEX_SUI_ALLOW_LEGACY_JSONRPC=1)');
    return target.executeTransaction(txBytesB64, signatures);
  }

  async function simulateBatch(requests, { concurrency = 8 } = {}) {
    return mapWithConcurrency(requests, concurrency, async (req) => {
      try {
        const inspection = await simulateTransaction(req.sender, req.bytes, req.gasPrice);
        return { ok: true, id: req.id ?? null, inspection };
      } catch (err) {
        return { ok: false, id: req.id ?? null, error: redactUrl(err?.message ?? 'simulation failed') };
      }
    });
  }

  async function startStream() {
    if (streamActive) return;
    streamActive = true;
    streamAbort = new AbortController();
    const { signal } = streamAbort;

    if (typeof streamFactory === 'function') {
      streamTask = (async () => {
        try {
          const handle = await streamFactory({
            endpoint: grpcEndpoint,
            redactedEndpoint: grpcValidated?.redacted ?? null,
            chainIdentifier,
            signal,
            onCheckpoint: (header) => pushCheckpoint(header),
          });
          if (handle && typeof handle[Symbol.asyncIterator] === 'function') {
            for await (const header of handle) {
              if (signal.aborted) break;
              try {
                pushCheckpoint(header);
              } catch {
                streamErrors += 1;
              }
            }
          } else if (handle && typeof handle.close === 'function') {
            signal.addEventListener('abort', () => {
              try { handle.close(); } catch { /* ignore */ }
            }, { once: true });
          }
        } catch {
          if (!signal.aborted) streamErrors += 1;
        }
      })();
      return;
    }

    // Default fast-poll checkpoint push adapter (GraphQL 1-RTT or JSON-RPC fallback)
    streamTask = (async () => {
      while (!signal.aborted) {
        try {
          const head = await getLatestCheckpointHeader();
          // Every read is offered; the keeper's wake gate skips an exact repeat (same sequence + digest).
          pushCheckpoint({ ...head, source: preferred?.transportKind === 'graphql' ? 'graphql_poll' : 'jsonrpc_poll' });
        } catch {
          streamErrors += 1;
        }
        if (signal.aborted) break;
        await new Promise((done) => {
          const timer = setTimeout(done, fastPollMs);
          timer.unref?.();
          signal.addEventListener('abort', () => {
            clearTimeout(timer);
            done();
          }, { once: true });
        });
      }
    })();
  }

  async function stopStream() {
    if (!streamActive) return;
    streamActive = false;
    streamAbort?.abort();
    const pending = streamTask;
    streamTask = null;
    streamAbort = null;
    if (pending) {
      try { await pending; } catch { /* ignore */ }
    }
  }

  function getTelemetry() {
    let graphqlRequests = 0;
    let jsonRpcRequests = 0;
    let totalErrors = 0;
    for (const ep of endpoints) {
      const s = ep.stats();
      if (s.transportKind === 'graphql') graphqlRequests += s.requests;
      else jsonRpcRequests += s.requests;
      totalErrors += s.errors;
    }
    return Object.freeze({
      schema: SUI_TRANSPORT_SCHEMA,
      transportMode: grpcStream
        ? 'grpc_stream+graphql_hybrid'
        : preferred?.transportKind === 'graphql'
          ? 'graphql_primary'
          : endpoints.some((e) => e.transportKind === 'graphql')
            ? 'graphql_with_jsonrpc_fallback'
            : 'jsonrpc_private_fullnode',
      preferredTransport: preferred?.transportKind ?? null,
      grpcEndpoint: grpcValidated?.redacted ?? null,
      grpcStreamClient: grpcStream ? 'INJECTED' : (grpcValidated ? 'NOT_BUNDLED_POLLING_ONLY' : null),
      activeEndpoints: endpoints.map((ep) => ({ origin: ep.origin, transportKind: ep.transportKind })),
      chainVerified,
      streamActive,
      totalRequests: graphqlRequests + jsonRpcRequests,
      graphqlRequests,
      jsonRpcRequests,
      totalErrors,
      failovers,
      endpointsDown: startupDone ? endpoints.length - activeEndpoints().length : null,
      endpointRecoveries,
      streamCheckpointsReceived,
      streamErrors,
      latestPushedCheckpointSeq: latestPushed ? latestPushed.sequenceNumber : null,
      pushedCheckpointsRejected: { ...pushRejected },
      gasPriceCache: gasPriceCache.stats(),
    });
  }

  return expose(
    async () => (await ready())[0].verify(),
    async (method, params) => {
      if (method === 'sui_getReferenceGasPrice') {
        return gasPriceCache.get({ epoch: latestReadEpoch });
      }
      if (method === 'sui_devInspectTransactionBlock') {
        return simulateTransaction(params[0], params[1], params[2]);
      }
      return callWithFailover(method, (ep) => ep[method](...params));
    },
    {
      schema: SUI_TRANSPORT_SCHEMA,
      transportKind: grpcStream ? 'grpc_stream' : (gqlEntries.length ? 'graphql' : 'json-rpc'),
      gasPriceCache,
      fetchTickSnapshot,
      getLatestCheckpointHeader,
      simulateTransaction,
      simulateTransactionData,
      executeTransaction,
      getTransactionEffects,
      multiGetObjects,
      packageLineage,
      graphqlProviderClients,
      simulateBatch,
      pushCheckpoint,
      getLatestPushedCheckpoint,
      onCheckpoint,
      startStream,
      stopStream,
      getTelemetry,
    },
  );
}
