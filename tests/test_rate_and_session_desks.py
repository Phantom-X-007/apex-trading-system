"""Comprehensive verification suite for Wave 21-C: Rate Desk (R1–R3) & Session Desk (S1–S3).

Covers:
  - Module safety invariants (`PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE`, `REGISTRY_TRIALS`).
  - R1 European box-spread exact `Decimal` implied-rate math (SPX & Deribit linear USDC),
    4-leg bid/ask + fee deduction, and strict American-option / inverse-option fail-closed rejection.
  - R1 Unified USD Rate Map (cheapest borrow vs highest carry/lend), funding clock normalization,
    tamper-evident `snapshot_sha256` verification, and rejection reporting.
  - R2 Rate Arbitrage (`> 4%/yr` net of 4-leg cost), Deribit box vs HL funding 3-leg arb
    with auto-flip to lending via box, and Box-Spread Stress Regime Gate (`>= 100 bp` cut).
  - R3 Proven-Sleeve Financing Allocator (`<= 50%` borrow/equity cap, offshore Deribit cap,
    `< 2%/yr` automatic leverage cut, margin-call buffer, and unproven-sleeve refusal).
  - S1 HL `xyz:` 24/7 Stock Perps Overnight vs Intraday (DST-aware NYSE calendar, funding drag,
    US-stock filtering, `prefix_sha256` invariance).
  - S2 Cross-Sectional Tug-of-War (12m overnight rank, long overnight / short intraday reversal,
    strict `prefix_sha256` causality proof, shuffled-label control).
  - S3 Crypto Session Decomposition & Track F #7 `hour_season` Maker-Only re-run
    (gross vs 4.5 bp taker vs 1.5 bp maker vs 0 bp VIP, 1-bar late, 2x cost, random-session control).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import numpy as np
import pandas as pd
import pytest

import apex.rates as rates_pkg
import apex.sessions as sessions_pkg
from apex.rates import usd_rate_map as rm
from apex.sessions import session_desk as sd
from apex.trials import REGISTRY_TRIALS

NOW_MS = 1_764_412_800_000


# --------------------------------------------------------------------------- helpers
def _make_box(
    *,
    quote_id: str = "spx_3m",
    venue: str = "cboe_spx",
    underlying: str = "SPX",
    tenor_label: str = "3m",
    dte_days: Decimal = Decimal("90"),
    k1: Decimal = Decimal("5000"),
    k2: Decimal = Decimal("5500"),
    mid_box: Decimal = Decimal("494.00"),
    half_spread_per_leg: Decimal = Decimal("0.10"),
    fee_per_unit: Decimal | None = Decimal("0.02"),
    exercise_style: str = "EUROPEAN",
    leg_styles: tuple[str, str, str, str] = ("EUROPEAN", "EUROPEAN", "EUROPEAN", "EUROPEAN"),
    settlement_type: str = "CASH",
    settlement_currency: str = "USD",
    is_linear: bool = True,
    is_offshore: bool = False,
    contract_multiplier: Decimal = Decimal("100"),
    underlying_index_price: Decimal | None = None,
    ts_ms: int = NOW_MS - 1_000,
) -> rm.BoxSpreadQuote:
    """Build an exact put-call-parity consistent box spread with exact desired `mid_box`."""
    # Choose call/put mids so C1 - P1 - C2 + P2 == mid_box exactly:
    # Let P1 = 50, C2 = 60, P2 = 150 => C1 = mid_box + 50 + 60 - 150 = mid_box - 40
    p1_m = Decimal("50")
    c2_m = Decimal("60")
    p2_m = Decimal("150")
    c1_m = mid_box + p1_m + c2_m - p2_m
    hs = half_spread_per_leg
    return rm.BoxSpreadQuote(
        quote_id=quote_id,
        venue=venue,
        underlying=underlying,
        tenor_label=tenor_label,
        dte_days=dte_days,
        k1=k1,
        k2=k2,
        call_k1=rm.OptionLegQuote(strike=k1, option_type="CALL", bid=c1_m - hs, ask=c1_m + hs, exercise_style=leg_styles[0], fee_per_unit=fee_per_unit, ts_ms=ts_ms),
        put_k1=rm.OptionLegQuote(strike=k1, option_type="PUT", bid=p1_m - hs, ask=p1_m + hs, exercise_style=leg_styles[1], fee_per_unit=fee_per_unit, ts_ms=ts_ms),
        call_k2=rm.OptionLegQuote(strike=k2, option_type="CALL", bid=c2_m - hs, ask=c2_m + hs, exercise_style=leg_styles[2], fee_per_unit=fee_per_unit, ts_ms=ts_ms),
        put_k2=rm.OptionLegQuote(strike=k2, option_type="PUT", bid=p2_m - hs, ask=p2_m + hs, exercise_style=leg_styles[3], fee_per_unit=fee_per_unit, ts_ms=ts_ms),
        exercise_style=exercise_style,
        settlement_type=settlement_type,
        settlement_currency=settlement_currency,
        is_linear=is_linear,
        is_offshore=is_offshore,
        contract_multiplier=contract_multiplier,
        underlying_index_price=underlying_index_price,
        ts_ms=ts_ms,
    )


def _make_hourly_bars(
    start: str,
    n_days: int,
    *,
    planted_hours: dict[int, float] | None = None,
    noise_sd: float = 0.0020,
    seed: int = 42,
) -> pd.DataFrame:
    """Create contiguous 1h OHLCV DataFrame with optional planted per-UTC-hour drift."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days * 24 + 1, freq="1h")
    rets = rng.normal(0.0, noise_sd, size=len(idx) - 1)
    if planted_hours:
        hrs = idx[:-1].hour.to_numpy()
        for h, drift in planted_hours.items():
            rets[hrs == h] += drift
    prices = 100.0 * np.concatenate(([1.0], np.cumprod(1.0 + rets)))
    return pd.DataFrame(
        {"open": prices, "high": prices * 1.001, "low": prices * 0.999, "close": prices, "volume": np.full(len(idx), 1000.0)},
        index=idx,
    )


def _make_s2_panel(
    n_days: int = 320,
    n_names: int = 12,
    *,
    planted_tug_of_war: bool = False,
    seed: int = 7,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Create synthetic daily overnight & intraday return panels over NY trading weekdays."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-02", periods=n_days)
    cols = [f"STK{i:02d}" for i in range(n_names)]
    on = rng.normal(0.0, 0.005, size=(n_days, n_names))
    id_ = rng.normal(0.0, 0.005, size=(n_days, n_names))
    if planted_tug_of_war:
        # First 4 stocks have persistent positive overnight drift + negative intraday reversal
        on[:, :4] += 0.0035
        id_[:, :4] -= 0.0030
        # Last 4 stocks have slight negative overnight drift + positive intraday
        on[:, -4:] -= 0.0020
        id_[:, -4:] += 0.0015
    return pd.DataFrame(on, index=idx, columns=cols), pd.DataFrame(id_, index=idx, columns=cols)


# =========================================================================== Group 1: Safety & Module Contracts
def test_rate_desk_paper_shadow_only_and_schema():
    assert rm.PAPER_SHADOW_ONLY is True
    assert rm.LIVE_ORDER_CAPABLE is False
    assert rm.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert rm.SCHEMA == "apex.usd_rate_map.v1"


def test_session_desk_paper_shadow_only_and_schema():
    assert sd.PAPER_SHADOW_ONLY is True
    assert sd.LIVE_ORDER_CAPABLE is False
    assert sd.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert sd.SCHEMA == "apex.session_desk.v1"


def test_session_desk_imports_authoritative_registry_trials():
    assert sd.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert sd.REGISTRY_TRIALS == 320


def test_package_lazy_exports_work_cleanly():
    assert rates_pkg.price_european_box_spread is rm.price_european_box_spread
    assert rates_pkg.PAPER_SHADOW_ONLY is True
    assert sessions_pkg.run_s3_crypto_decomposition is sd.run_s3_crypto_decomposition
    assert sessions_pkg.LIVE_ORDER_CAPABLE is False


def test_unknown_package_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        _ = rates_pkg.nonexistent_rate_symbol
    with pytest.raises(AttributeError):
        _ = sessions_pkg.nonexistent_session_symbol


# =========================================================================== Group 2: R1 European Box Spread Math & Fail-Closed Validation
def test_spx_european_box_exact_mid_borrow_lend_and_4leg_spread_math():
    q = _make_box(
        dte_days=Decimal("90"),
        k1=Decimal("5000"),
        k2=Decimal("5500"),
        mid_box=Decimal("494.00"),
        half_spread_per_leg=Decimal("0.10"),
        fee_per_unit=Decimal("0.02"),
    )
    res = rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert res.box_width == Decimal("500.000000")
    assert res.mid_price == Decimal("494.000000")
    # 4 legs * 0.10 half-spread = 0.40 total spread cost
    assert res.four_leg_spread_cost == Decimal("0.400000")
    # 4 legs * 0.02 fee = 0.08 total fee cost
    assert res.four_leg_fee_cost == Decimal("0.080000")
    assert res.total_four_leg_cost == Decimal("0.480000")
    assert res.buy_price_gross == Decimal("494.400000")
    assert res.sell_price_gross == Decimal("493.600000")
    assert res.lend_price_net == Decimal("494.480000")
    assert res.borrow_price_net == Decimal("493.520000")
    # Exact simple APR check: (500/494 - 1) * (365/90) * 100 = 4.9258%
    expected_mid = ((Decimal("500") / Decimal("494")) - Decimal("1")) * (Decimal("365") / Decimal("90")) * Decimal("100")
    assert abs(res.mid_apr_simple_pct - expected_mid) < Decimal("0.0002")
    assert res.borrow_apr_simple_pct > res.mid_apr_simple_pct > res.lend_apr_simple_pct
    assert res.borrow_cost_drag_apr_pct > Decimal("0")
    assert res.lend_cost_drag_apr_pct > Decimal("0")
    # Compounded effective > simple > continuous for positive rate and DTE < 365
    assert res.mid_apr_eff_pct > res.mid_apr_simple_pct > res.mid_apr_cont_pct
    assert res.four_leg_cost_usd_per_contract == Decimal("48.0000")
    assert res.is_offshore is False


def test_deribit_linear_usdc_european_box_default_3bp_12p5pct_cap_fee_schedule():
    # Underlying = 100,000 => 3 bp = 30.0 per leg, capped at 12.5% of leg mid!
    # Put_k1 mid = 100 => 12.5% cap = 12.50 (< 30.0, so cap binds!)
    q = rm.BoxSpreadQuote(
        quote_id="deribit_btc_3m",
        venue="deribit",
        underlying="BTC_USDC",
        tenor_label="3m",
        dte_days=Decimal("90"),
        k1=Decimal("80000"),
        k2=Decimal("100000"),
        call_k1=rm.OptionLegQuote(strike=Decimal("80000"), option_type="CALL", bid=Decimal("20990"), ask=Decimal("21010"), ts_ms=NOW_MS - 1_000),
        put_k1=rm.OptionLegQuote(strike=Decimal("80000"), option_type="PUT", bid=Decimal("95"), ask=Decimal("105"), ts_ms=NOW_MS - 1_000),
        call_k2=rm.OptionLegQuote(strike=Decimal("100000"), option_type="CALL", bid=Decimal("2190"), ask=Decimal("2210"), ts_ms=NOW_MS - 1_000),
        put_k2=rm.OptionLegQuote(strike=Decimal("100000"), option_type="PUT", bid=Decimal("990"), ask=Decimal("1010"), ts_ms=NOW_MS - 1_000),
        exercise_style="EUROPEAN",
        settlement_type="CASH",
        settlement_currency="USDC",
        is_linear=True,
        contract_multiplier=Decimal("1"),
        underlying_index_price=Decimal("100000"),
        ts_ms=NOW_MS - 1_000,
    )
    res = rm.price_european_box_spread(q, now_ms=NOW_MS)
    # 3 legs pay 30.0 (cap 12.5% * 21000/2200/1000 > 30), put_k1 pays 12.5% * 100 = 12.5 -> total 102.50
    assert res.four_leg_fee_cost == Decimal("102.500000")
    assert res.four_leg_spread_cost == Decimal("35.000000")  # (10 + 5 + 10 + 10)
    assert res.settlement_currency == "USDC"
    assert res.is_offshore is True


def test_deribit_box_always_flagged_offshore():
    q = _make_box(venue="deribit", underlying="ETH_USDC", settlement_currency="USDC", is_offshore=False)
    res = rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert res.is_offshore is True


def test_american_option_on_box_rejected_fail_closed():
    q = _make_box(exercise_style="AMERICAN")
    with pytest.raises(rm.AmericanOptionRejectedError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"


def test_american_option_on_single_leg_rejected_fail_closed():
    q = _make_box(exercise_style="EUROPEAN", leg_styles=("EUROPEAN", "EUROPEAN", "AMERICAN", "EUROPEAN"))
    with pytest.raises(rm.AmericanOptionRejectedError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"


@pytest.mark.parametrize("bad_style", ["BERMUDAN", "american", "American ", "", "UNKNOWN"])
def test_bermudan_and_empty_exercise_style_rejected_fail_closed(bad_style: str):
    q = _make_box(exercise_style=bad_style)
    with pytest.raises(rm.AmericanOptionRejectedError):
        rm.price_european_box_spread(q, now_ms=NOW_MS)


def test_inverse_coin_settled_box_rejected_fail_closed():
    q = _make_box(venue="deribit", is_linear=False, settlement_currency="USDC")
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "NON_LINEAR_OR_NON_USD_BOX"


def test_non_usd_settlement_currency_rejected_fail_closed():
    q = _make_box(venue="deribit", is_linear=True, settlement_currency="BTC")
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "NON_LINEAR_OR_NON_USD_BOX"


def test_physical_settlement_rejected_fail_closed():
    q = _make_box(settlement_type="PHYSICAL")
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "NON_CASH_SETTLEMENT"


def test_invalid_strike_order_k1_ge_k2_rejected():
    for k1, k2 in ((Decimal("5500"), Decimal("5500")), (Decimal("5600"), Decimal("5500"))):
        q = _make_box(k1=k1, k2=k2)
        with pytest.raises(rm.RateDeskValidationError) as exc_info:
            rm.price_european_box_spread(q, now_ms=NOW_MS)
        assert exc_info.value.code == "INVALID_STRIKE_ORDER"


def test_strike_mismatch_and_option_type_mismatch_rejected():
    q = _make_box()
    bad_strike = rm.BoxSpreadQuote(**{**q.__dict__, "call_k1": rm.OptionLegQuote(strike=Decimal("5050"), option_type="CALL", bid=Decimal("450"), ask=Decimal("451"), ts_ms=NOW_MS - 1_000)})
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.price_european_box_spread(bad_strike, now_ms=NOW_MS)
    assert exc1.value.code == "STRIKE_MISMATCH"

    bad_type = rm.BoxSpreadQuote(**{**q.__dict__, "put_k2": rm.OptionLegQuote(strike=q.k2, option_type="CALL", bid=Decimal("149"), ask=Decimal("151"), ts_ms=NOW_MS - 1_000)})
    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.price_european_box_spread(bad_type, now_ms=NOW_MS)
    assert exc2.value.code == "OPTION_TYPE_MISMATCH"


def test_crossed_bid_gt_ask_and_negative_prices_rejected():
    q = _make_box()
    crossed = rm.BoxSpreadQuote(**{**q.__dict__, "call_k1": rm.OptionLegQuote(strike=q.k1, option_type="CALL", bid=Decimal("460"), ask=Decimal("450"), ts_ms=NOW_MS - 1_000)})
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.price_european_box_spread(crossed, now_ms=NOW_MS)
    assert exc1.value.code == "CROSSED_QUOTE"

    neg = rm.BoxSpreadQuote(**{**q.__dict__, "put_k1": rm.OptionLegQuote(strike=q.k1, option_type="PUT", bid=Decimal("-1"), ask=Decimal("50"), ts_ms=NOW_MS - 1_000)})
    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.price_european_box_spread(neg, now_ms=NOW_MS)
    assert exc2.value.code == "NEGATIVE_VALUE"


def test_float_inputs_rejected_fail_closed():
    q = _make_box()
    q_float_dte = rm.BoxSpreadQuote(**{**q.__dict__, "dte_days": 90.0})  # type: ignore[arg-type]
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.price_european_box_spread(q_float_dte, now_ms=NOW_MS)
    assert exc1.value.code == "FLOAT_INPUT_FORBIDDEN"

    q_float_bid = rm.BoxSpreadQuote(**{**q.__dict__, "call_k1": rm.OptionLegQuote(strike=q.k1, option_type="CALL", bid=453.9, ask=Decimal("454.1"), ts_ms=NOW_MS - 1_000)})  # type: ignore[arg-type]
    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.price_european_box_spread(q_float_bid, now_ms=NOW_MS)
    assert exc2.value.code == "FLOAT_INPUT_FORBIDDEN"


@pytest.mark.parametrize("bad_val", [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"), True, False])
def test_nan_snan_inf_and_bool_inputs_rejected_fail_closed(bad_val):
    q = _make_box()
    q_bad = rm.BoxSpreadQuote(**{**q.__dict__, "dte_days": bad_val})  # type: ignore[arg-type]
    with pytest.raises(rm.RateDeskValidationError):
        rm.price_european_box_spread(q_bad, now_ms=NOW_MS)


def test_stale_and_future_timestamps_rejected_fail_closed():
    stale_q = _make_box(ts_ms=NOW_MS - rm.DEFAULT_MAX_QUOTE_AGE_MS - 1)
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.price_european_box_spread(stale_q, now_ms=NOW_MS)
    assert exc1.value.code == "STALE_QUOTE"

    future_q = _make_box(ts_ms=NOW_MS + 1)
    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.price_european_box_spread(future_q, now_ms=NOW_MS)
    assert exc2.value.code == "FUTURE_TIMESTAMP"


def test_non_positive_executable_box_price_rejected_fail_closed():
    # All four option legs strictly positive (bid >= 12), mid box = 20 - 15 - 15 + 20 = 10,
    # 4 legs * 3 half-spread = 12 => sell_gross = 10 - 12 = -2 <= 0 -> NON_POSITIVE_BOX_PRICE!
    q = rm.BoxSpreadQuote(
        quote_id="wide_non_positive",
        venue="cboe_spx",
        underlying="SPX",
        tenor_label="1m",
        dte_days=Decimal("30"),
        k1=Decimal("100"),
        k2=Decimal("112"),
        call_k1=rm.OptionLegQuote(strike=Decimal("100"), option_type="CALL", bid=Decimal("17"), ask=Decimal("23"), fee_per_unit=Decimal("0"), ts_ms=NOW_MS - 1_000),
        put_k1=rm.OptionLegQuote(strike=Decimal("100"), option_type="PUT", bid=Decimal("12"), ask=Decimal("18"), fee_per_unit=Decimal("0"), ts_ms=NOW_MS - 1_000),
        call_k2=rm.OptionLegQuote(strike=Decimal("112"), option_type="CALL", bid=Decimal("12"), ask=Decimal("18"), fee_per_unit=Decimal("0"), ts_ms=NOW_MS - 1_000),
        put_k2=rm.OptionLegQuote(strike=Decimal("112"), option_type="PUT", bid=Decimal("17"), ask=Decimal("23"), fee_per_unit=Decimal("0"), ts_ms=NOW_MS - 1_000),
        exercise_style="EUROPEAN",
        settlement_type="CASH",
        settlement_currency="USD",
        is_linear=True,
        contract_multiplier=Decimal("100"),
        ts_ms=NOW_MS - 1_000,
    )
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.price_european_box_spread(q, now_ms=NOW_MS)
    assert exc_info.value.code == "NON_POSITIVE_BOX_PRICE"


def test_four_leg_spread_cost_reduces_lend_and_raises_borrow_monotonically():
    tight = rm.price_european_box_spread(_make_box(half_spread_per_leg=Decimal("0.05")), now_ms=NOW_MS)
    wide = rm.price_european_box_spread(_make_box(half_spread_per_leg=Decimal("0.40")), now_ms=NOW_MS)
    assert tight.mid_apr_simple_pct == wide.mid_apr_simple_pct
    assert wide.borrow_apr_simple_pct > tight.borrow_apr_simple_pct
    assert wide.lend_apr_simple_pct < tight.lend_apr_simple_pct
    assert wide.borrow_cost_drag_apr_pct > tight.borrow_cost_drag_apr_pct


def test_zero_spread_zero_fee_box_makes_borrow_mid_lend_identical():
    res = rm.price_european_box_spread(_make_box(half_spread_per_leg=Decimal("0"), fee_per_unit=Decimal("0")), now_ms=NOW_MS)
    assert res.borrow_apr_simple_pct == res.mid_apr_simple_pct == res.lend_apr_simple_pct
    assert res.borrow_cost_drag_apr_pct == Decimal("0.0000")
    assert res.lend_cost_drag_apr_pct == Decimal("0.0000")


# =========================================================================== Group 3: R1 Unified USD Rate Map & Hashing
def test_annualize_funding_exact_clocks_1h_4h_8h():
    assert rm.annualize_funding_apr_pct(Decimal("0.0001"), 1) == Decimal("87.6000")
    assert rm.annualize_funding_apr_pct(Decimal("0.0001"), 4) == Decimal("21.9000")
    assert rm.annualize_funding_apr_pct(Decimal("0.0001"), 8) == Decimal("10.9500")
    assert rm.annualize_funding_apr_pct(Decimal("-0.0001"), 8) == Decimal("-10.9500")


def test_annualize_funding_rejects_invalid_interval_and_float():
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.annualize_funding_apr_pct(Decimal("0.0001"), 3)
    assert exc1.value.code == "INVALID_FUNDING_INTERVAL"
    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.annualize_funding_apr_pct(0.0001, 8)  # type: ignore[arg-type]
    assert exc2.value.code == "FLOAT_INPUT_FORBIDDEN"


def test_annualize_basis_exact_contango_and_backwardation():
    # (102.5 - 100) / 100 * (365 / 91.25) * 100 = 10.0000%
    assert rm.annualize_basis_apr_pct(Decimal("100"), Decimal("102.5"), Decimal("91.25")) == Decimal("10.0000")
    assert rm.annualize_basis_apr_pct(Decimal("100"), Decimal("97.5"), Decimal("91.25")) == Decimal("-10.0000")


def test_build_usd_rate_map_unified_cheapest_borrow_vs_highest_carry_ordering():
    snap = rm.build_offline_sample_snapshot(now_ms=NOW_MS)
    assert snap["schema"] == "apex.usd_rate_map.v1"
    assert snap["summary"]["valid_box_count"] == 2
    assert snap["summary"]["valid_rate_count"] == 10
    borrow_rates = [Decimal(r["effective_borrow_apr_pct"]) for r in snap["borrow_ladder"]]
    lend_rates = [Decimal(r["effective_lend_carry_apr_pct"]) for r in snap["lend_carry_ladder"]]
    assert borrow_rates == sorted(borrow_rates)
    assert lend_rates == sorted(lend_rates, reverse=True)
    assert snap["summary"]["cheapest_borrow"]["quote_id"] == "spx_box_3m"
    assert snap["summary"]["highest_carry_or_lend"]["quote_id"] == "hl_btc_funding"


def test_build_usd_rate_map_records_rejected_american_and_stale_quotes_without_crashing():
    good_box = _make_box(quote_id="spx_good")
    am_box = _make_box(quote_id="spy_american", exercise_style="AMERICAN")
    stale_rate = rm.RateQuote(quote_id="stale_aave", category="DEFI_LENDING", venue="aave_v3", instrument="USDC", lend_apr_pct=Decimal("5"), ts_ms=NOW_MS - 10_000_000)
    good_tbill = rm.RateQuote(quote_id="tbill_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.50"), is_tbill_benchmark=True, ts_ms=NOW_MS - 5_000)

    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[good_box, am_box], rate_quotes=[stale_rate, good_tbill])
    assert snap["summary"]["valid_box_count"] == 1
    assert snap["summary"]["rejected_count"] == 2
    codes = {r["quote_id"]: r["code"] for r in snap["rejected_inputs"]}
    assert codes["spy_american"] == "AMERICAN_OPTION_ASSIGNMENT_RISK"
    assert codes["stale_aave"] == "STALE_QUOTE"


def test_build_usd_rate_map_rejects_paused_venue_and_over_100pct_utilization():
    r1 = rm.RateQuote(quote_id="paused_kamino", category="DEFI_LENDING", venue="kamino", instrument="USDC", lend_apr_pct=Decimal("8"), paused=True, ts_ms=NOW_MS - 1_000)
    r2 = rm.RateQuote(quote_id="bad_util", category="DEFI_LENDING", venue="morpho", instrument="USDC", lend_apr_pct=Decimal("8"), utilization_pct=Decimal("105"), ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[], rate_quotes=[r1, r2])
    codes = {r["quote_id"]: r["code"] for r in snap["rejected_inputs"]}
    assert codes["paused_kamino"] == "VENUE_PAUSED"
    assert codes["bad_util"] == "INVALID_UTILIZATION"


def test_usd_rate_map_deterministic_snapshot_sha256_and_tamper_detection():
    s1 = rm.build_offline_sample_snapshot(now_ms=NOW_MS)
    s2 = rm.build_offline_sample_snapshot(now_ms=NOW_MS)
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]
    assert rm.verify_usd_rate_map_snapshot(s1) is True

    tampered = dict(s1)
    tampered["as_of_ms"] = NOW_MS + 1
    assert rm.verify_usd_rate_map_snapshot(tampered) is False


def test_build_usd_rate_map_rejects_forbidden_secret_key_tokens_in_identifiers():
    bad = rm.RateQuote(quote_id="my_privatekey_feed", category="DEFI_LENDING", venue="aave_v3", instrument="USDC", lend_apr_pct=Decimal("5"), ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[], rate_quotes=[bad])
    assert snap["rejected_inputs"][0]["code"] == "FORBIDDEN_KEY_TOKEN"


def test_offline_sample_snapshot_verifies_and_clears_arb():
    snap = rm.build_offline_sample_snapshot(now_ms=NOW_MS)
    assert rm.verify_usd_rate_map_snapshot(snap) is True
    arb = rm.evaluate_rate_arbitrage(rate_map=snap)
    assert arb.action == "EXECUTE_RATE_ARB"
    assert arb.clears_min_edge is True
    assert arb.net_edge_pct > rm.RATE_EDGE_MIN_PCT


def test_box_vs_tbill_spread_bp_exact_calculation():
    # Box mid = 4.9258%, T-bill = 4.5000% => spread = 42.58 bp
    box = _make_box(quote_id="spx_3m", dte_days=Decimal("90"), k1=Decimal("5000"), k2=Decimal("5500"), mid_box=Decimal("494.00"))
    tb = rm.RateQuote(quote_id="tb_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.5000"), is_tbill_benchmark=True, ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[box], rate_quotes=[tb])
    sp = Decimal(snap["box_vs_tbill_spread_bp"]["spx_3m"])
    assert Decimal("42.50") < sp < Decimal("42.70")
    assert snap["stress_gate"]["regime"] == "NORMAL"


# =========================================================================== Group 4: R2 Rate Arbitrage, 3-Leg Arb & Box-Stress Gate
def test_r2_rate_arb_executes_when_net_edge_clears_4pct_min():
    box = _make_box(quote_id="spx_3m", mid_box=Decimal("494.50"), half_spread_per_leg=Decimal("0.05"), fee_per_unit=Decimal("0.01"))
    tb = rm.RateQuote(quote_id="tb_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.20"), is_tbill_benchmark=True, ts_ms=NOW_MS - 1_000)
    hl = rm.RateQuote(quote_id="hl_sol", category="PERP_CARRY", venue="hyperliquid", instrument="SOL-PERP", funding_rate_per_period=Decimal("0.000018"), funding_interval_h=1, exec_cost_apr_pct=Decimal("0.50"), ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[box], rate_quotes=[tb, hl])
    dec = rm.evaluate_rate_arbitrage(rate_map=snap)
    assert dec.action == "EXECUTE_RATE_ARB"
    assert dec.clears_min_edge is True
    assert dec.net_edge_pct > Decimal("4.00")


def test_r2_rate_arb_holds_when_4leg_cost_erodes_edge_below_4pct():
    # Mid borrow ~4.93%, HL carry ~9.50% (gross spread ~4.57%), wide 4-leg spread adds ~1.5% drag => net < 4%!
    box = _make_box(quote_id="spx_wide", mid_box=Decimal("494.00"), half_spread_per_leg=Decimal("0.45"), fee_per_unit=Decimal("0.05"))
    tb = rm.RateQuote(quote_id="tb_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.50"), is_tbill_benchmark=True, ts_ms=NOW_MS - 1_000)
    hl = rm.RateQuote(quote_id="hl_low", category="PERP_CARRY", venue="hyperliquid", instrument="BTC-PERP", lend_apr_pct=Decimal("9.50"), exec_cost_apr_pct=Decimal("0.50"), ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[box], rate_quotes=[tb, hl])
    dec = rm.evaluate_rate_arbitrage(rate_map=snap)
    assert dec.gross_spread_pct > Decimal("4.00")
    assert dec.net_edge_pct < Decimal("4.00")
    assert dec.action == "HOLD_NO_EDGE"
    assert dec.clears_min_edge is False


def test_r2_rate_arb_blocked_by_box_stress_regime():
    # Box mid ~6.00% vs T-bill 4.20% => 180 bp spread => CRISIS blocks new borrowing!
    box = _make_box(quote_id="spx_crisis", mid_box=Decimal("492.70"), half_spread_per_leg=Decimal("0.05"), fee_per_unit=Decimal("0.01"))
    tb = rm.RateQuote(quote_id="tb_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.20"), is_tbill_benchmark=True, ts_ms=NOW_MS - 1_000)
    hl = rm.RateQuote(quote_id="hl_hot", category="PERP_CARRY", venue="hyperliquid", instrument="BTC-PERP", lend_apr_pct=Decimal("22.00"), exec_cost_apr_pct=Decimal("0.50"), ts_ms=NOW_MS - 1_000)
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[box], rate_quotes=[tb, hl])
    assert snap["stress_gate"]["regime"] == "CRISIS"
    dec = rm.evaluate_rate_arbitrage(rate_map=snap)
    assert dec.action == "BLOCKED_BY_BOX_STRESS"


def test_r2_rate_arb_handles_empty_ladders_cleanly():
    snap = rm.build_usd_rate_map(now_ms=NOW_MS, box_quotes=[], rate_quotes=[])
    dec = rm.evaluate_rate_arbitrage(rate_map=snap)
    assert dec.action == "NO_QUOTES"
    assert dec.clears_min_edge is False


def test_r2_deribit_box_vs_hl_funding_3leg_arb_executes_when_hl_exceeds_box_plus_4pct():
    dbox_q = _make_box(
        quote_id="deribit_3m",
        venue="deribit",
        underlying="BTC_USDC",
        dte_days=Decimal("90"),
        k1=Decimal("50000"),
        k2=Decimal("100000"),
        mid_box=Decimal("49250"),
        half_spread_per_leg=Decimal("10"),
        fee_per_unit=Decimal("5"),
        settlement_currency="USDC",
        contract_multiplier=Decimal("1"),
    )
    dbox = rm.price_european_box_spread(dbox_q, now_ms=NOW_MS)
    # HL funding = 0.000022/h => 19.272%/yr; Deribit borrow ~6.6% => net edge > 12% >> 4%!
    dec = rm.evaluate_deribit_box_vs_hl_funding(
        deribit_box=dbox, hl_funding_rate_1h=Decimal("0.000022"), hl_exec_cost_apr_pct=Decimal("0.50")
    )
    assert dec.action == "BORROW_BOX_FUND_HL_CARRY"
    assert dec.arb_net_edge_pct > Decimal("4.00")


def test_r2_deribit_box_vs_hl_funding_auto_flips_to_lend_when_box_gt_funding():
    dbox_q = _make_box(
        quote_id="deribit_high_yield",
        venue="deribit",
        underlying="BTC_USDC",
        dte_days=Decimal("90"),
        k1=Decimal("50000"),
        k2=Decimal("100000"),
        mid_box=Decimal("48800"),  # ~10% mid yield
        half_spread_per_leg=Decimal("10"),
        fee_per_unit=Decimal("5"),
        settlement_currency="USDC",
        contract_multiplier=Decimal("1"),
    )
    dbox = rm.price_european_box_spread(dbox_q, now_ms=NOW_MS)
    # HL funding drops to 0.000005/h (4.38%/yr) < Deribit box lend (~9.4%/yr) => AUTO-FLIP TO LEND!
    dec = rm.evaluate_deribit_box_vs_hl_funding(
        deribit_box=dbox, hl_funding_rate_1h=Decimal("0.000005"), hl_exec_cost_apr_pct=Decimal("0.50")
    )
    assert dec.action == "FLIP_LEND_VIA_BOX"
    assert dec.flip_lend_advantage_pct > Decimal("0")


def test_r2_deribit_box_vs_hl_funding_holds_flat_in_deadband():
    dbox_q = _make_box(
        quote_id="deribit_mid",
        venue="deribit",
        underlying="BTC_USDC",
        dte_days=Decimal("90"),
        k1=Decimal("50000"),
        k2=Decimal("100000"),
        mid_box=Decimal("49250"),  # ~6.18% mid, ~6.6% borrow, ~5.6% lend
        half_spread_per_leg=Decimal("10"),
        fee_per_unit=Decimal("5"),
        settlement_currency="USDC",
        contract_multiplier=Decimal("1"),
    )
    dbox = rm.price_european_box_spread(dbox_q, now_ms=NOW_MS)
    # HL funding = 0.000010/h (8.76%/yr, net 8.26%): above lend (5.6%) but borrow-to-HL edge ~1.6% <= 4% -> HOLD_FLAT
    dec = rm.evaluate_deribit_box_vs_hl_funding(
        deribit_box=dbox, hl_funding_rate_1h=Decimal("0.000010"), hl_exec_cost_apr_pct=Decimal("0.50")
    )
    assert dec.action == "HOLD_FLAT"


def test_r2_deribit_box_vs_hl_funding_rejects_non_deribit_box():
    spx = rm.price_european_box_spread(_make_box(venue="cboe_spx"), now_ms=NOW_MS)
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.evaluate_deribit_box_vs_hl_funding(deribit_box=spx, hl_funding_rate_1h=Decimal("0.00002"))
    assert exc_info.value.code == "NON_DERIBIT_BOX"


@pytest.mark.parametrize(
    "box_apr,expected_regime,expected_mult,expected_allow,expected_lend_spike",
    [
        (Decimal("4.55"), "NORMAL", Decimal("1.00"), True, False),
        (Decimal("4.90"), "ELEVATED", Decimal("0.75"), True, False),
        (Decimal("5.20"), "STRESS", Decimal("0.50"), False, True),
        (Decimal("5.55"), "CRISIS", Decimal("0.25"), False, True),
    ],
)
def test_r2_box_stress_gate_normal_elevated_stress_crisis_transitions(
    box_apr, expected_regime, expected_mult, expected_allow, expected_lend_spike
):
    sig = rm.evaluate_box_stress_gate(box_mid_apr_pct=box_apr, tbill_apr_pct=Decimal("4.20"))
    assert sig.regime == expected_regime
    assert sig.sleeve_leverage_multiplier == expected_mult
    assert sig.allow_new_borrowing is expected_allow
    assert sig.lend_into_spike is expected_lend_spike


def test_r2_box_stress_gate_outputs_per_sleeve_leverage_cuts_across_all_sleeves():
    sleeves = ("carry", "trend", "fade", "session", "options")
    sig = rm.evaluate_box_stress_gate(
        box_mid_apr_pct=Decimal("5.25"),
        tbill_apr_pct=Decimal("4.20"),
        active_sleeves=sleeves,
    )
    assert sig.regime == "STRESS"
    assert set(sig.per_sleeve_multipliers.keys()) == set(sleeves)
    assert all(v == Decimal("0.50") for v in sig.per_sleeve_multipliers.values())


def test_r2_box_stress_gate_fails_closed_when_tbill_or_box_missing():
    sig = rm.evaluate_box_stress_gate(box_mid_apr_pct=None, tbill_apr_pct=Decimal("4.20"))
    assert sig.regime == "UNKNOWN_FAIL_CLOSED"
    assert sig.allow_new_borrowing is False
    assert sig.sleeve_leverage_multiplier == Decimal("0.50")


def test_r2_deribit_3leg_flips_to_lend_during_stress_spike():
    dbox_q = _make_box(
        quote_id="deribit_spike",
        venue="deribit",
        underlying="BTC_USDC",
        dte_days=Decimal("90"),
        k1=Decimal("50000"),
        k2=Decimal("100000"),
        mid_box=Decimal("48900"),
        half_spread_per_leg=Decimal("10"),
        fee_per_unit=Decimal("5"),
        settlement_currency="USDC",
        contract_multiplier=Decimal("1"),
    )
    dbox = rm.price_european_box_spread(dbox_q, now_ms=NOW_MS)
    stress = rm.evaluate_box_stress_gate(box_mid_apr_pct=Decimal("5.40"), tbill_apr_pct=Decimal("4.20"))
    # Even if HL funding is huge (20%/yr), STRESS regime locks borrowing and flips to lending into spike!
    dec = rm.evaluate_deribit_box_vs_hl_funding(
        deribit_box=dbox, hl_funding_rate_1h=Decimal("0.000023"), stress_gate=stress
    )
    assert dec.action == "FLIP_LEND_VIA_BOX"


# =========================================================================== Group 5: R3 Proven-Sleeve Financing Allocator
def test_r3_unproven_sleeve_strictly_rejected_zero_borrow():
    plan = rm.allocate_sleeve_financing(
        sleeves=[
            rm.SleeveFinancingRequest(
                sleeve_id="experimental_meme",
                equity_usd=Decimal("100000"),
                expected_carry_apr_pct=Decimal("25.0"),
                requested_borrow_usd=Decimal("40000"),
                is_proven=False,
            )
        ],
        box_borrow_apr_pct=Decimal("5.0"),
    )
    alloc = plan.allocations[0]
    assert alloc.target_borrow_usd == Decimal("0.00")
    assert alloc.status == "UNPROVEN_SLEEVE_REJECTED"


def test_r3_hard_50pct_borrow_to_equity_cap_enforced():
    plan = rm.allocate_sleeve_financing(
        sleeves=[
            rm.SleeveFinancingRequest(
                sleeve_id="carry_sameday",
                equity_usd=Decimal("100000"),
                expected_carry_apr_pct=Decimal("14.0"),
                requested_borrow_usd=Decimal("80000"),  # asks 80%, MUST cap to 50%
                is_proven=True,
            )
        ],
        box_borrow_apr_pct=Decimal("5.0"),
    )
    alloc = plan.allocations[0]
    assert alloc.target_borrow_usd == Decimal("50000.00")
    assert alloc.borrow_to_equity_ratio == Decimal("0.5000")
    assert alloc.status == "CAPPED_50PCT_EQUITY"


def test_r3_refuses_config_borrow_cap_above_50pct():
    with pytest.raises(rm.RateDeskValidationError) as exc_info:
        rm.allocate_sleeve_financing(
            sleeves=[],
            box_borrow_apr_pct=Decimal("5.0"),
            max_borrow_to_equity=Decimal("0.60"),
        )
    assert exc_info.value.code == "BORROW_CAP_EXCEEDS_HARD_LIMIT"


def test_r3_auto_cut_to_zero_when_carry_minus_box_below_2pct():
    plan = rm.allocate_sleeve_financing(
        sleeves=[
            rm.SleeveFinancingRequest(
                sleeve_id="carry_sameday",
                equity_usd=Decimal("100000"),
                expected_carry_apr_pct=Decimal("6.50"),
                requested_borrow_usd=Decimal("40000"),
                current_borrow_usd=Decimal("40000"),
                is_proven=True,
            )
        ],
        box_borrow_apr_pct=Decimal("5.00"),  # spread 1.50% < 2.00% -> AUTO-CUT!
    )
    alloc = plan.allocations[0]
    assert alloc.carry_minus_box_pct == Decimal("1.5000")
    assert alloc.target_borrow_usd == Decimal("0.00")
    assert alloc.delta_borrow_usd == Decimal("-40000.00")
    assert alloc.status == "AUTO_CUT_LOW_SPREAD"


def test_r3_auto_cut_boundary_at_exact_2pct_allowed_below_cut():
    p_cut = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("6.9999"), Decimal("20000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.0000"),
    )
    assert p_cut.allocations[0].target_borrow_usd == Decimal("0.00")
    assert p_cut.allocations[0].status == "AUTO_CUT_LOW_SPREAD"

    p_ok = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("7.0000"), Decimal("20000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.0000"),
    )
    assert p_ok.allocations[0].target_borrow_usd == Decimal("20000.00")
    assert p_ok.allocations[0].status == "APPROVED"


def test_r3_offshore_deribit_counterparty_cap_enforced_by_highest_spread_priority():
    # Total proven equity = 200k; 25% offshore cap = 50k.
    # sleeve_high (18% carry) asks 40k, sleeve_low (10% carry) asks 40k -> high gets 40k, low capped to 10k!
    plan = rm.allocate_sleeve_financing(
        sleeves=[
            rm.SleeveFinancingRequest("sleeve_low", Decimal("100000"), Decimal("10.0"), Decimal("40000"), is_proven=True),
            rm.SleeveFinancingRequest("sleeve_high", Decimal("100000"), Decimal("18.0"), Decimal("40000"), is_proven=True),
        ],
        box_borrow_apr_pct=Decimal("5.0"),
        funding_source_is_offshore=True,
        max_offshore_equity_frac=Decimal("0.25"),
    )
    by_id = {a.sleeve_id: a for a in plan.allocations}
    assert plan.offshore_cap_usd == Decimal("50000.00")
    assert plan.offshore_borrow_usd == Decimal("50000.00")
    assert by_id["sleeve_high"].target_borrow_usd == Decimal("40000.00")
    assert by_id["sleeve_low"].target_borrow_usd == Decimal("10000.00")
    assert by_id["sleeve_low"].status == "CAPPED_OFFSHORE_COUNTERPARTY"


def test_r3_offshore_hard_usd_ceiling_overrides_fraction_cap():
    plan = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("1000000"), Decimal("15.0"), Decimal("200000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.0"),
        funding_source_is_offshore=True,
        max_offshore_equity_frac=Decimal("0.25"),
        max_offshore_usd=Decimal("75000"),
    )
    assert plan.offshore_cap_usd == Decimal("75000.00")
    assert plan.total_target_borrow_usd == Decimal("75000.00")


def test_r3_stress_regime_blocks_new_borrow_and_crisis_cuts_all_to_zero():
    stress = rm.evaluate_box_stress_gate(box_mid_apr_pct=Decimal("5.25"), tbill_apr_pct=Decimal("4.20"))
    plan_s = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("15.0"), Decimal("40000"), current_borrow_usd=Decimal("10000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.25"),
        stress_gate=stress,
    )
    # STRESS forbids new borrow (so cannot go above current 10k)
    assert plan_s.allocations[0].target_borrow_usd == Decimal("10000.00")

    crisis = rm.evaluate_box_stress_gate(box_mid_apr_pct=Decimal("5.60"), tbill_apr_pct=Decimal("4.20"))
    plan_c = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("15.0"), Decimal("40000"), current_borrow_usd=Decimal("30000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.60"),
        stress_gate=crisis,
    )
    assert plan_c.allocations[0].target_borrow_usd == Decimal("0.00")
    assert plan_c.allocations[0].delta_borrow_usd == Decimal("-30000.00")
    assert plan_c.allocations[0].status == "STRESS_CRISIS_CUT"


def test_r3_margin_call_collateral_buffer_scales_down_borrowing():
    # Collateral = 60,000 with 1.50x min coverage => max borrow = 40,000 (requested 50,000 -> cut to 40,000!)
    plan = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("15.0"), Decimal("50000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.0"),
        total_collateral_usd=Decimal("60000"),
    )
    assert plan.margin_buffer_breached is True
    assert plan.total_target_borrow_usd == Decimal("40000.00")
    assert plan.collateral_coverage_ratio == Decimal("1.5000")
    assert plan.allocations[0].status == "MARGIN_BUFFER_CUT"


def test_r3_rejects_duplicate_sleeve_ids_and_float_inputs():
    with pytest.raises(rm.RateDeskValidationError) as exc1:
        rm.allocate_sleeve_financing(
            sleeves=[
                rm.SleeveFinancingRequest("carry", Decimal("10000"), Decimal("10"), Decimal("1000"), is_proven=True),
                rm.SleeveFinancingRequest("carry", Decimal("10000"), Decimal("10"), Decimal("1000"), is_proven=True),
            ],
            box_borrow_apr_pct=Decimal("5.0"),
        )
    assert exc1.value.code == "DUPLICATE_SLEEVE_ID"

    with pytest.raises(rm.RateDeskValidationError) as exc2:
        rm.allocate_sleeve_financing(
            sleeves=[rm.SleeveFinancingRequest("carry", 10000.0, Decimal("10"), Decimal("1000"), is_proven=True)],  # type: ignore[arg-type]
            box_borrow_apr_pct=Decimal("5.0"),
        )
    assert exc2.value.code == "FLOAT_INPUT_FORBIDDEN"


def test_r3_reduction_never_blocked_under_stress_or_low_spread():
    stress = rm.evaluate_box_stress_gate(box_mid_apr_pct=Decimal("5.25"), tbill_apr_pct=Decimal("4.20"))
    # Current borrow 45k, STRESS halves hard cap to 25k, sleeve wants to reduce to 15k -> reduction succeeds!
    plan = rm.allocate_sleeve_financing(
        sleeves=[rm.SleeveFinancingRequest("carry", Decimal("100000"), Decimal("15.0"), Decimal("15000"), current_borrow_usd=Decimal("45000"), is_proven=True)],
        box_borrow_apr_pct=Decimal("5.25"),
        stress_gate=stress,
    )
    assert plan.allocations[0].target_borrow_usd == Decimal("15000.00")
    assert plan.allocations[0].delta_borrow_usd == Decimal("-30000.00")


# =========================================================================== Group 6: S1 & S3 Calendar, Session Slicing, Costs & Control
def test_nyse_cash_session_dst_summer_edt_vs_winter_est():
    # July (EDT = UTC-4): 09:30 ET == 13:30 UTC, 16:00 ET == 20:00 UTC
    assert sd.is_us_cash_session(datetime(2026, 7, 15, 13, 29, tzinfo=timezone.utc)) is False
    assert sd.is_us_cash_session(datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)) is True
    assert sd.is_us_cash_session(datetime(2026, 7, 15, 19, 59, tzinfo=timezone.utc)) is True
    assert sd.is_us_cash_session(datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)) is False

    # January (EST = UTC-5): 09:30 ET == 14:30 UTC, 16:00 ET == 21:00 UTC
    assert sd.is_us_cash_session(datetime(2026, 1, 14, 14, 29, tzinfo=timezone.utc)) is False
    assert sd.is_us_cash_session(datetime(2026, 1, 14, 14, 30, tzinfo=timezone.utc)) is True
    assert sd.is_us_cash_session(datetime(2026, 1, 14, 20, 59, tzinfo=timezone.utc)) is True
    assert sd.is_us_cash_session(datetime(2026, 1, 14, 21, 0, tzinfo=timezone.utc)) is False


def test_nyse_holidays_and_early_closes_classified_correctly():
    # 2026-11-26 is Thanksgiving (NYSE holiday) -> weekend_or_holiday
    # 2026-11-27 is Black Friday (13:00 ET early close = 18:00 UTC) -> 17:30 UTC intraday, 18:00 UTC overnight!
    idx = pd.DatetimeIndex([
        "2026-11-26 16:00:00",  # Thanksgiving
        "2026-11-27 17:30:00",  # Black Friday 12:30 ET -> intraday
        "2026-11-27 18:00:00",  # Black Friday 13:00 ET -> overnight (after early close)
        "2026-11-28 15:00:00",  # Saturday -> weekend_or_holiday
    ])
    labels = sd.classify_us_equity_session(idx, bar_step=pd.Timedelta(minutes=30))
    assert list(labels) == ["weekend_or_holiday", "intraday", "overnight_weekday", "weekend_or_holiday"]


def test_crypto_session_masks_cover_all_24_hours_and_highlight_21_22_utc():
    idx = pd.date_range("2026-01-05 00:00:00", periods=7 * 24, freq="1h")
    masks = sd.build_crypto_session_masks(idx, bar_step=pd.Timedelta(hours=1))
    # Asia + Europe + US + Late US must form an exact disjoint partition of all 168 hours
    part_sum = (
        masks["asia_00_08_utc"].astype(int)
        + masks["europe_08_13_utc"].astype(int)
        + masks["us_13_21_utc"].astype(int)
        + masks["late_us_21_24_utc"].astype(int)
    )
    assert np.all(part_sum == 1)
    assert masks["hour_season_21_22_utc"].sum() == 7
    assert masks["weekend_utc"].sum() == 48
    assert masks["weekday_utc"].sum() == 120
    assert masks["funding_pre_settle_utc"].sum() == 21
    assert masks["funding_post_settle_utc"].sum() == 21


def test_crypto_session_masks_fine_15m_dst_aware_us_open_and_close():
    # Check summer weekday (EDT: open 13:30-14:30 UTC, close 19:00-20:00 UTC)
    idx_edt = pd.date_range("2026-07-15 00:00:00", periods=96, freq="15min")
    m_edt = sd.build_crypto_session_masks(idx_edt, bar_step=pd.Timedelta(minutes=15))
    open_ts = idx_edt[m_edt["us_cash_open_window"]]
    close_ts = idx_edt[m_edt["us_cash_close_window"]]
    assert list(open_ts.strftime("%H:%M")) == ["13:30", "13:45", "14:00", "14:15"]
    assert list(close_ts.strftime("%H:%M")) == ["19:00", "19:15", "19:30", "19:45"]

    # Check winter weekday (EST: open 14:30-15:30 UTC, close 20:00-21:00 UTC)
    idx_est = pd.date_range("2026-01-14 00:00:00", periods=96, freq="15min")
    m_est = sd.build_crypto_session_masks(idx_est, bar_step=pd.Timedelta(minutes=15))
    assert list(idx_est[m_est["us_cash_open_window"]].strftime("%H:%M")) == ["14:30", "14:45", "15:00", "15:15"]
    assert list(idx_est[m_est["us_cash_close_window"]].strftime("%H:%M")) == ["20:00", "20:15", "20:30", "20:45"]


def test_compute_bar_returns_drops_gaps_and_rejects_negative_or_inf_prices():
    # Gap between 01:00 and 03:00 => bar 01:00 return MUST be NaN
    idx = pd.DatetimeIndex(["2026-01-01 00:00", "2026-01-01 01:00", "2026-01-01 03:00", "2026-01-01 04:00"])
    df = pd.DataFrame({"open": [100.0, 102.0, 110.0, 111.1]}, index=idx)
    r = sd.compute_bar_returns(df, expected_step=pd.Timedelta(hours=1))
    assert pytest.approx(r.iloc[0], rel=1e-9) == 0.02
    assert np.isnan(r.iloc[1])
    assert pytest.approx(r.iloc[2], rel=1e-9) == 0.01

    bad_neg = pd.DataFrame({"open": [100.0, -5.0]}, index=pd.date_range("2026-01-01", periods=2, freq="1h"))
    with pytest.raises(sd.SessionDeskValidationError) as exc1:
        sd.compute_bar_returns(bad_neg)
    assert exc1.value.code == "NON_POSITIVE_PRICE"

    bad_inf = pd.DataFrame({"open": [100.0, float("inf")]}, index=pd.date_range("2026-01-01", periods=2, freq="1h"))
    with pytest.raises(sd.SessionDeskValidationError) as exc2:
        sd.compute_bar_returns(bad_inf)
    assert exc2.value.code == "NON_FINITE_PRICE"


def test_align_funding_to_bars_excludes_entry_instant_and_includes_exit_settlement():
    # Bar 07:00 covers (07:00, 08:00] => pays the 08:00 settlement!
    # Bar 08:00 covers (08:00, 09:00] => does NOT pay the 08:00 settlement (entry instant excluded)!
    idx = pd.date_range("2026-01-01 06:00:00", periods=4, freq="1h")
    fund = pd.Series([0.0005], index=pd.DatetimeIndex(["2026-01-01 08:00:00"]))
    vals, is_settle = sd.align_funding_to_bars(idx, bar_step=pd.Timedelta(hours=1), funding_series=fund)
    assert vals[0] == 0.0 and not is_settle[0]  # 06:00..07:00
    assert pytest.approx(vals[1], rel=1e-12) == 0.0005 and is_settle[1]  # 07:00..08:00 pays 08:00!
    assert vals[2] == 0.0 and not is_settle[2]  # 08:00..09:00 does NOT pay 08:00!
    assert vals[3] == 0.0 and not is_settle[3]


def test_simulate_session_schedule_no_retrade_on_consecutive_held_bars():
    idx = pd.date_range("2026-01-01 00:00:00", periods=6, freq="1h")
    R = pd.DataFrame({"BTC": [0.0] * 6}, index=idx)
    # Hold consecutive 3 hours [1, 1, 1]: turnover is 1 (entry) + 1 (exit) = 2 total, NOT 6!
    sched = np.array([0.0, 1.0, 1.0, 1.0, 0.0, 0.0])
    daily, info = sd.simulate_session_schedule(R, sched, side_bp=Decimal("10.0"))
    # Total cost = 2 * 10 bp = 20 bp = -0.0020
    assert pytest.approx(float(daily.iloc[0]), rel=1e-9) == -0.0020
    assert pytest.approx(info["turnover_per_day"], rel=1e-9) == 2.0


def test_simulate_session_schedule_rejects_float_side_bp_and_negative_cost():
    idx = pd.date_range("2026-01-01 00:00:00", periods=4, freq="1h")
    R = pd.DataFrame({"BTC": [0.001] * 4}, index=idx)
    with pytest.raises(sd.SessionDeskValidationError) as exc1:
        sd.simulate_session_schedule(R, np.ones(4), side_bp=1.5)  # type: ignore[arg-type]
    assert exc1.value.code == "FLOAT_INPUT_FORBIDDEN"

    with pytest.raises(sd.SessionDeskValidationError) as exc2:
        sd.simulate_session_schedule(R, np.ones(4), side_bp=Decimal("-0.5"))
    assert exc2.value.code == "NEGATIVE_VALUE"


def test_maker_vs_taker_cost_sensitivity_flips_marginal_session_edge():
    # Plant a realistic +6.0 bp drift at hour 21 UTC:
    # - Gross (+6 bp/day): strong positive Sharpe!
    # - Taker 4.5 bp/side (9 bp round trip): NEGATIVE net (-3 bp/day) -> REAL_BUT_UNTRADEABLE at taker!
    # - Maker 1.5 bp/side (3 bp round trip): POSITIVE net (+3 bp/day)!
    # - Maker VIP 0 bp/side: FULL +6 bp/day!
    df = _make_hourly_bars("2025-01-01", n_days=220, planted_hours={21: 0.00060}, noise_sd=0.0008, seed=101)
    R = pd.DataFrame({"BTC": sd.compute_bar_returns(df)})
    sched = (R.index.hour.to_numpy() == 21).astype(float)
    mat = sd.evaluate_cost_matrix(R, sched, n_control_long_hours=1, control_draws=80, seed=101)
    assert mat["gross_no_funding"]["sharpe"] > 2.0
    assert mat["taker"]["base"]["sharpe"] < 0.0
    assert mat["maker_1p5bp"]["base"]["sharpe"] > 1.0
    assert mat["maker_vip_0bp"]["base"]["sharpe"] > mat["maker_1p5bp"]["base"]["sharpe"]
    # 2x maker cost = 3.0 bp/side = 6 bp RT => roughly flat / lower than base maker
    assert mat["maker_1p5bp"]["stress_2x_cost"]["sharpe"] < mat["maker_1p5bp"]["base"]["sharpe"]
    # 1-bar late shifts to hour 22 (no planted drift) => collapses!
    assert mat["maker_1p5bp"]["stress_1bar_late"]["sharpe"] < mat["maker_1p5bp"]["base"]["sharpe"]


def test_random_session_control_beats_p95_on_planted_session_drift_and_fails_on_noise():
    df_sig = _make_hourly_bars("2025-01-01", n_days=200, planted_hours={21: 0.0010}, noise_sd=0.0010, seed=12)
    R_sig = pd.DataFrame({"BTC": sd.compute_bar_returns(df_sig)})
    mat_sig = sd.evaluate_cost_matrix(R_sig, (R_sig.index.hour.to_numpy() == 21).astype(float), n_control_long_hours=1, control_draws=100, seed=12)
    assert mat_sig["maker_1p5bp"]["random_session_control"]["beats_p95"] is True

    df_noise = _make_hourly_bars("2025-01-01", n_days=200, planted_hours=None, noise_sd=0.0020, seed=99)
    R_noise = pd.DataFrame({"BTC": sd.compute_bar_returns(df_noise)})
    mat_noise = sd.evaluate_cost_matrix(R_noise, (R_noise.index.hour.to_numpy() == 21).astype(float), n_control_long_hours=1, control_draws=100, seed=99)
    assert mat_noise["maker_1p5bp"]["verdict"] != "PASS_DEV_BAR"


def test_hour_season_maker_rerun_learns_planted_hour_and_verifies_cost_ladder():
    build = {
        "BTC": _make_hourly_bars("2024-01-01", n_days=180, planted_hours={21: 0.0008}, noise_sd=0.0012, seed=1),
        "ETH": _make_hourly_bars("2024-01-01", n_days=180, planted_hours={21: 0.0008}, noise_sd=0.0012, seed=2),
    }
    test = {
        "BTC": _make_hourly_bars("2022-01-01", n_days=180, planted_hours={21: 0.0007}, noise_sd=0.0012, seed=3),
        "ETH": _make_hourly_bars("2022-01-01", n_days=180, planted_hours={21: 0.0007}, noise_sd=0.0012, seed=4),
    }
    rep = sd.run_hour_season_maker_rerun(build_bars=build, test_bars=test, books=("basket", "BTC"), control_draws=60, seed=241)
    assert rep["registry_trials"] == REGISTRY_TRIALS
    assert 21 in rep["books"]["BTC"]["learned_on_build"]["longs"]
    test_res = rep["books"]["BTC"]["periods"]["test_2020_2023"]
    assert test_res["maker_1p5bp"]["base"]["sharpe"] > test_res["taker"]["base"]["sharpe"]
    assert test_res["maker_vip_0bp"]["base"]["sharpe"] > test_res["maker_1p5bp"]["base"]["sharpe"]


def test_s1_xyz_overnight_vs_intraday_detects_planted_overnight_drift_and_funding_drag():
    # Create 1h bars for xyz:NVDA where overnight hours earn +4bp/h and intraday earns -4bp/h
    idx = pd.date_range("2026-01-05 00:00:00", periods=140 * 24 + 1, freq="1h")
    labels = sd.classify_us_equity_session(idx[:-1], bar_step=pd.Timedelta(hours=1))
    rng = np.random.default_rng(77)
    rets = rng.normal(0.0, 0.0008, size=len(idx) - 1)
    is_id = (labels == "intraday").to_numpy()
    rets[~is_id] += 0.0004
    rets[is_id] -= 0.0004
    px = 150.0 * np.concatenate(([1.0], np.cumprod(1.0 + rets)))
    df = pd.DataFrame({"open": px, "close": px}, index=idx)

    # Low funding vs high funding comparison
    low_fund = pd.Series(0.000005, index=idx[1:])
    high_fund = pd.Series(0.00035, index=idx[1:])  # extreme positive funding eats overnight long drift!

    r_low = sd.run_s1_xyz_overnight({"xyz:NVDA": df}, funding_by_symbol={"xyz:NVDA": low_fund}, bar_step=pd.Timedelta(hours=1), control_draws=50)
    r_high = sd.run_s1_xyz_overnight({"xyz:NVDA": df}, funding_by_symbol={"xyz:NVDA": high_fund}, bar_step=pd.Timedelta(hours=1), control_draws=50)

    on_low = r_low["overnight_only"]["maker_1p5bp"]["base"]
    id_low = r_low["intraday_only"]["maker_1p5bp"]["base"]
    on_high = r_high["overnight_only"]["maker_1p5bp"]["base"]
    assert on_low["sharpe"] > 1.5
    assert id_low["sharpe"] < 0.0
    assert r_low["overnight_minus_intraday_maker_sharpe"] > 2.0
    assert on_high["funding_drag_bp_per_day"] > on_low["funding_drag_bp_per_day"]
    assert on_high["sharpe"] < on_low["sharpe"]


def test_s1_xyz_filters_out_non_us_stock_commodities_and_fx():
    df = _make_hourly_bars("2026-02-01", n_days=30, seed=5)
    bars = {"xyz:NVDA": df, "xyz:MU": df, "xyz:GOLD": df, "xyz:CL": df, "xyz:JPY": df}
    res = sd.run_s1_xyz_overnight(bars, bar_step=pd.Timedelta(hours=1), filter_us_stocks=True, control_draws=20)
    assert res["symbols"] == ["xyz:MU", "xyz:NVDA"]


def test_s1_prefix_sha256_invariant_to_future_bar_mutation():
    df = _make_hourly_bars("2026-01-05", n_days=40, seed=8)
    cutoff = pd.Timestamp("2026-01-25 00:00:00")
    h1 = sd.compute_s1_prefix_sha256({"xyz:NVDA": df}, cutoff=cutoff, bar_step=pd.Timedelta(hours=1))
    df_mut = df.copy()
    df_mut.loc[df_mut.index > cutoff, "open"] *= 9.9
    df_mut.loc[df_mut.index > cutoff, "close"] *= 0.1
    h2 = sd.compute_s1_prefix_sha256({"xyz:NVDA": df_mut}, cutoff=cutoff, bar_step=pd.Timedelta(hours=1))
    assert h1 == h2


# =========================================================================== Group 7: S2 Cross-Sectional Tug-of-War & Strict prefix_sha256 Causality Proof
def test_s2_tug_of_war_weights_strictly_lagged_d_to_d_plus_1():
    on_df, _ = _make_s2_panel(n_days=30, n_names=6, planted_tug_of_war=True, seed=11)
    sig, w_on, w_id = sd.compute_s2_tug_of_war_weights(on_df, lookback_days=10, min_obs=10, top_frac=Decimal("0.34"))
    # First 10 rows (indices 0..9): signal first becomes valid at row 9 -> weights MUST be zero on 0..9 and active at row 10!
    assert (w_on.iloc[:10].to_numpy() == 0.0).all()
    assert (w_id.iloc[:10].to_numpy() == 0.0).all()
    assert pytest.approx(float(w_on.iloc[10].sum()), rel=1e-9) == 1.0
    assert pytest.approx(float(w_id.iloc[10].sum()), rel=1e-9) == -1.0
    # Overnight longs and intraday shorts target the exact same top-ranked names with opposite sign
    assert np.allclose(w_on.to_numpy(), -w_id.to_numpy())


def test_s2_prefix_sha256_exact_invariance_under_future_mutation_and_truncation():
    on_df, _ = _make_s2_panel(n_days=120, n_names=10, planted_tug_of_war=True, seed=21)
    cutoff = on_df.index[65]
    proof = sd.verify_s2_prefix_causality(on_df, cutoff=cutoff, lookback_days=40, min_obs=20, top_frac=Decimal("0.30"))
    assert proof["future_rows_mutated"] == 54
    assert proof["causality_invariant"] is True
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_mutated_future"]
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_truncated_future"]


def test_s2_prefix_sha256_changes_when_past_return_mutated():
    on_df, _ = _make_s2_panel(n_days=100, n_names=8, planted_tug_of_war=True, seed=22)
    cutoff = on_df.index[60]
    h_orig = sd.compute_s2_prefix_sha256(on_df, cutoff=cutoff, lookback_days=30, min_obs=20)
    past_mut = on_df.copy()
    past_mut.iloc[25, 0] += 0.25
    h_past = sd.compute_s2_prefix_sha256(past_mut, cutoff=cutoff, lookback_days=30, min_obs=20)
    assert h_orig != h_past


def test_s2_tug_of_war_captures_planted_overnight_continuation_and_intraday_reversal():
    on_df, id_df = _make_s2_panel(n_days=320, n_names=12, planted_tug_of_war=True, seed=31)
    res = sd.run_s2_tug_of_war(on_df, id_df, lookback_days=120, min_obs=60, top_frac=Decimal("0.30"), maker_bp=Decimal("0.3"), control_draws=80, seed=31)
    assert res["causality_proof"]["causality_invariant"] is True
    assert res["overnight_long_only_maker"]["sharpe"] > 1.5
    assert res["intraday_short_only_maker"]["sharpe"] > 1.0
    assert res["combined_tug_of_war"]["maker"]["sharpe"] > res["overnight_long_only_maker"]["sharpe"]


def test_s2_shuffled_label_control_destroys_planted_alpha():
    on_df, id_df = _make_s2_panel(n_days=320, n_names=12, planted_tug_of_war=True, seed=33)
    res = sd.run_s2_tug_of_war(on_df, id_df, lookback_days=120, min_obs=60, top_frac=Decimal("0.30"), maker_bp=Decimal("0.3"), control_draws=100, seed=33)
    assert res["shuffled_label_control"]["beats_p95"] is True
    assert res["shuffled_label_control"]["beats_mean_plus_2sd"] is True
    assert res["combined_tug_of_war"]["maker"]["sharpe"] > res["shuffled_label_control"]["control_p95"]


def test_s2_build_overnight_intraday_returns_assigns_weekend_to_next_trading_day():
    # Fri 2026-01-09 21:00 UTC (16:00 ET close) -> Mon 2026-01-12 14:30 UTC (09:30 ET open):
    # A +2% return on Saturday must be booked into Monday 2026-01-12's overnight return!
    idx = pd.date_range("2026-01-09 14:00:00", "2026-01-12 22:00:00", freq="1h")
    px = np.full(len(idx), 100.0)
    # Bump price from Saturday 12:00 UTC onward by +2%
    sat_mask = idx >= pd.Timestamp("2026-01-10 12:00:00")
    px[sat_mask] = 102.0
    df = pd.DataFrame({"open": px, "close": px}, index=idx)
    on_df, id_df, _, _ = sd.build_s2_overnight_intraday_returns({"xyz:NVDA": df}, bar_step=pd.Timedelta(hours=1))
    assert pd.Timestamp("2026-01-12") in on_df.index
    assert pytest.approx(float(on_df.loc[pd.Timestamp("2026-01-12"), "xyz:NVDA"]), rel=1e-6) == 0.02


def test_s2_rejects_float_top_frac_invalid_lookback_and_lt_minus_100pct_return():
    on_df, _ = _make_s2_panel(n_days=20, n_names=4, seed=4)
    with pytest.raises(sd.SessionDeskValidationError) as exc1:
        sd.compute_s2_tug_of_war_weights(on_df, lookback_days=10, min_obs=5, top_frac=0.3)  # type: ignore[arg-type]
    assert exc1.value.code == "FLOAT_INPUT_FORBIDDEN"

    with pytest.raises(sd.SessionDeskValidationError) as exc2:
        sd.compute_s2_tug_of_war_weights(on_df, lookback_days=1, min_obs=1)
    assert exc2.value.code == "INVALID_LOOKBACK"

    bad = on_df.copy()
    bad.iloc[3, 0] = -1.05
    with pytest.raises(sd.SessionDeskValidationError) as exc3:
        sd.compute_s2_tug_of_war_weights(bad, lookback_days=10, min_obs=5)
    assert exc3.value.code == "INVALID_RETURN_LT_MINUS_1"


def test_s2_delay_1day_and_2x_cost_stresses_are_strictly_computed():
    on_df, id_df = _make_s2_panel(n_days=200, n_names=8, planted_tug_of_war=True, seed=55)
    res = sd.run_s2_tug_of_war(on_df, id_df, lookback_days=60, min_obs=30, maker_bp=Decimal("2.0"), control_draws=30, seed=55)
    c = res["combined_tug_of_war"]
    assert c["maker_2x_cost"]["side_bp"] == "4.0"
    assert c["maker_1day_late"]["delay_days"] == 1
    assert c["maker_2x_cost"]["sharpe"] < c["maker"]["sharpe"]


def test_dsr_uses_authoritative_registry_trials_320():
    df = _make_hourly_bars("2025-01-01", n_days=150, planted_hours={21: 0.0005}, seed=61)
    R = pd.DataFrame({"BTC": sd.compute_bar_returns(df)})
    _, metrics = sd.simulate_session_schedule(R, (R.index.hour.to_numpy() == 21).astype(float), side_bp=Decimal("1.5"))
    assert metrics["registry_trials"] == REGISTRY_TRIALS
    assert 0.0 <= metrics["dsr"] <= 1.0
    assert metrics["dsr"] <= metrics["psr"] + 1e-6


def test_s3_crypto_decomposition_end_to_end_on_synthetic_multi_coin_panel():
    bars = {
        "BTC": _make_hourly_bars("2025-01-01", n_days=120, planted_hours={21: 0.0007}, seed=71),
        "ETH": _make_hourly_bars("2025-01-01", n_days=120, planted_hours={21: 0.0007}, seed=72),
        "SOL": _make_hourly_bars("2025-01-01", n_days=120, planted_hours={21: 0.0007}, seed=73),
    }
    rep = sd.run_s3_crypto_decomposition(bars, control_draws=40, seed=71, label="synthetic_s3")
    assert rep["coin_count"] == 3
    assert set(rep["sessions"].keys()) == set(sd.CRYPTO_SESSION_NAMES)
    assert len(rep["utc_hour_profile"]) == 24
    assert rep["sessions"]["hour_season_21_22_utc"]["maker_1p5bp"]["base"]["sharpe"] > 1.0
