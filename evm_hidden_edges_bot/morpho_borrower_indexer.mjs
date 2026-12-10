/**
 * APEX W67 — durable incremental Morpho Blue borrower indexer (READ-ONLY: it never signs and never sends).
 *
 * Why: the watcher's Borrow-log discovery looks back one bounded window per poll, so a borrower whose loan is older
 * than that window stays invisible unless an operator lists it. This module keeps a cached borrower index per market
 * reaching back to the market's deployment block, advanced a bounded number of log chunks per run.
 *
 * State file (written atomically: temp file -> fsync -> rename, mode 0600, a symlinked index file is refused):
 *   { schema: "apex.morpho_borrower_index.v1", chainId, morpho,
 *     markets: { [marketId]: { startBlock, lastIndexedBlock,
 *                              borrowers: [{ address, firstSeenBlock, lastSeenBlock, borrowShares }] } } }
 *   Block numbers and share amounts are decimal strings (exact BigInt round trip); borrowShares is null until a
 *   position read has seen it. Markets sort by id and borrowers by address, so equal state gives equal bytes.
 *
 * State transitions, per market and run:
 *   resume = lastIndexedBlock === null ? startBlock : max(startBlock, lastIndexedBlock + 1 - reorgLookbackBlocks)
 *   [resume, head] is read in chunks of at most maxChunkBlocks inclusive blocks (<= 10 000). An RPC range-limit answer
 *   halves the span actually requested, never below minChunkBlocks (default 500), so each retry is strictly narrower;
 *   a range-limit answer for a span at or under that floor, a transport failure or a malformed log stops the market
 *   with the cursor at the last completed chunk (nothing is half-applied).
 *   Every completed chunk merges its borrowers, sets lastIndexedBlock to the chunk end and saves the file, so a crash
 *   resumes from the last completed chunk.
 *   Reorgs: the first chunk re-reads [resume, previous lastIndexedBlock] (reorgLookbackBlocks <= minChunkBlocks, so it
 *   always fits one chunk). A borrower whose every recorded sighting lay inside that window and who is not seen again
 *   is dropped (orphaned by a reorg); a borrower with an older sighting keeps it.
 *   Optional prune: position(id, borrower).borrowShares == 0 at the head block drops the borrower (a later Borrow log
 *   adds it back) and a non-zero value is stored as borrowShares. Every batch is read first and the result applied
 *   all at once, then saved; a failed batch applies nothing. A position that cannot be read keeps the borrower: an
 *   unread position is never a zero.
 *   W69 quorum (armed scans of armed chains, `quorum` = the watcher's openScanQuorum: its providers at or past the pin
 *   and its pinned callMany): each chunk is read on every one of those providers in one parallel round
 *   (quorumBorrowLogs, the #823 discovery rule). It is applied and the cursor moves only when >= 2 distinct providers
 *   answer the same sightings (removed logs and other contracts' logs are not sightings); otherwise the market stops
 *   at DISCOVERY_BEHIND with the cursor at the last agreed chunk, and the range is read again next run. Reads stay at
 *   or below the pinned head, and a provider's logs count only once its own pinned batch confirms the pin's hash
 *   (confirmPin, r2) after those logs landed (r3: once per range, before its cursor is saved), so every committed range
 *   rests on >= 2 providers on that branch; a reorg between providers is a disagreement, so a
 *   range is retried, never lost, and the reorg lookback above still re-reads the tail. Prune reads the pinned quorum.
 *   W69 r3 (#830) reorg anchor: with quorum.headHash (the pin's hash) every committed chunk also stores
 *   anchorBlock / anchorHash = the pin, in the same atomic save as the cursor (the committed range is an ancestor of
 *   that block). `reconcile: true` (the caller saw reorg evidence) first saves `reconciling: true` on the stored market,
 *   before any read; only a chunk committed on the pin's hash clears it, so a failed or interrupted re-read leaves it set
 *   across restarts. Without headHash no anchor is written, and a file without these fields keeps its exact bytes.
 *   r4 (#830, Codex r3): markReorgEvidence(file, ...) makes evidence durable SYNCHRONOUSLY (load, set, atomic save in
 *   one event-loop turn, so no other write of this process interleaves), whatever run is in flight or queued. Every save
 *   of a run re-applies evidence recorded after that run started (it never writes the flag back off), and only a
 *   `reconcile` run that started after the latest evidence, committing on its pin's hash, may clear it (an ordinary
 *   pass never clears it).
 *   Cap: at most maxBorrowersPerMarket borrowers, most recent lastSeenBlock first, address ascending on ties.
 *   A configured startBlock that differs from the stored one rebuilds that market from the new start in a staged
 *   entry, which replaces the stored market only once its first chunk completes.
 *
 *   Event profile (`event`, default MORPHO_BORROW_EVENT): the Borrow topic0, whether topic1 names the market
 *   (`byMarket`; false = one index entry for every log of that topic0, whatever topic1 says) and the prune read
 *   (`positionFn`, `positionArgs(marketId, borrower)`, `debtOf(row)` -> BigInt, 0n = no debt). The borrower is always
 *   topic2 (Morpho `onBehalf`, Aave v3 `onBehalfOf`), and `morpho` is the emitting contract (an Aave v3 Pool for
 *   keepers_evm/aave_v3_borrower_scan.mjs, whose stored "borrowShares" is the last pinned totalDebtBase).
 *   Several events (`shapes`, byMarket false only; keepers_evm/compound_v3_borrower_scan.mjs): one eth_getLogs with a
 *   topic0 OR-list, each log parsed by the shape its topic0 names ({ topic0, topicCount 2..4, borrowerTopic }), e.g. a
 *   Comet Withdraw (3 topics, borrower = topic1 `src`); a topic0 outside the list or a wrong topic count is malformed.
 *
 * Invariants: only READ_ONLY_METHODS reach the RPC (assertReadOnlyMethod runs before every call, whatever client is
 * passed in); every log is checked (emitting contract, Borrow topic, market topic, clean onBehalf word, block inside the
 * requested range); a loaded file must match the configured chainId and Morpho address, and a corrupt, mismatched or
 * symlinked file is refused and left untouched.
 * Failure modes: crash mid-run -> the file holds the last completed chunk; RPC down -> status RPC_ERROR, cursor kept;
 * RPC head behind the index -> HEAD_BEHIND_INDEX, nothing read (W69 r2: with rewindBelowCursor and a quorum, a drop of at
 * most reorgLookbackBlocks re-reads [head + 1 - lookback, head] and moves the cursor back to the head, dropping the
 * sightings in the orphaned blocks); a reorg deeper than the lookback -> an orphaned
 * borrower can survive until a prune reads its zero borrow shares.
 */
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { Buffer } from "node:buffer";

import {
  BROADCAST_CAPABLE, SafetyError, assertReadOnlyMethod, callMany, classifyLogReadOutcome, defineFn, errText, eventTopic, isLogRangeLimitError, providerText,
  quantityToBig, reqAddress, reqBytes32, reqInt, toQuantity,
} from "./rpc_and_safety.mjs";

export const INDEX_SCHEMA = "apex.morpho_borrower_index.v1";
export const RUN_SCHEMA = "apex.morpho_borrower_indexer_run.v1";
export const LIVE_BROADCAST_CAPABLE = BROADCAST_CAPABLE; // strictly false: nothing here can sign or send
export const BORROW_EVENT_SIG = "Borrow(bytes32,address,address,address,uint256,uint256)";
export const BORROW_TOPIC0 = eventTopic(BORROW_EVENT_SIG);
export const POSITION_FN = defineFn("position(bytes32,address)", ["bytes32", "address"], ["uint256", "uint128", "uint128"]);
/** The default event profile: Morpho Blue Borrow, topic1 = market id, prune on position().borrowShares. */
export const MORPHO_BORROW_EVENT = Object.freeze({ topic0: BORROW_TOPIC0, byMarket: true, positionFn: POSITION_FN, positionArgs: (id, a) => [id, a], debtOf: (v) => v[1] });
function normalizeEvent(e) {
  if (e === undefined || e === null) return MORPHO_BORROW_EVENT;
  const ok = e && typeof e === "object" && typeof e.byMarket === "boolean" && typeof e.positionFn?.data === "function"
    && typeof e.positionFn?.decode === "function" && typeof e.positionArgs === "function" && typeof e.debtOf === "function";
  if (!ok) throw new SafetyError("INVALID_INPUT", "event needs { topic0, byMarket, positionFn, positionArgs, debtOf }");
  if (e.shapes === undefined) return { ...e, topic0: reqBytes32("event.topic0", e.topic0) };
  if (e.byMarket || !Array.isArray(e.shapes) || e.shapes.length < 1 || e.shapes.length > 8) {
    throw new SafetyError("INVALID_INPUT", "event.shapes needs byMarket false and 1..8 { topic0, topicCount, borrowerTopic }");
  }
  const shapes = new Map();
  e.shapes.forEach((s, i) => {
    const t0 = reqBytes32(`event.shapes[${i}].topic0`, s?.topic0);
    const topicCount = reqInt(`event.shapes[${i}].topicCount`, s?.topicCount, { min: 2, max: 4 });
    const borrowerTopic = reqInt(`event.shapes[${i}].borrowerTopic`, s?.borrowerTopic, { min: 1, max: topicCount - 1 });
    if (shapes.has(t0)) throw new SafetyError("INVALID_INPUT", "event.shapes lists a topic0 twice");
    shapes.set(t0, Object.freeze({ topicCount, borrowerTopic }));
  });
  return { ...e, topic0: null, shapes };
}
const ONE_SHAPE = Object.freeze({ topicCount: 4, borrowerTopic: 2 }); // Morpho Borrow onBehalf, Aave v3 Borrow onBehalfOf
/** The shape a log with this topic0 is read with, or null when the profile does not list it. */
function shapeOf(event, topic0) {
  if (event.shapes instanceof Map) return event.shapes.get(topic0) ?? null;
  if (Array.isArray(event.shapes)) return normalizeEvent(event).shapes.get(topic0) ?? null;
  return topic0 === event.topic0 ? ONE_SHAPE : null;
}
const logTopics = (event, marketId) => (event.byMarket ? [event.topic0, marketId] : event.shapes ? [[...event.shapes.keys()]] : [event.topic0]);

export const MAX_CHUNK_BLOCKS = 10_000n;
export const MIN_CHUNK_BLOCKS = 500n;
export const DEFAULT_REORG_LOOKBACK_BLOCKS = 12n;
/**
 * W68 review round 5 follow-up: the indexer's reorg re-read in blocks for a chain's block time. The 12 blocks of the
 * 12 s default (144 s) are kept as TIME: 72 at Base / OP's 2 s, 576 at 250 ms. Never fewer than 12 and never more than
 * `minChunkBlocks` (the re-read must fit one chunk), so 250 ms is held at 500 blocks (125 s) with the default chunk.
 */
export function reorgLookbackBlocksFor(blockTimeMs = 12_000n, minChunkBlocks = MIN_CHUNK_BLOCKS) {
  const bt = BigInt(blockTimeMs);
  const cap = BigInt(minChunkBlocks);
  if (bt <= 0n || cap < 1n) throw new SafetyError("INVALID_INPUT", "blockTimeMs and minChunkBlocks must be > 0");
  const n = (DEFAULT_REORG_LOOKBACK_BLOCKS * 12_000n + bt - 1n) / bt;
  const floor = n < DEFAULT_REORG_LOOKBACK_BLOCKS ? DEFAULT_REORG_LOOKBACK_BLOCKS : n;
  return floor > cap ? cap : floor;
}
export const DEFAULT_MAX_CHUNKS_PER_MARKET = 32;
export const DEFAULT_MAX_BORROWERS_PER_MARKET = 5_000;
export const MAX_BORROWERS_PER_MARKET_LIMIT = 100_000;
export const MAX_MARKETS = 256;
export const INDEX_FILE_MAX_BYTES = 64 * 1024 * 1024;

const DEC_RE = /^(0|[1-9][0-9]{0,77})$/;
const ADDR_LC_RE = /^0x[0-9a-f]{40}$/;
const ID_LC_RE = /^0x[0-9a-f]{64}$/;
const HASH_LC_RE = ID_LC_RE;
const ONBEHALF_WORD_RE = /^0x0{24}[0-9a-fA-F]{40}$/;

const max = (a, b) => (a > b ? a : b);
const min = (a, b) => (a < b ? a : b);
const malformed = (msg) => new SafetyError("RPC_MALFORMED", msg);

function blockBig(name, v) {
  if (typeof v === "bigint" && v >= 0n) return v;
  if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return BigInt(v);
  throw new SafetyError("INVALID_INPUT", `${name} must be a non-negative BigInt or safe integer block number`);
}

/**
 * The only client this module talks to: every method is checked against the read-only allowlist BEFORE the wrapped
 * client sees it, whatever client the caller passed in. Counts calls per method for the run report.
 */
export function readOnlyRpc(rpc) {
  if (!rpc || typeof rpc.call !== "function") throw new SafetyError("INVALID_INPUT", "rpc needs a call(method, params) function");
  const calls = {};
  // `guard(client)`: the same allowlist and counter in front of another client (each armed quorum provider)
  const guard = (client) => (method, params = []) => {
    assertReadOnlyMethod(method);
    calls[method] = (calls[method] ?? 0) + 1;
    return client.call(method, params);
  };
  return { calls, call: guard(rpc), guard };
}

/** Canonical text of Borrow sightings (Map: BigInt block -> Set(lower-case borrower)): equal sightings, equal text. */
export function sightingsKey(m) {
  return [...m].map(([b, set]) => `${b}:${[...set].sort().join(",")}`).sort().join("|");
}

/**
 * W69 (#823 rule), shared by the watcher's Borrow-log discovery and this index: one log window from EVERY distinct
 * provider (`provider` = rpcProviderKey; a repeated key counts once) in parallel, each answer parsed by `parse` into
 * canonical sightings (BigInt blocks, lower-case borrowers, so letter case and quantity spelling never differ). Fewer
 * than 2 answers, or two that differ, is DISCOVERY_BEHIND: the window is incomplete and read again, never "no
 * borrower" (a provider that drops, invents or marks removed a Borrow log can only stall it; a missing answer never
 * agrees). A range-limit answer (`isRangeLimit`: the caller halves the span) or a malformed one is thrown as is.
 * r2: a provider with `pinned` (the index's pin witness) counts only once pinned() resolves (asked in the same
 * parallel round as its logs): one that cannot confirm the pin's hash is no answer, never a disagreement.
 * r3: with `reconfirm`, that provider's answer counts only once reconfirm() resolves, asked after its own logs landed,
 * so a confirmation brackets every read it vouches for (a branch switch after an earlier confirmation is no answer).
 * #847 r2 (the ONE answer rule, as the pinned reads and the head read): each provider's eth_getLogs outcome is classified
 * by the shared classifyProviderOutcome with its pin confirmation (both witnesses): a NO_ANSWER (transport failure,
 * timeout, rate limit, archive / range shapes, a refused or unconfirmed pin) is absent; a confirmed provider's
 * well-formed JSON-RPC error at any HTTP status is an ANSWER that never agrees with a log list, so the window is
 * DISCOVERY_BEHIND (cursor held), never outvoted by two agreeing providers. A range-limit reply still halves the span.
 * #847 r3 (Codex REQUEST_CHANGES at e4c747b5, finding 3): ONE function, rpc_and_safety classifyLogReadOutcome, decides
 * each provider's outcome from its endpoints' outcomes and its pin confirmation, the pin FIRST (a provider that failed
 * its confirmation is absent whatever it returned, a range limit included) and every endpoint behind the failover
 * wrapper classified on its own (a provider whose every endpoint gave a closed-list no-answer, e.g. LOG_RANGE_REFUSED at
 * the minimum page, is absent). A range limit never vetoes two confirmed, agreeing log lists: the range is thrown back
 * to the caller to halve only when the providers left cannot form the quorum.
 * #847 r3 pre-review (Claude, same vendor): BOTH witnesses are required, for every caller. Until now a provider without
 * `pinned` / `reconfirm` counted as confirmed, and the Morpho pre-liquidation watcher's armed discovery passed the RPC's
 * raw providers (every configured one, a provider below the pin included) with neither: a provider that does not have
 * the pinned block (one block behind, or on another branch) vetoed the window with its error answer or its own logs.
 * A provider that cannot confirm the pin is absent; pinWitnessedLogReaders builds the readers for every caller.
 */
export async function quorumBorrowLogs(providers, filter, parse, { isRangeLimit = isRangeLimitError, what = "Borrow logs" } = {}) {
  const keys = new Set();
  const distinct = (Array.isArray(providers) ? providers : []).filter((p, i) => !keys.has(p?.provider ?? i) && keys.add(p?.provider ?? i));
  const witness = (fn) => (typeof fn === "function" ? Promise.resolve().then(fn).then(() => true, () => false) : Promise.resolve(false));
  const got = await Promise.all(distinct.map(async (p) => {
    const [outcome, before] = await Promise.all([
      Promise.resolve().then(() => p.call("eth_getLogs", [filter])).then((result) => ({ ok: true, result }), (error) => ({ ok: false, error })),
      witness(p.pinned),
    ]);
    const after = before && (await witness(p.reconfirm)); // asked after its logs landed
    return { outcome, pinConfirmed: before && after, unconfirmed: !before ? "before its logs" : !after ? "after its logs" : null };
  }));
  const verdicts = got.map((g) => ({ g, v: classifyLogReadOutcome({ ...g.outcome, pinConfirmed: g.pinConfirmed }, { isRangeLimit }) }));
  // a malformed reply (or a JSON-RPC error the transport marked malformed) refuses as before, whoever else answered
  const ok = verdicts.filter((x) => x.v.kind === "LOGS").map((x) => parse(x.v.value));
  const bad = verdicts.find((x) => x.v.kind === "ERROR_ANSWER" && x.g.outcome.error?.code === "RPC_MALFORMED");
  if (bad) throw bad.g.outcome.error;
  if (verdicts.some((x) => x.v.kind === "ERROR_ANSWER")) throw new SafetyError("DISCOVERY_BEHIND", `${what}: a pin-confirmed scan provider answered with an error, which never agrees with a log list`);
  if (ok.length >= 2) {
    if (ok.some((m) => sightingsKey(m) !== sightingsKey(ok[0]))) throw new SafetyError("DISCOVERY_BEHIND", `scan providers disagree on the ${what}`);
    return ok[0]; // (a range-limited or absent third provider never vetoes two confirmed, agreeing lists)
  }
  // too few log lists: a confirmed provider's range limit asks the caller to halve the span (the floor still applies)
  const capped = verdicts.find((x) => x.v.kind === "RANGE_LIMIT");
  if (capped) throw capped.v.error;
  const absent = verdicts.filter((x) => x.v.kind === "NO_ANSWER").length;
  const unconfirmed = got.find((g) => g.unconfirmed !== null)?.unconfirmed;
  const why = unconfirmed ? `; SCAN_PIN_UNCONFIRMED: ${unconfirmed}, a scan provider does not confirm the pin` : "";
  throw new SafetyError("DISCOVERY_BEHIND", `${what}: ${ok.length} distinct scan provider(s) answered, 2 required (${absent} gave no answer${why})`);
}

/**
 * #847 r3 pre-review: THE log readers of a pinned scan quorum, for every quorumBorrowLogs caller (this index, the Morpho
 * Blue scanner's CreateMarket discovery, the Morpho pre-liquidation watcher's Borrow-log discovery). `providers`: the
 * quorum's scanProviders (the providers at or past the pin, never one below it); `confirmPin`: the quorum's. Each reader
 * is { provider, call: guard(p), pinned (one confirmation per reader set, asked with its first read), reconfirm (a
 * fresh confirmation asked after each read landed) }. Build one set per run / cycle.
 */
export function pinWitnessedLogReaders(providers, confirmPin, guard = (p) => (method, params) => p.call(method, params)) {
  if (!Array.isArray(providers) || typeof confirmPin !== "function") throw new SafetyError("INVALID_INPUT", "a log quorum needs the scan quorum's scanProviders and confirmPin");
  return providers.map((p) => {
    let w = null;
    return {
      provider: p.provider, call: guard(p),
      pinned: () => (w ??= Promise.resolve().then(() => confirmPin(p))),
      reconfirm: () => Promise.resolve().then(() => confirmPin(p)),
    };
  });
}

/**
 * True when an eth_getLogs answer says the range (or its result) is too large: the indexer then halves its span. W69
 * hardening: one shared classifier (rpc_and_safety isLogRangeLimitError), which also reads the measured 4xx JSON-RPC
 * bodies and Tenderly's eth_getLogs-only -32602; makeRpc already pages each provider under its own range.
 */
export const isRangeLimitError = isLogRangeLimitError;

// ---------------------------------------------------------------------------------------------------------------
// Index document: in memory BigInt + Map, on disk decimal strings
// ---------------------------------------------------------------------------------------------------------------
export function emptyIndex({ chainId, morpho }) {
  return { schema: INDEX_SCHEMA, chainId: reqInt("chainId", chainId, { min: 1 }), morpho: reqAddress("morpho", morpho), markets: new Map() };
}

function decField(where, v) {
  if (typeof v !== "string" || !DEC_RE.test(v)) throw new SafetyError("INDEX_CORRUPT", `${where} must be a decimal string`);
  return BigInt(v);
}

/** Strict parse of a stored index; any shape problem is INDEX_CORRUPT, a foreign chain or Morpho is refused. */
export function parseIndexDoc(j, { chainId, morpho }) {
  const cid = reqInt("chainId", chainId, { min: 1 });
  const mo = reqAddress("morpho", morpho);
  if (!j || typeof j !== "object" || Array.isArray(j)) throw new SafetyError("INDEX_CORRUPT", "index is not an object");
  if (j.schema !== INDEX_SCHEMA) throw new SafetyError("INDEX_CORRUPT", "schema mismatch");
  if (j.chainId !== cid) throw new SafetyError("INDEX_CHAIN_MISMATCH", `index is for chain ${providerText(Number.isSafeInteger(j.chainId) ? j.chainId : typeof j.chainId).slice(0, 12)}, config is ${cid}`);
  if (typeof j.morpho !== "string" || j.morpho !== mo) throw new SafetyError("INDEX_MORPHO_MISMATCH", "index was built for another Morpho address");
  if (!j.markets || typeof j.markets !== "object" || Array.isArray(j.markets)) throw new SafetyError("INDEX_CORRUPT", "markets must be an object");
  const ids = Object.keys(j.markets);
  if (ids.length > MAX_MARKETS) throw new SafetyError("INDEX_CORRUPT", `more than ${MAX_MARKETS} markets`);
  const markets = new Map();
  for (const id of ids) {
    if (!ID_LC_RE.test(id)) throw new SafetyError("INDEX_CORRUPT", "market id must be lower-case 0x + 64 hex");
    const m = j.markets[id];
    if (!m || typeof m !== "object" || Array.isArray(m)) throw new SafetyError("INDEX_CORRUPT", "market entry is not an object");
    const startBlock = decField("startBlock", m.startBlock);
    const lastIndexedBlock = m.lastIndexedBlock === null ? null : decField("lastIndexedBlock", m.lastIndexedBlock);
    if (lastIndexedBlock !== null && lastIndexedBlock < startBlock) throw new SafetyError("INDEX_CORRUPT", "lastIndexedBlock is before startBlock");
    if (!Array.isArray(m.borrowers) || m.borrowers.length > MAX_BORROWERS_PER_MARKET_LIMIT) {
      throw new SafetyError("INDEX_CORRUPT", "borrowers must be an array within the limit");
    }
    const borrowers = new Map();
    for (const b of m.borrowers) {
      if (!b || typeof b !== "object" || typeof b.address !== "string" || !ADDR_LC_RE.test(b.address)) {
        throw new SafetyError("INDEX_CORRUPT", "borrower address must be lower-case 0x + 40 hex");
      }
      if (borrowers.has(b.address)) throw new SafetyError("INDEX_CORRUPT", "duplicate borrower");
      const firstSeenBlock = decField("firstSeenBlock", b.firstSeenBlock);
      const lastSeenBlock = decField("lastSeenBlock", b.lastSeenBlock);
      if (firstSeenBlock > lastSeenBlock) throw new SafetyError("INDEX_CORRUPT", "firstSeenBlock after lastSeenBlock");
      if (lastIndexedBlock === null || lastSeenBlock > lastIndexedBlock) throw new SafetyError("INDEX_CORRUPT", "borrower seen past lastIndexedBlock");
      const borrowShares = b.borrowShares === null || b.borrowShares === undefined ? null : decField("borrowShares", b.borrowShares);
      borrowers.set(b.address, { firstSeenBlock, lastSeenBlock, borrowShares });
    }
    // W69 r3 (#830): optional reorg anchor (the agreed pin the committed range was confirmed on) and reconciling flag
    let anchor = null;
    if (m.anchorBlock !== undefined || m.anchorHash !== undefined) {
      const block = decField("anchorBlock", m.anchorBlock);
      if (typeof m.anchorHash !== "string" || !HASH_LC_RE.test(m.anchorHash)) throw new SafetyError("INDEX_CORRUPT", "anchorHash must be lower-case 0x + 64 hex");
      if (lastIndexedBlock === null || block < lastIndexedBlock) throw new SafetyError("INDEX_CORRUPT", "anchorBlock is below lastIndexedBlock");
      anchor = { block, hash: m.anchorHash };
    }
    if (m.reconciling !== undefined && (m.reconciling !== true || lastIndexedBlock === null)) throw new SafetyError("INDEX_CORRUPT", "reconciling must be true on an indexed market, or absent");
    markets.set(id, { startBlock, lastIndexedBlock, borrowers, anchor, reconciling: m.reconciling === true });
  }
  return { schema: INDEX_SCHEMA, chainId: cid, morpho: mo, markets };
}

/** Deterministic JSON text: markets by id, borrowers by address, every number a decimal string. */
export function serializeIndex(index) {
  const markets = {};
  for (const id of [...index.markets.keys()].sort()) {
    const m = index.markets.get(id);
    markets[id] = {
      startBlock: m.startBlock.toString(),
      lastIndexedBlock: m.lastIndexedBlock === null ? null : m.lastIndexedBlock.toString(),
      borrowers: [...m.borrowers.keys()].sort().map((address) => {
        const r = m.borrowers.get(address);
        return {
          address,
          firstSeenBlock: r.firstSeenBlock.toString(),
          lastSeenBlock: r.lastSeenBlock.toString(),
          borrowShares: r.borrowShares === null ? null : r.borrowShares.toString(),
        };
      }),
      // W69 r3: written only when set, so an index without them (every Morpho watcher file) keeps its exact bytes
      ...(m.anchor ? { anchorBlock: m.anchor.block.toString(), anchorHash: m.anchor.hash } : {}),
      ...(m.reconciling ? { reconciling: true } : {}),
    };
  }
  return `${JSON.stringify({ schema: INDEX_SCHEMA, chainId: index.chainId, morpho: index.morpho, markets })}\n`;
}

// ---------------------------------------------------------------------------------------------------------------
// Durable file I/O: 0600, exclusive temp file, fsync, rename, symlinks refused
// ---------------------------------------------------------------------------------------------------------------
const O_NOFOLLOW = fs.constants.O_NOFOLLOW ?? 0; // POSIX only; Windows relies on the lstat checks

function refuseSymlinkTarget(file) {
  let st;
  try {
    st = fs.lstatSync(file);
  } catch (e) {
    if (e.code === "ENOENT") return false;
    throw new SafetyError("INDEX_UNREADABLE", e.code || "lstat failed");
  }
  if (st.isSymbolicLink()) throw new SafetyError("INDEX_SYMLINK_REFUSED", `${path.basename(file)} is a symlink`);
  if (!st.isFile()) throw new SafetyError("INDEX_NOT_A_FILE", `${path.basename(file)} is not a regular file`);
  return true;
}

function fsyncDir(dir) {
  let fd;
  try {
    fd = fs.openSync(dir, "r");
    fs.fsyncSync(fd);
  } catch {
    /* Windows cannot fsync a directory handle; the rename itself is still atomic */
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        /* best effort */
      }
    }
  }
}

/** temp file (O_EXCL, 0600, no-follow) -> write all -> fsync -> rename over the target -> fsync the directory. */
export function writeFileAtomic0600(file, text) {
  const dir = path.dirname(file);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  refuseSymlinkTarget(file);
  const tmp = path.join(dir, `.${path.basename(file)}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`);
  const buf = Buffer.from(text, "utf8");
  const fd = fs.openSync(tmp, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | O_NOFOLLOW, 0o600);
  let renamed = false;
  try {
    try {
      let off = 0;
      while (off < buf.length) off += fs.writeSync(fd, buf, off, buf.length - off);
      try {
        fs.fchmodSync(fd, 0o600);
      } catch {
        /* Windows: mode bits are advisory */
      }
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    refuseSymlinkTarget(file); // re-check right before the swap
    fs.renameSync(tmp, file);
    renamed = true;
    fsyncDir(dir);
  } finally {
    if (!renamed) {
      try {
        fs.unlinkSync(tmp);
      } catch {
        /* best effort */
      }
    }
  }
}

/** Missing file -> empty index. Symlink, non-file, oversize, corrupt or foreign index -> SafetyError (file untouched). */
export function loadBorrowerIndex(file, { chainId, morpho }) {
  const fresh = emptyIndex({ chainId, morpho });
  if (!refuseSymlinkTarget(file)) return fresh;
  let fd;
  let text;
  try {
    fd = fs.openSync(file, fs.constants.O_RDONLY | O_NOFOLLOW);
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size > INDEX_FILE_MAX_BYTES) throw new SafetyError("INDEX_CORRUPT", "not a regular file under the size cap");
    text = fs.readFileSync(fd, "utf8");
  } catch (e) {
    if (e instanceof SafetyError) throw e;
    if (e.code === "ELOOP") throw new SafetyError("INDEX_SYMLINK_REFUSED", `${path.basename(file)} is a symlink`);
    throw new SafetyError("INDEX_UNREADABLE", e.code || "read failed");
  } finally {
    if (fd !== undefined) fs.closeSync(fd);
  }
  let j;
  try {
    j = JSON.parse(text);
  } catch {
    throw new SafetyError("INDEX_CORRUPT", "not JSON");
  }
  return parseIndexDoc(j, { chainId: fresh.chainId, morpho: fresh.morpho });
}

export function saveBorrowerIndex(file, index) {
  writeFileAtomic0600(file, serializeIndex(index));
}

// W69 r4 (#830): reorg evidence recorded in this process, (resolved file, marketId) -> sequence number. A run takes the
// sequence when it starts (synchronously, before its first await); evidence with a later number is newer than its pin.
let reorgEvidenceSeq = 0;
const reorgEvidenceAt = new Map();
const evidenceKey = (file, marketId) => `${path.resolve(file)}|${marketId}`;
const evidenceAfter = (file, marketId, seq0) => (reorgEvidenceAt.get(evidenceKey(file, marketId)) ?? 0) > seq0;
/** r4 (#847): the current evidence sequence. A caller whose one pass makes several runs (one per file, e.g. each Comet)
 * takes it once when the pass starts and hands it to every run as `evidenceSeq`, so a run that starts later in that
 * pass still counts evidence recorded after the pass's pin as newer (and cannot clear it). */
export const reorgEvidenceSeqNow = () => reorgEvidenceSeq;

/**
 * W69 r4 (#830): the caller saw reorg evidence for `marketId` (or unknown ancestry): record it and persist
 * `reconciling: true` on that market NOW, synchronously, before the caller returns. Independent of any run in flight
 * or queued: that run's later saves keep the flag, and it can clear only by a reconcile run started after this call.
 * Returns { flagged } (false when the market has no indexed range yet: nothing on disk to distrust). Throws the
 * loader's code on an unusable file (the caller still refuses: no candidates).
 */
export function markReorgEvidence(file, { chainId, morpho, marketId }) {
  const id = reqBytes32("marketId", marketId);
  reorgEvidenceAt.set(evidenceKey(file, id), ++reorgEvidenceSeq);
  const index = loadBorrowerIndex(file, { chainId, morpho });
  const m = index.markets.get(id);
  if (!m || m.lastIndexedBlock === null) return { flagged: false };
  if (!m.reconciling) {
    m.reconciling = true;
    saveBorrowerIndex(file, index);
  }
  return { flagged: true };
}

/** Borrower addresses of one market, sorted (the watcher's target list input). */
export function borrowersForMarket(index, marketId) {
  const m = index.markets.get(reqBytes32("marketId", marketId));
  return m ? [...m.borrowers.keys()].sort() : [];
}

// ---------------------------------------------------------------------------------------------------------------
// Pure state transitions (exported for tests)
// ---------------------------------------------------------------------------------------------------------------
/** Validate one Borrow log against the request it answers. Returns null for a removed log. */
export function parseBorrowLog(log, { morpho, marketId, fromBlock, toBlock, event = MORPHO_BORROW_EVENT }) {
  if (!log || typeof log !== "object" || Array.isArray(log)) throw malformed("log is not an object");
  if (log.removed === true) return null;
  if (typeof log.address !== "string" || log.address.toLowerCase() !== morpho) throw malformed("log was emitted by another contract");
  const t = log.topics;
  // R8 (#847 hardening): a provider value is type-checked before it is lower-cased or matched, never String()-ed
  const shape = Array.isArray(t) && typeof t[0] === "string" ? shapeOf(event, t[0].toLowerCase()) : null;
  if (!Array.isArray(t)) throw malformed("Borrow log has no topics");
  if (!shape) throw malformed("topic0 is not Borrow");
  if (t.length !== shape.topicCount) throw malformed(`Borrow log needs ${shape.topicCount} topics`);
  if (event.byMarket && (typeof t[1] !== "string" || t[1].toLowerCase() !== marketId)) throw malformed("log is for another market");
  const w = t[shape.borrowerTopic];
  if (typeof w !== "string" || !ONBEHALF_WORD_RE.test(w)) throw malformed("onBehalf topic is not a clean address word");
  const blockNumber = quantityToBig(log.blockNumber, "log.blockNumber");
  if (blockNumber < fromBlock || blockNumber > toBlock) throw malformed("log block is outside the requested range");
  return { borrower: `0x${w.slice(26)}`.toLowerCase(), blockNumber };
}

/** Parsed Borrow logs -> canonical sightings (BigInt block -> Set(lower-case borrower)), the form quorumBorrowLogs compares. */
export function sightingsOf(parsed) {
  const out = new Map();
  for (const { borrower, blockNumber } of parsed) (out.get(blockNumber) ?? out.set(blockNumber, new Set()).get(blockNumber)).add(borrower);
  return out;
}

/** Merge one canonical sighting. Returns true when the borrower is new to the index. */
export function mergeSighting(market, borrower, blockNumber) {
  const rec = market.borrowers.get(borrower);
  if (!rec) {
    market.borrowers.set(borrower, { firstSeenBlock: blockNumber, lastSeenBlock: blockNumber, borrowShares: null });
    return true;
  }
  if (blockNumber < rec.firstSeenBlock) rec.firstSeenBlock = blockNumber;
  if (blockNumber > rec.lastSeenBlock) rec.lastSeenBlock = blockNumber;
  return false;
}

/**
 * Reconcile the re-read reorg window [winFrom, winTo] (winTo = the previous lastIndexedBlock) with what the canonical
 * chain shows now. winObs: borrower -> { min, max } block of its sightings inside the window.
 */
export function reconcileReorgWindow(market, winObs, winFrom) {
  let dropped = 0;
  let added = 0;
  for (const [addr, rec] of [...market.borrowers.entries()]) {
    const w = winObs.get(addr);
    if (rec.firstSeenBlock >= winFrom) {
      if (!w) {
        market.borrowers.delete(addr); // every sighting was inside the window and none survived the reorg
        dropped++;
      } else {
        rec.firstSeenBlock = w.min;
        rec.lastSeenBlock = w.max;
      }
    } else if (w) {
      rec.lastSeenBlock = w.max;
    } else if (rec.lastSeenBlock >= winFrom) {
      rec.lastSeenBlock = rec.firstSeenBlock; // its latest sighting was orphaned: keep the canonical lower bound
    }
  }
  for (const [addr, w] of winObs) {
    if (!market.borrowers.has(addr)) {
      market.borrowers.set(addr, { firstSeenBlock: w.min, lastSeenBlock: w.max, borrowShares: null });
      added++;
    }
  }
  return { dropped, added };
}

/** Keep at most cap borrowers: most recent lastSeenBlock first, address ascending on ties. Returns the evicted count. */
export function applyBorrowerCap(market, cap) {
  if (market.borrowers.size <= cap) return 0;
  const ranked = [...market.borrowers.entries()].sort(([a, ra], [b, rb]) => {
    if (ra.lastSeenBlock !== rb.lastSeenBlock) return ra.lastSeenBlock > rb.lastSeenBlock ? -1 : 1;
    return a < b ? -1 : a > b ? 1 : 0;
  });
  for (const [addr] of ranked.slice(cap)) market.borrowers.delete(addr);
  return ranked.length - cap;
}

// ---------------------------------------------------------------------------------------------------------------
// Run
// ---------------------------------------------------------------------------------------------------------------
function normalizeRunConfig(o) {
  const maxChunkBlocks = blockBig("maxChunkBlocks", o.maxChunkBlocks ?? MAX_CHUNK_BLOCKS);
  const minChunkBlocks = blockBig("minChunkBlocks", o.minChunkBlocks ?? MIN_CHUNK_BLOCKS);
  const reorgLookbackBlocks = blockBig("reorgLookbackBlocks", o.reorgLookbackBlocks ?? DEFAULT_REORG_LOOKBACK_BLOCKS);
  if (maxChunkBlocks < 1n || maxChunkBlocks > MAX_CHUNK_BLOCKS) throw new SafetyError("INVALID_INPUT", `maxChunkBlocks must be in [1, ${MAX_CHUNK_BLOCKS}]`);
  if (minChunkBlocks < 1n || minChunkBlocks > maxChunkBlocks) throw new SafetyError("INVALID_INPUT", "minChunkBlocks must be in [1, maxChunkBlocks]");
  if (reorgLookbackBlocks > minChunkBlocks) throw new SafetyError("INVALID_INPUT", "reorgLookbackBlocks must not exceed minChunkBlocks (the re-read window fits one chunk)");
  if (!Array.isArray(o.markets) || o.markets.length === 0 || o.markets.length > MAX_MARKETS) {
    throw new SafetyError("INVALID_INPUT", `markets must be a non-empty array of at most ${MAX_MARKETS}`);
  }
  const seen = new Set();
  const markets = o.markets.map((m, i) => {
    const marketId = reqBytes32(`markets[${i}].marketId`, m?.marketId);
    if (seen.has(marketId)) throw new SafetyError("INVALID_INPUT", "duplicate marketId");
    seen.add(marketId);
    return { marketId, startBlock: blockBig(`markets[${i}].startBlock`, m?.startBlock) };
  });
  if (typeof o.file !== "string" || o.file.length === 0) throw new SafetyError("INVALID_INPUT", "file path required");
  // r2: a quorum is the whole openScanQuorum (pinned batch reader, pin witness and pin), never providers alone: without
  // callMany a prune would fall back to one provider's zero shares, without confirmPin / head a range could pass a
  // pin that only one provider vouches for. Refused before anything is read or written (loud, not a silent skip).
  const qo = o.quorum ?? null;
  if (qo !== null && (!Array.isArray(qo.providers) || qo.providers.some((p) => typeof p?.call !== "function")
    || typeof qo.callMany !== "function" || typeof qo.confirmPin !== "function" || typeof qo.head !== "bigint")) {
    throw new SafetyError("INVALID_INPUT", "quorum needs openScanQuorum's { providers, callMany, confirmPin, head }");
  }
  if (qo !== null && o.headBlock != null && blockBig("headBlock", o.headBlock) > qo.head) throw new SafetyError("INVALID_INPUT", "headBlock is past the quorum's pin");
  // W69 r3 (#830): the pin's hash (quorum.headHash) is stored with every committed range as its anchor; `reconcile`
  // (reorg evidence seen by the caller) needs it, since only an agreed re-read confirmed on that pin may clear the flag
  const headHash = qo?.headHash == null ? null : String(qo.headHash);
  if (headHash !== null && (!HASH_LC_RE.test(headHash) || o.headBlock != null)) throw new SafetyError("INVALID_INPUT", "quorum.headHash must be the pin's lower-case 0x + 64 hex hash (and no headBlock override)");
  if (o.reconcile === true && headHash === null) throw new SafetyError("INVALID_INPUT", "reconcile needs a quorum with the pin's headHash");
  if (o.retainMarkets != null && !Array.isArray(o.retainMarkets)) throw new SafetyError("INVALID_INPUT", "retainMarkets must be an array of market ids");
  return {
    headHash,
    reconcile: o.reconcile === true,
    event: normalizeEvent(o.event),
    quorum: qo,
    retainMarkets: (o.retainMarkets ?? []).map((id, i) => reqBytes32(`retainMarkets[${i}]`, id)),
    file: o.file,
    chainId: reqInt("chainId", o.chainId, { min: 1 }),
    morpho: reqAddress("morpho", o.morpho),
    markets,
    maxChunkBlocks,
    minChunkBlocks,
    reorgLookbackBlocks,
    maxChunksPerMarket: reqInt("maxChunksPerMarket", o.maxChunksPerMarket ?? DEFAULT_MAX_CHUNKS_PER_MARKET, { min: 1, max: 100_000 }),
    maxBorrowersPerMarket: reqInt("maxBorrowersPerMarket", o.maxBorrowersPerMarket ?? DEFAULT_MAX_BORROWERS_PER_MARKET, { min: 1, max: MAX_BORROWERS_PER_MARKET_LIMIT }),
    pruneZeroBorrowShares: o.pruneZeroBorrowShares === true,
    // W69 r2 (#830): only behind a quorum (>= 2 providers agree on the pin); one RPC's lagging head never rewinds
    rewindBelowCursor: o.rewindBelowCursor === true && qo !== null,
    positionBatchSize: reqInt("positionBatchSize", o.positionBatchSize ?? 150, { min: 1, max: 500 }),
    multicallAddress: o.multicallAddress == null ? null : reqAddress("multicallAddress", o.multicallAddress),
    verifyChainId: o.verifyChainId !== false,
    headBlock: o.headBlock == null ? null : blockBig("headBlock", o.headBlock),
  };
}

/**
 * Read every borrower's position at the head block, then apply the result all at once: zero borrow shares -> dropped,
 * changed borrow shares -> stored. Any failed batch throws before anything is applied (no half-pruned market).
 */
async function pruneZeroShareBorrowers(ro, market, { morpho, marketId, head, batch, multicallAddress, quorumMany = null, event = MORPHO_BORROW_EVENT }) {
  const addrs = [...market.borrowers.keys()].sort();
  const toDelete = [];
  const shareUpdates = [];
  let unreadable = 0;
  for (let i = 0; i < addrs.length; i += batch) {
    const slice = addrs.slice(i, i + batch);
    const items = slice.map((a) => ({ target: morpho, fn: event.positionFn, args: event.positionArgs(marketId, a) }));
    // (armed: the scan quorum's pinned batch, every row agreed by >= 2 providers, so one provider's zero drops nobody)
    const rows = quorumMany
      ? await quorumMany(items)
      : await callMany(ro, items, { blockTag: toQuantity(head), chunkSize: batch, ...(multicallAddress ? { address: multicallAddress } : {}) });
    if (rows.length !== slice.length) throw malformed("position batch length mismatch");
    rows.forEach((r, j) => {
      const debt = r.ok && Array.isArray(r.value) ? event.debtOf(r.value) : null;
      if (typeof debt !== "bigint" || debt < 0n) {
        unreadable++;
        return;
      }
      if (debt === 0n) toDelete.push(slice[j]);
      else shareUpdates.push([slice[j], debt]);
    });
  }
  for (const a of toDelete) market.borrowers.delete(a);
  let updated = 0;
  for (const [a, shares] of shareUpdates) {
    const rec = market.borrowers.get(a);
    if (rec && rec.borrowShares !== shares) {
      rec.borrowShares = shares;
      updated++;
    }
  }
  return { pruned: toDelete.length, updated, unreadable };
}

async function indexMarket(ro, index, cfg, m, head, q = null, seq0 = Infinity) {
  // r4: every save of this run first re-applies evidence recorded after the run started, on every indexed market of
  // the in-memory index (that evidence is already on disk: this save must not write it back off)
  const newerEvidence = (id) => evidenceAfter(cfg.file, id, seq0);
  const save = () => {
    for (const [id, mk] of index.markets) if (mk.lastIndexedBlock !== null && newerEvidence(id)) mk.reconciling = true;
    saveBorrowerIndex(cfg.file, index);
  };
  const stored = index.markets.get(m.marketId);
  const startBlockChanged = stored !== undefined && stored.startBlock !== m.startBlock;
  // A new market, or one whose deployment block changed, is rebuilt in a staged entry that replaces the stored one only
  // once a chunk completes: a failed first chunk (or a head before the new start) never destroys persisted borrowers.
  const staged = stored === undefined || startBlockChanged;
  const st = staged ? { startBlock: m.startBlock, lastIndexedBlock: null, borrowers: new Map() } : stored;
  let committed = !staged;
  const persisted = stored ?? st;
  const res = {
    marketId: m.marketId, status: "OK", error: null, startBlockChanged, fromBlock: null, toBlock: null,
    lastIndexedBlock: persisted.lastIndexedBlock, headBlock: head, complete: false, chunks: 0, rangeHalvings: 0,
    chunkBlocks: cfg.maxChunkBlocks, logs: 0, newBorrowers: 0, orphansDropped: 0, evicted: 0, pruned: 0,
    sharesUpdated: 0, pruneUnreadable: 0, pruneError: null, borrowers: persisted.borrowers.size,
  };
  const prevLast = st.lastIndexedBlock;
  // W69 r3 (#830): reorg evidence is made durable BEFORE any read: the flag is saved now and only a chunk committed on
  // the pin's hash below clears it (a failed, short or never-finished re-read leaves it set, across restarts too).
  // (A staged rebuild flags the stored entry, which it replaces only on its first committed chunk.)
  if (cfg.reconcile && stored !== undefined && stored.lastIndexedBlock !== null && !stored.reconciling) {
    stored.reconciling = true;
    save();
  }
  if (head < st.startBlock) {
    res.status = "HEAD_BEFORE_START";
    return res;
  }
  // W69 r2 (#830): a quorum-agreed head below the cursor means the blocks (head, prevLast] left the canonical chain. With
  // rewindBelowCursor and a drop of at most reorgLookbackBlocks, the reorg window is re-read from the head's side:
  // [head + 1 - lookback, head] is read, every sighting in (head, prevLast] counts as orphaned (reconcileReorgWindow)
  // and the cursor moves back to the head. A deeper drop (or no rewind) stays HEAD_BEHIND_INDEX, nothing read.
  const rewind = prevLast !== null && head < prevLast && cfg.rewindBelowCursor && prevLast - head <= cfg.reorgLookbackBlocks;
  if (prevLast !== null && head < prevLast && !rewind) {
    res.status = "HEAD_BEHIND_INDEX";
    return res;
  }
  if (rewind) res.rewoundFrom = prevLast;
  let from = prevLast === null ? st.startBlock : max(st.startBlock, min(prevLast, head) + 1n - cfg.reorgLookbackBlocks);
  const winFrom = from;
  const winTo = prevLast === null ? from - 1n : prevLast; // empty window on a first run
  let windowDone = winTo < winFrom;
  let chunk = cfg.maxChunkBlocks;
  let dirty = false;
  res.fromBlock = from;

  while (from <= head && res.chunks < cfg.maxChunksPerMarket) {
    const to = min(head, from + chunk - 1n);
    const filter = { address: cfg.morpho, fromBlock: toQuantity(from), toBlock: toQuantity(to), topics: logTopics(cfg.event, m.marketId) };
    const parseAll = (logs, skipForeign) => {
      if (!Array.isArray(logs)) throw malformed("eth_getLogs did not return an array");
      // (quorum, #823: a log another contract emitted names no Morpho borrower on any provider; it is not a sighting)
      const own = skipForeign ? logs.filter((l) => typeof l?.address !== "string" || l.address.toLowerCase() === cfg.morpho) : logs;
      return own.map((l) => parseBorrowLog(l, { morpho: cfg.morpho, marketId: m.marketId, fromBlock: from, toBlock: to, event: cfg.event })).filter(Boolean);
    };
    let logs;
    try {
      // W69 armed: this range from every pinned scan provider in one parallel round (r3: each then re-confirms the pin);
      // it is applied (and the cursor moves) only when >= 2 distinct confirmed providers answer the same sightings,
      // else DISCOVERY_BEHIND and it is read again.
      logs = q
        ? await quorumBorrowLogs(q.providers, filter, (raw) => sightingsOf(parseAll(raw, true)), { what: `Borrow logs [${from}, ${to}]` })
        : await ro.call("eth_getLogs", [filter]);
    } catch (e) {
      if (isRangeLimitError(e)) {
        // Halve the span actually requested (it can be far below chunk near the head), so every retry is a strictly
        // narrower query and a span already at or under the floor fails closed at once.
        const span = to - from + 1n;
        if (span > cfg.minChunkBlocks) {
          chunk = max(cfg.minChunkBlocks, span / 2n);
          res.rangeHalvings += 1;
          res.chunkBlocks = chunk;
          continue;
        }
        res.status = "RANGE_LIMIT_AT_FLOOR";
      } else {
        res.status = q && (e?.code === "DISCOVERY_BEHIND" || e?.code === "RPC_MALFORMED") ? e.code : "RPC_ERROR";
      }
      res.error = errText(e, 160);
      break;
    }
    let parsed;
    try {
      parsed = q ? [...logs].flatMap(([blockNumber, set]) => [...set].map((borrower) => ({ borrower, blockNumber }))) : parseAll(logs, false);
    } catch (e) {
      res.status = "RPC_MALFORMED";
      res.error = errText(e, 160);
      break;
    }
    parsed.sort((a, b) => (a.blockNumber !== b.blockNumber ? (a.blockNumber < b.blockNumber ? -1 : 1) : a.borrower < b.borrower ? -1 : a.borrower > b.borrower ? 1 : 0));
    if (!windowDone) {
      // reorgLookbackBlocks <= minChunkBlocks <= chunk, so this first chunk always reaches winTo (on a rewind it reaches
      // the head, and nothing past the head is canonical).
      const winObs = new Map();
      for (const p of parsed) {
        if (p.blockNumber > winTo) continue;
        const w = winObs.get(p.borrower);
        if (!w) winObs.set(p.borrower, { min: p.blockNumber, max: p.blockNumber });
        else w.max = p.blockNumber; // sorted ascending
      }
      const r = reconcileReorgWindow(st, winObs, winFrom);
      res.orphansDropped += r.dropped;
      res.newBorrowers += r.added;
      windowDone = true;
    }
    for (const p of parsed) {
      if (p.blockNumber > winTo && mergeSighting(st, p.borrower, p.blockNumber)) res.newBorrowers += 1;
    }
    st.lastIndexedBlock = rewind ? to : max(to, prevLast ?? to);
    // W69 r3: this chunk rests on >= 2 providers that confirmed the pin's hash after its logs landed, and a run's first
    // chunk always holds the reorg re-read window, so the committed range is reconciled to the pin: anchor it there.
    // Without the pin's hash the range is unanchored and an existing reconciling flag stays. r4: only a reconcile run
    // that started after the latest evidence clears it (an ordinary pass, or one pinned before newer evidence, never).
    st.anchor = cfg.headHash === null ? null : { block: head, hash: cfg.headHash };
    if (cfg.headHash !== null && cfg.reconcile && !newerEvidence(m.marketId)) st.reconciling = false;
    res.evicted += applyBorrowerCap(st, cfg.maxBorrowersPerMarket);
    res.chunks += 1;
    res.logs += parsed.length;
    res.toBlock = to;
    if (!committed) {
      index.markets.set(m.marketId, st); // the staged rebuild replaces the stored market only now
      committed = true;
    }
    save(); // durable after every completed chunk
    dirty = false;
    from = to + 1n;
  }

  if (committed && cfg.pruneZeroBorrowShares && st.borrowers.size > 0) {
    try {
      const p = await pruneZeroShareBorrowers(ro, st, {
        morpho: cfg.morpho, marketId: m.marketId, head, batch: cfg.positionBatchSize, multicallAddress: cfg.multicallAddress, quorumMany: q?.callMany ?? null, event: cfg.event,
      });
      res.pruned = p.pruned;
      res.sharesUpdated = p.updated;
      res.pruneUnreadable = p.unreadable;
      if (p.pruned > 0 || p.updated > 0) dirty = true;
    } catch (e) {
      res.pruneError = errText(e, 160); // pruning is an optimization: a failed read prunes and updates nothing
    }
  }
  if (dirty) save();
  const live = committed ? st : persisted;
  res.lastIndexedBlock = live.lastIndexedBlock;
  res.complete = committed && st.lastIndexedBlock !== null && st.lastIndexedBlock >= head;
  res.borrowers = live.borrowers.size;
  if (cfg.headHash !== null) res.reconciling = live.reconciling === true || (live.lastIndexedBlock !== null && newerEvidence(m.marketId)); // (quorum-anchored runs only)
  return res;
}

/**
 * W69 r2: keep the stored index loadable. Configured markets are always kept (at most MAX_MARKETS of them); other stored
 * markets fill the remaining MAX_MARKETS - configured slots in retainMarkets order (most valuable first), then by id
 * ascending; the rest are dropped in memory before any chunk is read, so every later save holds <= MAX_MARKETS markets
 * (parseIndexDoc's load limit). A dropped market rotating back in is rebuilt from its start block. Returns dropped ids.
 */
export function boundStoredMarkets(index, configuredIds, retainMarkets = []) {
  const want = new Set(configuredIds);
  const room = MAX_MARKETS - want.size;
  const others = [...index.markets.keys()].filter((id) => !want.has(id));
  if (others.length <= room) return [];
  const rank = new Map();
  retainMarkets.forEach((id, i) => rank.has(id) || rank.set(id, i));
  others.sort((a, b) => {
    const ra = rank.get(a) ?? Infinity;
    const rb = rank.get(b) ?? Infinity;
    return ra !== rb ? (ra < rb ? -1 : 1) : a < b ? -1 : a > b ? 1 : 0;
  });
  const drop = others.slice(room);
  for (const id of drop) index.markets.delete(id);
  return drop;
}

/**
 * One incremental pass over every configured market. Throws (writing nothing) on bad config, a wrong-chain RPC or an
 * unusable index file; per-market RPC trouble is reported in that market's status and never corrupts the file.
 */
export async function runBorrowerIndexer(opts = {}) {
  // r4: evidence recorded after this (synchronous) point, or after the caller's pass started (`evidenceSeq`), is newer
  // than this run's pin
  const passSeq = opts.evidenceSeq;
  if (passSeq !== undefined && !(Number.isSafeInteger(passSeq) && passSeq >= 0)) throw new SafetyError("INVALID_INPUT", "evidenceSeq must be reorgEvidenceSeqNow() of the pass");
  const seq0 = passSeq === undefined ? reorgEvidenceSeq : Math.min(passSeq, reorgEvidenceSeq);
  const cfg = normalizeRunConfig(opts);
  const ro = readOnlyRpc(opts.rpc);
  if (cfg.verifyChainId) {
    const got = quantityToBig(await ro.call("eth_chainId", []), "chainId");
    if (got !== BigInt(cfg.chainId)) throw new SafetyError("RPC_WRONG_CHAIN", `RPC answers chain ${got}, expected ${cfg.chainId}`);
  }
  const head = cfg.headBlock ?? cfg.quorum?.head ?? quantityToBig(await ro.call("eth_blockNumber", []), "blockNumber");
  const index = loadBorrowerIndex(cfg.file, { chainId: cfg.chainId, morpho: cfg.morpho });
  const evictedMarkets = boundStoredMarkets(index, cfg.markets.map((m) => m.marketId), cfg.retainMarkets);
  // W69 armed: every log range read through the quorum's pinned providers, each behind the same read-only allowlist.
  // r2: each counts only as a witness of the pin's hash (confirmPin, once per run, in the same round as its first range)
  // r3: and, for every range, only once a fresh confirmPin asked after its logs landed resolves (before that range's
  // cursor is saved): an earlier confirmation never vouches for a later read (a mid-run branch switch is no answer).
  const q = cfg.quorum && {
    providers: pinWitnessedLogReaders(cfg.quorum.providers, cfg.quorum.confirmPin, (p) => ro.guard(p)),
    callMany: cfg.quorum.callMany,
  };
  const markets = {};
  for (const m of cfg.markets) markets[m.marketId] = await indexMarket(ro, index, cfg, m, head, q || null, seq0);
  return {
    schema: RUN_SCHEMA,
    chainId: cfg.chainId,
    morpho: cfg.morpho,
    headBlock: head,
    readOnly: true,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    rpcCalls: { ...ro.calls },
    markets,
    evictedMarkets: evictedMarkets.length,
    index,
  };
}
