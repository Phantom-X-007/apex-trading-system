"""Offline deterministic unit & property tests for Multi-Horizon Cross-Venue Basis,
Quarterly Futures Term-Structure & Funding Cash-and-Carry Optimizer.

Covers every requirement in docs/pending/STRAT_BASIS_TERM_STRUCTURE.md and docs/GROUND_TRUTH.md (§0, §1, §4, §5, §6):
  - MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling Test (bit-for-bit equality <= t0)
  - Exact funding annualization for 1h (8760), 4h (2190), and 8h (1095) intervals + strict validation
  - Exact futures basis annualization + calendar-spread forward rate identities & regime tagging
  - Calendar-spread roll optimizer (expiry roll window, hold-to-expiry, opportunistic roll, close unprofitable)
  - Strict round-trip entry hurdle rejecting thin basis opportunities & exact ROE = net_yield / (1 + margin_req)
  - Hysteresis anti-whipsaw protection when basis hovers around entry threshold
  - Mark-to-market basis-widening & short-leg margin drawdown tracker (warn / deleverage / liquidation)
  - Exact per-asset, per-venue (including cross-venue spot_venue), and gross cap enforcement
  - Strict JSON-safety (`json.dumps(..., allow_nan=False)`) across all outputs & edge cases
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex.strategies import basis_term_structure as bts


# ---------------------------------------------------------------------------
# Helpers for synthetic deterministic multi-asset / multi-venue panels
# ---------------------------------------------------------------------------


def _make_multi_venue_panel(n_bars: int = 60, seed: int = 42) -> pd.DataFrame:
    """Build a deterministic multi-asset, multi-venue futures + perp panel."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2026-01-01", periods=n_bars, freq="D")

    specs = [
        ("BTC", "binance", "future", "2026Q2", 100_000.0, 90.0, None),
        ("BTC", "deribit", "future", "2026Q2", 100_000.0, 90.0, None),
        ("BTC", "hyperliquid", "perp", "PERP", 100_000.0, None, 1),
        ("ETH", "okx", "future", "2026Q2", 3_500.0, 90.0, None),
        ("ETH", "bybit", "perp", "PERP", 3_500.0, None, 8),
        ("SOL", "intafaced", "perp", "PERP", 200.0, None, 1),
    ]

    rows = []
    spot_paths = {}
    for asset, _, _, _, s0, _, _ in specs:
        if asset not in spot_paths:
            rets = rng.normal(0.0005, 0.012, size=n_bars)
            spot_paths[asset] = s0 * np.exp(np.cumsum(rets))

    for t_idx, ts in enumerate(dates):
        for asset, venue, itype, label, _, dte0, ih in specs:
            s_px = float(spot_paths[asset][t_idx])
            if itype == "future":
                dte = max(1.0, float(dte0) - float(t_idx))
                # Regime shifts between high contango (~20%) and low contango (~3%)
                ann_basis = 0.22 + 0.06 * math.sin(t_idx / 5.0) + float(rng.normal(0.0, 0.015))
                f_px = s_px * (1.0 + ann_basis * (dte / 365.0))
                rows.append(
                    {
                        "timestamp": ts,
                        "asset": asset,
                        "venue": venue,
                        "instrument_type": "future",
                        "expiry_label": label,
                        "spot_px": s_px,
                        "future_px": f_px,
                        "dte_days": dte,
                        "funding_rate": np.nan,
                        "funding_interval_hours": np.nan,
                        "half_spread_bp": 2.0,
                    }
                )
            else:
                ann_fund = 0.18 + 0.12 * math.cos(t_idx / 4.0) + float(rng.normal(0.0, 0.02))
                raw_rate = ann_fund / ((24.0 / float(ih)) * 365.0)
                rows.append(
                    {
                        "timestamp": ts,
                        "asset": asset,
                        "venue": venue,
                        "instrument_type": "perp",
                        "expiry_label": label,
                        "spot_px": s_px,
                        "perp_px": s_px * (1.0 + 0.0005 * math.sin(t_idx)),
                        "future_px": np.nan,
                        "dte_days": np.nan,
                        "funding_rate": raw_rate,
                        "funding_interval_hours": ih,
                        "half_spread_bp": 2.0,
                    }
                )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 1. MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling Test
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ema_span,signal_lag_bars", [(1, 0), (5, 0), (4, 1)])
def test_mandatory_lookahead_shuffling_bit_for_bit_invariance(ema_span: int, signal_lag_bars: int):
    """GROUND_TRUTH.md §0.6 / §6.5: scrambling ALL panel data strictly after t0 must leave
    every weight at every bar <= t0 bit-for-bit identical."""
    panel = _make_multi_venue_panel(n_bars=60, seed=101)
    cfg = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        margin_req=0.20,
        entry_hurdle_ann=0.04,
        exit_hurdle_ann=0.01,
        ema_span=ema_span,
        signal_lag_bars=signal_lag_bars,
        per_asset_cap=0.35,
        per_venue_cap=0.50,
        gross_cap=1.00,
    )

    w_orig = bts.generate_basis_weights_causal(panel, cfg)
    timestamps = list(w_orig.index)
    t0 = timestamps[29]  # midpoint bar

    # Verify the strategy actually holds non-trivial positions before t0 so the test isn't vacuously all-zero
    assert float(w_orig.loc[:t0].to_numpy().sum()) > 0.5

    # Perturbation A: wildly scramble and shock EVERY numeric field strictly after t0
    rng = np.random.default_rng(999)
    panel_scrambled = panel.copy(deep=True)
    after_mask = panel_scrambled["timestamp"] > t0
    n_after = int(after_mask.sum())
    assert n_after > 0

    # Permute prices, funding, spreads across rows after t0 + inject extreme shocks
    after_df = panel_scrambled.loc[after_mask].copy()
    perm = rng.permutation(n_after)
    after_df["spot_px"] = after_df["spot_px"].to_numpy()[perm] * rng.uniform(0.3, 3.5, size=n_after)
    fut_mask = after_df["instrument_type"] == "future"
    after_df.loc[fut_mask, "future_px"] = after_df.loc[fut_mask, "spot_px"] * rng.uniform(0.7, 1.8, size=int(fut_mask.sum()))
    after_df.loc[fut_mask, "dte_days"] = rng.uniform(5.0, 250.0, size=int(fut_mask.sum()))
    perp_mask = after_df["instrument_type"] == "perp"
    after_df.loc[perp_mask, "funding_rate"] = rng.uniform(-0.005, 0.005, size=int(perp_mask.sum()))
    after_df.loc[perp_mask, "perp_px"] = after_df.loc[perp_mask, "spot_px"] * rng.uniform(0.85, 1.25, size=int(perp_mask.sum()))
    after_df["half_spread_bp"] = rng.uniform(0.5, 45.0, size=n_after)
    panel_scrambled.loc[after_mask] = after_df

    # Also append brand-new unseen asset/venue rows strictly after t0 to confirm zero column/sum-order leakage
    extra_rows = pd.DataFrame(
        [
            {
                "timestamp": timestamps[35],
                "asset": "AAA_NEW_FUTURE_COIN",
                "venue": "binance",
                "instrument_type": "future",
                "expiry_label": "2026Q4",
                "spot_px": 50.0,
                "future_px": 75.0,
                "dte_days": 120.0,
                "funding_rate": np.nan,
                "funding_interval_hours": np.nan,
                "half_spread_bp": 1.0,
            }
        ]
    )
    panel_scrambled = pd.concat([panel_scrambled, extra_rows], ignore_index=True)

    w_scrambled = bts.generate_basis_weights_causal(panel_scrambled, cfg)

    # Bit-for-bit equality for every bar <= t0 across all shared columns
    orig_prefix = w_orig.loc[:t0]
    scram_prefix = w_scrambled.loc[:t0, orig_prefix.columns]
    assert list(orig_prefix.index) == list(scram_prefix.index)
    assert np.array_equal(orig_prefix.to_numpy(), scram_prefix.to_numpy()), (
        "LOOKAHEAD VIOLATION: scrambling data after t0 altered weights at <= t0!"
    )
    # New future-only slot must be identically 0.0 at every bar <= t0
    new_col = "AAA_NEW_FUTURE_COIN|binance|future|2026Q4"
    assert np.array_equal(w_scrambled.loc[:t0, new_col].to_numpy(), np.zeros(len(orig_prefix)))

    # Perturbation B: truncating the panel at t0 must also match bit-for-bit
    panel_truncated = panel.loc[panel["timestamp"] <= t0].copy()
    w_trunc = bts.generate_basis_weights_causal(panel_truncated, cfg)
    assert np.array_equal(orig_prefix.to_numpy(), w_trunc.loc[:, orig_prefix.columns].to_numpy())

    # Confirm post-t0 weights actually changed under scrambling (sanity check that scramble was meaningful)
    assert not np.array_equal(
        w_orig.loc[w_orig.index > t0].to_numpy(),
        w_scrambled.loc[w_scrambled.index > t0, orig_prefix.columns].to_numpy(),
    )


def test_shuffled_funding_labels_destroy_synthetic_carry_edge():
    """Control check (GROUND_TRUTH.md §5): randomizing future funding realizations collapses carry PnL."""
    n_bars = 80
    dates = pd.date_range("2026-01-01", periods=n_bars, freq="D")
    # Persistent alternating high/low funding regime on Hyperliquid 1h perp
    raw_rates = np.where((np.arange(n_bars) // 10) % 2 == 0, 0.00004, -0.00003)  # +35%/yr vs -26%/yr
    base_panel = pd.DataFrame(
        {
            "timestamp": dates,
            "asset": "BTC",
            "venue": "hyperliquid",
            "instrument_type": "perp",
            "spot_px": 100_000.0,
            "perp_px": 100_000.0,
            "funding_rate": raw_rates,
            "funding_interval_hours": 1,
            "half_spread_bp": 2.0,
        }
    )
    cfg = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        entry_hurdle_ann=0.04,
        exit_hurdle_ann=0.01,
        per_asset_cap=0.50,
        per_venue_cap=0.50,
        gross_cap=0.50,
    )
    real_sim = bts.simulate_basis_portfolio(base_panel, cfg)
    assert real_sim["summary"]["total_funding_pnl"] > 0.015
    assert real_sim["summary"]["total_return"] > 0.005

    # Shuffled-label control: keep decisions from real panel, permute next-bar realized funding
    w_real = bts.generate_basis_weights_causal(base_panel, cfg).iloc[:, 0].to_numpy()
    held = np.concatenate([[0.0], w_real[:-1]])
    rng = np.random.default_rng(7)
    real_funding_pnl = float(np.sum(held * raw_rates * 24.0))
    shuf_pnls = []
    for _ in range(100):
        perm_rates = rng.permutation(raw_rates)
        shuf_pnls.append(float(np.sum(held * perm_rates * 24.0)))
    assert real_funding_pnl > float(np.mean(shuf_pnls)) + 3.0 * float(np.std(shuf_pnls))


# ---------------------------------------------------------------------------
# 2. Exact Funding Annualization (1h, 4h, 8h) & Validation
# ---------------------------------------------------------------------------


def test_annualize_funding_exact_multipliers_and_clock_parity():
    # Exact multipliers: 1h -> 8760, 4h -> 2190, 8h -> 1095
    assert bts.annualize_funding(0.0001, 1) == pytest.approx(0.0001 * 8760.0)
    assert bts.annualize_funding(0.0001, 4) == pytest.approx(0.0001 * 2190.0)
    assert bts.annualize_funding(0.0001, 8) == pytest.approx(0.0001 * 1095.0)

    # Exact values
    assert bts.annualize_funding(0.0001, 1) == pytest.approx(0.8760)
    assert bts.annualize_funding(0.0004, 4) == pytest.approx(0.8760)
    assert bts.annualize_funding(0.0008, 8) == pytest.approx(0.8760)

    # HL floor 0.00125%/h == Binance 0.01%/8h == 10.95%/yr (GROUND_TRUTH.md §1.1)
    assert bts.annualize_funding(0.0000125, 1) == pytest.approx(0.1095)
    assert bts.annualize_funding(0.0001, 8) == pytest.approx(0.1095)

    # Negative and zero funding
    assert bts.annualize_funding(-0.0002, 8) == pytest.approx(-0.2190)
    assert bts.annualize_funding(0.0, 1) == 0.0

    # Strict validation: interval_hours MUST be in (1, 4, 8)
    for bad_interval in (0, -1, -8, 2, 3, 5, 6, 12, 24, 1.5, True, False, None, "8", float("nan"), float("inf")):
        with pytest.raises(ValueError):
            bts.annualize_funding(0.0001, bad_interval)  # type: ignore[arg-type]

    # Strict validation: rate MUST be finite numeric (not bool)
    for bad_rate in (float("nan"), float("inf"), float("-inf"), True, False, None, "0.0001"):
        with pytest.raises(ValueError):
            bts.annualize_funding(bad_rate, 8)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 3. Exact Futures Basis Annualization & Calendar-Spread Forward Identity
# ---------------------------------------------------------------------------


def test_annualize_futures_basis_exact_and_strict_validation():
    # Exact contango: 2.5% raw over 91.25 days = 10.0%/yr
    assert bts.annualize_futures_basis(100_000.0, 102_500.0, 91.25) == pytest.approx(0.10)
    # Exact backwardation: -3% raw over 182.5 days = -6.0%/yr
    assert bts.annualize_futures_basis(100_000.0, 97_000.0, 182.5) == pytest.approx(-0.06)
    # Zero basis
    assert bts.annualize_futures_basis(3_000.0, 3_000.0, 30.0) == 0.0

    # Strict validation: spot_px > 0, future_px > 0, dte_days > 0
    for s, f, d in [
        (0.0, 100.0, 30.0),
        (-100.0, 100.0, 30.0),
        (100.0, 0.0, 30.0),
        (100.0, -50.0, 30.0),
        (100.0, 105.0, 0.0),
        (100.0, 105.0, -10.0),
        (float("nan"), 105.0, 30.0),
        (100.0, float("inf"), 30.0),
        (100.0, 105.0, float("nan")),
        (True, 105.0, 30.0),
    ]:
        with pytest.raises(ValueError):
            bts.annualize_futures_basis(s, f, d)  # type: ignore[arg-type]


def test_term_structure_curve_calendar_spread_identities_and_regimes():
    spot = 100_000.0
    futures = [
        {"venue": "binance", "price": 102_000.0, "dte_days": 60.0, "expiry_label": "2026Q1", "asset": "BTC"},
        {"venue": "binance", "price": 106_000.0, "dte_days": 150.0, "expiry_label": "2026Q2", "asset": "BTC"},
        {"venue": "deribit", "price": 102_200.0, "dte_days": 60.0, "expiry_label": "2026Q1", "asset": "BTC"},
        {"venue": "deribit", "price": 106_500.0, "dte_days": 150.0, "expiry_label": "2026Q2", "asset": "BTC"},
        {"venue": "okx", "price": 104_000.0, "dte_days": 105.0, "expiry_label": "2026M4", "asset": "BTC"},
    ]
    fundings = {
        "hyperliquid": {"rate": 0.00002, "interval_hours": 1},  # 17.52%/yr
        "binance": {"rate": 0.00012, "interval_hours": 8},      # 13.14%/yr
        "bybit": {"rate": 0.00006, "interval_hours": 4},        # 13.14%/yr
        "intafaced": {"rate": 0.000025, "interval_hours": 1},   # 21.90%/yr
    }

    curve = bts.build_term_structure_curve(spot, futures, fundings, asset="BTC")
    assert curve.regime == "contango"
    assert curve.curve_slope == "upward"
    assert len(curve.points) == 9  # 4 perps + 5 futures
    assert len(curve.calendar_spreads) >= 2

    # Check exact multiplicative, additive, and log forward-rate identities on EVERY calendar spread!
    for sp in curve.calendar_spreads:
        t1 = sp.front_dte_days
        t2 = sp.back_dte_days
        dt = t2 - t1
        assert dt == pytest.approx(sp.delta_days)
        # Multiplicative no-arbitrage identity: (1 + b1 * T1/365) * (1 + f_12 * dT/365) == 1 + b2 * T2/365
        lhs_mult = (1.0 + sp.front_basis_ann * (t1 / 365.0)) * (1.0 + sp.implied_forward_ann * (dt / 365.0))
        rhs_mult = 1.0 + sp.back_basis_ann * (t2 / 365.0)
        assert lhs_mult == pytest.approx(rhs_mult, rel=1e-12, abs=1e-12)

        # Additive spot-normalized identity: b1 * T1 + f_add * dT == b2 * T2
        lhs_add = sp.front_basis_ann * t1 + sp.spot_normalized_forward_ann * dt
        rhs_add = sp.back_basis_ann * t2
        assert lhs_add == pytest.approx(rhs_add, rel=1e-12, abs=1e-12)

        # Log-compounded identity: ln(F1/S) + f_log * dT/365 == ln(F2/S)
        lhs_log = math.log(sp.front_px / spot) + sp.log_forward_ann * (dt / 365.0)
        rhs_log = math.log(sp.back_px / spot)
        assert lhs_log == pytest.approx(rhs_log, rel=1e-12, abs=1e-12)

    # Check backwardation regime
    back_curve = bts.build_term_structure_curve(
        spot,
        [
            {"venue": "binance", "price": 98_500.0, "dte_days": 60.0, "expiry_label": "Q1"},
            {"venue": "binance", "price": 96_000.0, "dte_days": 150.0, "expiry_label": "Q2"},
        ],
        {"hyperliquid": {"rate": -0.00001, "interval_hours": 1}},
    )
    assert back_curve.regime == "backwardation"
    assert back_curve.curve_slope == "downward"

    # Check flat regime
    flat_curve = bts.build_term_structure_curve(
        spot,
        [{"venue": "deribit", "price": 100_020.0, "dte_days": 90.0, "expiry_label": "Q1"}],
        [],
    )
    assert flat_curve.regime == "flat"

    # Check mixed regime (front backwardation, back contango)
    mixed_curve = bts.build_term_structure_curve(
        spot,
        [
            {"venue": "deribit", "price": 98_500.0, "dte_days": 30.0, "expiry_label": "Q1"},
            {"venue": "deribit", "price": 103_000.0, "dte_days": 120.0, "expiry_label": "Q2"},
        ],
        [],
    )
    assert mixed_curve.regime == "mixed"


def test_calendar_spread_roll_optimizer_all_branches():
    spot = 100_000.0

    # 1. Inside expiry roll window (front DTE <= 5d) with profitable steep next quarterly -> roll_now
    front_exp = bts.BasisInstrument("BTC", "deribit", "quarterly", price=100_100.0, dte_days=3.0, expiry_label="Q1")
    back_rich = bts.BasisInstrument("BTC", "deribit", "bi_quarterly", price=104_500.0, dte_days=93.0, expiry_label="Q2")
    dec1 = bts.evaluate_calendar_roll(spot, front_exp, back_rich, safety_mult=1.5, borrow_apr=0.04, roll_min_dte_days=5.0)
    assert dec1.action == "roll_now"
    assert dec1.reason == "expiry_roll_window_profitable"
    assert dec1.net_roll_yield_ann > 0.10

    # 2. Inside expiry roll window with thin/flat next quarterly -> close_unprofitable
    back_thin = bts.BasisInstrument("BTC", "deribit", "bi_quarterly", price=100_600.0, dte_days=93.0, expiry_label="Q2")
    dec2 = bts.evaluate_calendar_roll(spot, front_exp, back_thin, safety_mult=1.5, borrow_apr=0.04, roll_min_dte_days=5.0)
    assert dec2.action == "close_unprofitable"

    # 3. Outside roll window with healthy front contango and flatter back -> hold_to_expiry
    front_ok = bts.BasisInstrument("BTC", "deribit", "quarterly", price=102_500.0, dte_days=45.0, expiry_label="Q1")
    back_flat = bts.BasisInstrument("BTC", "deribit", "bi_quarterly", price=105_500.0, dte_days=135.0, expiry_label="Q2")
    dec3 = bts.evaluate_calendar_roll(spot, front_ok, back_flat, safety_mult=1.5, borrow_apr=0.04, roll_min_dte_days=5.0)
    assert dec3.action == "hold_to_expiry"

    # 4. Outside roll window with inverted front and rich back -> roll_now
    front_inv = bts.BasisInstrument("BTC", "deribit", "quarterly", price=99_000.0, dte_days=30.0, expiry_label="Q1")
    dec4 = bts.evaluate_calendar_roll(spot, front_inv, back_rich, safety_mult=1.5, borrow_apr=0.04, roll_min_dte_days=5.0)
    assert dec4.action == "roll_now"
    assert dec4.reason == "front_inverted_next_profitable"


# ---------------------------------------------------------------------------
# 4. Entry Hurdle, Friction Accounting & Margin Efficiency (ROE)
# ---------------------------------------------------------------------------


def test_entry_hurdle_strictly_rejects_thin_basis_and_computes_exact_roe():
    # Spot with explicit bid/ask (4 bp full spread -> 2 bp half-spread) + 10 bp taker fee => 12 bp one-way
    spot_leg = bts.BasisInstrument(
        asset="BTC",
        venue="binance",
        instrument_type="spot",
        price=100_000.0,
        bid=99_980.0,
        ask=100_020.0,
        taker_fee_bp=10.0,
    )
    # Future with explicit bid/ask (4 bp full spread -> 2 bp half-spread) + 5 bp taker fee => 7 bp one-way
    # Combined one-way = 19 bp -> entry=19 bp, exit=19 bp, round-trip = 38 bp (0.0038).
    # Over hold_days=14d: amortized exec = 0.0038 * 365 / 14 = 9.90714%/yr.
    # With borrow_apr=0.04: total cost = 13.90714%/yr.
    # At safety_mult=1.5: strict entry hurdle = 1.5 * 13.90714% = 20.86071%/yr!

    # Thin basis: 16%/yr gross (positive net yield +2.09%/yr BEFORE safety_mult, yet FAILS 1.5x safety hurdle!)
    dte = 90.0
    thin_fut_px = 100_000.0 * (1.0 + 0.16 * (dte / 365.0))
    thin_fut = bts.BasisInstrument(
        asset="BTC",
        venue="binance",
        instrument_type="quarterly",
        price=thin_fut_px,
        bid=thin_fut_px * (1.0 - 2e-4),
        ask=thin_fut_px * (1.0 + 2e-4),
        dte_days=dte,
        taker_fee_bp=5.0,
        expiry_label="Q1_THIN",
    )

    # Rich basis: 28%/yr gross (clears 20.86% safety hurdle decisively!)
    rich_fut_px = 100_000.0 * (1.0 + 0.28 * (dte / 365.0))
    rich_fut = bts.BasisInstrument(
        asset="BTC",
        venue="binance",
        instrument_type="quarterly",
        price=rich_fut_px,
        bid=rich_fut_px * (1.0 - 2e-4),
        ask=rich_fut_px * (1.0 + 2e-4),
        dte_days=dte,
        taker_fee_bp=5.0,
        expiry_label="Q1_RICH",
    )

    opp_thin = bts.BasisOpportunity(asset="BTC", long_leg=spot_leg, short_leg=thin_fut)
    opp_rich = bts.BasisOpportunity(asset="BTC", long_leg=spot_leg, short_leg=rich_fut)

    scored = bts.score_basis_opportunities(
        [opp_thin, opp_rich],
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        margin_req=0.20,
    )
    assert len(scored) == 2
    # Accepted trade ranked first
    s_rich, s_thin = scored[0], scored[1]
    assert s_rich.short_leg.expiry_label == "Q1_RICH"
    assert s_thin.short_leg.expiry_label == "Q1_THIN"

    # Thin trade MUST be rejected despite positive raw net yield
    assert s_thin.net_ann_yield > 0.0
    assert s_thin.accepted is False
    assert s_thin.reject_reason == "below_entry_hurdle"
    assert s_thin.round_trip_cost_bp == pytest.approx(38.0, abs=1e-6)
    assert s_thin.expected_gross_carry_frac < s_thin.hurdle_frac

    # Rich trade MUST be accepted with exact net yield and ROE = net_yield / (1 + margin_req)
    assert s_rich.accepted is True
    assert s_rich.reject_reason is None
    expected_amort = 0.0038 * (365.0 / 14.0)
    expected_net = 0.28 - expected_amort - 0.04
    assert s_rich.net_ann_yield == pytest.approx(expected_net, abs=1e-9)
    assert s_rich.roe == pytest.approx(expected_net / 1.20, abs=1e-9)
    assert s_rich.breakeven_days == pytest.approx(365.0 * 0.0038 / (0.28 - 0.04), abs=1e-9)
    assert s_rich.liquidation_buffer_pct == pytest.approx((0.20 - 0.05) / 1.05, abs=1e-9)

    # Maker execution reduces fees and improves net yield & ROE monotonically
    rich_maker = bts.BasisInstrument(
        asset="BTC",
        venue="binance",
        instrument_type="quarterly",
        price=rich_fut_px,
        bid=rich_fut_px * (1.0 - 2e-4),
        ask=rich_fut_px * (1.0 + 2e-4),
        dte_days=dte,
        taker_fee_bp=5.0,
        maker_fee_bp=2.0,
        use_maker=True,
        expiry_label="Q1_MAKER",
    )
    scored_maker = bts.score_basis_opportunities(
        [bts.BasisOpportunity(asset="BTC", long_leg=spot_leg, short_leg=rich_maker)],
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        margin_req=0.20,
    )[0]
    assert scored_maker.round_trip_cost_bp < s_rich.round_trip_cost_bp
    assert scored_maker.net_ann_yield > s_rich.net_ann_yield
    assert scored_maker.roe > s_rich.roe

    # Liquidation-buffer sizing test
    sized = bts.size_with_liquidation_buffer(
        equity_usd=100_000.0,
        margin_req=0.20,
        stress_adverse_move=0.15,
        maint_margin_req=0.05,
        min_buffer_ratio=0.50,
    )
    assert sized["effective_margin_req"] > 0.20
    assert sized["max_safe_notional_usd"] < sized["base_notional_usd"]
    assert sized["survives_stress_with_buffer"] is True
    assert sized["liquidation_distance_pct"] > 0.15


# ---------------------------------------------------------------------------
# 5. Hysteresis Anti-Whipsaw Test
# ---------------------------------------------------------------------------


def test_hysteresis_prevents_excessive_churn_around_entry_threshold():
    """When basis oscillates tightly around the entry hurdle, hysteresis (entry > exit)
    must hold smoothly instead of churning in and out on every bar."""
    n_bars = 40
    dates = pd.date_range("2026-01-01", periods=n_bars, freq="D")

    # Design basis profile (annualized):
    # - Bars 0..1: 25% (decisively clears entry hurdle ~18.5%)
    # - Bars 2..29: oscillates every bar between 14% and 21% (straddling entry hurdle, well above exit 5%)
    # - Bars 30..34: collapses to 2% (below borrow 4% + exit 1% = 5% -> clean exit!)
    # - Bars 35..39: bounces to 12% (still below entry hurdle ~18.5% -> stays flat, no premature re-entry!)
    ann_series = []
    for t in range(n_bars):
        if t < 2:
            ann_series.append(0.25)
        elif t < 30:
            ann_series.append(0.14 if t % 2 == 0 else 0.21)
        elif t < 35:
            ann_series.append(0.02)
        else:
            ann_series.append(0.12)

    rows = []
    for t, (ts, b_ann) in enumerate(zip(dates, ann_series)):
        dte = 120.0 - float(t)
        rows.append(
            {
                "timestamp": ts,
                "asset": "BTC",
                "venue": "deribit",
                "instrument_type": "future",
                "expiry_label": "2026Q2",
                "spot_px": 100_000.0,
                "future_px": 100_000.0 * (1.0 + b_ann * (dte / 365.0)),
                "dte_days": dte,
                "spot_fee_bp": 4.0,
                "deriv_fee_bp": 3.5,
                "half_spread_bp": 2.0,
            }
        )
    panel = pd.DataFrame(rows)

    # Wide hysteresis: entry_hurdle_ann=0.05, exit_hurdle_ann=0.01 (ongoing exit at 5% gross)
    cfg_hyst = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        entry_hurdle_ann=0.05,
        exit_hurdle_ann=0.01,
        per_asset_cap=0.25,
        per_venue_cap=0.40,
        gross_cap=1.00,
    )
    # Tight near-zero hysteresis band around the oscillation:
    # At 14% gross, ongoing_net = 10.0% < 10.4% -> EXITS; at 21% gross, net_ann_entry = 11.0% > 10.5% -> RE-ENTERS!
    cfg_churn = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        entry_hurdle_ann=0.105,
        exit_hurdle_ann=0.104,
        per_asset_cap=0.25,
        per_venue_cap=0.40,
        gross_cap=1.00,
    )

    w_hyst = bts.generate_basis_weights_causal(panel, cfg_hyst).iloc[:, 0].to_numpy()
    sim_hyst = bts.simulate_basis_portfolio(panel, cfg_hyst)
    sim_churn = bts.simulate_basis_portfolio(panel, cfg_churn)

    # Under hysteresis: enters at bar 0, holds constant through bars 0..29 (ZERO mid-oscillation flips!),
    # exits cleanly at bar 30 when basis collapses to 2%, and stays flat through bars 35..39!
    assert np.allclose(w_hyst[:30], 0.25)
    assert np.allclose(w_hyst[30:], 0.0)
    # Exactly 1 entry (0.25) + 1 exit (0.25) = 0.50 total turnover!
    assert sim_hyst["summary"]["total_turnover"] == pytest.approx(0.50, abs=1e-9)

    # Tight exit threshold whipsaws repeatedly and incurs dramatically higher turnover & execution cost
    assert sim_churn["summary"]["total_turnover"] > sim_hyst["summary"]["total_turnover"] * 4.0
    assert sim_churn["summary"]["total_exec_cost"] > sim_hyst["summary"]["total_exec_cost"] * 4.0


# ---------------------------------------------------------------------------
# 6. Margin Drawdown Tracker: Pre-Expiry Short-Future Basis Blowout
# ---------------------------------------------------------------------------


def test_margin_drawdown_tracker_detects_short_future_basis_blowout_before_expiry():
    """Verify exact mark-to-market basis-widening stress progression: ok -> warn -> deleverage -> liquidation."""
    dates = pd.date_range("2026-01-01", periods=7, freq="D")
    # Entry at bar 0: S0 = 100, F0 = 105 (DTE = 90 -> b_ann = 20.28%, clears hurdle -> enters at w = 0.25)
    # With margin_req = 0.20, maint_margin_req = 0.05:
    #   Bar 1: F1 = 106.0 (+0.95% move)  -> mmr_ratio ~ 0.265 -> ok
    #   Bar 2: F2 = 117.5 (+11.90% move) -> M = (0.20 - 0.11905)w = 0.08095w, MM = 0.05*1.11905w = 0.05595w
    #          -> mmr_ratio = 0.691 -> just below warn(0.70); push to F2 = 118.0 -> mmr_ratio = 0.738 -> WARN!
    #   Bar 3: F3 = 119.2 (+13.52% move) -> M = 0.06476w, MM = 0.05676w -> mmr_ratio = 0.876 -> DELEVERAGE (weight cut 50%!)
    #   Bar 4: F4 = 122.0 (+16.19% move) -> M = 0.03810w, MM = 0.05810w -> mmr_ratio = 1.525 >= 1.0 -> LIQUIDATION (forced flat!)
    #   Bar 5: F5 = 104.0 (calms down after liquidation)
    #   Bar 6: F6 = 102.0
    fut_prices = [105.0, 106.0, 118.0, 119.2, 122.0, 104.0, 102.0]
    rows = []
    for t, (ts, f_px) in enumerate(zip(dates, fut_prices)):
        rows.append(
            {
                "timestamp": ts,
                "asset": "BTC",
                "venue": "deribit",
                "instrument_type": "future",
                "expiry_label": "2026Q2",
                "spot_px": 100.0,
                "future_px": f_px,
                "dte_days": 90.0 - float(t),
                "spot_fee_bp": 2.0,
                "deriv_fee_bp": 2.0,
                "half_spread_bp": 1.0,
            }
        )
    panel = pd.DataFrame(rows)
    cfg = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        margin_req=0.20,
        maint_margin_req=0.05,
        entry_hurdle_ann=0.04,
        exit_hurdle_ann=0.01,
        per_asset_cap=0.25,
        per_venue_cap=0.40,
        gross_cap=1.00,
        margin_warn_util=0.70,
        margin_deleverage_util=0.85,
        margin_liquidation_util=1.00,
    )

    sim = bts.simulate_basis_portfolio(panel, cfg)
    bars = sim["bars"]
    events = sim["margin_events"]

    # Bar 0 enters at 0.25
    assert bars[0]["gross_weight"] == pytest.approx(0.25)
    assert bars[0]["margin_status"] == "ok"

    # Bar 1 healthy
    assert bars[1]["margin_status"] == "ok"
    assert bars[1]["gross_weight"] == pytest.approx(0.25)

    # Bar 2 triggers WARN
    assert bars[2]["margin_status"] == "warn"
    expected_upnl_b2 = -(118.0 - 105.0) / 105.0
    expected_dd_b2 = -expected_upnl_b2 / 0.20
    expected_mmr_b2 = (0.05 * (118.0 / 105.0)) / (0.20 + expected_upnl_b2)
    assert bars[2]["short_leg_max_margin_dd"] == pytest.approx(expected_dd_b2, rel=1e-9)
    assert bars[2]["short_leg_max_mmr_ratio"] == pytest.approx(expected_mmr_b2, rel=1e-9)

    # Bar 3 triggers DELEVERAGE and causally cuts exposure by 50% (0.25 -> 0.125)
    assert bars[3]["margin_status"] == "deleverage"
    assert bars[3]["gross_weight"] == pytest.approx(0.125)

    # Bar 4 triggers LIQUIDATION, forces weight to 0.0, and charges liquidation penalty
    assert bars[4]["margin_status"] == "liquidation"
    assert bars[4]["gross_weight"] == pytest.approx(0.0)
    assert bars[4]["liquidation_penalty"] > 0.0
    assert bars[4]["basis_mtm_pnl"] < 0.0

    # Summary event counters & event records match exactly
    assert sim["summary"]["warn_events"] == 1
    assert sim["summary"]["deleverage_events"] == 1
    assert sim["summary"]["liquidation_events"] == 1
    assert [ev["status"] for ev in events] == ["warn", "deleverage", "liquidation"]
    assert all(ev["basis_widening_pct"] > 0.10 for ev in events)


def test_cross_venue_spot_rally_liquidates_short_perp_despite_zero_basis_change():
    """Cross-venue collateral split: a +16% spot rally triggers short perp liquidation even when perp == spot."""
    dates = pd.date_range("2026-01-01", periods=3, freq="D")
    panel = pd.DataFrame(
        [
            {
                "timestamp": dates[0],
                "asset": "ETH",
                "venue": "hyperliquid",
                "spot_venue": "binance",
                "instrument_type": "perp",
                "spot_px": 3_000.0,
                "perp_px": 3_000.0,
                "funding_rate": 0.00004,  # 35.04%/yr
                "funding_interval_hours": 1,
                "half_spread_bp": 1.0,
            },
            {
                "timestamp": dates[1],
                "asset": "ETH",
                "venue": "hyperliquid",
                "spot_venue": "binance",
                "instrument_type": "perp",
                "spot_px": 3_480.0,  # +16% spot & perp rally (> 14.29% liq buffer at m=0.20, mm=0.05)
                "perp_px": 3_480.0,
                "funding_rate": 0.00004,
                "funding_interval_hours": 1,
                "half_spread_bp": 1.0,
            },
            {
                "timestamp": dates[2],
                "asset": "ETH",
                "venue": "hyperliquid",
                "spot_venue": "binance",
                "instrument_type": "perp",
                "spot_px": 3_480.0,
                "perp_px": 3_480.0,
                "funding_rate": 0.00004,
                "funding_interval_hours": 1,
                "half_spread_bp": 1.0,
            },
        ]
    )
    cfg = bts.BasisConfig(margin_req=0.20, maint_margin_req=0.05, per_asset_cap=0.25, per_venue_cap=0.40, gross_cap=1.0)
    sim = bts.simulate_basis_portfolio(panel, cfg)

    assert sim["bars"][0]["gross_weight"] == pytest.approx(0.25)
    # Hedged basis MtM is 0.0, YET short perp venue hits liquidation due to cross-venue collateral split!
    assert sim["bars"][1]["basis_mtm_pnl"] == pytest.approx(0.0, abs=1e-12)
    assert sim["bars"][1]["margin_status"] == "liquidation"
    assert sim["bars"][1]["gross_weight"] == pytest.approx(0.0)
    assert sim["summary"]["liquidation_events"] == 1


# ---------------------------------------------------------------------------
# 7. Cap Enforcement (Per-Asset, Per-Venue, Gross) & JSON-Safe Outputs
# ---------------------------------------------------------------------------


def test_cap_enforcement_per_asset_per_venue_and_gross_across_cross_venue_panel():
    """Verify exact enforcement of per-asset, per-venue (including distinct spot_venue), and gross caps."""
    dates = pd.date_range("2026-01-01", periods=15, freq="D")
    assets = ["BTC", "ETH", "SOL", "AVAX", "ARB"]
    venues = ["binance", "deribit", "okx", "bybit"]

    rows = []
    for t, ts in enumerate(dates):
        for a_idx, asset in enumerate(assets):
            for v_idx, venue in enumerate(venues):
                # High positive basis across ALL 20 slots to stress-test every cap simultaneously
                dte = 90.0 - float(t)
                ann = 0.25 + 0.03 * a_idx + 0.02 * v_idx
                # Make some slots cross-venue (spot on hyperliquid, short future on deribit)
                spot_v = "hyperliquid" if venue == "deribit" else venue
                rows.append(
                    {
                        "timestamp": ts,
                        "asset": asset,
                        "venue": venue,
                        "spot_venue": spot_v,
                        "instrument_type": "future",
                        "expiry_label": "2026Q2",
                        "spot_px": 100.0,
                        "future_px": 100.0 * (1.0 + ann * (dte / 365.0)),
                        "dte_days": dte,
                        "spot_fee_bp": 3.0,
                        "deriv_fee_bp": 3.0,
                        "half_spread_bp": 1.0,
                    }
                )
    panel = pd.DataFrame(rows)

    cfg = bts.BasisConfig(
        hold_days=14.0,
        safety_mult=1.5,
        borrow_apr=0.04,
        entry_hurdle_ann=0.04,
        exit_hurdle_ann=0.01,
        per_asset_cap=0.20,
        per_venue_cap=0.30,
        gross_cap=0.80,
    )
    w_df = bts.generate_basis_weights_causal(panel, cfg)
    sim = bts.simulate_basis_portfolio(panel, cfg)

    assert sim["cap_audit"]["per_asset_cap_ok"] is True
    assert sim["cap_audit"]["per_venue_cap_ok"] is True
    assert sim["cap_audit"]["gross_cap_ok"] is True
    assert sim["summary"]["max_asset_weight"] <= 0.20 + 1e-9
    assert sim["summary"]["max_venue_weight"] <= 0.30 + 1e-9
    assert sim["summary"]["max_gross_weight"] <= 0.80 + 1e-9
    # Portfolio actually utilizes available gross budget close to cap
    assert sim["summary"]["avg_gross_weight"] > 0.70

    # Independently audit every bar directly from weights DataFrame
    for _, row in w_df.iterrows():
        assert float(row.sum()) <= cfg.gross_cap + 1e-9
        asset_sums = {}
        venue_sums = {}
        for col, w in row.items():
            if w <= 0.0:
                continue
            asset_c, venue_c = col.split("|")[0], col.split("|")[1]
            asset_sums[asset_c] = asset_sums.get(asset_c, 0.0) + float(w)
            venue_sums[venue_c] = venue_sums.get(venue_c, 0.0) + float(w)
            if venue_c == "deribit":
                venue_sums["hyperliquid"] = venue_sums.get("hyperliquid", 0.0) + float(w)
        assert max(asset_sums.values(), default=0.0) <= cfg.per_asset_cap + 1e-9
        assert max(venue_sums.values(), default=0.0) <= cfg.per_venue_cap + 1e-9


def test_all_outputs_are_strictly_json_safe_with_allow_nan_false():
    """Every public return structure must serialize cleanly via json.dumps(..., allow_nan=False)."""
    panel = _make_multi_venue_panel(n_bars=25, seed=7)
    cfg = bts.BasisConfig()
    w_df = bts.generate_basis_weights_causal(panel, cfg)
    sim = bts.simulate_basis_portfolio(panel, cfg)

    curve = bts.build_term_structure_curve(
        100_000.0,
        [
            {"venue": "binance", "price": 102_000.0, "dte_days": 45.0, "expiry_label": "Q1"},
            {"venue": "binance", "price": 105_000.0, "dte_days": 135.0, "expiry_label": "Q2"},
        ],
        {"hyperliquid": {"rate": -0.00002, "interval_hours": 1}},  # negative yield -> breakeven_days is None!
    )
    scored = bts.score_basis_opportunities(curve.opportunities)
    # Confirm negative-carry opportunity produces None (not NaN/Inf) for breakeven_days
    assert any(o.breakeven_days is None for o in scored)

    # Empty panel edge case must also serialize cleanly
    empty_sim = bts.simulate_basis_portfolio(pd.DataFrame(columns=["timestamp", "asset", "venue", "spot_px"]), cfg)
    assert empty_sim["summary"]["n_bars"] == 0

    payloads = [
        sim,
        empty_sim,
        curve.to_dict(),
        [o.to_dict() for o in scored],
        bts.to_json_safe(w_df),
        bts.size_with_liquidation_buffer(50_000.0, 0.20, 0.12),
    ]
    for p in payloads:
        encoded = json.dumps(p, allow_nan=False)
        decoded = json.loads(encoded)
        assert decoded is not None


def test_config_and_instrument_validation_guardrails():
    # Hysteresis violation: entry <= exit must raise ValueError
    with pytest.raises(ValueError):
        bts.BasisConfig(entry_hurdle_ann=0.02, exit_hurdle_ann=0.02)
    with pytest.raises(ValueError):
        bts.BasisConfig(entry_hurdle_ann=0.01, exit_hurdle_ann=0.03)
    # Maintenance margin >= initial margin must raise ValueError
    with pytest.raises(ValueError):
        bts.BasisConfig(margin_req=0.10, maint_margin_req=0.10)
    # Crossed orderbook bid > ask must raise ValueError
    with pytest.raises(ValueError):
        bts.BasisInstrument("BTC", "binance", "spot", price=100.0, bid=101.0, ask=99.0)
    # Dated future without dte_days must raise ValueError
    with pytest.raises(ValueError):
        bts.BasisInstrument("BTC", "deribit", "quarterly", price=105.0, dte_days=None)
    # Duplicate (timestamp, slot_id) rows must raise ValueError
    ts = pd.Timestamp("2026-01-01")
    dup_df = pd.DataFrame(
        [
            {"timestamp": ts, "asset": "BTC", "venue": "hyperliquid", "instrument_type": "perp", "spot_px": 100.0, "funding_rate": 0.0001},
            {"timestamp": ts, "asset": "BTC", "venue": "hyperliquid", "instrument_type": "perp", "spot_px": 100.0, "funding_rate": 0.0001},
        ]
    )
    with pytest.raises(ValueError):
        bts.generate_basis_weights_causal(dup_df)
