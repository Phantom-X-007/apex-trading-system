"""Comprehensive test suite for Wave 22-B:
  - Track F #4: `apex/vol_premium_catbond.py` (Wing-Hedged Cat-Bond Vol Desk)
  - Track F #5: `apex/stop_throttle_study.py` (4-Regime Stop/Throttle Comparative Harness)

Covers:
  - Zero-trust Lane A safety & AST isolation invariants
  - Exact pure-Decimal math, Black-Scholes & delta inversion
  - Fail-closed American option rejection & validation
  - Deribit linear/inverse option fee & 4-leg bid/ask spread model
  - Strict single-expiry iron-condor / wing-hedged max-loss cap proofs
  - Calm-uptrend (BTC > rising MA200) + Box-stress (< 100bp) regime gating
  - All 4 stop/throttle regimes showing dramatically lower stop churn & throttle binding
  - Single-series adapter, causal Carry+Trend weight builder, `prefix_sha256` lookahead
    invariance proofs, deterministic `snapshot_sha256`, and offline CLI diagnostics.
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from apex import stop_throttle_study as st
from apex import vol_premium_catbond as vp
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]


# ===========================================================================
# Helpers for deterministic synthetic fixtures
# ===========================================================================
def _make_dates(n: int, start: str = "2024-01-01") -> List[str]:
    d0 = dt.date.fromisoformat(start)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]


def _make_deribit_quotes(
    *,
    spot: Decimal = Decimal("60000"),
    k_lp: Decimal = Decimal("54000"),
    k_sp: Decimal = Decimal("58000"),
    k_sc: Decimal = Decimal("62000"),
    k_lc: Decimal = Decimal("66000"),
    sp_bid: Decimal = Decimal("1100"),
    sp_ask: Decimal = Decimal("1160"),
    sc_bid: Decimal = Decimal("1120"),
    sc_ask: Decimal = Decimal("1180"),
    lp_bid: Decimal = Decimal("360"),
    lp_ask: Decimal = Decimal("410"),
    lc_bid: Decimal = Decimal("340"),
    lc_ask: Decimal = Decimal("390"),
    exercise_style: str = "EUROPEAN",
    settlement_mode: str = "LINEAR_USDC",
    quote_ts_ms: int = 1_700_000_000_000,
) -> Dict[str, vp.OptionLegQuote]:
    return {
        "short_put": vp.OptionLegQuote(
            option_type="P", strike=k_sp, bid=sp_bid, ask=sp_ask,
            exercise_style=exercise_style, settlement_mode=settlement_mode, quote_ts_ms=quote_ts_ms,
        ),
        "short_call": vp.OptionLegQuote(
            option_type="C", strike=k_sc, bid=sc_bid, ask=sc_ask,
            exercise_style=exercise_style, settlement_mode=settlement_mode, quote_ts_ms=quote_ts_ms,
        ),
        "long_put_wing": vp.OptionLegQuote(
            option_type="P", strike=k_lp, bid=lp_bid, ask=lp_ask,
            exercise_style=exercise_style, settlement_mode=settlement_mode, quote_ts_ms=quote_ts_ms,
        ),
        "long_call_wing": vp.OptionLegQuote(
            option_type="C", strike=k_lc, bid=lc_bid, ask=lc_ask,
            exercise_style=exercise_style, settlement_mode=settlement_mode, quote_ts_ms=quote_ts_ms,
        ),
    }


def _make_uptrend_book(n_days: int = 90, dip_day: int = 30, alt_wick_pct: Decimal = Decimal("0.115")) -> dict:
    """Small fast book (MA window=20, ATR window=10) with BTC uptrend + alt intraday whipsaw wicks."""
    dates = _make_dates(n_days)
    assets = ("BTCUSDT", "SOLUSDT")
    prices = {"BTCUSDT": Decimal("50000"), "SOLUSDT": Decimal("100")}
    ohlc: Dict[str, Dict[str, st.OHLCBar]] = {a: {} for a in assets}
    fund: Dict[str, Dict[str, Decimal]] = {a: {} for a in assets}
    weights: Dict[str, Dict[str, Decimal]] = {}
    btc_closes: Dict[str, Decimal] = {}
    box_bp: Dict[str, Optional[Decimal]] = {}

    for i, d in enumerate(dates):
        box_bp[d] = Decimal("35")
        for a in assets:
            p0 = prices[a]
            if i == dip_day and a == "SOLUSDT":
                ret = Decimal("-0.08")  # Triggers drawdown below peak for legacy DD throttle while BTC stays in calm uptrend!
            else:
                ret = Decimal("0.005") if (i % 3 != 0) else Decimal("-0.001")
            p1 = (p0 * (Decimal("1") + ret)).quantize(Decimal("0.0001"))
            if a == "SOLUSDT" and i > 25 and (i % 6 == 0):
                lo = (p0 * (Decimal("1") - alt_wick_pct)).quantize(Decimal("0.0001"))
                hi = (max(p0, p1) * Decimal("1.03")).quantize(Decimal("0.0001"))
            else:
                lo = (min(p0, p1) * Decimal("0.98")).quantize(Decimal("0.0001"))
                hi = (max(p0, p1) * Decimal("1.02")).quantize(Decimal("0.0001"))
            ohlc[a][d] = st.OHLCBar(open=p0, high=hi, low=lo, close=p1)
            fund[a][d] = Decimal("-0.0001")
            prices[a] = p1
        btc_closes[d] = prices["BTCUSDT"]
        weights[d] = {"BTCUSDT": Decimal("0.50"), "SOLUSDT": Decimal("0.50")}

    return {
        "dates": dates,
        "ohlc": ohlc,
        "funding": fund,
        "weights": weights,
        "btc_closes": btc_closes,
        "box_bp": box_bp,
        "eval_start": dates[25],
        "eval_end": dates[-1],
    }


# ===========================================================================
# 1. Module Safety, Lane A Isolation & Registry Invariants (6 tests)
# ===========================================================================
def test_module_safety_markers():
    assert vp.PAPER_SHADOW_ONLY is True
    assert vp.LIVE_ORDER_CAPABLE is False
    assert vp.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert st.PAPER_SHADOW_ONLY is True
    assert st.LIVE_ORDER_CAPABLE is False
    assert st.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


@pytest.mark.parametrize("rel_path", ["apex/vol_premium_catbond.py", "apex/stop_throttle_study.py"])
def test_zero_live_or_network_imports_ast(rel_path: str):
    forbidden = {
        "apex.live", "ccxt", "web3", "eth_account", "hyperliquid",
        "requests", "urllib", "http", "socket", "subprocess", "solana",
    }
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"), filename=rel_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                assert alias.name not in forbidden and root_mod not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root_mod = mod.split(".")[0]
            assert mod not in forbidden and root_mod not in forbidden
            assert not mod.startswith("apex.live")


def test_registry_trials_imported_not_hardcoded():
    assert vp.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert st.REGISTRY_TRIALS == REGISTRY_TRIALS
    assert int(REGISTRY_TRIALS) >= 320


def test_pending_registration_docs_exist():
    p1 = ROOT / "docs/pending/vol_premium_deribit_wing_hedge.md"
    p2 = ROOT / "docs/pending/stop_throttle_regime_study.md"
    assert p1.is_file()
    assert p2.is_file()
    t1 = p1.read_text(encoding="utf-8")
    t2 = p2.read_text(encoding="utf-8")
    assert "PAPER_SHADOW_ONLY = True" in t1 and "LIVE_ORDER_CAPABLE = False" in t1
    assert "PAPER_SHADOW_ONLY = True" in t2 and "LIVE_ORDER_CAPABLE = False" in t2


def test_default_periods_keep_holdouts_locked():
    assert vp.DEV_END < vp.HOLDOUT_START
    assert st.DEV_END < st.HOLDOUT_START


# ===========================================================================
# 2. Pure Decimal Math, Black-Scholes & Delta Inversion (8 tests)
# ===========================================================================
def test_dec_erf_accuracy_and_symmetry():
    assert vp.dec_erf(Decimal("0")) == Decimal("0")
    for x_str in ("0.1", "0.5", "1.0", "2.0", "3.4", "3.8", "5.0"):
        x = Decimal(x_str)
        val = vp.dec_erf(x)
        neg = vp.dec_erf(-x)
        assert val == neg.copy_negate()
        ref = math.erf(float(x))
        assert abs(float(val) - ref) < 1e-12


def test_dec_norm_cdf_and_ppf_roundtrip():
    for p_str in ("0.01", "0.05", "0.10", "0.12", "0.15", "0.35", "0.50", "0.75", "0.95", "0.99"):
        p = Decimal(p_str)
        z = vp.dec_norm_ppf(p)
        p_back = vp.dec_norm_cdf(z)
        assert abs(p_back - p) < Decimal("1e-18")


def test_bs_european_put_call_parity_exact_decimal():
    S = Decimal("65000")
    K = Decimal("62000")
    sig = Decimal("0.65")
    T = Decimal("7") / Decimal("365")
    c = vp.bs_european_price(S, K, sig, T, "C")
    p = vp.bs_european_price(S, K, sig, T, "P")
    assert abs((c - p) - (S - K)) < Decimal("1e-20")


@pytest.mark.parametrize("delta_str", ["0.10", "0.12", "0.15", "0.35"])
def test_bs_strike_for_delta_roundtrip_call_and_put(delta_str: str):
    S = Decimal("60000")
    sig = Decimal("0.60")
    T = Decimal("7") / Decimal("365")
    target = Decimal(delta_str)

    kc = vp.bs_strike_for_delta(S, target, sig, T, "C")
    assert kc > S
    dc = vp.bs_european_delta(S, kc, sig, T, "C")
    assert abs(dc - target) < Decimal("1e-18")

    kp = vp.bs_strike_for_delta(S, target, sig, T, "P")
    assert kp < S
    dp = vp.bs_european_delta(S, kp, sig, T, "P")
    assert abs(abs(dp) - target) < Decimal("1e-18")


def test_bs_rejects_raw_floats_and_bools():
    T = Decimal("7") / Decimal("365")
    with pytest.raises(vp.CatBondValidationError) as exc1:
        vp.bs_european_price(60000.0, Decimal("60000"), Decimal("0.6"), T, "C")  # type: ignore[arg-type]
    assert exc1.value.code == "RAW_FLOAT_REJECTED"

    with pytest.raises(vp.CatBondValidationError) as exc2:
        vp.bs_european_price(True, Decimal("60000"), Decimal("0.6"), T, "C")  # type: ignore[arg-type]
    assert exc2.value.code == "INVALID_TYPE_BOOL"


@pytest.mark.parametrize("bad_iv", [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("-0.5"), Decimal("0")])
def test_bs_rejects_nan_inf_negative_or_zero_iv(bad_iv: Decimal):
    T = Decimal("7") / Decimal("365")
    with pytest.raises(vp.CatBondValidationError):
        vp.bs_european_price(Decimal("60000"), Decimal("60000"), bad_iv, T, "C")


def test_bs_rejects_invalid_option_type_and_non_positive_spot():
    T = Decimal("7") / Decimal("365")
    with pytest.raises(vp.CatBondValidationError) as exc1:
        vp.bs_european_price(Decimal("60000"), Decimal("60000"), Decimal("0.6"), T, "X")
    assert exc1.value.code == "INVALID_OPTION_TYPE"
    with pytest.raises(vp.CatBondValidationError):
        vp.bs_european_price(Decimal("0"), Decimal("60000"), Decimal("0.6"), T, "C")


def test_norm_ppf_rejects_out_of_range():
    with pytest.raises(vp.CatBondValidationError):
        vp.dec_norm_ppf(Decimal("0"))
    with pytest.raises(vp.CatBondValidationError):
        vp.dec_norm_ppf(Decimal("1"))
    with pytest.raises(vp.CatBondValidationError):
        vp.dec_norm_ppf(Decimal("1.1"))


# ===========================================================================
# 3. American Option Rejection & Quote Validation (6 tests)
# ===========================================================================
@pytest.mark.parametrize("bad_style", ["AMERICAN", "american", "BERMUDAN", "", "UNKNOWN"])
def test_american_option_rejected_in_bs_and_leg_quote(bad_style: str):
    T = Decimal("7") / Decimal("365")
    with pytest.raises(vp.AmericanOptionRejectedError) as e1:
        vp.bs_european_price(Decimal("60000"), Decimal("60000"), Decimal("0.6"), T, "C", exercise_style=bad_style)
    assert e1.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"

    with pytest.raises(vp.AmericanOptionRejectedError) as e2:
        vp.bs_european_delta(Decimal("60000"), Decimal("60000"), Decimal("0.6"), T, "P", exercise_style=bad_style)
    assert e2.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"

    with pytest.raises(vp.AmericanOptionRejectedError) as e3:
        vp.bs_strike_for_delta(Decimal("60000"), Decimal("0.12"), Decimal("0.6"), T, "P", exercise_style=bad_style)
    assert e3.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"

    with pytest.raises(vp.AmericanOptionRejectedError) as e4:
        vp.OptionLegQuote(option_type="P", strike=Decimal("55000"), bid=Decimal("100"), ask=Decimal("110"), exercise_style=bad_style)
    assert e4.value.code == "AMERICAN_OPTION_ASSIGNMENT_RISK"


def test_quote_rejects_crossed_bid_gt_ask_and_negative_prices():
    with pytest.raises(vp.CatBondValidationError) as e1:
        vp.OptionLegQuote(option_type="P", strike=Decimal("55000"), bid=Decimal("120"), ask=Decimal("110"))
    assert e1.value.code == "CROSSED_QUOTE"

    with pytest.raises(vp.CatBondValidationError) as e2:
        vp.OptionLegQuote(option_type="P", strike=Decimal("55000"), bid=Decimal("-1"), ask=Decimal("10"))
    assert e2.value.code == "NEGATIVE_VALUE"


def test_iron_condor_rejects_stale_and_future_quotes():
    qs = _make_deribit_quotes(quote_ts_ms=1_000_000)
    with pytest.raises(vp.CatBondValidationError) as e1:
        vp.price_iron_condor_from_quotes(
            underlying="BTC", spot=Decimal("60000"), tenor_days=7,
            as_of_ms=1_000_000 + 3_600_001, max_quote_age_ms=3_600_000, **qs,
        )
    assert e1.value.code == "STALE_OPTION_QUOTE"

    with pytest.raises(vp.CatBondValidationError) as e2:
        vp.price_iron_condor_from_quotes(
            underlying="BTC", spot=Decimal("60000"), tenor_days=7,
            as_of_ms=999_999, max_quote_age_ms=3_600_000, **qs,
        )
    assert e2.value.code == "FUTURE_QUOTE_TIMESTAMP"


def test_iron_condor_rejects_mixed_settlement_modes():
    qs = _make_deribit_quotes(settlement_mode="LINEAR_USDC")
    qs["long_call_wing"] = vp.OptionLegQuote(
        option_type="C", strike=Decimal("66000"), bid=Decimal("340"), ask=Decimal("390"),
        exercise_style="EUROPEAN", settlement_mode="INVERSE_COIN", quote_ts_ms=1_700_000_000_000,
    )
    with pytest.raises(vp.CatBondValidationError) as exc:
        vp.price_iron_condor_from_quotes(
            underlying="BTC", spot=Decimal("60000"), tenor_days=7,
            as_of_ms=1_700_000_000_000, **qs,
        )
    assert exc.value.code == "MIXED_SETTLEMENT_MODES"


def test_iron_condor_rejects_inverted_strikes():
    qs = _make_deribit_quotes(k_lp=Decimal("59000"), k_sp=Decimal("58000"))
    with pytest.raises(vp.CatBondValidationError) as exc:
        vp.price_iron_condor_from_quotes(
            underlying="BTC", spot=Decimal("60000"), tenor_days=7,
            as_of_ms=1_700_000_000_000, **qs,
        )
    assert exc.value.code == "INVALID_IRON_CONDOR_STRIKES"


def test_iron_condor_rejects_wrong_leg_option_type():
    qs = _make_deribit_quotes()
    qs["short_put"] = vp.OptionLegQuote(
        option_type="C", strike=Decimal("58000"), bid=Decimal("1100"), ask=Decimal("1160"),
        quote_ts_ms=1_700_000_000_000,
    )
    with pytest.raises(vp.CatBondValidationError) as exc:
        vp.price_iron_condor_from_quotes(
            underlying="BTC", spot=Decimal("60000"), tenor_days=7,
            as_of_ms=1_700_000_000_000, **qs,
        )
    assert exc.value.code == "WRONG_LEG_OPTION_TYPE"


# ===========================================================================
# 4. Deribit Linear/Inverse Fee & 4-Leg Bid/Ask Spread Model (8 tests)
# ===========================================================================
def test_deribit_open_fee_underlying_rate_vs_premium_cap():
    S = Decimal("60000")
    # Expensive ATM option: 3 bp * 60000 = $18 < 12.5% * $2000 ($250) -> $18
    f_atm = vp.deribit_option_open_fee(Decimal("2000"), S)
    assert f_atm == Decimal("18")
    # Cheap OTM wing: 12.5% * $80 = $10 < $18 -> capped at $10!
    f_wing = vp.deribit_option_open_fee(Decimal("80"), S)
    assert f_wing == Decimal("10")


def test_deribit_delivery_fee_otm_zero_and_itm_capped():
    ST = Decimal("60000")
    assert vp.deribit_option_delivery_fee(Decimal("0"), ST) == Decimal("0")
    # Deep ITM: 1.5 bp * 60000 = $9 < 12.5% * $1000 ($125) -> $9
    assert vp.deribit_option_delivery_fee(Decimal("1000"), ST) == Decimal("9")
    # Barely ITM: 12.5% * $40 = $5 < $9 -> capped at $5
    assert vp.deribit_option_delivery_fee(Decimal("40"), ST) == Decimal("5")


def test_deribit_fees_scale_with_cost_mult():
    S = Decimal("60000")
    f1 = vp.deribit_option_open_fee(Decimal("2000"), S, cost_mult=Decimal("1"))
    f2 = vp.deribit_option_open_fee(Decimal("2000"), S, cost_mult=Decimal("2"))
    assert f2 == f1 * Decimal("2")


def test_iron_condor_four_leg_spread_no_mid_fills():
    qs = _make_deribit_quotes()
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7,
        as_of_ms=1_700_000_000_000, **qs,
    )
    assert ic.accepted is True
    # Mid net credit before fees = (1130 + 1150) - (385 + 365) = 1530
    mid_credit = (qs["short_put"].mid + qs["short_call"].mid) - (qs["long_put_wing"].mid + qs["long_call_wing"].mid)
    exec_credit_pre_fee = ic.gross_short_credit_usd - ic.wing_hedge_cost_usd
    # Exact 4-leg half-spread cost = 30 + 30 + 25 + 25 = 110
    assert ic.four_leg_half_spread_usd == Decimal("110")
    assert mid_credit - exec_credit_pre_fee == ic.four_leg_half_spread_usd
    # All 4 legs > $144 premium -> 4 * $18 = $72 opening fees
    assert ic.total_open_fee_usd == Decimal("72")
    assert ic.net_credit_usd == exec_credit_pre_fee - ic.total_open_fee_usd


def test_iron_condor_rejects_non_positive_net_credit():
    qs = _make_deribit_quotes(
        sp_bid=Decimal("300"), sp_ask=Decimal("340"),
        sc_bid=Decimal("300"), sc_ask=Decimal("340"),
        lp_bid=Decimal("320"), lp_ask=Decimal("350"),
        lc_bid=Decimal("320"), lc_ask=Decimal("350"),
    )
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7,
        as_of_ms=1_700_000_000_000, **qs,
    )
    assert ic.accepted is False
    assert ic.rejection_code == "NON_POSITIVE_NET_CREDIT"
    assert ic.effective_notional_scale == Decimal("0")


def test_linear_usdc_vs_inverse_coin_settlement():
    qs_lin = _make_deribit_quotes(settlement_mode="LINEAR_USDC")
    qs_inv = _make_deribit_quotes(settlement_mode="INVERSE_COIN")
    ic_lin = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000, **qs_lin,
    )
    ic_inv = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000, **qs_inv,
    )
    st_px = Decimal("60500")
    res_lin = vp.settle_iron_condor(ic_lin, st_px)
    res_inv = vp.settle_iron_condor(ic_inv, st_px)
    assert res_lin.coin_payoff_units is None
    assert res_inv.coin_payoff_units is not None
    assert abs(res_inv.coin_payoff_units * st_px - res_inv.net_pnl_usd) < Decimal("1e-18")
    assert res_lin.net_pnl_usd == res_inv.net_pnl_usd


def test_rejected_structure_settles_to_zero():
    qs = _make_deribit_quotes(
        sp_bid=Decimal("200"), sp_ask=Decimal("230"),
        sc_bid=Decimal("200"), sc_ask=Decimal("230"),
        lp_bid=Decimal("260"), lp_ask=Decimal("300"),
        lc_bid=Decimal("260"), lc_ask=Decimal("300"),
    )
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000, **qs,
    )
    res = vp.settle_iron_condor(ic, Decimal("10000"))
    assert res.net_pnl_usd == Decimal("0")
    assert res.within_max_loss_cap is True


def test_iron_condor_profit_zone_keeps_full_net_credit():
    qs = _make_deribit_quotes()
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000, **qs,
    )
    res = vp.settle_iron_condor(ic, Decimal("60000"))
    assert res.gross_payoff_usd == Decimal("0")
    assert res.delivery_fee_usd == Decimal("0")
    assert res.net_pnl_usd == ic.net_credit_usd
    assert res.within_max_loss_cap is True


# ===========================================================================
# 5. Wing-Hedged Max Single-Expiry Loss Cap Verification (8 tests)
# ===========================================================================
@pytest.mark.parametrize(
    "expiry_spot",
    [
        Decimal("0"),
        Decimal("100"),
        Decimal("15000"),
        Decimal("45000"),
        Decimal("54000"),
        Decimal("56000"),
        Decimal("60000"),
        Decimal("64000"),
        Decimal("66000"),
        Decimal("90000"),
        Decimal("180000"),
        Decimal("1000000"),
    ],
)
def test_wing_hedged_max_single_expiry_loss_cap_holds_for_all_spots(expiry_spot: Decimal):
    qs = _make_deribit_quotes()
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000, **qs,
    )
    res = vp.settle_iron_condor(ic, expiry_spot)
    assert res.within_max_loss_cap is True
    assert res.gross_payoff_usd <= ic.max_wing_width
    assert -res.net_pnl_usd <= ic.max_single_expiry_loss_usd + Decimal("1e-18")


def test_wing_hedge_saves_massive_tail_on_crash_and_meltup():
    cfg = vp.CatBondConfig(name="test_ic", short_delta=Decimal("0.35"), wing_delta=Decimal("0.12"))
    ic = vp.build_proxy_iron_condor(underlying="BTC", spot=Decimal("60000"), iv_pct=Decimal("60"), as_of_ms=0, config=cfg)
    assert ic.accepted is True

    crash = vp.settle_iron_condor(ic, Decimal("30000"))  # -50% crash
    assert crash.wing_hedge_saved_usd > Decimal("20000")
    assert crash.within_max_loss_cap is True

    rally = vp.settle_iron_condor(ic, Decimal("110000"))  # +83% melt-up
    assert rally.wing_hedge_saved_usd > Decimal("40000")
    assert rally.within_max_loss_cap is True


def test_iron_butterfly_atm_short_delta_respects_max_loss_cap():
    cfg = vp.CatBondConfig(name="test_ib", short_delta=Decimal("0.50"), wing_delta=Decimal("0.12"))
    ib = vp.build_proxy_iron_condor(underlying="BTC", spot=Decimal("60000"), iv_pct=Decimal("60"), as_of_ms=0, config=cfg)
    assert ib.short_put.strike == ib.short_call.strike == Decimal("60000")
    for st_px in (Decimal("5000"), Decimal("60000"), Decimal("200000")):
        res = vp.settle_iron_condor(ib, st_px)
        assert res.within_max_loss_cap is True


def test_hard_single_tranche_loss_cap_scales_down_wide_wings():
    qs = _make_deribit_quotes(k_lp=Decimal("30000"), k_sp=Decimal("58000"), k_sc=Decimal("62000"), k_lc=Decimal("90000"))
    ic = vp.price_iron_condor_from_quotes(
        underlying="BTC", spot=Decimal("60000"), tenor_days=7, as_of_ms=1_700_000_000_000,
        vol_target_scale=Decimal("0.50"), max_single_tranche_loss_frac=Decimal("0.005"),
        n_tranches=7, n_coins=2, **qs,
    )
    assert ic.accepted is True
    assert ic.effective_notional_scale < Decimal("0.50")
    # Worst-case scaled tranche loss must be <= 0.5% of equity
    worst = vp.settle_iron_condor(ic, Decimal("1000"), n_tranches=7, n_coins=2)
    assert -worst.scaled_tranche_return <= Decimal("0.005") + Decimal("1e-12")


def test_catbond_config_rejects_unsafe_wing_deltas_and_conflicts():
    with pytest.raises(vp.CatBondValidationError) as e1:
        vp.CatBondConfig(name="bad1", wing_delta=Decimal("0.02"))
    assert e1.value.code == "WING_DELTA_OUT_OF_BAND"

    with pytest.raises(vp.CatBondValidationError) as e2:
        vp.CatBondConfig(name="bad2", wing_delta=Decimal("0.25"))
    assert e2.value.code == "WING_DELTA_OUT_OF_BAND"

    with pytest.raises(vp.CatBondValidationError) as e3:
        vp.CatBondConfig(name="bad3", short_delta=Decimal("0.12"), wing_delta=Decimal("0.12"))
    assert e3.value.code == "WING_DELTA_NOT_OTM"

    with pytest.raises(vp.CatBondValidationError) as e4:
        vp.CatBondConfig(name="bad4", use_wing_hedge=True, use_legacy_put_only_118=True)
    assert e4.value.code == "CONFLICTING_STRUCTURE"


def test_wing_hedged_book_crushes_unhedged_tail_drawdown_on_sample():
    ds = vp.build_offline_sample_dataset(n_days=320)
    rep = vp.run_comparative_catbond_study(
        dates=ds["dates"],
        spot_by_coin=ds["spot_by_coin"],
        iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"],
        box_stress_bp=ds["box_stress_bp"],
        eval_start=ds["eval_start"],
        eval_end=ds["eval_end"],
    )
    dd_unhedged = Decimal(rep["variants"]["UNHEDGED_STRADDLE_1X"]["metrics"]["max_dd_pct"])
    dd_catbond = Decimal(rep["variants"]["CATBOND_WING_HEDGED_REGIME_GATED"]["metrics"]["max_dd_pct"])
    wday_unhedged = Decimal(rep["variants"]["UNHEDGED_STRADDLE_1X"]["metrics"]["worst_day_pct"])
    wday_catbond = Decimal(rep["variants"]["CATBOND_WING_HEDGED_REGIME_GATED"]["metrics"]["worst_day_pct"])
    assert dd_catbond < dd_unhedged * Decimal("0.25")
    assert wday_catbond > wday_unhedged
    assert rep["variants"]["CATBOND_WING_HEDGED_REGIME_GATED"]["wing_cap_violations"] == 0


# ===========================================================================
# 6. Calm-Uptrend + Box-Spread Stress Regime Gate (8 tests)
# ===========================================================================
def test_regime_gate_warmup_fails_closed():
    dates = _make_dates(30)
    btc = {d: Decimal("50000") + Decimal(i * 100) for i, d in enumerate(dates)}
    box = {d: Decimal("35") for d in dates}
    reg = vp.evaluate_calm_uptrend_regime_series(dates, btc, box, ma_window=20, slope_lag=5)
    for d in dates[:24]:
        assert reg[d].allow_new_tranche is False
        assert "MA200_WARMUP" in (reg[d].block_reason or "")
    # Day index 24 has 25 closes (ma available at index 19..24, slope available at index 19+5=24)
    assert reg[dates[24]].allow_new_tranche is True


def test_regime_gate_blocks_btc_below_ma200():
    dates = _make_dates(40)
    btc = {d: Decimal("50000") + Decimal(i * 200) for i, d in enumerate(dates)}
    btc[dates[-1]] = Decimal("40000")  # Crashes below MA
    box = {d: Decimal("30") for d in dates}
    reg = vp.evaluate_calm_uptrend_regime_series(dates, btc, box, ma_window=20, slope_lag=5)
    assert reg[dates[-1]].btc_above_ma200 is False
    assert reg[dates[-1]].allow_new_tranche is False
    assert "BTC_BELOW_MA200" in (reg[dates[-1]].block_reason or "")


def test_regime_gate_blocks_falling_ma200_even_if_spot_bounces_above():
    dates = _make_dates(45)
    btc = {d: Decimal("80000") - Decimal(i * 500) for i, d in enumerate(dates)}
    btc[dates[-1]] = Decimal("75000")  # Spot bounces above declining MA
    box = {d: Decimal("30") for d in dates}
    reg = vp.evaluate_calm_uptrend_regime_series(dates, btc, box, ma_window=20, slope_lag=5)
    assert reg[dates[-1]].btc_above_ma200 is True
    assert reg[dates[-1]].ma200_rising is False
    assert reg[dates[-1]].allow_new_tranche is False
    assert "MA200_NOT_RISING" in (reg[dates[-1]].block_reason or "")


def test_regime_gate_blocks_box_stress_at_or_above_100bp():
    dates = _make_dates(35)
    btc = {d: Decimal("50000") + Decimal(i * 200) for i, d in enumerate(dates)}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    box[dates[30]] = Decimal("99.99")
    box[dates[31]] = Decimal("100")
    box[dates[32]] = Decimal("135")
    reg = vp.evaluate_calm_uptrend_regime_series(dates, btc, box, ma_window=20, slope_lag=5)
    assert reg[dates[30]].allow_new_tranche is True
    assert reg[dates[31]].allow_new_tranche is False
    assert "BOX_STRESS_GE_THRESHOLD" in (reg[dates[31]].block_reason or "")
    assert reg[dates[32]].allow_new_tranche is False


def test_regime_gate_missing_box_stress_fails_closed():
    dates = _make_dates(30)
    btc = {d: Decimal("50000") + Decimal(i * 200) for i, d in enumerate(dates)}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    box[dates[-1]] = None
    reg = vp.evaluate_calm_uptrend_regime_series(dates, btc, box, ma_window=20, slope_lag=5)
    assert reg[dates[-1]].allow_new_tranche is False
    assert "MISSING_BOX_STRESS_FAIL_CLOSED" in (reg[dates[-1]].block_reason or "")


def test_regime_gate_rejects_float_and_nan():
    dates = _make_dates(5)
    btc_bad = {d: 50000.0 for d in dates}
    box = {d: Decimal("35") for d in dates}
    with pytest.raises(vp.CatBondValidationError):
        vp.evaluate_calm_uptrend_regime_series(dates, btc_bad, box, ma_window=3, slope_lag=1)  # type: ignore[arg-type]

    btc_ok = {d: Decimal("50000") for d in dates}
    box_nan = {d: Decimal("NaN") for d in dates}
    with pytest.raises(vp.CatBondValidationError):
        vp.evaluate_calm_uptrend_regime_series(dates, btc_ok, box_nan, ma_window=3, slope_lag=1)


def test_causal_realized_vol_constant_price_and_lookahead():
    dates = _make_dates(50)
    flat = {d: Decimal("50000") for d in dates}
    rv = vp.compute_causal_realized_vol_series(dates, flat, window=10)
    assert rv[dates[5]] is None
    assert rv[dates[25]] == Decimal("0")

    # Mutating after day 30 must not change RV at day 30
    moving = {d: Decimal("50000") * (Decimal("1.01") if i % 2 == 0 else Decimal("0.99")) for i, d in enumerate(dates)}
    rv1 = vp.compute_causal_realized_vol_series(dates, moving, window=10)
    mut = dict(moving)
    for d in dates[31:]:
        mut[d] = Decimal("120000")
    rv2 = vp.compute_causal_realized_vol_series(dates, mut, window=10)
    assert rv1[dates[30]] == rv2[dates[30]]


def test_causal_vol_stress_proxy_spikes_above_100bp_on_crash():
    dates = _make_dates(20)
    btc = {d: Decimal("60000") for d in dates}
    iv: Dict[str, Optional[Decimal]] = {d: Decimal("55") for d in dates}
    btc[dates[15]] = Decimal("48000")  # -20% 7d crash
    iv[dates[15]] = Decimal("85")
    proxy = vp.compute_causal_vol_stress_proxy_bp(dates, btc, iv)
    assert proxy[dates[10]] == vp.NY_FED_BASELINE_BOX_STRESS_BP
    assert proxy[dates[15]] >= Decimal("100")


# ===========================================================================
# 7. Cat-Bond Causality (prefix_sha256), Determinism & CLI (6 tests)
# ===========================================================================
def test_catbond_prefix_sha256_causality_invariance():
    ds = vp.build_offline_sample_dataset(n_days=280)
    cfg = vp.CatBondConfig(name="causality_test")
    proof = vp.verify_catbond_causality(
        dates=ds["dates"],
        spot_by_coin=ds["spot_by_coin"],
        iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"],
        box_stress_bp=ds["box_stress_bp"],
        config=cfg,
        cutoff_date=ds["dates"][250],
    )
    assert proof["causality_invariant"] is True
    assert proof["future_days_mutated"] == 29
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_mutated_future"]
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_truncated_future"]


def test_catbond_prefix_sha256_is_sensitive_to_past_mutation():
    ds = vp.build_offline_sample_dataset(n_days=270)
    cfg = vp.CatBondConfig(name="sens_test")
    cutoff = ds["dates"][250]
    h1 = vp.compute_catbond_prefix_sha256(
        dates=ds["dates"], spot_by_coin=ds["spot_by_coin"], iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"], box_stress_bp=ds["box_stress_bp"],
        config=cfg, cutoff_date=cutoff,
    )
    mut_btc = dict(ds["btc_closes"])
    mut_btc[ds["dates"][240]] = mut_btc[ds["dates"][240]] * Decimal("0.5")
    h2 = vp.compute_catbond_prefix_sha256(
        dates=ds["dates"], spot_by_coin=ds["spot_by_coin"], iv_by_coin=ds["iv_by_coin"],
        btc_closes=mut_btc, box_stress_bp=ds["box_stress_bp"],
        config=cfg, cutoff_date=cutoff,
    )
    assert h1 != h2


def test_catbond_snapshot_sha256_deterministic():
    ds = vp.build_offline_sample_dataset(n_days=265)
    r1 = vp.run_comparative_catbond_study(
        dates=ds["dates"], spot_by_coin=ds["spot_by_coin"], iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"], box_stress_bp=ds["box_stress_bp"],
        eval_start=ds["eval_start"], eval_end=ds["eval_end"],
    )
    r2 = vp.run_comparative_catbond_study(
        dates=ds["dates"], spot_by_coin=ds["spot_by_coin"], iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"], box_stress_bp=ds["box_stress_bp"],
        eval_start=ds["eval_start"], eval_end=ds["eval_end"],
    )
    assert len(r1["snapshot_sha256"]) == 64
    assert r1["snapshot_sha256"] == r2["snapshot_sha256"]


def test_catbond_cli_offline_sample_json(capsys: pytest.CaptureFixture[str]):
    rc = vp.main(["--offline-sample", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == vp.SCHEMA
    assert out["paper_shadow_only"] is True
    assert out["live_order_capable"] is False
    assert out["data_source"] == vp.DATA_SOURCE_PROXY
    assert out["eval_period"]["holdout_locked"] is True
    assert out["causality_proof"]["causality_invariant"] is True
    assert "CATBOND_WING_HEDGED_REGIME_GATED" in out["variants"]
    assert "UNHEDGED_STRADDLE_1X" in out["variants"]


def test_catbond_cli_writes_out_file(tmp_path: Path):
    out_fp = tmp_path / "catbond.json"
    rc = vp.main(["--offline-sample", "--out", str(out_fp)])
    assert rc == 0
    data = json.loads(out_fp.read_text(encoding="utf-8"))
    assert data["schema"] == vp.SCHEMA


def test_catbond_all_variants_report_registry_trials():
    ds = vp.build_offline_sample_dataset(n_days=260)
    rep = vp.run_comparative_catbond_study(
        dates=ds["dates"], spot_by_coin=ds["spot_by_coin"], iv_by_coin=ds["iv_by_coin"],
        btc_closes=ds["btc_closes"], box_stress_bp=ds["box_stress_bp"],
        eval_start=ds["eval_start"], eval_end=ds["eval_end"],
    )
    assert rep["registry_trials"] == int(REGISTRY_TRIALS)
    for v in rep["variants"].values():
        assert v["metrics"]["registry_trials"] == int(REGISTRY_TRIALS)


# ===========================================================================
# 8. Stop/Throttle Validation, Causal ATR(20), MA200 & Stop Triggers (12 tests)
# ===========================================================================
def test_ohlc_bar_rejects_invalid_types_and_ordering():
    with pytest.raises(st.StopThrottleValidationError) as e1:
        st.OHLCBar(open=100.0, high=110, low=90, close=105)  # type: ignore[arg-type]
    assert e1.value.code == "RAW_FLOAT_REJECTED"

    with pytest.raises(st.StopThrottleValidationError):
        st.OHLCBar(open=Decimal("NaN"), high=Decimal("110"), low=Decimal("90"), close=Decimal("105"))

    with pytest.raises(st.StopThrottleValidationError):
        st.OHLCBar(open=Decimal("100"), high=Decimal("95"), low=Decimal("90"), close=Decimal("92"))

    with pytest.raises(st.StopThrottleValidationError):
        st.OHLCBar(open=Decimal("100"), high=Decimal("110"), low=Decimal("105"), close=Decimal("108"))

    with pytest.raises(st.StopThrottleValidationError):
        st.OHLCBar(open=Decimal("100"), high=Decimal("100"), low=Decimal("110"), close=Decimal("100"))

    with pytest.raises(st.StopThrottleValidationError):
        st.OHLCBar(open=Decimal("0"), high=Decimal("10"), low=Decimal("0"), close=Decimal("5"))


def test_policy_spec_rejects_leverage_amplification_and_bad_modes():
    with pytest.raises(st.StopThrottleValidationError) as e1:
        st.PolicySpec(policy_id="bad", throttle_mode="REGIME_GATE", stop_mode="ATR_MULT", regime_stress_mult=Decimal("1.5"))
    assert e1.value.code == "THROTTLE_MULT_GT_ONE"

    with pytest.raises(st.StopThrottleValidationError):
        st.PolicySpec(policy_id="bad2", throttle_mode="UNKNOWN", stop_mode="ATR_MULT")

    with pytest.raises(st.StopThrottleValidationError):
        st.PolicySpec(policy_id="bad3", throttle_mode="NONE", stop_mode="UNKNOWN")


def test_causal_atr_exact_true_range_with_gaps():
    dates = _make_dates(5)
    bars = {
        dates[0]: st.OHLCBar(open=Decimal("100"), high=Decimal("105"), low=Decimal("95"), close=Decimal("100")),   # TR = 10
        dates[1]: st.OHLCBar(open=Decimal("112"), high=Decimal("115"), low=Decimal("110"), close=Decimal("112")),  # gap up: TR = |115 - 100| = 15
        dates[2]: st.OHLCBar(open=Decimal("100"), high=Decimal("102"), low=Decimal("98"), close=Decimal("100")),   # gap down: TR = |98 - 112| = 14
        dates[3]: st.OHLCBar(open=Decimal("100"), high=Decimal("106"), low=Decimal("99"), close=Decimal("100")),   # TR = 7
        dates[4]: st.OHLCBar(open=Decimal("100"), high=Decimal("104"), low=Decimal("96"), close=Decimal("100")),   # TR = 8
    }
    atr_pct = st.compute_causal_atr_pct_series(dates, bars, window=3)
    assert atr_pct[dates[0]] is None
    assert atr_pct[dates[1]] is None
    # Day 2: mean(10, 15, 14) = 39/3 = 13 -> 13 / 100 = 0.13
    assert atr_pct[dates[2]] == Decimal("0.13")
    # Day 3: mean(15, 14, 7) = 36/3 = 12 -> 12 / 100 = 0.12
    assert atr_pct[dates[3]] == Decimal("0.12")
    # Day 4: mean(14, 7, 8) = 29/3 -> / 100
    assert abs((atr_pct[dates[4]] or Decimal("0")) - Decimal("29") / Decimal("300")) < Decimal("1e-20")


def test_stop_fill_long_normal_and_gap_down():
    prev = Decimal("100")
    bar_norm = st.OHLCBar(open=Decimal("98"), high=Decimal("101"), low=Decimal("88"), close=Decimal("97"))
    mv = st.evaluate_stop_fill(Decimal("0.5"), prev, bar_norm, Decimal("0.10"))
    assert mv == Decimal("-0.10")

    bar_gap = st.OHLCBar(open=Decimal("82"), high=Decimal("90"), low=Decimal("80"), close=Decimal("88"))
    mv_gap = st.evaluate_stop_fill(Decimal("0.5"), prev, bar_gap, Decimal("0.10"))
    assert mv_gap == Decimal("-0.18")  # Filled at worse open (82/100 - 1 = -0.18)


def test_stop_fill_short_normal_and_gap_up():
    prev = Decimal("100")
    bar_norm = st.OHLCBar(open=Decimal("102"), high=Decimal("112"), low=Decimal("99"), close=Decimal("101"))
    mv = st.evaluate_stop_fill(Decimal("-0.5"), prev, bar_norm, Decimal("0.10"))
    assert mv == Decimal("0.10")

    bar_gap = st.OHLCBar(open=Decimal("116"), high=Decimal("120"), low=Decimal("114"), close=Decimal("115"))
    mv_gap = st.evaluate_stop_fill(Decimal("-0.5"), prev, bar_gap, Decimal("0.10"))
    assert mv_gap == Decimal("0.16")


def test_stop_fill_no_trigger_and_zero_weight():
    prev = Decimal("100")
    bar = st.OHLCBar(open=Decimal("99"), high=Decimal("108"), low=Decimal("92"), close=Decimal("100"))
    assert st.evaluate_stop_fill(Decimal("0.5"), prev, bar, Decimal("0.10")) is None
    assert st.evaluate_stop_fill(Decimal("-0.5"), prev, bar, Decimal("0.10")) is None
    assert st.evaluate_stop_fill(Decimal("0"), prev, bar, Decimal("0.01")) is None


def test_throttle_legacy_dd_always_binds_below_peak():
    pol = st.default_policy_specs()[st.POLICY_LEGACY]
    m0, b0, _ = st.compute_throttle_multiplier(policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("60000"), btc_ma200=Decimal("50000"), box_stress_bp=Decimal("35"))
    assert m0 == Decimal("1") and b0 is False

    # Even tiny 0.25% DD binds!
    m1, b1, _ = st.compute_throttle_multiplier(policy=pol, equity_dd=Decimal("0.0025"), btc_close=Decimal("60000"), btc_ma200=Decimal("50000"), box_stress_bp=Decimal("35"))
    assert m1 == Decimal("0.99") and b1 is True

    # >= 25% DD floors cleanly at 0
    m2, b2, _ = st.compute_throttle_multiplier(policy=pol, equity_dd=Decimal("0.30"), btc_close=Decimal("60000"), btc_ma200=Decimal("50000"), box_stress_bp=Decimal("35"))
    assert m2 == Decimal("0") and b2 is True


def test_throttle_regime_gate_all_states_and_fail_closed():
    pol = st.default_policy_specs()[st.POLICY_ATR3X_REGIME]
    # Calm uptrend -> unthrottled 1.00
    m_calm, b_calm, _ = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0.12"), btc_close=Decimal("65000"), btc_ma200=Decimal("55000"), box_stress_bp=Decimal("40"),
    )
    assert m_calm == Decimal("1.00") and b_calm is False

    # BTC < MA200 only -> 0.50
    m_bear, b_bear, r_bear = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("50000"), btc_ma200=Decimal("55000"), box_stress_bp=Decimal("40"),
    )
    assert m_bear == Decimal("0.50") and b_bear is True and r_bear == "BTC_BELOW_MA200"

    # Box stress >= 100 bp only -> 0.50
    m_box, b_box, r_box = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("65000"), btc_ma200=Decimal("55000"), box_stress_bp=Decimal("105"),
    )
    assert m_box == Decimal("0.50") and b_box is True and r_box == "BOX_STRESS_GE_100BP"

    # Both BTC < MA200 AND Box >= 100 bp -> crisis 0.25
    m_both, b_both, _ = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("50000"), btc_ma200=Decimal("55000"), box_stress_bp=Decimal("105"),
    )
    assert m_both == Decimal("0.25") and b_both is True

    # Box >= 130 bp crisis -> 0.25
    m_cr, b_cr, _ = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("65000"), btc_ma200=Decimal("55000"), box_stress_bp=Decimal("135"),
    )
    assert m_cr == Decimal("0.25") and b_cr is True

    # Missing box stress -> fail-closed 0.50
    m_miss, b_miss, r_miss = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0"), btc_close=Decimal("65000"), btc_ma200=Decimal("55000"), box_stress_bp=None,
    )
    assert m_miss == Decimal("0.50") and b_miss is True and r_miss == "MISSING_BOX_STRESS_FAIL_CLOSED"


def test_throttle_control_none_never_binds():
    pol = st.default_policy_specs()[st.POLICY_CONTROL_NO_THROTTLE]
    m, b, _ = st.compute_throttle_multiplier(
        policy=pol, equity_dd=Decimal("0.40"), btc_close=Decimal("20000"), btc_ma200=Decimal("60000"), box_stress_bp=Decimal("200"),
    )
    assert m == Decimal("1.00") and b is False


def test_whipsaw_vs_genuine_stop_classification():
    dates = _make_dates(4)
    # Day 1 enters long 1.0 at close=100; Day 2 drops to 88 (-12%) and RECOVERS to close=102 -> WHIPSAW!
    bars_whip = {
        "BTCUSDT": {
            dates[0]: st.OHLCBar(open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100")),
            dates[1]: st.OHLCBar(open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100")),
            dates[2]: st.OHLCBar(open=Decimal("99"), high=Decimal("103"), low=Decimal("88"), close=Decimal("102")),
            dates[3]: st.OHLCBar(open=Decimal("102"), high=Decimal("103"), low=Decimal("101"), close=Decimal("102")),
        }
    }
    # Day 2 drops to 82 (-18%) and CLOSES at 82 -> genuine stop save, NOT whipsaw!
    bars_crash = {
        "BTCUSDT": {
            dates[0]: st.OHLCBar(open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100")),
            dates[1]: st.OHLCBar(open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100")),
            dates[2]: st.OHLCBar(open=Decimal("99"), high=Decimal("100"), low=Decimal("82"), close=Decimal("82")),
            dates[3]: st.OHLCBar(open=Decimal("82"), high=Decimal("83"), low=Decimal("81"), close=Decimal("82")),
        }
    }
    w = {d: {"BTCUSDT": Decimal("1.0")} for d in dates}
    btc = {d: Decimal("100") for d in dates}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    pol = st.default_policy_specs()[st.POLICY_LEGACY]

    r_whip = st.run_stop_throttle_policy(
        dates=dates, ohlc_by_asset=bars_whip, raw_target_weights=w, btc_closes=btc, box_stress_bp=box,
        policy=pol, eval_start=dates[1], atr_window=2, btc_ma_window=2,
    )
    r_crash = st.run_stop_throttle_policy(
        dates=dates, ohlc_by_asset=bars_crash, raw_target_weights=w, btc_closes=btc, box_stress_bp=box,
        policy=pol, eval_start=dates[1], atr_window=2, btc_ma_window=2,
    )
    assert r_whip["stop_fires"] == 1 and r_whip["stop_whipsaw_fires"] == 1
    assert Decimal(r_whip["stop_whipsaw_fee_drag_bps"]) > Decimal("0")
    assert r_crash["stop_fires"] == 1 and r_crash["stop_whipsaw_fires"] == 0
    assert Decimal(r_crash["stop_net_vs_hold_bps"]) > Decimal("0")


def test_stop_whipsaw_fee_drag_bps_exact_roundtrip():
    dates = _make_dates(3)
    bars = {
        "BTCUSDT": {
            dates[0]: st.OHLCBar(open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100")),
            dates[1]: st.OHLCBar(open=Decimal("99"), high=Decimal("102"), low=Decimal("85"), close=Decimal("101")),
            dates[2]: st.OHLCBar(open=Decimal("101"), high=Decimal("102"), low=Decimal("100"), close=Decimal("101")),
        }
    }
    w = {d: {"BTCUSDT": Decimal("1.0")} for d in dates}
    btc = {d: Decimal("100") for d in dates}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    pol = st.default_policy_specs()[st.POLICY_LEGACY]
    res = st.run_stop_throttle_policy(
        dates=dates, ohlc_by_asset=bars, raw_target_weights=w, btc_closes=btc, box_stress_bp=box,
        policy=pol, rebal_cost_bp_by_asset={"BTCUSDT": Decimal("6.5")}, stop_cost_bp=Decimal("10.5"),
        eval_start=dates[0], atr_window=2, btc_ma_window=2,
    )
    # 1.0 weight * (10.5 stop exit + 6.5 re-entry) = exact 17.00 bps
    assert res["stop_fires"] == 1
    assert res["stop_whipsaw_fee_drag_bps"] == "17.00"


def test_causal_ma_series_exact_and_no_lookahead():
    dates = _make_dates(6)
    closes = {d: Decimal(100 + i * 10) for i, d in enumerate(dates)}
    ma = st.compute_causal_ma_series(dates, closes, window=3)
    assert ma[dates[0]] is None and ma[dates[1]] is None
    assert ma[dates[2]] == Decimal("110")
    assert ma[dates[3]] == Decimal("120")


# ===========================================================================
# 9. Stop/Throttle 4-Regime Comparative Behavior, Causality & CLI (13 tests)
# ===========================================================================
def test_compare_all_four_regimes_contains_exact_policy_names():
    bk = _make_uptrend_book()
    rep = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"], funding_by_asset=bk["funding"],
        eval_start=bk["eval_start"], eval_end=bk["eval_end"], atr_window=10, btc_ma_window=20,
    )
    assert set(rep["regimes"].keys()) == set(st.ALL_POLICIES)
    assert st.POLICY_LEGACY in rep["regimes"]
    assert st.POLICY_ATR3X_REGIME in rep["regimes"]
    assert st.POLICY_ATR4X_REGIME in rep["regimes"]
    assert st.POLICY_CONTROL_NO_THROTTLE in rep["regimes"]


def test_uptrend_book_frees_regime_throttle_from_always_on_binding():
    bk = _make_uptrend_book(n_days=95, dip_day=26, alt_wick_pct=Decimal("0.115"))
    rep = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"], funding_by_asset=bk["funding"],
        eval_start=bk["eval_start"], eval_end=bk["eval_end"], atr_window=10, btc_ma_window=20,
    )
    leg = rep["regimes"][st.POLICY_LEGACY]
    r3 = rep["regimes"][st.POLICY_ATR3X_REGIME]
    r4 = rep["regimes"][st.POLICY_ATR4X_REGIME]

    # Legacy binds frequently after dip & whipsaws; regime gate stays 0% bound in calm BTC uptrend!
    assert Decimal(leg["throttle_binding_pct"]) > Decimal("40")
    assert Decimal(r3["throttle_binding_pct"]) == Decimal("0.00")
    assert Decimal(r4["throttle_binding_pct"]) == Decimal("0.00")
    # Wider ATR stops slash whipsaw stop churn dramatically
    assert leg["stop_fires"] >= 5
    assert r4["stop_fires"] < leg["stop_fires"]
    assert Decimal(r4["stop_whipsaw_fee_drag_bps"]) < Decimal(leg["stop_whipsaw_fee_drag_bps"])


def test_offline_sample_book_dramatic_churn_and_dd_improvement():
    ds = st.build_offline_sample_book()
    rep = st.compare_all_four_regimes(
        dates=ds["dates"], ohlc_by_asset=ds["ohlc_by_asset"], raw_target_weights=ds["raw_target_weights"],
        btc_closes=ds["btc_closes"], box_stress_bp=ds["box_stress_bp"], funding_by_asset=ds["funding_by_asset"],
        eval_start=ds["eval_start"], eval_end=ds["eval_end"],
    )
    leg = rep["regimes"][st.POLICY_LEGACY]
    r3 = rep["regimes"][st.POLICY_ATR3X_REGIME]
    r4 = rep["regimes"][st.POLICY_ATR4X_REGIME]
    ctl = rep["regimes"][st.POLICY_CONTROL_NO_THROTTLE]

    # Legacy throttle bound ~99%, heavy 10% stop whipsaw churn
    assert Decimal(leg["throttle_binding_pct"]) > Decimal("90")
    assert leg["stop_fires"] > 20
    # Wider ATR + regime throttle kills stop churn AND cuts MaxDD vs unthrottled control!
    assert r3["stop_fires"] < leg["stop_fires"]
    assert r4["stop_fires"] <= r3["stop_fires"]
    assert Decimal(r4["metrics"]["max_dd_pct"]) < Decimal(ctl["metrics"]["max_dd_pct"])
    assert Decimal(r4["metrics"]["sharpe"]) > Decimal(leg["metrics"]["sharpe"])
    assert Decimal(r4["metrics"]["calmar"]) > Decimal(leg["metrics"]["calmar"])


def test_atr_4x_never_fires_more_stops_than_atr_3x():
    bk = _make_uptrend_book(n_days=90, alt_wick_pct=Decimal("0.18"))
    rep = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"],
        eval_start=bk["eval_start"], eval_end=bk["eval_end"], atr_window=10, btc_ma_window=20,
    )
    assert rep["regimes"][st.POLICY_ATR4X_REGIME]["stop_fires"] <= rep["regimes"][st.POLICY_ATR3X_REGIME]["stop_fires"]


def test_regime_throttle_protects_max_dd_during_bear_stress_vs_unthrottled_control():
    dates = _make_dates(90)
    btc: Dict[str, Decimal] = {}
    bars: Dict[str, st.OHLCBar] = {}
    box: Dict[str, Optional[Decimal]] = {}
    weights: Dict[str, Dict[str, Decimal]] = {}
    p = Decimal("50000")
    for i, d in enumerate(dates):
        # Bull 0..39, Bear + Box Stress 40..75, Recovery 76..89
        if i < 40:
            r = Decimal("0.004")
            box[d] = Decimal("35")
        elif i < 76:
            r = Decimal("-0.015")
            box[d] = Decimal("120")
        else:
            r = Decimal("0.008")
            box[d] = Decimal("35")
        p1 = (p * (Decimal("1") + r)).quantize(Decimal("0.0001"))
        bars[d] = st.OHLCBar(open=p, high=max(p, p1), low=min(p, p1), close=p1)
        p = p1
        btc[d] = p
        weights[d] = {"BTCUSDT": Decimal("1.00")}

    rep = st.compare_all_four_regimes(
        dates=dates, ohlc_by_asset={"BTCUSDT": bars}, raw_target_weights=weights,
        btc_closes=btc, box_stress_bp=box, eval_start=dates[25], atr_window=10, btc_ma_window=20,
    )
    dd_regime = Decimal(rep["regimes"][st.POLICY_ATR4X_REGIME]["metrics"]["max_dd_pct"])
    dd_ctrl = Decimal(rep["regimes"][st.POLICY_CONTROL_NO_THROTTLE]["metrics"]["max_dd_pct"])
    assert dd_regime < dd_ctrl * Decimal("0.60")


def test_single_series_adapter_runs_all_four_regimes():
    dates = _make_dates(70)
    rets = {d: (Decimal("-0.03") if i == 30 else Decimal("0.003")) for i, d in enumerate(dates)}
    low_d = {d: (Decimal("0.11") if i % 8 == 0 else Decimal("0.02")) for i, d in enumerate(dates)}
    hi_s = {d: Decimal("0.02") for d in dates}
    btc = {d: Decimal("50000") + Decimal(i * 150) for i, d in enumerate(dates)}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    exp = {d: Decimal("1.0") for d in dates}

    rep = st.evaluate_single_series_policies(
        dates=dates, returns=rets, intraday_low_draw_pct=low_d, intraday_high_spike_pct=hi_s,
        btc_closes=btc, box_stress_bp=box, target_exposure=exp,
        eval_start=dates[22], atr_window=10, btc_ma_window=20,
    )
    assert set(rep["regimes"].keys()) == set(st.ALL_POLICIES)
    assert rep["causality_proof"]["causality_invariant"] is True
    assert rep["regimes"][st.POLICY_LEGACY]["stop_fires"] > rep["regimes"][st.POLICY_ATR4X_REGIME]["stop_fires"]


def test_single_series_adapter_rejects_bad_inputs():
    dates = _make_dates(5)
    rets = {d: Decimal("0.01") for d in dates}
    low_d = {d: Decimal("1.0") for d in dates}  # >= 1 invalid
    hi_s = {d: Decimal("0.01") for d in dates}
    btc = {d: Decimal("50000") for d in dates}
    box: Dict[str, Optional[Decimal]] = {d: Decimal("35") for d in dates}
    exp = {d: Decimal("1.0") for d in dates}
    with pytest.raises(st.StopThrottleValidationError) as exc:
        st.evaluate_single_series_policies(
            dates=dates, returns=rets, intraday_low_draw_pct=low_d, intraday_high_spike_pct=hi_s,
            btc_closes=btc, box_stress_bp=box, target_exposure=exp, atr_window=2, btc_ma_window=2,
        )
    assert exc.value.code == "INVALID_LOW_DRAW"


def test_causal_carry_trend_weights_respect_caps_and_causality():
    dates = _make_dates(90)
    assets = ("A", "B", "C", "D", "E", "F")
    ohlc: Dict[str, Dict[str, st.OHLCBar]] = {a: {} for a in assets}
    fund: Dict[str, Dict[str, Decimal]] = {a: {} for a in assets}
    for j, a in enumerate(assets):
        p = Decimal("100")
        for i, d in enumerate(dates):
            r = Decimal("0.004") if ((i + j) % 2 == 0) else Decimal("-0.002")
            p1 = (p * (Decimal("1") + r)).quantize(Decimal("0.0001"))
            ohlc[a][d] = st.OHLCBar(open=p, high=max(p, p1) * Decimal("1.01"), low=min(p, p1) * Decimal("0.99"), close=p1)
            fund[a][d] = Decimal(str((j - 2.5) * 0.0003))
            p = p1

    w1 = st.build_causal_carry_trend_weights(dates=dates, ohlc_by_asset=ohlc, funding_by_asset=fund)
    # Check caps on every day
    for d, wm in w1.items():
        gross = sum((abs(v) for v in wm.values()), Decimal("0"))
        assert gross <= Decimal("2.00") + Decimal("1e-12")
        for v in wm.values():
            assert abs(v) <= Decimal("0.20") + Decimal("1e-12")

    # Mutate all data strictly after day 65 -> weights <= day 65 must be identical
    ohlc_mut = {a: dict(m) for a, m in ohlc.items()}
    fund_mut = {a: dict(m) for a, m in fund.items()}
    for d in dates[66:]:
        for a in assets:
            b = ohlc_mut[a][d]
            ohlc_mut[a][d] = st.OHLCBar(open=b.open * Decimal("3"), high=b.high * Decimal("3"), low=b.low * Decimal("3"), close=b.close * Decimal("3"))
            fund_mut[a][d] = -fund_mut[a][d] * Decimal("5")
    w2 = st.build_causal_carry_trend_weights(dates=dates, ohlc_by_asset=ohlc_mut, funding_by_asset=fund_mut)
    for d in dates[:66]:
        assert w1[d] == w2[d]


def test_stop_throttle_prefix_sha256_causality_invariance():
    bk = _make_uptrend_book(n_days=80)
    proof = st.verify_stop_throttle_causality(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"],
        funding_by_asset=bk["funding"], cutoff_date=bk["dates"][55],
        eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    assert proof["causality_invariant"] is True
    assert proof["future_days_mutated"] == 24
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_mutated_future"]
    assert proof["prefix_sha256_original"] == proof["prefix_sha256_truncated_future"]


def test_stop_throttle_prefix_sha256_sensitive_to_past_change():
    bk = _make_uptrend_book(n_days=75)
    cutoff = bk["dates"][55]
    h1 = st.compute_stop_throttle_prefix_sha256(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"],
        cutoff_date=cutoff, eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    mut_box = dict(bk["box_bp"])
    mut_box[bk["dates"][45]] = Decimal("150")
    h2 = st.compute_stop_throttle_prefix_sha256(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=mut_box,
        cutoff_date=cutoff, eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    assert h1 != h2


def test_stop_throttle_snapshot_sha256_deterministic_and_sensitive():
    bk = _make_uptrend_book(n_days=70)
    r1 = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"],
        eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    r2 = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=bk["box_bp"],
        eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    assert len(r1["snapshot_sha256"]) == 64
    assert r1["snapshot_sha256"] == r2["snapshot_sha256"]

    mut_box = dict(bk["box_bp"])
    mut_box[bk["dates"][40]] = Decimal("140")
    r3 = st.compare_all_four_regimes(
        dates=bk["dates"], ohlc_by_asset=bk["ohlc"], raw_target_weights=bk["weights"],
        btc_closes=bk["btc_closes"], box_stress_bp=mut_box,
        eval_start=bk["eval_start"], atr_window=10, btc_ma_window=20,
    )
    assert r3["snapshot_sha256"] != r1["snapshot_sha256"]


def test_stop_throttle_cli_offline_sample_json_and_out_file(capsys: pytest.CaptureFixture[str], tmp_path: Path):
    out_fp = tmp_path / "stop_throttle.json"
    rc = st.main(["--offline-sample", "--json", "--out", str(out_fp)])
    assert rc == 0
    stdout_obj = json.loads(capsys.readouterr().out)
    file_obj = json.loads(out_fp.read_text(encoding="utf-8"))
    assert stdout_obj == file_obj
    assert stdout_obj["schema"] == st.SCHEMA
    assert stdout_obj["paper_shadow_only"] is True
    assert stdout_obj["live_order_capable"] is False
    assert stdout_obj["eval_period"]["holdout_locked"] is True
    assert stdout_obj["causality_proof"]["causality_invariant"] is True
    assert stdout_obj["registry_trials"] == int(REGISTRY_TRIALS)
    for pid in st.ALL_POLICIES:
        assert stdout_obj["regimes"][pid]["metrics"]["registry_trials"] == int(REGISTRY_TRIALS)


def test_stop_throttle_causal_btc_stress_proxy():
    dates = _make_dates(30)
    btc = {d: Decimal("60000") for d in dates}
    btc[dates[25]] = Decimal("49000")  # > 18% 7d drop
    proxy = st.compute_causal_btc_stress_proxy_bp(dates, btc)
    assert proxy[dates[10]] == st.NY_FED_BASELINE_BOX_STRESS_BP
    assert proxy[dates[25]] >= Decimal("100")
