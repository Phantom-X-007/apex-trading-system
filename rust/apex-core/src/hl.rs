//! Hyperliquid's tick and lot rules, on the fixed-point types.
//!
//! APEX never wrote these rules itself: every order path calls ccxt's `price_to_precision` and `amount_to_precision`
//! (apex/live/stack_testnet.py, apex/desk/execution.py, apex/live/hl_core_exec.py), and `szDecimals` and `MAX_DECIMALS` appear only
//! inside ccxt 4.5 (`ccxt/hyperliquid.py`). So this module copies ccxt's arithmetic exactly, and tests/test_core_bridge.py checks it
//! against ccxt itself. The venue's rules (Hyperliquid docs, "Tick and lot size"):
//!   - a size is a whole number of 10^-szDecimals;
//!   - a price has at most 5 significant figures and at most MAX_DECIMALS - szDecimals decimals, MAX_DECIMALS 6 for perps and 8 for
//!     spot; an integer price is always allowed, whatever its figures;
//!   - an order is worth at least $10 (hl_core_exec.MIN_NOTIONAL).
//! ccxt's rounding: the price to max(5, integer digits) significant figures, halves away from zero, then that to the decimals cap,
//! halves away from zero again (two steps, so 0.0123449 can differ from rounding once); the size to szDecimals, halves away from
//! zero, which can round a size up. A reduce-only size must never grow past what is held, so it is cut toward zero instead.

use crate::fixed::{Dec, FixedError, Price, Qty, SCALE};

pub const SIG_FIGS: u32 = 5;
pub const PERP_MAX_DECIMALS: i32 = 6;
pub const SPOT_MAX_DECIMALS: i32 = 8;
/// The venue's minimum order value in USD (hl_core_exec.MIN_NOTIONAL).
pub const MIN_NOTIONAL_USD: i64 = 10;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MarketKind {
    Perp,
    Spot,
}

impl MarketKind {
    pub fn max_decimals(self) -> i32 {
        match self {
            MarketKind::Perp => PERP_MAX_DECIMALS,
            MarketKind::Spot => SPOT_MAX_DECIMALS,
        }
    }
}

/// Price decimals allowed: MAX_DECIMALS - szDecimals (negative means tens, as ccxt treats it).
pub fn price_decimals(sz_decimals: u32, kind: MarketKind) -> i32 {
    kind.max_decimals() - sz_decimals as i32
}

/// Digits before the point as Python's `str(price)` prints them ("0" for prices under 1). ccxt counts these to allow integer
/// prices of more than five figures. Prices from 1e15 up print in exponent form in Python and are refused here.
fn integer_digits(px: Dec) -> Result<u32, FixedError> {
    let adj = px.adjusted();
    if adj >= 15 {
        return Err(FixedError::OutOfRange(px.to_string()));
    }
    Ok(if adj < 0 { 1 } else { adj as u32 + 1 })
}

/// ccxt hyperliquid `price_to_precision` on an exact decimal.
pub fn round_price_dec(px: Dec, sz_decimals: u32, kind: MarketKind) -> Result<Dec, FixedError> {
    if px.mant <= 0 {
        return Err(FixedError::NotPositive);
    }
    if sz_decimals > 8 {
        return Err(FixedError::OutOfRange(format!("szDecimals {sz_decimals}")));
    }
    let sig = SIG_FIGS.max(integer_digits(px)?) as i32;
    let q = sig - px.adjusted() - 1; // decimal places that keep `sig` figures; never negative, as sig >= integer digits
    let first = px.round_places(q);
    Ok(first.round_places(price_decimals(sz_decimals, kind)).normalized())
}

/// The price as the venue will take it, from a float (its shortest digits, as ccxt reads `str(price)`).
pub fn round_price(px: f64, sz_decimals: u32, kind: MarketKind) -> Result<Price, FixedError> {
    Price::from_dec(round_price_dec(Dec::from_f64(px)?, sz_decimals, kind)?)
}

/// ccxt hyperliquid `amount_to_precision` (reduce_only false): szDecimals places, halves away from zero.
/// reduce_only true cuts toward zero, so the size never grows.
pub fn round_size_dec(sz: Dec, sz_decimals: u32, reduce_only: bool) -> Result<Dec, FixedError> {
    if sz_decimals > 8 {
        return Err(FixedError::OutOfRange(format!("szDecimals {sz_decimals}")));
    }
    let d = sz_decimals as i32;
    Ok(if reduce_only { sz.trunc_places(d) } else { sz.round_places(d) }.normalized())
}

pub fn round_size(sz: f64, sz_decimals: u32, reduce_only: bool) -> Result<Qty, FixedError> {
    Qty::from_dec(round_size_dec(Dec::from_f64(sz)?, sz_decimals, reduce_only)?)
}

fn lot_units(sz_decimals: u32) -> i64 {
    10i64.pow(8 - sz_decimals.min(8))
}

/// A reduce-only order's size: what was asked, never more than the position, cut to the lot. Signs follow `want`.
pub fn reduce_only_size(want: Qty, position: Qty, sz_decimals: u32) -> Qty {
    let lot = lot_units(sz_decimals);
    let m = want.0.unsigned_abs().min(position.0.unsigned_abs()) as i64;
    let cut = m - m % lot;
    Qty(if want.0 < 0 { -cut } else { cut })
}

/// The venue's price rule: positive; an integer, or at most 5 figures and at most MAX_DECIMALS - szDecimals decimals.
pub fn is_valid_price(px: Price, sz_decimals: u32, kind: MarketKind) -> bool {
    if px.0 <= 0 {
        return false;
    }
    if px.0 % SCALE == 0 {
        return true;
    }
    let d = px.dec();
    d.sig_figs() <= SIG_FIGS && d.decimals() <= price_decimals(sz_decimals, kind).max(0)
}

/// The venue's lot rule: a whole, positive number of 10^-szDecimals.
pub fn is_valid_size(sz: Qty, sz_decimals: u32) -> bool {
    sz_decimals <= 8 && sz.0 > 0 && sz.0 % lot_units(sz_decimals) == 0
}

/// price * size >= min_usd, exactly (no float: 0.1 * 100 must not read as 10.000000000000002 or 9.999999999999998).
pub fn notional_ok(px: Price, sz: Qty, min_usd: i64) -> bool {
    (px.0 as i128) * (sz.0.unsigned_abs() as i128) >= (min_usd as i128) * (SCALE as i128) * (SCALE as i128)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(x: f64, szd: u32, kind: MarketKind) -> String {
        round_price(x, szd, kind).unwrap().to_string()
    }

    #[test]
    fn known_prices() {
        // five figures, and the decimals cap (BTC szDecimals 5: one decimal; integers of more than five figures stand)
        assert_eq!(p(97123.47, 5, MarketKind::Perp), "97123");
        assert_eq!(p(123456.7, 5, MarketKind::Perp), "123457");
        assert_eq!(p(1.234567, 0, MarketKind::Perp), "1.2346");
        assert_eq!(p(0.000123456, 0, MarketKind::Perp), "0.000123");
        assert_eq!(p(0.000123456, 0, MarketKind::Spot), "0.00012346");
        assert_eq!(p(3.45675, 2, MarketKind::Perp), "3.4568");
        assert_eq!(p(3.45675, 4, MarketKind::Perp), "3.46");
        assert_eq!(p(99999.5, 0, MarketKind::Perp), "100000");
    }

    #[test]
    fn two_step_rounding_is_ccxt_s() {
        // 0.0123449 -> 0.012345 (five figures) -> 0.01235 at five decimals, where one rounding would give 0.01234
        assert_eq!(p(0.0123449, 1, MarketKind::Perp), "0.01235");
    }

    #[test]
    fn sizes() {
        assert_eq!(round_size(0.125, 2, false).unwrap().to_string(), "0.13");
        assert_eq!(round_size(0.125, 2, true).unwrap().to_string(), "0.12");
        assert_eq!(round_size(-0.125, 2, false).unwrap().to_string(), "-0.13");
        assert_eq!(round_size(7.0, 0, false).unwrap().to_string(), "7");
        let held = Qty::parse("0.0105").unwrap();
        assert_eq!(reduce_only_size(Qty::parse("0.02").unwrap(), held, 3).to_string(), "0.01");
    }

    #[test]
    fn validity_and_notional() {
        assert!(is_valid_price(Price::parse("123456").unwrap(), 5, MarketKind::Perp));
        assert!(!is_valid_price(Price::parse("12345.6").unwrap(), 0, MarketKind::Perp));
        assert!(is_valid_price(Price::parse("1.2345").unwrap(), 2, MarketKind::Perp));
        assert!(!is_valid_price(Price::parse("1.2345").unwrap(), 3, MarketKind::Perp));
        assert!(is_valid_size(Qty::parse("0.01").unwrap(), 2));
        assert!(!is_valid_size(Qty::parse("0.001").unwrap(), 2));
        assert!(notional_ok(Price::parse("0.1").unwrap(), Qty::parse("100").unwrap(), 10));
        assert!(!notional_ok(Price::parse("0.1").unwrap(), Qty::parse("99.99").unwrap(), 10));
    }

    #[test]
    fn refusals() {
        assert!(round_price(0.0, 0, MarketKind::Perp).is_err());
        assert!(round_price(-1.0, 0, MarketKind::Perp).is_err());
        assert!(round_price(f64::INFINITY, 0, MarketKind::Perp).is_err());
        assert!(round_price(1e16, 0, MarketKind::Perp).is_err());
    }
}
