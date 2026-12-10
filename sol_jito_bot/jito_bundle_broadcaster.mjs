/**
 * APEX Wave 58 PR-B9 (Lane B) — Jito Block Engine `sendBundle` client, live Solana RPC, signer lock, durable pre-send
 * journal, fail-closed halts, gas telemetry and the one live bundle pipeline shared by `sol_jito_bot` and `meme_jito_bot`.
 *
 * Arming. `readLiveArmFlag(env, key)` is the only arm reader: unset or "0" is disarmed (default), exactly "1" is armed,
 * anything else throws `LiveArmViolationError` (exit 2). Disarmed runners never import a key, take a lock, build a live
 * client, sign or send. The scanner / shadow planners always receive `deriveScannerEnv(env)`: keyless (no
 * `*PRIVATE_KEY*`, `*KEYPAIR*`, `*MNEMONIC*`, `*SEED_PHRASE*`, `*SECRET_KEY*`, `*JITO_AUTH*`) and with every
 * `*_LIVE_ARMED` forced to "0", so they keep their read-only, disarmed invariants even inside an armed process.
 *
 * State machine of one live bundle (journal entry keyed by the pre-send `txSignature`, indexed by `intentKey`)
 *
 *   (built, signed, simulated OK) --fsync+rename--> SIGNED_PRE_SEND --sendBundle id--------------> SENT
 *                                                                  --JSON-RPC rejection---------> SEND_REJECTED
 *                                                                  --timeout / reset / 5xx------> SEND_UNKNOWN
 *   SIGNED_PRE_SEND | SENT | SEND_UNKNOWN | SEND_REJECTED
 *        --getSignatureStatuses / getBundleStatuses: found, err = null-------------------------> LANDED          (final)
 *        --found, err != null------------------------------------------------------------------> FAILED_ONCHAIN  (final)
 *        --not found and finalized block height > lastValidBlockHeight------------------------> EXPIRED         (final)
 *
 * Invariants (each enforced in `createLiveBundleExecutor().submit` / `reconcile`)
 *   I1  Nothing is broadcast unless armed, the signer lock is held, no GLOBAL_HALT / HALT (reduce-only exits excepted),
 *       the blockhash is fresh with a block-height margin, `simulateTransaction` (sigVerify: true,
 *       replaceRecentBlockhash: false) returned err = null within the compute limit, the caller's net-balance guard
 *       passed on the simulated post-state, and a durable SIGNED_PRE_SEND entry exists for the exact signature.
 *   I2  There is no resend path: a journaled signature is never handed to `sendBundle` again. Region failover only
 *       happens when the previous region provably did not take the request (HTTP 429, connection refused / DNS / TLS).
 *   I3  Per intent, at most one attempt can be landable: every non-final journal entry stays possibly landable until
 *       `reconcile()` verifies it via `getSignatureStatuses(..., { searchTransactionHistory: true })` and finalizes it
 *       to LANDED, FAILED_ONCHAIN or EXPIRED (at finalized block height > lastValidBlockHeight). LANDED is final.
 *   I4  The tip lives inside the transaction (validated by the signer), so a bundle that does not land costs 0 lamports.
 *   I5  Key material never leaves the signer closure; URLs, auth headers and RPC error text are redacted.
 *
 * Failure modes. Crash after the journal write and before send: SIGNED_PRE_SEND, reconciled to LANDED (if it did go
 * out) or EXPIRED, never resent. Disconnect during send: SEND_UNKNOWN, same. Stale blockhash: refused before signing.
 * Second process on the same key: the signer lock refuses. Torn or corrupt journal file: the journal refuses to load
 * (armed start fails closed). Rate limits: per-endpoint cooldown from Retry-After, next endpoint.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import {
  DRIFT_DSOL_MINT,
  DRIFT_PROGRAM_ID,
  LiveArmViolationError,
  REPO_ROOT,
  bytesTouchDrift,
  errText,
  fetchQuorumSolHead,
  findBlockedProtocolPath,
  groupSolRpcProviders,
  isBlockedProtocol,
  isDriftStakedSol,
  redactUrl,
} from "./sol_rpc_safety.mjs";
import {
  JITO_TIP_ACCOUNTS,
  METEORA_DLMM_PROGRAM_ID,
  ORCA_WHIRLPOOL_PROGRAM_ID,
  RAYDIUM_CLMM_PROGRAM_ID,
  SPL_TOKEN_2022_PROGRAM_ID,
  SPL_TOKEN_PROGRAM_ID,
  SolanaSignerError,
  base58Encode,
  buildSignedV0Transaction,
  getAssociatedTokenAddress,
  isValidPubkey,
} from "./sol_live_tx_signer.mjs";
import { assertJitoBackrunBundle } from "./jito_bundle_order_guard.mjs";

export const BROADCASTER_SCHEMA = "apex.sol_jito.bundle_broadcaster.v1";
export const LIVE_EXECUTOR_BROADCAST_CAPABLE = true;
export const SOLANA_MAINNET_GENESIS_HASH = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d";

export const JITO_BLOCK_ENGINE_REGIONS = Object.freeze({
  frankfurt: "https://frankfurt.mainnet.block-engine.jito.wtf",
  amsterdam: "https://amsterdam.mainnet.block-engine.jito.wtf",
  ny: "https://ny.mainnet.block-engine.jito.wtf",
  slc: "https://slc.mainnet.block-engine.jito.wtf",
  tokyo: "https://tokyo.mainnet.block-engine.jito.wtf",
  mainnet: "https://mainnet.block-engine.jito.wtf",
});
/** The Solana pair runs in Frankfurt / Amsterdam / New York (AGENT_HANDOFF fleet map), then the other regions. */
export const DEFAULT_BLOCK_ENGINE_ORDER = Object.freeze(["frankfurt", "amsterdam", "ny", "slc", "tokyo"]);
export const JITO_BUNDLES_PATH = "/api/v1/bundles";
export const MAX_BUNDLE_TRANSACTIONS = 5;

export const LIVE_RPC_METHODS = Object.freeze(
  new Set([
    "getGenesisHash",
    "getSlot",
    "getBlockHeight",
    "getLatestBlockhash",
    "getBalance",
    "getAccountInfo",
    "getMultipleAccounts",
    "simulateTransaction",
    "getSignatureStatuses",
    // W69: pure read used by the cross-provider head quorum (sol_rpc_safety.fetchQuorumSolHead).
    "isBlockhashValid",
  ]),
);
export const BLOCK_ENGINE_METHODS = Object.freeze(
  new Set(["getTipAccounts", "sendBundle", "getBundleStatuses", "getInflightBundleStatuses"]),
);

export const GAS_TELEMETRY_MAX_AGE_MS = 30_000;
export const DEFAULT_SOL_GAS_FLOOR_LAMPORTS = 500_000_000n; // matches deploy/fleet_supervisor.mjs GAS_FLOOR_SPECS.SOL
export const DEFAULT_MIN_BLOCK_HEIGHT_MARGIN = 20n; // ~8 s of headroom between signing and expiry
/** A non-final attempt counts as dead for I3 only this many blocks past its lastValidBlockHeight (fork safety). */
export const EXPIRY_SAFETY_BLOCKS = 32n;
export const DEFAULT_MAX_PENDING_BUNDLES = 2;
export const DEFAULT_MAX_SIM_SLOT_LAG = 2n;
export const DEFAULT_SIGNER_LOCK_DIR = path.join(REPO_ROOT, "state", "paper");
export const DEFAULT_GLOBAL_HALT_FILE = path.join(REPO_ROOT, "state", "paper", "GLOBAL_HALT");

export const JOURNAL_STATES = Object.freeze({
  SIGNED_PRE_SEND: "SIGNED_PRE_SEND",
  SENT: "SENT",
  SEND_UNKNOWN: "SEND_UNKNOWN",
  SEND_REJECTED: "SEND_REJECTED",
  LANDED: "LANDED",
  FAILED_ONCHAIN: "FAILED_ONCHAIN",
  EXPIRED: "EXPIRED",
});
const FINAL_STATES = new Set([JOURNAL_STATES.LANDED, JOURNAL_STATES.FAILED_ONCHAIN, JOURNAL_STATES.EXPIRED]);
const JOURNAL_SCHEMA = "apex.sol_jito.pre_send_journal.v1";

const MAX_RESPONSE_CHARS = 2_000_000;
const DAY_MS = 86_400_000;

// -----------------------------------------------------------------------------
// Errors
// -----------------------------------------------------------------------------

export class LiveExecutionRefusal extends Error {
  constructor(code, detail = "") {
    super(`${code}${detail ? `: ${redactUrl(String(detail)).slice(0, 200)}` : ""}`);
    this.name = "LiveExecutionRefusal";
    this.code = code;
  }
}

class RpcTransportError extends Error {
  constructor(message, { definitelyNotSent = false, status = null, retryAfterMs = null } = {}) {
    super(redactUrl(String(message)).slice(0, 220));
    this.name = "RpcTransportError";
    this.definitelyNotSent = definitelyNotSent;
    this.status = status;
    this.retryAfterMs = retryAfterMs;
  }
}

class RpcResponseError extends Error {
  constructor(method, code, message) {
    super(`RPC ${method} error ${code}: ${redactUrl(String(message ?? "")).slice(0, 160)}`);
    this.name = "RpcResponseError";
    this.rpcCode = code;
  }
}

// -----------------------------------------------------------------------------
// Arming & environments
// -----------------------------------------------------------------------------

/** `"0"` / unset -> false, `"1"` -> true, anything else -> LiveArmViolationError (refuse ambiguous arming). */
export function readLiveArmFlag(env, key) {
  if (env == null || typeof env !== "object") throw new LiveArmViolationError(`Environment object missing; cannot read ${key}`);
  const raw = env[key];
  if (raw === undefined || raw === "0") return false;
  if (raw === "1") return true;
  throw new LiveArmViolationError(`${key} must be "0" (disarmed, default) or "1" (armed live); refusing an ambiguous value`);
}

const SECRET_ENV_KEY_RE = /(?:PRIVATE_KEY|KEYPAIR|MNEMONIC|SEED_PHRASE|SECRET_KEY|JITO_AUTH)/i;

/** Keyless, disarmed copy of `env` for the read-only scanners and shadow planners. */
export function deriveScannerEnv(env) {
  const out = {};
  for (const [k, v] of Object.entries(env ?? {})) {
    if (SECRET_ENV_KEY_RE.test(k)) continue;
    out[k] = /_LIVE_ARMED$/i.test(k) ? "0" : v;
  }
  return Object.freeze(out);
}

/** Validates live endpoints: https only, no user:password, no fragment. Returns href strings. */
export function parseHttpsEndpoints(urls, label = "endpoint") {
  const list = Array.isArray(urls) ? urls : typeof urls === "string" ? urls.split(/[,\s]+/) : [];
  const out = [];
  for (const raw of list) {
    const s = String(raw ?? "").trim();
    if (!s) continue;
    let url;
    try {
      url = new URL(s);
    } catch {
      throw new RangeError(`${label} URL is invalid: ${redactUrl(s)}`);
    }
    if (url.protocol !== "https:") throw new RangeError(`${label} URL must be https: ${redactUrl(s)}`);
    if (url.username || url.password) throw new RangeError(`${label} URL must not embed credentials: ${redactUrl(s)}`);
    if (url.hash) throw new RangeError(`${label} URL must not carry a fragment: ${redactUrl(s)}`);
    out.push(url.href);
  }
  return [...new Set(out)];
}

/** Block Engine URLs from region names and / or explicit https URLs (the bundles path is appended to bare hosts). */
export function resolveBlockEngineUrls({ urls = [], regions = [] } = {}) {
  const fromRegions = (Array.isArray(regions) ? regions : String(regions).split(/[,\s]+/))
    .map((r) => String(r).trim().toLowerCase())
    .filter(Boolean)
    .map((r) => {
      if (!Object.hasOwn(JITO_BLOCK_ENGINE_REGIONS, r)) throw new RangeError(`Unknown Jito Block Engine region: ${r.slice(0, 32)}`);
      return JITO_BLOCK_ENGINE_REGIONS[r];
    });
  return parseHttpsEndpoints([...fromRegions, ...(Array.isArray(urls) ? urls : String(urls).split(/[,\s]+/))], "Jito Block Engine").map((href) => {
    const u = new URL(href);
    if (u.pathname === "/" || u.pathname === "") u.pathname = JITO_BUNDLES_PATH;
    return u.href;
  });
}

// -----------------------------------------------------------------------------
// Exact JSON-RPC over HTTPS
// -----------------------------------------------------------------------------

/** JSON.parse that keeps integers beyond 2^53 exact (as decimal strings). */
export function parseJsonExact(text) {
  return JSON.parse(
    String(text).replace(/"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g, (tok) => {
      if (tok.startsWith('"')) return tok;
      return /^-?\d+$/.test(tok) && !Number.isSafeInteger(Number(tok)) ? JSON.stringify(tok) : tok;
    }),
  );
}

const NOT_SENT_CODES = new Set([
  "ECONNREFUSED",
  "ENOTFOUND",
  "EAI_AGAIN",
  "UND_ERR_CONNECT_TIMEOUT",
  "ERR_TLS_CERT_ALTNAME_INVALID",
  "UNABLE_TO_VERIFY_LEAF_SIGNATURE",
  "DEPTH_ZERO_SELF_SIGNED_CERT",
  "CERT_HAS_EXPIRED",
  "SELF_SIGNED_CERT_IN_CHAIN",
]);

function retryAfterMs(res, nowMs) {
  const raw = res?.headers?.get?.("retry-after")?.trim();
  if (!raw) return 1_000;
  if (/^\d+$/.test(raw)) return Math.min(Number(raw) * 1000, 60_000);
  const at = Date.parse(raw);
  return Number.isFinite(at) ? Math.max(0, Math.min(at - nowMs, 60_000)) : 1_000;
}

async function postJsonRpc({ fetchImpl, url, safeUrl, method, params, id, timeoutMs, headers = {}, nowFn }) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let res;
  try {
    res = await fetchImpl(url, {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json", ...headers },
      body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
      redirect: "error",
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timer);
    const code = err?.cause?.code ?? err?.code ?? "";
    throw new RpcTransportError(`${safeUrl}: ${err?.name === "AbortError" ? "timeout" : code || "network error"}`, {
      definitelyNotSent: NOT_SENT_CODES.has(code),
    });
  }
  try {
    if (!res || typeof res.ok !== "boolean") throw new RpcTransportError(`${safeUrl}: malformed response`);
    if (res.status === 429) {
      throw new RpcTransportError(`${safeUrl}: HTTP 429`, { definitelyNotSent: true, status: 429, retryAfterMs: retryAfterMs(res, nowFn()) });
    }
    if (!res.ok) throw new RpcTransportError(`${safeUrl}: HTTP ${res.status}`, { status: res.status });
    const text = await res.text();
    if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new RpcTransportError(`${safeUrl}: oversized response`);
    let json;
    try {
      json = parseJsonExact(text);
    } catch {
      throw new RpcTransportError(`${safeUrl}: response is not JSON`);
    }
    if (!json || typeof json !== "object" || json.jsonrpc !== "2.0" || String(json.id) !== String(id)) {
      throw new RpcTransportError(`${safeUrl}: malformed JSON-RPC envelope`);
    }
    if (json.error) throw new RpcResponseError(method, json.error.code ?? "UNKNOWN", json.error.message);
    if (!Object.hasOwn(json, "result")) throw new RpcTransportError(`${safeUrl}: JSON-RPC result missing`);
    return json.result;
  } finally {
    clearTimeout(timer);
  }
}

function exactLamports(value, label) {
  if (typeof value === "bigint" && value >= 0n) return value;
  if (typeof value === "number" && Number.isSafeInteger(value) && value >= 0) return BigInt(value);
  if (typeof value === "string" && /^\d{1,20}$/.test(value)) return BigInt(value);
  throw new RangeError(`${label} must be an exact non-negative integer`);
}

/** #850 round 3: live client -> the frozen provider list it built (module-private: nothing else can register one). */
const LIVE_RPC_QUORUM = new WeakMap();

/**
 * Live Solana JSON-RPC client (https only). Reads plus `simulateTransaction` and `getSignatureStatuses`; it has NO
 * `sendTransaction`: every live transaction leaves through a Jito bundle. Endpoints fail over with per-endpoint
 * Retry-After cooldowns; errors never carry the URL path, query or the provider's raw message.
 */
export function createLiveSolanaRpcClient({ rpcUrls, fetchImpl = globalThis.fetch, timeoutMs = 4_000, nowFn = () => Date.now() } = {}) {
  const endpoints = parseHttpsEndpoints(rpcUrls, "Solana RPC");
  if (!endpoints.length) throw new RangeError("At least one https Solana RPC URL is required when armed");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const safe = endpoints.map((u) => redactUrl(u));
  const cooldown = endpoints.map(() => 0);
  let active = 0;
  let reqId = 0;

  const providerGroups = groupSolRpcProviders(endpoints);

  async function callIndices(indices, method, params = [], rotateActive = false) {
    if (!LIVE_RPC_METHODS.has(method)) throw new LiveExecutionRefusal("RPC_METHOD_NOT_ALLOWED", String(method).slice(0, 40));
    const errors = [];
    for (let k = 0; k < indices.length; k++) {
      const i = rotateActive ? indices[(active + k) % indices.length] : indices[k];
      if (nowFn() < cooldown[i]) {
        errors.push(`${safe[i]}: cooling down`);
        continue;
      }
      try {
        const result = await postJsonRpc({ fetchImpl, url: endpoints[i], safeUrl: safe[i], method, params, id: ++reqId, timeoutMs, nowFn });
        if (rotateActive) active = i;
        return result;
      } catch (err) {
        if (err instanceof RpcTransportError && err.retryAfterMs !== null) cooldown[i] = nowFn() + err.retryAfterMs;
        errors.push(errText(err, 160));
      }
    }
    throw Object.assign(
      new Error(`All ${indices.length} live Solana RPC endpoint(s) failed for ${method}: ${errors.join(" | ")}`.slice(0, 600)),
      { isTransport: true },
    );
  }

  const allIndices = endpoints.map((_, i) => i);
  const call = (method, params = []) => callIndices(allIndices, method, params, true);
  const providerCalls = Object.freeze(providerGroups.map((g) => Object.freeze({
    provider: g.provider,
    call: (method, params = []) => callIndices(g.indices, method, params, false),
  })));

  const client = {
    redactedUrls: safe,
    providers: providerCalls,
    call,
    /** W69: blockhash + block height confirmed by >= 2 distinct providers (HEAD_QUORUM_UNMET with fewer). */
    async fetchQuorumBlockhash(commitment = "confirmed") {
      return fetchQuorumSolHead(providerCalls, { commitment });
    },
    /** Every answering provider must report the same genesis hash (a disagreement is refused, never resolved by order). */
    async getGenesisHash() {
      const settled = await Promise.allSettled(providerCalls.map((p) => p.call("getGenesisHash", [])));
      const hashes = settled.filter((s) => s.status === "fulfilled").map((s) => s.value);
      if (hashes.some((h) => typeof h !== "string")) throw new Error("Malformed getGenesisHash response");
      if (hashes.length < Math.min(2, providerCalls.length)) throw new Error(`GENESIS_QUORUM_UNMET: ${hashes.length} of ${providerCalls.length} provider(s) answered`);
      if (new Set(hashes).size !== 1) throw new Error("GENESIS_PROVIDER_DISAGREEMENT: providers report different genesis hashes");
      return hashes[0];
    },
    async getSlot(commitment = "confirmed") {
      return exactLamports(await call("getSlot", [{ commitment }]), "slot");
    },
    async getBlockHeight(commitment = "confirmed") {
      return exactLamports(await call("getBlockHeight", [{ commitment }]), "blockHeight");
    },
    async getLatestBlockhash(commitment = "confirmed") {
      const r = await call("getLatestBlockhash", [{ commitment }]);
      const v = r?.value;
      if (!v || typeof v.blockhash !== "string" || !isValidPubkey(v.blockhash)) throw new Error("Malformed getLatestBlockhash response");
      return {
        blockhash: v.blockhash,
        lastValidBlockHeight: exactLamports(v.lastValidBlockHeight, "lastValidBlockHeight"),
        contextSlot: r?.context?.slot != null ? exactLamports(r.context.slot, "contextSlot") : null,
      };
    },
    async getBalance(pubkey, commitment = "confirmed") {
      const r = await call("getBalance", [String(pubkey), { commitment }]);
      return { lamports: exactLamports(r?.value, "balance"), contextSlot: r?.context?.slot != null ? exactLamports(r.context.slot, "contextSlot") : null };
    },
    async getAccountInfo(pubkey, opts = { encoding: "base64", commitment: "confirmed" }) {
      return call("getAccountInfo", [String(pubkey), opts]);
    },
    async getMultipleAccounts(pubkeys, opts = { encoding: "base64", commitment: "processed" }) {
      if (!Array.isArray(pubkeys) || pubkeys.length > 100) throw new RangeError("getMultipleAccounts takes at most 100 keys");
      return call("getMultipleAccounts", [pubkeys.map(String), opts]);
    },
    async simulateTransaction(base64, opts) {
      return call("simulateTransaction", [String(base64), opts]);
    },
    async getSignatureStatuses(signatures, { searchTransactionHistory = true } = {}) {
      if (!Array.isArray(signatures) || signatures.length > 256) throw new RangeError("getSignatureStatuses takes at most 256 signatures");
      return call("getSignatureStatuses", [signatures.map(String), { searchTransactionHistory }]);
    },
  };
  LIVE_RPC_QUORUM.set(client, providerCalls);
  return client;
}

/**
 * #850 round 3: the per-provider calls `createLiveSolanaRpcClient` built from ITS OWN configured URLs (one entry per
 * `providerIdentity`), or null for any other object. The only provider list a Kamino plan-feeding read accepts: a reader,
 * a hand-built `{ providers }` or a later edit of `client.providers` never reaches it.
 */
export function liveRpcQuorumProviders(rpc) {
  return (rpc !== null && typeof rpc === "object" && LIVE_RPC_QUORUM.get(rpc)) || null;
}

/**
 * Jito Block Engine JSON-RPC client (`/api/v1/bundles`, https only, multi-region). An optional `x-jito-auth` UUID is
 * sent as a header and never logged. `sendBundle` fails over ONLY when the previous region provably did not take the
 * request; a JSON-RPC rejection is final and an ambiguous transport failure is reported as `unknown` (no resend).
 * Backrun only (hard line 1): before any I/O `sendBundle` classes every leg from the signed bytes against our fee payer
 * (`ourSigner` here or per call; they must agree) and refuses (LiveExecutionRefusal, nothing sent) unless the order passes
 * `assertJitoBackrunBundle`. No caller label is read.
 */
export function createJitoBlockEngineClient({
  urls,
  fetchImpl = globalThis.fetch,
  timeoutMs = 3_000,
  authUuid = null,
  nowFn = () => Date.now(),
  ourSigner = null,
  foreignSignerAllowlist = null,
} = {}) {
  const endpoints = resolveBlockEngineUrls({ urls });
  if (!endpoints.length) throw new RangeError("At least one https Jito Block Engine URL is required when armed");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const auth = typeof authUuid === "string" && authUuid.trim() ? authUuid.trim() : null;
  if (auth && !/^[A-Za-z0-9-]{8,128}$/.test(auth)) throw new RangeError("Jito auth UUID has an invalid format");
  if (ourSigner !== null && !isValidPubkey(ourSigner)) throw new RangeError("ourSigner must be a base58 public key");
  const headers = auth ? { "x-jito-auth": auth } : {};
  const safe = endpoints.map((u) => redactUrl(u));
  const cooldown = endpoints.map(() => 0);
  let active = 0;
  let reqId = 0;

  async function read(method, params) {
    if (!BLOCK_ENGINE_METHODS.has(method) || method === "sendBundle") throw new LiveExecutionRefusal("BLOCK_ENGINE_METHOD_NOT_ALLOWED", method);
    const errors = [];
    for (let k = 0; k < endpoints.length; k++) {
      const i = (active + k) % endpoints.length;
      if (nowFn() < cooldown[i]) continue;
      try {
        const r = await postJsonRpc({ fetchImpl, url: endpoints[i], safeUrl: safe[i], method, params, id: ++reqId, timeoutMs, headers, nowFn });
        active = i;
        return r;
      } catch (err) {
        if (err instanceof RpcTransportError && err.retryAfterMs !== null) cooldown[i] = nowFn() + err.retryAfterMs;
        errors.push(errText(err, 140));
      }
    }
    throw new Error(`All Jito Block Engine endpoints failed for ${method}: ${errors.join(" | ")}`.slice(0, 500));
  }

  return {
    redactedUrls: safe,
    async getTipAccounts() {
      const r = await read("getTipAccounts", []);
      if (!Array.isArray(r) || !r.every((a) => typeof a === "string" && isValidPubkey(a))) throw new Error("Malformed getTipAccounts response");
      return r;
    },
    async getBundleStatuses(bundleIds) {
      if (!Array.isArray(bundleIds) || bundleIds.length === 0 || bundleIds.length > 5) throw new RangeError("getBundleStatuses takes 1-5 bundle ids");
      const r = await read("getBundleStatuses", [bundleIds.map(String)]);
      return Array.isArray(r?.value) ? r.value : [];
    },
    /**
     * Sends ONE bundle of base64 transactions. Returns `{ status: "SENT", bundleId, endpoint }`, `{ status: "REJECTED" }`
     * (the engine answered with a JSON-RPC error) or `{ status: "UNKNOWN" }` (the request may have arrived).
     */
    async sendBundle(transactionsBase64, { ourSigner: callSigner = null } = {}) {
      if (!Array.isArray(transactionsBase64) || transactionsBase64.length < 1 || transactionsBase64.length > MAX_BUNDLE_TRANSACTIONS) {
        throw new RangeError(`a bundle holds 1-${MAX_BUNDLE_TRANSACTIONS} transactions`);
      }
      if (!transactionsBase64.every((t) => typeof t === "string" && /^[A-Za-z0-9+/]+={0,2}$/.test(t) && t.length <= 1_700)) {
        throw new RangeError("bundle transactions must be canonical base64 strings");
      }
      if (ourSigner !== null && callSigner !== null && ourSigner !== callSigner) throw new LiveExecutionRefusal("BUNDLE_SIGNER_MISMATCH");
      try {
        assertJitoBackrunBundle(transactionsBase64, { ourFeePayer: ourSigner ?? callSigner, foreignSignerAllowlist });
      } catch (err) {
        throw new LiveExecutionRefusal(err?.code ?? "BUNDLE_ORDER_REFUSED", err?.message ?? "");
      }
      const errors = [];
      for (let k = 0; k < endpoints.length; k++) {
        const i = (active + k) % endpoints.length;
        if (nowFn() < cooldown[i]) {
          errors.push(`${safe[i]}: cooling down`);
          continue;
        }
        try {
          const id = await postJsonRpc({
            fetchImpl,
            url: endpoints[i],
            safeUrl: safe[i],
            method: "sendBundle",
            params: [transactionsBase64, { encoding: "base64" }],
            id: ++reqId,
            timeoutMs,
            headers,
            nowFn,
          });
          if (typeof id !== "string" || !/^[A-Za-z0-9]{16,128}$/.test(id)) return { status: "UNKNOWN", detail: `${safe[i]}: malformed bundle id`, endpoint: safe[i] };
          active = i;
          return { status: "SENT", bundleId: id, endpoint: safe[i] };
        } catch (err) {
          if (err instanceof RpcResponseError) return { status: "REJECTED", detail: errText(err, 160), endpoint: safe[i] };
          if (err instanceof RpcTransportError && err.definitelyNotSent) {
            if (err.retryAfterMs !== null) cooldown[i] = nowFn() + err.retryAfterMs;
            errors.push(errText(err, 120));
            continue;
          }
          return { status: "UNKNOWN", detail: errText(err, 160), endpoint: safe[i] };
        }
      }
      return { status: "REJECTED", detail: `no Block Engine region accepted the request: ${errors.join(" | ")}`.slice(0, 300), endpoint: null };
    },
  };
}

// -----------------------------------------------------------------------------
// Halts, signer lock, gas telemetry
// -----------------------------------------------------------------------------

/** GLOBAL_HALT (repo and fleet-root forms) plus the bot's own HALT. */
export function defaultHaltPaths({ stateDir, globalHaltFile = DEFAULT_GLOBAL_HALT_FILE } = {}) {
  const list = [globalHaltFile];
  if (stateDir) {
    list.push(path.join(path.dirname(path.resolve(stateDir)), "GLOBAL_HALT"));
    list.push(path.join(path.resolve(stateDir), "HALT"));
  }
  return [...new Set(list.map((p) => path.resolve(p)))];
}

/** Fail-closed halt probe: any `statSync` outcome other than ENOENT counts as halted. */
export function readHaltState(haltPaths = [], { fsImpl = fs } = {}) {
  const reasons = [];
  for (const p of haltPaths) {
    try {
      fsImpl.statSync(p);
      reasons.push(`${path.basename(p)}_PRESENT`);
    } catch (err) {
      if (err?.code !== "ENOENT") reasons.push(`${path.basename(p)}_UNREADABLE_${err?.code || "ERROR"}`);
    }
  }
  return { halted: reasons.length > 0, reasons };
}

export const signerLockPath = (pubkey, dir = DEFAULT_SIGNER_LOCK_DIR) => path.join(dir, `.signer_lock_sol_${pubkey}.lock`);
const pidAlive = (pid) => {
  try {
    return process.kill(pid, 0);
  } catch (err) {
    return err?.code === "EPERM";
  }
};
const readLockPid = (file) => {
  try {
    const pid = JSON.parse(fs.readFileSync(file, "utf8"))?.pid;
    return Number.isSafeInteger(pid) && pid > 0 ? pid : null;
  } catch {
    return null;
  }
};

/** Removes a dead holder's lock under the exclusive reaper lock `<lock>.reap`, only while it is still that holder's. */
function reapStaleLock(file, holder, pid, isAlive) {
  const reap = `${file}.reap`;
  const take = () => {
    try {
      fs.writeFileSync(reap, JSON.stringify({ pid }), { flag: "wx" });
      return true;
    } catch (err) {
      if (err?.code !== "EEXIST") throw err;
      return false;
    }
  };
  if (!take()) {
    const rp = readLockPid(reap);
    if (rp == null || (rp !== pid && isAlive(rp))) return false;
    fs.rmSync(reap, { force: true });
    if (!take()) return false;
  }
  try {
    if (readLockPid(file) === holder) fs.rmSync(file, { force: true });
    return true;
  } finally {
    fs.rmSync(reap, { force: true });
  }
}

/**
 * Exclusive OS lock for one Solana signing key: `state/paper/.signer_lock_sol_<pubkey>.lock`, created with an atomic
 * hard link. A live or unreadable holder refuses; a dead holder's lock is reaped under `<lock>.reap`.
 */
export function acquireSolSignerLock({ pubkey, dir = DEFAULT_SIGNER_LOCK_DIR, pid = process.pid, isAlive = pidAlive, nowFn = () => Date.now() } = {}) {
  if (!isValidPubkey(pubkey)) return { ok: false, file: null, reason: "SIGNER_LOCK_INVALID_PUBKEY", release: () => false, held: () => false };
  const file = signerLockPath(pubkey, dir);
  let held = false;
  const release = () => {
    if (!held) return false;
    held = false;
    try {
      if (readLockPid(file) === pid) fs.rmSync(file, { force: true });
      return true;
    } catch {
      return false;
    }
  };
  // W68 round 6 (Gemini P1, finding 2): still held = not released by this handle AND the lock file still names this pid
  // (a reaped or replaced lock, or an unreadable file, is not held: fail closed). The executor re-checks it right before
  // the durable SIGNED_PRE_SEND write, so a handle released mid-submit can never send.
  const isHeld = () => held && readLockPid(file) === pid;
  const refuse = (reason) => ({ ok: false, file, reason, release: () => false, held: () => false });
  try {
    fs.mkdirSync(dir, { recursive: true });
    for (let attempt = 0; attempt < 2; attempt++) {
      const tmp = `${file}.${pid}.${crypto.randomBytes(4).toString("hex")}.tmp`;
      let code = null;
      try {
        fs.writeFileSync(tmp, JSON.stringify({ pid, chain: "solana", pubkey, acquiredAtUtc: new Date(nowFn()).toISOString() }), { flag: "wx" });
        fs.linkSync(tmp, file);
      } catch (err) {
        code = err?.code || "ERROR";
      } finally {
        fs.rmSync(tmp, { force: true });
      }
      const holder = code === "EEXIST" ? readLockPid(file) : null;
      if (!code || holder === pid) {
        held = true;
        return { ok: true, file, reason: "OK", release, held: isHeld };
      }
      if (code !== "EEXIST") return refuse(`SIGNER_LOCK_UNAVAILABLE (${code})`);
      if (holder == null) return refuse("SIGNER_LOCK_CORRUPT: delete it once no process signs with this key");
      if (isAlive(holder)) return refuse(`SIGNER_LOCK_HELD: pid ${holder} already signs with this key`);
      if (!reapStaleLock(file, holder, pid, isAlive)) return refuse("SIGNER_LOCK_RACE: another process is reclaiming this lock");
    }
  } catch (err) {
    return refuse(`SIGNER_LOCK_UNAVAILABLE (${err?.code || "ERROR"})`);
  }
  return refuse("SIGNER_LOCK_RACE: another process is taking this lock");
}

/**
 * Operator SOL balance for the fleet supervisor's gas-floor watchdog. `gas_balance_base_units` (exact lamports string)
 * and `gasObservedAtMs` are emitted ONLY while the reading is fresh (<= 30 s): absent means MISSING_TELEMETRY
 * (fail closed when armed), never a false breach.
 */
export function createSolGasTelemetry({ rpc, pubkey, floorLamports = DEFAULT_SOL_GAS_FLOOR_LAMPORTS, maxAgeMs = GAS_TELEMETRY_MAX_AGE_MS, nowFn = () => Date.now() } = {}) {
  const floor = exactLamports(floorLamports, "floorLamports");
  const s = { lamports: null, at: null, error: null };
  let inflight = null;
  const fresh = (nowMs = nowFn()) => s.lamports !== null && s.at !== null && nowMs >= s.at && nowMs - s.at <= maxAgeMs;
  return {
    floorLamports: floor,
    refresh() {
      if (!inflight) {
        inflight = (async () => {
          try {
            const r = await rpc.getBalance(pubkey, "confirmed");
            s.lamports = exactLamports(r.lamports, "balance");
            s.at = nowFn();
            s.error = null;
            return true;
          } catch (err) {
            s.error = errText(err, 120);
            return false;
          }
        })().finally(() => {
          inflight = null;
        });
      }
      return inflight;
    },
    /** Fresh balance in lamports, or null. */
    lamports({ nowMs = nowFn() } = {}) {
      return fresh(nowMs) ? s.lamports : null;
    },
    fields({ nowMs = nowFn() } = {}) {
      const ok = fresh(nowMs);
      return {
        gasAsset: "SOL",
        operatorAddress: pubkey,
        gasFloorLamports: floor.toString(),
        gasFresh: ok,
        gasFloorBreached: ok ? s.lamports < floor : null,
        gasError: s.error,
        ...(ok ? { gas_balance_base_units: s.lamports.toString(), gasObservedAtMs: s.at } : {}),
      };
    },
  };
}

// -----------------------------------------------------------------------------
// Durable pre-send journal
// -----------------------------------------------------------------------------

const SIG_RE = /^[1-9A-HJ-NP-Za-km-z]{64,90}$/;

function fsyncDir(dir) {
  if (process.platform === "win32") return;
  let fd = null;
  try {
    fd = fs.openSync(dir, "r");
    fs.fsyncSync(fd);
  } catch {
    // best effort on filesystems that cannot fsync a directory
  } finally {
    if (fd !== null) fs.closeSync(fd);
  }
}

/** temp (wx, 0600) -> write -> fsync -> rename -> directory fsync (POSIX). Used by the journal and the meme ledger. */
export function writeDurableJson(file, value) {
  const dir = path.dirname(file);
  const tmp = `${file}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`;
  const text = `${JSON.stringify(value, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`;
  let fd = null;
  try {
    fd = fs.openSync(tmp, "wx", 0o600);
    fs.writeSync(fd, text, 0, "utf8");
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;
    let last = null;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        fs.renameSync(tmp, file);
        fsyncDir(dir);
        return;
      } catch (err) {
        last = err;
        if (!["EPERM", "EBUSY", "EACCES"].includes(err?.code)) throw err;
        const until = Date.now() + 15 * (attempt + 1);
        while (Date.now() < until) {
          // bounded spin for a transient Windows indexer / AV lock
        }
      }
    }
    throw last;
  } finally {
    if (fd !== null) fs.closeSync(fd);
    fs.rmSync(tmp, { force: true });
  }
}

function validEntry(e) {
  return (
    e &&
    typeof e === "object" &&
    e.schema === JOURNAL_SCHEMA &&
    typeof e.txSignature === "string" &&
    SIG_RE.test(e.txSignature) &&
    typeof e.intentKey === "string" &&
    e.intentKey.length > 0 &&
    Object.values(JOURNAL_STATES).includes(e.state) &&
    /^\d+$/.test(String(e.lastValidBlockHeight)) &&
    typeof e.txBase64 === "string" &&
    Number.isSafeInteger(e.createdAtMs)
  );
}

/**
 * One JSON file per signed transaction (`<dir>/<txSignature>.json`), written temp -> fsync -> rename (-> dir fsync)
 * BEFORE the bundle is sent. Loading refuses a corrupt or foreign file (fail closed).
 */
export function createPreSendJournal({ dir, nowFn = () => Date.now() } = {}) {
  if (!dir) throw new TypeError("journal dir is required");
  fs.mkdirSync(dir, { recursive: true });
  const entries = new Map();
  const names = fs.readdirSync(dir);
  for (const name of names) {
    if (name.endsWith(".tmp")) fs.rmSync(path.join(dir, name), { force: true }); // an interrupted write was never authoritative
  }
  for (const name of names) {
    if (!name.endsWith(".json")) continue;
    let parsed;
    try {
      parsed = JSON.parse(fs.readFileSync(path.join(dir, name), "utf8"));
    } catch {
      throw new LiveExecutionRefusal("JOURNAL_CORRUPT", name);
    }
    if (!validEntry(parsed) || `${parsed.txSignature}.json` !== name) throw new LiveExecutionRefusal("JOURNAL_CORRUPT", name);
    entries.set(parsed.txSignature, parsed);
  }
  const persist = (entry) => {
    writeDurableJson(path.join(dir, `${entry.txSignature}.json`), entry);
    entries.set(entry.txSignature, entry);
    return entry;
  };
  const update = (sig, state, extra = {}) => {
    const prev = entries.get(sig);
    if (!prev) throw new LiveExecutionRefusal("JOURNAL_ENTRY_MISSING", sig.slice(0, 16));
    if (FINAL_STATES.has(prev.state)) return prev;
    return persist({ ...prev, ...extra, state, updatedAtMs: nowFn() });
  };
  const forIntent = (intentKey) => [...entries.values()].filter((e) => e.intentKey === intentKey);
  return {
    dir,
    get: (sig) => entries.get(sig) ?? null,
    list: () => [...entries.values()],
    pending: () => [...entries.values()].filter((e) => !FINAL_STATES.has(e.state)),
    attempts: forIntent,
    recordSigned({ txSignature, intentKey, txBase64, recentBlockhash, lastValidBlockHeight, layout, reduceOnly = false, meta = {} }) {
      if (!SIG_RE.test(String(txSignature))) throw new LiveExecutionRefusal("JOURNAL_BAD_SIGNATURE");
      if (entries.has(txSignature) || fs.existsSync(path.join(dir, `${txSignature}.json`))) {
        throw new LiveExecutionRefusal("ALREADY_JOURNALED", "a journaled signature is never sent twice");
      }
      const now = nowFn();
      return persist({
        schema: JOURNAL_SCHEMA,
        txSignature,
        intentKey: String(intentKey),
        state: JOURNAL_STATES.SIGNED_PRE_SEND,
        createdAtMs: now,
        updatedAtMs: now,
        recentBlockhash,
        lastValidBlockHeight: String(lastValidBlockHeight),
        layout,
        reduceOnly: Boolean(reduceOnly),
        bundleId: null,
        endpoint: null,
        detail: null,
        txBase64,
        meta,
      });
    },
    markSent: (sig, { bundleId, endpoint }) => update(sig, JOURNAL_STATES.SENT, { bundleId, endpoint }),
    markSendUnknown: (sig, detail) => update(sig, JOURNAL_STATES.SEND_UNKNOWN, { detail }),
    markRejected: (sig, detail) => update(sig, JOURNAL_STATES.SEND_REJECTED, { detail }),
    markLanded: (sig, info = {}) => update(sig, JOURNAL_STATES.LANDED, { landed: info }),
    markFailedOnchain: (sig, info = {}) => update(sig, JOURNAL_STATES.FAILED_ONCHAIN, { failure: info }),
    markExpired: (sig, info = {}) => update(sig, JOURNAL_STATES.EXPIRED, { expired: info }),
    /**
     * I3 (lookup-first): `{ landed, possiblyLandable, attempts }` for an intent. Every non-final entry stays
     * `possiblyLandable: true` regardless of block height until `reconcile()` verifies it via
     * `getSignatureStatuses(..., { searchTransactionHistory: true })` and finalizes it to LANDED, FAILED_ONCHAIN or
     * EXPIRED. Passing `lastValidBlockHeight` only proves an unlanded tx cannot land in the future, never that it did
     * not already land.
     */
    intentStatus(intentKey) {
      const list = forIntent(intentKey);
      const landed = list.some((e) => e.state === JOURNAL_STATES.LANDED);
      const possiblyLandable = list.some((e) => !FINAL_STATES.has(e.state));
      return { landed, possiblyLandable, attempts: list.length };
    },
    recentFailedOnchain(windowMs = DAY_MS) {
      const now = nowFn();
      return [...entries.values()].filter((e) => e.state === JOURNAL_STATES.FAILED_ONCHAIN && now - (e.updatedAtMs ?? 0) <= windowMs);
    },
  };
}

// -----------------------------------------------------------------------------
// Simulation & exact account snapshots
// -----------------------------------------------------------------------------

/** `{ lamports, owner, data }` from a base64 account (null for a missing account); throws on malformed input. */
export function decodeAccountSnapshot(info, label = "account") {
  if (info === null || info === undefined) return null;
  if (typeof info !== "object" || !Array.isArray(info.data) || info.data[1] !== "base64" || typeof info.data[0] !== "string") {
    throw new RangeError(`${label} must be a base64-encoded account`);
  }
  return { lamports: exactLamports(info.lamports, `${label}.lamports`), owner: String(info.owner ?? ""), data: Buffer.from(info.data[0], "base64") };
}

/**
 * SPL token amount held by `snapshot` (0 when the account does not exist). The account must be owned by SPL Token or
 * Token-2022 and, when given, carry `mint` / `owner` exactly.
 */
export function tokenAmountOf(snapshot, { mint = null, owner = null } = {}) {
  if (snapshot === null) return 0n;
  if (![SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID].includes(snapshot.owner) || snapshot.data.length < 165) {
    throw new RangeError("not an SPL token account");
  }
  if (mint && base58Encode(snapshot.data.subarray(0, 32)) !== mint) throw new RangeError("token account mint mismatch");
  if (owner && base58Encode(snapshot.data.subarray(32, 64)) !== owner) throw new RangeError("token account owner mismatch");
  return snapshot.data.readBigUInt64LE(64);
}

/**
 * Account snapshots plus the RPC `context.slot` from the same `getMultipleAccounts` call (SOLJITO-3).
 * When `requireContextSlot` is true (default in armed production), a missing or non-integer `context.slot` fails closed.
 */
export async function readAccountSnapshotsWithContext(rpc, addresses, { commitment = "processed", requireContextSlot = false } = {}) {
  if (!addresses.length) return { snapshots: [], contextSlot: null };
  const res = await rpc.getMultipleAccounts(addresses, { encoding: "base64", commitment });
  const values = res?.value;
  if (!Array.isArray(values) || values.length !== addresses.length) throw new Error("getMultipleAccounts returned a malformed value array");
  let contextSlot = null;
  if (res?.context?.slot !== undefined && res?.context?.slot !== null) {
    try {
      contextSlot = exactLamports(res.context.slot, "preState.context.slot");
    } catch {
      throw new LiveExecutionRefusal("PRESTATE_CONTEXT_SLOT_INVALID", "getMultipleAccounts returned an invalid context.slot");
    }
  } else if (requireContextSlot) {
    throw new LiveExecutionRefusal("PRESTATE_CONTEXT_SLOT_MISSING", "getMultipleAccounts omitted context.slot");
  }
  const snapshots = values.map((v, i) => decodeAccountSnapshot(v, `pre[${i}]`));
  return { snapshots, contextSlot };
}

/** Account snapshots (defaults to `processed` to match simulation; pass `{ commitment: "confirmed" }` for post-landing reads). */
export async function readAccountSnapshots(rpc, addresses, { commitment = "processed", requireContextSlot = false } = {}) {
  const { snapshots, contextSlot } = await readAccountSnapshotsWithContext(rpc, addresses, { commitment, requireContextSlot });
  Object.defineProperty(snapshots, "contextSlot", { value: contextSlot, enumerable: false });
  return snapshots;
}

/**
 * `simulateTransaction` on the exact signed bytes: `sigVerify: true`, `replaceRecentBlockhash: false`. Requires
 * err === null, `unitsConsumed` present and <= the compute limit, no Drift in the logs, same-slot / bounded-lag
 * `minContextSlot` consistency (`SOLJITO-3`), and the post-state of every requested address.
 */
export async function simulateSignedTransaction({
  rpc,
  signed,
  simAddresses = [],
  computeUnitLimit,
  minContextSlot = null,
  preStateSlot = null,
  maxSlotLag = DEFAULT_MAX_SIM_SLOT_LAG,
  requireContextSlot = true,
}) {
  let effectivePreSlot = null;
  if (preStateSlot !== null && preStateSlot !== undefined) {
    try {
      effectivePreSlot = exactLamports(preStateSlot, "preStateSlot");
    } catch {
      return { ok: false, reason: "SIM_CONTEXT_SLOT_INVALID", detail: "preStateSlot must be an exact non-negative integer" };
    }
  }
  let effectiveMinSlot = effectivePreSlot;
  if (minContextSlot !== null && minContextSlot !== undefined) {
    try {
      effectiveMinSlot = exactLamports(minContextSlot, "minContextSlot");
    } catch {
      return { ok: false, reason: "SIM_CONTEXT_SLOT_INVALID", detail: "minContextSlot must be an exact non-negative integer" };
    }
  }
  if (effectiveMinSlot !== null && effectiveMinSlot > BigInt(Number.MAX_SAFE_INTEGER)) {
    return { ok: false, reason: "SIM_CONTEXT_SLOT_INVALID", detail: "minContextSlot exceeds safe integer" };
  }
  let lagCap = null;
  if (maxSlotLag !== null && maxSlotLag !== undefined) {
    try {
      lagCap = exactLamports(maxSlotLag, "maxSlotLag");
    } catch {
      return { ok: false, reason: "SIM_CONTEXT_SLOT_INVALID", detail: "maxSlotLag must be an exact non-negative integer" };
    }
  }
  const opts = {
    encoding: "base64",
    sigVerify: true,
    replaceRecentBlockhash: false,
    commitment: "processed",
    ...(effectiveMinSlot !== null ? { minContextSlot: Number(effectiveMinSlot) } : {}),
    ...(simAddresses.length ? { accounts: { encoding: "base64", addresses: simAddresses } } : {}),
  };
  let res;
  try {
    res = await rpc.simulateTransaction(signed.base64, opts);
  } catch (err) {
    return { ok: false, reason: "SIM_RPC_FAILED", detail: errText(err, 160) };
  }
  const v = res?.value;
  if (!v || typeof v !== "object") return { ok: false, reason: "SIM_MALFORMED" };
  if (v.err !== null) return { ok: false, reason: "SIM_ERR", detail: redactUrl(JSON.stringify(v.err ?? "missing")).slice(0, 200) };
  let simSlot = null;
  if (res?.context?.slot !== undefined && res?.context?.slot !== null) {
    try {
      simSlot = exactLamports(res.context.slot, "sim.context.slot");
    } catch {
      return { ok: false, reason: "SIM_CONTEXT_SLOT_INVALID", detail: "simulateTransaction returned an invalid context.slot" };
    }
  } else if (requireContextSlot) {
    return { ok: false, reason: "SIM_CONTEXT_SLOT_MISSING", detail: "simulateTransaction omitted context.slot" };
  }
  const anchorSlot = effectivePreSlot ?? effectiveMinSlot;
  if (simSlot !== null && anchorSlot !== null) {
    if (simSlot < anchorSlot) {
      return {
        ok: false,
        reason: "SIM_SLOT_REGRESSION",
        detail: `sim slot ${simSlot} < pre-state slot ${anchorSlot}`,
        preStateSlot: effectivePreSlot,
        simSlot,
      };
    }
    if (effectivePreSlot !== null && lagCap !== null && simSlot - effectivePreSlot > lagCap) {
      return {
        ok: false,
        reason: "SIM_SLOT_DRIFT",
        detail: `sim slot ${simSlot} drifted ${simSlot - effectivePreSlot} slots past pre-state slot ${effectivePreSlot} (max ${lagCap})`,
        preStateSlot: effectivePreSlot,
        simSlot,
      };
    }
  }
  let units;
  try {
    units = exactLamports(v.unitsConsumed, "unitsConsumed");
  } catch {
    return { ok: false, reason: "SIM_UNITS_MISSING" };
  }
  if (units > exactLamports(computeUnitLimit, "computeUnitLimit")) return { ok: false, reason: "SIM_UNITS_ABOVE_LIMIT", unitsConsumed: units };
  const logs = Array.isArray(v.logs) ? v.logs.map(String) : [];
  if (logs.some((l) => l.includes(DRIFT_PROGRAM_ID) || isBlockedProtocol(l.split(/\s+/)[1] ?? ""))) return { ok: false, reason: "SIM_DRIFT_IN_LOGS" };
  let accounts = [];
  if (simAddresses.length) {
    if (!Array.isArray(v.accounts) || v.accounts.length !== simAddresses.length) return { ok: false, reason: "SIM_ACCOUNTS_MISSING" };
    try {
      accounts = v.accounts.map((a, i) => decodeAccountSnapshot(a, `post[${i}]`));
    } catch (err) {
      return { ok: false, reason: "SIM_ACCOUNTS_MALFORMED", detail: errText(err, 120) };
    }
  }
  return { ok: true, reason: "OK", unitsConsumed: units, accounts, logCount: logs.length, preStateSlot: effectivePreSlot, simSlot, contextSlot: simSlot };
}

// -----------------------------------------------------------------------------
// Hard Line 5 gate over the built plan, before anything is signed
// -----------------------------------------------------------------------------

/** The fee payer's own dSOL token accounts (SPL Token and Token-2022 ATAs): holding dSOL needs one of them. */
export function driftStakedSolAccountsOf(payer) {
  return [SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID].map((tokenProgram) =>
    getAssociatedTokenAddress({ owner: payer, mint: DRIFT_DSOL_MINT, tokenProgram }),
  );
}

/**
 * Where a built plan touches Drift or Drift's staked SOL, or null when it is clean. Runs on the composed instructions
 * before they are signed, so it sees what the string checks on program ids and account keys cannot:
 *   - the dSOL mint (or the Drift program id) as raw bytes inside instruction data;
 *   - either key in any program id, instruction account or label (same rule as `isBlockedProtocol`);
 *   - the payer's own dSOL token account, which a swap into dSOL writes without ever naming the mint.
 *
 * Lookup tables. A transaction can only load a table entry whose index it references, and here the message is compiled
 * from `instructions`: an entry is referenced exactly when an instruction names it as an account. So:
 *   - a table KEY that is blocked, and a Drift PROGRAM id entry anywhere in a table, refuse the plan (strict on the whole
 *     table: a table listing the Drift program was built for Drift routes, and the signer applies the same rule);
 *   - the dSOL MINT as a table entry refuses the plan only when it is referenced, which the instruction walk has already
 *     reported by the time the tables are looked at. A shared Jupiter / Sanctum table that merely lists the mint of every
 *     LST it serves does not make a JitoSOL swap a dSOL trade;
 *   - the payer's own dSOL token account in a table still refuses it (no shared table lists a private account).
 */
export function findDriftInLivePlan({ payer = null, instructions = [], addressLookupTables = [], labels = [], dsolAccounts = null } = {}) {
  const tables = Array.isArray(addressLookupTables)
    ? addressLookupTables.map((t) =>
        Array.isArray(t?.addresses) && t.addresses.includes(DRIFT_DSOL_MINT)
          ? { ...t, addresses: t.addresses.map((a) => (a === DRIFT_DSOL_MINT ? null : a)) } // index-preserving: paths stay exact
          : t,
      )
    : addressLookupTables;
  // One walk, in this order: labels and instructions first, so a referenced dSOL mint is reported before any table.
  const named = findBlockedProtocolPath({ labels, instructions, addressLookupTables: tables });
  if (named !== null) return named;
  const own = dsolAccounts ?? (payer ? driftStakedSolAccountsOf(payer) : []);
  if (!own.length) return null;
  for (const [i, ix] of (Array.isArray(instructions) ? instructions : []).entries()) {
    const keys = Array.isArray(ix?.keys) ? ix.keys : Array.isArray(ix?.accounts) ? ix.accounts : [];
    for (const [j, k] of keys.entries()) if (own.includes(k?.pubkey)) return `instructions[${i}].keys[${j}] (payer's dSOL token account)`;
  }
  for (const [i, t] of (Array.isArray(addressLookupTables) ? addressLookupTables : []).entries()) {
    for (const [j, a] of (Array.isArray(t?.addresses) ? t.addresses : []).entries()) {
      if (own.includes(a)) return `addressLookupTables[${i}].addresses[${j}] (payer's dSOL token account)`;
    }
  }
  return null;
}

// -----------------------------------------------------------------------------
// Hard Line 5 gate over the accounts the signed transaction reads and writes
// -----------------------------------------------------------------------------

const TOKEN_PROGRAM_IDS = Object.freeze([SPL_TOKEN_PROGRAM_ID, SPL_TOKEN_2022_PROGRAM_ID]);

/**
 * The two mint fields of each two-token pool state the bot trades through, by owning program. Offsets are the ones the
 * bot's own decoders read in `live_pool_snapshot_writer.mjs` (`decodeWhirlpool`, `decodeRaydiumPoolState`,
 * `decodeLbPair`); a unit test pins the two together. A Map, so a program id is an own-key lookup.
 */
export const POOL_STATE_MINT_OFFSETS = new Map([
  [ORCA_WHIRLPOOL_PROGRAM_ID, Object.freeze([101, 181])], // Whirlpool.token_mint_a, token_mint_b
  [RAYDIUM_CLMM_PROGRAM_ID, Object.freeze([73, 105])], // PoolState.token_mint_0, token_mint_1
  [METEORA_DLMM_PROGRAM_ID, Object.freeze([88, 120])], // LbPair.token_x_mint, token_y_mint
]);

/**
 * Why one pre-state or simulated account means the transaction touches Drift or moves dSOL, or null. Exact tests only:
 *   1. the account's own address is the Drift program or the dSOL mint (a mint account is caught here, by address);
 *   2. the account is OWNED by the Drift program;
 *   3. the account is owned by SPL Token or Token-2022 and its mint field, bytes 0..32 of a token account, is the dSOL
 *      mint. A swap, deposit, withdrawal or liquidation that moves dSOL must write a dSOL token account (the payer's, a
 *      pool vault, a reserve supply), so this is the test for "this transaction moves dSOL". A mint account cannot match
 *      by accident: its first four bytes are a COption tag (0 or 1), which the dSOL mint's bytes are not;
 *   4. the account is a two-token pool state of a program in `POOL_STATE_MINT_OFFSETS` and one of its two mint fields, at
 *      that layout's exact offset, is the dSOL mint. Redundant with (3) for a swap (the pool's dSOL vault is written);
 *      kept because it reads a named field of a known layout, not because the bytes occur somewhere.
 *
 * Deliberately NOT done: a search for the 32 bytes anywhere in another program's account data. A multi-asset state
 * account (Sanctum Infinity's LST state list, a router config, a token registry) legitimately stores the dSOL mint next
 * to every other mint it supports, and a transaction that writes it for a JitoSOL swap moves no dSOL.
 */
export function driftExposureOfAccount(address, snapshot) {
  if (isBlockedProtocol(address)) return "its address is the Drift program or the dSOL mint";
  if (!snapshot) return null;
  if (isBlockedProtocol(snapshot.owner)) return "it is owned by the Drift program";
  const data = snapshot.data;
  if (!Buffer.isBuffer(data)) return "its data is not readable bytes"; // never produced by decodeAccountSnapshot: fail closed
  const mintAt = (offset) => data.length >= offset + 32 && isDriftStakedSol(data.subarray(offset, offset + 32));
  if (TOKEN_PROGRAM_IDS.includes(snapshot.owner)) return mintAt(0) ? "it is a dSOL token account (mint field)" : null;
  const offsets = POOL_STATE_MINT_OFFSETS.get(snapshot.owner);
  return offsets !== undefined && offsets.some(mintAt) ? "it is a pool whose token mint is dSOL" : null;
}

/** First account of `snapshots` (aligned with `addresses`) that `driftExposureOfAccount` refuses, as a short text; or null. */
export function findDriftInAccounts(addresses, snapshots) {
  for (let i = 0; i < snapshots.length; i += 1) {
    const why = driftExposureOfAccount(addresses[i] ?? null, snapshots[i]);
    if (why !== null) return `account ${String(addresses[i] ?? `#${i}`)}: ${why}`;
  }
  return null;
}

// -----------------------------------------------------------------------------
// The live bundle executor
// -----------------------------------------------------------------------------

function sha256Hex(s) {
  return crypto.createHash("sha256").update(String(s)).digest("hex");
}

/** Stable intent key: sha256 of the ordered parts (strategy, trigger, market, side ...). */
export function makeIntentKey(...parts) {
  return sha256Hex(parts.map((p) => String(p ?? "")).join("|"));
}

/**
 * The live pipeline. `submit()` runs, in order: halts (reduce-only exits pass) -> journal lookup first (I3) -> pending
 * cap -> on-chain-failure latch -> fresh gas >= floor + spend -> fresh blockhash with margin -> build -> Hard Line 5
 * plan gate (`findDriftInLivePlan`: Drift / dSOL in keys, lookup tables, labels, instruction data, the payer's dSOL
 * token account) -> signer Drift guard + atomic layout + sign -> journal re-check -> pre-state -> Hard Line 5 account
 * gate (`findDriftInAccounts`: a Drift-owned account, a dSOL token account or vault, a dSOL pool) -> simulate (sigVerify)
 * -> the same account gate on the simulated accounts -> caller guard -> halts + expiry re-check -> durable SIGNED_PRE_SEND ->
 * sendBundle -> SENT / SEND_REJECTED / SEND_UNKNOWN. Nothing is retried here.
 */
export function createLiveBundleExecutor({
  armed,
  signer,
  signerLock,
  rpc,
  blockEngine,
  journal,
  haltPaths = [],
  gas,
  blockhashSource,
  tipAccounts = JITO_TIP_ACCOUNTS,
  nowFn = () => Date.now(),
  minBlockHeightMargin = DEFAULT_MIN_BLOCK_HEIGHT_MARGIN,
  maxPendingBundles = DEFAULT_MAX_PENDING_BUNDLES,
  requireContextSlot = true,
  maxSimSlotLag = DEFAULT_MAX_SIM_SLOT_LAG,
  pickTipAccount = null,
  onEvent = null,
  onLanded = null,
  onFailedOnchain = null,
  checkRiskGate = null,
} = {}) {
  if (armed !== true) throw new LiveExecutionRefusal("DISARMED", "the live executor exists only when armed");
  if (!signer || typeof signer.sign !== "function" || !isValidPubkey(signer.publicKey)) throw new LiveExecutionRefusal("SIGNER_MISSING");
  if (!signerLock?.ok) throw new LiveExecutionRefusal("SIGNER_LOCK_NOT_HELD");
  for (const [name, dep] of Object.entries({ rpc, blockEngine, journal, gas, blockhashSource })) {
    if (!dep) throw new LiveExecutionRefusal("DEPENDENCY_MISSING", name);
  }
  const verifiedTips = tipAccounts.filter((a) => JITO_TIP_ACCOUNTS.includes(a));
  if (!verifiedTips.length) throw new LiveExecutionRefusal("NO_VERIFIED_TIP_ACCOUNTS");
  const margin = BigInt(minBlockHeightMargin);
  const stats = { submitted: 0, refused: 0, sent: 0, rejected: 0, unknown: 0, landed: 0, failedOnchain: 0, expired: 0, broadcastsAttempted: 0 };
  const lastRefusals = [];
  const emit = (type, payload) => {
    if (typeof onEvent !== "function") return;
    try {
      onEvent(type, payload);
    } catch {
      // observers never break the pipeline
    }
  };
  const refuse = (stage, reason, extra = {}) => {
    stats.refused += 1;
    const row = { ok: false, stage, reason: String(reason).slice(0, 200), ...extra };
    lastRefusals.unshift({ atMs: nowFn(), stage, reason: row.reason });
    lastRefusals.length = Math.min(lastRefusals.length, 8);
    emit("LIVE_REFUSED", row);
    return row;
  };
  const chooseTip = () => (typeof pickTipAccount === "function" ? pickTipAccount(verifiedTips) : verifiedTips[crypto.randomInt(verifiedTips.length)]);
  const payerDsolAccounts = driftStakedSolAccountsOf(signer.publicKey); // derived once: the signer never changes

  async function freshBlockhash() {
    let bh = blockhashSource.getBlockhash();
    if (!bh.ok && typeof blockhashSource.refreshBlockhash === "function") {
      await blockhashSource.refreshBlockhash();
      bh = blockhashSource.getBlockhash();
    }
    return bh;
  }

  // Single-flight promise queue serializing every submit() and reconcile() so concurrent callers never interleave
  // intentStatus() checks, signing, pre-send journaling, sendBundle(), or reconciliation transitions.
  let queueTail = Promise.resolve();
  function serialize(fn) {
    const run = queueTail.then(fn, fn);
    queueTail = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  async function submitImpl({
    intentKey,
    layout,
    buildInstructions,
    simAddresses = [],
    guard,
    reduceOnly = false,
    allowRetry = true,
    requiredLamports = 0n,
    labels = [],
    meta = {},
  } = {}) {
    stats.submitted += 1;
    if (typeof intentKey !== "string" || !intentKey) return refuse("input", "INTENT_KEY_MISSING");
    if (typeof buildInstructions !== "function" || typeof guard !== "function") return refuse("input", "BUILD_OR_GUARD_MISSING");

    const halts = readHaltState(haltPaths);
    if (halts.halted && !reduceOnly) return refuse("halt", "HALTED", { halts: halts.reasons });

    const bh = await freshBlockhash();
    if (!bh.ok) return refuse("blockhash", `BLOCKHASH_${String(bh.reason).replace(/^BLOCKHASH_/, "")}`);
    const lastValid = BigInt(bh.lastValidBlockHeight);
    const current = BigInt(bh.currentBlockHeight);
    if (lastValid - current < margin) return refuse("blockhash", "BLOCKHASH_EXPIRY_MARGIN", { remainingBlocks: (lastValid - current).toString() });

    const intent = journal.intentStatus(intentKey);
    if (intent.landed) return refuse("journal", "INTENT_ALREADY_LANDED");
    if (intent.possiblyLandable) return refuse("journal", "INTENT_IN_FLIGHT");
    if (intent.attempts > 0 && !allowRetry) return refuse("journal", "INTENT_NOT_RETRYABLE");
    if (!reduceOnly && journal.pending().length >= maxPendingBundles) return refuse("journal", "MAX_PENDING_BUNDLES");
    if (!reduceOnly && journal.recentFailedOnchain().length > 0) {
      return refuse("journal", "ONCHAIN_FAILURE_LATCHED");
    }
    if (!reduceOnly && typeof checkRiskGate === "function") {
      const gate = checkRiskGate();
      if (!gate?.ok) return refuse("risk_latch", gate?.reason ?? "SOL_LIVE_LOSS_LATCHED");
    }

    let balance = gas.lamports();
    if (balance === null) {
      await gas.refresh();
      balance = gas.lamports();
    }
    if (balance === null) return refuse("gas", "GAS_TELEMETRY_STALE");
    const need = BigInt(requiredLamports) + (reduceOnly ? 0n : gas.floorLamports);
    if (balance < need) return refuse("gas", "GAS_BELOW_FLOOR", { balanceLamports: balance.toString(), requiredLamports: need.toString() });

    let plan;
    let signed;
    try {
      plan = await buildInstructions({ payer: signer.publicKey, recentBlockhash: bh.blockhash, tipAccount: chooseTip() });
      const planLabels = [...labels, ...(plan.labels ?? [])];
      // Hard Line 5, before the key is used: nothing naming Drift or dSOL (text, raw bytes, or the payer's dSOL account)
      // is handed to the signer.
      const driftAt = findDriftInLivePlan({
        instructions: plan.instructions,
        addressLookupTables: plan.addressLookupTables ?? [],
        labels: planLabels,
        dsolAccounts: payerDsolAccounts,
      });
      if (driftAt !== null) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL (Hard Line 5) found in ${driftAt}`);
      signed = buildSignedV0Transaction({
        signer,
        instructions: plan.instructions,
        recentBlockhash: bh.blockhash,
        addressLookupTables: plan.addressLookupTables ?? [],
        layout,
        expectedTip: plan.expectedTip ?? null,
        labels: planLabels,
        maxPriorityFeeLamports: plan.maxPriorityFeeLamports,
      });
    } catch (err) {
      const code = err instanceof SolanaSignerError ? err.code : err?.code ?? "BUILD_FAILED";
      return refuse("build", code, { detail: errText(err, 160) });
    }
    if (bytesTouchDrift(Buffer.from(signed.base64, "base64"))) {
      return refuse("build", "BLOCKED_PROTOCOL_DRIFT", { detail: "Drift / dSOL key bytes in the serialized transaction", txSignature: signed.txSignature });
    }
    if (journal.get(signed.txSignature)) return refuse("journal", "ALREADY_JOURNALED");

    const addresses = [...new Set([signer.publicKey, ...simAddresses])];
    let pre;
    let preStateSlot = null;
    try {
      const snap = await readAccountSnapshotsWithContext(rpc, addresses, { commitment: "processed", requireContextSlot });
      pre = snap.snapshots;
      preStateSlot = snap.contextSlot;
    } catch (err) {
      const code = err instanceof LiveExecutionRefusal ? err.code : "PRESTATE_READ_FAILED";
      return refuse("prestate", code, { detail: errText(err, 160) });
    }
    const driftInPre = findDriftInAccounts(addresses, pre);
    if (driftInPre !== null) return refuse("prestate", "BLOCKED_PROTOCOL_DRIFT", { detail: driftInPre, txSignature: signed.txSignature });
    const sim = await simulateSignedTransaction({
      rpc,
      signed,
      simAddresses: addresses,
      computeUnitLimit: signed.analysis.computeUnitLimit,
      minContextSlot: preStateSlot,
      preStateSlot,
      maxSlotLag: maxSimSlotLag,
      requireContextSlot,
    });
    if (!sim.ok) return refuse("simulate", sim.reason, { detail: sim.detail ?? null, txSignature: signed.txSignature });
    const driftInPost = findDriftInAccounts(addresses, sim.accounts);
    if (driftInPost !== null) return refuse("simulate", "BLOCKED_PROTOCOL_DRIFT", { detail: driftInPost, txSignature: signed.txSignature });
    let verdict;
    try {
      verdict = guard({ addresses, pre, post: sim.accounts, signed, plan, sim, preStateSlot, simSlot: sim.simSlot ?? null });
    } catch (err) {
      verdict = { ok: false, reason: `GUARD_THREW: ${errText(err, 120)}` };
    }
    if (!verdict?.ok) return refuse("guard", verdict?.reason ?? "GUARD_FAILED", { txSignature: signed.txSignature });

    const haltsAgain = readHaltState(haltPaths);
    if (haltsAgain.halted && !reduceOnly) return refuse("halt", "HALTED", { halts: haltsAgain.reasons });
    const bhAgain = blockhashSource.getBlockhash();
    if (!bhAgain.ok || lastValid - BigInt(bhAgain.currentBlockHeight) < margin / 2n) return refuse("blockhash", "BLOCKHASH_EXPIRED_BEFORE_SEND");

    // Synchronous pre-write re-check (zero awaits between here and journal.recordSigned).
    const intentAgain = journal.intentStatus(intentKey);
    if (intentAgain.landed) return refuse("journal", "INTENT_ALREADY_LANDED");
    if (intentAgain.possiblyLandable) return refuse("journal", "INTENT_IN_FLIGHT");
    if (intentAgain.attempts > 0 && !allowRetry) return refuse("journal", "INTENT_NOT_RETRYABLE");
    if (!reduceOnly && journal.pending().length >= maxPendingBundles) return refuse("journal", "MAX_PENDING_BUNDLES");
    if (!reduceOnly && journal.recentFailedOnchain().length > 0) {
      return refuse("journal", "ONCHAIN_FAILURE_LATCHED");
    }
    if (!reduceOnly && typeof checkRiskGate === "function") {
      const gateAgain = checkRiskGate();
      if (!gateAgain?.ok) return refuse("risk_latch", gateAgain?.reason ?? "SOL_LIVE_LOSS_LATCHED");
    }
    if (journal.get(signed.txSignature)) return refuse("journal", "ALREADY_JOURNALED");
    // W68 round 6 (Gemini P1, finding 2): the signer lock may have been released while this submit awaited its pre-state /
    // simulation (shutdown); a replacement process may already sign with this key. Re-check it synchronously right
    // before the durable SIGNED_PRE_SEND write (zero awaits from here to sendBundle's request): not held => never sent.
    if (typeof signerLock.held === "function" && !signerLock.held()) return refuse("lock", "SIGNER_LOCK_NOT_HELD", { txSignature: signed.txSignature });
    try {
      assertJitoBackrunBundle([signed.base64], { ourFeePayer: signer.publicKey });
    } catch (err) {
      return refuse("bundle_order", err?.code ?? "BUNDLE_ORDER_REFUSED", { txSignature: signed.txSignature });
    }

    try {
      journal.recordSigned({
        txSignature: signed.txSignature,
        intentKey,
        txBase64: signed.base64,
        recentBlockhash: signed.recentBlockhash,
        lastValidBlockHeight: lastValid,
        layout,
        reduceOnly,
        meta: {
          ...meta,
          guard: verdict.summary ?? null,
          unitsConsumed: sim.unitsConsumed.toString(),
          tipLamports: signed.analysis.tipLamports.toString(),
          ...(preStateSlot !== null ? { preStateSlot: preStateSlot.toString() } : {}),
          ...(sim.simSlot !== null && sim.simSlot !== undefined ? { simSlot: sim.simSlot.toString() } : {}),
        },
      });
    } catch (err) {
      return refuse("journal", err?.code ?? "JOURNAL_WRITE_FAILED", { detail: errText(err, 120) });
    }

    stats.broadcastsAttempted += 1;
    let sent;
    try {
      sent = await blockEngine.sendBundle([signed.base64], { ourSigner: signer.publicKey });
    } catch (err) {
      // a LiveExecutionRefusal is thrown before any I/O: definitely not sent
      sent = { status: err instanceof LiveExecutionRefusal ? "REJECTED" : "UNKNOWN", detail: errText(err, 160) };
    }
    if (sent.status === "SENT") {
      journal.markSent(signed.txSignature, { bundleId: sent.bundleId, endpoint: sent.endpoint });
      stats.sent += 1;
    } else if (sent.status === "REJECTED") {
      journal.markRejected(signed.txSignature, sent.detail ?? null);
      stats.rejected += 1;
    } else {
      journal.markSendUnknown(signed.txSignature, sent.detail ?? null);
      stats.unknown += 1;
    }
    const row = {
      ok: sent.status === "SENT",
      stage: "send",
      status: journal.get(signed.txSignature).state,
      reason: sent.status === "SENT" ? "OK" : sent.detail ?? sent.status,
      txSignature: signed.txSignature,
      bundleId: sent.bundleId ?? null,
      guard: verdict.summary ?? null,
    };
    emit("LIVE_BUNDLE", row);
    return row;
  }

  /** Lookup-first reconciliation of every non-final entry. Never resends. */
  async function reconcileImpl() {
    const pending = journal.pending().slice(0, 256); // getSignatureStatuses takes at most 256 signatures per call
    const out = { checked: pending.length, landed: 0, failedOnchain: 0, expired: 0, stillPending: 0, error: null };
    if (!pending.length) return out;
    let finalizedHeight = null;
    try {
      finalizedHeight = await rpc.getBlockHeight("finalized");
    } catch (err) {
      out.error = errText(err, 120);
    }
    let statuses = [];
    try {
      const res = await rpc.getSignatureStatuses(pending.map((e) => e.txSignature), { searchTransactionHistory: true });
      if (!Array.isArray(res?.value) || res.value.length !== pending.length) {
        throw new Error("getSignatureStatuses returned a malformed value array");
      }
      statuses = res.value;
    } catch (err) {
      out.error = errText(err, 120);
      out.stillPending = pending.length;
      return out;
    }
    const bundleView = new Map();
    const unresolvedSent = pending.filter((e, i) => !statuses[i] && e.bundleId).slice(0, 5);
    if (unresolvedSent.length) {
      try {
        const rows = await blockEngine.getBundleStatuses(unresolvedSent.map((e) => e.bundleId));
        for (const row of rows) if (row && typeof row.bundle_id === "string") bundleView.set(row.bundle_id, row);
      } catch {
        // signature statuses stay the source of truth
      }
    }
    pending.forEach((entry, i) => {
      const st = statuses[i];
      const bundle = entry.bundleId ? bundleView.get(entry.bundleId) : null;
      if (st && typeof st === "object") {
        // Only supermajority-confirmed ("confirmed" / "finalized") statuses may finalize journal state; "processed"
        // slots carry fork/orphan risk and stay pending until confirmed or dropped past finalized expiry.
        if (!["confirmed", "finalized"].includes(st.confirmationStatus)) {
          out.stillPending += 1;
          return;
        }
        if (st.err === null || st.err === undefined) {
          const updated = journal.markLanded(entry.txSignature, { slot: String(st.slot ?? ""), confirmationStatus: st.confirmationStatus, source: "signature_status" });
          stats.landed += 1;
          out.landed += 1;
          emit("LIVE_LANDED", { txSignature: entry.txSignature, intentKey: entry.intentKey });
          if (typeof onLanded === "function") {
            try {
              onLanded(updated);
            } catch {
              // settlement observers run outside the reconcile critical path
            }
          }
        } else {
          const updated = journal.markFailedOnchain(entry.txSignature, { slot: String(st.slot ?? ""), confirmationStatus: st.confirmationStatus, err: redactUrl(JSON.stringify(st.err)).slice(0, 160) });
          stats.failedOnchain += 1;
          out.failedOnchain += 1;
          emit("LIVE_FAILED_ONCHAIN", { txSignature: entry.txSignature, intentKey: entry.intentKey });
          if (typeof onFailedOnchain === "function") {
            try {
              onFailedOnchain(updated);
            } catch {
              // the latch in submit() still holds
            }
          }
        }
        return;
      }
      if (bundle && bundle.err && Object.hasOwn(bundle.err, "Ok") && ["confirmed", "finalized"].includes(bundle.confirmation_status)) {
        const updated = journal.markLanded(entry.txSignature, { slot: String(bundle.slot ?? ""), confirmationStatus: bundle.confirmation_status, source: "bundle_status" });
        stats.landed += 1;
        out.landed += 1;
        emit("LIVE_LANDED", { txSignature: entry.txSignature, intentKey: entry.intentKey });
        if (typeof onLanded === "function") {
          try {
            onLanded(updated);
          } catch {
            // settlement observers run outside the reconcile critical path
          }
        }
        return;
      }
      if (finalizedHeight !== null && finalizedHeight > BigInt(entry.lastValidBlockHeight)) {
        journal.markExpired(entry.txSignature, { finalizedBlockHeight: finalizedHeight.toString() });
        stats.expired += 1;
        out.expired += 1;
        emit("LIVE_EXPIRED", { txSignature: entry.txSignature, intentKey: entry.intentKey });
        return;
      }
      out.stillPending += 1;
    });
    return out;
  }

  const submit = (args) => serialize(() => submitImpl(args));
  const reconcile = () => serialize(() => reconcileImpl());

  return {
    payer: signer.publicKey,
    verifiedTipAccounts: verifiedTips,
    submit,
    reconcile,
    status() {
      const list = journal.list();
      const count = (s) => list.filter((e) => e.state === s).length;
      return {
        schema: BROADCASTER_SCHEMA,
        liveBroadcastCapable: LIVE_EXECUTOR_BROADCAST_CAPABLE,
        payer: signer.publicKey,
        signerLock: signerLock.ok ? "HELD" : "NOT_HELD",
        stats: { ...stats },
        journal: {
          total: list.length,
          pending: journal.pending().length,
          landed: count(JOURNAL_STATES.LANDED),
          expired: count(JOURNAL_STATES.EXPIRED),
          failedOnchain: count(JOURNAL_STATES.FAILED_ONCHAIN),
          rejected: count(JOURNAL_STATES.SEND_REJECTED),
        },
        lastRefusals: lastRefusals.slice(0, 5),
      };
    },
  };
}

// -----------------------------------------------------------------------------
// Armed preflight
// -----------------------------------------------------------------------------

/**
 * Network half of the armed preflight (key + lock are checked by the caller first): no halts, Solana mainnet genesis,
 * fresh balance >= floor, a fresh blockhash with margin, and at least one Block Engine tip account that is also a
 * public mainnet tip account. Returns `{ ok, problems, tipAccounts, balanceLamports }`; never throws.
 */
export async function runArmedNetworkPreflight({
  rpc,
  blockEngine,
  gas,
  blockhashSource,
  haltPaths = [],
  minBlockHeightMargin = DEFAULT_MIN_BLOCK_HEIGHT_MARGIN,
  requireMainnetGenesis = true,
}) {
  const problems = [];
  const halts = readHaltState(haltPaths);
  if (halts.halted) problems.push(`HALTED (${halts.reasons.join(", ")})`);
  if (requireMainnetGenesis) {
    try {
      const g = await rpc.getGenesisHash();
      if (g !== SOLANA_MAINNET_GENESIS_HASH) problems.push("GENESIS_NOT_MAINNET: the RPC is not Solana mainnet-beta");
    } catch (err) {
      problems.push(`GENESIS_UNREADABLE (${errText(err, 100)})`);
    }
  }
  await gas.refresh();
  const balance = gas.lamports();
  if (balance === null) problems.push("GAS_TELEMETRY_UNREAD: SOL balance could not be read fresh");
  else if (balance < gas.floorLamports) problems.push(`GAS_BELOW_FLOOR: ${balance} < ${gas.floorLamports} lamports`);
  try {
    if (typeof blockhashSource.refreshBlockhash === "function") await blockhashSource.refreshBlockhash();
  } catch {
    // reported by the read below
  }
  const bh = blockhashSource.getBlockhash();
  if (!bh.ok) problems.push(`BLOCKHASH_NOT_FRESH (${bh.reason})`);
  else if (BigInt(bh.lastValidBlockHeight) - BigInt(bh.currentBlockHeight) < BigInt(minBlockHeightMargin)) problems.push("BLOCKHASH_EXPIRY_MARGIN");
  let tipAccounts = [];
  try {
    const engineTips = await blockEngine.getTipAccounts();
    tipAccounts = JITO_TIP_ACCOUNTS.filter((a) => engineTips.includes(a));
    if (!tipAccounts.length) problems.push("TIP_ACCOUNTS_UNVERIFIED: the Block Engine returned no public mainnet tip account");
  } catch (err) {
    problems.push(`TIP_ACCOUNTS_UNREADABLE (${errText(err, 100)})`);
  }
  return { ok: problems.length === 0, problems, tipAccounts, balanceLamports: balance };
}
