//! Speed-stack hot-path kernels (Wave 26-F): the three decisions that sit between a launch or a book update and a signed order.
//!
//!   eval_meme_shield_bitmask   Meme Shield's instant (< 50 ms) hard rejections, as one integer bitmask
//!   eval_jito_ev_lamports      a Jito bundle's net value in lamports, checked i128, against a floor
//!   hl_alo_maker_price_str     the post-only (ALO) price that joins the passive touch and cannot cross
//!
//! Integers only: no f32, no f64, no rounding mode to disagree about. Prices go through the same `Dec`/`Price` fixed point as
//! `hl` (i64 at 10^-8, text with more decimals is an error, never rounded silently). The first two kernels do not allocate; the
//! third allocates only the returned text (`hl_alo_maker_price_units` does not, and settles in at most 19 steps whatever the tick).
//! Every kernel fails closed: a violation, an
//! out-of-range or negative input, an overflow or a book that cannot be quoted is a refusal, never a best guess.
//!
//! apex/core_bridge.py carries a bit-for-bit Python twin of each (plain `int` and `Decimal`-free fixed point) and runs it whenever
//! this module is not built or not registered; tests/test_wave26f_rust_speed_stack_bridge.py holds both to the same vectors, and
//! reads the thresholds below out of this file so the two copies cannot drift apart.
//!
//! Nothing here sends an order, holds a key or opens a connection: it answers yes or no, and the desk acts on it.

use std::fmt;

use crate::fixed::{Dec, FixedError};

/// Bumped whenever any rule below changes. The Python twin carries the same number, and the bridge hands a call to this build only
/// when the whole `contract()` text matches (see apex/core_bridge.py).
pub const CONTRACT_VERSION: u32 = 2;

// ------------------------------------------------------------------------------------------------ Meme Shield
// Defaults for the instant checks. The first three are the "Default fail threshold" column of docs/APEX_MASTER_STRATEGY.md's
// Meme Shield table (concentration > 30 %, deployer self-buy > 20 %, same-block bundle buys > 10 % of supply). The liquidity floor
// and the tax cap are this kernel's own defaults (the table has no number for them): change them here and in
// apex/core_bridge.py together, and the contract check refuses a build whose numbers differ from the Python's.
pub const MAX_TOP10_BPS: u32 = 3_000;
pub const MAX_DEV_HOLD_BPS: u32 = 2_000;
pub const MAX_BUNDLER_BPS: u32 = 1_000;
pub const MIN_LIQUIDITY_USD_CENTS: u64 = 100_000;
pub const MAX_TAX_BPS: u32 = 500;
/// A share of supply or a tax cannot exceed 100 %: more than this is a bad reading, and a bad reading is a refusal.
pub const BPS_DENOM: u32 = 10_000;

pub const FAIL_MINT_AUTHORITY_LIVE: u32 = 1 << 0;
pub const FAIL_FREEZE_AUTHORITY_LIVE: u32 = 1 << 1;
pub const FAIL_LP_UNSECURED: u32 = 1 << 2;
pub const FAIL_TOP10_CONCENTRATION: u32 = 1 << 3;
pub const FAIL_DEV_HOLD: u32 = 1 << 4;
pub const FAIL_BUNDLER_SHARE: u32 = 1 << 5;
pub const FAIL_LIQUIDITY_LOW: u32 = 1 << 6;
pub const FAIL_TAX_HIGH: u32 = 1 << 7;
pub const FAIL_HONEYPOT: u32 = 1 << 8;
pub const FAIL_WASH: u32 = 1 << 9;
/// A basis-point reading above 100 %. (The bridge also reports this bit alone for a value of the wrong type or out of range.)
pub const FAIL_INVALID_INPUT: u32 = 1 << 31;

/// The instant Meme Shield gate. Returns `(passed, fail_bitmask)`; `passed` is exactly `fail_bitmask == 0`, and every check is
/// evaluated, so the mask lists every reason, not the first. A threshold is crossed only by going over it (equal passes), except the
/// liquidity floor, which is met by reaching it.
#[allow(clippy::too_many_arguments)]
#[inline]
pub fn eval_meme_shield_bitmask(
    mint_auth_revoked: bool,
    freeze_auth_revoked: bool,
    lp_burned_or_locked: bool,
    top10_bps: u32,
    dev_hold_bps: u32,
    bundler_bps: u32,
    liquidity_usd_cents: u64,
    tax_bps: u32,
    honeypot_flag: bool,
    wash_flag: bool,
) -> (bool, u32) {
    let bit = |failed: bool, mask: u32| if failed { mask } else { 0 };
    let invalid = top10_bps > BPS_DENOM || dev_hold_bps > BPS_DENOM || bundler_bps > BPS_DENOM || tax_bps > BPS_DENOM;
    let mask = bit(!mint_auth_revoked, FAIL_MINT_AUTHORITY_LIVE)
        | bit(!freeze_auth_revoked, FAIL_FREEZE_AUTHORITY_LIVE)
        | bit(!lp_burned_or_locked, FAIL_LP_UNSECURED)
        | bit(top10_bps > MAX_TOP10_BPS, FAIL_TOP10_CONCENTRATION)
        | bit(dev_hold_bps > MAX_DEV_HOLD_BPS, FAIL_DEV_HOLD)
        | bit(bundler_bps > MAX_BUNDLER_BPS, FAIL_BUNDLER_SHARE)
        | bit(liquidity_usd_cents < MIN_LIQUIDITY_USD_CENTS, FAIL_LIQUIDITY_LOW)
        | bit(tax_bps > MAX_TAX_BPS, FAIL_TAX_HIGH)
        | bit(honeypot_flag, FAIL_HONEYPOT)
        | bit(wash_flag, FAIL_WASH)
        | bit(invalid, FAIL_INVALID_INPUT);
    (mask == 0, mask)
}

// ------------------------------------------------------------------------------------------------ Jito bundle EV
/// What `eval_jito_ev_lamports` reports as the net when it refuses (an input it will not take, or an overflow). It is the one
/// value no real net can take, so a refusal cannot be read as a loss, a zero or a profit.
pub const JITO_EV_INVALID: i128 = i128::MIN;

/// An atomic bundle's net value in lamports: `gross_edge - jito_tip - priority_fee - base_fee`, in checked i128, and whether it is
/// strictly above `min_net_lamports`. A bundle that does not land costs nothing, so the three costs are all paid together or not at
/// all, and the net is the whole story. The gross edge may be negative (a losing bundle simply fails); the three costs and the floor
/// may not, and neither may any step overflow: those return `(false, JITO_EV_INVALID)`.
#[inline]
pub fn eval_jito_ev_lamports(
    gross_edge_lamports: i128,
    jito_tip_lamports: i128,
    priority_fee_lamports: i128,
    base_fee_lamports: i128,
    min_net_lamports: i128,
) -> (bool, i128) {
    if jito_tip_lamports < 0 || priority_fee_lamports < 0 || base_fee_lamports < 0 || min_net_lamports < 0 {
        return (false, JITO_EV_INVALID);
    }
    let net = gross_edge_lamports
        .checked_sub(jito_tip_lamports)
        .and_then(|v| v.checked_sub(priority_fee_lamports))
        .and_then(|v| v.checked_sub(base_fee_lamports));
    match net {
        Some(n) if n != JITO_EV_INVALID => (n > min_net_lamports, n),
        _ => (false, JITO_EV_INVALID),
    }
}

// ------------------------------------------------------------------------------------------------ Hyperliquid ALO maker price
/// Most significant figures a caller may ask for (Dec's own limit; Hyperliquid's is 5).
pub const MAX_SIG_FIGS: u32 = 36;
/// Most decimals a price can carry in the i64-at-10^-8 fixed point.
pub const MAX_PRICE_DECIMALS: u32 = 8;
/// Digits of i64::MAX: a price with more cannot be held.
const MAX_PRICE_DIGITS: u32 = 19;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SpeedStackError {
    /// The text is not a number the fixed point can hold exactly (see `FixedError`).
    Number(FixedError),
    /// A price, tick or price after snapping that is zero or negative.
    NotPositive(&'static str),
    /// Best ask at or below best bid: a locked or crossed book has no passive side to post on.
    BookNotPassive,
    /// `sig_figs` or `max_decimals` outside what the fixed point can express.
    Param(&'static str),
    /// The snapped price does not fit the fixed point.
    OutOfRange,
}

impl fmt::Display for SpeedStackError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SpeedStackError::Number(e) => write!(f, "{e}"),
            SpeedStackError::NotPositive(what) => write!(f, "{what} must be positive"),
            SpeedStackError::BookNotPassive => write!(f, "best ask is not above best bid: no passive side to post on"),
            SpeedStackError::Param(what) => write!(f, "{what}"),
            SpeedStackError::OutOfRange => write!(f, "snapped price is out of range"),
        }
    }
}

impl std::error::Error for SpeedStackError {}

impl From<FixedError> for SpeedStackError {
    fn from(e: FixedError) -> Self {
        SpeedStackError::Number(e)
    }
}

fn pow10(k: u32) -> i128 {
    10i128.pow(k)
}

fn digits(mut v: i128) -> u32 {
    let mut n = 1;
    while v >= 10 {
        v /= 10;
        n += 1;
    }
    n
}

fn gcd(mut a: i128, mut b: i128) -> i128 {
    while b != 0 {
        (a, b) = (b, a % b);
    }
    a
}

/// Every price of exactly `d` digits (in units of 10^-8) that the venue takes is a multiple of this step, and every multiple of it
/// is one: the tick, the decimals cap and the significant-figures rule are each "a multiple of a step". At most `sig_figs` figures,
/// with a whole number always allowed, is a step of 10^clamp(d - sig_figs, 0, 8) (Hyperliquid's rule, hl.rs `is_valid_price`). The
/// decimals step and the figures step are both powers of ten, so the larger is a multiple of the smaller, and the common step is the
/// tick's lcm with the larger: at most i64::MAX * 10^8, which fits an i128.
fn class_step(tick: i128, decimals_step: i128, sig_figs: u32, d: u32) -> i128 {
    let figures_step = pow10((d as i64 - sig_figs as i64).clamp(0, MAX_PRICE_DECIMALS as i64) as u32);
    let finest = decimals_step.max(figures_step);
    tick / gcd(tick, finest) * finest
}

fn price_units(text: &str, what: &'static str) -> Result<i64, SpeedStackError> {
    let u = Dec::parse(text)?.to_units()?;
    if u <= 0 {
        return Err(SpeedStackError::NotPositive(what));
    }
    Ok(u)
}

/// The ALO price, in units of 10^-8. A buy posts at the best bid and a sell at the best ask (the passive touch), moved only as far
/// as needed to be a price the venue takes: a multiple of `tick`, with at most `max_decimals` decimals and `sig_figs` significant
/// figures (a whole number always allowed). A buy is moved down and a sell up, i.e. away from the spread, so a buy never exceeds the
/// best bid and a sell is never below the best ask, and neither can cross. It is the closest such price: the largest valid price at
/// or below the bid, the smallest at or above the ask. Hyperliquid's own BBO is already valid, so in practice the answer is the
/// touch itself. Refuses when no positive valid price is at or below the bid, or none that fits the fixed point at or above the ask.
pub fn hl_alo_maker_price_units(best_bid: i64, best_ask: i64, is_buy: bool, tick: i64, sig_figs: u32, max_decimals: u32) -> Result<i64, SpeedStackError> {
    if best_bid <= 0 {
        return Err(SpeedStackError::NotPositive("best bid"));
    }
    if best_ask <= 0 {
        return Err(SpeedStackError::NotPositive("best ask"));
    }
    if tick <= 0 {
        return Err(SpeedStackError::NotPositive("tick"));
    }
    if best_ask <= best_bid {
        return Err(SpeedStackError::BookNotPassive);
    }
    if !(1..=MAX_SIG_FIGS).contains(&sig_figs) {
        return Err(SpeedStackError::Param("sig_figs must be between 1 and 36"));
    }
    if max_decimals > MAX_PRICE_DECIMALS {
        return Err(SpeedStackError::Param("max_decimals must be between 0 and 8"));
    }
    let (tick, decimals_step, p) = (tick as i128, pow10(MAX_PRICE_DECIMALS - max_decimals), if is_buy { best_bid } else { best_ask } as i128);
    // Prices of d digits are the multiples of class_step(d) from 10^(d-1) to 10^d - 1, so the closest valid price on our side is
    // found digit count by digit count, nearest first: no walking the grid one step at a time.
    let units = if is_buy {
        // the largest valid price at or below the bid: its own digit count first, then fewer
        (1..=digits(p))
            .rev()
            .find_map(|d| {
                let top = p.min(pow10(d) - 1);
                let q = top - top % class_step(tick, decimals_step, sig_figs, d);
                (q >= pow10(d - 1)).then_some(q)
            })
            .ok_or(SpeedStackError::NotPositive("snapped price"))?
    } else {
        // the smallest valid price at or above the ask: its own digit count first, then more, as far as the fixed point goes
        (digits(p)..=MAX_PRICE_DIGITS)
            .find_map(|d| {
                let bottom = p.max(pow10(d - 1));
                let step = class_step(tick, decimals_step, sig_figs, d);
                let q = bottom + (step - bottom % step) % step;
                (q < pow10(d)).then_some(q)
            })
            .ok_or(SpeedStackError::OutOfRange)?
    };
    let units = i64::try_from(units).map_err(|_| SpeedStackError::OutOfRange)?;
    debug_assert!(if is_buy { units <= best_bid } else { units >= best_ask });
    Ok(units)
}

/// `hl_alo_maker_price_units` on decimal text, answering as decimal text (plain notation, no trailing zeros: "97123.5").
pub fn hl_alo_maker_price_str(best_bid_str: &str, best_ask_str: &str, is_buy: bool, tick_str: &str, sig_figs: u32, max_decimals: u32) -> Result<String, SpeedStackError> {
    let bid = price_units(best_bid_str, "best bid")?;
    let ask = price_units(best_ask_str, "best ask")?;
    let tick = price_units(tick_str, "tick")?;
    Ok(Dec::from_units(hl_alo_maker_price_units(bid, ask, is_buy, tick, sig_figs, max_decimals)?).to_string())
}

/// Every rule and number the Python twin must share with this build before it hands a call here, as one line of text: the contract
/// version, the Meme Shield thresholds and bit assignments, the share ceiling, the Jito refusal value and the ALO precision limits.
/// apex/core_bridge.py builds the same text from its own constants, field for field and in this order, and a stale or different
/// build is refused on any difference.
pub fn contract() -> String {
    let fields: [(&str, i128); 20] = [
        ("MAX_TOP10_BPS", MAX_TOP10_BPS as i128),
        ("MAX_DEV_HOLD_BPS", MAX_DEV_HOLD_BPS as i128),
        ("MAX_BUNDLER_BPS", MAX_BUNDLER_BPS as i128),
        ("MIN_LIQUIDITY_USD_CENTS", MIN_LIQUIDITY_USD_CENTS as i128),
        ("MAX_TAX_BPS", MAX_TAX_BPS as i128),
        ("BPS_DENOM", BPS_DENOM as i128),
        ("FAIL_MINT_AUTHORITY_LIVE", FAIL_MINT_AUTHORITY_LIVE as i128),
        ("FAIL_FREEZE_AUTHORITY_LIVE", FAIL_FREEZE_AUTHORITY_LIVE as i128),
        ("FAIL_LP_UNSECURED", FAIL_LP_UNSECURED as i128),
        ("FAIL_TOP10_CONCENTRATION", FAIL_TOP10_CONCENTRATION as i128),
        ("FAIL_DEV_HOLD", FAIL_DEV_HOLD as i128),
        ("FAIL_BUNDLER_SHARE", FAIL_BUNDLER_SHARE as i128),
        ("FAIL_LIQUIDITY_LOW", FAIL_LIQUIDITY_LOW as i128),
        ("FAIL_TAX_HIGH", FAIL_TAX_HIGH as i128),
        ("FAIL_HONEYPOT", FAIL_HONEYPOT as i128),
        ("FAIL_WASH", FAIL_WASH as i128),
        ("FAIL_INVALID_INPUT", FAIL_INVALID_INPUT as i128),
        ("JITO_EV_INVALID", JITO_EV_INVALID),
        ("MAX_SIG_FIGS", MAX_SIG_FIGS as i128),
        ("MAX_PRICE_DECIMALS", MAX_PRICE_DECIMALS as i128),
    ];
    let mut text = format!("speed_stack/{CONTRACT_VERSION}");
    for (name, value) in fields {
        text.push_str(&format!(";{name}={value}"));
    }
    text
}

/// The Python functions, registered into `apex_core` by `register` (feature "python"). Plain wrappers: the kernels above hold all
/// the logic. A refusal that is a value (`eval_*`) is returned as one; one that is an error (`hl_alo_maker_price_str`) is a ValueError.
#[cfg(feature = "python")]
pub mod pybind {
    use pyo3::exceptions::{PyTypeError, PyValueError};
    use pyo3::prelude::*;
    use pyo3::types::PyBool;

    /// To PyO3's extractors a Python bool is an int (True is 1), so `True` would pass as a share, an amount or a precision. It is
    /// refused here, exactly as the bridge refuses it, so a direct caller cannot get a different answer from the bridge's. numpy's
    /// bool (`np.True_`) is not a Python bool but carries an `__index__`, so it would pass as 1 too; PyO3 extracts a `bool` only from
    /// a Python bool or a numpy bool, never from an int, an int subclass or an object that merely has `__bool__` and `__index__`,
    /// so a successful `extract::<bool>()` is exactly the "bool-like" test and leaves every real integer alone.
    fn no_bool(value: &Bound<'_, PyAny>, what: &str) -> PyResult<()> {
        if value.is_instance_of::<PyBool>() || value.extract::<bool>().is_ok() {
            return Err(PyTypeError::new_err(format!("{what} must be an int, not a bool")));
        }
        Ok(())
    }

    fn int_u32(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u32> {
        no_bool(value, what)?;
        value.extract::<u32>()
    }

    fn int_u64(value: &Bound<'_, PyAny>, what: &str) -> PyResult<u64> {
        no_bool(value, what)?;
        value.extract::<u64>()
    }

    fn int_i128(value: &Bound<'_, PyAny>, what: &str) -> PyResult<i128> {
        no_bool(value, what)?;
        value.extract::<i128>()
    }

    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    pub fn eval_meme_shield_bitmask(
        mint_auth_revoked: bool,
        freeze_auth_revoked: bool,
        lp_burned_or_locked: bool,
        top10_bps: &Bound<'_, PyAny>,
        dev_hold_bps: &Bound<'_, PyAny>,
        bundler_bps: &Bound<'_, PyAny>,
        liquidity_usd_cents: &Bound<'_, PyAny>,
        tax_bps: &Bound<'_, PyAny>,
        honeypot_flag: bool,
        wash_flag: bool,
    ) -> PyResult<(bool, u32)> {
        Ok(super::eval_meme_shield_bitmask(
            mint_auth_revoked,
            freeze_auth_revoked,
            lp_burned_or_locked,
            int_u32(top10_bps, "top10_bps")?,
            int_u32(dev_hold_bps, "dev_hold_bps")?,
            int_u32(bundler_bps, "bundler_bps")?,
            int_u64(liquidity_usd_cents, "liquidity_usd_cents")?,
            int_u32(tax_bps, "tax_bps")?,
            honeypot_flag,
            wash_flag,
        ))
    }

    #[pyfunction]
    pub fn eval_jito_ev_lamports(
        gross_edge_lamports: &Bound<'_, PyAny>,
        jito_tip_lamports: &Bound<'_, PyAny>,
        priority_fee_lamports: &Bound<'_, PyAny>,
        base_fee_lamports: &Bound<'_, PyAny>,
        min_net_lamports: &Bound<'_, PyAny>,
    ) -> PyResult<(bool, i128)> {
        Ok(super::eval_jito_ev_lamports(
            int_i128(gross_edge_lamports, "gross_edge_lamports")?,
            int_i128(jito_tip_lamports, "jito_tip_lamports")?,
            int_i128(priority_fee_lamports, "priority_fee_lamports")?,
            int_i128(base_fee_lamports, "base_fee_lamports")?,
            int_i128(min_net_lamports, "min_net_lamports")?,
        ))
    }

    #[pyfunction]
    pub fn hl_alo_maker_price_str(
        best_bid_str: &str,
        best_ask_str: &str,
        is_buy: bool,
        tick_str: &str,
        sig_figs: &Bound<'_, PyAny>,
        max_decimals: &Bound<'_, PyAny>,
    ) -> PyResult<String> {
        let (sig_figs, max_decimals) = (int_u32(sig_figs, "sig_figs")?, int_u32(max_decimals, "max_decimals")?);
        super::hl_alo_maker_price_str(best_bid_str, best_ask_str, is_buy, tick_str, sig_figs, max_decimals)
            .map_err(|e| PyValueError::new_err(e.to_string()))
    }

    #[pyfunction]
    pub fn speed_stack_contract() -> String {
        super::contract()
    }

    /// Called from py.rs's module initialiser.
    pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_function(wrap_pyfunction!(eval_meme_shield_bitmask, m)?)?;
        m.add_function(wrap_pyfunction!(eval_jito_ev_lamports, m)?)?;
        m.add_function(wrap_pyfunction!(hl_alo_maker_price_str, m)?)?;
        m.add_function(wrap_pyfunction!(speed_stack_contract, m)?)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fixed::{Price, SCALE};
    use crate::hl::{is_valid_price, MarketKind};
    use proptest::prelude::*;

    fn meme(m: bool, f: bool, lp: bool, top10: u32, dev: u32, bundler: u32, liq: u64, tax: u32, honey: bool, wash: bool) -> (bool, u32) {
        eval_meme_shield_bitmask(m, f, lp, top10, dev, bundler, liq, tax, honey, wash)
    }

    /// A clean launch, one field at a time made bad.
    fn clean() -> (bool, u32) {
        meme(true, true, true, 1_200, 500, 0, 5_000_000, 0, false, false)
    }

    #[test]
    fn meme_shield_clean_launch_passes() {
        assert_eq!(clean(), (true, 0));
        // every threshold exactly at its limit still passes; the liquidity floor is met by reaching it
        assert_eq!(meme(true, true, true, 3_000, 2_000, 1_000, 100_000, 500, false, false), (true, 0));
    }

    #[test]
    fn meme_shield_one_bit_per_reason() {
        assert_eq!(meme(false, true, true, 0, 0, 0, 1_000_000, 0, false, false), (false, FAIL_MINT_AUTHORITY_LIVE));
        assert_eq!(meme(true, false, true, 0, 0, 0, 1_000_000, 0, false, false), (false, FAIL_FREEZE_AUTHORITY_LIVE));
        assert_eq!(meme(true, true, false, 0, 0, 0, 1_000_000, 0, false, false), (false, FAIL_LP_UNSECURED));
        assert_eq!(meme(true, true, true, 3_001, 0, 0, 1_000_000, 0, false, false), (false, FAIL_TOP10_CONCENTRATION));
        assert_eq!(meme(true, true, true, 0, 2_001, 0, 1_000_000, 0, false, false), (false, FAIL_DEV_HOLD));
        assert_eq!(meme(true, true, true, 0, 0, 1_001, 1_000_000, 0, false, false), (false, FAIL_BUNDLER_SHARE));
        assert_eq!(meme(true, true, true, 0, 0, 0, 99_999, 0, false, false), (false, FAIL_LIQUIDITY_LOW));
        assert_eq!(meme(true, true, true, 0, 0, 0, 1_000_000, 501, false, false), (false, FAIL_TAX_HIGH));
        assert_eq!(meme(true, true, true, 0, 0, 0, 1_000_000, 0, true, false), (false, FAIL_HONEYPOT));
        assert_eq!(meme(true, true, true, 0, 0, 0, 1_000_000, 0, false, true), (false, FAIL_WASH));
    }

    #[test]
    fn meme_shield_lists_every_reason_and_fails_closed_on_bad_readings() {
        // everything wrong at once: the nine ordinary bits, and (tax over 100 %) the invalid bit
        let (ok, mask) = meme(false, false, false, 9_999, 9_999, 9_999, 0, 10_001, true, true);
        assert!(!ok);
        assert_eq!(mask, 0b11_1111_1111 | FAIL_INVALID_INPUT);
        // a share over 100 % is a bad reading, not merely a high one
        for (t, d, b, x) in [(10_001, 0, 0, 0), (0, 10_001, 0, 0), (0, 0, 10_001, 0), (0, 0, 0, 10_001), (u32::MAX, 0, 0, 0)] {
            let (ok, mask) = meme(true, true, true, t, d, b, 1_000_000, x, false, false);
            assert!(!ok && mask & FAIL_INVALID_INPUT != 0, "{t} {d} {b} {x}");
        }
        // exactly 100 % is a reading (and a failure of the threshold, not of the input)
        assert_eq!(meme(true, true, true, 10_000, 0, 0, 1_000_000, 0, false, false), (false, FAIL_TOP10_CONCENTRATION));
        assert_eq!(meme(true, true, true, 0, 0, 0, u64::MAX, 0, false, false), (true, 0));
    }

    #[test]
    fn meme_shield_passed_is_exactly_empty_mask() {
        for bits in 0u32..(1 << 10) {
            let flag = |i: u32| bits >> i & 1 == 1;
            let (ok, mask) = meme(flag(0), flag(1), flag(2), if flag(3) { 3_001 } else { 3_000 }, if flag(4) { 2_001 } else { 2_000 },
                                  if flag(5) { 1_001 } else { 1_000 }, if flag(6) { 99_999 } else { 100_000 }, if flag(7) { 501 } else { 500 }, flag(8), flag(9));
            assert_eq!(ok, mask == 0);
            // authorities and the lp are *good* when set; the flags and the threshold overshoots are *bad* when set
            let want = (!flag(0) as u32) | (!flag(1) as u32) << 1 | (!flag(2) as u32) << 2 | (flag(3) as u32) << 3 | (flag(4) as u32) << 4
                | (flag(5) as u32) << 5 | (flag(6) as u32) << 6 | (flag(7) as u32) << 7 | (flag(8) as u32) << 8 | (flag(9) as u32) << 9;
            assert_eq!(mask, want, "bits {bits:#b}");
        }
    }

    #[test]
    fn jito_ev_golden_vectors() {
        // 10_000_000 - 1_000_000 - 200_000 - 5_000 = 8_795_000
        assert_eq!(eval_jito_ev_lamports(10_000_000, 1_000_000, 200_000, 5_000, 8_794_999), (true, 8_795_000));
        // strictly above the floor: equal does not pass
        assert_eq!(eval_jito_ev_lamports(10_000_000, 1_000_000, 200_000, 5_000, 8_795_000), (false, 8_795_000));
        assert_eq!(eval_jito_ev_lamports(10_000_000, 1_000_000, 200_000, 5_000, 8_795_001), (false, 8_795_000));
        // a floor of zero still wants a profit
        assert_eq!(eval_jito_ev_lamports(1_000, 500, 400, 100, 0), (false, 0));
        assert_eq!(eval_jito_ev_lamports(1_001, 500, 400, 100, 0), (true, 1));
        // a losing bundle reports its loss and fails
        assert_eq!(eval_jito_ev_lamports(-5, 0, 0, 0, 0), (false, -5));
        assert_eq!(eval_jito_ev_lamports(100, 300, 0, 0, 0), (false, -200));
    }

    #[test]
    fn jito_ev_refuses_negative_costs_and_overflow() {
        for args in [(1_000, -1, 0, 0, 0), (1_000, 0, -1, 0, 0), (1_000, 0, 0, -1, 0), (1_000, 0, 0, 0, -1), (1_000, i128::MIN, 0, 0, 0)] {
            assert_eq!(eval_jito_ev_lamports(args.0, args.1, args.2, args.3, args.4), (false, JITO_EV_INVALID), "{args:?}");
        }
        // gross at the bottom of the range: any cost underflows i128, and a net of exactly i128::MIN is not reportable either
        assert_eq!(eval_jito_ev_lamports(i128::MIN, 1, 0, 0, 0), (false, JITO_EV_INVALID));
        assert_eq!(eval_jito_ev_lamports(i128::MIN, 0, 0, 0, 0), (false, JITO_EV_INVALID));
        assert_eq!(eval_jito_ev_lamports(i128::MIN + 1, 1, 0, 0, 0), (false, JITO_EV_INVALID));
        assert_eq!(eval_jito_ev_lamports(i128::MIN + 2, 1, 0, 0, 0), (false, i128::MIN + 1));
        // the largest edge nets exactly
        assert_eq!(eval_jito_ev_lamports(i128::MAX, 1, 1, 1, 0), (true, i128::MAX - 3));
        assert_eq!(eval_jito_ev_lamports(i128::MAX, 0, 0, 0, i128::MAX), (false, i128::MAX));
    }

    fn alo(bid: &str, ask: &str, buy: bool, tick: &str, sig: u32, dec: u32) -> Result<String, SpeedStackError> {
        hl_alo_maker_price_str(bid, ask, buy, tick, sig, dec)
    }

    #[test]
    fn alo_joins_the_passive_touch() {
        // BTC-like: szDecimals 5 -> one decimal, five figures
        assert_eq!(alo("97123.5", "97124", true, "0.1", 5, 1).unwrap(), "97123");
        assert_eq!(alo("97123", "97124", true, "1", 5, 1).unwrap(), "97123");
        assert_eq!(alo("97123", "97124", false, "1", 5, 1).unwrap(), "97124");
        // a perp with six decimals and a tick of one unit
        assert_eq!(alo("0.123456", "0.123457", true, "0.000001", 5, 6).unwrap(), "0.12345");
        assert_eq!(alo("0.12345", "0.12346", true, "0.00001", 5, 6).unwrap(), "0.12345");
        assert_eq!(alo("0.12345", "0.12346", false, "0.00001", 5, 6).unwrap(), "0.12346");
        // a sell is moved up, a buy down: the same book, an off-grid touch
        assert_eq!(alo("100.123", "100.126", true, "0.01", 5, 6).unwrap(), "100.12");
        assert_eq!(alo("100.123", "100.126", false, "0.01", 5, 6).unwrap(), "100.13");
        // more figures than allowed: 1.23456 -> five figures, toward the side we are on
        assert_eq!(alo("1.23456", "1.23466", true, "0.00001", 5, 6).unwrap(), "1.2345");
        assert_eq!(alo("1.23451", "1.23456", false, "0.00001", 5, 6).unwrap(), "1.2346");
        // whole numbers are always allowed, whatever their figures
        assert_eq!(alo("123456.7", "123458.2", true, "0.1", 5, 1).unwrap(), "123456");
        assert_eq!(alo("123456.7", "123458.2", false, "0.1", 5, 1).unwrap(), "123459");
        // a sell that rounds up into the next digit
        assert_eq!(alo("9.99991", "9.99996", false, "0.00001", 5, 6).unwrap(), "10");
        // scientific text and padding are read as numbers
        assert_eq!(alo("1e-5", "2e-5", true, "1e-5", 5, 8).unwrap(), "0.00001");
        assert_eq!(alo(" 5.0 ", "5.50", false, "0.5", 5, 1).unwrap(), "5.5");
    }

    #[test]
    fn alo_tick_grid_coarser_than_the_book() {
        assert_eq!(alo("100.3", "100.9", true, "0.5", 5, 6).unwrap(), "100");
        assert_eq!(alo("100.3", "100.9", false, "0.5", 5, 6).unwrap(), "101");
        // tick and decimals disagree (0.25 against one decimal): settles on a price both accept
        assert_eq!(alo("10.3", "10.9", true, "0.25", 5, 1).unwrap(), "10");
        assert_eq!(alo("10.3", "10.9", false, "0.25", 5, 1).unwrap(), "11");
    }

    #[test]
    fn alo_refuses_what_it_cannot_quote() {
        // locked, crossed
        assert_eq!(alo("100", "100", true, "1", 5, 6), Err(SpeedStackError::BookNotPassive));
        assert_eq!(alo("101", "100", false, "1", 5, 6), Err(SpeedStackError::BookNotPassive));
        // not numbers, not finite, not positive, too precise, out of range
        for bad in ["", " ", "abc", "NaN", "nan", "Inf", "-Infinity", "1_0", "1.2.3", "0", "-1", "0.000000001", "1e400", "9999999999999"] {
            assert!(alo(bad, "100", true, "1", 5, 6).is_err(), "bid {bad:?}");
            assert!(alo("1", bad, false, "1", 5, 6).is_err(), "ask {bad:?}");
            assert!(alo("1", "100", true, bad, 5, 6).is_err(), "tick {bad:?}");
        }
        // sig_figs and max_decimals out of range
        assert!(alo("1", "2", true, "1", 0, 6).is_err());
        assert!(alo("1", "2", true, "1", 37, 6).is_err());
        assert!(alo("1", "2", true, "1", 5, 9).is_err());
        // the touch is below the tick: nothing positive to post
        assert_eq!(alo("0.5", "0.9", true, "1", 5, 6), Err(SpeedStackError::NotPositive("snapped price")));
        // a sell that would leave the fixed point
        assert_eq!(hl_alo_maker_price_units(1, i64::MAX, false, i64::MAX - 1, 36, 8), Err(SpeedStackError::OutOfRange));
    }

    #[test]
    fn alo_units_agree_with_text() {
        assert_eq!(hl_alo_maker_price_units(9_712_300_000_000, 9_712_400_000_000, true, 100_000_000, 5, 1).unwrap(), 9_712_300_000_000);
    }

    #[test]
    fn alo_finds_a_valid_price_however_far_the_grids_disagree() {
        // Review finding: a tick of 0.99 with whole-number prices means multiples of 99, a hundred ticks below 197.5. Walking the
        // grid one step at a time ran out of passes there; the answer is found directly.
        assert_eq!(alo("197.5", "198", true, "0.99", 5, 0).unwrap(), "99");
        assert_eq!(alo("197.5", "198", false, "0.99", 5, 0).unwrap(), "198");
        assert_eq!(alo("500.2", "500.5", true, "0.97", 5, 0).unwrap(), "485");
        assert_eq!(alo("500.2", "500.5", false, "0.97", 5, 0).unwrap(), "582");
        // below the first multiple of 99 there is nothing positive to post on; above the last a sell has no room left
        assert_eq!(alo("1.5", "2", true, "0.99", 5, 0), Err(SpeedStackError::NotPositive("snapped price")));
        assert_eq!(alo("1.5", "2", false, "0.99", 5, 0).unwrap(), "99");
        // a coarse tick that crosses a digit boundary: the next valid price above 99.5 is a multiple of 7 with three figures
        assert_eq!(alo("99", "99.5", false, "7", 5, 6).unwrap(), "105");
        assert_eq!(alo("99", "99.5", true, "7", 5, 6).unwrap(), "98");
        // the worst case of every rule at once still answers (or refuses) at once
        for buy in [true, false] {
            for tick in [1, 3, 97, 99_000_000, 123_456_789, i64::MAX / 3] {
                let _ = hl_alo_maker_price_units(1_234_567_890, 1_234_567_891, buy, tick, 1, 0);
                let _ = hl_alo_maker_price_units(i64::MAX - 1, i64::MAX, buy, tick, 36, 8);
            }
        }
    }

    #[test]
    fn contract_text_carries_every_rule() {
        let text = contract();
        assert!(text.starts_with(&format!("speed_stack/{CONTRACT_VERSION};MAX_TOP10_BPS=3000;")), "{text}");
        for part in ["MIN_LIQUIDITY_USD_CENTS=100000", "MAX_TAX_BPS=500", "BPS_DENOM=10000", "FAIL_WASH=512", "FAIL_INVALID_INPUT=2147483648",
                     "JITO_EV_INVALID=-170141183460469231731687303715884105728", "MAX_SIG_FIGS=36", "MAX_PRICE_DECIMALS=8"] {
            assert!(text.contains(&format!(";{part}")), "{part} in {text}");
        }
        assert_eq!(text.matches(';').count(), 20);
    }

    /// The venue's price rule, written out independently of the kernel: positive, a multiple of the tick and of the decimals step,
    /// and a whole number or at most `sig` significant figures (hl.rs `is_valid_price`).
    fn valid(v: i64, tick: i64, sig: u32, dec: u32) -> bool {
        v > 0 && v % tick == 0 && v % 10i64.pow(8 - dec) == 0 && (v % SCALE == 0 || Dec::from_units(v).sig_figs() <= sig)
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(400))]

        // The answer is the closest valid price on our side of the book: nothing valid lies between it and the touch, and it
        // refuses only when no valid price exists on that side.
        #[test]
        fn alo_is_the_closest_valid_price(
            bid in 1i64..50_000, gap in 1i64..500, tick in 1i64..20, sig in 2u32..7, dec in 6u32..9, buy in any::<bool>(),
        ) {
            let ask = bid + gap;
            match hl_alo_maker_price_units(bid, ask, buy, tick, sig, dec) {
                Ok(p) => {
                    prop_assert!(valid(p, tick, sig, dec), "{p} is not a valid price");
                    if buy { prop_assert!(p <= bid && !(p + 1..=bid).any(|v| valid(v, tick, sig, dec))) }
                    else { prop_assert!(p >= ask && !(ask..p).any(|v| valid(v, tick, sig, dec))) }
                }
                Err(_) => prop_assert!(buy && !(1..=bid).any(|v| valid(v, tick, sig, dec))),
            }
        }
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(2000))]

        // Any book, any tick, any rule set: the answer never crosses, is positive, sits on every grid, and is a fixed point.
        #[test]
        fn alo_never_crosses_and_sits_on_the_grid(
            bid in 1i64..2_000_000_000_000, gap in 1i64..1_000_000_000, tick_exp in 0u32..8, tick_mul in 1i64..10,
            sig in 1u32..8, dec in 0u32..9, buy in any::<bool>(),
        ) {
            let ask = bid + gap;
            let tick = tick_mul * 10i64.pow(tick_exp);
            if let Ok(p) = hl_alo_maker_price_units(bid, ask, buy, tick, sig, dec) {
                prop_assert!(p > 0);
                if buy { prop_assert!(p <= bid && p < ask) } else { prop_assert!(p >= ask && p > bid) }
                prop_assert_eq!(p % tick, 0);
                prop_assert_eq!(p % 10i64.pow(8 - dec), 0);
                // at most `sig` significant figures, unless a whole number
                if p % SCALE != 0 {
                    prop_assert!(Dec::from_units(p).sig_figs() <= sig, "{} figures in {}", Dec::from_units(p).sig_figs(), p);
                }
                // a price it returns is a price it keeps: asked again about a book whose touch is that price, it does not move
                if buy { prop_assert_eq!(hl_alo_maker_price_units(p, p + gap, true, tick, sig, dec), Ok(p)) }
                else { prop_assert_eq!(hl_alo_maker_price_units(p - gap.min(p - 1), p, false, tick, sig, dec), Ok(p)) }
            }
        }

        // With Hyperliquid's own rule (5 figures, MAX_DECIMALS - szDecimals decimals, tick one decimal step), the answer is a valid price.
        #[test]
        fn alo_answers_are_prices_the_venue_takes(
            bid_units in 1_000i64..9_999_999_999, gap in 1i64..1_000, sz_dec in 0u32..6, buy in any::<bool>(),
        ) {
            let decimals = 6 - sz_dec;
            let tick = 10i64.pow(8 - decimals);
            let (bid, ask) = (bid_units * 100, bid_units * 100 + gap * 100);
            if let Ok(p) = hl_alo_maker_price_units(bid, ask, buy, tick, 5, decimals) {
                prop_assert!(is_valid_price(Price(p), sz_dec, MarketKind::Perp), "{p} szDecimals {sz_dec}");
            }
        }
    }
}
