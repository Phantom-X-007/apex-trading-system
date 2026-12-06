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
  loadSolanaKeypair,
  normalizeInstruction,
} from "./sol_live_tx_signer.mjs";
import {
  BROADCASTER_SCHEMA,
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

/** Exact flash-arb net-balance guard over the simulated post-state (see module docstring). */
export function flashArbNetBalanceGuard({ payer, wsolAta, minProfitLamports }) {
  const floor = big(minProfitLamports, "minProfitLamports", { min: 1n });
  return ({ addresses, pre, post, signed, plan }) => {
    const iPayer = addresses.indexOf(payer);
    const iWsol = addresses.indexOf(wsolAta);
    if (iPayer < 0 || iWsol < 0) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    if (!pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_PAYER_MISSING" };
    if (!Array.isArray(plan?.instructions)) return { ok: false, reason: "GUARD_PLAN_MISSING" };
    const unwatched = writableAccountsOf(plan.instructions).find((k) => !addresses.includes(k));
    if (unwatched) return { ok: false, reason: `GUARD_WRITABLE_UNWATCHED (${unwatched.slice(0, 8)})` };
    for (let i = 0; i < addresses.length; i += 1) {
      const a = payerToken(pre[i], payer);
      if (!a) continue;
      const b = payerToken(post[i], payer);
      const id = addresses[i].slice(0, 8);
      if (!b || !b.subarray(0, 32).equals(a.subarray(0, 32))) return { ok: false, reason: `PAYER_TOKEN_ACCOUNT_LOST (${id})` };
      if (b.readBigUInt64LE(64) < a.readBigUInt64LE(64)) return { ok: false, reason: `PAYER_TOKEN_DECREASE (${id})` };
      if (!b.subarray(72, 108).equals(a.subarray(72, 108)) || !b.subarray(129, 165).equals(a.subarray(129, 165))) {
        return { ok: false, reason: `PAYER_TOKEN_AUTHORITY_CHANGED (${id})` };
      }
    }
    const lamportsDelta = post[iPayer].lamports - pre[iPayer].lamports;
    const wsolDelta = tokenAmountOf(post[iWsol], { mint: WSOL_MINT, owner: payer }) - tokenAmountOf(pre[iWsol], { mint: WSOL_MINT, owner: payer });
    // The simulated payer post-state is already debited the fee (Agave `validate_fee_payer`): charge it once, not twice.
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const net = lamportsDelta + wsolDelta;
    const summary = { lamportsDelta: lamportsDelta.toString(), wsolDelta: wsolDelta.toString(), feeLamports: fee.toString(), netLamports: net.toString() };
    if (net < floor) return { ok: false, reason: `NET_BELOW_MIN_PROFIT (${net} < ${floor})`, summary };
    return { ok: true, reason: "OK", summary };
  };
}

/**
 * Minimum WSOL the final swap must return: borrow + ceil(borrow * flashFeeBps / 10,000) + tip + 5,000 + ceil(cu *
 * price / 1e6) + minProfit, exact integers. `{ ok: false, reason }` when an input is missing (nothing is guessed).
 */
export function flashArbRequiredOut({ borrowLamports, flashFeeBps, tipLamports, computeUnitLimit, microLamportsPerCu, minProfitLamports }) {
  try {
    if (flashFeeBps === undefined || flashFeeBps === null || flashFeeBps === "") throw new RangeError("SOL_JITO_KLEND_FLASH_FEE_BPS unset");
    const bps = big(flashFeeBps, "flashFeeBps");
    if (bps > 10_000n) throw new RangeError("flashFeeBps above 10000");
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
  const tipLamports = typeof candidate?.jito?.optimalTipLamports === "bigint" ? candidate.jito.optimalTipLamports : null;
  if (tipLamports === null || tipLamports < 1_000n) return { ok: false, reason: "TIP_NOT_CALIBRATED" };
  const cuLimit = big(candidate?.execution?.computeUnitLimit ?? cfg.computeUnitLimit ?? DEFAULT_LIVE_COMPUTE_UNIT_LIMIT, "computeUnitLimit", { min: 1n });
  const cuPrice = big(cfg.microLamportsPerCu ?? 0n, "microLamportsPerCu");
  const ex = candidate?.execution;
  const requiredOut = (borrowLamports) =>
    flashArbRequiredOut({ borrowLamports, flashFeeBps: cfg.flashFeeBps, tipLamports, computeUnitLimit: cuLimit, microLamportsPerCu: cuPrice, minProfitLamports: cfg.minProfitLamports });
  const floorOf = (borrowLamports) => {
    const r = requiredOut(borrowLamports);
    if (!r.ok) throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", r.reason);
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
      async build({ payer, tipAccount }) {
        const borrowLamports = big(ex.borrowLamports ?? candidate.borrowSolLamports, "borrowLamports", { min: 1n });
        const klend = provider === "klend" ? { ...ex.klend } : null;
        if (klend && !ALLOWED_KLEND_MARKETS.has(klend.lendingMarket)) throw new LiveExecutionRefusal("KLEND_MARKET_NOT_ALLOWLISTED");
        if (klend) klend.userLiquidity ??= getAssociatedTokenAddress({ owner: payer, mint: klend.reserveLiquidityMint ?? WSOL_MINT, tokenProgram: klend.tokenProgram ?? SPL_TOKEN_PROGRAM_ID });
        if ((klend.reserveLiquidityMint ?? WSOL_MINT) !== WSOL_MINT || klend.userLiquidity !== getAssociatedTokenAddress({ owner: payer, mint: WSOL_MINT })) {
          throw new LiveExecutionRefusal("PROFIT_FLOOR_UNCOMPUTABLE", "the flash loan must borrow WSOL into the payer's WSOL account");
        }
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
        assertFlashArbProfitFloor(instructions, { payer, requiredOutLamports: floorOf(borrowLamports) });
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
      async build({ payer, tipAccount }) {
        const borrowLamports = big(candidate.borrowSolLamports, "borrowSolLamports", { min: 1n });
        const leg1 = await jupiter.quote({
          inputMint: WSOL_MINT,
          outputMint: candidate.lstMint,
          amount: borrowLamports,
          slippageBps,
          ...(label ? (buyOnDex ? { dexes: label } : { excludeDexes: label }) : {}),
          maxAccounts: 24,
        });
        const required = floorOf(borrowLamports);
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
        assertFlashArbProfitFloor(instructions, { payer, requiredOutLamports: required });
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
    const pre = await runArmedNetworkPreflight({ rpc, blockEngine, gas, blockhashSource: cache, haltPaths: halts, requireMainnetGenesis });
    if (!pre.ok) throw refusal(pre.problems);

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
      onEvent,
      onFailedOnchain: (entry) => {
        breaker?.recordFailure?.({
          kind: "LIVE_TX_FAILED_ONCHAIN",
          detail: `bundle ${entry.txSignature.slice(0, 12)} failed on chain`,
          revertBurnLamports: BASE_SIGNATURE_FEE_LAMPORTS + BigInt(entry.meta?.tipLamports ?? 0),
        });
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
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      cache.stop();
      lock.release();
    };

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
      release,
      start() {
        cache.start();
        return this;
      },
      /** One live cycle: lookup-first reconcile of pending entries, then submit best executable candidates, then reconcile. */
      async runCycle({ candidates = [], jitoConfig = {} } = {}) {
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
            },
          });
          if (!plan.ok) {
            results.push({ id: candidateId(cand), status: "SKIPPED", reason: plan.reason });
            continue;
          }
          submitted += 1;
          const wsolAta = getAssociatedTokenAddress({ owner: signer.publicKey, mint: WSOL_MINT });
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
