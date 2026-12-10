/**
 * APEX OEV P3 (Lane B) — bid optimizer B for one evaluated option of oev_opportunity_eval.mjs (P2). PURE, exact BigInt,
 * deterministic, DISARMED (LIVE_BROADCAST_CAPABLE = false): no key, no I/O, no env var; config is passed in (runner wiring
 * is P5). First-price, sealed, common-value auctions (spec §3): bid b = shade(net) clamped by the owner's caps, so
 *   b = min( shade(net), perTxCapWei, dailyCapWei - spentTodayWei, net - minNetWei )
 *   shade(net) = max( share_k x net, max_{j<k} share_j x (upTo_j - 1) )   (k = net's size bucket; floor division)
 * The envelope makes the bid non-decreasing in net across bucket edges (a larger opportunity never bids less). Caps bind
 * before any model and default to 0, so an unconfigured auction always refuses BID_CAP_ZERO. Caps are owner-only: nothing
 * here (or in the reconciler / calibration) changes them.
 * Restack on the hardened P2 (#846, OEV_EVAL_RULES):
 *   OEV  a bid is derived only from a CONFIRMED, CURRENT report: the caller passes the whole evaluation record, which must
 *        be status OK (DEGRADED or any refusal: NET_UNCERTAIN), carry the report digest and the pin it was evaluated at
 *        (REPORT_UNCONFIRMED otherwise), and still be inside its bundle window at the caller's head (headBlock <
 *        trigger.maxBlock, else REPORT_STALE); the option must be one of that evaluation's own options
 *        (OPTION_NOT_IN_EVALUATION). The bid names what it was derived from: calldataKeccak, reportKeccak, pinHash.
 *   R3   exact BigInt; net after bid = net - bid >= minNetWei >= 1 (strictly positive). Block heights (pin.number,
 *        headBlock) are bigints >= 0 with the pin not above the head, else BLOCK_HEIGHT_INVALID (blockHeightRefusal).
 *   R4   every record is closed-form: a reason from OEV_BID_REASONS, whitelisted numbers, hashes; no free-text field.
 *   R8   JSON types before patterns; the function never throws (OPTIMIZER_ERROR).
 */
export const LIVE_BROADCAST_CAPABLE = false;
const BPS = 10_000n;
export const OEV_BID_SCHEMA = "apex.keepers_evm.oev_bid_optimizer.v2";
export const BID_SHARE_CEILING_BPS = 9_600n; // spec §3: hard ceiling 96% of net (createAdaptiveAuctionBidder)
export const MAX_SHADE_BUCKETS = 8;
export const DEFAULT_OEV_BID_CONFIG = Object.freeze({ perTxCapWei: 0n, dailyCapWei: 0n, spentTodayWei: 0n, minNetWei: 1n, shadeTable: Object.freeze([Object.freeze({ upToNetWei: null, bidShareBps: 0n })]) });
/** R4: the closed list of NO_BID reasons. */
export const OEV_BID_REASONS = Object.freeze(new Set([
  "CONFIG_INVALID", "BID_CAP_ZERO", "NET_UNCERTAIN", "REPORT_UNCONFIRMED", "REPORT_STALE", "OPTION_INVALID", "OPTION_NOT_IN_EVALUATION",
  "DAILY_CAP_EXHAUSTED", "NET_BELOW_MIN", "BID_ZERO", "OPTIMIZER_ERROR", "BLOCK_HEIGHT_INVALID",
]));
const isBig = (v) => typeof v === "bigint";
const isU = (v) => isBig(v) && v >= 0n;
const isHash = (v) => typeof v === "string" && /^0x[0-9a-f]{64}$/.test(v); // R8: the type first
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

/** Validates a shade table: 1..8 buckets, upToNetWei strictly ascending (exclusive upper edge), last bucket open (null). */
export function validateShadeTable(table) {
  if (!Array.isArray(table) || table.length < 1 || table.length > MAX_SHADE_BUCKETS) return "shade table needs 1..8 buckets";
  for (const [i, b] of table.entries()) {
    const last = i === table.length - 1;
    if (!isObj(b) || !isU(b.bidShareBps) || b.bidShareBps > BID_SHARE_CEILING_BPS) return `bucket ${i}: bidShareBps must be a BigInt in [0, ${BID_SHARE_CEILING_BPS}]`;
    if (last ? b.upToNetWei !== null : !(isBig(b.upToNetWei) && b.upToNetWei > (i ? table[i - 1].upToNetWei : 0n))) return `bucket ${i}: upToNetWei must ascend; only the last is null`;
  }
  return null;
}

/** Size bucket of a net (wei): the first bucket with net < upToNetWei; the open last bucket otherwise. */
export function shadeBucketOf(table, netWei) {
  const k = table.findIndex((b) => b.upToNetWei === null || netWei < b.upToNetWei);
  return k < 0 ? table.length - 1 : k;
}

/** Monotone shade (wei) before caps: share of net in its bucket, never below what any smaller bucket's top would bid. */
export function shadeWei(table, netWei) {
  const k = shadeBucketOf(table, netWei);
  let s = (netWei * table[k].bidShareBps) / BPS;
  for (let j = 0; j < k; j++) {
    const top = ((table[j].upToNetWei - 1n) * table[j].bidShareBps) / BPS;
    if (top > s) s = top;
  }
  return { bucket: k, shadeWei: s };
}

/**
 * Round 2 (Codex blocker 5): block heights are bigints >= 0 and the pin is not above the caller's head (the evaluation
 * cannot be pinned at a block the caller has not reached). true = refuse BLOCK_HEIGHT_INVALID. (trigger.maxBlock is then
 * > pin.number >= 0; every other numeric input is a typed bigint / safe integer with its own lower bound above.)
 */
export function blockHeightRefusal(pinNumber, headBlock) {
  return !isU(pinNumber) || !isU(headBlock) || pinNumber > headBlock;
}

const no = (reason, extra = {}) => ({ schema: OEV_BID_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "NO_BID", reason: OEV_BID_REASONS.has(reason) ? reason : "OPTIMIZER_ERROR", bidWei: 0n, ...extra });

/**
 * planOevBid({ evaluation, option, flags, headBlock }, config) -> { status: "BID", bidWei, expectedNetAfterBidWei, bound,
 * calldataKeccak, reportKeccak, pinHash, ... } or { status: "NO_BID", reason } (never throws). evaluation: the P2 record
 * (oevStatusRecord); option: one of evaluation.options (expectedNetBeforeBidWei is already net of gas); flags: confidence
 * flags (any flag means the net is uncertain); headBlock: the caller's current block (bigint).
 */
export function planOevBid(input = {}, config = DEFAULT_OEV_BID_CONFIG) {
  try {
    return planChecked(input ?? {}, config);
  } catch {
    return no("OPTIMIZER_ERROR");
  }
}
function planChecked({ evaluation, option, flags = [], headBlock }, config) {
  const { perTxCapWei, dailyCapWei, spentTodayWei, minNetWei, shadeTable } = isObj(config) ? config : {};
  if (![perTxCapWei, dailyCapWei, spentTodayWei].every(isU) || !(isBig(minNetWei) && minNetWei >= 1n)) return no("CONFIG_INVALID");
  if (validateShadeTable(shadeTable)) return no("CONFIG_INVALID");
  if (perTxCapWei === 0n || dailyCapWei === 0n) return no("BID_CAP_ZERO");
  if (!isObj(evaluation) || evaluation.status !== "OK" || !Array.isArray(flags) || flags.length) return no("NET_UNCERTAIN");
  const { report, pin, trigger } = evaluation;
  if (!isObj(report) || !isHash(report.calldataKeccak) || !isObj(pin) || !isHash(pin.hash) || !isObj(trigger)) return no("REPORT_UNCONFIRMED");
  // Heights FIRST (round 3): the pin's number, the window's last block and the caller's head must each be a bigint >= 0
  // and the pin not above the head. A height of the wrong type (a number, a string, missing) or sign is always
  // BLOCK_HEIGHT_INVALID; no other refusal is reachable before every height is known to be valid.
  if (blockHeightRefusal(pin.number, headBlock) || !isU(trigger.maxBlock)) return no("BLOCK_HEIGHT_INVALID");
  if (pin.number >= trigger.maxBlock) return no("REPORT_UNCONFIRMED");
  const src = { reportKeccak: report.calldataKeccak, pinHash: pin.hash, pinNumber: pin.number, windowMaxBlock: trigger.maxBlock };
  if (headBlock >= trigger.maxBlock) return no("REPORT_STALE", src);
  const net = option?.expectedNetBeforeBidWei;
  if (!isObj(option) || !isBig(net) || !isU(option.gasCostWei) || !isBig(option.gasUnits) || option.gasUnits <= 0n || !isHash(option.calldataKeccak)
    || !Number.isSafeInteger(option.calldataBytes) || option.calldataBytes < 4 || (option.kind !== "SINGLE" && option.kind !== "BATCH")) {
    return no("OPTION_INVALID", src);
  }
  if (!Array.isArray(evaluation.options) || !evaluation.options.includes(option)) return no("OPTION_NOT_IN_EVALUATION", src);
  const ref = { ...src, calldataKeccak: option.calldataKeccak, calldataBytes: option.calldataBytes, kind: option.kind, expectedNetBeforeBidWei: net, gasUnits: option.gasUnits, gasCostWei: option.gasCostWei };
  const dailyLeft = dailyCapWei - spentTodayWei;
  if (dailyLeft <= 0n) return no("DAILY_CAP_EXHAUSTED", ref);
  if (net <= minNetWei) return no("NET_BELOW_MIN", ref);
  const { bucket, shadeWei: s } = shadeWei(shadeTable, net);
  let [bid, bound] = [s, "SHADE"];
  for (const [lim, name] of [[perTxCapWei, "PER_TX_CAP"], [dailyLeft, "DAILY_CAP"], [net - minNetWei, "MIN_NET"]]) if (lim < bid) [bid, bound] = [lim, name];
  if (bid <= 0n) return no("BID_ZERO", { ...ref, bucket });
  return { schema: OEV_BID_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "BID", reason: null, ...ref, bucket, bidShareBps: shadeTable[bucket].bidShareBps, bound, bidWei: bid, expectedNetAfterBidWei: net - bid };
}
