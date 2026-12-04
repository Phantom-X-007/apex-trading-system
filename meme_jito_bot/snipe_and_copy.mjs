import {
  BPS, DAY_MS, availableBy, calibrateTip, compare, counter, exact, identity, normalizeLaunchpad,
  receipt, requireCausal, stamp, stampOrder,
} from './meme_rpc_jito.mjs';
import { exitTriggers, fastShield, rankHolders } from './fast_shield.mjs';

const FACTORY_FLAGS = new Set(['deployer_history', 'network_membership', 'same_block_bundle']);
const CEXES = new Set(['binance', 'upbit', 'coinbase', 'bybit', 'okx']);

function medianTwice(values) {
  const sorted = values.map((sample) => exact(sample, 'latency sample', 1n)).sort(compare);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length ? sorted[mid] + sorted[Math.floor((sorted.length - 1) / 2)] : null;
}

export function rankWallets(decision, trades, { followDelayMs, excluded = new Set(), limit = 25 }) {
  const now = requireCausal(decision, trades);
  const delay = counter(followDelayMs, 'follow delay');
  if (!Number.isInteger(limit) || limit < 20 || limit > 50) throw new Error('Invalid wallet ranking limit');
  const samples = new Map();
  const refs = new Set();
  for (const row of trades) {
    const wallet = identity(row.wallet, 'follow wallet');
    const pnl = exact(row.netPnlLamports, 'net follow P&L', null);
    const hold = exact(row.holdMs, 'hold duration');
    const sampleDelay = counter(row.delayMs, 'sample follow delay');
    if (refs.has(row.ref)) throw new Error('Duplicate follow sample');
    refs.add(row.ref);
    const age = now.ms - Number(row.at.ms);
    if (delay !== sampleDelay || age >= 90 * DAY_MS || excluded.has(wallet)) continue;
    const tally = samples.get(wallet) ?? { wallet, net30d: 0n, net90d: 0n, wins: 0n, holdMs: 0n, count: 0n };
    if (age < 30 * DAY_MS) tally.net30d += pnl;
    tally.net90d += pnl;
    tally.holdMs += hold;
    tally.count++;
    if (pnl > 0n) tally.wins++;
    samples.set(wallet, tally);
  }
  return [...samples.values()].filter((row) => row.net30d > 0n && row.net90d > 0n).sort((a, b) =>
    compare(b.net30d, a.net30d) || compare(b.net90d, a.net90d) ||
    compare(b.wins * a.count, a.wins * b.count) || compare(a.holdMs * b.count, b.holdMs * a.count) ||
    compare(a.wallet, b.wallet)).slice(0, limit).map((row) => ({
    wallet: row.wallet, net30d: row.net30d, net90d: row.net90d,
    winRateBps: row.wins * BPS / row.count, averageHoldMs: row.holdMs / row.count,
  }));
}

function factoryPlan(view, market, report, signal) {
  const latency = view.factoryLatency;
  const exitTwice = latency ? medianTwice(latency.exitsMs) : null;
  const dumpTwice = latency ? medianTwice(latency.dumpsMs) : null;
  const speedQualified = exitTwice !== null && dumpTwice !== null && exitTwice < dumpTwice;
  const detected = (report.flags.includes('deployer_history') || report.flags.includes('network_membership')) &&
    report.flags.includes('same_block_bundle') && view.events.some((item) =>
      item.kind === 'buy' && item.bundle && !item.ownFill && Number(item.at.slot) === Number(view.launch.at.slot));
  const isPump = market.chain === 'solana' && market.venue === 'pump.fun';
  const blacklist = detected && !speedQualified ? report.factoryWallets : new Set();
  const canEnter = detected && speedQualified && isPump && report.ready &&
    report.risks.every((name) => FACTORY_FLAGS.has(name)) && Number(view.decision.slot) === Number(view.launch.at.slot);
  return {
    speedQualified, medianExitMsTwice: exitTwice, medianFactoryDumpMsTwice: dumpTwice, blacklist,
    signal: canEnter ? signal('M2', view.launch.ref, {
      lastEntrySlot: Number(view.launch.at.slot), shieldExemptions: report.risks,
    }) : null,
  };
}

function copySignal(view, report, blacklist, signal) {
  if (!view.followTrades?.length || !report.allowed || blacklist.has(view.launch.deployer)) return null;
  const decision = stamp(view.decision);
  const delay = counter(view.followDelayMs, 'measured follow delay');
  const excluded = new Set([
    ...blacklist, ...report.factoryWallets, ...(view.bundlerWallets ?? []).map((wallet) => identity(wallet)),
  ]);
  if (view.walletRankingAt) {
    const rankingAt = receipt(view.walletRankingAt);
    if (decision.ms - rankingAt.ms >= 7 * DAY_MS) return null;
    requireCausal(rankingAt, view.followTrades);
  }
  const kolWallets = new Set((view.kolRoster?.wallets ?? []).map((wallet) => identity(wallet)));
  const buys = view.events.filter((buy) => {
    if (buy.kind !== 'buy' || buy.ownFill || buy.bundle || excluded.has(buy.buyer) ||
        Number(buy.at.slot) !== decision.slot || decision.ms - receipt(buy).ms < delay) return false;
    // Rank only on samples known at the buy. Keep copy latency distinct from evidence latency.
    return !view.walletRankingAt || availableBy(receipt(view.walletRankingAt), stamp(buy.at));
  });
  for (const buy of buys.sort((a, b) => stampOrder(stamp(b.at), stamp(a.at)) || compare(a.ref, b.ref))) {
    const at = view.walletRankingAt ? receipt(view.walletRankingAt) : stamp(buy.at);
    const trades = view.followTrades.filter((sample) => availableBy(receipt(sample), at));
    if (!rankWallets(at, trades, { followDelayMs: delay, excluded }).some((row) => row.wallet === buy.buyer)) continue;
    if (view.events.some((item) => item.kind === 'sell' && item.seller === buy.buyer &&
        stampOrder(stamp(item.at), stamp(buy.at)) > 0)) continue;
    const kol = kolWallets.has(buy.buyer) && availableBy(receipt(view.kolRoster), stamp(buy.at));
    return signal(kol ? 'M9' : 'M3', buy.ref, { lastEntrySlot: decision.slot, wallet: buy.buyer });
  }
  return null;
}

function backrunOpportunity(view, market) {
  const swap = view.backrun;
  if (!swap || swap.executed !== true || market.chain !== 'solana' || swap.asset !== market.asset ||
      Number(swap.at.slot) !== Number(view.decision.slot) || stampOrder(stamp(swap.at), stamp(view.decision)) >= 0) return null;
  const baseUnits = exact(swap.baseUnits, 'matched backrun token units', 1n);
  const fees = ['dexFeeLamports', 'cexFeeLamports', 'priorityFeeLamports', 'tipLamports']
    .reduce((sum, name) => sum + exact(swap[name], 'backrun fees'), 0n);
  const legs = [
    ['buy_dex_sell_cex', swap.dexBuyLamports, swap.cexSellLamports],
    ['buy_cex_sell_dex', swap.cexBuyLamports, swap.dexSellLamports],
  ];
  let best = null;
  for (const [direction, buy, sell] of legs) {
    if (buy === undefined && sell === undefined) continue;
    const netLamports = exact(sell, 'backrun executable proceeds', 1n) - exact(buy, 'backrun executable cost', 1n) - fees;
    if (netLamports > (best?.netLamports ?? 0n)) best = { direction, netLamports };
  }
  if (!best) return null;
  return {
    strategy: 'H14', afterSwapRef: swap.ref, baseUnits, ...best, feesLamports: fees,
    latestSlot: Number(view.decision.slot), revertTipBurnLamports: 0n,
  };
}

export function planStrategies(view, {
  stakeLamports = 200_000_000n, maxTipLamports = 20_000_000n, factoryBlacklist = new Set(),
  fastReport = fastShield(view), continuousReport,
} = {}) {
  const stake = exact(stakeLamports, 'stake', 200_000_000n);
  if (stake > 500_000_000n) throw new Error('Stake exceeds 0.5 SOL before confluence');
  const { launch } = view;
  const extras = [view.factoryLatency, view.migration, view.listing, view.backrun, view.tipFloor, view.kolRoster, view.walletRankingAt];
  const decision = requireCausal(view.decision, [...extras.filter(Boolean), ...(view.followTrades ?? [])]);
  const market = { ...normalizeLaunchpad(launch.chain, launch.venue), asset: identity(launch.asset, 'asset') };
  const tip = exact(maxTipLamports, 'tip ceiling');
  const tipBudgetLamports = market.chain !== 'solana' ? 0n : view.tipFloor
    ? calibrateTip(view.tipFloor.lamports, { maxTipLamports: tip }).tipLamports : tip;
  const signal = (strategy, triggerRef, overrides = {}) => ({
    strategy, triggerRef, market, decision, budgetLamports: stake, tipBudgetLamports,
    lastEntrySlot: null, expiresMs: decision.ms + 5000, ...overrides,
  });
  const factory = factoryPlan(view, market, fastReport, signal);
  const blocked = new Set([...factoryBlacklist, ...factory.blacklist]);
  const continuous = continuousReport ?? (view.migration || view.listing || view.followTrades?.length ? exitTriggers(view) : null);
  const copy = view.followTrades?.length ? copySignal(view, continuous, blocked, signal) : null;
  const devBlocked = blocked.has(launch.deployer);
  const launchAt = stamp(launch.at);
  const signals = [];
  if (fastReport.allowed && !devBlocked && launch.earlierSuccess === true && launch.socialsPresent === true &&
      exact(launch.metadataBps, 'metadata quality') >= 7000n && exact(launch.metadataBps, 'metadata quality') <= BPS &&
      decision.slot <= launchAt.slot + 1) {
    signals.push(signal(market.venue === 'pump.fun' ? 'M1' : 'M7', launch.ref, {
      lastEntrySlot: launchAt.slot + 1, budgetLamports: stake * (copy?.strategy === 'M3' ? 2n : 1n),
    }));
  }
  if (factory.signal) signals.push(factory.signal);
  if (copy) signals.push(copy);
  const migration = view.migration;
  if (migration && market.chain === 'solana' && ['pumpswap', 'raydium'].includes(String(migration.pool).toLowerCase()) &&
      !devBlocked && availableBy(launchAt, stamp(migration.at)) && Number(migration.at.slot) === decision.slot &&
      continuous.allowed && continuous.metrics.top10Under30 && !continuous.metrics.hasHolderCluster) {
    signals.push(signal('M4', migration.ref, { lastEntrySlot: decision.slot, maxHoldMs: 1_800_000 }));
  }
  const listing = view.listing;
  if (listing) {
    const opening = counter(listing.openingMs, 'listing opening timestamp');
    const deadline = Math.min(opening - 1, receipt(listing).ms + 5000);
    if (CEXES.has(String(listing.exchange).toLowerCase()) && listing.official === true && listing.asset === market.asset &&
        decision.ms <= deadline && continuous.allowed) {
      // W62 LB9: receipt-clock age (same clock as the decision watermark); `publishedMs` stays a label only.
      const receiptToActMs = decision.ms - receipt(listing).ms;
      signals.push(signal('M8', listing.ref, {
        expiresMs: deadline, closeAtMs: opening, announcementLagMs: receiptToActMs, receiptToActMs,
        ...(listing.publishedMs !== undefined ? { crossClockPublishedMs: listing.publishedMs } : {}),
      }));
    }
  }
  return { signals, factory, backrun: backrunOpportunity(view, market) };
}

function ratio(price) {
  if (price && typeof price === 'object') {
    return { lamports: exact(price.lamports, 'quote lamports', 1n), units: exact(price.units, 'quote units', 1n) };
  }
  return { lamports: exact(price, 'price lamports', 1n), units: 1n };
}

const cross = (a, b) => a.lamports * b.units;

export function exitLadder(view, position, mark, { report = exitTriggers(view), forceExit } = {}) {
  const { signal, entered, entryPrice, halfTaken, graduated } = position;
  const decision = stamp(view.decision);
  if (!availableBy(stamp(entered), decision)) throw new Error('Future position entry');
  const previous = ratio(position.peak);
  const price = mark === null ? previous : ratio(mark);
  const entry = ratio(entryPrice);
  const peak = cross(price, previous) > cross(previous, price) ? mark : position.peak;
  const high = ratio(peak);
  const full = (reason) => ({ action: 'full', reason, peak });
  if (forceExit) return full(forceExit);
  const holders = view.events.filter((item) => item.kind === 'holders')
    .sort((a, b) => stampOrder(stamp(b.at), stamp(a.at)) || compare(b.ref, a.ref));
  for (const sell of view.events.filter((item) => item.kind === 'sell')) {
    if (availableBy(receipt(sell), stamp(entered))) continue;
    if (sell.seller === signal.wallet) return full('copied_wallet_sell');
    const prior = holders.find((item) => availableBy(receipt(item), stamp(sell.at)));
    if (sell.seller === view.launch.deployer ||
        (prior && rankHolders(prior, exact(view.launch.supply, 'supply', 1n)).slice(0, 5).some(([holder]) => holder === sell.seller))) {
      return full('dev_or_top5_sell');
    }
  }
  if (!report.ready || report.risks.some((name) => !signal.shieldExemptions?.includes(name))) return full('shield');
  if (signal.strategy === 'M2' && decision.slot >= Number(view.launch.at.slot) + 1) {
    return full(decision.slot > Number(view.launch.at.slot) + 3 ? 'factory_exit_late' : 'factory_exit');
  }
  if (decision.ms >= (signal.closeAtMs ?? Infinity)) return full('scheduled_exit');
  const ageMs = decision.ms - Number(entered.ms);
  if (ageMs >= (signal.maxHoldMs ?? Infinity)) return full('holding_window');
  const ladder = ['M1', 'M3', 'M7', 'M9'].includes(signal.strategy);
  if (ladder && !graduated && ageMs >= 600_000) return full('time_stop');
  if (mark !== null && (ladder || signal.strategy === 'M4') &&
      cross(price, high) * 100n <= cross(high, price) * 65n) return full('trailing_stop');
  if (mark !== null && ladder && !halfTaken && cross(price, entry) >= cross(entry, price) * 2n) {
    return { action: 'half', reason: 'take_profit', peak };
  }
  return { action: 'hold', reason: 'hold', peak };
}
