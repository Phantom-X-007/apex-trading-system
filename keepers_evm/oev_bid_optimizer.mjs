/**
 * APEX OEV P3 (Lane B) — bid optimizer B for one evaluated option of oev_opportunity_eval.mjs (P2). PURE, exact BigInt,
 * deterministic, DISARMED (LIVE_BROADCAST_CAPABLE = false): no key, no I/O, no env var; config is passed in (runner wiring
 * is P5). First-price, sealed, common-value auctions (spec §3): bid b = shade(net) clamped by the owner's caps, so
 *   b = min( shade(net), perTxCapWei, dailyCapWei - spentTodayWei, net - minNetWei )
 *   shade(net) = max( share_k x net, max_{j<k} share_j x (upTo_j - 1) )   (k = net's size bucket; floor division)
 * The envelope makes the bid non-decreasing in net across bucket edges (a larger opportunity never bids less). Caps bind
 * before any model and default to 0, so an unconfigured auction always refuses BID_CAP_ZERO. Caps are owner-only: nothing
 * here (or in the reconciler / calibration) changes them. Every refusal is a named code; the function never throws.
 */
export const LIVE_BROADCAST_CAPABLE = false;
const BPS = 10_000n;
export const OEV_BID_SCHEMA = "apex.keepers_evm.oev_bid_optimizer.v1";
export const BID_SHARE_CEILING_BPS = 9_600n; // spec §3: hard ceiling 96% of net (createAdaptiveAuctionBidder)
export const MAX_SHADE_BUCKETS = 8;
export const DEFAULT_OEV_BID_CONFIG = Object.freeze({ perTxCapWei: 0n, dailyCapWei: 0n, spentTodayWei: 0n, minNetWei: 1n, shadeTable: Object.freeze([Object.freeze({ upToNetWei: null, bidShareBps: 0n })]) });
const isBig = (v) => typeof v === "bigint";
const isU = (v) => isBig(v) && v >= 0n;

/** Validates a shade table: 1..8 buckets, upToNetWei strictly ascending (exclusive upper edge), last bucket open (null). */
export function validateShadeTable(table) {
  if (!Array.isArray(table) || table.length < 1 || table.length > MAX_SHADE_BUCKETS) return "shade table needs 1..8 buckets";
  for (const [i, b] of table.entries()) {
    const last = i === table.length - 1;
    if (!b || !isU(b.bidShareBps) || b.bidShareBps > BID_SHARE_CEILING_BPS) return `bucket ${i}: bidShareBps must be a BigInt in [0, ${BID_SHARE_CEILING_BPS}]`;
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

const no = (reason, detail, extra = {}) => ({ schema: OEV_BID_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "NO_BID", reason, detail, bidWei: 0n, ...extra });

/**
 * planOevBid({ option, evalStatus, flags }, config) -> { status: "BID", bidWei, expectedNetAfterBidWei, bound, ... } or
 * { status: "NO_BID", reason }. option: one entry of the evaluator's `options` (expectedNetBeforeBidWei is already net of
 * gas). evalStatus: the evaluator's status (must be "OK"). flags: confidence flags; any flag means the net is uncertain.
 */
export function planOevBid({ option, evalStatus, flags = [] } = {}, config = DEFAULT_OEV_BID_CONFIG) {
  const { perTxCapWei, dailyCapWei, spentTodayWei, minNetWei, shadeTable } = config ?? {};
  if (![perTxCapWei, dailyCapWei, spentTodayWei].every(isU) || !(isBig(minNetWei) && minNetWei >= 1n)) return no("CONFIG_INVALID", "caps / spentToday must be BigInt >= 0 and minNetWei >= 1");
  const tableErr = validateShadeTable(shadeTable);
  if (tableErr) return no("CONFIG_INVALID", tableErr);
  if (perTxCapWei === 0n || dailyCapWei === 0n) return no("BID_CAP_ZERO", "per-tx or daily cap is 0 (owner-set; default 0)");
  if (evalStatus !== "OK" || !Array.isArray(flags) || flags.length) return no("NET_UNCERTAIN", `evaluator status ${String(evalStatus).slice(0, 40)}, flags [${Array.isArray(flags) ? flags.join(",").slice(0, 120) : "?"}]`);
  const net = option?.expectedNetBeforeBidWei;
  if (!isBig(net) || !isU(option.gasCostWei) || !isBig(option.gasUnits) || option.gasUnits <= 0n || !/^0x[0-9a-f]{64}$/.test(String(option.calldataHash)) || !["SINGLE", "BATCH"].includes(option.kind)) {
    return no("OPTION_INVALID", "not an evaluator option (kind, BigInt net / gas, calldataHash)");
  }
  const ref = { calldataHash: option.calldataHash, kind: option.kind, expectedNetBeforeBidWei: net, gasUnits: option.gasUnits, gasCostWei: option.gasCostWei };
  const dailyLeft = dailyCapWei - spentTodayWei;
  if (dailyLeft <= 0n) return no("DAILY_CAP_EXHAUSTED", `spent ${spentTodayWei} of daily cap ${dailyCapWei}`, ref);
  if (net <= minNetWei) return no("NET_BELOW_MIN", `net ${net} <= minNet ${minNetWei}`, ref);
  const { bucket, shadeWei: s } = shadeWei(shadeTable, net);
  let [bid, bound] = [s, "SHADE"];
  for (const [lim, name] of [[perTxCapWei, "PER_TX_CAP"], [dailyLeft, "DAILY_CAP"], [net - minNetWei, "MIN_NET"]]) if (lim < bid) [bid, bound] = [lim, name];
  if (bid <= 0n) return no("BID_ZERO", `bucket ${bucket} shades to 0`, { ...ref, bucket });
  return { schema: OEV_BID_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "BID", reason: null, ...ref, bucket, bidShareBps: shadeTable[bucket].bidShareBps, bound, bidWei: bid, expectedNetAfterBidWei: net - bid };
}
