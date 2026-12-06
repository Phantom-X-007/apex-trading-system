/**
 * APEX Wave 27 PR-6 — Jupiter v6 Instruction Guard, Read-Only $1 Canary Cap, Local-vs-External
 * Quote Parity & Monotonic Latest-Event Latency / 30-Minute Shadow Benchmark Go/No-Go Gate.
 *
 * Pure Lane A, STRICTLY READ-ONLY and DISARMED:
 *   - ZERO external runtime dependencies (Node 22 ESM built-ins + global `fetch` + `./sol_rpc_safety.mjs`).
 *   - ZERO keys: nothing here reads, derives, signs with or transmits a wallet / private key.
 *   - Every network helper calls `enforceDisarmedMode()` first (SOL_JITO_LIVE_ARMED must be "0"),
 *     sends HTTP GET only, and uses `redirect: "error"` so a redirect can never bounce an API key
 *     to another host.
 *   - Nothing is signed, simulated-with-keys or broadcast. `broadcastsAttempted` is always 0.
 *   - Drift is excluded fail-closed everywhere a program id, pool id, label or account is seen.
 *   - Reports contain no URLs, API keys or secrets (all text passes through `redactUrl`).
 *
 * Clean-room design note: the discriminator guard, the $1 canary derivation, the parity method and
 * the benchmark-gate criteria are re-implemented from public behaviour descriptions; no source
 * text was copied from any reference repository.
 */

import crypto from "node:crypto";
import { Buffer } from "node:buffer";

import {
  BlockedProtocolError,
  LAMPORTS_PER_SOL,
  assertProtocolAllowed,
  enforceDisarmedMode,
  errText,
  formatLamportsAsSol,
  isBlockedProtocol,
  redactUrl,
  sleep,
  toStrictBigInt,
} from "./sol_rpc_safety.mjs";

// -----------------------------------------------------------------------------
// Constants
// -----------------------------------------------------------------------------

export const READ_ONLY_CANARY_MODULE = true;

export const JUPITER_V6_PROGRAM_ID = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4";
export const JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v1/quote";
export const USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v";
export const WSOL_MINT = "So11111111111111111111111111111111111111112";
export const ONE_USDC_ATOMIC = 1_000_000n;

export const JUPITER_DEX_LABELS = Object.freeze({
  Orca: "Whirlpool",
  Raydium: "Raydium CLMM",
  Meteora: "Meteora DLMM",
});

export const BENCHMARK_GATE_SCHEMA = "apex.sol_jito.benchmark_gate.v1";
export const QUOTE_PARITY_SCHEMA = "apex.sol_jito.quote_parity.v1";
/** Decimal megabytes (the stricter reading of "500 MB"). */
export const MAX_PEAK_RSS_BYTES = 500_000_000;
export const MIN_QUEUE_DEPTH_SAMPLES = 3;
/** Anything above this in a *monotonic* field is an epoch wall-clock stamp in disguise. */
export const MONOTONIC_STAMP_MAX_MS = 1e12;

const MAX_RESPONSE_CHARS = 1_000_000;
const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;
const API_KEY_RE = /^[\x21-\x7e]{1,256}$/;
const ATOMIC_STRING_RE = /^(?:0|[1-9]\d{0,38})$/;
const MAX_SAFE_BIGINT = BigInt(Number.MAX_SAFE_INTEGER);

// -----------------------------------------------------------------------------
// Jupiter v6 route-instruction guard
// -----------------------------------------------------------------------------

function anchorDiscriminator(name) {
  return Buffer.from(crypto.createHash("sha256").update(name).digest().subarray(0, 8));
}

/** Anchor 8-byte discriminators (`sha256("global:<name>")[0..8]`) of all four v6 route entrypoints. */
export const JUPITER_ROUTE_DISCRIMINATORS = Object.freeze({
  route: anchorDiscriminator("global:route"),
  shared_accounts_route: anchorDiscriminator("global:shared_accounts_route"),
  route_v2: anchorDiscriminator("global:route_v2"),
  route_with_token_ledger: anchorDiscriminator("global:route_with_token_ledger"),
});

const DISCRIMINATOR_NAME_BY_HEX = new Map(
  Object.entries(JUPITER_ROUTE_DISCRIMINATORS).map(([name, buf]) => [buf.toString("hex"), name]),
);

export class JupiterGuardError extends Error {
  constructor(code, detail = "") {
    super(`Jupiter v6 swap instruction rejected (${code})${detail ? `: ${redactUrl(detail).slice(0, 120)}` : ""}`);
    this.name = "JupiterGuardError";
    this.code = `JUP_GUARD_${code}`;
    this.reason = code;
  }
}

function decodeInstructionData(data) {
  if (data instanceof Uint8Array) return Buffer.from(data);
  if (typeof data !== "string" || data.length === 0 || data.length > 4096) {
    throw new JupiterGuardError("DATA_MALFORMED", "instruction data must be a bounded base64 string");
  }
  if (data.length % 4 !== 0 || !BASE64_RE.test(data)) {
    throw new JupiterGuardError("DATA_MALFORMED", "instruction data is not canonical base64");
  }
  const buf = Buffer.from(data, "base64");
  if (buf.toString("base64") !== data) {
    throw new JupiterGuardError("DATA_MALFORMED", "instruction data base64 is not canonical");
  }
  return buf;
}

function strictQuoteAmount(value, label) {
  if (typeof value === "string" && !ATOMIC_STRING_RE.test(value)) {
    throw new JupiterGuardError("QUOTE_AMOUNT_INVALID", `${label} is not an atomic integer string`);
  }
  try {
    return toStrictBigInt(value, label, { min: 0n });
  } catch {
    throw new JupiterGuardError("QUOTE_AMOUNT_INVALID", `${label} is not an exact non-negative integer`);
  }
}

/**
 * Jupiter v6 `Swap` enum variants a route plan may carry here: Borsh u8 tag -> name and the per-byte maximum of its
 * fixed payload (a bool or `Side` is <= 1; `None` is 0). Only the venues this bot routes (Raydium AMM / CLMM / CPMM,
 * Orca Whirlpool, Phoenix, Meteora DLMM); `WhirlpoolSwapV2` only with `remaining_accounts_info: None`. Any other tag
 * cannot be sized without guessing, so it refuses.
 */
export const JUPITER_SWAP_VARIANTS = Object.freeze({
  7: Object.freeze({ name: "Raydium", payloadMax: Object.freeze([]) }),
  17: Object.freeze({ name: "Whirlpool", payloadMax: Object.freeze([1]) }),
  26: Object.freeze({ name: "RaydiumClmm", payloadMax: Object.freeze([]) }),
  28: Object.freeze({ name: "Phoenix", payloadMax: Object.freeze([1]) }),
  38: Object.freeze({ name: "MeteoraDlmm", payloadMax: Object.freeze([]) }),
  40: Object.freeze({ name: "RaydiumClmmV2", payloadMax: Object.freeze([]) }),
  46: Object.freeze({ name: "RaydiumCP", payloadMax: Object.freeze([]) }),
  47: Object.freeze({ name: "WhirlpoolSwapV2", payloadMax: Object.freeze([1, 0]) }),
  // SanctumSV2 { src_lst_value_calc_accs: u8, dst_lst_value_calc_accs: u8, src_lst_index: u32, dst_lst_index: u32 } (10 fixed bytes)
  135: Object.freeze({ name: "SanctumSV2", payloadMax: Object.freeze([255, 255, 255, 255, 255, 255, 255, 255, 255, 255]) }),
  // PumpSwap V4 buy/sell (each 1 Borsh bool) — verified against Jupiter on-chain IDL C88XWfp26heEmDkmfSzeXP7Fd7GQJ2j9dDTUsyiZbUTa
  193: Object.freeze({ name: "PumpSwapBuyV4", payloadMax: Object.freeze([1]) }),
  194: Object.freeze({ name: "PumpSwapSellV4", payloadMax: Object.freeze([1]) }),
});
export const MAX_JUPITER_ROUTE_STEPS = 16;

/**
 * Parses a Jupiter v6 `route` / `shared_accounts_route` payload FROM THE FRONT, in Anchor's order:
 * `disc(8) | [id u8, shared only] | route_plan Vec<RoutePlanStep> (u32 len; each: swap tag + payload | percent u8 |
 * input_index u8 | output_index u8) | in_amount u64 | quoted_out_amount u64 | slippage_bps u16 | platform_fee_bps u8`.
 * The parse must end exactly at the payload's end: Anchor ignores trailing bytes, so a fake tail appended after the
 * real one would otherwise be read here while the program reads the real one. Throws `JupiterGuardError`.
 */
export function decodeJupiterRouteArgs(payload) {
  if (!Buffer.isBuffer(payload) || payload.length < 8 + 4 + 19) {
    throw new JupiterGuardError("PAYLOAD_TOO_SHORT", "route payload shorter than its fixed layout");
  }
  const entrypoint = DISCRIMINATOR_NAME_BY_HEX.get(payload.subarray(0, 8).toString("hex"));
  if (entrypoint !== "route" && entrypoint !== "shared_accounts_route") {
    throw new JupiterGuardError("ROUTE_ENTRYPOINT_UNSUPPORTED", String(entrypoint ?? "unknown"));
  }
  let off = 8;
  const need = (n) => {
    if (off + n > payload.length) throw new JupiterGuardError("PAYLOAD_TOO_SHORT", "route payload truncated");
  };
  let id = null;
  if (entrypoint === "shared_accounts_route") {
    need(1);
    id = payload[off];
    off += 1;
  }
  need(4);
  const routePlanLength = payload.readUInt32LE(off);
  off += 4;
  if (routePlanLength < 1 || routePlanLength > MAX_JUPITER_ROUTE_STEPS) {
    throw new JupiterGuardError("ROUTE_PLAN_UNVERIFIABLE", `route plan has ${routePlanLength} steps`);
  }
  const routePlan = [];
  for (let i = 0; i < routePlanLength; i += 1) {
    need(1);
    const variant = JUPITER_SWAP_VARIANTS[payload[off]];
    if (!variant) throw new JupiterGuardError("ROUTE_VARIANT_UNSUPPORTED", `swap variant ${payload[off]} is not allow-listed`);
    off += 1;
    need(variant.payloadMax.length + 3);
    variant.payloadMax.forEach((max, j) => {
      if (payload[off + j] > max) throw new JupiterGuardError("ROUTE_PLAN_UNVERIFIABLE", `${variant.name} payload byte ${j} out of range`);
    });
    off += variant.payloadMax.length;
    routePlan.push({ swap: variant.name, percent: payload[off], inputIndex: payload[off + 1], outputIndex: payload[off + 2] });
    off += 3;
  }
  need(19);
  const fields = {
    entrypoint,
    id,
    routePlanLength,
    routePlan,
    inAmount: payload.readBigUInt64LE(off),
    quotedOutAmount: payload.readBigUInt64LE(off + 8),
    slippageBps: BigInt(payload.readUInt16LE(off + 16)),
    platformFeeBps: BigInt(payload[off + 18]),
  };
  if (off + 19 !== payload.length) throw new JupiterGuardError("ROUTE_TRAILING_BYTES", `${payload.length - off - 19} bytes after the route args`);
  return fields;
}

/** The `route` guard fields (`routePlanLength`, `inAmount`, `quotedOutAmount`, `slippageBps`, `platformFeeBps`). */
export function decodeJupiterRouteGuardFields(payload) {
  return decodeJupiterRouteArgs(payload);
}

/**
 * Validates a Jupiter v6 swap instruction BEFORE it may enter any unsigned simulation transaction.
 * Throws (fail-closed) on any deviation; never returns a "soft" failure.
 *
 *  1. Drift is blocked on the program id, every account, every route leg's ammKey / label.
 *  2. The program id must be exactly JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4.
 *  3. The selected pool (`routePlan[0].swapInfo.ammKey`) must be among the instruction accounts.
 *  4. The first 8 bytes must equal one of the four Anchor discriminators
 *     (`route`, `shared_accounts_route`, `route_v2`, `route_with_token_ledger`).
 *  5. For `global:route` the payload is parsed from the front (`decodeJupiterRouteArgs`: allow-listed swap
 *     variants, no trailing bytes) and verified BYTE-EXACT against the quote: route-plan length,
 *     `inAmount`, `outAmount`, `slippageBps` and `platformFeeBps === 0`. The other three entrypoints
 *     are accepted on discriminator alone (`payloadGuard: "DISCRIMINATOR_ONLY"`) because their
 *     payload layouts are not byte-asserted here.
 *
 * @param {{ programId: string, accounts: {pubkey: string}[], data: string|Uint8Array }} swapIx
 * @param {{ inAmount: string, outAmount: string, routePlan: object[], platformFee?: object|null }} quoteResponse
 * @param {bigint|number|string} slippageBps
 */
export function validateJupiterV6SwapInstruction(
  swapIx,
  quoteResponse,
  slippageBps,
  { requireAllLegs = false, requireSingleLeg = true } = {},
) {
  if (!swapIx || typeof swapIx !== "object") {
    throw new JupiterGuardError("INSTRUCTION_MALFORMED", "swap instruction missing");
  }
  if (!quoteResponse || typeof quoteResponse !== "object") {
    throw new JupiterGuardError("QUOTE_MALFORMED", "quote response missing");
  }
  const accounts = swapIx.accounts;
  const legs = quoteResponse.routePlan;
  if (!Array.isArray(accounts) || accounts.length === 0) {
    throw new JupiterGuardError("INSTRUCTION_MALFORMED", "instruction accounts missing");
  }
  if (!Array.isArray(legs) || legs.length === 0) {
    throw new JupiterGuardError("QUOTE_MALFORMED", "quote routePlan missing");
  }

  // 1. Drift exclusion (fail-closed, before any other judgement).
  assertProtocolAllowed(swapIx.programId, "jupiter.swapInstruction.programId");
  const accountKeys = new Set();
  for (const account of accounts) {
    const pubkey = account?.pubkey;
    if (typeof pubkey !== "string" || pubkey.length === 0) {
      throw new JupiterGuardError("INSTRUCTION_MALFORMED", "account pubkey missing");
    }
    assertProtocolAllowed(pubkey, "jupiter.swapInstruction.account");
    accountKeys.add(pubkey);
  }
  for (const leg of legs) {
    assertProtocolAllowed(leg?.swapInfo?.ammKey, "jupiter.quote.ammKey");
    assertProtocolAllowed(leg?.swapInfo?.label, "jupiter.quote.label");
  }

  // 2. Exact program id.
  if (swapIx.programId !== JUPITER_V6_PROGRAM_ID) {
    throw new JupiterGuardError("UNEXPECTED_PROGRAM", `programId ${String(swapIx.programId).slice(0, 12)}`);
  }

  // 3. Selected pool presence.
  const selectedPool = legs[0]?.swapInfo?.ammKey;
  if (typeof selectedPool !== "string" || !accountKeys.has(selectedPool)) {
    throw new JupiterGuardError("SELECTED_POOL_MISSING", "selected ammKey is not an instruction account");
  }
  if (requireAllLegs) {
    for (const leg of legs) {
      if (!accountKeys.has(leg?.swapInfo?.ammKey)) {
        throw new JupiterGuardError("LEG_POOL_MISSING", "a route leg ammKey is not an instruction account");
      }
    }
  }
  if (requireSingleLeg && legs.length !== 1) {
    throw new JupiterGuardError("MULTI_LEG_ROUTE", `routePlan has ${legs.length} legs`);
  }

  // Quote-level fee must be absent (the instruction guard below pins the on-chain fee to 0 too).
  const quotedFeeBps = quoteResponse.platformFee?.feeBps;
  if (quotedFeeBps !== undefined && quotedFeeBps !== null && Number(quotedFeeBps) !== 0) {
    throw new JupiterGuardError("PLATFORM_FEE_NONZERO", "quote carries a platform fee");
  }

  // 4. Discriminator.
  const payload = decodeInstructionData(swapIx.data);
  if (payload.length <= 8) {
    throw new JupiterGuardError("PAYLOAD_TOO_SHORT", "instruction data has no body");
  }
  const discriminatorHex = payload.subarray(0, 8).toString("hex");
  const discriminatorName = DISCRIMINATOR_NAME_BY_HEX.get(discriminatorHex);
  if (!discriminatorName) {
    throw new JupiterGuardError("UNKNOWN_DISCRIMINATOR", discriminatorHex);
  }

  // 5. Byte-exact payload guard for `global:route`.
  let payloadGuard = "DISCRIMINATOR_ONLY";
  if (discriminatorName === "route") {
    let slip;
    try {
      slip = toStrictBigInt(slippageBps, "slippageBps", { min: 0n, max: 10_000n });
    } catch {
      throw new JupiterGuardError("SLIPPAGE_INVALID", "slippageBps must be an integer in [0, 10000]");
    }
    const quotedIn = strictQuoteAmount(quoteResponse.inAmount, "quote.inAmount");
    const quotedOut = strictQuoteAmount(quoteResponse.outAmount, "quote.outAmount");
    const fields = decodeJupiterRouteGuardFields(payload);
    if (fields.routePlanLength !== legs.length) {
      throw new JupiterGuardError("ROUTE_PLAN_LENGTH_MISMATCH", `payload ${fields.routePlanLength} vs quote ${legs.length}`);
    }
    if (fields.inAmount !== quotedIn) {
      throw new JupiterGuardError("IN_AMOUNT_MISMATCH", "instruction inAmount differs from quote");
    }
    if (fields.quotedOutAmount !== quotedOut) {
      throw new JupiterGuardError("OUT_AMOUNT_MISMATCH", "instruction outAmount differs from quote");
    }
    if (fields.slippageBps !== slip) {
      throw new JupiterGuardError("SLIPPAGE_MISMATCH", "instruction slippageBps differs from expected");
    }
    if (fields.platformFeeBps !== 0n) {
      throw new JupiterGuardError("PLATFORM_FEE_NONZERO", "instruction platformFeeBps must be 0");
    }
    payloadGuard = "BYTE_EXACT";
  }

  return {
    ok: true,
    discriminatorName,
    discriminatorHex,
    payloadGuard,
    programId: swapIx.programId,
    selectedPool,
    legCount: legs.length,
    payloadBytes: payload.length,
  };
}

/** Non-throwing wrapper: `{ ok: false, code, reason }` on ANY failure (still fail-closed). */
export function checkJupiterV6SwapInstruction(swapIx, quoteResponse, slippageBps, options) {
  try {
    return validateJupiterV6SwapInstruction(swapIx, quoteResponse, slippageBps, options);
  } catch (err) {
    return {
      ok: false,
      code: err?.code ?? "JUP_GUARD_UNEXPECTED",
      reason: err instanceof BlockedProtocolError ? "BLOCKED_PROTOCOL_DRIFT" : err?.reason ?? "UNEXPECTED",
      detail: errText(err, 160),
    };
  }
}

// -----------------------------------------------------------------------------
// Read-only HTTP helper (GET only, redirect: "error", bounded body, secrets never echoed)
// -----------------------------------------------------------------------------

function assertApiKey(apiKey) {
  if (apiKey === undefined || apiKey === null || apiKey === "") return undefined;
  if (typeof apiKey !== "string" || !API_KEY_RE.test(apiKey)) {
    throw new TypeError("apiKey must be a printable ASCII string without whitespace");
  }
  return apiKey;
}

class ReadOnlyHttpError extends Error {
  constructor(httpStatus) {
    super(`jupiter_http_${httpStatus}`);
    this.name = "ReadOnlyHttpError";
    this.httpStatus = httpStatus;
  }
}

async function readOnlyJsonGet(fetchImpl, url, { apiKey, timeoutMs }) {
  const key = assertApiKey(apiKey);
  const headers = { accept: "application/json", ...(key ? { "x-api-key": key } : {}) };
  let res;
  try {
    res = await fetchImpl(url, {
      method: "GET",
      redirect: "error",
      signal: AbortSignal.timeout(timeoutMs),
      headers,
    });
  } catch (err) {
    throw new Error(`jupiter_request_failed: ${errText(err, 140)}`);
  }
  if (!res || typeof res.ok !== "boolean") throw new Error("jupiter_response_malformed");
  if (!res.ok) throw new ReadOnlyHttpError(Number(res.status) || 0);
  let text;
  try {
    text = await res.text();
  } catch (err) {
    throw new Error(`jupiter_body_failed: ${errText(err, 140)}`);
  }
  if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) {
    throw new Error("jupiter_body_too_large_or_invalid");
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new Error("jupiter_body_not_json");
  }
}

function requireFetch(fetchImpl) {
  if (typeof fetchImpl !== "function") {
    throw new TypeError("fetchImpl (global fetch) is required");
  }
  return fetchImpl;
}

// -----------------------------------------------------------------------------
// $1 canary cap
// -----------------------------------------------------------------------------

/**
 * Derives a conservative `$1` canary cap, in exact lamports, from a fresh 1-USDC -> WSOL quote.
 * The cap is the quote's `otherAmountThreshold` (worst-case WSOL out), never the optimistic
 * `outAmount`. Read-only: one HTTP GET, `redirect: "error"`, no signing, no broadcast, no keys.
 *
 * @returns {Promise<{ readOnly: true, capLamports: bigint, capSol: string, quotedOutLamports: bigint,
 *   slippageBps: bigint, broadcastsAttempted: 0, signed: false }>}
 */
export async function computeOneUsdcCanaryCap({
  fetchImpl = globalThis.fetch,
  apiKey,
  env = process.env,
  timeoutMs = 7_000,
  slippageBps = 10n,
  maxCapLamports = LAMPORTS_PER_SOL,
} = {}) {
  enforceDisarmedMode(env);
  requireFetch(fetchImpl);
  const slip = toStrictBigInt(slippageBps, "slippageBps", { min: 0n, max: 10_000n });
  const ceiling = toStrictBigInt(maxCapLamports, "maxCapLamports", { min: 1n });

  const params = new URLSearchParams({
    inputMint: USDC_MINT,
    outputMint: WSOL_MINT,
    amount: ONE_USDC_ATOMIC.toString(),
    slippageBps: slip.toString(),
    swapMode: "ExactIn",
  });
  const quote = await readOnlyJsonGet(fetchImpl, `${JUPITER_QUOTE_URL}?${params}`, { apiKey, timeoutMs });

  if (!quote || typeof quote !== "object") {
    throw new Error("canary quote malformed");
  }
  if (quote.inputMint !== USDC_MINT || quote.outputMint !== WSOL_MINT) {
    throw new Error("canary quote mint mismatch (expected USDC -> WSOL)");
  }
  if (quote.swapMode !== undefined && quote.swapMode !== "ExactIn") {
    throw new Error("canary quote swapMode must be ExactIn");
  }
  const inAmount = toAtomic(quote.inAmount, "quote.inAmount");
  if (inAmount !== ONE_USDC_ATOMIC) {
    throw new Error("canary quote inAmount is not exactly 1 USDC");
  }
  const threshold = toAtomic(quote.otherAmountThreshold, "quote.otherAmountThreshold");
  const outAmount = toAtomic(quote.outAmount, "quote.outAmount");
  if (threshold < 1n || threshold > MAX_SAFE_BIGINT) {
    throw new Error("canary cap is not a positive safe integer");
  }
  if (threshold > outAmount) {
    throw new Error("canary threshold exceeds quoted output");
  }
  if (threshold > ceiling) {
    throw new Error("canary cap implausibly large for $1; refusing");
  }
  for (const leg of Array.isArray(quote.routePlan) ? quote.routePlan : []) {
    assertProtocolAllowed(leg?.swapInfo?.ammKey, "canary.quote.ammKey");
    assertProtocolAllowed(leg?.swapInfo?.label, "canary.quote.label");
  }

  return {
    readOnly: true,
    capLamports: threshold,
    capSol: formatLamportsAsSol(threshold),
    quotedOutLamports: outAmount,
    slippageBps: slip,
    inAmountUsdcAtomic: ONE_USDC_ATOMIC,
    broadcastsAttempted: 0,
    signed: false,
    note: "Read-only cap derivation. Any signing or broadcast requires separate explicit owner approval.",
  };
}

function toAtomic(value, label) {
  if (typeof value === "string" && !ATOMIC_STRING_RE.test(value)) {
    throw new Error(`${label} is not an atomic integer string`);
  }
  if (typeof value !== "string" && typeof value !== "bigint" && typeof value !== "number") {
    throw new Error(`${label} is missing`);
  }
  return toStrictBigInt(value, label, { min: 0n });
}

// -----------------------------------------------------------------------------
// Local-vs-external single-pool quote parity
// -----------------------------------------------------------------------------

/**
 * Builds an external quoter that asks Jupiter for a DIRECT, single-pool, zero-slippage quote
 * (`onlyDirectRoutes=true`, `slippageBps=0`) so the answer is comparable to a local exact quote.
 * Rate-limited, GET-only, `redirect: "error"`.
 */
export function createJupiterExternalQuoter({
  fetchImpl = globalThis.fetch,
  apiKey,
  env = process.env,
  timeoutMs = 10_000,
  requestIntervalMs,
  sleepImpl = sleep,
  nowFn = () => Date.now(),
} = {}) {
  enforceDisarmedMode(env);
  requireFetch(fetchImpl);
  assertApiKey(apiKey);
  const interval = requestIntervalMs ?? (apiKey ? 1_050 : 2_100);
  let lastStart = 0;
  return async function externalQuoter(request) {
    enforceDisarmedMode(env);
    const wait = lastStart + interval - nowFn();
    if (wait > 0) await sleepImpl(wait);
    lastStart = nowFn();
    const params = new URLSearchParams({
      inputMint: request.inputMint,
      outputMint: request.outputMint,
      amount: request.amountIn.toString(),
      slippageBps: "0",
      onlyDirectRoutes: "true",
      maxAccounts: "20",
    });
    // Own keys only: a venue named "constructor" / "toString" must not put `function Object() { ... }` into the query.
    const dex = Object.hasOwn(JUPITER_DEX_LABELS, request.venue) ? JUPITER_DEX_LABELS[request.venue] : null;
    if (typeof dex === "string" && dex) params.set("dexes", dex);
    return readOnlyJsonGet(fetchImpl, `${JUPITER_QUOTE_URL}?${params}`, { apiKey, timeoutMs });
  };
}

function absBigInt(value) {
  return value < 0n ? -value : value;
}

function pushResult(report, result) {
  report.results.push(result);
  report.byStatus[result.status] = (report.byStatus[result.status] ?? 0) + 1;
}

/**
 * Compares LOCAL exact quotes against EXTERNAL single-pool quotes for each pool.
 *
 * `pools`: `[{ id, venue?, from, to, amountIn }]`.
 * `localQuoter(request)` -> exact BigInt output or null. `externalQuoter(request)` -> a Jupiter-style
 * quote `{ outAmount, routePlan: [{ swapInfo: { ammKey } }], ... }` or null. Each `request` carries
 * `onlyDirectRoutes: true` and `slippageBps: 0`.
 *
 * A pool counts as `EXACT_MATCH` only when the external quote is a SINGLE leg through exactly that
 * pool and its `outAmount` equals the local output to the lamport. Everything else is reported with
 * an explicit status; nothing is hidden and no URL / secret can appear in the report.
 */
export async function runLocalVsExternalQuoteParity({
  pools,
  localQuoter,
  externalQuoter,
  maxPools = 100,
  env = process.env,
} = {}) {
  enforceDisarmedMode(env);
  if (!Array.isArray(pools)) throw new TypeError("pools must be an array");
  if (typeof localQuoter !== "function") throw new TypeError("localQuoter must be a function");
  if (typeof externalQuoter !== "function") throw new TypeError("externalQuoter must be a function");
  const limit = Math.max(1, Math.min(100, Number.isSafeInteger(maxPools) ? maxPools : 100));
  const subset = pools.slice(0, limit);

  const report = {
    schema: QUOTE_PARITY_SCHEMA,
    readOnly: true,
    broadcastsAttempted: 0,
    poolsSupplied: pools.length,
    tested: 0,
    truncated: pools.length > subset.length,
    exactMatch: 0,
    mismatches: 0,
    unverified: 0,
    parityOk: false,
    maxAbsDiffLamports: 0n,
    byStatus: {},
    results: [],
  };

  for (const pool of subset) {
    report.tested += 1;
    const poolId = typeof pool?.id === "string" ? pool.id.slice(0, 64) : "<invalid>";
    const base = { poolId, venue: typeof pool?.venue === "string" ? pool.venue.slice(0, 32) : null };

    let request;
    try {
      if (!pool || typeof pool !== "object") throw new TypeError("pool must be an object");
      for (const field of [pool.id, pool.venue, pool.from, pool.to]) {
        if (isBlockedProtocol(field)) throw new BlockedProtocolError(field, "parity.pool");
      }
      if (typeof pool.id !== "string" || !pool.id || typeof pool.from !== "string" || typeof pool.to !== "string") {
        throw new TypeError("pool needs string id/from/to");
      }
      request = Object.freeze({
        poolId: pool.id,
        venue: pool.venue,
        inputMint: pool.from,
        outputMint: pool.to,
        amountIn: toStrictBigInt(pool.amountIn, "amountIn", { min: 1n }),
        onlyDirectRoutes: true,
        slippageBps: 0,
      });
    } catch (err) {
      const blocked = err instanceof BlockedProtocolError;
      pushResult(report, {
        ...base,
        status: blocked ? "BLOCKED_PROTOCOL_DRIFT" : "INVALID_POOL_INPUT",
        reason: errText(err, 120),
      });
      report.unverified += 1;
      continue;
    }

    let localOut;
    try {
      localOut = await localQuoter(request);
    } catch (err) {
      const blocked = err instanceof BlockedProtocolError;
      pushResult(report, {
        ...base,
        amountIn: request.amountIn,
        status: blocked ? "BLOCKED_PROTOCOL_DRIFT" : "LOCAL_QUOTE_MISSING",
        reason: errText(err, 120),
      });
      report.unverified += 1;
      continue;
    }
    if (typeof localOut !== "bigint" || localOut <= 0n) {
      pushResult(report, {
        ...base,
        amountIn: request.amountIn,
        status: "LOCAL_QUOTE_MISSING",
        reason: "local quoter returned no positive exact quote",
      });
      report.unverified += 1;
      continue;
    }

    let external;
    try {
      external = await externalQuoter(request);
    } catch (err) {
      const blocked = err instanceof BlockedProtocolError;
      pushResult(report, {
        ...base,
        amountIn: request.amountIn,
        localOut,
        status: blocked ? "BLOCKED_PROTOCOL_DRIFT" : "EXTERNAL_QUOTE_FAILED",
        reason: errText(err, 120),
      });
      report.unverified += 1;
      continue;
    }

    const leg = external?.routePlan?.length === 1 ? external.routePlan[0]?.swapInfo : null;
    if (!leg || leg.ammKey !== request.poolId) {
      pushResult(report, {
        ...base,
        amountIn: request.amountIn,
        localOut,
        status: "NO_EXACT_POOL_QUOTE",
        reason: "external quote is not a single leg through the requested pool",
      });
      report.unverified += 1;
      continue;
    }
    if (isBlockedProtocol(leg.ammKey) || isBlockedProtocol(leg.label)) {
      pushResult(report, { ...base, amountIn: request.amountIn, localOut, status: "BLOCKED_PROTOCOL_DRIFT", reason: "drift leg" });
      report.unverified += 1;
      continue;
    }

    let externalOut;
    try {
      if (external.inputMint !== undefined && external.inputMint !== request.inputMint) throw new Error("input mint mismatch");
      if (external.outputMint !== undefined && external.outputMint !== request.outputMint) throw new Error("output mint mismatch");
      if (external.inAmount !== undefined && toStrictBigInt(external.inAmount, "inAmount", { min: 0n }) !== request.amountIn) {
        throw new Error("inAmount mismatch");
      }
      externalOut = toStrictBigInt(external.outAmount, "outAmount", { min: 0n });
    } catch (err) {
      pushResult(report, {
        ...base,
        amountIn: request.amountIn,
        localOut,
        status: "EXTERNAL_QUOTE_FAILED",
        reason: errText(err, 120),
      });
      report.unverified += 1;
      continue;
    }

    const diffLamports = localOut - externalOut;
    const exact = diffLamports === 0n;
    if (exact) report.exactMatch += 1;
    else report.mismatches += 1;
    const abs = absBigInt(diffLamports);
    if (abs > report.maxAbsDiffLamports) report.maxAbsDiffLamports = abs;
    pushResult(report, {
      ...base,
      amountIn: request.amountIn,
      localOut,
      externalOut,
      diffLamports,
      status: exact ? "EXACT_MATCH" : "OUTPUT_MISMATCH",
    });
  }

  report.parityOk = report.exactMatch >= 1 && report.mismatches === 0;
  return report;
}

// -----------------------------------------------------------------------------
// Monotonic latest-event latency separation
// -----------------------------------------------------------------------------

function finiteNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

/**
 * Splits one route observation into INDEPENDENT latency components, all measured on a single
 * monotonic clock from the route's LATEST local account event (never the first pending one):
 *
 *   decisionLatencyMs        = decision      - latestLocalEvent
 *   queueWaitMs              = calcStart     - latestLocalEvent
 *   calcMs                   = calcEnd       - calcStart
 *   latestPoolSnapshotAgeMs  = decision      - poolSnapshotInserted   (local cache-entry age, NOT chain age)
 *
 * Provider `createdAt` is a DIFFERENT clock: it is reported only as an `uncalibrated`,
 * possibly-negative delivery estimate and can never influence the gate.
 */
export function computeLatestEventLatencies(obs) {
  if (!obs || typeof obs !== "object") return { ok: false, reason: "OBSERVATION_MISSING" };
  const monotonicFields = [
    "latestLocalEventMonoMs",
    "calcStartMonoMs",
    "calcEndMonoMs",
    "decisionMonoMs",
    "poolSnapshotInsertedMonoMs",
  ];
  for (const field of monotonicFields) {
    if (!finiteNumber(obs[field]) || obs[field] < 0) return { ok: false, reason: `MISSING_${field}` };
    if (obs[field] > MONOTONIC_STAMP_MAX_MS) return { ok: false, reason: "WALL_CLOCK_IN_MONOTONIC_FIELD" };
  }
  if (
    !(obs.latestLocalEventMonoMs <= obs.calcStartMonoMs) ||
    !(obs.calcStartMonoMs <= obs.calcEndMonoMs) ||
    !(obs.calcEndMonoMs <= obs.decisionMonoMs) ||
    !(obs.poolSnapshotInsertedMonoMs <= obs.decisionMonoMs)
  ) {
    return { ok: false, reason: "NON_MONOTONIC_ORDER" };
  }
  const uncalibrated =
    finiteNumber(obs.providerCreatedAtWallMs) && finiteNumber(obs.localReceiptWallMs)
      ? {
          calibrated: false,
          usedForGate: false,
          providerDeliveryEstimateMs: obs.localReceiptWallMs - obs.providerCreatedAtWallMs,
        }
      : null;
  return {
    ok: true,
    decisionLatencyMs: obs.decisionMonoMs - obs.latestLocalEventMonoMs,
    queueWaitMs: obs.calcStartMonoMs - obs.latestLocalEventMonoMs,
    calcMs: obs.calcEndMonoMs - obs.calcStartMonoMs,
    latestPoolSnapshotAgeMs: obs.decisionMonoMs - obs.poolSnapshotInsertedMonoMs,
    uncalibrated,
  };
}

/** Nearest-rank percentile over an ascending-sorted array. */
export function nearestRankPercentile(sortedAscending, p) {
  if (!Array.isArray(sortedAscending) || sortedAscending.length === 0) return null;
  const rank = Math.max(1, Math.ceil((p / 100) * sortedAscending.length));
  return sortedAscending[Math.min(sortedAscending.length, rank) - 1];
}

function distribution(values) {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  return {
    count: sorted.length,
    min: sorted[0],
    p50: nearestRankPercentile(sorted, 50),
    p95: nearestRankPercentile(sorted, 95),
    max: sorted[sorted.length - 1],
  };
}

export function summarizeLatencyObservations(observations) {
  const list = Array.isArray(observations) ? observations : [];
  const decision = [];
  const queue = [];
  const calc = [];
  const snapshotAge = [];
  const providerEstimates = [];
  const invalidReasons = {};
  let invalid = 0;
  for (const obs of list) {
    const r = computeLatestEventLatencies(obs);
    if (!r.ok) {
      invalid += 1;
      invalidReasons[r.reason] = (invalidReasons[r.reason] ?? 0) + 1;
      continue;
    }
    decision.push(r.decisionLatencyMs);
    queue.push(r.queueWaitMs);
    calc.push(r.calcMs);
    snapshotAge.push(r.latestPoolSnapshotAgeMs);
    if (r.uncalibrated) providerEstimates.push(r.uncalibrated.providerDeliveryEstimateMs);
  }
  return {
    clock: "MONOTONIC_LATEST_LOCAL_EVENT",
    observed: list.length,
    valid: decision.length,
    invalid,
    invalidReasons,
    decisionLatencyMs: distribution(decision),
    queueWaitMs: distribution(queue),
    calcMs: distribution(calc),
    latestPoolSnapshotAgeMs: distribution(snapshotAge),
    uncalibratedProviderDelivery: {
      calibrated: false,
      usedForGate: false,
      negativeSamples: providerEstimates.filter((v) => v < 0).length,
      estimateMs: distribution(providerEstimates),
    },
  };
}

// -----------------------------------------------------------------------------
// 30-minute shadow benchmark Go / No-Go gate
// -----------------------------------------------------------------------------

/**
 * Exact least-squares slope SIGN of queue depth over time, using BigInt integer arithmetic so a
 * perfectly flat queue is never mis-signed by float noise. Returns `{ ok, nonPositive, slopePerMinute, ... }`.
 */
export function queueDepthSlope(samples, { minSamples = MIN_QUEUE_DEPTH_SAMPLES } = {}) {
  if (!Array.isArray(samples) || samples.length < minSamples) {
    return { ok: false, reason: "INSUFFICIENT_QUEUE_SAMPLES", sampleCount: Array.isArray(samples) ? samples.length : 0 };
  }
  let n = 0n;
  let sumT = 0n;
  let sumD = 0n;
  let sumTD = 0n;
  let sumTT = 0n;
  let maxDepth = 0;
  for (const sample of samples) {
    if (
      !sample ||
      !finiteNumber(sample.tMonoMs) ||
      sample.tMonoMs < 0 ||
      !Number.isSafeInteger(sample.depth) ||
      sample.depth < 0
    ) {
      return { ok: false, reason: "INVALID_QUEUE_SAMPLE", sampleCount: samples.length };
    }
    const t = BigInt(Math.round(sample.tMonoMs));
    const d = BigInt(sample.depth);
    n += 1n;
    sumT += t;
    sumD += d;
    sumTD += t * d;
    sumTT += t * t;
    if (sample.depth > maxDepth) maxDepth = sample.depth;
  }
  const denominator = n * sumTT - sumT * sumT;
  if (denominator <= 0n) return { ok: false, reason: "DEGENERATE_QUEUE_TIMESTAMPS", sampleCount: samples.length };
  const numerator = n * sumTD - sumT * sumD;
  return {
    ok: true,
    nonPositive: numerator <= 0n,
    slopePerMinute: (Number(numerator) / Number(denominator)) * 60_000,
    sampleCount: samples.length,
    firstDepth: samples[0].depth,
    lastDepth: samples[samples.length - 1].depth,
    maxDepth,
  };
}

function gateCheck(id, pass, observed, threshold, reason) {
  return { id, pass: pass === true, observed, threshold, reason: pass === true ? "OK" : reason };
}

/**
 * Strict Go / No-Go for starting the 30-minute read-only shadow benchmark. EVERY check must pass
 * (missing or malformed evidence is a failure, never a pass):
 *
 *   1. QUEUE_DEPTH_SLOPE_NON_POSITIVE  — exact LS slope of queue depth over time `<= 0`.
 *   2. QUOTE_PARITY_ZERO_MISMATCHES    — `mismatches === 0` AND at least one exact comparison.
 *   3. STALE_RESULT_DISCARD_ACTIVE     — `staleResultDiscardActive === true`.
 *   4. PEAK_RSS_BELOW_LIMIT            — `peakRssBytes < 500 MB`.
 *   5. NO_BROADCAST_NO_SIGNING         — `broadcastsAttempted === 0` (and no signed txs if reported).
 *
 * Latency is summarised on the monotonic latest-event clock for the report only; provider
 * `createdAt` estimates are isolated and can never move the decision.
 *
 * @param {{ queueDepthSamples, quoteParity: {exactMatch, mismatches}, staleResultDiscardActive,
 *   peakRssBytes, broadcastsAttempted, transactionsSigned?, latencyObservations? }} metrics
 */
export function evaluateThirtyMinBenchmarkGate(
  metrics,
  { minQueueSamples = MIN_QUEUE_DEPTH_SAMPLES, maxPeakRssBytes = MAX_PEAK_RSS_BYTES } = {},
) {
  const m = metrics && typeof metrics === "object" ? metrics : {};
  const checks = [];

  // 1. queue-depth slope
  const slope = queueDepthSlope(m.queueDepthSamples, { minSamples: minQueueSamples });
  checks.push(
    gateCheck(
      "QUEUE_DEPTH_SLOPE_NON_POSITIVE",
      slope.ok && slope.nonPositive,
      slope.ok
        ? {
            slopePerMinute: slope.slopePerMinute,
            samples: slope.sampleCount,
            firstDepth: slope.firstDepth,
            lastDepth: slope.lastDepth,
            maxDepth: slope.maxDepth,
          }
        : { samples: slope.sampleCount },
      "slope <= 0",
      slope.ok ? "QUEUE_DEPTH_GROWING" : slope.reason,
    ),
  );

  // 2. exact quote parity
  const parity = m.quoteParity;
  const mismatchesOk = Number.isSafeInteger(parity?.mismatches) && parity.mismatches >= 0;
  const matchOk = Number.isSafeInteger(parity?.exactMatch) && parity.exactMatch >= 0;
  checks.push(
    gateCheck(
      "QUOTE_PARITY_ZERO_MISMATCHES",
      mismatchesOk && matchOk && parity.mismatches === 0 && parity.exactMatch >= 1,
      { exactMatch: matchOk ? parity.exactMatch : null, mismatches: mismatchesOk ? parity.mismatches : null },
      "mismatches === 0 and exactMatch >= 1",
      !mismatchesOk || !matchOk ? "PARITY_EVIDENCE_MISSING" : parity.mismatches !== 0 ? "QUOTE_PARITY_MISMATCH" : "NO_PARITY_SAMPLES",
    ),
  );

  // 3. stale-result discard
  checks.push(
    gateCheck(
      "STALE_RESULT_DISCARD_ACTIVE",
      m.staleResultDiscardActive === true,
      m.staleResultDiscardActive === true,
      "=== true",
      "STALE_RESULT_DISCARD_NOT_CONFIRMED",
    ),
  );

  // 4. peak RSS
  const rss = m.peakRssBytes;
  const rssValid = finiteNumber(rss) && rss >= 0;
  checks.push(
    gateCheck(
      "PEAK_RSS_BELOW_LIMIT",
      rssValid && rss < maxPeakRssBytes,
      rssValid ? rss : null,
      `< ${maxPeakRssBytes} bytes`,
      rssValid ? "PEAK_RSS_AT_OR_ABOVE_LIMIT" : "PEAK_RSS_MISSING",
    ),
  );

  // 5. no broadcast / no signing
  const sent = m.broadcastsAttempted;
  const sentOk = sent === 0 || sent === 0n;
  const signedReported = m.transactionsSigned !== undefined;
  const signedOk = !signedReported || m.transactionsSigned === 0 || m.transactionsSigned === 0n;
  checks.push(
    gateCheck(
      "NO_BROADCAST_NO_SIGNING",
      sentOk && signedOk,
      { broadcastsAttempted: typeof sent === "bigint" ? sent.toString() : sent ?? null, transactionsSigned: signedReported ? m.transactionsSigned : "NOT_REPORTED" },
      "broadcastsAttempted === 0",
      sentOk ? "TRANSACTIONS_SIGNED" : "BROADCASTS_ATTEMPTED_OR_UNKNOWN",
    ),
  );

  const failedChecks = checks.filter((c) => !c.pass).map((c) => c.id);
  const go = failedChecks.length === 0;
  const latency = Array.isArray(m.latencyObservations)
    ? summarizeLatencyObservations(m.latencyObservations)
    : null;

  return {
    schema: BENCHMARK_GATE_SCHEMA,
    gate: "30_MIN_SHADOW_BENCHMARK",
    decision: go ? "GO" : "NO_GO",
    go,
    checks,
    failedChecks,
    latency,
    latencyInstrumentation: latency ? "MONOTONIC_LATEST_LOCAL_EVENT" : "NOT_PROVIDED",
    readOnly: true,
    liveBroadcastCapable: false,
    note: "GO only authorises a read-only shadow run. Signing, broadcasting and live execution stay disabled.",
  };
}
