//! Faithful restatement of klend c3258aaa liquidation arithmetic (Fraction = fixed::types::U68F60, fixed =1.23.1,
//! uint =0.9.5 — the versions pinned in klend's Cargo.lock). Each fn cites its klend source line.
use std::cmp::{max, min, Ordering};
use std::io::Read;
use fixed::types::U68F60 as Fraction;
use fixed_macro::types::U68F60 as fraction;
use serde_json::{json, Value};

#[allow(deprecated, semicolon_in_expressions_from_non_local_macros, clippy::all)]
mod u { uint::construct_uint! { pub struct U256(4); } }
use u::U256;
const NB: u32 = 60;

// utils/fraction.rs:120-129
fn from_percent(p: u64) -> Fraction { Fraction::from_num(p) / 100 }
fn from_bps(b: u64) -> Fraction { Fraction::from_num(b) / 10_000 }
// utils/fraction.rs:147-156
fn full_mul_int_ratio(f: Fraction, n: U256, d: U256) -> Fraction {
    let r = U256::from(f.to_bits()) * n / d; Fraction::from_bits(r.try_into().expect("ratio overflow"))
}
fn u256(x: u128) -> U256 { U256::from(x) }
// state/reserve.rs:1572-1737 CollateralExchangeRate (BigFraction ops utils/fraction.rs:240-409)
#[derive(Clone, Copy)] struct Rate { supply: u128, liq: Fraction }
impl Rate {
    fn frac_c2l(&self, c: Fraction) -> Fraction { // :1629-1657
        let r = ((u256(c.to_bits()) * u256(self.liq.to_bits())) >> NB) / u256(self.supply);
        Fraction::from_bits(r.try_into().expect("c2l overflow"))
    }
    fn c2l(&self, c: u64) -> u64 { self.frac_c2l(Fraction::from(c)).floor().to_num() } // :1598-1601
    fn l2c_frac(&self, l: u64) -> Fraction { // :1704-1711
        let num = u256(self.supply * u128::from(l)) << NB; let r = (num << NB) / u256(self.liq.to_bits());
        Fraction::from_bits(r.try_into().expect("l2c overflow"))
    }
    fn l2c(&self, l: u64) -> u64 { self.l2c_frac(l).floor().to_num() } // :1714-1730
    fn l2c_ceil(&self, l: u64) -> u64 { // :1694-1701, 1733-1736
        let x = u256(Fraction::from(l).to_bits()) * u256(self.supply);
        let r = ((x << NB) + u256(self.liq.to_bits()) - U256::one()) / u256(self.liq.to_bits());
        Fraction::from_bits(r.try_into().expect("l2c_ceil overflow")).ceil().to_num()
    }
}
fn s(v: &Value, k: &str) -> u128 { v[k].as_str().unwrap_or_else(|| panic!("{k}")).parse().unwrap() }
// reserve.rs:1277-1282 total_supply, :1559-1568 collateral_exchange_rate
fn reserve_rate(available: u64, borrowed: Fraction, fees: Fraction, supply: u64) -> Rate {
    let total = Fraction::from(available) + borrowed - fees;
    if supply == 0 || total == Fraction::ZERO { Rate { supply: 1, liq: Fraction::ONE } } else { Rate { supply: supply.into(), liq: total } }
}

fn run(c: &Value) -> Value {
    let in_group = c["inGroup"].as_bool().unwrap();
    // refresh_obligation_borrows (lending_market/lending_operations.rs:1777-1854): accrued borrowed_amount_sf is the input
    let (mut debt, mut bf_debt) = (Fraction::ZERO, Fraction::ZERO);
    let mut bvals = vec![];
    for b in c["borrows"].as_array().unwrap() {
        let mint_factor_sf = U256::from(10u128.pow(s(b, "decimals") as u32)) * u256(1u128 << NB); // reserve.rs:1370-1373
        let mv = full_mul_int_ratio(Fraction::from_bits(s(b, "borrowedSf")), u256(s(b, "priceSf")), mint_factor_sf);
        let bf = if in_group { Fraction::ONE } else { max(Fraction::ONE, from_percent(s(b, "bfPct") as u64)) }; // reserve.rs:267-275,1919-1924
        debt += mv; bf_debt += mv * bf; bvals.push(mv);
    }
    // refresh_obligation_deposits (lending_operations.rs:1681-1701)
    let (mut dep, mut unh) = (Fraction::ZERO, Fraction::ZERO);
    let mut dvals = vec![]; let mut rates = vec![];
    for d in c["deposits"].as_array().unwrap() {
        // reserve.rs:1277-1282 total_supply, :1559-1568 exchange_rate
        let rate = reserve_rate(s(d, "available") as u64, Fraction::from_bits(s(d, "borrowedSf")), Fraction::from_bits(s(d, "feesSf")), s(d, "collSupply") as u64);
        let liq = rate.frac_c2l(Fraction::from(s(d, "deposited") as u64)); // lending_operations.rs:3616-3628
        let mint_factor_sf = U256::from(10u128.pow(s(d, "decimals") as u32)) * u256(1u128 << NB);
        let mv = full_mul_int_ratio(liq, u256(s(d, "priceSf")), mint_factor_sf);
        dep += mv; unh += mv * from_percent(s(d, "thrPct") as u64); dvals.push(mv); rates.push(rate);
    }
    let mut out = json!({ "depositedSf": dep.to_bits().to_string(), "unhealthySf": unh.to_bits().to_string(),
        "debtSf": debt.to_bits().to_string(), "bfDebtSf": bf_debt.to_bits().to_string(),
        "depositValuesSf": dvals.iter().map(|v| v.to_bits().to_string()).collect::<Vec<_>>(),
        "borrowValuesSf": bvals.iter().map(|v| v.to_bits().to_string()).collect::<Vec<_>>() });
    // obligation.rs:249-267 + check_liquidate_obligation (liquidation_operations.rs:241-249)
    let user_ltv = bf_debt / dep; let max_ltv = unh / dep; let no_bf = debt / dep;
    if user_ltv < max_ltv { out["healthy"] = json!(true); return out; }
    out["healthy"] = json!(false);
    if no_bf >= fraction!(0.99) { out["badDebt"] = json!(true); return out; } // :385 (bad-debt branch not ported)
    let (wi, ri) = (c["withdrawIdx"].as_u64().unwrap() as usize, c["repayIdx"].as_u64().unwrap() as usize);
    let (cw, cd) = (&c["deposits"][wi], &c["borrows"][ri]);
    let u = |v: &Value, k: &str| v[k].as_u64().unwrap_or_else(|| panic!("{k}"));
    // get_emode_max_liquidation_bonus (liquidation_operations.rs:286-319): every generated reserve is in the obligation's group
    let g = u(c, "groupMaxBonus");
    let emode = if in_group && !(g > u(cw, "maxBonus") || g > u(cd, "maxBonus") || g == 0) { g } else { u16::MAX as u64 };
    // calculate_liquidation_bonus (:375-437)
    let uf = user_ltv - max_ltv;
    let max_bonus_bps = min(max(u(cw, "maxBonus"), u(cd, "maxBonus")), emode);
    let min_bonus = max(from_bps(max(u(cw, "minBonus"), u(cd, "minBonus"))), uf);
    let bonus = min(min(min_bonus, from_bps(max_bonus_bps)), Fraction::ONE - no_bf);
    out["bonusSf"] = json!(bonus.to_bits().to_string());
    let rb = &c["borrows"][ri]; let wd = &c["deposits"][wi];
    // calculate_liquidation (:109-151)
    let mult = bonus + Fraction::ONE;
    let borrowed = Fraction::from_bits(s(rb, "borrowedSf"));
    let borrowed_value = bvals[ri];
    let dlt = min(Fraction::from_num(s(c, "liquidityAmount") as u64), borrowed);
    let below_full = borrowed_value < Fraction::from_num(s(c, "minFullLiq") as u64);
    let debt_liq = if below_full {
        if dlt < borrowed { out["error"] = json!("RepayTooSmallForFullLiquidation"); return out; }
        borrowed
    } else {
        // max_liquidatable_borrowed_amount LtvExceeded (:52-74); lending_market.rs:510-520
        let cf = if user_ltv > from_percent(s(c, "insolvencyPct") as u64) { Fraction::ONE } else { from_percent(s(c, "closeFactorPct") as u64) };
        let max_mv = (debt * cf).min(borrowed_value).min(Fraction::from_num(s(c, "maxAtOnce") as u64));
        let max_liq = borrowed * (max_mv / borrowed_value);
        out["maxLiquidatableSf"] = json!(max_liq.to_bits().to_string());
        max_liq.min(dlt)
    };
    let ratio = debt_liq / borrowed;
    let tlv = borrowed_value * ratio * mult;
    // calculate_liquidation_amounts (:322-373)
    let cv = dvals[wi]; let deposited = s(wd, "deposited") as u64;
    let (settle, repay, withdraw): (Fraction, u64, u64) = match tlv.cmp(&cv) {
        Ordering::Greater => { let rr = cv / tlv; let st = if below_full { debt_liq } else { debt_liq * rr }; (st, st.ceil().to_num(), deposited) }
        Ordering::Equal => (debt_liq, debt_liq.ceil().to_num(), deposited),
        Ordering::Less => {
            let wf = Fraction::from_num(deposited) * (tlv / cv);
            (debt_liq, debt_liq.ceil().to_num(), if below_full && wf < 1u64 { 1 } else { wf.floor().to_num() })
        }
    };
    // Same reserve (deposits[wi] and borrows[ri] are one reserve; klend allows it, handler_liquidate_..._collateral.rs:236-251):
    // repay_and_withdraw_from_obligation_post_liquidation (lending_operations.rs:2309-2317 -> 3575-3593) runs
    // ReserveLiquidity::repay (reserve.rs:1299-1320) on it BEFORE refresh_reserve + total_redeemable_collateral_amount
    // (:2323-2334) and post_liquidate_redeem's collateral_exchange_rate (:2626), so both read the post-repay reserve.
    let same = c["sameReserve"].as_bool().unwrap_or(false);
    let mut avail = s(wd, "available") as u64;
    let rate = if same {
        avail = avail.checked_add(repay).expect("MathOverflow total_available_amount");
        let b = Fraction::from_bits(s(wd, "borrowedSf"));
        reserve_rate(avail, b - min(settle, b), Fraction::from_bits(s(wd, "feesSf")), s(wd, "collSupply") as u64)
    } else { rates[wi] };
    if same { out["sameReserve"] = json!(true); }
    // post_liquidate_redeem (lending_operations.rs:2614-2685); calculate_protocol_liquidation_fee (:821-845)
    let fee = {
        let a = Fraction::from(withdraw); let b = a - a / mult; (b * from_percent(u(cw, "feePct"))).ceil().to_num::<u64>()
    };
    let fee = min(fee, withdraw);
    let liq_coll = withdraw - fee;
    // reserve.rs:396-405 total_redeemable_collateral_amount
    let ce = rate.l2c_ceil(avail);
    let redeemable = if rate.c2l(ce) <= avail { ce } else { rate.l2c(avail) };
    let redeemed = min(liq_coll, min(withdraw, redeemable)); // lending_operations.rs:2330-2333, 2643
    let redeemed_liq = if redeemed != 0 { rate.c2l(redeemed) } else { 0 }; // reserve.rs:565-585
    let kept = liq_coll - redeemed;
    out["debtLiquidationSf"] = json!(debt_liq.to_bits().to_string());
    out["tlvSf"] = json!(tlv.to_bits().to_string());
    out["settleSf"] = json!(settle.to_bits().to_string());
    out["repayAmount"] = json!(repay.to_string());
    out["withdrawAmount"] = json!(withdraw.to_string());
    out["protocolFeeCollateral"] = json!(fee.to_string());
    out["liquidatorCollateral"] = json!(liq_coll.to_string());
    out["redeemable"] = json!(redeemable.to_string());
    out["redeemedCollateral"] = json!(redeemed.to_string());
    out["redeemedLiquidity"] = json!(redeemed_liq.to_string());
    out["receivedLiquidityEquivalent"] = json!((redeemed_liq + rate.c2l(kept)).to_string());
    out
}

fn main() {
    let mut buf = String::new(); std::io::stdin().read_to_string(&mut buf).unwrap();
    let cases: Value = serde_json::from_str(&buf).unwrap();
    let res: Vec<Value> = cases.as_array().unwrap().iter().map(|c| {
        std::panic::catch_unwind(|| run(c)).unwrap_or_else(|_| json!({ "panic": true }))
    }).collect();
    println!("{}", serde_json::to_string(&res).unwrap());
}
