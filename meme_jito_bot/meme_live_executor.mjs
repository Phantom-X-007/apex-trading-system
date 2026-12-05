/**
 * APEX Wave 58 PR-B9 (Lane B) — Armed live execution for `meme_jito_bot` (MEME_JITO_LIVE_ARMED=1, disarmed by default).
 *
 * The shadow book decides exactly as before: M1 / M2 / M3 / M4 / M7 / M8 / M9 signals, the M2 factory-speed gate,
 * H1/H2 shields, H14 backruns, breakers and HALT semantics are untouched. Armed, every journaled `entry_intent`
 * (any strategy, M2 included) becomes ONE live buy and every exit trigger becomes a live sell, each as a single-signer
 * atomic v0 transaction `[CU limit, CU price, ...swap setup, swap, ...cleanup, Jito tip]` sent as a one-transaction Jito
 * bundle through the shared pipeline in `../sol_jito_bot/jito_bundle_broadcaster.mjs` (simulateTransaction with
 * sigVerify, net-balance guard, durable pre-send journal, lookup-first reconciliation). A bundle that does not land
 * costs 0 lamports (the tip is inside the transaction) and the swap's own minimum-out makes the fill all-or-nothing.
 *
 * Tips stay competitive: `calibrateTip(liveTipFloor)` (landed P50 x 1.15, the shadow formula) capped by
 * MEME_JITO_MAX_TIP_LAMPORTS, for buys and sells alike. With no live floor known, a BUY runs the same formula on
 * STATIC_TIP_FLOOR_P50_LAMPORTS (W62 C8, never the cap). A reduce-only EXIT with no USABLE live floor (none, or older than
 * EXIT_TIP_FLOOR_MAX_AGE_MS) tips by its own proceeds, set from the sell quote inside buildInstructions:
 * min(cap, max(static tip, quote.outAmount x EXIT_TIP_PROCEEDS_BPS / 10,000)), dropping to the static tip whenever that
 * would push the guard's floor (minOut - tip - fee) below zero. The wallet check still reserves cap + fee; an exit the
 * wallet cannot afford at that reserve is re-sent once at the static tip, so the tip choice never blocks a reduction.
 * The floor is refreshed (single flight, never awaited) at the start of every tick; a failed fetch never ages it back in.
 *
 * Buy-side mint checks (W62 C4 + freeze authority): the base mint must be initialized and its freeze_authority None for
 * SPL Token and Token-2022 alike, and a Token-2022 mint's extension TLV list is parsed so a mint that can claw back,
 * block, freeze, hook or tax the position is refused before any buy (see memeMintBuyPolicy). Malformed or uninitialized
 * mint data refuses the buy. Exits never run these checks.
 *
 * Positions (`<stateDir>/live_positions.json`, written temp -> fsync -> rename):
 *   PENDING_ENTRY --entry LANDED--> OPEN (held units read from the token account) --exit LANDED, balance 0--> CLOSED
 *   PENDING_ENTRY --entry EXPIRED / FAILED / REJECTED--> ENTRY_ABANDONED      (meme entries are never retried)
 *   OPEN --exit trigger--> PENDING_EXIT --exit EXPIRED--> OPEN (exit re-submitted with the next sequence number)
 * Exit triggers: the shadow book's `exit_fill` actions (half on take-profit, all otherwise), its `pendingExit`, and a
 * per-strategy maximum holding time so a live position never outlives its strategy when the feed goes quiet.
 *
 * Halts: GLOBAL_HALT / HALT block every entry; exits are reduce-only and keep running (risk reductions are never
 * blocked). Only Solana markets are executed live; Base / BSC signals stay shadow-only (`LIVE_CHAIN_UNSUPPORTED`).
 */

import path from "node:path";
import fs from "node:fs";

import {
  SPL_TOKEN_2022_PROGRAM_ID,
  SPL_TOKEN_PROGRAM_ID,
  SolanaKeypairError,
  WSOL_MINT,
  composeSwapInstructions,
  getAssociatedTokenAddress,
  isValidPubkey,
  loadSolanaKeypair,
} from "../sol_jito_bot/sol_live_tx_signer.mjs";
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
  decodeAccountSnapshot,
  defaultHaltPaths,
  deriveScannerEnv,
  makeIntentKey,
  parseHttpsEndpoints,
  readAccountSnapshots,
  resolveBlockEngineUrls,
  runArmedNetworkPreflight,
  tokenAmountOf,
  writeDurableJson,
} from "../sol_jito_bot/jito_bundle_broadcaster.mjs";
import { createJupiterSwapClient, fetchLookupTables } from "../sol_jito_bot/sol_live_executor.mjs";
import { createBlockhashLeaderCache } from "../sol_jito_bot/blockhash_leader_cache.mjs";
import { isBlockedProtocol } from "../sol_jito_bot/sol_rpc_safety.mjs";
import { calibrateTip, fetchTipFloor, scrubSecrets } from "./meme_rpc_jito.mjs";

export const MEME_LIVE_SCHEMA = "apex.meme_jito_bot.live_runtime.v1";
export const MEME_ARMED_KEY = "MEME_JITO_LIVE_ARMED";
export const BASE_SIGNATURE_FEE_LAMPORTS = 5_000n;
/** Upper bound on new token-account rent a buy may create (SPL 165 bytes ~0.00204 SOL; Token-2022 extensions more). */
export const ENTRY_RENT_ALLOWANCE_LAMPORTS = 3_000_000n;
/** Hard ceiling on one live entry (two stakes of 0.5 SOL on M1 + M3 confluence). */
export const MAX_LIVE_ENTRY_LAMPORTS = 1_000_000_000n;
export const DEFAULT_ENTRY_SLIPPAGE_BPS = 1_000n;
export const DEFAULT_EXIT_SLIPPAGE_BPS = 2_000n;
export const DEFAULT_COMPUTE_UNIT_LIMIT = 400_000n;
export const DEFAULT_MICRO_LAMPORTS_PER_CU = 50_000n;
/**
 * W62 C8: the documented static Jito landed-tip P50 used when no live tip floor is known (10,000 lamports = 0.00001 SOL,
 * the same P50 default as sol_jito_bot/jito_tip_engine.mjs). The tip is then calibrateTip(P50) = 11,500 lamports, never the
 * 0.02 SOL cap.
 */
export const STATIC_TIP_FLOOR_P50_LAMPORTS = 10_000n;
/**
 * Default MEME_JITO_MAX_TIP_LAMPORTS (0.02 SOL): the ceiling on any one Jito tip, and the lamports an EXIT without a usable
 * live floor reserves in the wallet check (its actual tip is proceeds-based, see EXIT_TIP_PROCEEDS_BPS).
 */
export const DEFAULT_MAX_TIP_LAMPORTS = 20_000_000n;
/**
 * W62 review P1: with no usable live floor an EXIT tips 5% of its quoted proceeds (500 bps of quote.outAmount), at least
 * the static tip and at most the cap. A flat cap tip cost 10% of a default 0.2 SOL stake per exit (and more than a dust
 * exit returned); 5% still outbids the landed P50 for any exit worth more than ~0.00023 SOL.
 */
export const EXIT_TIP_PROCEEDS_BPS = 500n;
/**
 * W62 review P2: a live tip floor older than this (60 s) is treated as missing for EXITS (proceeds-based tip instead), so
 * an exit never tips a floor from a quieter market minutes ago. Only a SUCCESSFUL fetch sets the floor's age.
 */
export const EXIT_TIP_FLOOR_MAX_AGE_MS = 60_000;
/** Minimum spacing of live tip-floor fetch attempts (successful or not). */
export const TIP_FLOOR_REFRESH_MS = 10_000;
/** W62 C4: default cap on a Token-2022 TransferFeeConfig (0 = any non-zero transfer fee is refused). */
export const DEFAULT_MAX_TRANSFER_FEE_BPS = 0n;
/** Longest a live position may be held per strategy (mirrors the exit ladder: M2 leaves within slots, M4 30 min). */
export const LIVE_MAX_HOLD_MS = Object.freeze({ M1: 600_000, M2: 2_000, M3: 600_000, M4: 1_800_000, M7: 600_000, M8: 600_000, M9: 600_000 });

const LEDGER_SCHEMA = "apex.meme_jito_bot.live_positions.v1";
const OPEN_STATES = new Set(["PENDING_ENTRY", "OPEN", "PENDING_EXIT"]);

function big(value, label, { min = 0n, max = null } = {}) {
  let out;
  if (typeof value === "bigint") out = value;
  else if (typeof value === "number" && Number.isSafeInteger(value)) out = BigInt(value);
  else if (typeof value === "string" && /^\d{1,30}$/.test(value.trim())) out = BigInt(value.trim());
  else throw new RangeError(`${label} must be an exact integer`);
  if (out < min || (max !== null && out > max)) throw new RangeError(`${label} out of range`);
  return out;
}

const minBig = (a, b) => (a < b ? a : b);

// -----------------------------------------------------------------------------
// Operator key (W62 B2): the meme sniper signs only with its OWN hot wallet, never sol_jito_bot's APEX_SOL_* key
// -----------------------------------------------------------------------------

export const MEME_KEY_ENV = "MEME_JITO_PRIVATE_KEY";
export const MEME_KEY_FILE_ENV = "MEME_JITO_PRIVATE_KEY_FILE";
/** sol_jito_bot's key variables: never a meme_jito_bot key source (the sniper calls a third-party swap API and trades Token-2022 mints). */
export const SOL_JITO_KEY_VARS = Object.freeze(["APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE"]);

/**
 * Loads meme_jito_bot's own signer from exactly one of MEME_JITO_PRIVATE_KEY / MEME_JITO_PRIVATE_KEY_FILE (same formats and
 * key-file rule as sol_jito_bot's loader). With neither set, a set APEX_SOL_* variable is refused as SHARED_KEY_REFUSED.
 */
export function loadMemeKeypair({ env = process.env, ...opts } = {}) {
  const own = [MEME_KEY_ENV, MEME_KEY_FILE_ENV].some((n) => typeof env?.[n] === "string" && env[n].trim() !== "");
  const shared = SOL_JITO_KEY_VARS.find((n) => typeof env?.[n] === "string" && env[n].trim() !== "");
  if (!own && shared) {
    throw new SolanaKeypairError("SHARED_KEY_REFUSED", `${shared} is sol_jito_bot's key; meme_jito_bot needs its own ${MEME_KEY_FILE_ENV}`);
  }
  return loadSolanaKeypair({ ...opts, env, keyEnv: MEME_KEY_ENV, keyFileEnv: MEME_KEY_FILE_ENV });
}

// -----------------------------------------------------------------------------
// Live position ledger
// -----------------------------------------------------------------------------

export function createLivePositionLedger({ file, nowFn = () => Date.now() }) {
  let doc = { schema: LEDGER_SCHEMA, positions: {} };
  if (fs.existsSync(file)) {
    try {
      doc = JSON.parse(fs.readFileSync(file, "utf8"));
    } catch {
      throw new LiveExecutionRefusal("LIVE_LEDGER_CORRUPT", path.basename(file));
    }
    if (!doc || doc.schema !== LEDGER_SCHEMA || typeof doc.positions !== "object" || Array.isArray(doc.positions)) {
      throw new LiveExecutionRefusal("LIVE_LEDGER_CORRUPT", path.basename(file));
    }
  }
  const save = () => writeDurableJson(file, doc);
  return {
    file,
    get: (id) => doc.positions[id] ?? null,
    list: () => Object.values(doc.positions),
    open: () => Object.values(doc.positions).filter((p) => OPEN_STATES.has(p.status)),
    put(position) {
      doc.positions[position.positionId] = { ...position, updatedAtMs: nowFn() };
      save();
      return doc.positions[position.positionId];
    },
    patch(id, fields) {
      const prev = doc.positions[id];
      if (!prev) return null;
      doc.positions[id] = { ...prev, ...fields, updatedAtMs: nowFn() };
      save();
      return doc.positions[id];
    },
  };
}

// -----------------------------------------------------------------------------
// Guards over the simulated post-state
// -----------------------------------------------------------------------------

/** Buy: lamports spent <= budget + tip + fee + rent allowance, and token units received >= the quote's minimum out. */
export function memeEntryGuard({ payer, tokenAta, mint, budgetLamports, tipLamports }) {
  return ({ addresses, pre, post, signed, plan }) => {
    const iPayer = addresses.indexOf(payer);
    const iAta = addresses.indexOf(tokenAta);
    if (iPayer < 0 || iAta < 0 || !pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const spent = pre[iPayer].lamports - post[iPayer].lamports;
    const received = tokenAmountOf(post[iAta], { mint, owner: payer }) - tokenAmountOf(pre[iAta], { mint, owner: payer });
    const maxSpend = budgetLamports + tipLamports + fee + ENTRY_RENT_ALLOWANCE_LAMPORTS;
    const minOut = plan.meta.minOutAmount;
    const summary = { spentLamports: spent.toString(), receivedUnits: received.toString(), minOutUnits: minOut.toString(), maxSpendLamports: maxSpend.toString() };
    if (spent > maxSpend) return { ok: false, reason: "ENTRY_SPEND_ABOVE_BUDGET", summary };
    if (received < minOut) return { ok: false, reason: "ENTRY_RECEIVED_BELOW_MIN_OUT", summary };
    return { ok: true, reason: "OK", summary };
  };
}

/**
 * Sell: token units sold <= the planned amount, and net lamports received >= minimum out - tip - fee. The tip is the one
 * the plan built into the transaction (`plan.expectedTip.lamports`, which the signer checks against the tip instruction),
 * so a proceeds-based exit tip chosen from the quote is guarded exactly.
 */
export function memeExitGuard({ payer, tokenAta, mint }) {
  return ({ addresses, pre, post, signed, plan }) => {
    const iPayer = addresses.indexOf(payer);
    const iAta = addresses.indexOf(tokenAta);
    if (iPayer < 0 || iAta < 0 || !pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    const tipLamports = plan?.expectedTip?.lamports;
    if (typeof tipLamports !== "bigint" || tipLamports < 0n) return { ok: false, reason: "GUARD_TIP_MISSING" };
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const sold = tokenAmountOf(pre[iAta], { mint, owner: payer }) - tokenAmountOf(post[iAta], { mint, owner: payer });
    const net = post[iPayer].lamports - pre[iPayer].lamports;
    const floor = plan.meta.minOutAmount - tipLamports - fee;
    const summary = { soldUnits: sold.toString(), netLamports: net.toString(), floorLamports: floor.toString() };
    if (sold > plan.meta.amountUnits) return { ok: false, reason: "EXIT_SOLD_ABOVE_PLAN", summary };
    if (net < floor) return { ok: false, reason: "EXIT_PROCEEDS_BELOW_MIN_OUT", summary };
    return { ok: true, reason: "OK", summary };
  };
}

// -----------------------------------------------------------------------------
// Armed runtime
// -----------------------------------------------------------------------------

function memeRpcUrls(env) {
  return parseHttpsEndpoints(env.MEME_JITO_RPC_URLS ?? "", "Solana RPC");
}

function memeBlockEngineUrls(env) {
  return resolveBlockEngineUrls({ urls: env.MEME_JITO_BLOCK_ENGINE_URLS ?? "", regions: env.MEME_JITO_BLOCK_ENGINE_REGIONS ?? "" });
}

// -----------------------------------------------------------------------------
// Token-2022 mint extension policy (W62 C4)
// -----------------------------------------------------------------------------

const MINT_BASE_LEN = 82;
/** Base mint: is_initialized is a bool at byte 45 (1 = initialized). */
const MINT_IS_INITIALIZED_OFFSET = 45;
/** Base mint: freeze_authority is a COption<Pubkey> at bytes 46..82 (u32 LE tag: 0 = None, 1 = Some, then 32 key bytes). */
const MINT_FREEZE_AUTHORITY_OFFSET = 46;
const ACCOUNT_TYPE_OFFSET = 165; // Token-2022 pads a mint with extensions to the 165-byte Account length, then 1 type byte
const ACCOUNT_TYPE_MINT = 1;
/** spl-token-2022 ExtensionType ids that a MINT may carry, by name. */
export const TOKEN_2022_EXTENSION = Object.freeze({
  TransferFeeConfig: 1, MintCloseAuthority: 3, ConfidentialTransferMint: 4, DefaultAccountState: 6, NonTransferable: 9,
  InterestBearingConfig: 10, PermanentDelegate: 12, TransferHook: 14, ConfidentialTransferFeeConfig: 16, MetadataPointer: 18,
  TokenMetadata: 19, GroupPointer: 20, TokenGroup: 21, GroupMemberPointer: 22, TokenGroupMember: 23, ConfidentialMintBurn: 24,
  ScaledUiAmount: 25, Pausable: 26,
});
const EXTENSION_NAME = new Map(Object.entries(TOKEN_2022_EXTENSION).map(([k, v]) => [v, k]));
/** Metadata / grouping only, or a close authority that cannot act while supply > 0: tradable as-is. */
const HARMLESS_EXTENSIONS = new Set([3, 18, 19, 20, 21, 22, 23]);

/**
 * Pure: whether a mint account's data may be bought. SPL Token and plain Token-2022 (82 bytes) pass. With extensions the
 * TLV list after byte 166 is parsed (type u16 LE, length u16 LE, value) and the mint is refused for PermanentDelegate,
 * TransferHook, NonTransferable, Pausable, ConfidentialMintBurn, InterestBearingConfig / ScaledUiAmount (the UI amount the
 * quote shows is not what is held), ConfidentialTransferFeeConfig, DefaultAccountState != Initialized (Frozen),
 * ConfidentialTransferMint without auto-approve, and a TransferFeeConfig whose older or newer fee exceeds
 * `maxTransferFeeBps`. Metadata / group pointers and MintCloseAuthority stay tradable. Unknown, duplicate or malformed
 * entries fail closed; the reason names the extension (or its numeric type id).
 */
export function token2022MintPolicy(data, { maxTransferFeeBps = DEFAULT_MAX_TRANSFER_FEE_BPS } = {}) {
  const buf = mintBytes(data);
  const refuse = (reason) => ({ ok: false, reason, extensions: [] });
  if (buf === null) return refuse("MINT_DATA_MALFORMED");
  if (buf.length < MINT_BASE_LEN) return refuse("MINT_DATA_MALFORMED");
  if (buf.length === MINT_BASE_LEN) return { ok: true, reason: "OK", extensions: [] };
  if (buf.length < ACCOUNT_TYPE_OFFSET + 1 || buf[ACCOUNT_TYPE_OFFSET] !== ACCOUNT_TYPE_MINT) return refuse("MINT_DATA_MALFORMED");
  if (buf.subarray(MINT_BASE_LEN, ACCOUNT_TYPE_OFFSET).some((b) => b !== 0)) return refuse("MINT_DATA_MALFORMED");
  const seen = [];
  for (let off = ACCOUNT_TYPE_OFFSET + 1; buf.length - off >= 2;) {
    // As spl-token-2022 get_extension_types: fewer than 2 trailing bytes cannot hold a type and are ignored; a non-zero
    // type without room for its 2-byte length is InvalidAccountData on chain, so it is refused here too.
    const type = buf.readUInt16LE(off);
    if (type === 0) break; // Uninitialized: the rest is zero padding
    if (buf.length - off < 4) return refuse("MINT_EXTENSION_MALFORMED");
    const len = buf.readUInt16LE(off + 2);
    const v = buf.subarray(off + 4, off + 4 + len);
    if (v.length !== len || seen.includes(type)) return refuse("MINT_EXTENSION_MALFORMED");
    seen.push(type);
    off += 4 + len;
    const name = EXTENSION_NAME.get(type);
    if (!name) return refuse(`MINT_EXTENSION_UNKNOWN:${type}`);
    if (HARMLESS_EXTENSIONS.has(type)) continue;
    if (type === TOKEN_2022_EXTENSION.TransferFeeConfig) {
      if (len !== 108) return refuse("MINT_EXTENSION_MALFORMED");
      // older (epoch u64, maximum_fee u64, bps u16) at 72, newer at 90: the higher one bounds what this position can pay
      const bps = BigInt(Math.max(v.readUInt16LE(72 + 16), v.readUInt16LE(90 + 16)));
      if (bps > BigInt(maxTransferFeeBps)) return refuse(`MINT_TRANSFER_FEE_ABOVE_CAP:${bps}`);
      continue;
    }
    if (type === TOKEN_2022_EXTENSION.DefaultAccountState) {
      if (len !== 1) return refuse("MINT_EXTENSION_MALFORMED");
      if (v[0] !== 1) return refuse(v[0] === 2 ? "MINT_DEFAULT_ACCOUNT_STATE_FROZEN" : "MINT_DEFAULT_ACCOUNT_STATE_INVALID");
      continue;
    }
    if (type === TOKEN_2022_EXTENSION.ConfidentialTransferMint) {
      if (len !== 65) return refuse("MINT_EXTENSION_MALFORMED");
      if (v[32] !== 1) return refuse("MINT_CONFIDENTIAL_TRANSFER_APPROVAL_REQUIRED");
      continue;
    }
    return refuse(`MINT_EXTENSION_REFUSED:${name}`);
  }
  return { ok: true, reason: "OK", extensions: seen.map((t) => EXTENSION_NAME.get(t)) };
}

/** Bytes of `data` (Buffer / Uint8Array / byte array), or null for anything else; never throws. */
function mintBytes(data) {
  try {
    if (Buffer.isBuffer(data)) return data;
    if (data instanceof Uint8Array || (Array.isArray(data) && data.every((b) => Number.isInteger(b) && b >= 0 && b <= 255))) return Buffer.from(data);
  } catch {
    // fall through: unreadable input is malformed
  }
  return null;
}

/**
 * Pure: the base mint's freeze authority (identical layout under SPL Token and Token-2022). A live freeze authority lets
 * the issuer freeze our token account after the buy, so the position could never be sold: tag 0 (None) passes, tag 1
 * refuses as MINT_FREEZE_AUTHORITY_SET, any other tag (invalid on chain) as MINT_FREEZE_AUTHORITY_INVALID, and data
 * shorter than the 82-byte base mint as MINT_DATA_MALFORMED. Never throws.
 */
export function mintFreezeAuthorityPolicy(data) {
  const buf = mintBytes(data);
  if (buf === null || buf.length < MINT_BASE_LEN) return { ok: false, reason: "MINT_DATA_MALFORMED" };
  const tag = buf.readUInt32LE(MINT_FREEZE_AUTHORITY_OFFSET);
  if (tag === 0) return { ok: true, reason: "OK" };
  return { ok: false, reason: tag === 1 ? "MINT_FREEZE_AUTHORITY_SET" : "MINT_FREEZE_AUTHORITY_INVALID" };
}

/**
 * Pure buy-side mint policy for `tokenProgram`: SPL Token mints are exactly 82 bytes; both programs need is_initialized
 * (byte 45) === 1 and freeze_authority None; Token-2022 additionally passes token2022MintPolicy. Anything else (unknown
 * program, malformed or uninitialized data) is refused. Never throws. Sells never call it.
 */
export function memeMintBuyPolicy(data, { tokenProgram, maxTransferFeeBps = DEFAULT_MAX_TRANSFER_FEE_BPS } = {}) {
  if (tokenProgram !== SPL_TOKEN_PROGRAM_ID && tokenProgram !== SPL_TOKEN_2022_PROGRAM_ID) return { ok: false, reason: "MINT_TOKEN_PROGRAM_UNKNOWN" };
  const buf = mintBytes(data);
  if (buf === null || (tokenProgram === SPL_TOKEN_PROGRAM_ID && buf.length !== MINT_BASE_LEN)) return { ok: false, reason: "MINT_DATA_MALFORMED" };
  if (buf.length < MINT_BASE_LEN || buf[MINT_IS_INITIALIZED_OFFSET] !== 1) return { ok: false, reason: "MINT_DATA_MALFORMED" };
  const freeze = mintFreezeAuthorityPolicy(buf);
  if (!freeze.ok) return freeze;
  if (tokenProgram === SPL_TOKEN_PROGRAM_ID) return { ok: true, reason: "OK" };
  let policy;
  try {
    policy = token2022MintPolicy(buf, { maxTransferFeeBps });
  } catch {
    return { ok: false, reason: "MINT_DATA_MALFORMED" };
  }
  return { ok: policy.ok, reason: policy.reason };
}

/**
 * Token program owning `mint` (SPL Token or Token-2022), read from chain at confirmed commitment. The mint's data must pass
 * memeMintBuyPolicy (freeze authority for both programs, Token-2022 extensions); anything else fails closed with a
 * LiveExecutionRefusal. Buy path only.
 */
async function mintTokenProgram(rpc, mint, { maxTransferFeeBps = DEFAULT_MAX_TRANSFER_FEE_BPS } = {}) {
  const res = await rpc.getMultipleAccounts([mint], { encoding: "base64", commitment: "confirmed" });
  const info = res?.value?.[0];
  const owner = info?.owner;
  if (owner !== SPL_TOKEN_PROGRAM_ID && owner !== SPL_TOKEN_2022_PROGRAM_ID) throw new LiveExecutionRefusal("MINT_TOKEN_PROGRAM_UNKNOWN");
  let snap;
  try {
    snap = decodeAccountSnapshot(info, "mint");
  } catch {
    throw new LiveExecutionRefusal("MINT_DATA_MALFORMED");
  }
  const policy = memeMintBuyPolicy(snap?.data, { tokenProgram: owner, maxTransferFeeBps });
  if (!policy.ok) throw new LiveExecutionRefusal(policy.reason);
  return owner;
}

/**
 * Builds the armed meme runtime or throws `LiveExecutionRefusal("ARMED_PREFLIGHT_REFUSED")` with `.problems`.
 * `swapProvider` (Jupiter v6 by default, from MEME_JITO_SWAP_API_URL) must implement `quote` + `swapInstructions`.
 */
export async function createMemeLiveRuntime({
  env,
  stateDir,
  limits,
  fetchImpl = globalThis.fetch,
  nowFn = () => Date.now(),
  signerLockDir,
  haltPaths = null,
  keyLoader = loadMemeKeypair,
  swapProvider = null,
  onEvent = null,
  requireMainnetGenesis = true,
} = {}) {
  const problems = [];
  let rpcUrls = [];
  let beUrls = [];
  try {
    rpcUrls = memeRpcUrls(env);
    if (!rpcUrls.length) problems.push("MEME_JITO_RPC_URLS_REQUIRED: https Solana RPC URLs are required when armed");
  } catch (err) {
    problems.push(`MEME_JITO_RPC_URLS_INVALID (${scrubSecrets(err?.message ?? "invalid")})`);
  }
  try {
    beUrls = memeBlockEngineUrls(env);
    if (!beUrls.length) problems.push("MEME_JITO_BLOCK_ENGINE_REQUIRED: set MEME_JITO_BLOCK_ENGINE_REGIONS or MEME_JITO_BLOCK_ENGINE_URLS (https)");
  } catch (err) {
    problems.push(`MEME_JITO_BLOCK_ENGINE_INVALID (${scrubSecrets(err?.message ?? "invalid")})`);
  }
  if (!swapProvider && !env.MEME_JITO_SWAP_API_URL) problems.push("MEME_JITO_SWAP_API_URL_REQUIRED: a https Jupiter v6 swap API is required when armed");
  const refusal = (list) => Object.assign(new LiveExecutionRefusal("ARMED_PREFLIGHT_REFUSED", list.join("; ")), { problems: list });
  if (problems.length) throw refusal(problems);

  let provider = swapProvider;
  try {
    provider ??= createJupiterSwapClient({ baseUrl: env.MEME_JITO_SWAP_API_URL, apiKey: env.MEME_JITO_SWAP_API_KEY ?? null, fetchImpl });
  } catch (err) {
    throw refusal([`MEME_JITO_SWAP_API_URL_INVALID (${scrubSecrets(err?.message ?? "invalid")})`]);
  }
  let signer;
  try {
    signer = keyLoader({ env });
  } catch (err) {
    const code = err?.code ?? "KEYPAIR_INVALID";
    throw refusal([code === "KEY_MISSING" || code === "SHARED_KEY_REFUSED" ? `KEYPAIR_REFUSED (${code}): set ${MEME_KEY_FILE_ENV}` : `KEYPAIR_REFUSED (${code})`]);
  }
  const lock = acquireSolSignerLock({ pubkey: signer.publicKey, ...(signerLockDir ? { dir: signerLockDir } : {}), nowFn });
  if (!lock.ok) throw refusal([lock.reason]);
  try {
    const scannerEnv = deriveScannerEnv(env);
    const rpc = createLiveSolanaRpcClient({ rpcUrls, fetchImpl, nowFn });
    const blockEngine = createJitoBlockEngineClient({ urls: beUrls, fetchImpl, authUuid: env.MEME_JITO_AUTH_UUID ?? null, nowFn, ourSigner: signer.publicKey });
    const floor = env.MEME_JITO_MIN_SOL_BALANCE_LAMPORTS ? big(env.MEME_JITO_MIN_SOL_BALANCE_LAMPORTS, "MEME_JITO_MIN_SOL_BALANCE_LAMPORTS", { min: 1n }) : DEFAULT_SOL_GAS_FLOOR_LAMPORTS;
    const gas = createSolGasTelemetry({ rpc, pubkey: signer.publicKey, floorLamports: floor, nowFn });
    const cache = createBlockhashLeaderCache({ rpc, env: scannerEnv, commitment: "confirmed", nowFn });
    const halts = haltPaths ?? defaultHaltPaths({ stateDir });
    const journal = createPreSendJournal({ dir: path.join(stateDir, "live_journal"), nowFn });
    const ledger = createLivePositionLedger({ file: path.join(stateDir, "live_positions.json"), nowFn });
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
      maxPendingBundles: Math.max(1, Number(limits?.maxConcurrent ?? 3)),
      onEvent,
    });

    const cfg = {
      entrySlippageBps: big(env.MEME_JITO_ENTRY_SLIPPAGE_BPS ?? DEFAULT_ENTRY_SLIPPAGE_BPS, "MEME_JITO_ENTRY_SLIPPAGE_BPS", { max: 5_000n }),
      exitSlippageBps: big(env.MEME_JITO_EXIT_SLIPPAGE_BPS ?? DEFAULT_EXIT_SLIPPAGE_BPS, "MEME_JITO_EXIT_SLIPPAGE_BPS", { max: 5_000n }),
      computeUnitLimit: big(env.MEME_JITO_COMPUTE_UNIT_LIMIT ?? DEFAULT_COMPUTE_UNIT_LIMIT, "MEME_JITO_COMPUTE_UNIT_LIMIT", { min: 1n, max: 1_400_000n }),
      microLamportsPerCu: big(env.MEME_JITO_MICRO_LAMPORTS_PER_CU ?? DEFAULT_MICRO_LAMPORTS_PER_CU, "MEME_JITO_MICRO_LAMPORTS_PER_CU"),
      maxTipLamports: big(limits?.maxTipLamports ?? env.MEME_JITO_MAX_TIP_LAMPORTS ?? DEFAULT_MAX_TIP_LAMPORTS, "MEME_JITO_MAX_TIP_LAMPORTS", { min: 1_000n }),
      maxTransferFeeBps: big(env.MEME_JITO_MAX_TRANSFER_FEE_BPS ?? DEFAULT_MAX_TRANSFER_FEE_BPS, "MEME_JITO_MAX_TRANSFER_FEE_BPS", { max: 10_000n }),
      maxConcurrent: Math.max(1, Number(limits?.maxConcurrent ?? 3)),
      reconcileMs: Math.max(250, Number.parseInt(env.MEME_JITO_LIVE_RECONCILE_MS ?? "1000", 10) || 1000),
      maxHoldCapMs: Math.max(1_000, Number.parseInt(env.MEME_JITO_LIVE_MAX_HOLD_MS ?? "1800000", 10) || 1_800_000),
    };
    const state = {
      tipFloorLamports: null,
      /** When the current floor was fetched SUCCESSFULLY (its age); a failed fetch never touches it. */
      tipFloorFetchedAtMs: null,
      /** When the last fetch was STARTED (success or failure): rate-limits attempts to one per TIP_FLOOR_REFRESH_MS. */
      tipFloorAttemptAtMs: null,
      tipFloorInFlight: null,
      lastReconcileMs: 0,
      lastTick: null,
      queue: [],
      working: null,
      drainScheduled: false,
      tickInFlight: null,
      released: false,
    };
    const stats = { entriesSubmitted: 0, exitsSubmitted: 0, entriesSkipped: 0, skipped: {} };
    const skip = (reason) => {
      stats.entriesSkipped += 1;
      stats.skipped[reason] = (stats.skipped[reason] ?? 0) + 1;
      return { ok: false, reason };
    };

    /**
     * Single-flight live floor refresh, at most one attempt per TIP_FLOOR_REFRESH_MS. Never throws. Only a successful
     * fetch moves tipFloorFetchedAtMs, so a failing endpoint lets the last floor age out instead of looking fresh.
     */
    function refreshTipFloor() {
      if (state.tipFloorInFlight) return state.tipFloorInFlight;
      if (state.tipFloorAttemptAtMs !== null && nowFn() - state.tipFloorAttemptAtMs < TIP_FLOOR_REFRESH_MS) return Promise.resolve();
      state.tipFloorAttemptAtMs = nowFn();
      const p = (async () => {
        try {
          const floor = await fetchTipFloor({ env: scannerEnv, fetcher: fetchImpl });
          state.tipFloorLamports = floor;
          state.tipFloorFetchedAtMs = nowFn();
        } catch {
          // keep the last floor and its original age; retry after the window
        } finally {
          state.tipFloorInFlight = null;
        }
      })();
      state.tipFloorInFlight = p;
      return p;
    }
    const calibrated = (floor) => {
      const tip = minBig(cfg.maxTipLamports, calibrateTip(floor, { maxTipLamports: cfg.maxTipLamports }).tipLamports);
      return tip < 1_000n ? 1_000n : tip;
    };
    /** BUY tip: the live floor, else (W62 C8) the documented static P50, never the cap. */
    const currentTip = () => calibrated(state.tipFloorLamports ?? STATIC_TIP_FLOOR_P50_LAMPORTS);
    /** The static tip (calibrateTip of the documented P50): the least any bundle tips. */
    const staticTip = () => calibrated(STATIC_TIP_FLOOR_P50_LAMPORTS);
    const tipFloorAgeMs = (now = nowFn()) => (state.tipFloorFetchedAtMs === null ? null : now - state.tipFloorFetchedAtMs);
    /** A live floor an EXIT may tip: known and fetched successfully within EXIT_TIP_FLOOR_MAX_AGE_MS. */
    const usableExitFloor = (now = nowFn()) => {
      const age = tipFloorAgeMs(now);
      return state.tipFloorLamports !== null && age !== null && age <= EXIT_TIP_FLOOR_MAX_AGE_MS ? state.tipFloorLamports : null;
    };
    /** EXIT tip with a usable live floor (calibrated); null means the exit tips by its proceeds (exitProceedsTip). */
    const currentExitTip = () => {
      const floor = usableExitFloor();
      return floor === null ? null : calibrated(floor);
    };
    /** Lamports one exit pays in fees besides the tip (base signature + CU limit x CU price), as the guard counts them. */
    const exitFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cfg.computeUnitLimit * cfg.microLamportsPerCu + 999_999n) / 1_000_000n;
    /**
     * Pure on the quote: min(cap, max(static, outAmount x EXIT_TIP_PROCEEDS_BPS / 10,000)); the static tip whenever that
     * would leave minOut - tip - fee below zero, so an exit always goes and never tips the cap for dust.
     */
    const exitProceedsTip = (quote) => {
      const floorTip = staticTip();
      const out = typeof quote?.outAmount === "bigint" ? quote.outAmount : 0n;
      const minOut = typeof quote?.minOutAmount === "bigint" ? quote.minOutAmount : 0n;
      let tip = minBig(cfg.maxTipLamports, (out * EXIT_TIP_PROCEEDS_BPS) / 10_000n);
      if (tip < floorTip) tip = floorTip;
      if (minOut - tip - exitFeeLamports < 0n) tip = floorTip;
      return tip;
    };

    async function submitEntry(record, action) {
      const market = record.market ?? {};
      if (market.chain !== "solana") return skip("LIVE_CHAIN_UNSUPPORTED");
      const mint = market.asset;
      if (!isValidPubkey(mint)) return skip("MINT_NOT_A_PUBKEY");
      for (const v of [mint, market.venue, action.strategy]) if (isBlockedProtocol(v)) return skip("BLOCKED_PROTOCOL_DRIFT");
      const positionId = makeIntentKey("meme_jito_bot", "entry", action.strategy, action.triggerRef, market.chain, market.venue, mint);
      if (ledger.get(positionId)) return skip("ENTRY_ALREADY_RECORDED");
      if (ledger.open().length >= cfg.maxConcurrent) return skip("LIVE_MAX_CONCURRENT");
      const budget = big(action.budgetLamports, "budgetLamports", { min: 1n, max: MAX_LIVE_ENTRY_LAMPORTS });
      await refreshTipFloor();
      const tip = currentTip();
      let tokenProgram;
      try {
        tokenProgram = await mintTokenProgram(rpc, mint, { maxTransferFeeBps: cfg.maxTransferFeeBps });
      } catch (err) {
        return skip(err?.code ?? "MINT_UNREADABLE");
      }
      const tokenAta = getAssociatedTokenAddress({ owner: signer.publicKey, mint, tokenProgram });
      const res = await executor.submit({
        intentKey: positionId,
        layout: "swap",
        allowRetry: false,
        reduceOnly: false,
        requiredLamports: budget + tip + BASE_SIGNATURE_FEE_LAMPORTS + ENTRY_RENT_ALLOWANCE_LAMPORTS,
        simAddresses: [tokenAta],
        labels: [market.venue, action.strategy],
        meta: {
          bot: "meme_jito_bot",
          side: "buy",
          positionId,
          strategy: action.strategy,
          triggerRef: action.triggerRef,
          chain: market.chain,
          venue: market.venue,
          mint,
          tokenProgram,
          tokenAta,
          budgetLamports: budget.toString(),
          tipLamports: tip.toString(),
        },
        guard: memeEntryGuard({ payer: signer.publicKey, tokenAta, mint, budgetLamports: budget, tipLamports: tip }),
        buildInstructions: async ({ payer, tipAccount }) => {
          const quote = await provider.quote({ inputMint: WSOL_MINT, outputMint: mint, amount: budget, slippageBps: cfg.entrySlippageBps });
          const ix = await provider.swapInstructions({ quote, userPublicKey: payer, wrapAndUnwrapSol: true });
          return {
            instructions: composeSwapInstructions({
              payer,
              computeUnitLimit: cfg.computeUnitLimit,
              computeUnitPriceMicroLamports: cfg.microLamportsPerCu,
              setupInstructions: ix.setupInstructions,
              swapInstructions: [ix.swapInstruction],
              cleanupInstructions: ix.cleanupInstructions,
              tip: { account: tipAccount, lamports: tip },
            }),
            addressLookupTables: await fetchLookupTables(rpc, ix.addressLookupTableAddresses ?? []),
            expectedTip: { account: tipAccount, lamports: tip },
            labels: [market.venue],
            meta: { minOutAmount: quote.minOutAmount, quotedOutAmount: quote.outAmount },
          };
        },
      });
      if (res.txSignature && (res.status === "SENT" || res.status === "SEND_UNKNOWN" || res.status === "SEND_REJECTED")) {
        stats.entriesSubmitted += 1;
        ledger.put({
          positionId,
          status: "PENDING_ENTRY",
          strategy: action.strategy,
          triggerRef: action.triggerRef,
          market: { chain: market.chain, venue: market.venue, asset: mint },
          mint,
          tokenProgram,
          tokenAta,
          budgetLamports: budget.toString(),
          tipLamports: tip.toString(),
          entryTxSignature: res.txSignature,
          entryBundleId: res.bundleId ?? null,
          heldUnits: "0",
          exitSeq: 0,
          exitTxSignature: null,
          exitRequested: null,
          createdAtMs: nowFn(),
          openedAtMs: null,
        });
      }
      return res;
    }

    async function submitExit(position) {
      // A usable live floor fixes the tip now; otherwise the tip is set from the sell quote (proceeds-based) and the wallet
      // check reserves the cap. Never awaits a tip-floor fetch.
      const floorTip = currentExitTip();
      const policy = floorTip === null ? { mode: "proceeds", reserve: cfg.maxTipLamports } : { mode: "live_floor", tip: floorTip, reserve: floorTip };
      let res = await submitExitWithTip(position, policy);
      // An exit whose tip reserve the wallet cannot afford is re-sent once at the static tip: the tip choice must never be
      // what blocks a risk reduction (nothing was signed or journaled for the refused attempt).
      const fallback = staticTip();
      if (res?.ok === false && res.reason === "GAS_BELOW_FLOOR" && fallback < policy.reserve) {
        res = await submitExitWithTip(position, { mode: "static", tip: fallback, reserve: fallback });
      }
      return res;
    }

    async function submitExitWithTip(position, policy) {
      const request = position.exitRequested;
      const exitSeq = Number(position.exitSeq ?? 0) + 1;
      const intentKey = makeIntentKey("meme_jito_bot", "exit", position.positionId, exitSeq);
      const res = await executor.submit({
        intentKey,
        layout: "swap",
        reduceOnly: true,
        allowRetry: false,
        requiredLamports: policy.reserve + BASE_SIGNATURE_FEE_LAMPORTS,
        simAddresses: [position.tokenAta],
        labels: [position.market?.venue, position.strategy],
        meta: {
          bot: "meme_jito_bot",
          side: "sell",
          positionId: position.positionId,
          exitSeq,
          strategy: position.strategy,
          mint: position.mint,
          reason: request?.reason ?? null,
          tipMode: policy.mode, // the journal records the tip actually signed (tipLamports) beside this
        },
        guard: memeExitGuard({ payer: signer.publicKey, tokenAta: position.tokenAta, mint: position.mint }),
        buildInstructions: async ({ payer, tipAccount }) => {
          const [snap] = await readAccountSnapshots(rpc, [position.tokenAta], { commitment: "confirmed" });
          const held = tokenAmountOf(snap, { mint: position.mint, owner: payer });
          const amount = request?.fraction === "half" ? held / 2n : held;
          if (amount < 1n) throw new LiveExecutionRefusal("EXIT_NOTHING_TO_SELL");
          const quote = await provider.quote({ inputMint: position.mint, outputMint: WSOL_MINT, amount, slippageBps: cfg.exitSlippageBps });
          const tip = policy.mode === "proceeds" ? exitProceedsTip(quote) : policy.tip;
          const ix = await provider.swapInstructions({ quote, userPublicKey: payer, wrapAndUnwrapSol: true });
          return {
            instructions: composeSwapInstructions({
              payer,
              computeUnitLimit: cfg.computeUnitLimit,
              computeUnitPriceMicroLamports: cfg.microLamportsPerCu,
              setupInstructions: ix.setupInstructions,
              swapInstructions: [ix.swapInstruction],
              cleanupInstructions: ix.cleanupInstructions,
              tip: { account: tipAccount, lamports: tip },
            }),
            addressLookupTables: await fetchLookupTables(rpc, ix.addressLookupTableAddresses ?? []),
            expectedTip: { account: tipAccount, lamports: tip },
            labels: [position.market?.venue],
            meta: { minOutAmount: quote.minOutAmount, amountUnits: amount },
          };
        },
      });
      if (res.txSignature && (res.status === "SENT" || res.status === "SEND_UNKNOWN" || res.status === "SEND_REJECTED")) {
        stats.exitsSubmitted += 1;
        ledger.patch(position.positionId, { status: "PENDING_EXIT", exitSeq, exitTxSignature: res.txSignature });
      }
      return res;
    }

    /** Maps one decided record onto live actions: entries for every `entry_intent`, exit requests from the book. */
    async function processRecord(record) {
      const out = [];
      const market = record?.market ?? {};
      for (const action of Array.isArray(record?.actions) ? record.actions : []) {
        if (action?.kind === "entry_intent") out.push(await submitEntry(record, action));
        if (action?.kind === "exit_fill") requestExit(market, action.strategy, action.closed ? "all" : "half", action.reason);
      }
      if (record?.pendingExit) requestExit(market, null, "all", record.pendingExit);
      return out;
    }

    function requestExit(market, strategy, fraction, reason) {
      for (const p of ledger.open()) {
        if (p.market?.chain !== market.chain || p.market?.venue !== market.venue || p.market?.asset !== market.asset) continue;
        if (strategy && p.strategy !== strategy) continue;
        const current = p.exitRequested;
        if (current?.fraction === "all") continue;
        ledger.patch(p.positionId, { exitRequested: { fraction, reason: String(reason ?? "exit").slice(0, 48), atMs: nowFn() } });
      }
    }

    /** Single-flight serializer shared by drain(), onRecords() and tick() so record processing and exits never interleave. */
    function runSerialized(fn) {
      const prev = state.working ?? Promise.resolve();
      const next = prev.then(fn, fn);
      const settled = next.then(
        () => undefined,
        () => undefined,
      );
      state.working = settled;
      settled.finally(() => {
        if (state.working === settled) state.working = null;
      });
      return next;
    }

    /** Reconcile the journal (rate limited), advance positions from landed / expired bundles, run due exits. */
    async function runTick({ force = false } = {}) {
      const now = nowFn();
      if (!force && now - state.lastReconcileMs < cfg.reconcileMs) return state.lastTick;
      state.lastReconcileMs = now;
      // Keep the live floor fresh for exits without ever waiting on it: started here, not awaited (it never throws).
      void refreshTipFloor();
      const reconciled = await executor.reconcile();
      // Read post-landing holdings at confirmed commitment so orphaned "processed" slots never falsely close a position;
      // a balance that cannot be read leaves the position where it is (never "closed" by a failed read).
      const heldUnits = async (p) => {
        try {
          const [snap] = await readAccountSnapshots(rpc, [p.tokenAta], { commitment: "confirmed" });
          return tokenAmountOf(snap, { mint: p.mint, owner: signer.publicKey });
        } catch {
          return null;
        }
      };
      for (const p of ledger.list()) {
        if (p.status === "PENDING_ENTRY") {
          const e = journal.get(p.entryTxSignature);
          if (e?.state === "LANDED") {
            const held = await heldUnits(p);
            if (held === null) continue;
            ledger.patch(p.positionId, { status: held > 0n ? "OPEN" : "CLOSED", heldUnits: held.toString(), openedAtMs: now });
          } else if (e && ["EXPIRED", "FAILED_ONCHAIN"].includes(e.state)) {
            ledger.patch(p.positionId, { status: "ENTRY_ABANDONED" });
          }
        } else if (p.status === "PENDING_EXIT") {
          const e = journal.get(p.exitTxSignature);
          if (!e) {
            // Self-heal any un-journaled PENDING_EXIT so an exit can never wedge a live position.
            ledger.patch(p.positionId, { status: "OPEN", exitTxSignature: null });
          } else if (e.state === "LANDED") {
            const held = await heldUnits(p);
            if (held === null) continue;
            ledger.patch(p.positionId, {
              status: held > 0n ? "OPEN" : "CLOSED",
              heldUnits: held.toString(),
              exitTxSignature: null,
              exitRequested: held > 0n && p.exitRequested?.fraction === "all" ? p.exitRequested : null,
            });
          } else if (["EXPIRED", "FAILED_ONCHAIN"].includes(e.state)) {
            ledger.patch(p.positionId, { status: "OPEN", exitTxSignature: null });
          }
        }
      }
      for (const p of ledger.list()) {
        if (p.status !== "OPEN") continue;
        const maxHold = Math.min(LIVE_MAX_HOLD_MS[p.strategy] ?? cfg.maxHoldCapMs, cfg.maxHoldCapMs);
        if (!p.exitRequested && p.openedAtMs !== null && now - p.openedAtMs >= maxHold) {
          ledger.patch(p.positionId, { exitRequested: { fraction: "all", reason: "live_max_hold", atMs: now } });
        }
        const fresh = ledger.get(p.positionId);
        if (fresh.exitRequested) await submitExit(fresh);
      }
      await gas.refresh();
      state.lastTick = { atMs: now, reconciled };
      return state.lastTick;
    }

    function tick({ force = false } = {}) {
      if (!force && state.tickInFlight) return state.tickInFlight;
      const p = runSerialized(() => runTick({ force }));
      state.tickInFlight = p;
      p.finally(() => {
        if (state.tickInFlight === p) state.tickInFlight = null;
      });
      return p;
    }

    /**
     * Crash recovery: a bundle journaled before its ledger write (crash between the two) is folded back into the
     * ledger, so a landed buy is always managed and a pending sell is never submitted twice.
     */
    function recoverFromJournal() {
      let recovered = 0;
      for (const e of journal.list()) {
        const m = e.meta ?? {};
        if (m.bot !== "meme_jito_bot" || typeof m.positionId !== "string") continue;
        if (m.side === "buy" && !ledger.get(m.positionId) && isValidPubkey(m.mint) && isValidPubkey(m.tokenAta)) {
          ledger.put({
            positionId: m.positionId,
            status: "PENDING_ENTRY",
            strategy: m.strategy,
            triggerRef: m.triggerRef,
            market: { chain: m.chain, venue: m.venue, asset: m.mint },
            mint: m.mint,
            tokenProgram: m.tokenProgram,
            tokenAta: m.tokenAta,
            budgetLamports: m.budgetLamports,
            tipLamports: m.tipLamports,
            entryTxSignature: e.txSignature,
            entryBundleId: e.bundleId ?? null,
            heldUnits: "0",
            exitSeq: 0,
            exitTxSignature: null,
            exitRequested: null,
            createdAtMs: e.createdAtMs,
            openedAtMs: null,
            recovered: true,
          });
          recovered += 1;
        }
        if (m.side === "sell") {
          const p = ledger.get(m.positionId);
          if (p && p.status === "OPEN" && Number(m.exitSeq) > Number(p.exitSeq ?? 0)) {
            ledger.patch(p.positionId, { status: "PENDING_EXIT", exitSeq: Number(m.exitSeq), exitTxSignature: e.txSignature });
            recovered += 1;
          }
        }
      }
      return recovered;
    }
    const recoveredAtStart = recoverFromJournal();

    async function drain() {
      while (state.queue.length) {
        const record = state.queue.shift();
        try {
          await processRecord(record);
        } catch (err) {
          stats.skipped.PROCESS_ERROR = (stats.skipped.PROCESS_ERROR ?? 0) + 1;
          if (typeof onEvent === "function") onEvent("LIVE_RECORD_ERROR", { detail: scrubSecrets(err?.message ?? "error").slice(0, 160) });
        }
      }
    }

    return {
      schema: MEME_LIVE_SCHEMA,
      signer,
      lock,
      rpc,
      blockEngine,
      gas,
      cache,
      journal,
      ledger,
      executor,
      start() {
        cache.start();
        return this;
      },
      release() {
        if (state.released) return;
        state.released = true;
        cache.stop();
        lock.release();
      },
      /** Durable decided records (file feed) -> live actions, in order. */
      async onRecords(records) {
        state.queue.push(...(Array.isArray(records) ? records : []));
        await runSerialized(async () => {
          await drain();
          await runTick({ force: true });
        });
      },
      /** Non-blocking variant for the bus session's synchronous observer. */
      enqueue(records) {
        state.queue.push(...(Array.isArray(records) ? records : []));
        if (!state.drainScheduled) {
          state.drainScheduled = true;
          return runSerialized(async () => {
            state.drainScheduled = false;
            await drain();
          });
        }
        return state.working;
      },
      tick,
      idle: () => state.working ?? Promise.resolve(),
      statusFields({ nowMs = nowFn() } = {}) {
        const ex = executor.status();
        const positions = ledger.list();
        const by = (s) => positions.filter((p) => p.status === s).length;
        return {
          liveArmed: true,
          liveOrderCapable: true,
          liveBroadcastCapable: LIVE_EXECUTOR_BROADCAST_CAPABLE,
          broadcastsAttempted: ex.stats.broadcastsAttempted,
          ...gas.fields({ nowMs }),
          live: {
            schema: MEME_LIVE_SCHEMA,
            broadcasterSchema: BROADCASTER_SCHEMA,
            payer: signer.publicKey,
            signerLock: ex.signerLock,
            rpcEndpoints: rpc.redactedUrls,
            blockEngineEndpoints: blockEngine.redactedUrls,
            tipFloorLamports: state.tipFloorLamports === null ? null : state.tipFloorLamports.toString(),
            currentTipLamports: currentTip().toString(),
            tipFloorAgeMs: tipFloorAgeMs(nowMs),
            // null = no usable live floor: the exit tips min(cap, max(static, proceeds x exitTipProceedsBps / 10,000))
            currentExitTipLamports: currentExitTip()?.toString() ?? null,
            exitTipMode: currentExitTip() === null ? "proceeds" : "live_floor",
            exitTipProceedsBps: EXIT_TIP_PROCEEDS_BPS.toString(),
            stats: { ...ex.stats, ...stats, skipped: { ...stats.skipped }, recoveredAtStart },
            journal: ex.journal,
            positions: { open: by("OPEN"), pendingEntry: by("PENDING_ENTRY"), pendingExit: by("PENDING_EXIT"), closed: by("CLOSED"), abandoned: by("ENTRY_ABANDONED") },
            lastRefusals: ex.lastRefusals,
          },
        };
      },
    };
  } catch (err) {
    lock.release();
    throw err;
  }
}
