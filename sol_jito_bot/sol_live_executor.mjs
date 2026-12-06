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
 * that ends lower, closes, changes owner / delegate / close authority is refused (R-222).
 *
 * On-chain profit floor (R-219): before signing, the final swap of the flash window must encode a minimum WSOL out >=
 * borrow + flash fee + tip + fee + minProfitLamports (exact integers; `assertFlashArbProfitFloor`), so a bundle that
 * would lose reverts on chain. The Jupiter route tightens leg 2's slippage to meet it; an uncomputable floor refuses.
 */

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { createBlockhashLeaderCache } from "./blockhash_leader_cache.mjs";
import { decodeAddressLookupTableAccount } from "./alt_shredstream_adapter.mjs";
import { checkJupiterV6SwapInstruction } from "./quote_parity_and_canary.mjs";
import {
  DEFAULT_MAX_SLOT_LAG,
  DRIFT_PROGRAM_ID,
  LiveArmViolationError,
  SOL_MAX_TX_COMPUTE_UNITS,
  checkSlotFreshness,
  errText,
  isBlockedProtocol,
  redactUrl,
} from "./sol_rpc_safety.mjs";
import { KAMINO_U64_MAX } from "./lending_liq_scanner.mjs";
import { DRIFT_DSOL_MINT, isDriftLst } from "./live_pool_snapshot_writer.mjs";
import { TRIANGULAR_KIND, TRIANGULAR_TOKEN_MINTS } from "./live_opportunity_producer.mjs";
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
  defaultHaltPaths,
  deriveScannerEnv,
  makeIntentKey,
  parseHttpsEndpoints,
  parseJsonExact,
  resolveBlockEngineUrls,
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
export const KAMINO_MAIN_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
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

function big(value, label, { min = 0n } = {}) {
  let out;
  if (typeof value === "bigint") out = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) out = BigInt(value);
  else if (typeof value === "string" && /^\d{1,30}$/.test(value.trim())) out = BigInt(value.trim());
  else throw new RangeError(`${label} must be an exact integer`);
  if (out < min) throw new RangeError(`${label} must be >= ${min}`);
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
export function createJupiterSwapClient({ baseUrl, apiKey = null, fetchImpl = globalThis.fetch, timeoutMs = 2_500 } = {}) {
  const [href] = parseHttpsEndpoints([baseUrl], "Jupiter swap API");
  if (!href) throw new RangeError("a https Jupiter swap API URL is required");
  if (typeof fetchImpl !== "function") throw new TypeError("fetch implementation is required");
  const base = href.replace(/\/+$/, "");
  const key = typeof apiKey === "string" && /^[\x21-\x7e]{1,256}$/.test(apiKey) ? apiKey : null;

  async function request(method, url, body = null) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await fetchImpl(url, {
        method,
        headers: { accept: "application/json", ...(body ? { "content-type": "application/json" } : {}), ...(key ? { "x-api-key": key } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}),
        redirect: "error",
        signal: controller.signal,
      });
      if (!res || typeof res.ok !== "boolean") throw new Error("jupiter_response_malformed");
      if (!res.ok) throw new Error(`jupiter_http_${Number(res.status) || 0}`);
      const text = await res.text();
      if (typeof text !== "string" || text.length > MAX_RESPONSE_CHARS) throw new Error("jupiter_body_too_large");
      return parseJsonExact(text);
    } catch (err) {
      throw new Error(`jupiter ${method} failed: ${errText(err?.name === "AbortError" ? "timeout" : err, 120)}`);
    } finally {
      clearTimeout(timer);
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
    async quote({ inputMint, outputMint, amount, slippageBps, dexes = null, excludeDexes = null, maxAccounts = null }) {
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
      const q = await request("GET", `${base}/quote?${params}`);
      if (!q || typeof q !== "object") throw new LiveExecutionRefusal("QUOTE_MISMATCH", "Jupiter quote malformed");
      assertNoDriftInQuote(q);
      if (q.inputMint !== inputMint || q.outputMint !== outputMint || (q.swapMode && q.swapMode !== "ExactIn")) {
        throw new LiveExecutionRefusal("QUOTE_MISMATCH", "Jupiter quote does not echo the request");
      }
      if (!Array.isArray(q.routePlan) || q.routePlan.length === 0) throw new LiveExecutionRefusal("QUOTE_MALFORMED", "routePlan missing");
      if (q.platformFee && Number(q.platformFee.feeBps ?? 0) !== 0) throw new LiveExecutionRefusal("QUOTE_PLATFORM_FEE", "platform fee must be 0");
      const inAmount = big(q.inAmount, "quote.inAmount", { min: 1n });
      if (inAmount !== amt) throw new LiveExecutionRefusal("QUOTE_MISMATCH", "quote inAmount differs from the request");
      return {
        quoteResponse: q,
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

/** Fetches and decodes active, Drift-free Address Lookup Tables (fail closed on anything missing or deactivated). */
export async function fetchLookupTables(rpc, keys) {
  const unique = [...new Set(keys)];
  if (!unique.length) return [];
  if (unique.length > 32) throw new LiveExecutionRefusal("TOO_MANY_LOOKUP_TABLES");
  for (const k of unique) {
    if (isDriftOrDsol(k)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift / dSOL lookup table key");
    if (!isValidPubkey(k)) throw new LiveExecutionRefusal("ALT_KEY_INVALID");
  }
  const res = await rpc.getMultipleAccounts(unique, { encoding: "base64", commitment: "confirmed" });
  const values = res?.value;
  if (!Array.isArray(values) || values.length !== unique.length) throw new LiveExecutionRefusal("ALT_FETCH_MALFORMED");
  return unique.map((key, i) => {
    const acct = values[i];
    if (!acct) throw new LiveExecutionRefusal("ALT_MISSING", key.slice(0, 8));
    const raw = Array.isArray(acct.data) ? acct.data[0] : null;
    const decoded = decodeAddressLookupTableAccount(typeof raw === "string" ? raw : null, { owner: String(acct.owner ?? "") });
    if (!decoded.ok) throw new LiveExecutionRefusal(decoded.reason === "ALT_CONTAINS_DRIFT" ? "BLOCKED_PROTOCOL_DRIFT" : decoded.reason);
    if (!decoded.active) throw new LiveExecutionRefusal("ALT_DEACTIVATED", key.slice(0, 8));
    if (decoded.addresses.some((a) => isDriftOrDsol(a))) {
      throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL address in ALT ${key.slice(0, 8)}`);
    }
    return { key, addresses: decoded.addresses };
  });
}

/** Removes byte-identical duplicate instructions (e.g. two idempotent ATA creations for the same account). */
function dedupeInstructions(list) {
  const seen = new Set();
  return list.filter((ix) => {
    const id = `${ix.programId}|${ix.keys.map((k) => `${k.pubkey}:${k.isSigner ? 1 : 0}${k.isWritable ? 1 : 0}`).join(",")}|${Buffer.from(ix.data).toString("hex")}`;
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
    if (!isValidPubkey(String(v)) || isBlockedProtocol(v)) return { ok: false, reason: `KLEND_WSOL_RESERVE_INVALID_${k}` };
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
  if (!snap || !TOKEN_PROGRAM_IDS.has(snap.owner) || snap.data.length < 165) return null;
  return base58Encode(snap.data.subarray(32, 64)) === payer ? snap.data : null;
}

/** Exact flash-arb net-balance guard over the simulated post-state (R-222, SOLJITO-3, SOLJITO-8). */
export function flashArbNetBalanceGuard({
  payer,
  wsolAta,
  minProfitLamports,
  enforcePayerSolDrop = false,
  maxBaseTxFeeLamports = null,
}) {
  const floor = big(minProfitLamports, "minProfitLamports", { min: 1n });
  const maxBaseFee = maxBaseTxFeeLamports !== null && maxBaseTxFeeLamports !== undefined
    ? big(maxBaseTxFeeLamports, "maxBaseTxFeeLamports")
    : null;
  return ({ addresses, pre, post, signed, plan, sim = null, preStateSlot = null, simSlot = null }) => {
    const effPreSlot = preStateSlot ?? sim?.preStateSlot ?? null;
    const effSimSlot = simSlot ?? sim?.simSlot ?? null;
    if (effPreSlot !== null && effSimSlot !== null && BigInt(effSimSlot) < BigInt(effPreSlot)) {
      return { ok: false, reason: "SIM_SLOT_REGRESSION" };
    }
    const iPayer = addresses.indexOf(payer);
    const iWsol = addresses.indexOf(wsolAta);
    if (iPayer < 0 || iWsol < 0) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    if (!pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_PAYER_MISSING" };
    if (!Array.isArray(plan?.instructions)) return { ok: false, reason: "GUARD_PLAN_MISSING" };
    const unwatched = writableAccountsOf(plan.instructions).find((k) => !addresses.includes(k));
    if (unwatched) return { ok: false, reason: `GUARD_WRITABLE_UNWATCHED (${unwatched.slice(0, 8)})` };
    const nonWsolResiduals = [];
    let newPayerTokenRentLamports = 0n;
    for (let i = 0; i < addresses.length; i += 1) {
      const a = payerToken(pre[i], payer);
      const b = payerToken(post[i], payer);
      const id = addresses[i].slice(0, 8);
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
        if (pre[i] === null && typeof post[i]?.lamports === "bigint") {
          newPayerTokenRentLamports += post[i].lamports;
        }
        const postAmt = b.readBigUInt64LE(64);
        if (addresses[i] !== wsolAta && postAmt > 0n) {
          nonWsolResiduals.push({ account: addresses[i], mint: base58Encode(b.subarray(0, 32)), residualUnits: postAmt.toString() });
        }
      }
    }
    const lamportsDelta = post[iPayer].lamports - pre[iPayer].lamports;
    const wsolDelta = tokenAmountOf(post[iWsol], { mint: WSOL_MINT, owner: payer }) - tokenAmountOf(pre[iWsol], { mint: WSOL_MINT, owner: payer });
    // The simulated payer post-state is already debited the fee (Agave `validate_fee_payer`): charge it once, not twice.
    // Non-WSOL residual dust is NEVER valued toward `net`: the floor is 100% hard realized SOL+WSOL profit.
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const net = lamportsDelta + wsolDelta;
    const summary = { lamportsDelta: lamportsDelta.toString(), wsolDelta: wsolDelta.toString(), feeLamports: fee.toString(), netLamports: net.toString() };
    if (enforcePayerSolDrop || maxBaseFee !== null) {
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
 * Smoothly bids competitive percentile floors (`ceil(P50 * 1.15)` for thin edges, linearly stepping up toward
 * `P75` and `P95`, and scaling up to `targetShareBps` of net surplus on fat 50-500 bps flash arbs) while ALWAYS
 * enforcing:
 *   1. `grossProfitBeforeTipLamports - tipLamports >= minNetProfitLamports > 0n`
 *   2. `staticMinTipLamports <= tipLamports <= maxTipLamports`
 *   3. Refusal (`ok: false, tipLamports: 0n`) whenever `grossProfitBeforeTipLamports < minNetProfitLamports + staticMinTipLamports`.
 */
export function calibrateFlashArbTipLamports({
  grossProfitBeforeTipLamports,
  minNetProfitLamports,
  tipFloorP50Lamports = DEFAULT_FLASH_TIP_P50_LAMPORTS,
  tipFloorP75Lamports = DEFAULT_FLASH_TIP_P75_LAMPORTS,
  tipFloorP95Lamports = DEFAULT_FLASH_TIP_P95_LAMPORTS,
  targetShareBps = DEFAULT_FLASH_TARGET_TIP_SHARE_BPS,
  maxTipLamports = DEFAULT_FLASH_MAX_TIP_LAMPORTS,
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
  const shareBid = (surplus * shareBps) / 10_000n;
  // P2-4: never hand away > targetShareBps of surplus on thin edges unless forced by Jito's protocol staticMinTip.
  const shareCap = maxBig(minTip, minBig(surplus, shareBid));
  const hardCeiling = minBig(surplus, maxTip);
  const effectiveCap = minBig(hardCeiling, shareCap);
  let desired;
  if (surplus < p50Bid) {
    desired = p50Bid;
  } else if (surplus < 2n * p75Bid) {
    const span = 2n * p75Bid - p50Bid;
    const interp = span > 0n ? p50Bid + ((p75Bid - p50Bid) * (surplus - p50Bid)) / span : p75Bid;
    desired = maxBig(interp, shareBid);
  } else if (surplus < 2n * p95Bid) {
    const span = 2n * p95Bid - 2n * p75Bid;
    const interp = span > 0n ? p75Bid + ((p95Bid - p75Bid) * (surplus - 2n * p75Bid)) / span : p95Bid;
    desired = maxBig(interp, shareBid);
  } else {
    desired = maxBig(p95Bid, shareBid);
  }
  const tipLamports = minBig(maxBig(desired, minTip), effectiveCap);
  let tier;
  if (desired > maxTip && maxTip <= surplus && maxTip <= shareCap) tier = "MAX_TIP_CAPPED";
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
    effectiveShareBps,
  };
}

/**
 * Minimum WSOL the final swap must return: borrow + ceil(borrow * flashFeeBps / 10,000) + tip + 5,000 + ceil(cu *
 * price / 1e6) + minProfit, exact integers. `{ ok: false, reason }` when an input is missing or when optional
 * on-chain KLend fee telemetry exceeds configured `SOL_JITO_KLEND_FLASH_FEE_BPS` (`KLEND_FLASH_FEE_EXCEEDS_CONFIG`).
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
}) {
  const feeCheck = verifyKlendFlashFeeBps({ flashFeeBps, expectedFlashFeeBps, onchainFlashLoanFeeSf });
  if (!feeCheck.ok) return feeCheck;
  try {
    const bps = feeCheck.configuredFlashFeeBps;
    const borrow = big(borrowLamports, "borrowLamports", { min: 1n });
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + (big(computeUnitLimit, "computeUnitLimit") * big(microLamportsPerCu, "microLamportsPerCu") + 999_999n) / 1_000_000n;
    const flashFee = (borrow * bps + 9_999n) / 10_000n;
    return { ok: true, lamports: borrow + flashFee + big(tipLamports, "tipLamports") + fee + big(minProfitLamports, "minProfitLamports", { min: 1n }) };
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

function candidateId(c) {
  return String(c?.obligationId ?? c?.opportunityId ?? c?.routeId ?? "").slice(0, 96);
}

function resolveTriangularMint(symbolOrMint, explicitMint = null) {
  if (isDriftOrDsol(symbolOrMint) || isDriftOrDsol(explicitMint)) {
    return { ok: false, code: "BLOCKED_PROTOCOL_DRIFT", detail: "Drift / dSOL blocked (Hard Line 5)" };
  }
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
    return { ok: true, mint: m };
  }
  const s = String(symbolOrMint ?? "").trim();
  if (Object.hasOwn(TRIANGULAR_TOKEN_MINTS, s)) return { ok: true, mint: TRIANGULAR_TOKEN_MINTS[s] };
  if (isValidPubkey(s)) return { ok: true, mint: s };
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
  if (opportunity.producer?.snapshotSlot !== undefined && opportunity.producer?.snapshotSlot !== null) {
    let snapSlot;
    try {
      snapSlot = big(opportunity.producer.snapshotSlot, "snapshotSlot", { min: 1n });
    } catch (err) {
      return fail("TRIANGULAR_SLOT_INVALID", errText(err, 120));
    }
    const fSnap = checkSlotFreshness({ dataSlot: snapSlot, currentSlot: head, maxSlotLag: lag, label: "snapshotSlot" });
    if (!fSnap.ok) return fail(fSnap.reason, fSnap.detail);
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
  const txFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cuLimit * cuPrice + 999_999n) / 1_000_000n;
  const flashFeeLamports = (v.borrowLamports * feeCheck.configuredFlashFeeBps + 9_999n) / 10_000n;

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
    for (const step of Array.isArray(qr.routePlan) ? qr.routePlan : []) {
      for (const f of [step?.swapInfo?.ammKey, step?.swapInfo?.label, step?.swapInfo?.inputMint, step?.swapInfo?.outputMint]) {
        if (isDriftOrDsol(f)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", `Drift / dSOL in leg[${legIdx}] routePlan`);
      }
    }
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

  let tipCalibration;
  let tipLamports;
  let requiredOutLamports;
  const legSetupIxs = [];
  const middleSwapIxs = [];
  const collectedAltKeys = [];
  const legDetails = [];

  if (hasLegBuilders) {
    const builders = typeof legBuilders === "function" ? [legBuilders, legBuilders, legBuilders] : legBuilders;
    const estGross = estimateTriangularGrossBeforeTip(opportunity, txFeeLamports);
    if (estGross === null) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "triangular opportunity missing profit estimate");
    tipCalibration = calibrateTip(estGross);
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
        const normSetup = normalizeInstruction(sIx, `triangular.leg[${i}].setup`);
        if (normSetup.programId !== ASSOCIATED_TOKEN_PROGRAM_ID) {
          throw new LiveExecutionRefusal("UNEXPECTED_SETUP_INSTRUCTION", `leg[${i}] setup may only create payer ATAs`);
        }
        legSetupIxs.push(normSetup);
      }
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

    const liveGrossBeforeTip = q3Raw.outAmount - v.borrowLamports - flashFeeLamports - txFeeLamports;
    tipCalibration = calibrateTip(liveGrossBeforeTip);
    tipLamports = tipCalibration.tipLamports;
    requiredOutLamports = computeRequiredOut(tipLamports);
    const q3 = flooredQuote(q3Raw, requiredOutLamports);

    // Every leg uses `useSharedAccounts: false` so `checkJupiterV6SwapInstruction` proves byte-exact amounts on all 3 legs.
    const legQuotes = [q1, q2, q3];
    const builtLegs = [
      await jup.swapInstructions({ quote: q1, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false }),
      await jup.swapInstructions({ quote: q2, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false }),
      await jup.swapInstructions({ quote: q3, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false }),
    ];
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
        const normSetup = normalizeInstruction(sIx, `triangular.jupiter.leg[${i}].setup`);
        if (normSetup.programId !== ASSOCIATED_TOKEN_PROGRAM_ID) {
          throw new LiveExecutionRefusal("UNEXPECTED_SETUP_INSTRUCTION", `leg[${i}] setup may only create payer ATAs`);
        }
        legSetupIxs.push(normSetup);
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

  const setup = dedupeInstructions([
    createAtaIdempotentIx({ payer, mint: WSOL_MINT }),
    createAtaIdempotentIx({ payer, mint: v.mintA }),
    createAtaIdempotentIx({ payer, mint: v.mintB }),
    ...legSetupIxs,
  ]);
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
    resolvedAlts = await fetchLookupTables(rpc, collectedAltKeys);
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

  // W68: Real atomic 3-hop triangular KLend flash-loan execution (strictly gated by SOL_JITO_LIVE_TRIANGULAR=1).
  if (candidate?.kind === TRIANGULAR_KIND) {
    if (cfg.liveTriangularEnabled !== true) return { ok: false, reason: "TRIANGULAR_LIVE_DISABLED" };
    const v = validateTriangularOpportunity(candidate, {
      currentSlot: cfg.currentSlot ?? candidate?.currentSlot ?? null,
      maxSlotLag: cfg.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
    });
    if (!v.ok) return { ok: false, reason: v.code, ...(v.detail ? { detail: v.detail } : {}) };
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
      async build({ payer, tipAccount, recentBlockhash }) {
        return buildTriangularFlashArbInstructions({
          opportunity: candidate,
          payer,
          tipAccount,
          recentBlockhash,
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

  const cuLimit = big(candidate?.execution?.computeUnitLimit ?? cfg.computeUnitLimit ?? DEFAULT_LIVE_COMPUTE_UNIT_LIMIT, "computeUnitLimit", { min: 1n });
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
      });
      if (!tipCalibration.ok) return { ok: false, reason: tipCalibration.reason };
      tipLamports = tipCalibration.tipLamports;
    }
  }
  if (tipLamports === null || tipLamports < 1_000n) return { ok: false, reason: "TIP_NOT_CALIBRATED" };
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

  if (ex && typeof ex === "object") {
    const provider = String(ex.flashProvider ?? candidate.flashProvider ?? "").toLowerCase();
    if (provider !== "klend" && provider !== "marginfi") return { ok: false, reason: "EXECUTION_FLASH_PROVIDER_UNVERIFIED" };
    // MarginFi's repaid asset and source account are not typed fields, so its floor cannot be computed in lamports.
    if (provider !== "klend") return { ok: false, reason: "PROFIT_FLOOR_UNCOMPUTABLE: marginfi repay asset unverified" };
    return {
      ok: true,
      source: "upstream_execution",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      ...(tipCalibration ? { tipCalibration } : {}),
      async build({ payer, tipAccount }) {
        const borrowLamports = big(ex.borrowLamports ?? candidate.borrowSolLamports, "borrowLamports", { min: 1n });
        const klend = provider === "klend" ? { ...ex.klend } : null;
        if (klend && !ALLOWED_KLEND_MARKETS.has(klend.lendingMarket)) throw new LiveExecutionRefusal("KLEND_MARKET_NOT_ALLOWLISTED");
        if (klend) klend.userLiquidity ??= getAssociatedTokenAddress({ owner: payer, mint: klend.reserveLiquidityMint ?? WSOL_MINT, tokenProgram: klend.tokenProgram ?? SPL_TOKEN_PROGRAM_ID });
        if ((klend.reserveLiquidityMint ?? WSOL_MINT) !== WSOL_MINT || klend.userLiquidity !== getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT })) {
          throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "the flash loan must borrow WSOL into the payer's WSOL account");
        }
        const feeOverrides = await resolveFeeOverrides(klend.reserve);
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

  if (candidate?.kind === "SOL_LST_CLMM_ARB") {
    if (!jupiter) return { ok: false, reason: "EXECUTION_UNRESOLVED: SWAP_PROVIDER_NOT_CONFIGURED" };
    if (!klendWsol?.ok) return { ok: false, reason: `EXECUTION_UNRESOLVED: ${klendWsol?.reason ?? "KLEND_WSOL_RESERVE_NOT_CONFIGURED"}` };
    if (!isValidPubkey(candidate.lstMint)) return { ok: false, reason: "EXECUTION_UNRESOLVED: LST_MINT_INVALID" };
    const label = JUPITER_VENUE_LABELS[candidate.dexVenue] ?? null;
    const buyOnDex = candidate.direction === "CLMM_BUY_LST_SANCTUM_UNSTAKE";
    const slippageBps = big(cfg.slippageBps ?? DEFAULT_LIVE_SLIPPAGE_BPS, "slippageBps");
    return {
      ok: true,
      source: "jupiter_lst_round_trip",
      intentKey: makeIntentKey("sol_jito_bot", candidate.kind, id),
      tipLamports,
      ...(tipCalibration ? { tipCalibration } : {}),
      async build({ payer, tipAccount }) {
        const borrowLamports = big(candidate.borrowSolLamports, "borrowSolLamports", { min: 1n });
        const feeOverrides = await resolveFeeOverrides(klendWsol.accounts.reserve);
        const required = floorOf(borrowLamports, feeOverrides);
        const leg1 = await jupiter.quote({
          inputMint: WSOL_MINT,
          outputMint: candidate.lstMint,
          amount: borrowLamports,
          slippageBps,
          ...(label ? (buyOnDex ? { dexes: label } : { excludeDexes: label }) : {}),
          maxAccounts: 24,
        });
        const leg2 = flooredQuote(await jupiter.quote({
          inputMint: candidate.lstMint,
          outputMint: WSOL_MINT,
          amount: leg1.minOutAmount,
          slippageBps,
          ...(label ? (buyOnDex ? { excludeDexes: label } : { dexes: label }) : {}),
          maxAccounts: 24,
        }), required);
        const [ix1, ix2] = [
          await jupiter.swapInstructions({ quote: leg1, userPublicKey: payer, wrapAndUnwrapSol: false }),
          // The final leg must be the byte-exact `route` entrypoint so its floored minimum-out is decodable.
          await jupiter.swapInstructions({ quote: leg2, userPublicKey: payer, wrapAndUnwrapSol: false, useSharedAccounts: false }),
        ];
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
  triangularLegBuilders = null,
  fsImpl = fs,
} = {}) {
  const problems = [];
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

    const executor = createLiveBundleExecutor({
      armed: true,
      signer,
      signerLock: lock,
      rpc,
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
      jupiter = createJupiterSwapClient({ baseUrl: env.SOL_JITO_JUPITER_API_URL, apiKey: env.SOL_JITO_JUPITER_API_KEY ?? null, fetchImpl });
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
      signer,
      lock,
      rpc,
      blockEngine,
      gas,
      cache,
      journal,
      executor,
      riskLedger,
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
          .sort((a, b) => {
            if (a.netProfitLamports !== b.netProfitLamports) {
              return b.netProfitLamports > a.netProfitLamports ? 1 : -1;
            }
            const ia = candidateId(a);
            const ib = candidateId(b);
            return ia < ib ? -1 : ia > ib ? 1 : 0;
          });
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
              recalibrateTip: jitoConfig.recalibrateTip === true,
              klendFlashFeeReader,
              liveTriangularEnabled,
              currentSlot: jitoConfig.currentSlot ?? cand?.currentSlot ?? null,
              maxSlotLag: jitoConfig.maxSlotLag ?? DEFAULT_MAX_SLOT_LAG,
              triangularLegBuilders,
            },
          });
          if (!plan.ok) {
            results.push({ id: candidateId(cand), kind: cand?.kind ?? null, status: "SKIPPED", reason: plan.reason });
            continue;
          }
          submitted += 1;
          const wsolAta = payerWsolAta;
          // The executor reads simAddresses after build(): every writable account of the plan is watched (the guard
          // refuses with GUARD_WRITABLE_UNWATCHED if one is ever missing, so this fails closed).
          const watch = [wsolAta];
          const build = async (ctx) => {
            const built = await plan.build(ctx);
            for (const k of writableAccountsOf(built.instructions)) if (k !== signer.publicKey && !watch.includes(k)) watch.push(k);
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
          const res = await executor.submit({
            intentKey: plan.intentKey,
            layout: "flash_arb",
            buildInstructions: build,
            simAddresses: watch,
            guard: flashArbNetBalanceGuard({
              payer: signer.publicKey,
              wsolAta,
              minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n,
              ...(isTriangular ? { enforcePayerSolDrop: true } : {}),
            }),
            requiredLamports: plan.tipLamports + (plan.txFeeLamports ?? BASE_SIGNATURE_FEE_LAMPORTS),
            labels: candLabels,
            meta: { bot: "sol_jito_bot", kind: cand.kind, id: candidateId(cand), source: plan.source },
          });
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
