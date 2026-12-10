/**
 * W69 round 3 (test-only): seeded random KLend liquidation cases for the fixed-point golden + property tests.
 * A case is plain JSON (BigInts as strings). `decodedWorld(case)` builds the evaluator's decoded obligation / reserves / market;
 * `rustInput(case, ...)` is the input of the Rust reference (`test/golden/klend_fixed_point_ref`, fixed =1.23.1).
 */
import { base58Encode } from "../../live_pool_snapshot_writer.mjs";

export const ONE = 1n << 60n;
export const MAIN = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF";
const ZERO = "11111111111111111111111111111111";
const U64_MAX = (1n << 64n) - 1n;
const key = (n) => base58Encode(Buffer.alloc(32, n));

/** splitmix64 on BigInt: deterministic across platforms. */
export function rng(seed) {
  let s = BigInt.asUintN(64, BigInt(seed));
  const next = () => {
    s = BigInt.asUintN(64, s + 0x9e3779b97f4a7c15n);
    let z = s;
    z = BigInt.asUintN(64, (z ^ (z >> 30n)) * 0xbf58476d1ce4e5b9n);
    z = BigInt.asUintN(64, (z ^ (z >> 27n)) * 0x94d049bb133111ebn);
    return z ^ (z >> 31n);
  };
  const big = (lo, hi) => {
    const span = BigInt(hi) - BigInt(lo) + 1n;
    let x = 0n;
    for (let i = 0; i < 4; i++) x = (x << 64n) | next();
    return BigInt(lo) + (x % span);
  };
  return { big, int: (lo, hi) => Number(big(lo, hi)), unit: () => Number(next() >> 11n) / 2 ** 53, pick: (a) => a[Number(big(0, a.length - 1))] };
}

/** One random case, biased to sit near the liquidation threshold (fractional bonus) with every rounding path reachable. */
export function genCase(r, id) {
  const inGroup = r.int(0, 3) === 0;
  const nd = r.int(1, 3);
  const nb = inGroup ? 1 : r.int(1, 2);
  const deposits = [];
  let unhealthyUsd = 0;
  const groupThrPct = r.int(55, 92);
  for (let i = 0; i < nd; i++) {
    const decimals = r.pick([0, 6, 9]);
    const priceSf = r.big(ONE / 100n, 3_000n * ONE);
    const collSupply = r.big(10n, 10n ** BigInt(decimals + r.int(1, 7)));
    const deposited = r.big(1n, collSupply);
    const liqSf = (collSupply * r.big(ONE, (ONE * 3n) / 2n)) ;
    const liqUnits = liqSf >> 60n;
    const mode = r.int(0, 9);
    const available = mode === 0 ? 0n : mode === 1 ? r.big(0n, 50n < liqUnits ? 50n : liqUnits) : r.big(0n, liqUnits);
    const feesSf = r.big(0n, 5n * ONE);
    const borrowedSf = liqSf - available * ONE + feesSf;
    const thrPct = r.int(40, 90);
    const minBonus = r.int(0, 500);
    const v = ((Number(deposited) * Number(liqSf)) / Number(ONE) / Number(collSupply)) * (Number(priceSf) / Number(ONE)) / 10 ** decimals;
    unhealthyUsd += (v * (inGroup ? groupThrPct : thrPct)) / 100;
    deposits.push({ deposited, available, borrowedSf, feesSf, collSupply, priceSf, decimals, thrPct, minBonus, maxBonus: r.int(minBonus, 2_000), feePct: r.pick([0, 2, 10, 20, 50, 100]) });
  }
  const borrows = [];
  const target = unhealthyUsd * (0.97 + 0.3 * r.unit());
  const weights = Array.from({ length: nb }, () => 0.2 + r.unit());
  const wsum = weights.reduce((a, b) => a + b, 0);
  for (let i = 0; i < nb; i++) {
    const decimals = r.pick([0, 6, 9]);
    const priceSf = r.big(ONE / 100n, 3_000n * ONE);
    const bfPct = r.pick([100, 100, 100, 110, 125, 150]);
    const usd = (target * weights[i]) / wsum / ((inGroup ? 100 : bfPct) / 100);
    const units = (usd / (Number(priceSf) / Number(ONE))) * 10 ** decimals;
    const borrowedSf = BigInt(Math.max(1, Math.floor(units * 2 ** 20))) * (1n << 40n) + r.big(0n, (1n << 40n) - 1n);
    const minBonus = r.int(0, 500);
    borrows.push({ borrowedSf, oblRateBsf: ONE, reserveRateBsf: ONE + r.big(0n, ONE / 1_000n), priceSf, decimals, bfPct, minBonus, maxBonus: r.int(minBonus, 2_000) });
  }
  const s = (o) => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, typeof v === "bigint" ? v.toString() : v]));
  return {
    id, inGroup, groupThrPct, groupMaxBonus: r.pick([0, 300, 800, 1_500, 2_500]),
    closeFactorPct: r.int(5, 50), insolvencyPct: r.int(85, 98),
    maxAtOnce: r.pick([1_000_000_000n, r.big(1n, 5_000n)]).toString(), minFullLiq: r.pick([0n, 2n, r.big(0n, 2_000n)]).toString(),
    skipLtv: r.pick([U64_MAX, r.big(0n, 100n)]).toString(), skipBf: r.pick([U64_MAX, r.big(0n, 100n)]).toString(),
    deposits: deposits.map(s), borrows: borrows.map(s),
  };
}

/** obligation.rs:956-970 accrue_interest: U256 amount x new / former (the borrowed_amount_sf refresh_obligation uses). */
export const accruedSf = (b) => (BigInt(b.borrowedSf) * BigInt(b.reserveRateBsf)) / BigInt(b.oblRateBsf);
export const depositKey = (i) => key(10 + i);
export const borrowKey = (i) => key(20 + i);
/** A borrow with `sameAs: j` lives in deposit j's reserve (same-reserve liquidation, round 4); otherwise its own reserve. */
export const borrowReserveKey = (c, i) => (c.borrows[i].sameAs === undefined ? borrowKey(i) : depositKey(c.borrows[i].sameAs));

/** The evaluator's decoded world for a case. */
export function decodedWorld(c) {
  const common = { lendingMarket: MAIN, emergencyMode: 0, stale: 0, priceStatus: 0b10_0011, marketPriceTs: 1_000n, maxAgePriceSeconds: 60n, feesSf: 0n,
    oracles: { scope: key(3), pyth: ZERO, switchboardPrice: ZERO, switchboardTwap: ZERO }, scopePriceChain: [1, 0xffff, 0xffff, 0xffff],
    scopeTwapChain: [0xffff, 0xffff, 0xffff, 0xffff], maxTwapDivergenceBps: 0n, maxAgeTwapSeconds: 0n, elevationGroups: c.inGroup ? [1] : [],
    flashLoanFeeSf: 0n, farmCollateral: ZERO, farmDebt: ZERO, borrowFactorPct: 100n, protocolLiquidationFeePct: 0, liquidationThresholdPct: 0,
    availableAmount: 0n, borrowedAmountSf: 0n, collateralSupply: 0n, cumulativeBorrowRateBsf: ONE };
  const reserves = new Map();
  c.deposits.forEach((d, i) => reserves.set(depositKey(i), { ...common, mint: key(40 + i), marketPriceSf: BigInt(d.priceSf), mintDecimals: BigInt(d.decimals),
    availableAmount: BigInt(d.available), borrowedAmountSf: BigInt(d.borrowedSf), feesSf: BigInt(d.feesSf), collateralSupply: BigInt(d.collSupply),
    liquidationThresholdPct: d.thrPct, protocolLiquidationFeePct: d.feePct, minLiquidationBonusBps: d.minBonus, maxLiquidationBonusBps: d.maxBonus }));
  c.borrows.forEach((b, i) => {
    if (b.sameAs !== undefined) {
      // one reserve: its liquidity state is the deposit's; price / decimals / bonus bounds must agree (sameReserveCase copies them)
      const d = c.deposits[b.sameAs];
      for (const k of ["priceSf", "decimals", "minBonus", "maxBonus"]) if (String(b[k]) !== String(d[k])) throw new Error(`sameAs ${k} mismatch`);
      Object.assign(reserves.get(depositKey(b.sameAs)), { borrowFactorPct: BigInt(b.bfPct), cumulativeBorrowRateBsf: BigInt(b.reserveRateBsf) });
      return;
    }
    reserves.set(borrowKey(i), { ...common, mint: key(60 + i), marketPriceSf: BigInt(b.priceSf), mintDecimals: BigInt(b.decimals),
      borrowFactorPct: BigInt(b.bfPct), cumulativeBorrowRateBsf: BigInt(b.reserveRateBsf), availableAmount: 1_000_000n, collateralSupply: 1_000_000n,
      minLiquidationBonusBps: b.minBonus, maxLiquidationBonusBps: b.maxBonus });
  });
  const market = { emergencyMode: 0, closeFactorPct: c.closeFactorPct, insolvencyLtvPct: c.insolvencyPct, minFullLiquidationUsd: BigInt(c.minFullLiq),
    maxLiquidatableUsdAtOnce: BigInt(c.maxAtOnce), priceTriggeredLiquidationDisabled: 0, minValueSkipLtvChecksUsd: BigInt(c.skipLtv),
    minValueSkipBfChecksUsd: BigInt(c.skipBf), permissioningAuthority: ZERO,
    groups: new Map(c.inGroup ? [[1, { maxLiquidationBonusBps: c.groupMaxBonus, liquidationThresholdPct: c.groupThrPct, debtReserve: borrowKey(0) }]] : []) };
  const obligation = { lendingMarket: MAIN, elevationGroup: c.inGroup ? 1 : 0, referrer: ZERO,
    deposits: c.deposits.map((d, i) => ({ reserve: depositKey(i), depositedAmount: BigInt(d.deposited) })),
    borrows: c.borrows.map((b, i) => ({ reserve: borrowReserveKey(c, i), cumulativeBorrowRateBsf: BigInt(b.oblRateBsf), borrowedAmountSf: BigInt(b.borrowedSf) })) };
  return { obligation, market, reserves };
}

/** Input of the Rust reference for (case, withdraw index, repay index, liquidity_amount). */
export function rustInput(c, withdrawIdx, repayIdx, liquidityAmount) {
  return {
    inGroup: c.inGroup, groupMaxBonus: c.groupMaxBonus,
    deposits: c.deposits.map((d) => ({ deposited: d.deposited, available: d.available, borrowedSf: d.borrowedSf, feesSf: d.feesSf, collSupply: d.collSupply,
      priceSf: d.priceSf, decimals: String(d.decimals), thrPct: String(c.inGroup ? c.groupThrPct : d.thrPct), minBonus: d.minBonus, maxBonus: d.maxBonus, feePct: d.feePct })),
    borrows: c.borrows.map((b) => ({ borrowedSf: accruedSf(b).toString(), priceSf: b.priceSf, decimals: String(b.decimals), bfPct: String(b.bfPct), minBonus: b.minBonus, maxBonus: b.maxBonus })),
    withdrawIdx, repayIdx, closeFactorPct: String(c.closeFactorPct), insolvencyPct: String(c.insolvencyPct), maxAtOnce: c.maxAtOnce, minFullLiq: c.minFullLiq,
    liquidityAmount: String(liquidityAmount),
    ...(c.borrows[repayIdx].sameAs === withdrawIdx ? { sameReserve: true } : {}),
  };
}

/**
 * Round 4: a genCase whose borrow 0 is moved into deposit 0's reserve (same-reserve liquidation). The borrow keeps its USD
 * value in the deposit's units, price, decimals and bonus bounds; the reserve's total borrow is raised to cover it by moving
 * whole units out of `available` (total supply unchanged) when the reserve has them.
 */
export function sameReserveCase(r, id) {
  const c = genCase(r, id);
  const d = c.deposits[0];
  const b = c.borrows[0];
  const pb = BigInt(b.priceSf), pd = BigInt(d.priceSf);
  const borrowedSf = (BigInt(b.borrowedSf) * pb * 10n ** BigInt(d.decimals)) / (pd * 10n ** BigInt(b.decimals)) || 1n;
  const need = (borrowedSf * BigInt(b.reserveRateBsf)) / BigInt(b.oblRateBsf);
  let available = BigInt(d.available), resBorrowed = BigInt(d.borrowedSf);
  if (resBorrowed < need) {
    const k = (need - resBorrowed + ONE - 1n) / ONE;
    if (k <= available) [available, resBorrowed] = [available - k, resBorrowed + k * ONE];
  }
  c.deposits[0] = { ...d, available: available.toString(), borrowedSf: resBorrowed.toString() };
  c.borrows[0] = { ...b, borrowedSf: borrowedSf.toString(), priceSf: d.priceSf, decimals: d.decimals, minBonus: d.minBonus, maxBonus: d.maxBonus, sameAs: 0 };
  return c;
}

/** Codex round-2 fixture (PR #844 @ a48ec472): $1, 0 dp, 1,129 shares on 2,258 available, 2,030 debt, 80 %, CF 10 %, 95 %, 100/1,500 bp, 10 % fee. */
export const CODEX_R2_CASE = Object.freeze({
  id: "codex_r2_bonus_boundary", inGroup: false, groupThrPct: 0, groupMaxBonus: 0, closeFactorPct: 10, insolvencyPct: 95, maxAtOnce: "1000000", minFullLiq: "0",
  skipLtv: U64_MAX.toString(), skipBf: U64_MAX.toString(),
  deposits: [{ deposited: "1129", available: "2258", borrowedSf: "0", feesSf: "0", collSupply: "1129", priceSf: ONE.toString(), decimals: 0, thrPct: 80, minBonus: 100, maxBonus: 1_500, feePct: 10 }],
  borrows: [{ borrowedSf: (2_030n * ONE).toString(), oblRateBsf: ONE.toString(), reserveRateBsf: ONE.toString(), priceSf: ONE.toString(), decimals: 0, bfPct: 100, minBonus: 100, maxBonus: 1_500 }],
});

/**
 * Codex round-4 cases (PR #844 @ 030886b2): CODEX_R2_CASE with its borrow moved into its deposit reserve. Reserve total supply
 * stays ~2,258 (2 units per share); only the available / borrowed split differs. klend repays 203 BEFORE it redeems.
 *   A: 20 available + 2,238 borrowed -> pre-repay cap 10 shares (false WITHDRAW_RESERVE_ILLIQUID); post-repay 109 -> 218.
 *   B: 225 available + (2033 x 2^60 - 1) borrowed -> pre-repay rate redeems 217; post-repay (repay 203 >= settle) 218.
 */
const codexR4 = (id, available, reserveBorrowedSf) => Object.freeze({ ...CODEX_R2_CASE, id,
  deposits: [{ ...CODEX_R2_CASE.deposits[0], available: available.toString(), borrowedSf: reserveBorrowedSf.toString() }],
  borrows: [{ ...CODEX_R2_CASE.borrows[0], sameAs: 0 }] });
export const CODEX_R4_ILLIQUID_CASE = codexR4("codex_r4_same_reserve_illiquid", 20n, 2_238n * ONE);
export const CODEX_R4_217_CASE = codexR4("codex_r4_same_reserve_217", 225n, 2_033n * ONE - 1n);
