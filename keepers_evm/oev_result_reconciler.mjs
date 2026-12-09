/**
 * APEX OEV P3 (Lane B) — result reconciler R. READ-ONLY and DISARMED: only the reads in RECON_METHODS reach a provider
 * (anything else is refused before a request); nothing is signed or sent. For one submitted-bid record it reads, on >= 2
 * providers, the Aave v3 LiquidationCall logs of the record's borrowers inside [block, maxBlock] (once that window has
 * `confirmations` blocks on top), our tx's receipt and, for a rival, its receipt, block and (optional) call trace:
 *   WON         our tx landed in the window, succeeded and emitted one of the LiquidationCall logs
 *   LOST        a rival tx liquidated a record borrower first; its bid = priority fee x gasUsed + coinbase transfer
 *               (the transfer needs a callTracer trace; without one, or if traces disagree, winningBidWei is null)
 *   NOT_LANDED  the window closed with neither our tx nor any liquidation of the record's borrowers
 *   UNKNOWN     window still open, < 2 providers answered, providers disagree, or our tx is out of window / reverted /
 *               did not liquidate (a named reason each: nothing is ever guessed)
 * Observations feed a bounded rolling table of winning-bid shares per size bucket (pure). It is input to an owner-reviewed
 * shade proposal (oev_shade_calibration.mjs) only: no cap and no shade table is ever changed automatically.
 */
import { eventTopic } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { shadeBucketOf, validateShadeTable } from "./oev_bid_optimizer.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const OEV_RECON_SCHEMA = "apex.keepers_evm.oev_result_reconciler.v1";
export const RECON_METHODS = Object.freeze(new Set(["eth_blockNumber", "eth_getTransactionReceipt", "eth_getLogs", "eth_getBlockByNumber", "debug_traceTransaction"]));
export const LIQUIDATION_CALL_TOPIC = eventTopic("LiquidationCall(address,address,address,uint256,uint256,address,bool)");
export const MAX_RECORD_BORROWERS = 16;
export const MAX_TABLE_ROWS = 1_024;
const [ADDR, H32] = [/^0x[0-9a-f]{40}$/, /^0x[0-9a-f]{64}$/];
const lc = (s) => String(s ?? "").toLowerCase();
const big = (h) => {
  if (!/^0x[0-9a-fA-F]{1,64}$/.test(String(h))) throw Object.assign(new Error("RPC_MALFORMED: not a hex quantity"), { code: "RPC_MALFORMED" });
  return BigInt(h);
};
const hx = (n) => `0x${n.toString(16)}`;
const bigStr = (o) => JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : v));

function validRecord(r) {
  return r && Number.isSafeInteger(r.chainId) && ADDR.test(r.pool) && Array.isArray(r.borrowers) && r.borrowers.length >= 1 && r.borrowers.length <= MAX_RECORD_BORROWERS
    && r.borrowers.every((b) => ADDR.test(b)) && H32.test(r.ownTxHash) && [r.bidWei, r.netBeforeBidWei].every((v) => typeof v === "bigint" && v >= 0n)
    && typeof r.block === "bigint" && typeof r.maxBlock === "bigint" && r.block > 0n && r.block <= r.maxBlock;
}

/** Sum of value moved to `miner` by non-reverted CALL / CREATE / SELFDESTRUCT frames of a callTracer trace. */
export function coinbaseTransferWei(frame, miner) {
  if (!frame || frame.error) return 0n;
  const own = ["CALL", "CREATE", "CREATE2", "SELFDESTRUCT"].includes(frame.type) && lc(frame.to) === miner && frame.value ? big(frame.value) : 0n;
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
  if (!Array.isArray(logs)) throw Object.assign(new Error("RPC_MALFORMED: eth_getLogs"), { code: "RPC_MALFORMED" });
  const liquidations = logs.filter((l) => !l.removed && lc(l.address) === rec.pool).map((l) => ({ txHash: lc(l.transactionHash), blockNumber: big(l.blockNumber), logIndex: big(l.logIndex) }))
    .sort((a, b) => (a.blockNumber !== b.blockNumber ? (a.blockNumber < b.blockNumber ? -1 : 1) : a.logIndex < b.logIndex ? -1 : 1));
  const view = { final: true, own: own ? { blockNumber: big(own.blockNumber), status: big(own.status) } : null, liquidations, winner: null };
  const first = liquidations.find((l) => l.txHash !== rec.ownTxHash);
  if (!first) return { view, coinbase: null };
  const [rc, blk] = await Promise.all([call("eth_getTransactionReceipt", [first.txHash]), call("eth_getBlockByNumber", [hx(first.blockNumber), false])]);
  if (!rc || !blk || big(blk.number) !== first.blockNumber) throw Object.assign(new Error("RPC_MALFORMED: winner receipt / block"), { code: "RPC_MALFORMED" });
  const miner = lc(blk.miner);
  view.winner = { txHash: first.txHash, from: lc(rc.from), to: lc(rc.to), blockNumber: first.blockNumber, gasUsed: big(rc.gasUsed), effectiveGasPrice: big(rc.effectiveGasPrice), baseFeePerGas: big(blk.baseFeePerGas), miner };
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
export async function reconcileOevResult({ record, providers = [], confirmations = 3n }) {
  const out = (r) => ({ schema: OEV_RECON_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, record: record?.ownTxHash ?? null, ...r });
  const rec = record && { ...record, pool: lc(record.pool), ownTxHash: lc(record.ownTxHash), borrowers: Array.isArray(record.borrowers) ? record.borrowers.map(lc) : record.borrowers };
  if (!validRecord(rec) || typeof confirmations !== "bigint" || confirmations < 0n) return out({ status: "UNKNOWN", reason: "RECORD_INVALID" });
  const got = (await Promise.allSettled(providers.map((p) => readView(p, rec, confirmations)))).filter((s) => s.status === "fulfilled").map((s) => s.value);
  if (got.length < 2) return out({ status: "UNKNOWN", reason: "RECON_QUORUM_UNMET", providersAnswered: got.length });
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
