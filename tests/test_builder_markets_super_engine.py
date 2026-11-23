"""Comprehensive offline test suite for APEX Wave 17 Engine #4 —
HIP-3 Builder Markets Multi-Sleeve Consolidator (`builder_markets_super_engine`).

Verifies:
  1. AST pure-stdlib top-level purity, lazy-only pandas inside disk loader, zero wall-clock,
     and constitutional `PAPER_SHADOW_ONLY` / `live_order_capable=False` / `fee_schedule_verified=False`.
  2. Fail-closed `PermissionError` on `live=True` across every public API and config.
  3. Config validation rejecting cap violations and `< 3.0x` twin cost hurdle.
  4. Dual HIP-3 fee schedules (Growth `0.9/0.3 bp` vs Standard `9.0/3.0 bp`), Binance TradFi
     (`5.0/2.0 bp`), tiered slippage (`1/3/8 bp`), `3.0x` off-hours/weekend widening, and
     Hyperliquid 5-sig-fig tick rounding (zero mid fills).
  5. Wave 16A Corporate-Action Split Guard: forward split (`4:1`), reverse split (`1:4`),
     unannounced `> 35%` jump quarantine, systemic crash distinction, dirty/NaN/non-monotonic
     bar quarantine, zero phantom PnL credit, and unblockable risk reductions.
  6. Builder-specific position & margin caps (`<= 6%` asset, `<= 10%` twin pair, `<= 1.0x`
     weekend gross, `<= 2.5x` RTH gross, isolated-only margin tracking, zero cross-venue netting).
  7. All 4 strictly causal orthogonal sleeves (`hip3_weekend_gap_convergence`,
     `builder_twin_parity_arb`, `builder_rth_momentum_orb`, `builder_clientele_tug_fade`),
     central-book netting turnover reduction & fee savings, and Meucci ENB.
  8. Exact `Decimal` (`ROUND_HALF_UP`) NAV conservation (`$0.00` residual), funding sign
     convention (positive = long pays), and stale-data / clock-skew fail-closed halt.
  9. Mandatory Lookahead Shuffling Proof (`prefix_sha256_16` bit-for-bit equality + shuffled-label
     null control), cost stress (`1x/1.5x/2x/3x` + `cost_breakeven_mult`), Almgren-Chriss
     capacity scaling (`$100k -> $250M`), 7-crisis stress, Purged WF OOS (`purge=5, embargo=5`),
     CSCV PBO, DSR (`N=320`, `FIRM_SR_SD=0.91`), isolated disk parquet loader, and strict
     RFC-8259 JSON determinism.
"""
from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
import re
from typing import Dict, List

import pytest

from apex.strategies.builder_markets_super_engine import (
    ADVISORY_ONLY,
    CANONICAL_TWIN_PAIRS,
    CANDIDATE_STATUS,
    DAY_MS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    ENGINE_ID,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    GROWTH_MAKER_BP,
    GROWTH_TAKER_BP,
    LIVE_ORDER_CAPABLE,
    MAX_BUILDER_ASSET_WEIGHT,
    MAX_RTH_GROSS,
    MAX_TWIN_PAIR_GROSS,
    MAX_WEEKEND_GROSS,
    OFF_HOURS_SLIP_MULT,
    PAPER_SHADOW_ONLY,
    SLEEVE_CLIENTELE_TUG,
    SLEEVE_NAMES,
    SLEEVE_RTH_MOM_ORB,
    SLEEVE_TWIN_PARITY,
    SLEEVE_WEEKEND_GAP,
    SLIP_TIER1_BP,
    SLIP_TIER2_BP,
    SLIP_TIER3_BP,
    STANDARD_MAKER_BP,
    STANDARD_TAKER_BP,
    TRADFI_TAKER_BP,
    BuilderAssetMeta,
    BuilderBar,
    BuilderMarketPanel,
    BuilderMarketsConfig,
    assert_paper_shadow_only,
    build_builder_fixture_panel,
    build_builder_markets_summary,
    compare_growth_vs_standard_fees,
    compute_builder_cscv_pbo,
    compute_meucci_enb,
    compute_sleeve_targets_causal,
    dumps_strict_json,
    effective_fee_bp,
    hl_tick_size,
    live_order_capable,
    load_builder_panel_from_disk,
    round_to_hl_tick,
    run_builder_capacity_scaling,
    run_builder_cost_stress,
    run_builder_purged_walk_forward,
    run_builder_seven_crisis_stress,
    run_corporate_action_split_guard,
    simulate_builder_markets_engine,
    verify_builder_lookahead_invariance,
)
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "builder_markets_super_engine.py"

ALLOWED_TOP_LEVEL_STDLIB = frozenset({
    "__future__",
    "dataclasses",
    "datetime",
    "decimal",
    "hashlib",
    "itertools",
    "json",
    "math",
    "pathlib",
    "random",
    "typing",
})


def _utc_ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.fixture(scope="module")
def fixture_panel() -> BuilderMarketPanel:
    return build_builder_fixture_panel(n_days=320, seed=20261123, inject_corporate_action_splits=True)


@pytest.fixture(scope="module")
def base_sim(fixture_panel: BuilderMarketPanel) -> Dict:
    return simulate_builder_markets_engine(fixture_panel, BuilderMarketsConfig())


# ---------------------------------------------------------------------------
# 1. Pure Stdlib AST Audit & Constitutional Safety
# ---------------------------------------------------------------------------
def test_ast_pure_stdlib_top_level_and_constitutional_safety() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    # Top-level imports MUST be strictly pure Python stdlib only
    top_level_roots = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_level_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top_level_roots.add(node.module.split(".")[0])
    assert not (top_level_roots - ALLOWED_TOP_LEVEL_STDLIB), (
        f"Unexpected top-level imports: {sorted(top_level_roots - ALLOWED_TOP_LEVEL_STDLIB)}"
    )

    # Any non-stdlib import inside functions MUST only be lazy `pandas` inside `load_builder_panel_from_disk`
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import):
                    for alias in sub.names:
                        root = alias.name.split(".")[0]
                        if root not in ALLOWED_TOP_LEVEL_STDLIB:
                            assert node.name == "load_builder_panel_from_disk" and root == "pandas"
                elif isinstance(sub, ast.ImportFrom) and sub.module and getattr(sub, "module", None) != "apex.trials":
                    root = sub.module.split(".")[0]
                    if root not in ALLOWED_TOP_LEVEL_STDLIB:
                        assert node.name == "load_builder_panel_from_disk" and root == "pandas"

    # Zero ambient wall-clock, shell, network, or unsafe eval/exec/open calls anywhere
    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call {node.func.id}()"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attr .{node.func.attr}()"

    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert ADVISORY_ONLY is True
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ENGINE_ID == "builder_markets_super_engine"


# ---------------------------------------------------------------------------
# 2. Fail-Closed PermissionError on live=True Across All Entrypoints
# ---------------------------------------------------------------------------
def test_live_true_and_invalid_modes_raise_permission_error_everywhere(
    fixture_panel: BuilderMarketPanel,
) -> None:
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live_cap=True)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        BuilderMarketsConfig(live=True)
    with pytest.raises(PermissionError):
        BuilderMarketsConfig(live_order_capable=True)
    with pytest.raises(PermissionError):
        BuilderMarketsConfig(execution_mode="LIVE_MAINNET")
    with pytest.raises(PermissionError):
        run_corporate_action_split_guard(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        compute_sleeve_targets_causal(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        simulate_builder_markets_engine(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        compare_growth_vs_standard_fees(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        run_builder_cost_stress(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        run_builder_capacity_scaling(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        verify_builder_lookahead_invariance(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        run_builder_seven_crisis_stress(live=True)
    with pytest.raises(PermissionError):
        run_builder_purged_walk_forward(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        compute_builder_cscv_pbo(fixture_panel, live=True)
    with pytest.raises(PermissionError):
        build_builder_markets_summary(fixture_panel, live=True)


# ---------------------------------------------------------------------------
# 3. Config Validation Rejects Cap Breaches & Invalid Parameters
# ---------------------------------------------------------------------------
def test_config_validation_rejects_cap_breaches_and_bad_hurdles() -> None:
    with pytest.raises(ValueError):
        BuilderMarketsConfig(max_asset_weight=0.08)  # > 6%
    with pytest.raises(ValueError):
        BuilderMarketsConfig(max_twin_pair_gross=0.12)  # > 10%
    with pytest.raises(ValueError):
        BuilderMarketsConfig(max_weekend_gross=1.25)  # > 1.0x
    with pytest.raises(ValueError):
        BuilderMarketsConfig(max_rth_gross=3.0)  # > 2.5x
    with pytest.raises(ValueError):
        BuilderMarketsConfig(twin_cost_hurdle_mult=2.5)  # < 3.0x mandate
    with pytest.raises(ValueError):
        BuilderMarketsConfig(off_hours_slip_mult=0.8)
    with pytest.raises(ValueError):
        BuilderMarketsConfig(fee_mode="unverified_magic")
    with pytest.raises(ValueError):
        BuilderMarketsConfig(cost_mult=float("nan"))
    with pytest.raises(ValueError):
        BuilderMarketsConfig(initial_capital_usd=True)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. Dual HIP-3 Fee Schedules, 3.0x Off-Hours Widening & Tick Rounding
# ---------------------------------------------------------------------------
def test_dual_hip3_fee_schedules_and_growth_vs_standard_comparison(
    fixture_panel: BuilderMarketPanel,
) -> None:
    cfg_g = BuilderMarketsConfig(fee_mode="growth", maker_fill_frac=0.0)
    cfg_s = BuilderMarketsConfig(fee_mode="standard", maker_fill_frac=0.0)
    cfg_gm = BuilderMarketsConfig(fee_mode="growth", maker_fill_frac=1.0)
    cfg_sm = BuilderMarketsConfig(fee_mode="standard", maker_fill_frac=1.0)

    # xyz: & io: growth enabled -> 0.9 / 0.3 bp in growth mode, 9.0 / 3.0 bp in standard mode
    assert effective_fee_bp(fixture_panel.meta["xyz:NVDA"], cfg_g) == pytest.approx(GROWTH_TAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["xyz:NVDA"], cfg_gm) == pytest.approx(GROWTH_MAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["io:AAPL"], cfg_g) == pytest.approx(GROWTH_TAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["xyz:NVDA"], cfg_s) == pytest.approx(STANDARD_TAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["xyz:NVDA"], cfg_sm) == pytest.approx(STANDARD_MAKER_BP)

    # para: is standard even under growth mode; tradfi is 5.0 bp Binance USD-M unverified
    assert effective_fee_bp(fixture_panel.meta["para:NVDA"], cfg_g) == pytest.approx(STANDARD_TAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["tradfi_GOLD"], cfg_g) == pytest.approx(TRADFI_TAKER_BP)
    assert effective_fee_bp(fixture_panel.meta["tradfi_GOLD"], cfg_s) == pytest.approx(TRADFI_TAKER_BP)

    cmp = compare_growth_vs_standard_fees(fixture_panel)
    assert cmp["fee_schedule_verified"] is False
    assert cmp["standard_mode"]["total_fee_cost_usd"] > cmp["growth_mode"]["total_fee_cost_usd"] * 4.0
    assert cmp["growth_mode"]["net_sharpe"] > cmp["standard_mode"]["net_sharpe"]
    assert cmp["survives_standard_mode"] is True


def test_hl_five_sig_fig_tick_rounding_no_mid_fills() -> None:
    assert hl_tick_size(140.0) == pytest.approx(0.01)
    assert hl_tick_size(5920.0) == pytest.approx(0.1)
    assert hl_tick_size(31.5) == pytest.approx(0.001)

    mid = 140.123
    ask_raw = mid * (1.0 + 0.00015)
    bid_raw = mid * (1.0 - 0.00015)
    buy_px = round_to_hl_tick(ask_raw, "buy")
    sell_px = round_to_hl_tick(bid_raw, "sell")
    assert buy_px >= ask_raw - 1e-12
    assert sell_px <= bid_raw + 1e-12
    assert buy_px > mid > sell_px
    assert OFF_HOURS_SLIP_MULT == pytest.approx(3.0)
    assert (SLIP_TIER1_BP, SLIP_TIER2_BP, SLIP_TIER3_BP) == (1.0, 3.0, 8.0)


# ---------------------------------------------------------------------------
# 5. Wave 16A Corporate-Action Split Guard (Forward, Reverse, >35% & Invalid)
# ---------------------------------------------------------------------------
def test_corporate_action_split_guard_forward_reverse_and_phantom_pnl_prevention(
    fixture_panel: BuilderMarketPanel,
    base_sim: Dict,
) -> None:
    guard = run_corporate_action_split_guard(fixture_panel)
    assert len(guard.quarantined_records) == 2

    by_asset = {r.asset: r for r in guard.quarantined_records}
    assert "xyz:NVDA" in by_asset
    assert "xyz:COIN" in by_asset
    assert by_asset["xyz:NVDA"].reason_code == "CORPORATE_ACTION_FORWARD_SPLIT"
    assert by_asset["xyz:NVDA"].matched_split_ratio == "4:1"
    assert by_asset["xyz:COIN"].reason_code == "CORPORATE_ACTION_REVERSE_SPLIT"
    assert by_asset["xyz:COIN"].matched_split_ratio == "1:4"

    # Quarantined bars MUST receive 0.0 clean return AND block openings on split day
    for rec in guard.quarantined_records:
        assert guard.clean_returns[rec.asset][rec.bar_idx] == 0.0
        assert guard.quarantined_mask[rec.asset][rec.bar_idx] is True
        assert guard.opening_blocked_mask[rec.asset][rec.bar_idx] is True
        # Simulator flattens quarantined asset on split bar
        assert base_sim["executed_weights_history"][rec.bar_idx][rec.asset] == 0.0

    # Summary audit exposes exact quarantine count & log
    ca_audit = base_sim["corporate_action_split_guard"]
    assert ca_audit["enabled"] is True
    assert ca_audit["quarantined_bar_count"] == 2
    assert len(ca_audit["quarantined_bars"]) == 2


def test_split_guard_handles_unannounced_jump_systemic_crash_and_nan_bars() -> None:
    clean = build_builder_fixture_panel(n_days=60, seed=42, inject_corporate_action_splits=False)
    # 1. Inject unannounced +55% non-ratio jump on xyz:AAPL day 30, and NaN close on xyz:GOLD day 35
    bars_mut = {a: list(clean.bars[a]) for a in clean.assets}
    b30 = bars_mut["xyz:AAPL"][30]
    bars_mut["xyz:AAPL"][30] = BuilderBar(
        **{**b30.__dict__, "close": round(bars_mut["xyz:AAPL"][29].close * 1.55, 6)}
    )
    b35 = bars_mut["xyz:GOLD"][35]
    bars_mut["xyz:GOLD"][35] = BuilderBar(**{**b35.__dict__, "close": float("nan")})

    dirty_panel = BuilderMarketPanel(
        dates=clean.dates,
        assets=clean.assets,
        meta=clean.meta,
        bars={a: tuple(bars_mut[a]) for a in clean.assets},
        twin_pairs=clean.twin_pairs,
        clock_skew_s=clean.clock_skew_s,
        data_age_hours=clean.data_age_hours,
        data_age_ms=clean.data_age_ms,
    )
    g = run_corporate_action_split_guard(dirty_panel)
    reasons = {(r.asset, r.bar_idx): r.reason_code for r in g.quarantined_records}
    assert ("xyz:AAPL", 30) in reasons
    assert ("xyz:GOLD", 35) in reasons
    assert g.clean_returns["xyz:AAPL"][30] == 0.0
    assert g.clean_returns["xyz:GOLD"][35] == 0.0

    # Simulator completes cleanly with finite strict JSON despite NaN injection!
    sim = simulate_builder_markets_engine(dirty_panel)
    assert sim["nav_accounting"]["nav_conservation_residual_usd"] == 0.0
    assert json.loads(dumps_strict_json(sim))["execution_mode"] == "PAPER_SHADOW_ONLY"

    # 2. Systemic crash across ALL assets (-40% together) should NOT be mislabelled as stock split
    sys_bars = {a: list(clean.bars[a]) for a in clean.assets}
    for a in clean.assets:
        b = sys_bars[a][30]
        c_new = round(sys_bars[a][29].close * 0.60, 6)
        sys_bars[a][30] = BuilderBar(
            **{**b.__dict__, "open": c_new, "high": c_new * 1.01, "low": c_new * 0.99, "close": c_new}
        )
    sys_panel = BuilderMarketPanel(
        dates=clean.dates,
        assets=clean.assets,
        meta=clean.meta,
        bars={a: tuple(sys_bars[a]) for a in clean.assets},
        twin_pairs=clean.twin_pairs,
        clock_skew_s=clean.clock_skew_s,
        data_age_hours=clean.data_age_hours,
        data_age_ms=clean.data_age_ms,
    )
    g_sys = run_corporate_action_split_guard(sys_panel)
    assert not any(r.bar_idx == 30 for r in g_sys.quarantined_records)


# ---------------------------------------------------------------------------
# 6. Builder-Specific Position, Twin, Weekend/RTH, Isolated & Venue Caps
# ---------------------------------------------------------------------------
def test_builder_position_twin_weekend_rth_isolated_and_venue_caps_enforced(
    fixture_panel: BuilderMarketPanel,
    base_sim: Dict,
) -> None:
    caps = base_sim["builder_risk_caps"]
    assert caps["max_asset_weight_observed"] <= MAX_BUILDER_ASSET_WEIGHT + 1e-6
    assert caps["max_twin_pair_gross_observed"] <= MAX_TWIN_PAIR_GROSS + 1e-6
    assert caps["max_weekend_gross_observed"] <= MAX_WEEKEND_GROSS + 1e-6
    assert caps["max_rth_gross_observed"] <= MAX_RTH_GROSS + 1e-6
    assert caps["cross_margin_netting_isolated"] is False
    assert caps["venue_margin_separation"]["cross_venue_margin_netting"] is False
    assert "xyz:EWJ" in caps["isolated_only_assets"]
    assert "xyz:EWY" in caps["isolated_only_assets"]
    assert caps["max_isolated_margin_observed"] <= caps["max_isolated_margin_cap"] + 1e-6

    # Exhaustively check EVERY SINGLE BAR of executed weight history
    for t, w_day in enumerate(base_sim["executed_weights_history"]):
        wd = date.fromisoformat(fixture_panel.dates[t]).weekday()
        is_wknd = wd in (5, 6)
        gross = sum(abs(v) for v in w_day.values())
        assert gross <= (MAX_WEEKEND_GROSS if is_wknd else MAX_RTH_GROSS) + 1e-5
        for a, val in w_day.items():
            assert abs(val) <= MAX_BUILDER_ASSET_WEIGHT + 1e-6
        for leg_a, leg_b in fixture_panel.twin_pairs:
            assert abs(w_day[leg_a]) + abs(w_day[leg_b]) <= MAX_TWIN_PAIR_GROSS + 1e-5


def test_reductions_never_blocked_by_emergency_funding_or_cooldown() -> None:
    panel = build_builder_fixture_panel(n_days=70, seed=19, inject_corporate_action_splits=False)
    # Force extreme adverse daily funding (+5%/day) on day 45 across all assets
    bars_mut = {a: list(panel.bars[a]) for a in panel.assets}
    for a in panel.assets:
        b = bars_mut[a][45]
        bars_mut[a][45] = BuilderBar(**{**b.__dict__, "funding_rate_daily": 0.05})
    stressed = BuilderMarketPanel(
        dates=panel.dates,
        assets=panel.assets,
        meta=panel.meta,
        bars={a: tuple(bars_mut[a]) for a in panel.assets},
        twin_pairs=panel.twin_pairs,
        clock_skew_s=panel.clock_skew_s,
        data_age_hours=panel.data_age_hours,
        data_age_ms=panel.data_age_ms,
    )
    sim = simulate_builder_markets_engine(stressed)
    # On bar 45, no asset paying +5% funding may INCREASE its long weight
    w44 = sim["executed_weights_history"][44]
    w45 = sim["executed_weights_history"][45]
    for a in stressed.assets:
        if w45[a] > 0.0:
            assert w45[a] <= max(0.0, w44[a]) + 1e-6


# ---------------------------------------------------------------------------
# 7. Four Strictly Causal Orthogonal Sleeves & Central-Book Netting
# ---------------------------------------------------------------------------
def test_sleeve1_weekend_gap_timing_and_sleeve2_twin_parity_3x_hurdle(
    fixture_panel: BuilderMarketPanel,
) -> None:
    cfg = BuilderMarketsConfig()
    targets = compute_sleeve_targets_causal(fixture_panel, cfg)

    # Sleeve 1 (`hip3_weekend_gap_convergence`): active ONLY on Sunday close (wd==6), 0.0 Mon-Sat
    sunday_active_days = 0
    for t, d_str in enumerate(fixture_panel.dates):
        wd = date.fromisoformat(d_str).weekday()
        gross_s1 = sum(abs(v) for v in targets[SLEEVE_WEEKEND_GAP][t].values())
        if wd != 6:
            assert gross_s1 == 0.0
        elif gross_s1 > 0.0:
            sunday_active_days += 1
    assert sunday_active_days >= 10

    # Sleeve 2 (`builder_twin_parity_arb`): strictly respects >= 3x RT cost hurdle & dollar neutrality
    twin_active_days = 0
    for t in range(len(fixture_panel.dates)):
        w_s2 = targets[SLEEVE_TWIN_PARITY][t]
        net_s2 = sum(w_s2.values())
        gross_s2 = sum(abs(v) for v in w_s2.values())
        assert abs(net_s2) <= 1e-9  # Exact dollar neutrality across all twin pairs!
        if gross_s2 > 0.0:
            twin_active_days += 1
    assert twin_active_days >= 20

    # Raising twin hurdle to impossible 25x RT cost must silence Sleeve 2 entries completely
    strict_targets = compute_sleeve_targets_causal(
        fixture_panel, cfg.replace(twin_cost_hurdle_mult=25.0)
    )
    strict_gross = sum(
        sum(abs(v) for v in row.values()) for row in strict_targets[SLEEVE_TWIN_PARITY]
    )
    assert strict_gross == 0.0


def test_sleeve3_and_sleeve4_weekend_freeze_and_non_crypto_clientele_filter(
    fixture_panel: BuilderMarketPanel,
) -> None:
    targets = compute_sleeve_targets_causal(fixture_panel, BuilderMarketsConfig())
    guard = run_corporate_action_split_guard(fixture_panel)

    # Sleeve 4 (`builder_clientele_tug_fade`) MUST NEVER hold crypto proxies (`xyz:COIN`, `xyz:MSTR`)
    for row in targets[SLEEVE_CLIENTELE_TUG]:
        assert row["xyz:COIN"] == 0.0
        assert row["xyz:MSTR"] == 0.0

    # On non-quarantined Saturday/Sunday bars, Sleeve 3 & Sleeve 4 hold weights frozen from Friday
    for t in range(1, len(fixture_panel.dates)):
        wd = date.fromisoformat(fixture_panel.dates[t]).weekday()
        if wd in (5, 6):
            for s in (SLEEVE_RTH_MOM_ORB, SLEEVE_CLIENTELE_TUG):
                for a in fixture_panel.assets:
                    if not guard.opening_blocked_mask[a][t] and not guard.quarantined_mask[a][t]:
                        assert targets[s][t][a] == pytest.approx(targets[s][t - 1][a], abs=1e-12)


def test_central_book_netting_reduces_turnover_and_saves_fees(base_sim: Dict) -> None:
    netting = base_sim["central_book_netting"]
    assert netting["unnetted_turnover"] > 0.0
    assert netting["netted_turnover"] > 0.0
    assert netting["netted_turnover"] < netting["unnetted_turnover"]
    assert netting["netting_turnover_reduction_pct"] >= 10.0
    assert netting["netting_fee_savings_usd"] > 0.0
    assert netting["netted_cost_usd"] < netting["unnetted_cost_usd"]


# ---------------------------------------------------------------------------
# 8. Exact Decimal NAV Accounting, Funding Sign & Stale-Data Fail-Closed
# ---------------------------------------------------------------------------
def test_exact_decimal_nav_conservation_zero_residual(base_sim: Dict) -> None:
    acct = base_sim["nav_accounting"]
    assert acct["rounding_mode"] == "ROUND_HALF_UP"
    assert acct["nav_conservation_residual_usd"] == 0.0

    init_d = Decimal(f"{acct['initial_capital_usd']:.2f}")
    final_d = Decimal(f"{acct['final_nav_usd']:.2f}")
    price_d = Decimal(f"{acct['total_price_pnl_usd']:.2f}")
    fund_d = Decimal(f"{acct['total_funding_pnl_usd']:.2f}")
    fee_d = Decimal(f"{acct['total_fee_cost_usd']:.2f}")
    slip_d = Decimal(f"{acct['total_slippage_spread_cost_usd']:.2f}")
    imp_d = Decimal(f"{acct['total_impact_cost_usd']:.2f}")
    tot_cost_d = Decimal(f"{acct['total_cost_usd']:.2f}")
    net_d = Decimal(f"{acct['total_net_pnl_usd']:.2f}")

    assert fee_d + slip_d + imp_d == tot_cost_d
    assert price_d + fund_d - tot_cost_d == net_d
    assert init_d + net_d == final_d


def test_positive_funding_sign_convention_long_pays_short_receives() -> None:
    # Construct controlled panel where only weekend-gap triggers a LONG on one asset with +1%/day funding
    d0 = date(2026, 1, 1)
    n_days = 30
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    meta = {
        "xyz:GOLD": BuilderAssetMeta("xyz:GOLD", "xyz", "GOLD", "commodity", True, False, 10.0, 20_000_000.0),
        "xyz:SILVER": BuilderAssetMeta("xyz:SILVER", "xyz", "SILVER", "commodity", True, False, 10.0, 20_000_000.0),
    }
    bars_g: List[BuilderBar] = []
    bars_s: List[BuilderBar] = []
    for i, ds in enumerate(dates):
        d_cur = date.fromisoformat(ds)
        wd = d_cur.weekday()
        om = _utc_ms(d_cur)
        # Drop GOLD -4% on Sunday i=17 so Sleeve 1 goes LONG GOLD at Sunday close; keep flat Monday
        # Pump SILVER +4% on Sunday i=17 so Sleeve 1 goes SHORT SILVER at Sunday close; keep flat Monday
        px_g = 2600.0 if i < 17 else 2496.0
        px_s = 30.0 if i < 17 else 31.2
        bars_g.append(BuilderBar(ds, om, om + DAY_MS, om + DAY_MS, px_g, px_g, px_g, px_g, 20_000_000.0, 0.010, is_weekend=(wd in (5, 6)), is_rth_session=(wd < 5), available_depth_usd=250_000.0))
        bars_s.append(BuilderBar(ds, om, om + DAY_MS, om + DAY_MS, px_s, px_s, px_s, px_s, 20_000_000.0, 0.010, is_weekend=(wd in (5, 6)), is_rth_session=(wd < 5), available_depth_usd=250_000.0))

    panel_long = BuilderMarketPanel(dates, ("xyz:GOLD",), {"xyz:GOLD": meta["xyz:GOLD"]}, {"xyz:GOLD": tuple(bars_g)}, (), clock_skew_s=0.0, data_age_hours=0.0, data_age_ms=0)
    panel_short = BuilderMarketPanel(dates, ("xyz:SILVER",), {"xyz:SILVER": meta["xyz:SILVER"]}, {"xyz:SILVER": tuple(bars_s)}, (), clock_skew_s=0.0, data_age_hours=0.0, data_age_ms=0)
    cfg = BuilderMarketsConfig(
        enable_weekend_gap=True,
        enable_twin_parity=False,
        enable_rth_momentum=False,
        enable_clientele_tug=False,
    )
    sim_long = simulate_builder_markets_engine(panel_long, cfg)
    sim_short = simulate_builder_markets_engine(panel_short, cfg)

    assert sim_long["nav_accounting"]["total_funding_pnl_usd"] < 0.0   # Long pays positive funding
    assert sim_short["nav_accounting"]["total_funding_pnl_usd"] > 0.0  # Short receives positive funding


def test_fail_closed_stale_data_and_clock_skew(fixture_panel: BuilderMarketPanel) -> None:
    stale_panel = BuilderMarketPanel(
        dates=fixture_panel.dates,
        assets=fixture_panel.assets,
        meta=fixture_panel.meta,
        bars=fixture_panel.bars,
        twin_pairs=fixture_panel.twin_pairs,
        clock_skew_s=0.0,
        data_age_hours=72.0,  # > 48h GROUND_TRUTH.md §2 limit
    )
    sim_stale = simulate_builder_markets_engine(stale_panel)
    assert sim_stale["data_freshness_ok"] is False
    assert sim_stale["central_book_netting"]["total_trades"] == 0
    assert sim_stale["nav_accounting"]["final_nav_usd"] == sim_stale["nav_accounting"]["initial_capital_usd"]

    skew_panel = BuilderMarketPanel(
        dates=fixture_panel.dates,
        assets=fixture_panel.assets,
        meta=fixture_panel.meta,
        bars=fixture_panel.bars,
        twin_pairs=fixture_panel.twin_pairs,
        clock_skew_s=12.5,  # > 5.0s clock skew limit
        data_age_hours=1.0,
    )
    sim_skew = simulate_builder_markets_engine(skew_panel)
    assert sim_skew["data_freshness_ok"] is False
    assert sim_skew["central_book_netting"]["total_trades"] == 0


# ---------------------------------------------------------------------------
# 9. Factor Orthogonality (Meucci ENB) & Mandatory Lookahead Shuffling Proof
# ---------------------------------------------------------------------------
def test_meucci_enb_and_factor_orthogonality_across_4_sleeves(base_sim: Dict) -> None:
    orth = base_sim["factor_orthogonality"]
    assert set(orth["active_sleeves"]) == set(SLEEVE_NAMES)
    assert 2.5 <= orth["meucci_enb"] <= 4.0
    assert 2.5 <= orth["meucci_enb_vol_normalized"] <= 4.0
    assert 0.0 <= orth["max_offdiag_corr"] < 0.50

    # Verify pure-stdlib Meucci ENB exact edge case: 4 orthogonal identical-vol series -> ENB == 4.0
    ortho_4 = compute_meucci_enb({
        "a": [1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0],
        "b": [1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0, -1.0],
        "c": [1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0],
        "d": [1.0, -1.0, -1.0, 1.0, -1.0, 1.0, 1.0, -1.0],
    })
    assert ortho_4["meucci_enb"] == pytest.approx(4.0, abs=1e-4)
    assert ortho_4["max_offdiag_corr"] == pytest.approx(0.0, abs=1e-4)


def test_mandatory_lookahead_shuffling_proof_bit_for_bit_prefix_invariance(
    fixture_panel: BuilderMarketPanel,
) -> None:
    proof = verify_builder_lookahead_invariance(
        fixture_panel, cutoff_idx=160, seed=20261123, n_shuffle_controls=8
    )
    assert proof["passed"] is True
    assert proof["prefix_invariance_passed"] is True
    assert proof["shuffled_null_control_passed"] is True
    assert proof["guard_mismatches"] == 0
    assert proof["simulator_mismatches"] == 0
    assert len(proof["prefix_sha256_16_base"]) == 16
    assert proof["prefix_sha256_16_base"] == proof["prefix_sha256_16_mutated"]
    assert proof["causal_net_sharpe"] > proof["shuffled_null_mean_sharpe"] + 2.0 * proof["shuffled_null_sd_sharpe"]


# ---------------------------------------------------------------------------
# 10. Cost Stress, Capacity Scaling, 7-Crisis Replay, Purged WF OOS & CSCV PBO
# ---------------------------------------------------------------------------
def test_cost_stress_ladder_monotonicity_and_breakeven_mult(
    fixture_panel: BuilderMarketPanel,
) -> None:
    stress = run_builder_cost_stress(fixture_panel, multipliers=DEFAULT_COST_MULTIPLIERS)
    assert stress["no_mid_fills_verified"] is True
    assert stress["monotonic_return_decay"] is True
    assert stress["passes_2x_cost_gate"] is True
    assert stress["cost_breakeven_mult"] > 2.0
    assert [t["cost_mult"] for t in stress["tiers"]] == list(DEFAULT_COST_MULTIPLIERS)


def test_almgren_chriss_capacity_scaling_and_seven_crisis_stress(
    fixture_panel: BuilderMarketPanel,
) -> None:
    cap = run_builder_capacity_scaling(fixture_panel, aum_tiers=DEFAULT_AUM_TIERS_USD)
    assert cap["monotonic_sharpe_decay"] is True
    assert cap["breakeven_aum_usd"] >= 100_000.0
    assert cap["zero_alpha_aum_usd"] >= cap["breakeven_aum_usd"]
    assert cap["pov_at_10m_aum"] > 0.0
    assert [t["aum_usd"] for t in cap["tiers"]] == list(DEFAULT_AUM_TIERS_USD)

    crises = run_builder_seven_crisis_stress()
    assert crises["total_scenarios"] == 7
    assert crises["survived_count"] == 7
    assert crises["insolvency_count"] == 0
    expected_ids = {
        "black_thursday_2020",
        "may_2021_liquidation_crash",
        "luna_ust_contagion_2022",
        "ftx_venue_insolvency_2022",
        "usdc_depeg_2023",
        "yen_carry_shock_2024",
        "hl_adl_cascade_2025",
    }
    assert {s["scenario_id"] for s in crises["scenarios"]} == expected_ids
    for sc in crises["scenarios"]:
        assert sc["guarded_drawdown"] < sc["unguarded_drawdown"]
        assert sc["survived"] is True


def test_purged_walk_forward_oos_and_cscv_pbo_and_dsr(
    fixture_panel: BuilderMarketPanel,
    base_sim: Dict,
) -> None:
    wf = run_builder_purged_walk_forward(
        fixture_panel, n_splits=4, purge_bars=5, embargo_bars=5, min_train_bars=80
    )
    assert wf["purge_bars"] == 5
    assert wf["embargo_bars"] == 5
    assert wf["n_splits"] == 4
    assert wf["total_oos_days"] > 100
    assert wf["oos_net_metrics"]["sharpe"] > 0.50
    for f in wf["folds"]:
        assert f["test_range"][0] - f["train_range"][1] == 6  # purge_bars=5 gap

    pbo = compute_builder_cscv_pbo(fixture_panel, n_blocks=8)
    assert pbo["n_blocks"] == 8
    assert pbo["n_cscv_splits"] == 70  # C(8, 4)
    assert pbo["candidate_count"] == 8
    assert 0.0 <= pbo["pbo"] < 0.50

    nm = base_sim["net_metrics"]
    assert nm["var_95"] <= nm["cvar_95"] + 1e-12
    assert nm["var_99"] <= nm["cvar_99"] + 1e-12
    assert 0.0 <= nm["dsr"] <= 1.0
    assert nm["expected_max_sharpe_ann"] > 2.0
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == pytest.approx(0.91)


# ---------------------------------------------------------------------------
# 11. Isolated Disk Parquet Loader (`data/hl/xyz/d1` + `data/binance_tradfi`)
# ---------------------------------------------------------------------------
def test_isolated_disk_loader_temp_parquet_and_missing_dir_fail_closed(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    with pytest.raises(FileNotFoundError):
        load_builder_panel_from_disk(tmp_path / "nonexistent")

    d1_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    fund_dir = tmp_path / "data" / "hl" / "xyz" / "funding"
    tf_dir = tmp_path / "data" / "binance_tradfi"
    d1_dir.mkdir(parents=True)
    fund_dir.mkdir(parents=True)
    tf_dir.mkdir(parents=True)

    # Universe metadata with growthMode & isolated-only markers
    uni = {
        "xyz": [
            {"name": "xyz:NVDA", "growthMode": "enabled", "maxLeverage": 5},
            {"name": "xyz:GOLD", "growthMode": "enabled", "maxLeverage": 10},
            {"name": "xyz:EWY", "growthMode": "enabled", "onlyIsolated": True, "maxLeverage": 3},
        ],
        "io": [{"name": "io:NVDA", "growthMode": "enabled", "maxLeverage": 5}],
        "para": [{"name": "para:NVDA", "growthMode": "disabled", "maxLeverage": 5}],
    }
    (tmp_path / "data" / "hl" / "xyz" / "universe.json").write_text(json.dumps(uni), encoding="utf-8")

    idx_d = pd.date_range("2026-08-01", periods=45, freq="D")
    for fname, base_px in (
        ("xyz_NVDA.parquet", 140.0),
        ("io_NVDA.parquet", 140.4),
        ("para_NVDA.parquet", 139.8),
        ("xyz_GOLD.parquet", 2680.0),
        ("xyz_EWY.parquet", 62.0),
    ):
        px = [base_px * (1.0 + 0.002 * math.sin(i * 0.4)) for i in range(len(idx_d))]
        df = pd.DataFrame(
            {"o": px, "h": [p * 1.01 for p in px], "l": [p * 0.99 for p in px], "c": px, "v": [15000.0] * len(idx_d)},
            index=idx_d,
        )
        df.to_parquet(d1_dir / fname)

    # Funding parquet for xyz:NVDA
    idx_h = pd.date_range("2026-08-01", periods=45 * 24, freq="h")
    pd.DataFrame({"rate": [0.00000625] * len(idx_h)}, index=idx_h).to_parquet(fund_dir / "xyz_NVDA.parquet")

    # Hourly Binance TradFi XAUUSDT -> tradfi_GOLD
    pd.DataFrame(
        {"close": [2681.0 + 3.0 * math.cos(i * 0.1) for i in range(len(idx_h))], "qvol": [400_000.0] * len(idx_h)},
        index=idx_h,
    ).to_parquet(tf_dir / "XAUUSDT.parquet")

    # Enforce closed-bar-only cutoff (`as_of_utc="2026-09-10T00:00:00Z"` drops 2026-09-10+!)
    disk_panel = load_builder_panel_from_disk(tmp_path, as_of_utc="2026-09-10T00:00:00Z", min_bars=20)
    assert disk_panel.dates[-1] == "2026-09-09"
    assert "xyz:NVDA" in disk_panel.assets
    assert "io:NVDA" in disk_panel.assets
    assert "para:NVDA" in disk_panel.assets
    assert "tradfi_GOLD" in disk_panel.assets
    assert disk_panel.meta["xyz:EWY"].isolated_only is True
    assert disk_panel.meta["para:NVDA"].growth_mode is False
    assert ("io:NVDA", "xyz:NVDA") in disk_panel.twin_pairs
    assert ("tradfi_GOLD", "xyz:GOLD") in disk_panel.twin_pairs

    sim_disk = simulate_builder_markets_engine(disk_panel)
    assert sim_disk["nav_accounting"]["nav_conservation_residual_usd"] == 0.0
    assert sim_disk["execution_mode"] == "PAPER_SHADOW_ONLY"


# ---------------------------------------------------------------------------
# 12. Master Institutional Benchmark Summary & Strict RFC-8259 Determinism
# ---------------------------------------------------------------------------
def test_master_summary_strict_rfc8259_json_and_deterministic_sha256(
    fixture_panel: BuilderMarketPanel,
) -> None:
    s1 = build_builder_markets_summary(fixture_panel)
    s2 = build_builder_markets_summary(fixture_panel)

    assert len(s1["report_sha256"]) == 64
    assert s1["report_sha256"] == s2["report_sha256"]
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["is_live_data"] is False
    assert s1["live_claims"] is False
    assert s1["provenance_tier"] == "OFFLINE_CERTIFICATION_PREVIEW"

    raw_json = dumps_strict_json(s1)
    parsed = json.loads(raw_json)
    assert parsed["report_sha256"] == s1["report_sha256"]
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json
    assert re.search(r"-0\.0(?:[,}\]\s]|$)", raw_json) is None


# ---------------------------------------------------------------------------
# 13. Codex Adversarial Audit W17-A Regression Tests
# ---------------------------------------------------------------------------
def test_regression_no_future_volume_market_selection_or_adv_fallback(tmp_path: Path) -> None:
    from apex.strategies.builder_markets_super_engine import _compute_causal_liquidity_state

    pd = pytest.importorskip("pandas")
    d1_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    d1_dir.mkdir(parents=True)

    idx_d = pd.date_range("2026-08-01", periods=45, freq="D")
    # xyz_DDD and xyz_EEE have huge future volume ONLY on days 35..44;
    # loader max_assets=3 MUST sort deterministically by canonical symbol (never future ADV!).
    for fname, spike_late in (
        ("xyz_AAA.parquet", False),
        ("xyz_BBB.parquet", False),
        ("xyz_CCC.parquet", False),
        ("xyz_DDD.parquet", True),
        ("xyz_EEE.parquet", True),
    ):
        vols = [100.0 if (not spike_late or i < 35) else 50_000_000.0 for i in range(len(idx_d))]
        df = pd.DataFrame(
            {"o": [100.0] * len(idx_d), "h": [101.0] * len(idx_d), "l": [99.0] * len(idx_d), "c": [100.0] * len(idx_d), "v": vols},
            index=idx_d,
        )
        df.to_parquet(d1_dir / fname)

    p_early = load_builder_panel_from_disk(tmp_path, as_of_utc="2026-09-01T00:00:00Z", min_bars=20, max_assets=3)
    p_full = load_builder_panel_from_disk(tmp_path, as_of_utc="2026-09-16T00:00:00Z", min_bars=20, max_assets=3)
    assert p_early.assets == ("xyz:AAA", "xyz:BBB", "xyz:CCC")
    assert p_full.assets == ("xyz:AAA", "xyz:BBB", "xyz:CCC")
    for a in p_full.assets:
        assert p_full.meta[a].base_adv_usd == 0.0

    # Rolling liquidity helper MUST NOT fall back to meta.base_adv_usd when trailing history is empty,
    # and MUST assign conservative non-top10 Tier 3 friction even when total assets <= 10!
    d0 = date(2026, 1, 1)
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(10))
    meta_4 = {
        "xyz:AAA": BuilderAssetMeta("xyz:AAA", "xyz", "AAA", "equity", True, False, 5.0, 500_000_000.0),
        "xyz:BBB": BuilderAssetMeta("xyz:BBB", "xyz", "BBB", "equity", True, False, 5.0, 10_000_000.0),
        "xyz:CCC": BuilderAssetMeta("xyz:CCC", "xyz", "CCC", "equity", True, False, 5.0, 8_000_000.0),
        "xyz:DDD": BuilderAssetMeta("xyz:DDD", "xyz", "DDD", "equity", True, False, 5.0, 6_000_000.0),
    }
    bars_4: Dict[str, List[BuilderBar]] = {a: [] for a in meta_4}
    for i, ds in enumerate(dates):
        d_cur = date.fromisoformat(ds)
        om = _utc_ms(d_cur)
        wd = d_cur.weekday()
        for a in meta_4:
            # xyz:AAA has 0 volume for i <= 5, and huge $900M volume ONLY in future i >= 6
            vol = 900_000_000.0 if (a == "xyz:AAA" and i >= 6) else (0.0 if a == "xyz:AAA" else 10_000_000.0)
            bars_4[a].append(
                BuilderBar(
                    ds, om, om + DAY_MS, om + DAY_MS, 100.0, 101.0, 99.0, 100.0, vol,
                    funding_rate_daily=0.0, is_weekend=(wd in (5, 6)), is_rth_session=(wd < 5),
                    available_depth_usd=100_000.0,
                )
            )
    p4 = BuilderMarketPanel(
        dates=dates,
        assets=tuple(sorted(meta_4.keys())),
        meta=meta_4,
        bars={a: tuple(bars_4[a]) for a in meta_4},
        twin_pairs=(),
        clock_skew_s=0.0,
        data_age_hours=0.0,
        data_age_ms=0,
    )
    liq_t5 = _compute_causal_liquidity_state(p4, BuilderMarketsConfig(), t=5)
    assert liq_t5["xyz:AAA"]["med_usd_vol"] == 0.0
    assert liq_t5["xyz:AAA"]["has_trailing_vol"] == 0.0
    assert liq_t5["xyz:AAA"]["liquidity_tier"] == 3.0
    assert liq_t5["xyz:AAA"]["rank"] > 30.0
    assert liq_t5["xyz:AAA"]["base_slip_bp"] == pytest.approx(SLIP_TIER3_BP)
    assert liq_t5["xyz:AAA"]["base_hs_bp"] == pytest.approx(6.0)


def test_regression_unarrived_bar_rejected_and_rejected_close_preserves_holding() -> None:
    d0 = date(2026, 1, 1)
    n_days = 30
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    meta = {
        "xyz:GOLD": BuilderAssetMeta("xyz:GOLD", "xyz", "GOLD", "commodity", True, False, 10.0, 20_000_000.0),
    }

    def _build_gold_panel(
        *,
        mon_close: float = 2496.0,
        mon_depth: float | None = 250_000.0,
        mon_arrival_offset_ms: int = 0,
        tue_close: float = 2620.8,  # +5% rally on Tuesday to verify real MTM exposure when stuck!
    ) -> BuilderMarketPanel:
        bars_g: List[BuilderBar] = []
        for i, ds in enumerate(dates):
            d_cur = date.fromisoformat(ds)
            wd = d_cur.weekday()
            om = _utc_ms(d_cur)
            # Sunday i=17 drops -4% -> Sleeve 1 enters LONG GOLD at bar 17 close;
            # Monday i=18 wants FULL CLOSE -> target_w == 0.0
            if i < 17:
                px = 2600.0
                depth = 250_000.0
                arr_off = 0
            elif i == 17:
                px = 2496.0
                depth = 250_000.0
                arr_off = 0
            elif i == 18:
                px = mon_close
                depth = mon_depth
                arr_off = mon_arrival_offset_ms
            else:
                px = tue_close
                depth = 250_000.0
                arr_off = 0
            bars_g.append(
                BuilderBar(
                    ds, om, om + DAY_MS, om + DAY_MS + arr_off,
                    px, px, px, px, 20_000_000.0, 0.0,
                    is_weekend=(wd in (5, 6)), is_rth_session=(wd < 5),
                    available_depth_usd=depth,
                )
            )
        return BuilderMarketPanel(
            dates=dates,
            assets=("xyz:GOLD",),
            meta=meta,
            bars={"xyz:GOLD": tuple(bars_g)},
            twin_pairs=(),
            clock_skew_s=0.0,
            data_age_hours=0.0,
            data_age_ms=0,
        )

    cfg = BuilderMarketsConfig(
        enable_weekend_gap=True,
        enable_twin_parity=False,
        enable_rth_momentum=False,
        enable_clientele_tug=False,
    )

    # 1. Unarrived bar (arrival_ts_ms = close_ts_ms + 1 > decision_ts_ms) MUST fail closed!
    p_unarr = _build_gold_panel(mon_arrival_offset_ms=1)
    g_unarr = run_corporate_action_split_guard(p_unarr, cfg)
    assert g_unarr.bar_valid_mask["xyz:GOLD"][18] is False
    assert g_unarr.quarantined_mask["xyz:GOLD"][18] is True
    assert g_unarr.clean_returns["xyz:GOLD"][18] == 0.0
    assert any(r.bar_idx == 18 and r.reason_code == "UNARRIVED_DATA" for r in g_unarr.quarantined_records)
    sim_unarr = simulate_builder_markets_engine(p_unarr, cfg)
    w17_u = sim_unarr["executed_weights_history"][17]["xyz:GOLD"]
    w18_u = sim_unarr["executed_weights_history"][18]["xyz:GOLD"]
    w19_u = sim_unarr["executed_weights_history"][19]["xyz:GOLD"]
    assert w17_u > 0.0
    assert w18_u == pytest.approx(w17_u), "Close on unarrived bar MUST NOT execute or erase holding"
    assert w19_u == 0.0, "Pending close MUST execute once valid arrived quote returns on bar 19"
    assert sim_unarr["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 2. Rejected close on NaN price MUST NOT erase holding & MUST preserve $0.00 NAV residual
    p_nan = _build_gold_panel(mon_close=float("nan"))
    sim_nan = simulate_builder_markets_engine(p_nan, cfg)
    w17_n = sim_nan["executed_weights_history"][17]["xyz:GOLD"]
    w18_n = sim_nan["executed_weights_history"][18]["xyz:GOLD"]
    w19_n = sim_nan["executed_weights_history"][19]["xyz:GOLD"]
    assert w17_n > 0.0
    assert w18_n == pytest.approx(w17_n), "Rejected NaN close MUST keep held exposure intact"
    assert w19_n == 0.0
    assert sim_nan["builder_risk_caps"]["rejection_counts"]["iocCancelRejected"] >= 1
    assert sim_nan["pending_close_count"] >= 1
    assert sim_nan["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 3. Rejected close on zero depth MUST keep holding intact & earn real MTM over bar 19 before closing
    p_zdepth = _build_gold_panel(mon_depth=0.0)
    sim_zd = simulate_builder_markets_engine(p_zdepth, cfg)
    w17_z = sim_zd["executed_weights_history"][17]["xyz:GOLD"]
    w18_z = sim_zd["executed_weights_history"][18]["xyz:GOLD"]
    w19_z = sim_zd["executed_weights_history"][19]["xyz:GOLD"]
    assert w17_z > 0.0
    assert w18_z == pytest.approx(w17_z), "Zero-depth rejected close MUST NOT erase holding"
    assert w19_z == 0.0
    assert sim_zd["builder_risk_caps"]["rejection_counts"]["marketOrderNoLiquidityRejected"] >= 1
    assert sim_zd["nav_accounting"]["total_price_pnl_usd"] > 0.0, "Stuck long must realize Tuesday +5% MTM"
    assert sim_zd["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 4. Partial-depth close MUST decrement held strictly by executed fill quantity only
    # Initial capital $200k * 6% max_asset_weight = $12,000 position -> $4,800 depth fills 40%
    p_part = _build_gold_panel(mon_depth=4_800.0)
    sim_part = simulate_builder_markets_engine(p_part, cfg)
    w17_p = sim_part["executed_weights_history"][17]["xyz:GOLD"]
    w18_p = sim_part["executed_weights_history"][18]["xyz:GOLD"]
    w19_p = sim_part["executed_weights_history"][19]["xyz:GOLD"]
    assert 0.0 < w18_p < w17_p
    assert w18_p == pytest.approx(w17_p * 0.60, rel=0.05)
    assert w19_p == 0.0
    assert sim_part["builder_risk_caps"]["partial_fill_count"] >= 1
    assert sim_part["nav_accounting"]["nav_conservation_residual_usd"] == 0.0


def test_regression_disk_snapshot_preserves_unknown_inputs_and_computes_data_age_ms(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")
    d1_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    tf_dir = tmp_path / "data" / "binance_tradfi"
    d1_dir.mkdir(parents=True)
    tf_dir.mkdir(parents=True)

    # Write candle files WITHOUT funding directory, WITHOUT depth columns, and TradFi WITHOUT qvol
    idx_d = pd.date_range("2026-08-01", periods=40, freq="D")  # last bar 2026-09-09 -> close 2026-09-10T00:00:00Z
    px = [2600.0 * (1.0 + 0.04 * math.sin(i * 0.7)) for i in range(len(idx_d))]
    pd.DataFrame(
        {"o": px, "h": [p * 1.01 for p in px], "l": [p * 0.99 for p in px], "c": px, "v": [10_000.0] * len(idx_d)},
        index=idx_d,
    ).to_parquet(d1_dir / "xyz_GOLD.parquet")

    idx_h = pd.date_range("2026-08-01", periods=40 * 24, freq="h")
    pd.DataFrame({"close": [2601.0] * len(idx_h)}, index=idx_h).to_parquet(tf_dir / "XAUUSDT.parquet")

    # 1. Without as_of_utc: data_age_ms, data_age_hours, clock_skew_s, funding, depth MUST all stay None!
    p_no_asof = load_builder_panel_from_disk(tmp_path, min_bars=20)
    assert p_no_asof.data_age_ms is None
    assert p_no_asof.data_age_hours is None
    assert p_no_asof.clock_skew_s is None
    for a in p_no_asof.assets:
        for b in p_no_asof.bars[a]:
            assert b.funding_rate_daily is None, "Must NEVER manufacture 0.00015 funding when funding file is missing"
            assert b.available_depth_usd is None, "Must NEVER manufacture $25,000 depth when book depth is missing"
    assert all(b.volume_usd == 0.0 for b in p_no_asof.bars["tradfi_GOLD"]), "Must NEVER manufacture $5M volume without qvol"

    sim_no_asof = simulate_builder_markets_engine(p_no_asof)
    assert sim_no_asof["data_freshness_ok"] is False
    assert sim_no_asof["data_age_status"] == "UNKNOWN"
    assert sim_no_asof["clock_skew_status"] == "UNKNOWN"
    assert sim_no_asof["central_book_netting"]["total_trades"] == 0
    assert sim_no_asof["missing_funding_bars"] > 0
    assert sim_no_asof["missing_depth_bars"] > 0

    # 2. With as_of_utc 12h after last closed bar (2026-09-10T12:00:00Z): exact observed data_age_ms == 12h
    p_asof = load_builder_panel_from_disk(tmp_path, as_of_utc="2026-09-10T12:00:00Z", min_bars=20)
    assert p_asof.dates[-1] == "2026-09-09"
    assert p_asof.data_age_ms == 12 * 3_600_000
    assert p_asof.data_age_hours == pytest.approx(12.0)
    assert p_asof.clock_skew_s is None  # Still NEVER manufactured as 0.0!

    # 3. Even when freshness & clock skew are explicitly healthy, missing/None depth MUST fail closed on new openings!
    p_fresh_no_depth = load_builder_panel_from_disk(
        tmp_path, as_of_utc="2026-09-10T12:00:00Z", min_bars=20, clock_skew_s=0.0
    )
    sim_fnd = simulate_builder_markets_engine(p_fresh_no_depth)
    assert sim_fnd["data_freshness_ok"] is True
    assert sim_fnd["data_age_ms"] == 12 * 3_600_000
    assert sim_fnd["central_book_netting"]["total_trades"] == 0
    assert sim_fnd["nav_accounting"]["nav_conservation_residual_usd"] == 0.0


def test_regression_seven_crisis_stress_explicit_synthetic_tags() -> None:
    crises = run_builder_seven_crisis_stress()
    assert crises["is_synthetic_stress"] is True
    assert crises["historical_replay_verified"] is False
    assert len(crises["scenarios"]) == 7
    for sc in crises["scenarios"]:
        assert sc["is_synthetic_stress"] is True
        assert sc["historical_replay_verified"] is False


# ---------------------------------------------------------------------------
# 14. Codex Re-Audit R2 Regression Tests (B1, B2, B3)
# ---------------------------------------------------------------------------
def test_r2_b1_causal_asset_selection_invariant_to_future_min_bars_and_causal_warmup(tmp_path: Path) -> None:
    """B1: Adding one future row MUST NOT switch selected market before max_assets; enforce min_history_bars causally."""
    pd = pytest.importorskip("pandas")
    d1_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    fund_dir = tmp_path / "data" / "hl" / "xyz" / "funding"
    d1_dir.mkdir(parents=True)
    fund_dir.mkdir(parents=True)

    # Both start on 2026-08-01 (earliest-listed tie broken by canonical symbol):
    # xyz:ZZZ has 25 bars (2026-08-01..2026-08-25);
    # xyz:AAA has ONLY 19 bars before 2026-08-20 (2026-08-01..2026-08-19).
    idx_zzz = pd.date_range("2026-08-01", periods=25, freq="D")
    idx_aaa_19 = pd.date_range("2026-08-01", periods=19, freq="D")

    def _write_series(name: str, idx: pd.DatetimeIndex) -> None:
        px = [100.0 + 0.5 * i for i in range(len(idx))]
        pd.DataFrame(
            {
                "o": px,
                "h": [p * 1.01 for p in px],
                "l": [p * 0.99 for p in px],
                "c": px,
                "v": [200_000.0] * len(idx),
                "available_depth_usd": [250_000.0] * len(idx),
            },
            index=idx,
        ).to_parquet(d1_dir / f"{name}.parquet")
        pd.DataFrame({"rate": [0.0001] * len(idx)}, index=idx).to_parquet(fund_dir / f"{name}.parquet")

    _write_series("xyz_ZZZ", idx_zzz)
    _write_series("xyz_AAA", idx_aaa_19)

    p_before = load_builder_panel_from_disk(
        tmp_path, as_of_utc="2026-08-26T00:00:00Z", min_bars=20, max_assets=1, clock_skew_s=0.0
    )
    assert p_before.assets == ("xyz:AAA",), "Selection MUST NOT drop xyz:AAA via full-window min_bars pre-filter"
    assert p_before.min_history_bars == 20

    # Causal point-in-time gate: with only 19 valid bars < min_history_bars=20, ALL bars MUST block new openings!
    g_before = run_corporate_action_split_guard(p_before)
    assert all(g_before.opening_blocked_mask["xyz:AAA"])

    # Now add ONE future row (2026-08-20 -> bar #20) to xyz_AAA!
    idx_aaa_20 = pd.date_range("2026-08-01", periods=20, freq="D")
    _write_series("xyz_AAA", idx_aaa_20)

    p_after = load_builder_panel_from_disk(
        tmp_path, as_of_utc="2026-08-27T00:00:00Z", min_bars=20, max_assets=1, clock_skew_s=0.0
    )
    # Selected market is IDENTICAL before and after adding the future row!
    assert p_after.assets == p_before.assets == ("xyz:AAA",)
    g_after = run_corporate_action_split_guard(p_after)
    # All 19 prefix bars remain opening-blocked; ONLY bar #20 (index 19) unblocks causally!
    assert all(g_after.opening_blocked_mask["xyz:AAA"][:19])
    assert g_after.opening_blocked_mask["xyz:AAA"][19] is False

    # B1 Final-Audit Regression: adding a future-only alphabetically-earlier symbol (xyz:000 starting 2026-09-10)
    # MUST NEVER displace an earlier-listed market (xyz:GOLD starting 2026-07-01) under max_assets=1!
    fut_root = tmp_path / "b1_future_only"
    (fut_root / "data" / "hl" / "xyz" / "d1").mkdir(parents=True)
    (fut_root / "data" / "hl" / "xyz" / "funding").mkdir(parents=True)
    idx_gold = pd.date_range("2026-07-01", periods=25, freq="D")
    pd.DataFrame(
        {"o": [2600.0] * 25, "h": [2610.0] * 25, "l": [2590.0] * 25, "c": [2600.0] * 25, "v": [1e6] * 25, "available_depth_usd": [2e5] * 25},
        index=idx_gold,
    ).to_parquet(fut_root / "data" / "hl" / "xyz" / "d1" / "xyz_GOLD.parquet")
    pd.DataFrame({"rate": [0.0001] * 25}, index=idx_gold).to_parquet(fut_root / "data" / "hl" / "xyz" / "funding" / "xyz_GOLD.parquet")

    p_gold_only = load_builder_panel_from_disk(fut_root, min_bars=1, max_assets=1, clock_skew_s=0.0)
    assert p_gold_only.assets == ("xyz:GOLD",)

    idx_fut_aaa = pd.date_range("2026-09-10", periods=3, freq="D")
    pd.DataFrame(
        {"o": [10.0] * 3, "h": [11.0] * 3, "l": [9.0] * 3, "c": [10.0] * 3, "v": [1e6] * 3, "available_depth_usd": [2e5] * 3},
        index=idx_fut_aaa,
    ).to_parquet(fut_root / "data" / "hl" / "xyz" / "d1" / "xyz_AAA.parquet")
    pd.DataFrame({"rate": [0.0001] * 3}, index=idx_fut_aaa).to_parquet(fut_root / "data" / "hl" / "xyz" / "funding" / "xyz_AAA.parquet")

    p_gold_with_future = load_builder_panel_from_disk(fut_root, min_bars=1, max_assets=1, clock_skew_s=0.0)
    assert p_gold_with_future.assets == ("xyz:GOLD",), "Future-only xyz:AAA MUST NOT displace earlier-listed xyz:GOLD!"


def test_r2_b2_disk_loader_preserves_recorded_arrival_ts_ms_and_rejects_late_receipt(tmp_path: Path) -> None:
    """B2: Disk loader preserves recorded arrival_ts_ms / arrival_ts (HL & TradFi) instead of overwriting with close_ms."""
    pd = pytest.importorskip("pandas")
    d1_dir = tmp_path / "data" / "hl" / "xyz" / "d1"
    fund_dir = tmp_path / "data" / "hl" / "xyz" / "funding"
    tf_dir = tmp_path / "data" / "binance_tradfi"
    d1_dir.mkdir(parents=True)
    fund_dir.mkdir(parents=True)
    tf_dir.mkdir(parents=True)

    # Probe: Jan 1 bar closes at Jan 2 00:00:00 UTC, but recorded receipt is March 1 00:00:00 UTC!
    idx_d = pd.date_range("2026-01-01", periods=5, freq="D")
    mar1_ms = int(pd.Timestamp("2026-03-01T00:00:00Z").timestamp() * 1000)
    arr_list = [mar1_ms] + [
        int((ts + pd.Timedelta(days=1)).tz_localize("UTC").timestamp() * 1000) for ts in idx_d[1:]
    ]
    pd.DataFrame(
        {
            "o": [100.0] * 5,
            "h": [101.0] * 5,
            "l": [99.0] * 5,
            "c": [100.0] * 5,
            "v": [50_000.0] * 5,
            "available_depth_usd": [200_000.0] * 5,
            "arrival_ts_ms": arr_list,
        },
        index=idx_d,
    ).to_parquet(d1_dir / "xyz_GOLD.parquet")
    pd.DataFrame({"rate": [0.0001] * 5}, index=idx_d).to_parquet(fund_dir / "xyz_GOLD.parquet")

    # Binance TradFi hourly candles with late receipt on day 0 (March 1) and on-time receipts on days 1..4
    idx_h = pd.date_range("2026-01-01", periods=5 * 24, freq="h")
    tf_arr = [
        pd.Timestamp("2026-03-01T00:00:00Z") if ts.day == 1 else (ts + pd.Timedelta(hours=1)).tz_localize("UTC")
        for ts in idx_h
    ]
    pd.DataFrame(
        {"close": [2600.0] * len(idx_h), "qvol": [100_000.0] * len(idx_h), "arrival_ts": tf_arr},
        index=idx_h,
    ).to_parquet(tf_dir / "XAUUSDT.parquet")

    panel = load_builder_panel_from_disk(
        tmp_path, as_of_utc="2026-01-06T00:00:00Z", min_bars=1, clock_skew_s=0.0
    )
    # Exact March 1 receipt MUST be preserved (NEVER overwritten with Jan 2 close_ms!)
    assert panel.bars["xyz:GOLD"][0].arrival_ts_ms == mar1_ms
    assert panel.bars["tradfi_GOLD"][0].arrival_ts_ms == mar1_ms
    # Subsequent on-time bars preserve close_ms receipt
    assert panel.bars["xyz:GOLD"][1].arrival_ts_ms == panel.bars["xyz:GOLD"][1].close_ts_ms
    assert panel.bars["tradfi_GOLD"][1].arrival_ts_ms == panel.bars["tradfi_GOLD"][1].close_ts_ms

    # Split guard / validator MUST reject Jan 1 bar at Jan 2 decision as UNARRIVED_DATA!
    guard = run_corporate_action_split_guard(panel)
    assert guard.bar_valid_mask["xyz:GOLD"][0] is False
    assert guard.bar_valid_mask["tradfi_GOLD"][0] is False
    assert any(r.asset == "xyz:GOLD" and r.bar_idx == 0 and r.reason_code == "UNARRIVED_DATA" for r in guard.quarantined_records)
    assert any(r.asset == "tradfi_GOLD" and r.bar_idx == 0 and r.reason_code == "UNARRIVED_DATA" for r in guard.quarantined_records)
    assert guard.bar_valid_mask["xyz:GOLD"][1] is True
    assert guard.bar_valid_mask["tradfi_GOLD"][1] is True


def test_r2_b3_unknown_funding_blocks_new_entries_without_blocking_reductions(
    fixture_panel: BuilderMarketPanel,
) -> None:
    """B3: Removing all funding prints MUST block all new entries (0 trades); existing holdings can still reduce/close."""
    # 1. Strip EVERY funding print across the entire fixture panel -> MUST produce 0 trades!
    bars_no_fund = {
        a: tuple(BuilderBar(**{**b.__dict__, "funding_rate_daily": None}) for b in fixture_panel.bars[a])
        for a in fixture_panel.assets
    }
    panel_no_fund = BuilderMarketPanel(
        dates=fixture_panel.dates,
        assets=fixture_panel.assets,
        meta=fixture_panel.meta,
        bars=bars_no_fund,
        twin_pairs=fixture_panel.twin_pairs,
        clock_skew_s=fixture_panel.clock_skew_s,
        data_age_hours=fixture_panel.data_age_hours,
        data_age_ms=fixture_panel.data_age_ms,
    )
    sim_nf = simulate_builder_markets_engine(panel_no_fund)
    assert sim_nf["central_book_netting"]["total_trades"] == 0
    assert sim_nf["nav_accounting"]["final_nav_usd"] == sim_nf["nav_accounting"]["initial_capital_usd"]
    assert sim_nf["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 2. Held position entered with valid funding MUST still be allowed to close/reduce on a bar with unknown funding!
    d0 = date(2026, 1, 1)
    n_days = 25
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_days))
    meta = {
        "xyz:GOLD": BuilderAssetMeta("xyz:GOLD", "xyz", "GOLD", "commodity", True, False, 10.0, 20_000_000.0),
    }
    bars_g: List[BuilderBar] = []
    for i, ds in enumerate(dates):
        d_cur = date.fromisoformat(ds)
        wd = d_cur.weekday()
        om = _utc_ms(d_cur)
        # Sunday i=17 drops -4% with valid funding -> enters LONG GOLD;
        # Monday i=18 has unknown funding (None) -> reduction/close to 0.0 MUST NOT be blocked!
        px = 2600.0 if i < 17 else 2496.0
        f_rate = None if i == 18 else 0.0001
        bars_g.append(
            BuilderBar(
                ds, om, om + DAY_MS, om + DAY_MS, px, px, px, px, 20_000_000.0, f_rate,
                is_weekend=(wd in (5, 6)), is_rth_session=(wd < 5), available_depth_usd=250_000.0,
            )
        )
    panel_red = BuilderMarketPanel(
        dates=dates,
        assets=("xyz:GOLD",),
        meta=meta,
        bars={"xyz:GOLD": tuple(bars_g)},
        twin_pairs=(),
        clock_skew_s=0.0,
        data_age_hours=0.0,
        data_age_ms=0,
    )
    cfg = BuilderMarketsConfig(
        enable_weekend_gap=True,
        enable_twin_parity=False,
        enable_rth_momentum=False,
        enable_clientele_tug=False,
    )
    sim_red = simulate_builder_markets_engine(panel_red, cfg)
    assert sim_red["executed_weights_history"][17]["xyz:GOLD"] > 0.0, "Entry on valid funding bar 17 should execute"
    assert sim_red["executed_weights_history"][18]["xyz:GOLD"] == 0.0, "Reduction/close on unknown-funding bar 18 MUST NOT be blocked"
    assert sim_red["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 3. B3 Final-Audit Regression: NaN, Inf, and bool False funding on bar 18 MUST ALSO never block risk reduction!
    for bad_fund in (float("nan"), float("inf"), False):
        bars_bad = list(bars_g)
        bars_bad[18] = BuilderBar(**{**bars_g[18].__dict__, "funding_rate_daily": bad_fund})  # type: ignore[arg-type]
        panel_bad = BuilderMarketPanel(
            dates=dates,
            assets=("xyz:GOLD",),
            meta=meta,
            bars={"xyz:GOLD": tuple(bars_bad)},
            twin_pairs=(),
            clock_skew_s=0.0,
            data_age_hours=0.0,
            data_age_ms=0,
        )
        sim_bad = simulate_builder_markets_engine(panel_bad, cfg)
        assert sim_bad["executed_weights_history"][17]["xyz:GOLD"] > 0.0
        assert sim_bad["executed_weights_history"][18]["xyz:GOLD"] == 0.0, f"Reduction blocked on funding={bad_fund!r}"
        assert sim_bad["nav_accounting"]["nav_conservation_residual_usd"] == 0.0

    # 4. B3 Parquet-Loader Regression: boolean `False` funding column in parquet MUST NOT coerce to 0.0!
    pd = pytest.importorskip("pandas")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        broot = Path(td)
        (broot / "data" / "hl" / "xyz" / "d1").mkdir(parents=True)
        (broot / "data" / "hl" / "xyz" / "funding").mkdir(parents=True)
        idx_b = pd.date_range("2026-01-01", periods=25, freq="D")
        px_b = [2600.0 if i < 17 else 2496.0 for i in range(25)]
        pd.DataFrame(
            {"o": px_b, "h": px_b, "l": px_b, "c": px_b, "v": [20_000_000.0] * 25, "available_depth_usd": [250_000.0] * 25},
            index=idx_b,
        ).to_parquet(broot / "data" / "hl" / "xyz" / "d1" / "xyz_GOLD.parquet")
        pd.DataFrame({"rate": [False] * 25}, index=idx_b).to_parquet(
            broot / "data" / "hl" / "xyz" / "funding" / "xyz_GOLD.parquet"
        )
        p_bool = load_builder_panel_from_disk(broot, min_bars=1, clock_skew_s=0.0)
        assert all(b.funding_rate_daily is None for b in p_bool.bars["xyz:GOLD"]), (
            "Boolean False funding in parquet MUST stay None (never coerce to 0.0)!"
        )
        sim_bool = simulate_builder_markets_engine(p_bool, cfg)
        assert sim_bool["central_book_netting"]["total_trades"] == 0

        # Duplicate-timestamp corrupt row (`NaN` then valid `0.0001` at the EXACT same timestamp) MUST fail closed!
        dup_idx = idx_b.append(pd.DatetimeIndex([idx_b[17]]))
        dup_rates = [0.0001] * 25
        dup_rates[17] = float("nan")
        dup_rates.append(0.0001)  # later valid row at exact duplicate timestamp idx_b[17]
        pd.DataFrame({"rate": dup_rates}, index=dup_idx).to_parquet(
            broot / "data" / "hl" / "xyz" / "funding" / "xyz_GOLD.parquet"
        )
        p_dup = load_builder_panel_from_disk(broot, min_bars=1, clock_skew_s=0.0)
        assert p_dup.bars["xyz:GOLD"][17].funding_rate_daily is None, (
            "Invalid funding row followed by valid duplicate timestamp MUST stay None!"
        )
        sim_dup = simulate_builder_markets_engine(p_dup, cfg)
        assert sim_dup["central_book_netting"]["total_trades"] == 0

        # NumPy 2.x `np.bool_(False)` on direct bar MUST ALSO be treated as unknown funding!
        np = pytest.importorskip("numpy")
        bars_npb = [
            BuilderBar(**{**b.__dict__, "funding_rate_daily": np.bool_(False)})  # type: ignore[arg-type]
            for b in bars_g
        ]
        p_npb = BuilderMarketPanel(
            dates=dates,
            assets=("xyz:GOLD",),
            meta=meta,
            bars={"xyz:GOLD": tuple(bars_npb)},
            twin_pairs=(),
            clock_skew_s=0.0,
            data_age_hours=0.0,
            data_age_ms=0,
        )
        sim_npb = simulate_builder_markets_engine(p_npb, cfg)
        assert sim_npb["central_book_netting"]["total_trades"] == 0
