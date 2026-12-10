/**
 * W69 (Lane B) — Codex REQUEST_CHANGES on PR #844 at a48ec472 (round 3): the evaluator floored klend's liquidation bonus to
 * whole bp and used integer `v x pct / 100`, assuming each floor is a lower bound. The protocol fee `W - W / (1 + b)` rises
 * with b, so the floored bonus under-charged the fee: 220 predicted vs klend's 218. The evaluator now runs klend's own
 * Fraction (U68F60) path. Evidence, offline:
 *   1. Codex's fixture: bonus bits 114168843414566424, 111 seized, fee 2 shares, 218 (a48ec472: 220, fee 1);
 *   2. golden vectors from the Rust reference (test/golden/klend_fixed_point_ref: klend c3258aaa arithmetic on fixed 1.23.1,
 *      fixed-macro 1.2.0, uint 0.9.5 = klend's Cargo.lock) — 161 seeded cases, evaluator rows + random asks, bit-for-bit;
 *   3. a property test over fresh random cases against a faithful restatement of klend's math written here from the source.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import { CODEX_R2_CASE, ONE, accruedSf, borrowKey, borrowReserveKey, decodedWorld, depositKey, genCase, rng } from "../helpers/klend_fixed_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const GOLD = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_fixed_point_golden.v1.json"), "utf8"));
const F = K.KlendFraction;
const B = (x) => BigInt(x);

function evaluate(c) {
  try {
    return { row: K.evaluateKlendObligation({ address: "golden", ...decodedWorld(c), clockUnixTs: 1_000n, obligationSlot: 1n, reserveSlot: 1n }) };
  } catch (e) {
    if (!e.code) throw e;
    return { code: e.code };
  }
}

// ------------------------------------------------------------------------------------------ 1. Codex fixture

test("1. Codex repro (1,129 shares / 2,258 avail, 2,030 debt, 80 %, CF 10 %, 100-1,500 bp, 10 % fee): klend bonus bits, 111 seized, fee 2, 218 (was 220)", () => {
  const { row } = evaluate(CODEX_R2_CASE);
  const L = row.kaminoLiquidation;
  assert.equal(L.expectedWithdrawLiquidity, 218n, "a48ec472 returned 220");
  assert.equal(L.protocolFeeCollateral, 2n, "ceil((111 - 111 / 1.0990..) x 10 %) = 2 (a floored 990 bp gave 1)");
  assert.equal(L.expectedWithdrawCollateral, 111n);
  assert.equal(L.liquidityAmount, 203n, "klend's max is 202.99..; ceil(max) is clamped back to it on chain");
  assert.equal(row.liqBonusRateSf, 114168843414566424n, "U68F60 bits of 1 - debt / deposited (Codex: ~990.256864 bp)");
  assert.equal(row.liqBonusBp, 990n);
  const g = GOLD.vectors.find((v) => v.case.id === "codex_r2_bonus_boundary");
  assert.equal(g.evalExpected.redeemedLiquidity, "218");
  assert.equal(g.evalExpected.bonusSf, "114168843414566424");
});

test("1. KlendFraction is fixed's truncating U68F60 and fraction!(0.99) is fixed-macro's bits", () => {
  assert.equal(F.mul(3n, ONE + ONE / 2n), 4n, "4.5 ulp -> 4 (wide product, truncate)");
  assert.equal(F.div(7n, 2n * ONE), 3n);
  assert.equal(F.fromBps(500), ((500n << 60n) / 10_000n));
  assert.ok(F.fromBps(500) * 10_000n < 500n << 60n, "from_bps(500) is just below 5 %");
  assert.equal(K.KLEND_FRACTION_0_99, 1141392289560778506n);
  assert.throws(() => F.sub(1n, 2n), { code: "FIXED_POINT_OVERFLOW" });
  assert.throws(() => F.mul(1n << 127n, 1n << 70n), { code: "FIXED_POINT_OVERFLOW" });
  assert.throws(() => F.div(1n, 0n), { code: "FIXED_POINT_OVERFLOW" });
});

// ------------------------------------------------------------------------------------------ 2. Rust golden vectors

test("2. golden fixture is pinned to klend c3258aaa on fixed 1.23.1 / fixed-macro 1.2.0 / uint 0.9.5 and covers every branch", () => {
  assert.equal(GOLD.klend.rev, "c3258aaab68c1820fb0e34cab33d0d5e09ebf118");
  assert.deepEqual(GOLD.crates, { fixed: "1.23.1", "fixed-macro": "1.2.0", uint: "0.9.5" });
  const lock = fs.readFileSync(path.join(HERE, "../golden/klend_fixed_point_ref/Cargo.lock"), "utf8");
  for (const [n, v] of Object.entries(GOLD.crates)) assert.match(lock, new RegExp(`name = "${n}"\\r?\\nversion = "${v.replace(/\./g, "\\.")}"`));
  const kinds = GOLD.vectors.map((v) => v.evaluator.kind === "refused" ? v.evaluator.code : v.evaluator.kind);
  for (const k of ["row", "healthy", "WITHDRAW_RESERVE_ILLIQUID", "LIQUIDATION_TOO_SMALL", "BAD_DEBT_UNSUPPORTED"]) assert.ok(kinds.includes(k), k);
  const exp = GOLD.vectors.flatMap((v) => [v.evalExpected, v.randomAsk?.expected]).filter((e) => e?.tlvSf);
  assert.ok(exp.some((e) => B(e.tlvSf) > B(e.depositValuesSf[0])) && exp.some((e) => B(e.tlvSf) < B(e.depositValuesSf[0])));
  assert.ok(exp.filter((e) => (B(e.bonusSf) * 10_000n) % ONE !== 0n).length > 100, "fractional-bp bonuses");
  assert.ok(GOLD.vectors.some((v) => v.case.inGroup) && GOLD.vectors.some((v) => v.case.minFullLiq !== "0"));
});

test("2. evaluator == Rust reference on every golden case (health, bonus bits, values, seized shares, fee, redeemed liquidity)", () => {
  let rows = 0;
  for (const v of GOLD.vectors) {
    const id = v.case.id;
    const got = evaluate(v.case);
    // the verdict and the instruction amount are pinned
    if (v.evaluator.kind === "refused") assert.equal(got.code, v.evaluator.code, id);
    else if (v.evaluator.kind === "healthy") assert.equal(got.row?.liquidatable, false, id);
    else assert.equal(got.row?.kaminoLiquidation.liquidityAmount, B(v.evaluator.ask), id);
    // klend's health verdict
    assert.equal(v.evaluator.kind === "healthy", v.health.healthy, `${id} healthy`);
    assert.equal(v.evaluator.code === "BAD_DEBT_UNSUPPORTED", v.health.badDebt, `${id} bad debt`);
    if (v.evaluator.kind !== "row") continue;
    rows++;
    const { row } = got;
    const e = v.evalExpected;
    const L = row.kaminoLiquidation;
    assert.deepEqual([row.deposited, row.unhealthy, row.debt, row.bfDebt], [e.depositedSf, e.unhealthySf, e.debtSf, e.bfDebtSf].map(B), `${id} refresh_obligation`);
    assert.equal(row.liqBonusRateSf, B(e.bonusSf), `${id} bonus`);
    assert.equal(L.withdrawReserve, depositKey(v.evaluator.withdrawIdx));
    assert.equal(L.repayReserve, borrowReserveKey(v.case, v.evaluator.repayIdx));
    assert.equal(L.expectedWithdrawCollateral, B(e.withdrawAmount), `${id} withdraw`);
    assert.equal(L.protocolFeeCollateral, B(e.protocolFeeCollateral), `${id} fee`);
    assert.equal(L.expectedWithdrawLiquidity, B(e.redeemedLiquidity), `${id} redeemed`);
    assert.equal(L.expectedWithdrawLiquidity, B(e.receivedLiquidityEquivalent), `${id} nothing kept`);
    assert.ok(B(e.repayAmount) <= L.liquidityAmount, `${id} klend never takes more than the ask`);
  }
  assert.ok(rows >= 60, `${rows} liquidatable golden rows`);
});

test("2. klendLiquidationRedeemOutcome + KlendFraction == Rust reference for random asks (all calculate_liquidation_amounts branches)", () => {
  let n = 0;
  for (const v of GOLD.vectors) {
    const ra = v.randomAsk;
    if (!ra || ra.expected.error || ra.expected.badDebt || ra.expected.healthy) continue;
    const e = ra.expected;
    const c = v.case;
    const b = c.borrows[ra.repayIdx];
    const borrowedSf = accruedSf(b);
    const { reserves } = decodedWorld(c);
    const fullLiquidation = B(e.borrowValuesSf[ra.repayIdx]) < B(c.minFullLiq) << 60n;
    if (!fullLiquidation) {
      // max_liquidatable_borrowed_amount (liquidation_operations.rs:52-74) on KlendFraction
      const userLtv = F.div(B(e.bfDebtSf), B(e.depositedSf));
      const cf = userLtv > F.fromPercent(c.insolvencyPct) ? ONE : F.fromPercent(c.closeFactorPct);
      const bv = B(e.borrowValuesSf[ra.repayIdx]);
      let mv = F.mul(B(e.debtSf), cf);
      if (bv < mv) mv = bv;
      if (F.fromNum(B(c.maxAtOnce)) < mv) mv = F.fromNum(B(c.maxAtOnce));
      assert.equal(F.mul(borrowedSf, F.div(mv, bv)), B(e.maxLiquidatableSf), `${c.id} max liquidatable`);
    }
    const o = K.klendLiquidationRedeemOutcome({ withdrawRes: reserves.get(depositKey(ra.withdrawIdx)), depositedShares: B(c.deposits[ra.withdrawIdx].deposited),
      depositValueSf: B(e.depositValuesSf[ra.withdrawIdx]), repayValueSf: B(e.borrowValuesSf[ra.repayIdx]), borrowedSf,
      debtLiquidationSf: B(e.debtLiquidationSf), bonusRateSf: B(e.bonusSf), fullLiquidation, sameReserve: e.sameReserve === true });
    assert.deepEqual(
      [o.tlvSf, o.settleSf, o.repayAmount, o.withdrawShares, o.protocolFeeShares, o.liquidatorShares, o.redeemableShares, o.redeemedShares, o.redeemedLiquidity, o.liquidityEquivalent],
      [e.tlvSf, e.settleSf, e.repayAmount, e.withdrawAmount, e.protocolFeeCollateral, e.liquidatorCollateral, e.redeemable, e.redeemedCollateral, e.redeemedLiquidity, e.receivedLiquidityEquivalent].map(B),
      `${c.id} ask ${ra.ask}`);
    n++;
  }
  assert.ok(n >= 100, `${n} random-ask vectors`);
});

// ------------------------------------------------------------------------------------------ 3. property test vs restatement

// Faithful restatement of klend c3258aaa written from the source (independent of the module under test). Fraction bits are
// u128 BigInts; `fixed` Mul / Div truncate.
const R = {
  mul: (a, b) => (a * b) >> 60n,
  div: (a, b) => (a << 60n) / b,
  pct: (p) => (BigInt(p) << 60n) / 100n, // utils/fraction.rs:120-123
  bps: (b) => (BigInt(b) << 60n) / 10_000n, // :125-129
  ceil: (a) => (a + ONE - 1n) >> 60n,
  min: (a, b) => (a < b ? a : b),
  max: (a, b) => (a > b ? a : b),
};
function restate(c, withdrawIdx, repayIdx, ask) {
  const rates = c.deposits.map((d) => {
    const total = (B(d.available) << 60n) + B(d.borrowedSf) - B(d.feesSf); // reserve.rs:1277-1282
    return B(d.collSupply) === 0n || total === 0n ? { s: 1n, l: ONE } : { s: B(d.collSupply), l: total }; // :1559-1568
  });
  const mv = (sf, x) => (sf * B(x.priceSf)) / (10n ** B(x.decimals) * ONE); // reserve.rs:1370-1373
  const c2lF = (r, cF) => ((cF * r.l) >> 60n) / r.s; // reserve.rs:1629-1657
  const c2l = (r, n) => c2lF(r, n << 60n) >> 60n; // :1598-1601
  let dep = 0n, unh = 0n, debt = 0n, bf = 0n;
  const dv = c.deposits.map((d, i) => {
    const v = mv(c2lF(rates[i], B(d.deposited) << 60n), d);
    dep += v;
    unh += R.mul(v, R.pct(c.inGroup ? c.groupThrPct : d.thrPct)); // lending_operations.rs:1698-1701
    return v;
  });
  const bvs = c.borrows.map((b) => {
    const v = mv(accruedSf(b), b);
    debt += v;
    bf += R.mul(v, c.inGroup ? ONE : R.max(ONE, R.pct(b.bfPct))); // lending_operations.rs:1843-1854
    return v;
  });
  const ltv = R.div(bf, dep), maxLtv = R.div(unh, dep), noBf = R.div(debt, dep); // obligation.rs:249-267
  if (ltv < maxLtv) return { healthy: true };
  if (noBf >= K.KLEND_FRACTION_0_99) return { badDebt: true };
  const cw = c.deposits[withdrawIdx], cd = c.borrows[repayIdx];
  const g = c.groupMaxBonus;
  const emode = c.inGroup && !(g > cw.maxBonus || g > cd.maxBonus || g === 0) ? g : 65_535; // liquidation_operations.rs:286-319
  const bonus = R.min(R.min(R.max(R.bps(Math.max(cw.minBonus, cd.minBonus)), ltv - maxLtv), R.bps(Math.min(Math.max(cw.maxBonus, cd.maxBonus), emode))), ONE - noBf);
  if (ask === undefined) return { bonus };
  const mult = bonus + ONE;
  const borrowed = accruedSf(cd), bv = bvs[repayIdx], cv = dv[withdrawIdx];
  const dlt = R.min(B(ask) << 60n, borrowed);
  const full = bv < B(c.minFullLiq) << 60n;
  let dl;
  if (full) dl = borrowed; // :118-134
  else {
    const cf = ltv > R.pct(c.insolvencyPct) ? ONE : R.pct(c.closeFactorPct);
    const m = R.min(R.min(R.mul(debt, cf), bv), B(c.maxAtOnce) << 60n);
    dl = R.min(R.mul(borrowed, R.div(m, bv)), dlt); // :52-74, 136-137
  }
  const tlv = R.mul(R.mul(bv, R.div(dl, borrowed)), mult); // :140-143
  const deposited = B(cw.deposited);
  let w;
  if (tlv >= cv) w = deposited; // :329-351
  else {
    const f = R.mul(deposited << 60n, R.div(tlv, cv));
    w = full && f < ONE ? 1n : f >> 60n; // :352-371
  }
  const a = w << 60n;
  const fee = R.min(R.ceil(R.mul(a - R.div(a, mult), R.pct(cw.feePct))), w); // :821-845, lending_operations.rs:2630-2637
  const r = rates[withdrawIdx];
  const avail = B(cw.available);
  const ce = R.ceil(((((avail << 60n) * r.s) << 60n) + r.l - 1n) / r.l); // reserve.rs:1694-1701, 1733-1736
  const redeemable = c2l(r, ce) <= avail ? ce : (((r.s * avail) << 120n) / r.l) >> 60n; // reserve.rs:396-405, 1704-1730
  const red = R.min(w - fee, R.min(w, redeemable)); // lending_operations.rs:2330-2333, 2643
  return { bonus, withdraw: w, fee, redeemed: red, redeemedLiquidity: red === 0n ? 0n : c2l(r, red), kept: w - fee - red };
}

test("3. property: fresh random cases — evaluator == restatement of klend's Fraction math (health, bonus, shares, fee, liquidity)", () => {
  const seed = BigInt(process.env.APEX_KLEND_PROP_SEED ?? "0x8443");
  const r = rng(seed);
  const N = Number(process.env.APEX_KLEND_PROP_N ?? 1_500);
  const seen = { row: 0, healthy: 0, refused: 0 };
  for (let i = 0; i < N; i++) {
    const c = genCase(r, `p${i}`);
    const got = evaluate(c);
    const base = restate(c, 0, 0);
    if (got.code === "BAD_DEBT_UNSUPPORTED") assert.equal(base.badDebt, true, `${c.id} seed ${seed}`);
    else if (got.row && !got.row.liquidatable) assert.equal(base.healthy, true, `${c.id} seed ${seed}`);
    else assert.ok(!base.healthy && !base.badDebt, `${c.id} seed ${seed}`);
    if (!got.row?.liquidatable) {
      seen[got.code ? "refused" : "healthy"]++;
      continue;
    }
    seen.row++;
    const L = got.row.kaminoLiquidation;
    const wi = c.deposits.findIndex((_, j) => depositKey(j) === L.withdrawReserve);
    const ri = c.borrows.findIndex((_, j) => borrowKey(j) === L.repayReserve);
    const x = restate(c, wi, ri, L.liquidityAmount);
    assert.equal(got.row.liqBonusRateSf, x.bonus, `${c.id} bonus seed ${seed}`);
    assert.deepEqual([L.expectedWithdrawCollateral, L.protocolFeeCollateral, L.expectedWithdrawLiquidity], [x.withdraw, x.fee, x.redeemedLiquidity], `${c.id} seed ${seed}`);
    assert.equal(x.kept, 0n);
    // invariants
    assert.ok(L.expectedWithdrawLiquidity <= decodedWorld(c).reserves.get(L.withdrawReserve).availableAmount);
    assert.ok(L.protocolFeeCollateral <= L.expectedWithdrawCollateral);
  }
  assert.ok(seen.row >= N / 4 && seen.healthy > 0 && seen.refused > 0, JSON.stringify(seen));
});

test("3. the a48ec472 assumption is false: a floored whole-bp bonus can lower the fee and raise the liquidator's shares", () => {
  // same withdraw W, exact bonus vs floor(bonus) bp: the fee is non-decreasing in the bonus and strictly higher at Codex's point
  const exact = 114168843414566424n;
  const floored = R.bps((exact * 10_000n) >> 60n);
  const fee = (b) => R.ceil(R.mul((111n << 60n) - R.div(111n << 60n, b + ONE), R.pct(10)));
  assert.equal(fee(floored), 1n);
  assert.equal(fee(exact), 2n);
});
