/**
 * W69 round 2 (Lane B) — Gemini cross-vendor review F1–F4 of PR #803, each as the reviewer's own repro:
 *   F1 small-position full liquidation (klend `min_full_liquidation_value_threshold`, liquidation_operations.rs),
 *   F2 reserve / Clock read older than an obligation batch, F3 tail obligations starved by index refreshes,
 *   F4 encoder-less feed rows crowding live candidates out of the K armed slots.
 * Real mainnet fixture bytes, mocked transport; no network, no key, no send.
 */

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import * as S from "../../sol_live_tx_signer.mjs";
import * as X from "../../sol_live_executor.mjs";
import { evaluateLendingLiquidation } from "../../lending_liq_scanner.mjs";
import { SAMPLE_LST_CLMM_OPPORTUNITIES } from "../../lst_clmm_scanner.mjs";
import { loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";
import { base58Encode, decodeClock } from "../../live_pool_snapshot_writer.mjs";

const FIX = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), "../fixtures/klend_mainnet_obligation_snapshot.json"), "utf8"));
const MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const CLOCK = "SysvarC1ock11111111111111111111111111111111";
const COLL = "febGYTnFX4GbSGoFHFeJXUHgNaK53fB23uDins9Jp1E"; // WETH (Wormhole, 8 decimals) reserve
const DEBT = "ESCkPWKHmgNE7Msf77n9yzqJd5kQVWWGy3o5Mgxhvavp"; // USDG (6 decimals) reserve
const OBL = FIX.obligation.address;
const SLOT = BigInt(FIX.slot);
const ONE = 1n << 60n;
// The captured collateral reserve carries klend's `stale` flag (LastUpdate byte 24, set by mark_stale after its last user op);
// the evaluator refuses that (RESERVE_STALE, own test). These fixtures model the same bytes right after a refresh_reserve.
const refreshed = (a) => {
  if (a.data.length === 8624) a.data[24] = 0;
  return a;
};
const acc = (a) => refreshed({ owner: a.owner, data: Buffer.from(a.data, "base64") });
const raw = new Map(FIX.accounts.map((a) => [a.address, acc(a)]));
const pk = (seed) => base58Encode(crypto.createHash("sha256").update(seed).digest());
const u128At = (b, o) => b.readBigUInt64LE(o) | (b.readBigUInt64LE(o + 8) << 64n);
const setU128 = (b, o, v) => {
  b.writeBigUInt64LE(v & ((1n << 64n) - 1n), o);
  b.writeBigUInt64LE(v >> 64n, o + 8);
};
function scaledObligation(num, den) {
  const a = acc(FIX.obligation);
  setU128(a.data, 1208 + 88, (u128At(a.data, 1208 + 88) * num) / den);
  return a;
}
const fresh = () => new Map([...raw].map(([k, v]) => [k, { owner: v.owner, data: Buffer.from(v.data) }]));
const decodedMarket = () => K.decodeKlendLendingMarket(raw.get(MARKET));
const clockTs = () => decodeClock(raw.get(CLOCK)).unixTimestamp;
function tmp(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-klend-r2-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/**
 * Synthetic obligation over the real (decoded) reserves with exact USD values: each deposit is `usd` of a reserve whose price
 * is `pricePerToken` USD (collateral supply 0 -> 1 cToken = 1 token), each borrow is `usd` of a $1.00 6-decimal stable.
 */
function synth({ deposits, borrow, borrowFactorPct = null, maxBonusBps = null }) {
  const reserves = new Map();
  const base = K.decodeKlendReserve(raw.get(COLL));
  const obligation = { lendingMarket: MARKET, owner: pk("owner"), elevationGroup: 0, hasDebt: 1, referrer: "11111111111111111111111111111111", deposits: [], borrows: [] };
  deposits.forEach(({ key, amount, priceSf }) => {
    reserves.set(key, { ...base, collateralSupply: 0n, marketPriceSf: priceSf, ...(maxBonusBps ? { maxLiquidationBonusBps: maxBonusBps } : {}) });
    obligation.deposits.push({ reserve: key, depositedAmount: amount });
  });
  const debt = K.decodeKlendReserve(raw.get(DEBT));
  reserves.set(DEBT, { ...debt, marketPriceSf: ONE, cumulativeBorrowRateBsf: ONE, ...(borrowFactorPct ? { borrowFactorPct } : {}), ...(maxBonusBps ? { maxLiquidationBonusBps: maxBonusBps } : {}) });
  obligation.borrows.push({ reserve: DEBT, cumulativeBorrowRateBsf: ONE, borrowedAmountSf: borrow << 60n });
  return { obligation, reserves };
}
const evalSynth = (s, market = decodedMarket()) =>
  K.evaluateKlendObligation({ address: pk("small-obligation"), ...s, market, clockUnixTs: clockTs(), obligationSlot: SLOT, reserveSlot: SLOT });

// ======================================================================================== F1

test("F1: the market's min_full_liquidation_value_threshold (u64 @128) decodes from the live bytes as $2", () => {
  const m = decodedMarket();
  assert.equal(raw.get(MARKET).data.readBigUInt64LE(128), 2n);
  assert.equal(m.minFullLiquidationUsd, 2n);
  assert.equal(m.maxLiquidatableUsdAtOnce, 2_500_000n);
});

test("F1 repro A: $1.90 USDG debt vs $2.15 WETH must be repaid in FULL (1_900_000 micros), not the 10% close factor", () => {
  // 0.001 WETH at $2150 = $2.15 exactly; 1.90 USDG at $1.00.
  const s = synth({ deposits: [{ key: COLL, amount: 100_000n, priceSf: 2_150n * ONE }], borrow: 1_900_000n });
  const row = evalSynth(s);
  assert.equal(row.liquidatable, true);
  assert.equal(row.deposited, (215n * ONE) / 100n);
  assert.equal(row.debt, (190n * ONE) / 100n);
  assert.equal(row.maxRepayUsdMicros, 1_900_000n, "klend reverts RepayTooSmallForFullLiquidation on any smaller repay");
  assert.equal(row.fullLiquidation, true);
  // The scanner plan repays the full debt (its own collateral cap 2.15 / (1 + bonus) is above 1.90).
  const plan = evaluateLendingLiquidation(row, { currentSlot: SLOT });
  assert.equal(plan.reason, "OK", plan.detail);
  // Above the threshold the close factor still applies: $2.00 + 1 micro-dollar of the same debt stays partial.
  const big = evalSynth(synth({ deposits: [{ key: COLL, amount: 110_000n, priceSf: 2_150n * ONE }], borrow: 2_100_000n }));
  assert.equal(big.fullLiquidation, false);
  assert.ok(big.maxRepayUsdMicros <= 210_000n);
});

test("F1 repro B: $1.50 + $1.50 split collateral vs a $1.90 borrow at 150% borrow factor is refused (full repay > one deposit)", () => {
  // Deposits a hair under $1.50 each (floor rounding as on chain), 1000 bp max bonus on both reserves.
  const priceSf = 1_500n * ONE - 1n;
  const s = synth({ deposits: [{ key: COLL, amount: 100_000n, priceSf }, { key: pk("weth-reserve-2"), amount: 100_000n, priceSf }], borrow: 1_900_000n, borrowFactorPct: 150n, maxBonusBps: 1_000 });
  // Pre-W69r2 this emitted { liquidatable: true, maxRepayUsdMicros: ~1_363_63x }: on chain the bot must repay $1.90 in full and
  // can seize at most the chosen $1.50 deposit, a loss.
  let out;
  try {
    out = evalSynth(s);
  } catch (err) {
    out = err;
  }
  assert.ok(out instanceof K.KlendFeedRefusal, `emitted liquidatable=${out.liquidatable} maxRepayUsdMicros=${out.maxRepayUsdMicros}`);
  assert.equal(out.code, "FULL_LIQUIDATION_COLLATERAL_SHORTFALL");
});

test("F1: a full liquidation above max_liquidatable_debt_market_value_at_once refuses fail-closed", () => {
  const s = synth({ deposits: [{ key: COLL, amount: 100_000n, priceSf: 2_150n * ONE }], borrow: 1_900_000n });
  assert.throws(() => evalSynth(s, { ...decodedMarket(), maxLiquidatableUsdAtOnce: 1n }), { code: "FULL_LIQUIDATION_ABOVE_MAX_AT_ONCE" });
  const { minFullLiquidationUsd: _drop, ...noField } = decodedMarket();
  assert.throws(() => evalSynth(s, noField), { code: "MARKET_FIELD_MISSING" });
});

// ======================================================================================== F2 / F3 transport

/** Mock JSON-RPC: `keys()` is the index, `slotOf(callNo, method, params)` the context slot; every call is recorded. */
function slotRpc({ keys, accounts, slotOf = () => SLOT }) {
  const calls = [];
  return {
    calls,
    async call(method, params) {
      const n = calls.length;
      calls.push({ method, params });
      const ctx = { slot: Number(slotOf(n, method, params)) };
      const enc = (a) => (a ? { owner: a.owner, data: [a.data.toString("base64"), "base64"] } : null);
      if (method === "getProgramAccounts") return { context: ctx, value: keys().map((pubkey) => ({ pubkey })) };
      if (method === "getMultipleAccounts") return { context: ctx, value: params[0].map((k) => enc(accounts.get(k) ?? accounts.get("*"))) };
      throw new Error(`unexpected ${method}`);
    },
  };
}

// ======================================================================================== F2

test("F2 repro: obligation chunk 1 at S, chunk 2 at S+100, reserves + Clock at S -> STALE_SLOT (was ok:true)", async () => {
  const keys = Array.from({ length: 150 }, (_, i) => pk(`f2-${i}`));
  const accounts = fresh();
  accounts.set("*", scaledObligation(130n, 100n));
  // calls: 0 index @S, 1 chunk-1 @S, 2 chunk-2 @S+100, 3 reserves+Clock @S (an RPC that ignored minContextSlot)
  const rpc = slotRpc({ keys: () => keys, accounts, slotOf: (n) => (n === 2 ? SLOT + 100n : SLOT) });
  const feed = K.createKlendLiquidationFeed({ rpc, maxObligations: 150 });
  const out = await feed.scan({ headSlot: SLOT }).catch((err) => err);
  assert.equal(out.code, "STALE_SLOT", `returned ok=${out.ok} liquidatable=${out.obligations?.length}`);
  assert.match(out.message, /older than an obligation read/);
  // The reserves read asked for the NEWEST obligation batch's slot.
  assert.equal(rpc.calls[3].params[1].minContextSlot, Number(SLOT + 100n));
});

test("F2: per-row slot order, and the Clock sysvar must not be newer than or far behind its own read", async () => {
  const oneKey = [OBL];
  const mk = (mutate = () => {}, slotOf = () => SLOT) => {
    const accounts = fresh();
    accounts.set(OBL, scaledObligation(130n, 100n));
    mutate(accounts);
    return K.createKlendLiquidationFeed({ rpc: slotRpc({ keys: () => oneKey, accounts, slotOf }) });
  };
  const ok = await mk().scan({ headSlot: SLOT });
  assert.equal(ok.ok, true);
  assert.equal(ok.obligations.length, 1);
  // Clock at S+1 inside a read at S: newer than the read itself.
  await assert.rejects(mk((m) => m.get(CLOCK).data.writeBigUInt64LE(SLOT + 1n, 0)).scan({ headSlot: SLOT }), (e) => e.code === "STALE_SLOT" && /clock/.test(e.message));
  // Clock 11 slots behind the read (maxSlotSpread 10).
  await assert.rejects(mk((m) => m.get(CLOCK).data.writeBigUInt64LE(SLOT - 11n, 0)).scan({ headSlot: SLOT }), { code: "STALE_SLOT" });
  // Reserves 11 slots after the obligation: that row is refused, the cycle stays ok.
  const late = await mk((m) => m.get(CLOCK).data.writeBigUInt64LE(SLOT + 11n, 0), (n) => (n === 2 ? SLOT + 11n : SLOT)).scan({ headSlot: SLOT + 11n });
  assert.equal(late.ok, true);
  assert.equal(late.obligations.length, 0);
  assert.deepEqual(late.stats.refused, { STALE_SLOT: 1 });
});

// ======================================================================================== F3

test("F3 repro: 1,000 obligations, window 100, index refresh every 5 s, 1 s per cycle -> all 1,000 visited in 10 cycles (was 500)", async () => {
  const all = Array.from({ length: 1_000 }, (_, i) => pk(`f3-${i}`));
  const accounts = fresh();
  accounts.set("*", acc(FIX.obligation)); // healthy: decode + evaluate only
  const visitIn10 = async (keys) => {
    const rpc = slotRpc({ keys, accounts });
    let now = 0;
    const feed = K.createKlendLiquidationFeed({ rpc, maxObligations: 100, indexRefreshMs: 5_000, nowFn: () => now });
    const visited = new Set();
    for (let cycle = 0; cycle < Math.ceil(all.length / 100); cycle++) {
      const before = rpc.calls.length;
      const out = await feed.scan({ headSlot: SLOT });
      assert.equal(out.ok, true);
      assert.equal(out.stats.fetched, 100);
      for (const c of rpc.calls.slice(before)) if (c.method === "getMultipleAccounts" && c.params[0][0] !== MARKET) c.params[0].forEach((k) => visited.add(k));
      now += 1_000;
    }
    assert.equal(rpc.calls.filter((c) => c.method === "getProgramAccounts").length, 2, "the index refreshed mid-pass");
    return visited.size;
  };
  // The RPC returns the same order on every refresh (Gemini's repro: 500 / 1000 before round 2) ...
  assert.equal(await visitIn10(() => all), 1_000);
  // ... or a different order on every refresh.
  let seed = 7;
  const shuffled = () => {
    // The RPC returns the index in a different order on every refresh.
    const a = all.slice();
    for (let i = a.length - 1; i > 0; i--) {
      seed = (seed * 1_103_515_245 + 12_345) % 2_147_483_648;
      const j = seed % (i + 1);
      [a[i], a[j]] = [a[j], a[i]];
    }
    return a;
  };
  assert.equal(await visitIn10(shuffled), 1_000);
});

test("F3: a refresh that drops the next key resumes at the next greater key; growth and wrap keep going", async () => {
  const keys = Array.from({ length: 30 }, (_, i) => pk(`f3b-${i}`)).sort();
  let index = keys.slice();
  const accounts = fresh();
  accounts.set("*", acc(FIX.obligation));
  const rpc = slotRpc({ keys: () => index, accounts });
  let now = 0;
  const feed = K.createKlendLiquidationFeed({ rpc, maxObligations: 10, indexRefreshMs: 1, nowFn: () => now });
  const windowOf = () => rpc.calls.filter((c) => c.method === "getMultipleAccounts" && c.params[0][0] !== MARKET).at(-1).params[0];
  await feed.scan({ headSlot: SLOT });
  assert.deepEqual(windowOf(), keys.slice(0, 10));
  index = keys.filter((k) => k !== keys[10]); // the key we would resume at closed
  now += 10;
  await feed.scan({ headSlot: SLOT });
  assert.deepEqual(windowOf(), keys.slice(11, 21));
  index = [...keys, pk("f3b-new")].sort();
  now += 10;
  await feed.scan({ headSlot: SLOT });
  const pos = index.indexOf(keys[21]);
  assert.deepEqual(windowOf(), Array.from({ length: 10 }, (_, i) => index[(pos + i) % index.length]));
});

// ======================================================================================== F4

/** Fake armed runtime: a lending row with no execution block is refused exactly as sol_live_executor does today. */
function fakeLive() {
  const calls = [];
  return {
    calls,
    async runCycle({ candidates = [] }) {
      calls.push(candidates.map((c) => c.opportunityId ?? c.obligationId));
      if (!candidates.length) return { candidates: 0, submitted: 0, results: [], reconciled: { checked: 0 } };
      const c = candidates[0];
      const exec = X.resolveSolExecution(c, { cfg: { minProfitLamports: 50_000n, flashFeeBps: "0" } });
      const row = c.kind === "SOL_LENDING_LIQUIDATION" && !exec.ok
        ? { status: "SKIPPED", stage: "resolve", reason: exec.reason }
        : { status: "SENT", stage: "send", reason: "OK" };
      return { candidates: 1, submitted: row.status === "SENT" ? 1 : 0, results: [{ id: c.opportunityId ?? c.obligationId, txSignature: null, ...row }], reconciled: { checked: 0 } };
    },
    statusFields() {
      return { mode: "LIVE_ARMED_ATOMIC", liveArmed: true, liveBroadcastCapable: true, broadcastsAttempted: 0, live: { fake: true } };
    },
  };
}
const headClient = () => ({
  redactedUrls: ["https://rpc.example.invalid/"],
  fetchChainHead: async () => ({ slot: SLOT, blockHeight: 1n, blockhash: "11111111111111111111111111111111", lastValidBlockHeight: 2n, recentFeeSamples: 1, p50MicroLamportsPerCu: 1_000n, p75MicroLamportsPerCu: 1_000n }),
});
/** The sample JitoSOL discount arb, re-slotted to the fixture head and sized so it ranks BELOW every feed liquidation. */
const smallLstArb = () => ({ ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], opportunityId: "lst-live-arb", borrowSolLamports: 1_000_000_000n, sanctumSlot: SLOT - 2n, dexSlot: SLOT - 1n, currentSlot: SLOT });
function feedOf(n) {
  const keys = Array.from({ length: n }, (_, i) => pk(`f4-${i}`));
  const accounts = fresh();
  accounts.set("*", scaledObligation(130n, 100n));
  return K.createKlendLiquidationFeed({ rpc: slotRpc({ keys: () => keys, accounts }) });
}

test("F4 repro: 5 feed liquidations + 1 executable LST arb -> the arb is submitted (was 0 submitted, CANDIDATES_EXHAUSTED)", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  assert.equal(cfg.maxCandidatesPerCycle ?? 5, 5);
  const live = fakeLive();
  const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), liquidationFeed: feedOf(5), lstOpportunities: [smallLstArb()], obligations: [], live });
  // Precondition of the repro: all five liquidations rank above the arb by net profit.
  assert.equal(res.lendingSummary.executableCount, 5);
  assert.equal(res.lstSummary.executableCount, 1);
  const lstNet = res.lstSummary.best.netProfitLamports;
  for (const r of res.lendingSummary.results) assert.ok(r.netProfitLamports > lstNet, "feed rows outrank the arb");
  // Fixed: the arb reaches the executor and is sent; no K slot went to an encoder-less liquidation.
  assert.equal(res.liveCycle.submitted, 1, `submitted=${res.liveCycle.submitted} stopReason=${res.liveCycle.stopReason} attempted=${res.liveCycle.attempted}`);
  assert.deepEqual(live.calls, [["lst-live-arb"]]);
  assert.equal(res.liveCycle.sends, 1);
  // Shadow telemetry keeps the five liquidations (lendingSummary + keeper_status) and says why they were not live.
  const eng = res.status.engines.lendingLiquidations;
  assert.equal(eng.executableCount, 5);
  assert.equal(eng.liveExcludedNoEncoderCount, 5);
  assert.equal(eng.kaminoLiveFeed.stats.liquidatable, 5);
});

test("F4: a lending row WITH a resolved execution block still competes for a live slot; the executor still refuses feed rows", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const live = fakeLive();
  const row = K.evaluateKlendObligation({ address: OBL, obligation: K.decodeKlendObligation(scaledObligation(130n, 100n)), reserves: new Map([COLL, DEBT].map((k) => [k, K.decodeKlendReserve(raw.get(k))])), market: decodedMarket(), clockUnixTs: clockTs(), obligationSlot: SLOT, reserveSlot: SLOT });
  const withExec = { ...row, execution: { flashProvider: "marginfi" } };
  await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), obligations: [withExec], lstOpportunities: [smallLstArb()], live });
  assert.deepEqual(live.calls[0], [OBL], "an explicit execution block is not filtered");
  const plan = evaluateLendingLiquidation(row, { currentSlot: SLOT });
  assert.equal(X.resolveSolExecution(plan, { cfg: { minProfitLamports: 50_000n, flashFeeBps: "0" } }).reason, "EXECUTION_UNRESOLVED: NO_VERIFIED_ENCODER");
  // MarginFi stays refused at the executor.
  assert.match(X.resolveSolExecution({ ...plan, execution: { flashProvider: "marginfi" } }, { cfg: { minProfitLamports: 50_000n, flashFeeBps: "0" } }).reason, /^PROFIT_FLOOR_UNCOMPUTABLE: marginfi/);
});

test("F4 hot path: the feed's reads run concurrently with the opportunity producer (the producer is not queued behind them)", async (t) => {
  const cfg = loadRunnerConfig({ SOL_JITO_LIVE_ARMED: "0" }, { stateDir: tmp(t) });
  const order = [];
  let releaseFeed;
  const feedGate = new Promise((r) => (releaseFeed = r));
  const inner = feedOf(1);
  const liquidationFeed = {
    async scan(args) {
      order.push("feed:start");
      // Resolves when the producer starts, or after 250 ms if the producer is (wrongly) queued behind the feed (pre-r2 order:
      // feed:start > feed:end > producer:start).
      await Promise.race([feedGate, new Promise((r) => setTimeout(r, 250))]);
      order.push("feed:end");
      return inner.scan(args);
    },
  };
  const opportunityProducer = {
    config: {},
    async produce() {
      order.push("producer:start");
      releaseFeed();
      return { ok: true, lstOpportunities: [], triangularOpportunities: [] };
    },
    statusSummary: () => ({}),
  };
  const res = await runScanOnce({ env: { SOL_JITO_LIVE_ARMED: "0" }, config: cfg, rpcClient: headClient(), liquidationFeed, opportunityProducer, obligations: [] });
  assert.equal(order.length, 3);
  assert.ok(order.indexOf("producer:start") < order.indexOf("feed:end"), order.join(" > "));
  assert.equal(res.status.engines.lendingLiquidations.kaminoLiveFeed.ok, true);
  assert.equal(res.lendingSummary.executableCount, 1);
});

test("F4: Hard Line 5 and the read-only gate are unchanged (no signer, no send method in the feed allowlist)", () => {
  assert.equal(K.LIVE_ORDER_CAPABLE, false);
  assert.deepEqual([...K.KLEND_FEED_RPC_METHODS].sort(), ["getMultipleAccounts", "getProgramAccounts"]);
  assert.equal(S.KLEND_PROGRAM_ID, "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD");
});
