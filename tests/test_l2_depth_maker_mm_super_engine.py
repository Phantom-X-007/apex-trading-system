"""Institutional verification suite for APEX Wave 17 Engine #8:
L2 Orderbook Depth Imbalance, Post-Only Maker-Rebate Queue & Intafaced House MM Super-Engine.
"""
from __future__ import annotations

import ast
import gzip
import json
import math
from pathlib import Path
import sys
from typing import Dict

import pytest

from apex.strategies import l2_depth_maker_mm_super_engine as eng
from apex.strategies.l2_depth_maker_mm_super_engine import (
    CANONICAL_CRISIS_ORDER,
    CIRCUIT_BREAKER_SIGMA_MULT,
    CIRCUIT_BREAKER_SPREAD_MULT,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HARD_MAX_GROSS_INVENTORY,
    HARD_MAX_SYMBOL_INVENTORY,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SLEEVE_INTAFACED_MM,
    SLEEVE_L2_IMBALANCE,
    SLEEVE_MAKER_REBATE,
    SLEEVE_NAMES,
    VENUE_MAKER_FEE_TIERS,
    L2DepthMMConfig,
    L2DepthMMPanel,
    SymbolDepthSeries,
    assert_paper_shadow_only,
    build_l2_depth_mm_fixture_panel,
    build_l2_depth_mm_summary,
    compute_avellaneda_stoikov_quotes,
    compute_causal_vpin,
    compute_depth_imbalance,
    compute_l2_book_capacity_curve,
    compute_meucci_enb,
    compute_passive_fill_probability,
    dumps_strict_json,
    evaluate_toxicity_circuit_breaker,
    get_venue_maker_tier,
    live_order_capable,
    load_l2_depth_mm_panel_from_disk,
    run_l2_mm_cost_and_toxicity_stress,
    run_l2_mm_purged_wf_and_pbo,
    run_l2_mm_seven_crisis_stress,
    simulate_l2_depth_mm_engine,
    verify_l2_mm_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib Top-Level Purity, Isolated Lazy Pandas & Constitutional Locks
# ---------------------------------------------------------------------------
def test_pure_stdlib_top_level_and_isolated_lazy_pandas_import() -> None:
    src_path = Path(eng.__file__).resolve()
    src = src_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(src_path))
    stdlib_names = set(sys.stdlib_module_names)
    forbidden_everywhere = {
        "socket",
        "urllib",
        "http",
        "requests",
        "httpx",
        "aiohttp",
        "subprocess",
        "os",
        "shutil",
        "tempfile",
        "sqlite3",
        "pickle",
        "marshal",
        "time",
        "datetime",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
    }

    # Check top-level module imports are 100% pure stdlib only
    top_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top_imports.add(node.module.split(".")[0])

    assert top_imports <= stdlib_names, f"Non-stdlib top-level imports: {top_imports - stdlib_names}"
    assert "pandas" not in top_imports
    assert "numpy" not in top_imports

    # Check every import across entire AST: only stdlib + lazy pandas inside load_l2_depth_mm_panel_from_disk
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = (
                [a.name.split(".")[0] for a in node.names]
                if isinstance(node, ast.Import)
                else ([node.module.split(".")[0]] if node.module else [])
            )
            for mod in names:
                assert mod not in forbidden_everywhere, f"Forbidden module imported: {mod}"
                if mod not in stdlib_names:
                    if isinstance(node, ast.ImportFrom) and node.module == "apex.trials":
                        continue
                    assert mod == "pandas", f"Unexpected third-party import: {mod}"

    # Verify pandas import exists strictly inside load_l2_depth_mm_panel_from_disk
    pandas_funcs: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import) and any(a.name == "pandas" for a in sub.names):
                    pandas_funcs.append(node.name)
    assert pandas_funcs == ["load_l2_depth_mm_panel_from_disk"]

    # Verify zero wall-clock calls (datetime.now / time.time / time.monotonic) anywhere in AST
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"now", "utcnow", "today", "time", "monotonic", "perf_counter"}


def test_constitutional_paper_shadow_locks_and_permission_errors() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)
    assert HARD_MAX_SYMBOL_INVENTORY == pytest.approx(0.04)
    assert HARD_MAX_GROSS_INVENTORY == pytest.approx(1.50)

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        L2DepthMMConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        L2DepthMMConfig(live_order_capable=True)

    panel = build_l2_depth_mm_fixture_panel(n_days=60, n_symbols=6, seed=7)
    with pytest.raises(PermissionError):
        simulate_l2_depth_mm_engine(panel, live=True)
    with pytest.raises(PermissionError):
        run_l2_mm_cost_and_toxicity_stress(panel, live=True)
    with pytest.raises(PermissionError):
        run_l2_mm_seven_crisis_stress(live=True)
    with pytest.raises(PermissionError):
        run_l2_mm_purged_wf_and_pbo(panel, live=True)
    with pytest.raises(PermissionError):
        build_l2_depth_mm_summary(panel=panel, live=True)


def test_venue_maker_fee_tiers_unverified_and_stress_monotonic() -> None:
    required_tiers = {
        "hyperliquid_base": (1.5, 4.5),
        "hyperliquid_vip": (0.0, 3.0),
        "binance_base": (2.0, 5.0),
        "binance_vip": (-0.5, 2.5),
        "bybit_base": (2.0, 5.5),
        "bybit_vip": (-0.25, 3.0),
        "okx_base": (2.0, 5.0),
        "okx_vip": (-0.5, 2.5),
        "intafaced_house_mm": (0.0, 4.5),
    }
    for tid, (m_bp, t_bp) in required_tiers.items():
        tier = get_venue_maker_tier(tid)
        assert tier.maker_fee_bp == pytest.approx(m_bp)
        assert tier.taker_fee_bp == pytest.approx(t_bp)
        assert tier.fee_schedule_verified is False
        assert tier.live_order_capable is False

    cfg = L2DepthMMConfig()
    fee_1x, reb_1x = cfg.blended_maker_fee_bp(cost_mult=1.0)
    fee_2x, reb_2x = cfg.blended_maker_fee_bp(cost_mult=2.0)
    fee_3x, reb_3x = cfg.blended_maker_fee_bp(cost_mult=3.0)
    assert fee_1x >= 0.0 and reb_1x > 0.0
    assert fee_2x >= fee_1x and fee_3x >= fee_2x
    # Stress must NEVER inflate negative rebates into fake extra profit
    assert reb_2x < reb_1x and reb_3x < reb_2x

    with pytest.raises(KeyError):
        get_venue_maker_tier("nonexistent_venue")


# ---------------------------------------------------------------------------
# 2. Pure Causal Microstructure Primitives
# ---------------------------------------------------------------------------
def test_depth_imbalance_and_causal_vpin_primitives() -> None:
    assert compute_depth_imbalance(75.0, 25.0) == pytest.approx(0.5)
    assert compute_depth_imbalance(25.0, 75.0) == pytest.approx(-0.5)
    assert compute_depth_imbalance(50.0, 50.0) == pytest.approx(0.0)
    assert compute_depth_imbalance(0.0, 0.0) == pytest.approx(0.0)
    assert compute_depth_imbalance(float("nan"), 10.0) == pytest.approx(0.0)
    assert compute_depth_imbalance(-5.0, 10.0) == pytest.approx(0.0)

    # Balanced small moves -> low VPIN; one-sided extreme sweeps -> high VPIN
    vpin_calm = compute_causal_vpin(
        [0.002, -0.002, 0.001, -0.001, 0.002, -0.002],
        [1e6] * 6,
        [0.03] * 6,
    )
    vpin_toxic = compute_causal_vpin(
        [-0.08, -0.09, -0.07, -0.10, -0.06, -0.08],
        [3e6] * 6,
        [0.03] * 6,
    )
    assert 0.0 <= vpin_calm < 0.15
    assert 0.90 < vpin_toxic <= 1.0
    # Corrupt input fails closed to max toxicity 1.0
    assert compute_causal_vpin([float("nan")], [1e6], [0.03]) == pytest.approx(1.0)


def test_passive_fill_probability_calm_range_and_vol_spike_decay() -> None:
    p_calm = compute_passive_fill_probability(
        base_fill_prob=0.62,
        qvol_usd=200_000_000.0,
        depth1_usd=20_000_000.0,
        realized_vol_ratio=1.0,
    )
    p_moderate = compute_passive_fill_probability(
        base_fill_prob=0.62,
        qvol_usd=200_000_000.0,
        depth1_usd=20_000_000.0,
        realized_vol_ratio=2.2,
    )
    p_crash = compute_passive_fill_probability(
        base_fill_prob=0.62,
        qvol_usd=200_000_000.0,
        depth1_usd=20_000_000.0,
        realized_vol_ratio=4.5,
    )
    assert 0.55 <= p_calm <= 0.66
    assert p_crash < p_moderate < p_calm
    assert p_crash < 0.20
    assert compute_passive_fill_probability(
        base_fill_prob=0.62, qvol_usd=float("nan"), depth1_usd=1e6, realized_vol_ratio=1.0
    ) == pytest.approx(0.0)


def test_avellaneda_stoikov_quotes_skew_spread_and_touch_safety() -> None:
    q_flat = compute_avellaneda_stoikov_quotes(
        mid_px=100.0, sigma=0.04, inventory_frac=0.0, max_inventory_frac=0.04, gamma=0.35, kappa=180.0
    )
    q_long = compute_avellaneda_stoikov_quotes(
        mid_px=100.0, sigma=0.04, inventory_frac=0.03, max_inventory_frac=0.04, gamma=0.35, kappa=180.0
    )
    q_short = compute_avellaneda_stoikov_quotes(
        mid_px=100.0, sigma=0.04, inventory_frac=-0.03, max_inventory_frac=0.04, gamma=0.35, kappa=180.0
    )
    q_tox = compute_avellaneda_stoikov_quotes(
        mid_px=100.0, sigma=0.04, inventory_frac=0.0, max_inventory_frac=0.04, gamma=0.35, kappa=180.0, toxicity_score=0.70
    )
    q_halted = compute_avellaneda_stoikov_quotes(
        mid_px=100.0, sigma=0.04, inventory_frac=0.02, max_inventory_frac=0.04, gamma=0.35, kappa=180.0,
        circuit_breaker_tripped=True, halt_reasons=("sigma_4x_move",),
    )

    assert q_flat.bid_px is not None and q_flat.ask_px is not None
    assert q_flat.bid_px < q_flat.reservation_px < q_flat.ask_px
    # Long inventory pushes reservation price DOWN to encourage ask fills & discourage bid fills
    assert q_long.reservation_px < q_flat.reservation_px < q_short.reservation_px
    assert q_long.bid_px is not None and q_long.ask_px is not None and q_long.bid_px < q_long.ask_px
    # Higher toxicity widens half-spread
    assert q_tox.half_spread_bp > q_flat.half_spread_bp
    # Circuit breaker halts quoting completely
    assert q_halted.quoting_halted is True
    assert q_halted.bid_px is None and q_halted.ask_px is None
    assert "sigma_4x_move" in q_halted.halt_reasons


def test_toxicity_circuit_breaker_4sigma_5x_spread_and_fail_closed() -> None:
    tripped_ok, r_ok = evaluate_toxicity_circuit_breaker(
        realized_return_1d=0.03, causal_sigma=0.03, spread_bp=6.0, baseline_spread_bp=4.0
    )
    assert tripped_ok is False and r_ok == ()

    tripped_sig, r_sig = evaluate_toxicity_circuit_breaker(
        realized_return_1d=-0.15, causal_sigma=0.03, spread_bp=6.0, baseline_spread_bp=4.0
    )
    assert tripped_sig is True and "sigma_4x_move" in r_sig

    tripped_sp, r_sp = evaluate_toxicity_circuit_breaker(
        realized_return_1d=0.01, causal_sigma=0.03, spread_bp=22.0, baseline_spread_bp=4.0
    )
    assert tripped_sp is True and "spread_5x_blowout" in r_sp

    tripped_nan, r_nan = evaluate_toxicity_circuit_breaker(
        realized_return_1d=float("nan"), causal_sigma=0.03, spread_bp=4.0, baseline_spread_bp=4.0
    )
    assert tripped_nan is True and "data_fail_closed" in r_nan


# ---------------------------------------------------------------------------
# 3. Core 3-Sleeve Simulation, Exact Decimal NAV & Microstructure Invariants
# ---------------------------------------------------------------------------
def test_simulate_engine_exact_decimal_nav_conservation_and_decomposition() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=200, n_symbols=14, seed=20261123)
    cfg = L2DepthMMConfig(starting_capital_usd=250_000.0)
    sim1 = simulate_l2_depth_mm_engine(panel, cfg)
    sim2 = simulate_l2_depth_mm_engine(panel, cfg)

    # Bit-for-bit deterministic repeatability
    assert sim1["prefix_sha256_16"] == sim2["prefix_sha256_16"]
    assert sim1["final_nav_usd_str"] == sim2["final_nav_usd_str"]

    # Exact Decimal ($0.00) NAV conservation & PnL decomposition residuals
    assert sim1["nav_conservation_residual_usd"] == 0.0
    assert sim1["nav_conservation_residual_usd_str"] == "0.00"
    assert sim1["pnl_decomp_residual_usd"] == 0.0

    # Per-sleeve net PnL sums exactly to total net PnL
    sleeve_sum = sum(sim1["sleeve_attribution"][nm]["net_pnl_usd"] for nm in SLEEVE_NAMES)
    assert sleeve_sum == pytest.approx(sim1["net_pnl_usd"], abs=0.011)

    # Daily stream lengths aligned & strict RFC-8259 JSON serializable
    assert len(sim1["daily_dates"]) == panel.n_bars
    assert len(sim1["daily_net_returns"]) == panel.n_bars
    assert len(sim1["daily_nav_usd"]) == panel.n_bars
    raw_json = dumps_strict_json(sim1)
    assert "NaN" not in raw_json and "Infinity" not in raw_json


def test_three_orthogonal_sleeves_and_meucci_enb() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=240, n_symbols=16, seed=20261123)
    sim = simulate_l2_depth_mm_engine(panel)

    for nm in SLEEVE_NAMES:
        assert nm in sim["sleeve_attribution"]
        assert len(sim["sleeve_daily_returns"][nm]) == panel.n_bars
        assert sim["sleeve_attribution"][nm]["net_pnl_usd"] > 0.0
        # Guard against artificial zero-variance HFT Sharpe artifacts
        assert sim["sleeve_attribution"][nm]["sharpe"] < 8.0

    enb = sim["meucci_enb"]
    assert enb["sleeve_count"] == pytest.approx(3.0)
    assert enb["effective_num_bets"] >= 1.8
    assert enb["max_pairwise_corr"] < 0.70

    # Realistic passive fill prob behavior: ~55-66% calm, significantly lower during vol spikes
    ex = sim["execution_stats"]
    assert 0.55 <= ex["calm_passive_fill_prob"] <= 0.68
    assert ex["vol_spike_passive_fill_prob"] < ex["calm_passive_fill_prob"] - 0.15


def test_inventory_caps_strictly_enforced_with_explicit_liquidation_cost() -> None:
    # Construct a directional multi-day selloff fixture with circuit breaker disabled so inventory hits the 4% cap!
    panel = build_l2_depth_mm_fixture_panel(n_days=90, n_symbols=10, seed=55, include_vol_spikes=False)
    stressed_series: Dict[str, SymbolDepthSeries] = {}
    for sym, s in panel.series.items():
        o_l, h_l, l_l, c_l = list(s.open_px), list(s.high_px), list(s.low_px), list(s.close_px)
        cur = c_l[39]
        for t in range(40, 75):
            o_l[t] = cur
            c_l[t] = max(1e-5, cur * 0.945)  # Persistent -5.5%/day selloff builds long bid-fill inventory
            h_l[t] = o_l[t] * 1.01
            l_l[t] = c_l[t] * 0.99
            cur = c_l[t]
        stressed_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=s.qvol_usd,
            bid_depth1_usd=s.bid_depth1_usd,
            ask_depth1_usd=s.ask_depth1_usd,
            bid_depth5_usd=s.bid_depth5_usd,
            ask_depth5_usd=s.ask_depth5_usd,
            spread_bp=s.spread_bp,
            funding_daily=s.funding_daily,
            depth_age_days=s.depth_age_days,
            is_hl_listed=s.is_hl_listed,
        )
    stress_panel = L2DepthMMPanel(dates=panel.dates, timestamps_ms=panel.timestamps_ms, series=stressed_series)
    cfg = L2DepthMMConfig(s3_enable_circuit_breaker=False, s3_quote_size_frac=0.095)
    sim = simulate_l2_depth_mm_engine(stress_panel, cfg)
    ex = sim["execution_stats"]

    assert ex["max_observed_symbol_inventory"] <= HARD_MAX_SYMBOL_INVENTORY + 1e-9
    assert ex["max_observed_gross_inventory"] <= HARD_MAX_GROSS_INVENTORY + 1e-9
    assert ex["inventory_liquidation_events"] > 0
    assert sim["pnl_decomposition"]["inventory_liquidation_cost_usd"] > 0.0
    assert sim["nav_conservation_residual_usd_str"] == "0.00"


def test_circuit_breakers_trip_on_injected_4sigma_and_5x_spread_shocks() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=200, n_symbols=12, seed=20261123, include_vol_spikes=True)
    sim = simulate_l2_depth_mm_engine(panel)
    cb = sim["execution_stats"]["circuit_breaker_trips"]
    assert cb["sigma_4x_trips"] > 0
    assert cb["spread_5x_trips"] > 0
    assert cb["total"] >= cb["sigma_4x_trips"] + cb["spread_5x_trips"]
    assert sim["execution_stats"]["inventory_liquidation_events"] > 0


def test_fail_closed_on_nan_inf_negative_prices_and_stale_depth() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=80, n_symbols=8, seed=19, include_vol_spikes=False)
    corrupt_series: Dict[str, SymbolDepthSeries] = {}
    for idx, (sym, s) in enumerate(panel.series.items()):
        c_l = list(s.close_px)
        sp_l = list(s.spread_bp)
        age_l = list(s.depth_age_days)
        if idx == 0:
            c_l[45] = float("nan")
            c_l[46] = float("inf")
        elif idx == 1:
            c_l[50] = -10.0
            sp_l[51] = -2.0
        elif idx == 2:
            # Stale depth beyond max_depth_stale_days=10 fails closed without crashing
            for k in range(40, 60):
                age_l[k] = 25
        corrupt_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=s.open_px,
            high_px=s.high_px,
            low_px=s.low_px,
            close_px=tuple(c_l),
            qvol_usd=s.qvol_usd,
            bid_depth1_usd=s.bid_depth1_usd,
            ask_depth1_usd=s.ask_depth1_usd,
            bid_depth5_usd=s.bid_depth5_usd,
            ask_depth5_usd=s.ask_depth5_usd,
            spread_bp=tuple(sp_l),
            funding_daily=s.funding_daily,
            depth_age_days=tuple(age_l),
            is_hl_listed=s.is_hl_listed,
        )
    c_panel = L2DepthMMPanel(dates=panel.dates, timestamps_ms=panel.timestamps_ms, series=corrupt_series)
    sim = simulate_l2_depth_mm_engine(c_panel)

    assert sim["execution_stats"]["circuit_breaker_trips"]["data_fail_closed_trips"] >= 4
    assert all(math.isfinite(r) for r in sim["daily_net_returns"])
    assert sim["nav_conservation_residual_usd_str"] == "0.00"
    dumps_strict_json(sim)

    # Non-monotonic timestamps fail closed immediately at panel validation
    bad_ts = list(panel.timestamps_ms)
    bad_ts[10] = bad_ts[9]
    with pytest.raises(ValueError, match="monotonic"):
        L2DepthMMPanel(dates=panel.dates, timestamps_ms=tuple(bad_ts), series=panel.series)


def test_no_mid_fills_positive_execution_frictions() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=140, n_symbols=12, seed=42)
    sim_1x = simulate_l2_depth_mm_engine(panel, L2DepthMMConfig(cost_mult=1.0))
    sim_2x = simulate_l2_depth_mm_engine(panel, L2DepthMMConfig(cost_mult=2.0))
    pd1 = sim_1x["pnl_decomposition"]
    pd2 = sim_2x["pnl_decomposition"]

    assert pd1["gross_spread_capture_usd"] > 0.0
    assert pd1["taker_fees_paid_usd"] > 0.0
    assert pd1["slippage_and_crossing_cost_usd"] > 0.0
    assert pd1["adverse_selection_markout_usd"] > 0.0
    assert pd1["maker_rebates_earned_usd"] > 0.0
    assert pd2["adverse_selection_markout_usd"] > pd1["adverse_selection_markout_usd"]
    assert pd2["taker_fees_paid_usd"] > pd1["taker_fees_paid_usd"]
    assert sim_2x["net_pnl_usd"] < sim_1x["net_pnl_usd"]


# ---------------------------------------------------------------------------
# 4. Mandatory Institutional Proof Suite
# ---------------------------------------------------------------------------
def test_mandatory_lookahead_shuffling_proof_bit_for_bit_prefix_sha256() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=160, n_symbols=12, seed=20261123)
    audit = verify_l2_mm_lookahead_invariance(panel, cutoff_idx=85, seed=999, n_null_trials=6)

    assert audit["passed"] is True
    assert audit["prefix_exact_match"] is True
    assert len(audit["base_prefix_sha256_16"]) == 16
    assert audit["base_prefix_sha256_16"] == audit["mutated_prefix_sha256_16"]
    assert audit["fingerprint_mismatches"] == 0
    assert audit["return_nav_mismatches"] == 0
    assert audit["checked_prefix_bars"] == 86

    null_ctrl = audit["sign_randomized_null_control"]
    assert null_ctrl["n_trials"] == 6
    assert null_ctrl["null_collapsed_below_real"] is True
    assert null_ctrl["real_s1_sharpe"] > null_ctrl["null_s1_mean_sharpe"]


def test_signal_lag_one_bar_delayed_execution() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=160, n_symbols=12, seed=20261123)
    sim_lag0 = simulate_l2_depth_mm_engine(panel, L2DepthMMConfig(signal_lag=0))
    sim_lag1 = simulate_l2_depth_mm_engine(panel, L2DepthMMConfig(signal_lag=1))
    assert sim_lag1["signal_lag"] == 1
    assert sim_lag1["nav_conservation_residual_usd_str"] == "0.00"
    assert sim_lag1["prefix_sha256_16"] != sim_lag0["prefix_sha256_16"]
    assert math.isfinite(sim_lag1["metrics"]["sharpe"])


def test_cost_and_toxicity_stress_1x_to_3x_monotonic_and_breakeven() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=240, n_symbols=16, seed=20261123)
    stress = run_l2_mm_cost_and_toxicity_stress(panel, multipliers=DEFAULT_COST_MULTIPLIERS)

    assert stress["multipliers"] == list(DEFAULT_COST_MULTIPLIERS)
    assert stress["monotonic"] is True
    assert stress["passes_2x_stress"] is True
    assert stress["cost_breakeven_mult"] > 2.0
    assert len(stress["rows"]) == 4
    # Confirm adverse-selection markout rises strictly with stress multiplier
    markouts = [r["adverse_selection_markout_usd"] for r in stress["rows"]]
    assert markouts[0] < markouts[1] < markouts[2] < markouts[3]


def test_seven_crisis_stress_replay_and_circuit_breaker_protection() -> None:
    crises = run_l2_mm_seven_crisis_stress(seed=20261123)

    assert crises["total_scenarios"] == 7
    assert set(crises["scenarios"].keys()) == set(CANONICAL_CRISIS_ORDER)
    assert crises["all_survived"] is True
    assert crises["survived_count"] == 7
    assert crises["worst_crisis_drawdown"] < 0.25
    assert crises["total_circuit_breaker_trips"] > 100

    # Verify circuit breakers materially reduce toxic-flow drawdown vs unprotected quoting
    improved = 0
    for cid in CANONICAL_CRISIS_ORDER:
        sc = crises["scenarios"][cid]
        assert sc["survived"] is True
        assert sc["circuit_breaker_trips"]["total"] > 0
        if sc["protected_max_drawdown"] < sc["unprotected_max_drawdown"]:
            improved += 1
    assert improved == 7


def test_purged_wf_oos_cscv_pbo_and_dsr_discipline() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=240, n_symbols=14, seed=20261123)
    res = run_l2_mm_purged_wf_and_pbo(panel, n_folds=5, purge_bars=5, embargo_bars=5, n_cscv_splits=8)

    wf = res["purged_walk_forward_oos"]
    assert wf["n_folds"] == 5
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    for fold in wf["folds"]:
        # Strict temporal purge gap between training end and OOS test start
        assert fold["train_range"][1] + fold["purge_bars"] <= fold["test_range"][0]
        assert fold["embargo_until"] >= fold["test_range"][1]

    pbo = res["cscv_pbo"]
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0
    assert pbo["pbo"] < 0.50


def test_l2_book_depth_capacity_curve_saturation_and_breakeven() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=200, n_symbols=14, seed=20261123)
    sim = simulate_l2_depth_mm_engine(panel)
    cap = compute_l2_book_capacity_curve(sim, panel, aum_tiers_usd=DEFAULT_AUM_TIERS_USD)

    assert cap["l2_book_depth_ceiling_usd"] > 0.0
    assert cap["breakeven_aum_usd"] > 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]

    tiers = cap["tiers"]
    assert len(tiers) == len(DEFAULT_AUM_TIERS_USD)
    # Sharpe monotonically decays as AUM scales into the L2 book depth ceiling
    for i in range(len(tiers) - 1):
        assert tiers[i]["net_sharpe"] >= tiers[i + 1]["net_sharpe"] - 1e-6
    # At $250M institutional AUM, L2 book utilization saturates past 1.0 and fill efficiency drops < 1.0
    assert tiers[-1]["l2_book_utilization"] > 1.0
    assert tiers[-1]["maker_fill_efficiency"] < 1.0


# ---------------------------------------------------------------------------
# 5. Isolated On-Disk Parquet & BBO Tape Loader Compatibility Tests
# ---------------------------------------------------------------------------
def test_disk_loader_real_apex_schemas_and_tape_bbo_in_tmp_dir(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    depth_dir = tmp_path / "data" / "depth"
    ohlcv_dir = tmp_path / "data" / "universe_ohlcv"
    hl_dir = tmp_path / "data" / "hl" / "d1"
    tape_dir = tmp_path / "data" / "hl" / "tape" / "bbo" / "2025-02-15"
    for d in (depth_dir, ohlcv_dir, hl_dir, tape_dir):
        d.mkdir(parents=True, exist_ok=True)

    idx_daily = pd.date_range("2025-01-01", periods=70, freq="D")
    idx_5d = idx_daily[::5]

    # Coin 1 (BTC): real APEX depth1/depth5/skew5 + universe_ohlcv + hl/d1
    pd.DataFrame(
        {
            "depth1": [2.2e8 + i * 2e6 for i in range(len(idx_5d))],
            "depth5": [8.5e8 + i * 5e6 for i in range(len(idx_5d))],
            "skew5": [0.12 if i % 2 == 0 else -0.08 for i in range(len(idx_5d))],
        },
        index=idx_5d,
    ).to_parquet(depth_dir / "BTCUSDT.parquet")
    pd.DataFrame(
        {
            "open": [60_000.0 + i * 90.0 for i in range(len(idx_daily))],
            "high": [60_900.0 + i * 90.0 for i in range(len(idx_daily))],
            "low": [59_200.0 + i * 90.0 for i in range(len(idx_daily))],
            "close": [60_100.0 + i * 90.0 for i in range(len(idx_daily))],
            "volume": [25_000] * len(idx_daily),
            "qvol": [1.5e9] * len(idx_daily),
            "trades": [400_000] * len(idx_daily),
        },
        index=idx_daily,
    ).to_parquet(ohlcv_dir / "BTCUSDT.parquet")
    pd.DataFrame(
        {"o": [60_000.0] * len(idx_daily), "h": [60_900.0] * len(idx_daily), "l": [59_200.0] * len(idx_daily), "c": [60_100.0] * len(idx_daily), "v": [10_000.0] * len(idx_daily)},
        index=idx_daily,
    ).to_parquet(hl_dir / "BTC.parquet")

    # Coin 2 (ETH): alternate explicit bid_depth/ask_depth schema + hl/d1 fallback ONLY (no universe_ohlcv!)
    pd.DataFrame(
        {
            "bid_depth": [6.5e7 + i * 1e6 for i in range(len(idx_5d))],
            "ask_depth": [5.5e7 + i * 8e5 for i in range(len(idx_5d))],
        },
        index=idx_5d,
    ).to_parquet(depth_dir / "ETHUSDT.parquet")
    pd.DataFrame(
        {
            "o": [3_000.0 + i * 8.0 for i in range(len(idx_daily))],
            "h": [3_080.0 + i * 8.0 for i in range(len(idx_daily))],
            "l": [2_940.0 + i * 8.0 for i in range(len(idx_daily))],
            "c": [3_010.0 + i * 8.0 for i in range(len(idx_daily))],
            "v": [220_000.0] * len(idx_daily),
        },
        index=idx_daily,
    ).to_parquet(hl_dir / "ETH.parquet")

    # Observed HL BBO tape (.csv.gz) timestamped 2025-02-15T01:00:00Z (bar index 45 of 2025-01-01..2025-03-11)
    csv_text = (
        "time,coin,bid,bid_sz,ask,ask_sz\n"
        "1739581200000,BTC,65000.0,2.5,65006.5,1.8\n"
        "1739581200500,ETH,3200.0,15.0,3200.64,12.0\n"
    )
    with gzip.open(tape_dir / "01.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write(csv_text)

    panel = load_l2_depth_mm_panel_from_disk(tmp_path, max_symbols=10, min_overlap_days=40, depth_arrival_lag_days=1)
    assert panel.n_bars == 70
    assert set(panel.symbols) == {"BTC", "ETH"}
    assert panel.provenance["source"] == "REAL_ON_DISK_PARQUET_AND_TAPE"
    assert panel.provenance["tape_bbo_coins_found"] == 2
    assert panel.provenance["tape_bbo_calibration_mode"] == "CAUSAL_EXPANDING_MEDIAN_BAR_GE_OBS_DATE"
    assert "apex_depth1_depth5_skew5" in panel.provenance["schema_variants_handled"]
    assert "explicit_bid_ask_depth" in panel.provenance["schema_variants_handled"]
    assert "hl_d1_ohlcv" in panel.provenance["schema_variants_handled"]

    # Strict causal arrival lag=1: day 0 has NO depth yet (age=None), day 1 has age=0
    assert panel.series["BTC"].depth_age_days[0] is None
    assert panel.series["BTC"].depth_age_days[1] == 0
    assert panel.series["BTC"].observed_tape_spread_bp == pytest.approx(1.0, rel=1e-2)
    assert panel.series["ETH"].observed_tape_spread_bp == pytest.approx(2.0, rel=1e-2)
    # Exchange-only BBO without explicit recv_ts applies causally starting at idx_obs + 1 (never same-day!)
    idx_obs = panel.dates.index("2025-02-15")
    assert panel.series["BTC"].spread_bp[idx_obs] > panel.series["BTC"].spread_bp[idx_obs + 1] * 1.8

    sim = simulate_l2_depth_mm_engine(panel, L2DepthMMConfig(warmup_bars=15))
    assert sim["nav_conservation_residual_usd_str"] == "0.00"
    dumps_strict_json(sim)


def test_causal_bbo_spread_calibration_never_broadcasts_future_bbo_backwards(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    depth_dir = tmp_path / "data" / "depth"
    ohlcv_dir = tmp_path / "data" / "universe_ohlcv"
    hl_dir = tmp_path / "data" / "hl" / "d1"
    for d in (depth_dir, ohlcv_dir, hl_dir):
        d.mkdir(parents=True, exist_ok=True)

    idx_daily = pd.date_range("2025-01-01", periods=70, freq="D")
    idx_5d = idx_daily[::5]

    for sym, px0 in (("BTC", 60_000.0), ("ETH", 3_000.0)):
        pd.DataFrame(
            {"depth1": [1.5e8] * len(idx_5d), "depth5": [5.0e8] * len(idx_5d), "skew5": [0.15] * len(idx_5d)},
            index=idx_5d,
        ).to_parquet(depth_dir / f"{sym}USDT.parquet")
        # Constant relative intraday range (2%) so spread_bp scales purely with base_sp_i
        pd.DataFrame(
            {
                "open": [px0] * len(idx_daily),
                "high": [px0 * 1.01] * len(idx_daily),
                "low": [px0 * 0.99] * len(idx_daily),
                "close": [px0] * len(idx_daily),
                "volume": [20_000.0] * len(idx_daily),
                "qvol": [1.2e9] * len(idx_daily),
            },
            index=idx_daily,
        ).to_parquet(ohlcv_dir / f"{sym}USDT.parquet")
        pd.DataFrame(
            {"o": [px0] * len(idx_daily), "h": [px0 * 1.01] * len(idx_daily), "l": [px0 * 0.99] * len(idx_daily), "c": [px0] * len(idx_daily), "v": [10_000.0] * len(idx_daily)},
            index=idx_daily,
        ).to_parquet(hl_dir / f"{sym}.parquet")

    # 1. Future BBO file AFTER panel end (2026-11-23) must NEVER leak into 2025 bars!
    future_dir = tmp_path / "data" / "hl" / "tape" / "bbo" / "2026-11-23"
    future_dir.mkdir(parents=True, exist_ok=True)
    with gzip.open(future_dir / "01.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("time,coin,bid,bid_sz,ask,ask_sz\n1795395824516,BTC,60000.0,1.0,60300.0,1.0\n")  # 50 bp spread!
    p_fut_wide = load_l2_depth_mm_panel_from_disk(tmp_path, max_symbols=10, min_overlap_days=40)

    with gzip.open(future_dir / "01.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("time,coin,bid,bid_sz,ask,ask_sz\n1795395824516,BTC,60000.0,1.0,60003.0,1.0\n")  # 0.5 bp spread!
    p_fut_tight = load_l2_depth_mm_panel_from_disk(tmp_path, max_symbols=10, min_overlap_days=40)

    assert p_fut_wide.series["BTC"].observed_tape_spread_bp is None
    assert p_fut_tight.series["BTC"].observed_tape_spread_bp is None
    assert p_fut_wide.series["BTC"].spread_bp == p_fut_tight.series["BTC"].spread_bp
    expected_default_sp = 2.5 * (0.75 + 12.0 * 0.02)
    assert all(sp == pytest.approx(expected_default_sp, rel=1e-6) for sp in p_fut_wide.series["BTC"].spread_bp)

    # 2. In-window BBO files on 2025-02-01 (day 31) and 2025-02-20 (day 50):
    #    mutating the future 2025-02-20 file MUST NOT alter bars < 2025-02-20 spreads or simulated P&L!
    d1_dir = tmp_path / "data" / "hl" / "tape" / "bbo" / "2025-02-01"
    d2_dir = tmp_path / "data" / "hl" / "tape" / "bbo" / "2025-02-20"
    d1_dir.mkdir(parents=True, exist_ok=True)
    d2_dir.mkdir(parents=True, exist_ok=True)
    # 2025-02-01: BTC spread = 1.0 bp
    with gzip.open(d1_dir / "00.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("time,coin,bid,bid_sz,ask,ask_sz\n1738368000000,BTC,60000.0,1.0,60006.0,1.0\n")
    # 2025-02-20 (run A): BTC spread = 5.0 bp -> causal expanding median on >= 2025-02-20 is median(1.0, 5.0) = 3.0 bp
    with gzip.open(d2_dir / "00.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("time,coin,bid,bid_sz,ask,ask_sz\n1740009600000,BTC,60000.0,1.0,60030.0,1.0\n")
    p_a = load_l2_depth_mm_panel_from_disk(tmp_path, max_symbols=10, min_overlap_days=40)
    sim_a = simulate_l2_depth_mm_engine(p_a, L2DepthMMConfig(warmup_bars=15))

    # 2025-02-20 (run B): mutate future BBO file to 25.0 bp!
    with gzip.open(d2_dir / "00.csv.gz", "wt", encoding="utf-8") as fh:
        fh.write("time,coin,bid,bid_sz,ask,ask_sz\n1740009600000,BTC,60000.0,1.0,60150.0,1.0\n")
    p_b = load_l2_depth_mm_panel_from_disk(tmp_path, max_symbols=10, min_overlap_days=40)
    sim_b = simulate_l2_depth_mm_engine(p_b, L2DepthMMConfig(warmup_bars=15))

    idx_d1 = p_a.dates.index("2025-02-01")
    idx_d2 = p_a.dates.index("2025-02-20")
    mult = 0.75 + 12.0 * 0.02

    # Pre-availability bars (<= 2025-02-01 for exchange-only BBO without recv_ts) stay on conservative default (2.5 bp)
    assert all(sp == pytest.approx(2.5 * mult, rel=1e-4) for sp in p_a.series["BTC"].spread_bp[: idx_d1 + 1])
    # First causal window [2025-02-02 .. 2025-02-20] uses observed BBO spread (6 / 60003 * 10000 bp)
    sp_d1_exact = (6.0 / 60003.0) * 10_000.0
    sp_d2_a_exact = (30.0 / 60015.0) * 10_000.0
    sp_d2_b_exact = (150.0 / 60075.0) * 10_000.0
    assert all(sp == pytest.approx(sp_d1_exact * mult, rel=1e-6) for sp in p_a.series["BTC"].spread_bp[idx_d1 + 1 : idx_d2 + 1])
    # Second causal window [>= 2025-02-21] uses exact causal expanding median
    assert p_a.series["BTC"].spread_bp[idx_d2 + 1] == pytest.approx(0.5 * (sp_d1_exact + sp_d2_a_exact) * mult, rel=1e-6)
    assert p_b.series["BTC"].spread_bp[idx_d2 + 1] == pytest.approx(0.5 * (sp_d1_exact + sp_d2_b_exact) * mult, rel=1e-6)

    # Bit-for-bit prefix invariance on ALL bars <= 2025-02-20 (spreads, decisions, returns, NAV)!
    assert p_a.series["BTC"].spread_bp[: idx_d2 + 1] == p_b.series["BTC"].spread_bp[: idx_d2 + 1]
    assert sim_a["decision_fingerprints"][: idx_d2 + 1] == sim_b["decision_fingerprints"][: idx_d2 + 1]
    assert sim_a["daily_net_returns"][: idx_d2 + 1] == sim_b["daily_net_returns"][: idx_d2 + 1]
    assert sim_a["daily_nav_usd"][: idx_d2 + 1] == sim_b["daily_nav_usd"][: idx_d2 + 1]


def test_h4_house_mm_flat_gap_down_bars_book_zero_out_of_range_bid_fills() -> None:
    """Codex Re-Audit H4: flat bars gapping down 4% must NEVER book bid fills above [low, high]."""
    from dataclasses import replace

    base = build_l2_depth_mm_fixture_panel(n_days=55, n_symbols=4, seed=91, include_vol_spikes=False)
    gap_series = {}
    for sym, s in base.series.items():
        o_l, h_l, l_l, c_l = list(s.open_px), list(s.high_px), list(s.low_px), list(s.close_px)
        px = float(c_l[19])
        for i in range(20, base.n_bars):
            px *= 0.96  # Flat -4% gap-down bar: open == high == low == close strictly BELOW prior bid_px!
            o_l[i] = h_l[i] = l_l[i] = c_l[i] = px
        gap_series[sym] = replace(s, open_px=tuple(o_l), high_px=tuple(h_l), low_px=tuple(l_l), close_px=tuple(c_l))
    gap_panel = replace(base, series=gap_series)
    sim = simulate_l2_depth_mm_engine(
        gap_panel,
        L2DepthMMConfig(
            sleeve_weight_l2_imbalance=0.0,
            sleeve_weight_maker_rebate=0.0,
            sleeve_weight_intafaced_mm=1.0,
            warmup_bars=20,
            s3_enable_circuit_breaker=False,
        ),
    )
    assert sim["execution_stats"]["s3_bid_touches"] == 0
    assert sim["execution_stats"]["s3_ask_touches"] == 0
    assert sim["execution_stats"]["total_trades"] == 0


def test_house_mm_fill_realism_side_cap_price_touch_and_unmatched_inventory_mtm() -> None:
    base = build_l2_depth_mm_fixture_panel(n_days=55, n_symbols=6, seed=77, include_vol_spikes=False)
    cfg_s3_only = L2DepthMMConfig(
        sleeve_weight_l2_imbalance=0.0,
        sleeve_weight_maker_rebate=0.0,
        sleeve_weight_intafaced_mm=1.0,
        warmup_bars=20,
        s3_enable_circuit_breaker=False,
    )

    # 1. No-touch panel: post-warmup bars have zero intraday range (open=high=low=close=prev_close),
    #    strictly inside (bid_px, ask_px) -> ZERO fills and ZERO spread capture!
    no_touch_series: Dict[str, SymbolDepthSeries] = {}
    for sym, s in base.series.items():
        o_l, h_l, l_l, c_l = list(s.open_px), list(s.high_px), list(s.low_px), list(s.close_px)
        anchor = c_l[20]
        for t in range(21, base.n_bars):
            o_l[t] = anchor
            h_l[t] = anchor
            l_l[t] = anchor
            c_l[t] = anchor
        no_touch_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=s.qvol_usd,
            bid_depth1_usd=s.bid_depth1_usd,
            ask_depth1_usd=s.ask_depth1_usd,
            bid_depth5_usd=s.bid_depth5_usd,
            ask_depth5_usd=s.ask_depth5_usd,
            spread_bp=s.spread_bp,
            funding_daily=(0.0,) * base.n_bars,
            depth_age_days=s.depth_age_days,
            is_hl_listed=s.is_hl_listed,
        )
    no_touch_panel = L2DepthMMPanel(dates=base.dates, timestamps_ms=base.timestamps_ms, series=no_touch_series)
    sim_nt = simulate_l2_depth_mm_engine(no_touch_panel, cfg_s3_only)
    assert sim_nt["execution_stats"]["s3_no_touch_bars"] > 0
    assert sim_nt["execution_stats"]["s3_bid_touches"] == 0
    assert sim_nt["execution_stats"]["s3_ask_touches"] == 0
    assert sim_nt["execution_stats"]["total_trades"] == 0
    assert sim_nt["pnl_decomposition"]["gross_spread_capture_usd"] == 0.0
    assert sim_nt["net_pnl_usd"] == 0.0

    # 2. Bid-only single-sided touch panel: high == prev_close (< ask_px), low/close drop -4% (<= bid_px)
    #    -> ZERO matched round-trip spread capture, explicit long inventory marked down to close!
    bid_only_series: Dict[str, SymbolDepthSeries] = {}
    for sym, s in base.series.items():
        o_l, h_l, l_l, c_l = list(s.open_px), list(s.high_px), list(s.low_px), list(s.close_px)
        cur = c_l[20]
        for t in range(21, base.n_bars):
            o_l[t] = cur
            h_l[t] = cur  # strictly below ask_px!
            c_l[t] = cur * 0.96
            l_l[t] = cur * 0.955  # clearly touches bid_px!
            cur = c_l[t]
        bid_only_series[sym] = SymbolDepthSeries(
            symbol=s.symbol,
            open_px=tuple(o_l),
            high_px=tuple(h_l),
            low_px=tuple(l_l),
            close_px=tuple(c_l),
            qvol_usd=s.qvol_usd,
            bid_depth1_usd=s.bid_depth1_usd,
            ask_depth1_usd=s.ask_depth1_usd,
            bid_depth5_usd=s.bid_depth5_usd,
            ask_depth5_usd=s.ask_depth5_usd,
            spread_bp=s.spread_bp,
            funding_daily=(0.0,) * base.n_bars,
            depth_age_days=s.depth_age_days,
            is_hl_listed=s.is_hl_listed,
        )
    bid_only_panel = L2DepthMMPanel(dates=base.dates, timestamps_ms=base.timestamps_ms, series=bid_only_series)
    sim_bo = simulate_l2_depth_mm_engine(bid_only_panel, cfg_s3_only)
    assert sim_bo["execution_stats"]["s3_bid_touches"] > 0
    assert sim_bo["execution_stats"]["s3_ask_touches"] == 0
    assert sim_bo["execution_stats"]["s3_both_touches"] == 0
    # Strict cap <= 1.00 * quoted_size (NEVER 135%!)
    assert sim_bo["execution_stats"]["s3_max_side_fill_frac"] <= 1.0 + 1e-12
    # ZERO matched round-trip spread capture when only one side touched!
    assert sim_bo["pnl_decomposition"]["gross_spread_capture_usd"] == 0.0
    # Unmatched bid fill creates directional long inventory marked down to bar close -> negative directional PnL!
    assert sim_bo["execution_stats"]["max_observed_symbol_inventory"] > 0.0
    assert sim_bo["pnl_decomposition"]["directional_alpha_pnl_usd"] < 0.0
    assert sim_bo["nav_conservation_residual_usd_str"] == "0.00"

    # 3. Normal two-sided fixture also strictly obeys <= 1.00 fill fraction cap
    sim_norm = simulate_l2_depth_mm_engine(base, cfg_s3_only)
    assert sim_norm["execution_stats"]["s3_max_side_fill_frac"] <= 1.0 + 1e-12
    assert sim_norm["execution_stats"]["s3_both_touches"] > 0
    assert sim_norm["pnl_decomposition"]["gross_spread_capture_usd"] > 0.0
    assert sim_norm["nav_conservation_residual_usd_str"] == "0.00"


def test_disk_loader_fails_closed_on_missing_directory(tmp_path: Path) -> None:
    pytest.importorskip("pandas")
    with pytest.raises(FileNotFoundError):
        load_l2_depth_mm_panel_from_disk(tmp_path)


# ---------------------------------------------------------------------------
# 6. Config Validation & Unified Institutional Summary Seal
# ---------------------------------------------------------------------------
def test_config_validation_rejects_bad_caps_and_booleans() -> None:
    with pytest.raises(ValueError, match="hard cap"):
        L2DepthMMConfig(s3_max_symbol_inventory=0.06)
    with pytest.raises(ValueError, match="hard cap"):
        L2DepthMMConfig(s3_max_gross_inventory=2.0)
    with pytest.raises(ValueError, match="sum to 1.0"):
        L2DepthMMConfig(sleeve_weight_l2_imbalance=0.5, sleeve_weight_maker_rebate=0.5, sleeve_weight_intafaced_mm=0.5)
    with pytest.raises(ValueError):
        L2DepthMMConfig(cost_mult=True)  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        L2DepthMMConfig(s1_taker_venue_tier="invalid_tier")


def test_build_l2_depth_mm_summary_complete_and_strict_json_sealed() -> None:
    panel = build_l2_depth_mm_fixture_panel(n_days=220, n_symbols=14, seed=20261123)
    s1 = build_l2_depth_mm_summary(panel=panel, seed=20261123)
    s2 = build_l2_depth_mm_summary(panel=panel, seed=20261123)

    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["nav_accounting"]["nav_conservation_residual_usd_str"] == "0.00"
    assert s1["lookahead_audit"]["passed"] is True
    assert s1["seven_crisis_stress"]["all_survived"] is True
    assert s1["cost_and_toxicity_stress"]["monotonic"] is True
    assert s1["dsr_discipline"]["n_trials"] == REGISTRY_TRIALS
    assert s1["dsr_discipline"]["firm_sr_sd"] == pytest.approx(0.91)
    assert len(s1["summary_sha256"]) == 64
    assert s1["summary_sha256"] == s2["summary_sha256"]

    # Strict RFC-8259 JSON roundtrip with allow_nan=False
    serialized = dumps_strict_json(s1)
    parsed = json.loads(serialized)
    assert parsed["summary_sha256"] == s1["summary_sha256"]
    assert "NaN" not in serialized and "Infinity" not in serialized


def test_h3_bbo_file_selection_never_displaces_eligible_file_under_extra_post_midnight_files(tmp_path: Path) -> None:
    """H3 Final-Audit Regression: Adding >= 7 BBO files (incl. post-midnight replay into an earlier exchange-hour file)
    MUST NEVER displace an eligible earlier file via an arbitrary file-count cutoff."""
    pd = pytest.importorskip("pandas")

    depth_dir = tmp_path / "data" / "depth"
    d1_dir = tmp_path / "data" / "hl" / "d1"
    bbo_day_dir = tmp_path / "data" / "hl" / "tape" / "bbo" / "2026-11-12"
    depth_dir.mkdir(parents=True)
    d1_dir.mkdir(parents=True)
    bbo_day_dir.mkdir(parents=True)

    idx = pd.date_range("2026-11-10", periods=5, freq="D")
    pd.DataFrame(
        {"depth1": [500_000.0] * 5, "depth5": [2_000_000.0] * 5, "skew5": [0.1] * 5},
        index=idx,
    ).to_parquet(depth_dir / "BTCUSDT.parquet")
    pd.DataFrame(
        {"o": [100.0] * 5, "h": [101.0] * 5, "l": [99.0] * 5, "c": [100.0] * 5, "v": [1_000_000.0] * 5},
        index=idx,
    ).to_parquet(d1_dir / "BTC.parquet")

    # Day 2026-11-12: 6 earlier-hour files with 10 bp spread + 1 late file (23.parquet) with 40 bp spread!
    for h_i in range(6):
        ts_h = pd.Timestamp(f"2026-11-12T{10 + h_i:02d}:00:00Z")
        pd.DataFrame(
            [{"ts": ts_h, "arrival_ts": ts_h + pd.Timedelta(seconds=1), "coin": "BTC", "bid": 99.95, "ask": 100.05}]
        ).to_parquet(bbo_day_dir / f"{10 + h_i:02d}.parquet")
    ts_23 = pd.Timestamp("2026-11-12T23:00:00Z")
    pd.DataFrame(
        [{"ts": ts_23, "arrival_ts": ts_23 + pd.Timedelta(seconds=1), "coin": "BTC", "bid": 99.80, "ask": 100.20}]
    ).to_parquet(bbo_day_dir / "23.parquet")

    p_before = load_l2_depth_mm_panel_from_disk(tmp_path, min_overlap_days=3)
    sp_before = p_before.series["BTC"].spread_bp[2]

    # Now add a post-midnight replay row (arrival_ts on 2026-11-13!) inside a brand-new 09.parquet file
    # (sorts lexicographically earlier and adds an 8th file under default max_tape_files=6 -> MUST NOT displace 23.parquet!)
    ts_09 = pd.Timestamp("2026-11-12T09:00:00Z")
    rx_next = pd.Timestamp("2026-11-13T00:05:00Z")
    pd.DataFrame(
        [{"ts": ts_09, "arrival_ts": rx_next, "coin": "BTC", "bid": 99.99, "ask": 100.01}]
    ).to_parquet(bbo_day_dir / "09.parquet")

    p_after = load_l2_depth_mm_panel_from_disk(tmp_path, min_overlap_days=3)
    sp_after = p_after.series["BTC"].spread_bp[2]
    assert sp_after == pytest.approx(sp_before, abs=1e-9), (
        f"Post-midnight replay in 8th BBO file displaced eligible file: {sp_before} -> {sp_after}"
    )
