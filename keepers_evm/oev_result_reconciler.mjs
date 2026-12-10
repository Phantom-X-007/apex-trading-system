/**
 * APEX OEV P3 (Lane B) — result reconciler R. READ-ONLY and DISARMED: only the reads in RECON_METHODS reach a provider
 * (anything else is refused before a request); nothing is signed or sent. For one submitted-bid record it reads, on >= 2
 * providers, the Aave v3 LiquidationCall logs of the record's borrowers inside [block, maxBlock] (once that window has
 * `confirmations` blocks on top), our tx's receipt and, for a rival, its receipt, block and (optional) call trace:
 *   WON         our tx landed in the window, succeeded and emitted one of the LiquidationCall logs
 *   LOST        a rival tx liquidated a record borrower first; its bid = priority fee x gasUsed + coinbase transfer
 *               (the transfer needs a callTracer trace; without one, or if traces disagree, winningBidWei is null)
 *   NOT_LANDED  the window closed with neither our tx nor any liquidation of the record's borrowers
 *   UNKNOWN     window still open, < 2 distinct providers answered, providers disagree (an error answer or a malformed
 *               reply from any provider is a disagreement; only a transport no-answer makes a provider absent), or our
 *               tx is out of window / reverted / did not liquidate (a named reason each: nothing is ever guessed)
 * Observations feed a bounded rolling table of winning-bid shares per size bucket (pure). It is input to an owner-reviewed
 * shade proposal (oev_shade_calibration.mjs) only: no cap and no shade table is ever changed automatically.
 * Restack hardening (#846 OEV_EVAL_RULES): R8 every provider value has its JSON type checked before any pattern and is
 * never String()-ed (a non-string address / hash / quantity is RPC_MALFORMED: a malformed ANSWER, so the result is
 * UNKNOWN / PROVIDER_DISAGREEMENT); R2 the shared answer rule decides which providers are absent and which answered; R4 the
 * result holds closed-list codes, bigints and validated lower-case hashes / addresses only (a winner's `to` is null for a
 * contract creation); nothing throws out of reconcileOevResult (RECON_ERROR).
 */
import { classifyProviderOutcome, eventTopic } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { providerIdentity } from "./aave_v3_liquidation_exec.mjs";
import { shadeBucketOf, validateShadeTable } from "./oev_bid_optimizer.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const OEV_RECON_SCHEMA = "apex.keepers_evm.oev_result_reconciler.v2";
export const RECON_METHODS = Object.freeze(new Set(["eth_blockNumber", "eth_getTransactionReceipt", "eth_getLogs", "eth_getBlockByNumber", "debug_traceTransaction"]));
export const LIQUIDATION_CALL_TOPIC = eventTopic("LiquidationCall(address,address,address,uint256,uint256,address,bool)");
export const MAX_RECORD_BORROWERS = 16;
export const MAX_TABLE_ROWS = 1_024;
const [ADDR, H32] = [/^0x[0-9a-f]{40}$/, /^0x[0-9a-f]{64}$/];
const malformed = (what) => Object.assign(new Error(`RPC_MALFORMED: ${what}`), { code: "RPC_MALFORMED" });
/** R8: a string matching `re`, lower-cased; anything else (any other JSON type included) is null. Never String()s. */
const lcIf = (v, re) => (typeof v === "string" && re.test(v.toLowerCase()) ? v.toLowerCase() : null);
const addrOf = (v, what) => lcIf(v, ADDR) ?? (() => { throw malformed(what); })();
const big = (h) => {
  if (typeof h !== "string" || !/^0x[0-9a-fA-F]{1,64}$/.test(h)) throw malformed("not a hex quantity");
  return BigInt(h);
};
const hx = (n) => `0x${n.toString(16)}`;
const bigStr = (o) => JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : v));

function validRecord(r) {
  return r && Number.isSafeInteger(r.chainId) && typeof r.pool === "string" && ADDR.test(r.pool) && Array.isArray(r.borrowers) && r.borrowers.length >= 1 && r.borrowers.length <= MAX_RECORD_BORROWERS
    && r.borrowers.every((b) => typeof b === "string" && ADDR.test(b)) && typeof r.ownTxHash === "string" && H32.test(r.ownTxHash) && [r.bidWei, r.netBeforeBidWei].every((v) => typeof v === "bigint" && v >= 0n)
    && typeof r.block === "bigint" && typeof r.maxBlock === "bigint" && r.block > 0n && r.block <= r.maxBlock;
}

/** Sum of value moved to `miner` by non-reverted CALL / CREATE / SELFDESTRUCT frames of a callTracer trace. */
export function coinbaseTransferWei(frame, miner) {
  if (!frame || frame.error) return 0n;
  const own = ["CALL", "CREATE", "CREATE2", "SELFDESTRUCT"].includes(frame.type) && lcIf(frame.to, ADDR) === miner && frame.value ? big(frame.value) : 0n;
  if (frame.calls !== undefined && frame.calls !== null && !Array.isArray(frame.calls)) throw malformed("trace calls");
  return (frame.calls ?? []).reduce((s, c) => s + coinbaseTransferWei(c, miner), own);
}

async function readView(p, rec, confirmations) {
  const call = (m, params) => {
    if (!RECON_METHODS.has(m)) throw Object.assign(new Error(`RECON_METHOD_REFUSED: ${String(m).slice(0, 40)}`), { code: "RECON_METHOD_REFUSED" });
    return p.call(m, params);
  };
  const head = big(await call("eth_blockNumber", []));
  if (head < rec.maxBlock + confirmations) return { final: false };
  const [own, logs] = await Promise.all([
    call("eth_getTransactionReceipt", [rec.ownTxHash]),
    call("eth_getLogs", [{ address: rec.pool, fromBlock: hx(rec.block), toBlock: hx(rec.maxBlock), topics: [LIQUIDATION_CALL_TOPIC, null, null, rec.borrowers.map((b) => `0x${b.slice(2).padStart(64, "0")}`)] }]),
  ]);
  if (!Array.isArray(logs)) throw malformed("eth_getLogs");
  if (own !== null && (typeof own !== "object" || Array.isArray(own))) throw malformed("own receipt");
  if (logs.some((l) => l === null || typeof l !== "object" || Array.isArray(l) || (l.removed !== undefined && typeof l.removed !== "boolean") || lcIf(l.address, ADDR) === null)) {
    throw malformed("log entry"); // (a log is never silently dropped: a hidden rival would read as NOT_LANDED)
  }
  const liquidations = logs.filter((l) => l.removed !== true && lcIf(l.address, ADDR) === rec.pool).map((l) => ({ txHash: lcIf(l.transactionHash, H32) ?? (() => { throw malformed("log transactionHash"); })(), blockNumber: big(l.blockNumber), logIndex: big(l.logIndex) }))
    .sort((a, b) => (a.blockNumber !== b.blockNumber ? (a.blockNumber < b.blockNumber ? -1 : 1) : a.logIndex < b.logIndex ? -1 : 1));
  const view = { final: true, own: own ? { blockNumber: big(own.blockNumber), status: big(own.status) } : null, liquidations, winner: null };
  const first = liquidations.find((l) => l.txHash !== rec.ownTxHash);
  if (!first) return { view, coinbase: null };
  const [rc, blk] = await Promise.all([call("eth_getTransactionReceipt", [first.txHash]), call("eth_getBlockByNumber", [hx(first.blockNumber), false])]);
  if (!rc || typeof rc !== "object" || !blk || typeof blk !== "object" || big(blk.number) !== first.blockNumber) throw malformed("winner receipt / block");
  const miner = addrOf(blk.miner, "block miner");
  const to = rc.to === null ? null : addrOf(rc.to, "winner to"); // (null: a contract creation)
  view.winner = { txHash: first.txHash, from: addrOf(rc.from, "winner from"), to, blockNumber: first.blockNumber, gasUsed: big(rc.gasUsed), effectiveGasPrice: big(rc.effectiveGasPrice), baseFeePerGas: big(blk.baseFeePerGas), miner };
  let coinbase = null;
  try {
    coinbase = coinbaseTransferWei(await call("debug_traceTransaction", [first.txHash, { tracer: "callTracer" }]), miner);
  } catch { /* trace unsupported on this provider: the coinbase part stays unknown */ }
  return { view, coinbase };
}

/** Pure: classify one agreed view (see the header). */
export function classifyOevResult(rec, view, coinbase = null) {
  if (!view?.final) return { status: "UNKNOWN", reason: "WINDOW_OPEN" };
  const { own, liquidations, winner } = view;
  if (own) {
    if (own.blockNumber < rec.block || own.blockNumber > rec.maxBlock) return { status: "UNKNOWN", reason: "OWN_TX_OUTSIDE_WINDOW" };
    if (own.status !== 1n) return { status: "UNKNOWN", reason: "OWN_TX_REVERTED" };
    if (!liquidations.some((l) => l.txHash === rec.ownTxHash)) return { status: "UNKNOWN", reason: "OWN_TX_NO_LIQUIDATION" };
    return { status: "WON", reason: null, bidPaidWei: rec.bidWei, blockNumber: own.blockNumber };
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
async function reconcileChecked({ record, providers = [], confirmations = 3n }) {
  const rec = record && typeof record === "object" && { ...record, pool: lcIf(record.pool, ADDR), ownTxHash: lcIf(record.ownTxHash, H32), borrowers: Array.isArray(record.borrowers) ? record.borrowers.map((b) => lcIf(b, ADDR)) : null };
  const out = (r) => ({ schema: OEV_RECON_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, record: rec?.ownTxHash ?? null, ...r }); // (R4: validated only)
  if (!validRecord(rec) || typeof confirmations !== "bigint" || confirmations < 0n || !Array.isArray(providers)) return out({ status: "UNKNOWN", reason: "RECORD_INVALID" });
  // ONE answer rule (the shared classifyProviderOutcome, as in the plan builders): a transport no-answer makes that provider
  // ABSENT; everything else a provider returns is an ANSWER — a view, a JSON-RPC error at any HTTP status, a malformed
  // reply — and all answers must agree, so an error answer or a malformed one never lets the others decide alone
  // (PROVIDER_DISAGREEMENT). A provider counts once per identity (providerIdentity: the repo's rpcProviderKey rule on its
  // `provider` tag); a blank identity never counts. At least two distinct providers must give agreeing views.
  const settled = await Promise.allSettled(providers.map((p) => readView(p, rec, confirmations)));
  const byId = new Map();
  let errorAnswers = 0;
  let unidentified = 0;
  settled.forEach((s, i) => {
    if (s.status === "rejected") {
      if (classifyProviderOutcome({ ok: false, error: s.reason }).kind === "ANSWER") errorAnswers += 1;
      return;
    }
    const id = providerIdentity(providers[i]);
    if (id === null) unidentified += 1;
    else byId.set(id, [...(byId.get(id) ?? []), s.value]);
  });
  const got = [...byId.values()].flat();
  if (errorAnswers > 0) return out({ status: "UNKNOWN", reason: "PROVIDER_DISAGREEMENT", errorAnswers });
  if (byId.size < 2) return out({ status: "UNKNOWN", reason: "RECON_QUORUM_UNMET", providersAnswered: byId.size, unidentified });
  if (got.some((g) => !g.view)) return out({ status: "UNKNOWN", reason: "WINDOW_OPEN" });
  if (got.some((g) => bigStr(g.view) !== bigStr(got[0].view))) return out({ status: "UNKNOWN", reason: "PROVIDER_DISAGREEMENT" });
  const traced = got.map((g) => g.coinbase).filter((c) => c !== null);
  const coinbase = traced.length && traced.every((c) => c === traced[0]) ? traced[0] : null;
  return out(classifyOevResult(rec, got[0].view, coinbase));
}

/** Pure: a WON / LOST result -> { netBeforeBidWei, winningBidWei, won } for the rolling table (null when not usable). */
export function observationFromResult(rec, result) {
  if (result?.status === "WON") return { netBeforeBidWei: rec.netBeforeBidWei, winningBidWei: rec.bidWei, won: true };
  if (result?.status === "LOST" && typeof result.winningBidWei === "bigint") return { netBeforeBidWei: rec.netBeforeBidWei, winningBidWei: result.winningBidWei, won: false };
  return null;
}

/**
 * Pure, bounded: appends one observation's winning-bid share (bps of our net before bid) to its size bucket's rolling
 * row, keeping the newest `maxPerBucket`. Returns a new frozen table ({ rows }); the shade table only supplies the edges.
 */
export function updateWinningBidTable(table, obs, { shadeTable, maxPerBucket = 64 }) {
  if (validateShadeTable(shadeTable) || !Number.isSafeInteger(maxPerBucket) || maxPerBucket < 1 || maxPerBucket > MAX_TABLE_ROWS) throw Object.assign(new Error("TABLE_CONFIG_INVALID"), { code: "TABLE_CONFIG_INVALID" });
  const rows = shadeTable.map((_, i) => table?.rows?.[i] ?? []);
  if (!obs || typeof obs.netBeforeBidWei !== "bigint" || obs.netBeforeBidWei <= 0n || typeof obs.winningBidWei !== "bigint" || obs.winningBidWei < 0n) return Object.freeze({ rows: Object.freeze(rows) });
  const k = shadeBucketOf(shadeTable, obs.netBeforeBidWei);
  rows[k] = Object.freeze([...rows[k], Object.freeze({ shareBps: (obs.winningBidWei * 10_000n) / obs.netBeforeBidWei, won: obs.won === true })].slice(-maxPerBucket));
  return Object.freeze({ rows: Object.freeze(rows) });
}
