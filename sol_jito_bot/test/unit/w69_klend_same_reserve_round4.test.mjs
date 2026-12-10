/**
 * W69 (Lane B) — Codex REQUEST_CHANGES on PR #844 at 030886b2 (round 4): when the repay reserve IS the withdraw reserve, the
 * evaluator redeemed against the reserve as it was BEFORE the repayment. klend c3258aaa (programs/klend/src):
 *   - liquidate_obligation (lending_market/lending_operations.rs:2309-2317) runs repay_and_withdraw_from_obligation_post_liquidation
 *     (:3575-3593) -> ReserveLiquidity::repay (state/reserve.rs:1299-1320): total_available_amount += repay_amount,
 *     borrowed_amount_sf -= min(settle, borrowed);
 *   - only then refresh_reserve(withdraw) + total_redeemable_collateral_amount (:2323-2334) and post_liquidate_redeem's
 *     collateral_exchange_rate + redeem (:2626, 2643-2650) — on the SAME (post-repay) reserve.
 * klend permits it: check_refresh_ixs! takes the same key twice (utils/macros.rs:72-81) and the handler nets the vault-balance
 * check (handlers/handler_liquidate_obligation_and_redeem_reserve_collateral.rs:236-251). Same-token, no swap: the feed ports
 * the order rather than refusing. Evidence, offline:
 *   1. Codex's two cases: 20 available (false WITHDRAW_RESERVE_ILLIQUID at 030886b2) and 225 available (217 at 030886b2) -> 218;
 *   2. same-reserve golden vectors from the extended Rust reference (test/golden/klend_fixed_point_ref, `sameReserve`), bit-for-bit;
 *   3. encoder: the same reserve fills both slots and is refreshed twice, as check_refresh_ixs! expects; overflow fails closed.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import * as K from "../../kamino_liquidation_feed.mjs";
import { base58Encode } from "../../live_pool_snapshot_writer.mjs";
import { CODEX_R4_217_CASE, CODEX_R4_ILLIQUID_CASE, accruedSf, decodedWorld, depositKey } from "../helpers/klend_fixed_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const GOLD = JSON.parse(fs.readFileSync(path.join(HERE, "../fixtures/klend_fixed_point_golden.v1.json"), "utf8"));
const B = (x) => BigInt(x);
const U64_MAX = (1n << 64n) - 1n;

function evaluate(c) {
  try {
    return { row: K.evaluateKlendObligation({ address: "golden", ...decodedWorld(c), clockUnixTs: 1_000n, obligationSlot: 1n, reserveSlot: 1n }) };
  } catch (e) {
    if (!e.code) throw e;
    return { code: e.code };
  }
}
/** The redemption the evaluator would compute for a golden vector's row with or without klend's repay-first order. */
function outcomeFor(v, sameReserve) {
  const e = v.evalExpected;
  const c = v.case;
  const { withdrawIdx: wi, repayIdx: ri } = v.evaluator;
  return K.klendLiquidationRedeemOutcome({ withdrawRes: decodedWorld(c).reserves.get(depositKey(wi)), depositedShares: B(c.deposits[wi].deposited),
    depositValueSf: B(e.depositValuesSf[wi]), repayValueSf: B(e.borrowValuesSf[ri]), borrowedSf: accruedSf(c.borrows[ri]),
    debtLiquidationSf: B(e.debtLiquidationSf), bonusRateSf: B(e.bonusSf), fullLiquidation: B(e.borrowValuesSf[ri]) < B(c.minFullLiq) << 60n, sameReserve });
}
const gold = (id) => GOLD.vectors.find((v) => v.case.id === id);

// ------------------------------------------------------------------------------------------ 1. Codex cases

test("1. Codex A (same reserve, 20 available + 2,238 borrowed): 203 repaid, 111 seized, fee 2, 109 redeemed -> 218 (030886b2: WITHDRAW_RESERVE_ILLIQUID)", () => {
  const { row, code } = evaluate(CODEX_R4_ILLIQUID_CASE);
  assert.equal(code, undefined, "030886b2 refused WITHDRAW_RESERVE_ILLIQUID (10 of 109 shares redeemable)");
  const L = row.kaminoLiquidation;
  assert.equal(L.repayReserve, L.withdrawReserve);
  assert.deepEqual([L.liquidityAmount, L.expectedWithdrawCollateral, L.protocolFeeCollateral, L.expectedWithdrawLiquidity], [203n, 111n, 2n, 218n]);
  const g = gold("codex_r4_same_reserve_illiquid");
  assert.equal(g.evalExpected.sameReserve, true);
  assert.deepEqual([g.evalExpected.repayAmount, g.evalExpected.withdrawAmount, g.evalExpected.protocolFeeCollateral, g.evalExpected.redeemedCollateral, g.evalExpected.redeemedLiquidity],
    ["203", "111", "2", "109", "218"], "Rust reference after ReserveLiquidity::repay");
  // the pre-repay reserve (the 030886b2 order) caps the redemption at 10 shares
  const pre = outcomeFor(g, false);
  assert.equal(pre.redeemableShares, 10n);
  assert.ok(pre.keptShares > 0n);
  const post = outcomeFor(g, true);
  assert.deepEqual([post.redeemedShares, post.redeemedLiquidity, post.keptShares], [109n, 218n, 0n]);
});

test("1. Codex B (same reserve, 225 available + 2033 x 2^60 - 1 borrowed): 218 after the repay (030886b2: 217)", () => {
  const { row } = evaluate(CODEX_R4_217_CASE);
  const L = row.kaminoLiquidation;
  assert.equal(L.repayReserve, L.withdrawReserve);
  assert.deepEqual([L.liquidityAmount, L.expectedWithdrawCollateral, L.protocolFeeCollateral, L.expectedWithdrawLiquidity], [203n, 111n, 2n, 218n]);
  const g = gold("codex_r4_same_reserve_217");
  assert.equal(g.evalExpected.redeemedLiquidity, "218");
  assert.equal(outcomeFor(g, false).redeemedLiquidity, 217n, "pre-repay exchange rate (the 030886b2 answer)");
  assert.equal(outcomeFor(g, true).redeemedLiquidity, 218n);
});

// ------------------------------------------------------------------------------------------ 2. Rust golden, same reserve

test("2. same-reserve golden vectors (Rust reference with ReserveLiquidity::repay first) == evaluator, and they discriminate the order", () => {
  assert.equal(GOLD.seedSameReserve, String(0x844_0004n));
  let rows = 0, asks = 0, discriminating = 0;
  for (const v of GOLD.vectors) {
    const e = v.evalExpected;
    if (e?.sameReserve) {
      rows++;
      const { row } = evaluate(v.case);
      const L = row.kaminoLiquidation;
      assert.equal(L.repayReserve, L.withdrawReserve, v.case.id);
      assert.deepEqual([L.liquidityAmount, L.expectedWithdrawCollateral, L.protocolFeeCollateral, L.expectedWithdrawLiquidity],
        [B(v.evaluator.ask), B(e.withdrawAmount), B(e.protocolFeeCollateral), B(e.redeemedLiquidity)], v.case.id);
      const pre = outcomeFor(v, false);
      if (pre.keptShares > 0n || pre.redeemedLiquidity !== B(e.redeemedLiquidity)) discriminating++;
    }
    if (v.randomAsk?.expected?.sameReserve && !v.randomAsk.expected.error) asks++;
  }
  // the random-ask vectors are checked field-by-field in w69_klend_fixed_point_round3 (test 2) with `sameReserve`
  assert.ok(rows >= 40, `${rows} same-reserve evaluator rows`);
  assert.ok(asks >= 40, `${asks} same-reserve random asks`);
  assert.ok(discriminating >= 2, `${discriminating} rows where the pre-repay order gives a different answer`);
});

test("2. distinct reserves are untouched: `sameReserve` only applies when repay reserve == withdraw reserve", () => {
  // a distinct debt reserve adds nothing to the 20-unit withdraw reserve, so it stays illiquid
  assert.equal(evaluate({ ...CODEX_R4_ILLIQUID_CASE, borrows: [{ ...CODEX_R4_ILLIQUID_CASE.borrows[0], sameAs: undefined }] }).code, "WITHDRAW_RESERVE_ILLIQUID");
});

// ------------------------------------------------------------------------------------------ 3. encoder + fail-closed

test("3. encoder: one reserve fills the repay and withdraw slots and is refreshed twice before refresh_obligation (check_refresh_ixs!)", () => {
  const w = decodedWorld(CODEX_R4_ILLIQUID_CASE);
  const k = (n) => base58Encode(Buffer.alloc(32, n));
  const R = depositKey(0);
  const res = w.reserves.get(R);
  w.reserves.set(R, { ...res, supplyVault: k(81), collateralMint: k(82), collateralSupplyVault: k(83), feeVault: k(84), tokenProgram: "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA" });
  const ixs = K.buildKlendLiquidationInstructions({ liquidator: k(90), obligationAddress: k(91), obligation: w.obligation, reserves: w.reserves,
    repayReserve: R, withdrawReserve: R, liquidityAmount: 203n, minReceivedLiquidityAmount: 217n });
  assert.equal(ixs.length, 4);
  assert.equal(ixs[0].keys[0].pubkey, R);
  assert.equal(ixs[1].keys[0].pubkey, R);
  assert.deepEqual([...ixs[0].data], [...K.KLEND_IX_DISC.refreshReserve]);
  assert.deepEqual([...ixs[2].data], [...K.KLEND_IX_DISC.refreshObligation]);
  const liq = ixs[3];
  assert.equal(liq.keys[4].pubkey, R);
  assert.equal(liq.keys[7].pubkey, R);
  assert.equal(liq.keys[6].pubkey, liq.keys[11].pubkey, "repay and withdraw liquidity supply are one vault (the handler's net_of branch)");
});

test("3. same-reserve repay that would overflow total_available_amount fails closed (klend MathOverflow)", () => {
  const g = gold("codex_r4_same_reserve_illiquid");
  const c = g.case;
  const e = g.evalExpected;
  const withdrawRes = { ...decodedWorld(c).reserves.get(depositKey(0)), availableAmount: U64_MAX };
  assert.throws(() => K.klendLiquidationRedeemOutcome({ withdrawRes, depositedShares: B(c.deposits[0].deposited), depositValueSf: B(e.depositValuesSf[0]),
    repayValueSf: B(e.borrowValuesSf[0]), borrowedSf: accruedSf(c.borrows[0]), debtLiquidationSf: B(e.debtLiquidationSf), bonusRateSf: B(e.bonusSf),
    fullLiquidation: false, sameReserve: true }), { code: "FIXED_POINT_OVERFLOW" });
});
