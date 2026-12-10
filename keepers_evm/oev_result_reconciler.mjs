/**
 * APEX OEV P3 (Lane B) — result reconciler R. READ-ONLY and DISARMED: only the reads in RECON_METHODS reach a provider
 * (anything else is refused before a request); nothing is signed or sent. For one submitted-bid record it reads, on >= 2
 * providers, the Aave v3 LiquidationCall logs of the record's borrowers inside [block, maxBlock] (once that window has
 * `confirmations` blocks on top), our tx's receipt and, for a rival, its receipt, block and (optional) call trace:
 *   WON         our tx landed in the window, succeeded and emitted one of the LiquidationCall logs. Precedence: when a
 *               rival ALSO liquidated a record borrower in the window (either order), the result is still WON (we
 *               executed and paid our bid) and `rivalAlsoLanded` is true
 *   LOST        no receipt of ours, and a rival tx liquidated a record borrower first; its bid = priority fee x gasUsed +
 *               coinbase transfer (the transfer needs a USABLE callTracer trace, see coinbaseTransferWei; without one, or
 *               if the usable traces disagree, winningBidWei is null)
 *   NOT_LANDED  the window closed with neither our tx nor any liquidation of the record's borrowers
 *   UNKNOWN     window still open, < 2 distinct identified providers answered, providers disagree, or our tx is out of
 *               window / reverted / did not liquidate (a named reason each: nothing is ever guessed)
 * Observations feed a bounded rolling table of winning-bid shares per size bucket (pure). It is input to an owner-reviewed
 * shade proposal (oev_shade_calibration.mjs) only: no cap and no shade table is ever changed automatically.
 *
 * Round 2 (Codex REQUEST_CHANGES at 95b2dce1), one function per rule:
 *   classifyProviderReplies  ONE provider, all of its required replies of one step, every one settled (never the first
 *       rejection of a Promise.all): any answer-kind error (classifyProviderOutcome) or malformed / inconsistent reply ->
 *       the provider ANSWERED with an error (a disagreement); else any transport no-answer -> the provider is ABSENT
 *       (never partially used); else OK. A read is required once the reads it depends on answered (head, then our
 *       receipt + the logs, then the rival's receipt + block; the trace is optional and never decides presence).
 *   quorum vs veto  only views of providers with a non-blank identity (providerIdentity) count towards the two distinct
 *       providers; EVERY answer (a blank or duplicate tag included) must agree with the consensus, else
 *       PROVIDER_DISAGREEMENT.
 *   evidenceViolation  every log against the request (pool, LiquidationCall topic0, a record borrower as the indexed
 *       user, block inside [block, maxBlock]) and every receipt against its logs (tx hash, block number, block hash when
 *       both carry one; a receipt with a log must have status 1); a violation is a malformed answer with a closed-list
 *       code (RECON_ANSWER_ERRORS, listed in `answerErrors` of the result) and the result is never WON / LOST.
 *   coinbaseTransferWei  "the trace is usable" is decided before "the trace paid coinbase": a non-object trace, an
 *       unknown frame type, a value-moving frame without a well-formed `to` / hex `value`, or a malformed `calls` makes
 *       the trace unusable (null), exactly like an unsupported trace.
 * Restack hardening (#846 OEV_EVAL_RULES): R8 every provider value has its JSON type checked before any pattern and is
 * never String()-ed; R4 the result holds closed-list codes, bigints and validated lower-case hashes / addresses only (a
 * winner's `to` is null for a contract creation); nothing throws out of reconcileOevResult (RECON_ERROR) or
 * updateWinningBidTable on table input (a bad CONFIG keeps its typed TABLE_CONFIG_INVALID).
 */
import { classifyProviderOutcome, eventTopic } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { providerIdentity } from "./aave_v3_liquidation_exec.mjs";
import { shadeBucketOf, validateShadeTable } from "./oev_bid_optimizer.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const OEV_RECON_SCHEMA = "apex.keepers_evm.oev_result_reconciler.v3";
export const RECON_METHODS = Object.freeze(new Set(["eth_blockNumber", "eth_getTransactionReceipt", "eth_getLogs", "eth_getBlockByNumber", "debug_traceTransaction"]));
export const LIQUIDATION_CALL_TOPIC = eventTopic("LiquidationCall(address,address,address,uint256,uint256,address,bool)");
export const MAX_RECORD_BORROWERS = 16;
export const MAX_TABLE_ROWS = 1_024;
export const MAX_TRACE_FRAMES = 20_000;
/** R4: the closed list of reasons a provider's answer is an error (`answerErrors` of a PROVIDER_DISAGREEMENT result). */
export const RECON_ANSWER_ERRORS = Object.freeze(new Set([
  "RPC_ERROR_ANSWER", "RPC_MALFORMED", "LOG_ADDRESS_MISMATCH", "LOG_TOPIC_MISMATCH", "LOG_BORROWER_MISMATCH", "LOG_OUTSIDE_WINDOW",
  "LOG_RECEIPT_MISMATCH", "RECEIPT_REVERTED_WITH_LOG",
]));
const [ADDR, H32, QTY] = [/^0x[0-9a-f]{40}$/, /^0x[0-9a-f]{64}$/, /^0x[0-9a-fA-F]{1,64}$/];
const USER_TOPIC = /^0x0{24}([0-9a-f]{40})$/;
const TOPIC0 = LIQUIDATION_CALL_TOPIC.toLowerCase();
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const malformed = (code = "RPC_MALFORMED") => Object.assign(new Error(code), { code });
/** R8: a string matching `re`, lower-cased; anything else (any other JSON type included) is null. Never String()s. */
const lcIf = (v, re) => (typeof v === "string" && re.test(v.toLowerCase()) ? v.toLowerCase() : null);
const addrOf = (v) => lcIf(v, ADDR) ?? (() => { throw malformed(); })();
const hashOf = (v) => lcIf(v, H32) ?? (() => { throw malformed(); })();
/** An optional block hash: absent (undefined / null) is null; present it must be a 32-byte hash. */
const optHash = (v) => (v === undefined || v === null ? null : hashOf(v));
const big = (h) => {
  if (typeof h !== "string" || !QTY.test(h)) throw malformed();
  return BigInt(h);
};
const hx = (n) => `0x${n.toString(16)}`;
const bigStr = (o) => JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : v));
const byPosition = (a, b) => (a.blockNumber !== b.blockNumber ? (a.blockNumber < b.blockNumber ? -1 : 1) : a.logIndex < b.logIndex ? -1 : a.logIndex > b.logIndex ? 1 : 0);

function validRecord(r) {
  return r && Number.isSafeInteger(r.chainId) && typeof r.pool === "string" && ADDR.test(r.pool) && Array.isArray(r.borrowers) && r.borrowers.length >= 1 && r.borrowers.length <= MAX_RECORD_BORROWERS
    && r.borrowers.every((b) => typeof b === "string" && ADDR.test(b)) && typeof r.ownTxHash === "string" && H32.test(r.ownTxHash) && [r.bidWei, r.netBeforeBidWei].every((v) => typeof v === "bigint" && v >= 0n)
    && typeof r.block === "bigint" && typeof r.maxBlock === "bigint" && r.block > 0n && r.block <= r.maxBlock;
}

/**
 * Pure: the coinbase payment (wei) of a callTracer trace, or null when the trace is UNUSABLE (then the coinbase part is
 * unknown, exactly like an unsupported trace). Usable: a non-null object tree of frames whose `type` is one of the
 * callTracer types (upper case), `error` absent / null / a string, `calls` absent / null / an array, and every
 * CALL / CREATE / CREATE2 / SELFDESTRUCT frame carrying a well-formed hex `value` and a well-formed `to`. callTracer
 * shape for creations: a CREATE / CREATE2 frame reports the created contract in `to` once the creation succeeded; a
 * FAILED creation (non-empty `error`) has no address, so its `to` may be absent / null (that frame and its subtree are
 * reverted and pay nothing). Paid = sum of `value` of the non-reverted value-moving frames whose `to` is the miner; a
 * frame with a non-empty `error` reverts its whole subtree. Never throws.
 */
export function coinbaseTransferWei(trace, miner) {
  try {
    const m = lcIf(miner, ADDR);
    if (!isObj(trace) || m === null) return null;
    let [paid, frames] = [0n, 0];
    const stack = [[trace, false]];
    while (stack.length) {
      const [f, revertedAbove] = stack.pop();
      if (!isObj(f) || ++frames > MAX_TRACE_FRAMES || typeof f.type !== "string" || !TRACE_TYPES.has(f.type)) return null;
      if (!(f.error === undefined || f.error === null || typeof f.error === "string")) return null;
      const failed = typeof f.error === "string" && f.error !== "";
      const reverted = revertedAbove || failed;
      if (VALUE_TYPES.has(f.type)) {
        const to = lcIf(f.to, ADDR);
        const createdNothing = (f.type === "CREATE" || f.type === "CREATE2") && failed && (f.to === undefined || f.to === null);
        if ((to === null && !createdNothing) || typeof f.value !== "string" || !QTY.test(f.value)) return null;
        if (!reverted && to === m) paid += BigInt(f.value);
      }
      if (f.calls !== undefined && f.calls !== null) {
        if (!Array.isArray(f.calls)) return null;
        for (const c of f.calls) stack.push([c, reverted]);
      }
    }
    return paid;
  } catch {
    return null;
  }
}
const TRACE_TYPES = new Set(["CALL", "STATICCALL", "DELEGATECALL", "CALLCODE", "CREATE", "CREATE2", "SELFDESTRUCT"]);
const VALUE_TYPES = new Set(["CALL", "CREATE", "CREATE2", "SELFDESTRUCT"]);

/**
 * Pure: ONE provider's decision over the replies of one step. reply = { kind: "OK", value } | { kind: "ANSWER_ERROR",
 * code } | { kind: "NO_ANSWER" }. Any ANSWER_ERROR (or a reply of any other shape) -> { kind: "ANSWER_ERROR", code }: the
 * provider answered and one answer is an error; else any NO_ANSWER (or no reply at all) -> { kind: "ABSENT" }; else
 * { kind: "OK" }. Never throws.
 */
export function classifyProviderReplies(replies) {
  const list = Array.isArray(replies) ? Array.from(replies) : []; // (Array.from: a hole becomes undefined, never skipped)
  const at = list.findIndex((r) => r?.kind !== "OK" && r?.kind !== "NO_ANSWER"); // by index: a falsy reply (false, null, 0) is still found
  if (at !== -1) {
    const err = list[at];
    return { kind: "ANSWER_ERROR", code: err?.kind === "ANSWER_ERROR" && RECON_ANSWER_ERRORS.has(err.code) ? err.code : "RPC_MALFORMED" };
  }
  return list.length === 0 || list.some((r) => r.kind === "NO_ANSWER") ? { kind: "ABSENT" } : { kind: "OK" };
}
/** One settled read -> a reply: a rejection by the shared rule (an ANSWER is an error answer), a value through `parse`. */
function replyOf(settled, parse) {
  if (settled.status === "rejected") {
    return classifyProviderOutcome({ ok: false, error: settled.reason }).kind === "ANSWER" ? { kind: "ANSWER_ERROR", code: "RPC_ERROR_ANSWER" } : { kind: "NO_ANSWER" };
  }
  try {
    return { kind: "OK", value: parse(settled.value) };
  } catch (e) {
    return { kind: "ANSWER_ERROR", code: RECON_ANSWER_ERRORS.has(e?.code) ? e.code : "RPC_MALFORMED" };
  }
}

function parseLogs(v) {
  if (!Array.isArray(v)) throw malformed();
  return v.map((l) => {
    if (!isObj(l) || (l.removed !== undefined && typeof l.removed !== "boolean") || !Array.isArray(l.topics)) throw malformed();
    // (a log is never silently dropped: a hidden rival would read as NOT_LANDED)
    return { address: addrOf(l.address), topics: l.topics.map(hashOf), txHash: hashOf(l.transactionHash), blockNumber: big(l.blockNumber), blockHash: optHash(l.blockHash), logIndex: big(l.logIndex), removed: l.removed === true };
  });
}
function parseReceipt(v, hash, rival) {
  if (v === null && !rival) return null; // (no receipt of ours: our tx did not land)
  if (!isObj(v) || hashOf(v.transactionHash) !== hash) throw malformed();
  const rc = { txHash: hash, blockNumber: big(v.blockNumber), blockHash: optHash(v.blockHash), status: big(v.status) };
  if (rival) Object.assign(rc, { from: addrOf(v.from), to: v.to === null ? null : addrOf(v.to), gasUsed: big(v.gasUsed), effectiveGasPrice: big(v.effectiveGasPrice) }); // (to null: a creation)
  return rc;
}
function parseBlock(v) {
  if (!isObj(v)) throw malformed();
  return { number: big(v.number), hash: optHash(v.hash), miner: addrOf(v.miner), baseFeePerGas: big(v.baseFeePerGas) };
}
const hashesDiffer = (a, b) => a !== null && b !== null && a !== b;

/**
 * Pure: the first evidence violation of one provider's parsed replies, or null. `logs` (parsed eth_getLogs) is checked
 * against the request: address = pool, exactly the 4 LiquidationCall topics with topic0 = LIQUIDATION_CALL_TOPIC, the
 * indexed user one of the record's borrowers, block inside [block, maxBlock]. Each known receipt (`own` = ours, `rival`
 * = the first rival's; undefined = not known) is checked against every non-removed log of its tx: same block number,
 * same block hash when both carry one, and status 1 (a tx with a log cannot have reverted); `rivalBlock` (the block of
 * the first rival log) must be that log's block (number, and hash when both carry one). Never throws.
 */
export function evidenceViolation(rec, { logs, own, rival, rivalBlock } = {}) {
  try {
    for (const l of logs) {
      if (l.address !== rec.pool) return "LOG_ADDRESS_MISMATCH";
      if (l.topics.length !== 4 || l.topics[0] !== TOPIC0) return "LOG_TOPIC_MISMATCH";
      const user = USER_TOPIC.exec(l.topics[3]);
      if (!user || !rec.borrowers.includes(`0x${user[1]}`)) return "LOG_BORROWER_MISMATCH";
      if (l.blockNumber < rec.block || l.blockNumber > rec.maxBlock) return "LOG_OUTSIDE_WINDOW";
    }
    const live = logs.filter((l) => !l.removed);
    const first = [...live].sort(byPosition).find((l) => l.txHash !== rec.ownTxHash);
    for (const rc of [own, rival]) {
      if (!rc) continue; // (undefined: not known on this step; null: no receipt of ours)
      if (rc === rival && (!first || rc.txHash !== first.txHash)) return "LOG_RECEIPT_MISMATCH";
      for (const l of live.filter((x) => x.txHash === rc.txHash)) {
        if (l.blockNumber !== rc.blockNumber || hashesDiffer(l.blockHash, rc.blockHash)) return "LOG_RECEIPT_MISMATCH";
        if (rc.status !== 1n) return "RECEIPT_REVERTED_WITH_LOG";
      }
    }
    if (rivalBlock && (!first || rivalBlock.number !== first.blockNumber || hashesDiffer(rivalBlock.hash, first.blockHash) || hashesDiffer(rivalBlock.hash, rival?.blockHash ?? null))) return "LOG_RECEIPT_MISMATCH";
    return null;
  } catch {
    return "RPC_MALFORMED";
  }
}

/** One provider -> { kind: "VIEW", view, coinbase } | { kind: "ANSWER_ERROR", code } | { kind: "ABSENT" }. Never throws. */
async function readView(p, rec, confirmations) {
  try {
    return await readViewChecked(p, rec, confirmations);
  } catch {
    return { kind: "ANSWER_ERROR", code: "RPC_MALFORMED" };
  }
}
async function readViewChecked(p, rec, confirmations) {
  const call = (m, params) => {
    if (!RECON_METHODS.has(m)) throw Object.assign(new Error("RECON_METHOD_REFUSED"), { code: "RECON_METHOD_REFUSED" });
    return p.call(m, params);
  };
  // every read of a step is settled (a synchronous throw included) before the provider's step is decided
  const settle = (reads) => Promise.allSettled(reads.map(([m, params]) => Promise.resolve().then(() => call(m, params))));
  const evidence = (args) => {
    const code = evidenceViolation(rec, args);
    return code ? [{ kind: "ANSWER_ERROR", code }] : [];
  };
  const [headS] = await settle([["eth_blockNumber", []]]);
  const head = replyOf(headS, big);
  const d1 = classifyProviderReplies([head]);
  if (d1.kind !== "OK") return d1;
  if (head.value < rec.maxBlock + confirmations) return { kind: "VIEW", view: { final: false }, coinbase: null };

  const filter = { address: rec.pool, fromBlock: hx(rec.block), toBlock: hx(rec.maxBlock), topics: [LIQUIDATION_CALL_TOPIC, null, null, rec.borrowers.map((b) => `0x${b.slice(2).padStart(64, "0")}`)] };
  const [ownS, logsS] = await settle([["eth_getTransactionReceipt", [rec.ownTxHash]], ["eth_getLogs", [filter]]]);
  const [ownR, logsR] = [replyOf(ownS, (v) => parseReceipt(v, rec.ownTxHash, false)), replyOf(logsS, parseLogs)];
  const d2 = classifyProviderReplies([ownR, logsR, ...(logsR.kind === "OK" ? evidence({ logs: logsR.value, own: ownR.kind === "OK" ? ownR.value : undefined }) : [])]);
  if (d2.kind !== "OK") return d2;
  const [own, logs] = [ownR.value, logsR.value];
  // The view is what providers must AGREE on. Besides position (tx, block number, log index) it carries each log's
  // indexed borrower, and `hashes` lists every block hash the provider returned for this evidence (our receipt's, each
  // log's, then the rival receipt's and block's), in a fixed order: two providers whose evidence names different blocks
  // or different borrowers do not agree (round 3).
  const live = logs.filter((l) => !l.removed).sort(byPosition);
  const liquidations = live.map(({ txHash, blockNumber, logIndex, topics }) => ({ txHash, blockNumber, logIndex, borrower: `0x${USER_TOPIC.exec(topics[3])[1]}` }));
  const view = { final: true, own: own ? { blockNumber: own.blockNumber, status: own.status } : null, liquidations, winner: null };
  const hashes = [own ? own.blockHash : null, ...live.map((l) => l.blockHash)];
  const first = liquidations.find((l) => l.txHash !== rec.ownTxHash);
  if (!first) return { kind: "VIEW", view, hashes, coinbase: null };

  const [rcS, blkS, traceS] = await settle([["eth_getTransactionReceipt", [first.txHash]], ["eth_getBlockByNumber", [hx(first.blockNumber), false]], ["debug_traceTransaction", [first.txHash, { tracer: "callTracer" }]]]);
  const [rcR, blkR] = [replyOf(rcS, (v) => parseReceipt(v, first.txHash, true)), replyOf(blkS, parseBlock)];
  const known = { logs, own, rival: rcR.kind === "OK" ? rcR.value : undefined, rivalBlock: blkR.kind === "OK" ? blkR.value : undefined };
  const d3 = classifyProviderReplies([rcR, blkR, ...(known.rival || known.rivalBlock ? evidence(known) : [])]);
  if (d3.kind !== "OK") return d3;
  const [rc, blk] = [rcR.value, blkR.value];
  view.winner = { txHash: first.txHash, from: rc.from, to: rc.to, blockNumber: first.blockNumber, gasUsed: rc.gasUsed, effectiveGasPrice: rc.effectiveGasPrice, baseFeePerGas: blk.baseFeePerGas, miner: blk.miner };
  // the trace is optional: unsupported, an error, or an unusable shape all leave the coinbase part unknown (null)
  hashes.push(rc.blockHash, blk.hash);
  return { kind: "VIEW", view, hashes, coinbase: traceS.status === "fulfilled" ? coinbaseTransferWei(traceS.value, blk.miner) : null };
}
/** Pure: two providers' views agree — the same view, and no block hash that both returned differs (a provider that omits a hash is not a conflict). */
export function viewsAgree(a, b) {
  if (bigStr(a?.view) !== bigStr(b?.view)) return false;
  const [ha, hb] = [Array.isArray(a?.hashes) ? a.hashes : [], Array.isArray(b?.hashes) ? b.hashes : []];
  return ha.length === hb.length && ha.every((h, i) => !hashesDiffer(h ?? null, hb[i] ?? null));
}

/** Pure: classify one agreed view (see the header). */
export function classifyOevResult(rec, view, coinbase = null) {
  if (!view?.final) return { status: "UNKNOWN", reason: "WINDOW_OPEN" };
  const { own, liquidations, winner } = view;
  if (own) {
    if (own.blockNumber < rec.block || own.blockNumber > rec.maxBlock) return { status: "UNKNOWN", reason: "OWN_TX_OUTSIDE_WINDOW" };
    if (own.status !== 1n) return { status: "UNKNOWN", reason: "OWN_TX_REVERTED" };
    if (!liquidations.some((l) => l.txHash === rec.ownTxHash)) return { status: "UNKNOWN", reason: "OWN_TX_NO_LIQUIDATION" };
    // precedence: our tx executed and paid its bid, whatever a rival did in the same window
    return { status: "WON", reason: null, bidPaidWei: rec.bidWei, blockNumber: own.blockNumber, rivalAlsoLanded: liquidations.some((l) => l.txHash !== rec.ownTxHash) };
  }
  if (liquidations.some((l) => l.txHash === rec.ownTxHash)) return { status: "UNKNOWN", reason: "OWN_LOG_WITHOUT_RECEIPT" };
  if (!winner) return { status: "NOT_LANDED", reason: null };
  if (winner.effectiveGasPrice < winner.baseFeePerGas) return { status: "UNKNOWN", reason: "WINNER_FEE_INVALID" };
  const priorityFeeWei = (winner.effectiveGasPrice - winner.baseFeePerGas) * winner.gasUsed;
  return { status: "LOST", reason: null, winner: { txHash: winner.txHash, from: winner.from, to: winner.to, blockNumber: winner.blockNumber }, priorityFeeWei,
    coinbaseTransferWei: coinbase, winningBidWei: coinbase === null ? null : priorityFeeWei + coinbase };
}

/** reconcileOevResult({ record, providers: [{ provider, call }], confirmations }) -> classification (never throws). */
export async function reconcileOevResult(input = {}) {
  try {
    return await reconcileChecked(input ?? {});
  } catch {
    return { schema: OEV_RECON_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, record: null, status: "UNKNOWN", reason: "RECON_ERROR" };
  }
}
const identityOf = (p) => {
  try {
    return providerIdentity(p);
  } catch {
    return null;
  }
};
async function reconcileChecked({ record, providers = [], confirmations = 3n }) {
  const rec = record && typeof record === "object" && { ...record, pool: lcIf(record.pool, ADDR), ownTxHash: lcIf(record.ownTxHash, H32), borrowers: Array.isArray(record.borrowers) ? record.borrowers.map((b) => lcIf(b, ADDR)) : null };
  const out = (r) => ({ schema: OEV_RECON_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, record: rec?.ownTxHash ?? null, ...r }); // (R4: validated only)
  if (!validRecord(rec) || typeof confirmations !== "bigint" || confirmations < 0n || !Array.isArray(providers)) return out({ status: "UNKNOWN", reason: "RECORD_INVALID" });
  const results = await Promise.all(providers.map((p) => readView(p, rec, confirmations)));
  // VETO: every answer counts, whatever its tag. An error answer (an RPC error, a malformed or inconsistent reply) never
  // lets the others decide alone.
  const codes = [...new Set(results.filter((r) => r.kind === "ANSWER_ERROR").map((r) => r.code))].sort();
  const errorAnswers = results.filter((r) => r.kind === "ANSWER_ERROR").length;
  if (errorAnswers > 0) return out({ status: "UNKNOWN", reason: "PROVIDER_DISAGREEMENT", errorAnswers, answerErrors: codes });
  const views = results.map((r, i) => ({ ...r, id: r.kind === "VIEW" ? identityOf(providers[i]) : null })).filter((r) => r.kind === "VIEW");
  // QUORUM: only identified views count, once per identity (providerIdentity: the repo's rpcProviderKey rule)
  const ids = new Set(views.map((v) => v.id).filter((id) => id !== null));
  if (ids.size < 2) return out({ status: "UNKNOWN", reason: "RECON_QUORUM_UNMET", providersAnswered: ids.size, unidentified: views.filter((v) => v.id === null).length });
  if (views.some((v) => !v.view.final)) return out({ status: "UNKNOWN", reason: "WINDOW_OPEN" });
  // every pair must agree (hash agreement is not transitive when a provider omits a hash, so compare all pairs)
  if (views.some((a, i) => views.some((b, j) => j > i && !viewsAgree(a, b)))) return out({ status: "UNKNOWN", reason: "PROVIDER_DISAGREEMENT", errorAnswers: 0, answerErrors: [] });
  const traced = views.map((v) => v.coinbase).filter((c) => c !== null);
  const coinbase = traced.length && traced.every((c) => c === traced[0]) ? traced[0] : null;
  return out(classifyOevResult(rec, views[0].view, coinbase));
}

/** Pure: a WON / LOST result -> { netBeforeBidWei, winningBidWei, won } for the rolling table (null when not usable). */
export function observationFromResult(rec, result) {
  if (result?.status === "WON") return { netBeforeBidWei: rec.netBeforeBidWei, winningBidWei: rec.bidWei, won: true };
  if (result?.status === "LOST" && typeof result.winningBidWei === "bigint") return { netBeforeBidWei: rec.netBeforeBidWei, winningBidWei: result.winningBidWei, won: false };
  return null;
}

const tableConfigInvalid = () => Object.assign(new Error("TABLE_CONFIG_INVALID"), { code: "TABLE_CONFIG_INVALID" });
/** The config's shade table (copied once) and row bound, or null. */
function tableConfigOf(cfg) {
  try {
    if (!isObj(cfg)) return null;
    const [st, max] = [cfg.shadeTable, cfg.maxPerBucket === undefined ? 64 : cfg.maxPerBucket];
    const shadeTable = Array.isArray(st) ? st.map((b) => (isObj(b) ? { upToNetWei: b.upToNetWei, bidShareBps: b.bidShareBps } : null)) : null;
    return validateShadeTable(shadeTable) || !Number.isSafeInteger(max) || max < 1 || max > MAX_TABLE_ROWS ? null : { shadeTable, maxPerBucket: max };
  } catch {
    return null;
  }
}
/**
 * The incoming table's rows, sanitized (never throws): rows[k] must be an array of { shareBps: bigint >= 0, won: boolean };
 * a row of any other shape is REPLACED BY AN EMPTY ROW (never partially used); a table that cannot be read at all (not an
 * object, `rows` not an array, a throwing getter) is an empty table. Every kept row is trimmed to its newest `max`.
 */
function rowsOf(table, n, max) {
  const empty = () => Array.from({ length: n }, () => Object.freeze([]));
  try {
    const src = isObj(table) && Array.isArray(table.rows) ? table.rows : [];
    return Array.from({ length: n }, (_, k) => {
      try {
        const row = src[k];
        if (!Array.isArray(row)) return Object.freeze([]);
        // Array.from visits every index: a hole in a sparse row is an invalid entry (map / every would skip it)
        const copy = Array.from(row, (x) => (isObj(x) ? { shareBps: x.shareBps, won: x.won } : null));
        if (!copy.every((x) => x && typeof x.shareBps === "bigint" && x.shareBps >= 0n && typeof x.won === "boolean")) return Object.freeze([]);
        return Object.freeze(copy.slice(-max).map(Object.freeze));
      } catch {
        return Object.freeze([]);
      }
    });
  } catch {
    return empty();
  }
}
/**
 * Pure, bounded: appends one observation's winning-bid share (bps of our net before bid) to its size bucket's rolling
 * row. Returns a new frozen table ({ rows }) in which EVERY row holds at most `maxPerBucket` entries (the newest); the
 * shade table only supplies the edges. A malformed or hostile table / observation never throws (see rowsOf; an unusable
 * observation is ignored); only a bad config throws its typed TABLE_CONFIG_INVALID.
 */
export function updateWinningBidTable(table, obs, cfg) {
  const conf = tableConfigOf(cfg);
  if (!conf) throw tableConfigInvalid();
  const rows = rowsOf(table, conf.shadeTable.length, conf.maxPerBucket);
  let o = null;
  try {
    o = isObj(obs) ? { net: obs.netBeforeBidWei, paid: obs.winningBidWei, won: obs.won === true } : null;
  } catch { /* an unreadable observation is ignored */ }
  if (o && typeof o.net === "bigint" && o.net > 0n && typeof o.paid === "bigint" && o.paid >= 0n) {
    const k = shadeBucketOf(conf.shadeTable, o.net);
    rows[k] = Object.freeze([...rows[k], Object.freeze({ shareBps: (o.paid * 10_000n) / o.net, won: o.won })].slice(-conf.maxPerBucket));
  }
  return Object.freeze({ rows: Object.freeze(rows) });
}
