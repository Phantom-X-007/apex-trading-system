/**
 * H2 bundler unload from the raw tape (Wave 62 B15, LB3).
 *
 * Exact JavaScript twin of `apex/meme_desk/wash_bundler_tape.track_bundler_unload` (Wave 61 A7, #520):
 * the bundle cluster is the original launch-bundle buyers plus every wallet they handed tokens to
 * (transitively, the V4 `$KIMCHI` pattern), cut per holder frame on that frame's receipt watermark. From
 * the remaining-share series it derives unload velocity, a causal exit projection (ceiling ETA at the last
 * observed unload rate) and the Detective File H2 engine inputs. Ratios are exact quotients rounded
 * half-even to 1e-12 (Python `Decimal.quantize`), printed with twelve decimals.
 * `tests/test_w62_b15_bundler_unload_parity.py` regenerates `test/fixtures/w62_bundler_unload_parity.json`.
 *
 * Hard line 1: trades against bundled supply, never bundles a launch. No network, keys or signing.
 */
import { DAY_MS, availableBy, ceilDiv, compare, exact, identity, receipt, requireCausal, stamp } from './meme_rpc_jito.mjs';

export const SCHEMA = 'apex.meme_jito_bot.bundler_unload.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const HOUR_MS = 3_600_000;
const RATIO_SCALE = 1_000_000_000_000n;

/** num / den rounded half-even to 1e-12 units; zero denominator -> 0 (Python `_ratio`). */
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

export function formatUnits(units) {
  const negative = units < 0n;
  const abs = negative ? -units : units;
  return (negative ? '-' : '') + String(abs / RATIO_SCALE) + '.' + String(abs % RATIO_SCALE).padStart(12, '0');
}

// Python `Stamp` dataclass order (slot, ms, index), then ref: keeps frame order identical across languages.
const pyOrder = (a, b) => {
  const x = stamp(a.at);
  const y = stamp(b.at);
  return x.slot - y.slot || x.ms - y.ms || x.index - y.index || compare(a.ref, b.ref);
};

function holderBalances(frame, supply) {
  const excluded = new Set((frame.excluded ?? []).map((id) => identity(id, 'excluded holder')));
  const balances = new Map();
  for (const [id, balance] of frame.balances) {
    const wallet = identity(id, 'holder');
    if (balances.has(wallet)) throw new Error('Duplicate holder wallet');
    const qty = exact(balance, 'holder balance');
    if (qty && !excluded.has(wallet)) balances.set(wallet, qty);
  }
  if ([...balances.values()].reduce((a, b) => a + b, 0n) > supply) throw new Error('Holder balances exceed supply');
  return { balances, excluded };
}

function clusterAt(bundle, transfers, cut, excluded) {
  const cluster = new Set(bundle);
  const moves = transfers.filter((move) => availableBy(receipt(move), cut)).sort(pyOrder);
  for (let changed = true; changed;) {
    changed = false;
    for (const move of moves) {
      if (cluster.has(move.sender) && !cluster.has(move.recipient) && !excluded.has(move.recipient)) {
        cluster.add(move.recipient);
        changed = true;
      }
    }
  }
  return cluster;
}

/**
 * Remaining bundle-cluster balance over every holder frame in `view` (receipt-causal). `strictAdvance` (default, as
 * Python) throws when the last two frames share a source ms; the runner passes false so snapshots inside one
 * block-second measure velocity against the last earlier-ms frame (or skip it when there is none) instead of halting
 * the feed. `projection` is null when the exit ETA would exceed Number.MAX_SAFE_INTEGER ms.
 */
export function trackBundlerUnload(view, { perpListed = false, shortOpen = false, strictAdvance = true } = {}) {
  const decision = requireCausal(view.decision, [view.launch, ...view.events]);
  const { launch } = view;
  const supply = exact(launch.supply, 'supply', 1n);
  if (typeof perpListed !== 'boolean' || typeof shortOpen !== 'boolean') throw new Error('perpListed and shortOpen must be booleans');
  const frames = view.events.filter((event) => event.kind === 'holders').sort(pyOrder);
  if (!frames.length) throw new Error('Missing bundler holder observation');
  const launchSlot = stamp(launch.at).slot;
  const buys = view.events.filter((event) => event.kind === 'buy' && !event.ownFill && event.bundle &&
    (stamp(event.at).slot === launchSlot || event.bundle === launch.bundle));
  const transfers = view.events.filter((event) => event.kind === 'transfer');
  for (const move of transfers) {
    identity(move.sender, 'sender');
    identity(move.recipient, 'recipient');
  }
  const buyersBy = (cut) => buys.filter((buy) => availableBy(receipt(buy), cut)).map((buy) => identity(buy.buyer, 'buyer'));
  const absolute = [];
  let cluster = new Set();
  for (const frame of frames) {
    const cut = receipt(frame);
    const { balances, excluded } = holderBalances(frame, supply);
    cluster = clusterAt(buyersBy(cut), transfers, cut, excluded);
    const held = [...cluster].map((wallet) => balances.get(wallet) ?? 0n);
    absolute.push([stamp(frame.at).ms, held.reduce((a, b) => a + b, 0n), held.reduce((a, b) => (b > a ? b : a), 0n)]);
  }
  const series = absolute.map(([ms, remaining]) => [ms, ratioUnits(remaining, supply)]);
  const last = frames.at(-1);
  const [lastMs, lastAbs, lastMax] = absolute.at(-1);
  let velocity = 0n;
  let projection = null;
  let engineH2Inputs = null;
  if (absolute.length >= 2 && lastMs - absolute.at(-2)[0] <= 0 && strictAdvance) {
    throw new Error('Holder frames must advance in source time');
  }
  // Lenient (runner) mode: same-ms snapshots compare against the last frame with an EARLIER source ms, so a burst of
  // frames inside one block-second still yields velocity instead of skipping it. Strict mode never gets here with one.
  const prev = absolute.slice(0, -1).findLast(([ms]) => ms < lastMs) ?? null;
  const elapsed = prev ? lastMs - prev[0] : 0;
  if (prev) {
    const [prevMs, prevAbs] = prev;
    const unloaded = prevAbs > lastAbs ? prevAbs - lastAbs : 0n;
    velocity = ratioUnits(unloaded * BigInt(HOUR_MS), supply * BigInt(elapsed));
    if (unloaded && lastAbs) {
      // A tiny unload against a large stack gives an ETA past Number.MAX_SAFE_INTEGER ms; a Number there is inexact
      // and `bundlerOverhang` would reject it on every frame (halting the feed and every exit). Such an exit is
      // effectively never: emit no projection (Python keeps the unbounded int; no fixture reaches this range).
      const exitMs = BigInt(lastMs) + ceilDiv(lastAbs * BigInt(elapsed), unloaded);
      if (exitMs <= BigInt(Number.MAX_SAFE_INTEGER)) {
        projection = {
          kind: 'bundler_projection', ref: 'tape-bundler-exit:' + last.ref, at: stamp(last.at),
          ...(last.seen ? { seen: stamp(last.seen) } : {}), estimatedExitMs: Number(exitMs),
        };
      }
    }
    if (elapsed <= DAY_MS) {
      engineH2Inputs = {
        totalSupply: supply, prevClusterBalance: prevAbs, clusterBalance: lastAbs, largestWalletBalance: lastMax,
        previousMs: prevMs, observedMs: lastMs, perpListed, shortOpen,
      };
    }
  }
  return {
    decision,
    bundleBuyers: [...new Set(buyersBy(receipt(last)))].sort(),
    cluster: [...cluster].sort(),
    series,
    remainingUnits: series.at(-1)[1],
    largestWalletUnits: ratioUnits(lastMax, lastAbs),
    unloadPerHourUnits: velocity,
    projection,
    engineH2Inputs,
  };
}

/** Fixture-comparable view of `trackBundlerUnload` (strings only; matches the Python fixture rows). */
export function bundlerUnloadWire(report) {
  const engine = report.engineH2Inputs;
  return {
    bundleBuyers: report.bundleBuyers,
    cluster: report.cluster,
    series: report.series.map(([ms, units]) => [ms, formatUnits(units)]),
    remainingShare: formatUnits(report.remainingUnits),
    largestWalletShare: formatUnits(report.largestWalletUnits),
    unloadSharePerHour: formatUnits(report.unloadPerHourUnits),
    estimatedExitMs: report.projection?.estimatedExitMs ?? null,
    engineH2Inputs: engine && Object.fromEntries(Object.entries(engine).map(([k, v]) => [k, typeof v === 'bigint' ? String(v) : v])),
  };
}
