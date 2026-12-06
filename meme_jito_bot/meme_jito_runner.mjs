import {
  closeSync, fstatSync, fsyncSync, mkdirSync, openSync, readFileSync, readSync, renameSync, statSync, unlinkSync, writeSync,
} from 'node:fs';
import net from 'node:net';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  BPS, DAY_MS, ReadOnlyRpc, assertDisarmed, atomicJson, availableBy, breakerReason,
  breakerTotals, canonicalHash, ceilDiv, counter, exact, fetchTipFloor, haltPresent, initialBreaker, jsonExact,
  minBig, normalizeEventFrame, parseFeedJson, pathPresent, readState, receipt, recordCashflow, recordOutcome, requireCausal,
  scrubSecrets, stamp, stampOrder,
} from './meme_rpc_jito.mjs';
import {
  bundlerOverhang, exitTriggers, fastShield, fastShieldGate, memeShieldBitmaskInputs, washVolumeRadar,
} from './fast_shield.mjs';
import { evalMemeShieldBitmask, loadNativeShieldKernel, nativeShieldStatus } from './native_shield_kernel.mjs';
import { detectWashCessation, washFeaturesWire, washHistoryRow, washTapeFeatures } from './wash_tape.mjs';
import { exitLadder, planStrategies } from './snipe_and_copy.mjs';
import {
  DECISIONS as H1H2_DECISIONS,
  LIVE_BROADCAST_CAPABLE as H1H2_LIVE_BROADCAST_CAPABLE,
  SCHEMA as H1H2_SCHEMA,
  evaluateH1H2MemeSnipeGate,
} from './h1_h2_wash_bundler_shield.mjs';
// Wave 58 PR-B9 (Lane B): armed live execution lives in meme_live_executor.mjs (which signs through
// ../sol_jito_bot/sol_live_tx_signer.mjs and sends through ../sol_jito_bot/jito_bundle_broadcaster.mjs). This runner
// never signs or broadcasts itself; the decision code below always runs with a keyless, disarmed environment.
import { defaultHaltPaths, deriveScannerEnv, readLiveArmFlag } from '../sol_jito_bot/jito_bundle_broadcaster.mjs';
import { MEME_ARMED_KEY, createMemeLiveRuntime } from './meme_live_executor.mjs';
import {
  SoakMetrics, createLoopHeartbeat, createThrottledJsonWriter, elapsedMs,
} from '../keepers_evm/soak_metrics.mjs';
import { createPushHeadGate, createPushTriggerSet } from '../keepers_evm/push_trigger.mjs';

const DEFAULT_DIR = fileURLToPath(new URL('../state/paper/meme_jito_bot/', import.meta.url));
const READ_BYTES = 1_048_576;
const ROTATE_BYTES = 4_194_304;
const TICK_LIMIT = 32;
// Wave 61 B10 (G2): keeper_status.json is otherwise rewritten only on change; the poll loop refreshes a heartbeat +
// soak totals block at this cadence so a hung loop goes stale instead of looking like a quiet market.
export const MEME_HEARTBEAT_MS = 15_000;
const marketKey = ({ chain, venue, asset }) => [chain, venue, asset].join('|');
const cleanJson = (value) => jsonExact(value).replace(/"(?:[^"\\]|\\.)*"/g, (token) =>
  JSON.stringify(scrubSecrets(JSON.parse(token))));

function config(env) {
  const dailyLossCap = exact(env.MEME_JITO_DAILY_LOSS_LAMPORTS ?? '1000000000', 'daily loss cap', 1n);
  return {
    dailyLossCap,
    rollingLossCap: exact(env.MEME_JITO_ROLLING_LOSS_LAMPORTS ?? String(dailyLossCap), 'rolling loss cap', 1n),
    maxConcurrent: counter(env.MEME_JITO_MAX_CONCURRENT ?? '3', 'concurrent cap'),
    stakeLamports: exact(env.MEME_JITO_STAKE_LAMPORTS ?? '200000000', 'stake', 200_000_000n),
    maxTipLamports: exact(env.MEME_JITO_MAX_TIP_LAMPORTS ?? '20000000', 'tip ceiling'),
  };
}

function fresh() {
  return {
    version: 1, sequence: 0, offset: 0, feedId: null, anchor: null, lastMs: 0, tapeBytes: 0, eventBytes: 0,
    markets: {}, factoryBlacklist: [], washBlacklist: [], breaker: initialBreaker(), outbox: null,
  };
}

function save(path, book) {
  atomicJson(path, { book, sha256: canonicalHash(book) });
}

function load(dir, path) {
  if (!pathPresent(path)) {
    if (['tape.jsonl', 'events.jsonl', 'keeper_status.json'].some((name) => pathPresent(join(dir, name)))) {
      throw new Error('Runner state missing beside existing output');
    }
    return fresh();
  }
  const state = readState(path);
  const book = state?.book;
  if (!book || book.version !== 1 || canonicalHash(book) !== state.sha256) throw new Error('Invalid runner state checksum');
  breakerTotals(book.breaker, book.lastMs);
  return book;
}

function size(path) {
  return pathPresent(path) ? statSync(path).size : 0;
}

function readAt(fd, length, position) {
  const buffer = Buffer.alloc(length);
  let count = 0;
  while (count < length) {
    const read = readSync(fd, buffer, count, length - count, position + count);
    if (!read) break;
    count += read;
  }
  return buffer.subarray(0, count);
}

// A checkpoint publishes the exact bytes and positions before any append. After
// interruption, finish a partial append or recognize the already written bytes.
function appendExactly(path, offset, text) {
  const data = Buffer.from(text);
  const fd = openSync(path, 'a+', 0o600);
  try {
    const written = fstatSync(fd).size - offset;
    if (written < 0 || written > data.length ||
        !readAt(fd, written, offset).equals(data.subarray(0, written))) {
      throw new Error('Runner journal diverges from checkpoint');
    }
    let position = written;
    while (position < data.length) {
      const count = writeSync(fd, data, position, data.length - position);
      if (!count) throw new Error('Runner journal write made no progress');
      position += count;
    }
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

function flush(dir, path, book) {
  const tape = join(dir, 'tape.jsonl');
  const events = join(dir, 'events.jsonl');
  if (!book.outbox) {
    if (size(tape) !== book.tapeBytes || size(events) !== book.eventBytes) throw new Error('Runner journal size disagrees with checkpoint');
    return;
  }
  const { tapeText, eventText, rotateAt } = book.outbox;
  appendExactly(tape, book.tapeBytes, tapeText);
  let offset = book.eventBytes;
  if (rotateAt !== null) {
    const archive = join(dir, 'events.' + rotateAt + '.jsonl');
    if (!pathPresent(archive)) {
      if (size(events) !== offset) throw new Error('Runner event rotation size mismatch');
      renameSync(events, archive);
    } else if (size(archive) !== offset) {
      throw new Error('Runner event archive size mismatch');
    }
    offset = 0;
  }
  appendExactly(events, offset, eventText);
  book.tapeBytes += Buffer.byteLength(tapeText);
  book.eventBytes = offset + Buffer.byteLength(eventText);
  book.outbox = null;
  save(path, book);
}

function readFeed(path, book) {
  if (!pathPresent(path)) {
    if (book.feedId) throw new Error('Runner feed missing after checkpoint');
    return null;
  }
  const fd = openSync(path, 'r');
  try {
    const stat = fstatSync(fd, { bigint: true });
    const feedId = [path, String(stat.dev), String(stat.ino)].join('|');
    if (!stat.isFile() || stat.size < BigInt(book.offset) || (book.feedId && book.feedId !== feedId)) {
      throw new Error('Runner feed replaced or truncated');
    }
    if (book.anchor) {
      const { length, hash } = book.anchor;
      if (canonicalHash(readAt(fd, length, book.offset - length).toString('base64')) !== hash) {
        throw new Error('Runner feed changed before the cursor');
      }
    }
    const bytes = readAt(fd, Number(minBig(stat.size - BigInt(book.offset), BigInt(READ_BYTES))), book.offset);
    const ticks = [];
    let start = 0;
    let offset = book.offset;
    while (ticks.length < TICK_LIMIT) {
      const newline = bytes.indexOf(10, start);
      if (newline < 0) break;
      const raw = bytes.subarray(start, newline + 1);
      offset += raw.length;
      ticks.push({ raw, offset });
      start = newline + 1;
    }
    if (!ticks.length && bytes.length === READ_BYTES) throw new Error('Decoded feed frame exceeds byte limit');
    return { ticks, feedId };
  } finally {
    closeSync(fd);
  }
}

function normalizeTick({ provider = 'relay', launch, decision, events, quote, ...rest }) {
  const normalize = (value) => normalizeEventFrame(value.provider ? value : { provider, event: value });
  const view = { ...rest, launch: normalize(launch), decision: stamp(decision), events: events.map(normalize) };
  if (!quote) return { view, quote: null };
  requireCausal(view.decision, [quote]);
  if (!availableBy(view.launch.at, stamp(quote.at))) throw new Error('Executable quote predates launch');
  const fields = [
    'askLamports', 'bidLamports', 'priceUnits', 'lotUnits', 'askDepthUnits', 'bidDepthUnits',
    'feeBps', 'networkFeeLamports', 'tipLamports',
  ];
  const amounts = Object.fromEntries(fields.map((name, index) => [name, exact(quote[name], 'quote ' + name, index < 4 ? 1n : 0n)]));
  if (amounts.bidLamports > amounts.askLamports || amounts.feeBps > BPS ||
      (view.launch.chain !== 'solana' && amounts.tipLamports !== 0n)) throw new Error('Invalid executable quote');
  return { view, quote: { ...amounts, at: stamp(quote.at), ref: quote.ref } };
}

function exposure(book) {
  let reserved = 0n;
  let count = 0;
  for (const row of Object.values(book.markets)) {
    if (row.position || row.pending) {
      count++;
      reserved += exact(row.position?.remainingCost ?? row.pending.budgetLamports, 'reserved lamports');
    }
  }
  return { reserved, count };
}

function capReason(book, atMs, limits, halt, budget = 0n) {
  const blocked = halt ? 'halt' : breakerReason(book.breaker, atMs, limits);
  if (blocked) return blocked;
  const { reserved, count } = exposure(book);
  const { dailyPnl, rollingPnl } = breakerTotals(book.breaker, atMs);
  if (budget && count >= limits.maxConcurrent) return 'max_concurrent';
  if (reserved + budget - minBig(0n, dailyPnl) > limits.dailyLossCap) return 'daily_reserve_cap';
  if (reserved + budget - minBig(0n, rollingPnl) > limits.rollingLossCap) return 'rolling_reserve_cap';
  return null;
}

const lotFloor = (qty, lot) => qty / lot * lot;
const fixedCosts = (quote) => quote.networkFeeLamports + quote.tipLamports;
const fee = (gross, quote) => ceilDiv(gross * quote.feeBps, BPS) + fixedCosts(quote);
const ask = (quote) => ({ lamports: quote.askLamports, units: quote.priceUnits });
const bid = (quote) => ({ lamports: quote.bidLamports, units: quote.priceUnits });

function settleEntry(row, view, quote, tipCeiling) {
  const signal = row.pending;
  if (!quote || !availableBy(signal.decision, quote.at) || stampOrder(signal.decision, quote.at) >= 0 ||
      quote.tipLamports > tipCeiling) return null;
  const available = exact(signal.budgetLamports) - fixedCosts(quote);
  if (available <= 0n) return null;
  const maxGross = available * BPS / (BPS + quote.feeBps);
  const qty = lotFloor(maxGross * quote.priceUnits / quote.askLamports, quote.lotUnits);
  if (!qty || qty > quote.askDepthUnits || qty > exact(view.launch.supply, 'supply', 1n)) return null;
  const gross = ceilDiv(qty * quote.askLamports, quote.priceUnits);
  const transactFee = fee(gross, quote);
  row.position = {
    signal, entered: view.decision, entryPrice: ask(quote), peak: ask(quote), remaining: qty,
    remainingCost: gross + transactFee, pnl: 0n, halfRemaining: lotFloor(qty / 2n, quote.lotUnits),
    graduated: Boolean(row.graduated), exitReason: null, halfTriggered: false, lastQuote: quote.at, lastQuoteRef: quote.ref,
  };
  row.pending = null;
  return { kind: 'entry_fill', strategy: signal.strategy, quoteRef: quote.ref, quantity: qty, grossLamports: gross, feeLamports: transactFee };
}

function settleExit(book, row, view, quote, report, forceExit, limits) {
  const position = row.position;
  if (!position) return null;
  const { remaining, remainingCost } = position;
  position.graduated ||= row.graduated;
  const freshQuote = quote && quote.ref !== position.lastQuoteRef && availableBy(position.lastQuote, quote.at) &&
    stampOrder(position.lastQuote, quote.at) < 0;
  const action = exitLadder(view, { ...position, halfTaken: exact(position.halfRemaining) === 0n }, freshQuote ? bid(quote) : null, { report, forceExit });
  position.peak = action.peak;
  if (action.action === 'full' && !position.exitReason) {
    position.exitReason = action.reason;
    position.exitDecision = view.decision;
  }
  if (action.action === 'half' && !position.halfTriggered) {
    position.halfTriggered = true;
    position.halfDecision = view.decision;
  }
  if (!freshQuote) return null;
  position.lastQuote = quote.at;
  position.lastQuoteRef = quote.ref;
  const reason = position.exitReason ?? (position.halfTriggered ? 'take_profit' : null);
  if (!reason) return null;
  const trigger = position.exitReason ? position.exitDecision : position.halfDecision;
  if (!availableBy(trigger, quote.at)) return null;
  const held = exact(remaining);
  const qty = lotFloor(minBig(position.exitReason ? held : exact(position.halfRemaining), quote.bidDepthUnits), quote.lotUnits);
  if (!qty) return null;
  const cost = exact(remainingCost);
  const basis = qty === held ? cost : cost * qty / held;
  const gross = qty * quote.bidLamports / quote.priceUnits;
  const transactFee = fee(gross, quote);
  const delta = gross - transactFee - basis;
  position.pnl = exact(position.pnl, 'position P&L', null) + delta;
  position.remaining = held - qty;
  position.remainingCost = cost - basis;
  if (!position.exitReason) position.halfRemaining = exact(position.halfRemaining) - qty;
  book.breaker = recordCashflow(book.breaker, view.decision.ms, delta, limits.dailyLossCap);
  if (!position.remaining) {
    book.breaker = recordOutcome(book.breaker, position.pnl);
    row.position = null;
  }
  return { kind: 'exit_fill', strategy: position.signal.strategy, reason, quoteRef: quote.ref, quantity: qty,
    grossLamports: gross, feeLamports: transactFee, pnlLamports: delta, closed: !row.position };
}

function prune(book, atMs) {
  for (const [key, row] of Object.entries(book.markets)) {
    if (!row.pending && !row.position && row.last.ms <= atMs - DAY_MS) delete book.markets[key];
  }
}

function buildH1H2InputsFromTick(view, authority, now) {
  const source = view.h1H2 && typeof view.h1H2 === 'object' ? view.h1H2 : view;
  return {
    h1: source.h1 ? { ...source.h1, nowMs: now.ms } : undefined,
    h2: source.h2 ? { ...source.h2, nowMs: now.ms } : undefined,
    authority: authority ? { ...authority, observedMs: authority.at.ms } : null,
  };
}

/**
 * Wave 42-C — Synchronous (< 1 ms) H1 Wash-Volume & H2 Bundler-Overhang meme snipe gate wired
 * directly into `meme_jito_runner.mjs`. Blocks long entries on `VETO_LONG`, routes perp-listed
 * fakes to `SHORT_PERP_CANDIDATE`, and fails closed on NaN / Infinity / missing / stale inputs.
 * Strictly disarmed (`MEME_JITO_LIVE_ARMED=0`).
 */
export function evaluateMemeCandidateWithH1H2Shield({
  h1,
  h2,
  candidate = null,
  authority,
  requireAuthority = false,
  shieldSnapshot = null,
  env = process.env,
} = {}) {
  assertDisarmed(env);
  const t0 = process.hrtime.bigint();
  const gate = evaluateH1H2MemeSnipeGate({
    h1, h2, env, ...(authority !== undefined || requireAuthority ? { authority, requireAuthority } : {}),
  });
  let fastReport = null;
  let fastBlocked = false;
  if (candidate !== null && candidate !== undefined) {
    try {
      // Evidence shield + (with a screener snapshot) the instant bitmask: native N-API when loaded, exact JS twin otherwise.
      fastReport = fastShieldGate(candidate, { shieldSnapshot: shieldSnapshot ?? undefined });
      if (!fastReport.allowed) fastBlocked = true;
    } catch {
      fastBlocked = true;
    }
  }
  const t1 = process.hrtime.bigint();
  const elapsedUs = Number(t1 - t0) / 1000;

  let decision = gate.decision;
  const reasons = [...gate.reasons];
  if (fastBlocked) {
    const bitmaskFlags = fastReport?.bitmask && !fastReport.bitmask.passed ? fastReport.bitmask.flags : [];
    if (fastReport && Array.isArray(fastReport.flags) && fastReport.flags.length > 0) {
      for (const f of fastReport.flags) reasons.push(`FAST_SHIELD:${f}`);
    } else if (!bitmaskFlags.length) {
      reasons.push('FAST_SHIELD:REJECTED');
    }
    for (const f of bitmaskFlags) reasons.push(`FAST_SHIELD:BITMASK_${f}`);
    if (decision === H1H2_DECISIONS.CLEAN) {
      decision = H1H2_DECISIONS.VETO_LONG;
    }
  }

  const snipeAllowed = gate.ok && !fastBlocked && decision === H1H2_DECISIONS.CLEAN;
  const shortPerpCandidate = gate.ok && decision === H1H2_DECISIONS.SHORT_PERP_CANDIDATE;
  const routeAction = snipeAllowed
    ? 'ALLOW_SHADOW_SNIPE'
    : shortPerpCandidate
      ? 'ROUTE_SHORT_PERP_SHADOW'
      : 'BLOCK_LONG_ENTRY';

  return {
    schema: H1H2_SCHEMA,
    runnerWired: true,
    ok: gate.ok && !fastBlocked,
    failClosed: gate.failClosed || fastBlocked,
    liveArmed: false,
    liveOrderCapable: false,
    liveBroadcastCapable: H1H2_LIVE_BROADCAST_CAPABLE,
    broadcastsAttempted: 0,
    decision,
    snipeAllowed,
    shortPerpCandidate,
    routeAction,
    reasons: [...new Set(reasons)],
    elapsedUs,
    h1: gate.h1,
    h2: gate.h2,
    ...(fastReport ? { fastShield: {
      allowed: fastReport.allowed, flags: fastReport.flags, snapshotSha256: fastReport.snapshotSha256,
      ...(fastReport.bitmask ? { bitmask: { passed: fastReport.bitmask.passed, mask: fastReport.bitmask.mask, flags: fastReport.bitmask.flags, impl: fastReport.bitmask.impl } } : {}),
    } } : {}),
  };
}

// W62 B15 LB2: the H1 short reads "fake volume stopped" from the runner's own tape when no external status rides on
// the frame. A market already blacklisted by earlier blacklist-grade windows shorts on a tape-derived cessation, as
// the Python `score_wash_volume(flagged windows, detect_wash_cessation(...).status)` does. Shadow output only.
const WASH_HISTORY_LIMIT = 16;
function washFromTape(book, row, key, view, now) {
  const funding = view.events.filter((item) => item.kind === 'funding');
  const features = washTapeFeatures(now, view.wash.previous, view.wash.current, funding);
  const history = (row.washHistory ?? []).filter((item) => item.decision.ms < now.ms);
  const cessation = detectWashCessation(history, features);
  const status = view.wash.status ?? cessation.status;
  const radar = washVolumeRadar(now, view.wash.previous, view.wash.current, { funding, status, perpListed: view.perpListed });
  const tapeShort = !view.wash.status && cessation.status.ceased && view.perpListed === true && book.washBlacklist.includes(key);
  row.washHistory = [...history, washHistoryRow(features)].slice(-WASH_HISTORY_LIMIT);
  return {
    ...radar, shortSignal: radar.shortSignal || tapeShort,
    tape: { ...washFeaturesWire(features), ceased: cessation.status.ceased, flaggedWindows: cessation.flaggedWindows,
      statusSource: view.wash.status ? 'external' : 'tape' },
  };
}

function tick(book, input, limits, halted) {
  const start = performance.now();
  const { view, quote } = normalizeTick(input);
  const now = view.decision;
  if (now.ms < book.lastMs) throw new Error('Runner frame timestamp regressed');
  const fast = fastShield(view);
  const plan = planStrategies(view, { ...limits, fastReport: fast, factoryBlacklist: book.factoryBlacklist });
  const decisionMs = performance.now() - start;
  const market = { chain: view.launch.chain, venue: view.launch.venue, asset: view.launch.asset };
  const key = marketKey(market);
  const row = book.markets[key] ?? { position: null, pending: null, fired: [], last: null, graduated: false };
  const actions = [];
  if (row.last && (!availableBy(row.last, now) || stampOrder(row.last, now) === 0)) {
    if (stampOrder(row.last, now) === 0 && row.lastHash === canonicalHash(input)) return null;
    throw new Error('Duplicate or regressing market watermark');
  }
  const report = exitTriggers(view);
  // Instant bitmask (native N-API when loaded) only when an upstream screener snapshot rides on the frame.
  const bitmask = view.shieldSnapshot ? evalMemeShieldBitmask(memeShieldBitmaskInputs(report, view.shieldSnapshot)) : null;
  const bitmaskBlocks = bitmask !== null && !bitmask.passed;
  const wash = view.wash ? washFromTape(book, row, key, view, now) : null;
  const evaluateOverhang = view.bundlerProjection || fast.bundlerWallets.size && view.events.some((item) => item.kind === 'holders');
  const overhang = evaluateOverhang ? bundlerOverhang(view, view.bundlerProjection, { perpListed: view.perpListed }) : null;
  book.lastMs = now.ms;
  book.markets[key] = row;
  row.last = now;
  row.lastHash = canonicalHash(input);
  if (plan.factory.blacklist.size) book.factoryBlacklist = [...new Set([...book.factoryBlacklist, ...plan.factory.blacklist])].sort();
  if (wash?.blacklist && !book.washBlacklist.includes(key)) book.washBlacklist.push(key);
  const washBlocked = book.washBlacklist.includes(key);
  // Wave 42-C: run <1ms H1 wash-volume & H2 bundler-overhang shield ahead of snipe acceptance
  const authority = fast.risks.includes('authority_check_failed') ? null : fast.authority;
  const h1h2Inputs = buildH1H2InputsFromTick(view, authority, now);
  const h1h2Gate = evaluateH1H2MemeSnipeGate({
    ...h1h2Inputs,
    requireAuthority: true,
    env: { MEME_JITO_LIVE_ARMED: '0' },
  });
  const h1h2Unverified = !h1h2Inputs.h1 || !h1h2Inputs.h2;
  if (h1h2Unverified) h1h2Gate.decision = 'UNVERIFIED';
  const h1h2BlocksLong = !h1h2Gate.snipeAllowed || h1h2Gate.decision !== H1H2_DECISIONS.CLEAN;
  if (view.migration && ['pumpswap', 'raydium'].includes(String(view.migration.pool).toLowerCase()) &&
      availableBy(view.launch.at, stamp(view.migration.at)) && market.chain === 'solana') row.graduated = true;
  const forceExit = view.liquidityDrained === true ? 'liquidity_drained' : washBlocked ? 'wash_blacklist' :
    row.position?.signal.strategy === 'M2' && !plan.factory.speedQualified ? 'factory_latency' : null;
  const exit = settleExit(book, row, view, quote, report, forceExit, limits);
  if (exit) actions.push(exit);
  for (const [otherKey, other] of Object.entries(book.markets)) {
    if (key === otherKey || !other.pending) continue;
    const reason = halted ? 'halt' : now.ms > other.pending.expiresMs ? 'expired' : null;
    if (!reason) continue;
    actions.push({ kind: 'entry_miss', strategy: other.pending.strategy, market: other.pending.market, reason });
    other.pending = null;
  }

  if (row.pending) {
    const pending = row.pending;
    const blocked = capReason(book, now.ms, limits, halted);
    const risk = !report.ready || washBlocked || h1h2BlocksLong || bitmaskBlocks || view.liquidityDrained === true ||
      report.risks.some((name) => !pending.shieldExemptions?.includes(name)) ||
      (pending.strategy === 'M2' ? !plan.factory.speedQualified : book.factoryBlacklist.includes(view.launch.deployer)) ||
      (pending.wallet && (book.factoryBlacklist.includes(pending.wallet) || report.factoryWallets.has(pending.wallet) ||
        view.bundlerWallets?.includes(pending.wallet) || view.events.some((item) =>
          item.kind === 'sell' && item.seller === pending.wallet && !availableBy(receipt(item), pending.decision))));
    const expired = now.ms > pending.expiresMs || (pending.lastEntrySlot !== null && now.slot > pending.lastEntrySlot);
    if (blocked || risk || expired) {
      row.pending = null;
      actions.push({ kind: 'entry_miss', strategy: pending.strategy, reason: blocked ?? (risk ? 'risk' : 'expired') });
    } else {
      const fill = settleEntry(row, view, quote, minBig(exact(pending.tipBudgetLamports), limits.maxTipLamports));
      if (fill) actions.push(fill);
    }
  }

  const candidates = plan.signals.map(({ strategy, budgetLamports, announcementLagMs }) => ({ strategy, budgetLamports, announcementLagMs }));
  let emittedShortCandidate = false;
  for (const signal of plan.signals) {
    if (row.position || row.pending || exit) break;
    const key = signal.strategy + ':' + signal.triggerRef;
    if (row.fired.includes(key)) continue;
    const blocked = capReason(book, now.ms, limits, halted, signal.budgetLamports);
    const risk = !report.ready || washBlocked || h1h2BlocksLong || bitmaskBlocks || view.liquidityDrained === true ||
      report.risks.some((name) => !signal.shieldExemptions?.includes(name));
    if (!h1h2Unverified) row.fired.push(key);
    if (blocked || risk) {
      const h1h2Reason = h1h2Gate.decision === H1H2_DECISIONS.SHORT_PERP_CANDIDATE
        ? 'h1_h2_short_perp_candidate'
        : h1h2Unverified ? 'h1_h2_unverified' : 'h1_h2_veto_long';
      actions.push({
        kind: 'entry_blocked',
        strategy: signal.strategy,
        reason: blocked ?? (h1h2BlocksLong ? h1h2Reason : 'risk'),
        ...(h1h2BlocksLong ? { h1h2Decision: h1h2Gate.decision, h1h2Reasons: h1h2Gate.reasons } : {}),
      });
      if (h1h2Gate.decision === H1H2_DECISIONS.SHORT_PERP_CANDIDATE && !emittedShortCandidate) {
        emittedShortCandidate = true;
        actions.push({
          kind: 'short_perp_candidate',
          strategy: signal.strategy,
          market,
          decision: h1h2Gate.decision,
          reasons: h1h2Gate.reasons,
          dryRunOnly: true,
        });
      }
      continue;
    }
    row.pending = signal;
    actions.push({ kind: 'entry_intent', strategy: signal.strategy, budgetLamports: signal.budgetLamports, triggerRef: signal.triggerRef });
  }
  if (h1h2Gate.decision === H1H2_DECISIONS.SHORT_PERP_CANDIDATE && !emittedShortCandidate) {
    const shortKey = 'H1H2_SHORT:' + view.launch.ref;
    if (!row.fired.includes(shortKey)) {
      row.fired.push(shortKey);
      actions.push({
        kind: 'short_perp_candidate',
        market,
        decision: h1h2Gate.decision,
        reasons: h1h2Gate.reasons,
        dryRunOnly: true,
      });
    }
  }
  if (plan.backrun && !row.fired.includes('H14:' + plan.backrun.afterSwapRef)) {
    row.fired.push('H14:' + plan.backrun.afterSwapRef);
    actions.push({ kind: 'backrun_opportunity', ...plan.backrun });
  }
  return {
    market, decision: now, launchRef: view.launch.ref, decisionMs,
    createToDecisionFeedMs: now.ms - view.launch.at.ms,
    shield: {
      flags: report.flags, evidence: report.evidence, metrics: report.metrics, snapshotSha256: fast.snapshotSha256,
      ...(bitmask ? { bitmask: { passed: bitmask.passed, mask: bitmask.mask, flags: bitmask.flags, impl: bitmask.impl } } : {}),
    },
    h1h2: {
      ok: h1h2Gate.ok,
      failClosed: h1h2Gate.failClosed,
      decision: h1h2Gate.decision,
      snipeAllowed: h1h2Gate.snipeAllowed,
      shortPerpCandidate: h1h2Gate.shortPerpCandidate,
      reasons: h1h2Gate.reasons,
    },
    factory: { speedQualified: plan.factory.speedQualified, blacklistAdded: plan.factory.blacklist.size,
      medianExitMsTwice: plan.factory.medianExitMsTwice, medianFactoryDumpMsTwice: plan.factory.medianFactoryDumpMsTwice },
    wash, overhang, candidates, actions, pendingExit: row.position?.exitReason ?? null,
  };
}

function status(book, limits, halted, mode, telemetry) {
  const totals = breakerTotals(book.breaker, book.lastMs);
  const rows = Object.values(book.markets);
  return {
    mode, liveOrderCapable: false, liveArmed: false, sequence: book.sequence, lastDecisionMs: book.lastMs || null,
    blocked: capReason(book, book.lastMs, limits, halted),
    consecutiveLosses: book.breaker.losses, ...totals,
    openCount: rows.filter((row) => row.position).length, pendingCount: rows.filter((row) => row.pending).length,
    ...telemetry,
  };
}

function publishStatus(path, result) {
  const previous = pathPresent(path) ? readFileSync(path, 'utf8') : null;
  if (previous !== jsonExact(result) + '\n') atomicJson(path, result);
}

async function probeNetwork(env, fetcher) {
  const rpcUrls = env.MEME_JITO_RPC_URLS?.split(',').map((value) => value.trim()).filter(Boolean);
  const work = [];
  if (rpcUrls?.length) {
    const rpc = new ReadOnlyRpc(rpcUrls, { env, fetcher });
    work.push(rpc.call('getSlot').then((slot) => ['rpcSlot', counter(slot, 'RPC slot')]).catch(() => ['rpcStatus', 'unavailable']));
  }
  if (env.MEME_JITO_READ_TIP_FLOOR === '1') {
    work.push(fetchTipFloor({ env, fetcher }).then((floor) => ['jitoTipFloorLamports', floor])
      .catch(() => ['jitoTipStatus', 'unavailable']));
  }
  return Object.fromEntries(await Promise.all(work));
}

export function sampleFrames() {
  const epoch = 1_800_000_000_000;
  const at = (slot, ms, index = 0) => ({ slot, ms: epoch + ms, index });
  const launch = { kind: 'launch', ref: 'sample-launch', at: at(100, 0), chain: 'solana', venue: 'pump.fun',
    asset: 'sample-mint', deployer: 'sample-dev', supply: 1_000_000_000n, earlierSuccess: true, socialsPresent: true, metadataBps: 9200n };
  const auth = { kind: 'authority', ref: 'sample-auth', at: at(100, 0, 1), mintLive: false, freezeLive: false, lpLocked: true };
  const frame = (decision, options = {}) => ({
    launch, decision, events: [auth], complete: true,
    h1H2: {
      h1: {
        observedMs: decision.ms, volumeUsd: '1000', uniqueTraders: 10, baselineVolumePerTraderUsd: '100', perpListed: false,
        circularFlowRatio: '0', sharedFunderRatio: '0', volumeMultiple: '1', holderGrowthRatio: '0.10', roundRepeatRatio: '0',
      },
      h2: {
        observedMs: decision.ms, previousMs: decision.ms - 60_000, totalSupply: launch.supply, perpListed: false,
        prevClusterBalance: 0n, clusterBalance: 0n, largestWalletBalance: 0n,
      },
    },
    ...options,
  });
  const quote = (observed, ask, bid) => ({ ref: 'quote-' + observed.slot, at: observed, askLamports: ask,
    bidLamports: bid, priceUnits: 1n, lotUnits: 1n, askDepthUnits: 1_000_000_000n, bidDepthUnits: 1_000_000_000n,
    feeBps: 30n, networkFeeLamports: 5000n, tipLamports: 1000n });
  return [
    frame(at(100, 15)),
    frame(at(101, 400), { quote: quote(at(101, 400), 100n, 99n) }),
    frame(at(102, 800), { quote: quote(at(102, 800), 201n, 200n) }),
    frame(at(103, 1200, 1), { quote: quote(at(103, 1200, 1), 121n, 120n), events: [
      auth, { kind: 'sell', ref: 'sample-dev-sell', seller: launch.deployer, quantity: 1n, at: at(103, 1200) },
    ] }),
  ];
}

function isPidDead(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return false;
  } catch (err) {
    return Boolean(err && err.code === 'ESRCH');
  }
}

function writeLockMetadata(fd) {
  const payload = JSON.stringify({ pid: process.pid, startedAt: new Date().toISOString() }) + '\n';
  writeSync(fd, payload, null, 'utf8');
  fsyncSync(fd);
}

export function acquireRunnerLock(lockPath) {
  const tryCreate = () => {
    const fd = openSync(lockPath, 'wx', 0o600);
    try {
      writeLockMetadata(fd);
      return fd;
    } catch (err) {
      try { closeSync(fd); } catch { /* ignore */ }
      try { unlinkSync(lockPath); } catch { /* ignore */ }
      throw err;
    }
  };
  try {
    return tryCreate();
  } catch (err) {
    if (err && err.code === 'EEXIST') {
      let stalePid = null;
      try {
        const raw = readFileSync(lockPath, 'utf8');
        const parsed = JSON.parse(raw);
        if (parsed && Number.isInteger(parsed.pid) && parsed.pid > 0) {
          stalePid = parsed.pid;
        }
      } catch {
        stalePid = null;
      }
      if (stalePid !== null && isPidDead(stalePid)) {
        try {
          unlinkSync(lockPath);
        } catch (unlinkErr) {
          if (!unlinkErr || unlinkErr.code !== 'ENOENT') {
            throw new Error('Cannot acquire runner state lock');
          }
        }
        try {
          return tryCreate();
        } catch {
          throw new Error('Cannot acquire runner state lock');
        }
      }
    }
    throw new Error('Cannot acquire runner state lock');
  }
}

function releaseRunnerLock(fd, lockPath) {
  try {
    closeSync(fd);
  } finally {
    try {
      unlinkSync(lockPath);
    } catch (err) {
      if (!err || err.code !== 'ENOENT') throw err;
    }
  }
}

export async function runOnce({
  stateDir = DEFAULT_DIR, feedPath, sample = false, env = process.env, fetcher = fetch, probe = false, live = null,
  statusExtra = null, onRecords = null,
} = {}) {
  // `env` is always disarmed here: an armed process passes the keyless scanner env and its `live` runtime separately.
  assertDisarmed(env);
  if (live && sample) throw new Error('Live execution never runs the offline sample');
  const limits = config(env);
  if (limits.stakeLamports > 500_000_000n) throw new Error('Stake exceeds 0.5 SOL before confluence');
  mkdirSync(stateDir, { recursive: true });
  if (sample) {
    const book = fresh();
    const halted = haltPresent(stateDir);
    const records = sampleFrames().map((frame) => tick(book, frame, limits, halted));
    book.sequence = records.length;
    const result = status(book, limits, halted, 'sample', {
      sampleMaxDecisionMs: Math.max(...records.map((row) => row.decisionMs)),
      sampleActions: records.flatMap((row) => row.actions),
    });
    publishStatus(join(stateDir, 'keeper_status.sample.json'), result);
    return result;
  }

  const lock = join(stateDir, 'runner.lock');
  const path = join(stateDir, 'checkpoint.json');
  const fd = acquireRunnerLock(lock);
  try {
    const book = load(stateDir, path);
    if (book.source !== undefined) throw new Error('Runner state belongs to a bus session');
    flush(stateDir, path, book);
    const source = resolve(feedPath ?? env.MEME_JITO_FEED_PATH ?? join(stateDir, 'feed.jsonl'));
    const feed = readFeed(source, book);
    const previous = book.sequence;
    const records = [];
    for (const { raw, offset } of feed?.ticks ?? []) {
      let frame;
      try { frame = parseFeedJson(raw.toString('utf8')); } catch { throw new Error('Malformed or inexact decoded feed JSON'); }
      const record = tick(book, frame, limits, haltPresent(stateDir));
      book.offset = offset;
      book.anchor = { length: raw.length, hash: canonicalHash(raw.toString('base64')) };
      if (record) records.push({ sequence: ++book.sequence, ...record });
    }
    book.feedId = feed?.feedId ?? book.feedId;
    if (feed?.ticks.length) prune(book, book.lastMs);
    if (records.length) {
      const tapeText = records.map(cleanJson).join('\n') + '\n';
      const eventText = records.map(({ sequence, decision, market, actions, shield }) =>
        cleanJson({ sequence, decision, market, actions, flags: shield.flags })).join('\n') + '\n';
      const rotateAt = book.eventBytes && book.eventBytes + Buffer.byteLength(eventText) > ROTATE_BYTES ? previous : null;
      book.outbox = { tapeText, eventText, rotateAt };
    }
    if (feed?.ticks.length || !pathPresent(path)) save(path, book);
    flush(stateDir, path, book);
    // Armed only: the decided records are durable on the tape now; every entry_intent (M2 included) and exit trigger
    // goes to the live executor, which journals each signed bundle before sending it (lookup first, no resend).
    if (live) {
      if (records.length) await live.onRecords(records);
      else await live.tick();
    }
    // Soak observer (W61 B10) runs only after the live executor: metrics never sit ahead of the send path.
    if (onRecords && records.length) {
      try { onRecords(records); } catch { /* observer failure never breaks the runner */ }
    }
    const halted = haltPresent(stateDir);
    const telemetry = probe && !halted ? await probeNetwork(env, fetcher) : {};
    const result = status(book, limits, halted, live ? 'live_armed' : 'shadow', live ? { ...telemetry, ...live.statusFields() } : telemetry);
    if (statusExtra) Object.assign(result, statusExtra); // last committed heartbeat + soak block (W61 B10)
    publishStatus(join(stateDir, 'keeper_status.json'), result);
    return result;
  } finally {
    releaseRunnerLock(fd, lock);
  }
}

// ------------------------------------------------------------------------------------------------------------------
// Low-latency bus session: frames pushed from the relay's in-memory / loopback event bus are decided in memory the
// moment they arrive (no disk read, no fsync on the frame path). Durability is preserved by journaling decided records
// in batches through the SAME crash-safe outbox protocol runOnce uses (checkpoint publishes exact bytes before append,
// append + fsync, checkpoint again), off the hot path, every `flushIntervalMs` or `maxBatchFrames` frames.
// Crash window: at most one unflushed batch; on restart the session resumes after the last journaled bus sequence and
// skips any re-delivered sequence (idempotent). Bus state lives in its own directory and is tagged `source: 'bus'` so it
// can never be confused with (or advanced by) the file-feed runner.
// ------------------------------------------------------------------------------------------------------------------
export const DEFAULT_BUS_DIR = fileURLToPath(new URL('../state/paper/meme_jito_bot/bus/', import.meta.url));
export const BUS_TOPIC_MEME = 'meme_frame';
const LOOPBACK_HOSTS = new Set(['127.0.0.1', '::1', 'localhost']);
// W68 bus push path: reconnect backoff and the silence after which a connection is dropped and re-opened.
export const MEME_BUS_BACKOFF_MS = 250;
export const MEME_BUS_MAX_BACKOFF_MS = 5_000;
export const MEME_BUS_STALE_MS = 5_000;

/**
 * W68: `MEME_JITO_BUS_PORT` (loopback TCP) or `MEME_JITO_BUS_SOCKET` (unix socket) of the relay's event bus
 * (deploy/solana_laserstream_relay.mjs --event-bus-port / --event-bus-socket). Set => bus mode is the default with no CLI
 * flag; both set or a bad port is refused. Empty => null (file-feed poll runner, unchanged).
 */
export function memeBusFromEnv(env = process.env) {
  const portRaw = String(env.MEME_JITO_BUS_PORT ?? '').trim();
  const socketRaw = String(env.MEME_JITO_BUS_SOCKET ?? '').trim();
  if (portRaw && socketRaw) throw new Error('Set only one of MEME_JITO_BUS_PORT or MEME_JITO_BUS_SOCKET');
  if (socketRaw) return { socketPath: resolve(socketRaw) };
  if (!portRaw) return null;
  const port = /^\d{1,5}$/.test(portRaw) ? Number(portRaw) : NaN;
  if (!Number.isSafeInteger(port) || port < 1 || port > 65_535) throw new Error('MEME_JITO_BUS_PORT must be 1-65535');
  return { port };
}
const MAX_BUS_LINE_BYTES = 1_048_576;

export function createMemeBusSession({
  stateDir = DEFAULT_BUS_DIR,
  env = process.env,
  flushIntervalMs = 250,
  maxBatchFrames = 64,
  haltCheckMs = 100,
  onRecord = null,
  nowFn = () => Date.now(),
  live = null,
  statusExtra = null, // W68: () => extra JSON-safe status fields (the bus push-trigger health), never throws into a flush
} = {}) {
  assertDisarmed(env);
  const limits = config(env);
  const busMode = live ? 'bus_live_armed' : 'bus_shadow';
  const extraFields = () => {
    try {
      return typeof statusExtra === 'function' ? statusExtra() ?? {} : {};
    } catch {
      return {};
    }
  };
  const liveFields = () => (live ? live.statusFields() : {});
  if (limits.stakeLamports > 500_000_000n) throw new Error('Stake exceeds 0.5 SOL before confluence');
  if (!Number.isSafeInteger(flushIntervalMs) || flushIntervalMs < 1 || flushIntervalMs > 60_000) {
    throw new RangeError('flushIntervalMs must be 1-60000');
  }
  if (!Number.isSafeInteger(maxBatchFrames) || maxBatchFrames < 1 || maxBatchFrames > 4_096) {
    throw new RangeError('maxBatchFrames must be 1-4096');
  }
  mkdirSync(stateDir, { recursive: true });
  const lock = join(stateDir, 'runner.lock');
  const path = join(stateDir, 'checkpoint.json');
  const lockFd = acquireRunnerLock(lock);
  let book;
  try {
    book = load(stateDir, path);
    if (book.sequence === 0 && book.source === undefined && !pathPresent(path)) {
      book.source = 'bus';
      book.busSeq = 0;
    }
    if (book.source !== 'bus' || !Number.isSafeInteger(book.busSeq) || book.busSeq < 0) {
      throw new Error('Runner state belongs to the file-feed runner');
    }
    flush(stateDir, path, book);
  } catch (error) {
    releaseRunnerLock(lockFd, lock);
    throw error;
  }

  let pending = [];
  let previous = book.sequence;
  let timer = null;
  let closed = false;
  let failure = null; // journal failure: nothing more may be written
  let decisionFailure = null; // decision failure: nothing more may be decided
  let haltCachedAt = -Infinity;
  let haltCached = false;
  const stats = { pushed: 0, decided: 0, duplicatesSkipped: 0, rejected: 0, flushes: 0, journaledRecords: 0, maxDecisionUs: 0 };

  const halted = () => {
    const now = nowFn();
    if (now - haltCachedAt >= haltCheckMs) {
      try {
        haltCached = haltPresent(stateDir);
      } catch {
        haltCached = true; // cannot inspect HALT: fail closed (blocks new entries)
      }
      haltCachedAt = now;
    }
    return haltCached;
  };

  const flushNow = () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    if (failure) throw failure;
    if (!pending.length) return { flushed: 0 };
    const records = pending;
    pending = [];
    try {
      const tapeText = records.map(cleanJson).join('\n') + '\n';
      const eventText = records.map(({ sequence, decision, market, actions, shield }) =>
        cleanJson({ sequence, decision, market, actions, flags: shield.flags })).join('\n') + '\n';
      const rotateAt = book.eventBytes && book.eventBytes + Buffer.byteLength(eventText) > ROTATE_BYTES ? previous : null;
      if (book.markets && Object.keys(book.markets).length) prune(book, book.lastMs);
      book.outbox = { tapeText, eventText, rotateAt };
      save(path, book);
      flush(stateDir, path, book);
      previous = book.sequence;
      stats.flushes += 1;
      stats.journaledRecords += records.length;
      publishStatus(join(stateDir, 'keeper_status.json'), { ...status(book, limits, halted(), busMode, liveFields()), ...extraFields() });
      return { flushed: records.length };
    } catch (error) {
      failure = error instanceof Error ? error : new Error('Bus journal flush failed');
      throw failure;
    }
  };

  const schedule = () => {
    if (closed || timer) return;
    timer = setTimeout(() => {
      timer = null;
      try {
        flushNow();
      } catch {
        /* recorded in `failure`; the next push or close() surfaces it */
      }
    }, flushIntervalMs);
    timer.unref?.();
  };

  return {
    stateDir,
    /** Decide one bus frame now. `seq` is the bus sequence (strictly increasing; re-delivered sequences are skipped). */
    push(seq, frameOrLine) {
      if (closed) throw new Error('Bus session closed');
      if (failure) throw failure;
      if (decisionFailure) throw decisionFailure;
      if (!Number.isSafeInteger(seq) || seq < 1) throw new Error('Bus sequence must be a positive safe integer');
      stats.pushed += 1;
      if (seq <= book.busSeq) {
        stats.duplicatesSkipped += 1;
        return { accepted: false, duplicate: true, record: null };
      }
      const started = process.hrtime.bigint();
      // A malformed frame or a decision error (regressed watermark, invalid observation) stops the session fail-closed,
      // exactly as runOnce stops on the same frame; the bus sequence does not advance past it.
      let record;
      try {
        let frame;
        try {
          frame = typeof frameOrLine === 'string' ? parseFeedJson(frameOrLine) : frameOrLine;
        } catch {
          throw new Error('Malformed or inexact decoded feed JSON');
        }
        if (!frame || typeof frame !== 'object') throw new Error('Malformed or inexact decoded feed JSON');
        record = tick(book, frame, limits, halted());
      } catch (error) {
        stats.rejected += 1;
        decisionFailure = error instanceof Error ? error : new Error('Bus decision failed');
        throw decisionFailure;
      }
      book.busSeq = seq;
      const elapsedUs = Number(process.hrtime.bigint() - started) / 1000;
      if (elapsedUs > stats.maxDecisionUs) stats.maxDecisionUs = elapsedUs;
      let out = null;
      if (record) {
        out = { sequence: ++book.sequence, ...record };
        pending.push(out);
        stats.decided += 1;
        // Armed only: decided in memory, executed at once (an M2 snipe cannot wait for the batch flush). A crash before
        // the flush re-decides the frame on restart; the live journal's intent lookup keeps that from sending twice.
        if (live) {
          try {
            live.enqueue([out]);
          } catch {
            /* the live executor records its own failures */
          }
        }
        if (typeof onRecord === 'function') {
          try {
            onRecord(out);
          } catch {
            /* observer failure never breaks the session */
          }
        }
      }
      if (pending.length >= maxBatchFrames) flushNow();
      else if (pending.length) schedule();
      return { accepted: true, duplicate: false, record: out, decisionUs: elapsedUs };
    },
    flush: flushNow,
    get busSeq() {
      return book.busSeq;
    },
    status() {
      return {
        ...status(book, limits, halted(), busMode, liveFields()),
        busSeq: book.busSeq,
        pendingRecords: pending.length,
        bus: { ...stats },
        nativeShield: nativeShieldStatus(),
        ...extraFields(),
      };
    },
    close() {
      if (closed) return this.status();
      let result;
      try {
        flushNow();
        result = this.status();
      } finally {
        closed = true;
        if (timer) clearTimeout(timer);
        timer = null;
        releaseRunnerLock(lockFd, lock);
      }
      return result;
    },
  };
}

/**
 * Connects a bus session to the relay's loopback NDJSON event bus (`deploy/solana_laserstream_relay.mjs --event-bus-port /
 * --event-bus-socket`). Loopback only: any non-loopback host is refused before a socket opens. Each line is
 * `{"seq":N,"topic":"meme_frame","line":"<exact feed JSON>"}`; other topics are ignored. Resolves when the connection closes.
 */
export function connectMemeBus(session, { port = null, host = '127.0.0.1', socketPath = null, connectImpl = net.connect, signal = null, onBusEvent = null } = {}) {
  if (socketPath === null && !LOOPBACK_HOSTS.has(String(host))) {
    return Promise.reject(new Error('Meme bus host must be loopback'));
  }
  if (socketPath === null && (!Number.isSafeInteger(port) || port < 1 || port > 65_535)) {
    return Promise.reject(new Error('Meme bus port must be 1-65535'));
  }
  if (signal?.aborted) {
    return Promise.resolve();
  }
  return new Promise((resolveDone, rejectDone) => {
    const socket = socketPath !== null ? connectImpl({ path: socketPath }) : connectImpl({ port, host });
    let buffer = '';
    let failed = null;
    let sessionFailed = false; // a decision / journal failure: fail closed, never reconnect past it
    let aborted = false;
    const onAbort = () => {
      aborted = true;
      socket.destroy();
    };
    signal?.addEventListener('abort', onAbort, { once: true });
    socket.setEncoding?.('utf8');
    socket.on('data', (chunk) => {
      if (failed || aborted) return;
      buffer += chunk;
      if (buffer.length > MAX_BUS_LINE_BYTES && !buffer.includes('\n')) {
        failed = new Error('Meme bus line exceeds byte limit');
        socket.destroy();
        return;
      }
      let newline = buffer.indexOf('\n');
      while (newline >= 0) {
        const raw = buffer.slice(0, newline);
        buffer = buffer.slice(newline + 1);
        newline = buffer.indexOf('\n');
        if (!raw.trim()) continue;
        let msg;
        try {
          msg = JSON.parse(raw);
        } catch {
          continue;
        }
        // W68: every topic (heartbeats included) proves the bus live and keeps its sequence contiguity observable.
        if (typeof onBusEvent === 'function') {
          try { onBusEvent({ seq: msg?.seq, topic: msg?.topic }); } catch { /* observer never breaks the bus */ }
        }
        if (msg?.topic !== BUS_TOPIC_MEME || typeof msg.line !== 'string') continue;
        try {
          session.push(msg.seq, msg.line);
        } catch (error) {
          failed = error;
          sessionFailed = true;
          socket.destroy();
          return;
        }
      }
    });
    socket.once('error', (error) => {
      if (!aborted) failed ??= error;
    });
    socket.once('close', () => {
      signal?.removeEventListener('abort', onAbort);
      if (failed && !aborted) {
        const stopped = new Error('Meme bus stopped: ' + scrubSecrets(failed.message ?? 'error'));
        stopped.sessionFailure = sessionFailed;
        rejectDone(stopped);
      } else {
        resolveDone();
      }
    });
  });
}

function argumentsFor(args) {
  const options = { pollMs: 25 };
  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === '--once') options.once = true;
    else if (arg === '--sample') options.sample = true;
    else if (['--poll-ms', '--state-dir', '--bus-port', '--bus-socket', '--flush-ms', '--batch'].includes(arg)) {
      const value = args[++i];
      if (!value || value.startsWith('--')) throw new Error('Missing runner option value');
      if (arg === '--poll-ms') {
        options.pollMs = counter(value, 'poll interval');
        if (options.pollMs < 1 || options.pollMs > 60_000) throw new Error('Poll interval must be 1–60000 ms');
      } else if (arg === '--bus-port') {
        options.busPort = counter(value, 'bus port');
        if (options.busPort < 1 || options.busPort > 65_535) throw new Error('Bus port must be 1–65535');
      } else if (arg === '--bus-socket') options.busSocket = resolve(value);
      else if (arg === '--flush-ms') {
        options.flushMs = counter(value, 'flush interval');
        if (options.flushMs < 1 || options.flushMs > 60_000) throw new Error('Flush interval must be 1–60000 ms');
      } else if (arg === '--batch') {
        options.batch = counter(value, 'batch size');
        if (options.batch < 1 || options.batch > 4_096) throw new Error('Batch size must be 1–4096');
      } else options.stateDir = resolve(value);
    } else throw new Error('Unknown runner option');
  }
  if (options.busPort !== undefined && options.busSocket !== undefined) throw new Error('Use one of --bus-port or --bus-socket');
  if ((options.busPort !== undefined || options.busSocket !== undefined) && (options.once || options.sample)) {
    throw new Error('Bus mode cannot be combined with --once or --sample');
  }
  return options;
}

export async function main(args, { env = process.env, log = console.log, signals = process, deps = {} } = {}) {
  const print = (message) => log(scrubSecrets(message));
  // Arm check first, before any I/O: "0"/unset = disarmed shadow runner (unchanged), "1" = armed live, anything else
  // exits 2. Armed, the decision code still runs with a keyless, disarmed environment (`runEnv`).
  let armed = false;
  try {
    armed = readLiveArmFlag(env, MEME_ARMED_KEY);
    if (!armed) assertDisarmed(env);
  } catch (error) {
    print(error.message);
    return 2;
  }
  const runEnv = armed ? deriveScannerEnv(env) : env;
  let live = null;
  let liveTimer = null;
  let stopping = false;
  let wakeSleep = null;
  let busAbort = null;
  const onStop = () => {
    stopping = true;
    busAbort?.abort();
    const wake = wakeSleep;
    wakeSleep = null;
    if (wake) wake();
  };
  const detachSignals = () => {
    if (typeof signals?.off === 'function') {
      signals.off('SIGTERM', onStop);
      signals.off('SIGINT', onStop);
    } else if (typeof signals?.removeListener === 'function') {
      signals.removeListener('SIGTERM', onStop);
      signals.removeListener('SIGINT', onStop);
    }
  };
  if (typeof signals?.once === 'function') {
    signals.once('SIGTERM', onStop);
    signals.once('SIGINT', onStop);
  }
  try {
    const parsed = argumentsFor(args);
    const { pollMs, once, sample, stateDir = runEnv.APEX_FLEET_STATE_DIR, flushMs, batch } = parsed;
    // W68 push-by-default: a relay bus configured in the environment is used without a CLI flag (CLI flags still win).
    const envBus = parsed.busPort === undefined && parsed.busSocket === undefined && !once && !sample ? memeBusFromEnv(env) : null;
    const busPort = parsed.busPort ?? envBus?.port;
    const busSocket = parsed.busSocket ?? envBus?.socketPath;
    const busMode = busPort !== undefined || busSocket !== undefined;
    if (armed) {
      if (sample) {
        print(`${MEME_ARMED_KEY}=1 refuses the offline --sample mode (disarm with ${MEME_ARMED_KEY}=0)`);
        return 2;
      }
      const liveDir = stateDir ?? (busMode ? DEFAULT_BUS_DIR : DEFAULT_DIR);
      try {
        live = await (deps.createRuntime ?? createMemeLiveRuntime)({
          env,
          stateDir: liveDir,
          limits: config(runEnv),
          fetchImpl: deps.fetchImpl ?? globalThis.fetch,
          nowFn: deps.nowFn,
          signerLockDir: deps.signerLockDir,
          haltPaths: deps.haltPaths ?? [...new Set([...defaultHaltPaths({ stateDir: liveDir }), join(DEFAULT_DIR, 'HALT')])],
          swapProvider: deps.swapProvider ?? null,
          requireMainnetGenesis: deps.requireMainnetGenesis ?? true,
          onEvent: (type, payload) => log(cleanJson({ event: type, ...payload })),
        });
      } catch (error) {
        const problems = Array.isArray(error?.problems) ? error.problems : [error?.message ?? 'refused'];
        print(`ARMED PREFLIGHT REFUSED (${MEME_ARMED_KEY}=1): ${problems.join('; ')}`);
        return 2;
      }
      live.start();
      await loadNativeShieldKernel({ env: runEnv }).catch(() => null);
    }
    if (busMode) {
      // Low-latency bus mode: decisions in memory per frame, journal in batches (see createMemeBusSession).
      await loadNativeShieldKernel({ env: runEnv });
      // W68: the bus's own health (any topic proves it live; a sequence jump inside one connection is a counted gap; the
      // relay keeps no replay, so frames missed across a reconnect are counted as reconnects, never re-decided).
      const nowFn = deps.nowFn ?? Date.now;
      const busGate = createPushHeadGate({ label: 'relay_event_bus', unit: 'bus_seq', expectedIntervalMs: 400, staleAfterMs: MEME_BUS_STALE_MS, now: nowFn });
      const busHealth = createPushTriggerSet({ gates: [busGate], coversAllChains: true, pollMs: null, now: nowFn });
      let busReconnects = 0;
      const pushTrigger = () => {
        const h = busHealth.health();
        return { ...h, mode: h.healthy ? 'push' : 'reconnecting', reconnects: busReconnects, pollFallback: 'none (bus book is not the file-feed book)' };
      };
      const session = createMemeBusSession({
        stateDir: stateDir ?? DEFAULT_BUS_DIR, env: runEnv, flushIntervalMs: flushMs ?? 250, maxBatchFrames: batch ?? 64, live,
        statusExtra: () => ({ pushTrigger: pushTrigger() }),
      });
      if (live) {
        liveTimer = setInterval(() => {
          live.tick().catch((error) => print('Meme Jito live tick error. ' + error.message));
        }, 500);
        liveTimer.unref?.();
      }
      busAbort = new AbortController();
      if (stopping) busAbort.abort();
      const stop = () => {
        try {
          print(cleanJson(session.close()));
        } catch (error) {
          print('Meme Jito bus session stopped. ' + error.message);
        }
      };
      // W68: reconnect with backoff (250 ms doubling to 5 s; reset after a connection that lived 10 s) on a socket close,
      // a socket error or a silent bus (no line for MEME_BUS_STALE_MS). A decision / journal failure is NOT retried:
      // it stops the session fail-closed exactly as before.
      let backoffMs = MEME_BUS_BACKOFF_MS;
      try {
        while (!stopping) {
          const conn = new AbortController();
          const onStopAbort = () => conn.abort();
          busAbort.signal.addEventListener('abort', onStopAbort, { once: true });
          const connectedAt = nowFn();
          let lastLineAt = connectedAt;
          busGate.resetSequence();
          const staleTimer = setInterval(() => {
            if (nowFn() - lastLineAt > MEME_BUS_STALE_MS) conn.abort();
          }, 1_000);
          staleTimer.unref?.();
          try {
            await (deps.connectBus ?? connectMemeBus)(session, {
              ...(busSocket !== undefined ? { socketPath: busSocket } : { port: busPort }),
              signal: conn.signal,
              onBusEvent: ({ seq }) => {
                lastLineAt = nowFn();
                busGate.offer({ seq }, { trigger: false });
              },
            });
          } catch (error) {
            if (error?.sessionFailure !== false) throw error;
            print('Meme Jito bus disconnected; reconnecting. ' + error.message);
          } finally {
            clearInterval(staleTimer);
            busAbort.signal.removeEventListener('abort', onStopAbort);
          }
          if (stopping) break;
          busReconnects += 1;
          if (nowFn() - connectedAt >= 10_000) backoffMs = MEME_BUS_BACKOFF_MS;
          await new Promise((resolveWake) => {
            const timer = setTimeout(() => {
              if (wakeSleep === finish) wakeSleep = null;
              resolveWake();
            }, backoffMs);
            const finish = () => {
              clearTimeout(timer);
              resolveWake();
            };
            wakeSleep = finish;
          });
          backoffMs = Math.min(MEME_BUS_MAX_BACKOFF_MS, backoffMs * 2);
        }
      } finally {
        stop();
      }
      return 0;
    }
    let probe = true;
    let lastSequence = null;
    // W61 B10: soak totals + main-loop heartbeat. `heartbeat_ms` is the last loop iteration (not the write time); the
    // block is committed only after its own throttled atomic write succeeds, so a failed heartbeat write is counted,
    // never raised, and never makes the on-change write below differ from disk. Liveness is NOT persisted: the reader
    // judges it as (its own now - heartbeat_ms) against its threshold (beat and write share one nowMs here, so any
    // writer-side flag would always read true).
    const soak = new SoakMetrics({ snapshotMinMs: 0 });
    const heartbeat = createLoopHeartbeat({ maxLoopGapMs: Math.max(60_000, pollMs * 4) });
    const heartbeatWriter = createThrottledJsonWriter({
      filePath: join(stateDir ?? DEFAULT_DIR, 'keeper_status.json'),
      minIntervalMs: deps.heartbeatMs ?? MEME_HEARTBEAT_MS,
      nowFn: deps.nowFn ?? Date.now,
      serialize: (value) => jsonExact(value) + '\n',
    });
    let statusExtra = null;
    do {
      if (stopping) break;
      const cycleStartNs = process.hrtime.bigint();
      let entries = 0;
      const countEntries = (records) => {
        entries += records.filter((row) => row.actions?.some((action) => action.kind === 'entry_intent')).length;
      };
      const result = await runOnce({
        stateDir, sample, env: runEnv, probe, live, statusExtra: sample ? null : statusExtra, onRecords: countEntries,
      });
      if (!sample) {
        const rpcOk = !probe ? null : result.rpcSlot !== undefined ? true : result.rpcStatus === 'unavailable' ? false : null;
        soak.recordCycle({ latencyMs: elapsedMs(cycleStartNs), opportunities: entries, rpcOk, errors: rpcOk === false ? ['RPC_PROBE_UNAVAILABLE'] : [] });
        const nowMs = (deps.nowFn ?? Date.now)();
        heartbeat.beat(nowMs);
        if (heartbeatWriter.due(nowMs)) {
          const writer = heartbeatWriter.stats();
          const next = {
            ...heartbeat.block(nowMs),
            heartbeatWriter: { writesTotal: writer.writesTotal, failuresTotal: writer.failuresTotal },
            soakMetrics: soak.snapshot({ force: true }),
          };
          if (heartbeatWriter.write({ ...result, ...next }).written) statusExtra = next;
        }
      }
      if (result.sequence !== lastSequence || once || sample) print(cleanJson(result));
      probe = false;
      lastSequence = result.sequence;
      if (once || sample || stopping) break;
      await new Promise((resolveWake) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          if (wakeSleep === finish) wakeSleep = null;
          resolveWake();
        };
        wakeSleep = finish;
        const timer = setTimeout(finish, pollMs);
      });
    } while (!stopping);
    return 0;
  } catch (error) {
    print('Meme Jito runner stopped. ' + error.message);
    return 1;
  } finally {
    if (liveTimer) clearInterval(liveTimer);
    if (live) {
      await live.idle().catch(() => null);
      live.release();
    }
    detachSignals();
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = await main(process.argv.slice(2));
}
