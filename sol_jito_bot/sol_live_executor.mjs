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
import { errText, isBlockedProtocol, redactUrl } from "./sol_rpc_safety.mjs";
import {
  ASSOCIATED_TOKEN_PROGRAM_ID,
  JITO_TIP_ACCOUNTS,
  SPL_TOKEN_PROGRAM_ID,
  SYSTEM_PROGRAM_ID,
  TOKEN_PROGRAM_IDS,
  WSOL_MINT,
  assertFlashArbProfitFloor,
  base58Encode,
  composeFlashArbInstructions,
  getAssociatedTokenAddress,
  isValidPubkey,
  klendFlashFeeSfToBpsCeil,
  loadSolanaKeypair,
  normalizeInstruction,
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
export const BASE_SIGNATURE_FEE_LAMPORTS = 5_000n;
export const DEFAULT_LIVE_COMPUTE_UNIT_LIMIT = 600_000n;
export const DEFAULT_LIVE_SLIPPAGE_BPS = 30n;
export const KAMINO_MAIN_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
export const ALLOWED_KLEND_MARKETS = Object.freeze(new Set([KAMINO_MAIN_MARKET]));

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
const MAX_RESPONSE_CHARS = 2_000_000;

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
    for (const leg of Array.isArray(q?.routePlan) ? q.routePlan : []) {
      for (const v of [leg?.swapInfo?.ammKey, leg?.swapInfo?.label, leg?.swapInfo?.inputMint, leg?.swapInfo?.outputMint]) {
        if (isBlockedProtocol(v)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift in a Jupiter route leg");
      }
    }
  }

  return {
    redactedBase: redactUrl(base),
    async quote({ inputMint, outputMint, amount, slippageBps, dexes = null, excludeDexes = null, maxAccounts = null }) {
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
      if (!q || q.inputMint !== inputMint || q.outputMint !== outputMint || (q.swapMode && q.swapMode !== "ExactIn")) {
        throw new LiveExecutionRefusal("QUOTE_MISMATCH", "Jupiter quote does not echo the request");
      }
      if (!Array.isArray(q.routePlan) || q.routePlan.length === 0) throw new LiveExecutionRefusal("QUOTE_MALFORMED", "routePlan missing");
      if (q.platformFee && Number(q.platformFee.feeBps ?? 0) !== 0) throw new LiveExecutionRefusal("QUOTE_PLATFORM_FEE", "platform fee must be 0");
      assertNoDriftInQuote(q);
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
      if (!isValidPubkey(userPublicKey)) throw new RangeError("userPublicKey must be a base58 public key");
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
      if (!alts.every((a) => typeof a === "string" && isValidPubkey(a) && !isBlockedProtocol(a))) {
        throw new LiveExecutionRefusal("SWAP_INSTRUCTIONS_ALT_INVALID", "lookup table addresses must be clean public keys");
      }
      return {
        setupInstructions: (Array.isArray(r.setupInstructions) ? r.setupInstructions : []).map((ix, i) => normalizeInstruction(ix, `jupiter.setup[${i}]`)),
        swapInstruction: normalizeInstruction(r.swapInstruction, "jupiter.swapInstruction"),
        cleanupInstructions: r.cleanupInstruction ? [normalizeInstruction(r.cleanupInstruction, "jupiter.cleanup")] : [],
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
    if (!isValidPubkey(k)) throw new LiveExecutionRefusal("ALT_KEY_INVALID");
    if (isBlockedProtocol(k)) throw new LiveExecutionRefusal("BLOCKED_PROTOCOL_DRIFT", "Drift lookup table key");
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
export function flashArbNetBalanceGuard({ payer, wsolAta, minProfitLamports }) {
  const floor = big(minProfitLamports, "minProfitLamports", { min: 1n });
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

/**
 * Turns one executable candidate into `{ ok, build(ctx) -> { instructions, addressLookupTables, expectedTip } }` or
 * `{ ok: false, reason }`. Sources, in order: an upstream `candidate.execution` block, then the Jupiter LST route.
 */
export function resolveSolExecution(candidate, { rpc, jupiter = null, klendWsol = null, cfg = {} } = {}) {
  const id = candidateId(candidate);
  if (!id) return { ok: false, reason: "CANDIDATE_ID_MISSING" };
  for (const v of [candidate?.protocol, candidate?.dexVenue, candidate?.swapVenue, candidate?.flashProvider, candidate?.programId]) {
    if (isBlockedProtocol(v)) return { ok: false, reason: "BLOCKED_PROTOCOL_DRIFT" };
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
  fsImpl = fs,
} = {}) {
  const problems = [];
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
      async runCycle({ candidates = [], jitoConfig = {} } = {}) {
        scheduleUnsettledJournalEntries();
        if (journal.pending().length) await executor.reconcile();
        const results = [];
        const ranked = [...candidates]
          .filter((c) => c?.executable === true)
          .sort((a, b) => (b.netProfitLamports > a.netProfitLamports ? 1 : b.netProfitLamports < a.netProfitLamports ? -1 : 0));
        let submitted = 0;
        for (const cand of ranked) {
          if (submitted >= maxPerCycle) break;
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
            },
          });
          if (!plan.ok) {
            results.push({ id: candidateId(cand), status: "SKIPPED", reason: plan.reason });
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
          const res = await executor.submit({
            intentKey: plan.intentKey,
            layout: "flash_arb",
            buildInstructions: build,
            simAddresses: watch,
            guard: flashArbNetBalanceGuard({ payer: signer.publicKey, wsolAta, minProfitLamports: jitoConfig.minProfitLamports ?? 50_000n }),
            requiredLamports: plan.tipLamports + BASE_SIGNATURE_FEE_LAMPORTS,
            labels: [cand.protocol, cand.dexVenue, cand.swapVenue, cand.flashProvider].filter(Boolean),
            meta: { bot: "sol_jito_bot", kind: cand.kind, id: candidateId(cand), source: plan.source },
          });
          results.push({ id: candidateId(cand), status: res.ok ? res.status : "REFUSED", stage: res.stage, reason: res.reason, txSignature: res.txSignature ?? null });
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
