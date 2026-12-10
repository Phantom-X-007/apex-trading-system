/**
 * APEX Wave 58 PR-B9 (Lane B) — Armed runtime for `sol_jito_bot` (and the Jupiter / lookup-table helpers the meme bot
 * reuses): fail-closed preflight, execution-plan resolution, and one live cycle per scan.
 *
 * Flow when `SOL_JITO_LIVE_ARMED=1` (never imported into a disarmed code path that runs):
 *   1. endpoints: explicit https Solana RPC (`SOL_RPC_PRIMARY_URL` / `SOL_RPC_FALLBACK_URL` / `SOL_RPC_URLS`) and
 *      Jito Block Engine (`SOL_JITO_BLOCK_ENGINE_URLS` / `SOL_JITO_BLOCK_ENGINE_REGIONS` / `JITO_BLOCK_ENGINE_URL`);
 *   2. Ed25519 key (`APEX_SOL_PRIVATE_KEY` or `APEX_SOL_KEYPAIR_FILE`), then the exclusive signer lock;
 *   3. network preflight: no halts, mainnet genesis, fresh balance >= floor, fresh blockhash, verified tip accounts;
 *   4. per scan: every executable candidate (best net first, capped per cycle) is resolved into concrete instructions
 *      — an upstream `execution` block (verified encoders) or, for Sanctum LST / CLMM arbs, two Jupiter v6
 *      `/swap-instructions` legs inside a Kamino KLend WSOL flash loan — then handed to the shared live pipeline
 *      (simulate with sigVerify, net-balance guard, durable journal, Jito `sendBundle`), and pending bundles reconcile.
 * Anything missing fails closed: a refused preflight releases the lock and exits 2; an unresolvable candidate is
 * skipped with `EXECUTION_UNRESOLVED` (accounts are never guessed).
 *
 * Net-balance guard (flash arb): net = delta(payer lamports) + delta(payer WSOL token amount) over the simulated
 * post-state, which already carries the transaction fee, the tip, the flash fee and any rent (each charged once);
 * requires net >= minProfitLamports. Every writable account of the plan is watched, and any payer-owned token account
 * that ends lower, closes, changes owner / delegate / close authority is refused (R-222). With `enforcePayerSolDrop`
 * the payer's native SOL may fall by at most tip + fee + the rent it really pays into token accounts created in this
 * transaction: per account min(rent-exempt minimum - lamports already there, lamports added that are not a native WSOL
 * token balance). A WSOL balance is never rent, and dust sent to a not-yet-created account only lowers the allowance.
 *
 * On-chain profit floor (R-219): before signing, the final swap of the flash window must encode a minimum WSOL out >=
 * borrow + flash fee + tip + fee + minProfitLamports (exact integers; `assertFlashArbProfitFloor`), so a bundle that
 * would lose reverts on chain. The Jupiter route tightens leg 2's slippage to meet it; an uncomputable floor refuses.
 * The 3-hop route also adds the rent payable for the payer's WSOL / mintA / mintB token accounts (read from chain before
 * the plan is priced). Rent is a COST in the floor: it stays locked in the bot's own accounts, which are not closed in
 * the transaction (they keep rounding dust, and a close of a non-empty account reverts the whole bundle).
 *
 * Plan slot pin (3-hop): the plan carries `minContextSlot` = max(snapshot slot, the three leg slots). The token-account
 * read, the pre-state read and the simulation all ask the RPC for at least that slot, and an answer from an older slot
 * refuses (`PLAN_SLOT_NOT_REACHED`, `PRESTATE_SLOT_BEHIND_PLAN`, or a failed simulation call; the guard re-checks it).
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { createBlockhashLeaderCache } from "./blockhash_leader_cache.mjs";
import { altTableAddressesAtSlot, decodeAddressLookupTableAccount } from "./alt_shredstream_adapter.mjs";
import { checkJupiterV6SwapInstruction } from "./quote_parity_and_canary.mjs";
import {
  DEFAULT_MAX_SLOT_LAG,
  DRIFT_PROGRAM_ID,
  LiveArmViolationError,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  distinctSolRpcHosts,
  errText,
  isBlockedProtocol,
  isBlockedUnreferencedTableEntry,
  quorumHeadFloor,
  readAnchoredQuorumAccounts,
  readQuorumAccountsAtOneSlot,
  redactUrl,
} from "./sol_rpc_safety.mjs";
import { KAMINO_U64_MAX } from "./lending_liq_scanner.mjs";
import { DRIFT_DSOL_MINT, isDriftLst } from "./live_pool_snapshot_writer.mjs";
import {
  DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS,
  TRIANGULAR_KIND,
  TRIANGULAR_TOKEN_MINTS,
  parseMaxBorrowLamportsEnv,
} from "./live_opportunity_producer.mjs";
import {
  ASSOCIATED_TOKEN_PROGRAM_ID,
  JITO_TIP_ACCOUNTS,
  JUPITER_V6_PROGRAM_ID,
  SIGNATURE_BYTES,
  SOLANA_MAX_COMPUTE_UNITS,
  SOLANA_MAX_TX_BYTES,
  SPL_TOKEN_PROGRAM_ID,
  SWAP_PROGRAM_IDS,
  SYSTEM_PROGRAM_ID,
  TOKEN_PROGRAM_IDS,
  WSOL_MINT,
  assertFlashArbProfitFloor,
  assertNoDrift,
  base58Encode,
  compileV0Message,
  composeFlashArbInstructions,
  getAssociatedTokenAddress,
  instructionToJson,
  isValidPubkey,
  klendFlashFeeSfToBpsCeil,
  loadSolanaKeypair,
  normalizeInstruction,
  serializeV0Message,
  validateAtomicLayout,
} from "./sol_live_tx_signer.mjs";
import {
  BROADCASTER_SCHEMA,
  DEFAULT_MAX_SIM_SLOT_LAG,
  DEFAULT_SOL_GAS_FLOOR_LAMPORTS,
  LIVE_EXECUTOR_BROADCAST_CAPABLE,
  LiveExecutionRefusal,
  acquireSolSignerLock,
  createJitoBlockEngineClient,
  createLiveBundleExecutor,
  createLiveSolanaRpcClient,
  createPreSendJournal,
  createSolGasTelemetry,
  decodeAccountSnapshot,
  defaultHaltPaths,
  deriveScannerEnv,
  makeIntentKey,
  parseHttpsEndpoints,
  parseJsonExact,
  resolveBlockEngineUrls,
  liveRpcQuorumProviders,
  runArmedNetworkPreflight,
  tokenAmountOf,
} from "./jito_bundle_broadcaster.mjs";

export const SOL_LIVE_SCHEMA = "apex.sol_jito_bot.live_runtime.v1";
export const SOL_ARMED_KEY = "SOL_JITO_LIVE_ARMED";
export const SOL_LIVE_TRIANGULAR_KEY = "SOL_JITO_LIVE_TRIANGULAR";
export const BASE_SIGNATURE_FEE_LAMPORTS = 5_000n;
export const DEFAULT_LIVE_COMPUTE_UNIT_LIMIT = 600_000n;
export const DEFAULT_TRIANGULAR_COMPUTE_UNIT_LIMIT = 900_000n;
export const DEFAULT_LIVE_SLIPPAGE_BPS = 30n;
// W69 Kamino liquidation slice: refresh_reserve x N + refresh_obligation + liquidate v2 (~146k CU measured on mainnet) + one
// Jupiter route; min_received = the evaluator's seized-collateral estimate minus this haircut (klend enforces it on chain).
export const DEFAULT_LIQUIDATION_COMPUTE_UNIT_LIMIT = 1_000_000n;
export const DEFAULT_LIQ_MIN_RECEIVED_HAIRCUT_BPS = 50n;
/** Classic SPL token account size, and its rent-exempt minimum: (128 + 165) bytes * 3,480 lamports/byte-year * 2 years. */
export const TOKEN_ACCOUNT_BYTES = 165;
export const TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS = 2_039_280n;
export const KAMINO_MAIN_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
/**
 * W69: Kamino's OWN published Main Market address lookup table (no operator table, no env var). Source: the Main Market's
 * `lookupTable` in https://cdn.kamino.finance/kamino_lend_config_v3.json and https://api.kamino.finance/v2/kamino-market
 * (identical, read 2026-12-09): the config `getMarketsFromApi` reads in Kamino-Finance/klend-sdk@6a26d6f1 (src/utils/api.ts,
 * `MarketConfigType.lookupTable` in src/classes/shared.ts). Verified read-only on api.mainnet-beta.solana.com and
 * solana-rpc.publicnode.com at slot ~479.26M: owner AddressLookupTab1e..., active, authority sadmBTQm..., 254 entries, last
 * extended at slot 370,262,848. Re-read on >= 2 providers at every build; missing / deactivated / disagreeing refuses.
 */
export const KAMINO_MAIN_MARKET_LOOKUP_TABLE = "FGMSBiyVE8TvZcdQnZETAAKw28tkQJ2ccZy6pyp95URb";
export const ALLOWED_KLEND_MARKETS = Object.freeze(new Set([KAMINO_MAIN_MARKET]));
export const ALLOWED_TRIANGULAR_VENUES = Object.freeze(
  new Set(["orca_whirlpool", "raydium_clmm", "meteora_dlmm", "sanctum_infinity", "sanctum_reserve"]),
);

// SOLJITO-4: confirmed realized PnL risk ledger + durable loss-halt latch defaults
export const RISK_LEDGER_SCHEMA = "apex.sol_jito.live_risk_ledger.v1";
export const LOSS_LATCH_SCHEMA = "apex.sol_jito.live_loss_latch.v1";
export const RISK_LEDGER_FILENAME = "sol_live_risk_ledger.jsonl";
export const LOSS_LATCH_FILENAME = "SOL_LIVE_LOSS_LATCH";
export const DEFAULT_DAILY_LOSS_LAMPORTS = 500_000_000n; // 0.5 SOL UTC-day realized loss cap
export const DEFAULT_ROLLING_24H_LOSS_LAMPORTS = 1_000_000_000n; // 1.0 SOL rolling 24h realized loss cap
export const DEFAULT_MAX_CONSECUTIVE_LOSSES = 5;

// Dynamic multi-tier Jito tip auction calibrator defaults
export const DEFAULT_STATIC_MIN_TIP_LAMPORTS = 1_000n;
export const DEFAULT_FLASH_TIP_P50_LAMPORTS = 15_000n;
export const DEFAULT_FLASH_TIP_P75_LAMPORTS = 60_000n;
export const DEFAULT_FLASH_TIP_P95_LAMPORTS = 250_000n;
export const DEFAULT_FLASH_TARGET_TIP_SHARE_BPS = 5_000n;
export const DEFAULT_FLASH_MAX_TIP_LAMPORTS = 5_000_000_000n; // 5 SOL hard tip cap
/** Share of the tip budget (gross - minNet) a tier floor may claim; mirrors SOL_JITO_MAX_TIP_SHARE_BP (7,500 bp). */
export const DEFAULT_FLASH_MAX_TIP_SHARE_BPS = 7_500n;

const DAY_MS = 86_400_000;
const JUPITER_VENUE_LABELS = Object.freeze({
  orca_whirlpool: "Whirlpool",
  raydium_clmm: "Raydium CLMM",
  meteora_dlmm: "Meteora DLMM",
});
const TRIANGULAR_JUPITER_DEX_LABELS = Object.freeze({
  orca_whirlpool: "Whirlpool",
  raydium_clmm: "Raydium CLMM",
  meteora_dlmm: "Meteora DLMM",
  sanctum_infinity: "Sanctum Infinity",
  sanctum_reserve: "Sanctum",
});
const MAX_RESPONSE_CHARS = 2_000_000;

/** Hard Line 5: true when `value` identifies Drift or Drift's dSOL by program ID, mint, or label. */
export function isDriftOrDsol(value) {
  if (value === null || value === undefined) return false;
  const s = String(value).trim();
  if (!s) return false;
  return s === DRIFT_PROGRAM_ID || s === DRIFT_DSOL_MINT || isDriftLst(s) || isBlockedProtocol(s);
}

/** Strict 0/1 feature flag reader for `SOL_JITO_LIVE_TRIANGULAR` (unset / "0" -> false; "1" -> true; anything else throws). */
export function readLiveTriangularFlag(env = process.env) {
  if (env == null || typeof env !== "object") {
    throw new LiveArmViolationError(`Environment object missing; cannot read ${SOL_LIVE_TRIANGULAR_KEY}`);
  }
  const raw = env[SOL_LIVE_TRIANGULAR_KEY];
  if (raw === undefined || raw === "0") return false;
  if (raw === "1") return true;
  throw new LiveArmViolationError(`${SOL_LIVE_TRIANGULAR_KEY} must be "0" (default) or "1"; refusing an ambiguous value`);
}

function big(value, label, { min = 0n, max = null } = {}) {
  let out;
  if (typeof value === "bigint") out = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) out = BigInt(value);
  else if (typeof value === "string" && /^\d{1,30}$/.test(value.trim())) out = BigInt(value.trim());
  else throw new RangeError(`${label} must be an exact integer`);
  if (out < min) throw new RangeError(`${label} must be >= ${min}`);
  if (max !== null && max !== undefined && out > max) throw new RangeError(`${label} must be <= ${max}`);
  return out;
}

function signedBig(value, label) {
  if (typeof value === "bigint") return value;
  if (typeof value === "number" && Number.isSafeInteger(value)) return BigInt(value);
  if (typeof value === "string" && /^[+-]?\d{1,30}$/.test(value.trim())) return BigInt(value.trim());
  throw new RangeError(`${label} must be an exact signed integer`);
}

const minBig = (a, b) => (a < b ? a : b);
const maxBig = (a, b) => (a > b ? a : b);

// -----------------------------------------------------------------------------
// Jupiter v6 quote + /swap-instructions client (https only, bounded, Drift-guarded)
// -----------------------------------------------------------------------------

/**
 * Minimal Jupiter v6 swap API client. `quote()` is a GET; `swapInstructions()` POSTs the quote and the PUBLIC key
 * only. Every swap instruction is checked with `checkJupiterV6SwapInstruction` (program id, discriminator, pool in the
 * accounts, byte-exact amounts for `route`) and every account / route leg against the Drift blocklist.
 */
export function createJupiterSwapClient({ baseUrl, apiKey = null, fetchImpl = globalThis.fetch, timeoutMs = 2_500, nowFn = () => Date.now() } = {}) {
  const [href] = parseHttpsEndpoints([baseUrl], "Jupiter swap API");
  if (!href) throw new RangeError("a https Jupiter swap API URL is required");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const base = href.replace(/\/+$/, "");
  const key = typeof apiKey === "string" && /^[\x21-\x7e]{1,256}$/.test(apiKey) ? apiKey : null;
  // W68 #766: an HTTP 429 cools the whole client down (Retry-After aware, 1 s default, 60 s max); calls inside the window fail
  // at once with JUPITER_RATE_LIMITED instead of adding requests to an active rate limit.
  let cooldownUntilMs = 0;
  const failure = (code, method, what) => Object.assign(new Error(`jupiter ${method} failed: ${what}`), { code });

  /** `signal` (optional) aborts the call early (code JUPITER_ABORTED); the client's own timeout is a transport error. */
  async function request(method, url, body = null, signal = null) {
    if (nowFn() < cooldownUntilMs) throw failure("JUPITER_RATE_LIMITED", method, "jupiter_http_429 cooldown");
    if (signal?.aborted) throw failure("JUPITER_ABORTED", method, "aborted");
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const onAbort = () => controller.abort();
    signal?.addEventListener?.("abort", onAbort, { once: true });
    try {
      const res = await fetchImpl(url, {
        method,
        headers: { accept: "application/json", ...(body ? { "content-type": "application/json" } : {}), ...(key ? { "x-api-key": key } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
        redirect: "error",
        signal: controller.signal,
      });
      if (!res || typeof res.ok !== "boolean") throw new Error("jupiter_response_malformed");
      if (res.status === 429) {
        const ra = Number(res.headers?.get?.("retry-after"));
        cooldownUntilMs = nowFn() + (Number.isFinite(ra) && ra > 0 ? Math.min(ra * 1_000, 60_000) : 1_000);
        throw failure("JUPITER_RATE_LIMITED", method, "jupiter_http_429");
      }
      if (!res.ok) {
        const status = Number(res.status) || 0;
        throw failure(status >= 400 && status < 500 ? `JUPITER_HTTP_${status}` : "JUPITER_TRANSPORT_ERROR", method, `jupiter_http_${status}`);
      }
      const text = await res.text();
      if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new Error("jupiter_body_too_large");
      return parseJsonExact(text);
    } catch (err) {
      if (typeof err?.code === "string" && err.code.startsWith("JUPITER_")) throw err;
      if (signal?.aborted) throw failure("JUPITER_ABORTED", method, "aborted");
      throw failure("JUPITER_TRANSPORT_ERROR", method, errText(err?.name === "AbortError" ? "timeout" : err, 120));
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener?.("abort", onAbort);
    }
  }

  function assertNoDriftInQuote(q) {
    if (isDriftOrDsol(q?.inputMint) || isDriftOrDsol(q?.outputMint)) {
      throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL mint in a Jupiter quote");
    }
    for (const leg of Array.isArray(q?.routePlan) ? q.routePlan : []) {
      for (const v of [leg?.swapInfo?.ammKey, leg?.swapInfo?.label, leg?.swapInfo?.inputMint, leg?.swapInfo?.outputMint]) {
        if (isDriftOrDsol(v)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL in a Jupiter route leg");
      }
    }
  }

  return {
    redactedBase: redactUrl(base),
    async quote({ inputMint, outputMint, amount, slippageBps, dexes = null, excludeDexes = null, maxAccounts = null, signal = null }) {
      if (isDriftOrDsol(inputMint) || isDriftOrDsol(outputMint)) {
        throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL mint refused before Jupiter quote");
      }
      if (!isValidPubkey(inputMint) || !isValidPubkey(outputMint)) throw new RangeError("quote mints must be base58 public keys");
      const amt = big(amount, "amount", { min: 1n });
      const slip = big(slippageBps, "slippageBps");
      if (slip > 5_000n) throw new RangeError("slippageBps above 5000 is refused");
      const params = new URLSearchParams({
        inputMint,
        outputMint,
        amount: amt.toString(),
        slippageBps: slip.toString(),
        swapMode: "ExactIn",
        restrictIntermediateTokens: "true",
      });
      if (dexes) params.set("dexes", dexes);
      if (excludeDexes) params.set("excludeDexes", excludeDexes);
      if (maxAccounts) params.set("maxAccounts", String(maxAccounts));
      const q = await request("GET", `${base}/quote?${params}`, null, signal);
      if (!q || typeof q !== "object") throw new LiveExecutionRefusal("QUOTE_MISMATCH", "Jupiter quote malformed");
      assertNoDriftInQuote(q);
      if (q.inputMint !== inputMint || q.outputMint !== outputMint || (q.swapMode && q.swapMode !== "ExactIn")) {
        throw new LiveExecutionRefusal("QUOTE_MISMATCH", "Jupiter quote does not echo the request");
      }
      if (!Array.isArray(q.routePlan) || q.routePlan.length === 0) throw new LiveExecutionRefusal("QUOTE_MALFORMED", "routePlan missing");
      if (q.platformFee && Number(q.platformFee.feeBps ?? 0) !== 0) throw new LiveExecutionRefusal("QUOTE_PLATFORM_FEE", "platform fee must be 0");
      const inAmount = big(q.inAmount, "quote.inAmount", { min: 1n });
      if (inAmount !== amt) throw new LiveExecutionRefusal("QUOTE_MISMATCH", "quote inAmount differs from the request");
      // The slot Jupiter priced at (absent = null; a present but malformed slot is refused, never guessed).
      let contextSlot = null;
      if (q.contextSlot !== undefined && q.contextSlot !== null) {
        try {
          contextSlot = big(q.contextSlot, "quote.contextSlot", { min: 1n, max: BigInt(Number.MAX_SAFE_INTEGER) });
        } catch (err) {
          throw new LiveExecutionRefusal("QUOTE_MALFORMED", errText(err, 80));
        }
      }
      return {
        quoteResponse: q,
        contextSlot,
        inAmount,
        outAmount: big(q.outAmount, "quote.outAmount", { min: 1n }),
        minOutAmount: big(q.otherAmountThreshold, "quote.otherAmountThreshold", { min: 1n }),
        slippageBps: slip,
      };
    },
    async swapInstructions({ quote, userPublicKey, wrapAndUnwrapSol, useSharedAccounts = null }) {
      if (isDriftOrDsol(userPublicKey)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL userPublicKey");
      if (!isValidPubkey(userPublicKey)) throw new RangeError("userPublicKey must be a base58 public key");
      assertNoDriftInQuote(quote?.quoteResponse);
      const r = await request("POST", `${base}/swap-instructions`, {
        quoteResponse: quote.quoteResponse,
        userPublicKey,
        wrapAndUnwrapSol: Boolean(wrapAndUnwrapSol),
        dynamicComputeUnitLimit: false,
        ...(useSharedAccounts === null ? {} : { useSharedAccounts: Boolean(useSharedAccounts) }),
      });
      if (!r || typeof r !== "object" || r.error) throw new LiveExecutionRefusal("SWAP_INSTRUCTIONS_ERROR", typeof r?.error === "string" ? r.error : "malformed");
      if (r.tokenLedgerInstruction) throw new LiveExecutionRefusal("SWAP_INSTRUCTIONS_UNSUPPORTED", "token ledger instructions are not used");
      if (Array.isArray(r.otherInstructions) && r.otherInstructions.length) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTIONS_UNSUPPORTED", "otherInstructions are not accepted");
      }
      const check = checkJupiterV6SwapInstruction(r.swapInstruction, quote.quoteResponse, quote.slippageBps, { requireSingleLeg: false });
      if (!check.ok) throw new LiveExecutionRefusal(check.reason === "BLOCKED_PROTOCOL_DRIFT" ? "BLOCKED_PROTOCOL_DRIFT" : "SWAP_INSTRUCTION_REJECTED", check.code);
      const alts = Array.isArray(r.addressLookupTableAddresses) ? r.addressLookupTableAddresses : [];
      for (const a of alts) {
        if (isDriftOrDsol(a)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL in lookup table addresses");
        if (typeof a !== "string" || !isValidPubkey(a)) {
          throw new LiveExecutionRefusal("SWAP_INSTRUCTIONS_ALT_INVALID", "lookup table addresses must be clean public keys");
        }
      }
      const setupInstructions = (Array.isArray(r.setupInstructions) ? r.setupInstructions : []).map((ix, i) => normalizeInstruction(ix, `jupiter.setup[${i}]`));
      const swapInstruction = normalizeInstruction(r.swapInstruction, "jupiter.swapInstruction");
      const cleanupInstructions = r.cleanupInstruction ? [normalizeInstruction(r.cleanupInstruction, "jupiter.cleanup")] : [];
      assertNoDrift({ instructions: [...setupInstructions, swapInstruction, ...cleanupInstructions] });
      return {
        setupInstructions,
        swapInstruction,
        cleanupInstructions,
        addressLookupTableAddresses: alts,
        payloadGuard: check.payloadGuard,
      };
    },
  };
}

/**
 * Fetches and decodes active Address Lookup Tables (fail closed on anything missing or deactivated). Shared-table rule
 * (#735): a table key that is Drift / dSOL, or an entry that is the Drift program (any form), is refused; an
 * unreferenced entry that is exactly the dSOL mint string is served, because the plan gate refuses it the moment an
 * instruction references it. `strictDsol: true` (the 3-hop path) refuses any Drift / dSOL entry, referenced or not.
 */
/**
 * #850 round 3: the providers every Kamino plan-feeding read is asked on: the per-provider calls the executor's OWN live RPC
 * client (`createLiveSolanaRpcClient`) built from its configured URLs, never a list or a reader a caller hands in.
 * RPC_QUORUM_UNMET for any other client (the >= 2 `providerIdentity`-distinct rule is applied at every read).
 */
/** The runner-injected Kamino codec: pure functions only (evaluate, encode, planKeys, decodePlan: bytes -> plan state). */
export function isKlendLiquidationCodec(codec) {
  return ["evaluate", "encode", "planKeys", "decodePlan"].every((k) => typeof codec?.[k] === "function");
}
export function klendQuorumProvidersOf(rpc, label) {
  const providers = liveRpcQuorumProviders(rpc);
  if (!providers) throw new LiveExecutionRefusal("RPC_QUORUM_UNMET", `${label}: PROVIDERS_INSUFFICIENT (not the executor's own live RPC client)`);
  return providers;
}
/**
 * `quorum: { headFloor, minSlot }` (#850 round 3): the tables are read by `readQuorumAccountsAtOneSlot` over
 * `klendQuorumProvidersOf(rpc)`: >= 2 distinct providers at ONE slot, byte-equal, >= minSlot and the head bound. Without
 * it, one `rpc.getMultipleAccounts` (the non-Kamino paths).
 */
export async function fetchLookupTables(rpc, keys, { strictDsol = false, quorum = null } = {}) {
  const unique = [...new Set(keys)];
  if (!unique.length) return [];
  if (unique.length > 32) throw new LiveExecutionRefusal("TOO_MANY_LOOKUP_TABLES");
  for (const k of unique) {
    if (isDriftOrDsol(k)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL lookup table key");
    if (!isValidPubkey(k)) throw new LiveExecutionRefusal("ALT_KEY_INVALID");
  }
  let values;
  let slot;
  if (quorum) {
    const providers = klendQuorumProvidersOf(rpc, "lookup table read");
    try {
      ({ accounts: values, slot } = await readQuorumAccountsAtOneSlot(providers, unique, { headFloor: quorum.headFloor ?? null, minSlot: quorum.minSlot ?? null, label: "lookup table read" }));
    } catch (err) {
      throw new LiveExecutionRefusal(err?.code ?? "ALT_FETCH_FAILED", errText(err, 120));
    }
  } else {
    const res = await rpc.getMultipleAccounts(unique, { encoding: "base64", commitment: "confirmed" });
    values = res?.value;
    slot = res?.context?.slot;
  }
  if (!Array.isArray(values) || values.length !== unique.length) throw new LiveExecutionRefusal("ALT_FETCH_MALFORMED");
  // #850 round 4: the slot the tables were read at is carried through decoding; without one no entry can be judged.
  try {
    slot = big(slot, "lookup table read slot", { min: 1n });
  } catch {
    throw new LiveExecutionRefusal("ALT_FETCH_SLOT_MISSING", "the lookup-table read carries no context slot");
  }
  return unique.map((key, i) => {
    const acct = values[i];
    if (!acct) throw new LiveExecutionRefusal("ALT_MISSING", key.slice(0, 8));
    const raw = Buffer.isBuffer(acct.data) ? acct.data : Array.isArray(acct.data) && typeof acct.data[0] === "string" ? acct.data[0] : null;
    const decoded = decodeAddressLookupTableAccount(raw, { owner: String(acct.owner ?? "") });
    if (!decoded.ok) throw new LiveExecutionRefusal(decoded.reason === "ALT_CONTAINS_DRIFT" ? "BLOCKED_PROTOCOL_DRIFT" : decoded.reason);
    if (!decoded.active) throw new LiveExecutionRefusal("ALT_DEACTIVATED", key.slice(0, 8));
    if (decoded.addresses.some((a) => (strictDsol ? isDriftOrDsol(a) : isBlockedUnreferencedTableEntry(a)))) {
      throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL address in ALT ${key.slice(0, 8)}`);
    }
    // Only the entries active at the read slot are exposed (`altTableAddressesAtSlot`, a prefix of the table); the rest are
    // reported as `warmingUp` so a builder can tell a message that needs them (retry on a later slot) from one that does not.
    const at = altTableAddressesAtSlot(decoded, slot);
    if (!at.usable && at.reason !== "ALT_EXTENDED_AFTER_SLOT") throw new LiveExecutionRefusal(at.reason, key.slice(0, 8));
    return { key, addresses: at.addresses, slot, warmingUp: decoded.addresses.slice(at.addresses.length) };
  });
}

/** Byte-exact identity of a normalized instruction (program, ordered account metas, data). */
function instructionIdentity(ix) {
  return `${ix.programId}|${ix.keys.map((k) => `${k.pubkey}:${k.isSigner ? 1 : 0}${k.isWritable ? 1 : 0}`).join(",")}|${Buffer.from(ix.data).toString("hex")}`;
}

/** Removes byte-identical duplicate instructions (e.g. two idempotent ATA creations for the same account). */
function dedupeInstructions(list) {
  const seen = new Set();
  return list.filter((ix) => {
    const id = instructionIdentity(ix);
    if (seen.has(id)) return false;
    seen.add(id);
    return true;
  });
}

/** Idempotent associated-token-account creation for `owner` (payer-funded), the only ATA form the signer accepts. */
export function createAtaIdempotentIx({ payer, mint, tokenProgram = SPL_TOKEN_PROGRAM_ID }) {
  const ata = getAssociatedTokenAddress({ owner: payer, mint, tokenProgram });
  return normalizeInstruction({
    programId: ASSOCIATED_TOKEN_PROGRAM_ID,
    keys: [
      { pubkey: payer, isSigner: true, isWritable: true },
      { pubkey: ata, isSigner: false, isWritable: true },
      { pubkey: payer, isSigner: false, isWritable: false },
      { pubkey: mint, isSigner: false, isWritable: false },
      { pubkey: SYSTEM_PROGRAM_ID, isSigner: false, isWritable: false },
      { pubkey: tokenProgram, isSigner: false, isWritable: false },
    ],
    data: Buffer.from([1]),
  });
}

/**
 * W69: the Kamino liquidation transaction `[CU limit, CU price, payer WSOL / cToken / collateral ATAs + Jupiter setup, KLend
 * WSOL flash borrow, ...liquidation (refresh x N, refresh_obligation, liquidate v2), Jupiter route, cleanup, flash repay, tip]`
 * (shared by the executor and the read-only mainnet proof, so the proof simulates exactly what is built).
 */
export function composeKlendLiquidationInstructions({ payer, computeUnitLimit, computeUnitPriceMicroLamports, klend, borrowLamports, collateral, liquidationInstructions, swap, tip }) {
  const setup = dedupeInstructions([
    createAtaIdempotentIx({ payer, mint: WSOL_MINT }),
    createAtaIdempotentIx({ payer, mint: collateral.collateralMint }),
    createAtaIdempotentIx({ payer, mint: collateral.mint, tokenProgram: collateral.tokenProgram }),
    ...swap.setupInstructions,
  ]);
  return composeFlashArbInstructions({
    payer,
    computeUnitLimit,
    computeUnitPriceMicroLamports,
    flashProvider: "klend",
    borrowLamports,
    klend: { ...klend, userLiquidity: getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT }) },
    setupInstructions: setup,
    middleInstructions: [...liquidationInstructions, swap.swapInstruction, ...swap.cleanupInstructions],
    tip,
  });
}

/**
 * #850 round 4: a compiled v0 message expanded the way the runtime loads it: every lookup index resolved through ONLY the
 * entries `addressLookupTables` exposes (the usable prefix at the read slot) and each instruction rewritten as program id,
 * ordered `pubkey:signer writable` (the message-level privileges the runtime grants) and data. An index the table does not
 * expose refuses `KLEND_ALT_INDEX_UNAVAILABLE`. Pure.
 */
export function expandV0MessageInstructions(msg, addressLookupTables = []) {
  const byKey = new Map(addressLookupTables.map((t) => [t.key, t.addresses]));
  const load = (lookup, indexes, out) => {
    const addrs = byKey.get(lookup.accountKey);
    for (const i of indexes) {
      if (!addrs || !Number.isInteger(i) || i < 0 || i >= addrs.length) {
        throw new LiveExecutionRefusal("KLEND_ALT_INDEX_UNAVAILABLE", `table ${String(lookup.accountKey).slice(0, 8)} index ${i} is not usable at the read slot`);
      }
      out.push(addrs[i]);
    }
  };
  const writable = [];
  const readonly = [];
  for (const l of msg.addressTableLookups) load(l, l.writableIndexes, writable);
  for (const l of msg.addressTableLookups) load(l, l.readonlyIndexes, readonly);
  const nStatic = msg.staticAccountKeys.length;
  const { numRequiredSignatures: nSig, numReadonlySignedAccounts: roSig, numReadonlyUnsignedAccounts: roUnsigned } = msg.header;
  const keys = [...msg.staticAccountKeys, ...writable, ...readonly];
  const isWritable = (j) => (j < nSig ? j < nSig - roSig : j < nStatic ? j < nStatic - roUnsigned : j < nStatic + writable.length);
  return msg.compiledInstructions.map((ix) => ({
    programId: keys[ix.programIdIndex],
    accounts: ix.accountKeyIndexes.map((j) => `${keys[j]}:${j < nSig ? 1 : 0}${isWritable(j) ? 1 : 0}`),
    data: Buffer.from(ix.data).toString("hex"),
  }));
}

/**
 * W69: compiles the v0 message with the resolved lookup tables and returns its signed wire size; refuses
 * `KLEND_LIQ_TX_TOO_LARGE` (with the byte count) above Solana's 1,232-byte packet limit, before anything is signed.
 * #850 round 4: compiled ONLY from the entries usable at the tables' read slot (`fetchLookupTables`); when an entry still
 * warming up at that slot would change the message, `KLEND_ALT_WARMING_UP` (retry on a later slot). The message expanded
 * through those usable entries must equal the all-static (legacy) message: same programs, ordered accounts, signer /
 * writable privileges and data (`KLEND_V0_NOT_EQUIVALENT` otherwise).
 */
export function assertKlendLiquidationTxFits({ payer, instructions, addressLookupTables, maxTxBytes = SOLANA_MAX_TX_BYTES }) {
  const usable = addressLookupTables.map((t) => ({ key: t.key, addresses: [...t.addresses] }));
  const msg = compileV0Message({ payer, instructions, recentBlockhash: WSOL_MINT, addressLookupTables: usable });
  const wire = serializeV0Message(msg);
  const warming = addressLookupTables.filter((t) => Array.isArray(t.warmingUp) && t.warmingUp.length > 0);
  if (warming.length) {
    const whole = addressLookupTables.map((t) => ({ key: t.key, addresses: [...t.addresses, ...(Array.isArray(t.warmingUp) ? t.warmingUp : [])] }));
    if (!serializeV0Message(compileV0Message({ payer, instructions, recentBlockhash: WSOL_MINT, addressLookupTables: whole })).equals(wire)) {
      const at = warming.map((t) => `${t.key.slice(0, 8)} (${t.warmingUp.length} entr${t.warmingUp.length === 1 ? "y" : "ies"})`).join(", ");
      throw new LiveExecutionRefusal("KLEND_ALT_WARMING_UP", `lookup entries not yet active at slot ${warming[0].slot ?? "?"}: ${at}; retry on a later slot`);
    }
  }
  const legacy = compileV0Message({ payer, instructions, recentBlockhash: WSOL_MINT });
  if (JSON.stringify(expandV0MessageInstructions(msg, usable)) !== JSON.stringify(expandV0MessageInstructions(legacy))) {
    throw new LiveExecutionRefusal("KLEND_V0_NOT_EQUIVALENT", "the v0 message does not expand to the legacy account list");
  }
  const bytes = 1 + SIGNATURE_BYTES * msg.header.numRequiredSignatures + wire.length;
  if (bytes > maxTxBytes) throw new LiveExecutionRefusal("KLEND_LIQ_TX_TOO_LARGE", `${bytes} bytes (> ${maxTxBytes}, ${bytes - maxTxBytes} over) with ${addressLookupTables.length} lookup table(s)`);
  return { bytes, staticAccountKeys: msg.staticAccountKeys.length, loadedAccountKeys: msg.resolvedAccountKeys.length - msg.staticAccountKeys.length };
}

// -----------------------------------------------------------------------------
// Execution-plan resolution for scanner candidates
// -----------------------------------------------------------------------------

/** KLend WSOL reserve accounts from the operator environment (all-or-nothing; the market must be allow-listed). */
export function readKlendWsolReserveConfig(env) {
  const keys = {
    lendingMarket: env.SOL_JITO_KLEND_LENDING_MARKET || KAMINO_MAIN_MARKET,
    lendingMarketAuthority: env.SOL_JITO_KLEND_LENDING_MARKET_AUTHORITY,
    reserve: env.SOL_JITO_KLEND_WSOL_RESERVE,
    reserveLiquiditySupply: env.SOL_JITO_KLEND_WSOL_LIQUIDITY_SUPPLY,
    reserveLiquidityFeeReceiver: env.SOL_JITO_KLEND_WSOL_FEE_RECEIVER,
  };
  const provided = Object.entries(keys).filter(([k, v]) => k !== "lendingMarket" && v);
  if (provided.length === 0) return { ok: false, reason: "KLEND_WSOL_RESERVE_NOT_CONFIGURED" };
  if (provided.length !== 4) return { ok: false, reason: "KLEND_WSOL_RESERVE_INCOMPLETE" };
  for (const [k, v] of Object.entries(keys)) {
    if (!isValidPubkey(String(v)) || isDriftOrDsol(v)) return { ok: false, reason: `KLEND_WSOL_RESERVE_INVALID_${k}` };
  }
  if (!ALLOWED_KLEND_MARKETS.has(keys.lendingMarket)) return { ok: false, reason: "KLEND_MARKET_NOT_ALLOWLISTED" };
  return { ok: true, accounts: { ...keys, reserveLiquidityMint: WSOL_MINT, tokenProgram: SPL_TOKEN_PROGRAM_ID } };
}

/** Unique writable account keys of an instruction list, minus verified Jito tip accounts (the guard's watch set). */
export function writableAccountsOf(instructions) {
  const keys = instructions.flatMap((ix) => (ix.keys ?? ix.accounts ?? []).filter((k) => k.isWritable && !JITO_TIP_ACCOUNTS.includes(k.pubkey)));
  return [...new Set(keys.map((k) => k.pubkey))];
}

/** Token-account snapshot owned by `payer` (SPL Token / Token-2022, >= 165 bytes), else null. */
function payerToken(snap, payer) {
  if (!snap || !TOKEN_PROGRAM_IDS.has(snap.owner) || snap.data.length < TOKEN_ACCOUNT_BYTES) return null;
  return base58Encode(snap.data.subarray(32, 64)) === payer ? snap.data : null;
}

/** True for an address no program has initialized: missing, or system-owned with no data (dust lamports allowed). */
function isUninitializedAccount(snap) {
  return snap === null || snap === undefined || (snap.owner === SYSTEM_PROGRAM_ID && snap.data.length === 0);
}

/** Lamports the payer must add to make a not-yet-initialized token account rent exempt (0 once it already holds enough). */
export function tokenAccountRentShortfall(preLamports) {
  const have = big(preLamports ?? 0n, "preLamports");
  return have >= TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS ? 0n : TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS - have;
}

/** Byte offsets of an SPL token account (165 bytes): delegate COption tag, state, close-authority COption tag. */
const TOKEN_DELEGATE_TAG_OFFSET = 72;
const TOKEN_STATE_OFFSET = 108;
const TOKEN_CLOSE_AUTHORITY_TAG_OFFSET = 129;
const TOKEN_STATE_INITIALIZED = 1;
const TOKEN_STATE_FROZEN = 2;

/**
 * Why `snap` is not the payer's healthy classic SPL token account of `mint`, or null when it is: owned by the classic
 * SPL Token program (never Token-2022), exactly 165 bytes, the expected mint and token owner, state Initialized (never
 * Frozen), no delegate and no close authority. Used for a plan's declared token accounts, before and after simulation.
 */
export function payerTokenAccountDefect(snap, { payer, mint }) {
  if (!snap || isUninitializedAccount(snap)) return "MISSING";
  if (snap.owner !== SPL_TOKEN_PROGRAM_ID) return "TOKEN_PROGRAM_UNEXPECTED";
  if (!snap.data || snap.data.length !== TOKEN_ACCOUNT_BYTES) return "NOT_A_TOKEN_ACCOUNT";
  if (base58Encode(snap.data.subarray(0, 32)) !== mint) return "MINT_MISMATCH";
  if (base58Encode(snap.data.subarray(32, 64)) !== payer) return "OWNER_MISMATCH";
  if (snap.data[TOKEN_STATE_OFFSET] === TOKEN_STATE_FROZEN) return "FROZEN";
  if (snap.data[TOKEN_STATE_OFFSET] !== TOKEN_STATE_INITIALIZED) return "NOT_INITIALIZED";
  if (snap.data.readUInt32LE(TOKEN_DELEGATE_TAG_OFFSET) !== 0) return "DELEGATE_SET";
  if (snap.data.readUInt32LE(TOKEN_CLOSE_AUTHORITY_TAG_OFFSET) !== 0) return "CLOSE_AUTHORITY_SET";
  return null;
}

/** Lamports of a token account that are not its token amount (a native WSOL account holds rent + amount). */
function nonTokenLamports(snap, mint) {
  if (!snap) return 0n;
  if (mint === WSOL_MINT && !isUninitializedAccount(snap) && snap.data?.length >= TOKEN_ACCOUNT_BYTES) {
    const amt = snap.data.readBigUInt64LE(64);
    return snap.lamports > amt ? snap.lamports - amt : 0n;
  }
  return snap.lamports;
}

/**
 * Validates a plan's declared payer token accounts (`plan.payerTokenAccounts`): each one is the payer's classic ATA of
 * its mint, with `create` (the plan emits its idempotent create) and a per-account rent budget (0 unless created).
 * Returns `{ ok: true, byAddress }` or `{ ok: false, reason }`.
 */
function parseDeclaredTokenAccounts(raw, { payer, wsolAta }) {
  if (!Array.isArray(raw) || raw.length === 0 || raw.length > 3) return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_INVALID" };
  const byAddress = new Map();
  for (const e of raw) {
    if (!e || typeof e.address !== "string" || typeof e.mint !== "string" || !isValidPubkey(e.mint)) {
      return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_INVALID" };
    }
    if (e.address !== getAssociatedTokenAddress({ owner: payer, mint: e.mint }) || byAddress.has(e.address)) {
      return { ok: false, reason: `PAYER_TOKEN_ACCOUNTS_INVALID (${e.address.slice(0, 8)})` };
    }
    const create = typeof e.create === "boolean" ? e.create : e.exists === false;
    let budget;
    try {
      budget = big(e.rentPayableLamports ?? 0n, "rentPayableLamports", { max: TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS });
    } catch {
      return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_INVALID" };
    }
    if (!create && budget !== 0n) return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_INVALID" };
    byAddress.set(e.address, { mint: e.mint, create, budget });
  }
  if (!byAddress.has(wsolAta)) return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_INVALID (WSOL account not declared)" };
  return { ok: true, byAddress };
}

/**
 * Exact flash-arb net-balance guard over the simulated post-state (R-222, SOLJITO-3, SOLJITO-8).
 *
 * `enforcePayerSolDrop`: the payer's native SOL may fall by at most tip + fee + rent paid into payer token accounts
 * created in this transaction. `gasFloorLamports`: the simulated payer balance must stay at or above it. When the plan
 * carries `minContextSlot` the pre-state and simulation slots must both have reached it, and when it carries
 * `payerTokenRentLamports` the simulated rent may not exceed that plan budget.
 */
export function flashArbNetBalanceGuard({
  payer,
  wsolAta,
  minProfitLamports,
  enforcePayerSolDrop = false,
  maxBaseTxFeeLamports = null,
  gasFloorLamports = null,
  requireDeclaredTokenAccounts = null,
}) {
  const floor = big(minProfitLamports, "minProfitLamports", { min: 1n });
  // The 3-hop path (enforcePayerSolDrop) must declare every payer token account it may create or write.
  const mustDeclare = requireDeclaredTokenAccounts ?? enforcePayerSolDrop === true;
  const maxBaseFee = maxBaseTxFeeLamports !== null && maxBaseTxFeeLamports !== undefined
    ? big(maxBaseTxFeeLamports, "maxBaseTxFeeLamports")
    : null;
  const gasFloor = gasFloorLamports !== null && gasFloorLamports !== undefined ? big(gasFloorLamports, "gasFloorLamports") : null;
  return ({ addresses, pre, post, signed, plan, sim = null, preStateSlot = null, simSlot = null }) => {
    const effPreSlot = preStateSlot ?? sim?.preStateSlot ?? null;
    const effSimSlot = simSlot ?? sim?.simSlot ?? null;
    if (effPreSlot !== null && effSimSlot !== null && BigInt(effSimSlot) < BigInt(effPreSlot)) {
      return { ok: false, reason: "SIM_SLOT_REGRESSION" };
    }
    // P1-3: a plan built on slot N may only be judged by state read at slot >= N (a lagging node is refused).
    if (plan?.minContextSlot !== undefined && plan?.minContextSlot !== null) {
      let planSlot;
      try {
        planSlot = big(plan.minContextSlot, "plan.minContextSlot", { min: 1n });
      } catch {
        return { ok: false, reason: "PLAN_SLOT_INVALID" };
      }
      if (effPreSlot === null || effSimSlot === null) return { ok: false, reason: "PLAN_SLOT_UNVERIFIABLE" };
      // simSlot >= preStateSlot was checked just above, so a pre-state at the plan slot puts the simulation there too.
      if (BigInt(effPreSlot) < planSlot) return { ok: false, reason: `PRESTATE_SLOT_BEHIND_PLAN (${effPreSlot} < ${planSlot})` };
    }
    const iPayer = addresses.indexOf(payer);
    const iWsol = addresses.indexOf(wsolAta);
    if (iPayer < 0 || iWsol < 0) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    if (!pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_PAYER_MISSING" };
    if (!Array.isArray(plan?.instructions)) return { ok: false, reason: "GUARD_PLAN_MISSING" };
    const unwatched = writableAccountsOf(plan.instructions).find((k) => !addresses.includes(k));
    if (unwatched) return { ok: false, reason: `GUARD_WRITABLE_UNWATCHED (${unwatched.slice(0, 8)})` };
    // Finding 1 (PR #729 round 3): the declared payer token accounts are the ONLY accounts this transaction may create
    // or fund. Each one is checked before and after (classic SPL program, mint, owner, not frozen, no delegate / close
    // authority, rent within its own budget, token balance never down); any other created account, or any other payer
    // token account that gains lamports, refuses.
    let declared = null;
    if (plan.payerTokenAccounts !== undefined && plan.payerTokenAccounts !== null) {
      const parsed = parseDeclaredTokenAccounts(plan.payerTokenAccounts, { payer, wsolAta });
      if (!parsed.ok) return { ok: false, reason: parsed.reason };
      declared = parsed.byAddress;
      for (const addr of declared.keys()) {
        if (!addresses.includes(addr)) return { ok: false, reason: `DECLARED_TOKEN_ACCOUNT_UNWATCHED (${addr.slice(0, 8)})` };
      }
    } else if (mustDeclare) {
      return { ok: false, reason: "PAYER_TOKEN_ACCOUNTS_UNDECLARED" };
    }
    const nonWsolResiduals = [];
    let newPayerTokenRentLamports = 0n;
    for (let i = 0; i < addresses.length; i += 1) {
      const id = addresses[i].slice(0, 8);
      if (declared !== null && addresses[i] !== payer) {
        const d = declared.get(addresses[i]);
        if (d) {
          const wasThere = !isUninitializedAccount(pre[i]);
          if (!d.create && !wasThere) return { ok: false, reason: `DECLARED_TOKEN_ACCOUNT_MISSING (${id})` };
          if (wasThere) {
            const preDefect = payerTokenAccountDefect(pre[i], { payer, mint: d.mint });
            if (preDefect) return { ok: false, reason: `DECLARED_TOKEN_ACCOUNT_${preDefect} (${id})` };
          }
          const postDefect = payerTokenAccountDefect(post[i], { payer, mint: d.mint });
          if (postDefect) return { ok: false, reason: `DECLARED_TOKEN_ACCOUNT_${postDefect === "MISSING" ? "CLOSED" : postDefect} (${id})` };
          const before = wasThere ? nonTokenLamports(pre[i], d.mint) : pre[i] ? pre[i].lamports : 0n;
          const after = nonTokenLamports(post[i], d.mint);
          if (wasThere) {
            if (after > before) return { ok: false, reason: `DECLARED_TOKEN_ACCOUNT_FUNDED (${id})` };
          } else {
            const rentPaid = minBig(tokenAccountRentShortfall(before), after > before ? after - before : 0n);
            if (rentPaid > d.budget) return { ok: false, reason: `DECLARED_TOKEN_RENT_ABOVE_PLAN (${id}: ${rentPaid} > ${d.budget})` };
          }
        } else {
          // Not declared: never created here, and (when it is the payer's token account) never funded here.
          if (isUninitializedAccount(pre[i]) && !isUninitializedAccount(post[i])) {
            return { ok: false, reason: `UNDECLARED_ACCOUNT_CREATED (${id})` };
          }
          const pa = payerToken(pre[i], payer);
          const pb = payerToken(post[i], payer);
          if ((pa || pb) && post[i] && pre[i] && post[i].lamports > pre[i].lamports) {
            return { ok: false, reason: `UNDECLARED_PAYER_TOKEN_ACCOUNT_FUNDED (${id})` };
          }
        }
      }
      const a = payerToken(pre[i], payer);
      const b = payerToken(post[i], payer);
      if (a) {
        if (!b || !b.subarray(0, 32).equals(a.subarray(0, 32))) return { ok: false, reason: `PAYER_TOKEN_ACCOUNT_LOST (${id})` };
        const preAmt = a.readBigUInt64LE(64);
        const postAmt = b.readBigUInt64LE(64);
        if (postAmt < preAmt) return { ok: false, reason: `PAYER_TOKEN_DECREASE (${id})` };
        if (!b.subarray(72, 108).equals(a.subarray(72, 108)) || !b.subarray(129, 165).equals(a.subarray(129, 165))) {
          return { ok: false, reason: `PAYER_TOKEN_AUTHORITY_CHANGED (${id})` };
        }
        // SOLJITO-8: non-decreasing positive LST residual dust is allowed, tracked for telemetry, never credited to SOL floor.
        if (addresses[i] !== wsolAta && postAmt > preAmt) {
          nonWsolResiduals.push({ account: addresses[i], mint: base58Encode(b.subarray(0, 32)), residualUnits: (postAmt - preAmt).toString() });
        }
      } else if (b) {
        // Newly created payer token account (e.g. idempotent LST ATA holding positive rounding dust): forbid injected authorities.
        if (b.readUInt32LE(72) !== 0 || b.readUInt32LE(129) !== 0) {
          return { ok: false, reason: `PAYER_TOKEN_AUTHORITY_CHANGED (${id})` };
        }
        const postAmt = b.readBigUInt64LE(64);
        // P1-1: rent the payer really contributes to this account. "Not initialized before" covers a missing address
        // and a system-owned one holding dust; lamports already there reduce the allowance; a native WSOL account
        // holds rent + token amount in lamports, and the token amount is never rent.
        if (isUninitializedAccount(pre[i]) && typeof post[i]?.lamports === "bigint" && (declared === null || declared.has(addresses[i]))) {
          const preLamports = pre[i] ? pre[i].lamports : 0n;
          const isNativeWsol = base58Encode(b.subarray(0, 32)) === WSOL_MINT;
          const nonTokenLamports = isNativeWsol ? post[i].lamports - postAmt : post[i].lamports;
          const added = nonTokenLamports > preLamports ? nonTokenLamports - preLamports : 0n;
          newPayerTokenRentLamports += minBig(tokenAccountRentShortfall(preLamports), added);
        }
        if (addresses[i] !== wsolAta && postAmt > 0n) {
          nonWsolResiduals.push({ account: addresses[i], mint: base58Encode(b.subarray(0, 32)), residualUnits: postAmt.toString() });
        }
      }
    }
    const lamportsDelta = post[iPayer].lamports - pre[iPayer].lamports;
    // A not-yet-initialized WSOL account (missing, or dusted by a third party) holds zero WSOL.
    const preWsol = isUninitializedAccount(pre[iWsol]) ? 0n : tokenAmountOf(pre[iWsol], { mint: WSOL_MINT, owner: payer });
    const wsolDelta = tokenAmountOf(post[iWsol], { mint: WSOL_MINT, owner: payer }) - preWsol;
    // The simulated payer post-state is already debited the fee (Agave `validate_fee_payer`): charge it once, not twice.
    // Non-WSOL residual dust is NEVER valued toward `net`: the floor is 100% hard realized SOL+WSOL profit.
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const net = lamportsDelta + wsolDelta;
    const enforceDrop = enforcePayerSolDrop || maxBaseFee !== null;
    const summary = {
      lamportsDelta: lamportsDelta.toString(),
      wsolDelta: wsolDelta.toString(),
      feeLamports: fee.toString(),
      netLamports: net.toString(),
      // Reported only where the rent allowance is enforced, so the 2-hop journal summary keeps its shape.
      ...(enforceDrop && newPayerTokenRentLamports > 0n ? { payerTokenRentLamports: newPayerTokenRentLamports.toString() } : {}),
    };
    if (plan?.payerTokenRentLamports !== undefined && plan?.payerTokenRentLamports !== null) {
      let planRent;
      try {
        planRent = big(plan.payerTokenRentLamports, "plan.payerTokenRentLamports");
      } catch {
        return { ok: false, reason: "PLAN_RENT_INVALID", summary, nonWsolResiduals };
      }
      // The on-chain floor was priced with `planRent`; more rent than that would land below the profit floor.
      if (newPayerTokenRentLamports > planRent) {
        return { ok: false, reason: `PAYER_TOKEN_RENT_ABOVE_PLAN (${newPayerTokenRentLamports} > ${planRent})`, summary, nonWsolResiduals };
      }
    }
    if (enforceDrop) {
      const tip = signed?.analysis?.tipLamports;
      if (typeof tip !== "bigint") return { ok: false, reason: "GUARD_TIP_MISSING", summary, nonWsolResiduals };
      const payerSolDrop = pre[iPayer].lamports - post[iPayer].lamports;
      const allowedDrop = tip + (maxBaseFee ?? fee) + newPayerTokenRentLamports;
      if (payerSolDrop > allowedDrop) {
        return { ok: false, reason: `PAYER_SOL_DROP_EXCEEDED (${payerSolDrop} > ${allowedDrop})`, summary, nonWsolResiduals };
      }
      if (wsolDelta < floor) {
        return { ok: false, reason: `WSOL_BELOW_MIN_PROFIT (${wsolDelta} < ${floor})`, summary, nonWsolResiduals };
      }
    }
    if (gasFloor !== null && post[iPayer].lamports < gasFloor) {
      return { ok: false, reason: `PAYER_BELOW_GAS_FLOOR (${post[iPayer].lamports} < ${gasFloor})`, summary, nonWsolResiduals };
    }
    if (net < floor) return { ok: false, reason: `NET_BELOW_MIN_PROFIT (${net} < ${floor})`, summary, nonWsolResiduals };
    return { ok: true, reason: "OK", summary, nonWsolResiduals };
  };
}
export const flashArbGuard = flashArbNetBalanceGuard;

/**
 * Pure SOLJITO-8 KLend flash-fee verifier: validates configured `SOL_JITO_KLEND_FLASH_FEE_BPS` and, when optional
 * on-chain fee telemetry (`expectedFlashFeeBps` or raw `onchainFlashLoanFeeSf`) is present, refuses if the on-chain
 * reserve fee exceeds the configured bps (`KLEND_FLASH_FEE_EXCEEDS_CONFIG`) or is disabled (`KLEND_FLASH_LOAN_DISABLED`).
 */
export function verifyKlendFlashFeeBps({ flashFeeBps, expectedFlashFeeBps = null, onchainFlashLoanFeeSf = null } = {}) {
  if (flashFeeBps === undefined || flashFeeBps === null || flashFeeBps === "") {
    return { ok: false, reason: "PROFIT_FLOOR_UNCOMPUTABLE: SOL_JITO_KLEND_FLASH_FEE_BPS unset" };
  }
  let configuredBps;
  try {
    configuredBps = big(flashFeeBps, "flashFeeBps");
    if (configuredBps > 10_000n) throw new RangeError("flashFeeBps above 10000");
  } catch (err) {
    return { ok: false, reason: `PROFIT_FLOOR_UNCOMPUTABLE: ${errText(err, 80)}` };
  }
  let onchainBps = null;
  if (onchainFlashLoanFeeSf !== null && onchainFlashLoanFeeSf !== undefined) {
    let sfBps;
    try {
      sfBps = klendFlashFeeSfToBpsCeil(onchainFlashLoanFeeSf);
    } catch (err) {
      if (err?.code === "KLEND_FLASH_LOAN_DISABLED") return { ok: false, reason: "KLEND_FLASH_LOAN_DISABLED", detail: errText(err, 120) };
      return { ok: false, reason: `PROFIT_FLOOR_UNCOMPUTABLE: ${errText(err, 80)}` };
    }
    onchainBps = sfBps;
    if (sfBps > configuredBps) {
      return {
        ok: false,
        reason: "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
        detail: `on-chain KLend flash fee ${sfBps} bps exceeds configured ${configuredBps} bps`,
        configuredFlashFeeBps: configuredBps,
        onchainFlashFeeBps: sfBps,
      };
    }
  }
  if (expectedFlashFeeBps !== null && expectedFlashFeeBps !== undefined) {
    let obsBps;
    try {
      obsBps = big(expectedFlashFeeBps, "expectedFlashFeeBps");
      if (obsBps > 10_000n) throw new RangeError("expectedFlashFeeBps above 10000");
    } catch (err) {
      return { ok: false, reason: `PROFIT_FLOOR_UNCOMPUTABLE: ${errText(err, 80)}` };
    }
    if (onchainBps === null || obsBps > onchainBps) onchainBps = obsBps;
    if (obsBps > configuredBps) {
      return {
        ok: false,
        reason: "KLEND_FLASH_FEE_EXCEEDS_CONFIG",
        detail: `on-chain KLend flash fee ${obsBps} bps exceeds configured ${configuredBps} bps`,
        configuredFlashFeeBps: configuredBps,
        onchainFlashFeeBps: obsBps,
      };
    }
  }
  return { ok: true, reason: "OK", configuredFlashFeeBps: configuredBps, onchainFlashFeeBps: onchainBps };
}

/**
 * Pure exact-BigInt dynamic multi-tier Jito tip auction calibrator for Solana flashloan arbs.
 *
 * With `surplus = gross - minNet` (the tip budget above the profit floor) the bid is
 *   `tip = max(shareTip, min(tierFloor, floorCap))` where
 *   `shareTip = min(maxTip, surplus, max(minTip, surplus * min(targetShareBps, maxTipShareBps)))` (the pre-#748 result
 *   whenever targetShareBps <= maxTipShareBps, as configured by default: 5,000 <= 7,500) and
 *   `floorCap = min(maxTip, surplus, max(minTip, surplus * maxTipShareBps))`.
 * The tier floor is `ceil(P50 * 1.15)` on thin edges, stepping linearly toward `P75` and then `P95` as the edge grows.
 * W68 PR #748 P1-3: before, the tier floor was clamped back down to the target share, so the bid never depended on the
 * curve. Now a busy curve lifts the bid above the target share, but only up to `maxTipShareBps` of the budget and
 * `maxTipLamports`; a quiet curve (tier floor <= share bid) leaves the bid exactly as before. ALWAYS enforces:
 *   1. `grossProfitBeforeTipLamports - tipLamports >= minNetProfitLamports > 0n`
 *   2. `staticMinTipLamports <= tipLamports <= maxTipLamports`
 *   3. Refusal (`ok: false, tipLamports: 0n`) whenever `grossProfitBeforeTipLamports < minNetProfitLamports + staticMinTipLamports`.
 *   4. A tier floor above `floorCap` is never a refusal: the bid is `floorCap` and `belowFloor` is true (a bundle that
 *      does not land costs nothing; a refusal always loses the edge).
 */
export function calibrateFlashArbTipLamports({
  grossProfitBeforeTipLamports,
  minNetProfitLamports,
  tipFloorP50Lamports = DEFAULT_FLASH_TIP_P50_LAMPORTS,
  tipFloorP75Lamports = DEFAULT_FLASH_TIP_P75_LAMPORTS,
  tipFloorP95Lamports = DEFAULT_FLASH_TIP_P95_LAMPORTS,
  targetShareBps = DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
  maxTipLamports = DEFAULT_FLASH_MAX_TIP_LAMPORTS,
  maxTipShareBps = DEFAULT_FLASH_MAX_TIP_SHARE_BPS,
  staticMinTipLamports = DEFAULT_STATIC_MIN_TIP_LAMPORTS,
} = {}) {
  const reject = (reason, extra = {}) => ({
    ok: false,
    reason,
    tier: "REFUSED",
    tipLamports: 0n,
    netProfitAfterTipLamports: 0n,
    grossProfitBeforeTipLamports: 0n,
    minNetProfitLamports: 0n,
    availableForTipLamports: 0n,
    effectiveShareBps: 0n,
    ...extra,
  });
  let gross;
  let minNet;
  let p50;
  let p75;
  let p95;
  let shareBps;
  let maxShareBps;
  let maxTip;
  let minTip;
  try {
    gross = signedBig(grossProfitBeforeTipLamports, "grossProfitBeforeTipLamports");
    minNet = big(minNetProfitLamports, "minNetProfitLamports", { min: 1n });
    p50 = big(tipFloorP50Lamports, "tipFloorP50Lamports");
    p75 = big(tipFloorP75Lamports, "tipFloorP75Lamports");
    p95 = big(tipFloorP95Lamports, "tipFloorP95Lamports");
    shareBps = big(targetShareBps, "targetShareBps");
    if (shareBps > 10_000n) throw new RangeError("targetShareBps must be <= 10000");
    maxShareBps = big(maxTipShareBps, "maxTipShareBps", { min: 1n });
    if (maxShareBps > 10_000n) throw new RangeError("maxTipShareBps must be <= 10000");
    minTip = big(staticMinTipLamports, "staticMinTipLamports", { min: DEFAULT_STATIC_MIN_TIP_LAMPORTS });
    maxTip = big(maxTipLamports, "maxTipLamports", { min: minTip });
  } catch (err) {
    return reject("INVALID_TIP_INPUT", { detail: errText(err, 120) });
  }
  if (p50 > p75 || p75 > p95) {
    return reject("INVALID_TIP_FLOOR_CURVE", { detail: `non-monotonic tip floors p50=${p50} p75=${p75} p95=${p95}` });
  }
  const surplus = gross - minNet;
  if (surplus < minTip) {
    return reject("PROFIT_BELOW_MIN_NET_AND_TIP", {
      grossProfitBeforeTipLamports: gross,
      minNetProfitLamports: minNet,
      availableForTipLamports: surplus > 0n ? surplus : 0n,
    });
  }
  const p50Bid = maxBig(minTip, (p50 * 115n + 99n) / 100n);
  const p75Bid = maxBig(p50Bid, p75);
  const p95Bid = maxBig(p75Bid, p95);
  // The target share never exceeds the max share (as in calibrateJitoBundleBid and the producer's flat tip).
  const shareBid = (surplus * minBig(shareBps, maxShareBps)) / 10_000n;
  const hardCeiling = minBig(surplus, maxTip);
  // Target-share bid (the pre-#748 result; P2-4: on its own it never hands away > targetShareBps of a thin edge).
  const shareTip = minBig(hardCeiling, maxBig(minTip, shareBid));
  // Tier floor from the P50 / P75 / P95 curve, by edge size.
  let tierFloor;
  if (surplus < p50Bid) {
    tierFloor = p50Bid;
  } else if (surplus < 2n * p75Bid) {
    const span = 2n * p75Bid - p50Bid;
    tierFloor = span > 0n ? p50Bid + ((p75Bid - p50Bid) * (surplus - p50Bid)) / span : p75Bid;
  } else if (surplus < 2n * p95Bid) {
    const span = 2n * p95Bid - 2n * p75Bid;
    tierFloor = span > 0n ? p75Bid + ((p95Bid - p75Bid) * (surplus - 2n * p75Bid)) / span : p95Bid;
  } else {
    tierFloor = p95Bid;
  }
  // The floor lifts the bid only up to maxTipShareBps of the budget and maxTip; above that it bids the cap (never refuses).
  const floorCapLamports = minBig(hardCeiling, maxBig(minTip, (surplus * maxShareBps) / 10_000n));
  const tipLamports = maxBig(shareTip, minBig(tierFloor, floorCapLamports));
  const desired = maxBig(tierFloor, shareBid);
  const belowFloor = tipLamports < tierFloor;
  let tier;
  if (desired > maxTip && tipLamports === maxTip) tier = "MAX_TIP_CAPPED";
  else if (tipLamports < p50Bid) tier = "THIN_SHARE_CAPPED";
  else if (tipLamports === p50Bid) tier = "THIN_P50";
  else if (tipLamports < p75Bid) tier = "THIN_TO_P75";
  else if (tipLamports < p95Bid) tier = "MEDIUM_P75_TO_P95";
  else if (tipLamports === p95Bid) tier = "HIGH_P95";
  else tier = "WHALE_SHARE";
  const netProfitAfterTipLamports = gross - tipLamports;
  const effectiveShareBps = surplus > 0n ? (tipLamports * 10_000n) / surplus : 0n;
  return {
    ok: true,
    reason: "OK",
    tier,
    tipLamports,
    netProfitAfterTipLamports,
    grossProfitBeforeTipLamports: gross,
    minNetProfitLamports: minNet,
    availableForTipLamports: surplus,
    p50BidLamports: p50Bid,
    p75BidLamports: p75Bid,
    p95BidLamports: p95Bid,
    shareBidLamports: shareBid,
    tierFloorLamports: tierFloor,
    floorCapLamports,
    maxTipShareBps: maxShareBps,
    belowFloor,
    effectiveShareBps,
  };
}

/**
 * Minimum WSOL the final swap must return: borrow + ceil(borrow * flashFeeBps / 10,000) + tip + 5,000 + ceil(cu *
 * price / 1e6) + payerRentLamports + minProfit, exact integers. `payerRentLamports` is the rent the payer's native SOL
 * pays into token accounts this transaction creates (0 when they all exist): it is charged against the trade so a
 * landed bundle never realises less than `minProfitLamports`. `{ ok: false, reason }` when an input is missing or when
 * optional on-chain KLend fee telemetry exceeds configured `SOL_JITO_KLEND_FLASH_FEE_BPS` (`KLEND_FLASH_FEE_EXCEEDS_CONFIG`).
 */
export function flashArbRequiredOut({
  borrowLamports,
  flashFeeBps,
  expectedFlashFeeBps = null,
  onchainFlashLoanFeeSf = null,
  tipLamports,
  computeUnitLimit,
  microLamportsPerCu,
  minProfitLamports,
  payerRentLamports = 0n,
}) {
  const feeCheck = verifyKlendFlashFeeBps({ flashFeeBps, expectedFlashFeeBps, onchainFlashLoanFeeSf });
  if (!feeCheck.ok) return feeCheck;
  try {
    const bps = feeCheck.configuredFlashFeeBps;
    const borrow = big(borrowLamports, "borrowLamports", { min: 1n });
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + (big(computeUnitLimit, "computeUnitLimit") * big(microLamportsPerCu, "microLamportsPerCu") + 999_999n) / 1_000_000n;
    const flashFee = (borrow * bps + 9_999n) / 10_000n;
    const rent = big(payerRentLamports ?? 0n, "payerRentLamports");
    return { ok: true, lamports: borrow + flashFee + big(tipLamports, "tipLamports") + fee + rent + big(minProfitLamports, "minProfitLamports", { min: 1n }) };
  } catch (err) {
    return { ok: false, reason: `PROFIT_FLOOR_UNCOMPUTABLE: ${errText(err, 80)}` };
  }
}

/** Leg-2 quote with the widest slippage (<= the configured one) whose on-chain minimum still covers `required`. */
export function flooredQuote(q, required) {
  if (q.outAmount < required) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNREACHABLE", `quote ${q.outAmount} < required ${required}`);
  const slip = [q.slippageBps, ((q.outAmount - required) * 10_000n) / q.outAmount].reduce((a, b) => (a < b ? a : b));
  const min = (q.outAmount * (10_000n - slip)) / 10_000n;
  return { ...q, slippageBps: slip, minOutAmount: min, quoteResponse: { ...q.quoteResponse, slippageBps: Number(slip), otherAmountThreshold: min.toString() } };
}

/**
 * W68 execution-time flash re-size: at most 8 round trips = 16 Jupiter quotes, in two parallel waves (about two quote
 * round-trip latencies in all), inside a 400 ms budget (one Solana slot) by default. #766 round 3 (fake Jupiter): at 75 ms
 * per quote 250 ms skips wave 2 and reaches ~91 % (deep pool) / ~82 % (shallow pool) of the grid-optimal net, 400 ms reaches
 * 99.5-100 % for one more round trip (~150 ms); at >= 100 ms per quote both budgets stop after wave 1 (same net, same time).
 */
export const DEFAULT_RESIZE_MAX_EVALUATIONS = 8;
export const DEFAULT_RESIZE_BUDGET_MS = 400;
const RESIZE_WAVE_SIZE = 4;
/** Two legs of one round trip, and every leg built against the newest slot this search saw, may differ by at most this. */
export const DEFAULT_QUOTE_MAX_SLOT_SKEW = 1n;
/** The owner's "arm small" borrow cap (same figure as the producer's default); a re-size never borrows above it. */
export const RESIZE_MAX_BORROW_LAMPORTS = DEFAULT_PRODUCER_MAX_BORROW_LAMPORTS;

/** #766 round 3/4: SOL_JITO_RESIZE_BUDGET_MS bounds (strict integer ms; unset = DEFAULT_RESIZE_BUDGET_MS). */
export const RESIZE_BUDGET_MS_MIN = 50;
export const RESIZE_BUDGET_MS_MAX = 1_000;

/** #766 round 4: strict SOL_JITO_MAX_BORROW_LAMPORTS parser (defined by the producer; one parser everywhere). */
export { parseMaxBorrowLamportsEnv };

/** #766 round 4: strict SOL_JITO_RESIZE_BUDGET_MS (integer ms in [50, 1000]); unset / blank = null (executor default). */
export function parseResizeBudgetMsEnv(env) {
  const raw = env?.SOL_JITO_RESIZE_BUDGET_MS;
  if (raw === undefined || raw === null || String(raw).trim() === "") return null;
  return parseResizeBudgetMsValue(String(raw).trim(), "SOL_JITO_RESIZE_BUDGET_MS");
}

function parseResizeBudgetMsValue(value, label) {
  let n = NaN;
  if (typeof value === "number") n = value;
  else if (typeof value === "bigint") n = value <= 1_000_000n && value >= 0n ? Number(value) : NaN;
  else if (typeof value === "string" && /^\d{1,4}$/.test(value.trim())) n = Number(value.trim());
  if (!Number.isSafeInteger(n) || n < RESIZE_BUDGET_MS_MIN || n > RESIZE_BUDGET_MS_MAX) {
    throw new RangeError(`${label} must be an integer in [${RESIZE_BUDGET_MS_MIN}, ${RESIZE_BUDGET_MS_MAX}]`);
  }
  return n;
}

/**
 * #766 round 4 P1-1: the live runtime's own borrow cap / re-size budget, read at preflight from BOTH the env and
 * `cfg.jitoConfig` (malformed either way throws). The cap is the min of the present caps (neither source can raise the
 * other's ceiling); the budget is the min of the present budgets. null = absent everywhere.
 */
export function resolveRuntimeResizeLimits({ env = {}, cfg = {} } = {}) {
  const caps = [];
  const budgets = [];
  const envCap = parseMaxBorrowLamportsEnv(env);
  if (envCap !== null) caps.push(envCap);
  const envBudget = parseResizeBudgetMsEnv(env);
  if (envBudget !== null) budgets.push(envBudget);
  const jc = cfg?.jitoConfig;
  if (jc !== undefined && jc !== null) {
    if (typeof jc !== "object") throw new RangeError("cfg.jitoConfig must be an object");
    if (jc.maxBorrowLamports !== undefined && jc.maxBorrowLamports !== null) {
      caps.push(big(jc.maxBorrowLamports, "cfg.jitoConfig.maxBorrowLamports", { min: 1n, max: KAMINO_U64_MAX }));
    }
    if (jc.resizeBudgetMs !== undefined && jc.resizeBudgetMs !== null) {
      budgets.push(parseResizeBudgetMsValue(jc.resizeBudgetMs, "cfg.jitoConfig.resizeBudgetMs"));
    }
  }
  return {
    maxBorrowLamports: caps.length ? caps.reduce((a, b) => (b < a ? b : a)) : null,
    resizeBudgetMs: budgets.length ? Math.min(...budgets) : null,
  };
}

/**
 * #766 round 4 P1-1: per-call borrow cap for one runCycle = min(runtime cap, per-call cap). A malformed per-call value is
 * passed through unchanged so `resolveSolExecution` refuses it (INVALID_BORROW_CAP); it is never silently replaced.
 */
export function effectiveCycleBorrowCap(runtimeCap, perCallCap) {
  if (perCallCap === undefined || perCallCap === null) return runtimeCap ?? null;
  let parsed;
  try {
    parsed = big(perCallCap, "maxBorrowLamports", { min: 1n });
  } catch {
    return perCallCap;
  }
  return runtimeCap !== null && runtimeCap !== undefined && runtimeCap < parsed ? runtimeCap : parsed;
}

/**
 * #766 round 3 P1-1: the 50 SOL "arm small" cap holds for every live-producer candidate (it carries a `producer` object)
 * while re-sizing is on: the same predicate as the scanner (`evaluateLstClmmArb`), whether or not `borrowRange` is present,
 * and for 2-hop and 3-hop candidates alike.
 */
export function producerBorrowCapApplies(candidate, cfg = {}) {
  const p = candidate?.producer;
  return cfg?.resizeBorrow !== false && p !== null && typeof p === "object";
}

/** Live KLend WSOL liquidity from a fee reader's answer: absent = null (no live bound); present but malformed refuses. */
function liveLiquidityOf(liveFee) {
  const raw = liveFee && typeof liveFee === "object" ? liveFee.availableLiquidityLamports : undefined;
  if (raw === undefined || raw === null) return null;
  try {
    return big(raw, "availableLiquidityLamports", { min: 0n, max: KAMINO_U64_MAX });
  } catch (err) {
    throw new LiveExecutionRefusal("KLEND_LIQUIDITY_TELEMETRY_INVALID", errText(err, 80));
  }
}

/**
 * Final-borrow ceiling shared by the 2-hop and 3-hop builders: <= `cfgMaxBorrowLamports` (when set), <= 50 SOL when
 * `producerCap`, <= live KLend WSOL liquidity when the reader reports it.
 */
function assertFinalBorrowCeiling(borrow, { cfgMaxBorrowLamports = null, producerCap = false, liquidityLamports = null } = {}) {
  if (cfgMaxBorrowLamports !== null && borrow > cfgMaxBorrowLamports) {
    throw new LiveExecutionRefusal("BORROW_EXCEEDS_CAP", `borrow ${borrow} > maxBorrowLamports ${cfgMaxBorrowLamports}`);
  }
  if (producerCap && borrow > RESIZE_MAX_BORROW_LAMPORTS) {
    throw new LiveExecutionRefusal("BORROW_EXCEEDS_CAP", `borrow ${borrow} > live-producer cap ${RESIZE_MAX_BORROW_LAMPORTS}`);
  }
  if (typeof liquidityLamports === "bigint" && borrow > liquidityLamports) {
    throw new LiveExecutionRefusal("KLEND_INSUFFICIENT_LIQUIDITY", `borrow ${borrow} > live KLend liquidity ${liquidityLamports}`);
  }
}

/** Quote errors that only mean "no usable round trip at this size": a budget abort, or a non-429 4xx (e.g. no route). */
function resizeErrorIsLocal(err) {
  const code = String(err?.code ?? "");
  return code === "JUPITER_ABORTED" || (/^JUPITER_HTTP_4\d\d$/.test(code) && code !== "JUPITER_HTTP_429");
}

/**
 * Two-wave parallel search for the borrow with the best score on the `step` grid in [lo, hi]. Wave 1 evaluates the
 * producer's size (when inside [lo, hi]) and probes across the range, all at once; wave 2 evaluates up to four sizes
 * bracketing wave 1's best, all at once. Wave 2 is skipped when wave 1's best is at the cap, nothing is feasible, or the
 * budget would not cover a second wave.
 *
 * `evaluate(borrow, { signal, observeSlot })` resolves to `{ feasible, score, slot, maxSlot, ... }` (`slot` = the older leg's
 * context slot, `maxSlot` = the newer one; omit both for slot-free callers) or null. `observeSlot(slot)` records a context
 * slot as soon as a quote resolves (#766 round 3 P1-2): a round trip whose first leg saw a newer slot and whose second leg
 * then failed (no route at that size, budget abort) still raises the newest observed slot, so an older winner is stale.
 * Probe calls get a signal that aborts at the budget (deferred while the producer's own round trip is still running, plus a
 * short grace); the producer's round trip is never budget-aborted (the build needs it anyway). An error that is not local to one size
 * (`resizeErrorIsLocal`: HTTP 429, transport, timeout, any refusal) aborts every call in flight and is rethrown.
 *
 * Only sizes whose legs are within `maxSlotSkew` of the newest slot any call observed can win; the producer's size wins
 * ties, then the smaller size. When the only feasible sizes are stale, the best one is quoted once more if the evaluation
 * cap allows, else the result is `QUOTE_SLOT_STALE` with no legs. With nothing feasible the producer's own (infeasible)
 * evaluation is returned so the build refuses with its exact reason, without quoting again.
 */
export async function resizeFlashBorrow({
  producerBorrow,
  lo,
  hi,
  step,
  evaluate,
  maxEvaluations = DEFAULT_RESIZE_MAX_EVALUATIONS,
  budgetMs = DEFAULT_RESIZE_BUDGET_MS,
  nowFn = Date.now,
  maxSlotSkew = DEFAULT_QUOTE_MAX_SLOT_SKEW,
}) {
  const results = new Map();
  let evaluations = 0;
  const startMs = nowFn();
  const out = (fields) => ({ borrowLamports: producerBorrow, resized: false, evaluations, result: null, waves: 0, elapsedMs: nowFn() - startMs, ...fields });
  if (!(step > 0n && lo >= 1n && hi >= lo)) return out({ reason: "RESIZE_RANGE_EMPTY" });
  const top = lo + ((hi - lo) / step) * step;
  const snap = (b) => (b <= lo ? lo : b >= top ? top : lo + ((b - lo) / step) * step);
  const stop = new AbortController();
  const budget = new AbortController();
  const abortBudget = () => budget.abort();
  stop.signal.addEventListener("abort", abortBudget, { once: true });
  // Probes abort at the budget, except while the producer's own round trip (needed by the build anyway) is still running:
  // then they may finish alongside it, plus a grace of a quarter of its duration (<= budgetMs), so wave 1 adds no latency.
  let deadlinePassed = false;
  let producerPending = false;
  let graceTimer = null;
  const timer = setTimeout(() => {
    deadlinePassed = true;
    if (!producerPending) abortBudget();
  }, Math.max(0, budgetMs));
  timer.unref?.();
  let fatal = null;
  // Newest context slot seen by ANY quote of this search, completed round trip or not (P1-2 round 3).
  let observedSlot = null;
  const observeSlot = (s) => {
    if (typeof s === "bigint" && (observedSlot === null || s > observedSlot)) observedSlot = s;
  };
  const runOnce = async (b, signal) => {
    evaluations += 1;
    try {
      return (await evaluate(b, { signal, observeSlot })) ?? null;
    } catch (err) {
      if (resizeErrorIsLocal(err)) return null;
      if (fatal === null) fatal = err;
      stop.abort();
      return null;
    }
  };
  const runProducer = async (b) => {
    producerPending = true;
    const t0 = nowFn();
    try {
      return await runOnce(b, stop.signal);
    } finally {
      producerPending = false;
      if (deadlinePassed && !budget.signal.aborted) {
        graceTimer = setTimeout(abortBudget, Math.min(budgetMs, Math.max(10, Math.ceil((nowFn() - t0) / 4))));
        graceTimer.unref?.();
      }
    }
  };
  const wave = async (sizes) => {
    const fresh = [...new Set(sizes)].filter((b) => !results.has(b)).slice(0, Math.max(0, maxEvaluations - evaluations));
    await Promise.all(fresh.map(async (b) => results.set(b, await (b === producerBorrow ? runProducer(b) : runOnce(b, budget.signal)))));
    if (fatal !== null) throw fatal;
    return fresh.length;
  };
  const feasible = (r) => r !== null && (r.feasible ?? (r.score !== null && r.score !== undefined)) === true;
  const newestSlot = () =>
    [...results.values()].reduce((acc, r) => (typeof r?.maxSlot === "bigint" && (acc === null || r.maxSlot > acc) ? r.maxSlot : acc), observedSlot);
  const isFresh = (r, newest) => r.slot === undefined || (typeof r.slot === "bigint" && (newest === null || newest - r.slot <= maxSlotSkew));
  const pick = (onlyFresh) => {
    const newest = newestSlot();
    let best = null;
    for (const [b, r] of results) {
      if (b < lo || b > top || !feasible(r) || (onlyFresh && !isFresh(r, newest))) continue;
      if (best === null || r.score > best.r.score || (r.score === best.r.score && best.b !== producerBorrow && (b === producerBorrow || b < best.b))) best = { b, r };
    }
    return best;
  };
  let waves = 0;
  try {
    const span = top - lo;
    const producerIn = producerBorrow >= lo && producerBorrow <= top;
    const fractions = producerIn ? [[1n, 3n], [2n, 3n], [1n, 1n]] : [[1n, 4n], [1n, 2n], [3n, 4n], [1n, 1n]];
    const wave1 = [...(producerIn ? [producerBorrow] : []), ...fractions.map(([n, d]) => snap(lo + (span * n) / d))];
    await wave(wave1.slice(0, RESIZE_WAVE_SIZE));
    waves = 1;
    const first = pick(true);
    const elapsed = nowFn() - startMs;
    // Wave 2 only when it can help (a feasible interior best) and wave 1's duration says a second one fits the budget.
    if (first !== null && first.b !== top && !budget.signal.aborted && elapsed * 2 <= budgetMs && evaluations < maxEvaluations) {
      const seen = [...results.keys()].filter((b) => b >= lo && b <= top).sort((x, y) => (x < y ? -1 : x > y ? 1 : 0));
      const left = seen.filter((b) => b < first.b).at(-1) ?? lo;
      const right = seen.find((b) => b > first.b) ?? top;
      const bracket = [left + (first.b - left) / 3n, left + ((first.b - left) * 2n) / 3n, first.b + (right - first.b) / 3n, first.b + ((right - first.b) * 2n) / 3n]
        .map(snap)
        .filter((b) => b !== first.b);
      if (await wave(bracket.slice(0, RESIZE_WAVE_SIZE))) waves = 2;
    }
    let chosen = pick(true);
    let reason = null;
    if (chosen === null) {
      const stale = pick(false);
      if (stale !== null && evaluations < maxEvaluations) {
        results.set(stale.b, await runOnce(stale.b, stop.signal)); // one re-quote, outside the probe budget
        if (fatal !== null) throw fatal;
        chosen = pick(true);
        if (chosen !== null) reason = "RESIZED_REQUOTED";
      }
      if (chosen === null && stale !== null) return out({ reason: "QUOTE_SLOT_STALE", waves, budgetExceeded: budget.signal.aborted });
    }
    if (chosen === null) {
      const own = results.get(producerBorrow) ?? null;
      return out({ reason: "RESIZE_NO_FEASIBLE_SIZE", waves, result: own && isFresh(own, newestSlot()) ? own : null, budgetExceeded: budget.signal.aborted });
    }
    const resized = chosen.b !== producerBorrow;
    return out({
      borrowLamports: chosen.b,
      resized,
      reason: reason ?? (resized ? "RESIZED" : "PRODUCER_SIZE_BEST"),
      result: chosen.r,
      waves,
      newestSlot: newestSlot(),
      budgetExceeded: budget.signal.aborted,
    });
  } finally {
    clearTimeout(timer);
    if (graceTimer !== null) clearTimeout(graceTimer);
    stop.abort();
  }
}

function candidateId(c) {
  return String(c?.obligationId ?? c?.opportunityId ?? c?.routeId ?? "").slice(0, 96);
}

/** Mints a live 3-hop cycle may touch: exactly the producer's `TRIANGULAR_TOKEN_MINTS` (single source of truth). */
const TRIANGULAR_ALLOWED_MINTS = Object.freeze(new Set(Object.values(TRIANGULAR_TOKEN_MINTS)));

function resolveTriangularMint(symbolOrMint, explicitMint = null) {
  if (isDriftOrDsol(symbolOrMint) || isDriftOrDsol(explicitMint)) {
    return { ok: false, code: "BLOCKED_PROTOCOL_DRIFT", detail: "Drift / dSOL blocked (Hard Line 5)" };
  }
  const notAllowlisted = (m) => ({
    ok: false,
    code: "TRIANGULAR_MINT_NOT_ALLOWLISTED",
    detail: `mint ${String(m).slice(0, 12)} is not in TRIANGULAR_TOKEN_MINTS`,
  });
  const hasExplicit = explicitMint !== undefined && explicitMint !== null && String(explicitMint).trim() !== "";
  if (hasExplicit) {
    const m = String(explicitMint).trim();
    if (!isValidPubkey(m)) return { ok: false, code: "TRIANGULAR_MINT_INVALID", detail: "invalid explicit mint pubkey" };
    if (symbolOrMint !== undefined && symbolOrMint !== null) {
      const sym = String(symbolOrMint).trim();
      if (Object.hasOwn(TRIANGULAR_TOKEN_MINTS, sym) && TRIANGULAR_TOKEN_MINTS[sym] !== m) {
        return { ok: false, code: "TRIANGULAR_MINT_MISMATCH", detail: `token ${sym} does not match mint` };
      }
    }
    return TRIANGULAR_ALLOWED_MINTS.has(m) ? { ok: true, mint: m } : notAllowlisted(m);
  }
  const s = String(symbolOrMint ?? "").trim();
  if (Object.hasOwn(TRIANGULAR_TOKEN_MINTS, s)) return { ok: true, mint: TRIANGULAR_TOKEN_MINTS[s] };
  if (isValidPubkey(s)) return TRIANGULAR_ALLOWED_MINTS.has(s) ? { ok: true, mint: s } : notAllowlisted(s);
  return { ok: false, code: "TRIANGULAR_MINT_INVALID", detail: `unknown triangular token ${s.slice(0, 24)}` };
}

/**
 * Pure fail-closed validator for a 3-hop triangular KLend flash-arb opportunity (`WSOL -> mintA -> mintB -> WSOL`).
 * Runs BEFORE any RPC or Jupiter call: verifies exact 3-leg closed cycle, distinct pools, allowlisted venues,
 * Hard Line 5 (zero Drift / dSOL), exact BigInt borrow bounds, CU <= 1,400,000, and slot freshness within `maxSlotLag`.
 */
export function validateTriangularOpportunity(opportunity, { currentSlot = null, maxSlotLag = DEFAULT_MAX_SLOT_LAG } = {}) {
  const fail = (code, detail = "") => ({ ok: false, code, detail });
  if (!opportunity || typeof opportunity !== "object") return fail("TRIANGULAR_OPPORTUNITY_INVALID", "opportunity must be an object");
  for (const v of [
    opportunity.protocol,
    opportunity.dexVenue,
    opportunity.swapVenue,
    opportunity.flashProvider,
    opportunity.programId,
    opportunity.lstSymbol,
    opportunity.lstMint,
    opportunity.kaminoReserve?.lendingMarket,
    opportunity.kaminoReserve?.address,
  ]) {
    if (isDriftOrDsol(v)) return fail("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL blocked in triangular opportunity");
  }
  if (opportunity.kind !== TRIANGULAR_KIND) {
    return fail("TRIANGULAR_KIND_INVALID", `expected ${TRIANGULAR_KIND}`);
  }
  if (opportunity.flashProvider !== undefined && opportunity.flashProvider !== null && String(opportunity.flashProvider).toLowerCase() !== "klend") {
    return fail("EXECUTION_FLASH_PROVIDER_UNVERIFIED", "3-hop flash arb requires klend");
  }
  let borrowLamports;
  try {
    borrowLamports = big(
      opportunity.borrowLamports ?? opportunity.borrowSolLamports ?? opportunity.producer?.exact?.borrowLamports,
      "borrowLamports",
      { min: 1n },
    );
    if (borrowLamports > KAMINO_U64_MAX) return fail("TRIANGULAR_BORROW_INVALID", "borrowLamports exceeds KAMINO_U64_MAX");
  } catch (err) {
    return fail("TRIANGULAR_BORROW_INVALID", errText(err, 120));
  }
  const rawRoute = opportunity.route ?? opportunity.legs;
  if (!Array.isArray(rawRoute) || rawRoute.length !== 3) {
    return fail("TRIANGULAR_ROUTE_INVALID", "triangular route must have exactly 3 ordered legs");
  }
  if (opportunity.tokens !== undefined && opportunity.tokens !== null) {
    if (!Array.isArray(opportunity.tokens) || opportunity.tokens.length !== 4) {
      return fail("TRIANGULAR_TOKENS_INVALID", "triangular tokens must have 4 entries [WSOL, A, B, WSOL]");
    }
    for (const tok of opportunity.tokens) {
      if (isDriftOrDsol(tok)) return fail("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL token blocked");
    }
  }
  const legs = [];
  const pools = new Set();
  for (let i = 0; i < 3; i += 1) {
    const leg = rawRoute[i];
    if (!leg || typeof leg !== "object") return fail("TRIANGULAR_LEG_INVALID", `leg[${i}] must be an object`);
    for (const v of [leg.tokenIn, leg.tokenOut, leg.inputMint, leg.outputMint, leg.venue, leg.pool, leg.programId, leg.edgeType]) {
      if (isDriftOrDsol(v)) return fail("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL blocked in leg[${i}]`);
    }
    const inRes = resolveTriangularMint(leg.tokenIn, leg.inputMint);
    if (!inRes.ok) return fail(inRes.code, `leg[${i}].in: ${inRes.detail}`);
    const outRes = resolveTriangularMint(leg.tokenOut, leg.outputMint);
    if (!outRes.ok) return fail(outRes.code, `leg[${i}].out: ${outRes.detail}`);
    const venue = String(leg.venue ?? "").trim().toLowerCase();
    if (!ALLOWED_TRIANGULAR_VENUES.has(venue)) {
      return fail("TRIANGULAR_VENUE_UNVERIFIED", `leg[${i}] venue ${venue.slice(0, 32)} is not allowlisted`);
    }
    const pool = String(leg.pool ?? "").trim();
    if (!pool) return fail("TRIANGULAR_POOL_INVALID", `leg[${i}] pool is required`);
    const isSanctum = venue === "sanctum_infinity" || venue === "sanctum_reserve";
    if (!isSanctum && !isValidPubkey(pool)) {
      return fail("TRIANGULAR_POOL_INVALID", `leg[${i}] DEX pool must be a valid base58 pubkey`);
    }
    if (pools.has(pool)) return fail("SAME_POOL_SELF_LOOP", `leg[${i}] reuses pool ${pool.slice(0, 12)}`);
    pools.add(pool);
    if (leg.slot === undefined || leg.slot === null || leg.slot === "") {
      return fail("TRIANGULAR_SLOT_MISSING", `leg[${i}].slot is required`);
    }
    let slot;
    let legCu = null;
    let minAmountOut = null;
    let amountIn = null;
    let amountOut = null;
    try {
      slot = big(leg.slot, `leg[${i}].slot`, { min: 1n });
      if (leg.computeUnits !== undefined && leg.computeUnits !== null) {
        legCu = big(leg.computeUnits, `leg[${i}].computeUnits`, { min: 1n });
        if (legCu > SOL_MAX_TX_COMPUTE_UNITS) return fail("CU_LIMIT_EXCEEDED", `leg[${i}] CU ${legCu} > ${SOL_MAX_TX_COMPUTE_UNITS}`);
      }
      if (leg.minAmountOut !== undefined && leg.minAmountOut !== null) {
        minAmountOut = big(leg.minAmountOut, `leg[${i}].minAmountOut`, { min: 1n });
        if (minAmountOut > KAMINO_U64_MAX) return fail("TRIANGULAR_LEG_INVALID", `leg[${i}].minAmountOut exceeds u64`);
      }
      if (leg.amountIn !== undefined && leg.amountIn !== null) {
        amountIn = big(leg.amountIn, `leg[${i}].amountIn`, { min: 1n });
        if (amountIn > KAMINO_U64_MAX) return fail("TRIANGULAR_LEG_INVALID", `leg[${i}].amountIn exceeds u64`);
      }
      if (leg.amountOut !== undefined && leg.amountOut !== null) {
        amountOut = big(leg.amountOut, `leg[${i}].amountOut`, { min: 1n });
        if (amountOut > KAMINO_U64_MAX) return fail("TRIANGULAR_LEG_INVALID", `leg[${i}].amountOut exceeds u64`);
      }
    } catch (err) {
      return fail("TRIANGULAR_LEG_INVALID", errText(err, 120));
    }
    legs.push({
      hop: i + 1,
      tokenIn: String(leg.tokenIn ?? inRes.mint),
      tokenOut: String(leg.tokenOut ?? outRes.mint),
      inputMint: inRes.mint,
      outputMint: outRes.mint,
      venue,
      edgeType: String(leg.edgeType ?? (isSanctum ? (i === 0 ? "sanctum_mint" : "sanctum_unstake") : "dex")),
      pool,
      slot,
      computeUnits: legCu,
      amountIn,
      amountOut,
      minAmountOut,
    });
  }
  const mintA = legs[0].outputMint;
  const mintB = legs[1].outputMint;
  if (
    legs[0].inputMint !== WSOL_MINT ||
    legs[1].inputMint !== mintA ||
    legs[2].inputMint !== mintB ||
    legs[2].outputMint !== WSOL_MINT ||
    mintA === WSOL_MINT ||
    mintB === WSOL_MINT ||
    mintA === mintB
  ) {
    return fail("TRIANGULAR_CYCLE_NOT_CLOSED", "route must form a closed 3-hop cycle WSOL -> mintA -> mintB -> WSOL with distinct mints");
  }
  const expectedMints = [WSOL_MINT, mintA, mintB, WSOL_MINT];
  if (Array.isArray(opportunity.tokens)) {
    for (let i = 0; i < 4; i += 1) {
      const tokRes = resolveTriangularMint(opportunity.tokens[i]);
      if (!tokRes.ok || tokRes.mint !== expectedMints[i]) {
        return fail("TRIANGULAR_TOKENS_MISMATCH", `tokens[${i}] does not match route mint`);
      }
    }
  }
  let oppCu = null;
  try {
    if (opportunity.computeUnits !== undefined && opportunity.computeUnits !== null) {
      oppCu = big(opportunity.computeUnits, "opportunity.computeUnits", { min: 1n });
    }
  } catch (err) {
    return fail("TRIANGULAR_CU_INVALID", errText(err, 120));
  }
  const sumLegCu = legs.every((l) => l.computeUnits !== null) ? legs.reduce((acc, l) => acc + l.computeUnits, 0n) : null;
  if (oppCu !== null && oppCu > SOL_MAX_TX_COMPUTE_UNITS) {
    return fail("CU_LIMIT_EXCEEDED", `computeUnits ${oppCu} > ${SOL_MAX_TX_COMPUTE_UNITS}`);
  }
  if (sumLegCu !== null && sumLegCu > SOL_MAX_TX_COMPUTE_UNITS) {
    return fail("CU_LIMIT_EXCEEDED", `summed leg computeUnits ${sumLegCu} > ${SOL_MAX_TX_COMPUTE_UNITS}`);
  }
  const computeUnits = oppCu !== null && sumLegCu !== null ? maxBig(oppCu, sumLegCu) : (oppCu ?? sumLegCu ?? DEFAULT_TRIANGULAR_COMPUTE_UNIT_LIMIT);
  if (computeUnits > SOL_MAX_TX_COMPUTE_UNITS) {
    return fail("CU_LIMIT_EXCEEDED", `computeUnits ${computeUnits} > ${SOL_MAX_TX_COMPUTE_UNITS}`);
  }
  let head;
  let lag;
  try {
    const rawHead = currentSlot !== null && currentSlot !== undefined ? currentSlot : opportunity.currentSlot;
    if (rawHead === undefined || rawHead === null || rawHead === "") return fail("HEAD_SLOT_UNAVAILABLE", "currentSlot is required");
    head = big(rawHead, "currentSlot", { min: 1n });
    lag = big(maxSlotLag ?? DEFAULT_MAX_SLOT_LAG, "maxSlotLag", { min: 0n });
  } catch (err) {
    return fail("HEAD_SLOT_UNAVAILABLE", errText(err, 120));
  }
  // The newest slot any input of this plan was observed at: every later read / simulation must have reached it.
  let minContextSlot = legs.reduce((acc, l) => maxBig(acc, l.slot), 0n);
  if (opportunity.producer?.snapshotSlot !== undefined && opportunity.producer?.snapshotSlot !== null) {
    let snapSlot;
    try {
      snapSlot = big(opportunity.producer.snapshotSlot, "snapshotSlot", { min: 1n });
    } catch (err) {
      return fail("TRIANGULAR_SLOT_INVALID", errText(err, 120));
    }
    const fSnap = checkSlotFreshness({ dataSlot: snapSlot, currentSlot: head, maxSlotLag: lag, label: "snapshotSlot" });
    if (!fSnap.ok) return fail(fSnap.reason, fSnap.detail);
    minContextSlot = maxBig(minContextSlot, snapSlot);
  }
  for (let i = 0; i < 3; i += 1) {
    const fLeg = checkSlotFreshness({ dataSlot: legs[i].slot, currentSlot: head, maxSlotLag: lag, label: `leg[${i}].slot` });
    if (!fLeg.ok) return fail(fLeg.reason, fLeg.detail);
  }
  return {
    ok: true,
    borrowLamports,
    mintA,
    mintB,
    mints: expectedMints,
    legs,
    computeUnits,
    currentSlot: head,
    minContextSlot,
    tokens: Array.isArray(opportunity.tokens) ? [...opportunity.tokens] : ["WSOL", legs[0].tokenOut, legs[1].tokenOut, "WSOL"],
  };
}

function normalizeKlendWsolAccounts(klendWsol, payer) {
  const accounts = klendWsol?.ok === true && klendWsol?.accounts ? klendWsol.accounts : klendWsol;
  if (!accounts || typeof accounts !== "object") {
    throw new LiveExecutionRefusal("EXECUTION_UNRESOLVED", klendWsol?.reason ?? "KLEND_WSOL_RESERVE_NOT_CONFIGURED");
  }
  const requiredFields = ["lendingMarket", "lendingMarketAuthority", "reserve", "reserveLiquiditySupply", "reserveLiquidityFeeReceiver"];
  for (const field of requiredFields) {
    const val = accounts[field];
    if (isDriftOrDsol(val)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL in klend.${field}`);
    if (typeof val !== "string" || !isValidPubkey(val)) {
      throw new LiveExecutionRefusal("KLEND_WSOL_RESERVE_INVALID", `invalid klend.${field}`);
    }
  }
  if (!ALLOWED_KLEND_MARKETS.has(accounts.lendingMarket)) {
    throw new LiveExecutionRefusal("KLEND_MARKET_NOT_ALLOWLISTED", "klend lendingMarket is not allowlisted");
  }
  const reserveMint = accounts.reserveLiquidityMint ?? WSOL_MINT;
  if (reserveMint !== WSOL_MINT) {
    throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "klend reserveLiquidityMint must be WSOL");
  }
  const wsolAta = getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT });
  if (accounts.userLiquidity && accounts.userLiquidity !== wsolAta) {
    throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "klend userLiquidity must be payer's WSOL ATA");
  }
  return {
    lendingMarket: accounts.lendingMarket,
    lendingMarketAuthority: accounts.lendingMarketAuthority,
    reserve: accounts.reserve,
    reserveLiquidityMint: WSOL_MINT,
    reserveLiquiditySupply: accounts.reserveLiquiditySupply,
    reserveLiquidityFeeReceiver: accounts.reserveLiquidityFeeReceiver,
    userLiquidity: wsolAta,
    tokenProgram: accounts.tokenProgram ?? SPL_TOKEN_PROGRAM_ID,
  };
}

const SPL_MINT_BYTES = 82;
const MAX_TRIANGULAR_PAYER_RENT_LAMPORTS = 3n * TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS;

/**
 * Pure pre-trade plan of the payer's WSOL / mintA / mintB token accounts for a 3-hop cycle (P1-2, P2-1, #729 round 3).
 * `snapshots` = [wsolAta, ataA, ataB, mintAAccount, mintBAccount] read at `processed` pinned to the plan slot, and
 * `confirmedSnapshots` = [wsolAta, ataA, ataB] read at `confirmed` (null = missing). Both are required.
 *   - each intermediate mint must exist, be owned by the classic SPL Token program and be initialized (a Token-2022
 *     mint, e.g. one charging a transfer fee, is refused: the route credits full minimum-outs and creates classic ATAs);
 *   - a token account counts as existing (no create, rent 0) only when it is the payer's healthy classic account of
 *     that mint at `confirmed` AND at `processed`: classic SPL program, right mint and owner, Initialized (never Frozen),
 *     no delegate, no close authority. Confirmed state does not roll back, and with no close authority and no delegate
 *     only the payer could close it, so the account exists on whichever fork the bundle lands;
 *   - an account not initialized at `confirmed` is created by this plan (`create: true`) and its rent is charged:
 *     `rent-exempt minimum - lamports already there` (the lower of the two reads), even when `processed` already shows
 *     it (an unconfirmed fork may be dropped). A `processed` account it would reuse must still be healthy;
 *   - any other state (a foreign / frozen / delegated / closable account, or one present at confirmed and gone at
 *     processed) refuses.
 * Returns `{ payer, mintA, mintB, contextSlot, confirmedContextSlot, accounts, rentPayableLamports }`; each account is
 * `{ mint, address, exists, create, preLamports, rentPayableLamports }`.
 */
export function planTriangularPayerTokenAccounts({ payer, mintA, mintB, snapshots, confirmedSnapshots, contextSlot = null, confirmedContextSlot = null } = {}) {
  if (!isValidPubkey(payer) || !isValidPubkey(mintA) || !isValidPubkey(mintB)) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INVALID", "payer / mints must be base58 public keys");
  }
  if (!Array.isArray(snapshots) || snapshots.length !== 5) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INVALID", "expected 5 account snapshots [wsolAta, ataA, ataB, mintA, mintB]");
  }
  if (!Array.isArray(confirmedSnapshots) || confirmedSnapshots.length !== 3) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INVALID", "expected 3 confirmed token-account snapshots [wsolAta, ataA, ataB]");
  }
  const mints = [WSOL_MINT, mintA, mintB];
  for (const [i, mint] of [mintA, mintB].entries()) {
    const m = snapshots[3 + i];
    if (!m) throw new LiveExecutionRefusal("TRIANGULAR_MINT_ACCOUNT_MISSING", `mint ${mint.slice(0, 12)} not found on chain`);
    if (m.owner !== SPL_TOKEN_PROGRAM_ID) {
      throw new LiveExecutionRefusal("TRIANGULAR_MINT_NOT_CLASSIC_SPL", `mint ${mint.slice(0, 12)} is owned by ${String(m.owner).slice(0, 12)}, not SPL Token`);
    }
    if (m.data.length !== SPL_MINT_BYTES || m.data[45] !== 1) {
      throw new LiveExecutionRefusal("TRIANGULAR_MINT_INVALID", `mint ${mint.slice(0, 12)} is not an initialized classic SPL mint`);
    }
  }
  let rentPayableLamports = 0n;
  const accounts = mints.map((mint, i) => {
    const address = getAssociatedTokenAddress({ owner: payer, mint });
    const processed = snapshots[i];
    const confirmed = confirmedSnapshots[i];
    const unexpected = (snap, at) => {
      const defect = payerTokenAccountDefect(snap, { payer, mint });
      if (defect) {
        throw new LiveExecutionRefusal("PAYER_TOKEN_ACCOUNT_UNEXPECTED", `token account ${address.slice(0, 12)} at ${at}: ${defect} (not the payer's healthy classic SPL account)`);
      }
    };
    if (!isUninitializedAccount(confirmed)) {
      unexpected(confirmed, "confirmed");
      if (isUninitializedAccount(processed)) {
        throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INCONSISTENT", `token account ${address.slice(0, 12)} exists at confirmed but not at processed`);
      }
      unexpected(processed, "processed");
      return { mint, address, exists: true, create: false, preLamports: processed.lamports, rentPayableLamports: 0n };
    }
    if (!isUninitializedAccount(processed)) unexpected(processed, "processed");
    const confirmedLamports = confirmed ? confirmed.lamports : 0n;
    const preLamports = isUninitializedAccount(processed) && processed ? minBig(processed.lamports, confirmedLamports) : confirmedLamports;
    const rent = tokenAccountRentShortfall(preLamports);
    rentPayableLamports += rent;
    return { mint, address, exists: false, create: true, preLamports, rentPayableLamports: rent };
  });
  const slotOrNull = (v, name) => (v === null || v === undefined ? null : big(v, name));
  return {
    payer,
    mintA,
    mintB,
    contextSlot: slotOrNull(contextSlot, "contextSlot"),
    confirmedContextSlot: slotOrNull(confirmedContextSlot, "confirmedContextSlot"),
    accounts,
    rentPayableLamports,
  };
}

/**
 * Reads the payer's three token accounts and the two intermediate mints at `processed`, pinned to `minContextSlot`
 * (the plan slot: an answer from an older slot, or with no context slot, refuses — P1-3), and, in the same round trip,
 * the three token accounts at `confirmed` (existence proof: a create is skipped only for an account that exists there).
 * Returns `planTriangularPayerTokenAccounts(...)`.
 */
export async function readTriangularPayerTokenState({ rpc, payer, mintA, mintB, minContextSlot = null } = {}) {
  if (!rpc || typeof rpc.getMultipleAccounts !== "function") {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_UNAVAILABLE", "rpc.getMultipleAccounts is required to read the payer token accounts");
  }
  const pin = minContextSlot === null || minContextSlot === undefined ? null : big(minContextSlot, "minContextSlot", { min: 1n, max: BigInt(Number.MAX_SAFE_INTEGER) });
  const atas = [
    getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT }),
    getAssociatedTokenAddress({ owner: payer, mint: mintA }),
    getAssociatedTokenAddress({ owner: payer, mint: mintB }),
  ];
  const keys = [...atas, mintA, mintB];
  let res;
  let resConfirmed;
  try {
    [res, resConfirmed] = await Promise.all([
      rpc.getMultipleAccounts(keys, { encoding: "base64", commitment: "processed", ...(pin !== null ? { minContextSlot: Number(pin) } : {}) }),
      rpc.getMultipleAccounts(atas, { encoding: "base64", commitment: "confirmed" }),
    ]);
  } catch (err) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_READ_FAILED", errText(err, 160));
  }
  const values = res?.value;
  if (!Array.isArray(values) || values.length !== keys.length) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_READ_FAILED", "getMultipleAccounts returned a malformed value array");
  }
  const confirmedValues = resConfirmed?.value;
  if (!Array.isArray(confirmedValues) || confirmedValues.length !== atas.length) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_READ_FAILED", "confirmed getMultipleAccounts returned a malformed value array");
  }
  let contextSlot = null;
  if (res?.context?.slot !== undefined && res?.context?.slot !== null) {
    try {
      contextSlot = big(res.context.slot, "context.slot");
    } catch {
      throw new LiveExecutionRefusal("PLAN_SLOT_UNVERIFIABLE", "getMultipleAccounts returned an invalid context.slot");
    }
  }
  if (pin !== null) {
    if (contextSlot === null) throw new LiveExecutionRefusal("PLAN_SLOT_UNVERIFIABLE", "getMultipleAccounts omitted context.slot");
    if (contextSlot < pin) throw new LiveExecutionRefusal("PLAN_SLOT_NOT_REACHED", `token-account read at slot ${contextSlot} < plan slot ${pin}`);
  }
  let confirmedContextSlot = null;
  try {
    if (resConfirmed?.context?.slot !== undefined && resConfirmed?.context?.slot !== null) confirmedContextSlot = big(resConfirmed.context.slot, "context.slot");
  } catch {
    confirmedContextSlot = null;
  }
  let snapshots;
  let confirmedSnapshots;
  try {
    snapshots = values.map((v, i) => decodeAccountSnapshot(v, `payerTokenState[${i}]`));
    confirmedSnapshots = confirmedValues.map((v, i) => decodeAccountSnapshot(v, `payerTokenState.confirmed[${i}]`));
  } catch (err) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_READ_FAILED", errText(err, 160));
  }
  return planTriangularPayerTokenAccounts({ payer, mintA, mintB, snapshots, confirmedSnapshots, contextSlot, confirmedContextSlot });
}

/**
 * RPC view for the live executor that pins the pre-state read and the simulation to a plan's minimum context slot
 * (P1-3). While a pin is set, `getMultipleAccounts` and `simulateTransaction` carry `minContextSlot >= pin` and an
 * answer from an older slot (or with no context slot) throws a `LiveExecutionRefusal`. `pinMinContextSlot(slot)`
 * returns a release function that clears only its own pin. Every other method is the wrapped client's.
 */
export function createSlotPinnedRpc(rpc) {
  let active = null; // { slot }
  const withPin = (opts, pin) => {
    const prior = opts?.minContextSlot;
    const floor = typeof prior === "number" && Number.isSafeInteger(prior) && BigInt(prior) > pin ? BigInt(prior) : pin;
    return { ...(opts ?? {}), minContextSlot: Number(floor) };
  };
  const check = (res, pin, code, what) => {
    const raw = res?.context?.slot;
    let slot = null;
    try {
      if (raw !== undefined && raw !== null) slot = big(raw, "context.slot");
    } catch {
      slot = null;
    }
    if (slot === null) throw new LiveExecutionRefusal("PLAN_SLOT_UNVERIFIABLE", `${what} returned no usable context.slot`);
    if (slot < pin) throw new LiveExecutionRefusal(code, `${what} at slot ${slot} < plan slot ${pin}`);
    return res;
  };
  return {
    ...rpc,
    pinMinContextSlot(slot) {
      const token = { slot: big(slot, "minContextSlot", { min: 1n, max: BigInt(Number.MAX_SAFE_INTEGER) }) };
      active = token;
      return () => {
        if (active === token) active = null;
      };
    },
    pinnedMinContextSlot: () => (active ? active.slot : null),
    async getMultipleAccounts(pubkeys, opts) {
      const pin = active?.slot ?? null;
      if (pin === null) return opts === undefined ? rpc.getMultipleAccounts(pubkeys) : rpc.getMultipleAccounts(pubkeys, opts);
      const base = opts ?? { encoding: "base64", commitment: "processed" };
      return check(await rpc.getMultipleAccounts(pubkeys, withPin(base, pin)), pin, "PRESTATE_SLOT_BEHIND_PLAN", "pre-state read");
    },
    async simulateTransaction(base64, opts) {
      const pin = active?.slot ?? null;
      if (pin === null) return rpc.simulateTransaction(base64, opts);
      return check(await rpc.simulateTransaction(base64, withPin(opts, pin)), pin, "SIM_SLOT_BEHIND_PLAN", "simulation");
    },
  };
}

function estimateTriangularGrossBeforeTip(opportunity, txFeeLamports) {
  if (opportunity?.grossProfitBeforeTipLamports !== undefined && opportunity?.grossProfitBeforeTipLamports !== null) {
    return signedBig(opportunity.grossProfitBeforeTipLamports, "grossProfitBeforeTipLamports");
  }
  const ex = opportunity?.producer?.exact;
  if (ex && ex.surplusLamports !== undefined && ex.surplusLamports !== null) {
    return signedBig(ex.surplusLamports, "producer.exact.surplusLamports") - txFeeLamports;
  }
  if (opportunity?.netProfitLamports !== undefined && opportunity?.netProfitLamports !== null) {
    const net = signedBig(opportunity.netProfitLamports, "netProfitLamports");
    const priorTip = ex?.tipLamports !== undefined && ex?.tipLamports !== null ? big(ex.tipLamports, "producer.exact.tipLamports") : 0n;
    return net + priorTip;
  }
  return null;
}

/**
 * Real atomic 3-hop triangular KLend flash-loan instruction builder (`WSOL -> mintA -> mintB -> WSOL`).
 *
 * Fail-closed BEFORE any RPC/Jupiter call: closed 3-hop cycle, distinct pools, zero Drift / dSOL, exact BigInt borrow,
 * fresh slots within `maxSlotLag`, CU <= 1,400,000, and mandatory dynamic KLend flash-fee read via `klendFlashFeeReader`.
 * Builds 3 chained ExactIn swap legs (via `jupiterClient` with `checkJupiterV6SwapInstruction` byte-exact verification,
 * or verified injected `legBuilders`), calibrates the Jito tip with `calibrateFlashArbTipLamports`, floors leg 3 on chain
 * (R-219), wraps inside `kaminoFlashBorrowIx` ... `kaminoFlashRepayIx(borrowInstructionIndex)` + `jitoTipIx`, verifies
 * Hard Line 5, `validateAtomicLayout`, `assertFlashArbProfitFloor`, and Solana v0 MTU wire size (<= 1,232 bytes).
 *
 * Mints come only from `TRIANGULAR_TOKEN_MINTS` and must be classic SPL mints on chain. `payerTokenState` (from
 * `readTriangularPayerTokenState`, else read here through `rpc` pinned to the plan slot) says which of the payer's three
 * token accounts exist: the rent the idempotent creates will debit is charged in the tip calibration and in the
 * on-chain minimum-out. Jupiter legs may not reuse a pool across legs. The result carries `minContextSlot` and
 * `payerTokenRentLamports` for the simulation guard.
 */
export async function buildTriangularFlashArbInstructions({
  opportunity,
  payer,
  tipAccount,
  rpc = null,
  jupiterClient = null,
  jupiter = null,
  legBuilders = null,
  klendWsol = null,
  klendFlashFeeReader = null,
  cfg = {},
  recentBlockhash = null,
  addressLookupTables = null,
  payerTokenState = null,
} = {}) {
  if (isDriftOrDsol(payer)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL payer");
  if (!isValidPubkey(payer)) throw new LiveExecutionRefusal("PAYER_INVALID", "payer must be a valid base58 public key");
  if (isDriftOrDsol(tipAccount)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL tipAccount");
  if (!JITO_TIP_ACCOUNTS.includes(tipAccount)) {
    throw new LiveExecutionRefusal("TIP_ACCOUNT_NOT_VERIFIED", "tipAccount is not a verified Jito tip account");
  }
  const klendAccounts = normalizeKlendWsolAccounts(klendWsol, payer);
  const v = validateTriangularOpportunity(opportunity, {
    currentSlot: cfg.currentSlot ?? opportunity?.currentSlot ?? null,
    maxSlotLag: cfg.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
  });
  if (!v.ok) throw new LiveExecutionRefusal(v.code, v.detail);

  const jup = jupiterClient ?? jupiter;
  const hasLegBuilders =
    typeof legBuilders === "function" ||
    (Array.isArray(legBuilders) && legBuilders.length === 3 && legBuilders.every((fn) => typeof fn === "function"));
  const hasJupiter = Boolean(jup && typeof jup.quote === "function" && typeof jup.swapInstructions === "function");
  if (!hasLegBuilders && !hasJupiter) {
    throw new LiveExecutionRefusal("EXECUTION_UNRESOLVED", "SWAP_PROVIDER_NOT_CONFIGURED");
  }
  if (typeof klendFlashFeeReader !== "function") {
    throw new LiveExecutionRefusal("KLEND_FEE_READER_REQUIRED", "snapshot-backed klendFlashFeeReader is required for 3-hop flash arb");
  }

  let cuLimit = v.computeUnits;
  let cuPrice;
  let slippageBps;
  let minProfitLamports;
  let maxTipLamports;
  let maxTxBytes;
  let cfgMaxBorrowLamports = null;
  try {
    if (cfg.computeUnitLimit !== undefined && cfg.computeUnitLimit !== null) {
      const cfgCu = big(cfg.computeUnitLimit, "computeUnitLimit", { min: 1n });
      if (cfgCu > SOLANA_MAX_COMPUTE_UNITS) {
        throw new LiveExecutionRefusal("CU_LIMIT_EXCEEDED", `computeUnitLimit ${cfgCu} > ${SOLANA_MAX_COMPUTE_UNITS}`);
      }
      cuLimit = maxBig(cuLimit, cfgCu);
    }
    if (cuLimit > SOLANA_MAX_COMPUTE_UNITS) {
      throw new LiveExecutionRefusal("CU_LIMIT_EXCEEDED", `computeUnitLimit ${cuLimit} > ${SOLANA_MAX_COMPUTE_UNITS}`);
    }
    cuPrice = big(cfg.microLamportsPerCu ?? 0n, "microLamportsPerCu");
    slippageBps = big(cfg.slippageBps ?? opportunity.slippageBufferBp ?? DEFAULT_LIVE_SLIPPAGE_BPS, "slippageBps");
    if (slippageBps > 5_000n) throw new RangeError("slippageBps above 5000 is refused");
    minProfitLamports = big(cfg.minProfitLamports ?? 50_000n, "minProfitLamports", { min: 1n });
    maxTipLamports = big(cfg.maxTipLamports ?? DEFAULT_FLASH_MAX_TIP_LAMPORTS, "maxTipLamports", {
      min: DEFAULT_STATIC_MIN_TIP_LAMPORTS,
    });
    maxTxBytes = Number(big(cfg.maxTxBytes ?? SOLANA_MAX_TX_BYTES, "maxTxBytes", { min: 1n, max: BigInt(SOLANA_MAX_TX_BYTES) }));
    if (cfg.maxBorrowLamports !== undefined && cfg.maxBorrowLamports !== null) {
      cfgMaxBorrowLamports = big(cfg.maxBorrowLamports, "maxBorrowLamports", { min: 1n });
    }
  } catch (err) {
    if (err instanceof LiveExecutionRefusal) throw err;
    throw new LiveExecutionRefusal("TRIANGULAR_CONFIG_INVALID", errText(err, 120));
  }

  // Static check on configured flashFeeBps BEFORE invoking the async reader or swap quotes.
  const staticFeeCheck = verifyKlendFlashFeeBps({ flashFeeBps: cfg.flashFeeBps });
  if (!staticFeeCheck.ok) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", staticFeeCheck.reason);

  // Dynamic snapshot-backed KLend flash fee read (fail closed on missing / stale / exceeded / disabled).
  const liveFee = await klendFlashFeeReader({ rpc, reserve: klendAccounts.reserve });
  const expectedFlashFeeBps = liveFee && typeof liveFee === "object" ? (liveFee.expectedFlashFeeBps ?? null) : null;
  const onchainFlashLoanFeeSf =
    liveFee && typeof liveFee === "object" ? (liveFee.flashLoanFeeSf ?? liveFee.onchainFlashLoanFeeSf ?? null) : null;
  if (!liveFee || typeof liveFee !== "object" || onchainFlashLoanFeeSf === null) {
    throw new LiveExecutionRefusal("KLEND_FEE_TELEMETRY_MISSING", "klendFlashFeeReader omitted flashLoanFeeSf");
  }
  const feeCheck = verifyKlendFlashFeeBps({
    flashFeeBps: cfg.flashFeeBps,
    expectedFlashFeeBps,
    onchainFlashLoanFeeSf,
  });
  if (!feeCheck.ok) {
    const code =
      feeCheck.reason === "KLEND_FLASH_FEE_EXCEEDS_CONFIG" || feeCheck.reason === "KLEND_FLASH_LOAN_DISABLED"
        ? feeCheck.reason
        : "PROFIT_FLOOR_UNCOMPUTABLE";
    throw new LiveExecutionRefusal(code, feeCheck.detail ?? feeCheck.reason);
  }
  // #766 round 3 P1-1: the 3-hop borrow is bounded like the 2-hop one, before any quote: the operator's cap, the 50 SOL
  // live-producer cap and the live KLend WSOL liquidity from the same snapshot read.
  assertFinalBorrowCeiling(v.borrowLamports, {
    cfgMaxBorrowLamports,
    producerCap: producerBorrowCapApplies(opportunity, cfg),
    liquidityLamports: liveLiquidityOf(liveFee),
  });
  const txFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
  const flashFeeLamports = (v.borrowLamports * feeCheck.configuredFlashFeeBps + 9_999n) / 10_000n;

  // P1-2 / P2-1: which payer token accounts exist, and are both intermediate mints classic SPL? The rent the three
  // idempotent creates will debit from the payer is a cost of this trade (never guessed: no state, no plan).
  const tokenState =
    payerTokenState ?? (await readTriangularPayerTokenState({ rpc, payer, mintA: v.mintA, mintB: v.mintB, minContextSlot: v.minContextSlot }));
  if (
    !tokenState ||
    typeof tokenState !== "object" ||
    tokenState.payer !== payer ||
    tokenState.mintA !== v.mintA ||
    tokenState.mintB !== v.mintB ||
    typeof tokenState.rentPayableLamports !== "bigint" ||
    tokenState.rentPayableLamports < 0n ||
    tokenState.rentPayableLamports > MAX_TRIANGULAR_PAYER_RENT_LAMPORTS
  ) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INVALID", "payer token-account state does not match this plan");
  }
  // #729 round 3: exactly the cycle's three classic ATAs, each with an explicit create decision and rent budget.
  const expectedAtaMints = [WSOL_MINT, v.mintA, v.mintB];
  if (
    !Array.isArray(tokenState.accounts) ||
    tokenState.accounts.length !== 3 ||
    tokenState.accounts.some(
      (a, i) =>
        !a ||
        a.mint !== expectedAtaMints[i] ||
        a.address !== getAssociatedTokenAddress({ owner: payer, mint: expectedAtaMints[i] }) ||
        typeof a.create !== "boolean" ||
        typeof a.rentPayableLamports !== "bigint" ||
        a.rentPayableLamports < 0n ||
        (!a.create && a.rentPayableLamports !== 0n),
    ) ||
    tokenState.accounts.reduce((acc, a) => acc + a.rentPayableLamports, 0n) !== tokenState.rentPayableLamports
  ) {
    throw new LiveExecutionRefusal("PAYER_TOKEN_STATE_INVALID", "payer token-account state must declare the cycle's three ATAs with create decisions");
  }
  if (typeof tokenState.contextSlot !== "bigint") {
    throw new LiveExecutionRefusal("PLAN_SLOT_UNVERIFIABLE", "payer token-account state carries no context slot");
  }
  if (tokenState.contextSlot < v.minContextSlot) {
    throw new LiveExecutionRefusal("PLAN_SLOT_NOT_REACHED", `token-account state at slot ${tokenState.contextSlot} < plan slot ${v.minContextSlot}`);
  }
  const payerRentLamports = tokenState.rentPayableLamports;

  const calibrateTip = (grossBeforeTip) => {
    if (cfg.fixedTipLamports !== undefined && cfg.fixedTipLamports !== null) {
      const fixed = big(cfg.fixedTipLamports, "fixedTipLamports", { min: DEFAULT_STATIC_MIN_TIP_LAMPORTS });
      if (fixed > maxTipLamports) throw new LiveExecutionRefusal("TIP_ABOVE_MAX_TIP_LAMPORTS", `${fixed} > ${maxTipLamports}`);
      if (grossBeforeTip - fixed < minProfitLamports) {
        throw new LiveExecutionRefusal("PROFIT_FLOOR_UNREACHABLE", `gross ${grossBeforeTip} - tip ${fixed} < minProfit ${minProfitLamports}`);
      }
      return {
        ok: true,
        tier: "FIXED",
        tipLamports: fixed,
        netProfitAfterTipLamports: grossBeforeTip - fixed,
        grossProfitBeforeTipLamports: grossBeforeTip,
        minNetProfitLamports: minProfitLamports,
      };
    }
    const cal = calibrateFlashArbTipLamports({
      grossProfitBeforeTipLamports: grossBeforeTip,
      minNetProfitLamports: minProfitLamports,
      tipFloorP50Lamports: cfg.tipFloorP50Lamports ?? DEFAULT_FLASH_TIP_P50_LAMPORTS,
      tipFloorP75Lamports: cfg.tipFloorP75Lamports ?? DEFAULT_FLASH_TIP_P75_LAMPORTS,
      tipFloorP95Lamports: cfg.tipFloorP95Lamports ?? DEFAULT_FLASH_TIP_P95_LAMPORTS,
      targetShareBps: cfg.targetShareBps ?? cfg.targetTipShareBp ?? DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
      maxTipLamports,
      maxTipShareBps: cfg.maxTipShareBps ?? cfg.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS,
    });
    if (!cal.ok) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNREACHABLE", cal.reason);
    if (cal.tipLamports < DEFAULT_STATIC_MIN_TIP_LAMPORTS || cal.tipLamports > maxTipLamports) {
      throw new LiveExecutionRefusal("TIP_OUT_OF_BOUNDS", `calibrated tip ${cal.tipLamports} out of bounds`);
    }
    if (grossBeforeTip - cal.tipLamports < minProfitLamports) {
      throw new LiveExecutionRefusal("PROFIT_FLOOR_UNREACHABLE", "calibrated tip breaches minProfitLamports");
    }
    return cal;
  };

  const computeRequiredOut = (tip) => {
    const floorRes = flashArbRequiredOut({
      borrowLamports: v.borrowLamports,
      flashFeeBps: cfg.flashFeeBps,
      expectedFlashFeeBps,
      onchainFlashLoanFeeSf,
      tipLamports: tip,
      computeUnitLimit: cuLimit,
      microLamportsPerCu: cuPrice,
      minProfitLamports,
      payerRentLamports,
    });
    if (!floorRes.ok) {
      const code =
        floorRes.reason === "KLEND_FLASH_FEE_EXCEEDS_CONFIG" || floorRes.reason === "KLEND_FLASH_LOAN_DISABLED"
          ? floorRes.reason
          : "PROFIT_FLOOR_UNCOMPUTABLE";
      throw new LiveExecutionRefusal(code, floorRes.detail ?? floorRes.reason);
    }
    return floorRes.lamports;
  };

  // P2-2: the validator's SAME_POOL_SELF_LOOP invariant, applied to the pools Jupiter actually routes through.
  const quotedPoolLeg = new Map();
  const cycleMints = new Set([WSOL_MINT, v.mintA, v.mintB]);
  // #729 round 3: every routePlan step (not only the leg's ends) stays inside the cycle's allow-listed mints, and a pool
  // is used once per leg as well as once per route.
  const assertRoutePlanSteps = (routePlan, legIdx) => {
    if (!Array.isArray(routePlan) || routePlan.length === 0) throw new LiveExecutionRefusal("QUOTE_MALFORMED", `leg[${legIdx}] routePlan missing`);
    const own = new Set();
    for (const [j, step] of routePlan.entries()) {
      const info = step?.swapInfo;
      for (const f of [info?.ammKey, info?.label, info?.inputMint, info?.outputMint]) {
        if (isDriftOrDsol(f)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL in leg[${legIdx}] routePlan`);
      }
      for (const m of [info?.inputMint, info?.outputMint]) {
        if (typeof m !== "string" || !m) throw new LiveExecutionRefusal("QUOTE_MALFORMED", `leg[${legIdx}] routePlan step ${j} has no mint`);
        if (!TRIANGULAR_ALLOWED_MINTS.has(m) || !cycleMints.has(m)) {
          throw new LiveExecutionRefusal("TRIANGULAR_MINT_NOT_ALLOWLISTED", `leg[${legIdx}] routePlan step ${j} touches mint ${m.slice(0, 12)} outside the cycle allowlist`);
        }
      }
      const key = info?.ammKey;
      if (typeof key !== "string" || !key) throw new LiveExecutionRefusal("QUOTE_MALFORMED", `leg[${legIdx}] routePlan step has no ammKey`);
      if (own.has(key)) throw new LiveExecutionRefusal("SAME_POOL_SELF_LOOP", `leg[${legIdx}] reuses pool ${key.slice(0, 12)} within the leg`);
      own.add(key);
    }
    return own;
  };
  const assertDistinctQuotedPools = (q, legIdx) => {
    const own = assertRoutePlanSteps(q.quoteResponse.routePlan, legIdx);
    for (const key of own) {
      if (quotedPoolLeg.has(key)) {
        throw new LiveExecutionRefusal("SAME_POOL_SELF_LOOP", `leg[${legIdx}] reuses pool ${key.slice(0, 12)} of leg[${quotedPoolLeg.get(key)}]`);
      }
    }
    for (const key of own) quotedPoolLeg.set(key, legIdx);
  };

  const assertCleanQuote = (q, expInMint, expOutMint, expInAmt, legIdx) => {
    if (!q || typeof q !== "object" || !q.quoteResponse) {
      throw new LiveExecutionRefusal("QUOTE_MALFORMED", `leg[${legIdx}] quote missing`);
    }
    const qr = q.quoteResponse;
    if (isDriftOrDsol(qr.inputMint) || isDriftOrDsol(qr.outputMint)) {
      throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL mint in leg[${legIdx}] quote`);
    }
    if (qr.inputMint !== expInMint || qr.outputMint !== expOutMint) {
      throw new LiveExecutionRefusal("QUOTE_MISMATCH", `leg[${legIdx}] mints do not match requested hop`);
    }
    if (big(q.inAmount, `leg[${legIdx}].inAmount`, { min: 1n }) !== expInAmt) {
      throw new LiveExecutionRefusal("QUOTE_MISMATCH", `leg[${legIdx}] inAmount differs from chained amount`);
    }
    if (!Array.isArray(qr.routePlan) || qr.routePlan.length === 0) {
      throw new LiveExecutionRefusal("QUOTE_MALFORMED", `leg[${legIdx}] routePlan missing`);
    }
    assertDistinctQuotedPools(q, legIdx);
  };

  const safeChainedMinOut = (q, legIdx) => {
    const out = big(q.outAmount, `leg[${legIdx}].outAmount`, { min: 1n });
    const slip = big(q.slippageBps ?? slippageBps, `leg[${legIdx}].slippageBps`);
    const minFromSlip = (out * (10_000n - slip)) / 10_000n;
    const minOut = q.minOutAmount !== undefined && q.minOutAmount !== null ? big(q.minOutAmount, `leg[${legIdx}].minOutAmount`, { min: 1n }) : minFromSlip;
    const chained = minBig(minOut, minFromSlip);
    if (chained < 1n) throw new LiveExecutionRefusal("TRIANGULAR_LEG_ZERO_OUTPUT", `leg[${legIdx}] chained minOut < 1`);
    return chained;
  };

  // #729 round 3: a swap provider's setup may only be the payer's idempotent classic-ATA create for one of the cycle's
  // three mints (its token accounts pass the same allowlist). It is checked, then dropped: the plan's own creates —
  // emitted only for accounts not proven to exist — are the only ones signed, so no unbudgeted rent is ever paid.
  const ownAtaCreates = new Map(
    [WSOL_MINT, v.mintA, v.mintB].map((mint) => {
      const ix = createAtaIdempotentIx({ payer, mint });
      return [instructionIdentity(ix), mint];
    }),
  );
  const assertSetupInstruction = (ix, legIdx) => {
    if (ix.programId !== ASSOCIATED_TOKEN_PROGRAM_ID) {
      throw new LiveExecutionRefusal("UNEXPECTED_SETUP_INSTRUCTION", `leg[${legIdx}] setup may only create payer ATAs`);
    }
    if (ownAtaCreates.has(instructionIdentity(ix))) return;
    const mint = ix.keys[3]?.pubkey;
    const tokenProgram = ix.keys[5]?.pubkey;
    if (isDriftOrDsol(mint)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL mint in leg[${legIdx}] setup`);
    if (typeof mint === "string" && (!TRIANGULAR_ALLOWED_MINTS.has(mint) || !cycleMints.has(mint))) {
      throw new LiveExecutionRefusal("TRIANGULAR_MINT_NOT_ALLOWLISTED", `leg[${legIdx}] setup creates an account for mint ${mint.slice(0, 12)} outside the cycle allowlist`);
    }
    if (tokenProgram !== undefined && tokenProgram !== SPL_TOKEN_PROGRAM_ID) {
      throw new LiveExecutionRefusal("TOKEN_PROGRAM_UNEXPECTED", `leg[${legIdx}] setup uses token program ${String(tokenProgram).slice(0, 12)}`);
    }
    throw new LiveExecutionRefusal("UNEXPECTED_SETUP_INSTRUCTION", `leg[${legIdx}] setup is not the payer's idempotent ATA create for a cycle mint`);
  };

  let tipCalibration;
  let tipLamports;
  let requiredOutLamports;
  const middleSwapIxs = [];
  const collectedAltKeys = [];
  const legDetails = [];

  if (hasLegBuilders) {
    const builders = typeof legBuilders === "function" ? [legBuilders, legBuilders, legBuilders] : legBuilders;
    const estGross = estimateTriangularGrossBeforeTip(opportunity, txFeeLamports);
    if (estGross === null) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "triangular opportunity missing profit estimate");
    tipCalibration = calibrateTip(estGross - payerRentLamports);
    tipLamports = tipCalibration.tipLamports;
    requiredOutLamports = computeRequiredOut(tipLamports);
    let chainedIn = v.borrowLamports;
    for (let i = 0; i < 3; i += 1) {
      const leg = v.legs[i];
      const built = await builders[i]({
        leg,
        index: i,
        inputMint: leg.inputMint,
        outputMint: leg.outputMint,
        amountIn: chainedIn,
        slippageBps,
        payer,
        ...(i === 2 ? { requiredOutLamports } : {}),
      });
      if (!built || typeof built !== "object" || !built.swapInstruction) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `legBuilder[${i}] omitted swapInstruction`);
      }
      const cleanup = Array.isArray(built.cleanupInstructions) ? built.cleanupInstructions : built.cleanupInstruction ? [built.cleanupInstruction] : [];
      if (cleanup.length > 0) throw new LiveExecutionRefusal("UNEXPECTED_CLEANUP_INSTRUCTION", `leg[${i}] returned unexpected cleanup instructions`);
      const swapIx = normalizeInstruction(built.swapInstruction, `triangular.leg[${i}].swap`);
      if (!SWAP_PROGRAM_IDS.has(swapIx.programId)) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] programId not allowlisted`);
      }
      if (swapIx.programId === JUPITER_V6_PROGRAM_ID) {
        if (!built.quoteResponse) throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] Jupiter swap requires quoteResponse`);
        const check = checkJupiterV6SwapInstruction(instructionToJson(swapIx), built.quoteResponse, built.slippageBps ?? slippageBps, {
          requireAllLegs: true,
          requireSingleLeg: false,
        });
        if (!check.ok) {
          throw new LiveExecutionRefusal(check.reason === "BLOCKED_PROTOCOL_DRIFT" ? "BLOCKED_PROTOCOL_DRIFT" : "SWAP_INSTRUCTION_REJECTED", check.code);
        }
        if (check.payloadGuard !== "BYTE_EXACT") {
          throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] Jupiter swap must be byte-exact route`);
        }
      }
      for (const sIx of Array.isArray(built.setupInstructions) ? built.setupInstructions : []) {
        assertSetupInstruction(normalizeInstruction(sIx, `triangular.leg[${i}].setup`), i);
      }
      if (swapIx.programId === JUPITER_V6_PROGRAM_ID) assertRoutePlanSteps(built.quoteResponse?.routePlan, i);
      for (const altKey of Array.isArray(built.addressLookupTableAddresses) ? built.addressLookupTableAddresses : []) {
        if (isDriftOrDsol(altKey)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL ALT in leg[${i}]`);
        collectedAltKeys.push(altKey);
      }
      middleSwapIxs.push(swapIx);
      const outAmt = built.outAmount !== undefined && built.outAmount !== null ? big(built.outAmount, `leg[${i}].outAmount`, { min: 1n }) : null;
      const minOutAmt = built.minOutAmount !== undefined && built.minOutAmount !== null ? big(built.minOutAmount, `leg[${i}].minOutAmount`, { min: 1n }) : outAmt;
      legDetails.push({
        hop: i + 1,
        inputMint: leg.inputMint,
        outputMint: leg.outputMint,
        venue: leg.venue,
        pool: leg.pool,
        amountIn: chainedIn,
        outAmount: outAmt,
        minOutAmount: minOutAmt,
      });
      if (i < 2) {
        if (!minOutAmt || minOutAmt < 1n) throw new LiveExecutionRefusal("TRIANGULAR_LEG_ZERO_OUTPUT", `leg[${i}] minOutAmount missing`);
        chainedIn = minOutAmt;
      }
    }
  } else {
    const dexOf = (leg) => {
      const label = TRIANGULAR_JUPITER_DEX_LABELS[leg.venue];
      return label ? { dexes: label } : {};
    };
    // 3 chained ExactIn Jupiter v6 legs: WSOL -> mintA -> mintB -> WSOL
    const q1 = await jup.quote({
      inputMint: WSOL_MINT,
      outputMint: v.mintA,
      amount: v.borrowLamports,
      slippageBps,
      ...dexOf(v.legs[0]),
      maxAccounts: 20,
    });
    assertCleanQuote(q1, WSOL_MINT, v.mintA, v.borrowLamports, 0);
    const leg1Chained = safeChainedMinOut(q1, 0);

    const q2 = await jup.quote({
      inputMint: v.mintA,
      outputMint: v.mintB,
      amount: leg1Chained,
      slippageBps,
      ...dexOf(v.legs[1]),
      maxAccounts: 20,
    });
    assertCleanQuote(q2, v.mintA, v.mintB, leg1Chained, 1);
    const leg2Chained = safeChainedMinOut(q2, 1);

    const q3Raw = await jup.quote({
      inputMint: v.mintB,
      outputMint: WSOL_MINT,
      amount: leg2Chained,
      slippageBps,
      ...dexOf(v.legs[2]),
      maxAccounts: 20,
    });
    assertCleanQuote(q3Raw, v.mintB, WSOL_MINT, leg2Chained, 2);

    const liveGrossBeforeTip = q3Raw.outAmount - v.borrowLamports - flashFeeLamports - txFeeLamports - payerRentLamports;
    tipCalibration = calibrateTip(liveGrossBeforeTip);
    tipLamports = tipCalibration.tipLamports;
    requiredOutLamports = computeRequiredOut(tipLamports);
    const q3 = flooredQuote(q3Raw, requiredOutLamports);

    // Every leg uses `useSharedAccounts: false` so `checkJupiterV6SwapInstruction` proves byte-exact amounts on all 3 legs.
    const legQuotes = [q1, q2, q3];
    // The three quotes are final here, so the three /swap-instructions calls go out together (one round trip of
    // latency instead of three). Each response is still verified leg by leg below; any failure refuses the plan.
    const builtLegs = await Promise.all(
      legQuotes.map((quote) => jup.swapInstructions({ quote, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false })),
    );
    for (let i = 0; i < 3; i += 1) {
      const ixObj = builtLegs[i];
      const q = legQuotes[i];
      if (!ixObj || typeof ixObj !== "object" || !ixObj.swapInstruction) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] missing swapInstruction`);
      }
      const cleanup = Array.isArray(ixObj.cleanupInstructions)
        ? ixObj.cleanupInstructions
        : ixObj.cleanupInstruction
          ? [ixObj.cleanupInstruction]
          : [];
      if (cleanup.length > 0) {
        throw new LiveExecutionRefusal("UNEXPECTED_CLEANUP_INSTRUCTION", `leg[${i}] returned cleanup instruction with wrapAndUnwrapSol=false`);
      }
      const swapIx = normalizeInstruction(ixObj.swapInstruction, `triangular.jupiter.leg[${i}].swap`);
      const check = checkJupiterV6SwapInstruction(instructionToJson(swapIx), q.quoteResponse, q.slippageBps, {
        requireAllLegs: true,
        requireSingleLeg: false,
      });
      if (!check.ok) {
        throw new LiveExecutionRefusal(check.reason === "BLOCKED_PROTOCOL_DRIFT" ? "BLOCKED_PROTOCOL_DRIFT" : "SWAP_INSTRUCTION_REJECTED", check.code);
      }
      if (check.payloadGuard !== "BYTE_EXACT") {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] Jupiter swap must use byte-exact global:route`);
      }
      // Pin global:route authority, source ATA, destination ATA, optional dest, and destination mint to the exact hop.
      const expSrcAta = getAssociatedTokenAddress({ owner: payer, mint: v.legs[i].inputMint });
      const expDstAta = getAssociatedTokenAddress({ owner: payer, mint: v.legs[i].outputMint });
      const sk = swapIx.keys;
      if (
        sk.length < 9 ||
        sk[1].pubkey !== payer ||
        sk[2].pubkey !== expSrcAta ||
        sk[3].pubkey !== expDstAta ||
        (sk[4].pubkey !== JUPITER_V6_PROGRAM_ID && sk[4].pubkey !== expDstAta) ||
        sk[5].pubkey !== v.legs[i].outputMint
      ) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTION_REJECTED", `leg[${i}] Jupiter route accounts do not match expected hop ATAs/mint`);
      }
      for (const sIx of Array.isArray(ixObj.setupInstructions) ? ixObj.setupInstructions : []) {
        assertSetupInstruction(normalizeInstruction(sIx, `triangular.jupiter.leg[${i}].setup`), i);
      }
      for (const altKey of Array.isArray(ixObj.addressLookupTableAddresses) ? ixObj.addressLookupTableAddresses : []) {
        if (isDriftOrDsol(altKey)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL ALT in leg[${i}]`);
        collectedAltKeys.push(altKey);
      }
      middleSwapIxs.push(swapIx);
      legDetails.push({
        hop: i + 1,
        inputMint: v.legs[i].inputMint,
        outputMint: v.legs[i].outputMint,
        venue: v.legs[i].venue,
        pool: v.legs[i].pool,
        amountIn: q.inAmount,
        outAmount: q.outAmount,
        minOutAmount: q.minOutAmount,
        slippageBps: q.slippageBps,
      });
    }
  }

  // #729 round 3: create only the accounts not proven to exist at `confirmed`; each one's rent is already in the floor.
  const setup = tokenState.accounts.filter((a) => a.create).map((a) => createAtaIdempotentIx({ payer, mint: a.mint }));
  const instructions = composeFlashArbInstructions({
    payer,
    computeUnitLimit: cuLimit,
    computeUnitPriceMicroLamports: cuPrice,
    flashProvider: "klend",
    borrowLamports: v.borrowLamports,
    klend: klendAccounts,
    setupInstructions: setup,
    middleInstructions: middleSwapIxs,
    tip: { account: tipAccount, lamports: tipLamports },
  });

  // Resolve and validate Address Lookup Tables (Drift & dSOL refused on ALT key AND every address entry).
  let resolvedAlts;
  if (Array.isArray(addressLookupTables)) {
    resolvedAlts = addressLookupTables.map((t, i) => {
      if (!t || typeof t.key !== "string" || !Array.isArray(t.addresses)) {
        throw new LiveExecutionRefusal("ALT_KEY_INVALID", `addressLookupTables[${i}] malformed`);
      }
      if (isDriftOrDsol(t.key) || t.addresses.some((a) => isDriftOrDsol(a))) {
        throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL in addressLookupTables[${i}]`);
      }
      if (!isValidPubkey(t.key) || !t.addresses.every((a) => typeof a === "string" && isValidPubkey(a))) {
        throw new LiveExecutionRefusal("ALT_KEY_INVALID", `invalid pubkey in addressLookupTables[${i}]`);
      }
      return { key: t.key, addresses: [...t.addresses] };
    });
  } else if (collectedAltKeys.length > 0) {
    if (!rpc || typeof rpc.getMultipleAccounts !== "function") {
      throw new LiveExecutionRefusal("ALT_FETCH_MALFORMED", "rpc.getMultipleAccounts required to fetch lookup tables");
    }
    resolvedAlts = await fetchLookupTables(rpc, collectedAltKeys, { strictDsol: true });
  } else {
    resolvedAlts = [];
  }

  const labels = [opportunity.kind, "klend", ...v.legs.map((l) => l.venue), ...v.tokens].filter(Boolean);
  assertNoDrift({ instructions, addressLookupTables: resolvedAlts, labels });
  const layoutAnalysis = validateAtomicLayout(instructions, {
    payer,
    kind: "flash_arb",
    expectedTip: { account: tipAccount, lamports: tipLamports },
    ...(cfg.maxPriorityFeeLamports !== undefined ? { maxPriorityFeeLamports: cfg.maxPriorityFeeLamports } : {}),
  });
  if (layoutAnalysis.flashProvider !== "klend" || layoutAnalysis.borrowLamports !== v.borrowLamports) {
    throw new LiveExecutionRefusal("FLASH_SEQUENCE_INVALID", "KLend flash layout verification mismatch");
  }
  if (layoutAnalysis.swapIndexes.length < 3) {
    throw new LiveExecutionRefusal("TRIANGULAR_ROUTE_INVALID", `expected >= 3 swap instructions, got ${layoutAnalysis.swapIndexes.length}`);
  }
  const profitFloor = assertFlashArbProfitFloor(instructions, {
    payer,
    requiredOutLamports,
    flashFeeBps: cfg.flashFeeBps,
    expectedFlashFeeBps,
    onchainFlashLoanFeeSf,
  });

  // Enforce Solana v0 wire size budget (<= 1,232 bytes with ALTs) BEFORE returning.
  const measureBlockhash = recentBlockhash && isValidPubkey(recentBlockhash) ? recentBlockhash : WSOL_MINT;
  const compiled = compileV0Message({ payer, instructions, recentBlockhash: measureBlockhash, addressLookupTables: resolvedAlts });
  const msgBytes = serializeV0Message(compiled);
  const serializedBytes = 1 + SIGNATURE_BYTES + msgBytes.length;
  if (serializedBytes > maxTxBytes) {
    throw new LiveExecutionRefusal("TX_TOO_LARGE", `3-hop v0 transaction is ${serializedBytes} bytes (> ${maxTxBytes})`);
  }

  const borrowInstructionIndex = 2 + setup.length;
  const repayInstructionIndex = instructions.length - 2;
  return {
    instructions,
    addressLookupTables: resolvedAlts,
    expectedTip: { account: tipAccount, lamports: tipLamports },
    labels,
    borrowLamports: v.borrowLamports,
    requiredOutLamports,
    tipLamports,
    tipCalibration,
    computeUnitLimit: cuLimit,
    serializedBytes,
    borrowInstructionIndex,
    repayInstructionIndex,
    minContextSlot: v.minContextSlot,
    payerTokenRentLamports: payerRentLamports,
    payerTokenAccounts: tokenState.accounts,
    mints: v.mints,
    profitFloor,
    legs: legDetails,
  };
}

/**
 * Turns one executable candidate into `{ ok, build(ctx) -> { instructions, addressLookupTables, expectedTip } }` or
 * `{ ok: false, reason }`. Sources, in order: 3-hop triangular KLend flash arb (when `SOL_JITO_LIVE_TRIANGULAR=1`),
 * an upstream `candidate.execution` block, then the Jupiter LST route.
 */
export function resolveSolExecution(candidate, { rpc, jupiter = null, klendWsol = null, cfg = {} } = {}) {
  const id = candidateId(candidate);
  if (!id) return { ok: false, reason: "CANDIDATE_ID_MISSING" };
  for (const v of [
    candidate?.protocol,
    candidate?.dexVenue,
    candidate?.swapVenue,
    candidate?.flashProvider,
    candidate?.programId,
    candidate?.lstSymbol,
    candidate?.lstMint,
  ]) {
    if (isDriftOrDsol(v)) return { ok: false, reason: "BLOCKED_PROTOCOL_DRIFT" };
  }
  // W68 #766 P1-1: the configured borrow cap is parsed once, before any branch (2-hop, 3-hop, upstream block); a present but
  // malformed cap refuses the plan (never ignored).
  let cfgMaxBorrowLamports = null;
  try {
    if (cfg.maxBorrowLamports !== undefined && cfg.maxBorrowLamports !== null) cfgMaxBorrowLamports = big(cfg.maxBorrowLamports, "maxBorrowLamports", { min: 1n });
  } catch (err) {
    return { ok: false, reason: `INVALID_BORROW_CAP: ${errText(err, 80)}` };
  }
  const producerCap = producerBorrowCapApplies(candidate, cfg);

  // W68: Real atomic 3-hop triangular KLend flash-loan execution (strictly gated by SOL_JITO_LIVE_TRIANGULAR=1).
  if (candidate?.kind === TRIANGULAR_KIND) {
    if (cfg.liveTriangularEnabled !== true) return { ok: false, reason: "TRIANGULAR_LIVE_DISABLED" };
    const v = validateTriangularOpportunity(candidate, {
      currentSlot: cfg.currentSlot ?? candidate?.currentSlot ?? null,
      maxSlotLag: cfg.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
    });
    if (!v.ok) return { ok: false, reason: v.code, ...(v.detail ? { detail: v.detail } : {}) };
    // #766 round 3 P1-1: refuse an over-cap 3-hop borrow at plan time too (the builder checks it again with live liquidity).
    try {
      assertFinalBorrowCeiling(v.borrowLamports, { cfgMaxBorrowLamports, producerCap });
    } catch (err) {
      // #766 round 4: the refusal message already starts with its code ("CODE: detail"); never prefix it twice.
      return { ok: false, reason: errText(err, 120) };
    }
    const hasLegBuilders =
      typeof cfg.triangularLegBuilders === "function" ||
      (Array.isArray(cfg.triangularLegBuilders) &&
        cfg.triangularLegBuilders.length === 3 &&
        cfg.triangularLegBuilders.every((fn) => typeof fn === "function"));
    if (!jupiter && !hasLegBuilders) return { ok: false, reason: "EXECUTION_UNRESOLVED: SWAP_PROVIDER_NOT_CONFIGURED" };
    if (!klendWsol?.ok) return { ok: false, reason: `EXECUTION_UNRESOLVED: ${klendWsol?.reason ?? "KLEND_WSOL_RESERVE_NOT_CONFIGURED"}` };
    if (typeof cfg.klendFlashFeeReader !== "function") {
      return { ok: false, reason: "KLEND_FEE_READER_REQUIRED" };
    }
    const cuLimit = v.computeUnits;
    const cuPrice = big(cfg.microLamportsPerCu ?? 0n, "microLamportsPerCu");
    const txFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
    const maxTipCap = big(cfg.maxTipLamports ?? DEFAULT_FLASH_MAX_TIP_LAMPORTS, "maxTipLamports", {
      min: DEFAULT_STATIC_MIN_TIP_LAMPORTS,
    });
    let estGross;
    try {
      estGross = estimateTriangularGrossBeforeTip(candidate, txFeeLamports);
    } catch (err) {
      return { ok: false, reason: `PROFIT_FLOOR_UNCOMPUTABLE: ${errText(err, 80)}` };
    }
    if (estGross === null) return { ok: false, reason: "TIP_NOT_CALIBRATED" };
    const tipCalibration = calibrateFlashArbTipLamports({
      grossProfitBeforeTipLamports: estGross,
      minNetProfitLamports: cfg.minProfitLamports ?? 50_000n,
      tipFloorP50Lamports: cfg.tipFloorP50Lamports ?? DEFAULT_FLASH_TIP_P50_LAMPORTS,
      tipFloorP75Lamports: cfg.tipFloorP75Lamports ?? DEFAULT_FLASH_TIP_P75_LAMPORTS,
      tipFloorP95Lamports: cfg.tipFloorP95Lamports ?? DEFAULT_FLASH_TIP_P95_LAMPORTS,
      targetShareBps: cfg.targetShareBps ?? cfg.targetTipShareBp ?? DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
      maxTipLamports: maxTipCap,
      maxTipShareBps: cfg.maxTipShareBps ?? cfg.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS,
    });
    if (!tipCalibration.ok) return { ok: false, reason: tipCalibration.reason };
    const tipLamports = tipCalibration.tipLamports;
    const probe = flashArbRequiredOut({
      borrowLamports: v.borrowLamports,
      flashFeeBps: cfg.flashFeeBps,
      expectedFlashFeeBps: candidate?.expectedFlashFeeBps ?? cfg.expectedFlashFeeBps ?? null,
      onchainFlashLoanFeeSf: candidate?.kaminoReserve?.flashLoanFeeSf ?? cfg.onchainFlashLoanFeeSf ?? null,
      tipLamports,
      computeUnitLimit: cuLimit,
      microLamportsPerCu: cuPrice,
      minProfitLamports: cfg.minProfitLamports ?? 50_000n,
    });
    if (!probe.ok) return { ok: false, reason: probe.reason };
    return {
      ok: true,
      source: hasLegBuilders ? "direct_triangular_flash_arb" : "jupiter_triangular_flash_arb",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      txFeeLamports,
      tipCalibration,
      minContextSlot: v.minContextSlot,
      /** Reads which payer token accounts exist (pinned to the plan slot) so the gas check and the floor carry the rent. */
      async prepare({ payer }) {
        return readTriangularPayerTokenState({ rpc, payer, mintA: v.mintA, mintB: v.mintB, minContextSlot: v.minContextSlot });
      },
      async build({ payer, tipAccount, recentBlockhash, payerTokenState = null }) {
        return buildTriangularFlashArbInstructions({
          opportunity: candidate,
          payer,
          tipAccount,
          recentBlockhash,
          payerTokenState,
          rpc,
          jupiterClient: jupiter,
          legBuilders: cfg.triangularLegBuilders ?? null,
          klendWsol,
          klendFlashFeeReader: cfg.klendFlashFeeReader,
          cfg: {
            ...cfg,
            computeUnitLimit: cuLimit,
            // Never exceed the tip budget already verified against the operator gas floor in executor.submit().
            maxTipLamports: minBig(maxTipCap, tipLamports),
          },
        });
      },
    };
  }

  const klendLiq = candidate?.kind === "SOL_LENDING_LIQUIDATION" && !candidate?.execution && candidate?.kaminoLiquidation ? candidate.kaminoLiquidation : null;
  const cuLimit = big(candidate?.execution?.computeUnitLimit ?? (klendLiq ? DEFAULT_LIQUIDATION_COMPUTE_UNIT_LIMIT : cfg.computeUnitLimit) ?? DEFAULT_LIVE_COMPUTE_UNIT_LIMIT, "computeUnitLimit", { min: 1n });
  const cuPrice = big(cfg.microLamportsPerCu ?? 0n, "microLamportsPerCu");
  const txFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
  let tipLamports = typeof candidate?.jito?.optimalTipLamports === "bigint" && cfg.recalibrateTip !== true ? candidate.jito.optimalTipLamports : null;
  let tipCalibration = null;
  if (tipLamports === null) {
    const grossBeforeTip =
      candidate?.grossProfitBeforeTipLamports ??
      (candidate?.grossProfitLamports !== undefined && candidate?.grossProfitLamports !== null
        ? signedBig(candidate.grossProfitLamports, "grossProfitLamports") - txFeeLamports
        : null);
    if (grossBeforeTip !== null) {
      tipCalibration = calibrateFlashArbTipLamports({
        grossProfitBeforeTipLamports: grossBeforeTip,
        minNetProfitLamports: cfg.minProfitLamports ?? 50_000n,
        tipFloorP50Lamports: cfg.tipFloorP50Lamports ?? DEFAULT_FLASH_TIP_P50_LAMPORTS,
        tipFloorP75Lamports: cfg.tipFloorP75Lamports ?? DEFAULT_FLASH_TIP_P75_LAMPORTS,
        tipFloorP95Lamports: cfg.tipFloorP95Lamports ?? DEFAULT_FLASH_TIP_P95_LAMPORTS,
        targetShareBps: cfg.targetShareBps ?? cfg.targetTipShareBp ?? DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
        maxTipLamports: cfg.maxTipLamports ?? DEFAULT_FLASH_MAX_TIP_LAMPORTS,
        maxTipShareBps: cfg.maxTipShareBps ?? cfg.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS,
      });
      if (!tipCalibration.ok) return { ok: false, reason: tipCalibration.reason };
      tipLamports = tipCalibration.tipLamports;
    }
  }
  if (tipLamports === null || tipLamports < 1_000n) return { ok: false, reason: "TIP_NOT_CALIBRATED" };
  // W68 PR #748 P1-1 (defence in depth): whatever produced the tip (scanner plan, upstream execution block, recalibration),
  // the absolute SOL_JITO_MAX_TIP_LAMPORTS / 5 SOL cap is applied here, before any floor or tip instruction is built from it.
  // Lowering the tip only raises net profit; the required-out floor below is computed from the clamped tip.
  let maxTipCapLamports;
  try {
    maxTipCapLamports = big(cfg.maxTipLamports ?? DEFAULT_FLASH_MAX_TIP_LAMPORTS, "maxTipLamports", { min: DEFAULT_STATIC_MIN_TIP_LAMPORTS });
  } catch (err) {
    return { ok: false, reason: `INVALID_TIP_CAP: ${errText(err, 80)}` };
  }
  const tipClampedFromLamports = tipLamports > maxTipCapLamports ? tipLamports : null;
  if (tipClampedFromLamports !== null) tipLamports = maxTipCapLamports;
  const ex = candidate?.execution;
  const baseExpectedFlashFeeBps = ex?.expectedFlashFeeBps ?? candidate?.expectedFlashFeeBps ?? cfg.expectedFlashFeeBps ?? null;
  const baseOnchainFlashLoanFeeSf =
    ex?.klend?.flashLoanFeeSf ?? candidate?.kaminoReserve?.flashLoanFeeSf ?? candidate?.kaminoFlash?.flashLoanFeeSf ?? cfg.onchainFlashLoanFeeSf ?? null;
  const requiredOut = (borrowLamports, feeOverrides = {}) =>
    flashArbRequiredOut({
      borrowLamports,
      flashFeeBps: cfg.flashFeeBps,
      expectedFlashFeeBps: feeOverrides.expectedFlashFeeBps ?? baseExpectedFlashFeeBps,
      onchainFlashLoanFeeSf: feeOverrides.onchainFlashLoanFeeSf ?? baseOnchainFlashLoanFeeSf,
      tipLamports,
      computeUnitLimit: cuLimit,
      microLamportsPerCu: cuPrice,
      minProfitLamports: cfg.minProfitLamports,
    });
  const resolveFeeOverrides = async (reservePubkey) => {
    if (typeof cfg.klendFlashFeeReader !== "function") return {};
    const liveFee = await cfg.klendFlashFeeReader({ rpc, reserve: reservePubkey });
    const expectedFlashFeeBps = liveFee && typeof liveFee === "object" ? (liveFee.expectedFlashFeeBps ?? null) : null;
    const onchainFlashLoanFeeSf =
      liveFee && typeof liveFee === "object" ? (liveFee.flashLoanFeeSf ?? liveFee.onchainFlashLoanFeeSf ?? null) : null;
    if (!liveFee || typeof liveFee !== "object" || (onchainFlashLoanFeeSf === null && baseOnchainFlashLoanFeeSf === null)) {
      throw new LiveExecutionRefusal(
        "KLEND_FEE_TELEMETRY_MISSING",
        "klendFlashFeeReader omitted flashLoanFeeSf and candidate carries no verified flashLoanFeeSf",
      );
    }
    return {
      expectedFlashFeeBps,
      onchainFlashLoanFeeSf,
      // Live KLend WSOL liquidity from the same snapshot (bounds an execution-time re-size; never the producer's size).
      availableLiquidityLamports: liveLiquidityOf(liveFee),
    };
  };
  const floorOf = (borrowLamports, feeOverrides = {}) => {
    const r = requiredOut(borrowLamports, feeOverrides);
    if (!r.ok) {
      const code =
        r.reason === "KLEND_FLASH_FEE_EXCEEDS_CONFIG" || r.reason === "KLEND_FLASH_LOAN_DISABLED"
          ? r.reason
          : "PROFIT_FLOOR_UNCOMPUTABLE";
      throw new LiveExecutionRefusal(code, r.detail ?? r.reason);
    }
    return r.lamports;
  };
  const probe = requiredOut(ex?.borrowLamports ?? candidate?.borrowSolLamports ?? 1n);
  if (!probe.ok) return { ok: false, reason: probe.reason };
  let maxSlotSkew;
  try {
    maxSlotSkew = big(cfg.quoteMaxSlotSkew ?? DEFAULT_QUOTE_MAX_SLOT_SKEW, "quoteMaxSlotSkew", { min: 0n, max: 32n });
  } catch (err) {
    return { ok: false, reason: `INVALID_SLOT_SKEW: ${errText(err, 80)}` };
  }
  // A live-producer candidate (it carries `producer.borrowRange`, even a malformed one) is re-sized unless re-sizing is off.
  const resizeApplies = cfg.resizeBorrow !== false && candidate?.producer?.borrowRange !== undefined && candidate?.producer?.borrowRange !== null;
  /**
   * W68 #766 P1-1: hard ceiling on the FINAL borrow of every build path, whatever chose it (re-size, fallback, producer,
   * upstream block): <= cfg.maxBorrowLamports, <= live KLend WSOL liquidity when the reader reports it, and <= the 50 SOL
   * "arm small" cap for every live-producer candidate (round 3: same predicate as the scanner, borrowRange or not).
   */
  const assertBorrowCeiling = (borrow, feeOverrides) =>
    assertFinalBorrowCeiling(borrow, { cfgMaxBorrowLamports, producerCap, liquidityLamports: feeOverrides.availableLiquidityLamports ?? null });
  /** Slot facts of one round trip: `slot` = older leg, `maxSlot` = newer leg, `slotError` when missing or split. */
  const roundTripSlots = (legs) => {
    const a = legs.leg1.contextSlot;
    const b = legs.leg2.contextSlot;
    const known = [a, b].filter((s) => typeof s === "bigint");
    const maxSlot = known.length ? known.reduce(maxBig) : null;
    if (known.length < 2) return { slot: null, maxSlot, slotError: "QUOTE_SLOT_MISSING" };
    const slot = minBig(a, b);
    return { slot, maxSlot, slotError: maxSlot - slot > maxSlotSkew ? "QUOTE_SLOT_SPLIT" : null };
  };
  /**
   * Economics of a round trip at `borrow`: the floor must hold and the plan's tip (already clamped and gas-checked) must stay
   * <= maxTipShareBps x surplus (#748), where surplus = out - borrow - flash fee - tx fee. `score` = out - floor.
   */
  const economicsAt = (borrow, legs, feeOverrides, maxShareBps) => {
    const required = floorOf(borrow, feeOverrides);
    const out = legs.leg2.outAmount;
    if (typeof out !== "bigint" || out < required) return { ok: false, code: "PROFIT_FLOOR_UNREACHABLE", detail: `quote ${String(out)} < required ${required}`, required };
    const surplus = out - required + tipLamports + big(cfg.minProfitLamports, "minProfitLamports", { min: 1n });
    if (tipLamports * 10_000n > surplus * maxShareBps) {
      return { ok: false, code: "TIP_SHARE_EXCEEDS_CAP", detail: `tip ${tipLamports} > ${maxShareBps} bps of surplus ${surplus}`, required };
    }
    return { ok: true, score: out - required, required };
  };
  /**
   * W68 execution-time re-size of a live-producer candidate: search [range.min, min(range.max, 50 SOL cap,
   * cfg.maxBorrowLamports, live KLend liquidity)] with fresh round-trip quotes in two parallel waves. A size is feasible only
   * when its legs agree on the slot (skew <= quoteMaxSlotSkew) and `economicsAt` holds. Without a live liquidity read there is
   * no re-size. Returns the sizing result; `result.legs` (when present) are the legs to build with.
   */
  const resizeProducerBorrow = async (producerBorrow, feeOverrides, quoteRoundTrip, maxShareBps) => {
    const range = candidate?.producer?.borrowRange;
    const keep = (reason) => ({ borrowLamports: producerBorrow, resized: false, reason, evaluations: 0, result: null, searched: false });
    if (!resizeApplies) return keep("RESIZE_NOT_APPLICABLE");
    if (typeof feeOverrides.availableLiquidityLamports !== "bigint") return keep("RESIZE_LIQUIDITY_UNKNOWN");
    let lo;
    let hi;
    let step;
    let maxEvaluations;
    let budgetMs;
    try {
      if (typeof range !== "object") throw new RangeError("borrowRange must be an object");
      lo = big(range.min, "borrowRange.min", { min: 1n });
      step = big(range.step, "borrowRange.step", { min: 1n });
      hi = minBig(minBig(big(range.max, "borrowRange.max", { min: 1n }), RESIZE_MAX_BORROW_LAMPORTS), feeOverrides.availableLiquidityLamports);
      if (cfgMaxBorrowLamports !== null) hi = minBig(hi, cfgMaxBorrowLamports);
      maxEvaluations = Number(big(cfg.resizeMaxEvaluations ?? DEFAULT_RESIZE_MAX_EVALUATIONS, "resizeMaxEvaluations", { min: 1n, max: 8n }));
      budgetMs = Number(big(cfg.resizeBudgetMs ?? DEFAULT_RESIZE_BUDGET_MS, "resizeBudgetMs", { min: 1n, max: 2_000n }));
    } catch (err) {
      return keep(`RESIZE_RANGE_INVALID: ${errText(err, 60)}`);
    }
    if (hi < lo) return keep("RESIZE_RANGE_EMPTY");
    const sizing = await resizeFlashBorrow({
      producerBorrow,
      lo,
      hi,
      step,
      maxEvaluations,
      budgetMs,
      maxSlotSkew,
      nowFn: typeof cfg.resizeNowFn === "function" ? cfg.resizeNowFn : Date.now,
      evaluate: async (borrow, { signal, observeSlot }) => {
        const legs = await quoteRoundTrip(borrow, signal, observeSlot);
        const slots = roundTripSlots(legs);
        if (slots.slotError) return { feasible: false, score: null, legs, ...slots, code: slots.slotError };
        const e = economicsAt(borrow, legs, feeOverrides, maxShareBps);
        return { feasible: e.ok, score: e.ok ? e.score : null, legs, ...slots, code: e.ok ? null : e.code };
      },
    });
    return { ...sizing, searched: true };
  };

  if (ex && typeof ex === "object") {
    const provider = String(ex.flashProvider ?? candidate.flashProvider ?? "").toLowerCase();
    if (provider !== "klend" && provider !== "marginfi") return { ok: false, reason: "EXECUTION_FLASH_PROVIDER_UNVERIFIED" };
    // MarginFi stays refused: no verified Bank layout (liquidity / fee / flash-enabled offsets) and no IDL-pinned account
    // order for lending_account_borrow / repay in the repo, so its repay cannot be checked against the floor in lamports.
    if (provider !== "klend") return { ok: false, reason: "PROFIT_FLOOR_UNCOMPUTABLE: marginfi bank layout and borrow/repay accounts unverified" };
    return {
      ok: true,
      source: "upstream_execution",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      ...(tipCalibration ? { tipCalibration } : {}),
      ...(tipClampedFromLamports !== null ? { tipClampedFromLamports } : {}),
      async build({ payer, tipAccount }) {
        const borrowLamports = big(ex.borrowLamports ?? candidate.borrowSolLamports, "borrowLamports", { min: 1n });
        const klend = provider === "klend" ? { ...ex.klend } : null;
        if (klend && !ALLOWED_KLEND_MARKETS.has(klend.lendingMarket)) throw new LiveExecutionRefusal("KLEND_MARKET_NOT_ALLOWLISTED");
        if (klend) klend.userLiquidity ??= getAssociatedTokenAddress({ owner: payer, mint: klend.reserveLiquidityMint ?? WSOL_MINT, tokenProgram: klend.tokenProgram ?? SPL_TOKEN_PROGRAM_ID });
        if ((klend.reserveLiquidityMint ?? WSOL_MINT) !== WSOL_MINT || klend.userLiquidity !== getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT })) {
          throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "the flash loan must borrow WSOL into the payer's WSOL account");
        }
        const feeOverrides = await resolveFeeOverrides(klend.reserve);
        assertBorrowCeiling(borrowLamports, feeOverrides);
        const required = floorOf(borrowLamports, feeOverrides);
        const instructions = composeFlashArbInstructions({
          payer,
          computeUnitLimit: cuLimit,
          computeUnitPriceMicroLamports: cuPrice,
          flashProvider: provider,
          borrowLamports,
          klend,
          marginfi: provider === "marginfi" ? ex.marginfi : null,
          setupInstructions: ex.setupInstructions ?? [],
          middleInstructions: ex.middleInstructions ?? [],
          tip: { account: tipAccount, lamports: tipLamports },
        });
        assertFlashArbProfitFloor(instructions, {
          payer,
          requiredOutLamports: required,
          flashFeeBps: cfg.flashFeeBps,
          expectedFlashFeeBps: feeOverrides.expectedFlashFeeBps ?? baseExpectedFlashFeeBps,
          onchainFlashLoanFeeSf: feeOverrides.onchainFlashLoanFeeSf ?? baseOnchainFlashLoanFeeSf,
        });
        return {
          instructions,
          addressLookupTables: await fetchLookupTables(rpc, ex.addressLookupTableAddresses ?? []),
          expectedTip: { account: tipAccount, lamports: tipLamports },
          labels: [candidate.protocol, candidate.dexVenue, candidate.swapVenue].filter(Boolean),
        };
      },
    };
  }

  // W69: Kamino Main Market liquidation through the VERIFIED encoder. WSOL debt only (the flash loan, the on-chain floor and the
  // net-balance guard are all lamport-denominated): KLend WSOL flash borrow -> refresh x N + refresh_obligation + liquidate v2
  // (repays the borrowed WSOL, receives >= min_received collateral) -> Jupiter route collateral -> WSOL floored at
  // repay + flash fee + tip + tx fee + payer ATA rent + min profit -> flash repay -> Jito tip.
  if (klendLiq) {
    if (candidate.protocol !== "klend" || String(candidate.flashProvider ?? "klend") !== "klend") return { ok: false, reason: "EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER" };
    // #850 round 3: every account behind the plan is read HERE, by the shared quorum read over this executor's own live RPC
    // client; there is no reader to inject (a cfg that still carries one is refused, never silently ignored).
    if (cfg.klendLiquidationReader != null || cfg.klendLookupTableReader != null) return { ok: false, reason: "KLEND_READER_INJECTION_REFUSED" };
    if (!liveRpcQuorumProviders(rpc)) return { ok: false, reason: "EXECUTION_UNRESOLVED: KLEND_QUORUM_RPC_NOT_CONFIGURED" };
    // #845 round 2: the evaluator, verified encoder and plan decoder (pure: bytes -> state) are injected by the runner (this
    // module stays out of their import graph, which meme_jito_bot's deploy list pins); missing any refuses.
    const codec = cfg.klendLiquidationCodec;
    if (!isKlendLiquidationCodec(codec)) return { ok: false, reason: "EXECUTION_UNRESOLVED: KLEND_LIQ_CODEC_NOT_CONFIGURED" };
    if (!jupiter) return { ok: false, reason: "EXECUTION_UNRESOLVED: SWAP_PROVIDER_NOT_CONFIGURED" };
    if (!klendWsol?.ok) return { ok: false, reason: `EXECUTION_UNRESOLVED: ${klendWsol?.reason ?? "KLEND_WSOL_RESERVE_NOT_CONFIGURED"}` };
    if (klendLiq.repayReserve !== klendWsol.accounts.reserve) return { ok: false, reason: "LIQ_DEBT_NOT_WSOL_FLASH_RESERVE" };
    let maxShareBps;
    let haircutBps;
    let slippageBps;
    let headSlot;
    let maxSlotLag;
    // #845 round 2: the build-time read must sit within maxSlotLag of this cycle's head (the triangular path's rule).
    const rawHead = cfg.currentSlot ?? candidate?.currentSlot ?? null;
    if (rawHead === null || rawHead === undefined || rawHead === "") return { ok: false, reason: "HEAD_SLOT_UNAVAILABLE" };
    try {
      headSlot = big(rawHead, "currentSlot", { min: 1n });
      maxSlotLag = big(cfg.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG, "maxSlotLag", { min: 0n });
      maxShareBps = big(cfg.maxTipShareBps ?? cfg.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS, "maxTipShareBps", { min: 1n, max: 10_000n });
      haircutBps = big(cfg.liqMinReceivedHaircutBps ?? DEFAULT_LIQ_MIN_RECEIVED_HAIRCUT_BPS, "liqMinReceivedHaircutBps", { min: 0n, max: 5_000n });
      slippageBps = big(cfg.slippageBps ?? DEFAULT_LIVE_SLIPPAGE_BPS, "slippageBps", { max: 10_000n });
    } catch (err) {
      return { ok: false, reason: `INVALID_LIQ_CONFIG: ${errText(err, 80)}` };
    }
    return {
      ok: true,
      source: "klend_verified_liquidation",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      ...(tipCalibration ? { tipCalibration } : {}),
      ...(tipClampedFromLamports !== null ? { tipClampedFromLamports } : {}),
      async build({ payer, tipAccount }) {
        const refuseLiq = (code, detail) => {
          throw new LiveExecutionRefusal(code, detail);
        };
        // Fresh quorum read + re-evaluation at build time: provider disagreement, stale / invalid oracle, stale slot, healthy,
        // changed reserves, permissioned market or a priority violation all refuse here.
        let st;
        let row;
        const headFloor = quorumHeadFloor(headSlot, maxSlotLag);
        try {
          const providers = klendQuorumProvidersOf(rpc, "klend plan read");
          st = codec.decodePlan(await readAnchoredQuorumAccounts(providers, klendLiq.obligation, codec.planKeys, { headFloor, label: "klend plan read" }));
        } catch (err) {
          refuseLiq(err?.code ?? "KLEND_LIQ_READ_FAILED", errText(err, 120));
        }
        // #845 round 2: every account behind the plan was read at ONE slot (byte-equal on every provider at that slot), and
        // that slot is no more than maxSlotLag behind the cycle head (a build later than the head reads newer slots: allowed).
        if (st?.obligationSlot === undefined || st.obligationSlot !== st.slot) refuseLiq("PLAN_READ_SLOTS_DIFFER", `obligation ${st?.obligationSlot} vs reserves ${st?.slot}`);
        const fresh = checkSlotFreshness({ dataSlot: st.slot, currentSlot: headSlot, maxSlotLag, label: "klend plan read slot" });
        if (!fresh.ok && fresh.reason !== "FUTURE_SLOT_SKEW") refuseLiq(fresh.reason, fresh.detail);
        try {
          row = codec.evaluate({ address: klendLiq.obligation, obligation: st.obligation, reserves: st.reserves, market: st.market, clockUnixTs: st.clock.unixTimestamp, obligationSlot: st.obligationSlot, reserveSlot: st.slot });
        } catch (err) {
          refuseLiq(err?.code ?? "KLEND_LIQ_READ_FAILED", errText(err, 120));
        }
        if (!row.liquidatable) refuseLiq("OBLIGATION_HEALTHY_AT_BUILD", row.reason);
        const k = row.kaminoLiquidation;
        if (k.repayReserve !== klendLiq.repayReserve || k.withdrawReserve !== klendLiq.withdrawReserve) refuseLiq("LIQ_RESERVES_CHANGED");
        const coll = st.reserves.get(k.withdrawReserve);
        if (st.reserves.get(k.repayReserve).mint !== WSOL_MINT) refuseLiq("LIQ_DEBT_NOT_WSOL");
        if (coll.mint === WSOL_MINT) refuseLiq("LIQ_COLLATERAL_IS_WSOL", "no swap leg to floor");
        const borrowLamports = k.liquidityAmount;
        // #845 round 2: the flash fee the floor charges is the WSOL reserve's own, read at the plan slot; a fee snapshot from
        // another slot that disagrees refuses (never a floor computed from one slot and repaid at another).
        const snapFee = await resolveFeeOverrides(klendWsol.accounts.reserve);
        const planFeeSf = st.reserves.get(k.repayReserve).flashLoanFeeSf;
        if (snapFee.onchainFlashLoanFeeSf !== null && snapFee.onchainFlashLoanFeeSf !== undefined && String(snapFee.onchainFlashLoanFeeSf) !== String(planFeeSf)) {
          refuseLiq("KLEND_FLASH_FEE_MISMATCH", `snapshot ${snapFee.onchainFlashLoanFeeSf} vs plan-slot reserve ${planFeeSf}`);
        }
        const feeOverrides = { ...snapFee, onchainFlashLoanFeeSf: planFeeSf };
        assertBorrowCeiling(borrowLamports, feeOverrides);
        const minReceived = (k.expectedWithdrawLiquidity * (10_000n - haircutBps)) / 10_000n;
        if (minReceived < 1n) refuseLiq("LIQUIDATION_TOO_SMALL", "min_received rounds to 0");
        const quote = await jupiter.quote({ inputMint: coll.mint, outputMint: WSOL_MINT, amount: minReceived, slippageBps, maxAccounts: 20 });
        // Payer WSOL / cToken / collateral ATAs: created idempotently, their rent counted as a cost (conservative when they exist).
        const rentLamports = 3n * TOKEN_ACCOUNT_RENT_EXEMPT_LAMPORTS;
        const econ = economicsAt(borrowLamports, { leg2: { ...quote, outAmount: typeof quote?.outAmount === "bigint" ? quote.outAmount - rentLamports : quote?.outAmount } }, feeOverrides, maxShareBps);
        if (!econ.ok) refuseLiq(econ.code, econ.detail);
        const required = econ.required + rentLamports;
        const swap = await jupiter.swapInstructions({ quote: flooredQuote(quote, required), userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false });
        let liq;
        try {
          liq = codec.encode({ market: st.market, liquidator: payer, obligationAddress: klendLiq.obligation, obligation: st.obligation, reserves: st.reserves,
            repayReserve: k.repayReserve, withdrawReserve: k.withdrawReserve, liquidityAmount: borrowLamports, minReceivedLiquidityAmount: minReceived });
        } catch (err) {
          refuseLiq(err?.code ?? "KLEND_ENCODER_REFUSED", errText(err, 120));
        }
        const instructions = composeKlendLiquidationInstructions({ payer, computeUnitLimit: cuLimit, computeUnitPriceMicroLamports: cuPrice, klend: klendWsol.accounts,
          borrowLamports, collateral: coll, liquidationInstructions: liq.instructions, swap, tip: { account: tipAccount, lamports: tipLamports } });
        assertFlashArbProfitFloor(instructions, {
          payer,
          requiredOutLamports: required,
          flashFeeBps: cfg.flashFeeBps,
          expectedFlashFeeBps: feeOverrides.expectedFlashFeeBps ?? baseExpectedFlashFeeBps,
          onchainFlashLoanFeeSf: feeOverrides.onchainFlashLoanFeeSf ?? baseOnchainFlashLoanFeeSf,
        });
        // Kamino's published Main Market table + this route's Jupiter tables, all read byte-equal on >= 2 providers; the
        // compiled v0 transaction must fit 1,232 bytes (KLEND_LIQ_TX_TOO_LARGE otherwise).
        // #845 round 3: the tables are judged by the plan's reply validator: one slot, >= the plan read, >= head - maxSlotLag.
        const addressLookupTables = await fetchLookupTables(rpc, [KAMINO_MAIN_MARKET_LOOKUP_TABLE, ...swap.addressLookupTableAddresses], { quorum: { headFloor, minSlot: st.slot } });
        // #850 round 4: the transaction is compiled and signed from the entries usable at the tables' read slot only.
        const size = assertKlendLiquidationTxFits({ payer, instructions, addressLookupTables });
        return {
          instructions,
          addressLookupTables: addressLookupTables.map((t) => ({ key: t.key, addresses: [...t.addresses], slot: t.slot })),
          expectedTip: { account: tipAccount, lamports: tipLamports },
          labels: ["klend", candidate.swapVenue].filter(Boolean),
          // #850 round 4: never simulated below the slot the lookup entries were judged usable at.
          minContextSlot: addressLookupTables.reduce((m, t) => (typeof t.slot === "bigint" && t.slot > m ? t.slot : m), st.slot),
          liquidation: { txBytes: size.bytes, obligationSlot: st.obligationSlot, reserveSlot: st.slot, liquidityAmount: borrowLamports, minReceivedLiquidityAmount: minReceived, quotedOutLamports: quote.outAmount, requiredOutLamports: required },
        };
      },
    };
  }

  if (candidate?.kind === "SOL_LST_CLMM_ARB") {
    if (!jupiter) return { ok: false, reason: "EXECUTION_UNRESOLVED: SWAP_PROVIDER_NOT_CONFIGURED" };
    if (!klendWsol?.ok) return { ok: false, reason: `EXECUTION_UNRESOLVED: ${klendWsol?.reason ?? "KLEND_WSOL_RESERVE_NOT_CONFIGURED"}` };
    if (!isValidPubkey(candidate.lstMint)) return { ok: false, reason: "EXECUTION_UNRESOLVED: LST_MINT_INVALID" };
    const label = JUPITER_VENUE_LABELS[candidate.dexVenue] ?? null;
    const buyOnDex = candidate.direction === "CLMM_BUY_LST_SANCTUM_UNSTAKE";
    const slippageBps = big(cfg.slippageBps ?? DEFAULT_LIVE_SLIPPAGE_BPS, "slippageBps");
    let maxShareBps;
    try {
      maxShareBps = big(cfg.maxTipShareBps ?? cfg.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS, "maxTipShareBps", { min: 1n, max: 10_000n });
    } catch (err) {
      return { ok: false, reason: `INVALID_TIP_SHARE_CAP: ${errText(err, 80)}` };
    }
    return {
      ok: true,
      source: "jupiter_lst_round_trip",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      ...(tipCalibration ? { tipCalibration } : {}),
      ...(tipClampedFromLamports !== null ? { tipClampedFromLamports } : {}),
      async build({ payer, tipAccount }) {
        const producerBorrow = big(candidate.borrowSolLamports, "borrowSolLamports", { min: 1n });
        const feeOverrides = await resolveFeeOverrides(klendWsol.accounts.reserve);
        let quotes = 0;
        // P1-2 round 3: newest context slot seen by any quote of this build, recorded as each leg resolves (leg 1 before
        // leg 2 is even requested), so a failed second leg cannot hide a newer slot from the staleness checks.
        let seenSlot = null;
        const quoteRoundTrip = async (borrow, signal = null, observeSlot = null) => {
          const note = (s) => {
            if (typeof s !== "bigint") return;
            if (seenSlot === null || s > seenSlot) seenSlot = s;
            observeSlot?.(s);
          };
          quotes += 1;
          const q1 = await jupiter.quote({
            inputMint: WSOL_MINT,
            outputMint: candidate.lstMint,
            amount: borrow,
            slippageBps,
            ...(label ? (buyOnDex ? { dexes: label } : { excludeDexes: label }) : {}),
            maxAccounts: 24,
            ...(signal ? { signal } : {}),
          });
          note(q1.contextSlot);
          quotes += 1;
          const q2 = await jupiter.quote({
            inputMint: candidate.lstMint,
            outputMint: WSOL_MINT,
            amount: q1.minOutAmount,
            slippageBps,
            ...(label ? (buyOnDex ? { excludeDexes: label } : { dexes: label }) : {}),
            maxAccounts: 24,
            ...(signal ? { signal } : {}),
          });
          note(q2.contextSlot);
          return { leg1: q1, leg2: q2 };
        };
        const sizing = await resizeProducerBorrow(producerBorrow, feeOverrides, quoteRoundTrip, maxShareBps);
        const borrowLamports = sizing.borrowLamports;
        // P1-1: the final borrow is bounded whatever chose it (re-size, any fallback, producer size).
        assertBorrowCeiling(borrowLamports, feeOverrides);
        let legs = sizing.result?.legs ?? null;
        if (legs === null) {
          // A re-size never quotes the producer's size again (P1-3): no usable legs from the search is a refusal.
          if (sizing.searched) throw new LiveExecutionRefusal(sizing.reason === "QUOTE_SLOT_STALE" ? "QUOTE_SLOT_STALE" : "RESIZE_NO_FEASIBLE_SIZE", sizing.reason);
          legs = await quoteRoundTrip(borrowLamports);
        }
        // P1-2: both legs priced at (nearly) the same slot, and no older than the newest slot the search observed.
        const slots = roundTripSlots(legs);
        if (slots.slotError) throw new LiveExecutionRefusal(slots.slotError, `leg slots ${String(legs.leg1.contextSlot)} / ${String(legs.leg2.contextSlot)}`);
        const newest = [sizing.newestSlot, seenSlot].filter((s) => typeof s === "bigint").reduce((a, b) => (b > a ? b : a), slots.maxSlot);
        if (newest - slots.slot > maxSlotSkew) {
          throw new LiveExecutionRefusal("QUOTE_SLOT_STALE", `legs at slot ${slots.slot} < newest observed ${newest}`);
        }
        // P1-3: floor and #748 tip share on whatever is finally built.
        const econ = economicsAt(borrowLamports, legs, feeOverrides, maxShareBps);
        if (!econ.ok) throw new LiveExecutionRefusal(econ.code, econ.detail);
        const required = econ.required;
        const leg1 = legs.leg1;
        const leg2 = flooredQuote(legs.leg2, required);
        const [ix1, ix2] = await Promise.all([
          jupiter.swapInstructions({ quote: leg1, userPublicKey: payer, wrapAndUnwrapSol: false }),
          // The final leg must be the byte-exact `route` entrypoint so its floored minimum-out is decodable.
          jupiter.swapInstructions({ quote: leg2, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false }),
        ]);
        const setup = dedupeInstructions([
          createAtaIdempotentIx({ payer, mint: WSOL_MINT }),
          ...ix1.setupInstructions,
          ...ix2.setupInstructions,
        ]);
        const instructions = composeFlashArbInstructions({
          payer,
          computeUnitLimit: cuLimit,
          computeUnitPriceMicroLamports: cuPrice,
          flashProvider: "klend",
          borrowLamports,
          klend: { ...klendWsol.accounts, userLiquidity: getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT }) },
          setupInstructions: setup,
          middleInstructions: [ix1.swapInstruction, ...ix1.cleanupInstructions, ix2.swapInstruction, ...ix2.cleanupInstructions],
          tip: { account: tipAccount, lamports: tipLamports },
        });
        assertFlashArbProfitFloor(instructions, {
          payer,
          requiredOutLamports: required,
          flashFeeBps: cfg.flashFeeBps,
          expectedFlashFeeBps: feeOverrides.expectedFlashFeeBps ?? baseExpectedFlashFeeBps,
          onchainFlashLoanFeeSf: feeOverrides.onchainFlashLoanFeeSf ?? baseOnchainFlashLoanFeeSf,
        });
        return {
          instructions,
          addressLookupTables: await fetchLookupTables(rpc, [...ix1.addressLookupTableAddresses, ...ix2.addressLookupTableAddresses]),
          expectedTip: { account: tipAccount, lamports: tipLamports },
          labels: [candidate.dexVenue, candidate.sanctumVenue, candidate.lstSymbol].filter(Boolean),
          // P1-2: the executor's pre-state read and simulation must have reached the slot both legs were priced at.
          minContextSlot: slots.maxSlot,
          sizing: {
            producerBorrowLamports: producerBorrow,
            borrowLamports,
            reason: sizing.reason,
            evaluations: sizing.evaluations,
            quotes,
            waves: sizing.waves ?? 0,
            elapsedMs: sizing.elapsedMs ?? 0,
          },
        };
      },
    };
  }
  return { ok: false, reason: "EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER" };
}

// -----------------------------------------------------------------------------
// SOLJITO-4: Confirmed realized PnL reader (strictly read-only, never widens LIVE_RPC_METHODS),
// fsynced risk ledger (`sol_live_risk_ledger.jsonl`) & fail-closed durable latch (`SOL_LIVE_LOSS_LATCH`)
// -----------------------------------------------------------------------------

function fsyncDirBestEffort(dir, fsImpl = fs) {
  if (process.platform === "win32" || typeof fsImpl.openSync !== "function") return;
  let fd = null;
  try {
    fd = fsImpl.openSync(dir, "r");
    fsImpl.fsyncSync(fd);
  } catch {
    // best effort on filesystems that do not support directory fsync
  } finally {
    if (fd !== null) {
      try {
        fsImpl.closeSync(fd);
      } catch {
        // ignore close failure
      }
    }
  }
}

function writeBufferFull(fsImpl, fd, buf) {
  let offset = 0;
  while (offset < buf.length) {
    const written = fsImpl.writeSync(fd, buf, offset, buf.length - offset);
    if (!Number.isInteger(written) || written <= 0) throw new Error("short write");
    offset += written;
  }
}

function appendDurableJsonLine(file, record, { fsImpl = fs } = {}) {
  const dir = path.dirname(file);
  fsImpl.mkdirSync(dir, { recursive: true });
  const buf = Buffer.from(`${JSON.stringify(record, (_k, v) => (typeof v === "bigint" ? v.toString() : v))}\n`, "utf8");
  let fd = null;
  try {
    fd = fsImpl.openSync(file, "a", 0o600);
    writeBufferFull(fsImpl, fd, buf);
    fsImpl.fsyncSync(fd);
    fsImpl.closeSync(fd);
    fd = null;
    fsyncDirBestEffort(dir, fsImpl);
  } finally {
    if (fd !== null) {
      try {
        fsImpl.closeSync(fd);
      } catch {
        // ignore close failure
      }
    }
  }
}

function writeDurableLatchFile(file, payload, { fsImpl = fs } = {}) {
  const dir = path.dirname(file);
  fsImpl.mkdirSync(dir, { recursive: true });
  const tmp = path.join(dir, `.${path.basename(file)}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`);
  const buf = Buffer.from(`${JSON.stringify(payload, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2)}\n`, "utf8");
  let fd = null;
  try {
    fd = fsImpl.openSync(tmp, "wx", 0o600);
    writeBufferFull(fsImpl, fd, buf);
    fsImpl.fsyncSync(fd);
    fsImpl.closeSync(fd);
    fd = null;
    fsImpl.renameSync(tmp, file);
    fsyncDirBestEffort(dir, fsImpl);
  } finally {
    if (fd !== null) {
      try {
        fsImpl.closeSync(fd);
      } catch {
        // ignore close failure
      }
    }
    try {
      fsImpl.rmSync?.(tmp, { force: true });
    } catch {
      // ignore cleanup failure
    }
  }
}

/**
 * Fail-closed `lstatSync` probe for `<stateDir>/SOL_LIVE_LOSS_LATCH`: distinguishes `ENOENT` from POSIX `ENOTDIR`,
 * `EACCES`, `ELOOP`, etc. Also checks the parent path when `lstatSync` returns `ENOENT` so a regular-file parent on
 * Windows (where Win32 maps traversing a file to `ENOENT`) fails closed identically to POSIX `ENOTDIR`.
 */
export function probeLossLatch(latchPath, { fsImpl = fs } = {}) {
  try {
    const st = fsImpl.lstatSync(latchPath);
    let detail = null;
    if (st && typeof st.isFile === "function" && st.isFile() && typeof fsImpl.readFileSync === "function") {
      try {
        detail = JSON.parse(fsImpl.readFileSync(latchPath, "utf8"));
      } catch {
        detail = { corrupt: true };
      }
    }
    return {
      latched: true,
      reason: typeof detail?.reason === "string" && detail.reason ? detail.reason : "SOL_LIVE_LOSS_LATCH_PRESENT",
      detail,
    };
  } catch (err) {
    if (err?.code !== "ENOENT") {
      const code = err?.code || "ERROR";
      return { latched: true, reason: `SOL_LIVE_LOSS_LATCH_UNREADABLE_${code}`, detail: { code } };
    }
  }
  const parent = path.dirname(latchPath);
  if (parent && parent !== latchPath) {
    try {
      const pst = fsImpl.lstatSync(parent);
      if (pst && typeof pst.isDirectory === "function" && !pst.isDirectory()) {
        return { latched: true, reason: "SOL_LIVE_LOSS_LATCH_UNREADABLE_ENOTDIR", detail: { code: "ENOTDIR" } };
      }
    } catch (err) {
      if (err?.code !== "ENOENT") {
        const code = err?.code || "ERROR";
        return { latched: true, reason: `SOL_LIVE_LOSS_LATCH_UNREADABLE_${code}`, detail: { code } };
      }
    }
  }
  return { latched: false, reason: "OK", detail: null };
}

/**
 * Pure parser for a confirmed Solana `getTransaction` JSON response (`json` or `jsonParsed`): computes the exact
 * BigInt payer SOL + WSOL delta (`solDeltaLamports + wsolDeltaLamports`). Fails closed on missing/malformed metadata.
 */
export function extractConfirmedPayerSolWsolDelta(txResult, { payer, wsolAta = null } = {}) {
  if (!txResult || typeof txResult !== "object") return { ok: false, reason: "TX_RESULT_MALFORMED" };
  if (!isValidPubkey(payer)) return { ok: false, reason: "PAYER_INVALID" };
  const meta = txResult.meta;
  if (!meta || typeof meta !== "object") return { ok: false, reason: "TX_META_MISSING" };
  const rawKeys = txResult.transaction?.message?.accountKeys;
  if (!Array.isArray(rawKeys) || rawKeys.length === 0) return { ok: false, reason: "TX_ACCOUNT_KEYS_MISSING" };
  const staticKeys = rawKeys.map((k) => (typeof k === "string" ? k : typeof k?.pubkey === "string" ? k.pubkey : null));
  if (staticKeys.some((k) => !k)) return { ok: false, reason: "TX_ACCOUNT_KEYS_MALFORMED" };
  const loadedW = Array.isArray(meta.loadedAddresses?.writable) ? meta.loadedAddresses.writable.map(String) : [];
  const loadedR = Array.isArray(meta.loadedAddresses?.readonly) ? meta.loadedAddresses.readonly.map(String) : [];
  const allKeys = [...staticKeys, ...loadedW, ...loadedR];
  const payerIdx = allKeys.indexOf(payer);
  if (payerIdx < 0) return { ok: false, reason: "PAYER_NOT_IN_TX" };
  if (!Array.isArray(meta.preBalances) || !Array.isArray(meta.postBalances) || payerIdx >= meta.preBalances.length || payerIdx >= meta.postBalances.length) {
    return { ok: false, reason: "TX_BALANCES_MISSING" };
  }
  let preSol;
  let postSol;
  let feeLamports = null;
  let slot = null;
  try {
    preSol = big(meta.preBalances[payerIdx], "preBalances[payer]");
    postSol = big(meta.postBalances[payerIdx], "postBalances[payer]");
    if (meta.fee !== undefined && meta.fee !== null) feeLamports = big(meta.fee, "meta.fee");
    if (txResult.slot !== undefined && txResult.slot !== null) slot = big(txResult.slot, "tx.slot");
  } catch (err) {
    return { ok: false, reason: `TX_BALANCE_INVALID: ${errText(err, 80)}` };
  }
  const sumWsol = (entries, label) => {
    if (entries === undefined || entries === null) return 0n;
    if (!Array.isArray(entries)) throw new RangeError(`${label} must be an array`);
    let total = 0n;
    const seen = new Set();
    for (const tb of entries) {
      if (!tb || typeof tb !== "object") continue;
      if (tb.mint !== WSOL_MINT) continue;
      const idx = tb.accountIndex;
      const key = Number.isInteger(idx) && idx >= 0 && idx < allKeys.length ? allKeys[idx] : null;
      const ownedByPayer = tb.owner === payer || (wsolAta && key === wsolAta);
      if (!ownedByPayer) continue;
      if (Number.isInteger(idx)) {
        if (seen.has(idx)) continue;
        seen.add(idx);
      }
      total += big(tb.uiTokenAmount?.amount, `${label}.amount`);
    }
    return total;
  };
  let preWsol;
  let postWsol;
  try {
    preWsol = sumWsol(meta.preTokenBalances, "preTokenBalances");
    postWsol = sumWsol(meta.postTokenBalances, "postTokenBalances");
  } catch (err) {
    return { ok: false, reason: `TX_TOKEN_BALANCE_INVALID: ${errText(err, 80)}` };
  }
  const solDeltaLamports = postSol - preSol;
  const wsolDeltaLamports = postWsol - preWsol;
  const realizedPnlLamports = solDeltaLamports + wsolDeltaLamports;
  const lossLamports = realizedPnlLamports < 0n ? -realizedPnlLamports : 0n;
  const blockTimeMs =
    typeof txResult.blockTime === "number" && Number.isSafeInteger(txResult.blockTime) && txResult.blockTime > 0
      ? txResult.blockTime * 1_000
      : null;
  return {
    ok: true,
    payer,
    slot,
    blockTimeMs,
    onchainErr: meta.err ?? null,
    feeLamports,
    solDeltaLamports,
    wsolDeltaLamports,
    realizedPnlLamports,
    lossLamports,
  };
}

/**
 * Strictly read-only, single-method (`getTransaction`) confirmed settlement reader. Lives apart from
 * `createLiveSolanaRpcClient` so `LIVE_RPC_METHODS` is NEVER widened. HTTPS only, exact JSON integers, secret-redacted.
 */
export function createConfirmedTxSettlementReader({ rpcUrls, fetchImpl = globalThis.fetch, timeoutMs = 4_000, nowFn = () => Date.now() } = {}) {
  const endpoints = parseHttpsEndpoints(rpcUrls, "Solana settlement RPC");
  if (!endpoints.length) throw new RangeError("At least one https Solana RPC URL is required for settlement reads");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const safe = endpoints.map((u) => redactUrl(u));
  const cooldown = endpoints.map(() => 0);
  let active = 0;
  let reqId = 0;

  return {
    allowedMethod: "getTransaction",
    redactedUrls: safe,
    async getConfirmedTransaction(txSignature) {
      const sig = String(txSignature ?? "");
      if (!/^[1-9A-HJ-NP-Za-km-z]{64,90}$/.test(sig)) throw new RangeError("invalid Solana transaction signature");
      const errors = [];
      for (let k = 0; k < endpoints.length; k += 1) {
        const i = (active + k) % endpoints.length;
        if (nowFn() < cooldown[i]) {
          errors.push(`${safe[i]}: cooling down`);
          continue;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        const id = ++reqId;
        try {
          const res = await fetchImpl(endpoints[i], {
            method: "POST",
            headers: { "content-type": "application/json", accept: "application/json" },
            body: JSON.stringify({
              jsonrpc: "2.0",
              id,
              method: "getTransaction",
              params: [sig, { encoding: "json", commitment: "confirmed", maxSupportedTransactionVersion: 0 }],
            }),
            redirect: "error",
            signal: controller.signal,
          });
          if (!res || typeof res.ok !== "boolean") throw new Error("malformed response");
          if (res.status === 429) {
            const ra = Number(res.headers?.get?.("retry-after"));
            cooldown[i] = nowFn() + (Number.isFinite(ra) && ra > 0 ? Math.min(ra * 1_000, 60_000) : 1_000);
            throw new Error("HTTP 429");
          }
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const text = await res.text();
          if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new Error("oversized response");
          const json = parseJsonExact(text);
          if (!json || typeof json !== "object" || json.jsonrpc !== "2.0" || String(json.id) !== String(id)) {
            throw new Error("malformed JSON-RPC envelope");
          }
          if (json.error) throw new Error(`RPC error ${json.error.code ?? "UNKNOWN"}`);
          if (!Object.hasOwn(json, "result")) throw new Error("JSON-RPC result missing");
          active = i;
          return json.result === null ? { status: "NOT_FOUND", tx: null } : { status: "FOUND", tx: json.result };
        } catch (err) {
          errors.push(`${safe[i]}: ${errText(err?.name === "AbortError" ? "timeout" : err, 120)}`);
        } finally {
          clearTimeout(timer);
        }
      }
      throw new Error(`All settlement RPC endpoint(s) failed for getTransaction: ${errors.join(" | ")}`.slice(0, 500));
    },
  };
}

function parseOptionalSlot(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "bigint") {
    if (raw < 0n) throw new RangeError("slot must be >= 0");
    return raw;
  }
  if (typeof raw === "number") {
    if (!Number.isSafeInteger(raw) || raw < 0) throw new RangeError("slot must be a non-negative safe integer");
    return BigInt(raw);
  }
  if (typeof raw === "string") {
    if (!/^(?:0|[1-9]\d{0,29})$/.test(raw)) throw new RangeError("slot must be a canonical non-negative integer string");
    return BigInt(raw);
  }
  throw new RangeError("slot has an unsupported type");
}

function utcDayKey(ms) {
  return new Date(ms).toISOString().slice(0, 10);
}

/**
 * Durable confirmed realized PnL risk ledger (`<stateDir>/sol_live_risk_ledger.jsonl`, fsynced) + fail-closed loss-halt
 * latch (`<stateDir>/SOL_LIVE_LOSS_LATCH`, probed with `lstatSync` to distinguish `ENOENT` from POSIX `ENOTDIR` /
 * `EACCES`). Enforces UTC-day realized loss cap, rolling 24h cap, and consecutive on-chain loss streak.
 */
export function createSolLiveRiskLedger({
  stateDir,
  dailyLossCapLamports = DEFAULT_DAILY_LOSS_LAMPORTS,
  rolling24hLossCapLamports = DEFAULT_ROLLING_24H_LOSS_LAMPORTS,
  maxConsecutiveLosses = DEFAULT_MAX_CONSECUTIVE_LOSSES,
  nowFn = () => Date.now(),
  fsImpl = fs,
} = {}) {
  if (!stateDir || typeof stateDir !== "string") throw new TypeError("stateDir is required for sol_live_risk_ledger");
  const dailyCap = big(dailyLossCapLamports, "dailyLossCapLamports", { min: 1n });
  const rollingCap = big(rolling24hLossCapLamports, "rolling24hLossCapLamports", { min: 1n });
  const maxStreak = Number(big(maxConsecutiveLosses, "maxConsecutiveLosses", { min: 1n }));
  if (!Number.isSafeInteger(maxStreak) || maxStreak < 1) throw new RangeError("maxConsecutiveLosses must be an integer >= 1");

  const resolvedDir = path.resolve(stateDir);
  const ledgerPath = path.join(resolvedDir, RISK_LEDGER_FILENAME);
  const latchPath = path.join(resolvedDir, LOSS_LATCH_FILENAME);
  const records = [];
  const settledSignatures = new Set();
  let ioFaultReason = null;

  function loadExistingLedger() {
    let st;
    try {
      st = fsImpl.lstatSync(ledgerPath);
    } catch (err) {
      if (err?.code === "ENOENT") return;
      ioFaultReason = `RISK_LEDGER_UNREADABLE_${err?.code || "ERROR"}`;
      return;
    }
    if (st && ((typeof st.isSymbolicLink === "function" && st.isSymbolicLink()) || (typeof st.isFile === "function" && !st.isFile()))) {
      ioFaultReason = "RISK_LEDGER_INVALID";
      return;
    }
    let raw;
    try {
      raw = fsImpl.readFileSync(ledgerPath, "utf8");
    } catch (err) {
      ioFaultReason = `RISK_LEDGER_UNREADABLE_${err?.code || "ERROR"}`;
      return;
    }
    for (const line of String(raw).split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      let parsed;
      try {
        parsed = parseJsonExact(trimmed);
      } catch {
        ioFaultReason = "RISK_LEDGER_CORRUPT";
        return;
      }
      if (
        !parsed ||
        typeof parsed !== "object" ||
        parsed.schema !== RISK_LEDGER_SCHEMA ||
        typeof parsed.txSignature !== "string" ||
        !parsed.txSignature ||
        (parsed.outcome !== "LANDED" && parsed.outcome !== "FAILED_ONCHAIN") ||
        !Number.isSafeInteger(parsed.tsMs)
      ) {
        ioFaultReason = "RISK_LEDGER_CORRUPT";
        return;
      }
      let solDelta;
      let wsolDelta;
      let realizedPnl;
      let loss;
      let slotBigInt;
      try {
        solDelta = signedBig(parsed.solDeltaLamports, "solDeltaLamports");
        wsolDelta = signedBig(parsed.wsolDeltaLamports, "wsolDeltaLamports");
        realizedPnl = signedBig(parsed.realizedPnlLamports, "realizedPnlLamports");
        loss = big(parsed.lossLamports, "lossLamports");
        slotBigInt = parseOptionalSlot(parsed.slot);
      } catch {
        ioFaultReason = "RISK_LEDGER_CORRUPT";
        return;
      }
      if (settledSignatures.has(parsed.txSignature)) continue;
      settledSignatures.add(parsed.txSignature);
      records.push({
        ...parsed,
        slot: slotBigInt !== null ? slotBigInt.toString() : null,
        slotBigInt,
        solDeltaLamports: solDelta,
        wsolDeltaLamports: wsolDelta,
        realizedPnlLamports: realizedPnl,
        lossLamports: loss,
      });
    }
  }

  function computeMetrics(nowMs = nowFn()) {
    const today = utcDayKey(nowMs);
    let utcDayLossLamports = 0n;
    let utcDayNetPnlLamports = 0n;
    let rolling24hLossLamports = 0n;
    let rolling24hNetPnlLamports = 0n;
    for (const r of records) {
      if (utcDayKey(r.tsMs) === today) {
        utcDayLossLamports += r.lossLamports;
        utcDayNetPnlLamports += r.realizedPnlLamports;
      }
      if (nowMs - r.tsMs <= DAY_MS) {
        rolling24hLossLamports += r.lossLamports;
        rolling24hNetPnlLamports += r.realizedPnlLamports;
      }
    }
    // Strict total lexicographic order on (hasSlot, slotBigInt, tsMs, seq): irreflexive, antisymmetric, transitive.
    const ordered = records
      .map((r, seq) => ({ r, seq }))
      .sort((a, b) => {
        const ha = a.r.slotBigInt !== null ? 1 : 0;
        const hb = b.r.slotBigInt !== null ? 1 : 0;
        if (ha !== hb) return ha - hb;
        if (ha === 1 && a.r.slotBigInt !== b.r.slotBigInt) {
          return a.r.slotBigInt < b.r.slotBigInt ? -1 : 1;
        }
        if (a.r.tsMs !== b.r.tsMs) return a.r.tsMs - b.r.tsMs;
        return a.seq - b.seq;
      });
    let consecutiveLosses = 0;
    for (let i = ordered.length - 1; i >= 0; i -= 1) {
      const r = ordered[i].r;
      if (r.realizedPnlLamports < 0n || r.outcome === "FAILED_ONCHAIN") consecutiveLosses += 1;
      else break;
    }
    return {
      utcDay: today,
      utcDayLossLamports,
      utcDayNetPnlLamports,
      rolling24hLossLamports,
      rolling24hNetPnlLamports,
      consecutiveLosses,
      settledCount: records.length,
    };
  }

  function evaluateCapBreach(metrics) {
    if (metrics.utcDayLossLamports >= dailyCap) return "DAILY_REALIZED_LOSS_CAP_EXCEEDED";
    if (metrics.rolling24hLossLamports >= rollingCap) return "ROLLING_24H_LOSS_CAP_EXCEEDED";
    if (metrics.consecutiveLosses >= maxStreak) return "CONSECUTIVE_ONCHAIN_LOSSES_EXCEEDED";
    return null;
  }

  function tripDurableLatch(reason, metrics, txSignature = null) {
    const payload = {
      schema: LOSS_LATCH_SCHEMA,
      reason,
      latchedAtMs: nowFn(),
      latchedAtUtc: new Date(nowFn()).toISOString(),
      triggerTxSignature: txSignature,
      dailyLossCapLamports: dailyCap.toString(),
      rolling24hLossCapLamports: rollingCap.toString(),
      maxConsecutiveLosses: maxStreak,
      utcDayLossLamports: metrics.utcDayLossLamports.toString(),
      rolling24hLossLamports: metrics.rolling24hLossLamports.toString(),
      consecutiveLosses: metrics.consecutiveLosses,
    };
    try {
      writeDurableLatchFile(latchPath, payload, { fsImpl });
      return { ok: true, reason };
    } catch (err) {
      const code = err?.code || "ERROR";
      ioFaultReason = `LOSS_LATCH_WRITE_FAILED_${code}`;
      return { ok: false, reason: ioFaultReason };
    }
  }

  loadExistingLedger();
  if (!ioFaultReason) {
    const bootMetrics = computeMetrics();
    const bootBreach = evaluateCapBreach(bootMetrics);
    if (bootBreach && !probeLossLatch(latchPath, { fsImpl }).latched) {
      tripDurableLatch(bootBreach, bootMetrics);
    }
  }

  return {
    ledgerPath,
    latchPath,
    dailyLossCapLamports: dailyCap,
    rolling24hLossCapLamports: rollingCap,
    maxConsecutiveLosses: maxStreak,
    hasSettled: (txSignature) => settledSignatures.has(String(txSignature ?? "")),
    records: () => records.map((r) => ({ ...r })),
    checkGate({ nowMs = nowFn(), unreadSettlementCount = 0 } = {}) {
      const metrics = computeMetrics(nowMs);
      if (ioFaultReason) return { ok: false, latched: true, reason: ioFaultReason, metrics };
      const disk = probeLossLatch(latchPath, { fsImpl });
      if (disk.latched) return { ok: false, latched: true, reason: disk.reason, detail: disk.detail, metrics };
      const breach = evaluateCapBreach(metrics);
      if (breach) {
        const tripped = tripDurableLatch(breach, metrics);
        return { ok: false, latched: true, reason: tripped.reason, metrics };
      }
      if (Number.isInteger(unreadSettlementCount) && unreadSettlementCount > 0) {
        return { ok: false, latched: false, reason: "RISK_LEDGER_UNREAD_SETTLEMENT", unreadSettlementCount, metrics };
      }
      return { ok: true, latched: false, reason: "OK", metrics };
    },
    recordSettlement({
      txSignature,
      intentKey = null,
      outcome = "LANDED",
      solDeltaLamports,
      wsolDeltaLamports = 0n,
      realizedPnlLamports = null,
      feeLamports = null,
      slot = null,
      blockTimeMs = null,
    } = {}) {
      const sig = String(txSignature ?? "");
      if (!sig) throw new RangeError("txSignature is required for settlement recording");
      if (settledSignatures.has(sig)) {
        const gate = this.checkGate();
        return { ok: true, duplicate: true, latched: gate.latched, latchReason: gate.latched ? gate.reason : null, metrics: gate.metrics };
      }
      const solDelta = signedBig(solDeltaLamports, "solDeltaLamports");
      const wsolDelta = signedBig(wsolDeltaLamports, "wsolDeltaLamports");
      const realizedPnl = realizedPnlLamports !== null && realizedPnlLamports !== undefined ? signedBig(realizedPnlLamports, "realizedPnlLamports") : solDelta + wsolDelta;
      const lossLamports = realizedPnl < 0n ? -realizedPnl : 0n;
      const slotBigInt = parseOptionalSlot(slot);
      const recordedAtMs = nowFn();
      const tsMs = typeof blockTimeMs === "number" && Number.isSafeInteger(blockTimeMs) && blockTimeMs > 0 ? blockTimeMs : recordedAtMs;
      const normalizedOutcome = outcome === "FAILED_ONCHAIN" ? "FAILED_ONCHAIN" : "LANDED";
      const record = {
        schema: RISK_LEDGER_SCHEMA,
        txSignature: sig,
        intentKey: intentKey ? String(intentKey) : null,
        outcome: normalizedOutcome,
        slot: slotBigInt !== null ? slotBigInt.toString() : null,
        tsMs,
        recordedAtMs,
        feeLamports: feeLamports !== null && feeLamports !== undefined ? big(feeLamports, "feeLamports").toString() : null,
        solDeltaLamports: solDelta.toString(),
        wsolDeltaLamports: wsolDelta.toString(),
        realizedPnlLamports: realizedPnl.toString(),
        lossLamports: lossLamports.toString(),
      };
      try {
        appendDurableJsonLine(ledgerPath, record, { fsImpl });
      } catch (err) {
        const code = err?.code || "ERROR";
        ioFaultReason = `RISK_LEDGER_WRITE_FAILED_${code}`;
        tripDurableLatch(ioFaultReason, computeMetrics(recordedAtMs), sig);
        return { ok: false, duplicate: false, latched: true, latchReason: ioFaultReason, metrics: computeMetrics(recordedAtMs) };
      }
      settledSignatures.add(sig);
      records.push({
        ...record,
        slotBigInt,
        solDeltaLamports: solDelta,
        wsolDeltaLamports: wsolDelta,
        realizedPnlLamports: realizedPnl,
        lossLamports,
      });
      const metrics = computeMetrics(recordedAtMs);
      const breach = evaluateCapBreach(metrics);
      if (breach) {
        const tripped = tripDurableLatch(breach, metrics, sig);
        return { ok: true, duplicate: false, record, latched: true, latchReason: tripped.reason, metrics };
      }
      const disk = probeLossLatch(latchPath, { fsImpl });
      return { ok: true, duplicate: false, record, latched: disk.latched || Boolean(ioFaultReason), latchReason: ioFaultReason ?? (disk.latched ? disk.reason : null), metrics };
    },
    summary({ nowMs = nowFn() } = {}) {
      const gate = this.checkGate({ nowMs });
      return {
        schema: RISK_LEDGER_SCHEMA,
        latched: gate.latched,
        latchReason: gate.latched ? gate.reason : null,
        utcDay: gate.metrics.utcDay,
        utcDayLossLamports: gate.metrics.utcDayLossLamports.toString(),
        utcDayNetPnlLamports: gate.metrics.utcDayNetPnlLamports.toString(),
        rolling24hLossLamports: gate.metrics.rolling24hLossLamports.toString(),
        rolling24hNetPnlLamports: gate.metrics.rolling24hNetPnlLamports.toString(),
        consecutiveLosses: gate.metrics.consecutiveLosses,
        settledCount: gate.metrics.settledCount,
        dailyLossCapLamports: dailyCap.toString(),
        rolling24hLossCapLamports: rollingCap.toString(),
        maxConsecutiveLosses: maxStreak,
      };
    },
  };
}

// -----------------------------------------------------------------------------
// Armed candidate source: a fresh opportunity snapshot written by an upstream decoder / relay
// -----------------------------------------------------------------------------

export const OPPORTUNITY_SNAPSHOT_SCHEMA = "apex.sol_jito_bot.opportunities.v1";
const MAX_OPPORTUNITY_FILE_BYTES = 4 * 1024 * 1024;

/**
 * Reads `{ schema, asOfMs, obligations: [...], lstOpportunities: [...] }` (integers as decimal strings; each entry may
 * carry a resolved `execution` block). Missing, malformed, future-dated or stale (> maxAgeMs) snapshots yield no
 * candidates (fail closed). The scanners still apply their own slot-freshness checks to every entry.
 */
export function readOpportunitySnapshot(file, { nowMs = Date.now(), maxAgeMs = 2_000 } = {}) {
  const empty = (reason) => ({ ok: false, reason, obligations: [], lstOpportunities: [] });
  let doc;
  try {
    const st = fs.statSync(file);
    if (!st.isFile() || st.size > MAX_OPPORTUNITY_FILE_BYTES) return empty("OPPORTUNITY_FILE_INVALID");
    doc = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    return empty(err?.code === "ENOENT" ? "OPPORTUNITY_FILE_MISSING" : "OPPORTUNITY_FILE_UNREADABLE");
  }
  if (!doc || doc.schema !== OPPORTUNITY_SNAPSHOT_SCHEMA || !Number.isSafeInteger(doc.asOfMs)) return empty("OPPORTUNITY_FILE_INVALID");
  if (doc.asOfMs > nowMs + 1_000) return empty("OPPORTUNITY_FILE_FUTURE_DATED");
  if (nowMs - doc.asOfMs > maxAgeMs) return empty("OPPORTUNITY_FILE_STALE");
  return {
    ok: true,
    reason: "OK",
    obligations: Array.isArray(doc.obligations) ? doc.obligations.slice(0, 256) : [],
    lstOpportunities: Array.isArray(doc.lstOpportunities) ? doc.lstOpportunities.slice(0, 256) : [],
  };
}

// -----------------------------------------------------------------------------
// Armed runtime
// -----------------------------------------------------------------------------

/** Explicit https RPC URLs for armed mode (the public default endpoint is never used to sign). */
export function armedRpcUrls(env) {
  const raw = [env.SOL_RPC_PRIMARY_URL, env.SOL_RPC_FALLBACK_URL, env.SOL_RPC_URLS].filter(Boolean).join(",");
  return parseHttpsEndpoints(raw, "Solana RPC");
}

export function armedBlockEngineUrls(env) {
  return resolveBlockEngineUrls({
    urls: [env.SOL_JITO_BLOCK_ENGINE_URLS, env.JITO_BLOCK_ENGINE_URL].filter(Boolean).join(","),
    regions: env.SOL_JITO_BLOCK_ENGINE_REGIONS ?? "",
  });
}

/** `plan.prepare()` refusals that mean the RPC itself is failing or lagging (they stop the cycle, not just one candidate). */
const PLAN_PREPARE_RPC_CODES = Object.freeze(
  new Set(["PAYER_TOKEN_STATE_READ_FAILED", "PAYER_TOKEN_STATE_UNAVAILABLE", "PLAN_SLOT_NOT_REACHED", "PLAN_SLOT_UNVERIFIABLE"]),
);

/**
 * Total order for live candidates: exact bigint `netProfitLamports` descending, then id ascending. A candidate without a
 * valid bigint net profit sorts after every candidate that has one (it can never outrank a priced opportunity).
 */
export function compareLiveCandidates(a, b) {
  const na = typeof a?.netProfitLamports === "bigint" ? a.netProfitLamports : null;
  const nb = typeof b?.netProfitLamports === "bigint" ? b.netProfitLamports : null;
  if ((na === null) !== (nb === null)) return na === null ? 1 : -1;
  if (na !== null && na !== nb) return nb > na ? 1 : -1;
  const ia = candidateId(a);
  const ib = candidateId(b);
  return ia < ib ? -1 : ia > ib ? 1 : 0;
}

/**
 * Builds the armed runtime or throws `LiveExecutionRefusal("ARMED_PREFLIGHT_REFUSED")` with `.problems`. Order: URLs ->
 * key -> signer lock -> clients -> journal -> network preflight. Every failure after the lock releases it.
 */
export async function createSolLiveRuntime({
  env,
  cfg,
  fetchImpl = globalThis.fetch,
  nowFn = () => Date.now(),
  signerLockDir,
  haltPaths = null,
  journalDir = null,
  keyLoader = loadSolanaKeypair,
  breaker = null,
  onEvent = null,
  requireMainnetGenesis = true,
  requireContextSlot = true,
  settlementReader = null,
  klendFlashFeeReader = null,
  // #850 round 3: no longer inputs. Kamino plan / table reads are the runtime's own quorum read over its own live RPC client;
  // passing either refuses construction (KLEND_READER_INJECTION_REFUSED), armed or not, before the key is loaded.
  klendLiquidationReader = undefined,
  klendLookupTableReader = undefined,
  klendLiquidationCodec = null,
  triangularLegBuilders = null,
  fsImpl = fs,
} = {}) {
  const problems = [];
  if (klendLiquidationReader !== undefined || klendLookupTableReader !== undefined) {
    problems.push("KLEND_READER_INJECTION_REFUSED: the Kamino plan and lookup-table reads are the runtime's own two-provider quorum read; no reader can be injected");
  }
  if (klendLiquidationCodec !== null && !isKlendLiquidationCodec(klendLiquidationCodec)) problems.push("KLEND_LIQ_CODEC_INVALID: { evaluate, encode, planKeys, decodePlan } functions required");
  let liveTriangularFlag = false;
  try {
    liveTriangularFlag = readLiveTriangularFlag(env);
  } catch (err) {
    problems.push(`SOL_LIVE_TRIANGULAR_INVALID (${errText(err, 120)})`);
  }
  const liveTriangularEnabled = env?.[SOL_ARMED_KEY] === "1" && liveTriangularFlag;
  let rpcUrls = [];
  let beUrls = [];
  try {
    rpcUrls = armedRpcUrls(env);
    if (!rpcUrls.length) problems.push("SOL_RPC_URL_REQUIRED: set SOL_RPC_PRIMARY_URL (https) for armed mode");
    else {
      const hosts = distinctSolRpcHosts(rpcUrls);
      if (hosts.size < 2) {
        problems.push(
          `ARMED_SOL_NEEDS_TWO_RPC_HOSTS: ${hosts.size} distinct Solana RPC host(s); set SOL_RPC_URLS (or SOL_RPC_PRIMARY_URL + SOL_RPC_FALLBACK_URL) to at least two distinct providers`,
        );
      }
    }
  } catch (err) {
    problems.push(`SOL_RPC_URL_INVALID (${errText(err, 120)})`);
  }
  try {
    beUrls = armedBlockEngineUrls(env);
    if (!beUrls.length) problems.push("JITO_BLOCK_ENGINE_URL_REQUIRED: set SOL_JITO_BLOCK_ENGINE_REGIONS or JITO_BLOCK_ENGINE_URL (https)");
  } catch (err) {
    problems.push(`JITO_BLOCK_ENGINE_URL_INVALID (${errText(err, 120)})`);
  }
  let dailyLossCapLamports = DEFAULT_DAILY_LOSS_LAMPORTS;
  let rolling24hLossCapLamports = DEFAULT_ROLLING_24H_LOSS_LAMPORTS;
  let maxConsecutiveLosses = DEFAULT_MAX_CONSECUTIVE_LOSSES;
  let maxSimSlotLag = DEFAULT_MAX_SIM_SLOT_LAG;
  let maxTipLamports = DEFAULT_FLASH_MAX_TIP_LAMPORTS;
  try {
    if (env.SOL_JITO_DAILY_LOSS_LAMPORTS !== undefined && String(env.SOL_JITO_DAILY_LOSS_LAMPORTS).trim() !== "") {
      dailyLossCapLamports = big(env.SOL_JITO_DAILY_LOSS_LAMPORTS, "SOL_JITO_DAILY_LOSS_LAMPORTS", { min: 1n });
    }
    if (env.SOL_JITO_ROLLING_LOSS_LAMPORTS !== undefined && String(env.SOL_JITO_ROLLING_LOSS_LAMPORTS).trim() !== "") {
      rolling24hLossCapLamports = big(env.SOL_JITO_ROLLING_LOSS_LAMPORTS, "SOL_JITO_ROLLING_LOSS_LAMPORTS", { min: 1n });
    }
    if (env.SOL_JITO_MAX_CONSECUTIVE_LOSSES !== undefined && String(env.SOL_JITO_MAX_CONSECUTIVE_LOSSES).trim() !== "") {
      maxConsecutiveLosses = Number(big(env.SOL_JITO_MAX_CONSECUTIVE_LOSSES, "SOL_JITO_MAX_CONSECUTIVE_LOSSES", { min: 1n }));
    }
    if (env.SOL_JITO_MAX_SIM_SLOT_LAG !== undefined && String(env.SOL_JITO_MAX_SIM_SLOT_LAG).trim() !== "") {
      maxSimSlotLag = big(env.SOL_JITO_MAX_SIM_SLOT_LAG, "SOL_JITO_MAX_SIM_SLOT_LAG", { min: 0n });
    }
    if (env.SOL_JITO_MAX_TIP_LAMPORTS !== undefined && String(env.SOL_JITO_MAX_TIP_LAMPORTS).trim() !== "") {
      maxTipLamports = big(env.SOL_JITO_MAX_TIP_LAMPORTS, "SOL_JITO_MAX_TIP_LAMPORTS", { min: DEFAULT_STATIC_MIN_TIP_LAMPORTS });
    }
  } catch (err) {
    problems.push(`SOL_LIVE_RISK_CONFIG_INVALID (${errText(err, 120)})`);
  }
  // #766 round 4 P1-1: the runtime honours the operator borrow cap / re-size budget itself (env AND cfg.jitoConfig), so a
  // runCycle caller that omits a per-call cap can never borrow above it; malformed values refuse arming.
  let runtimeResize = { maxBorrowLamports: null, resizeBudgetMs: null };
  try {
    runtimeResize = resolveRuntimeResizeLimits({ env, cfg });
  } catch (err) {
    problems.push(`SOL_LIVE_RISK_CONFIG_INVALID (${errText(err, 120)})`);
  }
  const refusal = (list) => Object.assign(new LiveExecutionRefusal("ARMED_PREFLIGHT_REFUSED", list.join("; ")), { problems: list });
  if (problems.length) throw refusal(problems);

  let signer;
  try {
    signer = keyLoader({ env });
  } catch (err) {
    throw refusal([`KEYPAIR_REFUSED (${err?.code ?? "KEYPAIR_INVALID"})`]);
  }
  const lock = acquireSolSignerLock({ pubkey: signer.publicKey, ...(signerLockDir ? { dir: signerLockDir } : {}), nowFn });
  if (!lock.ok) throw refusal([lock.reason]);
  try {
    const scannerEnv = deriveScannerEnv(env);
    const rpc = createLiveSolanaRpcClient({ rpcUrls, fetchImpl, timeoutMs: cfg.rpcTimeoutMs ?? 4_000, nowFn });
    const blockEngine = createJitoBlockEngineClient({ urls: beUrls, fetchImpl, authUuid: env.SOL_JITO_AUTH_UUID ?? null, nowFn, ourSigner: signer.publicKey });
    const floor = env.SOL_JITO_MIN_SOL_BALANCE_LAMPORTS ? big(env.SOL_JITO_MIN_SOL_BALANCE_LAMPORTS, "SOL_JITO_MIN_SOL_BALANCE_LAMPORTS", { min: 1n }) : DEFAULT_SOL_GAS_FLOOR_LAMPORTS;
    const gas = createSolGasTelemetry({ rpc, pubkey: signer.publicKey, floorLamports: floor, nowFn });
    const cache = createBlockhashLeaderCache({ rpc, env: scannerEnv, commitment: "confirmed", nowFn });
    const halts = haltPaths ?? defaultHaltPaths({ stateDir: cfg.stateDir });
    const journal = createPreSendJournal({ dir: journalDir ?? path.join(cfg.stateDir, "live_journal"), nowFn });
    const riskLedger = createSolLiveRiskLedger({
      stateDir: cfg.stateDir,
      dailyLossCapLamports,
      rolling24hLossCapLamports,
      maxConsecutiveLosses,
      nowFn,
      fsImpl,
    });
    const bootRiskGate = riskLedger.checkGate();
    if (!bootRiskGate.ok) throw refusal([bootRiskGate.reason]);
    const pre = await runArmedNetworkPreflight({ rpc, blockEngine, gas, blockhashSource: cache, haltPaths: halts, requireMainnetGenesis });
    if (!pre.ok) throw refusal(pre.problems);

    const txSettlementReader =
      settlementReader ?? createConfirmedTxSettlementReader({ rpcUrls, fetchImpl, timeoutMs: cfg.rpcTimeoutMs ?? 4_000, nowFn });
    const payerWsolAta = getAssociatedTokenAddress({ owner: signer.publicKey, mint: WSOL_MINT });
    const pendingSettlements = new Map();
    let released = false;

    const emitSafe = (type, payload) => {
      if (typeof onEvent !== "function") return;
      try {
        onEvent(type, payload);
      } catch {
        // observers never break settlement
      }
    };

    /**
     * SOLJITO-4: Asynchronous settlement OUTSIDE the executor's critical submit lock so slow `getTransaction`
     * RPC calls never delay an active slot. Deduplicated per signature and shutdown-safe.
     */
    function scheduleSettlement(entry) {
      if (released || !entry?.txSignature) return;
      const sig = entry.txSignature;
      if (riskLedger.hasSettled(sig) || pendingSettlements.has(sig)) return;
      const outcome = entry.state === "FAILED_ONCHAIN" ? "FAILED_ONCHAIN" : "LANDED";
      const task = (async () => {
        try {
          const res = await txSettlementReader.getConfirmedTransaction(sig);
          if (released) return;
          if (!res || res.status !== "FOUND" || !res.tx) return;
          const parsed = extractConfirmedPayerSolWsolDelta(res.tx, { payer: signer.publicKey, wsolAta: payerWsolAta });
          if (!parsed.ok) {
            emitSafe("LIVE_SETTLEMENT_ERROR", { txSignature: sig, reason: parsed.reason });
            return;
          }
          const effectiveOutcome = parsed.onchainErr !== null ? "FAILED_ONCHAIN" : outcome;
          const recorded = riskLedger.recordSettlement({
            txSignature: sig,
            intentKey: entry.intentKey ?? null,
            outcome: effectiveOutcome,
            solDeltaLamports: parsed.solDeltaLamports,
            wsolDeltaLamports: parsed.wsolDeltaLamports,
            realizedPnlLamports: parsed.realizedPnlLamports,
            feeLamports: parsed.feeLamports,
            slot: parsed.slot,
            blockTimeMs: parsed.blockTimeMs,
          });
          emitSafe("LIVE_SETTLED", {
            txSignature: sig,
            outcome: effectiveOutcome,
            realizedPnlLamports: parsed.realizedPnlLamports.toString(),
            latched: recorded.latched,
            latchReason: recorded.latchReason,
          });
          if (recorded.latched) emitSafe("LIVE_LOSS_LATCHED", { txSignature: sig, reason: recorded.latchReason });
        } catch (err) {
          emitSafe("LIVE_SETTLEMENT_ERROR", { txSignature: sig, reason: errText(err, 120) });
        } finally {
          pendingSettlements.delete(sig);
        }
      })();
      pendingSettlements.set(sig, task);
    }

    function unreadFinalizedCount() {
      let count = 0;
      for (const entry of journal.list()) {
        if ((entry.state === "LANDED" || entry.state === "FAILED_ONCHAIN") && !riskLedger.hasSettled(entry.txSignature)) {
          count += 1;
        }
      }
      return Math.max(count, pendingSettlements.size);
    }

    function scheduleUnsettledJournalEntries() {
      for (const entry of journal.list()) {
        if ((entry.state === "LANDED" || entry.state === "FAILED_ONCHAIN") && !riskLedger.hasSettled(entry.txSignature)) {
          scheduleSettlement(entry);
        }
      }
    }

    // P1-3: the executor reads pre-state and simulates through a view that can be pinned to a plan's slot.
    const executorRpc = createSlotPinnedRpc(rpc);
    const executor = createLiveBundleExecutor({
      armed: true,
      signer,
      signerLock: lock,
      rpc: executorRpc,
      blockEngine,
      journal,
      haltPaths: halts,
      gas,
      blockhashSource: cache,
      tipAccounts: pre.tipAccounts,
      nowFn,
      maxPendingBundles: Number(env.SOL_JITO_MAX_PENDING_BUNDLES ?? 2) || 2,
      requireContextSlot,
      maxSimSlotLag,
      checkRiskGate: () => riskLedger.checkGate({ unreadSettlementCount: unreadFinalizedCount() }),
      onEvent,
      onLanded: (entry) => {
        scheduleSettlement(entry);
      },
      onFailedOnchain: (entry) => {
        breaker?.recordFailure?.({
          kind: "LIVE_TX_FAILED_ONCHAIN",
          detail: `bundle ${entry.txSignature.slice(0, 12)} failed on chain`,
          revertBurnLamports: BASE_SIGNATURE_FEE_LAMPORTS + BigInt(entry.meta?.tipLamports ?? 0),
        });
        scheduleSettlement(entry);
      },
    });
    let jupiter = null;
    if (env.SOL_JITO_JUPITER_API_URL) {
      jupiter = createJupiterSwapClient({ baseUrl: env.SOL_JITO_JUPITER_API_URL, apiKey: env.SOL_JITO_JUPITER_API_KEY ?? null, fetchImpl, nowFn });
    }
    const klendWsol = readKlendWsolReserveConfig(env);
    const flashFeeBps = env.SOL_JITO_KLEND_FLASH_FEE_BPS ?? null;
    const maxPerCycle = Math.max(1, Math.min(4, Number.parseInt(env.SOL_JITO_MAX_SUBMISSIONS_PER_CYCLE ?? "1", 10) || 1));
    let lastCycle = null;
    const release = () => {
      if (released) return;
      released = true;
      cache.stop();
      lock.release();
    };
    const flushSettlements = async () => {
      while (pendingSettlements.size > 0) {
        await Promise.allSettled([...pendingSettlements.values()]);
      }
    };

    scheduleUnsettledJournalEntries();

    return {
      schema: SOL_LIVE_SCHEMA,
      liveTriangularEnabled,
      // W69: the KLend WSOL flash reserve when the verified liquidation slice can run (codec + Jupiter + reserve + this runtime's
      // own >= 2-provider live RPC client), else null; the runner promotes only Kamino rows whose debt reserve is this one.
      klendLiquidationReserve:
        isKlendLiquidationCodec(klendLiquidationCodec) && liveRpcQuorumProviders(rpc) && jupiter && klendWsol?.ok ? klendWsol.accounts.reserve : null,
      signer,
      lock,
      rpc,
      blockEngine,
      gas,
      cache,
      journal,
      executor,
      riskLedger,
      /** #766 round 4: the runtime-level borrow cap / re-size budget (env + cfg.jitoConfig; null = absent). */
      resizeLimits: Object.freeze({ ...runtimeResize }),
      settlementReader: txSettlementReader,
      flushSettlements,
      release,
      start() {
        cache.start();
        return this;
      },
      /** One live cycle: lookup-first reconcile of pending entries, then submit best executable candidates, then reconcile. */
      async runCycle({ candidates = [], triangularCandidates = [], jitoConfig = {} } = {}) {
        scheduleUnsettledJournalEntries();
        if (journal.pending().length) await executor.reconcile();
        const results = [];
        const combined = [...(Array.isArray(candidates) ? candidates : [])];
        if (liveTriangularEnabled && Array.isArray(triangularCandidates) && triangularCandidates.length) {
          const seenIds = new Set(combined.map((c) => candidateId(c)).filter(Boolean));
          for (const tri of triangularCandidates) {
            const tid = candidateId(tri);
            if (!tid || seenIds.has(tid)) continue;
            seenIds.add(tid);
            combined.push(tri);
          }
        }
        const ranked = combined
          .filter((c) => {
            if (c?.kind === TRIANGULAR_KIND) {
              if (!liveTriangularEnabled) return c?.executable === true; // falls through to resolveSolExecution -> TRIANGULAR_LIVE_DISABLED
              return typeof c?.netProfitLamports === "bigint" && c.netProfitLamports > 0n;
            }
            return c?.executable === true;
          })
          .sort(compareLiveCandidates);
        const cycleBorrowCap = effectiveCycleBorrowCap(runtimeResize.maxBorrowLamports, jitoConfig.maxBorrowLamports);
        const cycleBudgetMs = jitoConfig.resizeBudgetMs ?? runtimeResize.resizeBudgetMs;
        let submitted = 0;
        for (const cand of ranked) {
          if (submitted >= maxPerCycle) break;
          const isTriangular = cand?.kind === TRIANGULAR_KIND;
          const plan = resolveSolExecution(cand, {
            rpc,
            jupiter,
            klendWsol,
            cfg: {
              microLamportsPerCu: jitoConfig.microLamportsPerCu ?? 0n,
              slippageBps: env.SOL_JITO_LIVE_SLIPPAGE_BPS ?? DEFAULT_LIVE_SLIPPAGE_BPS,
              minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n,
              flashFeeBps,
              tipFloorP50Lamports: jitoConfig.tipFloorP50Lamports ?? DEFAULT_FLASH_TIP_P50_LAMPORTS,
              tipFloorP75Lamports: jitoConfig.tipFloorP75Lamports ?? DEFAULT_FLASH_TIP_P75_LAMPORTS,
              tipFloorP95Lamports: jitoConfig.tipFloorP95Lamports ?? DEFAULT_FLASH_TIP_P95_LAMPORTS,
              targetShareBps: jitoConfig.targetShareBps ?? jitoConfig.targetTipShareBp ?? DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
              maxTipLamports: jitoConfig.maxTipLamports ?? maxTipLamports,
              maxTipShareBps: jitoConfig.maxTipShareBp ?? DEFAULT_FLASH_MAX_TIP_SHARE_BPS,
              recalibrateTip: jitoConfig.recalibrateTip === true,
              klendFlashFeeReader,
              klendLiquidationCodec,
              liveTriangularEnabled,
              currentSlot: jitoConfig.currentSlot ?? cand?.currentSlot ?? null,
              maxSlotLag: jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
              triangularLegBuilders,
              // W68 #766 P1-1 / round 4: final-borrow ceiling = min(runtime cap from env + cfg.jitoConfig, per-call cap); a
              // malformed per-call cap passes through and is refused (INVALID_BORROW_CAP). Budget = per-call ?? runtime.
              ...(cycleBorrowCap !== null ? { maxBorrowLamports: cycleBorrowCap } : {}),
              ...(jitoConfig.resizeBorrow === false ? { resizeBorrow: false } : {}),
              ...(jitoConfig.resizeMaxEvaluations !== undefined ? { resizeMaxEvaluations: jitoConfig.resizeMaxEvaluations } : {}),
              ...(cycleBudgetMs !== undefined && cycleBudgetMs !== null ? { resizeBudgetMs: cycleBudgetMs } : {}),
              ...(jitoConfig.quoteMaxSlotSkew !== undefined ? { quoteMaxSlotSkew: jitoConfig.quoteMaxSlotSkew } : {}),
              resizeNowFn: nowFn,
            },
          });
          if (!plan.ok) {
            // Hard Line 5: a Drift / dSOL candidate is a refusal, never a quiet skip (#735 reports it as REFUSED).
            const status = plan.reason === "BLOCKED_PROTOCOL_DRIFT" ? "REFUSED" : "SKIPPED";
            results.push({ id: candidateId(cand), kind: cand?.kind ?? null, status, reason: plan.reason, ...(status === "REFUSED" ? { stage: "plan", txSignature: null } : {}) });
            continue;
          }
          // P1-2: read which payer token accounts exist BEFORE the gas check, so `requiredLamports` and the on-chain
          // floor both carry the rent this transaction will really pay. The same state is handed to build().
          let payerTokenState = null;
          if (typeof plan.prepare === "function") {
            try {
              payerTokenState = await plan.prepare({ payer: signer.publicKey });
            } catch (err) {
              const code = err instanceof LiveExecutionRefusal ? err.code : "PAYER_TOKEN_STATE_READ_FAILED";
              // A failed / lagging RPC is global ("prestate" stops the top-K walk); a bad mint or account is this candidate's.
              const rpcWide = PLAN_PREPARE_RPC_CODES.has(code);
              results.push({
                id: candidateId(cand),
                kind: cand?.kind ?? null,
                status: "REFUSED",
                stage: rpcWide ? "prestate" : "build",
                reason: (err instanceof LiveExecutionRefusal ? errText(err?.message ?? code, 200) : `${code}: ${errText(err, 120)}`).slice(0, 200),
                txSignature: null,
              });
              if (rpcWide) break;
              continue;
            }
          }
          submitted += 1;
          const wsolAta = payerWsolAta;
          // The executor reads simAddresses after build(): every writable account of the plan is watched (the guard
          // refuses with GUARD_WRITABLE_UNWATCHED if one is ever missing, so this fails closed).
          const watch = [wsolAta];
          let releasePin = null;
          const build = async (ctx) => {
            const built = await plan.build(payerTokenState ? { ...ctx, payerTokenState } : ctx);
            // W68 PR #748 P1-1: last check before signing; resolveSolExecution already clamped, so this only fires on a bug.
            const builtTip = built?.expectedTip?.lamports;
            const tipCap = jitoConfig.maxTipLamports ?? maxTipLamports;
            if (typeof builtTip !== "bigint" || builtTip > tipCap || builtTip > plan.tipLamports) {
              throw new LiveExecutionRefusal("TIP_ABOVE_MAX_TIP_LAMPORTS", `built tip ${String(builtTip)} > cap ${tipCap} / plan ${plan.tipLamports}`);
            }
            for (const k of writableAccountsOf(built.instructions)) if (k !== signer.publicKey && !watch.includes(k)) watch.push(k);
            // #729 round 3: the guard checks every declared payer token account before / after, so each one is watched.
            for (const a of Array.isArray(built.payerTokenAccounts) ? built.payerTokenAccounts : []) {
              if (typeof a?.address === "string" && a.address !== signer.publicKey && !watch.includes(a.address)) watch.push(a.address);
            }
            // P1-3: from here the executor's pre-state read and simulation must have reached the plan's slot.
            if (built.minContextSlot !== undefined && built.minContextSlot !== null) {
              releasePin = executorRpc.pinMinContextSlot(built.minContextSlot);
            }
            return built;
          };
          const candLabels = [
            cand.protocol,
            cand.dexVenue,
            cand.swapVenue,
            cand.flashProvider,
            ...(isTriangular && Array.isArray(cand.tokens) ? cand.tokens : []),
            ...(isTriangular && Array.isArray(cand.route) ? cand.route.map((l) => l?.venue) : []),
          ].filter(Boolean);
          let res;
          try {
            res = await executor.submit({
              intentKey: plan.intentKey,
              layout: "flash_arb",
              buildInstructions: build,
              simAddresses: watch,
              guard: flashArbNetBalanceGuard({
                payer: signer.publicKey,
                wsolAta,
                minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n,
                ...(isTriangular ? { enforcePayerSolDrop: true, gasFloorLamports: gas.floorLamports } : {}),
              }),
              // Native SOL this bundle takes from the payer: tip + fee + token-account rent (0 when the accounts exist).
              requiredLamports:
                plan.tipLamports + (plan.txFeeLamports ?? BASE_SIGNATURE_FEE_LAMPORTS) + (payerTokenState?.rentPayableLamports ?? 0n),
              labels: candLabels,
              meta: { bot: "sol_jito_bot", kind: cand.kind, id: candidateId(cand), source: plan.source },
            });
          } finally {
            if (releasePin) releasePin();
          }
          results.push({
            id: candidateId(cand),
            kind: cand?.kind ?? null,
            status: res.ok ? res.status : "REFUSED",
            stage: res.stage,
            reason: res.reason,
            txSignature: res.txSignature ?? null,
          });
        }
        const reconciled = await executor.reconcile();
        await gas.refresh();
        lastCycle = { candidates: ranked.length, submitted, results: results.slice(0, 8), reconciled };
        return lastCycle;
      },
      /** Status fields merged into keeper_status.json (gas keys at the top level for the fleet supervisor). */
      statusFields({ nowMs = nowFn() } = {}) {
        const ex = executor.status();
        return {
          mode: "LIVE_ARMED_ATOMIC",
          liveArmed: true,
          liveBroadcastCapable: LIVE_EXECUTOR_BROADCAST_CAPABLE,
          broadcastsAttempted: ex.stats.broadcastsAttempted,
          ...gas.fields({ nowMs }),
          live: {
            schema: SOL_LIVE_SCHEMA,
            broadcasterSchema: BROADCASTER_SCHEMA,
            liveTriangularEnabled,
            payer: signer.publicKey,
            signerLock: ex.signerLock,
            rpcEndpoints: rpc.redactedUrls,
            blockEngineEndpoints: blockEngine.redactedUrls,
            jupiter: jupiter ? jupiter.redactedBase : null,
            klendWsolReserve: klendWsol.ok ? "CONFIGURED" : klendWsol.reason,
            stats: ex.stats,
            journal: ex.journal,
            riskLedger: {
              ...riskLedger.summary({ nowMs }),
              unreadSettlements: unreadFinalizedCount(),
              pendingSettlements: pendingSettlements.size,
            },
            lastRefusals: ex.lastRefusals,
            lastCycle,
          },
        };
      },
    };
  } catch (err) {
    lock.release();
    throw err;
  }
}
