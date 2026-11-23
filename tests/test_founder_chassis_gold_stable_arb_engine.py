"""Institutional verification suite for APEX Wave 17 Engine #10:
Founder Chassis (SuperATR / Refined Gold / Robot Breakout / Bayes Band),
Stablecoin Peg-Yield Basis & Futures Term-Structure Roll Engine.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path

import pytest

import apex.strategies.founder_chassis_gold_stable_arb_engine as eng
from apex.strategies.founder_chassis_gold_stable_arb_engine import (
    ADVISORY_ONLY,
    CANONICAL_CRISIS_IDS,
    CANDIDATE_STATUS,
    DEFAULT_AUM_TIERS_USD,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    LIVE_ORDER_CAPABLE,
    MS_PER_DAY,
    SLEEVE_NAMES,
    AssetBar,
    FounderChassisConfig,
    FounderChassisDayBar,
    FounderChassisPanel,
    FuturesTermSnapshot,
    StablecoinSnapshot,
    annualize_funding_rate,
    assert_paper_shadow_only,
    build_founder_chassis_fixture_panel,
    build_founder_chassis_summary,
    compute_founder_chassis_capacity_curve,
    compute_founder_chassis_cscv_pbo,
    compute_meucci_enb,
    compute_prefix_sha256_16,
    compute_psr_dsr,
    compute_return_metrics,
    dumps_strict_json,
    evaluate_founder_chassis_seven_crises,
    load_founder_chassis_panel_from_disk,
    run_founder_chassis_cost_stress,
    run_founder_chassis_purged_walk_forward,
    simulate_founder_chassis_engine,
    verify_founder_chassis_lookahead_invariance,
)


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & Live Guardrails
# ---------------------------------------------------------------------------
def test_constitutional_safety_constants_and_live_rejection() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert eng.live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert eng.fee_schedule_verified is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ADVISORY_ONLY is True

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)

    with pytest.raises(PermissionError):
        FounderChassisConfig(live_order_capable=True)

    with pytest.raises(PermissionError):
        FounderChassisConfig(execution_mode="LIVE_MAINNET")

    panel = build_founder_chassis_fixture_panel(n_days=40, seed=101)
    with pytest.raises(PermissionError):
        simulate_founder_chassis_engine(panel, live=True)

    with pytest.raises(PermissionError):
        build_founder_chassis_summary(panel=panel, live=True)


def test_pure_stdlib_top_level_and_zero_wall_clock_in_pure_code() -> None:
    mod_path = Path(eng.__file__).resolve()
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=mod_path.name)

    forbidden_top = {
        "numpy",
        "pandas",
        "scipy",
        "ccxt",
        "hyperliquid",
        "requests",
        "urllib",
        "httpx",
        "web3",
        "eth_account",
    }
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_top
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_top

    # Ensure zero datetime.now() or time.time() ambient wall-clock calls anywhere in module
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in ("now", "utcnow", "today"), (
                f"Forbidden wall-clock call {node.func.attr}() at line {node.lineno}"
            )


def test_funding_clock_normalization_and_validation() -> None:
    # Hyperliquid base floor: 0.0000125/h = 10.95%/yr; Binance 8h equivalent: 0.0001/8h = 10.95%/yr
    ann_1h = annualize_funding_rate(0.0000125, 1)
    ann_4h = annualize_funding_rate(0.00005, 4)
    ann_8h = annualize_funding_rate(0.0001, 8)
    assert math.isclose(ann_1h, 0.1095, rel_tol=1e-12)
    assert math.isclose(ann_4h, 0.1095, rel_tol=1e-12)
    assert math.isclose(ann_8h, 0.1095, rel_tol=1e-12)

    for bad_h in (True, False, 0, 2, 3, 24, "8"):
        with pytest.raises(ValueError):
            annualize_funding_rate(0.0001, bad_h)  # type: ignore[arg-type]

    for bad_r in (float("nan"), float("inf"), float("-inf"), True, None):
        with pytest.raises(ValueError):
            annualize_funding_rate(bad_r, 8)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Core Simulation, Exact Decimal NAV Conservation & Determinism
# ---------------------------------------------------------------------------
def test_fixture_simulation_exact_decimal_nav_conservation_and_determinism() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    cfg = FounderChassisConfig()

    sim1 = simulate_founder_chassis_engine(panel, cfg)
    sim2 = simulate_founder_chassis_engine(panel, cfg)

    assert sim1["prefix_sha256_16"] == sim2["prefix_sha256_16"]
    assert sim1["daily_nav_usd"] == sim2["daily_nav_usd"]
    assert len(sim1["daily_dates"]) == 365
    assert len(sim1["daily_net_returns"]) == 365

    nav_acc = sim1["nav_accounting"]
    assert nav_acc["rounding_mode"] == "ROUND_HALF_UP"
    assert nav_acc["conservation_verified"] is True
    assert Decimal(nav_acc["nav_conservation_residual_usd"]) == Decimal("0.00")

    reconstructed = (
        Decimal(nav_acc["starting_nav_usd"])
        + Decimal(nav_acc["total_gross_price_pnl_usd"])
        + Decimal(nav_acc["total_funding_and_yield_pnl_usd"])
        - Decimal(nav_acc["total_execution_cost_usd"])
    )
    assert reconstructed == Decimal(nav_acc["ending_nav_usd"])
    assert Decimal(nav_acc["starting_nav_usd"]) + Decimal(nav_acc["total_net_pnl_usd"]) == Decimal(
        nav_acc["ending_nav_usd"]
    )

    # All 4 sleeves must be genuinely active
    for sleeve in SLEEVE_NAMES:
        s_info = sim1["sleeve_attribution"][sleeve]
        assert s_info["trades"] > 0, f"Sleeve {sleeve} executed 0 trades"
        assert s_info["total_turnover"] > 0.0
        assert len(s_info["daily_net_returns"]) == 365


# ---------------------------------------------------------------------------
# 3. Sleeve 1: Gold SuperATR + Refined Gold & Dual Venue Realism
# ---------------------------------------------------------------------------
def test_gold_dual_venue_cost_realism_mt5_2bp_vs_hl_10bp() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    sim = simulate_founder_chassis_engine(panel)

    comp = sim["gold_venue_comparison"]
    mt5 = comp["mt5_raw_2bp_rt"]
    hl = comp["hl_crypto_perp_10bp_rt"]
    zref = comp["zero_commission_reference_only"]

    assert mt5["round_trip_bp"] == pytest.approx(2.0, abs=1e-6)
    assert hl["round_trip_bp"] == pytest.approx(10.0, abs=1e-6)
    assert zref["round_trip_bp"] == pytest.approx(0.0, abs=1e-6)
    assert mt5["executable_realistic"] is True
    assert hl["executable_realistic"] is True
    assert zref["executable_realistic"] is False
    assert comp["mt5_vs_hl_comparison"]["no_zero_commission_fantasy"] is True
    assert comp["mt5_vs_hl_comparison"]["cost_ratio_hl_to_mt5_bp"] == pytest.approx(5.0, abs=1e-6)

    # Explicit stops and/or flip exits must operate on Gold
    assert mt5["trades"] > 0
    assert (mt5["stop_exits"] + mt5["flip_exits"]) > 0
    assert Decimal(hl["total_cost_usd"]) > Decimal(mt5["total_cost_usd"]) > Decimal("0.00")
    assert Decimal(zref["total_cost_usd"]) == Decimal("0.00")


def test_gold_explicit_atr_stop_triggers_conservatively_without_mid_fill() -> None:
    # Construct a controlled Gold breakout rally followed by a sharp gap-down reversal hitting the 2-ATR stop
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    bars = []
    px = 2500.0
    for t in range(70):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        if t < 25:
            o = px
            c = px * 1.001
            hi = c * 1.003
            lo = o * 0.997
            vol = 100_000.0
        elif t < 52:
            # Strong trending breakout with volume surge triggers SuperATR + Refined Gold long
            o = px
            c = px * 1.012
            hi = c * 1.004
            lo = o * 0.998
            vol = 350_000.0
        elif t == 52:
            # Sharp crash bar breaching 2-ATR stop
            o = px * 0.975
            c = px * 0.910
            hi = o * 1.001
            lo = px * 0.900
            vol = 500_000.0
        else:
            o = px
            c = px * 0.999
            hi = o * 1.002
            lo = c * 0.998
            vol = 120_000.0
        px = c
        gb = AssetBar("PAXG", "gold", o, hi, lo, c, vol, funding_rate_day=0.0001, half_spread_bp=0.5, oneway_fee_bp=4.5, slippage_bp=0.0)
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                gold_bar=gb,
                assets={"PAXG": gb},
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=1.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=0.0,
        superatr_stop_atr_mult=2.0,
    )
    sim = simulate_founder_chassis_engine(panel, cfg)
    assert sim["gold_execution_audit"]["stop_exits_count"] >= 1
    assert Decimal(sim["nav_accounting"]["total_execution_cost_usd"]) > Decimal("0.00")
    assert sim["nav_accounting"]["conservation_verified"] is True


# ---------------------------------------------------------------------------
# 4. Sleeve 2: Robot Breakout + 3-Lookback Bayes Band (30/60/120) Deadband
# ---------------------------------------------------------------------------
def test_robot_breakout_bayes_band_30_60_120_deadband_cuts_turnover() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=280, seed=777)
    cfg_tight = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=1.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=0.0,
        trend_rebalance_deadband=0.01,
    )
    cfg_sticky = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=1.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=0.0,
        trend_rebalance_deadband=0.25,
    )
    sim_tight = simulate_founder_chassis_engine(panel, cfg_tight, include_gold_venue_comparison=False)
    sim_sticky = simulate_founder_chassis_engine(panel, cfg_sticky, include_gold_venue_comparison=False)

    s2 = "founder_robot_breakout_bayes_band"
    assert sim_tight["sleeve_attribution"][s2]["trades"] > 0
    assert sim_sticky["sleeve_attribution"][s2]["trades"] > 0
    assert sim_sticky["sleeve_attribution"][s2]["total_turnover"] < sim_tight["sleeve_attribution"][s2]["total_turnover"]
    assert Decimal(sim_sticky["nav_accounting"]["total_execution_cost_usd"]) < Decimal(
        sim_tight["nav_accounting"]["total_execution_cost_usd"]
    )


# ---------------------------------------------------------------------------
# 5. Sleeve 3: Stablecoin Peg-Yield Basis & Catastrophic Depeg Breaker (< 0.96)
# ---------------------------------------------------------------------------
def test_stablecoin_healthy_depeg_capture_and_yield_ladder_cap() -> None:
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    bars = []
    for t in range(45):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        # Healthy temporary liquidity dip on days 10-11 (0.994), reverting to 1.000 on day 12
        if t in (10, 11):
            usdt = StablecoinSnapshot("USDT", 0.9950, 0.9935, 0.9940, backing_ratio=0.998)
        elif t == 12:
            usdt = StablecoinSnapshot("USDT", 0.9955, 0.9950, 0.9998, backing_ratio=0.999)
        else:
            usdt = StablecoinSnapshot("USDT", 1.0000, 0.9997, 1.0000, backing_ratio=0.999)
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                stablecoins={"USDT": usdt},
                tbill_apy=0.048,
                tbill_reserve_health=0.999,
                # Raw sUSDe APY = 22%, must be strictly capped at config susde_apy_cap (10%)!
                susde_raw_apy=0.22,
                susde_reserve_health=0.996,
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=1.0,
        futures_sleeve_weight=0.0,
        susde_apy_cap=0.10,
        max_susde_portfolio_weight=0.15,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=False)
    assert sim["depeg_circuit_breaker_audit"]["trips_count"] == 0
    assert Decimal(sim["nav_accounting"]["total_net_pnl_usd"]) > Decimal("0.00")
    assert Decimal(sim["nav_accounting"]["total_funding_and_yield_pnl_usd"]) > Decimal("0.00")

    # Verify effective annualized yield never exceeds conservative 10% cap on idle capital
    max_possible_yield = cfg.starting_capital_usd * (0.10 * 45.0 / 365.0)
    assert float(Decimal(sim["nav_accounting"]["total_funding_and_yield_pnl_usd"])) <= max_possible_yield + 1.0


def test_stablecoin_catastrophic_depeg_below_096_trips_breaker_and_halts() -> None:
    start_dt = datetime(2025, 3, 1, tzinfo=timezone.utc)
    bars = []
    for t in range(30):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        if t == 10:
            # SVB/USDC-style catastrophic collapse to 0.88 (< 0.96 hard floor)
            usdc = StablecoinSnapshot("USDC", 0.950, 0.880, 0.885, backing_ratio=0.915)
        elif t == 11:
            usdc = StablecoinSnapshot("USDC", 0.890, 0.875, 0.910, backing_ratio=0.920)
        elif t == 12:
            # Still inside mandatory 5-bar cooldown even when price enters 0.994 band!
            usdc = StablecoinSnapshot("USDC", 0.994, 0.993, 0.994, backing_ratio=0.995)
        else:
            usdc = StablecoinSnapshot("USDC", 1.000, 0.999, 1.000, backing_ratio=0.999)
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                stablecoins={"USDC": usdc},
                tbill_apy=0.048,
                tbill_reserve_health=0.999,
                susde_raw_apy=0.085,
                susde_reserve_health=0.995,
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=1.0,
        futures_sleeve_weight=0.0,
        depeg_hard_floor_px=0.96,
        solvency_cooldown_bars=5,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=False)
    audit = sim["depeg_circuit_breaker_audit"]
    assert audit["trips_count"] >= 2
    assert "USDC" in audit["symbols_tripped"]
    assert any("CATASTROPHIC_DEPEG_BELOW_FLOOR" in ";".join(e["reasons"]) for e in audit["events"])
    assert all(e["post_weight"] == 0.0 for e in audit["events"])
    # Must NOT suffer catastrophic ruin (zero catching of the 0.88 falling knife!)
    assert sim["portfolio_metrics"]["max_drawdown"] < 0.02


def test_stablecoin_missing_or_nan_backing_fails_closed_never_defaults_to_one() -> None:
    start_dt = datetime(2025, 4, 1, tzinfo=timezone.utc)
    bars = []
    for t in range(15):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        # Attractive 0.994 price, BUT missing/NaN backing telemetry -> MUST fail closed!
        backing = None if t % 2 == 0 else float("nan")
        usde = StablecoinSnapshot("USDe", 0.995, 0.993, 0.994, backing_ratio=backing)
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                stablecoins={"USDe": usde},
                tbill_apy=0.048,
                tbill_reserve_health=None,
                susde_raw_apy=0.09,
                susde_reserve_health=None,
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=1.0,
        futures_sleeve_weight=0.0,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=False)
    audit = sim["depeg_circuit_breaker_audit"]
    assert audit["trips_count"] == 15
    assert all("MISSING_OR_NONFINITE_RESERVE_BACKING" in e["reasons"] for e in audit["events"])
    assert sim["sleeve_attribution"]["stablecoin_peg_yield_basis"]["trades"] == 0
    assert Decimal(sim["nav_accounting"]["ending_nav_usd"]) == Decimal(sim["nav_accounting"]["starting_nav_usd"])


# ---------------------------------------------------------------------------
# 6. Sleeve 4: Futures Term-Structure Roll-Down (Contango, Backwardation & Roll)
# ---------------------------------------------------------------------------
def test_futures_term_structure_contango_convergence_and_quarterly_roll() -> None:
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    bars = []
    perp_px = 70_000.0
    # 55-day convergence cycle passing through DTE <= 5 roll cliff into Q2
    for t in range(60):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        dte = float(50 - t) if t < 50 else float(140 - t)
        cid = "BTC-Q1" if t < 50 else "BTC-Q2"
        # Clean 20% annualized contango basis converging monotonically to 0 at expiry vs 5% perp funding
        b_ann = 0.20
        perp_open = perp_px
        # Volatile spot path cancels out because spread is delta-neutral!
        perp_close = perp_px * (1.0 + 0.025 * math.sin(t * 0.7))
        q_open = perp_open * (1.0 + b_ann * ((dte + 1.0) / 365.0))
        q_close = perp_close * (1.0 + b_ann * (dte / 365.0))
        next_dte = dte + 90.0
        next_q = perp_close * (1.0 + 0.18 * (next_dte / 365.0))
        perp_px = perp_close

        fs = FuturesTermSnapshot(
            asset="BTC",
            perp_open=perp_open,
            perp_close=perp_close,
            quarterly_open=q_open,
            quarterly_close=q_close,
            dte_days=max(dte, 1.0),
            contract_id=cid,
            perp_funding_day=0.05 / 365.0,
            next_quarterly_close=next_q,
            next_dte_days=next_dte,
            next_contract_id="BTC-Q2",
        )
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                futures_term={"BTC": fs},
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=1.0,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=False)
    roll_audit = sim["futures_roll_audit"]
    assert roll_audit["roll_events_count"] == 1  # Exactly ONE roll per expiring contract, never daily double-roll!
    assert roll_audit["avg_basis_ann"] > 0.15
    assert Decimal(sim["nav_accounting"]["total_net_pnl_usd"]) > Decimal("0.00")
    assert sim["nav_accounting"]["conservation_verified"] is True


def test_futures_term_structure_backwardation_receives_funding_and_pull_to_par() -> None:
    start_dt = datetime(2025, 2, 1, tzinfo=timezone.utc)
    bars = []
    perp_px = 3_000.0
    for t in range(45):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        dte = float(65 - t)
        # Backwardation (-14% ann) + positive perp funding (+8% ann): Long Qtr + Short Perp earns both!
        b_ann = -0.14
        perp_open = perp_px
        perp_close = perp_px * (1.0 + 0.015 * math.cos(t * 0.5))
        q_open = perp_open * (1.0 + b_ann * ((dte + 1.0) / 365.0))
        q_close = perp_close * (1.0 + b_ann * (dte / 365.0))
        perp_px = perp_close
        fs = FuturesTermSnapshot(
            asset="ETH",
            perp_open=perp_open,
            perp_close=perp_close,
            quarterly_open=q_open,
            quarterly_close=q_close,
            dte_days=dte,
            contract_id="ETH-Q1",
            perp_funding_day=0.08 / 365.0,
        )
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                futures_term={"ETH": fs},
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=0.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=1.0,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=False)
    assert Decimal(sim["nav_accounting"]["total_funding_and_yield_pnl_usd"]) > Decimal("0.00")
    assert Decimal(sim["nav_accounting"]["total_gross_price_pnl_usd"]) > Decimal("0.00")
    assert Decimal(sim["nav_accounting"]["total_net_pnl_usd"]) > Decimal("0.00")
    assert sim["nav_accounting"]["conservation_verified"] is True


# ---------------------------------------------------------------------------
# 7. Central-Book Internal Netting & Meucci ENB Orthogonality
# ---------------------------------------------------------------------------
def test_central_book_internal_netting_saves_turnover_and_fees() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    sim = simulate_founder_chassis_engine(panel)

    cbn = sim["central_book_netting"]
    assert cbn["unnetted_gross_turnover"] > 0.0
    assert cbn["netted_gross_turnover"] <= cbn["unnetted_gross_turnover"]
    assert cbn["avoided_turnover"] > 0.0
    assert cbn["netting_efficiency_pct"] > 0.0
    assert Decimal(cbn["netting_savings_usd"]) >= Decimal("0.00")
    assert Decimal(sim["nav_accounting"]["total_execution_cost_usd"]) <= Decimal(
        sim["nav_accounting"]["total_unnetted_cost_usd"]
    )
    assert len(cbn["netted_assets"]) >= 1


def test_meucci_enb_orthogonality_bounds_and_perfect_diagonal_identity() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    sim = simulate_founder_chassis_engine(panel)

    orth = sim["orthogonality_enb"]
    assert 1.0 <= orth["effective_num_bets"] <= 4.0
    assert orth["correlation_enb"] >= 2.0
    assert 0.0 <= orth["max_pairwise_corr"] <= 1.0
    cmat = orth["correlation_matrix"]
    for s1 in SLEEVE_NAMES:
        assert cmat[s1][s1] == pytest.approx(1.0, abs=1e-9)
        for s2 in SLEEVE_NAMES:
            assert cmat[s1][s2] == pytest.approx(cmat[s2][s1], abs=1e-9)

    # Exact identity check: 4 perfectly orthogonal equal-variance sleeves yield ENB == 4.0
    t_n = 64
    orth_series = {
        "s1": [1.0 if (i % 2 == 0) else -1.0 for i in range(t_n)],
        "s2": [1.0 if ((i // 2) % 2 == 0) else -1.0 for i in range(t_n)],
        "s3": [1.0 if ((i // 4) % 2 == 0) else -1.0 for i in range(t_n)],
        "s4": [1.0 if ((i // 8) % 2 == 0) else -1.0 for i in range(t_n)],
    }
    res_orth = compute_meucci_enb(orth_series, {k: 0.25 for k in orth_series})
    assert res_orth["effective_num_bets"] == pytest.approx(4.0, abs=1e-4)
    assert res_orth["max_pairwise_corr"] == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# 8. Mandatory Lookahead Shuffling Proof & Clock Fail-Closed Hygiene
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_invariance_proof() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=260, seed=20261123)
    audit = verify_founder_chassis_lookahead_invariance(panel, cutoff_idx=130, seed=20261123, n_null_draws=24)

    assert audit["passed"] is True
    assert audit["nav_mismatches"] == 0
    assert audit["return_mismatches"] == 0
    assert audit["sleeve_mismatches"] == 0
    assert len(audit["prefix_sha256_16_base"]) == 16
    assert audit["prefix_sha256_16_base"] == audit["prefix_sha256_16_mutated"]
    assert audit["prefix_sha256_16_base"] == audit["prefix_sha256_16_truncated"]

    null_ctrl = audit["null_control"]
    assert null_ctrl["draws"] == 24
    assert math.isfinite(null_ctrl["null_mean_sharpe"])
    assert math.isfinite(null_ctrl["null_p95_sharpe"])


def test_fail_closed_clock_staleness_skew_and_non_monotonic_timestamps() -> None:
    base_panel = build_founder_chassis_fixture_panel(n_days=40, seed=42)
    bars = list(base_panel.bars)

    # 1. Inject stale bar (> 48h), unarrived bar (arrival > decision), and excessive clock skew (> 5s)
    b10 = bars[10]
    bars[10] = FounderChassisDayBar(
        date=b10.date,
        open_ts_ms=b10.open_ts_ms,
        arrival_ts_ms=b10.event_ts_ms + 500,
        decision_ts_ms=b10.event_ts_ms + 50 * 3_600_000,  # 50h stale > 48h!
        gold_bar=b10.gold_bar,
        assets=b10.assets,
        stablecoins=b10.stablecoins,
        futures_term=b10.futures_term,
    )
    b15 = bars[15]
    bars[15] = FounderChassisDayBar(
        date=b15.date,
        open_ts_ms=b15.open_ts_ms,
        arrival_ts_ms=b15.event_ts_ms + 10_000,
        decision_ts_ms=b15.event_ts_ms + 1_000,  # arrival > decision (unarrived!)
        gold_bar=b15.gold_bar,
        assets=b15.assets,
        stablecoins=b15.stablecoins,
        futures_term=b15.futures_term,
    )
    b20 = bars[20]
    bars[20] = FounderChassisDayBar(
        date=b20.date,
        open_ts_ms=b20.open_ts_ms,
        clock_skew_ms=12_000,  # 12s skew > 5s max!
        gold_bar=b20.gold_bar,
        assets=b20.assets,
        stablecoins=b20.stablecoins,
        futures_term=b20.futures_term,
    )

    sim = simulate_founder_chassis_engine(FounderChassisPanel(bars=tuple(bars)), include_gold_venue_comparison=False)
    r_audit = sim["risk_and_telemetry_audit"]
    assert r_audit["rejected_bars_count"] == 3
    assert r_audit["rejection_reasons"]["STALE_DATA"] == 1
    assert r_audit["rejection_reasons"]["UNARRIVED_DATA"] == 1
    assert r_audit["rejection_reasons"]["CLOCK_SKEW_EXCEEDED"] == 1
    assert sim["daily_net_returns"][10] == 0.0
    assert sim["daily_net_returns"][15] == 0.0
    assert sim["daily_net_returns"][20] == 0.0

    # 2. Non-monotonic timestamps MUST raise ValueError immediately
    bad_bars = list(base_panel.bars[:10])
    bad_bars[5], bad_bars[6] = bad_bars[6], bad_bars[5]
    with pytest.raises(ValueError, match="Non-monotonic"):
        simulate_founder_chassis_engine(FounderChassisPanel(bars=tuple(bad_bars)), include_gold_venue_comparison=False)


# ---------------------------------------------------------------------------
# 9. Cost Stress (1x/1.5x/2x/3x), 7-Crisis Replay, Purged WF, CSCV PBO, Capacity
# ---------------------------------------------------------------------------
def test_cost_stress_ladder_monotonicity_and_breakeven_mult() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    stress = run_founder_chassis_cost_stress(panel)

    ladder = stress["ladder"]
    assert [r["cost_multiplier"] for r in ladder] == [1.0, 1.5, 2.0, 3.0]
    costs = [Decimal(r["fixed_path_total_cost_usd"]) for r in ladder]
    rets = [r["fixed_path_annual_net_return"] for r in ladder]
    for i in range(len(ladder) - 1):
        assert costs[i] <= costs[i + 1]
        assert rets[i] >= rets[i + 1] - 1e-9

    assert stress["cost_breakeven_mult"] > 2.0
    assert stress["passes_2x_cost_gate"] is True


def test_seven_mandatory_crypto_crises_and_usdc_088_circuit_breaker_proof() -> None:
    crises = evaluate_founder_chassis_seven_crises()

    assert crises["crisis_count"] == 7
    assert crises["canonical_coverage_complete"] is True
    assert tuple(s["crisis_id"] for s in crises["scenarios"]) == CANONICAL_CRISIS_IDS
    assert crises["all_survived"] is True
    assert crises["usdc_088_breaker_verified"] is True
    assert crises["luna_ust_breaker_verified"] is True

    usdc = next(s for s in crises["scenarios"] if s["crisis_id"] == "usdc_depeg_2023")
    assert usdc["stable_min_px"] == pytest.approx(0.88, abs=1e-6)
    assert usdc["depeg_circuit_breaker_tripped"] is True
    assert usdc["guarded_stable_sleeve_pnl_pct"] > usdc["unguarded_stable_sleeve_pnl_pct"]
    assert usdc["breaker_loss_avoided_pct"] > 0.005

    luna = next(s for s in crises["scenarios"] if s["crisis_id"] == "luna_ust_contagion_2022")
    assert luna["depeg_circuit_breaker_tripped"] is True
    assert luna["guarded_stable_sleeve_pnl_pct"] > luna["unguarded_stable_sleeve_pnl_pct"]


def test_purged_walk_forward_oos_enforces_purge5_embargo5_gaps() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    wf = run_founder_chassis_purged_walk_forward(
        panel, n_splits=4, purge_days=5, embargo_days=5, min_train_days=120
    )

    assert wf["purge_days"] == 5
    assert wf["embargo_days"] == 5
    assert wf["n_splits"] == 4
    assert wf["total_oos_days"] >= 180

    for fold in wf["folds"]:
        tr_end = fold["train_range"][1]
        te_start = fold["test_range"][0]
        assert te_start - tr_end - 1 == 5
        assert fold["test_days"] > 0
        assert math.isfinite(fold["oos_net_sharpe"])

    assert math.isfinite(wf["oos_net_metrics"]["sharpe"])
    assert wf["oos_net_metrics"]["max_drawdown"] < 0.25


def test_cscv_pbo_and_dsr_firm_registry_discipline() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    cscv = compute_founder_chassis_cscv_pbo(panel, n_blocks=8)

    assert cscv["n_blocks"] == 8
    assert cscv["n_combinations"] == 70
    assert cscv["n_candidates"] == 8
    assert 0.0 <= cscv["pbo"] <= 1.0
    assert math.isfinite(cscv["lambda_median"])

    sim = simulate_founder_chassis_engine(panel, include_gold_venue_comparison=False)
    psr_dsr = compute_psr_dsr(
        sim["daily_net_returns"], n_trials=FIRM_REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD
    )
    assert 0.0 <= psr_dsr["dsr"] <= psr_dsr["psr"] <= 1.0
    assert psr_dsr["expected_max_sharpe_ann"] > 2.0


def test_almgren_chriss_capacity_curve_monotonic_and_exact_breakeven() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    sim = simulate_founder_chassis_engine(panel, include_gold_venue_comparison=False)
    cap = compute_founder_chassis_capacity_curve(sim, aum_tiers_usd=DEFAULT_AUM_TIERS_USD)

    pts = cap["points"]
    assert [p["aum_usd"] for p in pts] == list(DEFAULT_AUM_TIERS_USD)
    assert cap["impact_y_temp"] == pytest.approx(0.50, abs=1e-6)
    assert cap["impact_y_perm"] == pytest.approx(0.20, abs=1e-6)
    assert cap["impact_y_total"] == pytest.approx(0.70, abs=1e-6)

    for i in range(len(pts) - 1):
        assert pts[i]["impact_bp"] <= pts[i + 1]["impact_bp"]
        assert pts[i]["net_sharpe"] >= pts[i + 1]["net_sharpe"]
        assert pts[i]["participation_rate"] <= pts[i + 1]["participation_rate"]

    assert cap["breakeven_aum_usd"] >= 0.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]
    assert cap["pov_at_10m_usd"] is not None and cap["pov_at_10m_usd"] >= 0.0


def test_tail_metrics_var_cvar_monotonicity_invariants() -> None:
    panel = build_founder_chassis_fixture_panel(n_days=365, seed=20261123)
    sim = simulate_founder_chassis_engine(panel, include_gold_venue_comparison=False)
    m = compute_return_metrics(sim["daily_net_returns"])

    assert m["var_95"] <= m["cvar_95"] + 1e-12
    assert m["var_99"] <= m["cvar_99"] + 1e-12
    assert m["var_95"] <= m["var_99"] + 1e-12
    assert m["cvar_95"] <= m["cvar_99"] + 1e-12
    assert m["ulcer_index"] >= 0.0
    assert m["max_drawdown"] >= 0.0
    assert m["max_drawdown_duration_bars"] >= 0


# ---------------------------------------------------------------------------
# 10. Isolated On-Disk Panel Loader (Real CSV Layout + Honest Empty State)
# ---------------------------------------------------------------------------
def test_isolated_disk_loader_honest_empty_state_and_csv_loading(tmp_path: Path) -> None:
    # 1. Empty directory -> honest NO_DISK_DATA (never fabricates fake real data)
    empty_panel = load_founder_chassis_panel_from_disk(tmp_path, strict=False)
    assert empty_panel.provenance == "NO_DISK_DATA"
    assert len(empty_panel) == 0
    assert empty_panel.source_manifest["status"] == "NO_DISK_DATA"
    assert "data/PAXGUSDT_H1.csv" in empty_panel.source_manifest["missing_sources"]

    with pytest.raises(FileNotFoundError):
        load_founder_chassis_panel_from_disk(tmp_path, strict=True)

    # 2. Populate realistic temporary directory matching exact on-disk repo layout
    (tmp_path / "data" / "etf_live").mkdir(parents=True)
    (tmp_path / "data" / "etf").mkdir(parents=True)
    (tmp_path / "data" / "universe_ohlcv").mkdir(parents=True)
    (tmp_path / "data" / "funding_raw").mkdir(parents=True)

    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    paxg_rows = ["time,open,high,low,close,volume"]
    btc_rows = ["time,open,high,low,close,volume"]
    eth_rows = ["time,open,high,low,close,volume"]
    gld_rows = ["date,open,high,low,close,volume"]
    sol_rows = ["time,open,high,low,close,volume"]
    fund_rows = ["calc_time,last_funding_rate"]

    for d in range(35):
        day_dt = start_dt + timedelta(days=d)
        g_px = 2600.0 + d * 4.0
        b_px = 70_000.0 + d * 250.0
        e_px = 3200.0 + d * 15.0
        s_px = 150.0 + d * 1.2
        gld_rows.append(f"{day_dt.strftime('%Y-%m-%d')},{g_px/10:.2f},{g_px/10+1:.2f},{g_px/10-1:.2f},{g_px/10+0.5:.2f},50000")
        sol_rows.append(f"{int(day_dt.timestamp()*1000)},{s_px:.2f},{s_px+3:.2f},{s_px-2:.2f},{s_px+1:.2f},900000")
        # 2 hourly bars per day for H1 CSV aggregation test + 3x 8h funding settlements
        for h in (0, 12):
            h_dt = day_dt + timedelta(hours=h)
            ts_str = h_dt.strftime("%Y-%m-%d %H:%M:%S")
            paxg_rows.append(f"{ts_str},{g_px:.2f},{g_px+6:.2f},{g_px-4:.2f},{g_px+2:.2f},12000")
            btc_rows.append(f"{ts_str},{b_px:.2f},{b_px+400:.2f},{b_px-300:.2f},{b_px+120:.2f},40000")
            eth_rows.append(f"{ts_str},{e_px:.2f},{e_px+25:.2f},{e_px-20:.2f},{e_px+8:.2f},25000")
        for fh in (0, 8, 16):
            f_dt = day_dt + timedelta(hours=fh)
            fund_rows.append(f"{int(f_dt.timestamp()*1000)},0.0001")

    (tmp_path / "data" / "PAXGUSDT_H1.csv").write_text("\n".join(paxg_rows), encoding="utf-8")
    (tmp_path / "data" / "etf_live" / "BTCUSDT_H1.csv").write_text("\n".join(btc_rows), encoding="utf-8")
    (tmp_path / "data" / "etf_live" / "ETHUSDT_H1.csv").write_text("\n".join(eth_rows), encoding="utf-8")
    (tmp_path / "data" / "etf" / "GLD_D1.csv").write_text("\n".join(gld_rows), encoding="utf-8")
    (tmp_path / "data" / "universe_ohlcv" / "SOLUSDT.csv").write_text("\n".join(sol_rows), encoding="utf-8")
    (tmp_path / "data" / "funding_raw" / "BTCUSDT.csv").write_text("\n".join(fund_rows), encoding="utf-8")

    disk_panel = load_founder_chassis_panel_from_disk(tmp_path, strict=True)
    assert disk_panel.provenance == "DISK_REAL_DATA"
    assert len(disk_panel) == 35
    assert set(disk_panel.source_manifest["symbols_loaded"]) == {"BTC", "ETH", "GLD", "PAXG", "SOL"}
    assert "BTC" in disk_panel.source_manifest["funding_symbols_loaded"]
    # 3 x 0.0001 = 0.0003 daily summed BTC funding
    assert disk_panel.bars[0].assets["BTC"].funding_rate_day == pytest.approx(0.0003, abs=1e-9)

    sim_disk = simulate_founder_chassis_engine(disk_panel)
    assert sim_disk["provenance"] == "DISK_REAL_DATA"
    assert sim_disk["nav_accounting"]["conservation_verified"] is True


def test_gold_cross_instrument_switch_fails_closed_zero_return_and_flattens() -> None:
    """Prove Sleeve 1 NEVER books a cross-instrument (next.open / prev.close - 1) return
    when gold_bar switches instrument identity (e.g. GLD ~$240 -> PAXG ~$2,800), instead
    booking 0.0 return, flattening held position, and resetting indicator state fail-closed.
    """
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    bars = []
    gld_px = 240.0
    paxg_px = 2_800.0
    for t in range(65):
        dt = start_dt + timedelta(days=t)
        open_ts = int(dt.timestamp() * 1000)
        if t < 45:
            # Strong trending GLD rally so Sleeve 1 enters and holds a real long position before switch
            o = gld_px
            c = gld_px * (1.001 if t < 20 else 1.012)
            hi = c * 1.004
            lo = o * 0.998
            vol = 100_000.0 if t < 20 else 400_000.0
            gld_px = c
            gb = AssetBar("GLD", "gold", o, hi, lo, c, vol, funding_rate_day=0.0, half_spread_bp=0.5, oneway_fee_bp=4.5, slippage_bp=0.0)
        else:
            # Abrupt instrument switch to PAXG at ~10x higher price scale!
            o = paxg_px
            c = paxg_px * 1.002
            hi = c * 1.004
            lo = o * 0.998
            vol = 300_000.0
            paxg_px = c
            gb = AssetBar("PAXG", "gold", o, hi, lo, c, vol, funding_rate_day=0.0001, half_spread_bp=0.5, oneway_fee_bp=4.5, slippage_bp=0.0)
        bars.append(
            FounderChassisDayBar(
                date=dt.strftime("%Y-%m-%d"),
                open_ts_ms=open_ts,
                gold_bar=gb,
                assets={gb.symbol: gb},
            )
        )

    panel = FounderChassisPanel(bars=tuple(bars))
    cfg = FounderChassisConfig(
        gold_sleeve_weight=1.0,
        trend_sleeve_weight=0.0,
        stable_sleeve_weight=0.0,
        futures_sleeve_weight=0.0,
    )
    sim = simulate_founder_chassis_engine(panel, cfg, include_gold_venue_comparison=True)

    # Must have held a real position before bar 45 (so a buggy cross-instrument gap would have been ~+500%)
    assert abs(sim["daily_gross_returns"][44]) > 1e-4
    # On bar 45 (GLD -> PAXG switch): MUST book 0.0 gross return (zero cross-instrument jump!) and flatten!
    assert sim["daily_gross_returns"][45] == 0.0
    assert sim["daily_net_returns"][45] <= 0.0
    assert abs(sim["daily_net_returns"][45]) < 0.01  # only conservative exit crossing cost
    # Immediately after switch bar (bar 46), position is flat during fresh PAXG warmup
    assert sim["daily_gross_returns"][46] == 0.0
    assert sim["gold_execution_audit"]["instrument_switches_count"] == 1
    assert sim["nav_accounting"]["conservation_verified"] is True

    # Venue comparison must ALSO fail closed across the switch with zero phantom return spike
    comp = sim["gold_venue_comparison"]
    assert comp["hl_crypto_perp_10bp_rt"]["instrument_switches_count"] == 1
    assert comp["mt5_raw_2bp_rt"]["instrument_switches_count"] == 1
    assert comp["hl_crypto_perp_10bp_rt"]["cumulative_return"] < 1.0  # NOT +900% cross-instrument artifact!


def test_disk_loader_separates_mt5_xauusd_vs_hl_paxg_no_gld_stitching_and_proxy_tags(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    (tmp_path / "data" / "etf").mkdir(parents=True)
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)

    # 1. Staggered GLD (days 0..59, ~$250) + PAXG (days 15..59, ~$2650), NO XAUUSD yet
    gld_rows = ["date,open,high,low,close,volume"]
    paxg_rows = ["time,open,high,low,close,volume"]
    for d in range(60):
        day_dt = start_dt + timedelta(days=d)
        gld_px = 250.0 + d * 0.6
        gld_rows.append(
            f"{day_dt.strftime('%Y-%m-%d')},{gld_px:.2f},{gld_px+1.5:.2f},{gld_px-1.0:.2f},{gld_px+0.5:.2f},60000"
        )
        if d >= 15:
            p_px = 2650.0 + (d - 15) * (1.0 if d < 35 else 18.0)
            for h in (0, 12):
                ts_s = (day_dt + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
                paxg_rows.append(f"{ts_s},{p_px:.2f},{p_px+8:.2f},{p_px-5:.2f},{p_px+4:.2f},200000")

    (tmp_path / "data" / "etf" / "GLD_D1.csv").write_text("\n".join(gld_rows), encoding="utf-8")
    (tmp_path / "data" / "PAXGUSDT_H1.csv").write_text("\n".join(paxg_rows), encoding="utf-8")

    panel_proxy = load_founder_chassis_panel_from_disk(tmp_path, strict=True)
    assert len(panel_proxy) == 60
    # NEVER stitch GLD into gold_bar on pre-PAXG days 0..14!
    assert all(panel_proxy.bars[i].gold_bar is None for i in range(15))
    assert all(panel_proxy.bars[i].gold_bar is not None and panel_proxy.bars[i].gold_bar.symbol == "PAXG" for i in range(15, 60))
    assert all(panel_proxy.bars[i].mt5_gold_bar is None for i in range(60))
    assert panel_proxy.source_manifest["hl_gold_source_symbol"] == "PAXG"
    assert panel_proxy.source_manifest["hl_gold_tape_is_proxy"] is False
    assert panel_proxy.source_manifest["mt5_gold_tape_is_proxy"] is True
    assert panel_proxy.source_manifest["gold_tape_is_proxy"] is True

    # Venue comparison explicitly flags mt5_raw_2bp_rt as proxy when XAUUSD is absent
    sim_proxy = simulate_founder_chassis_engine(panel_proxy, include_gold_venue_comparison=True)
    comp_p = sim_proxy["gold_venue_comparison"]
    assert comp_p["hl_crypto_perp_10bp_rt"]["gold_data_source_symbol"] == "PAXG"
    assert comp_p["hl_crypto_perp_10bp_rt"]["gold_tape_is_proxy"] is False
    assert comp_p["mt5_raw_2bp_rt"]["gold_data_source_symbol"] == "PAXG"
    assert comp_p["mt5_raw_2bp_rt"]["gold_tape_is_proxy"] is True
    assert comp_p["mt5_vs_hl_comparison"]["shared_proxy_tape_used"] is True

    # Direct simulation in mt5_raw_2bp mode also explicitly tags proxy provenance
    sim_mt5_proxy = simulate_founder_chassis_engine(
        panel_proxy, FounderChassisConfig(gold_venue_mode="mt5_raw_2bp"), include_gold_venue_comparison=False
    )
    assert sim_mt5_proxy["gold_execution_audit"]["gold_tape_is_proxy"] is True
    assert sim_mt5_proxy["gold_execution_audit"]["gold_data_source_symbol"] == "PAXG"

    # 2. Now add real MT5 XAUUSD parquet (data/mt5_live/XAUUSD.parquet) with its own distinct Mon-Fri price path!
    mt5_live_dir = tmp_path / "data" / "mt5_live"
    mt5_live_dir.mkdir(parents=True)
    xau_dates = []
    xau_o, xau_h, xau_l, xau_c, xau_v = [], [], [], [], []
    x_px = 2700.0
    for d in range(60):
        day_dt = start_dt + timedelta(days=d)
        if day_dt.weekday() >= 5:
            continue  # MT5 XAUUSD closed on weekends!
        # Distinct downtrend/oscillation trajectory vs PAXG's rally
        nxt = x_px * (1.003 if d < 25 else 0.990)
        xau_dates.append(day_dt)
        xau_o.append(x_px)
        xau_h.append(max(x_px, nxt) * 1.004)
        xau_l.append(min(x_px, nxt) * 0.996)
        xau_c.append(nxt)
        xau_v.append(150_000.0 if d < 25 else 500_000.0)
        x_px = nxt
    pd.DataFrame(
        {"open": xau_o, "high": xau_h, "low": xau_l, "close": xau_c, "volume": xau_v},
        index=pd.DatetimeIndex(xau_dates),
    ).to_parquet(mt5_live_dir / "XAUUSD.parquet")

    panel_real = load_founder_chassis_panel_from_disk(tmp_path, strict=True)
    assert "data/mt5_live/XAUUSD.parquet" in panel_real.source_manifest["loaded_sources"]
    assert panel_real.source_manifest["mt5_gold_source_symbol"] == "XAUUSD"
    assert panel_real.source_manifest["mt5_gold_tape_is_proxy"] is False
    assert panel_real.source_manifest["hl_gold_tape_is_proxy"] is False
    assert panel_real.source_manifest["gold_tape_is_proxy"] is False

    # MT5 mode uses real XAUUSD tape (non-proxy) and HL mode uses PAXG tape (non-proxy)!
    sim_real_hl = simulate_founder_chassis_engine(
        panel_real, FounderChassisConfig(gold_venue_mode="hl_perp_10bp"), include_gold_venue_comparison=True
    )
    sim_real_mt5 = simulate_founder_chassis_engine(
        panel_real, FounderChassisConfig(gold_venue_mode="mt5_raw_2bp"), include_gold_venue_comparison=False
    )
    assert sim_real_hl["gold_execution_audit"]["gold_data_source_symbol"] == "PAXG"
    assert sim_real_hl["gold_execution_audit"]["gold_tape_is_proxy"] is False
    assert sim_real_mt5["gold_execution_audit"]["gold_data_source_symbol"] == "XAUUSD"
    assert sim_real_mt5["gold_execution_audit"]["gold_tape_is_proxy"] is False
    assert sim_real_mt5["gold_execution_audit"]["instrument_switches_count"] == 0

    comp_r = sim_real_hl["gold_venue_comparison"]
    assert comp_r["mt5_raw_2bp_rt"]["gold_data_source_symbol"] == "XAUUSD"
    assert comp_r["mt5_raw_2bp_rt"]["gold_tape_is_proxy"] is False
    assert comp_r["hl_crypto_perp_10bp_rt"]["gold_data_source_symbol"] == "PAXG"
    assert comp_r["hl_crypto_perp_10bp_rt"]["gold_tape_is_proxy"] is False
    assert comp_r["mt5_vs_hl_comparison"]["shared_proxy_tape_used"] is False
    # Distinct underlying tapes must NOT produce identical gross price PnL!
    assert comp_r["mt5_raw_2bp_rt"]["gross_price_pnl_usd"] != comp_r["hl_crypto_perp_10bp_rt"]["gross_price_pnl_usd"]

    # 3. Also verify fallback path data/mt5/XAUUSD.parquet when data/mt5_live/XAUUSD.parquet is absent
    (mt5_live_dir / "XAUUSD.parquet").unlink()
    mt5_alt_dir = tmp_path / "data" / "mt5"
    mt5_alt_dir.mkdir(parents=True)
    pd.DataFrame(
        {"open": xau_o, "high": xau_h, "low": xau_l, "close": xau_c, "volume": xau_v},
        index=pd.DatetimeIndex(xau_dates),
    ).to_parquet(mt5_alt_dir / "XAUUSD.parquet")
    panel_alt = load_founder_chassis_panel_from_disk(tmp_path, strict=True)
    assert "data/mt5/XAUUSD.parquet" in panel_alt.source_manifest["loaded_sources"]
    assert panel_alt.source_manifest["mt5_gold_tape_is_proxy"] is False


# ---------------------------------------------------------------------------
# 11. End-to-End Institutional Summary & Strict RFC-8259 JSON Serialization
# ---------------------------------------------------------------------------
def test_build_founder_chassis_summary_end_to_end_and_strict_json() -> None:
    summary1 = build_founder_chassis_summary(n_days=365, seed=20261123)
    summary2 = build_founder_chassis_summary(n_days=365, seed=20261123)

    assert summary1["engine"] == "founder_chassis_gold_stable_arb_engine"
    assert summary1["wave"] == "Wave 17 Engine #10"
    assert summary1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary1["live_order_capable"] is False
    assert summary1["fee_schedule_verified"] is False
    assert len(summary1["summary_sha256"]) == 64
    assert len(summary1["summary_sha256_16"]) == 16
    assert summary1["summary_sha256"] == summary2["summary_sha256"]

    assert summary1["baseline_1x"]["nav_accounting"]["conservation_verified"] is True
    assert summary1["lookahead_invariance"]["passed"] is True
    assert summary1["seven_crypto_crises"]["all_survived"] is True
    assert summary1["seven_crypto_crises"]["usdc_088_breaker_verified"] is True
    assert summary1["purged_walk_forward_oos"]["purge_days"] == 5
    assert summary1["purged_walk_forward_oos"]["embargo_days"] == 5
    assert summary1["cost_stress"]["passes_2x_cost_gate"] is True

    # Strict RFC-8259 JSON (allow_nan=False) round-trip
    raw_json = dumps_strict_json(summary1)
    parsed = json.loads(raw_json)
    assert parsed["summary_sha256"] == summary1["summary_sha256"]
    assert "NaN" not in raw_json and "Infinity" not in raw_json


def test_config_validation_rejects_invalid_caps_and_bands() -> None:
    with pytest.raises(ValueError):
        FounderChassisConfig(superatr_stop_atr_mult=0.0)
    with pytest.raises(ValueError):
        FounderChassisConfig(max_susde_portfolio_weight=0.25)  # breaches <= 20% single-protocol cap
    with pytest.raises(ValueError):
        FounderChassisConfig(depeg_hard_floor_px=0.995, peg_buy_band_low=0.992)
    with pytest.raises(ValueError):
        FounderChassisConfig(futures_entry_hurdle_ann=0.01, futures_exit_hurdle_ann=0.04)
    with pytest.raises(ValueError):
        FounderChassisConfig(gold_venue_mode="zero_commission_magic")


def test_h7_gld_only_disk_never_feeds_hl_perp_10bp_and_tags_mt5_proxy_honestly(tmp_path: Path) -> None:
    """H7 Final-Audit Regression: A disk containing ONLY TradFi GLD_D1.csv (no PAXG, no XAUUSD)
    MUST NEVER assign GLD to `gold_bar` / `hl_perp_10bp` (which must fail closed with 0 HL trades and
    `NONE` source symbol), while MT5 mode uses GLD strictly tagged as `GLD` proxy."""
    (tmp_path / "data" / "etf").mkdir(parents=True)
    start_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    gld_rows = ["date,open,high,low,close,volume"]
    g_px = 240.0
    for d in range(60):
        day_dt = start_dt + timedelta(days=d)
        nxt = g_px * (1.001 if d < 20 else 1.010)
        gld_rows.append(
            f"{day_dt.strftime('%Y-%m-%d')},{g_px:.2f},{nxt*1.005:.2f},{g_px*0.995:.2f},{nxt:.2f},120000"
        )
        g_px = nxt
    (tmp_path / "data" / "etf" / "GLD_D1.csv").write_text("\n".join(gld_rows), encoding="utf-8")

    panel = load_founder_chassis_panel_from_disk(tmp_path, strict=True)
    assert panel.source_manifest["hl_gold_source_symbol"] is None
    assert all(b.gold_bar is None for b in panel.bars), "TradFi GLD MUST NEVER populate HL crypto `gold_bar`"
    assert panel.source_manifest["mt5_gold_source_symbol"] == "GLD"
    assert panel.source_manifest["mt5_gold_tape_is_proxy"] is True

    sim_hl = simulate_founder_chassis_engine(
        panel,
        FounderChassisConfig(
            gold_venue_mode="hl_perp_10bp",
            gold_sleeve_weight=1.0,
            trend_sleeve_weight=0.0,
            stable_sleeve_weight=0.0,
            futures_sleeve_weight=0.0,
        ),
        include_gold_venue_comparison=False,
    )
    assert sim_hl["gold_execution_audit"]["gold_data_source_symbol"] is None
    assert sim_hl["gold_execution_audit"]["gold_tape_provenance"] == "NO_GOLD_DATA"
    assert all(r == 0.0 for r in sim_hl["daily_gross_returns"]), "HL gold mode MUST stay flat when only GLD exists"

    sim_mt5 = simulate_founder_chassis_engine(
        panel,
        FounderChassisConfig(
            gold_venue_mode="mt5_raw_2bp",
            gold_sleeve_weight=1.0,
            trend_sleeve_weight=0.0,
            stable_sleeve_weight=0.0,
            futures_sleeve_weight=0.0,
        ),
        include_gold_venue_comparison=False,
    )
    assert sim_mt5["gold_execution_audit"]["gold_data_source_symbol"] == "GLD"
    assert sim_mt5["gold_execution_audit"]["gold_tape_is_proxy"] is True
    assert sim_mt5["gold_execution_audit"]["gold_tape_provenance"] == "TRADFI_GLD_PROXY_ONLY"
