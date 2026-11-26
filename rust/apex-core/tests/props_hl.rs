//! Property tests for the Hyperliquid rounding: idempotent, valid by the venue's own rule, and a reduce-only size never grows.
use apex_core::fixed::{Dec, Qty};
use apex_core::hl::{is_valid_price, is_valid_size, reduce_only_size, round_price, round_price_dec, round_size, round_size_dec, MarketKind};
use apex_core::hl::{amount_to_precision_str, margin_distance_sigma, price_to_precision_str};
use proptest::prelude::*;

#[test]
fn decimal_text_keeps_digits_on_both_sides_of_rounding_boundaries() {
    assert_eq!(price_to_precision_str("99999.499999999999999999", 0, MarketKind::Perp).unwrap(), "99999");
    assert_eq!(price_to_precision_str("99999.5", 0, MarketKind::Perp).unwrap(), "100000");
    assert_eq!(amount_to_precision_str("0.124999999999999999", 2, false).unwrap(), "0.12");
    assert_eq!(amount_to_precision_str("-0.129", 2, true).unwrap(), "-0.12");
    assert_eq!(margin_distance_sigma("3", "4", "1", true).unwrap(), "0.3333333333333333333333333333");
    for bad in ["", "NaN", "Inf", "0", "-1"] {
        assert!(price_to_precision_str(bad, 0, MarketKind::Perp).is_err());
        assert!(margin_distance_sigma("1", bad, "1", true).is_err());
    }
}

fn kind() -> impl Strategy<Value = MarketKind> {
    prop_oneof![Just(MarketKind::Perp), Just(MarketKind::Spot)]
}

/// Prices from 1e-6 to 1e9, spread over magnitudes.
fn price() -> impl Strategy<Value = f64> {
    (1.0f64..10.0, -6i32..9).prop_map(|(m, e)| m * 10f64.powi(e))
}

proptest! {
    #![proptest_config(ProptestConfig::with_cases(4000))]

    #[test]
    fn margin_distance_preserves_sign_and_exact_cancellation(mark in 1u32..1_000_000, delta in 0u32..1_000_000) {
        let liq = (mark + delta).to_string();
        let unit_liq = (mark + 1).to_string();
        let sigma = delta.max(1).to_string();
        let mark = mark.to_string();
        let short = margin_distance_sigma(&mark, &liq, &sigma, true).unwrap();
        let long = margin_distance_sigma(&mark, &liq, &sigma, false).unwrap();
        let unit_delta = margin_distance_sigma(&mark, &unit_liq, "1", true).unwrap();
        prop_assert_eq!(&short, if delta == 0 { "0" } else { unit_delta.as_str() });
        prop_assert_eq!(long, if delta == 0 { "0".to_string() } else { format!("-{short}") });
    }

    #[test]
    fn price_rounding_is_idempotent_and_valid(px in price(), szd in 0u32..=6, k in kind()) {
        let once = round_price(px, szd, k).unwrap();
        prop_assume!(once.0 > 0); // a price below the smallest step rounds to zero, which the venue refuses
        let twice = round_price_dec(once.dec(), szd, k).unwrap();
        prop_assert_eq!(twice.cmp_value(once.dec()), std::cmp::Ordering::Equal);
        prop_assert!(is_valid_price(once, szd, k), "{} szd {} {:?} -> {}", px, szd, k, once);
    }

    #[test]
    fn rounding_moves_at_most_half_a_step(px in price(), szd in 0u32..=6) {
        let once = round_price(px, szd, MarketKind::Perp).unwrap().to_f64();
        prop_assume!(once > 0.0);
        // five figures: off by at most half a unit in the fifth figure (two roundings: one unit), or the decimals cap
        let fig = 10f64.powi(px.log10().floor() as i32 - 4);
        let cap = 10f64.powi(-(6 - szd as i32));
        prop_assert!((once - px).abs() <= fig.max(cap) * 1.0000001, "{} -> {}", px, once);
    }

    #[test]
    fn size_rounding_is_idempotent(sz in 0.0f64..1e7, szd in 0u32..=8, ro in any::<bool>()) {
        let once = round_size(sz, szd, ro).unwrap();
        let twice = round_size_dec(once.dec(), szd, ro).unwrap();
        prop_assert_eq!(twice.cmp_value(once.dec()), std::cmp::Ordering::Equal);
        prop_assert!(once.0 == 0 || is_valid_size(once, szd));
    }

    #[test]
    fn reduce_only_never_increases(sz in 0.0f64..1e7, szd in 0u32..=8) {
        let d = Dec::from_f64(sz).unwrap();
        let cut = round_size_dec(d, szd, true).unwrap();
        prop_assert!(cut.cmp_value(d) != std::cmp::Ordering::Greater);
    }

    #[test]
    fn reduce_only_size_stays_inside_want_and_position(want in -10i64.pow(12)..10i64.pow(12), pos in -10i64.pow(12)..10i64.pow(12), szd in 0u32..=8) {
        let r = reduce_only_size(Qty(want), Qty(pos), szd);
        prop_assert!(r.0.abs() <= want.abs() && r.0.abs() <= pos.abs());
        prop_assert!(r.0 == 0 || is_valid_size(Qty(r.0.abs()), szd));
        prop_assert_eq!(reduce_only_size(r, Qty(pos), szd), r);
    }
}
