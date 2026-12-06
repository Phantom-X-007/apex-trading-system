import {
  BPS, DAY_MS, LAMPORTS_PER_SOL, availableBy, canonicalHash, compare, counter, exact, identity,
  receipt, requireCausal, stamp, stampOrder,
} from './meme_rpc_jito.mjs';

import { trackBundlerUnload } from './bundler_unload.mjs';
import { evalMemeShieldBitmask } from './native_shield_kernel.mjs';

const TYPES = new Set(['history', 'funding', 'buy', 'sell', 'transfer', 'holders', 'liquidity', 'authority', 'social']);
const AUTHORITY_FAILURE_STATUSES = new Set(['error', 'rpc_error', 'timeout', 'unavailable', 'failed', 'stale']);

/** True when an authority observation reports that the authority read itself failed (fail closed, never "safe"). */
export function authorityCheckFailed(item) {
  if (!item || typeof item !== 'object') return true;
  if (item.checkFailed === true) return true;
  if (item.rpcError !== undefined && item.rpcError !== null && item.rpcError !== false) return true;
  return typeof item.status === 'string' && AUTHORITY_FAILURE_STATUSES.has(item.status.toLowerCase());
}
/**
 * A token move that moves nothing: a self-transfer (sender === recipient) or a zero-quantity transfer. Anyone can put
 * one on chain for any token for about $0.001, so it carries no evidence and every shield check ignores it (it is never
 * an anomaly). Raw values are compared as given: a malformed move is not a no-op and is still validated.
 */
export function isNoopTokenMove(move) {
  if (!move || typeof move !== 'object') return false;
  if (typeof move.sender === 'string' && move.sender === move.recipient) return true;
  try {
    return exact(move.quantity, 'token quantity', 0n) === 0n;
  } catch {
    return false;
  }
}

/** A shield observation that carries no evidence: a self-funding edge, a self-transfer or a zero-quantity transfer. */
export function isNoopShieldEvent(event) {
  if (!event || typeof event !== 'object') return false;
  if (event.kind === 'funding') return typeof event.sender === 'string' && event.sender === event.recipient;
  return event.kind === 'transfer' && isNoopTokenMove(event);
}

const sum = (values) => values.reduce((total, value) => total + value, 0n);
const quantity = (event) => exact(event.quantity, 'token quantity', 1n);
const byStamp = (a, b) => stampOrder(stamp(a.at), stamp(b.at)) || compare(a.ref, b.ref);
const latest = (events) => events.reduce((current, event) => !current || byStamp(current, event) < 0 ? event : current, null);

function add(map, key, item) {
  if (!map.has(key)) map.set(key, []);
  map.get(key).push(item);
}

function fundingGraphs(links) {
  const graph = new Map();
  const parents = new Map();
  for (const link of links) {
    if (isNoopShieldEvent({ ...link, kind: 'funding' })) continue;
    const a = identity(link.sender, 'funder');
    const b = identity(link.recipient, 'funding recipient');
    if (a === b) throw new Error('Invalid self funding edge');
    add(graph, a, [b, link.ref]);
    add(graph, b, [a, link.ref]);
    add(parents, b, [a, link.ref]);
  }
  return { graph, parents };
}

function neighborhood(graph, seeds) {
  const wallets = new Set(seeds);
  const refs = new Set();
  let frontier = [...wallets];
  for (let hop = 0; hop < 3 && frontier.length; hop++) {
    const next = [];
    for (const wallet of frontier) {
      for (const [peer, ref] of graph.get(wallet) ?? []) {
        refs.add(ref);
        if (!wallets.has(peer)) {
          next.push(peer);
          wallets.add(peer);
        }
      }
    }
    frontier = next;
  }
  return { wallets, refs };
}

export function rankHolders(frame, supply) {
  const accounts = new Map();
  const excluded = new Set((frame.excluded ?? []).map((id) => identity(id)));
  for (const [id, balance] of frame.balances) {
    const wallet = identity(id, 'holder');
    if (accounts.has(wallet)) throw new Error('Duplicate holder wallet');
    accounts.set(wallet, exact(balance, 'holder balance'));
  }
  if (sum([...accounts.values()]) > supply) throw new Error('Holder balances exceed supply');
  return [...accounts].filter(([wallet, qty]) => qty && !excluded.has(wallet))
    .sort(([a, x], [b, y]) => compare(y, x) || compare(a, b));
}

export function launchBundleBuys(launch, buys) {
  return buys.filter((buy) => !buy.ownFill && buy.bundle &&
    (Number(buy.at.slot) === Number(launch.at.slot) || buy.bundle === launch.bundle));
}

function bucketEvents(view) {
  const { launch, events } = view;
  const decision = requireCausal(view.decision, [launch, ...events, ...(view.seedEvidence ? [view.seedEvidence] : [])]);
  const launchAt = stamp(launch.at);
  const deployer = identity(launch.deployer, 'deployer');
  const supply = exact(launch.supply, 'supply', 1n);
  const refs = new Set([launch.ref]);
  const buckets = new Map();
  for (const event of events) {
    if (isNoopShieldEvent(event)) continue;
    if (!TYPES.has(event.kind)) throw new Error('Unknown shield observation');
    if (refs.has(event.ref)) throw new Error('Duplicate shield observation');
    refs.add(event.ref);
    if (!['history', 'funding', 'social'].includes(event.kind) && !availableBy(launchAt, stamp(event.at))) {
      throw new Error('Market observation predates launch');
    }
    if (['buy', 'sell', 'transfer'].includes(event.kind) && quantity(event) > supply) {
      throw new Error('Token observation exceeds supply');
    }
    if (event.kind === 'buy') {
      identity(event.buyer, 'buyer');
      if (event.bundle) identity(event.bundle, 'bundle');
      for (const value of [event.ownFill, event.sniper]) {
        if (value !== undefined && typeof value !== 'boolean') throw new Error('Invalid buy observation');
      }
    }
    if (event.kind === 'sell') identity(event.seller, 'seller');
    if (event.kind === 'transfer') {
      identity(event.sender, 'sender');
      identity(event.recipient, 'recipient');
    }
    add(buckets, event.kind, event);
  }
  return { decision, launchAt, deployer, supply, get: (kind) => buckets.get(kind) ?? [] };
}

// `mode`: false = fast report, true = continuous report, 'both' = { fast, continuous } from ONE pass over the frame (the
// continuous checks only add flags and metrics on top of the fast ones, and the snapshot hash is the same for both).
function evaluate(view, mode) {
  const { launch, events, complete } = view;
  const { decision, launchAt, deployer, supply, get } = bucketEvents(view);
  const { graph, parents } = fundingGraphs(get('funding'));
  const neighbors = neighborhood(graph, [deployer]);
  const ancestors = neighborhood(parents, [deployer]);
  const seeds = [...new Set((view.factorySeeds ?? []).map((id) => identity(id, 'factory seed')))].sort();
  const seedNetwork = neighborhood(graph, seeds);
  const counts = new Map();
  const evidence = {};
  const metrics = {};
  const flag = (name, refs) => { evidence[name] = [...new Set(refs)].sort(); };
  const share = (metric, name, units, limit, refs) => {
    metrics[metric] = units * BPS / supply;
    if (units * BPS > supply * limit) flag(name, refs);
  };
  for (const item of get('history')) {
    const at = stamp(item.at);
    const id = identity(item.deployer, 'historical deployer');
    if (at.ms >= decision.ms - 30 * DAY_MS && availableBy(at, launchAt) &&
        stampOrder(at, launchAt) < 0 && ancestors.wallets.has(id)) add(counts, id, item.ref);
  }
  metrics.deployerHistory = [...counts.values()].reduce((high, items) => Math.max(high, items.length), 0);
  if (metrics.deployerHistory >= 20) {
    flag('deployer_history', [...ancestors.refs, ...[...counts.values()].filter((items) => items.length >= 20).flat()]);
  }
  const matches = seeds.filter((wallet) => neighbors.wallets.has(wallet));
  if (matches.length) flag('network_membership', [...matches, ...neighbors.refs, ...(view.seedEvidence ? [view.seedEvidence.ref] : [])]);

  const buys = get('buy');
  const bundle = launchBundleBuys(launch, buys);
  const peerBuys = buys.filter((buy) => !buy.ownFill && buy.buyer !== deployer && Number(buy.at.slot) === launchAt.slot);
  share('bundleBps', 'same_block_bundle', sum(bundle.map(quantity)), 1000n, bundle.map((item) => item.ref));
  if (peerBuys.length) flag('same_block_bundle', [...bundle, ...peerBuys].map((item) => item.ref));
  const bundlerWallets = new Set(bundle.map((buy) => buy.buyer));
  const snipers = new Map();
  const sniperRefs = [];
  for (const trade of [...buys, ...get('sell')].sort(byStamp)) {
    if (trade.kind === 'buy' && !trade.ownFill && trade.sniper && Number(trade.at.slot) <= launchAt.slot + 2) {
      snipers.set(trade.buyer, (snipers.get(trade.buyer) ?? 0n) + quantity(trade));
      sniperRefs.push(trade.ref);
    } else if (trade.kind === 'sell' && snipers.has(trade.seller)) {
      const balance = snipers.get(trade.seller) - quantity(trade);
      snipers.set(trade.seller, balance > 0n ? balance : 0n);
    }
  }
  share('sniperBps', 'sniper_share', sum([...snipers.values()]), 1000n, sniperRefs);
  const selfBuys = buys.filter((buy) => !buy.ownFill && neighbors.wallets.has(buy.buyer) && Number(buy.at.ms) - launchAt.ms <= 1000);
  share('devBuyBps', 'deployer_self_buy', sum(selfBuys.map(quantity)), 800n, selfBuys.map((buy) => buy.ref));

  const liquidity = latest(get('liquidity'));
  if (liquidity) {
    const fdv = exact(liquidity.fdvLamports, 'FDV');
    const real = exact(liquidity.realLamports, 'real liquidity');
    metrics.fdvToRealBps = real ? fdv * BPS / real : null;
    if (!real || fdv > real * 15n) flag('fdv_to_real_liq', [liquidity.ref]);
  }
  // Zero-trust: an authority read that failed (RPC error, timeout, unavailable) is never evidence of safety. It is
  // flagged as a risk (blocks entries, forces exits) and never counts as the observation that makes a frame ready.
  const authorities = get('authority');
  const failedAuthority = authorities.filter(authorityCheckFailed);
  for (const item of authorities) {
    if (authorityCheckFailed(item)) continue;
    if ([item.mintLive, item.freezeLive, item.lpLocked].some((value) => typeof value !== 'boolean')) {
      throw new Error('Invalid authority observation');
    }
  }
  if (failedAuthority.length) flag('authority_check_failed', failedAuthority.map((item) => item.ref));
  const authority = latest(authorities.filter((item) => !authorityCheckFailed(item)));
  if (authority && (authority.mintLive || authority.freezeLive || !authority.lpLocked)) flag('authorities', [authority.ref]);
  const social = get('social').filter((item) => {
    const diff = Number(item.at.ms) - launchAt.ms;
    return (item.signal === 'matching_viral' && diff >= -60_000 && diff <= 0) ||
      (item.signal === 'influencer' && diff >= 0 && diff <= 10_000);
  });
  if (social.length) flag('social_timing', social.map((item) => item.ref));

  let snapshotSha256;
  const report = () => {
    const flags = Object.keys(evidence).sort();
    const risks = flags.filter((name) => name !== 'social_timing');
    const ready = complete === true && Boolean(authority);
    const factory = risks.includes('deployer_history') || risks.includes('network_membership');
    snapshotSha256 ??= canonicalHash({ launch, decision, events: [...events].sort(byStamp), seeds, complete, seedEvidence: view.seedEvidence });
    return {
      flags, risks, evidence: { ...evidence }, metrics: { ...metrics }, ready, allowed: ready && !risks.length,
      exitRequired: Boolean(risks.length), score: 12 - risks.length, bundlerWallets, knownFactoryWallets: seedNetwork.wallets, authority,
      factoryWallets: new Set([...seedNetwork.wallets, ...(factory ? neighbors.wallets : []), ...bundlerWallets]),
      snapshotSha256,
    };
  };
  const fast = mode === true ? null : report();
  if (mode === false) return fast;
  {
    const handoffs = new Map();
    for (const move of get('transfer')) {
      if (move.sender === deployer && move.recipient !== deployer && Number(move.at.ms) - launchAt.ms <= 120_000) {
        add(handoffs, move.recipient, move);
      }
    }
    const large = [...handoffs.values()].filter((moves) => sum(moves.map(quantity)) * BPS > supply * 2500n).flat();
    if (large.length) flag('supply_handoff', large.map((move) => move.ref));
    const holderFrame = latest(get('holders'));
    if (holderFrame) {
      const ranked = rankHolders(holderFrame, supply);
      share('top10Bps', 'concentration', sum(ranked.slice(0, 10).map(([, qty]) => qty)), 3000n, [holderFrame.ref]);
      const balances = new Map(ranked);
      let largest = 0n;
      let largestRefs = [];
      for (const wallet of balances.keys()) {
        if (!graph.has(wallet)) continue;
        const cluster = neighborhood(graph, [wallet]);
        const members = [...cluster.wallets].filter((member) => balances.has(member));
        if (members.length < 2) continue;
        const size = sum(members.map((member) => balances.get(member)));
        if (size > largest) {
          largest = size;
          largestRefs = [...cluster.refs];
        }
      }
      share('clusterBps', 'cluster_share', largest, 3000n, [holderFrame.ref, ...largestRefs]);
      metrics.hasHolderCluster = largest > 0n;
      metrics.top10Under30 = sum(ranked.slice(0, 10).map(([, qty]) => qty)) * BPS < supply * 3000n;
    }
    const dumps = get('sell').filter((sell) => sell.seller === deployer && Number(sell.at.ms) - launchAt.ms <= 60_000);
    if (dumps.length) flag('dump_clock', dumps.map((sell) => sell.ref));
  }
  return mode === true ? report() : { fast, continuous: report() };
}

export const fastShield = (view) => evaluate(view, false);
export const exitTriggers = (view) => evaluate(view, true);
/** Both reports from one pass (the runner's hot path): exactly `{ fast: fastShield(view), continuous: exitTriggers(view) }`. */
export const shieldReports = (view) => evaluate(view, 'both');

export function washVolumeRadar(decision, previous, current, { funding = [], status, perpListed = false } = {}) {
  requireCausal(decision, [previous, current, ...funding, ...(status ? [status] : [])]);
  if (Number(previous.at.ms) !== Number(current.startMs)) throw new Error('Wash windows must be adjacent');
  for (const window of [previous, current]) {
    const now = stamp(window.at);
    const start = counter(window.startMs, 'wash window start');
    const tape = [...window.trades, ...window.transfers];
    requireCausal(receipt(window), tape);
    counter(window.holderCount, 'holder count');
    if (start >= now.ms || new Set(tape.map((item) => item.ref)).size !== tape.length ||
        tape.some((item) => Number(item.at.ms) <= start || !availableBy(stamp(item.at), now))) {
      throw new Error('Invalid or duplicate wash window observation');
    }
  }
  const notional = (trade) => exact(trade.notionalLamports, 'wash notional', 1n);
  const volume = sum(current.trades.map(notional));
  const priorVolume = sum(previous.trades.map(notional));
  const buyers = new Set();
  const traders = new Set();
  const rounds = new Map();
  for (const trade of current.trades) {
    buyers.add(identity(trade.buyer, 'buyer'));
    traders.add(trade.buyer);
    traders.add(identity(trade.seller, 'seller'));
    const size = notional(trade);
    if (size % LAMPORTS_PER_SOL === 0n) rounds.set(size, (rounds.get(size) ?? 0) + 1);
  }
  // Token flow edges: transfers (sender -> recipient) and trades (seller -> buyer). A wallet pair trading back
  // and forth is the textbook wash print the transfer-only check missed (W61 LB1); a self-trade is flagged apart.
  const transfers = new Map();
  for (const move of current.transfers) {
    quantity(move);
    const sender = identity(move.sender);
    const recipient = identity(move.recipient);
    if (sender !== recipient) add(transfers, sender, recipient);
  }
  for (const trade of current.trades) {
    if (trade.seller !== trade.buyer) add(transfers, trade.seller, trade.buyer);
  }
  const selfTrades = current.trades.some((trade) => trade.buyer === trade.seller);
  const circular = [...transfers].some(([a, peers]) => peers.some((b) => transfers.get(b)?.includes(a)));
  const funders = new Map();
  for (const link of funding) {
    if (buyers.has(link.recipient)) add(funders, identity(link.sender), link.recipient);
  }
  const shared = [...funders.values()].map((items) => new Set(items).size).some((n) => n >= 2 && n * 2 >= buyers.size);
  const perTrader = traders.size ? volume / BigInt(traders.size) : 0n;
  const flags = [];
  if (perTrader >= 10n * LAMPORTS_PER_SOL) flags.push('volume_per_trader');
  if (circular) flags.push('circular_flows');
  if (selfTrades) flags.push('self_trades');
  if (shared) flags.push('shared_funder');
  if (volume > priorVolume && Number(current.holderCount) <= Number(previous.holderCount)) flags.push('flat_holders_rising_volume');
  if ([...rounds.values()].some((count) => count >= 3)) flags.push('round_size_repeat');
  const enforcement = status?.bustedMarketMaker === true;
  const blacklist = flags.length >= 3 || enforcement;
  if (enforcement) flags.push('busted_market_maker');
  return { flags, blacklist, volumePerTraderLamports: perTrader, shortSignal: blacklist && perpListed === true && (enforcement || status?.ceased === true) };
}

export function bundlerOverhang(view, projection, { perpListed = false } = {}) {
  const { decision, supply, get } = bucketEvents(view);
  const frame = latest(get('holders'));
  if (!frame) throw new Error('Missing bundler holder observation');
  // W62 LB3: count the bundle *cluster* (buyers plus wallets they handed tokens to, receipt-causal per frame), so a
  // stack parked in a fresh wallet no longer drops out; with no supplied projection, use the tape's own exit ETA.
  const tape = trackBundlerUnload(view, { perpListed: perpListed === true, strictAdvance: false });
  const wallets = tape.cluster;
  const balances = new Map(rankHolders(frame, supply));
  const remaining = sum(wallets.map((wallet) => balances.get(wallet) ?? 0n));
  const overhang = remaining * BPS > supply * 1000n;
  projection = projection ?? tape.projection;
  let until = null;
  if (projection) {
    requireCausal(decision, [projection]);
    const eta = counter(projection.estimatedExitMs, 'bundler exit timestamp');
    if (eta < Number(projection.at.ms)) throw new Error('Exit estimate predates projection');
    until = eta - decision.ms;
  }
  return {
    wallets, remainingBps: remaining * BPS / supply,
    shortSignal: perpListed === true && overhang && until !== null && until > 0 && until <= 60_000,
    coverSignal: !overhang || until !== null && until <= 0,
  };
}

const maxBig = (...values) => values.reduce((a, b) => (a > b ? a : b));

/**
 * Inputs for the instant bitmask (rust `eval_meme_shield_bitmask`) from a fast-shield report and an upstream screener
 * snapshot (`top10Bps`, `devHoldBps`, `bundlerBps`, `liquidityUsdCents`, `taxBps`, `honeypot`, `wash`). Authority bits come
 * only from a successful authority read; a missing read or a missing snapshot field stays undefined, which the bitmask
 * refuses (FAIL_INVALID_INPUT) -- nothing defaults to safe.
 */
export function memeShieldBitmaskInputs(report, snapshot = {}) {
  const authority = report?.authority ?? null;
  const snap = snapshot && typeof snapshot === 'object' ? snapshot : {};
  const share = (value, floor) => {
    if (typeof value !== 'bigint' && !Number.isSafeInteger(value)) return undefined;
    const v = BigInt(value);
    return typeof floor === 'bigint' ? maxBig(v, floor) : v;
  };
  return {
    mintAuthRevoked: authority ? authority.mintLive === false : undefined,
    freezeAuthRevoked: authority ? authority.freezeLive === false : undefined,
    lpBurnedOrLocked: authority ? authority.lpLocked === true : undefined,
    top10Bps: share(snap.top10Bps, typeof report?.metrics?.top10Bps === 'bigint' ? report.metrics.top10Bps : null),
    devHoldBps: share(snap.devHoldBps, typeof report?.metrics?.devBuyBps === 'bigint' ? report.metrics.devBuyBps : null),
    bundlerBps: share(snap.bundlerBps, typeof report?.metrics?.bundleBps === 'bigint' ? report.metrics.bundleBps : null),
    liquidityUsdCents: share(snap.liquidityUsdCents, null),
    taxBps: share(snap.taxBps, null),
    honeypot: snap.honeypot,
    wash: snap.wash,
  };
}

/**
 * Fast shield + instant bitmask in one synchronous call (native bitmask when the N-API addon is loaded, exact JS twin
 * otherwise). `allowed` requires BOTH the evidence shield and the bitmask. Only an ABSENT snapshot (undefined) skips the
 * bitmask, unless `requireBitmask` is true; a present but empty one (null, false, 0, "") is a screener with no answer and
 * fails closed as FAIL_INVALID_INPUT, the rule the runner's tick() applies.
 */
export function fastShieldGate(view, { shieldSnapshot = view?.shieldSnapshot, requireBitmask = false } = {}) {
  const t0 = process.hrtime.bigint();
  const report = fastShield(view);
  let bitmask = null;
  if (shieldSnapshot !== undefined || requireBitmask === true) {
    bitmask = evalMemeShieldBitmask(memeShieldBitmaskInputs(report, shieldSnapshot ?? {}));
  }
  const allowed = report.allowed && (bitmask === null || bitmask.passed);
  return {
    ...report,
    allowed,
    exitRequired: report.exitRequired || (bitmask !== null && !bitmask.passed),
    bitmask,
    gateElapsedUs: Number(process.hrtime.bigint() - t0) / 1000,
  };
}
