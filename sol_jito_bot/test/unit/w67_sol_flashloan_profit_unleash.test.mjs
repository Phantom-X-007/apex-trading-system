// W67 (Lane B): sol_jito_bot flash-loan profit path — SPEED-2 / R-230 (armed speed stack + keyless verified native kernels),
// SPEED-5 / R-233 (Meteora DLMM base fee power), SOLJITO-1 (live KLend flash opportunity producer with exact optimal sizing)
// and SOLJITO-9 / R-225 (top-K candidate walk). Hermetic: no network, fake runtimes and injected sources only.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

import { LiveArmViolationError } from "../../sol_rpc_safety.mjs";
import { deriveScannerEnv } from "../../jito_bundle_broadcaster.mjs";
import { computeKaminoFlashFee, kaminoFlashFeeSfFromBp } from "../../lending_liq_scanner.mjs";
import {
  ARB_DIRECTIONS,
  DEFAULT_LST_SLIPPAGE_BUFFER_BP,
  SAMPLE_LST_CLMM_OPPORTUNITIES,
  applyAbsoluteTipCap,
  evaluateLstClmmArb,
} from "../../lst_clmm_scanner.mjs";
import * as K from "../../native_speed_kernels.mjs";
import * as P from "../../live_opportunity_producer.mjs";
import {
  DEFAULT_MAX_CANDIDATES_PER_CYCLE,
  classifyLiveResult,
  createRunnerOpportunityProducer,
  loadRunnerConfig,
  main as solMain,
  rankLiveCandidates,
  runLiveCycleTopK,
  runScanOnce,
  startRunnerSpeedStack,
} from "../../sol_jito_runner.mjs";

const ENV0 = Object.freeze({ SOL_JITO_LIVE_ARMED: "0" });
const Q64 = 1n << 64n;
const SOL = 1_000_000_000n;
const HEAD = 310_000_102n;
const KAMINO_MAIN = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const MIN_SQRT = 4_295_048_016n;

function tmp(t) {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "w67-flash-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
}

function isqrt(n) {
  if (n < 2n) return n;
  let x = n;
  let y = (x + 1n) / 2n;
  while (y < x) {
    x = y;
    y = (x + n / x) / 2n;
  }
  return x;
}

/** Single-range CLMM view, exact-in token A -> token B at `priceBPerA1e9` (B per A, 1e9 scale), liquidity L, fee in ppm. */
function clmmView({ priceBPerA1e9, liquidity, feePpm = 400n }) {
  return {
    sqrtPriceX64: isqrt((Q64 * Q64 * priceBPerA1e9) / SOL).toString(),
    liquidity: liquidity.toString(),
    ticks: [],
    aToB: true,
    feePpm: feePpm.toString(),
    sqrtPriceLimitX64: (MIN_SQRT + 1n).toString(),
  };
}

/** Buy view for a DISCOUNT: SOL in, LST out, DEX price `dexPx` SOL per LST (1e9 scale). */
const buyView = (dexPx, liquidity = 10_000_000_000_000n, feePpm = 400n) =>
  clmmView({ priceBPerA1e9: (SOL * SOL) / dexPx, liquidity, feePpm });

/** Meteora DLMM sell view (X = LST in, Y = SOL out), `bins` bins of `perBin` lamports, price falling 1 bin step per bin. */
function dlmmSellView({ dexPx, bins = 30, perBin = SOL, binStep = 1n, baseFactor = 10_000n, power = 0n }) {
  let price = (dexPx * Q64) / SOL;
  const rows = [];
  for (let i = 0; i < bins; i += 1) {
    rows.push([String(-i), price.toString(), "0", perBin.toString()]);
    price = (price * (10_000n - binStep)) / 10_000n;
  }
  return {
    activeId: "0",
    binStep: binStep.toString(),
    bins: rows,
    swapForY: true,
    clockUnixTs: "1700000000",
    baseFactor: baseFactor.toString(),
    filterPeriod: "30",
    decayPeriod: "600",
    reductionFactor: "5000",
    variableFeeControl: "0",
    maxVolatilityAccumulator: "350000",
    volatilityAccumulator: "0",
    volatilityReference: "0",
    indexReference: "0",
    lastUpdateTimestamp: "1700000000",
    baseFeePowerFactor: power.toString(),
  };
}

function snapshotDoc({
  pools,
  lst = "JitoSOL",
  nav = 1_162_000_000n,
  unstakeFeeBp = 4n,
  mintFeeBp = 4n,
  sanctumReserve = 2_500n * SOL,
  liquidity = 100_000n * SOL,
  flashLoanFeeSf = 0n,
  slot = HEAD - 1n,
  reserveSlot = HEAD - 1n,
  lendingMarket = KAMINO_MAIN,
  asOfMs = 1,
  extraLsts = [],
} = {}) {
  return {
    schema: P.POOL_SNAPSHOT_SCHEMA,
    asOfMs,
    slot: slot.toString(),
    kaminoWsolReserve: {
      lendingMarket,
      availableLiquidityLamports: liquidity.toString(),
      flashLoanFeeSf: flashLoanFeeSf.toString(),
      referralFeeBps: "0",
      slot: reserveSlot.toString(),
    },
    lsts: [
      {
        lstSymbol: lst,
        sanctum: {
          venue: "sanctum_infinity",
          navSolPerLst: nav.toString(),
          unstakeFeeBp: unstakeFeeBp.toString(),
          mintFeeBp: mintFeeBp.toString(),
          reserveSolLamports: sanctumReserve.toString(),
          slot: (HEAD - 2n).toString(),
        },
        pools,
      },
      ...extraLsts,
    ],
  };
}

const ADDR = Object.freeze({
  orca: "WhirpooLJitoSoLAAA111111111111111111111111",
  orca2: "WhirpooLJitoSoLBBB111111111111111111111111",
  dlmm: "DLMMJitoSoLCCC1111111111111111111111111111",
  ray: "RaydiumMSoLDDD11111111111111111111111111111",
});
const orcaDiscountPool = (extra = {}) => ({ dexVenue: "orca_whirlpool", kind: "clmm", slot: (HEAD - 1n).toString(), buy: buyView(1_157_800_000n), ...extra });
const JITO = Object.freeze({ minProfitLamports: 50_000n, microLamportsPerCu: 25_000n });

/** Brute force over the whole grid: the reference the search must match (ties: smaller borrow). */
function bruteForce({ doc, config, direction, slippageBp = DEFAULT_LST_SLIPPAGE_BUFFER_BP }) {
  const snap = P.normalizePoolSnapshot(doc);
  const lst = snap.lsts[0];
  const pool = lst.pools[0];
  const view = direction === ARB_DIRECTIONS.DISCOUNT_UNSTAKE ? pool.buy : pool.sell;
  let best = null;
  const top = config.maxBorrowLamports < snap.reserve.availableLiquidityLamports ? config.maxBorrowLamports : snap.reserve.availableLiquidityLamports;
  for (let b = ((config.minBorrowLamports + config.borrowStepLamports - 1n) / config.borrowStepLamports) * config.borrowStepLamports; b <= top; b += config.borrowStepLamports) {
    const trip = P.lstRoundTripOut({ direction, kind: pool.kind, view, sanctum: lst.sanctum, slippageBp, borrowLamports: b });
    if (!trip) continue;
    const fee = computeKaminoFlashFee({ amount: b, flashLoanFeeSf: snap.reserve.flashLoanFeeSf, referralFeeBps: snap.reserve.referralFeeBps }).totalFee;
    const v = trip.solOut - b - fee;
    if (best === null || v > best.value) best = { borrow: b, value: v };
  }
  return best;
}

// =============================================================================
// 1. SPEED-5 / R-233: Meteora DLMM base fee power (20th field), twin and native encoder
// =============================================================================

const POWER_POOL = Object.freeze({
  activeId: 0n,
  binStep: 20n,
  bins: [[0n, Q64, 0n, 2_000_000n]],
  swapForY: true,
  clockUnixTs: 1_000n,
  baseFactor: 1_000n,
  filterPeriod: 30n,
  decayPeriod: 600n,
  reductionFactor: 5_000n,
  variableFeeControl: 0n,
  maxVolatilityAccumulator: 350_000n,
  volatilityAccumulator: 0n,
  volatilityReference: 0n,
  indexReference: 0n,
  lastUpdateTimestamp: 1_000n,
});

test("SPEED-5: the JS DLMM twin applies 10^power to the base fee (solana_amm.rs dlmm_base_fee_power_scales_and_caps_the_fee)", () => {
  K.resetNativeSpeedKernels();
  // The Rust test's own expected answers: power 0/1/2/9 -> fee 200 / 2,000 / 20,000 / 100,000 (capped at 10 %).
  for (const [power, fee] of [[0n, 200n], [1n, 2_000n], [2n, 20_000n], [9n, 100_000n]]) {
    const q = K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: power });
    assert.equal(q.fee, fee, `power ${power}`);
    assert.equal(q.amountOutNet, 1_000_000n - fee);
    assert.equal(q.impl, "js");
  }
  // One bin away with a variable fee: only the base fee scales with the power (Rust: 2,040).
  const away = { ...POWER_POOL, activeId: 1n, indexReference: 1n, variableFeeControl: 100_000n, baseFeePowerFactor: 1n };
  assert.equal(K.solanaDlmmQuote(1_000_000n, away).fee, 2_040n);
  // Omitted power is 0 (Rust binding default, pre-field pools); out of range refuses like the chain.
  assert.equal(K.solanaDlmmQuote(1_000_000n, POWER_POOL).fee, 200n);
  const tuple = K.normalizeDlmmPool({ ...POWER_POOL, baseFeePowerFactor: 3n });
  assert.equal(tuple.length, 20);
  assert.equal(tuple[19], 3n);
  assert.equal(K.normalizeDlmmPool(POWER_POOL)[19], 0n);
  for (const bad of [10n, -1n, 1.5, "2"]) {
    assert.throws(() => K.solanaDlmmQuote(1n, { ...POWER_POOL, baseFeePowerFactor: bad }), K.SpeedKernelRefusal);
  }
  // The 2-4 hop borrow solver sees the same fee: a power-2 DLMM hop cannot look as profitable as a power-0 one.
  const hop = (power) => ({ kind: "dlmm", ...POWER_POOL, bins: [[0n, Q64 + (Q64 / 100n), 0n, 50_000_000n]], baseFeePowerFactor: power });
  const cpmm = { kind: "cpmm", reserveIn: 1_000_000_000n, reserveOut: 1_000_000_000n, feeNum: 1n, feeDen: 10_000n };
  const p0 = K.solanaOptimalCycleBorrow({ hops: [hop(0n), cpmm], flashFeeNum: 0n, flashFeeDen: 1n, borrowMax: 5_000_000n });
  const p2 = K.solanaOptimalCycleBorrow({ hops: [hop(2n), cpmm], flashFeeNum: 0n, flashFeeDen: 1n, borrowMax: 5_000_000n });
  assert.ok(p2.profit < p0.profit, `power 2 profit ${p2.profit} must be below power 0 profit ${p0.profit}`);
});

/** Fake native addon: one-bin DLMM quote, honoring (or, `legacy`, dropping) `base_fee_power_factor`. */
function fakeDlmmAddon({ legacy = false, powerProbe = true, seen = [], extra = {} } = {}) {
  return {
    speed_stack_contract: () => K.speedStackContract(),
    solana_amm_contract: () => K.solanaAmmContract(),
    ...(powerProbe ? { solana_dlmm_fee_power_max: () => 9n } : {}),
    solana_dlmm_quote: (amount, p) => {
      seen.push(p);
      const power = legacy ? 0n : BigInt(p.base_fee_power_factor ?? 0n);
      const rate = BigInt(p.base_factor) * BigInt(p.bin_step) * 10n * 10n ** power;
      const fee = (amount * rate + 999_999_999n) / 1_000_000_000n;
      const [, price, , reserveY] = p.bins[0];
      const out = ((amount - fee) * price) >> 64n;
      const capped = out < reserveY ? out : reserveY;
      return {
        amount_in_pool: amount,
        amount_in_used: amount,
        fee,
        amount_out: capped,
        amount_out_net: capped,
        active_id_end: 0n,
        bins_used: 1n,
        exhausted: false,
        volatility_accumulator_end: 0n,
      };
    },
    ...extra,
  };
}

test("SPEED-5: the native encoder sends base_fee_power_factor; a build that drops it is caught, a build without the probe never decides", async () => {
  try {
    const seen = [];
    const st = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ seen }), crossCheck: true, force: true });
    assert.equal(st.kernels.solana_dlmm_quote, "native");
    assert.equal(st.dlmmFeePowerNative, true);
    const q = K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: 2n });
    assert.equal(q.impl, "native");
    assert.equal(q.parityChecked, true);
    assert.equal(q.fee, 20_000n, "fee is not understated by 10^power");
    assert.equal(seen.at(-1).base_fee_power_factor, 2n, "20th field encoded for the binding");

    // A build that ignores the field (the pre-fix encoder's effect) disagrees with the twin and the twin is served.
    await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ legacy: true }), crossCheck: true, force: true });
    const caught = K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: 2n });
    assert.equal(caught.impl, "js");
    assert.equal(caught.parityMismatch, true);
    assert.equal(caught.fee, 20_000n);

    // No `solana_dlmm_fee_power_max` probe: power > 0 never routes to native; power 0 still does.
    const seen2 = [];
    const noProbe = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ legacy: true, powerProbe: false, seen: seen2 }), force: true });
    assert.equal(noProbe.dlmmFeePowerNative, false);
    const p2 = K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: 2n });
    assert.equal(p2.impl, "js");
    assert.equal(p2.fee, 20_000n);
    assert.equal(seen2.length, 0, "native was never asked for a power > 0 quote");
    assert.equal(K.solanaDlmmQuote(1_000_000n, POWER_POOL).impl, "native");
  } finally {
    K.resetNativeSpeedKernels();
  }
});

test("SPEED-5: the real rust/apex-napi addon (when built) matches the twin with base fee power 0..9", async () => {
  try {
    const st = await K.loadNativeSpeedKernels({ env: ENV0, crossCheck: true, force: true, selfTest: true });
    if (st.source !== "native") {
      assert.equal(st.nativeLoaded, false);
      return; // not built on this host: the twins decide (covered above)
    }
    assert.equal(st.dlmmFeePowerNative, true);
    assert.equal(st.selfTest.passed, true, JSON.stringify(st.selfTest));
    for (const [power, fee] of [[0n, 200n], [1n, 2_000n], [2n, 20_000n], [9n, 100_000n]]) {
      const q = K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: power });
      assert.equal(q.impl, "native");
      assert.equal(q.parityChecked, true);
      assert.equal(q.fee, fee);
    }
    assert.equal(K.nativeSpeedStatus().stats.parityMismatches, 0);
  } finally {
    K.resetNativeSpeedKernels();
  }
});

// =============================================================================
// 2. SPEED-2 / R-230: keyless scanner env + startup parity self-test
// =============================================================================

test("SPEED-2: native kernels load with the keyless scanner env; a key-bearing or armed env is refused", async () => {
  const armed = { SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: "[1,2,3]", APEX_SOL_KEYPAIR_FILE: "/k.json", SOL_RPC_PRIMARY_URL: "https://rpc.example/" };
  try {
    const scannerEnv = deriveScannerEnv(armed);
    const st = await K.loadNativeSpeedKernels({ env: armed, scannerEnv, importFn: async () => fakeDlmmAddon(), force: true });
    assert.equal(st.kernels.solana_dlmm_quote, "native", "an armed process gets the verified native hot path");
    await assert.rejects(
      () => K.loadNativeSpeedKernels({ scannerEnv: { SOL_JITO_LIVE_ARMED: "0", APEX_SOL_PRIVATE_KEY: "x" }, importFn: async () => ({}), force: true }),
      LiveArmViolationError,
    );
    await assert.rejects(() => K.loadNativeSpeedKernels({ env: armed, force: true }), LiveArmViolationError);
    await assert.rejects(() => K.loadNativeSpeedKernels({ scannerEnv: { SOL_JITO_LIVE_ARMED: "1" }, force: true }), LiveArmViolationError);
  } finally {
    K.resetNativeSpeedKernels();
  }
});

test("SPEED-2: the startup self-test fails a build that drops the DLMM fee power closed, passes an honest one, and keeps stats clean", async () => {
  try {
    const bad = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ legacy: true }), force: true, selfTest: true });
    assert.equal(bad.source, "js", "every kernel back on the twins");
    assert.equal(bad.selfTest.passed, false);
    assert.ok(bad.selfTest.mismatches.some((m) => m.startsWith("dlmm_power_2")), JSON.stringify(bad.selfTest));
    assert.match(bad.reason, /self-test failed/);
    assert.equal(K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: 2n }).impl, "js");

    const honestJito = { eval_jito_ev_lamports: (g, t, p, b, m) => [g - t - p - b > m, g - t - p - b] };
    const good = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ extra: honestJito }), force: true, selfTest: true });
    assert.equal(good.source, "native");
    assert.equal(good.selfTest.passed, true, JSON.stringify(good.selfTest));
    assert.equal(good.selfTest.nativeChecked, 3, "dlmm power 0, dlmm power 2, jito ev");
    assert.deepEqual(good.stats, { nativeCalls: 0, jsCalls: 0, nativeErrors: 0, parityChecks: 0, parityMismatches: 0 });
    assert.equal(good.crossCheck, false, "cross-check setting restored");

    // A loaded registry self-tests on the first request for it, once.
    await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ legacy: true }), force: true });
    assert.equal(K.nativeSpeedStatus().source, "native");
    const again = await K.loadNativeSpeedKernels({ env: ENV0, selfTest: true });
    assert.equal(again.source, "js");
    assert.equal(again.selfTest.passed, false);

    // A native throw where the twin answers is a one-sided refusal: fail closed.
    const thrower = fakeDlmmAddon({ extra: { solana_dlmm_quote: () => { throw new Error("panic"); } } });
    const threw = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => thrower, force: true, selfTest: true });
    assert.equal(threw.source, "js");
    assert.ok(threw.selfTest.mismatches.some((m) => /native refused, twin answered/.test(m)));
  } finally {
    K.resetNativeSpeedKernels();
  }
});

test("SPEED-2: startRunnerSpeedStack loads self-tested kernels and starts the stack on the keyless env; off switch and armed env", async () => {
  const cfg = loadRunnerConfig(ENV0, { stateDir: path.join(os.tmpdir(), "w67-unused") });
  const scannerEnv = deriveScannerEnv({ SOL_JITO_LIVE_ARMED: "1", APEX_SOL_PRIVATE_KEY: "[9]", SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/" });
  const loads = [];
  let started = 0;
  const fakeStack = { start() { started += 1; return this; }, stop() {} };
  const built = await startRunnerSpeedStack({
    env: scannerEnv,
    cfg: { ...cfg, rpcUrls: ["https://rpc.fake-solana.test/"] },
    fetchImpl: async () => { throw new Error("no network in this test"); },
    loadKernels: async (opts) => { loads.push(opts); return K.nativeSpeedStatus(); },
    createStack: (opts) => {
      assert.equal(opts.env.SOL_JITO_LIVE_ARMED, "0");
      assert.ok(!Object.keys(opts.env).some((k) => /PRIVATE_KEY|KEYPAIR/.test(k)), "keyless");
      assert.equal(typeof opts.rpcClient.getLatestBlockhash, "function");
      assert.equal(typeof opts.leaderReader.getLeaderSchedule, "function");
      return fakeStack;
    },
    log: () => {},
  });
  assert.equal(built.speedStack, fakeStack);
  assert.equal(started, 1);
  assert.equal(loads.length, 1);
  assert.equal(loads[0].selfTest, true);
  assert.equal(loads[0].scannerEnv, scannerEnv, "kernels gate on the keyless scanner env");
  const off = await startRunnerSpeedStack({ env: { ...scannerEnv, SOL_JITO_SPEED_STACK: "0" }, cfg, log: () => {} });
  assert.equal(off.speedStack, null);
  assert.equal(off.reason, "SPEED_STACK_DISABLED");
  await assert.rejects(() => startRunnerSpeedStack({ env: { SOL_JITO_LIVE_ARMED: "1" }, cfg }), LiveArmViolationError);
});

// =============================================================================
// 3. SOLJITO-1: exact optimal zero-collateral flash borrow
// =============================================================================

test("SOLJITO-1: searchOptimalBorrow equals brute force on random concave objectives with fillable prefixes (property)", () => {
  let seed = 0x5eed_67n;
  const rnd = (n) => {
    seed = (seed * 6_364_136_223_846_793_005n + 1_442_695_040_888_963_407n) & ((1n << 64n) - 1n);
    return (seed >> 17n) % n;
  };
  for (let i = 0; i < 400; i += 1) {
    const step = 1n + rnd(50n);
    const kMin = 1n + rnd(40n);
    const kMax = kMin + rnd(600n);
    const peak = kMin + rnd(kMax - kMin + 40n);
    const flatHalf = rnd(4n); // plateaus at the top exercise the "smaller borrow on ties" rule
    const fillableTo = rnd(3n) === 0n ? kMin + rnd(kMax - kMin + 1n) : kMax;
    const value = (k) => {
      const d = k > peak ? k - peak : peak - k;
      return 1_000_000n - (d > flatHalf ? (d - flatHalf) * (1n + (peak % 7n)) : 0n);
    };
    const evaluate = (b) => (b / step <= fillableTo ? { value: value(b / step) } : null);
    const res = P.searchOptimalBorrow({ evaluate, minBorrow: kMin * step, maxBorrow: kMax * step, step });
    let best = null;
    for (let k = kMin; k <= fillableTo; k += 1n) if (best === null || value(k) > best.v) best = { k, v: value(k) };
    assert.equal(res.ok, true);
    assert.equal(res.borrow, best.k * step, `case ${i}`);
    assert.equal(res.best.value, best.v);
    assert.ok(res.evaluations <= P.MAX_SEARCH_EVALUATIONS);
  }
  assert.equal(P.searchOptimalBorrow({ evaluate: () => null, minBorrow: 10n, maxBorrow: 100n, step: 1n }).reason, "NOT_FILLABLE_AT_MIN_BORROW");
  assert.equal(P.searchOptimalBorrow({ evaluate: () => ({ value: 1n }), minBorrow: 101n, maxBorrow: 100n, step: 1n }).reason, "BORROW_RANGE_EMPTY");
  assert.equal(P.searchOptimalBorrow({ evaluate: (b) => ({ value: -b }), minBorrow: 1n, maxBorrow: 1n << 40n, step: 1n, maxEvaluations: 5 }).reason, "SEARCH_BUDGET_EXHAUSTED");
});

test("SOLJITO-1: Whirlpool discount arb — the produced borrow is the exact grid optimum and the scanner executes it conservatively", () => {
  const config = P.loadProducerConfig({ SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: "100000000" });
  const doc = snapshotDoc({ pools: [orcaDiscountPool()], flashLoanFeeSf: kaminoFlashFeeSfFromBp(1n) });
  const out = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(out.ok, true, JSON.stringify(out.rejections));
  assert.equal(out.producedCount, 1);
  const opp = out.lstOpportunities[0];
  const ref = bruteForce({ doc, config, direction: ARB_DIRECTIONS.DISCOUNT_UNSTAKE });
  assert.equal(opp.borrowSolLamports, ref.borrow, "optimal borrow == brute force over every grid point");
  assert.equal(opp.producer.exact.surplusLamports, ref.value);
  assert.ok(opp.borrowSolLamports > config.minBorrowLamports && opp.borrowSolLamports < config.maxBorrowLamports, "interior optimum");
  assert.ok(opp.producer.evaluations < 80, `search used ${opp.producer.evaluations} quotes, not the 491-point grid`);
  assert.equal(opp.flashProvider, "klend");
  assert.equal(opp.kaminoReserve.lendingMarket, KAMINO_MAIN);
  assert.equal(opp.slippageBufferBp, DEFAULT_LST_SLIPPAGE_BUFFER_BP);
  assert.equal(opp.dexFeeBp, 0n);
  // Net = out - borrow - flash fee - tip - base - priority, exactly.
  const e = opp.producer.exact;
  assert.equal(e.netProfitLamports, e.solOutLamports - e.borrowLamports - e.flashFeeLamports - e.tipLamports - e.baseFeeLamports - e.priorityFeeLamports);
  assert.equal(e.tipLamports, (e.surplusLamports - e.baseFeeLamports - e.priorityFeeLamports) / 2n, "tip = 50 % share of simulated profit");

  const scanned = evaluateLstClmmArb(opp, { ...JITO, currentSlot: HEAD });
  assert.equal(scanned.executable, true, scanned.reason);
  assert.equal(scanned.direction, ARB_DIRECTIONS.DISCOUNT_UNSTAKE);
  assert.ok(scanned.returnedSolLamports <= e.solOutLamports, "scanner can only be more conservative than the exact quote");
  assert.ok(e.solOutLamports - scanned.returnedSolLamports < 1_000n, "and only by rounding");
  assert.equal(scanned.producer.schema, P.LIVE_PRODUCER_SCHEMA);
});

test("SOLJITO-1: 8 bp deep-pool slippage keeps a 36 bp LST gap tradable that 30 bp slippage would refuse (the audit's self-sabotage)", () => {
  const config = P.loadProducerConfig({});
  const doc = snapshotDoc({ pools: [orcaDiscountPool()] });
  const at8 = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: { ...JITO, lstSlippageBufferBp: 8n } });
  const at30 = P.produceFromSnapshot({ doc, headSlot: HEAD, config, jitoConfig: { ...JITO, lstSlippageBufferBp: 30n } });
  assert.equal(at8.producedCount, 1);
  assert.equal(at30.producedCount, 0);
  assert.ok((at30.rejections.counts.NET_BELOW_MIN_PROFIT ?? 0) + (at30.rejections.counts.NOT_FILLABLE_AT_MIN_BORROW ?? 0) >= 1);
  assert.equal(DEFAULT_LST_SLIPPAGE_BUFFER_BP, 8n);
  // Scanner default follows the same figure (overridable per run).
  const { slippageBufferBp: _drop, ...noSlip } = SAMPLE_LST_CLMM_OPPORTUNITIES[0];
  const def = evaluateLstClmmArb(noSlip, {});
  const eight = evaluateLstClmmArb({ ...noSlip, slippageBufferBp: 8n }, {});
  assert.equal(def.executable, true, def.reason);
  assert.equal(typeof def.returnedSolLamports, "bigint");
  assert.equal(def.returnedSolLamports, eight.returnedSolLamports);
  assert.equal(def.netProfitLamports, eight.netProfitLamports);
  const viaCfg = evaluateLstClmmArb(noSlip, { lstSlippageBufferBp: 3n });
  const three = evaluateLstClmmArb({ ...noSlip, slippageBufferBp: 3n }, {});
  assert.equal(viaCfg.executable, true, viaCfg.reason);
  assert.equal(viaCfg.returnedSolLamports, three.returnedSolLamports);
  assert.ok(viaCfg.returnedSolLamports > def.returnedSolLamports);
});

test("SOLJITO-1 x SPEED-5: a premium DLMM sell is sized exactly, and a fee power that eats the gap produces nothing", () => {
  const config = P.loadProducerConfig({ SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: "50000000" });
  const pool = (power) => ({ dexVenue: "meteora_dlmm", kind: "dlmm", slot: (HEAD - 1n).toString(), sell: dlmmSellView({ dexPx: 1_166_200_000n, power }) });
  const doc0 = snapshotDoc({ pools: [pool(0n)] });
  const out0 = P.produceFromSnapshot({ doc: doc0, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(out0.producedCount, 1, JSON.stringify(out0.rejections));
  const opp = out0.lstOpportunities[0];
  assert.equal(opp.producer.direction, ARB_DIRECTIONS.PREMIUM_MINT_SELL);
  const ref = bruteForce({ doc: doc0, config, direction: ARB_DIRECTIONS.PREMIUM_MINT_SELL });
  assert.equal(opp.borrowSolLamports, ref.borrow);
  assert.equal(opp.producer.exact.surplusLamports, ref.value);
  const scanned = evaluateLstClmmArb(opp, { ...JITO, currentSlot: HEAD });
  assert.equal(scanned.executable, true, scanned.reason);
  assert.equal(scanned.direction, ARB_DIRECTIONS.PREMIUM_MINT_SELL);
  assert.ok(scanned.returnedSolLamports <= opp.producer.exact.solOutLamports);

  // Power 1 (10 bp base fee) still trades, smaller; power 2 (100 bp) leaves nothing, where a power-blind quote would emit a loser.
  const out1 = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [pool(1n)] }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(out1.producedCount, 1);
  assert.ok(out1.lstOpportunities[0].producer.exact.netProfitLamports < opp.producer.exact.netProfitLamports);
  const out2 = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [pool(2n)] }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(out2.producedCount, 0);
});

test("SOLJITO-1: KLend liquidity bounds the borrow; flash fee ceiling, disabled reserve and min-borrow floor fail closed", () => {
  const config = P.loadProducerConfig({});
  const bound = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], liquidity: 5_555_000_000n }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(bound.producedCount, 1);
  assert.equal(bound.lstOpportunities[0].borrowSolLamports, 5_550_000_000n, "largest grid point inside the reserve's liquidity");
  assert.equal(bound.lstOpportunities[0].producer.borrowRange.max, 5_555_000_000n);
  const dry = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], liquidity: SOL / 2n }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(dry.producedCount, 0);
  assert.equal(dry.rejections.counts.KLEND_LIQUIDITY_BELOW_MIN_BORROW, 1);
  const pricey = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], flashLoanFeeSf: kaminoFlashFeeSfFromBp(2n) }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(pricey.rejections.counts.KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING, 1);
  const disabled = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], flashLoanFeeSf: (1n << 64n) - 1n }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(disabled.rejections.counts.KAMINO_FLASH_LOANS_DISABLED, 1);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS: "9", SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: "8" }), RangeError);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: "1.5" }), RangeError);
  assert.throws(() => P.loadProducerConfig({ SOL_JITO_PRODUCER_BORROW_STEP_LAMPORTS: "1", SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: "100000000000000" }), RangeError);
});

test("SOLJITO-1: stale, foreign, Drift, unsupported and mis-typed snapshot entries fail closed; the rest still produce", () => {
  const config = P.loadProducerConfig({});
  const staleReserve = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], reserveSlot: HEAD - 50n }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(staleReserve.ok, false);
  assert.equal(staleReserve.reason, "STALE_SLOT");
  const future = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], slot: HEAD + 5n }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(future.reason, "FUTURE_SLOT_SKEW");
  const foreign = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()], lendingMarket: "11111111111111111111111111111111" }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(foreign.reason, "POOL_SNAPSHOT_INVALID");
  assert.equal(P.produceFromSnapshot({ doc: { schema: "nope" }, headSlot: HEAD, config }).reason, "POOL_SNAPSHOT_INVALID");
  assert.equal(P.produceFromSnapshot({ doc: snapshotDoc({ pools: [] }), headSlot: null, config }).reason, "HEAD_SLOT_UNAVAILABLE");

  const mixed = snapshotDoc({
    pools: [
      orcaDiscountPool(),
      orcaDiscountPool({ dexVenue: "drift" }),
      orcaDiscountPool({ dexVenue: "phoenix" }),
      orcaDiscountPool({ kind: "dlmm" }),
      orcaDiscountPool({ dexVenue: "raydium_clmm", slot: (HEAD - 40n).toString() }),
    ],
    extraLsts: [{ lstSymbol: "scamSOL", sanctum: {}, pools: [] }, { lstSymbol: "drift_v2", sanctum: {}, pools: [] }],
  });
  const out = P.produceFromSnapshot({ doc: mixed, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(out.ok, true);
  assert.equal(out.producedCount, 1, "only the clean Whirlpool pool produces");
  assert.equal(out.lstOpportunities[0].dexVenue, "orca_whirlpool");
  assert.equal(out.rejections.counts.BLOCKED_PROTOCOL_DRIFT, 2);
  assert.equal(out.rejections.counts.UNPRODUCIBLE_VENUE, 1);
  assert.equal(out.rejections.counts.POOL_KIND_MISMATCH, 1);
  assert.equal(out.rejections.counts.UNSUPPORTED_LST, 1);
  assert.equal(out.rejections.counts.STALE_SLOT, 1);
  assert.ok(!JSON.stringify(out.lstOpportunities, (_k, v) => (typeof v === "bigint" ? v.toString() : v)).includes("drift"));
});

test("SOLJITO-1: production is deterministic and independent of snapshot ordering", () => {
  const config = P.loadProducerConfig({});
  // Pool accounts make ids order-independent (without one, a pool is tagged by its list index).
  const pools = [
    orcaDiscountPool({ address: ADDR.orca }),
    { dexVenue: "meteora_dlmm", kind: "dlmm", address: ADDR.dlmm, slot: (HEAD - 1n).toString(), sell: dlmmSellView({ dexPx: 1_166_200_000n }) },
  ];
  const msol = {
    lstSymbol: "mSOL",
    sanctum: { venue: "sanctum_infinity", navSolPerLst: "1230000000", unstakeFeeBp: "4", mintFeeBp: "4", reserveSolLamports: "4000000000000", slot: (HEAD - 1n).toString() },
    pools: [{ dexVenue: "raydium_clmm", kind: "clmm", address: ADDR.ray, slot: (HEAD - 1n).toString(), buy: buyView(1_225_000_000n) }],
  };
  const a = snapshotDoc({ pools, extraLsts: [msol] });
  const b = { ...a, lsts: [msol, { ...a.lsts[0], pools: [...pools].reverse() }] };
  const r1 = P.produceFromSnapshot({ doc: a, headSlot: HEAD, config, jitoConfig: JITO });
  const r2 = P.produceFromSnapshot({ doc: a, headSlot: HEAD, config, jitoConfig: JITO });
  const r3 = P.produceFromSnapshot({ doc: b, headSlot: HEAD, config, jitoConfig: JITO });
  assert.deepEqual(r1, r2);
  assert.deepEqual(r1.lstOpportunities, r3.lstOpportunities);
  assert.equal(r1.producedCount, 3);
  for (let i = 1; i < r1.lstOpportunities.length; i += 1) {
    assert.ok(r1.lstOpportunities[i - 1].producer.exact.netProfitLamports >= r1.lstOpportunities[i].producer.exact.netProfitLamports, "net descending");
  }
});

test("SOLJITO-1 / SOLJITO-6: competitive tip is a share of profit (never a flat low cap); the scanner's optional absolute cap only lowers it", () => {
  assert.equal(P.competitiveTipLamports({ preTipLamports: 2n * SOL, tipShareBps: 5_000n }), SOL, "a 100 bp arb on 200 SOL tips 1 SOL");
  assert.equal(P.competitiveTipLamports({ preTipLamports: 2n * SOL, tipShareBps: 5_000n, maxTipLamports: 50_000_000n }), 50_000_000n);
  assert.equal(P.competitiveTipLamports({ preTipLamports: 500n, tipShareBps: 5_000n }), 1_000n, "Jito minimum tip");

  const cfg = { currentSlot: HEAD, minProfitLamports: 50_000n };
  const base = evaluateLstClmmArb(SAMPLE_LST_CLMM_OPPORTUNITIES[0], cfg);
  assert.equal(base.executable, true);
  assert.deepEqual(evaluateLstClmmArb(SAMPLE_LST_CLMM_OPPORTUNITIES[0], { ...cfg, maxTipLamports: null }), base, "unset cap changes nothing");
  const cap = base.jito.optimalTipLamports / 2n;
  const capped = evaluateLstClmmArb(SAMPLE_LST_CLMM_OPPORTUNITIES[0], { ...cfg, maxTipLamports: cap });
  assert.equal(capped.executable, true);
  assert.equal(capped.jito.optimalTipLamports, cap);
  assert.equal(capped.netProfitLamports, base.netProfitLamports + (base.jito.optimalTipLamports - cap));
  assert.equal(capped.jito.tipCappedFromLamports, base.jito.optimalTipLamports);
  const below = evaluateLstClmmArb(SAMPLE_LST_CLMM_OPPORTUNITIES[0], { ...cfg, maxTipLamports: 10_000n });
  assert.equal(below.executable, false);
  assert.equal(below.reason, "TIP_CAP_BELOW_TIP_FLOOR");
  assert.equal(applyAbsoluteTipCap(base.jito, 0n).reason, "INVALID_TIP_CAP");
});

test("SOLJITO-1: file source freshness, producer read-only guard, runner factory switches", async (t) => {
  const dir = tmp(t);
  const file = path.join(dir, "pool_snapshot.json");
  const write = (asOfMs) => fs.writeFileSync(file, JSON.stringify(snapshotDoc({ pools: [orcaDiscountPool()], asOfMs })));
  const src = P.createPoolSnapshotFileSource({ file, maxAgeMs: 2_000 });
  assert.equal((await src.readSnapshot({ nowMs: 10_000 })).reason, "POOL_SNAPSHOT_FILE_MISSING");
  write(10_000);
  assert.equal((await src.readSnapshot({ nowMs: 10_500 })).ok, true);
  assert.equal((await src.readSnapshot({ nowMs: 12_500 })).reason, "POOL_SNAPSHOT_STALE");
  assert.equal((await src.readSnapshot({ nowMs: 8_000 })).reason, "POOL_SNAPSHOT_FUTURE_DATED");
  fs.writeFileSync(file, "{not json");
  assert.equal((await src.readSnapshot({ nowMs: 10_500 })).reason, "POOL_SNAPSHOT_FILE_UNREADABLE");
  write(10_000);
  const producer = P.createLiveOpportunityProducer({ source: src, config: P.loadProducerConfig({}), env: ENV0 });
  const res = await producer.produce({ headSlot: HEAD, nowMs: 10_100, jitoConfig: JITO });
  assert.equal(res.producedCount, 1);
  const summary = producer.statusSummary();
  assert.equal(summary.producedCount, 1);
  assert.equal(summary.sourceKind, "file");
  assert.ok(!JSON.stringify(summary).includes(dir), "no host path in the status summary");
  const throwing = P.createLiveOpportunityProducer({ source: { readSnapshot: async () => { throw new Error("relay down"); } }, env: ENV0 });
  assert.equal((await throwing.produce({ headSlot: HEAD })).reason, "POOL_SNAPSHOT_READ_FAILED");
  assert.throws(() => P.createLiveOpportunityProducer({ source: src, env: { SOL_JITO_LIVE_ARMED: "1" } }), LiveArmViolationError);

  assert.equal(createRunnerOpportunityProducer({ env: ENV0 }), null, "no snapshot source configured -> no producer");
  assert.equal(createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_POOL_SNAPSHOT_FILE: file, SOL_JITO_PRODUCER: "0" } }), null);
  assert.equal(createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_POOL_SNAPSHOT_FILE: file } }).sourceKind, "file");
  assert.throws(() => createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_POOL_SNAPSHOT_FILE: file, SOL_JITO_POOL_SNAPSHOT_MAX_AGE_MS: "5" } }), RangeError);
});

// =============================================================================
// 4. Runner wiring: producer feeds the scan (disarmed shadow and armed live), explicit inputs win
// =============================================================================

const fakeRpc = () => ({
  redactedUrls: ["https://rpc.fake-solana.test/"],
  async fetchChainHead() {
    return { slot: HEAD, blockHeight: 289_500_044n, blockhash: "FakeBlockhash1111111111111111111111111111111", lastValidBlockHeight: 289_500_194n, recentFeeSamples: 1, p50MicroLamportsPerCu: 0n, p75MicroLamportsPerCu: 25_000n };
  },
});

test("runner: the producer feeds runScanOnce, supplements explicit inputs (explicit wins), and never runs in --sample", async (t) => {
  const dir = tmp(t);
  const config = loadRunnerConfig(ENV0, { stateDir: dir });
  const producer = P.createLiveOpportunityProducer({ source: P.createStaticPoolSnapshotSource(snapshotDoc({ pools: [orcaDiscountPool()] })), env: ENV0 });
  const res = await runScanOnce({ env: ENV0, config, rpcClient: fakeRpc(), opportunityProducer: producer, obligations: [] });
  assert.equal(res.status.liveProducer.ranThisCycle, true);
  assert.equal(res.status.liveProducer.producedThisCycle, 1);
  assert.equal(res.lstSummary.executableCount, 1);
  const producedId = res.lstSummary.best.opportunityId;
  assert.match(producedId, /^live-JitoSOL-orca_whirlpool-p0-discount-310000101$/);
  assert.equal(res.status.broadcastsAttempted, 0, "disarmed: nothing is sent");
  assert.equal(res.status.jitoEconomics.lstSlippageBufferBp, "8");

  const explicit = { ...SAMPLE_LST_CLMM_OPPORTUNITIES[0], opportunityId: producedId, borrowSolLamports: 3n * SOL };
  const merged = await runScanOnce({ env: ENV0, config, rpcClient: fakeRpc(), opportunityProducer: producer, obligations: [], lstOpportunities: [explicit, SAMPLE_LST_CLMM_OPPORTUNITIES[1]] });
  const withId = merged.lstSummary.results.filter((r) => r.opportunityId === producedId);
  assert.equal(withId.length, 1);
  assert.equal(withId[0].borrowSolLamports, 3n * SOL, "explicit entry wins the id collision");
  assert.equal(merged.lstSummary.scannedCount, 2);

  const sampleCfg = loadRunnerConfig(ENV0, { stateDir: dir, useSample: true });
  const sample = await runScanOnce({ env: ENV0, config: sampleCfg, opportunityProducer: producer });
  assert.equal(sample.status.liveProducer.skipped, "SAMPLE_MODE");
  assert.equal(sample.lstSummary.scannedCount, SAMPLE_LST_CLMM_OPPORTUNITIES.length);
});

/** Fake armed runtime with the executor's `runCycle` row shape; `decide(candidate)` returns `{ status, stage, reason }`. */
function fakeLive(decide = () => ({ status: "SENT", stage: "send", reason: "OK" })) {
  const calls = [];
  let sent = 0;
  return {
    calls,
    released: 0,
    started: 0,
    async runCycle({ candidates = [] }) {
      calls.push(candidates.map((c) => c.opportunityId ?? c.obligationId));
      if (!candidates.length) return { candidates: 0, submitted: 0, results: [], reconciled: { checked: 0 } };
      const row = decide(candidates[0]);
      if (row.stage === "send") sent += 1;
      return {
        candidates: 1,
        submitted: row.status === "SKIPPED" ? 0 : 1,
        results: [{ id: candidates[0].opportunityId ?? candidates[0].obligationId, txSignature: null, ...row }],
        reconciled: { checked: 0 },
      };
    },
    statusFields() {
      return { mode: "LIVE_ARMED_ATOMIC", liveArmed: true, liveBroadcastCapable: true, broadcastsAttempted: sent, live: { fake: true } };
    },
    release() {
      this.released += 1;
    },
    start() {
      this.started += 1;
      return this;
    },
  };
}

function fakeFetch() {
  const methods = [];
  const results = {
    getSlot: Number(HEAD),
    getBlockHeight: 289_500_044,
    getLatestBlockhash: { context: { slot: Number(HEAD) }, value: { blockhash: "FakeBlockhash1111111111111111111111111111111", lastValidBlockHeight: 289_500_194 } },
    getRecentPrioritizationFees: [{ slot: Number(HEAD) - 1, prioritizationFee: 25_000 }],
  };
  return {
    methods,
    async fetch(_url, init) {
      const body = JSON.parse(init.body);
      methods.push(body.method);
      if (!(body.method in results)) throw new Error(`unexpected RPC ${body.method}`);
      return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ jsonrpc: "2.0", id: body.id, result: results[body.method] }) };
    },
  };
}

const ARMED_ENV = Object.freeze({
  SOL_JITO_LIVE_ARMED: "1",
  APEX_SOL_PRIVATE_KEY: "never-read-by-the-stub-runtime",
  SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
  SOL_RPC_FALLBACK_URL: "https://rpc-backup.fake-solana-b.test/",
});

test("armed --once: the producer is the live candidate source; runtime gets the 8 bp live slippage; kernels load keyless + self-tested", async (t) => {
  const dir = tmp(t);
  const live = fakeLive();
  let runtimeEnv = null;
  const kernelLoads = [];
  const net = fakeFetch();
  const out = [];
  const res = await solMain(["--once", "--state-dir", dir], ARMED_ENV, {
    createRuntime: async ({ env }) => {
      runtimeEnv = env;
      return live;
    },
    poolSnapshotSource: P.createStaticPoolSnapshotSource(snapshotDoc({ pools: [orcaDiscountPool()] })),
    loadKernels: async (opts) => {
      kernelLoads.push(opts);
      return K.nativeSpeedStatus();
    },
    fetchImpl: net.fetch,
    stdout: (s) => out.push(s),
    stderr: (s) => out.push(s),
  });
  assert.equal(res.ok, true, out.join(""));
  assert.equal(runtimeEnv.SOL_JITO_LIVE_SLIPPAGE_BPS, "8", "live Jupiter legs price the same deep-pool slippage");
  assert.equal(kernelLoads.length, 1);
  assert.equal(kernelLoads[0].selfTest, true);
  assert.equal(kernelLoads[0].scannerEnv.SOL_JITO_LIVE_ARMED, "0");
  assert.ok(!("APEX_SOL_PRIVATE_KEY" in kernelLoads[0].scannerEnv), "kernels never see the key");
  assert.deepEqual(live.calls, [["live-JitoSOL-orca_whirlpool-p0-discount-310000101"]], "the produced candidate reached the live runtime");
  assert.equal(res.liveCycle.sends, 1);
  assert.equal(res.status.liveProducer.producedThisCycle, 1);
  assert.equal(live.released, 1, "--once releases the runtime");
  assert.ok(net.methods.every((m) => ["getSlot", "getBlockHeight", "getLatestBlockhash", "getRecentPrioritizationFees"].includes(m)));

  // Explicit inputs override the producer; an explicit live slippage is never touched.
  const live2 = fakeLive();
  let env2 = null;
  const res2 = await solMain(["--once", "--state-dir", dir], { ...ARMED_ENV, SOL_JITO_LIVE_SLIPPAGE_BPS: "30" }, {
    createRuntime: async ({ env }) => {
      env2 = env;
      return live2;
    },
    poolSnapshotSource: P.createStaticPoolSnapshotSource(snapshotDoc({ pools: [orcaDiscountPool()] })),
    lstOpportunities: [SAMPLE_LST_CLMM_OPPORTUNITIES[0]],
    loadKernels: async () => K.nativeSpeedStatus(),
    fetchImpl: fakeFetch().fetch,
    stdout: () => {},
    stderr: () => {},
  });
  assert.equal(res2.ok, true);
  assert.equal(env2.SOL_JITO_LIVE_SLIPPAGE_BPS, "30");
  assert.deepEqual(live2.calls, [[SAMPLE_LST_CLMM_OPPORTUNITIES[0].opportunityId]]);
  assert.equal("liveProducer" in res2.status, false);
  process.exitCode = 0;
});

test("armed: an invalid producer config refuses (exit 2) before the runtime, key or lock is touched", async (t) => {
  const dir = tmp(t);
  let created = 0;
  const errs = [];
  const res = await solMain(["--once", "--state-dir", dir], { ...ARMED_ENV, SOL_JITO_PRODUCER_MIN_BORROW_LAMPORTS: "9", SOL_JITO_PRODUCER_MAX_BORROW_LAMPORTS: "8" }, {
    createRuntime: async () => {
      created += 1;
      return fakeLive();
    },
    stderr: (s) => errs.push(s),
  });
  assert.equal(res.exitCode, 2);
  assert.equal(created, 0);
  assert.match(errs.join(""), /producer config/);
  assert.ok(!errs.join("").includes(ARMED_ENV.APEX_SOL_PRIVATE_KEY));
  process.exitCode = 0;
});

test("SPEED-2: the armed loop runs the speed stack built from the keyless scanner env (zero-RTT head) and stops it on shutdown", async (t) => {
  const dir = tmp(t);
  const live = fakeLive();
  let stackEnv = null;
  let stopped = 0;
  const head = { slot: HEAD, blockHeight: 289_500_044n, blockhash: "CachedBlockhash111111111111111111111111111111", lastValidBlockHeight: 289_500_194n, recentFeeSamples: 4, p50MicroLamportsPerCu: 10_000n, p75MicroLamportsPerCu: 20_000n, cached: true };
  const stack = {
    cache: { getChainHead: () => head },
    snapshot: () => ({ schema: "fake.speed_stack" }),
    stop: () => {
      stopped += 1;
    },
  };
  const net = fakeFetch();
  const res = await solMain(["--state-dir", dir, "--poll-ms", "60000"], ARMED_ENV, {
    createRuntime: async () => live,
    startSpeedStack: async ({ env, rpcClient }) => {
      stackEnv = env;
      assert.equal(typeof rpcClient.fetchChainHead, "function", "shares the scan's read-only client");
      return { speedStack: stack };
    },
    fetchImpl: net.fetch,
    stderr: () => {},
  });
  t.after(() => {
    process.removeListener("SIGINT", res.stop);
    process.removeListener("SIGTERM", res.stop);
  });
  try {
    assert.equal(res.ok, true);
    assert.equal(res.armed, true);
    assert.equal(res.speedStack, stack);
    assert.equal(stackEnv.SOL_JITO_LIVE_ARMED, "0");
    assert.ok(!Object.keys(stackEnv).some((k) => /PRIVATE_KEY|KEYPAIR|MNEMONIC/.test(k)), "speed stack env is keyless");
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.mode, "LIVE_ARMED_ATOMIC");
    assert.equal(status.speedStack.chainHeadSource, "background_cache", "armed scan read its head from the cache, not RPC");
    assert.equal(status.speedStack.hotPathRpcCalls, 0);
    assert.equal(net.methods.length, 0, "no chain-head RPC on the armed hot path");
    assert.equal(live.started, 1);
    assert.deepEqual(live.calls, [[]], "empty cycle still reconciles + refreshes gas");
  } finally {
    await res.stop(); // W68 round 6: stop() drains the in-flight cycle, then releases (a promise)
  }
  assert.equal(stopped, 1);
  assert.equal(live.released, 1);
  process.exitCode = 0;
});

// =============================================================================
// 5. SOLJITO-9 / R-225: no head-of-line blocking
// =============================================================================

const cand = (id, net, extra = {}) => ({ executable: true, kind: "SOL_LST_CLMM_ARB", opportunityId: id, netProfitLamports: net, ...extra });

test("SOLJITO-9: ranking is deterministic (net desc, id asc) and only executable candidates rank", () => {
  const ranked = rankLiveCandidates([cand("b", 5n), cand("a", 5n), cand("c", 9n), { ...cand("x", 99n), executable: false }, cand("d", 1n)]);
  assert.deepEqual(ranked.map((c) => c.opportunityId), ["c", "a", "b", "d"]);
  assert.equal(classifyLiveResult({ status: "SKIPPED", reason: "EXECUTION_UNRESOLVED" }), "next");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "guard", reason: "NET_BELOW_MIN_PROFIT (1 < 2)" }), "next");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "simulate", reason: "SIM_ERR" }), "next");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "simulate", reason: "SIM_RPC_FAILED" }), "stop");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "journal", reason: "INTENT_IN_FLIGHT" }), "next");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "journal", reason: "MAX_PENDING_BUNDLES" }), "stop");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "journal", reason: "ONCHAIN_FAILURE_LATCHED" }), "stop");
  for (const stage of ["halt", "gas", "blockhash", "prestate", "input", "mystery"]) assert.equal(classifyLiveResult({ status: "REFUSED", stage }), "stop");
  assert.equal(classifyLiveResult({ status: "SENT", stage: "send", reason: "OK" }), "sent");
  assert.equal(classifyLiveResult({ status: "REFUSED", stage: "send", reason: "UNKNOWN" }), "stop", "an unconfirmed send stops the walk");
  assert.equal(classifyLiveResult(null), "stop");
});

test("SOLJITO-9: a top candidate refused at the guard no longer starves the profitable #2 (audit probe P5, three cycles)", async () => {
  const live = fakeLive((c) => (c.opportunityId === "mispriced-9sol" ? { status: "REFUSED", stage: "guard", reason: "NET_BELOW_MIN_PROFIT (-1 < 50000)" } : { status: "SENT", stage: "send", reason: "OK" }));
  for (let cycle = 0; cycle < 3; cycle += 1) {
    const res = await runLiveCycleTopK({ live, candidates: [cand("real-1sol", SOL), cand("mispriced-9sol", 9n * SOL)] });
    assert.equal(res.attempted, 2);
    assert.equal(res.sends, 1);
    assert.equal(res.stopReason, "SEND_CAP_REACHED");
    assert.deepEqual(res.results.map((r) => [r.id, r.status]), [["mispriced-9sol", "REFUSED"], ["real-1sol", "SENT"]]);
  }
  assert.deepEqual(live.calls.flat(), ["mispriced-9sol", "real-1sol", "mispriced-9sol", "real-1sol", "mispriced-9sol", "real-1sol"]);
});

test("SOLJITO-9: global refusals stop the walk; K is capped (default 5, max 16); sends are capped; empty cycles still run", async () => {
  const gas = fakeLive(() => ({ status: "REFUSED", stage: "gas", reason: "GAS_BELOW_FLOOR" }));
  const r1 = await runLiveCycleTopK({ live: gas, candidates: [cand("a", 3n), cand("b", 2n), cand("c", 1n)] });
  assert.equal(r1.attempted, 1);
  assert.match(r1.stopReason, /^GLOBAL_REFUSAL: GAS_BELOW_FLOOR/);

  const allGuard = fakeLive(() => ({ status: "REFUSED", stage: "guard", reason: "NET_BELOW_MIN_PROFIT" }));
  const many = Array.from({ length: 20 }, (_, i) => cand(`c${String(i).padStart(2, "0")}`, BigInt(100 - i)));
  const r2 = await runLiveCycleTopK({ live: allGuard, candidates: many });
  assert.equal(r2.attempted, DEFAULT_MAX_CANDIDATES_PER_CYCLE);
  assert.equal(r2.sends, 0);
  assert.equal(r2.stopReason, "CANDIDATES_EXHAUSTED");
  assert.deepEqual(allGuard.calls.flat(), ["c00", "c01", "c02", "c03", "c04"]);
  const r3 = await runLiveCycleTopK({ live: fakeLive(() => ({ status: "REFUSED", stage: "guard" })), candidates: many, maxCandidates: 99 });
  assert.equal(r3.attempted, 16, "hard ceiling 16");

  const sender = fakeLive();
  const r4 = await runLiveCycleTopK({ live: sender, candidates: many, maxSends: 2 });
  assert.equal(r4.sends, 2);
  assert.equal(r4.attempted, 2);
  const unknownSend = fakeLive(() => ({ status: "REFUSED", stage: "send", reason: "UNKNOWN" }));
  const r5 = await runLiveCycleTopK({ live: unknownSend, candidates: many });
  assert.equal(r5.attempted, 1, "a send of unknown outcome ends the cycle: never a second bundle on top");
  assert.match(r5.stopReason, /^SEND_UNCONFIRMED: UNKNOWN/);
  assert.equal(r5.broadcastAttempts, 1);
  assert.equal(r5.sends, 0);

  const empty = fakeLive();
  const r6 = await runLiveCycleTopK({ live: empty, candidates: [] });
  assert.deepEqual(empty.calls, [[]]);
  assert.equal(r6.stopReason, "NO_CANDIDATES");

  assert.equal(loadRunnerConfig(ENV0).maxCandidatesPerCycle, 5);
  assert.equal(loadRunnerConfig({ ...ENV0, SOL_JITO_MAX_CANDIDATES_PER_CYCLE: "16" }).maxCandidatesPerCycle, 16);
  for (const bad of ["0", "17", "abc", "2.5", "-1"]) {
    assert.throws(() => loadRunnerConfig({ ...ENV0, SOL_JITO_MAX_CANDIDATES_PER_CYCLE: bad }), RangeError, bad);
  }
  assert.equal(loadRunnerConfig({ ...ENV0, SOL_JITO_MAX_SUBMISSIONS_PER_CYCLE: "9" }).maxSendsPerCycle, 4, "mirrors the executor clamp");
});

test("SOLJITO-9: runScanOnce walks the ranked scanner candidates through the armed runtime", async (t) => {
  const dir = tmp(t);
  const config = loadRunnerConfig(ENV0, { stateDir: dir });
  const scan = await runScanOnce({ env: ENV0, config, rpcClient: fakeRpc(), obligations: [], lstOpportunities: SAMPLE_LST_CLMM_OPPORTUNITIES });
  const ranked = rankLiveCandidates(scan.lstSummary.results);
  assert.ok(ranked.length >= 2, "at least two executable sample arbs");
  const top = ranked[0].opportunityId;
  const live = fakeLive((c) => (c.opportunityId === top ? { status: "REFUSED", stage: "simulate", reason: "SIM_ERR" } : { status: "SENT", stage: "send", reason: "OK" }));
  const res = await runScanOnce({ env: ENV0, config, rpcClient: fakeRpc(), obligations: [], lstOpportunities: SAMPLE_LST_CLMM_OPPORTUNITIES, live });
  assert.equal(res.liveCycle.attempted, 2);
  assert.equal(res.liveCycle.sends, 1);
  assert.deepEqual(live.calls.flat(), [top, ranked[1].opportunityId]);
  assert.equal(res.status.broadcastsAttempted, 1);
  const events = fs.readFileSync(path.join(dir, "events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
  const last = events.at(-1);
  assert.equal(last.liveAttempted, 2);
  assert.equal(last.liveStopReason, "SEND_CAP_REACHED");
});

// =============================================================================
// 6. Review fixes (Gemini cross-provider review of #700)
// =============================================================================

test("review P0: an unconfirmed send (SEND_UNKNOWN -> REFUSED at stage send) stops the walk even when maxSends >= 2", async () => {
  const unknownFirst = fakeLive((c) =>
    c.opportunityId === "c1" ? { status: "REFUSED", stage: "send", reason: "timeout", txSignature: "sig1" } : { status: "SENT", stage: "send", reason: "OK" },
  );
  const res = await runLiveCycleTopK({ live: unknownFirst, candidates: [cand("c1", 3n), cand("c2", 2n), cand("c3", 1n)], maxSends: 2 });
  assert.equal(res.attempted, 1);
  assert.deepEqual(unknownFirst.calls.flat(), ["c1"], "c2 and c3 never touched");
  assert.equal(res.sends, 0);
  assert.equal(res.broadcastAttempts, 1, "the attempted broadcast is still counted");
  assert.match(res.stopReason, /^SEND_UNCONFIRMED: timeout/);
  assert.notEqual(res.stopReason, "SEND_CAP_REACHED");

  // A confirmed send then an unconfirmed one: stop right there, whatever cap remains.
  const second = fakeLive((c) => (c.opportunityId === "c2" ? { status: "REFUSED", stage: "send", reason: "rejected" } : { status: "SENT", stage: "send", reason: "OK" }));
  const res2 = await runLiveCycleTopK({ live: second, candidates: [cand("c1", 3n), cand("c2", 2n), cand("c3", 1n)], maxSends: 4 });
  assert.equal(res2.attempted, 2);
  assert.equal(res2.sends, 1);
  assert.equal(res2.broadcastAttempts, 2);
  assert.deepEqual(second.calls.flat(), ["c1", "c2"]);
  assert.match(res2.stopReason, /^SEND_UNCONFIRMED/);

  // Confirmed sends still run up to the cap.
  const ok = fakeLive();
  const res3 = await runLiveCycleTopK({ live: ok, candidates: [cand("c1", 3n), cand("c2", 2n), cand("c3", 1n)], maxSends: 2 });
  assert.equal(res3.sends, 2);
  assert.equal(res3.stopReason, "SEND_CAP_REACHED");
});

test("review P1: the native loader refuses any key-bearing env on every path; module init strips keys before auto-loading", async () => {
  try {
    await assert.rejects(
      () => K.loadNativeSpeedKernels({ env: { SOL_JITO_LIVE_ARMED: "0", APEX_SOL_PRIVATE_KEY: "[1,2,3,4]" }, importFn: async () => fakeDlmmAddon(), force: true }),
      LiveArmViolationError,
    );
    for (const k of ["APEX_SOL_KEYPAIR_FILE", "SOL_JITO_AUTH_UUID", "MY_MNEMONIC", "X_SECRET_KEY"]) {
      await assert.rejects(() => K.loadNativeSpeedKernels({ env: { ...ENV0, [k]: "x" }, force: true }), LiveArmViolationError, k);
    }
    // An already-loaded registry is no shortcut around the check.
    await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon(), force: true });
    await assert.rejects(() => K.loadNativeSpeedKernels({ env: { ...ENV0, APEX_SOL_PRIVATE_KEY: "x" } }), LiveArmViolationError);
    assert.deepEqual(Object.keys(K.keylessEnv({ A: "1", APEX_SOL_PRIVATE_KEY: "x", SOL_JITO_AUTH_UUID: "u", APEX_SOL_KEYPAIR_FILE: "f" })), ["A"]);
  } finally {
    K.resetNativeSpeedKernels();
  }
  // Module init in a fresh, disarmed process whose env carries a key: the auto-load still runs (on the stripped env).
  const { spawnSync } = await import("node:child_process");
  const modUrl = new URL("../../native_speed_kernels.mjs", import.meta.url).href;
  const child = spawnSync(
    process.execPath,
    ["--input-type=module", "-e", `const m = await import(${JSON.stringify(modUrl)}); process.stdout.write(JSON.stringify(m.nativeSpeedStatus().loaded));`],
    { env: { ...process.env, SOL_JITO_LIVE_ARMED: "0", APEX_SOL_PRIVATE_KEY: "[1,2,3]", APEX_NAPI_DISABLE: "1" }, encoding: "utf8", timeout: 60_000 },
  );
  assert.equal(child.status, 0, child.stderr);
  assert.equal(child.stdout.trim(), "true", "auto-load ran instead of throwing on the key-bearing process env");
});

test("review P1: startRunnerSpeedStack and the producer factory rethrow LiveArmViolationError on a key-bearing env (never swallowed)", async () => {
  const cfg = loadRunnerConfig(ENV0);
  let stackBuilt = 0;
  await assert.rejects(
    () =>
      startRunnerSpeedStack({
        env: { ...ENV0, APEX_SOL_PRIVATE_KEY: "[1,2,3,4]" },
        cfg,
        loadKernels: async () => K.nativeSpeedStatus(),
        createStack: () => {
          stackBuilt += 1;
          return { start() { return this; } };
        },
        log: () => {},
      }),
    LiveArmViolationError,
  );
  assert.equal(stackBuilt, 0);
  // A violation raised inside the kernel load is rethrown too, not logged and skipped.
  await assert.rejects(
    () =>
      startRunnerSpeedStack({
        env: ENV0,
        cfg,
        loadKernels: async () => {
          throw new LiveArmViolationError("planted");
        },
        createStack: () => ({ start() { return this; } }),
        log: () => {},
      }),
    LiveArmViolationError,
  );
  assert.throws(() => createRunnerOpportunityProducer({ env: { ...ENV0, SOL_JITO_AUTH_UUID: "u" } }), LiveArmViolationError);
});

test("review P1: disarmed main() hands only the keyless env to the producer and the speed stack", async (t) => {
  const dir = tmp(t);
  const seen = {};
  const head = { slot: HEAD, blockHeight: 1n, blockhash: "CachedBlockhash111111111111111111111111111111", lastValidBlockHeight: 2n, recentFeeSamples: 1, p50MicroLamportsPerCu: 0n, p75MicroLamportsPerCu: 0n, cached: true };
  let stopped = 0;
  const stack = { cache: { getChainHead: () => head }, snapshot: () => ({ schema: "fake" }), stop: () => { stopped += 1; } };
  const env = {
    SOL_JITO_LIVE_ARMED: "0",
    APEX_SOL_PRIVATE_KEY: "[1,2,3,4]",
    APEX_SOL_KEYPAIR_FILE: "/secret/key.json",
    SOL_JITO_AUTH_UUID: "auth-uuid",
    SOL_RPC_PRIMARY_URL: "https://rpc.fake-solana.test/",
  };
  const res = await solMain(["--state-dir", dir, "--poll-ms", "60000"], env, {
    createProducer: ({ env: e }) => {
      seen.producer = Object.keys(e);
      return null;
    },
    startSpeedStack: async ({ env: e }) => {
      seen.stack = Object.keys(e);
      return { speedStack: stack, rpcClient: null };
    },
  });
  t.after(() => {
    process.removeListener("SIGINT", res.stop);
    process.removeListener("SIGTERM", res.stop);
  });
  try {
    assert.equal(res.ok, true);
    for (const keys of [seen.producer, seen.stack]) {
      assert.ok(Array.isArray(keys) && keys.includes("SOL_RPC_PRIMARY_URL"));
      for (const k of ["APEX_SOL_PRIVATE_KEY", "APEX_SOL_KEYPAIR_FILE", "SOL_JITO_AUTH_UUID"]) assert.ok(!keys.includes(k), k);
    }
    const status = JSON.parse(fs.readFileSync(path.join(dir, "keeper_status.json"), "utf8"));
    assert.equal(status.mode, "DISARMED_DRY_RUN_ONLY");
    assert.equal(status.speedStack.chainHeadSource, "background_cache");
    assert.ok(!JSON.stringify(status).includes("auth-uuid") && !JSON.stringify(status).includes("[1,2,3,4]"));
  } finally {
    await res.stop(); // W68 round 6: stop() drains the in-flight cycle, then releases (a promise)
  }
  assert.equal(stopped, 1);
  process.exitCode = 0;
});

test("review P1: armed main() exits 2 and releases the runtime when the speed stack raises LiveArmViolationError", async (t) => {
  const dir = tmp(t);
  const live = fakeLive();
  const errs = [];
  const res = await solMain(["--state-dir", dir, "--poll-ms", "60000"], ARMED_ENV, {
    createRuntime: async () => live,
    startSpeedStack: async () => {
      throw new LiveArmViolationError("key-bearing env reached the speed stack");
    },
    fetchImpl: fakeFetch().fetch,
    stderr: (s) => errs.push(s),
  });
  assert.equal(res.ok, false);
  assert.equal(res.exitCode, 2);
  assert.equal(live.released, 1, "lock released");
  assert.equal(live.started, 0, "never started");
  assert.equal(live.calls.length, 0, "no cycle ran");
  process.exitCode = 0;
});

test("review P2-1: two pools of one (LST, venue) get distinct ids; repeated or malformed pool accounts are refused", () => {
  const config = P.loadProducerConfig({});
  const twoNoAddr = snapshotDoc({ pools: [orcaDiscountPool(), orcaDiscountPool({ buy: buyView(1_157_000_000n, 20_000_000_000_000n) })] });
  const a = P.produceFromSnapshot({ doc: twoNoAddr, headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(a.producedCount, 2);
  const ids = a.lstOpportunities.map((o) => o.opportunityId);
  assert.equal(new Set(ids).size, 2, ids.join());
  assert.deepEqual([...ids].sort(), ["live-JitoSOL-orca_whirlpool-p0-discount-310000101", "live-JitoSOL-orca_whirlpool-p1-discount-310000101"]);

  const twoAddr = snapshotDoc({ pools: [orcaDiscountPool({ address: ADDR.orca }), orcaDiscountPool({ address: ADDR.orca2, buy: buyView(1_157_000_000n, 20_000_000_000_000n) })] });
  const b = P.produceFromSnapshot({ doc: twoAddr, headSlot: HEAD, config, jitoConfig: JITO });
  assert.deepEqual(new Set(b.lstOpportunities.map((o) => o.opportunityId)), new Set([`live-JitoSOL-orca_whirlpool-${ADDR.orca}-discount-310000101`, `live-JitoSOL-orca_whirlpool-${ADDR.orca2}-discount-310000101`]));
  for (const o of b.lstOpportunities) assert.ok(o.opportunityId.length <= P.MAX_OPPORTUNITY_ID_CHARS);

  const dup = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool({ address: ADDR.orca }), orcaDiscountPool({ address: ADDR.orca })] }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(dup.producedCount, 1);
  assert.equal(dup.rejections.counts.DUPLICATE_POOL, 1);
  const bad = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool({ address: "not a pubkey 0OIl" })] }), headSlot: HEAD, config, jitoConfig: JITO });
  assert.equal(bad.producedCount, 0);
  assert.equal(bad.rejections.counts.INVALID_POOL_ADDRESS, 1);
});

test("review P2-2: SOL_JITO_TARGET_TIP_SHARE_BP=10000 is accepted and clamped by the max tip share, as in the tip engine", () => {
  const jito = loadRunnerConfig({ ...ENV0, SOL_JITO_TARGET_TIP_SHARE_BP: "10000" }).jitoConfig;
  assert.equal(jito.targetTipShareBp, 10_000n);
  const out = P.produceFromSnapshot({ doc: snapshotDoc({ pools: [orcaDiscountPool()] }), headSlot: HEAD, config: P.loadProducerConfig({}), jitoConfig: { ...jito, currentSlot: HEAD } });
  assert.equal(out.producedCount, 1, JSON.stringify(out.rejections));
  const e = out.lstOpportunities[0].producer.exact;
  const preTip = e.surplusLamports - e.baseFeeLamports - e.priorityFeeLamports;
  assert.equal(e.tipLamports, (preTip * 7_500n) / 10_000n, "clamped to the default 75 % max share");
  assert.equal(P.competitiveTipLamports({ preTipLamports: 2n * SOL, tipShareBps: 10_000n }), 1_500_000_000n);
  assert.equal(P.competitiveTipLamports({ preTipLamports: 2n * SOL, tipShareBps: 10_000n, maxTipShareBps: 9_500n }), 1_900_000_000n);
  assert.throws(() => P.competitiveTipLamports({ preTipLamports: SOL, tipShareBps: 10_001n }), RangeError);
  // The scanner agrees: it calibrates the same candidate executable.
  const scanned = evaluateLstClmmArb(out.lstOpportunities[0], { ...jito, currentSlot: HEAD });
  assert.equal(scanned.executable, true, scanned.reason);
});

test("review P2-3: only the repository bridge counts as fee-power capable without the probe; self-test failure clears families; bruteWindow < 2 throws", async (t) => {
  const dir = tmp(t);
  // A real (non-injected) module at another path that claims nativeLoaded but has no `solana_dlmm_fee_power_max` probe.
  const modPath = path.join(dir, "impostor_bridge.mjs");
  fs.writeFileSync(
    modPath,
    [
      "export const nativeLoaded = true;",
      `export const speed_stack_contract = () => ${JSON.stringify(K.speedStackContract())};`,
      `export const solana_amm_contract = () => ${JSON.stringify(K.solanaAmmContract())};`,
      "export const solana_dlmm_quote = () => { throw new Error('never asked for power > 0'); };",
      "",
    ].join("\n"),
  );
  try {
    const st = await K.loadNativeSpeedKernels({ env: ENV0, specifiers: [pathToFileURL(modPath).href], force: true });
    assert.equal(st.kernels.solana_dlmm_quote, "native");
    assert.equal(st.dlmmFeePowerNative, false, "a non-bridge module needs the probe");
    assert.equal(K.solanaDlmmQuote(1_000_000n, { ...POWER_POOL, baseFeePowerFactor: 2n }).impl, "js");

    const bad = await K.loadNativeSpeedKernels({ env: ENV0, importFn: async () => fakeDlmmAddon({ legacy: true }), force: true, selfTest: true });
    assert.equal(bad.selfTest.passed, false);
    assert.deepEqual(bad.families, { speed_stack: false, solana_amm: false }, "status reflects the JS fallback");
    assert.equal(bad.nativeLoaded, false);
  } finally {
    K.resetNativeSpeedKernels();
  }
  for (const w of [0n, 1n, -3n]) {
    assert.throws(() => P.searchOptimalBorrow({ evaluate: () => ({ value: 1n }), minBorrow: 1n, maxBorrow: 100n, step: 1n, bruteWindow: w }), RangeError, String(w));
  }
  const ok = P.searchOptimalBorrow({ evaluate: (b) => ({ value: -((b - 40n) ** 2n) }), minBorrow: 1n, maxBorrow: 100n, step: 1n, bruteWindow: 2n });
  assert.equal(ok.borrow, 40n);
});
