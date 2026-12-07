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
 * MEME_JITO_MAX_TIP_LAMPORTS, for buys and sells alike. A live floor is USABLE while it was fetched successfully within
 * EXIT_TIP_FLOOR_MAX_AGE_MS (60 s). Without one, a BUY runs the same formula on STATIC_TIP_FLOOR_P50_LAMPORTS (W62 C8,
 * never the cap), and a reduce-only EXIT tips by its own proceeds, set from the sell quote inside buildInstructions:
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
 *   OPEN --exit trigger--> PENDING_EXIT --exit EXPIRED--> OPEN (exit re-submitted with the next sequence number; since
 *     W69 round 10 also while it is in flight: see below)
 *   OPEN --FINALIZED token balance 0--> CLOSED (`closedBy: "onchain_balance_zero"`: sold or moved outside this process).
 *     Read after an exit found nothing to sell, and every BALANCE_RECONCILE_MS while latched reduce-only, so a phantom
 *     record neither retries a sale of nothing forever nor keeps a reduce-only wind-down from reaching flat (exit 3).
 *     A balance that cannot be read, or reads above zero, leaves the position where it is. W69 round 3: finalized trails
 *     confirmed by ~32 slots, so a finalized zero closes the record ONLY when the read carries its context slot, the
 *     entry's landed slot is known, and context slot >= landed slot; any other zero changes nothing (the record stays
 *     OPEN, its exit request stands, no loss is booked, and reduce-only does not report flat).
 *   W69 round 4: a post-landing CONFIRMED read moves PENDING_ENTRY / PENDING_EXIT only when it carries its context slot
 *     and that slot is at or past the landed slot of the transaction it judges (the entry's for PENDING_ENTRY, the
 *     exit's for PENDING_EXIT), zero or non-zero alike. A lagging RPC shows either side of a landing (a false zero
 *     behind the buy, the pre-sale balance behind a sale), so any other read (no context slot, unknown landed slot,
 *     earlier slot) is ignored: no state change, no loss booked, no re-sell; it is re-read next tick.
 *   W69 round 5: ONE slot-gated multi-RPC reader serves every held-balance read (PENDING moves, the pre-sign read of
 *     every exit, the phantom reconcile) and the executor's pre-state reads: endpoints in configured order,
 *     minContextSlot passed, context.slot required, an endpoint behind the slot skipped; none at the slot = unknown (no
 *     move, nothing signed). Every position carries lastLandedSlot (its newest landing, entry or exit) and no read below
 *     it sizes a sell. A landing whose status carried no slot is resolved from its confirmed delta row or getTransaction
 *     before it is judged; until then the position stays PENDING and is retried every tick, shown in status as
 *     EXIT_WAITING_FOR_SLOT (slot awaited + lagging endpoints) when an exit is wanted.
 *   W69 round 6: every other RPC call that decides whether an exit can proceed is multi-endpoint too (createExitSafeRpc):
 *     getLatestBlockhash (gated, floor-raising, expired answers skipped), getSignatureStatuses (merged: the first
 *     confirmed / finalized status per signature wins), getBlockHeight (max across endpoints), getBalance (gated at the
 *     landed slot) and slot-pinned simulateTransaction (gated). The signing blockhash never trusts a height below the
 *     highest any endpoint reported (heightFlooredBlockhashSource). No endpoint answering = refused, as before.
 *   W69 round 8: one trust rule over every multi-endpoint answer (createPrimaryAnchors): the first configured endpoint
 *     (primary) is the reference; another endpoint's slot / height counts only up to the primary's newest value + 32 +
 *     what the chain could produce since the primary last advanced, and a final or closing decision (LANDED / FAILED,
 *     EXPIRED, a balance that moves a position) taken on its answer needs the primary or a second endpoint, or a primary
 *     unable to decide for PRIMARY_STALL_MS. At most MAX_MEME_RPC_URLS endpoints; each must be mainnet. A blockhash not
 *     fresh at start no longer refuses the reduce-only start of a ledger with open positions.
 *   W69 round 9: SAFETY BY CONSTRUCTION, not by agreement between RPC answers. Every sell asserts on chain the balance B
 *     it was sized from (tokenBalanceAssertIx: a self TransferChecked of B, refused by the token program when the account
 *     holds less, a no-op otherwise), and a half request's replacement reuses its first attempt's B and amount (from the
 *     journal). Once any sell of a position has landed no other attempt can execute, whatever an endpoint says. So exits
 *     size and sign from any usable endpoint at once (hedged reads: primary first, the others at once when it is down,
 *     not advancing or slow); only bookkeeping needs corroboration, outcome-aware (same outcome AND slot), and an
 *     advancing primary is never timed out. Two agreeing other endpoints seed the reference; slots and confirmed /
 *     finalized heights are anchored apart under a 350 ms / slot bound. One live position per mint. Due exits run
 *     before any bookkeeping in a tick.
 *   W69 round 10: replacements never wait for a proven expiry (the round-9 assertion makes them safe). States:
 *     OPEN / PENDING_EXIT --exit due--> an attempt is signed and sent; SENT / SEND_UNKNOWN -> PENDING_EXIT, a Block
 *       Engine REJECTION keeps the status (only exitSeq moves: the next tick sends again).
 *     PENDING_EXIT --due again--> the next exitSeq attempt when no LIVE attempt in flight serves the CURRENT request (a
 *       full exit supersedes a half's attempts at once; round 11: an attempt asserting more than the position holds, or
 *       whose blockhash the observed height has passed, is dead and never counts), or when the newest live one is
 *       unconfirmed after MEME_JITO_EXIT_REPLACE_MS (3 s) for the request's first six attempts, 6 s after that, for as
 *       long as the request stands; at most MEME_JITO_EXIT_MAX_IN_FLIGHT (16) live attempts per request and 2 x that
 *       of the position in flight (dead included);
 *       each signs the freshest usable blockhash across endpoints (one already tried by this request is never reused
 *       while another exists) and tips x2 per earlier sent attempt of the request, at most x4 and the cap.
 *     ANY sell of the position LANDED and not yet applied (round 11: by signature, appliedExitSigs, so a sale in the
 *       buy's slot or an earlier sale's slot counts; a pre-round-11 record keeps "slot past lastLandedSlot" once) --one
 *       corroborated read at or past every such landing--> CLOSED (0), else PENDING_EXIT (attempts still in flight) /
 *       OPEN; the request ends when its own attempt landed. A half request a corroborated read shows already took effect
 *       ends with nothing submitted (EXIT_REQUEST_CONSUMED: no fallback); no request, or an unknown fraction, is never
 *       sized as "all" (EXIT_NO_REQUEST); the static-tip fallback serves only the same request still standing.
 *     A superseded attempt that lands FAILED with InsufficientFunds at its own balance assertion (round 11) settles its
 *       fee into the risk ledger but never latches entries (ONCHAIN_FAILURE_LATCHED); any other on-chain failure does.
 *     PENDING_EXIT, nothing landed and nothing in flight (EXPIRED / FAILED / rejected / un-journaled) --> OPEN.
 *     Invariants: of attempts sized from one balance at most one executes; a half request's attempts all carry its
 *     first attempt's base / amount, that first one sized from a CORROBORATED balance; a request ends without a sale
 *     only on a corroborated read below its base; bookkeeping moves only on corroborated reads.
 *     Failure modes: a crash re-reads every journaled attempt (exitSeq passes them all); a disconnect or a frozen
 *     primary costs replacements, never a double sale; a dropped attempt costs MEME_JITO_EXIT_REPLACE_MS. RPC trust: a
 *     landed slot recorded in the journal / ledger seeds the slot bounds at start, so a primary frozen before a restart
 *     is BEHIND at once (never preferred); its first answer never restarts PRIMARY_STALL_MS; with the primary stalled or
 *     behind, the one other advancing endpoint stands in for a decision, never latched. A landing claim is judged by its
 *     own slot; an uncontradicted one that does not decide holds the transaction pending (never EXPIRED) once the
 *     finalized height served would expire it. Every RPC path (the shared client and the confirmed-tx reader included)
 *     asks mainnet-verified endpoints only; a later non-mainnet verdict blocks the endpoint and raises
 *     LIVE_RPC_NOT_MAINNET.
 * Exit triggers: the shadow book's `exit_fill` actions (half on take-profit, all otherwise), its `pendingExit`, and a
 * per-strategy maximum holding time so a live position never outlives its strategy when the feed goes quiet.
 *
 * Halts: GLOBAL_HALT / HALT block every entry; exits are reduce-only and keep running (risk reductions are never
 * blocked). Only Solana markets are executed live; Base / BSC signals stay shadow-only (`LIVE_CHAIN_UNSUPPORTED`).
 *
 * Reduce-only latch (W69): flatten() sets it synchronously and a reduce-only start is born with it; it is never cleared in
 * the process. Latched, no entry is quoted, signed or sent (LIVE_REDUCE_ONLY at the top of the entry path, just before
 * signing, and in the guard after simulation); exits are untouched. Reduce-only start: with open or pending positions in
 * the ledger, a preflight refused ONLY for a halt and / or the gas floor still builds the runtime, latched.
 *
 * Live risk (W67, R-145 / R-147 / R-246 / N-012), entries only, exits never: every landed or failed meme bundle's
 * CONFIRMED payer delta (getTransaction meta: SOL + WSOL, and the mint's units) goes to `<stateDir>/live_risk_ledger.jsonl`
 * (append-only, fsynced, read back on restart); a finished position appends its realized lamports. The UTC-day and
 * trailing-24 h caps (MEME_JITO_DAILY_LOSS_LAMPORTS / _ROLLING_) and five consecutive live losses latch
 * `<stateDir>/LIVE_LOSS_LATCH` until the owner deletes it. An unread delta or an unreadable ledger refuses openings
 * (fail closed). A decision older than LIVE_MAX_DECISION_AGE_MS is refused, and ENTRIES_OFF / MEME_JITO_ENTRIES_OFF stops
 * openings while exits run. The shadow book's own paper breaker still gates entry_intents as before.
 */

import crypto from "node:crypto";
import path from "node:path";
import fs from "node:fs";

import {
  COMPUTE_BUDGET_PROGRAM_ID,
  SPL_TOKEN_2022_PROGRAM_ID,
  SPL_TOKEN_PROGRAM_ID,
  SolanaKeypairError,
  WSOL_MINT,
  composeSwapInstructions,
  decodeV0Transaction,
  getAssociatedTokenAddress,
  isValidPubkey,
  loadSolanaKeypair,
  tokenBalanceAssertIx,
} from "../sol_jito_bot/sol_live_tx_signer.mjs";
import {
  BROADCASTER_SCHEMA,
  DEFAULT_MIN_BLOCK_HEIGHT_MARGIN,
  DEFAULT_SOL_GAS_FLOOR_LAMPORTS,
  LIVE_EXECUTOR_BROADCAST_CAPABLE,
  LiveExecutionRefusal,
  SOLANA_MAINNET_GENESIS_HASH,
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
  runArmedNetworkPreflight,
  tokenAmountOf,
  writeDurableJson,
} from "../sol_jito_bot/jito_bundle_broadcaster.mjs";
import { createJupiterSwapClient, fetchLookupTables } from "../sol_jito_bot/sol_live_executor.mjs";
import { BLOCKHASH_VALIDITY_BLOCKS, createBlockhashLeaderCache } from "../sol_jito_bot/blockhash_leader_cache.mjs";
import { distinctSolRpcHosts, isBlockedProtocol } from "../sol_jito_bot/sol_rpc_safety.mjs";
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
/**
 * W69 round 10 (A-R9-1): exits never wait for a dropped attempt to be PROVEN expired. Every sell asserts on chain the
 * balance it was sized from (tokenBalanceAssertIx), so of attempts sized from one balance at most one can execute; an
 * attempt not confirmed EXIT_REPLACE_AFTER_MS after it was signed is replaced (MEME_JITO_EXIT_REPLACE_MS), each with the
 * freshest usable blockhash, and whichever lands settles the position.
 */
export const EXIT_REPLACE_AFTER_MS = 3_000;
/**
 * W69 round 11 (A-R10-2): at most this many LIVE attempts of one exit REQUEST in flight at once
 * (MEME_JITO_EXIT_MAX_IN_FLIGHT). Live = not provably dead: an attempt asserting more than the position holds, or whose
 * blockhash the observed block height has passed, can never execute and never counts. Sized to the replacement
 * schedule below: at most ~13 attempts of one request are signed inside one ~60 s blockhash validity window.
 */
export const EXIT_MAX_IN_FLIGHT = 16;
/** W69 round 11: all of a position's attempts in flight (any request, dead or not) never exceed this x the request cap. */
export const EXIT_POSITION_IN_FLIGHT_FACTOR = 2;
/**
 * W69 round 11 (A-R10-2): replacement schedule. The first EXIT_FAST_ATTEMPTS attempts of a request are spaced
 * MEME_JITO_EXIT_REPLACE_MS (3 s) apart, every later one 2 x that (6 s), for as long as the request stands: a freshly
 * quoted attempt is never more than 6 s old, and the busiest second is the same as round 10's.
 */
export const EXIT_FAST_ATTEMPTS = 6;
/** W69 round 10: a replacement's tip doubles per earlier sent attempt of the same request, to at most this multiple. */
export const EXIT_TIP_ESCALATION_MAX = 4n;
/** Minimum spacing of live tip-floor fetch attempts (successful or not). */
export const TIP_FLOOR_REFRESH_MS = 10_000;
/** Spacing of the latched reduce-only OPEN-balance reconcile (getMultipleAccounts over every OPEN position). */
export const BALANCE_RECONCILE_MS = 5_000;
/** getMultipleAccounts accepts at most 100 addresses per call. */
export const MAX_ACCOUNTS_PER_READ = 100;

/** A decimal slot string as a BigInt, or null when unknown (missing, empty or not a decimal integer). */
export function slotOf(slot) {
  return typeof slot === "string" && /^\d{1,20}$/.test(slot) ? BigInt(slot) : null;
}
/** A journal entry's landed slot (`landed.slot`, recorded from the confirmed signature / bundle status), or null. */
export const landedSlotOf = (entry) => slotOf(entry?.landed?.slot);

/**
 * W69 round 3: may a finalized ZERO balance close an OPEN record? Only when the read carries its context slot, the
 * entry's landed slot is known, and the read is at or past that slot. Anything else is "not yet observable": fail closed.
 */
export function finalizedZeroMayClose({ contextSlot, entryLandedSlot }) {
  return typeof contextSlot === "bigint" && typeof entryLandedSlot === "bigint" && contextSlot >= entryLandedSlot;
}
/**
 * W69 round 4: may a CONFIRMED post-landing balance read move a position (PENDING_ENTRY -> OPEN / CLOSED,
 * PENDING_EXIT -> OPEN / CLOSED)? Only when the read carries its context slot, the landed slot of the transaction whose
 * effect it judges is known, and context slot >= that landed slot. Zero or non-zero alike: fail closed.
 */
export function landedReadMayJudge({ contextSlot, landedSlot }) {
  return typeof contextSlot === "bigint" && typeof landedSlot === "bigint" && contextSlot >= landedSlot;
}
/**
 * W69 round 11 (A-R10-4): the instruction index of the ONE balance assertion (tokenBalanceAssertIx: a self
 * TransferChecked) a signed transaction carries, asserting exactly `minUnits`; null when it carries none, several, or
 * one for another amount. Read from the signed bytes the journal keeps.
 */
export function balanceAssertIndexOf(txBase64, minUnits) {
  let msg;
  try {
    msg = decodeV0Transaction(Buffer.from(String(txBase64 ?? ""), "base64")).message;
  } catch {
    return null;
  }
  const found = [];
  msg.compiledInstructions.forEach((ix, index) => {
    const program = msg.staticAccountKeys[ix.programIdIndex];
    if ((program !== SPL_TOKEN_PROGRAM_ID && program !== SPL_TOKEN_2022_PROGRAM_ID) || ix.data.length !== 10 || ix.data[0] !== 12) return;
    if (ix.accountKeyIndexes.length !== 4 || ix.accountKeyIndexes[0] !== ix.accountKeyIndexes[2]) return;
    found.push({ index, minUnits: ix.data.readBigUInt64LE(1) });
  });
  return found.length === 1 && found[0].minUnits === minUnits ? found[0].index : null;
}

/**
 * W69 round 11 (A-R10-4): a FAILED_ONCHAIN journal entry that is a SUPERSEDED exit attempt: a reduce-only sell of this bot
 * that failed with exactly InstructionError [the index of its own balance assertion, { Custom: 1 }] (the token program's
 * InsufficientFunds: another attempt of the position had already sold). Nothing but the fee moved (its confirmed delta is
 * still settled into the risk ledger), so it does not latch new entries. Any other index or code, a buy, or an entry
 * whose bytes or base cannot be read is a real on-chain failure (fail closed: it latches).
 */
export function isSupersededSellFailure(entry) {
  if (entry?.state !== "FAILED_ONCHAIN" || entry.reduceOnly !== true) return false;
  const m = entry.meta ?? {};
  if (m.bot !== "meme_jito_bot" || m.side !== "sell") return false;
  const base = typeof m.guard?.baseUnits === "string" && /^\d{1,20}$/.test(m.guard.baseUnits) ? BigInt(m.guard.baseUnits) : null;
  if (base === null) return false;
  let err;
  try {
    err = JSON.parse(String(entry.failure?.err ?? ""));
  } catch {
    return false;
  }
  if (!err || typeof err !== "object" || Array.isArray(err) || Object.keys(err).length !== 1) return false;
  const ie = err.InstructionError;
  if (!Array.isArray(ie) || ie.length !== 2 || !Number.isSafeInteger(ie[0])) return false;
  const code = ie[1];
  if (!code || typeof code !== "object" || Array.isArray(code) || Object.keys(code).length !== 1 || code.Custom !== 1) return false;
  const index = balanceAssertIndexOf(entry.txBase64, base);
  return index !== null && index === ie[0];
}

/**
 * The journal the executor latches on: its 24 h on-chain-failure latch (recentFailedOnchain) leaves out superseded exit
 * attempts (isSupersededSellFailure); every other method is the journal's own.
 */
export function withSupersededSellsUnlatched(journal) {
  return {
    ...journal,
    recentFailedOnchain: (...args) => journal.recentFailedOnchain(...args).filter((e) => !isSupersededSellFailure(e)),
  };
}

/**
 * W69 round 12 (A-R11-1): how far below the configured compute-unit limit an exit attempt may go to make its signed bytes
 * differ from every earlier attempt on the same blockhash once every verified tip account was used there. Lowering the
 * limit only lowers the priority fee (the reserve and the proceeds guard count the configured limit, so nothing tightens).
 */
export const EXIT_VARIANT_MAX_CU_DECREASE = 512n;

/**
 * W69 round 12 (A-R11-1): what makes a signed exit's bytes differ between attempts on one blockhash: its Jito tip account
 * and its compute-unit limit, read from the signed bytes the journal keeps. `tipAccount` is null when the tip account is
 * not a static key (an address-lookup-table entry); null for bytes that cannot be decoded.
 */
export function exitVariantOf(txBase64) {
  let msg;
  try {
    msg = decodeV0Transaction(Buffer.from(String(txBase64 ?? ""), "base64")).message;
  } catch {
    return null;
  }
  let computeUnitLimit = null;
  for (const ix of msg.compiledInstructions) {
    if (msg.staticAccountKeys[ix.programIdIndex] === COMPUTE_BUDGET_PROGRAM_ID && ix.data.length === 5 && ix.data[0] === 2) {
      computeUnitLimit = BigInt(ix.data.readUInt32LE(1));
    }
  }
  const tipIx = msg.compiledInstructions.at(-1);
  const tipIndex = tipIx?.accountKeyIndexes?.[1];
  const tipAccount = Number.isInteger(tipIndex) && tipIndex < msg.staticAccountKeys.length ? msg.staticAccountKeys[tipIndex] : null;
  return { tipAccount, computeUnitLimit };
}

const variantKey = (tipAccount, computeUnitLimit) => `${tipAccount ?? "*"}|${computeUnitLimit ?? "*"}`;

/**
 * W69 round 12 (A-R11-1): the (tip account, compute-unit limit) an exit attempt signs with, never one an earlier attempt
 * on the same blockhash used (`used`: variantKey strings; a key with tip "*" blocks that limit for every tip account, a
 * key with limit "*" blocks nothing). Tip accounts are tried round-robin from a start fixed by `seed` (spreads write
 * locks across tip accounts, deterministic), all at the configured limit first, then the limit one unit lower, and so on
 * (at most EXIT_VARIANT_MAX_CU_DECREASE lower, never below 1). Null = every variant is used (the caller refuses this
 * attempt; a later blockhash frees them all).
 */
export function pickExitVariant({ tips, computeUnitLimit, used = new Set(), seed = "" }) {
  const n = tips.length;
  if (!n) return null;
  const start = crypto.createHash("sha256").update(String(seed)).digest().readUInt32BE(0) % n;
  for (let d = 0n; d <= EXIT_VARIANT_MAX_CU_DECREASE && computeUnitLimit - d >= 1n; d++) {
    const cu = computeUnitLimit - d;
    if (used.has(variantKey(null, cu))) continue;
    for (let j = 0; j < n; j++) {
      const tipAccount = tips[(start + j) % n];
      if (!used.has(variantKey(tipAccount, cu))) return { tipAccount, computeUnitLimit: cu };
    }
  }
  return null;
}

/**
 * W69 round 12 (A-R11-1): the variant keys of journaled attempts' signed bytes (see pickExitVariant). Bytes that do not
 * decode cannot equal a new, well-formed transaction's, so they block nothing.
 */
export function usedExitVariants(entries) {
  const used = new Set();
  for (const e of entries) {
    const v = exitVariantOf(e.txBase64);
    if (v) used.add(variantKey(v.tipAccount, v.computeUnitLimit));
  }
  return used;
}

/** W62 C4: default cap on a Token-2022 TransferFeeConfig (0 = any non-zero transfer fee is refused). */
export const DEFAULT_MAX_TRANSFER_FEE_BPS = 0n;
/** Longest a live position may be held per strategy (mirrors the exit ladder: M2 leaves within slots, M4 30 min). */
export const LIVE_MAX_HOLD_MS = Object.freeze({ M1: 600_000, M2: 2_000, M3: 600_000, M4: 1_800_000, M7: 600_000, M8: 600_000, M9: 600_000 });

/**
 * R-147: longest a decided record may wait before its live BUY, per strategy (exits are never age-limited). Both clocks
 * are UTC epoch ms on one clock-synchronized VPS: the relay's decision stamp and this host's nowFn.
 * MEME_JITO_LIVE_MAX_DECISION_AGE_MS overrides every strategy at once; an unknown strategy gets the strictest value.
 */
export const LIVE_MAX_DECISION_AGE_MS = Object.freeze({ M1: 1_000, M2: 1_000, M3: 5_000, M4: 5_000, M7: 1_000, M8: 5_000, M9: 5_000 });
/** R-145: five consecutive CONFIRMED live losses latch entries (the shadow book's rule, now on real money). */
export const LIVE_MAX_CONSECUTIVE_LOSSES = 5;
/** R-246: a supervisor-set file (or MEME_JITO_ENTRIES_OFF=1) stops openings; exits keep running. */
export const ENTRIES_OFF_FILE = "ENTRIES_OFF";
/** R-145: the durable breaker latch; only the owner clears it, by deleting the file. */
export const LIVE_LOSS_LATCH_FILE = "LIVE_LOSS_LATCH";
export const LIVE_RISK_LEDGER_FILE = "live_risk_ledger.jsonl";
const RISK_SCHEMA = "apex.meme_jito_bot.live_risk.v1";
const DAY_MS = 86_400_000;
const DELTA_STATES = new Set(["LANDED", "FAILED_ONCHAIN"]);

const LEDGER_SCHEMA = "apex.meme_jito_bot.live_positions.v1";
const OPEN_STATES = new Set(["PENDING_ENTRY", "OPEN", "PENDING_EXIT"]);
/** W69 round 10: journal states of an attempt that may still land (a Block Engine rejection was never delivered). */
const IN_FLIGHT = new Set(["SIGNED_PRE_SEND", "SENT", "SEND_UNKNOWN"]);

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
// Live risk ledger (R-145 / N-012): the daily, rolling and five-loss breakers read CONFIRMED wallet deltas, never paper
// -----------------------------------------------------------------------------

/**
 * Pure: the payer's confirmed balance change in one landed transaction (`getTransaction`, json encoding): SOL lamports
 * (fee payer = account 0) plus its WSOL token units, its units of `mint`, and (when `tokenAta` is present in the
 * transaction's account keys) the lamport rent delta locked into or reclaimed from `tokenAta`. Null for anything
 * unusable; never throws.
 */
export function confirmedWalletDelta(tx, { payer, mint, tokenAta = null }) {
  try {
    const meta = tx?.meta;
    const staticKeys = tx?.transaction?.message?.accountKeys;
    if (!meta || !Array.isArray(staticKeys) || staticKeys[0] !== payer || tx.slot === undefined || tx.slot === null) return null;
    const loaded = meta.loadedAddresses ?? {};
    const keys = [...staticKeys, ...(loaded.writable ?? []), ...(loaded.readonly ?? [])];
    const units = (list, m) => list.filter((b) => b?.owner === payer && b?.mint === m).reduce((s, b) => s + BigInt(String(b.uiTokenAmount.amount)), 0n);
    const pre = meta.preTokenBalances ?? [];
    const post = meta.postTokenBalances ?? [];
    const sol = BigInt(String(meta.postBalances[0])) - BigInt(String(meta.preBalances[0])) + units(post, WSOL_MINT) - units(pre, WSOL_MINT);
    let ataRentDelta = 0n;
    if (tokenAta && Array.isArray(meta.preBalances) && Array.isArray(meta.postBalances)) {
      const iAta = keys.indexOf(tokenAta);
      if (iAta > 0 && iAta < meta.preBalances.length && iAta < meta.postBalances.length) {
        ataRentDelta = BigInt(String(meta.postBalances[iAta])) - BigInt(String(meta.preBalances[iAta]));
      }
    }
    return {
      slot: String(tx.slot),
      solDeltaLamports: sol.toString(),
      tokenDeltaUnits: (units(post, mint) - units(pre, mint)).toString(),
      ...(ataRentDelta !== 0n ? { ataRentDeltaLamports: ataRentDelta.toString() } : {}),
    };
  } catch {
    return null;
  }
}

const present = (file) => {
  try {
    fs.lstatSync(file);
    return true;
  } catch (err) {
    return err?.code !== "ENOENT"; // unreadable = present (fail closed)
  }
};
const SIGNED_INT = /^-?\d{1,30}$/;

/**
 * Append-only, fsynced JSONL of confirmed deltas, per-position closes, latches and owner clears, read back on restart.
 * A torn or invalid row makes the ledger unreadable (entries refused; exits unaffected). The latch is a durable file
 * the owner deletes to clear; the next check then appends a `clear` row, which restarts the loss streak.
 */
export function createLiveRiskLedger({ file, latchFile, nowFn = () => Date.now() }) {
  const rows = [];
  const sigs = new Set();
  const deltaSlots = new Map(); // txSignature -> landed slot from its confirmed getTransaction (W69 round 5)
  const closed = new Set();
  let unreadable = null;
  const keep = (row) => {
    rows.push(row);
    if (row.kind === "delta") {
      sigs.add(row.txSignature);
      if (typeof row.slot === "string" && /^\d{1,20}$/.test(row.slot)) deltaSlots.set(row.txSignature, BigInt(row.slot));
    }
    if (row.kind === "close") closed.add(row.positionId);
  };
  try {
    const text = fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "";
    if (text && !text.endsWith("\n")) throw new Error("torn");
    for (const line of text.split("\n").filter(Boolean)) {
      const row = JSON.parse(line);
      const ok = row?.schema === RISK_SCHEMA && Number.isSafeInteger(row.atMs) &&
        (row.kind === "delta" ? SIGNED_INT.test(row.solDeltaLamports) && typeof row.txSignature === "string"
          : row.kind === "close" ? SIGNED_INT.test(row.pnlLamports) : row.kind === "latch" || row.kind === "clear");
      if (!ok) throw new Error("invalid");
      keep(row);
    }
  } catch {
    unreadable = "LIVE_RISK_LEDGER_UNREADABLE";
  }
  const append = (fields) => {
    const row = { schema: RISK_SCHEMA, ...fields, atMs: nowFn() };
    let fd = null;
    try {
      fd = fs.openSync(file, "a", 0o600);
      fs.writeSync(fd, `${JSON.stringify(row)}\n`);
      fs.fsyncSync(fd);
      keep(row);
    } catch {
      unreadable = "LIVE_RISK_LEDGER_WRITE_FAILED";
    } finally {
      if (fd !== null) fs.closeSync(fd);
    }
  };
  const deltas = (positionId) => rows.filter((r) => r.kind === "delta" && r.positionId === positionId);
  const pnlOf = (positionId) => deltas(positionId).reduce((s, r) => s + BigInt(r.solDeltaLamports), 0n);
  const ataRentOf = (positionId) => {
    const net = deltas(positionId).reduce((s, r) => s + (r.ataRentDeltaLamports && SIGNED_INT.test(r.ataRentDeltaLamports) ? BigInt(r.ataRentDeltaLamports) : 0n), 0n);
    if (net <= 0n) return 0n;
    return net > ENTRY_RENT_ALLOWANCE_LAMPORTS ? ENTRY_RENT_ALLOWANCE_LAMPORTS : net;
  };
  function totals(now = nowFn()) {
    let daily = 0n;
    let rolling = 0n;
    let streak = 0;
    let latchOpen = false;
    for (const r of rows) {
      if (r.kind === "close") {
        const pnl = BigInt(r.pnlLamports);
        const streakPnl = r.streakPnlLamports !== undefined && SIGNED_INT.test(r.streakPnlLamports) ? BigInt(r.streakPnlLamports) : pnl;
        if (Math.floor(r.atMs / DAY_MS) === Math.floor(now / DAY_MS)) daily += pnl;
        if (r.atMs > now - DAY_MS) rolling += pnl;
        if (r.streak !== false) streak = streakPnl < 0n ? streak + 1 : 0;
      }
      if (r.kind === "latch") latchOpen = true;
      if (r.kind === "clear") [latchOpen, streak] = [false, 0];
    }
    return { daily, rolling, streak, latchOpen };
  }
  return {
    file,
    latchFile,
    get unreadable() {
      return unreadable;
    },
    hasDelta: (sig) => sigs.has(sig),
    /** W69 round 5: the landed slot a confirmed delta row recorded for `sig` (from getTransaction), or null. */
    slotOf: (sig) => deltaSlots.get(sig) ?? null,
    hasDeltas: (positionId) => deltas(positionId).length > 0,
    isClosed: (positionId) => closed.has(positionId),
    pnlOf,
    totals,
    latched: () => present(latchFile),
    recordDelta(fields) {
      if (!sigs.has(fields.txSignature)) append({ kind: "delta", ...fields });
    },
    recordClose(positionId, { streak = true } = {}) {
      if (!closed.has(positionId)) {
        const pnl = pnlOf(positionId);
        const ataRent = ataRentOf(positionId);
        append({
          kind: "close",
          positionId,
          pnlLamports: pnl.toString(),
          ...(ataRent > 0n ? { ataRentLamports: ataRent.toString(), streakPnlLamports: (pnl + ataRent).toString() } : {}),
          streak,
        });
      }
    },
    /** Latch file first, then the row: a crash in between still reads latched (fail closed); a failed stat/write never appends a latch row that restart could misread as an owner clear. */
    latch(reason) {
      try {
        let exists = false;
        try {
          fs.lstatSync(latchFile);
          exists = true;
        } catch (err) {
          if (err?.code !== "ENOENT") throw err;
        }
        if (!exists) writeDurableJson(latchFile, { schema: RISK_SCHEMA, reason, atMs: nowFn() });
      } catch {
        unreadable = "LIVE_LOSS_LATCH_WRITE_FAILED";
        return;
      }
      if (!totals().latchOpen) append({ kind: "latch", reason });
    },
    /** The owner deleted the latch file: record the clear once (the streak restarts from it). */
    syncClear() {
      if (!present(latchFile) && totals().latchOpen) append({ kind: "clear" });
    },
  };
}

/**
 * Read-only confirmed `getTransaction` over the meme RPC endpoints in order (null = not confirmed yet on ANY endpoint:
 * W69 round 5, a lagging endpoint's null no longer hides the transaction from the next one). It never sends; errors
 * never carry an endpoint. Kept here so the shared broadcaster's RPC allowlist is unchanged.
 */
function createConfirmedTxReader({ rpcUrls, fetchImpl, timeoutMs = 4_000, anchors = null }) {
  let id = 0;
  return async (signature) => {
    let answered = false;
    for (const [i, url] of rpcUrls.entries()) {
      try {
        const res = await fetchImpl(url, {
          method: "POST",
          headers: { "content-type": "application/json" },
          signal: AbortSignal.timeout(timeoutMs),
          body: JSON.stringify({ jsonrpc: "2.0", id: ++id, method: "getTransaction", params: [signature, { commitment: "confirmed", encoding: "json", maxSupportedTransactionVersion: 0 }] }),
        });
        const body = res.ok ? parseJsonExact(await res.text()) : null;
        if (body && body.error === undefined) {
          // W69 round 8: a non-primary endpoint's landed slot is used only when plausible (createPrimaryAnchors)
          if (body.result && anchors && !anchors.plausible("slot", exactSlot(body.result.slot), i)) continue;
          if (body.result) return body.result;
          answered = true; // null here: maybe a lagging endpoint, ask the next one
        }
      } catch {
        // next endpoint
      }
    }
    if (answered) return null;
    throw new Error("CONFIRMED_TX_UNREADABLE");
  };
}

/** An exact non-negative slot (number, decimal string or bigint) as a BigInt, or null. */
export function exactSlot(value) {
  const MAX = BigInt(Number.MAX_SAFE_INTEGER); // a slot is sent back as a JSON number (minContextSlot): never past this
  if (typeof value === "bigint") return value >= 0n && value <= MAX ? value : null;
  if (typeof value === "number") return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : null;
  if (typeof value === "string" && /^\d{1,16}$/.test(value) && BigInt(value) <= MAX) return BigInt(value);
  return null;
}
const maxSlot = (...slots) => slots.reduce((m, s) => (typeof s === "bigint" && (m === null || s > m) ? s : m), null);

/** W69 round 8: the most MEME_JITO_RPC_URLS endpoints (each exit-deciding read asks every one of them). */
export const MAX_MEME_RPC_URLS = 4;
/** Slots / blocks an endpoint's answer may lead the trusted reference by (~13 s of honest skew). */
export const PLAUSIBLE_LEAD = 32n;
/**
 * W69 round 9 (A-R8-3): the fastest the chain can advance, used only as an upper bound: one slot (and at most one block)
 * per 350 ms. Mainnet runs ~380-420 ms per slot, so an honest endpoint never outruns the bound however long the reference
 * has been quiet (round 8's 400 ms made honest secondaries IMPLAUSIBLE after ~6 min of primary outage).
 */
export const CHAIN_MS_PER_SLOT = 350;
/**
 * W69 round 9: a primary whose slot and heights have not risen for this long (counted from start when it never answered)
 * is NOT ADVANCING. Only then may a lone other endpoint decide a bookkeeping question, or seed the reference when no
 * other source exists. An advancing primary is never timed out (A-R8-2B). Risk reduction never waits on it.
 */
export const PRIMARY_STALL_MS = 20_000;
/** W69 round 9: how long an exit read waits for a primary not known to be down once another endpoint has answered. */
export const PRIMARY_GRACE_MS = 150;
/**
 * W69 round 10: the SLOWEST the chain is assumed to advance (one slot per second; mainnet runs ~400 ms), used only as a
 * lower bound: a primary whose slot is below a trusted slot plus this advance since (less PLAUSIBLE_LEAD) is BEHIND.
 */
export const PRIMARY_BEHIND_MS_PER_SLOT = 1_000;

const desc = (a, b) => (a > b ? -1 : a < b ? 1 : 0);
/** A signature status's outcome: "ok" or its exact error. Two claims agree only on the same outcome AND slot. */
const outcomeKey = (err) => (err === null || err === undefined ? "ok" : JSON.stringify(err));

/**
 * W69 round 9: the trust rule over every multi-endpoint answer. Rounds 5-8 shared one assumption: exit SAFETY had to come
 * from agreement between RPC answers, so every round traded a safety hole for a liveness hole. Safety now comes from the
 * transaction itself (every sell asserts on chain the balance it was sized from: tokenBalanceAssertIx), so this rule only
 * has to keep floors and bookkeeping sane. Per kind ("slot", "height:confirmed", "height:finalized"):
 *   reference: the primary's newest value, or the value two other endpoints have both reached (the second highest of
 *     their newest values: one wrong endpoint can never raise it), whichever is higher; with neither, and a primary not
 *     advancing for PRIMARY_STALL_MS, the lone other endpoint's value. Never falls.
 *   ceiling: reference + PLAUSIBLE_LEAD + (ms since the reference rose) / CHAIN_MS_PER_SLOT.
 *   plausible (strict, for anything LATCHED or a bookkeeping decision): the primary, or at or below the ceiling.
 *   usable (for SENDING an exit only): plausible, or nothing trusted exists yet, or the primary is not advancing.
 *     Never latched, never persisted: a sell is safe whatever it was sized or signed from (tokenBalanceAssertIx).
 */
export function createPrimaryAnchors({ nowFn = () => Date.now() } = {}) {
  const now = () => {
    const n = Number(nowFn());
    return Number.isFinite(n) ? n : 0;
  };
  let primaryRiseMs = now();
  const seen = new Map(); // kind -> Map(endpoint -> newest value)
  const risenAt = new Map(); // kind -> Map(endpoint -> when its newest value was first seen)
  const refs = new Map(); // kind -> { value, sinceMs, source }
  const seeds = new Map(); // kind -> { upper: { value, atMs }, lower: { value, atMs } } (W69 round 10: durable)
  const since = (atMs, msPerSlot) => BigInt(Math.floor(Math.max(0, now() - atMs) / msPerSlot));
  /**
   * W69 round 10 (A-R9-1 1A/1B): the primary is BEHIND when its newest slot is below where the chain provably is: a
   * trusted slot (the reference, or a durable landed slot seeded at start) plus the slowest the chain advances since
   * (PRIMARY_BEHIND_MS_PER_SLOT), less PLAUSIBLE_LEAD. A primary frozen before a restart is behind at once.
   */
  function lowerBound(kind) {
    const r = refs.get(kind);
    const s = seeds.get(kind)?.lower;
    const lines = [r && r.value + since(r.sinceMs, PRIMARY_BEHIND_MS_PER_SLOT), s && s.value + since(s.atMs, PRIMARY_BEHIND_MS_PER_SLOT)];
    const best = maxSlot(...lines);
    return best === null ? null : best - PLAUSIBLE_LEAD;
  }
  const primaryBehind = () => {
    const p = seen.get("slot")?.get(0);
    if (p === undefined) return false;
    const lb = lowerBound("slot");
    return lb !== null && p < lb;
  };
  const primaryStalled = () => now() - primaryRiseMs >= PRIMARY_STALL_MS || primaryBehind();
  function candidate(kind) {
    const m = seen.get(kind);
    if (!m) return null;
    const primary = m.get(0) ?? null;
    const others = [...m].filter(([e]) => e !== 0).map(([, v]) => v).sort(desc);
    const pair = others.length >= 2 ? others[1] : null;
    if (primary !== null || pair !== null) {
      const value = maxSlot(primary, pair);
      return { value, source: value === primary ? "primary" : "pair" };
    }
    return null; // W69 round 10: a lone value is never latched (transientLone)
  }
  function reference(kind) {
    const c = candidate(kind);
    const cur = refs.get(kind);
    if (c && (!cur || c.value > cur.value)) refs.set(kind, { value: c.value, sinceMs: now(), source: c.source });
    return refs.get(kind) ?? null;
  }
  /**
   * W69 round 10 (A-R9-1 v): with the primary stalled or behind, the ONE other endpoint whose value rose within
   * PRIMARY_STALL_MS stands in for it, for this answer only: never latched (no reference, floor or signing margin moves
   * on it), so a lone wrong value is forgotten as soon as the primary advances or a second endpoint answers.
   */
  function transientLone(kind) {
    if (!primaryStalled()) return null;
    const m = seen.get(kind);
    const at = risenAt.get(kind);
    if (!m || !at) return null;
    const active = [...m].filter(([e]) => e !== 0 && now() - (at.get(e) ?? -Infinity) < PRIMARY_STALL_MS);
    return active.length === 1 ? { value: active[0][1], atMs: at.get(active[0][0]) } : null;
  }
  const ceiling = (kind) => {
    const r = reference(kind);
    const s = seeds.get(kind)?.upper;
    return maxSlot(r && r.value + PLAUSIBLE_LEAD + since(r.sinceMs, CHAIN_MS_PER_SLOT), s && s.value + PLAUSIBLE_LEAD + since(s.atMs, CHAIN_MS_PER_SLOT));
  };
  const plausible = (kind, value, endpoint) => {
    if (endpoint === 0) return true;
    const c = ceiling(kind);
    return typeof value === "bigint" && c !== null && value <= c;
  };
  return {
    /** Endpoint `endpoint` reported `value` (its newest only rises); the reference is recomputed. */
    observe(kind, value, endpoint = 0) {
      if (typeof value !== "bigint" || !Number.isInteger(endpoint) || endpoint < 0) return;
      let m = seen.get(kind);
      if (!m) seen.set(kind, (m = new Map()));
      let at = risenAt.get(kind);
      if (!at) risenAt.set(kind, (at = new Map()));
      const prev = m.get(endpoint);
      if (prev === undefined || value > prev) {
        m.set(endpoint, value);
        at.set(endpoint, now());
        // W69 round 10 (A-R9-1 v): only a RISE counts. A primary's first answer (a restart onto a frozen primary, or one
        // dead since start coming back frozen) never restarts PRIMARY_STALL_MS.
        if (endpoint === 0 && prev !== undefined) primaryRiseMs = now();
      }
      reference(kind);
    },
    /**
     * W69 round 10: a durable trusted value (a slot this bot saw one of its own transactions land at, `atMs` when that
     * was recorded) seeds the bounds at start: the ceiling (value + PLAUSIBLE_LEAD + the fastest advance since) and the
     * lower bound that tells a frozen primary. Never a reference: it moves no floor.
     */
    seed(kind, value, atMs) {
      const t = Number(atMs);
      if (typeof value !== "bigint" || !Number.isFinite(t)) return;
      const cur = seeds.get(kind) ?? { upper: null, lower: null };
      // keep the highest line of each rate (value - atMs / rate is what orders two lines of one rate)
      const higher = (a, rate) => !a || Number(value) - t / rate > Number(a.value) - a.atMs / rate;
      if (higher(cur.upper, CHAIN_MS_PER_SLOT)) cur.upper = { value, atMs: t };
      if (higher(cur.lower, PRIMARY_BEHIND_MS_PER_SLOT)) cur.lower = { value, atMs: t };
      seeds.set(kind, cur);
    },
    ceiling,
    /** Strict: the primary, or at or below the ceiling. Anything LATCHED (floors, the signing margin) needs this. */
    plausible,
    /** For one decision (never latched): plausible, or at or below the transient lone stand-in's line. */
    plausibleNow(kind, value, endpoint) {
      if (plausible(kind, value, endpoint)) return true;
      const lone = transientLone(kind);
      return typeof value === "bigint" && lone !== null && value <= lone.value + PLAUSIBLE_LEAD + since(lone.atMs, CHAIN_MS_PER_SLOT);
    },
    usable(kind, value, endpoint) {
      if (endpoint === 0) return true;
      if (typeof value !== "bigint") return false;
      const c = ceiling(kind);
      return c === null || value <= c || primaryStalled();
    },
    /** The primary has not advanced (any kind) for PRIMARY_STALL_MS (since start when it never rose), or it is behind. */
    primaryStalled,
    primaryBehind,
    snapshot() {
      const out = {};
      for (const kind of ["slot", "height:confirmed", "height:finalized"]) {
        const r = reference(kind);
        const c = ceiling(kind);
        out[kind] = r || c !== null ? { value: r ? r.value.toString() : null, source: r ? r.source : "seed", sinceMs: r ? r.sinceMs : null, ceiling: c === null ? null : c.toString() } : null;
      }
      return { ...out, primaryStalled: primaryStalled(), primaryBehind: primaryBehind() };
    },
  };
}

/**
 * W69 round 5 / round 9: the multi-endpoint reader. Every request goes to EVERY configured endpoint at once (at most 4),
 * so a down, hung or lagging endpoint never costs a sequential timeout. An endpoint whose genesis is not verified mainnet
 * (`verified[i] !== true`, when a `verified` array is given) is never asked. A -32016 answer ("minimum context slot not
 * reached") carries the endpoint's current slot, which feeds the reference (A-R8-1B).
 *   call(method, params, { minSlot, accept, key }): an answer that EXITS may act on. It qualifies with a context slot, at
 *     or past `minSlot`, usable (createPrimaryAnchors) and `accept(result)`. The primary's qualifying answer wins; once the
 *     primary has failed, answered unusably, is known down, or PRIMARY_GRACE_MS passed after another endpoint qualified,
 *     the first answer two other endpoints agree on (`key`) wins, else (all settled) the first qualifying one. None =
 *     SLOT_NOT_REACHED with `.lagging`. Returns { result, contextSlot, endpoint, anchored }.
 *   corroborate(method, params, { minSlot, accept, key }): an answer BOOKKEEPING may close or move a position on. Same
 *     qualification but strictly plausible; decided by the primary, or by two other endpoints agreeing on `key`, or (all
 *     settled, primary not advancing for PRIMARY_STALL_MS) by the only qualifying answer. Else { ok: false, lagging }.
 *   ask(i, method, params): one endpoint, result or a coded error.
 * Read-only; never sends.
 */
export function createSlotGatedReader({
  rpcUrls,
  redactedUrls = null,
  fetchImpl,
  timeoutMs = 2_000,
  anchors = createPrimaryAnchors(),
  verified = null,
  primaryGraceMs = PRIMARY_GRACE_MS,
  health = rpcUrls.map(() => null),
}) {
  const safe = rpcUrls.map((u, i) => redactedUrls?.[i] ?? redactUrlSafe(u));
  const n = rpcUrls.length;
  // health[i]: true = its last request was answered; false = it failed in transport / envelope, or (the primary) missed
  // PRIMARY_GRACE_MS, until its next answer. Shared by every reader over the same endpoints.
  const eligible = (i) => !verified || verified[i] === true;
  const coded = (code, extra = {}) => Object.assign(new Error(code), { code, ...extra });
  let id = 0;
  async function ask(i, method, params, { unverified = false } = {}) {
    if (!unverified && !eligible(i)) throw coded(verified?.[i] === false ? "NOT_MAINNET" : "UNVERIFIED");
    const reqId = ++id;
    let body;
    try {
      const res = await fetchImpl(rpcUrls[i], {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json" },
        redirect: "error",
        signal: AbortSignal.timeout(timeoutMs),
        body: JSON.stringify({ jsonrpc: "2.0", id: reqId, method, params }),
      });
      if (!res?.ok) throw coded(`HTTP_${res?.status ?? "ERR"}`);
      const text = await res.text();
      if (typeof text !== "string" || text.length > 2_000_000) throw coded("OVERSIZED");
      body = parseJsonExact(text);
      if (!body || body.jsonrpc !== "2.0" || String(body.id) !== String(reqId)) throw coded("MALFORMED");
    } catch (err) {
      health[i] = false;
      throw typeof err?.code === "string" && /^[A-Z0-9_]{2,24}$/.test(err.code) ? err : coded("UNREACHABLE");
    }
    health[i] = true;
    if (body.error) {
      const contextSlot = exactSlot(body.error?.data?.contextSlot);
      anchors.observe("slot", contextSlot, i); // -32016 still tells us where the endpoint is (A-R8-1B)
      throw coded(`RPC_${exactSlot(Math.abs(Number(body.error.code))) ?? "ERROR"}`, { contextSlot });
    }
    anchors.observe("slot", exactSlot(body.result?.context?.slot), i);
    return body.result;
  }
  const reasonOf = (err) => (typeof err?.code === "string" ? err.code.slice(0, 24) : "UNREACHABLE");
  function judge(i, out, { minSlot, accept, strict }) {
    const row = (reason, slot = null) => ({ endpoint: i, ok: false, reason, slot: slot === null ? null : slot.toString() });
    if (!out.ok) return row(reasonOf(out.err), out.err?.contextSlot ?? null);
    const contextSlot = exactSlot(out.result?.context?.slot);
    if (contextSlot === null) return row("NO_CONTEXT_SLOT");
    const anchored = anchors.plausible("slot", contextSlot, i); // latchable (raises the blockhash floor)
    // W69 round 10: a decision may also rest on the transient lone stand-in for a stalled / behind primary
    const trusted = anchored || anchors.plausibleNow("slot", contextSlot, i);
    if (!trusted && (strict || !anchors.usable("slot", contextSlot, i))) return row("IMPLAUSIBLE", contextSlot);
    if (minSlot !== null && minSlot !== undefined && contextSlot < minSlot) return row("BEHIND", contextSlot);
    if (typeof accept === "function" && !accept(out.result, i)) return row("MALFORMED", contextSlot);
    return { endpoint: i, ok: true, result: out.result, contextSlot, anchored };
  }
  /**
   * Hedged fan-out. The primary is asked first; every other endpoint is asked at once when the primary is known down,
   * not advancing or not verified, as soon as it has answered without the call being decided, or PRIMARY_GRACE_MS after
   * it was asked. So a healthy primary costs one request, and a down one costs no wait. `decide(outs, ctx)` runs after
   * each answer (undefined = keep waiting); `fail` once everything asked has answered undecided.
   */
  function fanout(method, params, opts, decide, fail) {
    return new Promise((resolve, reject) => {
      const outs = new Array(n).fill(undefined);
      const arrival = [];
      let done = false;
      let timer = null;
      let othersAsked = n === 1;
      const ctx = { arrival, hedged: false, othersAsked: () => othersAsked };
      const end = (fn) => {
        if (done) return;
        done = true;
        if (timer) clearTimeout(timer);
        fn();
      };
      const askOthers = () => {
        if (othersAsked || done) return;
        othersAsked = true;
        if (timer) clearTimeout(timer);
        timer = null;
        for (let i = 1; i < n; i++) start(i);
      };
      const step = () => {
        if (done) return;
        let d;
        try {
          d = decide(outs, ctx);
        } catch (err) {
          end(() => reject(err));
          return;
        }
        if (d !== undefined) end(() => resolve(d));
        else if (!othersAsked && outs[0] !== undefined) askOthers();
        else if (othersAsked && outs.every((o) => o !== undefined)) end(() => fail(outs, resolve, reject));
      };
      function start(i) {
        ask(i, method, params)
          .then((result) => ({ ok: true, result }), (err) => ({ ok: false, err }))
          .then((out) => {
            try {
              outs[i] = judge(i, out, opts);
            } catch {
              outs[i] = { endpoint: i, ok: false, reason: "MALFORMED", slot: null }; // a throwing accept() is not an answer
            }
            arrival.push(i);
            step();
          });
      }
      start(0);
      if (!othersAsked) {
        if (health[0] === false || !eligible(0) || anchors.primaryStalled()) askOthers();
        else {
          timer = setTimeout(() => {
            timer = null;
            ctx.hedged = true;
            if (outs[0] === undefined) health[0] = false; // slow: the next calls ask everyone at once until it answers
            askOthers();
            step();
          }, primaryGraceMs);
          timer.unref?.();
        }
      }
    });
  }
  /** The first answer, among other endpoints' qualifying ones (arrival order), that a second endpoint agrees with. */
  function agreed(outs, ctx, key) {
    if (typeof key !== "function") return null;
    const groups = new Map();
    for (const i of ctx.arrival) {
      const o = outs[i];
      if (i === 0 || !o?.ok) continue;
      let k;
      try {
        k = key(o.result);
      } catch {
        k = null;
      }
      if (k === null || k === undefined) continue;
      const g = groups.get(k) ?? [];
      g.push(o);
      groups.set(k, g);
      if (g.length >= 2) return g;
    }
    return null;
  }
  const notReached = (minSlot, outs) => Object.assign(new LiveExecutionRefusal("SLOT_NOT_REACHED", `no RPC answered at or past slot ${minSlot ?? "?"}`), {
    minSlot: minSlot === null || minSlot === undefined ? null : minSlot.toString(),
    lagging: outs.filter((o) => o && !o.ok).map((o) => ({ endpoint: safe[o.endpoint], slot: o.slot, reason: o.reason })),
  });
  function call(method, params, { minSlot = null, accept = null, key = null } = {}) {
    return fanout(method, params, { minSlot, accept, strict: false }, (outs, ctx) => {
      const p = outs[0];
      // a primary that is not advancing loses its preference (its answers are stale): it is the fallback only
      const preferPrimary = !anchors.primaryStalled();
      if (p?.ok && preferPrimary) return p;
      // a primary not known to be down gets PRIMARY_GRACE_MS before another endpoint's answer is taken over it
      if (preferPrimary && p === undefined && health[0] !== false && !ctx.hedged) return undefined;
      const firstOther = ctx.arrival.find((i) => i !== 0 && outs[i]?.ok);
      const pair = agreed(outs, ctx, key);
      if (pair) return pair[0];
      const othersSettled = ctx.othersAsked() && outs.every((o, i) => i === 0 || o !== undefined);
      if (firstOther !== undefined && (othersSettled || typeof key !== "function")) return outs[firstOther];
      if (othersSettled && p?.ok) return p;
      return undefined;
    }, (outs, resolve, reject) => {
      const firstOther = outs.find((o, i) => i !== 0 && o?.ok) ?? (outs[0]?.ok ? outs[0] : null);
      if (firstOther) resolve(firstOther);
      else reject(notReached(minSlot, outs));
    });
  }
  function corroborate(method, params, { minSlot = null, accept = null, key = null } = {}) {
    return fanout(method, params, { minSlot, accept, strict: true }, (outs, ctx) => {
      const p = outs[0];
      if (p?.ok) return { ...p, corroboration: "primary" };
      // bookkeeping waits PRIMARY_GRACE_MS for a primary that may answer; after that two agreeing endpoints decide
      if (p === undefined && health[0] !== false && !ctx.hedged) return undefined;
      const pair = agreed(outs, ctx, key);
      if (pair) return { ...pair[0], contextSlot: pair.reduce((m, o) => (o.contextSlot < m ? o.contextSlot : m), pair[0].contextSlot), corroboration: "pair" };
      return undefined;
    }, (outs, resolve) => {
      const quals = outs.filter((o, i) => i !== 0 && o?.ok);
      if (quals.length === 1 && anchors.primaryStalled()) {
        resolve({ ...quals[0], corroboration: "lone_primary_stalled" });
        return;
      }
      const lagging = outs.filter((o) => o && !o.ok).map((o) => ({ endpoint: safe[o.endpoint], slot: o.slot, reason: o.reason }));
      for (const o of quals) lagging.push({ endpoint: safe[o.endpoint], slot: o.contextSlot.toString(), reason: "UNCORROBORATED" });
      resolve({ ok: false, minSlot: minSlot === null ? null : minSlot.toString(), lagging });
    });
  }
  return {
    call,
    corroborate,
    ask,
    reasonOf,
    anchors,
    size: n,
    redactedUrls: safe,
    eligible,
    health: () => health.map((h, i) => ({ endpoint: safe[i], verified: verified ? verified[i] : true, answering: h })),
  };
}

const CONFIRMED_STATUSES = new Set(["confirmed", "finalized"]);

/**
 * W69 round 6 / round 9: every RPC call that decides whether an exit can proceed, served across ALL configured endpoints
 * (the shared client stays pinned to whichever endpoint last answered). Same return shapes as the shared client.
 *   getLatestBlockhash (signing; use): the floor is max(newest landed slot, newest ANCHORED blockhash context slot); the
 *     answer must leave DEFAULT_MIN_BLOCK_HEIGHT_MARGIN blocks above the highest plausible height and, from another
 *     endpoint, a usable last valid height. Only an anchored answer raises the floor.
 *   getSignatureStatuses (bookkeeping): every endpoint at once. The primary's confirmed / finalized status is taken.
 *     Another endpoint's is taken only at a plausible slot and when it is not contradicted (the primary at or past that
 *     slot without that same outcome at that same slot) and either a second endpoint claims the SAME outcome at the SAME
 *     slot, or it is the only claim and the primary is not advancing. Conflicting claims decide nothing (A-R8-2A/2B/2C).
 *   getBlockHeight(commitment): every endpoint at once, anchored per commitment (confirmed and finalized never mix).
 *     heightSeen (the signing margin) latches the highest plausible confirmed height. The value returned is the primary's,
 *     the pair value, or (primary not advancing) the lone plausible one; for signing only (not finalized), with none of
 *     those, the lowest usable answer (never latched).
 *   getBalance: gated at the newest landed slot; when no endpoint reached it, the newest answer of any endpoint (the
 *     wallet balance only picks the tip and the gas floor; the simulation is what refuses an unaffordable spend).
 *   simulateTransaction: with opts.minContextSlot, gated at that slot.
 */
export function createExitSafeRpc({ baseRpc, gated, slowGated = gated, landedFloor = () => null, lastValidOf = () => null }) {
  const anchors = gated.anchors;
  let blockhashFloor = null;
  let heightSeen = null; // the highest PLAUSIBLE confirmed / processed block height any endpoint has reported
  const deniedUpTo = new Map(); // signature -> the highest primary context slot that answered it unknown
  let finalizedServed = null; // the highest finalized height this wrapper returned (what an expiry is judged against)
  const expiryAtRisk = (sig) => {
    if (finalizedServed === null) return false;
    const lastValid = exactSlot(lastValidOf(sig));
    return lastValid === null || finalizedServed > lastValid;
  };
  const stats = { claimsHeldPending: 0 };
  const raise = (slot) => {
    if (typeof slot === "bigint" && (blockhashFloor === null || slot > blockhashFloor)) blockhashFloor = slot;
  };
  const validBlockhash = (commitment) => (r, endpoint) => {
    const v = r?.value;
    const lastValid = exactSlot(v?.lastValidBlockHeight);
    if (!v || typeof v.blockhash !== "string" || !isValidPubkey(v.blockhash) || lastValid === null) return false;
    // another endpoint's blockhash can be at most one validity window past the usable height (else it would never expire)
    const born = lastValid > BLOCKHASH_VALIDITY_BLOCKS ? lastValid - BLOCKHASH_VALIDITY_BLOCKS : 0n;
    if (endpoint !== 0 && !anchors.usable(`height:${commitment}`, born, endpoint)) return false;
    return heightSeen === null || lastValid >= heightSeen + DEFAULT_MIN_BLOCK_HEIGHT_MARGIN;
  };
  async function readHeight(commitment) {
    const kind = `height:${commitment}`;
    const answers = await Promise.allSettled(Array.from({ length: gated.size }, (_x, e) => gated.ask(e, "getBlockHeight", [{ commitment }])));
    const heights = answers.map((a) => (a.status === "fulfilled" ? exactSlot(a.value) : null));
    heights.forEach((h, e) => anchors.observe(kind, h, e));
    const plausible = [];
    const usable = [];
    const failures = [];
    heights.forEach((h, e) => {
      if (h === null) failures.push(`${gated.redactedUrls[e]}: ${answers[e].status === "fulfilled" ? "MALFORMED" : gated.reasonOf(answers[e].reason)}`);
      else if (anchors.plausibleNow(kind, h, e)) plausible.push({ e, h, latch: anchors.plausible(kind, h, e) });
      else if (anchors.usable(kind, h, e)) usable.push(h);
      else failures.push(`${gated.redactedUrls[e]}: IMPLAUSIBLE`);
    });
    if (commitment !== "finalized") {
      // W69 round 10: only a strictly plausible height is latched; the transient lone stand-in decides, never latches
      for (const { h, latch } of plausible) if (latch && (heightSeen === null || h > heightSeen)) heightSeen = h;
    }
    const others = plausible.filter((x) => x.e !== 0).map((x) => x.h).sort(desc);
    const corroborated = maxSlot(heights[0], others[1] ?? null, anchors.primaryStalled() && others.length === 1 ? others[0] : null);
    if (corroborated !== null) return corroborated;
    if (commitment !== "finalized") {
      const lowest = [...others, ...usable].sort(desc).at(-1) ?? null; // signing only: the low side costs liveness, never safety
      if (lowest !== null) return lowest;
    }
    throw new Error(`All ${gated.size} meme RPC endpoint(s) failed for getBlockHeight (no corroborated height): ${failures.join(" | ")}`.slice(0, 600));
  }
  const heightInFlight = new Map(); // commitment -> the one height read in flight (the blockhash refresh and the cache share it)
  const heightOnce = (commitment) => {
    if (!heightInFlight.has(commitment)) {
      const p = readHeight(commitment).finally(() => heightInFlight.delete(commitment));
      heightInFlight.set(commitment, p);
    }
    return heightInFlight.get(commitment);
  };
  /**
   * W69 round 10 (A-R9-1 iii): the blockhash an EXIT attempt signs with, judged as getLatestBlockhash judges an answer
   * (valid, usable, DEFAULT_MIN_BLOCK_HEIGHT_MARGIN above the signing margin's height) and never latched. Hedged like
   * every exit read: an advancing primary that is up answers alone (one request, one round trip); otherwise (or when its
   * answer is unusable or was already tried) every endpoint is asked and the answer with the highest last valid height
   * not in `exclude` (blockhashes earlier attempts of this exit used: a wrong "freshest" answer is never repeated), else
   * the highest, wins, PRIMARY_GRACE_MS after the first usable one at most. Null = none (the caller signs from the cache).
   */
  function freshestBlockhash({ exclude = new Set(), commitment = "confirmed", graceMs = PRIMARY_GRACE_MS } = {}) {
    const floor = maxSlot(landedFloor(), blockhashFloor); // as getLatestBlockhash: an endpoint behind the floor is skipped
    const params = [{ commitment, ...(floor !== null ? { minContextSlot: Number(floor) } : {}) }];
    const judgeOne = (a, e) => {
      const ctx = exactSlot(a?.context?.slot);
      if (ctx === null || (floor !== null && ctx < floor) || !anchors.usable("slot", ctx, e)) return null;
      if (!validBlockhash(commitment)(a, e)) return null;
      return { blockhash: a.value.blockhash, lastValidBlockHeight: exactSlot(a.value.lastValidBlockHeight), contextSlot: ctx, endpoint: e };
    };
    return new Promise((resolve) => {
      const ok = [];
      let pending = 0;
      let done = false;
      let othersAsked = false;
      let timer = null;
      const best = () => {
        const sorted = [...ok].sort((x, y) => desc(x.lastValidBlockHeight, y.lastValidBlockHeight));
        return sorted.find((x) => !exclude.has(x.blockhash)) ?? sorted[0] ?? null;
      };
      const finish = () => {
        if (done) return;
        done = true;
        if (timer) clearTimeout(timer);
        resolve(best());
      };
      const askOthers = () => {
        if (othersAsked || done) return;
        othersAsked = true;
        if (timer) clearTimeout(timer);
        timer = null;
        for (let e = 1; e < gated.size; e++) ask(e);
        if (pending === 0) finish();
      };
      function ask(e) {
        pending += 1;
        gated.ask(e, "getLatestBlockhash", params).then((a) => judgeOne(a, e), () => null).then((got) => {
          pending -= 1;
          if (done) return;
          if (got) ok.push(got);
          const primaryWins = e === 0 && got && !exclude.has(got.blockhash) && !anchors.primaryStalled();
          if (primaryWins && !othersAsked) return finish();
          if (e === 0 && !othersAsked) return askOthers();
          if (pending === 0) return finish();
          if (got && !timer) {
            timer = setTimeout(finish, graceMs);
            timer.unref?.();
          }
        });
      }
      ask(0);
      // a primary known down (its last request failed), not verified or not advancing: everyone at once, no wait
      if (gated.size > 1 && (anchors.primaryStalled() || !gated.eligible(0) || gated.health()[0]?.answering === false)) askOthers();
      else if (gated.size > 1) {
        timer = setTimeout(() => {
          timer = null;
          askOthers();
        }, graceMs);
        timer.unref?.();
      }
    });
  }
  return {
    ...baseRpc,
    blockhashFloor: () => blockhashFloor,
    heightSeen: () => heightSeen,
    freshestBlockhash,
    exitStats: () => ({ ...stats }),
    anchors,
    async getLatestBlockhash(commitment = "confirmed") {
      try {
        await heightOnce(commitment); // W69 round 8: judge the blockhash against the current height, never against none
      } catch {
        // no height this time: judged against the last plausible one (the cache keeps refusing an expired pair)
      }
      const floor = maxSlot(landedFloor(), blockhashFloor);
      const params = [{ commitment, ...(floor !== null ? { minContextSlot: Number(floor) } : {}) }];
      const got = await gated.call("getLatestBlockhash", params, { minSlot: floor, accept: validBlockhash(commitment), key: (r) => r?.value?.blockhash ?? null });
      if (got.anchored) raise(got.contextSlot);
      return { blockhash: got.result.value.blockhash, lastValidBlockHeight: exactSlot(got.result.value.lastValidBlockHeight), contextSlot: got.contextSlot };
    },
    async getSignatureStatuses(signatures, { searchTransactionHistory = true } = {}) {
      if (!Array.isArray(signatures) || signatures.length > 256) throw new RangeError("getSignatureStatuses takes at most 256 signatures");
      const sigs = signatures.map(String);
      if (!sigs.length) return { context: {}, value: [] };
      const failures = [];
      const answers = await Promise.all(Array.from({ length: gated.size }, async (_x, e) => {
        try {
          const result = await gated.ask(e, "getSignatureStatuses", [sigs, { searchTransactionHistory }]);
          if (!Array.isArray(result?.value) || result.value.length !== sigs.length) throw Object.assign(new Error("shape"), { code: "MALFORMED" });
          return result;
        } catch (err) {
          failures.push(`${gated.redactedUrls[e]}: ${gated.reasonOf(err)}`);
          return null;
        }
      }));
      const primary = answers[0];
      const primarySlot = primary ? exactSlot(primary.context?.slot) : null;
      const merged = sigs.map((_s, i) => {
        const st = primary?.value[i];
        return st && typeof st === "object" ? st : null;
      });
      // W69 round 10: the primary answering "unknown" at context slot S denies any landing at or before S, and keeps
      // denying it while the primary is down (restores round 8's contradiction when only the primary saw that slot)
      if (primarySlot !== null) {
        sigs.forEach((sig, i) => {
          if (merged[i] === null && (deniedUpTo.get(sig) ?? -1n) < primarySlot) deniedUpTo.set(sig, primarySlot);
        });
        while (deniedUpTo.size > 4_096) deniedUpTo.delete(deniedUpTo.keys().next().value);
      }
      sigs.forEach((sig, i) => {
        const pst = merged[i];
        if (CONFIRMED_STATUSES.has(pst?.confirmationStatus)) return; // the primary decided it
        const claims = [];
        answers.forEach((r, e) => {
          const st = e === 0 ? null : r?.value[i];
          if (!st || typeof st !== "object") return;
          if (!CONFIRMED_STATUSES.has(st.confirmationStatus)) {
            if (merged[i] === null) merged[i] = st; // shown, never final
            return;
          }
          // W69 round 10 (A-R9-1 iv): a landing claim is judged by ITS OWN slot (the endpoint's context slot runs on past
          // it, and with a stale reference that alone made an honest claim implausible), against the transient stand-in
          // too when the primary is stalled or behind
          const slot = exactSlot(st.slot);
          if (slot === null || !anchors.plausibleNow("slot", slot, e)) return;
          claims.push({ st, slot, key: `${slot}|${outcomeKey(st.err)}` });
        });
        // the primary at or past the claimed slot, without that outcome at that slot, contradicts the claim
        const contradicted = (c) => (c.slot <= (deniedUpTo.get(sig) ?? -1n))
          || (primary !== null && primarySlot !== null && primarySlot >= c.slot
            && !(pst && exactSlot(pst.slot) === c.slot && outcomeKey(pst.err) === outcomeKey(c.st.err)));
        const standing = claims.filter((c) => !contradicted(c));
        const groups = new Map();
        for (const c of standing) groups.set(c.key, [...(groups.get(c.key) ?? []), c]);
        const pairs = [...groups.values()].filter((g) => g.length >= 2);
        if (pairs.length === 1) merged[i] = pairs[0][0].st;
        else if (!pairs.length && standing.length === 1 && claims.length === 1 && anchors.primaryStalled()) merged[i] = standing[0].st;
        else if (standing.length && merged[i] === null && expiryAtRisk(sig)) {
          // W69 round 10 (A-R9-1 iv): an uncontradicted landing claim that does not decide is never "unknown" when the
          // finalized height already served would expire the transaction: shown as processed, so the journal keeps it
          // pending and NEVER marks it EXPIRED (a landed buy marked expired is a position abandoned with its tokens).
          // Otherwise it stays unknown (the Jito bundle status may still settle it). Exits never wait on it.
          merged[i] = { ...standing[0].st, confirmationStatus: "processed", uncorroborated: true };
          stats.claimsHeldPending += 1;
        }
      });
      const context = primary ? (primary.context && typeof primary.context === "object" ? primary.context : {}) : answers.find(Boolean)?.context ?? (answers.some(Boolean) ? {} : null);
      if (context === null) throw new Error(`All ${gated.size} meme RPC endpoint(s) failed for getSignatureStatuses: ${failures.join(" | ")}`.slice(0, 600));
      return { context, value: merged };
    },
    getBlockHeight: async (commitment = "confirmed") => {
      const h = await heightOnce(commitment);
      if (commitment === "finalized" && (finalizedServed === null || h > finalizedServed)) finalizedServed = h;
      return h;
    },
    async getBalance(pubkey, commitment = "confirmed") {
      const floor = landedFloor();
      const accept = (r) => exactSlot(r?.value) !== null;
      const key = (r) => String(r?.value);
      const params = (min) => [String(pubkey), { commitment, ...(min !== null ? { minContextSlot: Number(min) } : {}) }];
      let got;
      try {
        got = await gated.call("getBalance", params(floor), { minSlot: floor, accept, key });
      } catch (err) {
        if (floor === null) throw err;
        got = await gated.call("getBalance", params(null), { accept, key }); // A-R8-1A / 1B: never wedged on the floor
      }
      return { lamports: exactSlot(got.result.value), contextSlot: got.contextSlot };
    },
    async simulateTransaction(base64, opts) {
      const floor = exactSlot(opts?.minContextSlot);
      if (floor === null) return baseRpc.simulateTransaction(base64, opts);
      const { result } = await slowGated.call("simulateTransaction", [String(base64), opts], {
        minSlot: floor,
        accept: (r) => Boolean(r?.value && typeof r.value === "object"),
        key: (r) => JSON.stringify([r?.value?.err ?? null, r?.value?.accounts ?? null]),
      });
      return result;
    },
  };
}

/**
 * W69 round 6: the blockhash source the executor signs from. The shared cache's block height only moves when its own
 * refresh runs, so for up to its max age it can vouch for a pair a healthy endpoint has already shown expired. Here the
 * current height is never below `heightSeen()` (the highest plausible height any endpoint reported): that only shortens
 * the margin, and a pair at or past its last valid height reads BLOCKHASH_EXPIRED, which makes the executor refresh
 * before it signs. W69 round 8 (A-R7-1b): so does a pair with fewer than `margin` blocks left (the executor's own
 * signing margin): read ok, the executor would refuse BLOCKHASH_EXPIRY_MARGIN without refreshing, for up to the cache's
 * max age, while another endpoint already serves a fresher blockhash.
 */
export function heightFlooredBlockhashSource(source, heightSeen, { margin = DEFAULT_MIN_BLOCK_HEIGHT_MARGIN } = {}) {
  return {
    refreshBlockhash: (...args) => source.refreshBlockhash(...args),
    getBlockhash(opts) {
      const bh = source.getBlockhash(opts);
      if (!bh?.ok) return bh;
      const seen = heightSeen();
      const cached = exactSlot(bh.currentBlockHeight);
      const lastValid = exactSlot(bh.lastValidBlockHeight);
      if (cached === null || lastValid === null) return { ok: false, reason: "BLOCKHASH_MALFORMED", ageMs: bh.ageMs };
      const current = seen !== null && seen > cached ? seen : cached;
      if (current > lastValid) return { ok: false, reason: "BLOCKHASH_EXPIRED", ageMs: bh.ageMs };
      if (lastValid - current < BigInt(margin)) return { ok: false, reason: "BLOCKHASH_EXPIRY_MARGIN", ageMs: bh.ageMs };
      return current === cached ? bh : { ...bh, currentBlockHeight: current };
    },
  };
}

function redactUrlSafe(u) {
  try {
    const url = new URL(u);
    return `${url.protocol}//${url.host}/[redacted]`;
  } catch {
    return "[redacted URL]";
  }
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
 * W69 round 9: the signed transaction must carry exactly ONE balance assertion (tokenBalanceAssertIx), on this
 * position's token account and mint, for exactly the base the sell was sized from (`plan.meta.baseUnits`), and the sell
 * may not exceed that base. The summary records the base and the planned units: the journal then holds, for every sell
 * attempt ever signed, what its request sells, and a replacement reuses it.
 */
export function memeExitGuard({ payer, tokenAta, mint }) {
  return ({ addresses, pre, post, signed, plan }) => {
    const iPayer = addresses.indexOf(payer);
    const iAta = addresses.indexOf(tokenAta);
    if (iPayer < 0 || iAta < 0 || !pre[iPayer] || !post[iPayer]) return { ok: false, reason: "GUARD_ACCOUNTS_MISSING" };
    const tipLamports = plan?.expectedTip?.lamports;
    if (typeof tipLamports !== "bigint" || tipLamports < 0n) return { ok: false, reason: "GUARD_TIP_MISSING" };
    const base = plan?.meta?.baseUnits;
    const asserts = signed?.analysis?.balanceAsserts ?? [];
    if (typeof base !== "bigint" || asserts.length !== 1 || asserts[0].account !== tokenAta || asserts[0].mint !== mint
      || asserts[0].minUnits !== base || typeof plan.meta.amountUnits !== "bigint" || plan.meta.amountUnits > base) {
      return { ok: false, reason: "EXIT_BALANCE_ASSERT_MISSING" };
    }
    const fee = BASE_SIGNATURE_FEE_LAMPORTS + signed.analysis.priorityFeeLamports;
    const sold = tokenAmountOf(pre[iAta], { mint, owner: payer }) - tokenAmountOf(post[iAta], { mint, owner: payer });
    const net = post[iPayer].lamports - pre[iPayer].lamports;
    const floor = plan.meta.minOutAmount - tipLamports - fee;
    const summary = {
      soldUnits: sold.toString(),
      netLamports: net.toString(),
      floorLamports: floor.toString(),
      baseUnits: base.toString(),
      plannedUnits: plan.meta.amountUnits.toString(),
    };
    if (sold > plan.meta.amountUnits) return { ok: false, reason: "EXIT_SOLD_ABOVE_PLAN", summary };
    if (net < floor) return { ok: false, reason: "EXIT_PROCEEDS_BELOW_MIN_OUT", summary };
    return { ok: true, reason: "OK", summary };
  };
}

// -----------------------------------------------------------------------------
// Armed runtime
// -----------------------------------------------------------------------------

function memeRpcUrls(env) {
  const urls = parseHttpsEndpoints(env.MEME_JITO_RPC_URLS ?? "", "Solana RPC");
  if (urls.length > MAX_MEME_RPC_URLS) throw new Error(`at most ${MAX_MEME_RPC_URLS} Solana RPC endpoints (got ${urls.length})`);
  return urls;
}

function memeBlockEngineUrls(env) {
  return resolveBlockEngineUrls({ urls: env.MEME_JITO_BLOCK_ENGINE_URLS ?? "", regions: env.MEME_JITO_BLOCK_ENGINE_REGIONS ?? "" });
}

// -----------------------------------------------------------------------------
// Token-2022 mint extension policy (W62 C4)
// -----------------------------------------------------------------------------

const MINT_BASE_LEN = 82;
/** Base mint: mint_authority is a COption<Pubkey> at bytes 0..36 (u32 LE tag: 0 = None, 1 = Some, then 32 key bytes). */
const MINT_AUTHORITY_OFFSET = 0;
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
  // A live mint authority can inflate the supply under the position: read from chain here, never taken from the feed.
  const minter = buf.readUInt32LE(MINT_AUTHORITY_OFFSET);
  if (minter !== 0) return { ok: false, reason: minter === 1 ? "MINT_AUTHORITY_SET" : "MINT_AUTHORITY_INVALID" };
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
  return { tokenProgram: owner, decimals: mintDecimalsOf(snap.data) };
}

/** Base mint byte 44 (decimals, u8; identical under SPL Token and Token-2022), or null for anything shorter. */
const MINT_DECIMALS_OFFSET = 44;
export function mintDecimalsOf(data) {
  const buf = mintBytes(data);
  return buf !== null && buf.length >= MINT_BASE_LEN ? buf[MINT_DECIMALS_OFFSET] : null;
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
  entriesOffPaths = null,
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
    // W69 round 9: an endpoint is asked only once its genesis has been read as mainnet ("mainnet-verified"); one that could
    // not be read is re-checked every tick, one that answered another genesis is never asked and refuses the start.
    const verified = rpcUrls.map(() => (requireMainnetGenesis ? null : true));
    /**
     * W69 round 10 (A-R9-2): EVERY RPC path goes through this fetch: the shared client (`baseRpc`: unpinned account
     * reads such as the mint policy, lookup tables and pre-state, unpinned simulation, the start's genesis check) and the
     * confirmed-transaction reader (risk deltas, landed slots) included. A request to a configured endpoint whose genesis
     * is not verified mainnet (unread or another chain) is refused before it leaves, so it fails over like a down endpoint.
     */
    const verifiedFetch = (url, init) => {
      const i = rpcUrls.indexOf(String(url));
      if (i >= 0 && verified[i] !== true) {
        return Promise.reject(Object.assign(new Error(verified[i] === false ? "endpoint not mainnet" : "endpoint not verified"), { code: verified[i] === false ? "NOT_MAINNET" : "UNVERIFIED" }));
      }
      return fetchImpl(url, init);
    };
    const baseRpc = createLiveSolanaRpcClient({ rpcUrls, fetchImpl: verifiedFetch, nowFn });
    // W69 round 5: ONE slot-gated multi-RPC reader for every account read that decides anything. `slotFloor` is the
    // newest landed slot this process knows for any of its transactions: the executor's pre-state reads (the guard's
    // token and lamport balances) are refused below it and fail over to the next endpoint instead of trusting a
    // lagging one (the shared client stays on whichever endpoint last answered).
    // W69 round 8: one primary anchor shared by every multi-endpoint reader (createPrimaryAnchors: the trust rule)
    const anchors = createPrimaryAnchors({ nowFn });
    const health = rpcUrls.map(() => null); // one view of which endpoints answer, shared by both readers
    const gated = createSlotGatedReader({ rpcUrls, redactedUrls: baseRpc.redactedUrls, fetchImpl, timeoutMs: 2_000, anchors, verified, health });
    const genesisProblems = [];
    let genesisCheckAtMs = -Infinity;
    let started = false;
    const rpcStats = { lateNotMainnet: 0 };
    async function verifyGenesis() {
      genesisCheckAtMs = nowFn();
      const todo = verified.map((v, i) => (v === null ? i : -1)).filter((i) => i >= 0);
      const answers = await Promise.allSettled(todo.map((i) => gated.ask(i, "getGenesisHash", [], { unverified: true })));
      answers.forEach((g, k) => {
        if (g.status !== "fulfilled") return; // unreadable now: still unverified, never asked, re-checked later
        const i = todo[k];
        if (verified[i] !== null) return; // decided by a concurrent check
        verified[i] = g.value === SOLANA_MAINNET_GENESIS_HASH;
        if (verified[i]) return;
        const problem = `GENESIS_NOT_MAINNET: Solana RPC endpoint ${i + 1} (${gated.redactedUrls[i]}) is not mainnet-beta`;
        if (!started) {
          genesisProblems.push(problem);
          return;
        }
        // W69 round 10 (A-R9-2): a verdict after the start blocks the endpoint for good (verified[i] === false: every path
        // refuses it) and raises an alert; it never reaches the start's (already decided) problem list
        rpcStats.lateNotMainnet += 1;
        if (typeof onEvent === "function") {
          try {
            onEvent("LIVE_RPC_NOT_MAINNET", { endpoint: gated.redactedUrls[i], index: i, detail: problem });
          } catch {
            // an observer never breaks the runtime
          }
        }
      });
    }
    if (requireMainnetGenesis) await verifyGenesis();
    let slotFloor = null;
    const raiseFloor = (slot) => {
      if (typeof slot === "bigint" && (slotFloor === null || slot > slotFloor)) slotFloor = slot;
    };
    // W69 round 6: blockhash, block height, signature statuses, the wallet balance and slot-pinned simulation also decide
    // whether an exit can proceed, so they are served across every endpoint too (createExitSafeRpc).
    const exitSafe = createExitSafeRpc({
      baseRpc,
      gated,
      slowGated: createSlotGatedReader({ rpcUrls, redactedUrls: baseRpc.redactedUrls, fetchImpl, timeoutMs: 4_000, anchors, verified, health }),
      landedFloor: () => slotFloor,
      lastValidOf: (sig) => journal?.get(sig)?.lastValidBlockHeight ?? null,
    });
    const rpc = {
      ...exitSafe,
      async getMultipleAccounts(pubkeys, opts = { encoding: "base64", commitment: "processed" }) {
        const floor = maxSlot(slotFloor, exactSlot(opts?.minContextSlot));
        if (floor === null) return baseRpc.getMultipleAccounts(pubkeys, opts);
        if (!Array.isArray(pubkeys) || pubkeys.length > MAX_ACCOUNTS_PER_READ) throw new RangeError("getMultipleAccounts takes at most 100 keys");
        // W69 round 9 (A-R8-1D): with the primary out, the accounts two other endpoints agree on win over a lone answer
        const { result } = await gated.call("getMultipleAccounts", [pubkeys.map(String), { ...opts, minContextSlot: Number(floor) }], { minSlot: floor, key: (r) => JSON.stringify(r?.value ?? null) });
        return result;
      },
      // W69 (#818): the blockhash cache's head is confirmed by >= 2 distinct providers of MEME_JITO_RPC_URLS (endpoints
      // grouped by registrable domain, every request through verifiedFetch), HEAD_QUORUM_UNMET with fewer. Named here so
      // the cache never falls back to one endpoint's getLatestBlockhash if the spread above changes.
      fetchQuorumBlockhash: (commitment) => baseRpc.fetchQuorumBlockhash(commitment),
      // the start's genesis check is verifyGenesis' per-endpoint verdict (every endpoint that answered is mainnet, one that
      // is not refuses the start as GENESIS_NOT_MAINNET); a provider down at a reduce-only restart never blocks the exits
      async getGenesisHash() {
        if (!verified.includes(true)) throw new Error("GENESIS_UNVERIFIED: no Solana RPC endpoint read as mainnet-beta");
        return SOLANA_MAINNET_GENESIS_HASH;
      },
    };
    const blockEngine = createJitoBlockEngineClient({ urls: beUrls, fetchImpl, authUuid: env.MEME_JITO_AUTH_UUID ?? null, nowFn, ourSigner: signer.publicKey });
    const floor = env.MEME_JITO_MIN_SOL_BALANCE_LAMPORTS ? big(env.MEME_JITO_MIN_SOL_BALANCE_LAMPORTS, "MEME_JITO_MIN_SOL_BALANCE_LAMPORTS", { min: 1n }) : DEFAULT_SOL_GAS_FLOOR_LAMPORTS;
    const gas = createSolGasTelemetry({ rpc, pubkey: signer.publicKey, floorLamports: floor, nowFn });
    const cache = createBlockhashLeaderCache({ rpc, env: scannerEnv, commitment: "confirmed", nowFn });
    const halts = haltPaths ?? defaultHaltPaths({ stateDir });
    // W69 round 11 (A-R10-4): a superseded exit attempt that lands failed does not latch new entries
    const journal = withSupersededSellsUnlatched(createPreSendJournal({ dir: path.join(stateDir, "live_journal"), nowFn }));
    const ledger = createLivePositionLedger({ file: path.join(stateDir, "live_positions.json"), nowFn });
    for (const p of ledger.list()) raiseFloor(maxSlot(slotOf(p.lastLandedSlot), slotOf(p.entryLandedSlot)));
    const recoveredAtStart = recoverFromJournal(); // before the preflight: the start rule below reads the recovered ledger
    // W69 round 10 (A-R9-1 v): every slot this bot saw one of its own transactions land at (durable, in the journal) seeds
    // the slot bounds before the first RPC answer: a primary frozen before a restart is BEHIND at once (never preferred,
    // never the reference that makes honest endpoints implausible for minutes), and the ceiling allows the chain's advance
    // since that landing. Only bookkeeping-grade slots (judged when the landing was recorded); sim / pre-state slots never.
    for (const e of journal.list()) {
      if (e.meta?.bot !== "meme_jito_bot" || !DELTA_STATES.has(e.state)) continue;
      anchors.seed("slot", exactSlot((e.landed ?? e.failure)?.slot), e.updatedAtMs);
    }
    // the ledger's landed slots too, timed by its last write (never earlier than the landing was recorded: the lower bound
    // can only be low, never high)
    for (const p of ledger.list()) anchors.seed("slot", maxSlot(slotOf(p.lastLandedSlot), slotOf(p.entryLandedSlot)), Number(p.updatedAtMs));
    /**
     * W69 round 10 (A-R9-1 iii): an exit attempt signs with the freshest usable blockhash across endpoints
     * (exitSafe.freshestBlockhash), set here for exactly one executor.submit call; everything else signs from the cache.
     */
    let exitBlockhash = null;
    const exitOrCache = {
      refreshBlockhash: (...args) => cache.refreshBlockhash(...args),
      getBlockhash: (opts) => exitBlockhash ?? cache.getBlockhash(opts),
    };
    const signingBlockhash = heightFlooredBlockhashSource(exitOrCache, exitSafe.heightSeen);
    const pre = await runArmedNetworkPreflight({ rpc, blockEngine, gas, blockhashSource: signingBlockhash, haltPaths: halts, requireMainnetGenesis });
    if (genesisProblems.length) {
      pre.ok = false;
      pre.problems.push(...genesisProblems);
    }
    // W69 (#818): an entry signs only on a head two distinct providers confirm; fewer configured is a named refusal
    const providers = distinctSolRpcHosts(rpcUrls).size;
    if (providers < 2) {
      pre.ok = false;
      pre.problems.push(`MEME_JITO_NEEDS_TWO_RPC_HOSTS: ${providers} distinct Solana RPC provider(s) in MEME_JITO_RPC_URLS; set at least two`);
    }
    // REDUCE-ONLY START: with open or pending positions in the durable ledger, a start refused ONLY for a halt, the gas
    // floor, (W69 round 8, A-R7-1) a blockhash not fresh right now and / or (W69 round 9, A-R8-1A) a wallet balance no
    // endpoint could read still comes up, latched reduce-only for the life of the process, so the positions can be
    // exited: the executor refreshes the blockhash and the balance (across every endpoint) before every exit and never
    // signs without them. Every other refusal stands (a non-mainnet endpoint among them), and so does a halted,
    // under-funded, blockhash-less or balance-less start with a flat ledger.
    const exitable = (problem) => problem.startsWith("HALTED (") || problem.startsWith("GAS_BELOW_FLOOR: ")
      || problem.startsWith("BLOCKHASH_NOT_FRESH (") || problem === "BLOCKHASH_EXPIRY_MARGIN" || problem.startsWith("GAS_TELEMETRY_UNREAD")
      || problem.startsWith("MEME_JITO_NEEDS_TWO_RPC_HOSTS: ");
    const reduceOnlyStart = !pre.ok && pre.problems.every(exitable) && ledger.open().length > 0;
    if (!pre.ok && !reduceOnlyStart) throw refusal(pre.problems);
    started = true; // from here a non-mainnet verdict blocks its endpoint and alerts (verifyGenesis)
    /**
     * W69 round 12 (A-R11-1): the executor's verified tip accounts, as its pick saw them just before it builds. An entry
     * tips a random one (as before); an exit build replaces the pick with its own variant (pickExitVariant, keyed on the
     * blockhash it is handed), so no two attempts of a position on one blockhash ever sign identical bytes.
     */
    let executorTips = null;
    const pickTipAccount = (tips) => {
      executorTips = [...tips];
      return tips[crypto.randomInt(tips.length)];
    };
    /**
     * W69 round 12 (A-R11-1), defence in depth: variants whose signed bytes the executor still found journaled
     * (ALREADY_JOURNALED), per `${positionId}|${blockhash}`; the next attempt skips them. Bounded (oldest dropped).
     */
    const exitCollisions = new Map();
    function noteExitCollision(positionId, blockhash, key) {
      const k = `${positionId}|${blockhash}`;
      const set = exitCollisions.get(k) ?? new Set();
      set.add(key);
      exitCollisions.delete(k);
      exitCollisions.set(k, set);
      while (exitCollisions.size > 256) exitCollisions.delete(exitCollisions.keys().next().value);
    }
    /** The variant an exit attempt of `positionId` signs with on `blockhash` (pickExitVariant); null = none left. */
    function exitVariantFor(positionId, blockhash, journaled) {
      if (!executorTips?.length) return null;
      const used = usedExitVariants(journaled.filter((e) => e.recentBlockhash === blockhash));
      for (const k of exitCollisions.get(`${positionId}|${blockhash}`) ?? []) used.add(k);
      return pickExitVariant({ tips: executorTips, computeUnitLimit: cfg.computeUnitLimit, used, seed: `${positionId}|${blockhash}` });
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
      blockhashSource: signingBlockhash,
      tipAccounts: pre.tipAccounts,
      pickTipAccount,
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
      exitReplaceMs: Number(big(env.MEME_JITO_EXIT_REPLACE_MS ?? EXIT_REPLACE_AFTER_MS, "MEME_JITO_EXIT_REPLACE_MS", { min: 500n, max: 60_000n })),
      exitMaxInFlight: Number(big(env.MEME_JITO_EXIT_MAX_IN_FLIGHT ?? EXIT_MAX_IN_FLIGHT, "MEME_JITO_EXIT_MAX_IN_FLIGHT", { min: 1n, max: 32n })),
      reconcileMs: Math.max(250, Number.parseInt(env.MEME_JITO_LIVE_RECONCILE_MS ?? "1000", 10) || 1000),
      maxHoldCapMs: Math.max(1_000, Number.parseInt(env.MEME_JITO_LIVE_MAX_HOLD_MS ?? "1800000", 10) || 1_800_000),
      dailyLossCap: big(limits?.dailyLossCap ?? env.MEME_JITO_DAILY_LOSS_LAMPORTS ?? 1_000_000_000n, "MEME_JITO_DAILY_LOSS_LAMPORTS", { min: 1n }),
      maxDecisionAgeMs: env.MEME_JITO_LIVE_MAX_DECISION_AGE_MS === undefined ? null
        : Number(big(env.MEME_JITO_LIVE_MAX_DECISION_AGE_MS, "MEME_JITO_LIVE_MAX_DECISION_AGE_MS", { min: 1n, max: 600_000n })),
      // any value but unset / "" / "0" turns entries off (fail closed)
      entriesOffEnv: !["", "0"].includes(String(env.MEME_JITO_ENTRIES_OFF ?? "").trim()),
    };
    cfg.rollingLossCap = big(limits?.rollingLossCap ?? env.MEME_JITO_ROLLING_LOSS_LAMPORTS ?? cfg.dailyLossCap, "MEME_JITO_ROLLING_LOSS_LAMPORTS", { min: 1n });
    /** Lamports one buy or exit pays in fees besides the tip (base signature + CU limit x CU price), as the guards count them. */
    const txFeeLamports = BASE_SIGNATURE_FEE_LAMPORTS + (cfg.computeUnitLimit * cfg.microLamportsPerCu + 999_999n) / 1_000_000n;
    /** Everything the entry guard lets one buy spend: reserved alike for a new buy and for each buy whose delta is unread. */
    const entryReserve = (budget, tip) => budget + tip + txFeeLamports + ENTRY_RENT_ALLOWANCE_LAMPORTS;
    const risk = createLiveRiskLedger({ file: path.join(stateDir, LIVE_RISK_LEDGER_FILE), latchFile: path.join(stateDir, LIVE_LOSS_LATCH_FILE), nowFn });
    const readTx = createConfirmedTxReader({ rpcUrls, fetchImpl: verifiedFetch, timeoutMs: 2_000, anchors }); // A-R9-2: verified only
    const deltaRetryAt = new Map();
    const offPaths = entriesOffPaths ?? [path.join(stateDir, ENTRIES_OFF_FILE)];
    const entriesOff = () => cfg.entriesOffEnv || offPaths.some(present);
    /** Landed / failed meme bundles whose confirmed wallet delta is not in the risk ledger yet. */
    const unreadDeltas = () => journal.list().filter((e) => e.meta?.bot === "meme_jito_bot" && DELTA_STATES.has(e.state) && !risk.hasDelta(e.txSignature));

    /**
     * Why a new live opening is refused on risk grounds (null = allowed). Latches on a realized breach; refuses while any
     * landed delta is unread; reserves the unrecovered spend of open positions plus `budget` against both caps.
     */
    function liveRiskBlock(budget = 0n) {
      if (risk.unreadable) return risk.unreadable;
      if (unreadDeltas().length) return "LIVE_DELTA_UNREAD";
      risk.syncClear();
      const t = risk.totals();
      const breach = t.streak >= LIVE_MAX_CONSECUTIVE_LOSSES ? "consecutive_losses"
        : t.daily <= -cfg.dailyLossCap ? "daily_loss_cap" : t.rolling <= -cfg.rollingLossCap ? "rolling_loss_cap" : null;
      if (breach) risk.latch(breach);
      if (risk.latched()) return "LIVE_LOSS_LATCHED";
      if (risk.unreadable) return risk.unreadable;
      let reserved = 0n;
      for (const p of ledger.open()) {
        const n = risk.hasDeltas(p.positionId) ? -risk.pnlOf(p.positionId) : entryReserve(BigInt(p.budgetLamports), BigInt(p.tipLamports));
        if (n > 0n) reserved += n;
      }
      if (budget > 0n && reserved + budget - minBig(0n, t.daily) > cfg.dailyLossCap) return "LIVE_DAILY_RESERVE_CAP";
      if (budget > 0n && reserved + budget - minBig(0n, t.rolling) > cfg.rollingLossCap) return "LIVE_ROLLING_RESERVE_CAP";
      return null;
    }

    /** Confirmed deltas for landed bundles, then a close row per finished position (all of its deltas read). */
    async function settleRisk() {
      // Runs OUTSIDE runSerialized so a hung getTransaction NEVER delays an exit in enqueue/onRecords or a max-hold tick.
      const due = unreadDeltas().filter((e) => !(nowFn() < (deltaRetryAt.get(e.txSignature) ?? 0))).slice(0, 16);
      await Promise.all(due.map(async (e) => {
        let d = null;
        try {
          const pos = ledger.get(e.meta.positionId);
          d = confirmedWalletDelta(await readTx(e.txSignature), { payer: signer.publicKey, mint: e.meta.mint, tokenAta: pos?.tokenAta ?? null });
        } catch {
          d = null; // stays unread: openings refused until it reads
        }
        if (state.released) return;
        if (d) risk.recordDelta({ txSignature: e.txSignature, positionId: e.meta.positionId, side: e.meta.side, ...d });
        else deltaRetryAt.set(e.txSignature, nowFn() + 1_000);
      }));
      if (state.released) return;
      const unread = new Set(unreadDeltas().map((e) => e.meta.positionId));
      for (const p of ledger.list()) {
        if (risk.isClosed(p.positionId) || unread.has(p.positionId)) continue;
        if (p.status === "CLOSED" || (p.status === "ENTRY_ABANDONED" && risk.hasDeltas(p.positionId))) {
          risk.recordClose(p.positionId, { streak: p.status === "CLOSED" });
        }
      }
      liveRiskBlock(0n); // latch promptly on a breach
    }
    const state = {
      tipFloorLamports: null,
      /** When the current floor was fetched SUCCESSFULLY (its age); a failed fetch never touches it. */
      tipFloorFetchedAtMs: null,
      /** When the last fetch was STARTED (success or failure): rate-limits attempts to one per TIP_FLOOR_REFRESH_MS. */
      tipFloorAttemptAtMs: null,
      tipFloorInFlight: null,
      riskSettleInFlight: null,
      lastDecisionAgeMs: null,
      lastReconcileMs: 0,
      lastTick: null,
      queue: [],
      working: null,
      drainScheduled: false,
      tickInFlight: null,
      released: false,
      /** Reduce-only latch (its reason): set by a reduce-only start or by flatten(), never cleared in this process. */
      reduceOnly: reduceOnlyStart ? `restart:${pre.problems.map((problem) => problem.split(/[ :]/)[0]).join("+")}` : null,
      /** OPEN positions whose last exit build found no tokens to sell: their balance is re-read at finalized next tick. */
      nothingToSell: new Set(),
      balanceReconcileAtMs: -Infinity,
      /** W69 round 5: positions whose next move waits for a landed slot or a read at it (surfaced in status). */
      slotWaits: new Map(),
      /** W69 round 5: landed slots resolved by getTransaction for landings whose status carried none (sig -> slot). */
      resolvedSlots: new Map(),
      slotLookupAtMs: new Map(),
    };
    /** Single-flight background risk settlement off the serialized execution queue (never delays exits). */
    function kickSettleRisk() {
      if (state.released) return Promise.resolve();
      if (state.riskSettleInFlight) return state.riskSettleInFlight;
      const p = settleRisk()
        .catch((err) => {
          if (typeof onEvent === "function") onEvent("LIVE_RISK_ERROR", { detail: scrubSecrets(err?.message ?? "error").slice(0, 160) });
        })
        .finally(() => {
          if (state.riskSettleInFlight === p) state.riskSettleInFlight = null;
        });
      state.riskSettleInFlight = p;
      return p;
    }
    const stats = { entriesSubmitted: 0, exitsSubmitted: 0, entriesSkipped: 0, phantomClosed: 0, skipped: {} };
    const skip = (reason) => {
      stats.entriesSkipped += 1;
      stats.skipped[reason] = (stats.skipped[reason] ?? 0) + 1;
      return { ok: false, reason };
    };

    // -------------------------------------------------------------------------------------------------------------
    // W69 round 5: landed slots and the ONE held-balance reader
    // -------------------------------------------------------------------------------------------------------------

    /**
     * The landed slot of a LANDED journal entry: its status slot, else the slot its confirmed delta row recorded, else
     * one resolved by getTransaction (asked over every endpoint, at most once a second per signature). Null = unknown
     * yet: whatever waits on it stays non-final and is retried next tick. A landing is never judged without its slot.
     */
    async function landedSlotFor(entry) {
      const sig = entry?.txSignature;
      const known = landedSlotOf(entry) ?? (sig ? risk.slotOf(sig) ?? state.resolvedSlots.get(sig) ?? null : null);
      if (known !== null || !sig) return known;
      if (nowFn() < (state.slotLookupAtMs.get(sig) ?? 0)) return null;
      state.slotLookupAtMs.set(sig, nowFn() + 1_000);
      try {
        const slot = exactSlot((await readTx(sig))?.slot);
        if (slot !== null) {
          state.resolvedSlots.set(sig, slot);
          state.slotLookupAtMs.delete(sig);
          stats.landedSlotResolved = (stats.landedSlotResolved ?? 0) + 1;
        }
        return slot;
      } catch {
        return null;
      }
    }

    /**
     * The slot every balance read about `p` must reach: the newest landing of its entry or any of its exits
     * (`lastLandedSlot`, written with every PENDING -> OPEN / CLOSED move). A record from before round 5 derives it from
     * its entry slot and every LANDED journal entry of its own; any of those with an unknown slot makes it unknown.
     */
    async function positionMinSlot(p) {
      const last = slotOf(p.lastLandedSlot);
      if (last !== null) return last;
      let min = slotOf(p.entryLandedSlot);
      for (const e of journal.list()) {
        if (e.meta?.bot !== "meme_jito_bot" || e.meta?.positionId !== p.positionId || e.state !== "LANDED") continue;
        const slot = await landedSlotFor(e);
        if (slot === null) return null;
        min = maxSlot(min, slot);
      }
      return min;
    }

    /**
     * The payer's units of each position's mint in its token account, from ONE getMultipleAccounts at or past `minSlot`
     * (minContextSlot passed, context.slot required), asked of every endpoint at once. { ok: true, contextSlot, held:
     * [bigint | null] } or { ok: false, minSlot, lagging }: unknown, so nothing moves and nothing is signed.
     * W69 round 9: two uses, two rules.
     *   BOOKKEEPING (`purpose: "bookkeeping"`, the default: PENDING moves and the phantom close) can close or move a
     *     position, so it needs the primary's answer, two other endpoints answering the same balances (A-R8-1D: every
     *     endpoint is asked, not one more), or the only answer while the primary is not advancing (gated.corroborate).
     *   SIZING (`purpose: "exit"`, the pre-sign read of a sell) never waits on corroboration: the primary's answer, or two
     *     other endpoints agreeing, or the first usable one (gated.call). It cannot over-sell whatever it says: the sell
     *     asserts on chain the balance it was sized from (tokenBalanceAssertIx), and a half request's replacement reuses
     *     the first attempt's size.
     */
    async function readHeldBalances(positions, { minSlot, commitment = "confirmed", purpose = "bookkeeping" }) {
      if (typeof minSlot !== "bigint") return { ok: false, minSlot: null, lagging: [] };
      const params = [positions.map((p) => p.tokenAta), { encoding: "base64", commitment, minContextSlot: Number(minSlot) }];
      const heldOf = (result) => {
        const values = result?.value;
        if (!Array.isArray(values) || values.length !== positions.length) return null;
        return positions.map((p, i) => {
          try {
            return tokenAmountOf(decodeAccountSnapshot(values[i], `held[${i}]`), { mint: p.mint, owner: signer.publicKey });
          } catch {
            return null;
          }
        });
      };
      const opts = { minSlot, accept: (r) => heldOf(r) !== null, key: (r) => heldOf(r).map(String).join(",") };
      if (purpose === "exit") {
        try {
          const got = await gated.call("getMultipleAccounts", params, opts);
          return { ok: true, contextSlot: got.contextSlot, held: heldOf(got.result), endpoint: got.endpoint };
        } catch (err) {
          return { ok: false, minSlot, lagging: Array.isArray(err?.lagging) ? err.lagging : [] };
        }
      }
      const got = await gated.corroborate("getMultipleAccounts", params, opts);
      if (got.ok === false) return { ok: false, minSlot, lagging: got.lagging };
      return { ok: true, contextSlot: got.contextSlot, held: heldOf(got.result), endpoint: got.endpoint };
    }
    /** One position through readHeldBalances (every path: PENDING moves, the pre-sign exit read, the phantom reconcile). */
    async function readHeldBalance(position, { minSlot, commitment = "confirmed", purpose = "bookkeeping" }) {
      const r = await readHeldBalances([position], { minSlot, commitment, purpose });
      if (!r.ok) return r;
      if (r.held[0] === null) return { ok: false, minSlot, lagging: [] };
      return { ok: true, contextSlot: r.contextSlot, held: r.held[0] };
    }

    /**
     * Records why `p` cannot move this tick. With an exit requested (or reduce-only latched) it is EXIT_WAITING_FOR_SLOT:
     * the slot it waits for and which endpoints lag are in status, and an event fires once per episode, so an exit is
     * never waiting silently. Retried every tick; never sells blind.
     */
    function noteSlotWait(p, { phase, waitingForSlot = null, lagging = [] }) {
      const prev = state.slotWaits.get(p.positionId);
      const exitWanted = Boolean(p.exitRequested) || Boolean(state.reduceOnly);
      const status = exitWanted ? "EXIT_WAITING_FOR_SLOT" : "WAITING_FOR_SLOT";
      const wait = {
        positionId: p.positionId,
        status,
        positionStatus: p.status,
        phase,
        waitingForSlot: typeof waitingForSlot === "bigint" ? waitingForSlot.toString() : null,
        laggingEndpoints: lagging.slice(0, 8),
        exitReason: p.exitRequested?.reason ?? (state.reduceOnly ? `reduce_only:${state.reduceOnly}` : null),
        sinceMs: prev?.sinceMs ?? nowFn(),
        lastTryMs: nowFn(),
        tries: (prev?.tries ?? 0) + 1,
      };
      state.slotWaits.set(p.positionId, wait);
      if (status === "EXIT_WAITING_FOR_SLOT") stats.exitWaitingForSlot = (stats.exitWaitingForSlot ?? 0) + 1;
      if (status === "EXIT_WAITING_FOR_SLOT" && prev?.status !== status && typeof onEvent === "function") {
        onEvent("LIVE_EXIT_WAITING_FOR_SLOT", { positionId: p.positionId, phase, waitingForSlot: wait.waitingForSlot, laggingEndpoints: wait.laggingEndpoints });
      }
    }
    const clearSlotWait = (positionId) => state.slotWaits.delete(positionId);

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
    /** The static tip (calibrateTip of the documented P50): the least any bundle tips. */
    const staticTip = () => calibrated(STATIC_TIP_FLOOR_P50_LAMPORTS);
    const tipFloorAgeMs = (now = nowFn()) => (state.tipFloorFetchedAtMs === null ? null : now - state.tipFloorFetchedAtMs);
    /** A live floor a BUY or an EXIT may tip: known and fetched successfully within EXIT_TIP_FLOOR_MAX_AGE_MS. */
    const usableExitFloor = (now = nowFn()) => {
      const age = tipFloorAgeMs(now);
      return state.tipFloorLamports !== null && age !== null && age <= EXIT_TIP_FLOOR_MAX_AGE_MS ? state.tipFloorLamports : null;
    };
    /** BUY tip: the usable live floor, else (W62 C8) the documented static P50; never the cap, never a floor gone stale. */
    const currentTip = () => calibrated(usableExitFloor() ?? STATIC_TIP_FLOOR_P50_LAMPORTS);
    /** EXIT tip with a usable live floor (calibrated); null means the exit tips by its proceeds (exitProceedsTip). */
    const currentExitTip = () => {
      const floor = usableExitFloor();
      return floor === null ? null : calibrated(floor);
    };
    /**
     * Pure on the quote: min(cap, max(static, outAmount x EXIT_TIP_PROCEEDS_BPS / 10,000)); the static tip whenever that
     * would leave minOut - tip - fee below zero, so an exit always goes and never tips the cap for dust.
     */
    const exitProceedsTip = (quote, escalation = 1n) => {
      const floorTip = staticTip();
      const out = typeof quote?.outAmount === "bigint" ? quote.outAmount : 0n;
      const minOut = typeof quote?.minOutAmount === "bigint" ? quote.minOutAmount : 0n;
      let tip = (out * EXIT_TIP_PROCEEDS_BPS) / 10_000n;
      if (tip < floorTip) tip = floorTip;
      tip = minBig(cfg.maxTipLamports, tip * escalation); // W69 round 10: a replacement escalates, never past the cap
      if (minOut - tip - txFeeLamports < 0n) tip = floorTip;
      return tip;
    };

    async function submitEntry(record, action) {
      if (state.reduceOnly) return skip("LIVE_REDUCE_ONLY"); // a queued entry intent is discarded, never quoted
      const market = record.market ?? {};
      if (market.chain !== "solana") return skip("LIVE_CHAIN_UNSUPPORTED");
      const mint = market.asset;
      if (!isValidPubkey(mint)) return skip("MINT_NOT_A_PUBKEY");
      for (const v of [mint, market.venue, action.strategy]) if (isBlockedProtocol(v)) return skip("BLOCKED_PROTOCOL_DRIFT");
      const positionId = makeIntentKey("meme_jito_bot", "entry", action.strategy, action.triggerRef, market.chain, market.venue, mint);
      if (ledger.get(positionId)) return skip("ENTRY_ALREADY_RECORDED");
      // W69 round 9: one live position per mint. Positions of one mint share one token account, so a second one would let
      // an exit of either sell both, and a buy landing between two sells could refill the balance a sell asserts.
      if (ledger.open().some((p) => p.mint === mint)) return skip("LIVE_MINT_ALREADY_HELD");
      if (ledger.open().length >= cfg.maxConcurrent) return skip("LIVE_MAX_CONCURRENT");
      const budget = big(action.budgetLamports, "budgetLamports", { min: 1n, max: MAX_LIVE_ENTRY_LAMPORTS });
      if (entriesOff()) return skip("LIVE_ENTRIES_OFF");
      const maxAge = cfg.maxDecisionAgeMs ?? LIVE_MAX_DECISION_AGE_MS[action.strategy] ?? Math.min(...Object.values(LIVE_MAX_DECISION_AGE_MS));
      const decisionMs = record.decision?.ms;
      if (Number.isSafeInteger(decisionMs)) state.lastDecisionAgeMs = nowFn() - decisionMs;
      if (!Number.isSafeInteger(decisionMs) || nowFn() - decisionMs > maxAge) return skip("LIVE_DECISION_STALE");
      if (decisionMs - nowFn() > maxAge) return skip("LIVE_DECISION_CLOCK_SKEW"); // relay clock ahead: age unknowable
      // Stale-while-revalidate: once a floor is known the buy never waits on the tip-floor round trip (start() primes it
      // and every tick refreshes it); only a buy with no floor at all waits for the first answer.
      const refreshed = refreshTipFloor();
      if (state.tipFloorLamports === null) await refreshed;
      const tip = currentTip();
      // Reserve everything the entry guard lets this buy spend, not only its stake.
      const riskBlocked = liveRiskBlock(entryReserve(budget, tip));
      if (riskBlocked) return skip(riskBlocked);
      let tokenProgram;
      let mintDecimals;
      try {
        ({ tokenProgram, decimals: mintDecimals } = await mintTokenProgram(rpc, mint, { maxTransferFeeBps: cfg.maxTransferFeeBps }));
      } catch (err) {
        return skip(err?.code ?? "MINT_UNREADABLE");
      }
      const tokenAta = getAssociatedTokenAddress({ owner: signer.publicKey, mint, tokenProgram });
      const spendGuard = memeEntryGuard({ payer: signer.publicKey, tokenAta, mint, budgetLamports: budget, tipLamports: tip });
      const res = await executor.submit({
        intentKey: positionId,
        layout: "swap",
        allowRetry: false,
        reduceOnly: false,
        requiredLamports: entryReserve(budget, tip),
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
          mintDecimals,
          tokenAta,
          budgetLamports: budget.toString(),
          tipLamports: tip.toString(),
        },
        // The shared executor calls the guard after simulation, with no await left before it journals and sends: the
        // latch and R-147 are checked here once more, after the account-snapshot and simulation round trips.
        guard: (ctx) => {
          if (state.reduceOnly) return { ok: false, reason: "LIVE_REDUCE_ONLY" };
          if (nowFn() - decisionMs > maxAge) return { ok: false, reason: "LIVE_DECISION_STALE" };
          return spendGuard(ctx);
        },
        buildInstructions: async ({ payer, tipAccount }) => {
          const quote = await provider.quote({ inputMint: WSOL_MINT, outputMint: mint, amount: budget, slippageBps: cfg.entrySlippageBps });
          // The minimum out is bounded by OUR slippage setting: a swap API answering a looser threshold is refused, and
          // so is a bound that rounds to zero units.
          if (quote.minOutAmount < 1n || quote.minOutAmount < (quote.outAmount * (10_000n - cfg.entrySlippageBps)) / 10_000n) {
            throw new LiveExecutionRefusal("QUOTE_MIN_OUT_BELOW_SLIPPAGE_BOUND");
          }
          const ix = await provider.swapInstructions({ quote, userPublicKey: payer, wrapAndUnwrapSol: true });
          const addressLookupTables = await fetchLookupTables(rpc, ix.addressLookupTableAddresses ?? []);
          // The latch and R-147 again immediately before signing: the round trips above can outlast both.
          if (state.reduceOnly) throw new LiveExecutionRefusal("LIVE_REDUCE_ONLY");
          if (nowFn() - decisionMs > maxAge) throw new LiveExecutionRefusal("LIVE_DECISION_STALE");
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
            addressLookupTables,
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
          mintDecimals,
          tokenAta,
          budgetLamports: budget.toString(),
          tipLamports: tip.toString(),
          entryTxSignature: res.txSignature,
          entryBundleId: res.bundleId ?? null,
          heldUnits: "0",
          exitSeq: 0,
          exitTxSignature: null,
          exitRequested: null,
          appliedExitSigs: [],
          createdAtMs: nowFn(),
          openedAtMs: null,
        });
      }
      return res;
    }

    async function submitExit(position) {
      // A usable live floor fixes the tip now; otherwise the tip is set from the sell quote (proceeds-based) and the wallet
      // check reserves the cap. Never awaits a tip-floor fetch.
      // W69 round 10: a replacement escalates the tip (x2 per earlier sent attempt of the request, at most
      // EXIT_TIP_ESCALATION_MAX, never past the cap): a bundle dropped in the auction is re-sent to win it.
      const rid = requestIdOf(position.exitRequested);
      const sent = sellsOf(position.positionId).filter((e) => e.meta.requestId === rid && (e.bundleId || e.state === "SEND_UNKNOWN" || e.state === "LANDED" || e.state === "FAILED_ONCHAIN")).length;
      let escalation = 1n;
      for (let k = 0; k < sent && escalation < EXIT_TIP_ESCALATION_MAX; k++) escalation *= 2n;
      const floorTip = currentExitTip();
      const up = (tip) => minBig(cfg.maxTipLamports, tip * escalation);
      const policy = floorTip === null
        ? { mode: "proceeds", reserve: cfg.maxTipLamports, escalation }
        : { mode: "live_floor", tip: up(floorTip), reserve: up(floorTip), escalation };
      let res = await submitExitWithTip(position, policy);
      // An exit whose tip reserve the wallet cannot afford is re-sent once at the static tip: the tip choice must never be
      // what blocks a risk reduction (nothing was signed or journaled for the refused attempt).
      // W69 round 11 (A-R10-1): only while the SAME request still stands on the same live position. A request the first
      // try ended (EXIT_REQUEST_CONSUMED) or one superseded meanwhile is never served by this fallback.
      const fallback = staticTip();
      if (res?.ok === false && res.reason === "GAS_BELOW_FLOOR" && fallback < policy.reserve) {
        const again = ledger.get(position.positionId);
        if (again && (again.status === "OPEN" || again.status === "PENDING_EXIT") && again.exitRequested && requestIdOf(again.exitRequested) === rid) {
          res = await submitExitWithTip(again, { mode: "static", tip: fallback, reserve: fallback, escalation: 1n });
        } else {
          stats.exitFallbackSkipped = (stats.exitFallbackSkipped ?? 0) + 1;
        }
      }
      if (res?.ok === false && res.reason === "EXIT_NOTHING_TO_SELL") state.nothingToSell.add(position.positionId);
      return res;
    }

    /**
     * Phantom reconcile: an OPEN record is checked against its FINALIZED token balance (a finalized zero cannot roll back)
     * when its last exit found nothing to sell, and every BALANCE_RECONCILE_MS while latched reduce-only. A zero balance
     * closes the record (`onchain_balance_zero`); the risk ledger then books it from the confirmed deltas it already holds.
     * An unreadable or non-zero balance changes nothing.
     */
    async function reconcileOpenBalances(now) {
      const due = Boolean(state.reduceOnly) && now - state.balanceReconcileAtMs >= BALANCE_RECONCILE_MS;
      const candidates = ledger.list().filter((p) => p.status === "OPEN" && (due || state.nothingToSell.has(p.positionId)));
      if (due) state.balanceReconcileAtMs = now;
      // W69 round 5: through the one reader, at FINALIZED, at or past each record's newest landing (lastLandedSlot); a
      // record whose newest landing has no known slot is not judged at all.
      const open = [];
      const minSlots = new Map();
      for (const p of candidates) {
        const min = await positionMinSlot(p);
        if (min === null) {
          stats.phantomDeferred = (stats.phantomDeferred ?? 0) + 1;
          continue;
        }
        minSlots.set(p.positionId, min);
        open.push(p);
      }
      let closed = 0;
      for (let i = 0; i < open.length; i += MAX_ACCOUNTS_PER_READ) {
        const batch = open.slice(i, i + MAX_ACCOUNTS_PER_READ);
        const read = await readHeldBalances(batch, { minSlot: maxSlot(...batch.map((p) => minSlots.get(p.positionId))), commitment: "finalized" });
        if (!read.ok) {
          // finality has not reached the newest landing on any endpoint (or none answered with a slot): the balance
          // proves nothing yet; nothing closes, re-read next time
          stats.phantomDeferred = (stats.phantomDeferred ?? 0) + batch.length;
          continue;
        }
        batch.forEach((p, j) => {
          const held = read.held[j];
          if (held === null) return;
          if (held !== 0n) {
            state.nothingToSell.delete(p.positionId);
            return;
          }
          const entryLandedSlot = minSlots.get(p.positionId);
          if (!finalizedZeroMayClose({ contextSlot: read.contextSlot, entryLandedSlot })) {
            // Finality has not reached the buy yet (or either slot is unknown): the zero proves nothing. Keep the record
            // OPEN with its exit request; it is re-read next tick.
            stats.phantomDeferred = (stats.phantomDeferred ?? 0) + 1;
            return;
          }
          state.nothingToSell.delete(p.positionId);
          ledger.patch(p.positionId, { status: "CLOSED", heldUnits: "0", exitRequested: null, closedBy: "onchain_balance_zero", closedAtMs: now });
          stats.phantomClosed += 1;
          closed += 1;
          if (typeof onEvent === "function") onEvent("LIVE_POSITION_RECONCILED", { positionId: p.positionId, closedBy: "onchain_balance_zero" });
        });
      }
      return closed;
    }

    /** A request's identity: its id, or (a request written before round 9 / by hand) one derived from its fields. */
    const requestIdOf = (request) => (request ? String(request.id ?? `legacy:${request.atMs ?? ""}:${request.fraction ?? ""}:${request.reason ?? ""}`) : null);
    let requestSeq = 0;
    const newRequest = (fraction, reason) => ({ id: `${nowFn()}-${(requestSeq += 1)}`, fraction, reason: String(reason ?? "exit").slice(0, 48), atMs: nowFn() });
    const units = (v) => (typeof v === "string" && /^\d{1,20}$/.test(v) ? BigInt(v) : null);
    /** Every sell attempt this bot journaled for a position (any request, any state). */
    const sellsOf = (positionId) => journal.list().filter((e) => e.meta?.bot === "meme_jito_bot" && e.meta?.side === "sell" && e.meta?.positionId === positionId);

    /**
     * W69 round 9: what a HALF request sells, fixed by its first signed attempt. Read from the journal (every sell signed
     * for the request records `requestId` and its guard's `baseUnits` / `plannedUnits` before it is sent), so neither a
     * crash nor a wrong FAILED / EXPIRED can make a replacement re-size from a balance a landed attempt already reduced.
     * Null = no attempt was ever signed for it (free to size). An "all" request is sized fresh every attempt: selling
     * what the account holds can never sell more than it holds, and the balance assertion keeps attempts exclusive.
     */
    function planOf(position, request) {
      if (request?.fraction !== "half") return null;
      const rid = requestIdOf(request);
      for (const e of journal.list()) {
        const m = e.meta ?? {};
        if (m.bot !== "meme_jito_bot" || m.side !== "sell" || m.positionId !== position.positionId || m.requestId !== rid) continue;
        const baseUnits = units(m.guard?.baseUnits);
        const amountUnits = units(m.guard?.plannedUnits);
        if (baseUnits === null || amountUnits === null) throw new LiveExecutionRefusal("EXIT_PLAN_UNREADABLE");
        return { baseUnits, amountUnits };
      }
      return null;
    }

    /** The mint's decimals (the balance assertion is a TransferChecked): recorded at entry, else read once and kept. */
    async function decimalsFor(position) {
      const known = ledger.get(position.positionId)?.mintDecimals ?? position.mintDecimals;
      if (Number.isInteger(known) && known >= 0 && known <= 255) return known;
      let decimals = null;
      try {
        const res = await rpc.getMultipleAccounts([position.mint], { encoding: "base64", commitment: "confirmed" });
        decimals = mintDecimalsOf(decodeAccountSnapshot(res?.value?.[0], "mint")?.data);
      } catch {
        decimals = null;
      }
      if (decimals === null) throw new LiveExecutionRefusal("EXIT_MINT_UNREADABLE");
      ledger.patch(position.positionId, { mintDecimals: decimals });
      return decimals;
    }

    /**
     * W69 round 10: the balance a sell of `position` is sized from, read BEFORE anything is signed (concurrently with the
     * blockhash). { held, corroborated } or { wait: lagging } (nothing signed this time, retried next tick) or
     * { consumed: held } (a half request already took effect: proven by a CORROBORATED read, A-R9-3).
     *   "all": the exit read (any usable endpoint at once, never waiting on corroboration): selling what the account holds
     *     never sells more than it holds, and the balance assertion keeps attempts exclusive.
     *   half, first attempt: a corroborated read only (A-R9-3): its base and amount are locked into the journal for every
     *     replacement, so a wrong balance here would mis-size (or, too high, doom) the whole request.
     *   half, replacement (plan): the plan's base and amount, whatever any endpoint says (the assertion protects). Only a
     *     corroborated read below the base ends the request; an uncorroborated one, or none, sends the plan again.
     */
    async function sizeExit(position, request, plan) {
      const minSlot = await positionMinSlot(position);
      if (plan) {
        if (minSlot === null) return { plan };
        const quick = await readHeldBalance(position, { minSlot, purpose: "exit" });
        if (quick.ok && quick.held >= plan.baseUnits) return { plan };
        const sure = await readHeldBalance(position, { minSlot });
        if (sure.ok && sure.held < plan.baseUnits && landedReadMayJudge({ contextSlot: sure.contextSlot, landedSlot: minSlot })) return { consumed: sure.held };
        if (quick.ok && !sure.ok) stats.exitPlanResentUncorroborated = (stats.exitPlanResentUncorroborated ?? 0) + 1;
        return { plan };
      }
      if (minSlot === null) return { wait: [], minSlot };
      const half = request?.fraction === "half";
      const read = await readHeldBalance(position, { minSlot, purpose: half ? "bookkeeping" : "exit" });
      if (!read.ok) return { wait: read.lagging ?? [], minSlot };
      return { held: read.held };
    }

    async function submitExitWithTip(position, policy) {
      const request = position.exitRequested;
      const requestId = requestIdOf(request);
      // W69 round 11 (A-R10-1): what a sell sells comes ONLY from a standing request whose fraction is known. No request,
      // or an unknown fraction, is never read as "all": nothing is sized, signed or sent (fail closed).
      if (!request || (request.fraction !== "half" && request.fraction !== "all")) {
        stats.exitNoRequest = (stats.exitNoRequest ?? 0) + 1;
        return { ok: false, stage: "exit", reason: "EXIT_NO_REQUEST" };
      }
      const sells = sellsOf(position.positionId);
      // exitSeq: past every attempt this position ever journaled (a crash between the journal and the ledger write, or a
      // rejected send, never reuses an attempted intent key)
      const exitSeq = Math.max(Number(position.exitSeq ?? 0), ...sells.map((e) => Number(e.meta.exitSeq) || 0)) + 1;
      const intentKey = makeIntentKey("meme_jito_bot", "exit", position.positionId, exitSeq);
      const tried = new Set(sells.filter((e) => e.meta.requestId === requestId).map((e) => e.recentBlockhash));
      // a refusal here (EXIT_PLAN_UNREADABLE, a read that threw) is raised inside buildInstructions below, so it is
      // recorded and retried like any build refusal and never escapes the tick
      const [sized, freshest] = await Promise.all([
        (async () => sizeExit(position, request, planOf(position, request)))().catch((err) => ({ refusal: err })),
        exitSafe.freshestBlockhash({ exclude: tried }).catch(() => null),
      ]);
      if (sized.consumed !== undefined) {
        // W69 round 11 (A-R10-1): the half request already took effect (corroborated read below its base): it ends here.
        // Nothing is submitted (so no GAS_BELOW_FLOOR or other refusal can stand in for this outcome) and no fallback runs.
        const now = ledger.get(position.positionId);
        if (now && requestIdOf(now.exitRequested) === requestId) {
          ledger.patch(position.positionId, { exitRequested: null, heldUnits: sized.consumed.toString() });
          stats.exitRequestsConsumed = (stats.exitRequestsConsumed ?? 0) + 1;
          if (typeof onEvent === "function") onEvent("LIVE_EXIT_REQUEST_CONSUMED", { positionId: position.positionId, requestId, heldUnits: sized.consumed.toString() });
        }
        return { ok: false, stage: "exit", reason: "EXIT_REQUEST_CONSUMED" };
      }
      let base = null;
      let amount = null;
      if (sized.plan) ({ baseUnits: base, amountUnits: amount } = sized.plan);
      else if (sized.held !== undefined) {
        base = sized.held;
        amount = request.fraction === "half" ? sized.held / 2n : request.fraction === "all" ? sized.held : null;
      }
      if (freshest && base !== null) {
        const heightNow = maxSlot(exitSafe.heightSeen(), freshest.lastValidBlockHeight > BLOCKHASH_VALIDITY_BLOCKS ? freshest.lastValidBlockHeight - BLOCKHASH_VALIDITY_BLOCKS : 0n);
        exitBlockhash = Object.freeze({ ok: true, reason: "OK", ageMs: 0, blockhash: freshest.blockhash, lastValidBlockHeight: freshest.lastValidBlockHeight, contextSlot: freshest.contextSlot, fetchedAtMs: nowFn(), currentBlockHeight: heightNow });
      }
      let res;
      let signedWith = null; // W69 round 12: the blockhash and variant this attempt's bytes were built with
      try {
        res = await executor.submit({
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
            requestId,
            fraction: request?.fraction ?? null,
            tipMode: policy.mode, // the journal records the tip actually signed (tipLamports) beside this
            tipEscalation: String(policy.escalation ?? 1n),
          },
          guard: memeExitGuard({ payer: signer.publicKey, tokenAta: position.tokenAta, mint: position.mint }),
          buildInstructions: async ({ payer, recentBlockhash }) => {
            if (sized.refusal) throw sized.refusal;
            if (sized.wait) {
              noteSlotWait(position, { phase: "PRE_SIGN_READ", waitingForSlot: sized.minSlot, lagging: sized.wait });
              throw new LiveExecutionRefusal("EXIT_WAITING_FOR_SLOT", `no balance read at or past slot ${sized.minSlot ?? "unknown"}`);
            }
            clearSlotWait(position.positionId);
            if (payer !== signer.publicKey) throw new LiveExecutionRefusal("PAYER_MISMATCH");
            if (typeof amount !== "bigint" || typeof base !== "bigint") throw new LiveExecutionRefusal("EXIT_SIZE_UNKNOWN");
            if (amount < 1n) throw new LiveExecutionRefusal("EXIT_NOTHING_TO_SELL");
            // W69 round 9: SAFETY BY CONSTRUCTION. `base` is the balance this sell is sized from and the transaction
            // asserts it on chain (tokenBalanceAssertIx): once any sell of this account has landed the balance is below
            // `base` and no other attempt can execute, whatever any RPC answered.
            const decimals = await decimalsFor(position);
            const quote = await provider.quote({ inputMint: position.mint, outputMint: WSOL_MINT, amount, slippageBps: cfg.exitSlippageBps });
            let tip = policy.mode === "proceeds" ? exitProceedsTip(quote, policy.escalation ?? 1n) : policy.tip;
            if (tip > cfg.maxTipLamports) tip = cfg.maxTipLamports;
            const ix = await provider.swapInstructions({ quote, userPublicKey: payer, wrapAndUnwrapSol: true });
            const assertion = tokenBalanceAssertIx({ owner: payer, mint: position.mint, tokenProgram: position.tokenProgram ?? SPL_TOKEN_PROGRAM_ID, minUnits: base, decimals, account: position.tokenAta });
            const addressLookupTables = await fetchLookupTables(rpc, ix.addressLookupTableAddresses ?? []);
            // W69 round 12 (A-R11-1): a retry on the same blockhash with the same quote and tip (a rejected send, a capped
            // escalation) would otherwise sign byte-identical bytes, the same signature, and be refused ALREADY_JOURNALED.
            // The tip account (round-robin over the verified ones), then the compute-unit limit, differ from every
            // earlier attempt of this position on this blockhash. Chosen last (no await after it) from the journal now.
            const variant = exitVariantFor(position.positionId, recentBlockhash, sellsOf(position.positionId));
            if (!variant) throw new LiveExecutionRefusal("EXIT_VARIANTS_EXHAUSTED", "every tip account / compute-unit variant was used on this blockhash");
            signedWith = { blockhash: recentBlockhash, key: variantKey(variant.tipAccount, variant.computeUnitLimit), ...variant };
            return {
              instructions: composeSwapInstructions({
                payer,
                computeUnitLimit: variant.computeUnitLimit,
                computeUnitPriceMicroLamports: cfg.microLamportsPerCu,
                setupInstructions: [assertion, ...(ix.setupInstructions ?? [])],
                swapInstructions: [ix.swapInstruction],
                cleanupInstructions: ix.cleanupInstructions,
                tip: { account: variant.tipAccount, lamports: tip },
              }),
              addressLookupTables,
              expectedTip: { account: variant.tipAccount, lamports: tip },
              labels: [position.market?.venue],
              meta: { minOutAmount: quote.minOutAmount, amountUnits: amount, baseUnits: base },
            };
          },
        });
      } finally {
        exitBlockhash = null;
      }
      if (res?.ok === false && res.reason === "ALREADY_JOURNALED" && signedWith) {
        // W69 round 12 (A-R11-1), defence in depth: these exact bytes are already journaled (an attempt in flight or
        // settled; the reconcile loop owns it). Not a refusal of the exit: nothing is latched or patched, and the next
        // tick signs a different variant (this one is skipped from now on).
        noteExitCollision(position.positionId, signedWith.blockhash, signedWith.key);
        stats.exitAlreadyJournaled = (stats.exitAlreadyJournaled ?? 0) + 1;
        return { ok: false, stage: "exit", reason: "EXIT_ATTEMPT_ALREADY_JOURNALED", retry: "next_tick" };
      }
      if (res.txSignature && (res.status === "SENT" || res.status === "SEND_UNKNOWN")) {
        stats.exitsSubmitted += 1;
        if (sells.some((e) => IN_FLIGHT.has(e.state))) stats.exitReplacements = (stats.exitReplacements ?? 0) + 1;
        ledger.patch(position.positionId, { status: "PENDING_EXIT", exitSeq, exitTxSignature: res.txSignature });
      } else if (res.txSignature && res.status === "SEND_REJECTED") {
        // W69 round 10 (A-R9-1 i): the Block Engine refused the bundle (never delivered): the position stays where it was,
        // so the next tick sends again at once; only exitSeq moves past the journaled attempt
        stats.exitsRejected = (stats.exitsRejected ?? 0) + 1;
        ledger.patch(position.positionId, { exitSeq });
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
        // W69 round 9: a standing request is replaced only by a full exit. Another half would re-size (and so could sell
        // again) what the standing half's first attempt already sells.
        if (current && fraction !== "all") continue;
        ledger.patch(p.positionId, { exitRequested: newRequest(fraction, reason) });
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
      // W69 round 9: an endpoint whose genesis could not be read yet is re-checked (never awaited, at most every 5 s)
      if (verified.some((v) => v === null) && now - genesisCheckAtMs >= 5_000) void verifyGenesis().catch(() => {});
      // W69 round 9 (latency): exits that are due go FIRST. An OPEN position has no attempt in flight, so nothing below
      // (journal reconcile, PENDING bookkeeping, the phantom check) can change what its exit does; a stop-loss never waits
      // on another position's bookkeeping round trips.
      const exited = await runDueExits(now);
      const reconciled = await executor.reconcile();
      // Read post-landing holdings at confirmed commitment so orphaned "processed" slots never falsely close a position.
      // W69 round 4: a lagging RPC can show EITHER side of a landing (a false zero before a buy, or the pre-sale balance
      // after a sale), so every read that moves a position must carry its context slot and be at or past the landed slot
      // of the transaction it judges. A missing / unknown landed slot, a read without a context slot, a read behind the
      // landed slot, or an unreadable balance returns null: the position stays where it is and is re-read next tick.
      // W69 round 5: every such read goes through the ONE reader (configured endpoints in order, minContextSlot, the
      // first answer at or past the slot wins), and a landing whose status carried no slot is resolved from its
      // confirmed transaction first. Unknown -> the position stays PENDING (EXIT_WAITING_FOR_SLOT in status when an exit
      // is wanted) and is retried next tick.
      const heldUnits = async (p, minSlot, phase) => {
        if (minSlot === null) {
          stats.landedReadDeferred = (stats.landedReadDeferred ?? 0) + 1;
          noteSlotWait(p, { phase: `${phase}_SLOT_UNKNOWN` });
          return null;
        }
        const read = await readHeldBalance(p, { minSlot });
        if (!read.ok || !landedReadMayJudge({ contextSlot: read.contextSlot, landedSlot: minSlot })) {
          stats.landedReadDeferred = (stats.landedReadDeferred ?? 0) + 1;
          noteSlotWait(p, { phase: `${phase}_READ`, waitingForSlot: minSlot, lagging: read.lagging ?? [] });
          return null;
        }
        clearSlotWait(p.positionId);
        raiseFloor(minSlot);
        return read.held;
      };
      for (const p of ledger.list()) {
        if (p.status === "PENDING_ENTRY") {
          const e = journal.get(p.entryTxSignature);
          if (e?.state === "LANDED") {
            const entryLandedSlot = await landedSlotFor(e);
            const held = await heldUnits(p, entryLandedSlot, "ENTRY");
            if (held === null) continue;
            ledger.patch(p.positionId, {
              status: held > 0n ? "OPEN" : "CLOSED",
              heldUnits: held.toString(),
              openedAtMs: now,
              entryLandedSlot: entryLandedSlot.toString(),
              lastLandedSlot: entryLandedSlot.toString(),
              ...(Array.isArray(p.appliedExitSigs) ? {} : { appliedExitSigs: [] }),
            });
          } else if (e && ["EXPIRED", "FAILED_ONCHAIN"].includes(e.state)) {
            clearSlotWait(p.positionId);
            ledger.patch(p.positionId, { status: "ENTRY_ABANDONED" });
          }
        } else if (p.status === "PENDING_EXIT" || p.status === "OPEN") {
          await settleExits(p, now, heldUnits);
        }
      }
      for (const id of state.slotWaits.keys()) {
        const p = ledger.get(id);
        if (!p || !OPEN_STATES.has(p.status)) state.slotWaits.delete(id);
      }
      await reconcileOpenBalances(now);
      await runDueExits(now, exited); // positions this tick moved back to OPEN (or opened) with an exit due
      // Risk settlement is kicked off OUTSIDE runSerialized in tick()/onRecords() so a slow getTransaction NEVER delays exits.
      await gas.refresh();
      state.lastTick = { atMs: now, reconciled };
      return state.lastTick;
    }

    /**
     * W69 round 10 (A-R9-1): one position's exit attempts against the chain. Whichever attempt lands settles it: every
     * LANDED sell not yet applied (its slot past lastLandedSlot) is applied by ONE corroborated balance read at or past
     * all of them (held 0 -> CLOSED). With nothing landed, the position is PENDING_EXIT while any attempt is in flight
     * and OPEN otherwise (every attempt EXPIRED / FAILED / rejected, or an un-journaled one): never a wedge.
     */
    async function settleExits(p, now, heldUnits) {
      const sells = sellsOf(p.positionId);
      if (p.status === "PENDING_EXIT" && !journal.get(p.exitTxSignature) && !sells.length) {
        // Self-heal any un-journaled PENDING_EXIT so an exit can never wedge a live position.
        ledger.patch(p.positionId, { status: "OPEN", exitTxSignature: null });
        return;
      }
      // W69 round 11 (A-R10-3): which landed sells are already applied is tracked by SIGNATURE (appliedExitSigs): a sell
      // landing in the same slot as the buy or as an earlier sale is applied like any other. Only a record written before
      // round 11 (no appliedExitSigs) falls back to the slot rule, once: its landings at or before lastLandedSlot count as
      // applied and are written into the set.
      const appliedSigs = Array.isArray(p.appliedExitSigs) ? new Set(p.appliedExitSigs) : null;
      const applied = slotOf(p.lastLandedSlot) ?? slotOf(p.entryLandedSlot);
      const legacyApplied = [];
      const landed = [];
      for (const e of sells) {
        if (e.state !== "LANDED") continue;
        if (appliedSigs?.has(e.txSignature)) continue;
        const slot = await landedSlotFor(e);
        if (slot === null) {
          // a landing is never judged without its slot: the position waits (an exit request keeps being served)
          stats.landedReadDeferred = (stats.landedReadDeferred ?? 0) + 1;
          noteSlotWait(p, { phase: "EXIT_SLOT_UNKNOWN" });
          return;
        }
        if (appliedSigs === null && applied !== null && slot <= applied) legacyApplied.push(e.txSignature);
        else landed.push({ e, slot });
      }
      const flying = sells.filter((e) => IN_FLIGHT.has(e.state));
      const newest = flying.reduce((m, e) => (m === null || e.createdAtMs > m.createdAtMs ? e : m), null);
      if (landed.length) {
        // Judged at or past every landing (and the position's newest earlier one): a lagging read would show the
        // pre-sale balance (re-selling sold tokens) or, behind the buy, a false zero.
        const minSlot = maxSlot(...landed.map((l) => l.slot), await positionMinSlot(p));
        const held = await heldUnits(p, minSlot, "EXIT");
        if (held === null) return;
        const rid = requestIdOf(p.exitRequested);
        const satisfied = landed.some((l) => l.e.meta.requestId === rid);
        const keep = held > 0n && p.exitRequested && (p.exitRequested.fraction === "all" || !satisfied);
        ledger.patch(p.positionId, {
          status: held === 0n ? "CLOSED" : newest ? "PENDING_EXIT" : "OPEN",
          heldUnits: held.toString(),
          exitTxSignature: held > 0n && newest ? newest.txSignature : null,
          exitRequested: keep ? p.exitRequested : null,
          lastLandedSlot: minSlot.toString(),
          appliedExitSigs: [...(appliedSigs ?? []), ...legacyApplied, ...landed.map((l) => l.e.txSignature)],
        });
        return;
      }
      if (appliedSigs === null) ledger.patch(p.positionId, { appliedExitSigs: legacyApplied }); // migrated once
      if (p.status === "PENDING_EXIT" && !newest) {
        clearSlotWait(p.positionId);
        ledger.patch(p.positionId, { status: "OPEN", exitTxSignature: null });
      } else if (p.status === "OPEN" && newest) {
        ledger.patch(p.positionId, { status: "PENDING_EXIT", exitTxSignature: newest.txSignature }); // a recovered attempt
      }
    }

    /**
     * W69 round 11 (A-R10-2): an attempt in flight that can provably never execute: it asserts more than the position
     * holds (a sale already reduced the balance below its base), or the observed block height has passed its
     * blockhash's lastValidBlockHeight. Such an attempt never holds a slot of the in-flight cap.
     */
    function attemptDead(e, held, height) {
      const base = units(e.meta?.guard?.baseUnits);
      if (held !== null && base !== null && base > held) return true;
      const lastValid = exactSlot(e.lastValidBlockHeight);
      return height !== null && lastValid !== null && height > lastValid;
    }

    /**
     * W69 round 10 (A-R9-1 ii / iii), round 11 (A-R10-2): whether `p`'s exit request may send an attempt now. None of
     * the CURRENT request's attempts live in flight: yes, at once (a full exit supersedes a half's attempts immediately;
     * attempts that can never execute, attemptDead, do not count). Otherwise the next attempt goes when the newest live
     * one is older than the schedule's spacing: MEME_JITO_EXIT_REPLACE_MS (3 s) for the request's first
     * EXIT_FAST_ATTEMPTS attempts, 2 x that after, for as long as the request stands. Bounds: at most
     * MEME_JITO_EXIT_MAX_IN_FLIGHT live attempts of the request, and at most EXIT_POSITION_IN_FLIGHT_FACTOR x that of the
     * position in flight in all (dead or not). A half request one of whose attempts already LANDED is done (its
     * bookkeeping is pending): never sent again.
     */
    function exitDue(p, now) {
      const rid = requestIdOf(p.exitRequested);
      const sells = sellsOf(p.positionId);
      if (p.exitRequested.fraction !== "all" && sells.some((e) => e.state === "LANDED" && e.meta.requestId === rid)) return false;
      const flying = sells.filter((e) => IN_FLIGHT.has(e.state));
      if (!flying.length) return true;
      if (flying.length >= cfg.exitMaxInFlight * EXIT_POSITION_IN_FLIGHT_FACTOR) {
        stats.exitReplaceCapped = (stats.exitReplaceCapped ?? 0) + 1;
        return false;
      }
      const held = units(p.heldUnits);
      const height = exitSafe.heightSeen();
      const live = flying.filter((e) => e.meta.requestId === rid && !attemptDead(e, held, height));
      if (!live.length) return true;
      if (live.length >= cfg.exitMaxInFlight) {
        stats.exitReplaceCapped = (stats.exitReplaceCapped ?? 0) + 1;
        return false;
      }
      const sent = sells.filter((e) => e.meta.requestId === rid && e.state !== "SEND_REJECTED").length;
      const spacing = sent < EXIT_FAST_ATTEMPTS ? cfg.exitReplaceMs : 2 * cfg.exitReplaceMs;
      return now - Math.max(...live.map((e) => e.createdAtMs)) >= spacing;
    }

    /** Max-hold requests, then one exit attempt per OPEN / PENDING_EXIT position whose request is due (not in `done`). */
    async function runDueExits(now, done = new Set()) {
      for (const p of ledger.list()) {
        if ((p.status !== "OPEN" && p.status !== "PENDING_EXIT") || done.has(p.positionId)) continue;
        const maxHold = Math.min(LIVE_MAX_HOLD_MS[p.strategy] ?? cfg.maxHoldCapMs, cfg.maxHoldCapMs);
        if (!p.exitRequested && p.openedAtMs !== null && now - p.openedAtMs >= maxHold) {
          ledger.patch(p.positionId, { exitRequested: newRequest("all", "live_max_hold") });
        }
        const fresh = ledger.get(p.positionId);
        if (!fresh.exitRequested || !exitDue(fresh, now)) continue;
        done.add(p.positionId);
        await submitExit(fresh);
      }
      return done;
    }

    function tick({ force = false } = {}) {
      if (!force && state.tickInFlight) return state.tickInFlight;
      const core = runSerialized(() => runTick({ force }));
      const p = core.finally(() => {
        if (state.tickInFlight === p) state.tickInFlight = null;
      });
      state.tickInFlight = p;
      if (!force) {
        core.then(() => { kickSettleRisk(); }, () => {});
        return p;
      }
      return core.then(async (res) => {
        await kickSettleRisk();
        return res;
      });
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
            ...(Number.isInteger(m.mintDecimals) ? { mintDecimals: m.mintDecimals } : {}),
            tokenAta: m.tokenAta,
            budgetLamports: m.budgetLamports,
            tipLamports: m.tipLamports,
            entryTxSignature: e.txSignature,
            entryBundleId: e.bundleId ?? null,
            heldUnits: "0",
            exitSeq: 0,
            exitTxSignature: null,
            exitRequested: null,
            appliedExitSigs: [],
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
        void refreshTipFloor(); // prime the floor off the buy path (never throws)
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
        kickSettleRisk();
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
      /**
       * Reduce-only: requests a full exit of every live position (the book can no longer manage them) and runs one
       * forced tick. It latches reduce-only SYNCHRONOUSLY, before it queues behind any drain(): from this call on no
       * entry is quoted, signed or sent in this process (queued intents are skipped as LIVE_REDUCE_ONLY), while exits
       * run under HALT and below the gas floor like any exit. Resolves to the positions still open.
       */
      flatten(reason) {
        state.reduceOnly ??= String(reason ?? "flatten").slice(0, 48);
        return runSerialized(async () => {
          for (const p of ledger.open()) {
            if (p.exitRequested?.fraction !== "all") ledger.patch(p.positionId, { exitRequested: newRequest("all", reason ?? "flatten") });
          }
          await runTick({ force: true });
          return ledger.open().length;
        });
      },
      /**
       * Latches reduce-only SYNCHRONOUSLY and does nothing else (no tick, no exit request): the bus session calls it on
       * the failure path itself, so no entry can be signed or sent between a stop and the flatten() that follows it.
       */
      latchReduceOnly(reason) {
        state.reduceOnly ??= String(reason ?? "latched").slice(0, 48);
        return state.reduceOnly;
      },
      idle: () => state.working ?? Promise.resolve(),
      /** True when this process came up under the reduce-only start rule (it can never open anything). */
      reduceOnlyStart,
      reduceOnly: () => state.reduceOnly,
      statusFields({ nowMs = nowFn() } = {}) {
        const ex = executor.status();
        const positions = ledger.list();
        const by = (s) => positions.filter((p) => p.status === s).length;
        const t = risk.totals(nowMs);
        const unread = unreadDeltas().length;
        const liveRisk = {
          blocked: state.reduceOnly ? "LIVE_REDUCE_ONLY"
            : entriesOff() ? "LIVE_ENTRIES_OFF" : risk.unreadable ?? (unread ? "LIVE_DELTA_UNREAD" : risk.latched() ? "LIVE_LOSS_LATCHED" : null),
          reduceOnly: state.reduceOnly,
          entriesOff: entriesOff(),
          latched: risk.latched(),
          consecutiveLosses: t.streak,
          dailyPnlLamports: t.daily.toString(),
          rollingPnlLamports: t.rolling.toString(),
          dailyLossCapLamports: cfg.dailyLossCap.toString(),
          unreadDeltas: unread,
          lastDecisionAgeMs: state.lastDecisionAgeMs,
        };
        return {
          liveRisk,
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
            stats: { ...ex.stats, ...stats, skipped: { ...stats.skipped }, recoveredAtStart, rpcLateNotMainnet: rpcStats.lateNotMainnet, claimsHeldPending: exitSafe.exitStats().claimsHeldPending },
            journal: ex.journal,
            positions: { open: by("OPEN"), pendingEntry: by("PENDING_ENTRY"), pendingExit: by("PENDING_EXIT"), closed: by("CLOSED"), abandoned: by("ENTRY_ABANDONED") },
            // W69 round 5: why a position cannot move yet (EXIT_WAITING_FOR_SLOT when an exit is wanted): the slot it
            // waits for and what each endpoint answered. Empty when nothing waits.
            slotWaits: [...state.slotWaits.values()].map((w) => ({ ...w, laggingEndpoints: w.laggingEndpoints.map((l) => ({ ...l })) })),
            exitWaitingForSlot: [...state.slotWaits.values()].filter((w) => w.status === "EXIT_WAITING_FOR_SLOT").map((w) => w.positionId),
            slotFloor: slotFloor === null ? null : slotFloor.toString(),
            // W69 round 9: the reference per kind (slot, confirmed / finalized height), where it came from (primary, pair,
            // lone) and the ceiling another endpoint's answer must stay under; each endpoint's mainnet check and health
            rpcTrust: { ...anchors.snapshot(), endpoints: gated.health() },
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
