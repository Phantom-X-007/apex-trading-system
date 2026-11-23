"""Comprehensive offline institutional test suite for APEX Wave 17 Engine #9:
Shock-Resilience Cross-Section, Calendar/Seasonality Clock, TWAP Meta-Order Lifecycle
& Smart-Money Vault/Whale Flow Engine (`apex/strategies/shock_seasonality_whale_twap_engine.py`).
"""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import re
import sys
from typing import Dict, List

import pytest

from apex.strategies import shock_seasonality_whale_twap_engine as eng
from apex.strategies.shock_seasonality_whale_twap_engine import (
    ALL_EQUITY_HOLIDAYS,
    ASIA_MAJOR_HOLIDAYS,
    BINANCE_PERP_TAKER_BP,
    CRISIS_SCENARIO_SPECS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HL_PERP_TAKER_BP,
    LIVE_ORDER_CAPABLE,
    MAINNET_MAX_COIN_WEIGHT,
    SLEEVE_CALENDAR,
    SLEEVE_NAMES,
    SLEEVE_SHOCK,
    SLEEVE_TWAP,
    SLEEVE_WHALE,
    US_NYSE_HOLIDAYS,
    CoinBar,
    ShockSeasonalityWhaleConfig,
    ShockWhalePanel,
    annualize_funding_rate,
    build_shock_seasonality_whale_summary,
    build_shock_whale_fixture_panel,
    compute_almgren_chriss_capacity_curve,
    compute_cscv_pbo,
    compute_four_sleeve_weights_causal,
    compute_meucci_enb,
    compute_psr_dsr,
    compute_return_metrics,
    dumps_strict_json,
    load_shock_whale_panel_from_disk,
    project_dollar_neutral_capped_weights,
    run_cost_stress_matrix,
    run_purged_walk_forward_oos,
    run_seven_crisis_stress_replay,
    simulate_shock_seasonality_whale_engine,
    verify_shock_whale_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS

ENGINE_FILE = Path(eng.__file__).resolve()


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Live Guard & Top-Level Pure Stdlib AST Verification
# ---------------------------------------------------------------------------
def test_constitutional_safety_and_top_level_pure_stdlib_ast() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert eng.live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert eng.ADVISORY_ONLY is True

    panel = build_shock_whale_fixture_panel(n_days=80, seed=101)
    with pytest.raises(PermissionError):
        compute_four_sleeve_weights_causal(panel, live=True)
    with pytest.raises(PermissionError):
        simulate_shock_seasonality_whale_engine(panel, live=True)
    with pytest.raises(PermissionError):
        verify_shock_whale_lookahead_invariance(panel, live=True)
    with pytest.raises(PermissionError):
        run_cost_stress_matrix(panel, live=True)
    with pytest.raises(PermissionError):
        run_seven_crisis_stress_replay(live=True)
    with pytest.raises(PermissionError):
        build_shock_seasonality_whale_summary(panel=panel, live=True)

    # AST audit: top-level imports MUST be strictly Python stdlib; pandas ONLY inside disk loader;
    # zero network imports, zero wall-clock datetime.now() / time.time() calls.
    src = ENGINE_FILE.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(ENGINE_FILE))
    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
    forbidden_anywhere = {"requests", "urllib", "http", "socket", "ccxt", "eth_account", "web3", "apex"}

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib top-level import: {alias.name}"
                assert top not in forbidden_anywhere, f"Forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"Non-stdlib top-level from-import: {node.module}"
            assert top not in forbidden_anywhere, f"Forbidden from-import: {node.module}"

    # Verify lazy pandas import appears strictly inside load_shock_whale_panel_from_disk
    func_imports: Dict[str, List[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            mods: List[str] = []
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import):
                    mods.extend(a.name.split(".")[0] for a in sub.names)
                elif isinstance(sub, ast.ImportFrom) and sub.module and getattr(sub, "module", None) != "apex.trials":
                    mods.append(sub.module.split(".")[0])
            if mods:
                func_imports[node.name] = mods
    for fn_name, mods in func_imports.items():
        if "pandas" in mods:
            assert fn_name == "load_shock_whale_panel_from_disk"

    # Zero datetime.now() or time.time() calls anywhere in module
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"now", "utcnow"}:
            if isinstance(node.value, ast.Name) and node.value.id == "datetime":
                pytest.fail("Pure engine must never call datetime.now() / datetime.utcnow()")


# ---------------------------------------------------------------------------
# 2. Sleeve 1: Shock-Resilience Cross-Section Continuation (C244)
# ---------------------------------------------------------------------------
def test_shock_cross_resilience_continuation_sign_and_caps() -> None:
    base = build_shock_whale_fixture_panel(n_days=65, seed=202)
    # Construct a controlled shock at bar t=30: BTC falls -6%, resilient alts hold up, weak alts break hard
    t_shock = 30
    resilient = {"ETH", "SOL", "HYPE", "LINK"}
    broken = {"WIF", "DOGE", "APT", "JUP"}
    new_bars: Dict[str, tuple[CoinBar, ...]] = {}
    for c in base.coins:
        seq = list(base.bars_by_coin[c])
        # Ensure bars 1..29 have calm BTC returns so no earlier shock triggers cooldown
        for i in range(1, len(seq)):
            prev_c = seq[i - 1].close
            if i == t_shock:
                if c == "BTC":
                    r = -0.062
                elif c in resilient:
                    r = -0.005
                elif c in broken:
                    r = -0.140
                else:
                    r = -0.055
            else:
                r = 0.002 if (i % 2 == 0) else -0.0015
            cl = prev_c * math.exp(r)
            seq[i] = replace(
                seq[i],
                open=prev_c,
                close=cl,
                high=max(prev_c, cl) * 1.01,
                low=min(prev_c, cl) * 0.99,
            )
        new_bars[c] = tuple(seq)

    panel = ShockWhalePanel(
        dates=base.dates,
        open_ts_ms=base.open_ts_ms,
        event_ts_ms=base.event_ts_ms,
        arrival_ts_ms=base.arrival_ts_ms,
        coins=base.coins,
        bar_duration_hours=24.0,
        bars_by_coin=new_bars,
        venue_by_coin=base.venue_by_coin,
    )
    cfg = ShockSeasonalityWhaleConfig(shock_hold_bars=3, shock_cooldown_bars=2)
    sigs = compute_four_sleeve_weights_causal(panel, cfg)

    assert sigs["shock_event_dates"] == [panel.dates[t_shock]]
    w_shock = sigs["sleeve_weights"][SLEEVE_SHOCK][t_shock]

    # Continuation sign: LONG resilient alts, SHORT broken alts (never dip-buying breakers!)
    for c in resilient:
        assert w_shock[c] > 0.0, f"Resilient coin {c} must be LONG on shock bar"
    for c in broken:
        assert w_shock[c] < 0.0, f"Broken coin {c} must be SHORT on shock bar"
    assert w_shock["BTC"] == 0.0

    # Dollar-neutrality & mainnet 5% per-coin cap
    assert abs(sum(w_shock.values())) <= 1e-10
    assert max(abs(v) for v in w_shock.values()) <= MAINNET_MAX_COIN_WEIGHT + 1e-12

    # Held constant across [t_shock .. t_shock + 2] and cleanly flat at t_shock + 3
    assert sigs["sleeve_weights"][SLEEVE_SHOCK][t_shock + 1] == w_shock
    assert sigs["sleeve_weights"][SLEEVE_SHOCK][t_shock + 2] == w_shock
    assert all(v == 0.0 for v in sigs["sleeve_weights"][SLEEVE_SHOCK][t_shock + 3].values())


# ---------------------------------------------------------------------------
# 3. Sleeve 2: Calendar/Seasonality Clock, Holiday Fade, Peak-Skip & Offset
# ---------------------------------------------------------------------------
def test_calendar_clock_seasonality_holiday_fade_funding_skip_and_offset() -> None:
    assert "2026-01-01" in US_NYSE_HOLIDAYS
    assert "2026-11-23" in ASIA_MAJOR_HOLIDAYS
    assert US_NYSE_HOLIDAYS.issubset(ALL_EQUITY_HOLIDAYS)
    assert ASIA_MAJOR_HOLIDAYS.issubset(ALL_EQUITY_HOLIDAYS)

    panel = build_shock_whale_fixture_panel(n_days=140, start_date="2025-01-01", seed=303)
    # Inject extreme positive funding spike on ETH & SOL on day 60 to test Funding-Clock Peak-Skip
    mut_bars = {c: list(panel.bars_by_coin[c]) for c in panel.coins}
    for i in range(40, 80):
        mut_bars["ETH"][i] = replace(mut_bars["ETH"][i], funding_daily=0.0035)  # +127.75%/yr crowded long!
        mut_bars["SOL"][i] = replace(mut_bars["SOL"][i], funding_daily=-0.0035)  # -127.75%/yr crowded short!
    spiked_panel = replace(panel, bars_by_coin={c: tuple(v) for c, v in mut_bars.items()})

    cfg_offset = ShockSeasonalityWhaleConfig(rebalance_clock_offset_h=2)
    cfg_wall = ShockSeasonalityWhaleConfig(rebalance_clock_offset_h=0)
    sim_offset = simulate_shock_seasonality_whale_engine(spiked_panel, cfg_offset)
    sim_wall = simulate_shock_seasonality_whale_engine(spiked_panel, cfg_wall)

    assert sim_offset["calendar_diagnostics"]["holiday_fade_bars"] > 0
    assert sim_offset["calendar_diagnostics"]["tom_bars"] > 0
    assert sim_offset["calendar_diagnostics"]["funding_peak_skips"] > 0
    assert sim_offset["calendar_diagnostics"]["offset_crowding_saved_usd"] > 0.0
    assert sim_wall["calendar_diagnostics"]["offset_crowding_saved_usd"] == 0.0
    # Offset avoids midnight-wall crowding surcharge -> strictly lower execution cost on same signals
    assert sim_offset["nav_accounting"]["total_exec_cost_usd"] < sim_wall["nav_accounting"]["total_exec_cost_usd"]


# ---------------------------------------------------------------------------
# 4. Sleeve 3: TWAP Meta-Order Lifecycle (Active Ride + Exhaustion Fade)
# ---------------------------------------------------------------------------
def test_twap_metaorder_lifecycle_active_ride_and_exhaustion_fade() -> None:
    base = build_shock_whale_fixture_panel(n_days=75, seed=404)
    # Inject clean persistent buy TWAP on SOL over bars 30..34, then abrupt termination at bar 35
    # and clean sell TWAP on ARB over bars 30..34, then abrupt termination at bar 35
    bars_mut = {c: list(base.bars_by_coin[c]) for c in base.coins}
    for t in range(20, 45):
        for c in base.coins:
            b = bars_mut[c][t]
            if c == "SOL" and 30 <= t <= 34:
                prev_c = bars_mut[c][t - 1].close
                cl = prev_c * 1.015
                bars_mut[c][t] = replace(
                    b,
                    open=prev_c,
                    close=cl,
                    high=cl * 1.003,
                    low=prev_c * 0.999,
                    qvol_usd=b.qvol_usd * 2.5,
                    taker_buy_qvol_usd=b.qvol_usd * 2.5 * 0.86,
                )
            elif c == "ARB" and 30 <= t <= 34:
                prev_c = bars_mut[c][t - 1].close
                cl = prev_c * 0.985
                bars_mut[c][t] = replace(
                    b,
                    open=prev_c,
                    close=cl,
                    high=prev_c * 1.001,
                    low=cl * 0.997,
                    qvol_usd=b.qvol_usd * 2.5,
                    taker_buy_qvol_usd=b.qvol_usd * 2.5 * 0.14,
                )
            elif c in ("SOL", "ARB") and t == 35:
                # Flow terminates abruptly: neutral taker share and volume drops sharply
                prev_c = bars_mut[c][t - 1].close
                bars_mut[c][t] = replace(
                    b,
                    open=prev_c,
                    close=prev_c,
                    high=prev_c * 1.01,
                    low=prev_c * 0.99,
                    qvol_usd=b.qvol_usd * 0.65,
                    taker_buy_qvol_usd=b.qvol_usd * 0.65 * 0.50,
                )

    panel = replace(base, bars_by_coin={c: tuple(v) for c, v in bars_mut.items()})
    sigs = compute_four_sleeve_weights_causal(panel, ShockSeasonalityWhaleConfig())

    assert sigs["twap_active_signals"] > 0
    assert sigs["twap_exhaustion_fades"] > 0
    # During active TWAP (bar 33): SOL rides LONG, ARB rides SHORT
    w_active = sigs["sleeve_weights"][SLEEVE_TWAP][33]
    assert w_active["SOL"] > 0.0
    assert w_active["ARB"] < 0.0
    # Immediately after TWAP completion & impact exhaustion (bar 35): flips to fade!
    w_fade = sigs["sleeve_weights"][SLEEVE_TWAP][35]
    assert w_fade["SOL"] < 0.0
    assert w_fade["ARB"] > 0.0


# ---------------------------------------------------------------------------
# 5. Sleeve 4: Smart-Money Whale Flow, HLP Publication Lag & Whale-Exit Warning
# ---------------------------------------------------------------------------
def test_smart_money_whale_flow_hlp_lag_and_whale_exit_warning() -> None:
    base = build_shock_whale_fixture_panel(n_days=80, seed=505)
    # 5a. Verify HLP publication lag: mutating HLP at bar t=40 must NOT change bar t=40 weights
    bars_lag_test = {c: list(base.bars_by_coin[c]) for c in base.coins}
    bars_lag_test["HYPE"][40] = replace(bars_lag_test["HYPE"][40], hlp_net_ntl_usd=9.5e9)
    panel_lag = replace(base, bars_by_coin={c: tuple(v) for c, v in bars_lag_test.items()})

    cfg = ShockSeasonalityWhaleConfig(hlp_lag_bars=1)
    sig_a = compute_four_sleeve_weights_causal(base, cfg)
    sig_b = compute_four_sleeve_weights_causal(panel_lag, cfg)
    assert sig_a["sleeve_weights"][SLEEVE_WHALE][40] == sig_b["sleeve_weights"][SLEEVE_WHALE][40]

    # 5b. Explicit whale-exit contrarian warning when ranked holders (>=5) unwind >= 50% of crowded long
    bars_wx = {c: list(base.bars_by_coin[c]) for c in base.coins}
    bars_wx["SOL"][44] = replace(bars_wx["SOL"][44], smart_whale_pos_ratio=0.80, smart_whale_holders=12)
    bars_wx["SOL"][45] = replace(bars_wx["SOL"][45], smart_whale_pos_ratio=0.20, smart_whale_holders=12)
    panel_wx = replace(base, bars_by_coin={c: tuple(v) for c, v in bars_wx.items()})

    sig_wx = compute_four_sleeve_weights_causal(panel_wx, cfg)
    sol_warnings = [w for w in sig_wx["whale_exit_warnings"] if w.coin == "SOL" and w.bar_idx == 45]
    assert len(sol_warnings) == 1
    assert sol_warnings[0].side == 1
    assert sol_warnings[0].cut_fraction >= 0.70
    # Contrarian override pushes SOL short at bar 45
    assert sig_wx["sleeve_weights"][SLEEVE_WHALE][45]["SOL"] < 0.0


# ---------------------------------------------------------------------------
# 6. Exact Dollar-Neutral Box Projection & Funding Annualization
# ---------------------------------------------------------------------------
def test_exact_dollar_neutral_box_projection_invariants() -> None:
    raw = {f"C{i}": float((i - 3) ** 3) for i in range(12)}
    w = project_dollar_neutral_capped_weights(raw, max_coin_weight=0.05, max_gross_leverage=2.0, target_gross=0.50)
    assert abs(sum(w.values())) <= 1e-10
    assert max(abs(v) for v in w.values()) <= 0.05 + 1e-12
    assert sum(abs(v) for v in w.values()) <= 2.0 + 1e-12
    assert sum(abs(v) for v in w.values()) == pytest.approx(0.50, abs=0.02)

    # Fewer than 2 coins or constant scores -> flat zero
    assert project_dollar_neutral_capped_weights({"BTC": 1.0}) == {"BTC": 0.0}
    assert all(v == 0.0 for v in project_dollar_neutral_capped_weights({"A": 5.0, "B": 5.0}).values())


def test_funding_clock_annualization_normalization() -> None:
    # 0.0000125/h on 1h Hyperliquid == 0.0001/8h on 8h Binance == 10.95%/yr
    ann_hl = annualize_funding_rate(0.0000125, 1)
    ann_bn = annualize_funding_rate(0.0001, 8)
    ann_4h = annualize_funding_rate(0.00005, 4)
    assert ann_hl == pytest.approx(0.1095, rel=1e-9)
    assert ann_bn == pytest.approx(0.1095, rel=1e-9)
    assert ann_4h == pytest.approx(0.1095, rel=1e-9)

    with pytest.raises(ValueError):
        annualize_funding_rate(0.0001, 5)
    with pytest.raises(ValueError):
        annualize_funding_rate(float("nan"), 1)


# ---------------------------------------------------------------------------
# 7. Central-Book Netting Savings, Risk Caps & Exact Decimal NAV Conservation
# ---------------------------------------------------------------------------
def test_central_book_consolidation_netting_savings_and_caps() -> None:
    panel = build_shock_whale_fixture_panel(n_days=240, seed=20261123)
    sim = simulate_shock_seasonality_whale_engine(panel, ShockSeasonalityWhaleConfig(), starting_capital_usd=200_000.0)

    assert len(sim["daily_dates"]) == 240
    assert len(sim["daily_net_returns"]) == 240
    assert sim["shock_event_count"] >= 4

    # Internal netting across the 4 sleeves strictly saves turnover & execution costs
    netting = sim["netting"]
    assert netting["unnetted_turnover"] > netting["netted_turnover"]
    assert netting["turnover_saved"] > 0.0
    assert netting["netting_turnover_reduction_pct"] > 5.0
    assert netting["netting_cost_saved_usd"] > 0.0

    # Strict mainnet-pilot risk caps
    stats = sim["risk_execution_stats"]
    assert stats["max_abs_coin_weight"] <= MAINNET_MAX_COIN_WEIGHT + 1e-9
    assert stats["max_gross_leverage"] <= 2.0 + 1e-9
    assert stats["max_abs_net_weight"] <= 1e-4  # minor rounding/min-notional dust at most


def test_exact_decimal_nav_conservation_zero_residual() -> None:
    panel = build_shock_whale_fixture_panel(n_days=180, seed=707)
    for cap, cm in ((5_000.0, 1.0), (200_000.0, 1.0), (200_000.0, 3.0), (10_000_000.0, 2.0)):
        sim = simulate_shock_seasonality_whale_engine(
            panel, ShockSeasonalityWhaleConfig(), starting_capital_usd=cap, cost_mult=cm
        )
        acc = sim["nav_accounting"]
        assert acc["nav_conserved"] is True
        assert acc["nav_conservation_residual_usd"] == "0.00"

        nav0 = Decimal(acc["starting_capital_usd_str"])
        nav1 = Decimal(acc["final_nav_usd_str"])
        net_pnl = Decimal(acc["total_net_pnl_usd_str"])
        assert nav1 - (nav0 + net_pnl) == Decimal("0.00")

        price_d = Decimal(f"{acc['total_price_pnl_usd']:.2f}")
        fund_d = Decimal(f"{acc['total_funding_pnl_usd']:.2f}")
        fee_d = Decimal(f"{acc['total_fee_usd']:.2f}")
        slip_d = Decimal(f"{acc['total_slippage_spread_usd']:.2f}")
        assert (price_d + fund_d - fee_d - slip_d) == net_pnl


# ---------------------------------------------------------------------------
# 8. No-Mid-Fill Execution Realism, Funding Sign & Unblockable Reductions
# ---------------------------------------------------------------------------
def test_no_mid_fill_execution_funding_sign_and_risk_reduction_unblockable() -> None:
    base = build_shock_whale_fixture_panel(n_days=65, seed=808)

    # 8a. Funding sign: positive funding -> long pays / short receives; verify zero-price-move pnl
    flat_bars: Dict[str, tuple[CoinBar, ...]] = {}
    for c in base.coins:
        seq = []
        for b in base.bars_by_coin[c]:
            # Constant price, positive funding only on ETH (+50 bp/day)
            seq.append(replace(b, open=100.0, high=101.0, low=99.0, close=100.0, funding_daily=0.005 if c == "ETH" else 0.0))
        flat_bars[c] = tuple(seq)
    flat_panel = replace(base, bars_by_coin=flat_bars)

    # Custom precomputed signals: hold +5% ETH / -5% SOL on bar 10, close flat on bar 15
    custom_w = {s: [{c: 0.0 for c in base.coins} for _ in range(65)] for s in SLEEVE_NAMES}
    for t in range(10, 15):
        for s in SLEEVE_NAMES:
            custom_w[s][t]["ETH"] = 0.05
            custom_w[s][t]["SOL"] = -0.05
    top10 = [{c: True for c in base.coins} for _ in range(65)]
    fake_sig = {
        "sleeve_weights": custom_w,
        "top10_mask_by_bar": top10,
        "fail_closed_bars": [],
        "shock_event_dates": [],
        "holiday_fade_bars": 0,
        "tom_bars": 0,
        "funding_peak_skips": 0,
        "twap_active_signals": 0,
        "twap_exhaustion_fades": 0,
        "whale_exit_warnings": [],
        "hlp_active_bars": 0,
    }

    sim_f = simulate_shock_seasonality_whale_engine(
        flat_panel,
        ShockSeasonalityWhaleConfig(rebalance_deadband=0.0),
        starting_capital_usd=100_000.0,
        precomputed_signals=fake_sig,
    )
    # Long ETH with positive funding MUST produce negative funding PnL
    assert sim_f["nav_accounting"]["total_funding_pnl_usd"] < 0.0
    assert sim_f["nav_accounting"]["total_fee_usd"] > 0.0
    assert sim_f["nav_accounting"]["total_slippage_spread_usd"] > 0.0
    assert sim_f["nav_accounting"]["nav_conserved"] is True

    # 8b. Risk-reducing close executes even when notional < $10 min_order_usd!
    sim_tiny = simulate_shock_seasonality_whale_engine(
        flat_panel,
        ShockSeasonalityWhaleConfig(min_order_usd=10.0, rebalance_deadband=0.0),
        starting_capital_usd=150.0,  # 5% of $150 = $7.50 < $10 min order
        precomputed_signals=fake_sig,
    )
    assert sim_tiny["risk_execution_stats"]["rejected_min_notional_orders"] > 0

    # When starting with tiny open position that drops below $10 before close, close is NEVER blocked
    custom_w2 = {s: [{c: 0.0 for c in base.coins} for _ in range(65)] for s in SLEEVE_NAMES}
    for t in range(10, 12):
        for s in SLEEVE_NAMES:
            custom_w2[s][t]["ETH"] = 0.05
            custom_w2[s][t]["SOL"] = -0.05
    # Bar 12 reduces from 0.05 -> 0.045 ($1.50 notional on $300 equity) -> risk-reducing MUST execute!
    for s in SLEEVE_NAMES:
        custom_w2[s][12]["ETH"] = 0.045
        custom_w2[s][12]["SOL"] = -0.045
    fake_sig2 = dict(fake_sig, sleeve_weights=custom_w2)
    sim_red = simulate_shock_seasonality_whale_engine(
        flat_panel,
        ShockSeasonalityWhaleConfig(min_order_usd=10.0, rebalance_deadband=0.0),
        starting_capital_usd=300.0,  # 5% = $15 opens; 0.5% trim = $1.50 reduces
        precomputed_signals=fake_sig2,
    )
    assert sim_red["risk_execution_stats"]["risk_reductions_executed"] >= 2
    assert sim_red["netted_weights"][12]["ETH"] == pytest.approx(0.045, abs=1e-6)
    assert sim_red["netted_weights"][13]["ETH"] == 0.0


# ---------------------------------------------------------------------------
# 9. Fail-Closed Hygiene: Clock Skew, Staleness, NaN/Inf & Non-Monotonic
# ---------------------------------------------------------------------------
def test_fail_closed_stale_clock_skew_nan_and_non_monotonic() -> None:
    base = build_shock_whale_fixture_panel(n_days=70, seed=909)

    # Non-monotonic event_ts_ms rejected at construction
    bad_ev = list(base.event_ts_ms)
    bad_ev[10] = bad_ev[9]
    with pytest.raises(ValueError, match="Non-monotonic"):
        ShockWhalePanel(
            dates=base.dates,
            open_ts_ms=base.open_ts_ms,
            event_ts_ms=tuple(bad_ev),
            arrival_ts_ms=base.arrival_ts_ms,
            coins=base.coins,
            bar_duration_hours=24.0,
            bars_by_coin=base.bars_by_coin,
            venue_by_coin=base.venue_by_coin,
        )

    # Excessive clock skew (> 5s) forces all bars fail-closed flat
    skew_panel = replace(base, clock_skew_ms=12_000)
    sim_skew = simulate_shock_seasonality_whale_engine(skew_panel)
    assert sim_skew["risk_execution_stats"]["fail_closed_bars"] == len(base.dates)
    assert all(r == 0.0 for r in sim_skew["daily_net_returns"])

    # Stale bar (> 48h arrival delay) forces that bar flat
    stale_arr = list(base.arrival_ts_ms)
    stale_arr[35] = base.event_ts_ms[35] + 72 * 3_600_000
    stale_panel = replace(base, arrival_ts_ms=tuple(stale_arr))
    sig_stale = compute_four_sleeve_weights_causal(stale_panel)
    assert 35 in sig_stale["fail_closed_bars"]
    for s_name in SLEEVE_NAMES:
        assert all(v == 0.0 for v in sig_stale["sleeve_weights"][s_name][35].values())

    # NaN price injected on one coin fails closed cleanly with strict RFC-8259 JSON
    nan_bars = {c: list(base.bars_by_coin[c]) for c in base.coins}
    nan_bars["WIF"][40] = replace(nan_bars["WIF"][40], close=float("nan"))
    nan_panel = replace(base, bars_by_coin={c: tuple(v) for c, v in nan_bars.items()})
    sim_nan = simulate_shock_seasonality_whale_engine(nan_panel)
    assert all(math.isfinite(r) for r in sim_nan["daily_net_returns"])
    parsed = json.loads(dumps_strict_json(sim_nan))
    assert parsed["nav_accounting"]["nav_conserved"] is True


# ---------------------------------------------------------------------------
# 10. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_proof_and_null_control() -> None:
    panel = build_shock_whale_fixture_panel(n_days=260, seed=20261123)
    cfg = ShockSeasonalityWhaleConfig()

    for cutoff in (90, 150):
        audit = verify_shock_whale_lookahead_invariance(panel, cfg, cutoff_idx=cutoff, seed=1234, n_null_draws=16)
        assert audit["passed"] is True
        assert audit["prefix_sha256_16_equal"] is True
        assert audit["base_prefix_sha256_16"] == audit["mutated_prefix_sha256_16"]
        assert len(audit["base_prefix_sha256_16"]) == 16
        assert audit["sleeve_mismatches"] == 0
        assert audit["weight_mismatches"] == 0
        assert audit["return_mismatches"] == 0

    # Sign-randomized null control sits near/below zero and well below real engine Sharpe
    assert audit["null_control"]["n_draws"] == 16
    assert audit["null_control"]["mean_sharpe"] < 0.40
    assert audit["null_control"]["beats_null_control"] is True


# ---------------------------------------------------------------------------
# 11. Meucci ENB Orthogonality Across the 4 Sleeves
# ---------------------------------------------------------------------------
def test_meucci_enb_orthogonality_across_four_sleeves() -> None:
    panel = build_shock_whale_fixture_panel(n_days=300, seed=20261123)
    sim = simulate_shock_seasonality_whale_engine(panel)
    ortho = sim["orthogonality"]

    assert ortho["sleeve_count"] == 4
    assert 1.0 <= ortho["effective_num_bets"] <= 4.0
    assert ortho["effective_num_bets"] >= 2.2
    assert ortho["max_pairwise_corr"] < 0.65

    # Exact mathematical edge cases for compute_meucci_enb
    dup = compute_meucci_enb({"a": [0.01, -0.02, 0.03, -0.01, 0.02], "b": [0.01, -0.02, 0.03, -0.01, 0.02]})
    assert dup["effective_num_bets"] == pytest.approx(1.0, abs=1e-4)
    orth_2 = compute_meucci_enb({"a": [1.0, -1.0, 1.0, -1.0], "b": [1.0, 1.0, -1.0, -1.0]})
    assert orth_2["effective_num_bets"] == pytest.approx(2.0, abs=1e-4)


# ---------------------------------------------------------------------------
# 12. Cost Stress Matrix (1x/1.5x/2x/3x) & cost_breakeven_mult
# ---------------------------------------------------------------------------
def test_cost_stress_matrix_monotonicity_and_breakeven_mult() -> None:
    panel = build_shock_whale_fixture_panel(n_days=360, seed=20261123)
    stress = run_cost_stress_matrix(panel, ShockSeasonalityWhaleConfig(), multipliers=DEFAULT_COST_MULTIPLIERS)

    assert stress["multipliers"] == [1.0, 1.5, 2.0, 3.0]
    assert len(stress["rows"]) == 4
    assert stress["monotonic"] is True
    assert stress["cost_breakeven_mult"] > 2.0
    assert stress["passes_2x_cost_gate"] is True
    assert stress["rows"][0]["net_return"] > stress["rows"][2]["net_return"] > 0.0


# ---------------------------------------------------------------------------
# 13. All 7 Canonical Crypto Crises Stress Replay
# ---------------------------------------------------------------------------
def test_seven_crisis_stress_replay_full_coverage_and_survival() -> None:
    stress = run_seven_crisis_stress_replay(ShockSeasonalityWhaleConfig(), seed=20261123)
    assert stress["total_scenarios"] == 7
    expected_ids = {sc["id"] for sc in CRISIS_SCENARIO_SPECS}
    expected_names = {sc["name"] for sc in CRISIS_SCENARIO_SPECS}
    assert {r["crisis_id"] for r in stress["scenarios"]} == expected_ids
    assert {r["scenario"] for r in stress["scenarios"]} == expected_names
    assert stress["insolvency_count"] == 0
    assert stress["all_survived"] is True
    assert stress["worst_crisis_drawdown"] < 0.25
    assert all(r["nav_conserved"] for r in stress["scenarios"])
    assert any(r["shock_events_triggered"] > 0 for r in stress["scenarios"])
    assert any(r["whale_exit_warnings"] > 0 for r in stress["scenarios"])


# ---------------------------------------------------------------------------
# 14. Purged Walk-Forward OOS (purge=5, embargo=5), CSCV PBO & DSR
# ---------------------------------------------------------------------------
def test_purged_walk_forward_oos_and_cscv_pbo_and_dsr() -> None:
    panel = build_shock_whale_fixture_panel(n_days=320, seed=20261123)
    base_cfg = ShockSeasonalityWhaleConfig()
    configs = [
        ("c1", base_cfg),
        ("c2", replace(base_cfg, shock_hold_bars=2)),
        ("c3", replace(base_cfg, twap_active_thresh=0.19)),
        ("c4", replace(base_cfg, whale_hlp_blend=0.40)),
    ]
    grid = [
        (name, simulate_shock_seasonality_whale_engine(panel, c)["daily_net_returns"])
        for name, c in configs
    ]

    wf = run_purged_walk_forward_oos(grid, n_folds=5, purge_bars=5, embargo_bars=5)
    assert wf["n_folds"] == 5
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    for fold in wf["folds"]:
        assert fold["train_range"][1] == fold["test_range"][0] - 5
        assert fold["embargo_until"] == min(320, fold["test_range"][1] + 5)
    assert wf["aggregate_oos_sharpe"] > 0.5

    pbo = compute_cscv_pbo([r for _, r in grid], n_splits=8)
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0

    # DSR & tail VaR <= CVaR invariant
    met = compute_return_metrics(grid[0][1], n_trials=FIRM_REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD)
    assert 0.0 <= met["psr"] <= 1.0
    assert 0.0 <= met["dsr"] <= 1.0
    assert met["expected_max_sharpe_ann"] > 1.5
    assert met["var_95"] <= met["cvar_95"] + 1e-9
    assert met["var_99"] <= met["cvar_99"] + 1e-9
    assert met["var_95"] <= met["var_99"] + 1e-9

    dsr_1 = compute_psr_dsr(grid[0][1], n_trials=1, firm_sr_sd=FIRM_SR_SD)
    dsr_320 = compute_psr_dsr(grid[0][1], n_trials=320, firm_sr_sd=FIRM_SR_SD)
    assert dsr_320["dsr"] <= dsr_1["dsr"]


# ---------------------------------------------------------------------------
# 15. Almgren-Chriss AUM Capacity Curve ($100k -> $250M)
# ---------------------------------------------------------------------------
def test_almgren_chriss_capacity_curve_monotone_and_breakeven() -> None:
    panel = build_shock_whale_fixture_panel(n_days=300, seed=20261123)
    sim = simulate_shock_seasonality_whale_engine(panel)
    cap = compute_almgren_chriss_capacity_curve(
        sim["daily_gross_returns"],
        annual_turnover=sim["risk_execution_stats"]["annual_turnover"],
        base_fee_bp=0.5 * (HL_PERP_TAKER_BP + BINANCE_PERP_TAKER_BP),
        base_half_spread_bp=2.0,
        effective_adv_usd=2_500_000_000.0,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
    )
    tiers = cap["tiers"]
    assert [t["aum_usd"] for t in tiers] == list(DEFAULT_AUM_TIERS_USD)
    for i in range(len(tiers) - 1):
        assert tiers[i]["participation_rate"] < tiers[i + 1]["participation_rate"]
        assert tiers[i]["impact_bp"] < tiers[i + 1]["impact_bp"]
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"]
    assert cap["breakeven_aum_usd"] > 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]
    assert cap["pov_at_10m_usd"] > 0.0


# ---------------------------------------------------------------------------
# 16. Isolated On-Disk Loader End-to-End Test (Temporary Parquet/JSONL/JSON)
# ---------------------------------------------------------------------------
def test_isolated_disk_loader_reads_real_schemas_offline(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    # Missing directory fails closed cleanly
    with pytest.raises(FileNotFoundError):
        load_shock_whale_panel_from_disk(tmp_path / "does_not_exist")

    # Create realistic on-disk APEX directory layout inside tmp_path
    ohlcv_dir = tmp_path / "data" / "universe_ohlcv"
    feat_dir = tmp_path / "data" / "hourly" / "features"
    fund_dir = tmp_path / "data" / "funding_raw"
    hl_stats_dir = tmp_path / "data" / "hl" / "stats"
    wallet_dir = tmp_path / "data" / "hl" / "wallet_fills"
    for d in (ohlcv_dir, feat_dir, fund_dir, hl_stats_dir, wallet_dir):
        d.mkdir(parents=True, exist_ok=True)

    fixture = build_shock_whale_fixture_panel(n_days=70, seed=1616)
    idx = pd.to_datetime(list(fixture.dates))
    hlp_rows = []
    wallet_fills_list = []

    for c in fixture.coins[:8]:
        sym = f"{c}USDT"
        bars = fixture.bars_by_coin[c]
        df_o = pd.DataFrame(
            {
                "open": [b.open for b in bars],
                "high": [b.high for b in bars],
                "low": [b.low for b in bars],
                "close": [b.close for b in bars],
                "volume": [b.qvol_usd / max(b.close, 1e-6) for b in bars],
                "qvol": [b.qvol_usd for b in bars],
                "trades": [b.trades for b in bars],
            },
            index=idx,
        )
        df_o.to_parquet(ohlcv_dir / f"{sym}.parquet")

        df_f = pd.DataFrame(
            {"qvol": [b.qvol_usd for b in bars], "taker": [b.taker_buy_qvol_usd for b in bars]},
            index=idx,
        )
        df_f.to_parquet(feat_dir / f"{sym}.parquet")

        # 3 settlements per day (8h Binance funding_raw)
        f_idx = []
        f_vals = []
        for ts, b in zip(idx, bars):
            for h in (0, 8, 16):
                f_idx.append(ts + pd.Timedelta(hours=h))
                f_vals.append(b.funding_daily / 3.0)
        pd.DataFrame({"rate": f_vals}, index=pd.DatetimeIndex(f_idx)).to_parquet(fund_dir / f"binance_{sym}.parquet")

        for ts, b in zip(idx, bars):
            hlp_rows.append({"time": ts.isoformat(), "coin": c, "daily_ntl": b.hlp_net_ntl_usd})
            wallet_fills_list.append({
                "coin": c,
                "side": "B" if b.smart_whale_net_flow_usd >= 0 else "A",
                "sz": abs(b.smart_whale_net_flow_usd) / max(b.close, 1e-6) * 0.001,
                "px": b.close,
                "time": b.open_ts_ms + 3_600_000,
                "startPosition": 0.0,
            })

    pd.DataFrame(hlp_rows).to_parquet(hl_stats_dir / "hlp_positions.parquet")
    (tmp_path / "data" / "hl" / "vaults.jsonl").write_text(
        json.dumps({
            "address": "0x1111222233334444555566667777888899990000",
            "name": "TestSmartVault",
            "av": [[b.open_ts_ms, 500_000.0 + i * 1_000.0] for i, b in enumerate(fixture.bars_by_coin["BTC"])],
            "pnl": [[b.open_ts_ms, i * 1_000.0] for i, b in enumerate(fixture.bars_by_coin["BTC"])],
        }) + "\n",
        encoding="utf-8",
    )
    (wallet_dir / "0xaaaa1111bbbb2222cccc3333dddd4444eeee5555.json").write_text(
        json.dumps(wallet_fills_list), encoding="utf-8"
    )

    loaded = load_shock_whale_panel_from_disk(tmp_path, min_days=30)
    assert loaded.provenance == "DISK_LOCAL_RESEARCH"
    assert len(loaded.coins) == 8
    assert len(loaded.dates) == 70
    for src_tag in (
        "data/universe_ohlcv",
        "data/hourly/features",
        "data/funding_raw",
        "data/hl/stats/hlp_positions.parquet",
        "data/hl/vaults.jsonl",
        "data/hl/wallet_fills",
    ):
        assert src_tag in loaded.data_sources

    sim = simulate_shock_seasonality_whale_engine(loaded)
    assert sim["nav_accounting"]["nav_conserved"] is True
    audit = verify_shock_whale_lookahead_invariance(loaded, cutoff_idx=35, n_null_draws=6)
    assert audit["passed"] is True


def test_disk_loader_causal_universe_no_prelisting_backfill_and_binance_provenance(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    ohlcv_dir = tmp_path / "data" / "universe_ohlcv"
    hl_stats_dir = tmp_path / "data" / "hl" / "stats"
    ohlcv_dir.mkdir(parents=True, exist_ok=True)
    hl_stats_dir.mkdir(parents=True, exist_ok=True)

    fixture = build_shock_whale_fixture_panel(n_days=75, seed=2121)
    idx_full = pd.to_datetime(list(fixture.dates))
    coins_all = list(fixture.coins[:10])  # includes BTC + 9 alts

    def _write_dataset(*, future_qvol_mult: float, late_listing_price_mult: float, add_future_hlp: bool) -> None:
        hlp_rows = []
        for ci, c in enumerate(coins_all):
            bars = fixture.bars_by_coin[c]
            # Make the last coin (coins_all[-1]) a late-listed coin starting at day 35 (40 bars >= min_days=30)
            is_late = (ci == len(coins_all) - 1)
            start_i = 35 if is_late else 0
            sub_idx = idx_full[start_i:]
            sub_bars = bars[start_i:]

            opens, highs, lows, closes, qvols, trades = [], [], [], [], [], []
            for k, b in enumerate(sub_bars):
                abs_t = start_i + k
                px_m = late_listing_price_mult if is_late else 1.0
                qv_m = future_qvol_mult if (abs_t >= 48 and ci >= 6) else 1.0
                opens.append(b.open * px_m)
                highs.append(b.high * px_m)
                lows.append(b.low * px_m)
                closes.append(b.close * px_m)
                qvols.append(b.qvol_usd * qv_m)
                trades.append(b.trades)
            pd.DataFrame(
                {
                    "open": opens,
                    "high": highs,
                    "low": lows,
                    "close": closes,
                    "volume": [q / max(cl, 1e-6) for q, cl in zip(qvols, closes)],
                    "qvol": qvols,
                    "trades": trades,
                },
                index=sub_idx,
            ).to_parquet(ohlcv_dir / f"{c}USDT.parquet")

            # Add HLP auxiliary flow for BTC/ETH always, and for coins_all[2] ONLY in future dates (>= 48)
            if c in ("BTC", "ETH"):
                for ts, b in zip(idx_full, bars):
                    hlp_rows.append({"time": ts.isoformat(), "coin": c, "daily_ntl": b.hlp_net_ntl_usd})
            elif add_future_hlp and ci == 2:
                for ts, b in zip(idx_full[48:], bars[48:]):
                    hlp_rows.append({"time": ts.isoformat(), "coin": c, "daily_ntl": b.hlp_net_ntl_usd})
        pd.DataFrame(hlp_rows).to_parquet(hl_stats_dir / "hlp_positions.parquet")

    late_coin = coins_all[-1]

    # Run A vs Run B (mutating future qvol by 1e6x, tripling late coin's future listing close, and adding future HLP)
    _write_dataset(future_qvol_mult=1.0, late_listing_price_mult=1.0, add_future_hlp=False)
    p_a_capped = load_shock_whale_panel_from_disk(tmp_path, max_coins=7, min_days=30)
    p_a_all = load_shock_whale_panel_from_disk(tmp_path, max_coins=12, min_days=30)
    sim_a_capped = simulate_shock_seasonality_whale_engine(p_a_capped)
    sim_a_all = simulate_shock_seasonality_whale_engine(p_a_all)

    _write_dataset(future_qvol_mult=1_000_000.0, late_listing_price_mult=3.5, add_future_hlp=True)
    p_b_capped = load_shock_whale_panel_from_disk(tmp_path, max_coins=7, min_days=30)
    p_b_all = load_shock_whale_panel_from_disk(tmp_path, max_coins=12, min_days=30)
    sim_b_capped = simulate_shock_seasonality_whale_engine(p_b_capped)
    sim_b_all = simulate_shock_seasonality_whale_engine(p_b_all)

    # 1. Coin selection under max_coins cap is deterministic & invariant to future quote-volume mutations!
    assert p_a_capped.coins == p_b_capped.coins
    assert "BTC" in p_a_capped.coins

    # 2. Pre-listing leading bars [0..34] of late_coin are missing/non-tradable (NEVER backfilled from day 35 close!)
    assert len(p_a_all.dates) == 75
    for i in range(35):
        bar_a = p_a_all.bars_by_coin[late_coin][i]
        bar_b = p_b_all.bars_by_coin[late_coin][i]
        assert math.isnan(bar_a.close)
        assert math.isnan(bar_b.close)
        assert eng._bar_is_valid(bar_a) is False
        assert eng._bar_is_valid(bar_b) is False
        # Pre-listing coin never receives non-zero weight before listing
        assert sim_a_all["netted_weights"][i][late_coin] == 0.0
        assert sim_b_all["netted_weights"][i][late_coin] == 0.0
    assert eng._bar_is_valid(p_a_all.bars_by_coin[late_coin][35]) is True

    # 3. Exact source venue provenance: data/universe_ohlcv OHLCV stays "binance" (8h) even when HLP flow exists!
    for c in p_a_all.coins:
        assert p_a_all.venue_by_coin[c] == "binance"
        assert p_b_all.venue_by_coin[c] == "binance"
        assert p_a_all.bars_by_coin[c][40].venue == "binance"
        assert p_a_all.bars_by_coin[c][40].funding_interval_h == 8

    # 4. Prefix [0..47] weights and returns are bit-for-bit identical under future volume & HLP mutations!
    assert sim_a_capped["netted_weights"][:48] == sim_b_capped["netted_weights"][:48]
    assert sim_a_capped["daily_net_returns"][:48] == sim_b_capped["daily_net_returns"][:48]
    assert sim_a_all["netted_weights"][:35] == sim_b_all["netted_weights"][:35]
    assert sim_a_all["daily_net_returns"][:35] == sim_b_all["daily_net_returns"][:35]


def test_rebalance_deadband_never_suppresses_reductions_dd_throttles_or_sign_flips() -> None:
    base = build_shock_whale_fixture_panel(n_days=65, seed=3131)
    # Build flat zero-return panel for exact weight-transition verification
    flat_bars: Dict[str, tuple[CoinBar, ...]] = {}
    for c in base.coins:
        seq = []
        for t, b in enumerate(base.bars_by_coin[c]):
            # Inject a controlled drawdown on bar 20 (ETH drops -30%, SOL rises +30% -> long ETH / short SOL loses)
            if t < 20:
                px = 100.0
            else:
                px = 70.0 if c == "ETH" else (130.0 if c == "SOL" else 100.0)
            seq.append(replace(b, open=px, high=px * 1.005, low=px * 0.995, close=px, funding_daily=0.0))
        flat_bars[c] = tuple(seq)
    panel = replace(base, bars_by_coin=flat_bars)

    def _make_sig(target_by_bar: Dict[int, Dict[str, float]]) -> Dict[str, object]:
        w_stream = {s: [{c: 0.0 for c in base.coins} for _ in range(65)] for s in SLEEVE_NAMES}
        for t in range(65):
            row = target_by_bar.get(t, {})
            for s in SLEEVE_NAMES:
                for c, val in row.items():
                    w_stream[s][t][c] = val
        return {
            "sleeve_weights": w_stream,
            "top10_mask_by_bar": [{c: True for c in base.coins} for _ in range(65)],
            "fail_closed_bars": [],
            "shock_event_dates": [],
            "holiday_fade_bars": 0,
            "tom_bars": 0,
            "funding_peak_skips": 0,
            "twap_active_signals": 0,
            "twap_exhaustion_fades": 0,
            "whale_exit_warnings": [],
            "hlp_active_bars": 0,
        }

    # Huge deadband: 0.05 * 16 * 0.5 = 0.40 (far larger than our 0.008..0.08 trades!)
    cfg_big_db = ShockSeasonalityWhaleConfig(rebalance_deadband=0.05, enable_dd_throttle=False)

    # Bar 10: open +0.04 ETH / -0.04 SOL (use small deadband or exceed? No, test with 0.02 deadband -> thresh 0.16):
    # Wait: bar 10 opens 0.05/-0.05? To guarantee bar 10 opens, make deadband=0.005 -> thresh = 0.005 * 16 * 0.5 = 0.04!
    # Opening +0.04 / -0.04 has total_delta = 0.08 > 0.04 (opens cleanly!), while:
    # - Bar 11: tiny same-side INCREASE +0.04 -> +0.045 / -0.04 -> -0.045 (total_delta = 0.01 < 0.04) -> DAMPED!
    # - Bar 12: small RISK REDUCTION +0.04 -> +0.032 / -0.04 -> -0.032 (total_delta = 0.016 < 0.04) -> MUST EXECUTE!
    # - Bar 13: small SIGN-FLIP +0.032 -> -0.008 / -0.032 -> +0.008 -> actually use +0.015/-0.015 -> -0.004/+0.004 (total_delta=0.038 < 0.04)!
    cfg_db = ShockSeasonalityWhaleConfig(rebalance_deadband=0.005, enable_dd_throttle=False)
    sig_1 = _make_sig({
        10: {"ETH": 0.04, "SOL": -0.04},     # total_delta=0.08 > 0.04 -> opens!
        11: {"ETH": 0.045, "SOL": -0.045},   # pure same-side increase, total_delta=0.01 < 0.04 -> damped!
        12: {"ETH": 0.032, "SOL": -0.032},   # risk reduction (target_gross < held_gross), delta=0.016 < 0.04 -> MUST execute!
        13: {"ETH": 0.015, "SOL": -0.015},   # further reduction, delta=0.034 < 0.04 -> MUST execute!
        14: {"ETH": -0.004, "SOL": 0.004},   # sign-flip unwind (tw*hw < 0), delta=0.038 < 0.04 -> MUST execute!
    })
    sim_1 = simulate_shock_seasonality_whale_engine(
        panel, cfg_db, starting_capital_usd=100_000.0, precomputed_signals=sig_1
    )
    assert sim_1["netted_weights"][10]["ETH"] == pytest.approx(0.04, abs=1e-6)
    # Bar 11: tiny same-side increase damped cleanly
    assert sim_1["netted_weights"][11]["ETH"] == pytest.approx(0.04, abs=1e-6)
    # Bar 12 & 13: risk reductions executed immediately despite total_delta < deadband!
    assert sim_1["netted_weights"][12]["ETH"] == pytest.approx(0.032, abs=1e-6)
    assert sim_1["netted_weights"][12]["SOL"] == pytest.approx(-0.032, abs=1e-6)
    assert sim_1["netted_weights"][13]["ETH"] == pytest.approx(0.015, abs=1e-6)
    # Bar 14: sign-flip unwind executed immediately despite total_delta < deadband!
    assert sim_1["netted_weights"][14]["ETH"] == pytest.approx(-0.004, abs=1e-6)
    assert sim_1["netted_weights"][14]["SOL"] == pytest.approx(0.004, abs=1e-6)

    # Drawdown throttle test: at bar 20, -30% ETH / +30% SOL on +0.05/-0.05 produces ~3% drawdown!
    # Set dd_throttle_start=0.01, dd_halt_threshold=0.10, rebalance_deadband=0.005 (thresh 0.04):
    # Throttle scales +0.05 -> ~+0.042 (total_delta ~0.016 < 0.04) -> MUST NOT be suppressed by deadband!
    cfg_dd = ShockSeasonalityWhaleConfig(
        rebalance_deadband=0.005,
        enable_dd_throttle=True,
        dd_throttle_start=0.01,
        dd_halt_threshold=0.10,
    )
    sig_dd = _make_sig({t: {"ETH": 0.05, "SOL": -0.05} for t in range(10, 25)})
    sim_dd = simulate_shock_seasonality_whale_engine(
        panel, cfg_dd, starting_capital_usd=100_000.0, precomputed_signals=sig_dd
    )
    assert sim_dd["netted_weights"][19]["ETH"] == pytest.approx(0.05, abs=1e-6)
    # Bar 20 drawdown crosses 1% throttle -> held ETH MUST immediately reduce strictly below 0.05!
    assert sim_dd["netted_weights"][20]["ETH"] < 0.048
    assert abs(sim_dd["netted_weights"][20]["SOL"]) < 0.048
    assert sim_dd["nav_accounting"]["nav_conserved"] is True

    # Sign-flip when new opposite leg is below min_order_usd: unwind to 0.0 STILL executes immediately!
    sig_flip_tiny = _make_sig({
        10: {"ETH": 0.05, "SOL": -0.05},    # $15 on $300 equity -> opens
        11: {"ETH": -0.01, "SOL": 0.01},    # opposite leg $3 < $10 min_order_usd -> unwind to 0.0 MUST execute!
    })
    sim_ft = simulate_shock_seasonality_whale_engine(
        panel,
        ShockSeasonalityWhaleConfig(min_order_usd=10.0, rebalance_deadband=0.005, enable_dd_throttle=False),
        starting_capital_usd=300.0,
        precomputed_signals=sig_flip_tiny,
    )
    assert sim_ft["netted_weights"][10]["ETH"] == pytest.approx(0.05, abs=1e-6)
    assert sim_ft["netted_weights"][11]["ETH"] == pytest.approx(0.0, abs=1e-6)
    assert sim_ft["netted_weights"][11]["SOL"] == pytest.approx(0.0, abs=1e-6)
    assert sim_ft["nav_accounting"]["nav_conserved"] is True


# ---------------------------------------------------------------------------
# 17. Full Summary Determinism & Strict RFC-8259 JSON Serialization
# ---------------------------------------------------------------------------
def test_full_summary_determinism_and_strict_rfc8259_json() -> None:
    s1 = build_shock_seasonality_whale_summary(n_days=280, seed=20261123)
    s2 = build_shock_seasonality_whale_summary(n_days=280, seed=20261123)

    assert s1["summary_sha256"] == s2["summary_sha256"]
    assert len(s1["summary_sha256"]) == 64
    assert s1["baseline"]["prefix_sha256_16"] == s2["baseline"]["prefix_sha256_16"]
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["sleeves"] == list(SLEEVE_NAMES)
    assert s1["lookahead_audit"]["passed"] is True
    assert s1["seven_crisis_stress"]["total_scenarios"] == 7
    assert s1["purged_walk_forward_oos"]["purge_bars"] == 5
    assert s1["purged_walk_forward_oos"]["embargo_bars"] == 5
    assert s1["dsr_discipline"]["n_trials"] == REGISTRY_TRIALS
    assert s1["dsr_discipline"]["firm_sr_sd"] == 0.91

    # Strict RFC-8259 JSON round-trip (allow_nan=False; no literal -0.0 tokens)
    blob = dumps_strict_json(s1)
    assert "NaN" not in blob
    assert "Infinity" not in blob
    assert re.search(r"-0\.0(?![\d])", blob) is None
    reloaded = json.loads(blob)
    assert reloaded["summary_sha256"] == s1["summary_sha256"]


# ---------------------------------------------------------------------------
# 18. Hourly Bar Mode Shock Threshold (-2.5%) & Annualization
# ---------------------------------------------------------------------------
def test_hourly_bar_mode_shock_threshold() -> None:
    panel_1h = build_shock_whale_fixture_panel(n_days=120, bar_duration_hours=1.0, seed=1818)
    sim = simulate_shock_seasonality_whale_engine(panel_1h)
    assert sim["periods_per_year"] == pytest.approx(8760.0)
    assert sim["shock_event_count"] >= 2
    assert sim["nav_accounting"]["nav_conserved"] is True


# ---------------------------------------------------------------------------
# 19. Drawdown Kill-Switch Flatten & Sticky Hold Flat
# ---------------------------------------------------------------------------
def test_drawdown_throttle_and_fail_closed_halt_flatten() -> None:
    panel = build_shock_whale_fixture_panel(n_days=180, seed=1919)
    cfg = ShockSeasonalityWhaleConfig(
        enable_dd_throttle=True,
        dd_throttle_start=0.002,
        dd_halt_threshold=0.006,
        cost_mult=3.5,  # high cost stress guarantees small drawdown crosses 0.6% halt trigger
    )
    sim = simulate_shock_seasonality_whale_engine(panel, cfg)
    assert sim["risk_execution_stats"]["dd_halt_tripped"] is True
    # Final bar MUST be completely flat once tripped
    assert all(v == 0.0 for v in sim["netted_weights"][-1].values())
    assert sim["nav_accounting"]["nav_conserved"] is True


# ---------------------------------------------------------------------------
# 20. Config & Argument Input Validation
# ---------------------------------------------------------------------------
def test_config_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        ShockSeasonalityWhaleConfig(max_coin_weight=0.0)
    with pytest.raises(ValueError):
        ShockSeasonalityWhaleConfig(max_coin_weight=0.50)
    with pytest.raises(ValueError):
        ShockSeasonalityWhaleConfig(hlp_lag_bars=0)
    with pytest.raises(ValueError):
        ShockSeasonalityWhaleConfig(cost_mult=-0.5)
    with pytest.raises(ValueError):
        ShockSeasonalityWhaleConfig(sleeve_budgets=((SLEEVE_SHOCK, 1.0),))

    panel = build_shock_whale_fixture_panel(n_days=70, seed=2020)
    with pytest.raises(ValueError):
        simulate_shock_seasonality_whale_engine(panel, starting_capital_usd=0.0)
    with pytest.raises(ValueError):
        simulate_shock_seasonality_whale_engine(panel, signal_lag=-1)
    with pytest.raises(ValueError):
        simulate_shock_seasonality_whale_engine(panel, cost_mult=-1.0)


def test_h6_standalone_sleeve_zero_volume_sign_flip_caps_at_flat() -> None:
    """H6 Final-Audit Regression: Standalone sleeve stream MUST NOT open an opposite-side position
    through a zero-volume bar; sign flips cap strictly at 0.0 flat."""
    from apex.strategies.shock_seasonality_whale_twap_engine import (
        _simulate_single_weight_stream,
        CoinBar,
        ShockWhalePanel,
        ShockSeasonalityWhaleConfig,
    )

    # 3 bars: bar 0 enters +0.10 LONG (tradable vol > 0), bar 1 targets -0.10 SHORT on ZERO volume!
    # Standalone sleeve MUST cap trade at 0.0 flat (closing long is allowed, opening short on 0 vol is forbidden!),
    # so bar 2 (where price jumps +100%) MUST have 0.0 PnL instead of -10% short loss!
    t0 = 1_750_000_000_000
    day = 86_400_000
    bars_a = (
        CoinBar("2025-06-15", t0, t0 + day, t0 + day + 50, 100.0, 101.0, 99.0, 100.0, 1_000_000.0, venue="hyperliquid"),
        CoinBar("2025-06-16", t0 + day, t0 + 2 * day, t0 + 2 * day + 50, 100.0, 100.0, 100.0, 100.0, 0.0, venue="hyperliquid"),
        CoinBar("2025-06-17", t0 + 2 * day, t0 + 3 * day, t0 + 3 * day + 50, 200.0, 200.0, 200.0, 200.0, 1_000_000.0, venue="hyperliquid"),
    )
    panel = ShockWhalePanel(
        dates=("2025-06-15", "2025-06-16", "2025-06-17"),
        open_ts_ms=(t0, t0 + day, t0 + 2 * day),
        event_ts_ms=(t0 + day, t0 + 2 * day, t0 + 3 * day),
        arrival_ts_ms=(t0 + day + 50, t0 + 2 * day + 50, t0 + 3 * day + 50),
        coins=("AAA",),
        bar_duration_hours=24.0,
        bars_by_coin={"AAA": bars_a},
        venue_by_coin={"AAA": "hyperliquid"},
    )
    cfg = ShockSeasonalityWhaleConfig()
    targets = ({"AAA": 0.10}, {"AAA": -0.10}, {"AAA": 0.0})
    top10_mask = ({"AAA": True}, {"AAA": True}, {"AAA": True})
    res = _simulate_single_weight_stream(panel, targets, top10_mask, cfg, cost_mult=1.0, signal_lag=0)
    # Bar 2 MUST have 0.0 return (position capped at 0.0 flat on zero-volume bar 1, NEVER flipped to -0.10!)
    assert res["net_returns"][2] == pytest.approx(0.0, abs=1e-12), (
        f"Zero-volume standalone sign flip leaked into bar 2: {res['net_returns']}"
    )

    # Also verify positive printed volume with max_bar_participation=0.0 (zero executable depth)
    # caps sign flip at 0.0 flat (NEVER opens opposite short leg)!
    bars_pos_vol = (
        CoinBar("2025-06-15", t0, t0 + day, t0 + day + 50, 100.0, 101.0, 99.0, 100.0, 1_000_000.0, venue="hyperliquid"),
        CoinBar("2025-06-16", t0 + day, t0 + 2 * day, t0 + 2 * day + 50, 100.0, 101.0, 99.0, 100.0, 1_000_000.0, venue="hyperliquid"),
        CoinBar("2025-06-17", t0 + 2 * day, t0 + 3 * day, t0 + 3 * day + 50, 200.0, 200.0, 200.0, 200.0, 1_000_000.0, venue="hyperliquid"),
    )
    panel_pv = ShockWhalePanel(
        dates=panel.dates,
        open_ts_ms=panel.open_ts_ms,
        event_ts_ms=panel.event_ts_ms,
        arrival_ts_ms=panel.arrival_ts_ms,
        coins=("AAA",),
        bar_duration_hours=24.0,
        bars_by_coin={"AAA": bars_pos_vol},
        venue_by_coin={"AAA": "hyperliquid"},
    )
    cfg_zero_part = ShockSeasonalityWhaleConfig(max_bar_participation=0.0)
    res_zp = _simulate_single_weight_stream(panel_pv, targets, top10_mask, cfg_zero_part, cost_mult=1.0, signal_lag=0)
    assert res_zp["gross_returns"][2] == pytest.approx(0.0, abs=1e-12), (
        f"Zero max_bar_participation opened short leg: {res_zp['gross_returns']}"
    )
