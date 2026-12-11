import { createHash, randomUUID } from 'node:crypto';
import { closeSync, fsyncSync, lstatSync, openSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { BlockedProtocolError, isBlockedProtocol } from '../sol_jito_bot/sol_rpc_safety.mjs';
import { LOOPBACK_PROVIDER_IDENTITY, canonicalIpIdentity } from '../keepers_evm/evm_rpc.mjs';

export const LAMPORTS_PER_SOL = 1_000_000_000n;
export const BPS = 10_000n;
export const DAY_MS = 86_400_000;
const METHODS = new Set([
  'getSlot', 'getLatestBlockhash', 'getAccountInfo', 'getMultipleAccounts', 'getTokenLargestAccounts',
  'getRecentPrioritizationFees', 'simulateTransaction', 'getBlocks', 'getBlock',
]);
const LAUNCHPADS = new Map([
  ['solana', new Set(['pump.fun', 'letsbonk'])],
  ['base', new Set(['zora', 'clanker'])],
  ['bsc', new Set(['four.meme'])],
]);
const TIP_FLOOR_URL = 'https://bundles.jito.wtf/api/v1/bundles/tip_floor';

export function assertDisarmed(env = process.env) {
  if (env.MEME_JITO_LIVE_ARMED !== undefined && env.MEME_JITO_LIVE_ARMED !== '0') {
    throw new Error('MEME_JITO_LIVE_ARMED must be 0');
  }
}

export function redactUrl(input) {
  try {
    const url = new URL(input);
    if (!['https:', 'http:', 'wss:', 'ws:', 'grpc:', 'grpcs:'].includes(url.protocol) || !url.host) {
      return '[redacted URL]';
    }
    return url.protocol + '//' + url.host + '/[redacted]';
  } catch {
    return '[redacted URL]';
  }
}

export function scrubSecrets(input) {
  return String(input)
    .replace(/\b(?:https?|wss?|grpcs?):\/\/[^\s"'<>\\]+/gi, redactUrl)
    .replace(/\b((?:authorization)["']?\s*[:=]\s*["']?(?:Bearer|Basic)\s+)[^\s"',;}]+/gi, '$1[redacted]')
    .replace(/\b((?:x-token|x-jito-auth|(?:api|private|secret|signing)[-_ ]?key|mnemonic|seed[-_ ]?phrase|access[-_ ]?token|token|password|authorization)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|\[[^\]]*\]|[^\s,;}]+)/gi, '$1[redacted]')
    .replace(/\b(?:[1-9A-HJ-NP-Za-km-z]{80,}|[a-f0-9]{128,})\b/gi, '[redacted]');
}

export function exact(value, label = 'integer', minimum = 0n) {
  if (typeof value !== 'bigint' &&
      !(typeof value === 'string' && /^-?(?:0|[1-9]\d{0,99})$/.test(value)) &&
      !Number.isSafeInteger(value)) throw new Error('Invalid ' + label);
  const result = BigInt(value);
  if (minimum !== null && result < minimum) throw new Error('Invalid ' + label);
  return result;
}

export function counter(value, label = 'counter') {
  const result = Number(exact(value, label));
  if (!Number.isSafeInteger(result)) throw new Error('Invalid ' + label);
  return result;
}

export function identity(value, label = 'identity') {
  if (typeof value !== 'string' || value.includes('://') || !/^[a-zA-Z0-9_$.-][a-zA-Z0-9_$.:/-]{0,127}$/.test(value)) {
    throw new Error('Invalid ' + label);
  }
  return value;
}

export const ceilDiv = (value, divisor) => (value + divisor - 1n) / divisor;
export const minBig = (a, b) => a < b ? a : b;
export const compare = (a, b) => a === b ? 0 : a < b ? -1 : 1;
export const jsonExact = (value) => JSON.stringify(value, (_, item) => typeof item === 'bigint' ? String(item) : item);

export function canonicalHash(value) {
  const canonical = JSON.stringify(value, (_, item) => {
    if (typeof item === 'bigint') return String(item);
    if (item && typeof item === 'object' && !Array.isArray(item)) {
      return Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]));
    }
    return item;
  });
  return createHash('sha256').update(canonical).digest('hex');
}

// Retain integer precision on RPC bodies and decimal lexemes on the tip feed.
function parseWire(body, allNumbers = false) {
  return JSON.parse(body.replace(/"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g, (token) => {
    if (token.startsWith('"')) return token;
    if (allNumbers || (/^-?\d+$/.test(token) && !Number.isSafeInteger(Number(token)))) {
      return JSON.stringify(token);
    }
    return token;
  }));
}

export function parseFeedJson(body) {
  // Reject fractional and exponential literals even when they round to integers.
  for (const [token] of body.matchAll(/"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g)) {
    if (token.startsWith('"')) continue;
    if (!/^-?\d+$/.test(token)) throw new Error('Non-integer feed literal');
    if (!Number.isSafeInteger(Number(token))) throw new Error('Use decimal strings for large feed integers');
  }
  return JSON.parse(body);
}

function httpsEndpoint(endpoint) {
  try {
    const url = new URL(endpoint);
    if (url.protocol === 'https:' && !url.username && !url.password && !url.hash) return url.href;
    if (url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)
        && !url.username && !url.password && !url.hash) return url.href;
  } catch {
    // Keep raw endpoint strings out of exceptions.
  }
  throw new Error('Invalid read-only HTTPS endpoint ' + redactUrl(endpoint));
}

/**
 * Provider identity of an RPC URL: the registrable domain (public suffix + one label, the Public Suffix List algorithm),
 * lower-cased, so two subdomains of one provider are one witness. Rules: a vendored, verbatim subset of the PSL ICANN
 * section (https://publicsuffix.org/list/public_suffix_list.dat, VERSION 2026-12-06_16-51-08_UTC, COMMIT 52b56c3b) holding
 * EVERY rule of each TLD our RPC hosts use that has multi-label rules (au gh io pro tz uk; the private section is left out:
 * a shared host platform is not an independent witness). Any other TLD keys at TLD + 1 label. That is never finer than the
 * true registrable domain, so a missing rule can only merge two providers (startup refuses EVIDENCE_NEEDS_TWO_RPC_HOSTS,
 * fixed by vendoring that TLD's rules), never split one provider into two witnesses. Two domains of one provider still
 * count as two. An IP literal is one identity per host (keepers_evm `canonicalIpIdentity`: an IPv6 form embedding an IPv4
 * address is that address; every loopback address and `localhost` are one identity); two public IPs of one provider still
 * count as two. A reserved name (.invalid / .test / .example / *.localhost) keeps its full host; null: unparseable.
 */
export const PSL_ICANN_SUBSET = Object.freeze(new Set(Object.entries({
  au: 'asn com edu gov id net org conf oz act nsw nt qld sa tas vic wa act.edu catholic.edu nsw.edu nt.edu qld.edu sa.edu tas.edu vic.edu wa.edu qld.gov sa.gov tas.gov vic.gov wa.gov',
  gh: 'biz com edu gov mil net org',
  io: 'co com edu gov mil net nom org',
  pro: 'aaa aca acct avocat bar cpa eng jur law med recht',
  tz: 'ac co go hotel info me mil mobi ne or sc tv',
  uk: 'ac co gov ltd me net nhs org plc police *.sch',
}).flatMap(([tld, rules]) => rules.split(' ').map((rule) => `${rule}.${tld}`))));
export const RPC_BELOW_MIN_CONTEXT_SLOT = 'RPC_BELOW_MIN_CONTEXT_SLOT';
const RESERVED_HOSTS = /(^|\.)(invalid|test|example|localhost|local|example\.(com|net|org))$/;
export function rpcProviderKey(url) {
  let host;
  try {
    host = new URL(String(url)).hostname.toLowerCase().replace(/\.+$/, '');
  } catch {
    return null;
  }
  if (!host) return null;
  // keepers_evm's one IP-literal rule: one machine under two IP spellings (or loopback / localhost) is one provider
  const ip = host === 'localhost' ? LOOPBACK_PROVIDER_IDENTITY : canonicalIpIdentity(host);
  if (ip !== null) return ip;
  if (host.startsWith('[') || /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || RESERVED_HOSTS.test(host)) return host;
  const labels = host.split('.');
  let suffix = 1; // the PSL default rule "*": the TLD alone
  for (let n = 2; n < labels.length; n++) { // the longest matching rule wins (exact, or a wildcard for the leftmost label)
    if (PSL_ICANN_SUBSET.has(labels.slice(-n).join('.')) || PSL_ICANN_SUBSET.has(`*.${labels.slice(1 - n).join('.')}`)) suffix = n;
  }
  return labels.slice(-(suffix + 1)).join('.');
}

export class ReadOnlyRpc {
  #endpoints;
  #providers;
  #fetcher;
  #env;
  #timeoutMs;
  #nextId = 0;
  #preferred = 0;

  constructor(endpoints, { fetcher = fetch, env = process.env, timeoutMs = 2500 } = {}) {
    assertDisarmed(env);
    if (!Array.isArray(endpoints) || endpoints.length === 0) throw new Error('RPC endpoints required');
    this.#endpoints = endpoints.map(httpsEndpoint);
    // One provider per registrable domain (two URLs of one domain are one witness), in configured order.
    const groups = new Map();
    for (const endpoint of this.#endpoints) {
      const key = rpcProviderKey(endpoint) ?? endpoint;
      groups.set(key, [...(groups.get(key) ?? []), endpoint]);
    }
    this.#providers = [...groups.values()];
    this.#fetcher = fetcher;
    this.#env = env;
    this.#timeoutMs = counter(timeoutMs, 'timeout');
  }

  /** Distinct providers (registrable domains) among the endpoints; evidence needs >= 2 that agree. */
  get providerCount() {
    return this.#providers.length;
  }

  /** Ordered failover over every endpoint (a later URL is asked only when an earlier one fails). */
  call(method, params = []) {
    return this.#post(this.#endpoints, method, params, true);
  }

  /** The same call answered by provider `index` alone (failover only between that provider's own URLs; never cached). */
  callProvider(index, method, params = []) {
    const endpoints = this.#providers[index];
    if (!endpoints) throw new RangeError('Unknown RPC provider');
    return this.#post(endpoints, method, params, false);
  }

  async #post(endpoints, method, params, prefer) {
    assertDisarmed(this.#env);
    if (!METHODS.has(method)) throw new Error('RPC method is outside the read-only allowlist');
    if (!Array.isArray(params)) throw new Error('Invalid RPC parameters');
    const id = ++this.#nextId;
    let body;
    try {
      body = jsonExact({ jsonrpc: '2.0', id, method, params });
    } catch {
      throw new Error('Invalid RPC parameters');
    }
    let [behind, rpcCode] = [false, null];
    for (let attempt = 0, start = prefer ? this.#preferred : 0; attempt < endpoints.length; attempt++) {
      assertDisarmed(this.#env);
      const index = (start + attempt) % endpoints.length;
      try {
        const reply = await this.#fetcher(endpoints[index], {
          method: 'POST', headers: { 'content-type': 'application/json' }, body, redirect: 'error',
          signal: AbortSignal.timeout(this.#timeoutMs),
        });
        if (!reply.ok) continue;
        const data = parseWire(await reply.text());
        if (data?.jsonrpc === '2.0' && data.id === id && Number.isSafeInteger(data.error?.code)) rpcCode = data.error.code;
        if (rpcCode === -32016) behind = true; // below minContextSlot
        if (data?.jsonrpc !== '2.0' || data.id !== id || data.error || !Object.hasOwn(data, 'result')) continue;
        if (prefer) this.#preferred = index;
        return data.result;
      } catch {
        // Provider errors may echo credentials or opaque request data.
      }
    }
    // Typed, so a caller can tell a provider that is up but lagging (and re-read it) from one that is down.
    if (behind) throw Object.assign(new Error('Read-only RPC below minContextSlot'), { code: RPC_BELOW_MIN_CONTEXT_SLOT });
    // The numeric JSON-RPC code only (never the message), so a caller can tell "block not written yet" from a failure.
    throw Object.assign(new Error('Read-only RPC failed on ' + endpoints.length + ' endpoints'), rpcCode === null ? {} : { rpcCode });
  }
}

export function stamp(value) {
  if (!value) throw new Error('Missing observation stamp');
  return {
    slot: counter(value.slot, 'slot'), ms: counter(value.ms, 'timestamp'), index: counter(value.index ?? 0, 'index'),
  };
}

export const timeOrder = (a, b) => a.ms - b.ms || a.index - b.index;
export const stampOrder = (a, b) => timeOrder(a, b) || a.slot - b.slot;
export const availableBy = (source, decision) => source.slot <= decision.slot && timeOrder(source, decision) <= 0;

export function receipt(event) {
  const at = stamp(event?.at);
  if (!event.seen) return at;
  const seen = stamp(event.seen);
  if (!availableBy(at, seen)) throw new Error('Invalid source or receipt watermark');
  return seen;
}

export function requireCausal(decision, events) {
  const asOf = stamp(decision);
  for (const event of events) {
    identity(event?.ref, 'observation reference');
    if (!availableBy(receipt(event), asOf)) throw new Error('Future observation at decision');
  }
  return asOf;
}

export function normalizeLaunchpad(chain, venue) {
  const network = String(chain).trim().toLowerCase();
  const label = String(venue).trim().toLowerCase();
  const pad = label === 'bonk.fun' ? 'letsbonk' : label === 'zora.co' ? 'zora' : label;
  if (!LAUNCHPADS.get(network)?.has(pad)) throw new Error('Unsupported launchpad');
  return { chain: network, venue: pad };
}

// The relay supplies decoded program instructions and timestamps. This normalizer
// carries provider transaction ordering through without treating receipt as source time.
export function normalizeEventFrame(frame) {
  const { provider, event, update, receivedAtMs, receivedIndex } = frame ?? {};
  if (!['yellowstone', 'helius-laserstream', 'relay'].includes(provider) || !event?.at) {
    throw new Error('Invalid decoded feed frame');
  }
  const pending = [{ value: frame, field: 'frame' }];
  const visited = new WeakSet();
  const identifier = /^(address|pubkey|asset|mint|deployer|owner|programs?|programIds?|protocols?|venue|flashProvider|swapVenue|dexVenue|sanctumVenue|accountKeys|loadedAddresses|writable|readonly)$/i;
  while (pending.length) {
    const { value, field } = pending.pop();
    if (typeof value === 'string' && identifier.test(field) && isBlockedProtocol(value)) {
      throw new BlockedProtocolError(value, 'meme_frame');
    }
    if (value && typeof value === 'object' && !ArrayBuffer.isView(value) && !visited.has(value)) {
      visited.add(value);
      for (const [key, child] of Object.entries(value)) pending.push({ value: child, field: Array.isArray(value) ? field : key });
    }
  }
  const tx = update?.transaction;
  const slot = counter(tx?.slot ?? event.at.slot, 'source slot');
  if (event.at.slot !== undefined && counter(event.at.slot, 'source slot') !== slot) {
    throw new Error('Provider slot disagrees with decoded event');
  }
  const at = stamp({ ...event.at, slot, index: event.at.index ?? tx?.transaction?.index });
  const seen = event.seen ?? (receivedAtMs === undefined ? at : {
    slot: at.slot, ms: receivedAtMs, index: receivedIndex ?? at.index,
  });
  const signature = typeof tx?.transaction?.signature === 'string' ? tx.transaction.signature : null;
  const ref = identity(event.ref ?? (signature && signature + ':' + at.index), 'observation reference');
  const launchpad = event.kind === 'launch' ? normalizeLaunchpad(event.chain, event.venue) : {};
  const normalized = { ...event, ...launchpad, at, seen: stamp(seen), ref };
  receipt(normalized);
  return normalized;
}

function solToLamports(value) {
  const parts = /^(\d{1,30})(?:\.(\d{1,30}))?(?:[eE]([+-]?\d{1,3}))?$/.exec(value);
  if (!parts) throw new Error('Invalid Jito tip floor');
  const fraction = parts[2] ?? '';
  const power = 9 - fraction.length + Number(parts[3] ?? 0);
  if (Math.abs(power) > 40) throw new Error('Invalid Jito tip floor');
  const digits = BigInt(parts[1] + fraction);
  return power >= 0 ? digits * 10n ** BigInt(power) : ceilDiv(digits, 10n ** BigInt(-power));
}

export async function fetchTipFloor({ env = process.env, fetcher = fetch, endpoint = TIP_FLOOR_URL } = {}) {
  assertDisarmed(env);
  const url = httpsEndpoint(endpoint);
  try {
    const response = await fetcher(url, { method: 'GET', redirect: 'error', signal: AbortSignal.timeout(2500) });
    if (!response.ok) throw new Error('Jito HTTP failure');
    const data = parseWire(await response.text(), true);
    return solToLamports(data?.[0]?.landed_tips_50th_percentile);
  } catch {
    throw new Error('Jito tip floor unavailable');
  }
}

export function calibrateTip(floorLamports, {
  maxTipLamports = 20_000_000n, cuLimit = 200_000n, microLamportsPerCu = 0n,
} = {}) {
  const floor = exact(floorLamports, 'tip floor');
  const limit = exact(cuLimit, 'compute limit', 1n);
  if (limit > 1_400_000n) throw new Error('Compute limit exceeds 1,400,000 CU');
  const ceiling = exact(maxTipLamports, 'tip ceiling');
  return {
    tipLamports: minBig(ceiling, ceilDiv(floor * 115n, 100n)),
    cuLimit: limit,
    priorityFeeLamports: ceilDiv(limit * exact(microLamportsPerCu, 'micro-lamports per CU'), 1_000_000n),
    revertTipBurnLamports: 0n,
  };
}

export const initialBreaker = () => ({ losses: 0, latched: false, flows: [], stoppedDay: null });

function validateBreaker(breaker) {
  if (!breaker || !Number.isSafeInteger(breaker.losses) || breaker.losses < 0 ||
      typeof breaker.latched !== 'boolean' || (!breaker.latched && breaker.losses >= 5) ||
      !(breaker.stoppedDay === null || Number.isSafeInteger(breaker.stoppedDay) && breaker.stoppedDay >= 0) ||
      !Array.isArray(breaker.flows)) throw new Error('Invalid breaker state');
  let lastMs = -1;
  for (const flow of breaker.flows) {
    const ms = counter(flow.ms, 'breaker timestamp');
    if (ms < lastMs) throw new Error('Invalid breaker cashflow order');
    exact(flow.delta, 'breaker cashflow', null);
    lastMs = ms;
  }
}

export function recordOutcome(breaker, pnlLamports) {
  validateBreaker(breaker);
  const losses = exact(pnlLamports, 'trade P&L', null) < 0n ? breaker.losses + 1 : 0;
  return { ...breaker, losses, latched: breaker.latched || losses >= 5 };
}

export function recordCashflow(breaker, ms, delta, dailyLossCap) {
  const now = counter(ms, 'cashflow timestamp');
  const value = exact(delta, 'cashflow', null);
  const totals = breakerTotals(breaker, now);
  const day = Math.floor(now / DAY_MS);
  const flows = breaker.flows.filter((item) => item.ms > now - DAY_MS);
  if (value) flows.push({ ms: now, delta: String(value) });
  const stop = dailyLossCap !== undefined && totals.dailyPnl + value <= -exact(dailyLossCap, 'daily loss cap', 1n);
  return { ...breaker, flows, stoppedDay: stop ? day : breaker.stoppedDay };
}

export function breakerTotals(breaker, atMs) {
  validateBreaker(breaker);
  const now = counter(atMs, 'breaker timestamp');
  const dayStart = now - now % DAY_MS;
  let dailyPnl = 0n;
  let rollingPnl = 0n;
  for (const flow of breaker.flows) {
    if (flow.ms > now) throw new Error('Future breaker cashflow');
    if (flow.ms >= dayStart) dailyPnl += BigInt(flow.delta);
    if (flow.ms > now - DAY_MS) rollingPnl += BigInt(flow.delta);
  }
  if (breaker.stoppedDay !== null && breaker.stoppedDay * DAY_MS > now) throw new Error('Invalid breaker stop day');
  return { dailyPnl, rollingPnl };
}

export function breakerReason(breaker, atMs, { dailyLossCap, rollingLossCap }) {
  const { dailyPnl, rollingPnl } = breakerTotals(breaker, atMs);
  const daily = exact(dailyLossCap, 'daily loss cap', 1n);
  const rolling = exact(rollingLossCap, 'rolling loss cap', 1n);
  if (breaker.latched) return 'consecutive_losses';
  if (breaker.stoppedDay === Math.floor(atMs / DAY_MS) || dailyPnl <= -daily) return 'daily_loss_cap';
  if (rollingPnl <= -rolling) return 'rolling_loss_cap';
  return null;
}

export function pathPresent(path) {
  try {
    lstatSync(path);
    return true;
  } catch (error) {
    if (error.code === 'ENOENT') return false;
    throw new Error('Cannot inspect runner state');
  }
}

export const haltPresent = (stateDir) => pathPresent(join(stateDir, 'HALT'));

export function readState(path) {
  try {
    return JSON.parse(readFileSync(path, 'utf8'));
  } catch {
    throw new Error('Unreadable or malformed runner state');
  }
}

export function atomicJson(path, value) {
  const temp = path + '.' + randomUUID() + '.tmp';
  const data = jsonExact(value) + '\n';
  let created = false;
  try {
    const fd = openSync(temp, 'wx', 0o600);
    created = true;
    try {
      writeFileSync(fd, data);
      fsyncSync(fd);
    } finally {
      closeSync(fd);
    }
    renameSync(temp, path);
    created = false;
  } catch {
    throw new Error('Could not persist runner state');
  } finally {
    if (created) unlinkSync(temp);
  }
}
