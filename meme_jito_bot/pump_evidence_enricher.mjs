/**
 * W69 — real on-chain evidence for pump.fun candidate frames (Lane B, `meme_jito_bot/`). Keyless and read-only: the only
 * network calls are `getMultipleAccounts` / `getTokenLargestAccounts` through the bot's own `ReadOnlyRpc`; nothing here
 * reads a key, signs or sends. MEME_JITO_LIVE_ARMED must be "0".
 *
 * Gate fields this supplies (and nothing else; H1/H2 wash / bundler inputs and the M1 metadata score are NOT account data
 * and stay absent, so the H1/H2 gate keeps reporting `h1_h2_unverified`):
 *   fast shield `authority` {mintLive, freezeLive, lpLocked}  <- mint account (COption authorities) + bonding curve
 *     (owner = pump, discriminator, complete == false: the liquidity sits in the program-owned curve, so it is locked);
 *   continuous shield `holders` {balances, excluded}           <- getTokenLargestAccounts + the owners of those accounts;
 *   fast shield `liquidity` {fdvLamports, realLamports}        <- bonding-curve reserves at the read slot;
 *   frame `complete: true`                                     <- only when every read above passed.
 * Layouts: SPL Token / Token-2022 `Mint` (82 bytes; Token-2022 extensions: padding to 165, AccountType = 1, then u16 type
 * + u16 length TLV), SPL `Account` (165 bytes; Token-2022 + AccountType = 2 + TLV), pump `BondingCurve` from the IDL
 * pinned in pump_event_decoder.mjs (PUMP_IDL_SOURCE; discriminator sha256("account:BondingCurve")[0..8]).
 *
 * States: QUEUED (latest per mint wins while one is in flight) -> READ -> DECODED -> CHECKED -> EMITTED with evidence, or
 * REFUSED = emitted WITHOUT evidence (`enrichment.reason`), which the shield refuses exactly as before. Invariants:
 * per-mint arrival order; decisions never decrease; evidence stamped with source slot + read time; BigInt amounts.
 * Failure modes (each -> no evidence): see the README section and the EvidenceRefusal codes below.
 * Binding (Round 2, Gemini F-1/F-2/F-3): the 206-byte BondingCurve carries no mint, so the curve must be the canonical PDA
 * ["bonding-curve", mint] and its associated token account (read in the same request) must hold >= realTokenReserves of
 * the mint; holder re-reads must equal the listed amounts, a short list must sum to supply, a full list must not show one
 * owner twice; every read is bounded to maxSlotLag of the others and of the head; no evidence is ever stamped before launch.
 * Quorum (W69 attack matrix): every distinct provider (registrable domain) of the transport is read in parallel at the
 * same minContextSlot; each answer is checked alone, then all must carry the same state fingerprint (decoded account
 * bytes + exact listed amounts; JSON encoding and equal-amount row order ignored). A provider that answers nothing (down,
 * RPC error, below minContextSlot) is never agreement -> EVIDENCE_QUORUM_UNMET, and is asked again on the next frame.
 * Each READ carries its own context slot >= its floor (getTokenLargestAccounts takes no minContextSlot, so its returned
 * slot is checked); a provider with a read below its floor, or (states differing) any read below the highest slot read,
 * is lagging: re-read at that slot at most lagRetries (2) times, the second after lagRetryMs; then a read still below
 * its floor -> STALE_READ, differing states -> EVIDENCE_PROVIDER_MISMATCH; any provider whose answer refuses -> that code.
 * A provider answering -32016 (below minContextSlot) is lagging too, and each read is held to its own floor (the holder
 * re-read's floor is the later of the frame floor and the list slot).
 * Publish invariant (Round 4): ONE pure check, `frameAlignment`, run in ONE place (#emit) on every frame before it can be
 * `complete: true`, whatever path built it: (a) every agreed read's context slot >= the frame's floor (launch, trigger and
 * every trade slot) else STALE_READ; (b) the frame's own trades form a CLOSED chain from the create's reserves
 * (`curveRoot`; each pre == the previous post, pre = the trade's post minus its own amounts) that ends at the agreed
 * curve, else STREAM_TRADE_GAP; (c) the list holds every trade since the create (`historyOverflow` false: the source
 * never truncates) else TRADE_HISTORY_OVERFLOW, and (Round 6) no delivered trade was dropped by a bounded buffer,
 * eviction or refusal (`historyGap` false; the source counts it as delivered) else STREAM_HISTORY_DROPPED; no read
 * older than maxSlotLag behind the live head at publish
 * (STALE_READ); and (Round 5) the frame carries every trade the source has received for the mint, checked synchronously
 * with the publish, else STREAM_TIP_MOVED (STREAM_HISTORY_DROPPED once the source no longer tracks the mint). Round 7: a
 * frame (c) refuses, or whose mint the source no longer tracks, is refused before any read. Re-reads share ONE budget
 * per frame: 1 + lagRetries quorum rounds in total,
 * across lag retries and realignment. Realignment is only a way to reach that gate: agreed state earlier than
 * the frame's tip -> the providers lag, re-read (bounded) then STALE_READ; otherwise wait (streamWaitMs; woken at once
 * when the chain becomes unclosable) for the stream to link the agreed state, then take the frame at the NEWEST tip
 * (`frameNow`, never a prefix of delivered trades), reuse the reads if they align with it, else read it fresh (at most
 * realignRounds times). A queued frame of the same mint at or behind a realigned frame's tip is superseded (one per tip).
 * Round 8, rebuilt in round 11 (chain history, the completeness proof): the gate never trusts the relay's bounded memory,
 * nor (round 11) an RPC address index: Agave's getSignaturesForAddress reads the Blockstore address index, which
 * TransactionStatusService writes on its own thread with no confirmed-completeness gate, so two honest providers can omit
 * the same confirmed transactions. getBlock is gated (check_blockstore_writes_complete: -32014 until TSS wrote the slot).
 * So, after the account quorum, every provider lists the produced slots of [create slot, H] (getBlocks, confirmed;
 * H = the highest curve read slot of all providers; polled until H is confirmed) and reads each block (getBlock,
 * confirmed, transactionDetails 'accounts'; -32004 / -32014 polled within confirmWaitMs, else _UNCONFIRMED). The
 * successful transactions holding the curve WRITABLE (read-only references and failed ones change nothing) must be
 * exactly the create + every carried trade (by signature, at the same slot), the create slot first, every provider's
 * read slot produced; and all providers must list the same slots and the same full signatures: one provider never
 * decides a slot was skipped. Else CHAIN_HISTORY_MISMATCH (or _MISSING / _MALFORMED / _TOO_LONG past maxHistorySlots).
 */
import { createHash } from 'node:crypto';
import { RPC_BELOW_MIN_CONTEXT_SLOT, assertDisarmed, jsonExact } from './meme_rpc_jito.mjs';
import { isBlockedProtocol } from '../sol_jito_bot/sol_rpc_safety.mjs';
import { DEFAULT_PUBKEY, PUMP_PROGRAM_ID, WSOL_MINT, base58Decode, base58Encode, base64Strict } from './pump_event_decoder.mjs';
import { associatedTokenAddress, findProgramAddress } from './solana_pda.mjs';

export const PUMP_EVIDENCE_SCHEMA = 'apex.meme_jito.pump_evidence.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const TOKEN_PROGRAM_ID = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA';
export const TOKEN_2022_PROGRAM_ID = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb';
export const BONDING_CURVE_DISCRIMINATOR = createHash('sha256').update('account:BondingCurve').digest().subarray(0, 8);
/** Token-2022 mint extensions that move no tokens and hold no authority over balances; anything else refuses. */
export const SAFE_MINT_EXTENSIONS = Object.freeze(new Map([[18, 'MetadataPointer'], [19, 'TokenMetadata']]));
export const ENRICHER_DEFAULTS = Object.freeze({
  maxSlotLag: 4, maxReadMs: 2_000, maxInFlight: 8, maxQueued: 4_096, maxHolders: 20, lagRetries: 2, lagRetryMs: 150, streamWaitMs: 400,
  realignRounds: 2, confirmWaitMs: 1_200, confirmPollMs: 100, maxHistorySlots: 64, maxCachedBlocks: 1_024,
});

export class EvidenceRefusal extends Error {
  constructor(code) { super(code); this.code = code; }
}
const refuse = (code) => { throw new EvidenceRefusal(code); };
/** Curve reserves as one exact key (the source records one per CreateEvent / TradeEvent it delivers). */
export const curveStateKey = (c) => [c.virtualSolReserves, c.virtualTokenReserves, c.realSolReserves, c.realTokenReserves].map(String).join(':');
const [MINT_LEN, ACCOUNT_LEN] = [82, 165];
// BondingCurve: discriminator + 5 x u64 + complete + creator = 81 bytes; + is_mayhem_mode + is_cashback_coin + quote_mint = 115
// 206-byte curves end with a pubkey at 174..206 (tax_exempt_creator); it is only checked against the Drift blocklist.
const [CURVE_CORE, CURVE_QUOTE_END, CURVE_TAX_EXEMPT, CURVE_FULL] = [81, 115, 174, 206];

function accountBytes(account, owner, code) {
  if (account === null || account === undefined) refuse(`${code}_MISSING`);
  if (typeof account !== 'object' || !Array.isArray(account.data) || account.data[1] !== 'base64') refuse(`${code}_MALFORMED`);
  if (!owner.includes(account.owner)) refuse(`${code}_WRONG_OWNER`);
  try { return base64Strict(account.data[0], 16_384); } catch { return refuse(`${code}_MALFORMED`); }
}

function coption(buf, offset, code) {
  const tag = buf.readUInt32LE(offset);
  if (tag > 1) refuse(`${code}_MALFORMED`);
  return tag === 1 ? base58Encode(buf, offset + 4, offset + 36) : null; // a revoked key keeps its stale body; tag decides
}

/** SPL Token / Token-2022 mint. Returns authorities, supply (BigInt), decimals and the Token-2022 extension types. */
export function decodeMintAccount(account) {
  const buf = accountBytes(account, [TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID], 'MINT');
  const t22 = account.owner === TOKEN_2022_PROGRAM_ID;
  if (buf.length !== MINT_LEN && !(t22 && buf.length > ACCOUNT_LEN + 1)) refuse('MINT_WRONG_SIZE');
  if (buf[45] !== 1) refuse('MINT_MALFORMED');
  const extensions = [];
  const pointer = []; // MetadataPointer { authority, metadata_address } (OptionalNonZeroPubkey: zeros = none)
  if (buf.length > MINT_LEN) {
    if (buf.subarray(MINT_LEN, ACCOUNT_LEN).some((b) => b !== 0) || buf[ACCOUNT_LEN] !== 1) refuse('MINT_MALFORMED');
    let o = ACCOUNT_LEN + 1;
    while (o + 4 <= buf.length) {
      const type = buf.readUInt16LE(o);
      const length = buf.readUInt16LE(o + 2);
      if (type === 0) break;
      if (o + 4 + length > buf.length || extensions.includes(type)) refuse('MINT_MALFORMED');
      extensions.push(type);
      if (type === 18 && length === 64) pointer.push(base58Encode(buf, o + 4, o + 36), base58Encode(buf, o + 36, o + 68));
      o += 4 + length;
    }
    if (buf.subarray(o).some((b) => b !== 0)) refuse('MINT_MALFORMED');
  }
  return {
    program: account.owner, mintAuthority: coption(buf, 0, 'MINT'), supply: buf.readBigUInt64LE(36), decimals: buf[44],
    freezeAuthority: coption(buf, 46, 'MINT'), extensions, metadataPointerKeys: pointer.filter((k) => k !== DEFAULT_PUBKEY),
  };
}

/** SPL Token / Token-2022 token account (base 165 bytes; Token-2022 TLV after AccountType = 2 is not needed here). */
export function decodeTokenAccount(account, program, code = 'HOLDER') {
  const buf = accountBytes(account, [program], code);
  if (buf.length !== ACCOUNT_LEN && !(program === TOKEN_2022_PROGRAM_ID && buf.length > ACCOUNT_LEN && buf[ACCOUNT_LEN] === 2)) {
    refuse(`${code}_WRONG_SIZE`);
  }
  if (buf[108] !== 1 && buf[108] !== 2) refuse(`${code}_MALFORMED`);
  return { mint: base58Encode(buf, 0, 32), owner: base58Encode(buf, 32, 64), amount: buf.readBigUInt64LE(64), frozen: buf[108] === 2 };
}

/** pump `BondingCurve` (IDL field order). Required core through `creator`; later fields only if fully present. */
export function decodeBondingCurveAccount(account) {
  const buf = accountBytes(account, [PUMP_PROGRAM_ID], 'CURVE');
  if (buf.length < CURVE_CORE) refuse('CURVE_WRONG_SIZE');
  if (!buf.subarray(0, 8).equals(BONDING_CURVE_DISCRIMINATOR)) refuse('CURVE_MALFORMED');
  const u64 = (i) => buf.readBigUInt64LE(8 + i * 8);
  const bool = (o) => (buf[o] > 1 ? refuse('CURVE_MALFORMED') : buf[o] === 1);
  const curve = {
    virtualTokenReserves: u64(0), virtualSolReserves: u64(1), realTokenReserves: u64(2), realSolReserves: u64(3),
    tokenTotalSupply: u64(4), complete: bool(48), creator: base58Encode(buf, 49, 81), quoteMint: DEFAULT_PUBKEY,
  };
  if (buf.length >= CURVE_QUOTE_END) curve.quoteMint = (bool(81), bool(82), base58Encode(buf, 83, 115));
  if (buf.length >= CURVE_FULL) curve.taxExemptCreator = base58Encode(buf, CURVE_TAX_EXEMPT, CURVE_FULL);
  return curve;
}

const slotOf = (result, code) => (Number.isSafeInteger(result?.context?.slot) ? result.context.slot : refuse(`${code}_MALFORMED`));
const BONDING_CURVE_SEED = Buffer.from('bonding-curve');

/** Canonical pump bonding curve PDA for a mint (findProgramAddress(["bonding-curve", mint], PUMP_PROGRAM_ID)). */
export const bondingCurveAddress = (mint) => findProgramAddress([BONDING_CURVE_SEED, base58Decode(mint, 32)], PUMP_PROGRAM_ID).address;

const addressCache = new Map(); // `${mint}|${tokenProgram}` -> { curve, curveAta }; bounded FIFO, pure (derived values only)

/** The addresses a frame's reads must use: the canonical curve and the curve's associated token account for the mint. */
export function pumpAddresses(launch) {
  const program = launch.tokenProgram ?? TOKEN_PROGRAM_ID;
  const cacheKey = `${launch.asset}|${program}`;
  let derived = addressCache.get(cacheKey);
  if (!derived) {
    try {
      const curve = bondingCurveAddress(launch.asset);
      derived = Object.freeze({ curve, curveAta: associatedTokenAddress(curve, launch.asset, program) });
    } catch {
      return refuse('CURVE_NOT_CANONICAL');
    }
    if (addressCache.size >= 8_192) addressCache.delete(addressCache.keys().next().value);
    addressCache.set(cacheKey, derived);
  }
  if (launch.bondingCurve !== derived.curve) refuse('CURVE_NOT_CANONICAL');
  return derived;
}

/**
 * Pure: frame + raw RPC results -> evidence events, or throws EvidenceRefusal. `reads` = { accounts, largest, holders }
 * (getMultipleAccounts [mint, curve, curve ATA], getTokenLargestAccounts, getMultipleAccounts [largest addresses]), each
 * with `readMs`; `startMs` when the first request left; `headSlot` the chain head when the reads finished.
 */
export function pumpEvidenceFromReads(frame, reads, { maxSlotLag = ENRICHER_DEFAULTS.maxSlotLag, maxReadMs = ENRICHER_DEFAULTS.maxReadMs } = {}) {
  const { launch } = frame;
  if (typeof launch.bondingCurve !== 'string') refuse('CURVE_ADDRESS_MISSING');
  const { curveAta } = pumpAddresses(launch);
  const launchAt = launch.at;
  const minSlot = Math.max(frame.candidateSource?.slot ?? launchAt.slot, launchAt.slot, reads.floor ?? 0);
  const slots = [slotOf(reads.accounts, 'MINT'), slotOf(reads.largest, 'LARGEST'), slotOf(reads.holders, 'HOLDER')];
  const head = Math.max(reads.headSlot ?? 0, frame.decision.slot, ...slots);
  if (Math.max(...slots) - Math.min(...slots) > maxSlotLag || slots[2] < slots[1]) refuse('STALE_READ'); // F-2 (2)
  const fresh = (slot, readMs) => {
    if (!Number.isFinite(readMs) || readMs < launchAt.ms) refuse('STALE_READ'); // F-3: never stamp evidence before launch
    if (slot < minSlot || head - slot > maxSlotLag || readMs - reads.startMs > maxReadMs || readMs < reads.startMs) refuse('STALE_READ');
    return { slot, readMs };
  };
  const accSrc = fresh(slots[0], reads.accounts.readMs);
  const listSrc = fresh(slots[1], reads.largest.readMs);
  const holdSrc = fresh(slots[2], reads.holders.readMs);
  const [mintAcc, curveAcc, ataAcc] = Array.isArray(reads.accounts.value) && reads.accounts.value.length === 3 ? reads.accounts.value : refuse('MINT_MALFORMED');
  const mint = decodeMintAccount(mintAcc);
  if (launch.tokenProgram && launch.tokenProgram !== mint.program) refuse('MINT_WRONG_OWNER');
  const bad = mint.extensions.find((type) => !SAFE_MINT_EXTENSIONS.has(type));
  if (bad !== undefined) refuse(`TOKEN2022_EXTENSION_${bad}`);
  if (mint.supply !== BigInt(launch.supply)) refuse('SUPPLY_MISMATCH');
  const curve = decodeBondingCurveAccount(curveAcc);
  if (curve.complete) refuse('CURVE_COMPLETE');
  if (curve.quoteMint !== DEFAULT_PUBKEY && curve.quoteMint !== WSOL_MINT) refuse('NON_SOL_QUOTE');
  if (curve.tokenTotalSupply !== mint.supply || curve.virtualTokenReserves < 1n) refuse('SUPPLY_MISMATCH');
  // F-1: the curve's own token account (same request, same slot) is for this mint and backs the curve's real reserves.
  const ata = decodeTokenAccount(ataAcc, mint.program, 'CURVE_ATA');
  if (ata.mint !== launch.asset || ata.owner !== launch.bondingCurve) refuse('CURVE_ATA_MISMATCH');
  if (ata.amount < curve.realTokenReserves) refuse('CURVE_RESERVES_UNBACKED');

  const list = reads.largest.value;
  const maxHolders = ENRICHER_DEFAULTS.maxHolders;
  if (!Array.isArray(list) || !list.length || list.length > maxHolders) refuse('LARGEST_MALFORMED');
  const listed = list.map((row) => (typeof row?.address === 'string' && typeof row.amount === 'string' && /^\d{1,20}$/.test(row.amount)
    ? BigInt(row.amount) : refuse('LARGEST_MALFORMED')));
  if (new Set(list.map((row) => row.address)).size !== list.length) refuse('LARGEST_MALFORMED');
  if (!Array.isArray(reads.holders.value) || reads.holders.value.length !== list.length) refuse('HOLDER_MALFORMED');
  const byOwner = new Map();
  let total = 0n;
  reads.holders.value.forEach((raw, i) => {
    const acct = decodeTokenAccount(raw, mint.program);
    if (acct.mint !== launch.asset) refuse('HOLDER_WRONG_MINT');
    if (acct.amount !== listed[i]) refuse('HOLDER_SKEW'); // F-2 (1): the re-read must be the state that was listed
    byOwner.set(acct.owner, (byOwner.get(acct.owner) ?? 0n) + acct.amount);
    total += acct.amount;
  });
  // State fingerprint for the provider quorum: decoded bytes and exact amounts only, holder rows sorted by address.
  const fp = createHash('sha256');
  const addBytes = (acc) => fp.update(`${acc.owner}\0`).update(Buffer.from(acc.data[0], 'base64')).update('\0');
  [mintAcc, curveAcc, ataAcc].forEach(addBytes);
  const rows = list.map((row, i) => [row.address, listed[i], reads.holders.value[i]]).sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  for (const [address, amount, raw] of rows) {
    fp.update(`${address}=${amount}\0`);
    addBytes(raw);
  }
  for (const key of [mint.mintAuthority, mint.freezeAuthority, curve.creator, curve.taxExemptCreator, ...mint.metadataPointerKeys, ...byOwner.keys()]) {
    if (key && isBlockedProtocol(key)) refuse('BLOCKED_PROTOCOL_DRIFT');
  }
  if (total > mint.supply) refuse('HOLDER_MALFORMED');
  if (list.length < maxHolders && total !== mint.supply) refuse('HOLDER_SKEW'); // a short list is every account
  if (list.length === maxHolders && total < mint.supply && byOwner.size < list.length) refuse('HOLDER_SPLIT'); // F-2 (3)
  // F-3: a read in launch's own millisecond sorts at or after the launch event, never before it.
  const stampAt = (src) => ({ slot: src.slot, ms: src.readMs, index: src.readMs === launchAt.ms ? launchAt.index ?? 0 : 0 });
  const tag = `pe:${accSrc.slot}:${launch.asset.slice(0, 20)}`;
  const authority = {
    kind: 'authority', ref: `${tag}:auth`, at: stampAt(accSrc), seen: stampAt(accSrc),
    mintLive: mint.mintAuthority !== null, freezeLive: mint.freezeAuthority !== null, lpLocked: true,
    source: { mint: accSrc, curve: accSrc },
  };
  const liquidity = {
    kind: 'liquidity', ref: `${tag}:curve`, at: stampAt(accSrc), seen: stampAt(accSrc), source: { curve: accSrc },
    fdvLamports: (curve.virtualSolReserves * mint.supply / curve.virtualTokenReserves).toString(), realLamports: curve.realSolReserves.toString(),
  };
  const holders = {
    kind: 'holders', ref: `pe:${holdSrc.slot}:${launch.asset.slice(0, 20)}:holders`, at: stampAt(holdSrc), seen: stampAt(holdSrc),
    balances: [...byOwner].map(([owner, amount]) => [owner, amount.toString()]), excluded: [launch.bondingCurve],
    source: { largest: listSrc, owners: holdSrc },
  };
  const summary = {
    schema: PUMP_EVIDENCE_SCHEMA, ok: true, tokenProgram: mint.program, decimals: mint.decimals, extensions: mint.extensions,
    curveAta, curveAtaAmount: ata.amount.toString(),
    curve: Object.fromEntries(Object.entries(curve).map(([k, v]) => [k, typeof v === 'bigint' ? v.toString() : v])),
  };
  const maxMs = Math.max(accSrc.readMs, listSrc.readMs, holdSrc.readMs);
  return {
    events: [authority, liquidity, holders], summary, maxSlot: Math.max(...slots), minSlot: Math.min(...slots), maxMs,
    maxIndex: maxMs === launchAt.ms ? launchAt.index ?? 0 : 0, fingerprint: fp.digest('hex'),
  };
}

/**
 * Pure quorum. `outcomes[i]` per provider: { reads } (reads.floor = the minContextSlot it was asked at) | { refusal } |
 * null (no answer: transport / RPC error, e.g. -32016 below minContextSlot). Each READ is judged by its own context slot:
 * a provider with any read below its floor (getTokenLargestAccounts takes no minContextSlot, so its returned slot is the
 * only check) is lagging, never agreement. With `canRetry`, returns { retry: [provider indices], retryAt } for the
 * lagging providers, those of `retrying` that still did not answer, and (when valid states differ) every provider with any
 * read below the highest slot read; else the agreed evidence or a refusal.
 */
export function pumpEvidenceFromQuorum(frame, outcomes, { startMs, headSlot, canRetry = false, retrying = [] }, limits = {}) {
  const answers = outcomes.map((o) => {
    if (o?.behindFloor !== undefined) return { lag: o.behindFloor, floor: o.behindFloor }; // -32016: up, but below its floor
    if (!o?.reads) return o ?? null;
    try {
      const slots = [slotOf(o.reads.accounts, 'MINT'), slotOf(o.reads.largest, 'LARGEST'), slotOf(o.reads.holders, 'HOLDER')];
      const floors = o.reads.floors ?? [o.reads.floor, o.reads.floor, o.reads.floor];
      if (slots.some((slot, k) => slot < floors[k])) return { lag: Math.max(...slots), floor: Math.max(...floors) };
      return { evidence: pumpEvidenceFromReads(frame, { ...o.reads, startMs, headSlot }, limits) };
    } catch (error) {
      if (error instanceof EvidenceRefusal) return { refusal: error.code };
      throw error;
    }
  });
  if (answers.every((a) => a === null)) throw new Error('no RPC provider answered');
  const refused = answers.find((a) => a?.refusal);
  if (refused) refuse(refused.refusal); // one provider reading an unprovable state is enough to refuse (fail closed)
  const valid = answers.flatMap((a) => (a?.evidence ? [a.evidence] : []));
  const split = new Set(valid.map((e) => e.fingerprint)).size > 1;
  const retryAt = Math.max(...answers.flatMap((a) => (a?.evidence ? [a.evidence.maxSlot] : a?.lag !== undefined ? [a.lag, a.floor] : [])));
  const retry = answers.flatMap((a, i) => ((a?.lag !== undefined || (a === null && retrying.includes(i)) || (split && a?.evidence?.minSlot < retryAt)) ? [i] : []));
  if (canRetry && retry.length) return { retry, retryAt };
  if (split) refuse('EVIDENCE_PROVIDER_MISMATCH');
  if (answers.some((a) => a?.lag !== undefined)) refuse('STALE_READ'); // still below its floor after every re-read
  // every configured provider must answer at its floor: a missing or lagging answer is never agreement (nor outvoted)
  if (valid.length < 2 || valid.length < answers.length) refuse('EVIDENCE_QUORUM_UNMET');
  const latest = valid.reduce((a, b) => (b.maxMs > a.maxMs ? b : a)); // evidence exists once the last answer is in
  return {
    ...latest, maxSlot: Math.max(...valid.map((e) => e.maxSlot)), minSlot: Math.min(...valid.map((e) => e.minSlot)),
  };
}

/**
 * Reads every distinct provider in parallel (nothing about a provider is cached between frames), then the quorum. Lagging
 * providers are re-read at the leader's slot at most `lagRetries` times; every re-read after the first waits `lagRetryMs`
 * (a provider one slot behind catches up within a slot). `behind(state)` true: every provider agrees on a curve state the
 * frame's own trades already passed, so all are re-read on the same budget, then STALE_READ. Honest providers in step:
 * one parallel round, no retry.
 */
export async function readPumpQuorum(rpc, frame, { commitment = 'processed', nowFn = () => Date.now(), headSlotFn = () => 0, limits = {}, behind = null, budget = null, blocks = new BlockWritesCache() } = {}) {
  if (!(rpc?.providerCount >= 2) || typeof rpc.callProvider !== 'function') refuse('EVIDENCE_NEEDS_TWO_RPC_HOSTS');
  const { lagRetries, lagRetryMs } = { ...ENRICHER_DEFAULTS, ...limits };
  const extra = budget ?? { left: lagRetries, used: 0 }; // re-read rounds; the enricher shares ONE budget per frame
  const startMs = nowFn();
  const readOne = (i, minContextSlot = pumpReadFloor(frame)) => readPumpAccounts({ call: (m, p) => rpc.callProvider(i, m, p) }, frame, { commitment, nowFn, minContextSlot })
    .then((reads) => ({ reads }), (error) => (error instanceof EvidenceRefusal ? { refusal: error.code }
      : error?.code === RPC_BELOW_MIN_CONTEXT_SLOT ? { behindFloor: error.floor ?? minContextSlot } : null));
  const outcomes = await Promise.all(Array.from({ length: rpc.providerCount }, (_, i) => readOne(i)));
  let decodeNs = 0n;
  let retrying = [];
  for (;;) {
    const t0 = process.hrtime.bigint();
    let result = pumpEvidenceFromQuorum(frame, outcomes, { startMs, headSlot: headSlotFn(), canRetry: extra.left > 0, retrying }, limits);
    if (!result.retry && behind?.(curveStateKey(result.summary.curve))) {
      if (extra.left <= 0) refuse('STALE_READ');
      result = { retry: outcomes.map((_, i) => i), retryAt: Math.max(result.maxSlot, pumpReadFloor(frame)) };
    }
    decodeNs += process.hrtime.bigint() - t0;
    if (!result.retry) { // round 11: every provider's chain history up to the highest curve read (frameAlignment checks it)
      const curveSlots = outcomes.map((o) => o.reads.accounts.context.slot);
      const histories = await readChainHistories(rpc, frame, curveSlots, { ...ENRICHER_DEFAULTS, ...limits }, blocks);
      return { ...result, histories, startMs, decodeUs: Number(decodeNs) / 1_000 };
    }
    if (extra.used++ > 0) await new Promise((resolve) => setTimeout(resolve, lagRetryMs));
    extra.left--;
    const again = await Promise.all(result.retry.map((i) => readOne(i, result.retryAt)));
    result.retry.forEach((i, k) => { outcomes[i] = again[k]; });
    retrying = result.retry;
  }
}

/** A frame's floor (reads and the publish gate): its launch and trigger slots and the slot of every trade it carries. */
export function pumpReadFloor(frame) {
  let floor = Math.max(frame.launch.at.slot, frame.candidateSource?.slot ?? 0, frame.candidateSource?.curveTip?.slot ?? 0);
  for (const e of frame.events ?? []) if (e.kind === 'buy' || e.kind === 'sell') floor = Math.max(floor, e.at.slot);
  return floor;
}

/** (c) from the frame alone, so it is decided before any read: its list is truncated, or the source dropped a delivered trade. */
export function historyRefusal(frame) {
  const cs = frame.candidateSource;
  if (cs?.historyOverflow !== false) return 'TRADE_HISTORY_OVERFLOW';
  return cs.historyGap !== false ? 'STREAM_HISTORY_DROPPED' : null; // round 6
}

/**
 * THE publish invariant (pure; see the header): null when `evidence` may complete `frame`, else the refusal code. (b) is
 * order-free (some closed order of the frame's own trades; see closedChainEnd), so it trusts no arrival order or link
 * annotation. Fast path: the trades already chain in list order (one join per trade, no parsing).
 */
export function frameAlignment(frame, evidence) {
  const cs = frame.candidateSource;
  const history = historyRefusal(frame);
  if (history) return history;
  if (typeof cs.curveRoot !== 'string' || !Array.isArray(cs.curvePosts)) return 'STREAM_TRADE_GAP';
  let posts = null; // the source lists posts in trade order; a lookup only if that ever differs
  const steps = [];
  const r = cs.curveRoot.split(':').map(BigInt); // virtualSol : virtualToken : realSol : realToken
  let end = cs.curveRoot; // the list-order walk's state, null once the list order is not itself a closed chain
  for (const e of frame.events) {
    if (e.kind !== 'buy' && e.kind !== 'sell') continue;
    const row = cs.curvePosts[steps.length];
    const post = row?.[0] === e.ref ? row[1] : (posts ??= new Map(cs.curvePosts)).get(e.ref);
    if (typeof post !== 'string') return 'STREAM_TRADE_GAP';
    const [sol, tok] = e.kind === 'buy' ? [BigInt(e.lamports), -BigInt(e.quantity)] : [-BigInt(e.lamports), BigInt(e.quantity)];
    const slot = Number(e.at.slot);
    if (end !== null) {
      r[0] += sol; r[1] += tok; r[2] += sol; r[3] += tok;
      end = (!steps.length || slot >= steps.at(-1).slot) && r.join(':') === post ? post : null;
    }
    steps.push({ slot, post, sol, tok });
  }
  end ??= closedChainEnd(cs.curveRoot, steps.map(({ slot, post, sol, tok }) => {
    const q = post.split(':').map(BigInt); // pre = the trade's own post minus its own amounts
    return { slot, post, pre: [q[0] - sol, q[1] - tok, q[2] - sol, q[3] - tok].join(':') };
  }));
  if (end !== curveStateKey(evidence.summary.curve)) return 'STREAM_TRADE_GAP'; // (b)
  if (evidence.minSlot < pumpReadFloor(frame)) return 'STALE_READ'; // (a)
  const histories = evidence.histories;
  if (!Array.isArray(histories) || histories.length < 2) return 'CHAIN_HISTORY_MISSING';
  for (const h of histories) {
    const code = chainHistoryRefusal(frame, h);
    if (code) return code;
  }
  // round 11: one produced-slot set and one full signature per transaction on every provider, reaching every curve read
  const one = JSON.stringify(histories[0].blocks);
  if (histories.some((h) => h.through !== histories[0].through || JSON.stringify(h.blocks) !== one)) return 'CHAIN_HISTORY_MISMATCH';
  return histories[0].through === Math.max(...histories.map((h) => h.curveSlot)) ? null : 'CHAIN_HISTORY_MISMATCH';
}

const sig20 = (ref) => (typeof ref === 'string' ? ref.split(':')[2] : undefined); // pf:<slot>:<signature[0..20)>:<index>
const SIGNATURE_RE = /^[1-9A-HJ-NP-Za-km-z]{64,88}$/;
/** Round 9: a TransactionError is null (success), a string or a non-array object; anything else (false, 0, []) is malformed. */
// Round 12: a TransactionError is exactly one known variant (solana-sdk transaction-error/src/lib.rs): a unit variant as
// its name, a data variant as a one-key object. Anything else ({}, an unknown name, false, []) is malformed, not "failed".
const TX_ERR_UNIT = new Set(['AccountInUse', 'AccountLoadedTwice', 'AccountNotFound', 'ProgramAccountNotFound',
  'InsufficientFundsForFee', 'InvalidAccountForFee', 'AlreadyProcessed', 'BlockhashNotFound', 'CallChainTooDeep',
  'MissingSignatureForFee', 'InvalidAccountIndex', 'SignatureFailure', 'InvalidProgramForExecution', 'SanitizeFailure',
  'ClusterMaintenance', 'AccountBorrowOutstanding', 'WouldExceedMaxBlockCostLimit', 'UnsupportedVersion',
  'InvalidWritableAccount', 'WouldExceedMaxAccountCostLimit', 'WouldExceedAccountDataBlockLimit', 'TooManyAccountLocks',
  'AddressLookupTableNotFound', 'InvalidAddressLookupTableOwner', 'InvalidAddressLookupTableData',
  'InvalidAddressLookupTableIndex', 'InvalidRentPayingAccount', 'WouldExceedMaxVoteCostLimit',
  'WouldExceedAccountDataTotalLimit', 'MaxLoadedAccountsDataSizeExceeded', 'InvalidLoadedAccountsDataSizeLimit',
  'ResanitizationNeeded', 'UnbalancedTransaction', 'ProgramCacheHitMaxLimit', 'CommitCancelled', 'BailOut']);
const TX_ERR_DATA = new Set(['InstructionError', 'DuplicateInstruction', 'InsufficientFundsForRent', 'ProgramExecutionTemporarilyRestricted']);
const txErrShape = (err) => {
  if (err === null) return true;
  if (typeof err === 'string') return TX_ERR_UNIT.has(err);
  if (typeof err !== 'object' || Array.isArray(err)) return false;
  const keys = Object.keys(err);
  return keys.length === 1 && TX_ERR_DATA.has(keys[0]) && err[keys[0]] !== null && err[keys[0]] !== undefined;
};

/**
 * Round 11, pure: null when one provider's history `{ through, curveSlot, blocks: [[slot, signatures]] }` (every produced
 * slot of [create slot, through], ascending, each with the successful transactions holding the curve writable) is
 * exactly the frame's transactions: the create and every carried trade (20-char prefix, same slot), nothing else; the
 * first produced slot is the create slot, the last is `through`, and the provider's own curve read slot is produced.
 */
export function chainHistoryRefusal(frame, history) {
  const { blocks, through, curveSlot } = history ?? {};
  if (!Array.isArray(blocks) || !Number.isSafeInteger(through) || !Number.isSafeInteger(curveSlot)) return 'CHAIN_HISTORY_MISSING';
  const want = new Map([[sig20(frame.launch.ref), frame.launch.at.slot]]);
  for (const e of frame.events) if (e.kind === 'buy' || e.kind === 'sell') want.set(sig20(e.ref), e.at.slot);
  const got = new Map();
  let last = -1;
  for (const block of blocks) {
    const [slot, signatures] = Array.isArray(block) ? block : [];
    if (!Number.isSafeInteger(slot) || slot <= last || !Array.isArray(signatures)) return 'CHAIN_HISTORY_MALFORMED';
    last = slot;
    for (const sig of signatures) { // a repeated transaction (same prefix) is malformed, never one entry
      if (typeof sig !== 'string' || !SIGNATURE_RE.test(sig) || got.has(sig.slice(0, 20))) return 'CHAIN_HISTORY_MALFORMED';
      got.set(sig.slice(0, 20), slot);
    }
  }
  if (blocks[0]?.[0] !== frame.launch.at.slot || last !== through || !blocks.some(([slot]) => slot === curveSlot)) return 'CHAIN_HISTORY_MISMATCH';
  if (got.size !== want.size || [...want].some(([sig, slot]) => got.get(sig) !== slot)) return 'CHAIN_HISTORY_MISMATCH';
  return null;
}

/**
 * Round 11: the successful transactions of one getBlock answer (transactionDetails 'accounts') that hold each of `curves`
 * as a WRITABLE account, by curve. A malformed block, transaction, account row or err refuses; a repeated one too.
 */
export function blockCurveWrites(block, curves) {
  if (!block || typeof block !== 'object' || !Array.isArray(block.transactions)) refuse('CHAIN_HISTORY_MALFORMED');
  const out = new Map([...curves].map((c) => [c, []]));
  const seen = new Set();
  for (const t of block.transactions) {
    const [sig] = Array.isArray(t?.transaction?.signatures) ? t.transaction.signatures : [];
    const keys = t?.transaction?.accountKeys;
    if (typeof sig !== 'string' || !SIGNATURE_RE.test(sig) || seen.has(sig) || !Array.isArray(keys) || typeof t.meta !== 'object' ||
        t.meta === null || !txErrShape(t.meta.err)) refuse('CHAIN_HISTORY_MALFORMED');
    seen.add(sig);
    for (const k of keys) {
      if (typeof k?.pubkey !== 'string' || typeof k.writable !== 'boolean') refuse('CHAIN_HISTORY_MALFORMED');
      if (t.meta.err === null && k.writable) out.get(k.pubkey)?.push(sig);
    }
  }
  return out;
}

/**
 * Round 11: each provider's verified per-slot curve writes (bounded, insertion-ordered). One block read indexes every
 * curve asked for so far (a frame's later slots are shared by every mint in flight); a curve not indexed when the block
 * was read is a miss and refetches. Keyed by provider: one provider's block is never another's agreement.
 */
export class BlockWritesCache {
  constructor(max = ENRICHER_DEFAULTS.maxCachedBlocks) { Object.assign(this, { max, blocks: new Map(), curves: new Set() }); }

  async writes(provider, slot, curve, fetchBlock) {
    this.curves.delete(curve);
    this.curves.add(curve);
    if (this.curves.size > 4 * this.max) this.curves.delete(this.curves.values().next().value);
    const key = `${provider}:${slot}`;
    let entry = this.blocks.get(key);
    if (!entry?.curves.has(curve)) {
      const curves = new Set(this.curves);
      entry = { curves, writes: fetchBlock().then((block) => blockCurveWrites(block, curves)) };
      this.blocks.delete(key);
      this.blocks.set(key, entry);
      entry.writes.catch(() => { if (this.blocks.get(key) === entry) this.blocks.delete(key); }); // a failure is never cached
      if (this.blocks.size > this.max) this.blocks.delete(this.blocks.keys().next().value);
    }
    return (await entry.writes).get(curve);
  }
}

const NOT_YET = new Set([-32004, -32014]); // BlockNotAvailable / BlockStatusNotAvailableYet (TSS has not written the slot)
const SKIPPED = new Set([-32007, -32009]); // SlotSkipped / LongTermStorageSlotSkipped
const BLOCK_CONFIG = Object.freeze({ commitment: 'confirmed', encoding: 'json', transactionDetails: 'accounts', rewards: false, maxSupportedTransactionVersion: 0 });

/** Round 11: every provider's `{ through, curveSlot, blocks }` over [create slot, max curve read slot], in parallel. */
async function readChainHistories(rpc, frame, curveSlots, limits, cache) {
  const { confirmWaitMs, confirmPollMs, maxHistorySlots } = limits;
  const [from, through, curve] = [frame.launch.at.slot, Math.max(...curveSlots), frame.launch.bondingCurve];
  const deadline = performance.now() + confirmWaitMs;
  const later = async () => {
    if (performance.now() >= deadline) refuse('CHAIN_HISTORY_UNCONFIRMED');
    await new Promise((resolve) => setTimeout(resolve, confirmPollMs));
  };
  const one = async (i) => {
    const call = (m, p) => rpc.callProvider(i, m, p);
    let slots;
    for (;;) { // the provider's confirmed fork must reach H (getBlocks stops at its confirmed slot)
      slots = await call('getBlocks', [from, through, { commitment: 'confirmed' }]);
      if (!Array.isArray(slots) || slots.some((s, k) => !Number.isSafeInteger(s) || s < from || s > through || s <= slots[k - 1])) refuse('CHAIN_HISTORY_MALFORMED');
      if (slots.at(-1) === through) break;
      await later();
    }
    if (slots.length > maxHistorySlots) refuse('CHAIN_HISTORY_TOO_LONG');
    const blocks = await Promise.all(slots.map(async (slot) => {
      for (;;) {
        try {
          return [slot, await cache.writes(i, slot, curve, () => call('getBlock', [slot, BLOCK_CONFIG]))];
        } catch (error) {
          if (SKIPPED.has(error?.rpcCode)) refuse('CHAIN_HISTORY_MALFORMED'); // listed as produced, then called skipped
          if (!NOT_YET.has(error?.rpcCode)) throw error;
          await later();
        }
      }
    }));
    return { through, curveSlot: curveSlots[i], blocks };
  };
  return Promise.all(curveSlots.map((_, i) => one(i).catch((error) => {
    throw error instanceof EvidenceRefusal ? error : new EvidenceRefusal('CHAIN_HISTORY_MISSING');
  })));
}

/**
 * (b), Round 5: the state a CLOSED chain of `steps` ({slot, pre, post}) reaches from `root`, or null. Some order of the
 * steps, slots non-decreasing, must have each pre == the previous post, starting at `root`; a sum alone accepts trades
 * from a later, unconnected state that net to zero. Order-free and linear: per slot, the steps must form one Euler trail
 * from the current tip (every state balanced except tip +1 / end -1, all steps reachable from the tip).
 */
export function closedChainEnd(root, steps) {
  const bySlot = new Map();
  for (const s of steps) (bySlot.get(s.slot) ?? bySlot.set(s.slot, []).get(s.slot)).push(s);
  let tip = root;
  const edge = (map, a, b) => (map.get(a) ?? map.set(a, []).get(a)).push(b);
  for (const slot of [...bySlot.keys()].sort((a, b) => a - b)) {
    const balance = new Map();
    const near = new Map(); // undirected adjacency
    for (const { pre, post } of bySlot.get(slot)) {
      balance.set(pre, (balance.get(pre) ?? 0) + 1);
      balance.set(post, (balance.get(post) ?? 0) - 1);
      edge(near, pre, post);
      edge(near, post, pre);
    }
    const plus = [...balance].filter(([, b]) => b > 0);
    const minus = [...balance].filter(([, b]) => b < 0);
    if (plus.length > 1 || minus.length > 1 || [...plus, ...minus].some(([, b]) => Math.abs(b) > 1)) return null;
    if (plus.length && plus[0][0] !== tip) return null;
    const seen = new Set([tip]);
    for (let todo = [tip]; todo.length;) for (const v of near.get(todo.pop()) ?? []) if (!seen.has(v)) { seen.add(v); todo.push(v); }
    if (![...near.keys()].every((v) => seen.has(v))) return null; // a step this slot's trail from the tip cannot reach
    tip = minus.length ? minus[0][0] : tip;
  }
  return tip;
}

/** The thin reader: one parallel round-trip (mint + curve + curve ATA, largest accounts), then one for the holder owners. */
export async function readPumpAccounts(rpc, frame, { commitment = 'processed', nowFn = () => Date.now(), minContextSlot: pinned } = {}) {
  if (typeof frame.launch.bondingCurve !== 'string') refuse('CURVE_ADDRESS_MISSING');
  const { curveAta } = pumpAddresses(frame.launch); // refuses a non-canonical curve before any request
  const minContextSlot = pinned ?? pumpReadFloor(frame);
  const startMs = nowFn();
  const stamped = (promise) => promise.then((result) => ({ ...result, readMs: nowFn() }));
  const [accounts, largest] = await Promise.all([
    stamped(rpc.call('getMultipleAccounts', [[frame.launch.asset, frame.launch.bondingCurve, curveAta], { encoding: 'base64', commitment, minContextSlot }])),
    stamped(rpc.call('getTokenLargestAccounts', [frame.launch.asset, { commitment }])),
  ]);
  const addresses = Array.isArray(largest.value) ? largest.value.slice(0, ENRICHER_DEFAULTS.maxHolders).map((row) => row?.address) : [];
  if (!addresses.length || addresses.some((a) => typeof a !== 'string')) refuse('LARGEST_MALFORMED');
  const holdersFloor = Math.max(minContextSlot, slotOf(largest, 'LARGEST'));
  const holders = await stamped(rpc.call('getMultipleAccounts', [addresses, { encoding: 'base64', commitment, minContextSlot: holdersFloor }]))
    .catch((error) => { throw Object.assign(error, { floor: holdersFloor }); });
  return { startMs, accounts, largest, holders, floor: minContextSlot, floors: [minContextSlot, minContextSlot, holdersFloor] };
}

// no read can change it (a chain-history mismatch on the newest tip is refused, not re-read: its next trade's frame follows)
const settled = (code) => code === null || code === 'TRADE_HISTORY_OVERFLOW' || code === 'STREAM_HISTORY_DROPPED' || code?.startsWith('CHAIN_HISTORY_');

/**
 * Stateful front: per-mint ordered, bounded, latest-wins; restamps decisions with one monotonic clock and hands each
 * frame (enriched or refused-without-evidence) to `onFrame`. Never relaxes a gate: a refusal only means no evidence.
 */
export class PumpEvidenceEnricher {
  constructor({ rpc, commitment = 'processed', headSlotFn = () => 0, nowFn = () => Date.now(), onFrame, streamChain = null, env = process.env, ...limits } = {}) {
    assertDisarmed(env);
    if (!rpc || (typeof rpc.call !== 'function' && typeof rpc.callProvider !== 'function')) throw new TypeError('a read-only RPC transport is required');
    if (!['processed', 'confirmed'].includes(commitment)) throw new RangeError('commitment must be processed or confirmed');
    if (streamChain && !['whenChained', 'isBehind', 'frameNow', 'tradesDelivered'].every((k) => typeof streamChain[k] === 'function')) {
      throw new TypeError('streamChain needs whenChained(mint, state, ms), isBehind(mint, state, seq), frameNow(mint) and tradesDelivered(mint)');
    }
    Object.assign(this, { rpc, commitment, headSlotFn, nowFn, env, onFrame, streamChain, limits: { ...ENRICHER_DEFAULTS, ...limits } });
    this.blocks = new BlockWritesCache(this.limits.maxCachedBlocks); // round 11: per-provider verified block writes
    this.inFlight = new Set();
    this.waiters = [];
    this.pending = new Map();
    this.clock = { slot: 0, ms: 0, index: -1 };
    this.latency = { decodeUs: [], batchMs: [] };
    this.stats = { submitted: 0, enriched: 0, superseded: 0, dropped: 0, emitErrors: 0, refused: {} };
  }

  submit(frame) {
    this.stats.submitted++;
    if (!frame?.launch || !frame?.decision) return void this.stats.dropped++;
    const mint = frame.launch.asset;
    if (!this.inFlight.has(mint) && this.inFlight.size < this.limits.maxInFlight) return void this.#start(mint, frame);
    if (this.pending.delete(mint)) this.stats.superseded++;
    else if (this.pending.size >= this.limits.maxQueued) return void this.stats.dropped++;
    this.pending.set(mint, frame); // latest wins; it starts only after this mint's in-flight frame has been emitted
  }

  /** Resolves when nothing is queued or in flight (tests, shutdown). */
  idle() {
    return this.inFlight.size || this.pending.size ? new Promise((resolve) => this.waiters.push(resolve)) : Promise.resolve();
  }

  async #start(mint, frame) {
    this.inFlight.add(mint);
    let result;
    let out = frame;
    try {
      assertDisarmed(this.env);
      const chain = this.streamChain;
      // round 7: a history no read can complete is refused before the first read (the frame's own flags, or a mint the
      // source no longer tracks: its market was evicted, so a trade since then may have gone uncounted)
      const known = historyRefusal(frame) ?? (chain ? this.#currentCode(mint, frame) : null);
      if (known === 'TRADE_HISTORY_OVERFLOW' || known === 'STREAM_HISTORY_DROPPED') refuse(known);
      const budget = { left: this.limits.lagRetries, used: 0 }; // ONE re-read budget per published frame (Round 5)
      const read = (f) => {
        const tip = f.candidateSource?.curveTip ?? null;
        const behind = chain && tip ? (state) => chain.isBehind(mint, state, tip.seq) : null;
        return readPumpQuorum(this.rpc, f, { commitment: this.commitment, nowFn: this.nowFn, headSlotFn: this.headSlotFn, limits: this.limits, behind, budget, blocks: this.blocks });
      };
      result = await read(out);
      for (let round = 0; chain && round < this.limits.realignRounds; round++) { // #emit decides; this only tries to pass it
        const code = this.#align(out, result);
        if (settled(code) && !this.#currentCode(mint, out)) break;
        const linked = settled(code) || await chain.whenChained(mint, curveStateKey(result.summary.curve), this.limits.streamWaitMs);
        const next = chain.frameNow(mint); // the NEWEST tip: never a prefix of trades already received
        if (!next && settled(code)) break; // a newer trade is unlinked: #emit refuses STREAM_TIP_MOVED, its own frame follows
        if (!next || (!linked && next.candidateSource.curveTip.seq === out.candidateSource?.curveTip?.seq)) refuse('STREAM_TRADE_GAP');
        out = next;
        if (settled(this.#align(out, result))) continue; // these reads already prove the newest tip: no extra round trip
        if (budget.left <= 0) break;
        budget.left--;
        budget.used++;
        result = await read(out);
      }
      this.#sample('decodeUs', result.decodeUs);
      this.#sample('batchMs', result.maxMs - result.startMs);
    } catch (error) {
      result = { reason: error instanceof EvidenceRefusal ? error.code : 'RPC_ERROR' };
    }
    this.#emit(out, result);
    const queued = this.pending.get(mint)?.candidateSource;
    const at = out.candidateSource;
    if (out !== frame && queued?.curveTip && queued.curveTip.seq <= at.curveTip.seq && queued.curveComplete === at.curveComplete) {
      this.pending.delete(mint); // realigned to the newest tip: it already carries everything the queued frame does
      this.stats.superseded++;
    }
    this.inFlight.delete(mint);
    for (const [next, queued] of this.pending) {
      if (this.inFlight.size >= this.limits.maxInFlight) break;
      if (this.inFlight.has(next)) continue;
      this.pending.delete(next);
      this.#start(next, queued);
    }
    if (!this.inFlight.size && !this.pending.size) this.waiters.splice(0).forEach((resolve) => resolve());
  }

  #emit(frame, inResult) {
    let result = inResult;
    if (result.events) { // THE publish gate: the only path to complete: true
      const code = this.#align(frame, result) ?? (this.headSlotFn() - result.minSlot > this.limits.maxSlotLag ? 'STALE_READ' : null)
        ?? (this.streamChain ? this.#currentCode(frame.launch.asset, frame) : null); // a received trade is missing
      if (code) result = { reason: code };
    }
    const ok = Boolean(result.events);
    if (!ok) this.stats.refused[result.reason] = (this.stats.refused[result.reason] ?? 0) + 1;
    const d = frame.decision;
    const prev = this.clock;
    const ms = Math.max(prev.ms, this.nowFn(), d.ms, ok ? result.maxMs : 0);
    const index = Math.max(ms === prev.ms ? prev.index + 1 : 0, ms === d.ms ? d.index : 0, ok && ms === result.maxMs ? result.maxIndex : 0);
    // the live head at publish, not the frame's or the reads' slot: a wait must never carry an old slot past a deadline
    this.clock = { slot: Math.max(prev.slot, d.slot, ok ? result.maxSlot : 0, this.headSlotFn() || 0), ms, index };
    const out = ok
      ? { ...frame, complete: true, decision: { ...this.clock }, events: [...frame.events, ...result.events], enrichment: result.summary }
      : { ...frame, complete: false, decision: { ...this.clock }, enrichment: { schema: PUMP_EVIDENCE_SCHEMA, ok: false, reason: result.reason } };
    if (ok) this.stats.enriched++;
    try { this.onFrame?.(out); } catch { this.stats.emitErrors++; }
  }

  /** frameAlignment, computed once per (frame, reads) pair: both are immutable, so a repeat is the same verdict. */
  #align(frame, result) {
    const memo = this.alignMemo;
    if (memo?.frame !== frame || memo.result !== result) this.alignMemo = { frame, result, code: frameAlignment(frame, result) };
    return this.alignMemo.code;
  }

  /**
   * Synchronous, so nothing can arrive between this check and onFrame: null when the frame carries every trade the source
   * received; STREAM_HISTORY_DROPPED once the source no longer tracks the mint (round 7: evicted, so a later trade may be
   * uncounted); else STREAM_TIP_MOVED.
   */
  #currentCode(mint, frame) {
    const delivered = this.streamChain.tradesDelivered(mint);
    if (delivered === undefined) return 'STREAM_HISTORY_DROPPED';
    let carried = 0;
    for (const e of frame.events) if (e.kind === 'buy' || e.kind === 'sell') carried++;
    return delivered === carried ? null : 'STREAM_TIP_MOVED';
  }

  #sample(name, value) {
    if (this.latency[name].push(value) > 4_096) this.latency[name].shift();
  }

  getStats() {
    const pct = (ring) => {
      const s = [...ring].sort((a, b) => a - b);
      return s.length ? { samples: s.length, p50: s[Math.floor(s.length * 0.5)], p99: s[Math.min(s.length - 1, Math.floor(s.length * 0.99))] } : { samples: 0 };
    };
    return JSON.parse(jsonExact({
      ...this.stats, inFlight: this.inFlight.size, queued: this.pending.size, decodeUs: pct(this.latency.decodeUs),
      batchMs: pct(this.latency.batchMs), liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    }));
  }
}
