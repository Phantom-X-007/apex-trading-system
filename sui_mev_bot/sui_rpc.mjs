export const MAINNET_CHAIN_IDENTIFIER = '35834a8a';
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
    if (epoch !== null && epoch !== undefined) this._epoch = parseOptionalEpoch(epoch);
    this._fetchedAtMs = ts;
    return validated;
  }

  peek({ epoch = null, nowMs = this._now() } = {}) {
    if (this._gasPrice === null || this._fetchedAtMs === null) return null;
    const ts = parseSuiTimestampMs(nowMs);
    const age = ts - this._fetchedAtMs;
    if (age < 0 || age > this._ttlMs) return null;
    const normalizedEpoch = parseOptionalEpoch(epoch);
    if (normalizedEpoch !== null && this._epoch !== null && normalizedEpoch !== this._epoch) return null;
    return this._gasPrice;
  }

  _runRefresh(epochHint, isBackground) {
    if (this._inFlight) return this._inFlight;
    if (isBackground) this._backgroundRefreshes += 1;
    this._refreshes += 1;
    const run = Promise.resolve()
      .then(() => this._fetcher())
      .then((raw) => {
        const value = (raw && typeof raw === 'object') ? raw.gasPrice ?? raw.referenceGasPrice : raw;
        const resolvedEpoch = (raw && typeof raw === 'object' && raw.epoch !== undefined) ? raw.epoch : epochHint;
        return this.seed({ gasPrice: value, epoch: resolvedEpoch, nowMs: this._now() });
      })
      .catch((cause) => {
        this._errors += 1;
        throw cause;
      })
      .finally(() => {
        if (this._inFlight === run) this._inFlight = null;
      });
    this._inFlight = run;
    return run;
  }

  async get({ epoch = null, forceRefresh = false } = {}) {
    const normalizedEpoch = parseOptionalEpoch(epoch);
    const nowMs = parseSuiTimestampMs(this._now());
    const hasValue = this._gasPrice !== null && this._fetchedAtMs !== null;
    const age = hasValue ? nowMs - this._fetchedAtMs : Infinity;
    const epochChanged = normalizedEpoch !== null && this._epoch !== null && normalizedEpoch !== this._epoch;

    if (!forceRefresh && hasValue && !epochChanged && age >= 0 && age <= this._ttlMs) {
      this._hits += 1;
      if (this._refreshLeadMs > 0 && age >= this._ttlMs - this._refreshLeadMs) {
        // Non-blocking background refresh — zero hot-path stall
        this._runRefresh(normalizedEpoch, true).catch(() => {});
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

const GQL_COINS_QUERY = `query ApexCoins($owner: SuiAddress!, $coinType: String!, $first: Int!, $after: String) {
  address(address: $owner) {
    coins(type: $coinType, first: $first, after: $after) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        address
        version
        digest
        coinBalance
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
 * Normalize a GraphQL `coins` connection (or a JSON-RPC `suix_getCoins` page) into the JSON-RPC page shape
 * `{ data: [{ coinObjectId, version, digest, balance }], nextCursor, hasNextPage }`. Fails closed on any malformed ref.
 */
export function normalizeCoinsPage(page) {
  if (!page || typeof page !== 'object') throw error('Invalid Sui coins payload');
  const rows = Array.isArray(page.nodes) ? page.nodes : Array.isArray(page.data) ? page.data : null;
  if (!rows) throw error('Invalid Sui coins payload');
  const data = rows.map((row) => {
    const coinObjectId = row?.coinObjectId ?? row?.address;
    if (typeof coinObjectId !== 'string' || !/^0x[0-9a-fA-F]{1,64}$/.test(coinObjectId)) throw error('Invalid Sui coin id');
    const version = parseExactUint(row.version, 'coin version', 1n).toString();
    const digest = typeof row.digest === 'string' && row.digest.length > 0 ? row.digest : null;
    if (!digest) throw error('Invalid Sui coin digest');
    const balance = parseExactUint(row.balance ?? row.coinBalance, 'coin balance', 0n).toString();
    return { coinObjectId: coinObjectId.toLowerCase(), version, digest, balance };
  });
  const hasNextPage = page.pageInfo ? page.pageInfo.hasNextPage === true : page.hasNextPage === true;
  const nextCursor = page.pageInfo ? (page.pageInfo.endCursor ?? null) : (page.nextCursor ?? null);
  return { data, nextCursor: hasNextPage ? nextCursor : null, hasNextPage };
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
} = {}) {
  const { url: endpoint } = parseEndpoint(url, { allowLoopbackHttp });
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier) || !Number.isInteger(timeoutMs) ||
      timeoutMs < 1 || timeoutMs > 60_000 || typeof fetchImpl !== 'function') {
    throw error('Invalid Sui GraphQL options');
  }
  const origin = endpoint.origin;
  const headers = { 'content-type': 'application/json', accept: 'application/json' };
  let requests = 0;
  let errors = 0;
  let verified;

  async function gql(query, variables = undefined, label = 'query') {
    requests += 1;
    try {
      const payload = variables ? { query, variables } : { query };
      const response = await fetchImpl(endpoint.href, {
        method: 'POST',
        headers,
        redirect: 'error',
        signal: AbortSignal.timeout(timeoutMs),
        body: JSON.stringify(payload),
      });
      if (!response?.ok) throw error('HTTP failure');
      const reply = await response.json();
      if (!reply || typeof reply !== 'object' || Array.isArray(reply)) throw error('Invalid GraphQL reply');
      if (Array.isArray(reply.errors) && reply.errors.length > 0) throw error('GraphQL error');
      if (!reply.data || typeof reply.data !== 'object') throw error('Missing GraphQL data');
      return reply.data;
    } catch {
      errors += 1;
      throw error(`Sui GraphQL ${label} failed at ${origin}`);
    }
  }

  function verify() {
    verified ??= gql(GQL_CHAIN_ID_QUERY, undefined, 'chainIdentifier').then((data) => {
      if (data.chainIdentifier !== chainIdentifier) {
        verified = undefined;
        throw error(`Unexpected Sui chain at ${origin}`);
      }
      return data.chainIdentifier;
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
        const data = await gql(GQL_REF_GAS_PRICE_QUERY, undefined, 'referenceGasPrice');
        return parseExactUint(data.epoch?.referenceGasPrice, 'reference gas price', 1n).toString();
      }
      case 'suix_getBalance': {
        const [owner, coinType = SUI_COIN_TYPE] = params;
        const data = await gql(GQL_BALANCE_QUERY, { owner, coinType }, 'balance');
        return normalizeBalanceNode(data.address?.balance, coinType);
      }
      case 'sui_devInspectTransactionBlock':
        return simulateTransaction(params[0], params[1], params[2]);
      case 'suix_getCoins': {
        const [owner, coinType = SUI_COIN_TYPE, cursor = null, limit = 50] = params;
        const first = Number(parseExactUint(limit ?? 50, 'coins page size', 1n, 50n));
        const data = await gql(GQL_COINS_QUERY, { owner, coinType, first, after: cursor ?? null }, 'coins');
        if (!data.address) return { data: [], nextCursor: null, hasNextPage: false };
        return normalizeCoinsPage(data.address.coins);
      }
      default:
        throw error(`Sui GraphQL method ${method} unsupported at ${origin}`);
    }
  }

  return expose(verify, dispatch, {
    transportKind: 'graphql',
    origin,
    getLatestCheckpointHeader,
    fetchTickSnapshot,
    simulateTransaction,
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
} = {}) {
  const { url: endpoint, verdict } = parseEndpoint(url, { allowLoopbackHttp });
  if (verdict.protocolKind === 'graphql') {
    return makeSuiGraphqlClient(url, { fetch: fetchImpl, chainIdentifier, timeoutMs, allowLoopbackHttp });
  }
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier) || !Number.isInteger(timeoutMs) ||
      timeoutMs < 1 || timeoutMs > 60_000 || typeof fetchImpl !== 'function') {
    throw error('Invalid Sui RPC options');
  }
  const origin = endpoint.origin;
  const headers = { 'content-type': 'application/json' };
  let requestId = 0;
  let requests = 0;
  let errors = 0;
  let verified;

  async function send(method, params) {
    const id = ++requestId;
    requests += 1;
    try {
      const response = await fetchImpl(endpoint.href, {
        method: 'POST', headers, redirect: 'error', signal: AbortSignal.timeout(timeoutMs),
        body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
      });
      if (!response.ok) throw error('HTTP failure');
      const reply = await response.json();
      if (reply?.jsonrpc !== '2.0' || reply.id !== id || Object.hasOwn(reply, 'error') ||
          !Object.hasOwn(reply, 'result') || reply.result == null) throw error('Invalid RPC reply');
      return reply.result;
    } catch {
      errors += 1;
      throw error('Sui RPC ' + method + ' failed at ' + origin);
    }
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
    return method === 'sui_getChainIdentifier' ? chain : send(method, params);
  }, {
    transportKind: 'json-rpc',
    origin,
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
  gasPriceTtlMs = DEFAULT_GAS_PRICE_TTL_MS,
  gasPriceRefreshLeadMs = DEFAULT_GAS_PRICE_REFRESH_LEAD_MS,
  now = Date.now,
} = {}) {
  if (!/^[a-f0-9]{8}$/.test(chainIdentifier)) throw error('Invalid Sui chain identifier');
  if (!Number.isInteger(fastPollMs) || fastPollMs < 50 || fastPollMs > 10_000) {
    throw error('Invalid Sui stream fast-poll interval');
  }
  const grpcValidated = grpcEndpoint
    ? parseEndpoint(grpcEndpoint, { allowLoopbackHttp, allowGrpc: true }).verdict
    : null;

  const combinedUrls = [...new Set([...(Array.isArray(graphqlUrls) ? graphqlUrls : []), ...(Array.isArray(urls) ? urls : [])])];
  if (!combinedUrls.length) throw error('Missing Sui transport URLs');

  // Prefer GraphQL endpoints first; private JSON-RPC fullnodes act as automatic fallback
  const gqlEntries = [];
  const rpcEntries = [];
  for (const u of combinedUrls) {
    const client = makeSuiRpc(u, { fetch: fetchImpl, chainIdentifier, timeoutMs, allowLoopbackHttp });
    if (client.transportKind === 'graphql') gqlEntries.push(client);
    else rpcEntries.push(client);
  }
  const endpoints = [...gqlEntries, ...rpcEntries];

  let startupPromise = null;
  let preferred = null;
  let latestPushed = null;
  let streamAbort = null;
  let streamTask = null;
  let streamActive = false;
  let failovers = 0;
  let streamCheckpointsReceived = 0;
  let streamErrors = 0;
  let chainVerified = false;
  const listeners = new Set();

  function ready() {
    startupPromise ??= Promise.allSettled(endpoints.map((ep) => ep.verify())).then((results) => {
      const active = endpoints.filter((_, index) => results[index].status === 'fulfilled');
      if (!active.length) {
        startupPromise = null;
        throw error('No Sui endpoints passed startup chain verification');
      }
      chainVerified = true;
      preferred ??= active[0];
      return active;
    });
    return startupPromise;
  }

  async function callWithFailover(fnName, invoker) {
    const active = await ready();
    const ordered = preferred ? [preferred, ...active.filter((ep) => ep !== preferred)] : active;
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
    fetcher: () => callWithFailover('sui_getReferenceGasPrice', (ep) => ep.sui_getReferenceGasPrice()),
  });

  function pushCheckpoint(rawHeader) {
    const header = normalizePushedHeader(
      rawHeader,
      now(),
      grpcValidated ? 'grpc_stream' : 'graphql_stream',
    );
    if (latestPushed !== null && header.seq < latestPushed.seq) {
      throw error('Regressed Sui streamed checkpoint sequence');
    }
    latestPushed = header;
    streamCheckpointsReceived += 1;
    if (header.referenceGasPrice) {
      gasPriceCache.seed({
        gasPrice: header.referenceGasPrice,
        epoch: header.epoch,
        nowMs: now(),
      });
    }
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

  async function getLatestCheckpointHeader() {
    return callWithFailover('getLatestCheckpointHeader', async (ep) => {
      if (typeof ep.getLatestCheckpointHeader === 'function') {
        const head = await ep.getLatestCheckpointHeader();
        if (head.referenceGasPrice) {
          gasPriceCache.seed({ gasPrice: head.referenceGasPrice, epoch: head.epoch, nowMs: now() });
        }
        return head;
      }
      const seq = parseExactUint(await ep.sui_getLatestCheckpointSequenceNumber(), 'checkpoint sequence', 0n);
      const cp = await ep.sui_getCheckpoint(seq.toString());
      if (parseExactUint(cp?.sequenceNumber, 'checkpoint sequence', 0n) !== seq) {
        throw error('Sui checkpoint mismatch');
      }
      const ts = parseSuiTimestampMs(cp.timestampMs);
      return Object.freeze({
        sequenceNumber: seq.toString(),
        timestampMs: String(ts),
        timestampNum: ts,
        epoch: parseOptionalEpoch(cp.epoch),
        referenceGasPrice: null,
        digest: typeof cp.digest === 'string' ? cp.digest : null,
      });
    });
  }

  /**
   * Single-RTT tick snapshot:
   *  - If a fresh pushed checkpoint is available from gRPC/stream, consumes it with 0 checkpoint RTTs
   *    and fetches only operator balance if requested (0-1 RTT).
   *  - Else on GraphQL, bundles checkpoint + epoch + referenceGasPrice + balance into ONE HTTP RTT!
   *  - Else on private JSON-RPC fallback, fetches checkpoint + balance concurrently via Promise.all.
   */
  async function fetchTickSnapshot({
    owner = null,
    coinType = SUI_COIN_TYPE,
    maxAgeMs = 5_000,
    preferPushed = true,
  } = {}) {
    await ready();
    const pushed = preferPushed ? getLatestPushedCheckpoint(maxAgeMs) : null;
    if (pushed) {
      let balance = null;
      let balanceRtts = 0;
      if (owner) {
        balance = await callWithFailover('suix_getBalance', (ep) => ep.suix_getBalance(owner, coinType));
        balanceRtts = 1;
      }
      return {
        checkpoint: pushed,
        balance,
        source: pushed.source,
        checkpointRtts: 0,
        balanceRtts,
        bundledRtts: balanceRtts,
      };
    }

    return callWithFailover('fetchTickSnapshot', async (ep) => {
      if (typeof ep.fetchTickSnapshot === 'function') {
        const snap = await ep.fetchTickSnapshot({ owner, coinType });
        if (snap.checkpoint.referenceGasPrice) {
          gasPriceCache.seed({
            gasPrice: snap.checkpoint.referenceGasPrice,
            epoch: snap.checkpoint.epoch,
            nowMs: now(),
          });
        }
        return {
          checkpoint: snap.checkpoint,
          balance: snap.balance,
          source: 'graphql_poll',
          checkpointRtts: 1,
          balanceRtts: 0, // bundled in the single GraphQL snapshot RTT
          bundledRtts: 1,
        };
      }

      // JSON-RPC private fullnode fallback: fetch checkpoint & balance concurrently
      const cpPromise = (async () => {
        const seq = parseExactUint(await ep.sui_getLatestCheckpointSequenceNumber(), 'checkpoint sequence', 0n);
        const cp = await ep.sui_getCheckpoint(seq.toString());
        if (parseExactUint(cp?.sequenceNumber, 'checkpoint sequence', 0n) !== seq) {
          throw error('Sui checkpoint mismatch');
        }
        const ts = parseSuiTimestampMs(cp.timestampMs);
        return Object.freeze({
          sequenceNumber: seq.toString(),
          timestampMs: String(ts),
          timestampNum: ts,
          epoch: parseOptionalEpoch(cp.epoch),
          referenceGasPrice: null,
          digest: typeof cp.digest === 'string' ? cp.digest : null,
        });
      })();
      const balPromise = owner ? ep.suix_getBalance(owner, coinType) : Promise.resolve(null);
      const [checkpoint, balance] = await Promise.all([cpPromise, balPromise]);
      return {
        checkpoint,
        balance,
        source: 'jsonrpc_poll',
        checkpointRtts: 2,
        balanceRtts: owner ? 1 : 0,
        bundledRtts: 2, // balance overlapped with the 2 checkpoint RTTs
      };
    });
  }

  async function simulateTransaction(sender, txBytesB64, gasPrice) {
    return callWithFailover('simulateTransaction', (ep) => {
      if (typeof ep.simulateTransaction === 'function') {
        return ep.simulateTransaction(sender, txBytesB64, gasPrice);
      }
      return ep.sui_devInspectTransactionBlock(sender, txBytesB64, gasPrice);
    });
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
          if (!latestPushed || BigInt(head.sequenceNumber) >= latestPushed.seq) {
            pushCheckpoint({ ...head, source: preferred?.transportKind === 'graphql' ? 'graphql_poll' : 'jsonrpc_poll' });
          }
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
      transportMode: grpcValidated
        ? 'grpc_stream+graphql_hybrid'
        : preferred?.transportKind === 'graphql'
          ? 'graphql_primary'
          : endpoints.some((e) => e.transportKind === 'graphql')
            ? 'graphql_with_jsonrpc_fallback'
            : 'jsonrpc_private_fullnode',
      preferredTransport: preferred?.transportKind ?? null,
      grpcEndpoint: grpcValidated?.redacted ?? null,
      activeEndpoints: endpoints.map((ep) => ({ origin: ep.origin, transportKind: ep.transportKind })),
      chainVerified,
      streamActive,
      totalRequests: graphqlRequests + jsonRpcRequests,
      graphqlRequests,
      jsonRpcRequests,
      totalErrors,
      failovers,
      streamCheckpointsReceived,
      streamErrors,
      latestPushedCheckpointSeq: latestPushed ? latestPushed.sequenceNumber : null,
      gasPriceCache: gasPriceCache.stats(),
    });
  }

  return expose(
    async () => (await ready())[0].verify(),
    async (method, params) => {
      if (method === 'sui_getReferenceGasPrice') {
        return gasPriceCache.get({ epoch: latestPushed?.epoch ?? null });
      }
      if (method === 'sui_devInspectTransactionBlock') {
        return simulateTransaction(params[0], params[1], params[2]);
      }
      return callWithFailover(method, (ep) => ep[method](...params));
    },
    {
      schema: SUI_TRANSPORT_SCHEMA,
      transportKind: grpcValidated ? 'grpc_stream' : (gqlEntries.length ? 'graphql' : 'json-rpc'),
      gasPriceCache,
      fetchTickSnapshot,
      getLatestCheckpointHeader,
      simulateTransaction,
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
