//! Stage kernels (Wave 60 PR-B6): six exact decision kernels for Stages 1, 2, 3, 5, 6 and 7 of the master strategy.
//!
//!   sor_optimal_split            Stages 2 & 3: greedy all-in (price + taker fee) cost-minimising split of one parent order
//!                                across venues, capped per venue by displayed depth, a notional cap (notional only) and the
//!                                free-margin headroom (notional + taker fee, contract 2). Exact 1e8 integers; returns per-venue
//!                                fills, VWAP, all-in price and the unfilled residual.
//!   center_book_netting_fast     Stages 2-7: nets multi-pod signed intents per asset. Exact conservation per asset:
//!                                sum(signed) == net residual and sum(|signed|) == |net residual| + cancelled internally; a risk
//!                                reduction is crossed internally first (an internal cross cannot fail on a venue).
//!   options_bs_svi_greeks        Stage 5 (Deribit): Black-Scholes on an SVI total-variance smile
//!                                w(k) = a + b (rho (k - m) + sqrt((k - m)^2 + sigma^2)), returning iv, price, delta, gamma, vega,
//!                                theta and the variance-risk-premium edge against a realised-vol forecast. f64, but only IEEE
//!                                +, -, *, / and sqrt (exp, ln and the normal CDF are built from them here), so the Python twin is
//!                                bit-identical; every input and output is checked finite (no NaN or Inf ever leaves).
//!   clmm_univ3_range_math        Stage 7 (DeFi CLMM): Uniswap V3/V4 TickMath.getSqrtRatioAtTick and LiquidityAmounts exactly
//!                                (ticks within +-443636, where sqrtPriceX96 fits u128), the position's token composition at any
//!                                spot tick, impermanent loss vs HODL and a net annualised EV (fee APR - IL drag - gas).
//!   pred_dutch_book_kelly        Stage 6 (prediction markets): exact 1e6 micro-unit Dutch-book sum, arb edge, equal-payout leg
//!                                sizes for a budget, and a capped fractional-Kelly stake for a single-leg probability edge.
//!   atom_oev_nash_bid_and_felix_batch  Stage 1 (HyperEVM, served to Node by rust/apex-napi): the RedStone Atom OEV sealed-bid
//!                                rule of mev_bot/v3/atom_oev_solver.mjs evalAtomBid, bit for bit (plus the expected net profit
//!                                and profit per gas), and a Felix CDP trove batch scorer (sorted profitable liquidations).
//!                                The scorer is RANK-ONLY: see `felix_trove_batch` for the exact gap to Liquity V2 payouts.
//!
//! Integers are exact (u32/u64/u128/i128 with 256- and 384-bit intermediates); nothing here reads a clock, opens a file or a
//! socket, or touches a key. Rounding always favours the cautious answer (costs up, proceeds down, losses up).
//!
//! apex/core_bridge.py carries a bit-for-bit Python twin of the five PyO3 kernels and rust/apex-napi/fleet_twins.mjs an exact
//! JS BigInt twin of the N-API kernel; both dispatch here only when the build registers the kernel and `contract()` matches.

use std::collections::BTreeMap;
use std::fmt;

use crate::multichain_amm::{mul_div_ceil, mul_div_floor};

/// Bumped whenever any rule below changes. apex/core_bridge.py and rust/apex-napi/index.mjs check `contract()` verbatim.
/// 2 (Wave 61 B3): the SOR margin-headroom cap includes the taker fee (notional + ceil fee <= margin_headroom).
pub const CONTRACT_VERSION: u32 = 2;

pub const SK_BPS_DENOM: u128 = 10_000;
/// Prices and quantities of Kernels 1 and 2 are integers at 1e8.
pub const SK_PX_SCALE: u128 = 100_000_000;
/// Prediction-market prices, fees, fractions and USD amounts are micro-units (1e6).
pub const SK_MICRO: u128 = 1_000_000;
pub const SK_E18: u128 = 1_000_000_000_000_000_000;
pub const SK_Q96: u128 = 1 << 96;
pub const SK_MAX_VENUES: usize = 64;
pub const SK_MAX_INTENTS: usize = 4_096;
pub const SK_MIN_OUTCOMES: usize = 2;
pub const SK_MAX_OUTCOMES: usize = 64;
pub const SK_MAX_TROVES: usize = 1_024;
/// |tick| bound: getSqrtRatioAtTick(443636) < 2^128 <= getSqrtRatioAtTick(443637).
pub const SK_CL_MAX_TICK: i32 = 443_636;
pub const SK_DAYS_PER_YEAR: u128 = 365;
pub const SK_MAX_HORIZON_DAYS: u32 = 36_500;
pub const SK_ATOM_MAX_SOLVERS: u32 = 10_000;
/// Option spot and strike lie within [1 / SK_OPT_MAX_PRICE, SK_OPT_MAX_PRICE].
pub const SK_OPT_MAX_PRICE: u64 = 1_000_000_000_000;
pub const SK_OPT_MAX_YEARS: u64 = 100;
pub const SK_OPT_MAX_ABS_RATE: u64 = 1;
/// Bound on |a|, b, |m|, sigma and the realised vol.
pub const SK_OPT_MAX_SVI: u64 = 100;

const I128_MAX_U: u128 = i128::MAX as u128;
const I128_MIN_MAG: u128 = 1u128 << 127;
const LO64: u128 = u64::MAX as u128;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StageError {
    /// A parameter out of range, zero where it must be positive, or a malformed list.
    Invalid(&'static str),
    /// A value does not fit its integer type.
    Overflow,
    /// A float input or output is NaN or infinite.
    NonFinite(&'static str),
}

impl fmt::Display for StageError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            StageError::Invalid(what) => write!(f, "{what}"),
            StageError::Overflow => write!(f, "overflow: a value does not fit its integer type"),
            StageError::NonFinite(what) => write!(f, "non-finite: {what}"),
        }
    }
}

impl std::error::Error for StageError {}

type R<T> = Result<T, StageError>;

// ------------------------------------------------------------------------------------------------ exact integer helpers
fn floor_md(a: u128, b: u128, d: u128) -> R<u128> {
    mul_div_floor(a, b, d).ok_or(StageError::Overflow)
}

fn ceil_md(a: u128, b: u128, d: u128) -> R<u128> {
    mul_div_ceil(a, b, d).ok_or(StageError::Overflow)
}

fn add(a: u128, b: u128) -> R<u128> {
    a.checked_add(b).ok_or(StageError::Overflow)
}

fn pos_i128(mag: u128) -> R<i128> {
    if mag > I128_MAX_U {
        return Err(StageError::Overflow);
    }
    Ok(mag as i128)
}

fn neg_i128(mag: u128) -> R<i128> {
    if mag > I128_MIN_MAG {
        return Err(StageError::Overflow);
    }
    Ok(0i128.wrapping_sub_unsigned(mag))
}

/// a - b for unsigned a, b as an exact i128.
fn diff_i128(a: u128, b: u128) -> R<i128> {
    if a >= b {
        pos_i128(a - b)
    } else {
        neg_i128(b - a)
    }
}

/// a * b as (hi, lo): exact for every pair of u128s.
fn mul_wide(a: u128, b: u128) -> (u128, u128) {
    let (a1, a0, b1, b0) = (a >> 64, a & LO64, b >> 64, b & LO64);
    let (p00, p01, p10, p11) = (a0 * b0, a0 * b1, a1 * b0, a1 * b1);
    let mid = (p00 >> 64) + (p01 & LO64) + (p10 & LO64);
    (p11 + (p01 >> 64) + (p10 >> 64) + (mid >> 64), (p00 & LO64) | (mid << 64))
}

/// (u1 * 2^128 + u0) / v and its remainder for u1 < v (Knuth Algorithm D on 64-bit half words).
fn div_wide(u1: u128, u0: u128, v: u128) -> (u128, u128) {
    debug_assert!(v != 0 && u1 < v);
    const B: u128 = 1 << 64;
    let s = v.leading_zeros();
    let v = v << s;
    let (vn1, vn0) = (v >> 64, v & LO64);
    let un32 = if s == 0 { u1 } else { (u1 << s) | (u0 >> (128 - s)) };
    let un10 = u0 << s;
    let (un1, un0) = (un10 >> 64, un10 & LO64);
    let mut q1 = un32 / vn1;
    let mut rhat = un32 - q1 * vn1;
    while q1 >= B || q1 * vn0 > (rhat << 64) + un1 {
        q1 -= 1;
        rhat += vn1;
        if rhat >= B {
            break;
        }
    }
    let un21 = (un32 << 64).wrapping_add(un1).wrapping_sub(q1.wrapping_mul(v));
    let mut q0 = un21 / vn1;
    let mut rhat = un21 - q0 * vn1;
    while q0 >= B || q0 * vn0 > (rhat << 64) + un0 {
        q0 -= 1;
        rhat += vn1;
        if rhat >= B {
            break;
        }
    }
    let r = (un21 << 64).wrapping_add(un0).wrapping_sub(q0.wrapping_mul(v)) >> s;
    ((q1 << 64) | q0, r)
}

/// A 384-bit unsigned integer as little-endian u128 words.
type W3 = [u128; 3];

/// (x_hi * 2^128 + x_lo) * m, exact.
fn mul3(x_hi: u128, x_lo: u128, m: u128) -> W3 {
    let (h0, l0) = mul_wide(x_lo, m);
    let (h1, l1) = mul_wide(x_hi, m);
    let (w1, carry) = h0.overflowing_add(l1);
    [l0, w1, h1 + carry as u128]
}

/// floor(w / d) and w mod d for d > 0 (long division in base 2^128).
fn div3(w: W3, d: u128) -> (W3, u128) {
    let mut q = [0u128; 3];
    let mut r = 0u128;
    for i in (0..3).rev() {
        let (qi, ri) = div_wide(r, w[i], d);
        q[i] = qi;
        r = ri;
    }
    (q, r)
}

fn shr3(w: W3, k: u32) -> W3 {
    let (words, bits) = ((k / 128) as usize, k % 128);
    let mut out = [0u128; 3];
    for (i, slot) in out.iter_mut().enumerate() {
        let src = i + words;
        if src >= 3 {
            break;
        }
        let lo = w[src] >> bits;
        let hi = if bits == 0 || src + 1 >= 3 { 0 } else { w[src + 1] << (128 - bits) };
        *slot = lo | hi;
    }
    out
}

fn fit3(w: W3) -> R<u128> {
    if w[1] == 0 && w[2] == 0 {
        Ok(w[0])
    } else {
        Err(StageError::Overflow)
    }
}

/// floor(a * b / d) with its remainder, for a quotient that fits u128 (d > 0).
fn mul_div_rem(a: u128, b: u128, d: u128) -> R<(u128, u128)> {
    let (h, l) = mul_wide(a, b);
    let (q, r) = div3([l, h, 0], d);
    Ok((fit3(q)?, r))
}

// ================================================================================================ 1. smart order router split
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SorVenue {
    pub venue_id: u32,
    /// Best executable price (ask when buying, bid when selling), quote per base at 1e8.
    pub best_px: u128,
    /// Displayed size at best_px, base at 1e8.
    pub depth_qty: u128,
    /// Taker fee in bps (< 10_000).
    pub taker_fee_bp: u32,
    /// Most notional this venue may take, quote at 1e8 (the fill's notional alone; the fee is not counted here).
    pub max_notional_cap: u128,
    /// Quote the venue's free margin still supports (the caller applies leverage), quote at 1e8. A fill's notional PLUS its
    /// ceil-rounded taker fee never exceeds it, buying or selling (both debit margin). The fee is counted 1:1 against this
    /// leverage-scaled figure, so at leverage L > 1 the caller still reserves (L - 1) * fee of headroom itself.
    pub margin_headroom: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SorFill {
    pub venue_id: u32,
    pub qty: u128,
    /// ceil (buy) or floor (sell) of qty * px / 1e8.
    pub notional: u128,
    /// ceil(notional * taker_fee_bp / 1e4).
    pub fee: u128,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SorSplit {
    /// One fill per venue, in input order (zero where the venue takes nothing).
    pub fills: Vec<SorFill>,
    pub filled_qty: u128,
    pub residual_qty: u128,
    pub gross_notional: u128,
    pub total_fees: u128,
    /// gross + fees when buying, gross - fees when selling.
    pub all_in_notional: u128,
    /// gross * 1e8 / filled (ceil buying, floor selling); 0 when nothing fills.
    pub vwap_px: u128,
    /// all_in * 1e8 / filled (ceil buying, floor selling); 0 when nothing fills.
    pub all_in_px: u128,
    pub venues_used: u32,
}

/// Kernel 1: fill `total_qty` from the cheapest all-in venue first (fractional knapsack: optimal for one price level per
/// venue); ties broken by the lower venue_id. Per venue: qty <= depth, notional <= max_notional_cap and
/// notional + fee <= margin_headroom, via a notional ceiling floor(headroom * 1e4 / (1e4 + fee_bp)): any notional n at or below
/// it has n + ceil(n * fee_bp / 1e4) = ceil(n * (1e4 + fee_bp) / 1e4) <= headroom. Refuses a zero quantity, a zero price, a fee of 100 % or more, a duplicate
/// venue id, an empty list or more than SK_MAX_VENUES venues.
pub fn sor_optimal_split(is_buy: bool, total_qty: u128, venues: &[SorVenue]) -> R<SorSplit> {
    if total_qty == 0 {
        return Err(StageError::Invalid("total_qty must be positive"));
    }
    if venues.is_empty() {
        return Err(StageError::Invalid("at least one venue is required"));
    }
    if venues.len() > SK_MAX_VENUES {
        return Err(StageError::Invalid("at most 64 venues"));
    }
    for (i, v) in venues.iter().enumerate() {
        if v.best_px == 0 {
            return Err(StageError::Invalid("best_px must be positive"));
        }
        if v.taker_fee_bp as u128 >= SK_BPS_DENOM {
            return Err(StageError::Invalid("taker_fee_bp must be below 10000"));
        }
        if venues[..i].iter().any(|w| w.venue_id == v.venue_id) {
            return Err(StageError::Invalid("duplicate venue_id"));
        }
    }
    let all_in = |v: &SorVenue| -> (u128, u128) {
        let mult = if is_buy { SK_BPS_DENOM + v.taker_fee_bp as u128 } else { SK_BPS_DENOM - v.taker_fee_bp as u128 };
        mul_wide(v.best_px, mult)
    };
    let mut order: Vec<usize> = (0..venues.len()).collect();
    order.sort_by(|&x, &y| {
        let (ax, ay) = (all_in(&venues[x]), all_in(&venues[y]));
        let by_px = if is_buy { ax.cmp(&ay) } else { ay.cmp(&ax) };
        by_px.then(venues[x].venue_id.cmp(&venues[y].venue_id))
    });
    let mut fills: Vec<SorFill> =
        venues.iter().map(|v| SorFill { venue_id: v.venue_id, qty: 0, notional: 0, fee: 0 }).collect();
    let mut remaining = total_qty;
    for &i in &order {
        if remaining == 0 {
            break;
        }
        let v = &venues[i];
        // floor(h * 1e4 / (1e4 + fee)) <= h, so it always fits; the qty bound below caps a quotient past u128 at u128::MAX.
        let head_notional = mul_div_floor(v.margin_headroom, SK_BPS_DENOM, SK_BPS_DENOM + v.taker_fee_bp as u128)
            .ok_or(StageError::Overflow)?;
        let cap = v.max_notional_cap.min(head_notional);
        let qty_cap = mul_div_floor(cap, SK_PX_SCALE, v.best_px).unwrap_or(u128::MAX);
        let take = remaining.min(v.depth_qty).min(qty_cap);
        if take == 0 {
            continue;
        }
        let notional = if is_buy {
            ceil_md(take, v.best_px, SK_PX_SCALE)?
        } else {
            floor_md(take, v.best_px, SK_PX_SCALE)?
        };
        let fee = ceil_md(notional, v.taker_fee_bp as u128, SK_BPS_DENOM)?;
        fills[i] = SorFill { venue_id: v.venue_id, qty: take, notional, fee };
        remaining -= take;
    }
    let (mut gross, mut fees, mut used) = (0u128, 0u128, 0u32);
    for f in &fills {
        gross = add(gross, f.notional)?;
        fees = add(fees, f.fee)?;
        used += (f.qty > 0) as u32;
    }
    // A fee never exceeds its own notional (fee_bp < 1e4), so selling never goes below zero.
    let all_in_notional = if is_buy { add(gross, fees)? } else { gross - fees };
    let filled = total_qty - remaining;
    let per_unit = |n: u128| -> R<u128> {
        if filled == 0 {
            Ok(0)
        } else if is_buy {
            ceil_md(n, SK_PX_SCALE, filled)
        } else {
            floor_md(n, SK_PX_SCALE, filled)
        }
    };
    Ok(SorSplit {
        vwap_px: per_unit(gross)?,
        all_in_px: per_unit(all_in_notional)?,
        fills,
        filled_qty: filled,
        residual_qty: remaining,
        gross_notional: gross,
        total_fees: fees,
        all_in_notional,
        venues_used: used,
    })
}

// ================================================================================================ 2. center-book netting
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NetIntent {
    pub pod_id: u32,
    pub asset_idx: u32,
    /// Base quantity at 1e8; positive buys, negative sells, never zero.
    pub signed_qty: i128,
    /// The pod is cutting risk: crossed internally first.
    pub is_reduction: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NetAsset {
    pub asset_idx: u32,
    /// sum(signed_qty): what still goes to a venue.
    pub net_residual: i128,
    /// sum(|signed_qty|).
    pub gross_qty: u128,
    pub buy_qty: u128,
    pub sell_qty: u128,
    /// gross - |net| = 2 min(buy, sell): crossed between pods, never sent.
    pub cancelled_internal: u128,
    /// floor(cancelled * 1e4 / gross).
    pub savings_bps: u32,
    pub intents: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct NetAttribution {
    pub pod_id: u32,
    pub asset_idx: u32,
    /// The part of this intent that goes to a venue (same sign as the intent, or 0).
    pub exec_qty: i128,
    /// The part crossed internally; exec_qty + internal_qty == signed_qty.
    pub internal_qty: i128,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NetResult {
    /// Ascending asset_idx.
    pub assets: Vec<NetAsset>,
    /// Input order.
    pub attributions: Vec<NetAttribution>,
    pub gross_qty: u128,
    pub net_abs_qty: u128,
    pub cancelled_internal: u128,
    pub savings_bps: u32,
}

struct AssetAcc {
    buy: u128,
    sell: u128,
    members: Vec<usize>,
}

/// Give `capacity` (< sum of the tier) to a tier pro rata by |qty|: floor shares, then one more unit each to the largest
/// remainders (ties: earlier input first). Returns each member's internal magnitude.
fn pro_rata(capacity: u128, mags: &[(usize, u128)], total: u128) -> R<Vec<u128>> {
    let mut shares = Vec::with_capacity(mags.len());
    let mut rems = Vec::with_capacity(mags.len());
    let mut given = 0u128;
    for (pos, &(_, mag)) in mags.iter().enumerate() {
        let (q, r) = mul_div_rem(capacity, mag, total)?;
        shares.push(q);
        rems.push((r, pos));
        given = add(given, q)?;
    }
    let mut leftover = capacity - given;
    rems.sort_by(|a, b| b.0.cmp(&a.0).then(mags[a.1].0.cmp(&mags[b.1].0)));
    for &(_, pos) in &rems {
        if leftover == 0 {
            break;
        }
        shares[pos] += 1;
        leftover -= 1;
    }
    Ok(shares)
}

/// Kernel 2: exact per-asset netting of pod intents with conserving per-intent attribution.
pub fn center_book_netting_fast(intents: &[NetIntent]) -> R<NetResult> {
    if intents.is_empty() {
        return Err(StageError::Invalid("at least one intent is required"));
    }
    if intents.len() > SK_MAX_INTENTS {
        return Err(StageError::Invalid("at most 4096 intents"));
    }
    let mut by_asset: BTreeMap<u32, AssetAcc> = BTreeMap::new();
    for (i, it) in intents.iter().enumerate() {
        if it.signed_qty == 0 {
            return Err(StageError::Invalid("signed_qty must be non-zero"));
        }
        let acc = by_asset.entry(it.asset_idx).or_insert(AssetAcc { buy: 0, sell: 0, members: Vec::new() });
        if it.signed_qty > 0 {
            acc.buy = add(acc.buy, it.signed_qty as u128)?;
        } else {
            acc.sell = add(acc.sell, it.signed_qty.unsigned_abs())?;
        }
        acc.members.push(i);
    }
    let mut internal_mag = vec![0u128; intents.len()];
    let mut assets = Vec::with_capacity(by_asset.len());
    let (mut gross_total, mut net_total, mut cancelled_total) = (0u128, 0u128, 0u128);
    for (&asset_idx, acc) in &by_asset {
        let gross = add(acc.buy, acc.sell)?;
        let net = diff_i128(acc.buy, acc.sell)?;
        let net_abs = net.unsigned_abs();
        let cancelled = gross - net_abs;
        let savings_bps = floor_md(cancelled, SK_BPS_DENOM, gross)? as u32;
        gross_total = add(gross_total, gross)?;
        net_total = add(net_total, net_abs)?;
        cancelled_total = add(cancelled_total, cancelled)?;
        if net == 0 {
            for &i in &acc.members {
                internal_mag[i] = intents[i].signed_qty.unsigned_abs();
            }
        } else {
            let dominant_buy = net > 0;
            let mut capacity = acc.buy.min(acc.sell);
            for &i in &acc.members {
                if (intents[i].signed_qty > 0) != dominant_buy {
                    internal_mag[i] = intents[i].signed_qty.unsigned_abs();
                }
            }
            for want_reduction in [true, false] {
                let tier: Vec<(usize, u128)> = acc
                    .members
                    .iter()
                    .copied()
                    .filter(|&i| (intents[i].signed_qty > 0) == dominant_buy && intents[i].is_reduction == want_reduction)
                    .map(|i| (i, intents[i].signed_qty.unsigned_abs()))
                    .collect();
                if tier.is_empty() {
                    continue;
                }
                let mut total = 0u128;
                for &(_, m) in &tier {
                    total = add(total, m)?;
                }
                if capacity >= total {
                    for &(i, m) in &tier {
                        internal_mag[i] = m;
                    }
                    capacity -= total;
                } else {
                    let shares = pro_rata(capacity, &tier, total)?;
                    for (k, &(i, _)) in tier.iter().enumerate() {
                        internal_mag[i] = shares[k];
                    }
                    capacity = 0;
                }
            }
        }
        assets.push(NetAsset {
            asset_idx,
            net_residual: net,
            gross_qty: gross,
            buy_qty: acc.buy,
            sell_qty: acc.sell,
            cancelled_internal: cancelled,
            savings_bps,
            intents: acc.members.len() as u32,
        });
    }
    let mut attributions = Vec::with_capacity(intents.len());
    for (i, it) in intents.iter().enumerate() {
        let mag = it.signed_qty.unsigned_abs();
        let (exec, internal) = if it.signed_qty > 0 {
            (pos_i128(mag - internal_mag[i])?, pos_i128(internal_mag[i])?)
        } else {
            (neg_i128(mag - internal_mag[i])?, neg_i128(internal_mag[i])?)
        };
        attributions.push(NetAttribution { pod_id: it.pod_id, asset_idx: it.asset_idx, exec_qty: exec, internal_qty: internal });
    }
    Ok(NetResult {
        assets,
        attributions,
        gross_qty: gross_total,
        net_abs_qty: net_total,
        cancelled_internal: cancelled_total,
        savings_bps: floor_md(cancelled_total, SK_BPS_DENOM, gross_total)? as u32,
    })
}

// ================================================================================================ 3. Black-Scholes on an SVI smile
// Deterministic float primitives from IEEE +, -, *, / and sqrt only (no libm): the Python twin evaluates the same expressions
// in the same order and gets the same bits.
/// fdlibm's ln 2 split: LN2_HI has 32 trailing zero bits, so k * LN2_HI is exact for every k used here.
const LN2_HI: f64 = 0.693_147_180_369_123_8;
const LN2_LO: f64 = 1.908_214_929_270_587_7e-10;
const LOG2E: f64 = std::f64::consts::LOG2_E;
const SQRT2: f64 = std::f64::consts::SQRT_2;
const INV_SQRT_2PI: f64 = 0.398_942_280_401_432_7;
/// 1/13!, 1/12!, ..., 1/1!, 1/0! (Horner, highest degree first).
const EXP_COEF: [f64; 14] = [
    1.0 / 6_227_020_800.0,
    1.0 / 479_001_600.0,
    1.0 / 39_916_800.0,
    1.0 / 3_628_800.0,
    1.0 / 362_880.0,
    1.0 / 40_320.0,
    1.0 / 5_040.0,
    1.0 / 720.0,
    1.0 / 120.0,
    1.0 / 24.0,
    1.0 / 6.0,
    1.0 / 2.0,
    1.0,
    1.0,
];
/// 1/25, 1/23, ..., 1/3, 1: ln(m) = 2 z sum z^(2i) / (2i + 1), z = (m - 1) / (m + 1).
const LN_COEF: [f64; 13] = [
    1.0 / 25.0,
    1.0 / 23.0,
    1.0 / 21.0,
    1.0 / 19.0,
    1.0 / 17.0,
    1.0 / 15.0,
    1.0 / 13.0,
    1.0 / 11.0,
    1.0 / 9.0,
    1.0 / 7.0,
    1.0 / 5.0,
    1.0 / 3.0,
    1.0,
];

/// e^x: Cody-Waite reduction x = k ln2 + r, |r| <= ln2 / 2, degree-13 Taylor, then an exact scaling by 2^k.
pub fn sk_exp(x: f64) -> f64 {
    if x.is_nan() {
        return x;
    }
    if x > 709.0 {
        return f64::INFINITY;
    }
    if x < -708.0 {
        return 0.0;
    }
    let k = (x * LOG2E + 0.5).floor();
    let r = (x - k * LN2_HI) - k * LN2_LO;
    let mut p = EXP_COEF[0];
    for c in &EXP_COEF[1..] {
        p = p * r + c;
    }
    p * f64::from_bits(((k as i64 + 1023) as u64) << 52)
}

/// ln x for a normal positive x (NaN otherwise): x = m 2^e with m in [sqrt(1/2), sqrt(2)], then the atanh series.
#[allow(clippy::neg_cmp_op_on_partial_ord)]
pub fn sk_ln(x: f64) -> f64 {
    if !(f64::MIN_POSITIVE..f64::INFINITY).contains(&x) {
        return f64::NAN;
    }
    let bits = x.to_bits();
    let mut e = ((bits >> 52) & 0x7ff) as i64 - 1023;
    let mut m = f64::from_bits((bits & 0x000f_ffff_ffff_ffff) | 0x3ff0_0000_0000_0000);
    if m > SQRT2 {
        m *= 0.5;
        e += 1;
    }
    let z = (m - 1.0) / (m + 1.0);
    let s = z * z;
    let mut p = LN_COEF[0];
    for c in &LN_COEF[1..] {
        p = p * s + c;
    }
    let ef = e as f64;
    ef * LN2_HI + (ef * LN2_LO + 2.0 * z * p)
}

/// Standard normal CDF: Hart (1968) double-precision rational approximation as published by West (2005).
pub fn sk_ncdf(x: f64) -> f64 {
    let xa = x.abs();
    let c = if xa > 37.0 {
        0.0
    } else {
        let e = sk_exp(-(xa * xa) * 0.5);
        if xa < 7.071_067_811_865_47 {
            let mut n = 3.526_249_659_989_11e-2 * xa + 0.700_383_064_443_688;
            n = n * xa + 6.373_962_203_531_65;
            n = n * xa + 33.912_866_078_383;
            n = n * xa + 112.079_291_497_871;
            n = n * xa + 221.213_596_169_931;
            n = n * xa + 220.206_867_912_376;
            let mut d = 8.838_834_764_831_84e-2 * xa + 1.755_667_163_182_64;
            d = d * xa + 16.064_177_579_207;
            d = d * xa + 86.780_732_202_946_1;
            d = d * xa + 296.564_248_779_674;
            d = d * xa + 637.333_633_378_831;
            d = d * xa + 793.826_512_519_948;
            d = d * xa + 440.413_735_824_752;
            e * n / d
        } else {
            let mut b = xa + 0.65;
            b = xa + 4.0 / b;
            b = xa + 3.0 / b;
            b = xa + 2.0 / b;
            b = xa + 1.0 / b;
            e / b / 2.506_628_274_631
        }
    };
    if x > 0.0 {
        1.0 - c
    } else {
        c
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SviParams {
    pub a: f64,
    pub b: f64,
    pub rho: f64,
    pub m: f64,
    pub sigma: f64,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct OptionInput {
    pub spot: f64,
    pub strike: f64,
    /// Years to expiry (> 0).
    pub t_years: f64,
    /// Continuously compounded rate (|rate| <= 1).
    pub rate: f64,
    pub is_call: bool,
    pub svi: SviParams,
    /// Annualised realised-vol forecast the VRP edge is measured against (0 = intrinsic).
    pub realized_vol: f64,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct OptionGreeks {
    pub forward: f64,
    /// k = ln(K / F).
    pub log_moneyness: f64,
    /// w(k) from the SVI slice.
    pub total_variance: f64,
    /// sqrt(w / T).
    pub iv: f64,
    pub price: f64,
    pub delta: f64,
    pub gamma: f64,
    /// Per 1.00 of vol.
    pub vega: f64,
    /// Per year.
    pub theta: f64,
    /// Black-Scholes price at the realised-vol forecast.
    pub rv_price: f64,
    /// (price - rv_price) / spot * 1e4: what selling at the smile earns over the forecast, in bp of spot.
    pub vrp_edge_bp: f64,
}

fn bs_price(spot: f64, strike: f64, df: f64, d1: f64, d2: f64, is_call: bool) -> f64 {
    let p = if is_call {
        spot * sk_ncdf(d1) - strike * df * sk_ncdf(d2)
    } else {
        strike * df * sk_ncdf(-d2) - spot * sk_ncdf(-d1)
    };
    if p > 0.0 {
        p
    } else {
        0.0
    }
}

/// Kernel 3: Black-Scholes price and greeks at the SVI-implied vol (sticky strike), plus the VRP edge. The negated
/// comparisons are deliberate: `!(x > lo && x <= hi)` also refuses NaN.
#[allow(clippy::neg_cmp_op_on_partial_ord)]
pub fn options_bs_svi_greeks(o: &OptionInput) -> R<OptionGreeks> {
    let s = &o.svi;
    let inputs = [o.spot, o.strike, o.t_years, o.rate, s.a, s.b, s.rho, s.m, s.sigma, o.realized_vol];
    if inputs.iter().any(|v| !v.is_finite()) {
        return Err(StageError::NonFinite("every option input must be finite"));
    }
    let max_px = SK_OPT_MAX_PRICE as f64;
    let max_svi = SK_OPT_MAX_SVI as f64;
    if !(o.spot >= 1e-12 && o.spot <= max_px) {
        return Err(StageError::Invalid("spot must be within [1e-12, 1e12]"));
    }
    if !(o.strike >= 1e-12 && o.strike <= max_px) {
        return Err(StageError::Invalid("strike must be within [1e-12, 1e12]"));
    }
    if !(o.t_years > 0.0 && o.t_years <= SK_OPT_MAX_YEARS as f64) {
        return Err(StageError::Invalid("t_years must be in (0, 100]"));
    }
    if !(o.rate.abs() <= SK_OPT_MAX_ABS_RATE as f64) {
        return Err(StageError::Invalid("rate must be within [-1, 1]"));
    }
    if !(s.b >= 0.0 && s.b <= max_svi) {
        return Err(StageError::Invalid("svi b must be in [0, 100]"));
    }
    if !(s.rho.abs() < 1.0) {
        return Err(StageError::Invalid("svi rho must satisfy |rho| < 1"));
    }
    if !(s.sigma > 0.0 && s.sigma <= max_svi) {
        return Err(StageError::Invalid("svi sigma must be in (0, 100]"));
    }
    if !(s.a.abs() <= max_svi) {
        return Err(StageError::Invalid("svi a must be within [-100, 100]"));
    }
    if !(s.m.abs() <= max_svi) {
        return Err(StageError::Invalid("svi m must be within [-100, 100]"));
    }
    if !(o.realized_vol >= 0.0 && o.realized_vol <= max_svi) {
        return Err(StageError::Invalid("realized_vol must be in [0, 100]"));
    }
    let (spot, strike, t, rate) = (o.spot, o.strike, o.t_years, o.rate);
    let rt = rate * t;
    let df = sk_exp(-rt);
    let forward = spot * sk_exp(rt);
    let k = sk_ln(strike / forward);
    let km = k - s.m;
    let w = s.a + s.b * (s.rho * km + (km * km + s.sigma * s.sigma).sqrt());
    if !(w > 0.0 && w.is_finite()) {
        return Err(StageError::Invalid("SVI total variance must be positive"));
    }
    let sw = w.sqrt();
    let st = t.sqrt();
    let iv = (w / t).sqrt();
    let d1 = (-k + 0.5 * w) / sw;
    let d2 = d1 - sw;
    let price = bs_price(spot, strike, df, d1, d2, o.is_call);
    let pdf = sk_exp(-0.5 * d1 * d1) * INV_SQRT_2PI;
    let nd1 = sk_ncdf(d1);
    let delta = if o.is_call { nd1 } else { nd1 - 1.0 };
    let gamma = pdf / (spot * sw);
    let vega = spot * pdf * st;
    let common = -(spot * pdf * iv) / (2.0 * st);
    let theta = if o.is_call {
        common - rate * strike * df * sk_ncdf(d2)
    } else {
        common + rate * strike * df * sk_ncdf(-d2)
    };
    let rv = o.realized_vol;
    let wr = rv * rv * t;
    let rv_price = if wr > 0.0 {
        let swr = wr.sqrt();
        let d1r = (-k + 0.5 * wr) / swr;
        bs_price(spot, strike, df, d1r, d1r - swr, o.is_call)
    } else {
        let x = if o.is_call { spot - strike * df } else { strike * df - spot };
        if x > 0.0 {
            x
        } else {
            0.0
        }
    };
    let vrp_edge_bp = (price - rv_price) / spot * 10_000.0;
    let g = OptionGreeks {
        forward,
        log_moneyness: k,
        total_variance: w,
        iv,
        price,
        delta,
        gamma,
        vega,
        theta,
        rv_price,
        vrp_edge_bp,
    };
    let outs = [g.forward, g.log_moneyness, g.total_variance, g.iv, g.price, g.delta, g.gamma, g.vega, g.theta, g.rv_price, g.vrp_edge_bp];
    if outs.iter().any(|v| !v.is_finite()) {
        return Err(StageError::NonFinite("an option output is not finite"));
    }
    Ok(g)
}

// ================================================================================================ 4. Uniswap V3/V4 range math
/// Uniswap V3 TickMath constants: round(2^128 / sqrt(1.0001)^(2^i)) for i = 0..18.
const CL_TICK_RATIO_Q128: [u128; 19] = [
    0xfffcb933bd6fad37aa2d162d1a594001,
    0xfff97272373d413259a46990580e213a,
    0xfff2e50f5f656932ef12357cf3c7fdcc,
    0xffe5caca7e10e4e61c3624eaa0941cd0,
    0xffcb9843d60f6159c9db58835c926644,
    0xff973b41fa98c081472e6896dfb254c0,
    0xff2ea16466c96a3843ec78b326b52861,
    0xfe5dee046a99a2a811c461f1969c3053,
    0xfcbe86c7900a88aedcffc83b479aa3a4,
    0xf987a7253ac413176f2b074cf7815e54,
    0xf3392b0822b70005940c7a398e4b70f3,
    0xe7159475a2c29b7443b29c7fa6e889d9,
    0xd097f3bdfd2022b8845ad8f792aa5825,
    0xa9f746462d870fdf8a65dc1f90e061e5,
    0x70d869a156d2a1b890bb3df62baf32f7,
    0x31be135f97d08fd981231505542fcfa6,
    0x9aa508b5b7a84e1c677de54f3e99bc9,
    0x5d6af8dedb81196699c329225ee604,
    0x2216e584f5fa1ea926041bedfe98,
];

/// TickMath.getSqrtRatioAtTick, exactly (ceil of the Q128.128 ratio to Q64.96), for |tick| <= SK_CL_MAX_TICK.
pub fn cl_sqrt_ratio_at_tick(tick: i32) -> R<u128> {
    if !(-SK_CL_MAX_TICK..=SK_CL_MAX_TICK).contains(&tick) {
        return Err(StageError::Invalid("tick must be within +-443636"));
    }
    let abs = tick.unsigned_abs();
    let mut one = abs & 1 == 0;
    let mut ratio: u128 = if one { 0 } else { CL_TICK_RATIO_Q128[0] };
    for (i, c) in CL_TICK_RATIO_Q128.iter().enumerate().skip(1) {
        if abs & (1u32 << i) != 0 {
            ratio = if one { *c } else { mul_wide(ratio, *c).0 };
            one = false;
        }
    }
    if one {
        return Ok(SK_Q96);
    }
    if tick > 0 {
        let (q, _) = div3([u128::MAX, u128::MAX, 0], ratio);
        let base = fit3(shr3(q, 32))?;
        return add(base, (q[0] & 0xffff_ffff != 0) as u128);
    }
    Ok((ratio >> 32) + ((ratio & 0xffff_ffff != 0) as u128))
}

/// LiquidityAmounts.getLiquidityForAmount0: floor(amount0 * floor(a * b / 2^96) / (b - a)).
fn cl_liq_for_amount0(a: u128, b: u128, amount0: u128) -> R<u128> {
    let (h, l) = mul_wide(a, b);
    let inter = shr3([l, h, 0], 96);
    fit3(div3(mul3(inter[1], inter[0], amount0), b - a).0)
}

/// LiquidityAmounts.getLiquidityForAmount1: floor(amount1 * 2^96 / (b - a)).
fn cl_liq_for_amount1(a: u128, b: u128, amount1: u128) -> R<u128> {
    let (h, l) = mul_wide(amount1, SK_Q96);
    fit3(div3([l, h, 0], b - a).0)
}

/// LiquidityAmounts.getAmount0ForLiquidity: floor(floor((L << 96) * (b - a) / b) / a).
fn cl_amount0_for_liq(a: u128, b: u128, liq: u128) -> R<u128> {
    let (h, l) = mul_wide(liq, SK_Q96);
    let q1 = div3(mul3(h, l, b - a), b).0;
    fit3(div3(q1, a).0)
}

/// LiquidityAmounts.getAmount1ForLiquidity: floor(L * (b - a) / 2^96).
fn cl_amount1_for_liq(a: u128, b: u128, liq: u128) -> R<u128> {
    let (h, l) = mul_wide(liq, b - a);
    fit3(shr3([l, h, 0], 96))
}

fn cl_liq_for_amounts(sp: u128, a: u128, b: u128, amount0: u128, amount1: u128) -> R<u128> {
    if sp <= a {
        cl_liq_for_amount0(a, b, amount0)
    } else if sp < b {
        let l0 = cl_liq_for_amount0(sp, b, amount0)?;
        let l1 = cl_liq_for_amount1(a, sp, amount1)?;
        Ok(l0.min(l1))
    } else {
        cl_liq_for_amount1(a, b, amount1)
    }
}

fn cl_amounts_for_liq(sp: u128, a: u128, b: u128, liq: u128) -> R<(u128, u128)> {
    if sp <= a {
        Ok((cl_amount0_for_liq(a, b, liq)?, 0))
    } else if sp < b {
        Ok((cl_amount0_for_liq(sp, b, liq)?, cl_amount1_for_liq(a, sp, liq)?))
    } else {
        Ok((0, cl_amount1_for_liq(a, b, liq)?))
    }
}

fn inc3(w: W3, by: bool) -> W3 {
    if !by {
        return w;
    }
    let (w0, c0) = w[0].overflowing_add(1);
    let (w1, c1) = w[1].overflowing_add(c0 as u128);
    [w0, w1, w[2] + c1 as u128]
}

/// SqrtPriceMath.getAmount0Delta(lo, hi, L, roundUp = true): ceil(ceil((L << 96) * (hi - lo) / hi) / lo).
fn cl_amount0_mint(lo: u128, hi: u128, liq: u128) -> R<u128> {
    let (h, l) = mul_wide(liq, SK_Q96);
    let (q1, r1) = div3(mul3(h, l, hi - lo), hi);
    let (q2, r2) = div3(inc3(q1, r1 != 0), lo);
    fit3(inc3(q2, r2 != 0))
}

/// SqrtPriceMath.getAmount1Delta(lo, hi, L, roundUp = true): ceil(L * (hi - lo) / 2^96).
fn cl_amount1_mint(lo: u128, hi: u128, liq: u128) -> R<u128> {
    let (h, l) = mul_wide(liq, hi - lo);
    let (q, r) = div3([l, h, 0], SK_Q96);
    fit3(inc3(q, r != 0))
}

/// What Pool.mint charges for L at sqrt price sp (amounts rounded up; never above the amounts L was sized from).
fn cl_amounts_mint(sp: u128, a: u128, b: u128, liq: u128) -> R<(u128, u128)> {
    if sp <= a {
        Ok((cl_amount0_mint(a, b, liq)?, 0))
    } else if sp < b {
        Ok((cl_amount0_mint(sp, b, liq)?, cl_amount1_mint(a, sp, liq)?))
    } else {
        Ok((0, cl_amount1_mint(a, b, liq)?))
    }
}

/// floor(amount0 * sp^2 / 2^192): token0 valued in raw token1 at sqrt price sp.
fn cl_value_token1(amount0: u128, sp: u128) -> R<u128> {
    let (h, l) = mul_wide(amount0, sp);
    fit3(shr3(mul3(h, l, sp), 192))
}

/// Signed ceil(num * mult / den) for den > 0 (toward plus infinity: a loss or a cost never rounds down).
fn signed_ceil(num: i128, mult: u128, den: u128) -> R<i128> {
    if num >= 0 {
        pos_i128(ceil_md(num as u128, mult, den)?)
    } else {
        neg_i128(floor_md(num.unsigned_abs(), mult, den)?)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClRangeInput {
    /// Raw token0 / token1 offered to the position.
    pub amount0: u128,
    pub amount1: u128,
    pub tick_lower: i32,
    pub tick_upper: i32,
    /// The pool's tick at entry.
    pub tick_current: i32,
    /// The tick the composition, IL and EV are evaluated at.
    pub tick_spot: i32,
    /// Projected fee yield on position value, bps per year.
    pub fee_apr_bp: u32,
    /// Mint + burn gas in raw token1.
    pub gas_cost_token1: u128,
    /// Holding horizon the IL and gas are spread over (1..=36500 days).
    pub horizon_days: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClRangeQuote {
    pub sqrt_price_lower_x96: u128,
    pub sqrt_price_upper_x96: u128,
    pub sqrt_price_current_x96: u128,
    pub sqrt_price_spot_x96: u128,
    pub liquidity: u128,
    /// What Pool.mint charges for L at the entry tick, rounded up (never above the offer; the rest stays in the wallet).
    pub amount0_used: u128,
    pub amount1_used: u128,
    /// What burning L returns at the spot tick (LiquidityAmounts.getAmountsForLiquidity, rounded down).
    pub amount0_spot: u128,
    pub amount1_spot: u128,
    /// Entry composition valued at the entry price, raw token1.
    pub value_entry_token1: u128,
    /// The position valued at the spot price.
    pub value_pos_spot_token1: u128,
    /// The entry composition held (HODL) valued at the spot price.
    pub value_hodl_spot_token1: u128,
    /// ceil((hodl - pos) * 1e4 / hodl), signed.
    pub il_bp: i128,
    /// ceil(il_bp * 365 / horizon_days), signed.
    pub il_drag_bp: i128,
    /// ceil(gas * 1e4 * 365 / (value_entry * horizon_days)).
    pub gas_amort_bp: i128,
    /// fee_apr_bp - il_drag_bp - gas_amort_bp.
    pub net_ev_apr_bp: i128,
    /// tick_lower <= tick_spot < tick_upper.
    pub in_range_spot: bool,
}

/// Kernel 4: Uniswap V3/V4 concentrated-liquidity position math.
pub fn clmm_univ3_range_math(p: &ClRangeInput) -> R<ClRangeQuote> {
    let sa = cl_sqrt_ratio_at_tick(p.tick_lower)?;
    let sb = cl_sqrt_ratio_at_tick(p.tick_upper)?;
    let sc = cl_sqrt_ratio_at_tick(p.tick_current)?;
    let ss = cl_sqrt_ratio_at_tick(p.tick_spot)?;
    if p.tick_lower >= p.tick_upper {
        return Err(StageError::Invalid("tick_lower must be below tick_upper"));
    }
    if p.amount0 == 0 && p.amount1 == 0 {
        return Err(StageError::Invalid("amount0 and amount1 are both zero"));
    }
    if p.horizon_days == 0 || p.horizon_days > SK_MAX_HORIZON_DAYS {
        return Err(StageError::Invalid("horizon_days must be in 1..=36500"));
    }
    let liq = cl_liq_for_amounts(sc, sa, sb, p.amount0, p.amount1)?;
    if liq == 0 {
        return Err(StageError::Invalid("liquidity floors to zero"));
    }
    let (u0, u1) = cl_amounts_mint(sc, sa, sb, liq)?;
    let (s0, s1) = cl_amounts_for_liq(ss, sa, sb, liq)?;
    let value_entry = add(cl_value_token1(u0, sc)?, u1)?;
    let value_pos = add(cl_value_token1(s0, ss)?, s1)?;
    let value_hodl = add(cl_value_token1(u0, ss)?, u1)?;
    if value_entry == 0 || value_hodl == 0 {
        return Err(StageError::Invalid("position value floors to zero"));
    }
    let il_bp = signed_ceil(diff_i128(value_hodl, value_pos)?, SK_BPS_DENOM, value_hodl)?;
    let il_drag_bp = signed_ceil(il_bp, SK_DAYS_PER_YEAR, p.horizon_days as u128)?;
    let gas_per_value = ceil_md(p.gas_cost_token1, SK_BPS_DENOM * SK_DAYS_PER_YEAR, value_entry)?;
    let gas_amort_bp = pos_i128(gas_per_value.div_ceil(p.horizon_days as u128))?;
    let net_ev_apr_bp = (p.fee_apr_bp as i128)
        .checked_sub(il_drag_bp)
        .and_then(|v| v.checked_sub(gas_amort_bp))
        .ok_or(StageError::Overflow)?;
    Ok(ClRangeQuote {
        sqrt_price_lower_x96: sa,
        sqrt_price_upper_x96: sb,
        sqrt_price_current_x96: sc,
        sqrt_price_spot_x96: ss,
        liquidity: liq,
        amount0_used: u0,
        amount1_used: u1,
        amount0_spot: s0,
        amount1_spot: s1,
        value_entry_token1: value_entry,
        value_pos_spot_token1: value_pos,
        value_hodl_spot_token1: value_hodl,
        il_bp,
        il_drag_bp,
        gas_amort_bp,
        net_ev_apr_bp,
        in_range_spot: (p.tick_lower..p.tick_upper).contains(&p.tick_spot),
    })
}

// ================================================================================================ 5. Dutch book + Kelly
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct KellyInput {
    /// Model probability, micro (0..=1e6).
    pub p_model: u32,
    /// Ask of the single leg, micro (1..=999_999).
    pub p_mkt: u32,
    /// Fee per share, micro.
    pub fee: u32,
    /// Largest fraction of the bankroll, micro (0..=1e6).
    pub max_frac: u32,
    /// Fractional-Kelly multiplier, micro (0..=1e6; 250_000 = quarter Kelly).
    pub kelly_mult: u32,
    /// Bankroll, micro-USD.
    pub bankroll: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct KellyStake {
    /// p_model - (p_mkt + fee), micro.
    pub edge: i128,
    /// floor(edge * 1e6 / (1e6 - all-in)): full Kelly fraction, micro (0 without an edge).
    pub full_frac: u128,
    /// min(floor(full * kelly_mult / 1e6), max_frac).
    pub frac: u128,
    pub capped: bool,
    /// floor(bankroll * frac / 1e6), micro-USD.
    pub stake: u128,
    /// floor(stake * 1e6 / all-in), micro-shares (1e6 micro-shares pay $1).
    pub shares: u128,
    /// floor(shares * p_model / 1e6) - stake, micro-USD.
    pub expected_profit: i128,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DutchBook {
    /// sum(ask_i + fee_i), micro.
    pub sum_all_in: u128,
    pub is_dutch_book: bool,
    /// floor((1e6 - S) * 1e4 / S) when S < 1e6, else 0.
    pub arb_edge_bp: u128,
    /// Equal payout per outcome: floor((budget - n) * 1e6 / S) micro-shares (0 without a Dutch book).
    pub shares: u128,
    /// ceil(shares * (ask_i + fee_i) / 1e6) per leg, micro-USD (input order).
    pub leg_costs: Vec<u128>,
    pub total_cost: u128,
    /// shares (the payout) - total_cost, micro-USD.
    pub guaranteed_profit: i128,
    /// floor(profit * 1e4 / total_cost) toward minus infinity; 0 when nothing is bought.
    pub profit_bp: i128,
    pub kelly: Option<KellyStake>,
}

fn kelly_stake(k: &KellyInput) -> R<KellyStake> {
    if k.p_model as u128 > SK_MICRO {
        return Err(StageError::Invalid("p_model must be at most 1000000 micro"));
    }
    if k.p_mkt == 0 || k.p_mkt as u128 >= SK_MICRO {
        return Err(StageError::Invalid("p_mkt must be in 1..=999999 micro"));
    }
    let all_in = k.p_mkt as u128 + k.fee as u128;
    if all_in >= SK_MICRO {
        return Err(StageError::Invalid("p_mkt + fee must be below 1000000 micro"));
    }
    if k.max_frac as u128 > SK_MICRO {
        return Err(StageError::Invalid("max_frac must be at most 1000000 micro"));
    }
    if k.kelly_mult as u128 > SK_MICRO {
        return Err(StageError::Invalid("kelly_mult must be at most 1000000 micro"));
    }
    let edge = k.p_model as i128 - all_in as i128;
    let full_frac = if edge > 0 { floor_md(edge as u128, SK_MICRO, SK_MICRO - all_in)? } else { 0 };
    let scaled = floor_md(full_frac, k.kelly_mult as u128, SK_MICRO)?;
    let capped = scaled > k.max_frac as u128;
    let frac = scaled.min(k.max_frac as u128);
    let stake = floor_md(k.bankroll, frac, SK_MICRO)?;
    let shares = floor_md(stake, SK_MICRO, all_in)?;
    let payoff = floor_md(shares, k.p_model as u128, SK_MICRO)?;
    Ok(KellyStake { edge, full_frac, frac, capped, stake, shares, expected_profit: diff_i128(payoff, stake)? })
}

/// Kernel 5: prediction-market Dutch book across `asks` (with per-share `fees`) and an optional single-leg Kelly stake.
pub fn pred_dutch_book_kelly(asks: &[u64], fees: &[u64], budget: u128, kelly: Option<&KellyInput>) -> R<DutchBook> {
    if asks.len() != fees.len() {
        return Err(StageError::Invalid("asks and fees must have the same length"));
    }
    if asks.len() < SK_MIN_OUTCOMES || asks.len() > SK_MAX_OUTCOMES {
        return Err(StageError::Invalid("a market has 2 to 64 outcomes"));
    }
    let mut all_in = Vec::with_capacity(asks.len());
    let mut sum = 0u128;
    for (&ask, &fee) in asks.iter().zip(fees) {
        if ask == 0 || ask as u128 >= SK_MICRO {
            return Err(StageError::Invalid("every ask must be in 1..=999999 micro"));
        }
        if fee as u128 >= SK_MICRO {
            return Err(StageError::Invalid("every fee must be below 1000000 micro"));
        }
        let c = ask as u128 + fee as u128;
        all_in.push(c);
        sum += c;
    }
    let n = asks.len() as u128;
    let is_dutch_book = sum < SK_MICRO;
    let arb_edge_bp = if is_dutch_book { floor_md(SK_MICRO - sum, SK_BPS_DENOM, sum)? } else { 0 };
    let shares = if is_dutch_book && budget > n { floor_md(budget - n, SK_MICRO, sum)? } else { 0 };
    let mut leg_costs = Vec::with_capacity(all_in.len());
    let mut total_cost = 0u128;
    for &c in &all_in {
        let cost = ceil_md(shares, c, SK_MICRO)?;
        leg_costs.push(cost);
        total_cost = add(total_cost, cost)?;
    }
    let guaranteed_profit = diff_i128(shares, total_cost)?;
    let profit_bp = if total_cost == 0 {
        0
    } else if guaranteed_profit >= 0 {
        pos_i128(floor_md(guaranteed_profit as u128, SK_BPS_DENOM, total_cost)?)?
    } else {
        neg_i128(ceil_md(guaranteed_profit.unsigned_abs(), SK_BPS_DENOM, total_cost)?)?
    };
    let kelly = kelly.map(kelly_stake).transpose()?;
    Ok(DutchBook { sum_all_in: sum, is_dutch_book, arb_edge_bp, shares, leg_costs, total_cost, guaranteed_profit, profit_bp, kelly })
}

// ================================================================================================ 6. Atom OEV bid + Felix batch (N-API)
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AtomBidInput {
    /// The auction's gross liquidation bonus, HYPE wei.
    pub gross_bonus_wei: u128,
    /// Execution cost (gas, swap slippage) the planner charges, HYPE wei.
    pub cost_wei: u128,
    /// Bids already counted against today's cap.
    pub spent_today_wei: u128,
    /// Profit-token raw units per 1 HYPE (0 = no price: no bid).
    pub token_raw_per_hype: u128,
    /// Expected symmetric solvers N (Nash share (N - 1) / N).
    pub solvers: u32,
    pub share_floor_bps: u32,
    pub share_ceil_bps: u32,
    pub per_tx_bid_cap_wei: u128,
    pub daily_cap_wei: u128,
    /// The least HYPE-wei net profit a bid must keep (atom_oev_solver's minNetWei).
    pub min_profit_wei: u128,
    /// Gas units of the won bundle, for profit per gas (0 = not reported).
    pub gas_units: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AtomBid {
    pub should_bid: bool,
    /// atom_oev_solver evalAtomBid's reason code ("OK" when bidding).
    pub reason: &'static str,
    pub bid_wei: u128,
    /// value - bid when bidding, else 0.
    pub expected_net_profit_wei: u128,
    /// floor(expected net / gas_units) when bidding with gas_units > 0, else 0.
    pub profit_per_gas_wei: u128,
    /// floor(bid * 1e4 / value) when bidding, else 0.
    pub share_bps: u128,
    /// The share the rule aimed at: min(ceil, max(Nash, floor)).
    pub nash_share_bps: u128,
    /// ceil((bid + min_profit) * token_raw_per_hype / 1e18) when bidding, else 0 (the adapter's minNetProfit).
    pub min_net_profit_token_raw: u128,
    /// max(daily cap - spent today, 0).
    pub daily_remaining_cap_wei: u128,
}

fn atom_no(reason: &'static str, nash_share_bps: u128, daily_remaining_cap_wei: u128) -> AtomBid {
    AtomBid {
        should_bid: false,
        reason,
        bid_wei: 0,
        expected_net_profit_wei: 0,
        profit_per_gas_wei: 0,
        share_bps: 0,
        nash_share_bps,
        min_net_profit_token_raw: 0,
        daily_remaining_cap_wei,
    }
}

/// The Atom sealed-bid rule (first-price, N symmetric solvers: b = (N - 1) / N of value, clamped to the share band, then cut
/// to the per-tx cap, the daily cap left and value - min_profit). Line for line with atom_oev_solver.mjs evalAtomBid.
pub fn atom_oev_nash_bid(a: &AtomBidInput) -> R<AtomBid> {
    if a.solvers > SK_ATOM_MAX_SOLVERS {
        return Err(StageError::Invalid("solvers must be at most 10000"));
    }
    if !(a.share_floor_bps > 0 && a.share_floor_bps <= a.share_ceil_bps && (a.share_ceil_bps as u128) < SK_BPS_DENOM) {
        return Err(StageError::Invalid("the bid share band must satisfy 0 < floor <= ceil < 10000 bps"));
    }
    if a.min_profit_wei == 0 {
        return Err(StageError::Invalid("min_profit_wei must be positive"));
    }
    let (floor_bps, ceil_bps) = (a.share_floor_bps as u128, a.share_ceil_bps as u128);
    let daily_left = a.daily_cap_wei.saturating_sub(a.spent_today_wei);
    let n = a.solvers as u128;
    let nash = if n > 1 { SK_BPS_DENOM * (n - 1) / n } else { floor_bps };
    let share = ceil_bps.min(nash.max(floor_bps));
    if a.token_raw_per_hype == 0 {
        return Ok(atom_no("NO_TOKEN_PRICE", share, daily_left));
    }
    if a.gross_bonus_wei <= a.cost_wei {
        return Ok(atom_no("NO_VALUE", share, daily_left));
    }
    let value = a.gross_bonus_wei - a.cost_wei;
    let floor_wei = ceil_md(value, floor_bps, SK_BPS_DENOM)?;
    let ceil_wei = floor_md(value, ceil_bps, SK_BPS_DENOM)?;
    if floor_wei > ceil_wei {
        return Ok(atom_no("BAND_EMPTY", share, daily_left));
    }
    let aimed = floor_md(value, share, SK_BPS_DENOM)?;
    let target = ceil_wei.min(aimed.max(floor_wei));
    let cap_left = a.per_tx_bid_cap_wei.min(daily_left);
    let bid = target.min(cap_left).min(value.saturating_sub(a.min_profit_wei));
    if bid == 0 || bid < floor_wei {
        return Ok(atom_no(if bid == cap_left { "CAP_BELOW_FLOOR" } else { "NET_BELOW_FLOOR" }, share, daily_left));
    }
    let net = value - bid;
    if net < a.min_profit_wei {
        return Ok(atom_no("NET_BELOW_MIN", share, daily_left));
    }
    let min_net_profit = ceil_md(add(bid, a.min_profit_wei)?, a.token_raw_per_hype, SK_E18)?;
    Ok(AtomBid {
        should_bid: true,
        reason: "OK",
        bid_wei: bid,
        expected_net_profit_wei: net,
        profit_per_gas_wei: net.checked_div(a.gas_units).unwrap_or(0),
        share_bps: floor_md(bid, SK_BPS_DENOM, value)?,
        nash_share_bps: share,
        min_net_profit_token_raw: min_net_profit,
        daily_remaining_cap_wei: daily_left,
    })
}

/// One Felix (Liquity V2) trove, every amount in wei of one unit (feUSD); gas_cost_wei is the liquidation gas already
/// converted to that unit by the caller.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FelixTrove {
    pub debt_wei: u128,
    pub collateral_value_wei: u128,
    pub liq_bonus_bp: u32,
    pub gas_cost_wei: u128,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FelixTroveScore {
    pub index: u32,
    /// collateral_value * 1e4 < debt * mcr_bp (ICR strictly below MCR).
    pub liquidatable: bool,
    /// min(collateral_value, floor(debt * (1e4 + bonus) / 1e4)).
    pub seized_wei: u128,
    /// seized - debt - gas (signed).
    pub net_profit_wei: i128,
    /// liquidatable and net > 0 and net >= min_profit_wei.
    pub profitable: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FelixBatch {
    /// Input order.
    pub troves: Vec<FelixTroveScore>,
    /// Profitable troves by net profit (highest first), then lower index.
    pub profitable_indices: Vec<u32>,
    pub total_net_profit_wei: i128,
}

/// Scores a batch of Felix troves for liquidation (advisory: the sealed keeper's own probe decides any send).
///
/// RANK-ONLY, NOT LIQUIDATOR PnL. `net = seized - debt - gas` is the repay-debt-and-seize-collateral-plus-bonus model
/// (Liquity V1 / Aave style). Liquity V2, which Felix forks, pays the `batchLiquidateTroves` caller differently:
///   * the caller repays no debt and receives no collateral bonus. The debt is offset against the Stability Pool (BOLD/feUSD
///     burned), which takes the collateral up to debt * (1 + LIQUIDATION_PENALTY_SP) at the oracle price (any excess returns
///     to the borrower as a collateral surplus), or else is redistributed to other troves at LIQUIDATION_PENALTY_REDISTRIBUTION;
///     the penalty (`liq_bonus_bp` here) accrues to SP depositors or those troves, never to the caller;
///   * the caller's whole gross reward is gas compensation per liquidated trove: the fixed gas-token deposit
///     ETH_GAS_COMPENSATION (Liquity V2: 0.0375 WETH) plus min(coll_qty / COLL_GAS_COMPENSATION_DIVISOR,
///     COLL_GAS_COMPENSATION_CAP) of the collateral token (Liquity V2: divisor 200 = 0.5 %, cap 2 tokens).
///
/// So the caller's real net is gas_comp_deposit_value + min(coll_qty / 200, cap) * price - gas: positive even for an
/// underwater trove (collateral < debt, scored here as a loss), saturating at the cap, and independent of `liq_bonus_bp`
/// and of debt. apex/felix_cdp_liquidation_watcher.py prices that reward (0.5 % collateral rate, observed Felix feUSD gas
/// compensation 0). Not corrected here because an exact rule needs inputs this kernel does not take (collateral quantity
/// in token units and its price for the per-token cap, the converted gas-token deposit) and Felix's deployed constants, which
/// are not pinned in this repo; changing the N-API input shape also changes mev_bot/v3's keeper call (mev_bot/ edits need owner consent). Behaviour is
/// therefore unchanged (contract 2 changes only the SOR rule); treat `profitable` / `total_net_profit_wei` as a ranking.
pub fn felix_trove_batch(mcr_bp: u32, min_profit_wei: u128, troves: &[FelixTrove]) -> R<FelixBatch> {
    if mcr_bp as u128 <= SK_BPS_DENOM || mcr_bp > 100_000 {
        return Err(StageError::Invalid("mcr_bp must be in 10001..=100000"));
    }
    if min_profit_wei > I128_MAX_U {
        return Err(StageError::Invalid("min_profit_wei must be at most 2^127 - 1"));
    }
    if troves.len() > SK_MAX_TROVES {
        return Err(StageError::Invalid("at most 1024 troves"));
    }
    let mut out = Vec::with_capacity(troves.len());
    for (i, t) in troves.iter().enumerate() {
        if t.debt_wei == 0 {
            return Err(StageError::Invalid("trove debt_wei must be positive"));
        }
        if t.liq_bonus_bp as u128 > SK_BPS_DENOM {
            return Err(StageError::Invalid("trove liq_bonus_bp must be at most 10000"));
        }
        let liquidatable = mul_wide(t.collateral_value_wei, SK_BPS_DENOM) < mul_wide(t.debt_wei, mcr_bp as u128);
        let claim = mul_div_floor(t.debt_wei, SK_BPS_DENOM + t.liq_bonus_bp as u128, SK_BPS_DENOM).unwrap_or(u128::MAX);
        let seized = t.collateral_value_wei.min(claim);
        let net = diff_i128(seized, t.debt_wei)?.checked_sub(pos_i128(t.gas_cost_wei)?).ok_or(StageError::Overflow)?;
        let profitable = liquidatable && net > 0 && net >= min_profit_wei as i128;
        out.push(FelixTroveScore { index: i as u32, liquidatable, seized_wei: seized, net_profit_wei: net, profitable });
    }
    let mut picked: Vec<&FelixTroveScore> = out.iter().filter(|s| s.profitable).collect();
    picked.sort_by(|a, b| b.net_profit_wei.cmp(&a.net_profit_wei).then(a.index.cmp(&b.index)));
    let mut total = 0i128;
    for s in &picked {
        total = total.checked_add(s.net_profit_wei).ok_or(StageError::Overflow)?;
    }
    let profitable_indices = picked.iter().map(|s| s.index).collect();
    Ok(FelixBatch { troves: out, profitable_indices, total_net_profit_wei: total })
}

/// Kernel 6 (N-API): the Atom bid and the Felix batch, each optional; any section's refusal refuses the call.
pub fn atom_oev_nash_bid_and_felix_batch(
    atom: Option<&AtomBidInput>,
    felix: Option<(u32, u128, &[FelixTrove])>,
) -> R<(Option<AtomBid>, Option<FelixBatch>)> {
    let a = atom.map(atom_oev_nash_bid).transpose()?;
    let f = felix.map(|(mcr, min_profit, troves)| felix_trove_batch(mcr, min_profit, troves)).transpose()?;
    Ok((a, f))
}

/// Every rule and constant the Python and JS twins must share before dispatching to this build (isolated SK_* namespace).
pub fn contract() -> String {
    let fields: [(&str, i128); 21] = [
        ("SK_BPS_DENOM", SK_BPS_DENOM as i128),
        ("SK_PX_SCALE", SK_PX_SCALE as i128),
        ("SK_MICRO", SK_MICRO as i128),
        ("SK_E18", SK_E18 as i128),
        ("SK_Q96", SK_Q96 as i128),
        ("SK_MAX_VENUES", SK_MAX_VENUES as i128),
        ("SK_MAX_INTENTS", SK_MAX_INTENTS as i128),
        ("SK_MIN_OUTCOMES", SK_MIN_OUTCOMES as i128),
        ("SK_MAX_OUTCOMES", SK_MAX_OUTCOMES as i128),
        ("SK_MAX_TROVES", SK_MAX_TROVES as i128),
        ("SK_CL_MAX_TICK", SK_CL_MAX_TICK as i128),
        ("SK_DAYS_PER_YEAR", SK_DAYS_PER_YEAR as i128),
        ("SK_MAX_HORIZON_DAYS", SK_MAX_HORIZON_DAYS as i128),
        ("SK_ATOM_MAX_SOLVERS", SK_ATOM_MAX_SOLVERS as i128),
        ("SK_OPT_MAX_PRICE", SK_OPT_MAX_PRICE as i128),
        ("SK_OPT_MAX_YEARS", SK_OPT_MAX_YEARS as i128),
        ("SK_OPT_MAX_ABS_RATE", SK_OPT_MAX_ABS_RATE as i128),
        ("SK_OPT_MAX_SVI", SK_OPT_MAX_SVI as i128),
        ("SK_OPT_NCDF_HART_WEST", 1),
        ("SK_NET_REDUCTION_FIRST", 1),
        ("SK_FELIX_MAX_MCR_BP", 100_000),
    ];
    let mut text = format!("stage_kernels/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

/// Strict PyO3 boundary wrappers registered into `apex_core` by `register` (feature "python"). Integers refuse Python `bool`;
/// lists are exact tuples or lists; floats must be Python floats (finite checks happen in the kernel).
#[cfg(feature = "python")]
pub mod pybind {
    use pyo3::exceptions::{PyTypeError, PyValueError};
    use pyo3::prelude::*;
    use pyo3::types::{PyBool, PyFloat, PyList, PyTuple};

    use super::{ClRangeInput, KellyInput, NetIntent, OptionInput, SorVenue, StageError, SviParams};

    fn no_bool(value: &Bound<'_, PyAny>, what: &str) -> PyResult<()> {
        if value.is_instance_of::<PyBool>() || value.extract::<bool>().is_ok() {
            return Err(PyTypeError::new_err(format!("{what} must be an int, not a bool")));
        }
        Ok(())
    }

    fn flag(value: &Bound<'_, PyAny>, what: &str) -> PyResult<bool> {
        if !value.is_instance_of::<PyBool>() {
            return Err(PyTypeError::new_err(format!("{what} must be a bool")));
        }
        value.extract::<bool>()
    }

    fn int_u32(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u32> {
        no_bool(value, what)?;
        value.extract::<u32>()
    }

    fn int_u64(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u64> {
        no_bool(value, what)?;
        value.extract::<u64>()
    }

    fn int_u128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u128> {
        no_bool(value, what)?;
        value.extract::<u128>()
    }

    fn int_i32(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i32> {
        no_bool(value, what)?;
        value.extract::<i32>()
    }

    fn int_i128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i128> {
        no_bool(value, what)?;
        value.extract::<i128>()
    }

    fn real(value: &Bound<'_, PyAny>, what: &str) -> PyResult<f64> {
        if !value.is_exact_instance_of::<PyFloat>() {
            return Err(PyTypeError::new_err(format!("{what} must be a float")));
        }
        value.extract::<f64>()
    }

    fn items<'py>(value: &Bound<'py, PyAny>, what: &str, max_len: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let v: Vec<Bound<'py, PyAny>> = if value.is_exact_instance_of::<PyTuple>() {
            value.cast::<PyTuple>()?.iter().collect()
        } else if value.is_exact_instance_of::<PyList>() {
            value.cast::<PyList>()?.iter().collect()
        } else {
            return Err(PyTypeError::new_err(format!("{what} must be an exact tuple or list")));
        };
        if v.len() > max_len {
            return Err(PyValueError::new_err(format!("{what}: {} items, at most {max_len}", v.len())));
        }
        Ok(v)
    }

    fn fields<'py>(value: &Bound<'py, PyAny>, what: &str, n: usize) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let v = items(value, what, usize::MAX)?;
        if v.len() != n {
            return Err(PyValueError::new_err(format!("{what} has {n} fields")));
        }
        Ok(v)
    }

    fn refusal(e: StageError) -> PyErr {
        PyValueError::new_err(e.to_string())
    }

    type SorOut = (Vec<(u32, u128, u128, u128)>, u128, u128, u128, u128, u128, u128, u128, u32);

    /// venues: [(venue_id, best_px, depth_qty, taker_fee_bp, max_notional_cap, margin_headroom)]. Returns (fills
    /// [(venue_id, qty, notional, fee)], filled, residual, gross, fees, all_in, vwap_px, all_in_px, venues_used).
    #[pyfunction]
    pub fn sk_sor_optimal_split(is_buy: &Bound<'_, PyAny>, total_qty: &Bound<'_, PyAny>, venues: &Bound<'_, PyAny>) -> PyResult<SorOut> {
        let rows = items(venues, "venues", super::SK_MAX_VENUES + 1)?;
        let mut vs = Vec::with_capacity(rows.len());
        for row in &rows {
            let f = fields(row, "a venue", 6)?;
            vs.push(SorVenue {
                venue_id: int_u32(&f[0], "venue_id")?,
                best_px: int_u128(&f[1], "best_px")?,
                depth_qty: int_u128(&f[2], "depth_qty")?,
                taker_fee_bp: int_u32(&f[3], "taker_fee_bp")?,
                max_notional_cap: int_u128(&f[4], "max_notional_cap")?,
                margin_headroom: int_u128(&f[5], "margin_headroom")?,
            });
        }
        let r = super::sor_optimal_split(flag(is_buy, "is_buy")?, int_u128(total_qty, "total_qty")?, &vs).map_err(refusal)?;
        Ok((
            r.fills.iter().map(|f| (f.venue_id, f.qty, f.notional, f.fee)).collect(),
            r.filled_qty,
            r.residual_qty,
            r.gross_notional,
            r.total_fees,
            r.all_in_notional,
            r.vwap_px,
            r.all_in_px,
            r.venues_used,
        ))
    }

    type NetOut = (Vec<(u32, i128, u128, u128, u128, u128, u32, u32)>, Vec<(u32, u32, i128, i128)>, u128, u128, u128, u32);

    /// intents: [(pod_id, asset_idx, signed_qty, is_reduction)]. Returns (assets [(asset_idx, net_residual, gross, buy, sell,
    /// cancelled, savings_bps, intents)], attributions [(pod_id, asset_idx, exec_qty, internal_qty)], gross, net_abs,
    /// cancelled, savings_bps).
    #[pyfunction]
    pub fn sk_center_book_netting_fast(intents: &Bound<'_, PyAny>) -> PyResult<NetOut> {
        let rows = items(intents, "intents", super::SK_MAX_INTENTS + 1)?;
        let mut xs = Vec::with_capacity(rows.len());
        for row in &rows {
            let f = fields(row, "an intent", 4)?;
            xs.push(NetIntent {
                pod_id: int_u32(&f[0], "pod_id")?,
                asset_idx: int_u32(&f[1], "asset_idx")?,
                signed_qty: int_i128(&f[2], "signed_qty")?,
                is_reduction: flag(&f[3], "is_reduction")?,
            });
        }
        let r = super::center_book_netting_fast(&xs).map_err(refusal)?;
        Ok((
            r.assets
                .iter()
                .map(|a| (a.asset_idx, a.net_residual, a.gross_qty, a.buy_qty, a.sell_qty, a.cancelled_internal, a.savings_bps, a.intents))
                .collect(),
            r.attributions.iter().map(|a| (a.pod_id, a.asset_idx, a.exec_qty, a.internal_qty)).collect(),
            r.gross_qty,
            r.net_abs_qty,
            r.cancelled_internal,
            r.savings_bps,
        ))
    }

    type OptOut = (f64, f64, f64, f64, f64, f64, f64, f64, f64, f64, f64);

    /// svi: (a, b, rho, m, sigma). Returns (forward, log_moneyness, total_variance, iv, price, delta, gamma, vega, theta,
    /// rv_price, vrp_edge_bp).
    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn sk_options_bs_svi_greeks(
        spot: &Bound<'_, PyAny>,
        strike: &Bound<'_, PyAny>,
        t_years: &Bound<'_, PyAny>,
        rate: &Bound<'_, PyAny>,
        is_call: &Bound<'_, PyAny>,
        svi: &Bound<'_, PyAny>,
        realized_vol: &Bound<'_, PyAny>,
    ) -> PyResult<OptOut> {
        let s = fields(svi, "an SVI slice", 5)?;
        let o = OptionInput {
            spot: real(spot, "spot")?,
            strike: real(strike, "strike")?,
            t_years: real(t_years, "t_years")?,
            rate: real(rate, "rate")?,
            is_call: flag(is_call, "is_call")?,
            svi: SviParams {
                a: real(&s[0], "svi a")?,
                b: real(&s[1], "svi b")?,
                rho: real(&s[2], "svi rho")?,
                m: real(&s[3], "svi m")?,
                sigma: real(&s[4], "svi sigma")?,
            },
            realized_vol: real(realized_vol, "realized_vol")?,
        };
        let g = super::options_bs_svi_greeks(&o).map_err(refusal)?;
        Ok((g.forward, g.log_moneyness, g.total_variance, g.iv, g.price, g.delta, g.gamma, g.vega, g.theta, g.rv_price, g.vrp_edge_bp))
    }

    type ClOut = ((u128, u128, u128, u128), (u128, u128, u128, u128, u128), (u128, u128, u128), (i128, i128, i128, i128), bool);

    /// p: (amount0, amount1, tick_lower, tick_upper, tick_current, tick_spot, fee_apr_bp, gas_cost_token1, horizon_days).
    /// Returns ((sqrt lower, upper, current, spot), (liquidity, amount0_used, amount1_used, amount0_spot, amount1_spot),
    /// (value_entry, value_pos_spot, value_hodl_spot), (il_bp, il_drag_bp, gas_amort_bp, net_ev_apr_bp), in_range_spot).
    #[pyfunction]
    pub fn sk_clmm_univ3_range_math(p: &Bound<'_, PyAny>) -> PyResult<ClOut> {
        let f = fields(p, "a CLMM position", 9)?;
        let q = super::clmm_univ3_range_math(&ClRangeInput {
            amount0: int_u128(&f[0], "amount0")?,
            amount1: int_u128(&f[1], "amount1")?,
            tick_lower: int_i32(&f[2], "tick_lower")?,
            tick_upper: int_i32(&f[3], "tick_upper")?,
            tick_current: int_i32(&f[4], "tick_current")?,
            tick_spot: int_i32(&f[5], "tick_spot")?,
            fee_apr_bp: int_u32(&f[6], "fee_apr_bp")?,
            gas_cost_token1: int_u128(&f[7], "gas_cost_token1")?,
            horizon_days: int_u32(&f[8], "horizon_days")?,
        })
        .map_err(refusal)?;
        Ok((
            (q.sqrt_price_lower_x96, q.sqrt_price_upper_x96, q.sqrt_price_current_x96, q.sqrt_price_spot_x96),
            (q.liquidity, q.amount0_used, q.amount1_used, q.amount0_spot, q.amount1_spot),
            (q.value_entry_token1, q.value_pos_spot_token1, q.value_hodl_spot_token1),
            (q.il_bp, q.il_drag_bp, q.gas_amort_bp, q.net_ev_apr_bp),
            q.in_range_spot,
        ))
    }

    type KellyOut = (i128, u128, u128, bool, u128, u128, i128);
    type DutchOut = (u128, bool, u128, u128, Vec<u128>, u128, i128, i128, Option<KellyOut>);

    /// kelly: (p_model, p_mkt, fee, max_frac, kelly_mult, bankroll) or None. Returns (sum_all_in, is_dutch_book, arb_edge_bp,
    /// shares, leg_costs, total_cost, guaranteed_profit, profit_bp, kelly tuple | None).
    #[pyfunction]
    pub fn sk_pred_dutch_book_kelly(
        asks: &Bound<'_, PyAny>,
        fees: &Bound<'_, PyAny>,
        budget: &Bound<'_, PyAny>,
        kelly: &Bound<'_, PyAny>,
    ) -> PyResult<DutchOut> {
        let a: Vec<u64> = items(asks, "asks", super::SK_MAX_OUTCOMES + 1)?.iter().map(|x| int_u64(x, "ask")).collect::<PyResult<_>>()?;
        let f: Vec<u64> = items(fees, "fees", super::SK_MAX_OUTCOMES + 1)?.iter().map(|x| int_u64(x, "fee")).collect::<PyResult<_>>()?;
        let k = if kelly.is_none() {
            None
        } else {
            let k = fields(kelly, "a Kelly section", 6)?;
            Some(KellyInput {
                p_model: int_u32(&k[0], "p_model")?,
                p_mkt: int_u32(&k[1], "p_mkt")?,
                fee: int_u32(&k[2], "fee")?,
                max_frac: int_u32(&k[3], "max_frac")?,
                kelly_mult: int_u32(&k[4], "kelly_mult")?,
                bankroll: int_u128(&k[5], "bankroll")?,
            })
        };
        let d = super::pred_dutch_book_kelly(&a, &f, int_u128(budget, "budget")?, k.as_ref()).map_err(refusal)?;
        Ok((
            d.sum_all_in,
            d.is_dutch_book,
            d.arb_edge_bp,
            d.shares,
            d.leg_costs,
            d.total_cost,
            d.guaranteed_profit,
            d.profit_bp,
            d.kelly.map(|k| (k.edge, k.full_frac, k.frac, k.capped, k.stake, k.shares, k.expected_profit)),
        ))
    }

    #[pyfunction]
    pub fn stage_kernels_contract() -> String {
        super::contract()
    }

    /// Called from py.rs's module initialiser.
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(sk_sor_optimal_split, m)?)?;
        m.add_function(wrap_pyfunction!(sk_center_book_netting_fast, m)?)?;
        m.add_function(wrap_pyfunction!(sk_options_bs_svi_greeks, m)?)?;
        m.add_function(wrap_pyfunction!(sk_clmm_univ3_range_math, m)?)?;
        m.add_function(wrap_pyfunction!(sk_pred_dutch_book_kelly, m)?)?;
        m.add_function(wrap_pyfunction!(stage_kernels_contract, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    const PX: u128 = SK_PX_SCALE;
    const E18: u128 = SK_E18;

    fn venue(id: u32, px: u128, depth: u128, fee: u32) -> SorVenue {
        SorVenue { venue_id: id, best_px: px, depth_qty: depth, taker_fee_bp: fee, max_notional_cap: u128::MAX, margin_headroom: u128::MAX }
    }

    // ------------------------------------------------------------------------------------------- 1. SOR
    #[test]
    fn sor_golden_buy_takes_cheapest_all_in_first() {
        // all-in: C 100.02 < B 99.95 * 1.001 = 100.04995 < A 100 * 1.0005 = 100.05
        let vs = [venue(1, 100 * PX, 5 * PX, 5), venue(2, 9_995_000_000, 2 * PX, 10), venue(3, 10_002_000_000, 10 * PX, 0)];
        let r = sor_optimal_split(true, 12 * PX, &vs).unwrap();
        assert_eq!(r.fills.iter().map(|f| f.qty).collect::<Vec<_>>(), vec![0, 2 * PX, 10 * PX]);
        assert_eq!(r.fills[2].notional, 100_020_000_000);
        assert_eq!((r.fills[1].notional, r.fills[1].fee), (19_990_000_000, 19_990_000));
        assert_eq!((r.filled_qty, r.residual_qty, r.venues_used), (12 * PX, 0, 2));
        assert_eq!((r.gross_notional, r.total_fees, r.all_in_notional), (120_010_000_000, 19_990_000, 120_029_990_000));
        assert_eq!((r.vwap_px, r.all_in_px), (10_000_833_334, 10_002_499_167));
    }

    #[test]
    fn sor_sell_prefers_highest_net_bid_and_caps_bind() {
        // sell: A nets 100 * 0.9995 = 99.95, B 100.01 * 0.999 = 99.91999: A first
        let mut a = venue(7, 100 * PX, 10 * PX, 5);
        a.max_notional_cap = 300 * PX; // 3 units of notional room (the notional cap counts the notional only)
        let b = venue(3, 10_001_000_000, 10 * PX, 10);
        let r = sor_optimal_split(false, 5 * PX, &[a, b]).unwrap();
        assert_eq!(r.fills[0].qty, 3 * PX);
        assert_eq!(r.fills[1].qty, 2 * PX);
        assert_eq!(r.fills[0].notional, 300 * PX);
        // sell rounds the notional down and fees up: all-in < gross
        assert!(r.all_in_notional < r.gross_notional);
        assert_eq!(r.residual_qty, 0);
        // residual when every venue is exhausted
        let r = sor_optimal_split(true, 100 * PX, &[venue(1, PX, PX, 0)]).unwrap();
        assert_eq!((r.filled_qty, r.residual_qty), (PX, 99 * PX));
        // nothing fills: zero VWAP, no division
        let mut z = venue(1, PX, PX, 0);
        z.max_notional_cap = 0;
        let r = sor_optimal_split(true, PX, &[z]).unwrap();
        assert_eq!((r.filled_qty, r.vwap_px, r.all_in_px, r.venues_used), (0, 0, 0, 0));
    }

    #[test]
    fn sor_margin_headroom_includes_the_taker_fee() {
        // Wave 61 B3 regression: contract 1 filled 3 units here (notional 300, fee 0.15: 300.15 of 300 headroom).
        let mut a = venue(1, 100 * PX, 10 * PX, 5);
        a.margin_headroom = 300 * PX;
        for is_buy in [true, false] {
            let r = sor_optimal_split(is_buy, 5 * PX, &[a]).unwrap();
            let f = r.fills[0];
            assert_eq!(f.qty, 299_850_074, "floor(floor(300e8 * 1e4 / 10005) * 1e8 / 100e8)");
            assert!(f.notional + f.fee <= a.margin_headroom);
            assert_eq!(r.residual_qty, 5 * PX - 299_850_074);
        }
        let r = sor_optimal_split(true, 5 * PX, &[a]).unwrap();
        assert_eq!((r.fills[0].notional, r.fills[0].fee), (29_985_007_400, 14_992_504));
        // tight: one more unit of qty would break the headroom
        let n1 = ceil_md(299_850_075, 100 * PX, PX).unwrap();
        assert!(n1 + ceil_md(n1, 5, 10_000).unwrap() > a.margin_headroom);
        // headroom exactly notional + fee fills in full; one wei less does not
        a.margin_headroom = 300 * PX + 15_000_000;
        assert_eq!(sor_optimal_split(true, 3 * PX, &[a]).unwrap().filled_qty, 3 * PX);
        a.margin_headroom -= 1;
        assert!(sor_optimal_split(true, 3 * PX, &[a]).unwrap().filled_qty < 3 * PX);
        // a fee-free venue keeps the full headroom; the notional cap alone still admits notional == cap
        let mut z = venue(2, 100 * PX, 10 * PX, 0);
        z.margin_headroom = 300 * PX;
        assert_eq!(sor_optimal_split(true, 5 * PX, &[z]).unwrap().filled_qty, 3 * PX);
        let mut c = venue(3, 100 * PX, 10 * PX, 5);
        c.max_notional_cap = 300 * PX;
        let r = sor_optimal_split(true, 5 * PX, &[c]).unwrap();
        assert_eq!((r.fills[0].qty, r.fills[0].notional), (3 * PX, 300 * PX));
        // u128::MAX headroom never overflows the ceiling
        let mut m = venue(4, PX, PX, 9_999);
        m.margin_headroom = u128::MAX;
        assert_eq!(sor_optimal_split(true, PX, &[m]).unwrap().filled_qty, PX);
    }

    #[test]
    fn sor_ties_break_on_venue_id_and_refusals() {
        let r = sor_optimal_split(true, PX, &[venue(9, PX, PX, 0), venue(2, PX, PX, 0)]).unwrap();
        assert_eq!((r.fills[0].qty, r.fills[1].qty), (0, PX));
        assert_eq!(sor_optimal_split(true, 0, &[venue(1, PX, PX, 0)]), Err(StageError::Invalid("total_qty must be positive")));
        assert_eq!(sor_optimal_split(true, 1, &[]), Err(StageError::Invalid("at least one venue is required")));
        assert_eq!(sor_optimal_split(true, 1, &[venue(1, 0, PX, 0)]), Err(StageError::Invalid("best_px must be positive")));
        assert_eq!(sor_optimal_split(true, 1, &[venue(1, PX, PX, 10_000)]), Err(StageError::Invalid("taker_fee_bp must be below 10000")));
        assert_eq!(sor_optimal_split(true, 1, &[venue(1, PX, PX, 0), venue(1, PX, PX, 0)]), Err(StageError::Invalid("duplicate venue_id")));
        let many: Vec<SorVenue> = (0..65).map(|i| venue(i, PX, PX, 0)).collect();
        assert_eq!(sor_optimal_split(true, 1, &many), Err(StageError::Invalid("at most 64 venues")));
        // one venue's notional fits u128 exactly; two of them overflow the gross: refused, never wrapped
        assert_eq!(sor_optimal_split(true, PX, &[venue(1, u128::MAX, u128::MAX, 0)]).unwrap().gross_notional, u128::MAX);
        assert_eq!(sor_optimal_split(true, 2 * PX, &[venue(1, u128::MAX, PX, 0), venue(2, u128::MAX, PX, 0)]), Err(StageError::Overflow));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(256))]
        #[test]
        fn sor_conserves_and_is_greedy_optimal(
            is_buy in any::<bool>(), total in 1u128..(1u128 << 50),
            raw in proptest::collection::vec((1u128..(1u128 << 40), 0u128..(1u128 << 45), 0u32..10_000, 0u128..(1u128 << 60), 0u128..(1u128 << 60)), 1..12),
        ) {
            let vs: Vec<SorVenue> = raw.iter().enumerate().map(|(i, &(px, d, f, c, m))| SorVenue {
                venue_id: i as u32, best_px: px, depth_qty: d, taker_fee_bp: f, max_notional_cap: c, margin_headroom: m }).collect();
            let r = sor_optimal_split(is_buy, total, &vs).unwrap();
            prop_assert_eq!(r.filled_qty + r.residual_qty, total);
            prop_assert_eq!(r.fills.iter().map(|f| f.qty).sum::<u128>(), r.filled_qty);
            let head = |v: &SorVenue| mul_div_floor(v.margin_headroom, 10_000, 10_000 + v.taker_fee_bp as u128).unwrap();
            let cap_qty = |v: &SorVenue| mul_div_floor(v.max_notional_cap.min(head(v)), PX, v.best_px).unwrap_or(u128::MAX).min(v.depth_qty);
            for (v, f) in vs.iter().zip(&r.fills) {
                prop_assert!(f.qty <= cap_qty(v));
                prop_assert!(f.notional <= v.max_notional_cap);
                prop_assert!(f.notional + f.fee <= v.margin_headroom, "notional + fee over the margin headroom");
                prop_assert!(f.fee <= f.notional);
            }
            let key = |v: &SorVenue| mul_wide(v.best_px, if is_buy { 10_000 + v.taker_fee_bp as u128 } else { 10_000 - v.taker_fee_bp as u128 });
            for (i, vi) in vs.iter().enumerate() {
                for (j, vj) in vs.iter().enumerate() {
                    let better = if is_buy { key(vi) < key(vj) } else { key(vi) > key(vj) };
                    if better && r.fills[j].qty > 0 {
                        prop_assert_eq!(r.fills[i].qty, cap_qty(vi), "a better venue {} left capacity while {} filled", i, j);
                    }
                }
            }
        }
    }

    // ------------------------------------------------------------------------------------------- 2. netting
    fn intent(pod: u32, asset: u32, q: i128, red: bool) -> NetIntent {
        NetIntent { pod_id: pod, asset_idx: asset, signed_qty: q, is_reduction: red }
    }

    #[test]
    fn netting_golden_reductions_cross_first_and_conserve() {
        let xs = [intent(1, 5, 10, false), intent(2, 5, -4, true), intent(3, 5, 6, true), intent(4, 2, -7, false), intent(5, 2, 7, false)];
        let r = center_book_netting_fast(&xs).unwrap();
        assert_eq!(r.assets.iter().map(|a| a.asset_idx).collect::<Vec<_>>(), vec![2, 5]);
        let a5 = r.assets[1];
        assert_eq!((a5.net_residual, a5.gross_qty, a5.buy_qty, a5.sell_qty, a5.cancelled_internal, a5.savings_bps, a5.intents), (12, 20, 16, 4, 8, 4_000, 3));
        let a2 = r.assets[0];
        assert_eq!((a2.net_residual, a2.cancelled_internal, a2.savings_bps), (0, 14, 10_000));
        let ex: Vec<(i128, i128)> = r.attributions.iter().map(|a| (a.exec_qty, a.internal_qty)).collect();
        assert_eq!(ex, vec![(10, 0), (0, -4), (2, 4), (0, -7), (0, 7)]);
        assert_eq!((r.gross_qty, r.net_abs_qty, r.cancelled_internal, r.savings_bps), (34, 12, 22, 6_470));
    }

    #[test]
    fn netting_pro_rata_largest_remainder_ties_to_input_order() {
        let xs = [intent(1, 0, 3, false), intent(2, 0, 3, false), intent(3, 0, 3, false), intent(4, 0, -4, false)];
        let r = center_book_netting_fast(&xs).unwrap();
        let ex: Vec<(i128, i128)> = r.attributions.iter().map(|a| (a.exec_qty, a.internal_qty)).collect();
        assert_eq!(ex, vec![(1, 2), (2, 1), (2, 1), (0, -4)]);
        // a short dominant side
        let r = center_book_netting_fast(&[intent(1, 0, -5, false), intent(2, 0, 2, true), intent(3, 0, -1, true)]).unwrap();
        let ex: Vec<(i128, i128)> = r.attributions.iter().map(|a| (a.exec_qty, a.internal_qty)).collect();
        assert_eq!(ex, vec![(-4, -1), (0, 2), (0, -1)]);
        assert_eq!(r.assets[0].net_residual, -4);
    }

    #[test]
    fn netting_refusals_and_extremes() {
        assert_eq!(center_book_netting_fast(&[]), Err(StageError::Invalid("at least one intent is required")));
        assert_eq!(center_book_netting_fast(&[intent(1, 0, 0, false)]), Err(StageError::Invalid("signed_qty must be non-zero")));
        let many = vec![intent(1, 0, 1, false); SK_MAX_INTENTS + 1];
        assert_eq!(center_book_netting_fast(&many), Err(StageError::Invalid("at most 4096 intents")));
        let r = center_book_netting_fast(&[intent(1, 0, i128::MIN, false)]).unwrap();
        assert_eq!((r.assets[0].net_residual, r.attributions[0].exec_qty), (i128::MIN, i128::MIN));
        let r = center_book_netting_fast(&[intent(1, 0, i128::MAX, false), intent(2, 0, i128::MIN, false)]).unwrap();
        assert_eq!((r.assets[0].net_residual, r.assets[0].cancelled_internal), (-1, u128::MAX - 1));
        // a net residual past i128 is refused, never wrapped
        assert_eq!(center_book_netting_fast(&[intent(1, 0, i128::MAX, false), intent(2, 0, i128::MAX, false)]), Err(StageError::Overflow));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(256))]
        #[test]
        fn netting_conservation(raw in proptest::collection::vec((0u32..4, 0u32..3, -1_000_000i128..1_000_000, any::<bool>()), 1..40)) {
            let xs: Vec<NetIntent> = raw.iter().filter(|r| r.2 != 0).map(|&(p, a, q, red)| intent(p, a, q, red)).collect();
            prop_assume!(!xs.is_empty());
            let r = center_book_netting_fast(&xs).unwrap();
            for a in &r.assets {
                let members: Vec<usize> = (0..xs.len()).filter(|&i| xs[i].asset_idx == a.asset_idx).collect();
                let sum: i128 = members.iter().map(|&i| xs[i].signed_qty).sum();
                prop_assert_eq!(sum, a.net_residual);
                let exec: i128 = members.iter().map(|&i| r.attributions[i].exec_qty).sum();
                prop_assert_eq!(exec, a.net_residual);
                prop_assert_eq!(a.gross_qty, a.net_residual.unsigned_abs() + a.cancelled_internal);
            }
            for (x, at) in xs.iter().zip(&r.attributions) {
                prop_assert_eq!(at.exec_qty + at.internal_qty, x.signed_qty);
                prop_assert!(at.exec_qty == 0 || at.exec_qty.signum() == x.signed_qty.signum());
                prop_assert!(at.internal_qty == 0 || at.internal_qty.signum() == x.signed_qty.signum());
            }
        }
    }

    // ------------------------------------------------------------------------------------------- 3. options
    fn flat(w: f64) -> SviParams {
        SviParams { a: w, b: 0.0, rho: 0.0, m: 0.0, sigma: 0.1 }
    }

    fn opt(spot: f64, strike: f64, t: f64, rate: f64, is_call: bool, svi: SviParams, rv: f64) -> OptionInput {
        OptionInput { spot, strike, t_years: t, rate, is_call, svi, realized_vol: rv }
    }

    #[test]
    fn float_primitives_match_reference_values() {
        assert_eq!(sk_exp(0.0), 1.0);
        assert!((sk_exp(1.0) - std::f64::consts::E).abs() <= 4.0 * f64::EPSILON);
        assert!((sk_exp(-20.5) / (-20.5f64).exp() - 1.0).abs() < 1e-15);
        assert!((sk_exp(700.0) / 700f64.exp() - 1.0).abs() < 1e-14);
        assert_eq!(sk_exp(-800.0), 0.0);
        assert_eq!(sk_exp(710.0), f64::INFINITY);
        assert!(sk_exp(f64::NAN).is_nan());
        assert_eq!(sk_ln(1.0), 0.0);
        assert!((sk_ln(2.0) - std::f64::consts::LN_2).abs() <= f64::EPSILON);
        assert!((sk_ln(1e-300) - (1e-300f64).ln()).abs() < 1e-12);
        assert!(sk_ln(0.0).is_nan() && sk_ln(-1.0).is_nan() && sk_ln(f64::INFINITY).is_nan());
        assert_eq!(sk_ncdf(0.0), 0.5);
        assert!((sk_ncdf(1.959_963_984_540_054) - 0.975).abs() < 1e-14);
        assert!((sk_ncdf(-3.0) - 0.001_349_898_031_630_094_6).abs() < 1e-15);
        assert_eq!(sk_ncdf(40.0), 1.0);
        assert_eq!(sk_ncdf(-40.0), 0.0);
    }

    #[test]
    fn options_golden_atm_call_and_put_call_parity() {
        // flat 20 % vol (w = 0.04 over one year), S = K = 100, r = 0: BS call 7.965567455405804
        let c = options_bs_svi_greeks(&opt(100.0, 100.0, 1.0, 0.0, true, flat(0.04), 0.2)).unwrap();
        assert!((c.iv - 0.2).abs() < 1e-15);
        assert!((c.price - 7.965_567_455_405_804).abs() < 1e-11, "{}", c.price);
        assert!((c.delta - 0.539_827_837_277_028_9).abs() < 1e-13);
        assert!((c.vega - 39.695_254_747_701_18).abs() < 1e-10);
        assert!(c.vrp_edge_bp.abs() < 1e-9, "the forecast equals the smile: no edge");
        let p = options_bs_svi_greeks(&opt(100.0, 100.0, 1.0, 0.0, false, flat(0.04), 0.2)).unwrap();
        assert!((c.price - p.price).abs() < 1e-12);
        assert!((c.delta - p.delta - 1.0).abs() < 1e-15);
        assert_eq!(c.gamma, p.gamma);
        // with a rate and a skewed smile: C - P = S - K e^{-rT}
        let svi = SviParams { a: 0.02, b: 0.4, rho: -0.3, m: 0.05, sigma: 0.2 };
        let c = options_bs_svi_greeks(&opt(2_500.0, 2_700.0, 0.25, 0.05, true, svi, 0.5)).unwrap();
        let p = options_bs_svi_greeks(&opt(2_500.0, 2_700.0, 0.25, 0.05, false, svi, 0.5)).unwrap();
        let parity = 2_500.0 - 2_700.0 * (-0.05f64 * 0.25).exp();
        assert!((c.price - p.price - parity).abs() < 1e-9);
        assert!((c.iv - 0.627).abs() < 0.01, "{}", c.iv);
        assert!(c.vrp_edge_bp > 0.0 && p.vrp_edge_bp > 0.0, "the 63 % smile is richer than the 50 % forecast");
        // zero realised vol prices the intrinsic value
        let z = options_bs_svi_greeks(&opt(110.0, 100.0, 1.0, 0.0, true, flat(0.04), 0.0)).unwrap();
        assert_eq!(z.rv_price, 10.0);
    }

    #[test]
    fn options_domain_guards_fail_closed() {
        let ok = opt(100.0, 100.0, 1.0, 0.0, true, flat(0.04), 0.2);
        let nf = StageError::NonFinite("every option input must be finite");
        assert_eq!(options_bs_svi_greeks(&OptionInput { spot: f64::NAN, ..ok }), Err(nf));
        assert_eq!(options_bs_svi_greeks(&OptionInput { realized_vol: f64::INFINITY, ..ok }), Err(nf));
        assert!(matches!(options_bs_svi_greeks(&OptionInput { spot: 0.0, ..ok }), Err(StageError::Invalid(_))));
        assert!(matches!(options_bs_svi_greeks(&OptionInput { strike: -1.0, ..ok }), Err(StageError::Invalid(_))));
        assert!(matches!(options_bs_svi_greeks(&OptionInput { t_years: 0.0, ..ok }), Err(StageError::Invalid(_))));
        assert!(matches!(options_bs_svi_greeks(&OptionInput { rate: 1.5, ..ok }), Err(StageError::Invalid(_))));
        let bad = |svi: SviParams| options_bs_svi_greeks(&OptionInput { svi, ..ok });
        assert!(matches!(bad(SviParams { rho: 1.0, ..flat(0.04) }), Err(StageError::Invalid(_))));
        assert!(matches!(bad(SviParams { b: -0.1, ..flat(0.04) }), Err(StageError::Invalid(_))));
        assert!(matches!(bad(SviParams { sigma: 0.0, ..flat(0.04) }), Err(StageError::Invalid(_))));
        assert_eq!(bad(flat(0.0)), Err(StageError::Invalid("SVI total variance must be positive")));
        assert_eq!(bad(flat(-0.01)), Err(StageError::Invalid("SVI total variance must be positive")));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(512))]
        #[test]
        fn options_outputs_finite_and_bounded(
            spot in 0.01f64..1e6, mny in -1.5f64..1.5, t in 0.001f64..5.0, rate in -0.2f64..0.2, is_call in any::<bool>(),
            a in 0.0f64..0.5, b in 0.0f64..2.0, rho in -0.99f64..0.99, m in -0.5f64..0.5, sigma in 0.01f64..1.0, rv in 0.0f64..3.0,
        ) {
            let strike = spot * mny.exp();
            let g = options_bs_svi_greeks(&opt(spot, strike, t, rate, is_call, SviParams { a, b, rho, m, sigma }, rv));
            match g {
                Ok(g) => {
                    prop_assert!(g.price >= 0.0 && g.gamma >= 0.0 && g.vega >= 0.0 && g.iv > 0.0);
                    if is_call { prop_assert!((0.0..=1.0).contains(&g.delta)); } else { prop_assert!((-1.0..=0.0).contains(&g.delta)); }
                    let bound = if is_call { spot } else { strike * (-rate * t).exp() };
                    prop_assert!(g.price <= bound + 1e-9 * spot.max(strike));
                }
                Err(e) => prop_assert_eq!(e, StageError::Invalid("SVI total variance must be positive")),
            }
        }
    }

    // ------------------------------------------------------------------------------------------- 4. CLMM
    fn cl(amount0: u128, amount1: u128, lo: i32, hi: i32, cur: i32, spot: i32) -> ClRangeInput {
        ClRangeInput { amount0, amount1, tick_lower: lo, tick_upper: hi, tick_current: cur, tick_spot: spot, fee_apr_bp: 2_000, gas_cost_token1: 0, horizon_days: 365 }
    }

    #[test]
    fn tick_math_matches_uniswap_golden_values() {
        assert_eq!(cl_sqrt_ratio_at_tick(0), Ok(1u128 << 96));
        assert_eq!(cl_sqrt_ratio_at_tick(1), Ok(79_232_123_823_359_799_118_286_999_568));
        assert_eq!(cl_sqrt_ratio_at_tick(-1), Ok(79_224_201_403_219_477_170_569_942_574));
        assert_eq!(cl_sqrt_ratio_at_tick(SK_CL_MAX_TICK), Ok(340_275_971_719_517_849_884_101_479_065_584_693_834));
        assert_eq!(cl_sqrt_ratio_at_tick(SK_CL_MAX_TICK + 1), Err(StageError::Invalid("tick must be within +-443636")));
        assert_eq!(cl_sqrt_ratio_at_tick(-SK_CL_MAX_TICK - 1), Err(StageError::Invalid("tick must be within +-443636")));
        let mut prev = 0u128;
        for t in (-SK_CL_MAX_TICK..=SK_CL_MAX_TICK).step_by(997) {
            let s = cl_sqrt_ratio_at_tick(t).unwrap();
            assert!(s > prev, "monotone at {t}");
            prev = s;
        }
    }

    #[test]
    fn clmm_in_range_position_composition_il_and_ev() {
        // ETH/USDC-like raw ticks around 0 for clarity: range [-600, 600], entry 0, 1e18 of each.
        let q = clmm_univ3_range_math(&cl(E18, E18, -600, 600, 0, 0)).unwrap();
        assert!(q.liquidity > 0);
        assert!(q.amount0_used <= E18 && q.amount1_used <= E18);
        // mint rounds up and burn rounds down: at the entry tick the round trip costs at most a wei per token
        assert!(q.amount0_used - q.amount0_spot <= 1 && q.amount1_used - q.amount1_spot <= 1);
        assert!((0..=1).contains(&q.il_bp), "{}", q.il_bp);
        assert_eq!((q.il_drag_bp, q.gas_amort_bp, q.net_ev_apr_bp), (q.il_bp, 0, 2_000 - q.il_bp));
        assert!(q.in_range_spot);
        // price up 5 % (tick ~ +488): position sells token0, loses against HODL
        let up = clmm_univ3_range_math(&cl(E18, E18, -600, 600, 0, 488)).unwrap();
        assert!(up.amount0_spot < up.amount0_used && up.amount1_spot > up.amount1_used);
        assert!(up.il_bp > 0 && up.value_pos_spot_token1 < up.value_hodl_spot_token1);
        // out of range above: all token1; below: all token0
        let above = clmm_univ3_range_math(&cl(E18, E18, -600, 600, 0, 700)).unwrap();
        assert_eq!(above.amount0_spot, 0);
        assert!(!above.in_range_spot);
        let below = clmm_univ3_range_math(&cl(E18, E18, -600, 600, 0, -601)).unwrap();
        assert_eq!(below.amount1_spot, 0);
        // gas amortised over 30 days annualises, IL drag scales by 365 / 30
        let mut p = cl(E18, E18, -600, 600, 0, 488);
        p.gas_cost_token1 = E18 / 100;
        p.horizon_days = 30;
        let g = clmm_univ3_range_math(&p).unwrap();
        assert_eq!(g.il_drag_bp, (up.il_bp * 365 + 29) / 30);
        assert!(g.gas_amort_bp > 0);
        assert_eq!(g.net_ev_apr_bp, 2_000 - g.il_drag_bp - g.gas_amort_bp);
    }

    #[test]
    fn clmm_single_sided_and_refusals() {
        // entry below the range: only token0 counts
        let q = clmm_univ3_range_math(&cl(E18, 0, 100, 200, 50, 50)).unwrap();
        assert_eq!(q.amount1_used, 0);
        assert!(q.amount0_used <= E18);
        assert_eq!(clmm_univ3_range_math(&cl(0, E18, 100, 200, 50, 50)), Err(StageError::Invalid("liquidity floors to zero")));
        assert_eq!(clmm_univ3_range_math(&cl(E18, E18, 200, 200, 50, 50)), Err(StageError::Invalid("tick_lower must be below tick_upper")));
        assert_eq!(clmm_univ3_range_math(&cl(0, 0, 100, 200, 150, 150)), Err(StageError::Invalid("amount0 and amount1 are both zero")));
        let mut p = cl(E18, E18, -10, 10, 0, 0);
        p.horizon_days = 0;
        assert_eq!(clmm_univ3_range_math(&p), Err(StageError::Invalid("horizon_days must be in 1..=36500")));
        assert_eq!(clmm_univ3_range_math(&cl(E18, E18, -443_637, 10, 0, 0)), Err(StageError::Invalid("tick must be within +-443636")));
        // a huge position in a one-tick range overflows u128 liquidity: refused, never wrapped
        assert_eq!(clmm_univ3_range_math(&cl(u128::MAX, u128::MAX, 0, 1, 0, 0)), Err(StageError::Overflow));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(256))]
        #[test]
        fn clmm_rounding_never_creates_value(
            a0 in 1u128..(1u128 << 90), a1 in 1u128..(1u128 << 90), lo in -200_000i32..200_000, width in 1i32..50_000,
            cur_off in -60_000i32..60_000, spot_off in -60_000i32..60_000,
        ) {
            let hi = lo + width;
            let cur = lo + cur_off;
            let spot = lo + spot_off;
            if let Ok(q) = clmm_univ3_range_math(&cl(a0, a1, lo, hi, cur, spot)) {
                prop_assert!(q.amount0_used <= a0 && q.amount1_used <= a1);
                if q.value_hodl_spot_token1 >= 10_000 {
                    prop_assert!(q.il_bp >= -1, "a CLMM position never beats HODL beyond rounding: {}", q.il_bp);
                }
                prop_assert_eq!(q.in_range_spot, lo <= spot && spot < hi);
            }
        }
    }

    // ------------------------------------------------------------------------------------------- 5. Dutch book + Kelly
    #[test]
    fn dutch_book_golden_and_kelly_golden() {
        let k = KellyInput { p_model: 600_000, p_mkt: 500_000, fee: 10_000, max_frac: 100_000, kelly_mult: 250_000, bankroll: 1_000_000_000 };
        let d = pred_dutch_book_kelly(&[480_000, 490_000], &[5_000, 5_000], 1_000_000_000, Some(&k)).unwrap();
        assert_eq!((d.sum_all_in, d.is_dutch_book, d.arb_edge_bp), (980_000, true, 204));
        assert_eq!(d.shares, 1_020_408_161);
        assert_eq!(d.leg_costs, vec![494_897_959, 505_102_040]);
        assert_eq!((d.total_cost, d.guaranteed_profit, d.profit_bp), (999_999_999, 20_408_162, 204));
        let ks = d.kelly.unwrap();
        assert_eq!((ks.edge, ks.full_frac, ks.frac, ks.capped), (90_000, 183_673, 45_918, false));
        assert_eq!((ks.stake, ks.shares, ks.expected_profit), (45_918_000, 90_035_294, 8_103_176));
        // the cap binds
        let ks = pred_dutch_book_kelly(&[1, 1], &[0, 0], 0, Some(&KellyInput { max_frac: 10_000, ..k })).unwrap().kelly.unwrap();
        assert_eq!((ks.frac, ks.capped), (10_000, true));
        // no edge: no stake
        let ks = pred_dutch_book_kelly(&[1, 1], &[0, 0], 0, Some(&KellyInput { p_model: 400_000, ..k })).unwrap().kelly.unwrap();
        assert_eq!((ks.edge, ks.full_frac, ks.stake, ks.shares, ks.expected_profit), (-110_000, 0, 0, 0, 0));
    }

    #[test]
    fn dutch_book_no_arb_and_refusals() {
        let d = pred_dutch_book_kelly(&[500_000, 500_000], &[1, 0], 1_000_000_000, None).unwrap();
        assert_eq!((d.is_dutch_book, d.arb_edge_bp, d.shares, d.total_cost, d.profit_bp), (false, 0, 0, 0, 0));
        assert!(d.kelly.is_none());
        let inv = |a: &[u64], f: &[u64]| pred_dutch_book_kelly(a, f, 0, None);
        assert_eq!(inv(&[1], &[0]), Err(StageError::Invalid("a market has 2 to 64 outcomes")));
        assert_eq!(inv(&[1, 1], &[0]), Err(StageError::Invalid("asks and fees must have the same length")));
        assert_eq!(inv(&[0, 1], &[0, 0]), Err(StageError::Invalid("every ask must be in 1..=999999 micro")));
        assert_eq!(inv(&[1_000_000, 1], &[0, 0]), Err(StageError::Invalid("every ask must be in 1..=999999 micro")));
        assert_eq!(inv(&[1, 1], &[1_000_000, 0]), Err(StageError::Invalid("every fee must be below 1000000 micro")));
        let k = KellyInput { p_model: 600_000, p_mkt: 990_000, fee: 10_000, max_frac: 0, kelly_mult: 0, bankroll: 0 };
        assert_eq!(pred_dutch_book_kelly(&[1, 1], &[0, 0], 0, Some(&k)), Err(StageError::Invalid("p_mkt + fee must be below 1000000 micro")));
        // budget too large for u128 shares: refused
        assert_eq!(pred_dutch_book_kelly(&[1, 1], &[0, 0], u128::MAX, None), Err(StageError::Overflow));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(512))]
        #[test]
        fn dutch_book_never_overspends(raw in proptest::collection::vec((1u64..400_000, 0u64..20_000), 2..6), budget in 0u128..(1u128 << 80)) {
            let asks: Vec<u64> = raw.iter().map(|r| r.0).collect();
            let fees: Vec<u64> = raw.iter().map(|r| r.1).collect();
            let d = pred_dutch_book_kelly(&asks, &fees, budget, None).unwrap();
            prop_assert!(d.total_cost <= budget);
            prop_assert_eq!(d.leg_costs.iter().sum::<u128>(), d.total_cost);
            if !d.is_dutch_book { prop_assert_eq!(d.shares, 0); }
        }
    }

    // ------------------------------------------------------------------------------------------- 6. Atom + Felix
    fn atom(gross: u128) -> AtomBidInput {
        AtomBidInput {
            gross_bonus_wei: gross,
            cost_wei: 0,
            spent_today_wei: 0,
            token_raw_per_hype: E18,
            solvers: 6,
            share_floor_bps: 7_800,
            share_ceil_bps: 8_600,
            per_tx_bid_cap_wei: 100 * E18,
            daily_cap_wei: 1_000 * E18,
            min_profit_wei: E18 / 100,
            gas_units: 0,
        }
    }

    #[test]
    fn atom_golden_nash_bid_matches_eval_atom_bid() {
        let b = atom_oev_nash_bid(&AtomBidInput { gas_units: 1_000_000, ..atom(12 * E18) }).unwrap();
        assert!(b.should_bid);
        assert_eq!(b.reason, "OK");
        assert_eq!((b.nash_share_bps, b.bid_wei, b.share_bps), (8_333, 9_999_600_000_000_000_000, 8_333));
        assert_eq!(b.expected_net_profit_wei, 2_000_400_000_000_000_000);
        assert_eq!(b.min_net_profit_token_raw, 10_009_600_000_000_000_000);
        assert_eq!(b.profit_per_gas_wei, 2_000_400_000_000);
        assert_eq!(b.daily_remaining_cap_wei, 1_000 * E18);
        // 20 solvers: the ceiling; 3: the floor
        assert_eq!(atom_oev_nash_bid(&AtomBidInput { solvers: 20, ..atom(12 * E18) }).unwrap().share_bps, 8_600);
        assert_eq!(atom_oev_nash_bid(&AtomBidInput { solvers: 3, ..atom(12 * E18) }).unwrap().share_bps, 7_800);
    }

    #[test]
    fn atom_no_bid_reasons_and_refusals() {
        let r = |a: AtomBidInput| atom_oev_nash_bid(&a).unwrap().reason;
        assert_eq!(r(AtomBidInput { token_raw_per_hype: 0, ..atom(E18) }), "NO_TOKEN_PRICE");
        assert_eq!(r(AtomBidInput { cost_wei: E18, ..atom(E18) }), "NO_VALUE");
        assert_eq!(r(AtomBidInput { per_tx_bid_cap_wei: E18 / 2, ..atom(E18) }), "CAP_BELOW_FLOOR");
        assert_eq!(r(AtomBidInput { spent_today_wei: 1_000 * E18, ..atom(E18) }), "CAP_BELOW_FLOOR");
        assert_eq!(r(atom(2 * E18 / 100)), "NET_BELOW_FLOOR");
        assert_eq!(r(AtomBidInput { min_profit_wei: 1, ..atom(3) }), "BAND_EMPTY");
        let no = atom_oev_nash_bid(&AtomBidInput { token_raw_per_hype: 0, ..atom(E18) }).unwrap();
        assert_eq!((no.bid_wei, no.expected_net_profit_wei, no.share_bps, no.min_net_profit_token_raw), (0, 0, 0, 0));
        assert!(matches!(atom_oev_nash_bid(&AtomBidInput { share_floor_bps: 0, ..atom(E18) }), Err(StageError::Invalid(_))));
        assert!(matches!(atom_oev_nash_bid(&AtomBidInput { share_ceil_bps: 10_000, ..atom(E18) }), Err(StageError::Invalid(_))));
        assert!(matches!(atom_oev_nash_bid(&AtomBidInput { min_profit_wei: 0, ..atom(E18) }), Err(StageError::Invalid(_))));
        assert!(matches!(atom_oev_nash_bid(&AtomBidInput { solvers: 10_001, ..atom(E18) }), Err(StageError::Invalid(_))));
        assert_eq!(atom_oev_nash_bid(&AtomBidInput { token_raw_per_hype: u128::MAX, ..atom(12 * E18) }), Err(StageError::Overflow));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(1024))]
        #[test]
        fn atom_bid_invariants(
            gross in 0u128..(1u128 << 100), cost in 0u128..(1u128 << 100), spent in 0u128..(1u128 << 90), n in 0u32..50,
            fl in 1u32..9_999, width in 0u32..2_000, cap in 0u128..(1u128 << 100), daily in 0u128..(1u128 << 100), min in 1u128..(1u128 << 80),
        ) {
            let ce = (fl + width).min(9_999);
            let a = AtomBidInput { gross_bonus_wei: gross, cost_wei: cost, spent_today_wei: spent, token_raw_per_hype: E18, solvers: n,
                share_floor_bps: fl, share_ceil_bps: ce, per_tx_bid_cap_wei: cap, daily_cap_wei: daily, min_profit_wei: min, gas_units: 0 };
            let b = atom_oev_nash_bid(&a).unwrap();
            if b.should_bid {
                let value = gross - cost;
                prop_assert!(b.bid_wei > 0 && b.bid_wei <= cap && b.bid_wei <= daily.saturating_sub(spent));
                prop_assert!(b.expected_net_profit_wei >= min);
                prop_assert_eq!(b.bid_wei + b.expected_net_profit_wei, value);
                prop_assert!(b.bid_wei * 10_000 >= value * fl as u128 && b.bid_wei * 10_000 <= value * ce as u128);
            } else {
                prop_assert_eq!(b.bid_wei, 0);
            }
        }
    }

    #[test]
    fn felix_batch_golden_sorted_profitable() {
        let t = |debt: u128, coll: u128, bonus: u32| FelixTrove { debt_wei: debt * E18, collateral_value_wei: coll * E18, liq_bonus_bp: bonus, gas_cost_wei: E18 };
        let troves = [t(1_000, 1_050, 500), t(1_000, 1_200, 500), t(1_000, 900, 500), t(100, 104, 500)];
        let b = felix_trove_batch(11_000, 0, &troves).unwrap();
        assert_eq!(b.profitable_indices, vec![0, 3]);
        assert_eq!(b.total_net_profit_wei, 52 * E18 as i128);
        assert_eq!((b.troves[0].seized_wei, b.troves[0].net_profit_wei), (1_050 * E18, 49 * E18 as i128));
        assert!(!b.troves[1].liquidatable);
        assert!(b.troves[2].liquidatable && !b.troves[2].profitable);
        assert_eq!(b.troves[2].net_profit_wei, -101 * E18 as i128);
        // a min profit above trove 3's net drops it
        assert_eq!(felix_trove_batch(11_000, 4 * E18, &troves).unwrap().profitable_indices, vec![0]);
        // ICR == MCR is healthy
        let edge = felix_trove_batch(11_000, 0, &[t(1_000, 1_100, 500)]).unwrap();
        assert!(!edge.troves[0].liquidatable);
        assert!(felix_trove_batch(11_000, 0, &[]).unwrap().profitable_indices.is_empty());
    }

    #[test]
    fn felix_batch_refusals_and_combined_kernel() {
        let ok = FelixTrove { debt_wei: E18, collateral_value_wei: E18, liq_bonus_bp: 500, gas_cost_wei: 0 };
        assert!(matches!(felix_trove_batch(10_000, 0, &[ok]), Err(StageError::Invalid(_))));
        assert!(matches!(felix_trove_batch(11_000, 0, &[FelixTrove { debt_wei: 0, ..ok }]), Err(StageError::Invalid(_))));
        assert!(matches!(felix_trove_batch(11_000, 0, &[FelixTrove { liq_bonus_bp: 10_001, ..ok }]), Err(StageError::Invalid(_))));
        assert!(matches!(felix_trove_batch(11_000, I128_MAX_U + 1, &[ok]), Err(StageError::Invalid(_))));
        assert!(matches!(felix_trove_batch(11_000, 0, &vec![ok; SK_MAX_TROVES + 1]), Err(StageError::Invalid(_))));
        assert_eq!(felix_trove_batch(11_000, 0, &[FelixTrove { gas_cost_wei: u128::MAX, ..ok }]), Err(StageError::Overflow));
        let (a, f) = atom_oev_nash_bid_and_felix_batch(Some(&atom(12 * E18)), Some((11_000, 0, &[ok]))).unwrap();
        assert!(a.unwrap().should_bid && f.unwrap().troves.len() == 1);
        assert_eq!(atom_oev_nash_bid_and_felix_batch(None, None), Ok((None, None)));
        assert!(atom_oev_nash_bid_and_felix_batch(Some(&atom(E18)), Some((1, 0, &[ok]))).is_err());
    }

    // ------------------------------------------------------------------------------------------- contract
    #[test]
    fn contract_text_carries_every_rule() {
        assert_eq!(
            contract(),
            "stage_kernels/2;SK_BPS_DENOM=10000;SK_PX_SCALE=100000000;SK_MICRO=1000000;SK_E18=1000000000000000000;\
             SK_Q96=79228162514264337593543950336;SK_MAX_VENUES=64;SK_MAX_INTENTS=4096;SK_MIN_OUTCOMES=2;SK_MAX_OUTCOMES=64;\
             SK_MAX_TROVES=1024;SK_CL_MAX_TICK=443636;SK_DAYS_PER_YEAR=365;SK_MAX_HORIZON_DAYS=36500;SK_ATOM_MAX_SOLVERS=10000;\
             SK_OPT_MAX_PRICE=1000000000000;SK_OPT_MAX_YEARS=100;SK_OPT_MAX_ABS_RATE=1;SK_OPT_MAX_SVI=100;SK_OPT_NCDF_HART_WEST=1;\
             SK_NET_REDUCTION_FIRST=1;SK_FELIX_MAX_MCR_BP=100000"
        );
    }
}
