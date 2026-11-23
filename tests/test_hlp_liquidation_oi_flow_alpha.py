"""Institutional verification suite for APEX Wave 17 Engine #5:
Hyperliquid HLP Vault Counter-Position, Open-Interest Crowding &
Liquidation-Cascade Exhaustion Alpha Engine (`hlp_liquidation_oi_flow_alpha`).
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import sys

import pandas as pd
import pytest

from apex.strategies import hlp_liquidation_oi_flow_alpha as eng
from apex.strategies.hlp_liquidation_oi_flow_alpha import (
    CANONICAL_CRISIS_SPECS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    ENGINE_ID,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HL_NON_TOP10_SLIP_BP,
    HL_PERP_MAKER_BP,
    HL_PERP_TAKER_BP,
    HL_TOP10_SLIP_BP,
    LIVE_ORDER_CAPABLE,
    MAINNET_MAX_COIN_CAP,
    MAINNET_MAX_GROSS_CAP,
    SLEEVE_HLP,
    SLEEVE_LIQ,
    SLEEVE_NAMES,
    SLEEVE_OI,
    DailyCoinBar,
    HlpOiFlowConfig,
    HlpOiPanel,
    build_hlp_oi_fixture_panel,
    build_hlp_oi_flow_summary,
    compute_cscv_pbo,
    compute_hlp_oi_capacity_curve,
    compute_meucci_enb,
    compute_return_metrics,
    dumps_strict_json,
    generate_hlp_oi_signals_causal,
    live_order_capable,
    load_hlp_oi_panel_from_disk,
    run_hlp_oi_cost_stress,
    run_hlp_oi_purged_wf_oos,
    run_hlp_oi_seven_crisis_stress,
    simulate_hlp_oi_flow_engine,
    verify_hlp_oi_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS


def _date_list(n_days: int, start: str = "2025-01-01") -> tuple[str, ...]:
    base = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return tuple((base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n_days))


def _make_bar(
    date_str: str,
    coin: str,
    *,
    close: float = 100.0,
    volume_usd: float = 50_000_000.0,
    hlp_daily_ntl: float = 0.0,
    hlp_daily_ntl_abs: float = 10_000.0,
    daily_notional_liquidated: float = 0.0,
    open_interest_usd: float = 40_000_000.0,
    daily_funding_rate: float = 0.1095 / 365.0,
    arrival_offset_ms: int = 86_400_000,
    half_spread_bp: float | None = None,
    available_depth_usd: float | None = None,
) -> DailyCoinBar:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    ev_ms = int(round(dt.timestamp() * 1000.0))
    return DailyCoinBar(
        date=date_str,
        event_ts_ms=ev_ms,
        arrival_ts_ms=ev_ms + arrival_offset_ms,
        coin=coin,
        close=close,
        volume_usd=volume_usd,
        hlp_daily_ntl=hlp_daily_ntl,
        hlp_daily_ntl_abs=max(abs(hlp_daily_ntl), hlp_daily_ntl_abs),
        daily_notional_liquidated=daily_notional_liquidated,
        open_interest_usd=open_interest_usd,
        daily_funding_rate=daily_funding_rate,
        half_spread_bp=half_spread_bp,
        available_depth_usd=available_depth_usd,
    )


# ---------------------------------------------------------------------------
# 1. Purity, Constitutional Safety & AST Invariants
# ---------------------------------------------------------------------------
def test_top_level_pure_stdlib_only_no_wall_clock_or_network() -> None:
    src_path = Path(eng.__file__).resolve()
    src_text = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src_text, filename=str(src_path))
    stdlib_names = set(sys.stdlib_module_names)
    forbidden_modules = {
        "os",
        "socket",
        "urllib",
        "http",
        "requests",
        "subprocess",
        "time",
        "pickle",
        "marshal",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
    }

    # Check top-level imports are 100% pure stdlib only (no pandas/numpy at top-level!)
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top_level_imports.add(node.module.split(".")[0])

    assert top_level_imports <= stdlib_names, f"Non-stdlib top-level imports: {top_level_imports - stdlib_names}"
    assert "pandas" not in top_level_imports
    assert "numpy" not in top_level_imports
    assert top_level_imports.isdisjoint(forbidden_modules)

    # Verify any lazy non-stdlib import (`pandas`) exists ONLY inside `load_hlp_oi_panel_from_disk`
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name != "load_hlp_oi_panel_from_disk":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import):
                    for alias in sub.names:
                        top = alias.name.split(".")[0]
                        assert top in stdlib_names, f"Non-stdlib import {top!r} in pure fn {node.name}"
                        assert top not in forbidden_modules
                elif isinstance(sub, ast.ImportFrom) and sub.module and getattr(sub, "module", None) != "apex.trials":
                    top = sub.module.split(".")[0]
                    assert top in stdlib_names, f"Non-stdlib import {top!r} in pure fn {node.name}"
                    assert top not in forbidden_modules

    # Verify zero datetime.now() / datetime.utcnow() wall-clock calls anywhere in module
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"now", "utcnow"}:
            raise AssertionError(f"Wall-clock datetime.{node.attr}() call found at line {node.lineno}")


def test_constitutional_safety_locks_and_live_permission_error() -> None:
    assert ENGINE_ID == "hlp_liquidation_oi_flow_alpha"
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)
    assert HL_PERP_TAKER_BP == pytest.approx(4.5)
    assert HL_PERP_MAKER_BP == pytest.approx(1.5)
    assert HL_TOP10_SLIP_BP == pytest.approx(2.0)
    assert HL_NON_TOP10_SLIP_BP == pytest.approx(6.0)
    assert MAINNET_MAX_COIN_CAP == pytest.approx(0.05)
    assert MAINNET_MAX_GROSS_CAP == pytest.approx(2.0)

    with pytest.raises(PermissionError):
        HlpOiFlowConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        HlpOiFlowConfig(live_order_capable=True)

    panel = build_hlp_oi_fixture_panel(n_days=60, n_coins=6, seed=7)
    with pytest.raises(PermissionError):
        generate_hlp_oi_signals_causal(panel, live=True)
    with pytest.raises(PermissionError):
        simulate_hlp_oi_flow_engine(panel, live=True)
    with pytest.raises(PermissionError):
        verify_hlp_oi_lookahead_invariance(panel, live=True)
    with pytest.raises(PermissionError):
        run_hlp_oi_cost_stress(panel, live=True)
    with pytest.raises(PermissionError):
        run_hlp_oi_seven_crisis_stress(live=True)
    with pytest.raises(PermissionError):
        build_hlp_oi_flow_summary(panel=panel, live=True)


# ---------------------------------------------------------------------------
# 2. The 3 Strictly Causal Orthogonal Microstructure Sleeves
# ---------------------------------------------------------------------------
def test_sleeve1_hlp_counter_retail_flow_direction_and_z_gate() -> None:
    dates = _date_list(45)
    coins = ("BTC", "ETH", "SOL", "ARB")
    bars_list = []
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            # Mildly oscillating baseline HLP inventory during warmup (t < 35)
            base_ntl = (1000.0 if (t % 2 == 0) else -1000.0) * (1.0 + 0.1 * idx)
            ntl = base_ntl
            ntl_abs = 5_000.0
            if t == 36 and c == "BTC":
                # Mild sub-threshold move (|z| < 1.25) -> must remain flat
                ntl = 1_100.0
                ntl_abs = 5_000.0
            elif t == 38 and c == "BTC":
                # Extreme positive HLP inventory (retail panic sold -> HLP long -> align LONG)
                ntl = 45_000.0
                ntl_abs = 48_000.0
            elif t == 38 and c == "ETH":
                # Extreme negative HLP inventory (retail FOMO bought -> HLP short -> align SHORT)
                ntl = -45_000.0
                ntl_abs = 48_000.0
            day[c] = _make_bar(
                d,
                c,
                close=100.0 * (1.0 + 0.002 * math.sin(t + idx)),
                hlp_daily_ntl=ntl,
                hlp_daily_ntl_abs=ntl_abs,
            )
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    cfg = HlpOiFlowConfig(hlp_z_threshold=1.25, hlp_hold_days=1)
    sig = generate_hlp_oi_signals_causal(panel, cfg)
    w_hlp = sig.sleeve_weights[SLEEVE_HLP]

    assert w_hlp[36]["BTC"] == 0.0, "Sub-threshold |z| < 1.25 must not trigger Sleeve 1"
    assert w_hlp[38]["BTC"] > 0.0, "Extreme positive HLP daily_ntl must produce LONG weight"
    assert w_hlp[38]["ETH"] < 0.0, "Extreme negative HLP daily_ntl must produce SHORT weight"
    assert w_hlp[38]["SOL"] == 0.0
    assert sig.diagnostics["hlp_triggers"] >= 2


def test_sleeve2_liquidation_cascade_rebound_fades_forced_washout() -> None:
    dates = _date_list(45)
    coins = ("BTC", "ETH", "SOL", "ARB")
    bars_list = []
    px = {c: 100.0 for c in coins}
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            if t > 0:
                px[c] = 100.0 * (1.0 + 0.008 * math.sin(0.7 * t + idx))
            liq = 50_000.0  # 0.1% of 50M ADV -> quiet
            if t == 36 and c == "SOL":
                # Forced long liquidation washout: -9% 1d drop + 5% ADV liquidated -> rebound LONG
                px[c] = px[c] * 0.91
                liq = 2_500_000.0
            elif t == 36 and c == "ARB":
                # Forced short-squeeze liquidation blowoff: +9% 1d spike + 5% ADV liquidated -> fade SHORT
                px[c] = px[c] * 1.09
                liq = 2_500_000.0
            day[c] = _make_bar(d, c, close=px[c], volume_usd=50_000_000.0, daily_notional_liquidated=liq)
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    cfg = HlpOiFlowConfig(liq_adv_threshold=0.025, liq_min_abs_ret_1d=0.045, liq_hold_days=1)
    sig = generate_hlp_oi_signals_causal(panel, cfg)
    w_liq = sig.sleeve_weights[SLEEVE_LIQ]

    assert w_liq[35]["SOL"] == 0.0
    assert w_liq[36]["SOL"] > 0.0, "Forced long-liquidation drop must trigger rebound LONG"
    assert w_liq[36]["ARB"] < 0.0, "Forced short-squeeze spike must trigger fade SHORT"
    assert w_liq[36]["BTC"] == 0.0


def test_sleeve2_falling_knife_crash_guard_damps_3d_drop_over_35pct() -> None:
    dates = _date_list(45)
    coins = ("BTC", "ETH", "SOL", "KNIFE")
    bars_list = []
    px = {c: 100.0 for c in coins}
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            if t > 0:
                if c == "KNIFE" and t in (34, 35, 36):
                    # 3 consecutive -18% drops -> 3d cumulative drop = 1 - 0.82^3 = 44.86% > 35%!
                    px[c] *= 0.82
                elif c == "SOL" and t == 36:
                    # Single-day contained forced liquidation (-9% 1d, ~-9% 3d < 20%)
                    px[c] *= 0.91
                else:
                    px[c] = 100.0 * (1.0 + 0.008 * math.sin(0.6 * t + idx))
            liq = 50_000.0
            if t == 36 and c in ("KNIFE", "SOL"):
                liq = 3_000_000.0  # 6% of 50M ADV
            day[c] = _make_bar(d, c, close=px[c], volume_usd=50_000_000.0, daily_notional_liquidated=liq)
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    cfg = HlpOiFlowConfig(falling_knife_3d_drop=0.35, falling_knife_floor_mult=0.0)
    sig = generate_hlp_oi_signals_causal(panel, cfg)
    w_liq = sig.sleeve_weights[SLEEVE_LIQ]

    assert w_liq[36]["SOL"] > 0.0, "Contained forced washout should enter rebound long"
    assert w_liq[36]["KNIFE"] == 0.0, "Falling-knife 3d drop > 35% must be fully damped to 0.0"
    assert sig.diagnostics["falling_knife_damped_events"] >= 1


def test_sleeve3_oi_crowding_flush_strictly_dollar_neutral() -> None:
    dates = _date_list(48)
    coins = ("BTC", "ETH", "SOL", "HYPE", "ARB", "OP")
    bars_list = []
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            oi = 40_000_000.0 * (1.0 + 0.04 * math.sin(t + idx))
            f_ann = 0.1095 + 0.02 * math.cos(t + idx)
            if t == 38 and c in ("HYPE", "SOL"):
                # Extreme OI/ADV z-score >> 1.5 + extreme positive funding (65%/yr) -> SHORT crowded longs
                oi = 120_000_000.0
                f_ann = 0.65
            elif t == 38 and c in ("ARB", "OP"):
                # Under-crowded negative funding (-25%/yr) -> LONG leg
                oi = 22_000_000.0
                f_ann = -0.25
            day[c] = _make_bar(
                d,
                c,
                close=100.0 * (1.0 + 0.01 * math.sin(0.5 * t + idx)),
                volume_usd=50_000_000.0,
                open_interest_usd=oi,
                daily_funding_rate=f_ann / 365.0,
            )
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    sig = generate_hlp_oi_signals_causal(panel, HlpOiFlowConfig(oi_z_threshold=1.5))
    w_oi = sig.sleeve_weights[SLEEVE_OI]

    assert w_oi[38]["HYPE"] < 0.0 and w_oi[38]["SOL"] < 0.0, "Crowded longs must be shorted"
    assert (w_oi[38]["ARB"] > 0.0 or w_oi[38]["OP"] > 0.0), "Under-crowded shorts must be longed"

    # Strict dollar neutrality on EVERY single day
    for t, wm in enumerate(w_oi):
        net_dollar = sum(wm.values())
        assert abs(net_dollar) < 1e-10, f"OI crowding sleeve violated dollar neutrality on bar {t}: {net_dollar}"
    assert sig.diagnostics["oi_sleeve_max_abs_net_dollar"] < 1e-10


# ---------------------------------------------------------------------------
# 3. Portfolio Caps, No-Mid-Fill Execution Realism & Exact Decimal NAV Conservation
# ---------------------------------------------------------------------------
def test_portfolio_risk_caps_5pct_coin_and_2x_gross_never_breached() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=220, n_coins=16, seed=2026)
    cfg = HlpOiFlowConfig(
        hlp_sleeve_budget=1.2,
        liq_sleeve_budget=1.2,
        oi_sleeve_budget=1.2,
        max_coin_weight=0.05,
        max_gross_leverage=2.0,
    )
    sim = simulate_hlp_oi_flow_engine(panel, cfg)

    assert sim["risk_bounds"]["observed_max_abs_coin_weight"] <= 0.05 + 1e-12
    assert sim["risk_bounds"]["observed_max_gross_leverage"] <= 2.0 + 1e-12
    for w_map in sim["target_weights_history"]:
        assert max(abs(v) for v in w_map.values()) <= 0.05 + 1e-12
        assert sum(abs(v) for v in w_map.values()) <= 2.0 + 1e-12


def test_no_mid_fill_execution_funding_sign_and_min_notional_reductions() -> None:
    # Build a 40-day panel with flat prices, strong positive funding on a short coin,
    # and a single Sleeve-1 trigger so we can verify exact funding sign + explicit costs.
    dates = _date_list(42)
    coins = ("BTC", "ETH", "SOL", "ARB")
    bars_list = []
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            ntl = 1000.0 if (t % 2 == 0) else -1000.0
            f_daily = 0.0
            if t == 35 and c == "BTC":
                # Extreme HLP short -> engine takes SHORT BTC at bar 35 close, held on bar 36
                ntl = -50_000.0
            if t == 36 and c == "BTC":
                # Positive funding rate (+1% daily) -> SHORT receives +w * f (> 0)!
                f_daily = 0.01
            day[c] = _make_bar(
                d,
                c,
                close=100.0 + (0.01 * (t % 3)),
                volume_usd=100_000_000.0,
                hlp_daily_ntl=ntl,
                hlp_daily_ntl_abs=max(abs(ntl), 5_000.0),
                daily_funding_rate=f_daily,
                half_spread_bp=2.0,
            )
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    cfg = HlpOiFlowConfig(hlp_hold_days=1, min_order_usd=10.0)
    sim = simulate_hlp_oi_flow_engine(panel, cfg, starting_capital_usd=100_000.0)

    assert sim["held_weights_history"][36]["BTC"] < 0.0, "Short BTC should be held on bar 36"
    assert Decimal(sim["cum_funding_pnl_usd_str"]) > Decimal("0.00"), "Short must RECEIVE positive funding"
    assert Decimal(sim["cost_breakdown"]["spread_cost_usd_str"]) > Decimal("0.00"), "No mid fills: spread > 0"
    assert Decimal(sim["cost_breakdown"]["fee_cost_usd_str"]) > Decimal("0.00"), "HL perp fee must be charged"
    assert Decimal(sim["cost_breakdown"]["slippage_cost_usd_str"]) > Decimal("0.00"), "Liquidity slippage must be charged"

    # Verify full close is NEVER blocked by $10 min_order_usd even on tiny capital
    sim_tiny = simulate_hlp_oi_flow_engine(panel, cfg, starting_capital_usd=500.0)
    assert sim_tiny["held_weights_history"][-1]["BTC"] == 0.0
    assert sim_tiny["nav_conservation_exact"] is True


def test_exact_decimal_nav_conservation_zero_cent_residual() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=260, n_coins=16, seed=4242)
    sim = simulate_hlp_oi_flow_engine(panel, starting_capital_usd=250_000.0)

    assert sim["nav_conservation_exact"] is True
    assert sim["nav_conservation_residual_usd_str"] == "0.00"
    assert sim["nav_conservation_residual_usd"] == 0.0

    start = Decimal(sim["starting_capital_usd_str"])
    end = Decimal(sim["final_nav_usd_str"])
    net = Decimal(sim["net_pnl_usd_str"])
    price_pnl = Decimal(sim["cum_price_pnl_usd_str"])
    fund_pnl = Decimal(sim["cum_funding_pnl_usd_str"])
    exec_cost = Decimal(sim["cum_exec_cost_usd_str"])

    assert end - start == net
    assert net == price_pnl + fund_pnl - exec_cost
    assert len(sim["daily_dates"]) == panel.n_days
    assert len(sim["daily_net_returns"]) == panel.n_days
    assert len(sim["prefix_sha256_16"]) == 16

    for s_name in SLEEVE_NAMES:
        assert sim["sleeve_attribution"][s_name]["nav_conservation_residual_usd_str"] == "0.00"


# ---------------------------------------------------------------------------
# 4. Mandatory Lookahead Shuffling Proof & Sign-Randomized Null Control
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_proof_and_null_control() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=340, n_coins=16, seed=20261123)
    cfg = HlpOiFlowConfig()

    proof1 = verify_hlp_oi_lookahead_invariance(panel, cfg, cutoff_idx=170, n_null_trials=12, seed=101)
    assert proof1["prefix_invariant"] is True
    assert proof1["base_prefix_sha256_16"] == proof1["mutated_prefix_sha256_16"]
    assert len(proof1["base_prefix_sha256_16"]) == 16
    assert proof1["weight_mismatches"] == 0
    assert proof1["sleeve_mismatches"] == 0
    assert proof1["return_mismatches"] == 0
    assert proof1["nav_mismatches"] == 0
    assert proof1["null_control"]["passed"] is True
    assert proof1["passed"] is True

    # Independent second cutoff near tail
    proof2 = verify_hlp_oi_lookahead_invariance(panel, cfg, cutoff_idx=260, n_null_trials=8, seed=202)
    assert proof2["prefix_invariant"] is True
    assert proof2["base_prefix_sha256_16"] == proof2["mutated_prefix_sha256_16"]
    assert proof2["weight_mismatches"] == 0


# ---------------------------------------------------------------------------
# 5. Fail-Closed Hygiene & Pending Reductions
# ---------------------------------------------------------------------------
def test_fail_closed_nan_inf_stale_unarrived_and_non_monotonic_inputs() -> None:
    # Non-monotonic dates must fail closed with ValueError
    d0, d1 = "2025-01-02", "2025-01-01"
    with pytest.raises(ValueError, match="strictly increasing"):
        HlpOiPanel(
            dates=(d0, d1),
            coins=("BTC",),
            bars=({"BTC": _make_bar(d0, "BTC")}, {"BTC": _make_bar(d1, "BTC")}),
        )

    # Inject NaN price, Inf OI, unarrived bar, and stale bar into a valid panel
    base = build_hlp_oi_fixture_panel(n_days=70, n_coins=6, seed=99)
    mut_bars = [dict(m) for m in base.bars]
    c0, c1, c2 = base.coins[0], base.coins[1], base.coins[2]
    b40 = mut_bars[40][c0]
    mut_bars[40][c0] = DailyCoinBar(**{**b40.__dict__, "close": float("nan")})
    b41 = mut_bars[41][c1]
    mut_bars[41][c1] = DailyCoinBar(**{**b41.__dict__, "arrival_ts_ms": b41.event_ts_ms + 90_000_000})  # unarrived
    b42 = mut_bars[42][c2]
    mut_bars[42][c2] = DailyCoinBar(**{**b42.__dict__, "event_ts_ms": b42.event_ts_ms - 5 * 86_400_000})  # stale

    dirty_panel = HlpOiPanel(dates=base.dates, coins=base.coins, bars=tuple(mut_bars))
    sim = simulate_hlp_oi_flow_engine(dirty_panel)

    assert sim["signal_diagnostics"]["invalid_bars"] >= 1
    assert sim["signal_diagnostics"]["unarrived_bars"] >= 1
    assert sim["signal_diagnostics"]["stale_bars"] >= 1
    assert sim["target_weights_history"][40][c0] == 0.0
    assert sim["target_weights_history"][41][c1] == 0.0
    assert sim["target_weights_history"][42][c2] == 0.0
    assert sim["nav_conservation_exact"] is True
    # Strict RFC-8259 JSON must never emit NaN/Inf even after dirty input
    parsed = json.loads(dumps_strict_json(sim))
    assert parsed["nav_conservation_exact"] is True


def test_missing_quote_pending_reduction_never_fabricates_fill() -> None:
    dates = _date_list(42)
    coins = ("BTC", "ETH", "SOL", "ARB")
    bars_list = []
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            if t == 36 and c == "BTC":
                # Quote disappears on bar 36 while BTC is held!
                continue
            ntl = 1000.0 if (t % 2 == 0) else -1000.0
            if t == 35 and c == "BTC":
                ntl = 50_000.0  # Enter LONG BTC at bar 35 close
            day[c] = _make_bar(
                d,
                c,
                close=100.0 + 0.1 * math.sin(t + idx),
                hlp_daily_ntl=ntl,
                hlp_daily_ntl_abs=max(abs(ntl), 5_000.0),
            )
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    sim = simulate_hlp_oi_flow_engine(panel, HlpOiFlowConfig(hlp_hold_days=1))

    # Entered at bar 35 -> held on bar 36 -> missing quote on bar 36 prevents fabricated close
    assert sim["held_weights_history"][36]["BTC"] > 0.0
    assert sim["pending_reduction_count"] >= 1
    assert sim["held_weights_history"][37]["BTC"] == sim["held_weights_history"][36]["BTC"]
    # Quote returns on bar 37 -> pending reduction closes cleanly by bar 38
    assert sim["held_weights_history"][38]["BTC"] == 0.0
    assert sim["nav_conservation_exact"] is True


# ---------------------------------------------------------------------------
# 6. Orthogonality (Meucci ENB), Cost Stress, 7-Crisis, Capacity, WF OOS, PBO, DSR
# ---------------------------------------------------------------------------
def test_meucci_enb_and_three_sleeve_orthogonality() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=380, n_coins=16, seed=20261123)
    sim = simulate_hlp_oi_flow_engine(panel)

    assert set(sim["sleeve_attribution"].keys()) == set(SLEEVE_NAMES)
    for s_name in SLEEVE_NAMES:
        assert sim["sleeve_attribution"][s_name]["active_days"] >= 20

    enb = sim["meucci_enb"]
    assert 1.8 <= enb <= 3.0, f"Expected genuinely orthogonal 3-sleeve ENB >= 1.8, got {enb}"
    assert sim["max_sleeve_pairwise_corr"] < 0.65

    # Direct unit test of compute_meucci_enb on 3 identical vs 3 orthogonal series
    ortho = compute_meucci_enb(
        {
            "a": [1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0],
            "b": [1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0, -1.0],
            "c": [1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0],
        }
    )
    assert ortho["meucci_enb"] == pytest.approx(3.0, abs=1e-4)
    collinear = compute_meucci_enb(
        {
            "a": [1.0, -1.0, 2.0, -2.0],
            "b": [2.0, -2.0, 4.0, -4.0],
        }
    )
    assert collinear["meucci_enb"] == pytest.approx(1.0, abs=1e-4)


def test_cost_stress_ladder_monotonic_breakeven_and_day_late() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=380, n_coins=16, seed=20261123)
    cs = run_hlp_oi_cost_stress(panel)

    assert cs["multipliers"] == list(DEFAULT_COST_MULTIPLIERS)
    assert cs["monotonic"] is True
    assert cs["cost_breakeven_mult"] > 2.0
    row_2x = [r for r in cs["rows"] if abs(r["cost_mult"] - 2.0) < 1e-6][0]
    assert row_2x["positive_net_return"] is True
    assert math.isfinite(cs["day_late_sharpe"])


def test_seven_crisis_stress_replay_all_canonical_scenarios() -> None:
    crisis = run_hlp_oi_seven_crisis_stress(seed=20261123)

    assert crisis["total_scenarios"] == 7
    expected_names = {sc["name"] for sc in CANONICAL_CRISIS_SPECS}
    observed_names = {r["scenario"] for r in crisis["scenarios"]}
    assert observed_names == expected_names
    assert crisis["insolvency_count"] == 0
    assert crisis["survived_count"] == 7
    assert crisis["all_survived"] is True
    assert crisis["worst_crisis_drawdown"] < 0.25
    # Verify falling-knife guard actively triggered across severe crash scenarios
    total_knife_damps = sum(r["falling_knife_damped_events"] for r in crisis["scenarios"])
    assert total_knife_damps >= 1


def test_almgren_chriss_aum_capacity_curve_monotone_and_closed_form() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=380, n_coins=16, seed=20261123)
    sim = simulate_hlp_oi_flow_engine(panel)
    cap = compute_hlp_oi_capacity_curve(
        sim["daily_gross_returns"],
        annual_turnover=sim["annual_turnover"],
        effective_adv_usd=250_000_000.0,
        aum_tiers_usd=DEFAULT_AUM_TIERS_USD,
        target_sharpe=1.0,
    )

    tiers = cap["tiers"]
    assert [t["aum_usd"] for t in tiers] == list(DEFAULT_AUM_TIERS_USD)
    for i in range(len(tiers) - 1):
        assert tiers[i]["participation_rate"] < tiers[i + 1]["participation_rate"]
        assert tiers[i]["impact_bp"] <= tiers[i + 1]["impact_bp"]
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"] - 1e-9

    assert cap["breakeven_aum_usd"] > 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]
    # Verify closed-form breakeven AUM yields net_sharpe == target_sharpe (1.0)
    check = compute_hlp_oi_capacity_curve(
        sim["daily_gross_returns"],
        annual_turnover=sim["annual_turnover"],
        effective_adv_usd=250_000_000.0,
        aum_tiers_usd=(cap["breakeven_aum_usd"],),
        target_sharpe=1.0,
    )
    assert check["tiers"][0]["net_sharpe"] == pytest.approx(1.0, abs=1e-3)


def test_purged_walk_forward_oos_and_cscv_pbo_and_dsr_discipline() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=340, n_coins=16, seed=20261123)
    grid = []
    for hlp_z in (1.10, 1.40):
        for oi_z in (1.35, 1.70):
            cfg_g = HlpOiFlowConfig(hlp_z_threshold=hlp_z, oi_z_threshold=oi_z)
            sim_g = simulate_hlp_oi_flow_engine(panel, cfg_g)
            grid.append((f"h={hlp_z}_o={oi_z}", sim_g["daily_net_returns"]))

    wf = run_hlp_oi_purged_wf_oos(grid, n_folds=5, purge_bars=5, embargo_bars=5)
    assert wf["n_folds"] == 5
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    for f in wf["folds"]:
        # Enforce strict purge gap between train_end and test_start
        assert f["test_range"][0] - f["train_range"][1] >= 5

    pbo = compute_cscv_pbo([r for _, r in grid], n_splits=8)
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0

    m = compute_return_metrics(grid[0][1], n_trials=FIRM_REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD)
    assert m["n_trials"] == REGISTRY_TRIALS
    assert m["firm_sr_sd"] == pytest.approx(0.91)
    assert 0.0 <= m["psr"] <= 1.0
    assert 0.0 <= m["dsr"] <= 1.0
    assert m["expected_max_sharpe_ann"] > 2.0


# ---------------------------------------------------------------------------
# 7. Real On-Disk Parquet Schema Loader Compatibility
# ---------------------------------------------------------------------------
def test_load_hlp_oi_panel_from_disk_real_schema_compatibility(tmp_path: Path) -> None:
    stats_dir = tmp_path / "data" / "hl" / "stats"
    d1_dir = tmp_path / "data" / "hl" / "d1"
    live_d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    stats_dir.mkdir(parents=True)
    d1_dir.mkdir(parents=True)
    live_d1_dir.mkdir(parents=True)

    dates = _date_list(50, start="2026-01-01")
    coins = ("BTC", "ETH", "SOL", "ARB")

    hlp_rows = []
    liq_rows = []
    oi_rows = []
    fr_rows = []

    for t, d in enumerate(dates):
        iso_t = f"{d}T00:00:00"
        for idx, c in enumerate(coins):
            ntl = 20_000.0 * math.sin(0.5 * t + idx)
            hlp_rows.append({"time": iso_t, "coin": c, "daily_ntl": ntl, "daily_ntl_abs": abs(ntl) + 5_000.0})
            if t % 3 == 0:
                liq_rows.append({"time": iso_t, "coin": c, "daily_notional_liquidated": 1_500_000.0})
            oi_rows.append({"time": iso_t, "coin": c, "open_interest": 80_000_000.0 + t * 500_000.0})
            # Annualized sum_funding = 0.365 -> daily decimal funding must equal 0.001!
            fr_rows.append({"time": iso_t, "coin": c, "sum_funding": 0.365})
        # Include spot/internal token rows that MUST be filtered out
        hlp_rows.append({"time": iso_t, "coin": "@107", "daily_ntl": 999.0, "daily_ntl_abs": 999.0})
        liq_rows.append({"time": iso_t, "coin": "@107", "daily_notional_liquidated": 999.0})

    pd.DataFrame(hlp_rows).to_parquet(stats_dir / "hlp_positions.parquet")
    pd.DataFrame(liq_rows).to_parquet(stats_dir / "daily_notional_liquidated_by_coin.parquet")
    pd.DataFrame(oi_rows).to_parquet(stats_dir / "open_interest.parquet")
    pd.DataFrame(fr_rows).to_parquet(stats_dir / "funding_rate.parquet")

    # Write historical d1 (days 0..44, cols o,h,l,c,v) and live/d1 (days 40..49, cols c,v,h,l without 'o')
    for idx, c in enumerate(coins):
        base_px = 100.0 * (idx + 1)
        idx_hist = pd.to_datetime(dates[:45])
        df_hist = pd.DataFrame(
            {
                "o": [base_px + t for t in range(45)],
                "h": [base_px + t + 2.0 for t in range(45)],
                "l": [base_px + t - 2.0 for t in range(45)],
                "c": [base_px + t + 0.5 for t in range(45)],
                "v": [500_000.0 for _ in range(45)],
            },
            index=idx_hist,
        )
        df_hist.index.name = "t"
        df_hist.to_parquet(d1_dir / f"{c}.parquet")

        idx_live = pd.to_datetime(dates[40:])
        df_live = pd.DataFrame(
            {
                "c": [base_px + t + 0.5 for t in range(40, 50)],
                "v": [600_000.0 for _ in range(10)],
                "h": [base_px + t + 2.0 for t in range(40, 50)],
                "l": [base_px + t - 2.0 for t in range(40, 50)],
            },
            index=idx_live,
        )
        df_live.to_parquet(live_d1_dir / f"{c}.parquet")

    panel = load_hlp_oi_panel_from_disk(tmp_path)
    assert panel.source == "HYPERLIQUID_ON_DISK"
    assert panel.n_days == 50
    assert panel.coins == tuple(sorted(coins))
    assert "@107" not in panel.coins

    # Verify sum_funding / 365.0 conversion & base-unit v * c USD volume conversion
    b0 = panel.bars[0]["BTC"]
    assert b0.daily_funding_rate == pytest.approx(0.001, abs=1e-12)
    assert b0.volume_usd == pytest.approx(b0.close * 500_000.0, rel=1e-9)
    # Verify live/d1 extended date 49 (which has no 'o' column)
    b_last = panel.bars[-1]["BTC"]
    assert b_last.date == dates[-1]
    assert b_last.open is None
    assert b_last.volume_usd == pytest.approx(b_last.close * 600_000.0, rel=1e-9)

    sim = simulate_hlp_oi_flow_engine(panel)
    assert sim["nav_conservation_exact"] is True


def test_load_hlp_oi_panel_from_disk_missing_files_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_hlp_oi_panel_from_disk(tmp_path)


# ---------------------------------------------------------------------------
# 8. Circuit Breaker, Tail Risk Invariants & End-to-End Summary Seal
# ---------------------------------------------------------------------------
def test_circuit_breaker_halts_and_flattens_on_extreme_drawdown() -> None:
    dates = _date_list(48)
    coins = ("BTC", "ETH", "SOL", "ARB")
    bars_list = []
    px = {c: 100.0 for c in coins}
    for t, d in enumerate(dates):
        day = {}
        for idx, c in enumerate(coins):
            ntl = 1000.0 if (t % 2 == 0) else -1000.0
            if t == 35 and c == "BTC":
                ntl = 50_000.0  # Enter LONG BTC at 5% cap
            if t == 36 and c == "BTC":
                px[c] = 40.0  # -60% crash -> 5% * -60% = -3% day loss > 2% halt limit!
            day[c] = _make_bar(d, c, close=px[c], hlp_daily_ntl=ntl, hlp_daily_ntl_abs=max(abs(ntl), 5_000.0))
        bars_list.append(day)

    panel = HlpOiPanel(dates=dates, coins=coins, bars=tuple(bars_list))
    cfg = HlpOiFlowConfig(max_day_loss_halt=0.02, enable_circuit_breaker=True, hlp_hold_days=5)
    sim = simulate_hlp_oi_flow_engine(panel, cfg)

    assert sim["circuit_breaker_tripped"] is True
    assert sim["circuit_breaker_reason"] == "MAX_DAY_LOSS_HALT"
    # After trip on bar 36, positions flatten and stay flat
    assert sim["held_weights_history"][37]["BTC"] == 0.0
    assert sim["held_weights_history"][-1]["BTC"] == 0.0
    assert sim["nav_conservation_exact"] is True


def test_exact_tail_var_cvar_monotonicity_invariant() -> None:
    panel = build_hlp_oi_fixture_panel(n_days=300, n_coins=16, seed=777)
    sim = simulate_hlp_oi_flow_engine(panel)
    nm = sim["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-12
    assert nm["var_99"] <= nm["cvar_99"] + 1e-12
    assert nm["var_95"] <= nm["var_99"] + 1e-12
    assert nm["cvar_95"] <= nm["cvar_99"] + 1e-12


def test_build_hlp_oi_flow_summary_deterministic_strict_json_and_sha256_seal() -> None:
    s1 = build_hlp_oi_flow_summary(n_days=340, n_coins=16, seed=20261123)
    s2 = build_hlp_oi_flow_summary(n_days=340, n_coins=16, seed=20261123)

    assert s1["summary_sha256"] == s2["summary_sha256"]
    assert len(s1["summary_sha256"]) == 64
    assert s1["prefix_sha256_16"] == s2["prefix_sha256_16"]
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["nav_conservation_exact"] is True
    assert s1["nav_conservation_residual_usd_str"] == "0.00"
    assert s1["lookahead_proof"]["passed"] is True
    assert s1["seven_crisis_stress"]["total_scenarios"] == 7
    assert s1["seven_crisis_stress"]["insolvency_count"] == 0
    assert s1["cost_stress"]["monotonic"] is True
    assert s1["dsr_discipline"]["n_trials"] == REGISTRY_TRIALS
    assert s1["dsr_discipline"]["firm_sr_sd"] == pytest.approx(0.91)
    assert s1["orthogonality"]["meucci_enb"] >= 1.8

    # Strict RFC-8259 JSON serialization round-trip (allow_nan=False)
    raw = json.dumps(s1, allow_nan=False, sort_keys=True)
    reloaded = json.loads(raw)
    assert reloaded["summary_sha256"] == s1["summary_sha256"]


# ---------------------------------------------------------------------------
# 9. Codex Adversarial Audit W17-A Regression Tests
# ---------------------------------------------------------------------------
def test_regression_loader_no_full_window_coin_filter_and_point_in_time_min_history(tmp_path: Path) -> None:
    stats_dir = tmp_path / "data" / "hl" / "stats"
    d1_dir = tmp_path / "data" / "hl" / "d1"
    stats_dir.mkdir(parents=True)
    d1_dir.mkdir(parents=True)

    n_days = 65
    dates = _date_list(n_days, start="2026-01-01")
    early_coins = ("BTC", "ETH", "SOL", "ARB")
    late_start = 30  # LATE lists on day 30 -> only 15 rows by day 44, 35 rows by day 64

    hlp_rows = []
    liq_rows = []
    oi_rows = []
    fr_rows = []

    for t, d in enumerate(dates):
        iso_t = f"{d}T00:00:00"
        active = list(early_coins) + (["LATE"] if t >= late_start else [])
        for idx, c in enumerate(active):
            ntl = (1000.0 if t % 2 == 0 else -1000.0) * (1.0 + 0.1 * idx)
            # Trigger on LATE on bar 40 (only 11 arrived bars < 25 -> must stay flat)
            # AND trigger on LATE on bar 56 (27 arrived bars >= 25 -> must trade!)
            if c == "LATE" and t in (40, 56):
                ntl = 80_000.0
            hlp_rows.append({"time": iso_t, "coin": c, "daily_ntl": ntl, "daily_ntl_abs": abs(ntl) + 5_000.0})
            liq_rows.append({"time": iso_t, "coin": c, "daily_notional_liquidated": 100_000.0})
            oi_rows.append({"time": iso_t, "coin": c, "open_interest": 60_000_000.0})
            fr_rows.append({"time": iso_t, "coin": c, "sum_funding": 0.1095})

    pd.DataFrame(hlp_rows).to_parquet(stats_dir / "hlp_positions.parquet")
    pd.DataFrame(liq_rows).to_parquet(stats_dir / "daily_notional_liquidated_by_coin.parquet")
    pd.DataFrame(oi_rows).to_parquet(stats_dir / "open_interest.parquet")
    pd.DataFrame(fr_rows).to_parquet(stats_dir / "funding_rate.parquet")

    for idx, c in enumerate(early_coins):
        base_px = 100.0 * (idx + 1)
        df = pd.DataFrame(
            {
                "o": [base_px * (1.0 + 0.004 * math.sin(t + idx)) for t in range(n_days)],
                "h": [base_px * 1.02 for _ in range(n_days)],
                "l": [base_px * 0.98 for _ in range(n_days)],
                "c": [base_px * (1.0 + 0.004 * math.sin(t + idx)) for t in range(n_days)],
                "v": [600_000.0 for _ in range(n_days)],
            },
            index=pd.to_datetime(dates),
        )
        df.to_parquet(d1_dir / f"{c}.parquet")

    late_dates = dates[late_start:]
    df_late = pd.DataFrame(
        {
            "o": [50.0 * (1.0 + 0.005 * math.sin(t)) for t in range(len(late_dates))],
            "h": [52.0 for _ in range(len(late_dates))],
            "l": [48.0 for _ in range(len(late_dates))],
            "c": [50.0 * (1.0 + 0.005 * math.sin(t)) for t in range(len(late_dates))],
            "v": [2_000_000.0 for _ in range(len(late_dates))],
        },
        index=pd.to_datetime(late_dates),
    )
    df_late.to_parquet(d1_dir / "LATE.parquet")

    # Truncated window [0..44] has only 15 rows for LATE (< min_history_days=25),
    # while full window [0..64] has 35 rows (>= 25). Loader MUST include LATE in BOTH!
    panel_short = load_hlp_oi_panel_from_disk(tmp_path, end_date=dates[44], min_history_days=25)
    panel_full = load_hlp_oi_panel_from_disk(tmp_path, end_date=dates[64], min_history_days=25)

    assert "LATE" in panel_short.coins
    assert "LATE" in panel_full.coins
    assert panel_short.coins == panel_full.coins

    cfg = HlpOiFlowConfig(hlp_z_threshold=1.25, hlp_hold_days=1)
    sim_short = simulate_hlp_oi_flow_engine(panel_short, cfg)
    sim_full = simulate_hlp_oi_flow_engine(panel_full, cfg)

    # Point-in-time enforcement: LATE cannot trade before its 25th arrived closed bar (bar 54)
    for t in range(late_start + 24):
        assert sim_full["target_weights_history"][t]["LATE"] == 0.0
    assert sim_full["target_weights_history"][40]["LATE"] == 0.0  # Trigger at bar 40 blocked (<25 bars)
    assert sim_full["target_weights_history"][56]["LATE"] > 0.0   # Trigger at bar 56 allowed (>=25 bars)

    # Zero lookahead: days 0..44 are bit-for-bit identical regardless of future days 45..64!
    assert sim_short["target_weights_history"] == sim_full["target_weights_history"][:45]
    assert sim_short["daily_net_returns"] == sim_full["daily_net_returns"][:45]
    assert sim_short["equity_curve_usd_str"] == sim_full["equity_curve_usd_str"][:45]
    assert sim_full["signal_diagnostics"]["effective_min_history_days"] == 25


def test_regression_invalid_timestamps_funding_and_zero_depth_fail_closed(tmp_path: Path) -> None:
    d_str = "2026-02-01"
    valid_bar = _make_bar(d_str, "BTC")
    dec_ms = valid_bar.event_ts_ms + eng.MS_PER_DAY
    max_stale = eng.MAX_STALENESS_MS_DEFAULT

    assert eng._is_valid_bar(valid_bar, dec_ms, max_stale) == (True, "OK")

    # 1. Invalid / non-finite / bool / None / misaligned timestamps MUST return (False, "INVALID_TIMESTAMP")
    bad_ts_cases = [
        {"event_ts_ms": None},
        {"arrival_ts_ms": None},
        {"event_ts_ms": True},
        {"arrival_ts_ms": False},
        {"event_ts_ms": float("nan")},
        {"arrival_ts_ms": float("nan")},
        {"event_ts_ms": float("inf")},
        {"arrival_ts_ms": float("-inf")},
        {"event_ts_ms": 0},
        {"arrival_ts_ms": -100},
        {"arrival_ts_ms": valid_bar.event_ts_ms - 1},               # arrival < event
        {"arrival_ts_ms": valid_bar.event_ts_ms + 1_000},           # daily bar arrived before close
        {"event_ts_ms": valid_bar.event_ts_ms + 3_600_000, "arrival_ts_ms": dec_ms},  # unclosed future event
    ]
    for overrides in bad_ts_cases:
        bad_bar = DailyCoinBar(**{**valid_bar.__dict__, **overrides})  # type: ignore[arg-type]
        ok, reason = eng._is_valid_bar(bad_bar, dec_ms, max_stale)
        assert (ok, reason) == (False, "INVALID_TIMESTAMP"), f"Expected INVALID_TIMESTAMP for {overrides}, got {(ok, reason)}"

    # 2. NaN / +/-Inf / missing funding prints in disk parquet MUST NEVER be coerced to 0.0
    stats_dir = tmp_path / "data" / "hl" / "stats"
    d1_dir = tmp_path / "data" / "hl" / "d1"
    stats_dir.mkdir(parents=True)
    d1_dir.mkdir(parents=True)

    dates = _date_list(45, start="2026-01-01")
    coins = ("BTC", "ETH", "SOL", "ARB")
    hlp_rows, liq_rows, oi_rows, fr_rows = [], [], [], []
    for t, d in enumerate(dates):
        iso_t = f"{d}T00:00:00"
        for idx, c in enumerate(coins):
            ntl = (1000.0 if t % 2 == 0 else -1000.0)
            if c == "BTC" and t in (35, 36, 37, 38):
                ntl = 80_000.0  # Strong signal on corrupted funding bars — must fail closed!
            hlp_rows.append({"time": iso_t, "coin": c, "daily_ntl": ntl, "daily_ntl_abs": abs(ntl) + 5_000.0})
            liq_rows.append({"time": iso_t, "coin": c, "daily_notional_liquidated": 50_000.0})
            oi_rows.append({"time": iso_t, "coin": c, "open_interest": 50_000_000.0})
            if c == "BTC" and t == 35:
                fr_rows.append({"time": iso_t, "coin": c, "sum_funding": float("nan")})
            elif c == "BTC" and t == 36:
                fr_rows.append({"time": iso_t, "coin": c, "sum_funding": float("inf")})
            elif c == "BTC" and t == 37:
                fr_rows.append({"time": iso_t, "coin": c, "sum_funding": float("-inf")})
            elif c == "BTC" and t == 38:
                continue  # Missing funding row on day 38
            else:
                fr_rows.append({"time": iso_t, "coin": c, "sum_funding": 0.1095})

    pd.DataFrame(hlp_rows).to_parquet(stats_dir / "hlp_positions.parquet")
    pd.DataFrame(liq_rows).to_parquet(stats_dir / "daily_notional_liquidated_by_coin.parquet")
    pd.DataFrame(oi_rows).to_parquet(stats_dir / "open_interest.parquet")
    pd.DataFrame(fr_rows).to_parquet(stats_dir / "funding_rate.parquet")

    for idx, c in enumerate(coins):
        px = [100.0 * (idx + 1) * (1.0 + 0.002 * math.sin(t)) for t in range(45)]
        pd.DataFrame(
            {"o": px, "h": [p * 1.01 for p in px], "l": [p * 0.99 for p in px], "c": px, "v": [500_000.0] * 45},
            index=pd.to_datetime(dates),
        ).to_parquet(d1_dir / f"{c}.parquet")

    disk_panel = load_hlp_oi_panel_from_disk(tmp_path, min_history_days=15)
    assert disk_panel.bars[35]["BTC"].funding_unknown is True
    assert disk_panel.bars[35]["BTC"].daily_funding_rate is None
    assert disk_panel.bars[36]["BTC"].funding_unknown is True
    assert disk_panel.bars[36]["BTC"].daily_funding_rate is not None and math.isinf(disk_panel.bars[36]["BTC"].daily_funding_rate)
    assert disk_panel.bars[37]["BTC"].funding_unknown is True
    assert disk_panel.bars[37]["BTC"].daily_funding_rate is not None and math.isinf(disk_panel.bars[37]["BTC"].daily_funding_rate)
    assert disk_panel.bars[38]["BTC"].funding_unknown is True
    assert disk_panel.bars[38]["BTC"].daily_funding_rate is None

    sim_disk = simulate_hlp_oi_flow_engine(disk_panel, HlpOiFlowConfig(hlp_hold_days=1))
    assert sim_disk["signal_diagnostics"]["funding_unknown_bars"] >= 4
    for bad_t in (35, 36, 37, 38):
        assert sim_disk["target_weights_history"][bad_t]["BTC"] == 0.0
    assert sim_disk["nav_conservation_exact"] is True
    assert json.loads(dumps_strict_json(sim_disk))["nav_conservation_exact"] is True

    # 3. NEVER fall back to $50,000 synthetic depth when both candle volume and book depth are zero/missing!
    bars_zero_depth = []
    for t, d in enumerate(dates[:42]):
        day = {}
        for idx, c in enumerate(coins):
            ntl = 1000.0 if (t % 2 == 0) else -1000.0
            vol_u = 100_000_000.0
            if t == 35 and c == "BTC":
                ntl = 60_000.0   # Signal wants to open LONG BTC at bar 35
                vol_u = 0.0      # Zero candle volume AND available_depth_usd=None -> observable depth == 0!
            day[c] = _make_bar(
                d,
                c,
                close=100.0 + 0.05 * math.sin(t + idx),
                volume_usd=vol_u,
                hlp_daily_ntl=ntl,
                hlp_daily_ntl_abs=max(abs(ntl), 5_000.0),
                available_depth_usd=None,
            )
        bars_zero_depth.append(day)

    zero_depth_panel = HlpOiPanel(dates=dates[:42], coins=coins, bars=tuple(bars_zero_depth))
    sim_zd = simulate_hlp_oi_flow_engine(zero_depth_panel, HlpOiFlowConfig(hlp_hold_days=1))
    assert sim_zd["target_weights_history"][35]["BTC"] > 0.0, "Signal triggered on bar 35"
    assert sim_zd["held_weights_history"][36]["BTC"] == 0.0, "Zero observable depth MUST reject new opening (no $50k fallback)"
    assert sim_zd["rejected_orders"] >= 1
    assert sim_zd["nav_conservation_exact"] is True


def test_regression_purged_wf_embargo_constrains_folds_and_excludes_embargoed_bars() -> None:
    t_len = 340
    # Config A has slightly positive steady drift; Config B has slightly negative drift
    cfg_a = [0.002 + 0.001 * math.sin(i * 0.3) for i in range(t_len)]
    cfg_b_clean = [-0.001 + 0.001 * math.cos(i * 0.3) for i in range(t_len)]

    wf_clean = run_hlp_oi_purged_wf_oos(
        [("cfg_a", cfg_a), ("cfg_b", cfg_b_clean)],
        n_folds=5,
        purge_bars=5,
        embargo_bars=8,
    )
    assert wf_clean["n_folds"] == 5

    # Verify next fold's scoring starts strictly AFTER prev_test_end + embargo_bars
    folds = wf_clean["folds"]
    for i in range(len(folds) - 1):
        prev_test_end = folds[i]["test_range"][1]
        prev_embargo_until = folds[i]["embargo_until"]
        next_test_start = folds[i + 1]["test_range"][0]
        assert prev_embargo_until == prev_test_end + 8
        assert next_test_start > prev_test_end + 8
        assert next_test_start >= prev_embargo_until + 5

    # Inject giant +50.0 spikes ONLY inside embargo intervals [test_end, embargo_until) on cfg_b:
    # if ANY embargoed bar leaked into training or scoring, cfg_b would win or OOS would change!
    cfg_b_spiked = list(cfg_b_clean)
    for f in folds:
        e_lo, e_hi = f["embargo_range"]
        for idx in range(e_lo, e_hi):
            cfg_b_spiked[idx] = 50.0

    wf_spiked = run_hlp_oi_purged_wf_oos(
        [("cfg_a", cfg_a), ("cfg_b", cfg_b_spiked)],
        n_folds=5,
        purge_bars=5,
        embargo_bars=8,
    )
    assert wf_spiked == wf_clean, "Embargoed bars must never enter training or scoring!"
    for f in wf_spiked["folds"]:
        assert f["selected_config"] == "cfg_a"

    # Larger embargo_bars must push fold 2 start strictly later than smaller embargo_bars
    wf_no_embargo = run_hlp_oi_purged_wf_oos(
        [("cfg_a", cfg_a), ("cfg_b", cfg_b_clean)],
        n_folds=5,
        purge_bars=5,
        embargo_bars=0,
    )
    assert wf_clean["folds"][1]["test_range"][0] > wf_no_embargo["folds"][1]["test_range"][0]


def test_regression_seven_crisis_stress_explicit_synthetic_tags() -> None:
    crisis = run_hlp_oi_seven_crisis_stress(seed=20261123)
    assert crisis["is_synthetic_stress"] is True
    assert crisis["historical_replay_verified"] is False
    assert len(crisis["scenarios"]) == 7
    for sc in crisis["scenarios"]:
        assert sc["is_synthetic_stress"] is True
        assert sc["historical_replay_verified"] is False
