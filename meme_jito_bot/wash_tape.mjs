/**
 * H1 wash-volume features and the tape-derived "fake volume stopped" status (Wave 62 B15, LB1 + LB2).
 *
 * Exact JavaScript twin of `apex/meme_desk/wash_bundler_tape.extract_wash_features` and
 * `detect_wash_cessation` (Wave 61 A7, #520). Same thresholds, same flag order, same ratios: every ratio
 * is the exact quotient rounded half-even to 1e-12 (Python `Decimal.quantize`), held here as BigInt units
 * of 1e-12 and printed with twelve decimals. `tests/test_w62_b15_wash_tape_parity.py` regenerates
 * `test/fixtures/w62_wash_tape_parity.json` from the Python module and the JS unit test replays it.
 *
 * Hard line 1: these features detect and trade *against* wash volume; nothing here creates volume.
 * No network, no keys, no signing: `LIVE_BROADCAST_CAPABLE = false`.
 */
import {
  LAMPORTS_PER_SOL, availableBy, canonicalHash, counter, exact, identity, receipt, requireCausal, stamp,
} from './meme_rpc_jito.mjs';

export const SCHEMA = 'apex.meme_jito_bot.wash_tape.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const RATIO_SCALE = 1_000_000_000_000n; // 1e-12 units, as Python `_RATIO_Q`
export const CIRCULAR_FLAG_UNITS = 200_000_000_000n; // 0.20
export const SHARED_FUNDER_FLAG_UNITS = 500_000_000_000n; // 0.50
export const ROUND_REPEAT_FLAG_UNITS = 500_000_000_000n; // 0.50
export const VOLUME_PER_TRADER_FLAG_UNITS = 10n * RATIO_SCALE; // 10 SOL
export const ROUND_REPEAT_MIN_COUNT = 3;
const BPS = 10_000n;
const LAMPORT_UNITS = RATIO_SCALE / LAMPORTS_PER_SOL; // 1 lamport = 1000 units of 1e-12 SOL

/** num / den rounded half-even to 1e-12 (BigInt units). Zero denominator -> 0, as Python `_ratio`. */
export function ratioUnits(num, den) {
  if (den === 0n) return 0n;
  const [n, d] = den < 0n ? [-num, -den] : [num, den];
  let q = (n * RATIO_SCALE) / d;
  let r = (n * RATIO_SCALE) % d;
  if (r < 0n) {
    q -= 1n;
    r += d;
  }
  if (2n * r > d || (2n * r === d && (q & 1n) === 1n)) q += 1n;
  return q;
}

/** Twelve-decimal string of 1e-12 units (Python `format(x.quantize(Decimal("1e-12")), "f")`). */
export function formatUnits(units) {
  const negative = units < 0n;
  const abs = negative ? -units : units;
  return (negative ? '-' : '') + String(abs / RATIO_SCALE) + '.' + String(abs % RATIO_SCALE).padStart(12, '0');
}

function validateWindow(window) {
  const at = stamp(window?.at);
  identity(window.ref, 'wash window reference');
  const start = counter(window.startMs, 'wash window start');
  counter(window.holderCount, 'holder count');
  if (start >= at.ms) throw new Error('Invalid wash window');
  const asOf = receipt(window);
  const trades = window.trades ?? [];
  const transfers = window.transfers ?? [];
  const tape = [...trades, ...transfers];
  if (new Set(tape.map((event) => identity(event?.ref, 'wash event reference'))).size !== tape.length) {
    throw new Error('Duplicate wash event reference');
  }
  for (const event of tape) {
    const ms = stamp(event.at).ms;
    if (!(start < ms && ms <= at.ms) || !availableBy(receipt(event), asOf)) {
      throw new Error('Out-of-window or future wash event');
    }
  }
  for (const trade of trades) {
    identity(trade.buyer, 'buyer');
    identity(trade.seller, 'seller');
    exact(trade.notionalLamports, 'wash notional', 1n);
  }
  for (const move of transfers) {
    identity(move.sender, 'sender');
    identity(move.recipient, 'recipient');
    exact(move.quantity, 'transfer quantity', 1n);
  }
  return { trades, transfers };
}

/** Exact H1 ratios from two adjacent raw windows plus point-in-time funding links (receipt-causal). */
export function washTapeFeatures(decision, previous, current, funding = []) {
  validateWindow(previous);
  const { trades, transfers } = validateWindow(current);
  if (Number(previous.at.ms) !== Number(current.startMs)) throw new Error('Wash windows must be adjacent');
  const asOf = requireCausal(decision, [previous, current, ...funding]);
  const notional = (trade) => BigInt(trade.notionalLamports);
  const volume = trades.reduce((total, trade) => total + notional(trade), 0n);
  const prior = (previous.trades ?? []).reduce((total, trade) => total + notional(trade), 0n);
  const traders = new Set(trades.flatMap((trade) => [trade.buyer, trade.seller]));
  const buyers = new Set(trades.map((trade) => trade.buyer));
  // Token flows seller -> buyer (trades) and sender -> recipient (transfers). A trade is circular when it is a
  // self-trade or its wallet pair also moved tokens the other way inside the same window.
  const edge = (from, to) => from + '\u0000' + to;
  const edges = new Set([
    ...trades.map((trade) => edge(trade.seller, trade.buyer)),
    ...transfers.map((move) => edge(move.sender, move.recipient)),
  ]);
  let selfNotional = 0n;
  let circularNotional = 0n;
  const sizes = new Map();
  for (const trade of trades) {
    const size = notional(trade);
    if (trade.buyer === trade.seller) selfNotional += size;
    if (trade.buyer === trade.seller || edges.has(edge(trade.buyer, trade.seller))) circularNotional += size;
    sizes.set(size, (sizes.get(size) ?? 0) + 1);
  }
  const funded = new Map();
  for (const link of funding) {
    const sender = identity(link.sender, 'funder');
    const recipient = identity(link.recipient, 'funding recipient');
    if (!buyers.has(recipient) || sender === recipient) continue;
    if (!funded.has(sender)) funded.set(sender, new Set());
    funded.get(sender).add(recipient);
  }
  const shared = new Set([...funded.values()].filter((peers) => peers.size >= 2).flatMap((peers) => [...peers]));
  const repeated = [...sizes.values()].filter((count) => count >= ROUND_REPEAT_MIN_COUNT).reduce((a, b) => a + b, 0);
  const prevHolders = Number(previous.holderCount);
  const curHolders = Number(current.holderCount);
  const features = {
    decision: asOf,
    volumeLamports: volume,
    priorVolumeLamports: prior,
    tradeCount: trades.length,
    uniqueTraders: traders.size,
    volumePerTraderUnits: traders.size ? ratioUnits(volume, BigInt(traders.size) * LAMPORTS_PER_SOL) : 0n,
    selfTradeUnits: ratioUnits(selfNotional, volume),
    circularFlowUnits: ratioUnits(circularNotional, volume),
    sharedFunderUnits: ratioUnits(BigInt(shared.size), BigInt(buyers.size)),
    roundRepeatUnits: ratioUnits(BigInt(repeated), BigInt(trades.length)),
    volumeMultipleUnits: prior ? ratioUnits(volume, prior) : RATIO_SCALE, // no prior volume: neutral
    holderGrowthUnits: prevHolders ? ratioUnits(BigInt(curHolders - prevHolders), BigInt(prevHolders))
      : curHolders ? RATIO_SCALE : 0n,
  };
  const observed = [
    ['volume_per_trader', features.volumePerTraderUnits >= VOLUME_PER_TRADER_FLAG_UNITS],
    ['circular_flows', features.circularFlowUnits >= CIRCULAR_FLAG_UNITS],
    ['self_trades', features.selfTradeUnits > 0n],
    ['shared_funder', features.sharedFunderUnits >= SHARED_FUNDER_FLAG_UNITS],
    ['flat_holders_rising_volume', volume > prior && curHolders <= prevHolders],
    ['round_size_repeat', features.roundRepeatUnits >= ROUND_REPEAT_FLAG_UNITS],
  ];
  features.flags = observed.filter(([, hit]) => hit).map(([name]) => name);
  features.snapshotSha256 = canonicalHash({ schema: SCHEMA, decision: asOf, previous, current, funding });
  return features;
}

/** Fixture-comparable view of `washTapeFeatures` (strings only; matches the Python fixture rows). */
export function washFeaturesWire(features) {
  return {
    volumeLamports: String(features.volumeLamports),
    priorVolumeLamports: String(features.priorVolumeLamports),
    tradeCount: features.tradeCount,
    uniqueTraders: features.uniqueTraders,
    volumePerTraderSol: formatUnits(features.volumePerTraderUnits),
    selfTradeRatio: formatUnits(features.selfTradeUnits),
    circularFlowRatio: formatUnits(features.circularFlowUnits),
    sharedFunderRatio: formatUnits(features.sharedFunderUnits),
    roundRepeatRatio: formatUnits(features.roundRepeatUnits),
    volumeMultiple: formatUnits(features.volumeMultipleUnits),
    holderGrowthRatio: formatUnits(features.holderGrowthUnits),
    flags: features.flags,
  };
}

/**
 * Fake volume stopped: >= `minFlagged` earlier windows were blacklist-grade (>= `minFlags` flags) and the
 * current window's volume fell to <= `collapseBps` of their mean while its own circular share fell below the
 * flag line. History items need `decision`, `volumeLamports` and `flags` (a stored summary is enough).
 */
export function detectWashCessation(history, current, { minFlagged = 2, minFlags = 3, collapseBps = 2500n } = {}) {
  const collapse = exact(collapseBps, 'collapse bps', 1n);
  const now = stamp(current.decision);
  for (const item of history) {
    const at = stamp(item.decision);
    if (at.ms >= now.ms || !availableBy(at, now)) throw new Error('Cessation history must precede the current decision');
  }
  const flagged = history.filter((item) => item.flags.length >= minFlags);
  const total = flagged.reduce((sum, item) => sum + exact(item.volumeLamports, 'wash volume'), 0n);
  const meanUnits = ratioUnits(total, BigInt(flagged.length) * LAMPORTS_PER_SOL);
  const volume = exact(current.volumeLamports, 'wash volume');
  const ceased = flagged.length >= minFlagged && volume * LAMPORT_UNITS * BPS <= meanUnits * collapse &&
    current.circularFlowUnits < CIRCULAR_FLAG_UNITS;
  const ref = 'tape-cessation:' + current.snapshotSha256.slice(0, 20);
  return {
    status: { kind: 'wash_status', ref, at: now, ceased, bustedMarketMaker: false },
    flaggedWindows: flagged.length,
    flaggedMeanVolumeUnits: meanUnits,
    currentVolumeLamports: volume,
  };
}

/** Compact, JSON-safe history row for the runner book (strings for BigInt). */
export const washHistoryRow = (features) => ({
  decision: features.decision, volumeLamports: String(features.volumeLamports), flags: [...features.flags],
});
